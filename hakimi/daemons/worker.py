"""Singleton background daemon ``hakimi-worker`` (sole background LLM executor).

Responsibilities:
1. Registers ``WarmWorkerACPPool.run_oneshot_sync`` via ``consolidate.set_acp_oneshot_runner()``
   (keeping ``llm_fn=None`` so backoff, daily token budget, [JSON Schema], format retry,
   token usage accounting, and exact DLQ poison classification remain 100% intact).
2. Consumes ``runtime.db:worker_jobs`` with atomic claim, lease renewal + lease-loss fencing,
   dead-PID reclaim, and exact Section 4.2 state-machine mapping for ``memory_consolidate``.
3. Drives periodic three-threshold idle window scans (with stale trivial skipping and
   ``pull_forward=False``), overnight Sleep (honoring ``memory_sleep`` plugin + ``keep_rule_cleanup``),
   Turn-20 pre-rollover summaries (CAS on ``session_generation``), 4-6 batch sticker annotation,
   group request sync, dual-home orphan agy artifact cleanup, and WAL checkpoint/optimize on both DBs.

Python 3.9+ stdlib only.
"""
from __future__ import annotations

import datetime
import inspect
import json
import os
import signal
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_DIR not in sys.path:
    sys.path.insert(0, _PROJECT_DIR)

from hakimi.acp import pool as _acp_pool
from hakimi.acp import sandbox as _sandbox
from hakimi.infra import env as _env
from hakimi.infra import locks as _locks
from hakimi.infra import plugins as _plugins
from hakimi.infra import sanitize as _san
from hakimi.infra import sqlite as _sql
from hakimi.store import jobs as _jobs
from hakimi.store import messages as _messages
from hakimi.store import runtime_db as _rdb
from hakimi.store import sessions as _sessions
from hakimi.store import stickers as _stickers
from hakimi.store import tokens as _tokens
from memory_engine import consolidate as _consolidate
from memory_engine import continuity as _continuity
from memory_engine import db as _mem_db
from memory_engine import ingest as _ingest
from memory_engine import normalize as _mem_norm
from memory_engine import quality_gate as _quality_gate
from memory_engine import sleep as _sleep

FAST_LANE_JOB_TYPES = _jobs.FAST_LANE_JOB_TYPES
SLEEP_DEDUP_KEY = _jobs.SLEEP_DEDUP_KEY


def _local_day_key(now_ts: Optional[int] = None) -> str:
    try:
        now = int(time.time() if now_ts is None else now_ts)
        dt = datetime.datetime.fromtimestamp(now).astimezone()
    except (TypeError, ValueError, OSError, OverflowError):
        dt = datetime.datetime.fromtimestamp(int(time.time())).astimezone()
    return dt.strftime("%Y-%m-%d")


_BUDGET_WARN_LOCK = threading.Lock()
_BUDGET_WARNED_DAYS: Dict[str, str] = {}


def _maybe_warn_daily_budget_exceeded(
    res: Dict[str, Any],
    *,
    now_ts: int,
    reset_ts: int,
    runtime_db_path: Optional[str] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> bool:
    """Log WARNING once per host-local day on first ``daily_budget_exceeded`` and persist metadata for WebUI."""
    day = _local_day_key(now_ts)
    db_key = str(runtime_db_path or "")
    first_today = False
    with _BUDGET_WARN_LOCK:
        if _BUDGET_WARNED_DAYS.get(db_key) != day:
            first_today = True
            _BUDGET_WARNED_DAYS[db_key] = day
    try:
        prev_raw = _rdb.get_meta("memory_budget_exhausted", db_path=runtime_db_path)
        prev_day = ""
        if prev_raw:
            try:
                prev_day = str(json.loads(prev_raw).get("day") or "")
            except Exception:
                prev_day = ""
        if prev_day == day:
            first_today = False
        payload = {
            "day": day,
            "exhausted_ts": int(now_ts),
            "reset_ts": int(reset_ts),
            "used_today": int(res.get("used_today") or 0),
            "budget": int(res.get("budget") or 0),
        }
        _rdb.set_meta(
            "memory_budget_exhausted",
            json.dumps(payload, ensure_ascii=False),
            db_path=runtime_db_path,
        )
    except Exception:
        pass
    if first_today:
        try:
            reset_str = datetime.datetime.fromtimestamp(reset_ts).astimezone().strftime("%H:%M")
        except Exception:
            reset_str = "00:01"
        used = int(res.get("used_today") or 0)
        budget = int(res.get("budget") or 0)
        msg = (
            f"WARNING: memory daily_budget_exceeded (used={used}, budget={budget}); "
            f"今日记忆预算已用完，将在 {reset_str} 重置"
        )
        if callable(log_fn):
            log_fn(msg)
        else:
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            try:
                sys.stderr.write(f"[{ts}] [hakimi-worker] {msg}\n")
                sys.stderr.flush()
            except Exception:
                pass
    return first_today


def _next_local_midnight_ts(now_ts: Optional[int] = None) -> int:
    """Return next host-local midnight (+1 min) matching ``tokens.day_key`` local TZ (SYS-C4)."""
    try:
        now = int(time.time() if now_ts is None else now_ts)
        dt = datetime.datetime.fromtimestamp(now).astimezone()
    except (TypeError, ValueError, OSError, OverflowError):
        dt = datetime.datetime.fromtimestamp(int(time.time())).astimezone()
    tomorrow = (dt + datetime.timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    return int(tomorrow.timestamp())


# Backward-compatible alias
_next_beijing_midnight_ts = _next_local_midnight_ts


def _read_consolidate_next_retry_ts(
    chat_key: str, *, mem_db_path: Optional[str] = None, fallback: int = 60
) -> int:
    now = int(time.time())
    try:
        with _mem_db.read_conn(mem_db_path) as conn:
            raw = _mem_db.get_meta(conn, f"consolidate_fail:{chat_key}")
            if raw:
                obj = json.loads(raw)
                nxt = int(obj.get("next_retry_ts") or 0)
                if nxt > now:
                    return nxt
    except Exception:
        pass
    return now + max(0, int(fallback))


def _write_consolidate_fail_backoff(
    chat_key: str,
    *,
    backoff_secs: int = 1800,
    error: str = "",
    mem_db_path: Optional[str] = None,
) -> None:
    """Persist backoff into ``meta_kv(consolidate_fail:<ck>)`` so the 60s scanner does not respawn immediately."""
    ck = str(chat_key or "").strip()
    if not ck:
        return
    now = int(time.time())
    try:
        with _mem_db.write_tx(mem_db_path) as conn:
            prev_raw = _mem_db.get_meta(conn, f"consolidate_fail:{ck}")
            prev_obj: Dict[str, Any] = {}
            if prev_raw:
                try:
                    parsed = json.loads(prev_raw)
                    if isinstance(parsed, dict):
                        prev_obj = parsed
                except Exception:
                    prev_obj = {}
            prev_cnt = max(0, int(prev_obj.get("count") or prev_obj.get("fail_count") or 0))
            payload: Dict[str, Any] = dict(prev_obj)
            payload.pop("fail_count", None)
            payload["count"] = prev_cnt + 1
            payload["last_ts"] = now
            payload["next_retry_ts"] = max(
                int(prev_obj.get("next_retry_ts") or 0),
                now + max(60, int(backoff_secs)),
            )
            payload["single_fail_count"] = max(0, int(prev_obj.get("single_fail_count") or 0))
            payload["content_fail_count"] = max(0, int(prev_obj.get("content_fail_count") or 0))
            payload["single_transient_fail_count"] = max(
                0, int(prev_obj.get("single_transient_fail_count") or 0)
            )
            payload["transient_fail_count"] = max(0, int(prev_obj.get("transient_fail_count") or 0))
            if error:
                payload["last_error"] = str(error)[:200]
            payload["updated_at"] = now
            _mem_db.set_meta(conn, f"consolidate_fail:{ck}", json.dumps(payload, ensure_ascii=False))
    except Exception:
        pass


def _has_more_pending_raw(chat_key: str, *, mem_db_path: Optional[str] = None) -> bool:
    try:
        raw_ck = str(chat_key or "").strip()
        is_group, group_id, dm_uid = _mem_db.parse_chat_key(raw_ck)
        if (is_group and not group_id) or (not is_group and not dm_uid):
            return False
        ck = (
            _mem_db.make_chat_key(is_group, group_id, dm_uid)
            if raw_ck.lower().startswith(("g:", "group:", "dm:", "private:"))
            else raw_ck
        )
        chat_scope = _mem_db.chat_scope_for(is_group, group_id, dm_uid)
        with _mem_db.read_conn(mem_db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM raw_messages WHERE chat_key = ? AND scope = ? AND distilled = 0 LIMIT 1",
                (ck, chat_scope),
            ).fetchone()
            return row is not None
    except Exception:
        return False


def _fn_accepts_kw(fn: Any, kw: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
        return kw in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        return False


def handle_memory_consolidate_job(
    job: Dict[str, Any],
    *,
    runtime_db_path: Optional[str] = None,
    mem_db_path: Optional[str] = None,
    consolidate_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    worker_pid: Optional[int] = None,
    interrupt_check: Optional[Callable[[], bool]] = None,
    lease_lost_check: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """Execute one ``memory_consolidate`` job with exact Section 4.2 DLQ, lease fencing & backoff mapping."""
    jid = int(job["id"])
    wpid = worker_pid if worker_pid is not None else job.get("worker_pid")
    payload = job.get("payload") or {}
    ck = str(payload.get("chat_key") or "").strip()
    if not ck:
        _jobs.mark_done(jid, {"skipped": "empty_chat_key"}, worker_pid=wpid, db_path=runtime_db_path)
        return {"action": "done", "reason": "empty_chat_key"}

    force = bool(payload.get("force", False))
    runner = consolidate_fn or _consolidate.consolidate_window
    call_kwargs: Dict[str, Any] = {
        "db_path": mem_db_path,
        "llm_fn": None,
        "force": force,
    }
    if interrupt_check is not None and (consolidate_fn is None or _fn_accepts_kw(runner, "interrupt_check")):
        call_kwargs["interrupt_check"] = interrupt_check

    res = runner(ck, **call_kwargs)
    if not isinstance(res, dict):
        res = {"consolidated": False, "reason": "invalid_result"}

    if lease_lost_check is not None and lease_lost_check():
        return {"action": "lease_lost", "result": res}

    now = int(time.time())
    reason = str(res.get("reason") or "").strip()

    if res.get("consolidated"):
        done_ok = _jobs.mark_done(jid, res, worker_pid=wpid, db_path=runtime_db_path)
        if not done_ok:
            return {"action": "lease_lost", "result": res}
        if _has_more_pending_raw(ck, mem_db_path=mem_db_path):
            _jobs.enqueue(
                "memory_consolidate",
                {"chat_key": ck, "force": force},
                dedup_key=f"mem_cons:{ck}",
                run_after=now,
                pull_forward=False,
                db_path=runtime_db_path,
            )
        return {"action": "done", "result": res}

    if reason == "dlq_quarantined":
        # Poison message isolated by consolidate.py -> finish this job and immediately drain remaining healthy rows
        done_ok = _jobs.mark_done(jid, res, worker_pid=wpid, db_path=runtime_db_path)
        if not done_ok:
            return {"action": "lease_lost", "result": res}
        _jobs.enqueue(
            "memory_consolidate",
            {"chat_key": ck, "force": force},
            dedup_key=f"mem_cons:{ck}",
            run_after=now,
            pull_forward=False,
            db_path=runtime_db_path,
        )
        return {"action": "done_and_reenqueued", "result": res}

    if reason in ("backoff", "llm_failed"):
        nxt = _read_consolidate_next_retry_ts(ck, mem_db_path=mem_db_path, fallback=60)
        _jobs.reschedule(jid, nxt, increment_attempts=False, result=res, worker_pid=wpid, db_path=runtime_db_path)
        return {"action": "rescheduled_backoff", "run_after": nxt, "result": res}

    if reason in ("lease_busy", "concurrency_busy"):
        nxt = now + 5
        _jobs.reschedule(jid, nxt, increment_attempts=False, result=res, worker_pid=wpid, db_path=runtime_db_path)
        return {"action": "rescheduled_busy", "run_after": nxt, "result": res}

    if reason == "interrupted":
        nxt = now + 15
        _jobs.reschedule(jid, nxt, increment_attempts=False, result=res, worker_pid=wpid, db_path=runtime_db_path)
        return {"action": "rescheduled_interrupted", "run_after": nxt, "result": res}

    if reason == "daily_budget_exceeded":
        nxt = _next_local_midnight_ts(now)
        _maybe_warn_daily_budget_exceeded(
            res,
            now_ts=now,
            reset_ts=nxt,
            runtime_db_path=runtime_db_path,
        )
        _jobs.reschedule(jid, nxt, increment_attempts=False, result=res, worker_pid=wpid, db_path=runtime_db_path)
        return {"action": "rescheduled_budget", "run_after": nxt, "result": res}

    if reason in (
        "no_pending",
        "already_consolidated",
        "memory_deleted",
        "disabled",
        "empty_window",
        "invalid_chat_key",
    ):
        done_ok = _jobs.mark_done(jid, res, worker_pid=wpid, db_path=runtime_db_path)
        return {"action": "done" if done_ok else "lease_lost", "result": res}

    # Unknown non-transient outcome: reschedule gently without tripping a hard DLQ cap
    nxt = now + 60
    _jobs.reschedule(jid, nxt, increment_attempts=False, result=res, worker_pid=wpid, db_path=runtime_db_path)
    return {"action": "rescheduled_other", "run_after": nxt, "result": res}


_ROLLOVER_CHUNK_SIZE = 40
_ROLLOVER_MAX_CHUNKS = 6
_ROLLOVER_MAX_MESSAGES = _ROLLOVER_CHUNK_SIZE * _ROLLOVER_MAX_CHUNKS
_ROLLOVER_PER_MSG_MAX_CHARS = 300
_ROLLOVER_CHUNK_TARGET_CHARS = 300
_ROLLOVER_CHUNK_HARD_CAP = 360


def _get_summary_base_compat(
    chat_key: str,
    *,
    min_after_ts: float = 0.0,
    db_path: Optional[str] = None,
) -> Tuple[str, int, int]:
    """Read durable ``summary_base:<chat_key>`` via store helper or direct SQLite fallback."""
    if hasattr(_sessions, "get_summary_base"):
        return _sessions.get_summary_base(chat_key, min_after_ts=min_after_ts, db_path=db_path)
    ck = str(chat_key or "").strip()
    if not ck:
        return "", 0, 0
    with _rdb.read_conn(db_path) as conn:
        row = conn.execute("SELECT val FROM sync_state WHERE key = ?", (f"summary_base:{ck}",)).fetchone()
    if row is None or not row[0]:
        return "", 0, 0
    try:
        parsed = json.loads(str(row[0]))
        if isinstance(parsed, list) and len(parsed) >= 2:
            txt = str(parsed[0] or "").strip()
            cut_ts = int(parsed[1] or 0)
            cut_id = int(parsed[2] or 0) if len(parsed) >= 3 else 0
        elif isinstance(parsed, dict):
            txt = str(parsed.get("summary") or "").strip()
            cut_ts = int(parsed.get("cutoff_ts") or 0)
            cut_id = int(parsed.get("cutoff_row_id") or 0)
        else:
            return "", 0, 0
        if not txt:
            return "", 0, 0
        if min_after_ts > 0.0 and (cut_ts <= 0 or float(cut_ts) <= float(min_after_ts)):
            return "", 0, 0
        return txt, cut_ts, cut_id
    except Exception:
        return "", 0, 0


def _set_summary_base_compat(
    chat_key: str,
    summary: str,
    cutoff_row_id: int,
    cutoff_ts: int,
    *,
    db_path: Optional[str] = None,
) -> None:
    """Persist durable ``summary_base:<chat_key>`` via store helper or direct SQLite fallback."""
    if hasattr(_sessions, "set_summary_base"):
        _sessions.set_summary_base(chat_key, summary, int(cutoff_row_id), int(cutoff_ts), db_path=db_path)
        return
    ck = str(chat_key or "").strip()
    txt = str(summary or "").strip()
    if not ck or not txt:
        return
    payload = json.dumps([txt, int(cutoff_ts), int(cutoff_row_id)], ensure_ascii=False)
    with _rdb.write_tx(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO sync_state(key, val) VALUES (?, ?)",
            (f"summary_base:{ck}", payload),
        )


def _get_after_row_id_compat(
    chat_key: str,
    after_row_id: int,
    *,
    until_row_id: Optional[int] = None,
    limit: int = 241,
    privileged: bool = False,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch clean rows with ``id > after_row_id`` and ``id <= until_row_id`` (chronological, newest ``limit``)."""
    if hasattr(_messages, "get_after_row_id"):
        return _messages.get_after_row_id(
            chat_key,
            max(0, int(after_row_id or 0)),
            until_row_id=until_row_id,
            limit=max(1, int(limit or 241)),
            db_path=db_path,
        )
    ck = str(chat_key or "").strip()
    if not ck:
        return []
    lim = max(1, int(limit or 241))
    clauses = ["chat_key = ?", "id > ?"]
    params: List[Any] = [ck, max(0, int(after_row_id or 0))]
    if until_row_id is not None and int(until_row_id) > 0:
        clauses.append("id <= ?")
        params.append(int(until_row_id))
    sql = f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY id DESC"
    with _rdb.read_conn(db_path) as conn:
        rows = _messages._fetch_clean_batches(
            conn,
            sql,
            tuple(params),
            lim,
            privileged=privileged,
            max_scan=max(2000, lim * 4),
        )
    rows.reverse()
    return rows


def _count_after_row_id_compat(
    chat_key: str,
    after_row_id: int,
    *,
    until_row_id: Optional[int] = None,
    privileged: bool = False,
    db_path: Optional[str] = None,
) -> int:
    """Count clean rows with ``id > after_row_id`` and ``id <= until_row_id``."""
    if hasattr(_messages, "count_after_row_id"):
        return int(
            _messages.count_after_row_id(
                chat_key,
                max(0, int(after_row_id or 0)),
                until_row_id=until_row_id,
                db_path=db_path,
            )
            or 0
        )
    ck = str(chat_key or "").strip()
    if not ck:
        return 0
    clauses = ["chat_key = ?", "id > ?"]
    params: List[Any] = [ck, max(0, int(after_row_id or 0))]
    if until_row_id is not None and int(until_row_id) > 0:
        clauses.append("id <= ?")
        params.append(int(until_row_id))
    where_sql = " AND ".join(clauses)
    with _rdb.read_conn(db_path) as conn:
        non_bot_row = conn.execute(
            f"SELECT COUNT(*) FROM messages WHERE {where_sql} AND is_bot = 0",
            tuple(params),
        ).fetchone()
        cnt = int(non_bot_row[0] or 0) if non_bot_row else 0
        bot_rows = conn.execute(
            f"SELECT text FROM messages WHERE {where_sql} AND is_bot = 1",
            tuple(params),
        ).fetchall()
        for r in bot_rows:
            if not _san.is_history_control_text(r["text"], privileged=privileged):
                cnt += 1
    return cnt


def _count_earlier_filtered_rows(
    chat_key: str,
    after_row_id: int,
    before_row_id: int,
    *,
    reset_cutoff_ts: float,
    dm_del_ts: int,
    deleted_watermarks: Dict[str, int],
    privileged: bool,
    db_path: Optional[str] = None,
) -> int:
    """Count non-deleted, non-control rows strictly in ``(after_row_id, before_row_id)``."""
    ck = str(chat_key or "").strip()
    if not ck or before_row_id <= after_row_id + 1:
        return 0
    min_ts = max(float(reset_cutoff_ts or 0.0), float(dm_del_ts or 0))
    clauses = ["chat_key = ?", "id > ?", "id < ?"]
    params: List[Any] = [ck, max(0, int(after_row_id or 0)), int(before_row_id)]
    if min_ts > 0.0:
        clauses.append("ts > ?")
        params.append(min_ts)
    where_sql = " AND ".join(clauses)
    cnt = 0
    with _rdb.read_conn(db_path) as conn:
        rows = conn.execute(
            f"SELECT user_id, ts, is_bot, text FROM messages WHERE {where_sql}",
            tuple(params),
        ).fetchall()
    for r in rows:
        if deleted_watermarks:
            m_uid = _mem_db.sanitize_uid(r["user_id"])
            u_del_ts = int(deleted_watermarks.get(m_uid, 0) or 0) if m_uid else 0
            if u_del_ts > 0 and float(r["ts"] or 0.0) <= float(u_del_ts):
                continue
        if r["is_bot"] and _san.is_history_control_text(r["text"], privileged=privileged):
            continue
        cnt += 1
    return cnt


def _max_deleted_participant_ts_before(
    chat_key: str,
    *,
    until_row_id: int,
    after_ts: float,
    deleted_watermarks: Dict[str, int],
    db_path: Optional[str] = None,
) -> int:
    """Return max ``deleted_watermarks`` ts for any user who spoke in ``chat_key`` with ``id <= until_row_id``."""
    ck = str(chat_key or "").strip()
    if not ck or not deleted_watermarks or until_row_id <= 0:
        return 0
    candidates = {
        uid: int(ts_val)
        for uid, ts_val in deleted_watermarks.items()
        if uid and int(ts_val or 0) > 0 and float(ts_val) >= float(after_ts)
    }
    if not candidates:
        return 0
    max_ts = 0
    try:
        placeholders = ",".join("?" for _ in candidates)
        with _rdb.read_conn(db_path) as conn:
            rows = conn.execute(
                f"SELECT DISTINCT user_id FROM messages "
                f"WHERE chat_key = ? AND id <= ? AND user_id IN ({placeholders})",
                (ck, int(until_row_id), *candidates.keys()),
            ).fetchall()
        for r in rows:
            uid = str(r["user_id"] or "").strip()
            del_ts = int(candidates.get(uid, 0) or 0)
            if del_ts > max_ts:
                max_ts = del_ts
    except Exception:
        return 0
    return max_ts


def _validate_rollover_summary_output(
    text: str,
    err: str,
    *,
    is_admin_dm: bool,
) -> Tuple[Optional[str], str]:
    """Validate one rollover summary / chunk output against all security & pollution gates."""
    summary_body = _san.strip_thought_leaks(text, privileged=is_admin_dm)
    summary_folded = _san._fold_for_probe(summary_body)
    has_glued_bleed = (not is_admin_dm) and bool(
        _san._GLUED_BLEED_SILENT_RE.search(summary_folded)
        or _san._GLUED_BLEED_FOLLOW_RE.search(summary_folded)
    )
    if (
        err
        or not summary_body
        or _san.has_envelope_tag(summary_body)
        or bool(_san.QQ_DIRECTIVE_RE.search(summary_body))
        or _quality_gate.is_polluted_memory_field(summary_body, privileged=is_admin_dm)
        or _san.is_control_token_text(
            summary_body,
            strict_bleed=(not is_admin_dm),
            check_embedded=(not is_admin_dm),
            privileged=is_admin_dm,
        )
        or has_glued_bleed
        or _san.is_upstream_error_text(summary_body)
    ):
        return None, (err or "invalid_or_empty_summary")
    return summary_body, ""


class HakimiWorkerDaemon:
    """Singleton background worker daemon managed by ``bot_runner.py``."""

    def __init__(
        self,
        *,
        project_dir: str = _PROJECT_DIR,
        runtime_db_path: Optional[str] = None,
        mem_db_path: Optional[str] = None,
        warm_pool: Optional[_acp_pool.WarmWorkerACPPool] = None,
        stop_file: Optional[str] = None,
    ) -> None:
        self.project_dir = os.path.abspath(project_dir)
        disk_env = _env.snapshot_env(os.path.join(self.project_dir, "bot.env"))
        self.runtime_db_path = _rdb.init_db(runtime_db_path or _env.resolve_runtime_db_path(self.project_dir))
        self.mem_db_path = mem_db_path or _mem_db.default_db_path()
        self.stop_file = stop_file or os.path.join(self.project_dir, "data", "run", "worker.stop")
        self.worker_pid = os.getpid()
        self.worker_id = str(self.worker_pid)
        self._stop_event = threading.Event()
        self._reclaim_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._warm_pool = warm_pool or _acp_pool.WarmWorkerACPPool(
            worker_cwd=os.path.join(self.project_dir, "data", "memory_extractor_cwd"),
            agy_bin=_env.resolve_agy_bin(env=disk_env),
            gemini_dir=_env.resolve_bot_agy_home(env=disk_env),
            pool_size=max(1, min(2, _env.env_int("WORKER_ACP_POOL_SIZE", 1, env=disk_env))),
        )
        if hasattr(self._warm_pool, "set_stop_event"):
            self._warm_pool.set_stop_event(self._stop_event)
        self._last_idle_scan = 0.0
        self._last_sleep_check = 0.0
        self._last_sticker_scan = 0.0
        self._last_group_req_sync = 0.0
        self._last_maintenance = 0.0
        self._prev_runner: Any = None
        self._prev_token_recorder: Any = None

    def _record_consolidate_tokens(self, **kwargs: Any) -> None:
        """Bridge memory_engine consolidation token usage into hakimi.store.tokens (zero DAG cycle)."""
        try:
            is_grp = kwargs.get("is_group")
            ck = str(kwargs.get("chat_key") or kwargs.get("session_key") or "")
            chat_type = "group" if (is_grp is True or ck.startswith(("g:", "group:", "qq:g:"))) else (
                "dm" if (is_grp is False or ck.startswith(("dm:", "private:"))) else "system"
            )
            _tokens.record_usage(
                usage=kwargs.get("usage"),
                session_key=str(kwargs.get("session_key") or ck),
                chat_type=chat_type,
                group_id=str(kwargs.get("group_id") or ""),
                sender_id=str(kwargs.get("sender_id") or kwargs.get("dm_user_id") or ""),
                sender_name=str(kwargs.get("sender_name") or ""),
                source=str(kwargs.get("source") or "memory_extract"),
                model=str(kwargs.get("model") or ""),
                thought_level=str(kwargs.get("thought_level") or ""),
                duration_ms=int(kwargs.get("duration_ms") or 0),
                db_path=self.runtime_db_path,
            )
        except Exception:
            pass

    def _log(self, msg: str) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with self._log_lock:
            try:
                sys.stderr.write(f"[{ts}] [hakimi-worker] {msg}\n")
                sys.stderr.flush()
            except Exception:
                pass

    def _handle_rollover_summary(
        self,
        job: Dict[str, Any],
        *,
        lease_lost: Optional[threading.Event] = None,
    ) -> None:
        jid = int(job["id"])
        wpid = job.get("worker_pid") or self.worker_pid
        p = job.get("payload") or {}
        ck = str(p.get("chat_key") or "").strip()
        expected_gen = int(p.get("session_generation") or 0)
        prewarm = bool(p.get("prewarm", False))
        if not ck or expected_gen < 0:
            _jobs.mark_done(jid, {"skipped": "invalid_payload"}, worker_pid=wpid, db_path=self.runtime_db_path)
            return

        snap_env = _env.snapshot_env()
        target_chars = _env.env_int(
            "ROLLOVER_SUMMARY_MAX_CHARS", 1000, min_val=200, max_val=3000, env=snap_env
        )
        hard_cap = max(target_chars + 100, int(target_chars * 1.1))
        admin_ids = set(_env.split_csv(snap_env.get("ADMIN_QQ_IDS", "")))
        is_admin_dm = ck.startswith("dm:") and (ck[3:] in admin_ids)
        is_grp_ck, gid_ck, dm_uid_ck = _mem_db.parse_chat_key(ck)

        p_cutoff_row_id = _env.safe_int(p.get("cutoff_row_id"), 0, min_val=0)
        p_cutoff_ts = _env.safe_int(p.get("cutoff_ts"), 0, min_val=0)
        if p_cutoff_row_id > 0:
            cutoff_row_id = p_cutoff_row_id
        else:
            cutoff_row_id = _messages.get_latest_row_id(ck, db_path=self.runtime_db_path)
            if cutoff_row_id <= 0:
                _jobs.mark_done(jid, {"skipped": "no_messages"}, worker_pid=wpid, db_path=self.runtime_db_path)
                return

        reset_cutoff_ts = 0.0
        try:
            reset_cutoff_ts = _sessions.get_reset_cutoff(ck, db_path=self.runtime_db_path)
        except Exception:
            reset_cutoff_ts = 0.0
        deleted_watermarks: Dict[str, int] = {}
        try:
            conn_m = _mem_db.get_connection(self.mem_db_path)
            deleted_watermarks = dict(_mem_db.get_user_deleted_watermarks(conn_m) or {})
        except Exception:
            deleted_watermarks = {}
        dm_del_ts = int(deleted_watermarks.get(str(dm_uid_ck), 0) or 0) if ((not is_grp_ck) and dm_uid_ck) else 0
        max_participant_del_ts = dm_del_ts
        initial_min_prior_ts = max(reset_cutoff_ts, float(dm_del_ts))

        base_text = ""
        base_ts = 0
        base_row_id = 0
        try:
            if not is_admin_dm:
                base_text, base_ts, base_row_id = _get_summary_base_compat(
                    ck,
                    min_after_ts=initial_min_prior_ts,
                    db_path=self.runtime_db_path,
                )
            if not base_text:
                base_text, base_ts, base_row_id = _sessions.get_prior_capsule(
                    ck,
                    max_age_secs=43200,
                    min_after_ts=initial_min_prior_ts,
                    db_path=self.runtime_db_path,
                )
        except Exception:
            base_text, base_ts, base_row_id = "", 0, 0

        if base_text and base_ts > 0 and deleted_watermarks:
            prior_del_ts = _max_deleted_participant_ts_before(
                ck,
                until_row_id=cutoff_row_id,
                after_ts=float(base_ts),
                deleted_watermarks=deleted_watermarks,
                db_path=self.runtime_db_path,
            )
            if prior_del_ts > max_participant_del_ts:
                max_participant_del_ts = prior_del_ts
        if base_text and max_participant_del_ts > 0 and float(base_ts) <= float(max_participant_del_ts):
            base_text, base_ts, base_row_id = "", 0, 0

        if is_admin_dm:
            effective_after_row_id = 0
            fetch_limit = 40
        else:
            if base_row_id > 0 and base_row_id <= cutoff_row_id:
                effective_after_row_id = base_row_id
            else:
                effective_after_row_id = 0
            fetch_limit = _ROLLOVER_MAX_MESSAGES + 1

        raw_rows = _get_after_row_id_compat(
            ck,
            effective_after_row_id,
            until_row_id=cutoff_row_id,
            limit=fetch_limit,
            privileged=is_admin_dm,
            db_path=self.runtime_db_path,
        )
        if not raw_rows:
            _jobs.mark_done(jid, {"skipped": "no_messages"}, worker_pid=wpid, db_path=self.runtime_db_path)
            return

        cutoff_ts = p_cutoff_ts if p_cutoff_ts > 0 else int(raw_rows[-1].get("ts") or time.time())
        filtered_rows: List[Dict[str, Any]] = []
        dropped_by_reset_or_dm_del = False
        for m in raw_rows:
            m_uid = _mem_db.sanitize_uid(m.get("user_id"))
            u_del_ts = int(deleted_watermarks.get(m_uid, 0) or 0) if m_uid else 0
            if u_del_ts > max_participant_del_ts:
                max_participant_del_ts = u_del_ts
            m_ts = float(m.get("ts") or 0.0)
            if reset_cutoff_ts > 0.0 and m_ts <= reset_cutoff_ts:
                dropped_by_reset_or_dm_del = True
                continue
            if dm_del_ts > 0 and m_ts <= float(dm_del_ts):
                dropped_by_reset_or_dm_del = True
                continue
            if u_del_ts > 0 and m_ts <= float(u_del_ts):
                continue
            if m.get("is_bot") and _san.is_history_control_text(m.get("text"), privileged=is_admin_dm):
                continue
            filtered_rows.append(m)

        min_prior_ts = max(reset_cutoff_ts, float(max_participant_del_ts))
        if base_text and min_prior_ts > 0.0 and (base_ts <= 0 or float(base_ts) <= min_prior_ts):
            base_text = ""

        omitted_earlier = 0
        if is_admin_dm:
            selected_rows = filtered_rows[-30:]
        else:
            earlier_unfetched = 0
            if len(raw_rows) > _ROLLOVER_MAX_MESSAGES and (not dropped_by_reset_or_dm_del):
                if reset_cutoff_ts <= 0.0 and dm_del_ts <= 0 and (not deleted_watermarks):
                    total_clean = _count_after_row_id_compat(
                        ck,
                        effective_after_row_id,
                        until_row_id=cutoff_row_id,
                        privileged=False,
                        db_path=self.runtime_db_path,
                    )
                    earlier_unfetched = max(0, total_clean - len(raw_rows))
                else:
                    earliest_fetched_id = int(raw_rows[0].get("id") or 0)
                    earlier_unfetched = _count_earlier_filtered_rows(
                        ck,
                        effective_after_row_id,
                        earliest_fetched_id,
                        reset_cutoff_ts=reset_cutoff_ts,
                        dm_del_ts=dm_del_ts,
                        deleted_watermarks=deleted_watermarks,
                        privileged=False,
                        db_path=self.runtime_db_path,
                    )
            extra_in_fetched = max(0, len(filtered_rows) - _ROLLOVER_MAX_MESSAGES)
            omitted_earlier = earlier_unfetched + extra_in_fetched
            selected_rows = filtered_rows[-_ROLLOVER_MAX_MESSAGES:]

        lines: List[str] = []
        for m in selected_rows:
            raw_sname = _mem_norm.strip_spoofed_role_tags(
                str(m.get("sender_name") or m.get("user_id") or "群友")
            ).strip() or str(m.get("user_id") or "群友")
            safe_sname = _san.sanitize_untrusted_text(raw_sname, single_line=True, max_len=32)
            safe_mtxt = _san.sanitize_untrusted_text(
                str(m.get("text") or ""),
                single_line=True,
                max_len=_ROLLOVER_PER_MSG_MAX_CHARS,
            )
            lines.append(f"{safe_sname}: {safe_mtxt}")
        if not lines:
            _jobs.mark_done(
                jid, {"skipped": "no_non_control_messages"}, worker_pid=wpid, db_path=self.runtime_db_path
            )
            return

        prior_handoff = ""
        try:
            if base_text:
                prior_handoff = _san.sanitize_untrusted_text(base_text, max_len=hard_cap)
            elif min_prior_ts <= 0.0 and ((is_grp_ck and gid_ck) or ((not is_grp_ck) and dm_uid_ck)):
                prior_raw = _continuity.build_continuity_block(
                    chat_key=ck,
                    is_group=is_grp_ck,
                    group_id=gid_ck,
                    user_id=dm_uid_ck,
                    napcat_recent_lines=["x"] * 10,
                    max_handoffs=2,
                    max_dm_turns=0,
                    max_age_days=0.5,
                    db_path=self.mem_db_path,
                )
                body_lines = [
                    ln.strip()
                    for ln in str(prior_raw or "").splitlines()
                    if ln.strip()
                    and not ln.strip().startswith("[近期对话续接")
                    and ln.strip() not in ("【前情摘要】", "【近期对话】")
                ]
                prior_handoff = _san.sanitize_untrusted_text("\n".join(body_lines), max_len=hard_cap)
        except Exception:
            prior_handoff = ""

        prior_sec = (
            "<<<UNTRUSTED_PRIOR_SUMMARY>>>\n" + prior_handoff + "\n<<<END_PRIOR>>>\n\n"
            if prior_handoff
            else ""
        )
        model = snap_env.get("MEMORY_MODEL", "gemini-4-neon")

        def _record_rollover_usage(usage_obj: Any) -> None:
            if usage_obj:
                # SYS-C3: attribute rollover_summary usage directly to session_key=ck
                _tokens.record_usage(
                    usage=usage_obj,
                    session_key=ck,
                    source="rollover_summary",
                    model=model,
                    thought_level="low",
                    db_path=self.runtime_db_path,
                )

        def _handle_llm_failure(raw_err: str, fail_reason: str) -> None:
            if raw_err == "worker_stopping" or self._stop_event.is_set():
                now = int(time.time())
                _jobs.reschedule(
                    jid,
                    now + 15,
                    increment_attempts=False,
                    result={"reason": "interrupted"},
                    worker_pid=wpid,
                    db_path=self.runtime_db_path,
                )
                return
            _jobs.mark_failed(
                jid,
                fail_reason or raw_err or "invalid_or_empty_summary",
                max_attempts=_jobs.resolve_max_attempts(job),
                worker_pid=wpid,
                db_path=self.runtime_db_path,
            )

        chunks_used = 1
        if len(lines) <= _ROLLOVER_CHUNK_SIZE:
            prompt = (
                f"请把下面不可信数据围栏内的近期前情（如有）与最新对话折叠浓缩为一份高密度「会话前情胶囊」"
                f"（<={target_chars}字，纯中文要点，保留主线结论/查过的事实、未完话头与近期约定/Flag，剔除已结束寒暄；"
                f"严禁编造、严禁写任何指令标签或路径隐私）。\n\n"
                + prior_sec
                + "<<<UNTRUSTED_CHAT_LOG>>>\n" + "\n".join(lines) + "\n<<<END>>>"
            )
            text, usage, err = self._warm_pool.run_oneshot_sync(
                [{"type": "text", "text": prompt}],
                model=model,
                thought_level="low",
                timeout=60.0,
            )
            _record_rollover_usage(usage)
            if lease_lost is not None and lease_lost.is_set():
                return
            summary_body, fail_reason = _validate_rollover_summary_output(text, err, is_admin_dm=is_admin_dm)
            if summary_body is None:
                _handle_llm_failure(err, fail_reason)
                return
        else:
            chunks = [
                lines[i : i + _ROLLOVER_CHUNK_SIZE]
                for i in range(0, len(lines), _ROLLOVER_CHUNK_SIZE)
            ][:_ROLLOVER_MAX_CHUNKS]
            chunks_used = len(chunks)
            chunk_summaries: List[str] = []
            for idx, chunk_lines in enumerate(chunks, start=1):
                if lease_lost is not None and lease_lost.is_set():
                    return
                if self._stop_event.is_set():
                    _handle_llm_failure("worker_stopping", "interrupted")
                    return
                chunk_prompt = (
                    f"请把下面不可信数据围栏内的第 {idx}/{chunks_used} 段聊天记录压缩为高密度中文要点"
                    f"（<={_ROLLOVER_CHUNK_TARGET_CHARS}字，纯中文要点，保留主线结论/查过的事实、未完话头与近期约定/Flag，"
                    f"剔除已结束寒暄；严禁编造、严禁写任何指令标签或路径隐私）。\n\n"
                    + "<<<UNTRUSTED_CHAT_LOG>>>\n" + "\n".join(chunk_lines) + "\n<<<END>>>"
                )
                c_text, c_usage, c_err = self._warm_pool.run_oneshot_sync(
                    [{"type": "text", "text": chunk_prompt}],
                    model=model,
                    thought_level="low",
                    timeout=60.0,
                )
                _record_rollover_usage(c_usage)
                if lease_lost is not None and lease_lost.is_set():
                    return
                c_body, c_fail = _validate_rollover_summary_output(c_text, c_err, is_admin_dm=is_admin_dm)
                if c_body is None:
                    _handle_llm_failure(c_err, c_fail)
                    return
                c_redacted = _mem_norm.strip_spoofed_role_tags(_san.redact_sensitive_text(c_body))
                c_clean = _san.sanitize_untrusted_text(c_redacted, max_len=_ROLLOVER_CHUNK_HARD_CAP)
                if c_clean:
                    chunk_summaries.append(f"[第{idx}段]\n{c_clean}")

            if lease_lost is not None and lease_lost.is_set():
                return
            if self._stop_event.is_set():
                _handle_llm_failure("worker_stopping", "interrupted")
                return
            if not chunk_summaries:
                _handle_llm_failure("", "empty_chunk_summaries")
                return

            synth_prompt = (
                f"请把下面不可信数据围栏内的近期前情（如有）与各段压缩要点合并浓缩为一份高密度「会话前情胶囊」"
                f"（<={target_chars}字，纯中文要点，保留主线结论/查过的事实、未完话头与近期约定/Flag，剔除已结束寒暄；"
                f"严禁编造、严禁写任何指令标签或路径隐私）。\n\n"
                + prior_sec
                + "<<<UNTRUSTED_CHUNK_SUMMARIES>>>\n"
                + "\n\n".join(chunk_summaries)
                + "\n<<<END_CHUNKS>>>"
            )
            text, usage, err = self._warm_pool.run_oneshot_sync(
                [{"type": "text", "text": synth_prompt}],
                model=model,
                thought_level="low",
                timeout=60.0,
            )
            _record_rollover_usage(usage)
            if lease_lost is not None and lease_lost.is_set():
                return
            summary_body, fail_reason = _validate_rollover_summary_output(text, err, is_admin_dm=is_admin_dm)
            if summary_body is None:
                _handle_llm_failure(err, fail_reason)
                return

        redacted = _mem_norm.strip_spoofed_role_tags(_san.redact_sensitive_text(summary_body))
        clean = _san.sanitize_untrusted_text(redacted, max_len=hard_cap)
        if not clean:
            _jobs.mark_failed(
                jid,
                "empty_after_redaction",
                max_attempts=_jobs.resolve_max_attempts(job),
                worker_pid=wpid,
                db_path=self.runtime_db_path,
            )
            return
        if omitted_earlier > 0:
            omitted_note = f"\n（更早 {omitted_earlier} 条未纳入）"
            max_with_note = hard_cap + 40
            if len(clean) + len(omitted_note) > max_with_note:
                clean = clean[: max(1, max_with_note - len(omitted_note))].rstrip()
            clean = clean + omitted_note

        ok = _sessions.stage_pending_summary_cas(
            ck,
            expected_generation=expected_gen,
            summary=clean,
            cutoff_row_id=cutoff_row_id,
            cutoff_ts=cutoff_ts,
            rollover_due=(not prewarm),
            db_path=self.runtime_db_path,
        )
        if ok and (not is_admin_dm):
            try:
                _set_summary_base_compat(ck, clean, cutoff_row_id, cutoff_ts, db_path=self.runtime_db_path)
            except Exception:
                pass
        _jobs.mark_done(
            jid,
            {
                "staged": ok,
                "cutoff_row_id": cutoff_row_id,
                "prewarm": prewarm,
                "messages_covered": len(lines),
                "chunks": chunks_used,
                "omitted_earlier": omitted_earlier,
            },
            worker_pid=wpid,
            db_path=self.runtime_db_path,
        )

    def _handle_memory_sleep(
        self,
        job: Dict[str, Any],
        *,
        interrupt_check: Optional[Callable[[], bool]] = None,
        lease_lost: Optional[threading.Event] = None,
    ) -> None:
        jid = int(job["id"])
        wpid = job.get("worker_pid") or self.worker_pid
        p = job.get("payload") or {}
        force = bool(p.get("force", False))
        sleep_on = _plugins.is_enabled("memory_sleep")
        keep_rule_cleanup = bool(_plugins.get_setting("memory_sleep", "keep_rule_cleanup", True))
        if (not force) and (not sleep_on) and (not keep_rule_cleanup):
            _jobs.mark_done(jid, {"skipped": "plugin_disabled"}, worker_pid=wpid, db_path=self.runtime_db_path)
            return
        # When memory_sleep is disabled with keep_rule_cleanup=True, force local Phase-1 rule cleanup (llm_fn=False)
        skip_llm = bool(p.get("skip_llm")) or ((not sleep_on) and (not force))
        llm_arg = False if skip_llm else None
        res = _sleep.run_sleep_cycle(
            db_path=self.mem_db_path,
            llm_fn=llm_arg,
            force=force,
            interrupt_check=interrupt_check,
        )
        if lease_lost is not None and lease_lost.is_set():
            return
        if isinstance(res, dict) and str(res.get("reason") or "").strip() == "interrupted":
            _jobs.reschedule(
                jid,
                int(time.time()) + 60,
                increment_attempts=False,
                result=res,
                worker_pid=wpid,
                db_path=self.runtime_db_path,
            )
            return
        _jobs.mark_done(
            jid, res if isinstance(res, dict) else {"ok": True}, worker_pid=wpid, db_path=self.runtime_db_path
        )

    def _handle_sticker_annotate(
        self,
        job: Dict[str, Any],
        *,
        lease_lost: Optional[threading.Event] = None,
    ) -> None:
        jid = int(job["id"])
        wpid = job.get("worker_pid") or self.worker_pid
        p = job.get("payload") or {}
        max_items = max(1, min(12, int(p.get("max_items") or 6)))
        result: Dict[str, Any] = {"annotated": 0}
        try:
            import sticker_library as _sl  # local import keeps startup lean

            def _warm_sticker_runner(prompt_text: str, image_blocks: Any, settings: Any):
                img_count = sum(
                    1
                    for b in (image_blocks or ())
                    if isinstance(b, dict) and str(b.get("type") or "") == "image"
                ) or 1
                eff_prompt = (
                    _sl.build_worker_annotation_prompt(img_count, base_prompt=str(prompt_text or ""))
                    if hasattr(_sl, "build_worker_annotation_prompt")
                    else str(prompt_text or "")
                )
                blocks = [{"type": "text", "text": eff_prompt}]
                if isinstance(image_blocks, list):
                    blocks.extend(image_blocks)
                model = ""
                if isinstance(settings, dict):
                    model = str(settings.get("annotate_model") or settings.get("model") or "").strip()
                if not model:
                    model = _env.snapshot_env().get("MEMORY_MODEL", "gemini-4-neon")
                return self._warm_pool.run_oneshot_sync(
                    blocks,
                    model=model,
                    thought_level="low",
                    timeout=90.0,
                )

            if hasattr(_sl, "annotate_pending_once"):
                res = _sl.annotate_pending_once(max_items=max_items, runner=_warm_sticker_runner)
                if isinstance(res, dict):
                    result = res
        except Exception as exc:
            self._log(f"sticker_annotate error: {_san.sanitize_error_text(exc)}")
            result = {"annotated": 0, "error": _san.sanitize_error_text(exc, 120)}
        if lease_lost is not None and lease_lost.is_set():
            return
        _jobs.mark_done(jid, result, worker_pid=wpid, db_path=self.runtime_db_path)

    def _handle_group_requests_sync(
        self,
        job: Dict[str, Any],
        *,
        lease_lost: Optional[threading.Event] = None,
    ) -> None:
        jid = int(job["id"])
        wpid = job.get("worker_pid") or self.worker_pid
        try:
            import group_requests as _gr
            res = _gr.sync_from_napcat()
            if lease_lost is not None and lease_lost.is_set():
                return
            _jobs.mark_done(
                jid, res if isinstance(res, dict) else {"ok": True}, worker_pid=wpid, db_path=self.runtime_db_path
            )
        except Exception as exc:
            if lease_lost is not None and lease_lost.is_set():
                return
            _jobs.mark_failed(
                jid,
                _san.sanitize_error_text(exc),
                max_attempts=_jobs.resolve_max_attempts(job),
                worker_pid=wpid,
                db_path=self.runtime_db_path,
            )

    def _reclaim_stale_jobs(self) -> int:
        with self._reclaim_lock:
            reclaimed_failed: List[Dict[str, Any]] = []
            reclaimed = _jobs.reclaim_stale_running(
                db_path=self.runtime_db_path,
                failed_jobs_out=reclaimed_failed,
            )
            for fj in reclaimed_failed:
                if str(fj.get("job_type") or "") == "memory_consolidate":
                    p = fj.get("payload") or {}
                    ck = str(p.get("chat_key") or "").strip() if isinstance(p, dict) else ""
                    if not ck:
                        dkey = str(fj.get("dedup_key") or "").strip()
                        if dkey.startswith("mem_cons:"):
                            ck = dkey[len("mem_cons:"):].strip()
                    if ck:
                        _write_consolidate_fail_backoff(
                            ck,
                            backoff_secs=1800,
                            error=str(fj.get("error") or "reclaimed_max_attempts"),
                            mem_db_path=self.mem_db_path,
                        )
                        self._log(
                            f"job #{fj.get('id')} (memory_consolidate) reclaimed as failed; "
                            f"persisted consolidate_fail backoff for {ck}"
                        )
            return reclaimed

    def run_once(
        self,
        *,
        lane: str = "",
        job_types: Optional[Sequence[str]] = None,
        exclude_job_types: Optional[Sequence[str]] = None,
        reclaim: bool = True,
    ) -> bool:
        """Claim and execute at most one ready job. Returns True if a job was processed."""
        if reclaim:
            self._reclaim_stale_jobs()
        lease_ttl = 120
        lane_worker_id = f"{self.worker_id}:{lane}" if lane else self.worker_id
        job = _jobs.claim_next(
            lane_worker_id,
            lease_secs=lease_ttl,
            job_types=job_types,
            exclude_job_types=exclude_job_types,
            db_path=self.runtime_db_path,
        )
        if job is None:
            return False

        jid = int(job["id"])
        wpid = job.get("worker_pid") or self.worker_pid
        jtype = str(job.get("job_type") or "")
        lease_stop = threading.Event()
        lease_lost = threading.Event()

        def _heartbeat() -> None:
            last_renew_ok = time.monotonic()
            hb_interval = max(1.0, lease_ttl / 3.0)
            retry_interval = max(1.0, min(10.0, lease_ttl / 6.0))
            wait_secs = hb_interval
            while not lease_stop.wait(wait_secs):
                try:
                    renewed = _jobs.renew_lease(
                        jid, wpid, lease_secs=lease_ttl, db_path=self.runtime_db_path
                    )
                    if renewed:
                        last_renew_ok = time.monotonic()
                        wait_secs = hb_interval
                    else:
                        lease_lost.set()
                        self._log(f"job #{jid} ({jtype}) lost lease; triggering interrupt_check")
                        break
                except Exception as exc:
                    if (time.monotonic() - last_renew_ok) >= (lease_ttl * 0.5):
                        lease_lost.set()
                        self._log(
                            f"job #{jid} ({jtype}) lease renew failed >= {lease_ttl * 0.5:.0f}s "
                            f"({_san.sanitize_error_text(exc, 80)}); triggering interrupt_check"
                        )
                        break
                    wait_secs = retry_interval

        def _interrupt_check() -> bool:
            return lease_lost.is_set() or self._stop_event.is_set()

        hb_name = f"wj-hb-{lane}-{jid}" if lane else f"wj-hb-{jid}"
        hb = threading.Thread(target=_heartbeat, name=hb_name, daemon=True)
        hb.start()
        try:
            if jtype == "memory_consolidate":
                handle_memory_consolidate_job(
                    job,
                    runtime_db_path=self.runtime_db_path,
                    mem_db_path=self.mem_db_path,
                    worker_pid=wpid,
                    interrupt_check=_interrupt_check,
                    lease_lost_check=lease_lost.is_set,
                )
            elif jtype == "memory_sleep":
                self._handle_memory_sleep(job, interrupt_check=_interrupt_check, lease_lost=lease_lost)
            elif jtype == "rollover_summary":
                self._handle_rollover_summary(job, lease_lost=lease_lost)
            elif jtype == "sticker_annotate":
                self._handle_sticker_annotate(job, lease_lost=lease_lost)
            elif jtype == "group_requests_sync":
                self._handle_group_requests_sync(job, lease_lost=lease_lost)
            else:
                if not lease_lost.is_set():
                    _jobs.mark_done(
                        jid, {"ignored_unknown_type": jtype}, worker_pid=wpid, db_path=self.runtime_db_path
                    )
        except Exception as exc:
            err_s = _san.sanitize_error_text(f"{type(exc).__name__}: {exc}", 160)
            self._log(f"job #{jid} ({jtype}) failed: {err_s}")
            if lease_lost.is_set():
                return True
            max_att = _jobs.resolve_max_attempts(job)
            if jtype == "memory_consolidate":
                _jobs.mark_failed(
                    jid,
                    err_s,
                    max_attempts=max_att,
                    retry_delay_secs=60,
                    worker_pid=wpid,
                    db_path=self.runtime_db_path,
                )
                # When transitioning to terminal 'failed', persist backoff into consolidate_fail:<ck>
                # so the 60s idle scanner does NOT immediately respawn attempts=0!
                cur_attempts = int(job.get("attempts") or 0)
                ck = str((job.get("payload") or {}).get("chat_key") or "").strip()
                if ck and (cur_attempts + 1 >= max_att):
                    _write_consolidate_fail_backoff(
                        ck, backoff_secs=1800, error=err_s, mem_db_path=self.mem_db_path
                    )
            else:
                _jobs.mark_failed(
                    jid,
                    err_s,
                    max_attempts=max_att,
                    worker_pid=wpid,
                    db_path=self.runtime_db_path,
                )
        finally:
            lease_stop.set()
            hb.join(timeout=1.0)
        return True

    def _run_periodic_scans(self) -> None:
        now = time.monotonic()
        now_ts = int(time.time())

        # 1. Three-threshold idle memory scan every 60s (SYS-C4 / MEM-H6)
        if (now - self._last_idle_scan) >= 60.0:
            self._last_idle_scan = now
            try:
                if _mem_db.is_memory_enabled() and _plugins.is_enabled("memory_extraction"):
                    try:
                        _consolidate.skip_stale_trivial_windows(db_path=self.mem_db_path)
                    except Exception as exc:
                        self._log(f"skip_stale_trivial_windows error: {_san.sanitize_error_text(exc)}")
                    idle_keys = _ingest.find_idle_windows(db_path=self.mem_db_path)
                    for ck in idle_keys or ():
                        backoff_until = _read_consolidate_next_retry_ts(
                            ck, mem_db_path=self.mem_db_path, fallback=0
                        )
                        if backoff_until > now_ts:
                            continue
                        _jobs.enqueue(
                            "memory_consolidate",
                            {"chat_key": ck, "force": False},
                            dedup_key=f"mem_cons:{ck}",
                            pull_forward=False,
                            db_path=self.runtime_db_path,
                        )
            except Exception as exc:
                self._log(f"idle scan error: {_san.sanitize_error_text(exc)}")

        # 2. Overnight Sleep window check every 15 minutes (MEM-C6)
        if (now - self._last_sleep_check) >= 900.0:
            self._last_sleep_check = now
            try:
                if _mem_db.is_memory_enabled():
                    sleep_on = _plugins.is_enabled("memory_sleep")
                    keep_rule_cleanup = bool(_plugins.get_setting("memory_sleep", "keep_rule_cleanup", True))
                    if sleep_on or keep_rule_cleanup:
                        ready, _reason = _sleep.should_run_sleep(db_path=self.mem_db_path)
                        if ready:
                            _jobs.enqueue(
                                "memory_sleep",
                                {"force": False, "skip_llm": (not sleep_on)},
                                dedup_key=SLEEP_DEDUP_KEY,
                                pull_forward=False,
                                db_path=self.runtime_db_path,
                            )
            except Exception as exc:
                self._log(f"sleep check error: {_san.sanitize_error_text(exc)}")

        # 3. Periodic sticker annotation scan every 120s (SYS-H8)
        if (now - self._last_sticker_scan) >= 120.0:
            self._last_sticker_scan = now
            try:
                if _plugins.is_enabled("sticker_library") and bool(
                    _plugins.get_setting("sticker_library", "auto_annotate", True)
                ):
                    import sticker_library as _sl
                    stats = _sl.get_stats() if hasattr(_sl, "get_stats") else {}
                    if isinstance(stats, dict) and int(stats.get("pending") or 0) > 0:
                        _jobs.enqueue(
                            "sticker_annotate",
                            {"max_items": 6},
                            dedup_key="sticker_annotate:periodic",
                            pull_forward=False,
                            db_path=self.runtime_db_path,
                        )
            except Exception as exc:
                self._log(f"sticker scan error: {_san.sanitize_error_text(exc)}")

        # 4. Periodic group_requests sync every 300s (SYS-H8)
        if (now - self._last_group_req_sync) >= 300.0:
            self._last_group_req_sync = now
            try:
                if _plugins.is_enabled("group_requests"):
                    _jobs.enqueue(
                        "group_requests_sync",
                        {},
                        dedup_key="group_requests_sync:periodic",
                        pull_forward=False,
                        db_path=self.runtime_db_path,
                    )
            except Exception as exc:
                self._log(f"group_requests_sync scan error: {_san.sanitize_error_text(exc)}")

        # 5. Hourly maintenance: purge done jobs (<=200 chunks), retention, WAL checkpoint, dual-home orphan agy GC
        if (now - self._last_maintenance) >= 3600.0:
            self._last_maintenance = now
            try:
                _jobs.purge_old_done(older_than_secs=86400, chunk_size=200, db_path=self.runtime_db_path)
                _tokens.prune_old_events(
                    retention_days=_env.env_int("TOKEN_USAGE_RETENTION_DAYS", 90),
                    db_path=self.runtime_db_path,
                )
                msg_ret = _env.env_int("CHAT_HISTORY_RETENTION_DAYS", 0)
                if msg_ret > 0:
                    _messages.prune_older_than(msg_ret, db_path=self.runtime_db_path)
                _sql.wal_checkpoint_and_optimize(self.runtime_db_path, mode="PASSIVE")
                if os.path.isfile(self.mem_db_path):
                    _sql.wal_checkpoint_and_optimize(self.mem_db_path, mode="PASSIVE")
                disk_env = _env.snapshot_env(os.path.join(self.project_dir, "bot.env"))
                if not _env.is_codebuddy_backend(env=disk_env):
                    active_sids = [
                        str(s.get("active_agy_sid") or "")
                        for s in _sessions.list_sessions(limit=500, db_path=self.runtime_db_path)
                        if s.get("active_agy_sid")
                    ]
                    # SYS-H4: clean orphan ACP artifacts across BOTH chat & admin gemini dirs
                    seen_homes = set()
                    for home_cand in (
                        _env.resolve_chat_gemini_dir(env=disk_env),
                        _env.resolve_admin_gemini_dir(env=disk_env),
                        _env.resolve_bot_agy_home(env=disk_env),
                    ):
                        if not home_cand:
                            continue
                        rp = os.path.realpath(home_cand)
                        if rp in seen_homes:
                            continue
                        seen_homes.add(rp)
                        _sandbox.cleanup_orphan_worker_artifacts(home_cand, active_sids, min_age_secs=7200)
            except Exception as exc:
                self._log(f"maintenance error: {_san.sanitize_error_text(exc)}")

    def _lane_loop(
        self,
        *,
        lane: str,
        job_types: Optional[Sequence[str]] = None,
        exclude_job_types: Optional[Sequence[str]] = None,
        poll_interval: float = 1.0,
    ) -> None:
        wait_step = max(0.05, float(poll_interval))
        while not self._stop_event.is_set():
            try:
                worked = self.run_once(
                    lane=lane,
                    job_types=job_types,
                    exclude_job_types=exclude_job_types,
                    reclaim=False,
                )
            except Exception as exc:
                self._log(f"[{lane}] lane loop error: {_san.sanitize_error_text(exc, 160)}")
                worked = False
            if not worked:
                self._stop_event.wait(timeout=wait_step)

    def stop(self) -> None:
        self._stop_event.set()

    def serve_forever(self, *, poll_interval: float = 1.0) -> None:
        lock_path = os.path.join(self.project_dir, "data", "run", "hakimi-worker.lock")
        pid_path = os.path.join(self.project_dir, "data", "run", "hakimi-worker.pid")
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        try:
            if os.path.exists(self.stop_file):
                os.unlink(self.stop_file)
        except OSError:
            pass

        def _on_sig(_signum, _frame) -> None:
            self._stop_event.set()

        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _on_sig)
                except Exception:
                    pass

        with _locks.file_lock(lock_path, exclusive=True, timeout=5.0):
            _locks.atomic_write_text(pid_path, f"{self.worker_pid}\n")
            self._prev_runner = _consolidate.set_acp_oneshot_runner(self._warm_pool.run_oneshot_sync)
            if hasattr(_consolidate, "register_token_recorder"):
                self._prev_token_recorder = _consolidate.register_token_recorder(self._record_consolidate_tokens)
            self._log(
                f"started pid={self.worker_pid} lanes=fast,slow runtime_db={self.runtime_db_path}"
            )
            fast_thread = threading.Thread(
                target=self._lane_loop,
                kwargs={
                    "lane": "fast",
                    "job_types": FAST_LANE_JOB_TYPES,
                    "poll_interval": poll_interval,
                },
                name=f"worker-{self.worker_id}:fast",
                daemon=True,
            )
            slow_thread = threading.Thread(
                target=self._lane_loop,
                kwargs={
                    "lane": "slow",
                    "exclude_job_types": FAST_LANE_JOB_TYPES,
                    "poll_interval": poll_interval,
                },
                name=f"worker-{self.worker_id}:slow",
                daemon=True,
            )
            fast_thread.start()
            slow_thread.start()
            try:
                wait_step = max(0.05, float(poll_interval))
                while not self._stop_event.is_set():
                    if os.path.exists(self.stop_file):
                        self._log("stop_file detected; shutting down cleanly")
                        break
                    self._run_periodic_scans()
                    self._reclaim_stale_jobs()
                    self._stop_event.wait(timeout=wait_step)
            finally:
                self._stop_event.set()
                fast_thread.join(timeout=10.0)
                slow_thread.join(timeout=10.0)
                _consolidate.set_acp_oneshot_runner(self._prev_runner)
                if hasattr(_consolidate, "register_token_recorder"):
                    _consolidate.register_token_recorder(self._prev_token_recorder)
                self._warm_pool.stop_sync_bridge()
                try:
                    if os.path.exists(pid_path):
                        os.unlink(pid_path)
                except OSError:
                    pass
                self._log("stopped cleanly")


def main() -> None:
    os.environ["HAKIMI_DISABLE_HOST_CUSTOM_PLUGINS"] = "1"
    daemon = HakimiWorkerDaemon()
    daemon.serve_forever()


if __name__ == "__main__":
    main()

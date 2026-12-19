"""Layer 1 chat message archive & FTS5 search on ``runtime.db:messages``.

Enforces Pre-L0 redaction via ``hakimi.infra.sanitize.redact_sensitive_text``
and indexed ``ts BETWEEN ? AND ?`` dedup cleanup (zero dependency on ``memory_engine``).
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, Iterable, List, Optional

from hakimi.infra import env as _env
from hakimi.infra import sanitize as _san
from . import runtime_db as _rdb

_NUMERIC_MID_RE = re.compile(r"^-?[0-9]{1,20}$")
_IMG_URL_SPLIT_RE = re.compile(r",\s*(?=https?://)")


def _normalize_image_urls(raw: Any) -> str:
    """Normalize image URL payloads (list, CSV string, single URL, or JSON array) into a JSON array string."""
    if raw is None:
        return ""
    if isinstance(raw, (list, tuple, set)):
        urls = [str(u).strip() for u in raw if str(u or "").strip()]
        return json.dumps(urls, ensure_ascii=False) if urls else ""
    s = str(raw).strip()
    if not s:
        return ""
    if s.startswith("["):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                urls = [str(u).strip() for u in parsed if str(u or "").strip()]
                return json.dumps(urls, ensure_ascii=False) if urls else ""
        except Exception:
            pass
    urls = [u.strip() for u in _IMG_URL_SPLIT_RE.split(s) if u.strip()]
    return json.dumps(urls, ensure_ascii=False) if urls else ""


def _is_admin_dm_chat_key(chat_key: str) -> bool:
    ck = str(chat_key or "").strip()
    if not ck.startswith("dm:"):
        return False
    uid = ck[3:]
    if not uid:
        return False
    try:
        snap = _env.snapshot_env()
        return uid in set(_env.split_csv(snap.get("ADMIN_QQ_IDS", "")))
    except Exception:
        return False


def _hidden_ids(conn: Any, chat_key: str) -> set:
    """Message ids of ``chat_key`` withdrawn on QQ / hidden by the owner (empty when the table is absent)."""
    try:
        return {str(x[0]) for x in conn.execute("SELECT message_id FROM hk_recalled WHERE chat_key = ?", (chat_key,))}
    except Exception:
        return set()


def _fetch_clean_batches(
    conn: Any,
    sql_no_limit: str,
    params: tuple,
    limit: int,
    *,
    privileged: bool,
    max_scan: int = 2000,
) -> List[Dict[str, Any]]:
    """Fetch up to ``limit`` clean rows in batches so polluted historical bot rows never truncate results.

    Messages withdrawn on QQ or hidden by the owner (``hk_recalled``) are skipped as well, so they never
    reach the model's per-turn context either (history lookups already hide them).
    """
    lim = max(1, int(limit))
    batch_sz = max(lim * 2, 40)
    out: List[Dict[str, Any]] = []
    offset = 0
    hidden_by_chat: Dict[str, set] = {}
    while len(out) < lim and offset < max_scan:
        rows = conn.execute(f"{sql_no_limit} LIMIT ? OFFSET ?", (*params, batch_sz, offset)).fetchall()
        if not rows:
            break
        offset += len(rows)
        for r in rows:
            if r["is_bot"] and _san.is_history_control_text(r["text"], privileged=privileged):
                continue
            ck = str(r["chat_key"] or "")
            if ck not in hidden_by_chat:
                hidden_by_chat[ck] = _hidden_ids(conn, ck)
            if hidden_by_chat[ck] and str(r["message_id"] or "") in hidden_by_chat[ck]:
                continue
            out.append(dict(r))
            if len(out) >= lim:
                break
        if len(rows) < batch_sz:
            break
    return out


_SQLITE_INT64_MIN = -(1 << 63)
_SQLITE_INT64_MAX = (1 << 63) - 1


def _clamp_seq_int64(raw: Any) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, float) and (raw != raw or raw in (float("inf"), float("-inf"))):
        return 0
    try:
        v = int(raw)
    except (TypeError, ValueError, OverflowError):
        return 0
    if v < _SQLITE_INT64_MIN or v > _SQLITE_INT64_MAX:
        return 0
    return v


def _sanitize_msg_ts(raw: Any, fallback: Optional[int] = None) -> int:
    now_i = int(time.time()) if fallback is None else int(fallback)
    if raw is None or isinstance(raw, bool):
        return now_i
    try:
        fv = float(raw)
    except (TypeError, ValueError, OverflowError):
        return now_i
    if fv != fv or fv in (float("inf"), float("-inf")):
        return now_i
    if 100_000_000_000 <= fv <= 100_000_000_000_000:
        fv /= 1000.0
    if fv <= 0 or fv > 4_102_444_800:
        return now_i
    iv = int(fv)
    if iv > now_i + 86400:
        return now_i
    return iv


def upsert_messages(
    records: Iterable[Dict[str, Any]],
    *,
    db_path: Optional[str] = None,
    allow_control_bot: bool = False,
) -> int:
    """Batch upsert chat messages with Pre-L0 redaction, bot control-token write gate, and synthetic ``out:%`` dedup."""
    valid: List[Dict[str, Any]] = []
    for r in records or ():
        if not isinstance(r, dict):
            continue
        ck = str(r.get("chat_key") or "").strip()
        mid = str(r.get("message_id") or "").strip()
        if not ck or not mid:
            continue
        if (not allow_control_bot) and r.get("is_bot"):
            raw_t = str(r.get("text") or "").strip()
            if _san.is_history_control_text(raw_t, privileged=_is_admin_dm_chat_key(ck)):
                continue
        valid.append(r)
    if not valid:
        return 0

    sql = (
        "INSERT INTO messages("
        "chat_key, message_id, message_seq, ts, user_id, sender_name, "
        "is_bot, reply_to_id, text, has_image, image_urls, source"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(chat_key, message_id) DO UPDATE SET "
        "message_seq = CASE WHEN excluded.message_seq > 0 THEN excluded.message_seq ELSE messages.message_seq END, "
        "sender_name = CASE WHEN excluded.sender_name != '' THEN excluded.sender_name ELSE messages.sender_name END, "
        "text = CASE WHEN excluded.text != '' THEN excluded.text ELSE messages.text END, "
        "has_image = MAX(messages.has_image, excluded.has_image), "
        "image_urls = CASE WHEN excluded.image_urls != '' THEN excluded.image_urls ELSE messages.image_urls END"
    )
    redacted_texts: List[str] = []
    params = []
    now_i = int(time.time())
    for r in valid:
        txt = _san.redact_sensitive_text(str(r.get("text") or ""))
        redacted_texts.append(txt)
        img_json = _normalize_image_urls(r.get("image_urls"))
        params.append((
            str(r["chat_key"]).strip(),
            str(r["message_id"]).strip(),
            _clamp_seq_int64(r.get("message_seq")),
            _sanitize_msg_ts(r.get("ts"), fallback=now_i),
            str(r.get("user_id") or "").strip(),
            str(r.get("sender_name") or "").strip(),
            1 if r.get("is_bot") else 0,
            str(r.get("reply_to_id") or "").strip(),
            txt,
            1 if (r.get("has_image") or bool(img_json)) else 0,
            img_json,
            str(r.get("source") or "live"),
        ))

    with _rdb.write_tx(db_path) as conn:
        conn.executemany(sql, params)
        for idx, r in enumerate(valid):
            if r.get("is_bot") and _NUMERIC_MID_RE.match(str(r["message_id"])):
                ts_val = int(params[idx][3])
                if ts_val > 0:
                    conn.execute(
                        "DELETE FROM messages WHERE chat_key = ? AND is_bot = 1 "
                        "AND message_id LIKE 'out:%' AND ts BETWEEN ? AND ? AND text = ?",
                        (str(r["chat_key"]).strip(), ts_val - 10, ts_val + 10, redacted_texts[idx]),
                    )
    return len(valid)


def get_recent(
    chat_key: str,
    *,
    limit: int = 30,
    before_id: int = 0,
    after_id: int = 0,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch recent clean messages for ``chat_key`` ordered chronologically (oldest -> newest)."""
    lim = max(1, min(500, int(limit or 30)))
    priv = _is_admin_dm_chat_key(chat_key)
    with _rdb.read_conn(db_path) as conn:
        if after_id > 0:
            return _fetch_clean_batches(
                conn,
                "SELECT * FROM messages WHERE chat_key = ? AND id > ? ORDER BY id ASC",
                (chat_key, int(after_id)),
                lim,
                privileged=priv,
            )
        if before_id > 0:
            rows = _fetch_clean_batches(
                conn,
                "SELECT * FROM messages WHERE chat_key = ? AND id < ? ORDER BY id DESC",
                (chat_key, int(before_id)),
                lim,
                privileged=priv,
            )
        else:
            rows = _fetch_clean_batches(
                conn,
                "SELECT * FROM messages WHERE chat_key = ? ORDER BY ts DESC, id DESC",
                (chat_key,),
                lim,
                privileged=priv,
            )
    rows.reverse()
    return rows


def get_after(
    chat_key: str,
    since_ts: float,
    *,
    limit: int = 501,
    until_ts: Optional[float] = None,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch up to ``limit`` newest clean messages for ``chat_key`` with ``ts >= int(since_ts)``.

    Queries in ``ORDER BY ts DESC, id DESC`` via ``_fetch_clean_batches`` so >500 unread messages
    yield the NEWEST ``limit`` rows (never the oldest), then reverses into chronological order.
    """
    ck = str(chat_key or "").strip()
    if not ck:
        return []
    lim = max(1, min(2000, int(limit or 501)))
    priv = _is_admin_dm_chat_key(ck)
    clauses = ["chat_key = ?", "ts >= ?"]
    params: List[Any] = [ck, int(since_ts or 0)]
    if until_ts is not None:
        clauses.append("ts <= ?")
        params.append(int(until_ts))
    sql = f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY ts DESC, id DESC"
    with _rdb.read_conn(db_path) as conn:
        rows = _fetch_clean_batches(
            conn,
            sql,
            tuple(params),
            lim,
            privileged=priv,
            max_scan=max(2000, lim * 4),
        )
    rows.reverse()
    return rows


def get_after_row_id(
    chat_key: str,
    after_row_id: int,
    *,
    until_row_id: Optional[int] = None,
    limit: int = 241,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch up to ``limit`` newest clean messages with ``id > after_row_id`` (and ``<= until_row_id``).

    Queries in ``ORDER BY id DESC`` via ``_fetch_clean_batches``, then reverses to chronological ``id ASC``.
    """
    ck = str(chat_key or "").strip()
    if not ck:
        return []
    after_id_i = max(0, int(after_row_id or 0))
    until_id_i = int(until_row_id) if (until_row_id is not None and int(until_row_id) > 0) else 0
    if until_id_i > 0 and until_id_i <= after_id_i:
        return []
    lim = max(1, min(2000, int(limit or 241)))
    priv = _is_admin_dm_chat_key(ck)
    clauses = ["chat_key = ?", "id > ?"]
    params: List[Any] = [ck, after_id_i]
    if until_id_i > 0:
        clauses.append("id <= ?")
        params.append(until_id_i)
    sql = f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY id DESC"
    with _rdb.read_conn(db_path) as conn:
        rows = _fetch_clean_batches(
            conn,
            sql,
            tuple(params),
            lim,
            privileged=priv,
            max_scan=max(2000, lim * 4),
        )
    rows.reverse()
    return rows


def count_after_row_id(
    chat_key: str,
    after_row_id: int,
    *,
    until_row_id: Optional[int] = None,
    db_path: Optional[str] = None,
) -> int:
    """Count clean (non-bot-control) rows for ``chat_key`` with ``id > after_row_id`` (and ``<= until_row_id``)."""
    ck = str(chat_key or "").strip()
    if not ck:
        return 0
    after_id_i = max(0, int(after_row_id or 0))
    until_id_i = int(until_row_id) if (until_row_id is not None and int(until_row_id) > 0) else 0
    if until_id_i > 0 and until_id_i <= after_id_i:
        return 0
    priv = _is_admin_dm_chat_key(ck)
    clauses = ["chat_key = ?", "id > ?"]
    params: List[Any] = [ck, after_id_i]
    if until_id_i > 0:
        clauses.append("id <= ?")
        params.append(until_id_i)
    where_sql = " AND ".join(clauses)
    with _rdb.read_conn(db_path) as conn:
        non_bot_row = conn.execute(
            f"SELECT COUNT(*) FROM messages WHERE {where_sql} AND is_bot = 0",
            tuple(params),
        ).fetchone()
        total = int(non_bot_row[0] or 0) if non_bot_row else 0
        bot_rows = conn.execute(
            f"SELECT text FROM messages WHERE {where_sql} AND is_bot != 0",
            tuple(params),
        ).fetchall()
        for r in bot_rows:
            if not _san.is_history_control_text(r["text"], privileged=priv):
                total += 1
    return total


def get_recent_images(
    chat_key: str,
    *,
    since_ts: float,
    until_ts: Optional[float] = None,
    reset_cutoff_ts: float = 0.0,
    limit: int = 20,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch recent image-bearing rows for ``chat_key`` in chronological order, respecting reset & until bounds."""
    ck = str(chat_key or "").strip()
    if not ck:
        return []
    lim = max(1, min(200, int(limit or 20)))
    priv = _is_admin_dm_chat_key(ck)
    clauses = ["chat_key = ?", "has_image = 1", "ts >= ?"]
    params: List[Any] = [ck, int(since_ts or 0)]
    if reset_cutoff_ts and float(reset_cutoff_ts) > 0.0:
        clauses.append("ts > ?")
        params.append(float(reset_cutoff_ts))
    if until_ts is not None:
        clauses.append("ts <= ?")
        params.append(int(until_ts))
    sql = f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY ts DESC, id DESC"
    with _rdb.read_conn(db_path) as conn:
        rows = _fetch_clean_batches(
            conn,
            sql,
            tuple(params),
            lim,
            privileged=priv,
            max_scan=max(2000, lim * 4),
        )
    rows.reverse()
    return rows


def get_recent_forwards(
    chat_key: str,
    *,
    user_ids: Iterable[str],
    since_ts: float,
    until_ts: Optional[float] = None,
    reset_cutoff_ts: float = 0.0,
    limit: int = 10,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch recent merged-forward rows from ``user_ids`` in chronological order using ``idx_msg_chat_user``."""
    ck = str(chat_key or "").strip()
    if not ck:
        return []
    uids = list(dict.fromkeys(str(u).strip() for u in (user_ids or ()) if str(u or "").strip()))[:400]
    if not uids:
        return []
    lim = max(1, min(100, int(limit or 10)))
    priv = _is_admin_dm_chat_key(ck)
    ph = ",".join("?" for _ in uids)
    clauses = ["chat_key = ?", f"user_id IN ({ph})", "ts >= ?"]
    params: List[Any] = [ck, *uids, int(since_ts or 0)]
    if reset_cutoff_ts and float(reset_cutoff_ts) > 0.0:
        clauses.append("ts > ?")
        params.append(float(reset_cutoff_ts))
    if until_ts is not None:
        clauses.append("ts <= ?")
        params.append(int(until_ts))
    clauses.append("text LIKE '%[合并转发]%'")
    sql = f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY ts DESC, id DESC"
    with _rdb.read_conn(db_path) as conn:
        rows = _fetch_clean_batches(
            conn,
            sql,
            tuple(params),
            lim,
            privileged=priv,
            max_scan=max(2000, lim * 4),
        )
    rows.reverse()
    return rows


def search_fts(
    chat_key: str,
    query: str,
    *,
    limit: int = 20,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fast FTS5 search scoped strictly to ``chat_key`` (falls back to bounded LIKE), filtering polluted bot rows."""
    q = str(query or "").strip()
    if not chat_key or not q:
        return []
    lim = max(1, min(100, int(limit or 20)))
    priv = _is_admin_dm_chat_key(chat_key)
    tokens = [re.sub(r'["\'*():^]', "", t) for t in q.split() if t.strip()]
    fts_expr = " ".join(f'"{t}"' for t in tokens if t)
    with _rdb.read_conn(db_path) as conn:
        if fts_expr:
            try:
                rows = _fetch_clean_batches(
                    conn,
                    "SELECT m.* FROM messages_fts f "
                    "JOIN messages m ON m.id = f.rowid "
                    "WHERE messages_fts MATCH ? AND m.chat_key = ? "
                    "ORDER BY m.ts DESC, m.id DESC",
                    (fts_expr, chat_key),
                    lim,
                    privileged=priv,
                )
                if rows:
                    rows.reverse()
                    return rows
            except Exception:
                pass
        rows = _fetch_clean_batches(
            conn,
            "SELECT * FROM messages WHERE chat_key = ? AND text LIKE ? "
            "ORDER BY ts DESC, id DESC",
            (chat_key, f"%{q}%"),
            lim,
            privileged=priv,
        )
    rows.reverse()
    return rows


def get_by_message_id(
    chat_key: str,
    message_id: str,
    *,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fast indexed lookup of a single archived message strictly scoped to ``chat_key``."""
    ck = str(chat_key or "").strip()
    mid = str(message_id or "").strip()
    if not ck or not mid:
        return None
    priv = _is_admin_dm_chat_key(ck)
    with _rdb.read_conn(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM messages WHERE chat_key = ? AND message_id = ? LIMIT 1",
            (ck, mid),
        ).fetchone()
        hidden = _hidden_ids(conn, ck) if row is not None else set()
    if row is None or mid in hidden:
        return None
    if row["is_bot"] and _san.is_history_control_text(row["text"], privileged=priv):
        return None
    return dict(row)


def get_latest_row_id(chat_key: str, *, db_path: Optional[str] = None) -> int:
    with _rdb.read_conn(db_path) as conn:
        row = conn.execute("SELECT MAX(id) FROM messages WHERE chat_key = ?", (chat_key,)).fetchone()
        return int(row[0] or 0) if row else 0


def prune_older_than(retention_days: int, *, chunk_size: int = 500, db_path: Optional[str] = None) -> int:
    days = int(retention_days or 0)
    if days <= 0:
        return 0
    step = max(1, int(chunk_size))
    cutoff = int(time.time()) - days * 86400
    total = 0
    while True:
        with _rdb.write_tx(db_path) as conn:
            cur = conn.execute(
                "DELETE FROM messages WHERE id IN (SELECT id FROM messages WHERE ts < ? LIMIT ?)",
                (cutoff, step),
            )
            n = max(0, int(cur.rowcount or 0))
            total += n
            if n < step:
                break
    return total

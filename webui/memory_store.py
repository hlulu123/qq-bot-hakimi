"""SQLite v2 User & Group Memory Store for QQ Bot「哈基米」Web UI (Python 3.9 stdlib only).

Extracted from `webui/stores.py` for modularity; all public & test-used symbols
are re-exported by `webui.stores` for 100% backwards compatibility.
"""

from __future__ import annotations

import datetime
import hashlib
import inspect
import json
import os
import re
import sys
import threading
import time

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import bot_env  # noqa: E402
import bot_plugins  # noqa: E402
from hakimi.infra import env as _infra_env  # noqa: E402
from hakimi.infra.sanitize import redact_sensitive_text  # noqa: E402
from memory_engine import firewall as _mem_firewall  # noqa: E402
from memory_engine import ledger as _mem_ledger  # noqa: E402
from memory_engine import normalize as _mem_normalize  # noqa: E402
import user_memory  # noqa: E402

from .config_schema import ARCH_SYNC_ENV_KEYS, NotFoundError, SensitiveMemoryError, StoreError

BOT_ENV_PATH = (
    os.path.abspath(os.path.expanduser(os.environ.get("BOT_ENV_FILE", "").strip()))
    if os.environ.get("BOT_ENV_FILE", "").strip()
    else os.path.join(PROJECT_DIR, "bot.env")
)

_USER_MEMORY_KINDS = frozenset({"stable", "episodic", "joke"})
_VALID_DISCLOSURE_POLICIES = frozenset({"normal", "implicit_only", "on_request_only", "never"})
_DATE_YMD_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T\s].*)?$")

_sleep_running_lock = threading.Lock()
_sleep_in_progress = False

# Registered by webui.stores on import so test monkeypatches on
# `webui.stores._get_memory_db_path` / `webui.stores.parse_bot_env` propagate seamlessly.
_stores_mod = None


def _split_csv(raw):
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


def _bool_flag(val, default=False):
    if val is None:
        return default
    return str(val).strip().lower() not in ("", "0", "false", "no", "off")


def _get_stores_mod():
    if _stores_mod is not None:
        return _stores_mod
    pkg = __package__ or "webui"
    return sys.modules.get(f"{pkg}.stores") or sys.modules.get("webui.stores")


def _resolve_parse_bot_env():
    mod = _get_stores_mod()
    if mod is not None and hasattr(mod, "parse_bot_env"):
        return mod.parse_bot_env()
    return bot_env.parse_file(BOT_ENV_PATH)


def _resolve_memory_db_path(env=None):
    mod = _get_stores_mod()
    if mod is not None and hasattr(mod, "_get_memory_db_path"):
        return mod._get_memory_db_path(env)
    if env is None:
        env = _resolve_parse_bot_env()
    raw = (env.get("MEMORY_DB_PATH") or "").strip() if isinstance(env, dict) else ""
    if not raw:
        raw = (user_memory.get_db_path() or "").strip()
    if not raw:
        return os.path.join(PROJECT_DIR, "data", "memory.db")
    if raw == ":memory:" or raw.startswith("file:"):
        return raw
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        return os.path.abspath(os.path.join(PROJECT_DIR, expanded))
    return expanded


def _norm_mem_text(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _scope_active_memories(conn, scope, uid=""):
    sql = "SELECT * FROM memories WHERE scope = ? AND status = 'active'"
    params = (scope,)
    if uid:
        sql += " AND owner_uid = ?"
        params += (uid,)
    return conn.execute(
        sql + " ORDER BY importance DESC, proof_count DESC, updated_at DESC, id",
        params,
    ).fetchall()


def _row_col(row, key, default=""):
    try:
        if hasattr(row, "keys") and key not in row.keys():
            return default
        val = row[key]
        return default if val is None else val
    except Exception:
        return default


def _memory_revision(profile, memories):
    profile_fields = ("nicknames_json", "summary", "relationship")
    memory_fields = ("id", "text", "kind", "category", "fact_key", "importance",
                     "occurred_at", "keywords_json", "disclosure_policy")
    profile_data = [profile[field] for field in profile_fields] if profile else ["[]", "", ""]
    memory_data = sorted(
        tuple(
            _row_col(row, field, "normal" if field == "disclosure_policy" else "")
            for field in memory_fields
        )
        for row in memories
    )
    encoded = user_memory.db.json_dumps_compact([profile_data, memory_data]).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _check_memory_revision(conn, expected, scope, profile_key, uid=""):
    if expected is None:
        return
    profile = conn.execute(
        "SELECT * FROM profiles WHERE profile_key = ?", (profile_key,),
    ).fetchone()
    if expected != _memory_revision(profile, _scope_active_memories(conn, scope, uid)):
        raise StoreError("记忆档案已更新。请保留本次修改，重新载入最新档案后再保存。", status_code=409)


def _clean_nicknames(value):
    if not isinstance(value, list):
        return None
    names = (str(item).strip() for item in value if item is not None)
    return list(dict.fromkeys(name for name in names if name))[-10:]


def _normalize_date_input(raw):
    if raw is None or isinstance(raw, bool):
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    m = _DATE_YMD_RE.match(s)
    if m:
        try:
            dt = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            return ""
    return user_memory.db.ts_to_date(s)


def _normalize_keywords_input(raw_keywords, fallback_text="", limit=12):
    items = []
    if isinstance(raw_keywords, str):
        items = [p.strip() for p in re.split(r"[,，、;\s]+", raw_keywords) if p.strip()]
    elif isinstance(raw_keywords, (list, tuple, set)):
        items = [str(x).strip() for x in raw_keywords if str(x).strip()]

    out = []
    seen = set()
    for kw in items:
        clean = re.sub(r"\s+", " ", kw).strip()[:24]
        if not clean:
            continue
        low = clean.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(clean)
        if len(out) >= limit:
            break

    if not out and fallback_text:
        for kw in user_memory.tokenizer.auto_keywords(fallback_text, max_keywords=8):
            clean = str(kw).strip()[:24]
            if not clean:
                continue
            low = clean.lower()
            if low not in seen:
                seen.add(low)
                out.append(clean)
                if len(out) >= limit:
                    break
    return out


def _append_mem_history(history_json, entry, max_entries=50):
    hist = user_memory.db.json_loads_safe(history_json, [])
    if not isinstance(hist, list):
        hist = []
    hist.append(entry)
    if len(hist) > max_entries:
        hist = hist[-max_entries:]
    return user_memory.db.json_dumps_compact(hist)


def _extract_conflict_info(history_json):
    """Return (partner_id, reason, flagged_ts) from latest conflict_flagged history entry."""
    hist = user_memory.db.json_loads_safe(history_json, [])
    if not isinstance(hist, list):
        return "", "", 0
    for entry in reversed(hist):
        if isinstance(entry, dict) and str(entry.get("action") or "") == "conflict_flagged":
            pid = str(entry.get("partner_id") or "").strip()
            reason = str(entry.get("reason") or "").strip()
            ts = int(user_memory.db.parse_ts(entry.get("ts"), 0) or 0)
            return pid, reason, ts
    return "", "", 0


def _count_conflict_pairs(conn):
    rows = conn.execute(
        "SELECT id, history_json FROM memories WHERE status = 'conflict_pending'"
    ).fetchall()
    seen_pairs = set()
    count = 0
    for row in rows:
        mid = str(row["id"] or "").strip()
        if not mid:
            continue
        pid, _, _ = _extract_conflict_info(row["history_json"])
        if pid and pid != mid:
            pair_key = tuple(sorted((mid, pid)))
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)
        count += 1
    return count


def _sync_live_memory_runtime_config(env):
    if not isinstance(env, dict):
        return
    for k, v in env.items():
        ks = str(k or "").strip()
        if ks == "USER_MEMORY_ENABLED" or ks.startswith("MEMORY_"):
            os.environ[ks] = str(v if v is not None else "")
    for _arch_key in ARCH_SYNC_ENV_KEYS:
        if _arch_key in env:
            os.environ[_arch_key] = str(env.get(_arch_key) or "")
        else:
            os.environ.pop(_arch_key, None)
    if "USER_MEMORY_ENABLED" in env:
        user_memory.MEMORY_ENABLED = _bool_flag(env.get("USER_MEMORY_ENABLED", "1"), True)
    else:
        user_memory.MEMORY_ENABLED = user_memory.db.is_memory_enabled()
    model = (env.get("MEMORY_MODEL") or "").strip()
    effort = (env.get("MEMORY_EFFORT") or "").strip()
    if model:
        user_memory.MEMORY_MODEL = model
        user_memory.consolidate.MEMORY_MODEL = model
    if effort:
        user_memory.MEMORY_EFFORT = effort
        user_memory.consolidate.MEMORY_EFFORT = effort


def _table_has_column(conn, table_name, col_name):
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        for r in rows:
            name = r["name"] if hasattr(r, "keys") else r[1]
            if str(name) == col_name:
                return True
    except Exception:
        return False
    return False


def _user_exists_in_db(conn, uid):
    row = conn.execute(
        "SELECT 1 FROM profiles WHERE profile_key IN (?, ?) LIMIT 1",
        (f"user_public:{uid}", f"dm:{uid}"),
    ).fetchone()
    if row is not None:
        return True
    row = conn.execute(
        "SELECT 1 FROM memories WHERE (owner_uid = ? OR scope = ?) "
        "AND status NOT IN ('wiki_candidate', 'wiki_archived') LIMIT 1",
        (uid, f"dm:{uid}"),
    ).fetchone()
    if row is not None:
        return True
    row = conn.execute(
        "SELECT 1 FROM raw_messages "
        "WHERE (sender_uid = ? AND distilled = 0) OR chat_key = ? LIMIT 1",
        (uid, f"dm:{uid}"),
    ).fetchone()
    return row is not None


def _format_memory_item(row):
    db = user_memory.db
    kws = [
        str(k).strip()
        for k in db.json_loads_safe(row["keywords_json"], [])
        if str(k).strip()
    ]
    occ = str(row["occurred_at"] or "").strip()
    upd_ts = int(row["updated_at"] or 0)
    upd = db.ts_to_date(upd_ts) or occ
    return {
        "id": str(row["id"] or ""),
        "text": str(row["text"] or ""),
        "category": str(row["category"] or "其他"),
        "kind": str(row["kind"] or "stable"),
        "fact_key": str(row["fact_key"] or ""),
        "proof_count": int(row["proof_count"] or 1),
        "importance": int(row["importance"] or 3),
        "occurred_at": occ,
        "status": str(row["status"] or "active"),
        "keywords": kws,
        "disclosure_policy": str(_row_col(row, "disclosure_policy", "normal") or "normal"),
        "evidence_origin": str(_row_col(row, "evidence_origin", "") or ""),
        "updated_at": upd,
    }


def _format_archived_item(row):
    db = user_memory.db
    scope = str(row["scope"] or "")
    if scope == "user_public":
        scope_label = "public"
    elif scope.startswith("dm:"):
        scope_label = "dm"
    elif scope.startswith("group:"):
        scope_label = "group"
    else:
        scope_label = scope
    kws = [
        str(k).strip()
        for k in db.json_loads_safe(row["keywords_json"], [])
        if str(k).strip()
    ]
    occ = str(row["occurred_at"] or "").strip()
    upd_ts = int(row["updated_at"] or 0)
    return {
        "id": str(row["id"] or ""),
        "scope": scope,
        "scope_label": scope_label,
        "kind": str(row["kind"] or "stable"),
        "category": str(row["category"] or "其他"),
        "fact_key": str(row["fact_key"] or ""),
        "text": str(row["text"] or ""),
        "proof_count": int(row["proof_count"] or 1),
        "importance": int(row["importance"] or 3),
        "occurred_at": occ,
        "status": str(row["status"] or "archived"),
        "ended_at": db.ts_to_date(row["ended_at"]),
        "superseded_by": str(row["superseded_by"] or ""),
        "keywords": kws,
        "disclosure_policy": str(_row_col(row, "disclosure_policy", "normal") or "normal"),
        "evidence_origin": str(_row_col(row, "evidence_origin", "") or ""),
        "updated_at": db.now_str(upd_ts) or occ,
    }


def _scan_sensitive_texts(checks):
    """Validate `(field, text)` pairs against `user_memory.SENSITIVE_MEMORY_RE`."""
    matches = []
    for field, text in checks:
        s = str(text or "")
        if not s:
            continue
        for m in user_memory.SENSITIVE_MEMORY_RE.finditer(s):
            matches.append({
                "field": field,
                "text": s[:120],
                "matched": m.group(0),
            })
    return matches


def _check_polluted_profile(profile, label="profile"):
    """Reject control tokens (NO_REPLY/FOLLOW_REPEAT/[SILENT]), CoT leaks, or upstream errors on memory write."""
    if not isinstance(profile, dict):
        return
    qg = user_memory.quality_gate
    for field in ("summary", "relationship"):
        val = str(profile.get(field) or "").strip()
        if val and qg.is_polluted_memory_field(val):
            raise StoreError(f"{label}.{field} 包含系统控制词、思维链标签或上游错误报文，禁止写入记忆库")
    for bucket in ("facts", "inside_jokes"):
        for idx, item in enumerate(profile.get(bucket) or []):
            txt = str(item.get("text") if isinstance(item, dict) else item or "").strip()
            if txt and qg.is_polluted_memory_field(txt):
                raise StoreError(f"{label}.{bucket}[{idx}] 包含系统控制词、思维链标签或上游错误报文，禁止写入记忆库")
    for list_field in ("keywords", "public_nicknames"):
        for idx, val in enumerate(profile.get(list_field) or []):
            txt = str(val or "").strip()
            if txt and qg.is_polluted_memory_field(txt):
                raise StoreError(f"{label}.{list_field}[{idx}] 包含系统控制词、思维链标签或上游错误报文，禁止写入记忆库")


def _check_polluted_group_payload(summary, items):
    qg = user_memory.quality_gate
    if summary and qg.is_polluted_memory_field(summary):
        raise StoreError("group_memory.summary 包含系统控制词、思维链标签或上游错误报文，禁止写入记忆库")
    for idx, item in enumerate(items or []):
        txt = str(item.get("text") if isinstance(item, dict) else item or "").strip()
        if txt and qg.is_polluted_memory_field(txt):
            raise StoreError(f"group_memory.items[{idx}] 包含系统控制词、思维链标签或上游错误报文，禁止写入记忆库")


def _scan_sensitive_profile(profile):
    """Validate public_profile text fields against user_memory.SENSITIVE_MEMORY_RE."""
    if not isinstance(profile, dict):
        return []
    checks = [
        ("public_profile.summary", profile.get("summary", "")),
        ("public_profile.relationship", profile.get("relationship", "")),
    ]
    for bucket in ("facts", "inside_jokes"):
        for idx, item in enumerate(profile.get(bucket) or []):
            if isinstance(item, dict):
                checks.append((f"public_profile.{bucket}[{idx}]", item.get("text", "")))
                if item.get("category"):
                    checks.append((f"public_profile.{bucket}[{idx}].category", item.get("category", "")))
                if item.get("fact_key"):
                    checks.append((f"public_profile.{bucket}[{idx}].fact_key", item.get("fact_key", "")))
                raw_kws = item.get("keywords")
                if isinstance(raw_kws, (list, tuple)):
                    for kw in raw_kws:
                        checks.append((f"public_profile.{bucket}[{idx}].keywords", kw))
                elif isinstance(raw_kws, str) and raw_kws:
                    checks.append((f"public_profile.{bucket}[{idx}].keywords", raw_kws))
            else:
                checks.append((f"public_profile.{bucket}[{idx}]", str(item)))
    return _scan_sensitive_texts(checks)


def _scan_sensitive_group_payload(summary, items):
    """Validate group memory summary and items against user_memory.SENSITIVE_MEMORY_RE."""
    checks = [("group_memory.summary", summary)]
    for idx, item in enumerate(items or []):
        if isinstance(item, dict):
            checks.append((f"group_memory.items[{idx}]", item.get("text", "")))
            if item.get("category"):
                checks.append((f"group_memory.items[{idx}].category", item.get("category", "")))
            if item.get("fact_key"):
                checks.append((f"group_memory.items[{idx}].fact_key", item.get("fact_key", "")))
            raw_kws = item.get("keywords")
            if isinstance(raw_kws, (list, tuple)):
                for kw in raw_kws:
                    checks.append((f"group_memory.items[{idx}].keywords", kw))
            elif isinstance(raw_kws, str) and raw_kws:
                checks.append((f"group_memory.items[{idx}].keywords", raw_kws))
        else:
            checks.append((f"group_memory.items[{idx}]", str(item)))
    return _scan_sensitive_texts(checks)


def _clean_v2_item_input(item, is_joke=False, is_group=False):
    if isinstance(item, str):
        text = item.strip()[:160]
        if not text:
            return None
        return {
            "id": "",
            "text": text,
            "category": "群事件" if is_group else ("梗" if is_joke else "其他"),
            "has_category": False,
            "kind": "group_event" if is_group else ("joke" if is_joke else "stable"),
            "has_kind": False,
            "fact_key": "",
            "has_fact_key": False,
            "importance": 3,
            "has_importance": False,
            "occurred_at": "",
            "has_occurred_at": False,
            "keywords": [],
            "has_keywords": False,
            "disclosure_policy": "normal",
            "has_disclosure_policy": False,
            "is_joke": bool(is_joke),
        }

    if not isinstance(item, dict):
        return None

    text = str(item.get("text") or "").strip()[:160]
    if not text:
        return None

    mem_id = str(item.get("id") or "").strip()[:64]

    has_category = "category" in item and item.get("category") is not None
    raw_cat = str(item.get("category") or "").strip()[:16]
    default_cat = "群事件" if is_group else ("梗" if is_joke else "其他")
    category = raw_cat or default_cat
    if not raw_cat:
        has_category = False

    has_kind = False
    kind = "group_event" if is_group else ("joke" if is_joke else "stable")
    if not is_group and "kind" in item and item.get("kind") is not None:
        cand_kind = str(item.get("kind") or "").strip().lower()
        if cand_kind in _USER_MEMORY_KINDS:
            kind = cand_kind
            has_kind = True

    has_fact_key = "fact_key" in item and item.get("fact_key") is not None
    raw_fk = str(item.get("fact_key") or "").strip() if has_fact_key else ""

    has_importance = False
    importance = 3
    if "importance" in item and item.get("importance") is not None and str(item.get("importance")).strip() != "":
        try:
            imp_val = int(item.get("importance"))
            importance = max(1, min(5, imp_val))
            has_importance = True
        except (TypeError, ValueError):
            pass

    has_occurred_at = "occurred_at" in item and item.get("occurred_at") is not None
    occurred_at = _normalize_date_input(item.get("occurred_at")) if has_occurred_at else ""

    has_keywords = "keywords" in item and item.get("keywords") is not None
    raw_keywords = item.get("keywords") if has_keywords else []

    has_disclosure_policy = False
    disclosure_policy = "normal"
    if "disclosure_policy" in item and item.get("disclosure_policy") is not None:
        cand_dp = str(item.get("disclosure_policy") or "").strip().lower()
        if cand_dp in _VALID_DISCLOSURE_POLICIES:
            disclosure_policy = cand_dp
            has_disclosure_policy = True

    return {
        "id": mem_id,
        "text": text,
        "category": category,
        "has_category": has_category,
        "kind": kind,
        "has_kind": has_kind,
        "fact_key": raw_fk,
        "has_fact_key": has_fact_key,
        "importance": importance,
        "has_importance": has_importance,
        "occurred_at": occurred_at,
        "has_occurred_at": has_occurred_at,
        "keywords": raw_keywords,
        "has_keywords": has_keywords,
        "disclosure_policy": disclosure_policy,
        "has_disclosure_policy": has_disclosure_policy,
        "is_joke": bool(is_joke),
    }


def _redact_v2_item(item):
    """Apply Pre-L0 credential/secret redaction in-place on a cleaned v2 item dict."""
    if not isinstance(item, dict):
        return item
    out = dict(item)
    out["text"] = redact_sensitive_text(out.get("text") or "").strip()[:160]
    if out.get("category"):
        out["category"] = redact_sensitive_text(out["category"]).strip()[:16] or out["category"]
    if out.get("fact_key"):
        out["fact_key"] = redact_sensitive_text(out["fact_key"]).strip()
    kws = out.get("keywords")
    if isinstance(kws, str):
        out["keywords"] = redact_sensitive_text(kws)
    elif isinstance(kws, (list, tuple)):
        out["keywords"] = [redact_sensitive_text(str(k)) for k in kws]
    return out


def _redact_profile_input(profile):
    """Force Pre-L0 redaction on all profile fields (covers DM redaction bypass)."""
    if not isinstance(profile, dict):
        return profile
    out = dict(profile)
    out["summary"] = redact_sensitive_text(out.get("summary") or "").strip()[:300]
    out["relationship"] = redact_sensitive_text(out.get("relationship") or "").strip()[:80]
    out["facts"] = [_redact_v2_item(it) for it in (out.get("facts") or [])]
    out["inside_jokes"] = [_redact_v2_item(it) for it in (out.get("inside_jokes") or [])]
    return out


def _redact_nicknames(names):
    if names is None:
        return None
    cleaned = [redact_sensitive_text(str(n)).strip() for n in names if str(n or "").strip()]
    return list(dict.fromkeys(n for n in cleaned if n))[-10:]


def _clean_profile_input(raw_profile):
    out = user_memory._empty_profile()
    if not isinstance(raw_profile, dict):
        return out

    out["summary"] = str(raw_profile.get("summary") or "").strip()[:300]
    out["relationship"] = str(raw_profile.get("relationship") or "").strip()[:80]

    facts = []
    seen_f_ids = set()
    seen_f_texts = set()
    for item in raw_profile.get("facts") or []:
        cleaned = _clean_v2_item_input(item, is_joke=False, is_group=False)
        if not cleaned:
            continue
        norm_t = _norm_mem_text(cleaned["text"])
        if cleaned["id"]:
            if cleaned["id"] in seen_f_ids:
                continue
            seen_f_ids.add(cleaned["id"])
        elif norm_t in seen_f_texts:
            continue
        seen_f_texts.add(norm_t)
        facts.append(cleaned)
    out["facts"] = facts

    jokes = []
    seen_j_ids = set()
    seen_j_texts = set()
    for item in raw_profile.get("inside_jokes") or []:
        cleaned = _clean_v2_item_input(item, is_joke=True, is_group=False)
        if not cleaned:
            continue
        norm_t = _norm_mem_text(cleaned["text"])
        if cleaned["id"]:
            if cleaned["id"] in seen_j_ids or cleaned["id"] in seen_f_ids:
                continue
            seen_j_ids.add(cleaned["id"])
        elif norm_t in seen_j_texts:
            continue
        seen_j_texts.add(norm_t)
        jokes.append(cleaned)
    out["inside_jokes"] = jokes
    return out


def _normalize_sensitive_matches(matches, *, field="text", fallback_text=""):
    """Normalize sensitive match items into `[{'field': ..., 'matched': str(m), ...}]` dicts."""
    out = []
    seen = set()
    snippet = str(fallback_text or "")[:120]
    for item in (matches or ()):
        if isinstance(item, dict):
            matched_val = str(item.get("matched") or "").strip()
            if not matched_val:
                continue
            f = str(item.get("field") or field or "text")
            key = (f, matched_val.lower())
            if key in seen:
                continue
            seen.add(key)
            entry = dict(item)
            entry["field"] = f
            entry["matched"] = matched_val
            if snippet and "text" not in entry:
                entry["text"] = snippet
            out.append(entry)
        else:
            matched_val = str(item or "").strip()
            if not matched_val:
                continue
            key = (field, matched_val.lower())
            if key in seen:
                continue
            seen.add(key)
            entry = {"field": field, "matched": matched_val}
            if snippet:
                entry["text"] = snippet
            out.append(entry)
    return out


def _raise_for_ledger_reject(reason, text=""):
    r = str(reason or "rejected").strip()
    if r == "sensitive_content" or "sensitive" in r:
        matches = user_memory.quality_gate.find_sensitive_matches(str(text or ""))
        if matches:
            raise SensitiveMemoryError(
                _normalize_sensitive_matches(matches, field="text", fallback_text=text)
            )
        if r == "sensitive_content":
            fallback = str(text or "").strip()[:32] or "sensitive"
            raise SensitiveMemoryError(
                _normalize_sensitive_matches([fallback], field="text", fallback_text=text)
            )
    if r in ("polluted_content", "polluted_control_or_error") or "polluted" in r:
        raise StoreError("记忆内容包含内部控制词或上游错误文本，禁止写入长期记忆", status_code=400)
    if "tombstone" in r:
        raise StoreError(
            "该记忆命中防复活墓碑（曾被标记为错误声明），如需重新添加请先在墓碑管理中移除对应墓碑",
            status_code=409,
        )
    if r.startswith("low_quality"):
        raise StoreError(
            f"记忆内容未通过质量门禁（{r}）：请避免过短、无意义水话、重复刷屏或提示词注入文本",
            status_code=400,
        )
    raise StoreError(f"写入记忆失败：{r}", status_code=400)


def _raise_for_ledger_error(res, *, text="", default_msg="写入记忆失败"):
    """Translate a Single Write Gate failure dict into the exact WebUI StoreError subclass & status code."""
    err = str((res or {}).get("error") or (res or {}).get("reason") or "rejected").strip()
    detail = str((res or {}).get("detail") or "").strip()
    raw_code = (res or {}).get("status_code")
    try:
        code = int(raw_code) if raw_code is not None else 0
    except (TypeError, ValueError):
        code = 0

    if err == "sensitive_content" or "sensitive" in err:
        matches = user_memory.quality_gate.find_sensitive_matches(str(text or ""))
        if matches:
            raise SensitiveMemoryError(
                _normalize_sensitive_matches(matches, field="text", fallback_text=text)
            )
        fallback = detail or str(text or "").strip()[:32] or "sensitive"
        raise SensitiveMemoryError(
            _normalize_sensitive_matches([fallback], field="text", fallback_text=text)
        )

    if err == "tombstone_blocked" or "tombstone" in err:
        raise StoreError(
            detail
            or "该记忆命中防复活墓碑（曾被标记为错误声明），如需重新添加请先在墓碑管理中移除对应墓碑",
            status_code=code or 409,
        )

    if err in ("polluted_content", "polluted_control_or_error") or "polluted" in err:
        raise StoreError(
            detail or "记忆内容包含内部控制词或上游错误文本，禁止写入长期记忆",
            status_code=code or 400,
        )

    if err == "not_found" or code == 404:
        raise NotFoundError(detail or "找不到指定的记忆条目")

    if err.startswith("low_quality"):
        raise StoreError(
            detail
            or f"记忆内容未通过质量门禁（{err}）：请避免过短、无意义水话、重复刷屏或提示词注入文本",
            status_code=code or 400,
        )

    raise StoreError(detail or f"{default_msg}：{err}", status_code=code or 400)


def _diff_and_sync_scope_memories(
    conn,
    scope,
    owner_uid,
    group_id,
    chat_key,
    submitted_items,
    now,
    default_kind="stable",
    is_group=False,
    loaded_at=0,
    retract_false_claim=False,
):
    """Metadata-preserving diff for active memories in one scope, syncing FTS5 & audit logs."""
    db = user_memory.db
    has_dp_col = _table_has_column(conn, "memories", "disclosure_policy")
    if is_group:
        existing_rows = conn.execute(
            "SELECT * FROM memories WHERE scope = ? AND status = 'active'",
            (scope,),
        ).fetchall()
    else:
        existing_rows = conn.execute(
            "SELECT * FROM memories WHERE scope = ? AND owner_uid = ? AND status = 'active'",
            (scope, owner_uid),
        ).fetchall()

    existing_by_id = {str(r["id"]): r for r in existing_rows}
    matched_existing_ids = set()
    assignments = [None] * len(submitted_items)

    # Pass 1: exact ID match
    for idx, sub in enumerate(submitted_items):
        sid = sub.get("id") or ""
        if sid and sid in existing_by_id and sid not in matched_existing_ids:
            assignments[idx] = existing_by_id[sid]
            matched_existing_ids.add(sid)

    # Pass 2: fallback normalized text match (prefer same joke bucket first)
    for idx, sub in enumerate(submitted_items):
        if assignments[idx] is not None:
            continue
        norm_sub = _norm_mem_text(sub["text"])
        if not norm_sub:
            continue
        same_bucket = None
        any_bucket = None
        for eid, erow in existing_by_id.items():
            if eid in matched_existing_ids:
                continue
            if _norm_mem_text(erow["text"]) != norm_sub:
                continue
            erow_is_joke = str(erow["kind"] or "").strip().lower() == "joke"
            if erow_is_joke == bool(sub.get("is_joke")):
                same_bucket = erow
                break
            if any_bucket is None:
                any_bucket = erow
        chosen = same_bucket or any_bucket
        if chosen is not None:
            assignments[idx] = chosen
            matched_existing_ids.add(str(chosen["id"]))

    updated_cnt = 0
    created_cnt = 0
    deleted_cnt = 0
    skipped_concurrent_cnt = 0

    # Apply updates & inserts through the Single Write Gate (redact + quality_gate + ledger)
    for idx, sub in enumerate(submitted_items):
        old = assignments[idx]
        new_text = redact_sensitive_text(str(sub["text"] or "")).strip()[:160]
        if not new_text:
            continue
        if old is not None:
            old_id = str(old["id"])
            old_text = str(old["text"] or "")
            old_kind = str(old["kind"] or "")
            old_category = str(old["category"] or "")
            old_fk = str(old["fact_key"] or "")
            old_imp = int(old["importance"] or 3)
            old_occ = str(old["occurred_at"] or "")
            old_kws = db.json_loads_safe(old["keywords_json"], [])
            old_kws_json = db.json_dumps_compact(old_kws)
            old_dp = str(_row_col(old, "disclosure_policy", "normal") or "normal")
            text_changed = new_text != old_text

            if sub["has_category"]:
                new_category = sub["category"]
            else:
                new_category = old_category or (
                    "群事件" if is_group else ("梗" if sub["is_joke"] else "其他")
                )

            if is_group:
                new_kind = "group_event"
            elif sub["has_kind"]:
                new_kind = sub["kind"]
            else:
                new_kind = old_kind.strip() or (
                    "joke" if sub["is_joke"] else default_kind
                )

            if sub["has_fact_key"]:
                new_fk = user_memory.quality_gate.normalize_fact_key(sub["fact_key"])
            else:
                new_fk = old_fk

            new_imp = sub["importance"] if sub["has_importance"] else old_imp
            raw_occ = sub["occurred_at"] if sub["has_occurred_at"] else old_occ
            new_occ = _mem_normalize.clamp_occurred_at(raw_occ) if raw_occ else ""
            raw_dp = sub["disclosure_policy"] if sub.get("has_disclosure_policy") else old_dp
            new_dp = _mem_firewall.normalize_disclosure_policy(
                raw_dp, text=new_text, allow_never=True
            )

            if sub["has_keywords"]:
                new_kws = _normalize_keywords_input(sub["keywords"], fallback_text=new_text)
                new_kws_json = db.json_dumps_compact(new_kws)
            elif text_changed:
                new_kws = user_memory.tokenizer.auto_keywords(new_text, max_keywords=8)
                new_kws_json = db.json_dumps_compact(new_kws)
            else:
                new_kws = old_kws
                new_kws_json = old_kws_json

            # Skip UPDATE and FTS rewrite completely if nothing changed (do NOT bump updated_at)
            if (
                new_text == old_text
                and new_kind == old_kind
                and new_category == old_category
                and new_fk == old_fk
                and new_imp == old_imp
                and new_occ == old_occ
                and new_kws_json == old_kws_json
                and (not has_dp_col or new_dp == old_dp)
            ):
                continue

            # Route in-place active edit strictly through Single Write Gate (memory_engine.ledger)
            upd_kwargs = {
                "text": new_text if text_changed else None,
                "category": new_category if new_category != old_category else None,
                "importance": new_imp if new_imp != old_imp else None,
                "fact_key": new_fk if new_fk != old_fk else None,
                "occurred_at": new_occ if new_occ != old_occ else None,
                "disclosure_policy": (new_dp if (has_dp_col and new_dp != old_dp) else None),
                "keywords": (new_kws if (sub["has_keywords"] or text_changed) else None),
                "actor": "webui",
                "reason": "webui_edit",
                "now": now,
            }
            if new_kind != old_kind:
                try:
                    if "kind" in inspect.signature(_mem_ledger.update_memory_in_place).parameters:
                        upd_kwargs["kind"] = new_kind
                except (AttributeError, TypeError, ValueError):
                    pass

            upd_res = _mem_ledger.update_memory_in_place(
                conn,
                old_id,
                **upd_kwargs,
            )
            if not isinstance(upd_res, dict) or not upd_res.get("ok"):
                _raise_for_ledger_error(upd_res, text=new_text, default_msg="更新记忆失败")
            updated_cnt += 1
        else:
            new_kind = (
                "group_event"
                if is_group
                else (sub["kind"] if sub["has_kind"] else ("joke" if sub["is_joke"] else default_kind))
            )
            new_category = (
                sub["category"]
                if sub["has_category"]
                else ("群事件" if is_group else ("梗" if sub["is_joke"] else "其他"))
            )
            new_fk = (
                user_memory.quality_gate.normalize_fact_key(sub["fact_key"])
                if sub["has_fact_key"]
                else ""
            )
            new_imp = sub["importance"] if sub["has_importance"] else 3
            new_occ = sub["occurred_at"] if sub["has_occurred_at"] else ""
            if sub["has_keywords"]:
                new_kws = _normalize_keywords_input(sub["keywords"], fallback_text=new_text)
            else:
                new_kws = user_memory.tokenizer.auto_keywords(new_text, max_keywords=8)
            new_dp = sub["disclosure_policy"] if sub.get("has_disclosure_policy") else "normal"

            add_res = _mem_ledger.add_memory(
                conn,
                scope=scope,
                owner_uid=owner_uid,
                group_id=group_id,
                kind=new_kind,
                category=new_category,
                fact_key=new_fk,
                text=new_text,
                keywords=new_kws,
                importance=new_imp,
                occurred_at=new_occ,
                provenance="user_stated",
                disclosure_policy=new_dp,
                evidence_origin="user_spontaneous",
                now_ts=now,
                actor="webui",
                check_tombstone=True,
                check_quality=True,
            )
            if not add_res.get("ok"):
                _raise_for_ledger_reject(add_res.get("reason") or "", new_text)
            created_cnt += 1

    # Soft-delete or retract previously active rows genuinely omitted from submission
    loaded_ts = int(loaded_at or 0)
    for old_id, old_row in existing_by_id.items():
        if old_id in matched_existing_ids:
            continue
        if loaded_ts > 0 and int(old_row["created_at"] or 0) > loaded_ts:
            # Newly distilled after the edit form was loaded — avoid lost-update deletion
            skipped_concurrent_cnt += 1
            continue
        if retract_false_claim:
            _mem_ledger.retract_memory(
                conn,
                old_id,
                now_ts=now,
                actor="webui",
                reason="webui_retract_false_claim",
                scope=scope,
                owner_uid=str(old_row["owner_uid"] or owner_uid),
                group_id=str(old_row["group_id"] or group_id),
                fact_key=str(old_row["fact_key"] or ""),
                text=str(old_row["text"] or ""),
                retracted_at_ts=now,
            )
        else:
            _mem_ledger.soft_delete_memory(
                conn,
                old_id,
                now_ts=now,
                actor="webui",
                reason="webui_delete",
            )
        deleted_cnt += 1

    return {
        "updated": updated_cnt,
        "created": created_cnt,
        "deleted": deleted_cnt,
        "archived": deleted_cnt,
        "skipped_concurrent": skipped_concurrent_cnt,
    }


def _profile_has_any_content(prof):
    if not isinstance(prof, dict):
        return False
    return bool(
        (prof.get("summary") or "").strip()
        or (prof.get("relationship") or "").strip()
        or (prof.get("facts") or [])
        or (prof.get("inside_jokes") or [])
    )


def get_memory_summary_stats():
    """Fast SQLite aggregate stats for /api/overview (avoids full list_memories scan)."""
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db

    stats = {
        "total_users": 0,
        "with_public": 0,
        "with_dm": 0,
        "total_facts": 0,
        "total_jokes": 0,
        "active_memories": 0,
        "pending_queue": 0,
        "group_memories_count": 0,
        "groups_count": 0,
        "conflicts_count": 0,
        "raw_messages_count": 0,
        "dlq_count": 0,
        "tombstones_count": 0,
        "group_state_count": 0,
        "peer_bot_pending": 0,
    }

    with db.read_conn(db_path) as conn:
        row = conn.execute(
            """
            SELECT
                (SELECT COUNT(DISTINCT uid) FROM (
                    SELECT entity_id AS uid FROM profiles
                     WHERE (scope = 'user_public' OR scope LIKE 'dm:%')
                       AND entity_id != '' AND entity_id != 'bot'
                    UNION
                    SELECT owner_uid AS uid FROM memories
                     WHERE status = 'active' AND owner_uid != '' AND owner_uid != 'bot'
                       AND (scope = 'user_public' OR scope LIKE 'dm:%')
                    UNION
                    SELECT sender_uid AS uid FROM raw_messages
                     WHERE role = 'user' AND distilled = 0 AND chat_key LIKE 'g:%'
                       AND sender_uid != '' AND sender_uid != 'bot'
                    UNION
                    SELECT SUBSTR(chat_key, 4) AS uid FROM raw_messages
                     WHERE role = 'user' AND distilled = 0 AND chat_key LIKE 'dm:%'
                       AND LENGTH(chat_key) > 3 AND SUBSTR(chat_key, 4) != 'bot'
                )) AS total_users,
                (SELECT COUNT(DISTINCT uid) FROM (
                    SELECT entity_id AS uid FROM profiles
                     WHERE scope = 'user_public' AND entity_id != '' AND entity_id != 'bot'
                       AND (TRIM(summary) != '' OR TRIM(relationship) != '')
                    UNION
                    SELECT owner_uid AS uid FROM memories
                     WHERE status = 'active' AND scope = 'user_public'
                       AND owner_uid != '' AND owner_uid != 'bot'
                )) AS with_public,
                (SELECT COUNT(DISTINCT uid) FROM (
                    SELECT entity_id AS uid FROM profiles
                     WHERE scope LIKE 'dm:%' AND entity_id != '' AND entity_id != 'bot'
                       AND (TRIM(summary) != '' OR TRIM(relationship) != '')
                    UNION
                    SELECT owner_uid AS uid FROM memories
                     WHERE status = 'active' AND scope LIKE 'dm:%'
                       AND owner_uid != '' AND owner_uid != 'bot'
                )) AS with_dm,
                (SELECT COUNT(*) FROM memories
                  WHERE status = 'active' AND owner_uid != '' AND owner_uid != 'bot'
                    AND (scope = 'user_public' OR scope LIKE 'dm:%')
                    AND LOWER(kind) != 'joke') AS total_facts,
                (SELECT COUNT(*) FROM memories
                  WHERE status = 'active' AND owner_uid != '' AND owner_uid != 'bot'
                    AND (scope = 'user_public' OR scope LIKE 'dm:%')
                    AND LOWER(kind) = 'joke') AS total_jokes,
                (SELECT COUNT(*) FROM memories
                  WHERE status = 'active') AS active_memories,
                (SELECT COUNT(*) FROM memories
                  WHERE status = 'active' AND scope LIKE 'group:%') AS group_memories_count,
                (SELECT COUNT(DISTINCT entity_id) FROM profiles
                  WHERE scope LIKE 'group:%' AND entity_id != '') AS groups_count,
                (SELECT COUNT(*) FROM raw_messages
                  WHERE role = 'user' AND distilled = 0
                    AND ((chat_key LIKE 'g:%' AND sender_uid != '' AND sender_uid != 'bot')
                      OR (chat_key LIKE 'dm:%' AND LENGTH(chat_key) > 3 AND SUBSTR(chat_key, 4) != 'bot'))
                ) AS pending_queue,
                (SELECT COUNT(*) FROM raw_messages) AS raw_messages_count
            """
        ).fetchone()
        if row is not None:
            for k in (
                "total_users",
                "with_public",
                "with_dm",
                "total_facts",
                "total_jokes",
                "active_memories",
                "group_memories_count",
                "groups_count",
                "pending_queue",
                "raw_messages_count",
            ):
                stats[k] = int(row[k] or 0)
        stats["conflicts_count"] = _count_conflict_pairs(conn)
        dlq_row = conn.execute(
            "SELECT COUNT(*) FROM raw_messages WHERE distilled = 3"
        ).fetchone()
        stats["dlq_count"] = int(dlq_row[0] or 0) if dlq_row else 0
        try:
            tomb_row = conn.execute("SELECT COUNT(*) FROM memory_tombstones").fetchone()
            stats["tombstones_count"] = int(tomb_row[0] or 0) if tomb_row else 0
        except Exception:
            stats["tombstones_count"] = 0
        try:
            stats["group_state_count"] = _gs_count_active(conn)
            stats["peer_bot_pending"] = _peer_pending_count(conn)
        except Exception:
            stats["group_state_count"] = 0

    with bot_plugins.host_custom_plugins_disabled():
        plugin_cfg = bot_plugins.load_config(force=False)
        plugin_flags = {
            "memory_recall": bot_plugins.is_enabled("memory_recall", config=plugin_cfg),
            "memory_continuity": bot_plugins.is_enabled("memory_continuity", config=plugin_cfg),
            "memory_extraction": bot_plugins.is_enabled("memory_extraction", config=plugin_cfg),
            "memory_sleep": bot_plugins.is_enabled("memory_sleep", config=plugin_cfg),
        }

    return {
        "stats": stats,
        "memory_enabled": _bool_flag(env.get("USER_MEMORY_ENABLED", "1"), True),
        "engine_version": 2,
        "plugin_flags": plugin_flags,
    }


def _escape_like_pattern(raw_text):
    s = str(raw_text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{s}%"


def list_memories(
    q="",
    filter_mode="all",
    group_id="",
    sort_by="last_seen",
    group_map=None,
    *,
    category="",
    scope="",
    chat_key="",
    disclosure_policy="",
    status="",
    lifecycle_state="",
    search="",
    limit=200,
    offset=0,
):
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    admin_ids = set(_split_csv(env.get("ADMIN_QQ_IDS", "")))
    group_map = dict(group_map or {})
    db = user_memory.db

    eff_limit = max(1, min(1000, int(limit if limit is not None else 200)))
    eff_offset = max(0, int(offset or 0))

    stats = {
        "total_users": 0,
        "with_public": 0,
        "with_dm": 0,
        "total_facts": 0,
        "total_jokes": 0,
        "pending_queue": 0,
        "group_memories_count": 0,
        "conflicts_count": 0,
        "raw_messages_count": 0,
        "dlq_count": 0,
        "tombstones_count": 0,
        "group_state_count": 0,
        "peer_bot_pending": 0,
    }
    all_groups = set()
    items = []
    total_filtered = 0

    q_str = (search or q or "").strip()
    q_low = q_str.lower()
    q_like = _escape_like_pattern(q_low) if q_low else ""

    gid_filter = db.sanitize_uid(group_id) if str(group_id or "").strip() else ""
    cat_filter = str(category or "").strip()
    scope_filter = str(scope or "").strip()
    ck_filter = str(chat_key or "").strip()
    dp_filter = str(disclosure_policy or "").strip().lower()
    raw_status = str(status or lifecycle_state or "").strip().lower()
    uid_filter = ""

    if ck_filter:
        if ck_filter.startswith("qq:g:"):
            gid_filter = gid_filter or db.sanitize_uid(ck_filter[5:])
        elif ck_filter.startswith("g:"):
            gid_filter = gid_filter or db.sanitize_uid(ck_filter[2:])
        elif ck_filter.startswith("group:"):
            gid_filter = gid_filter or db.sanitize_uid(ck_filter[6:])
        elif ck_filter.startswith("dm:"):
            uid_filter = db.sanitize_uid(ck_filter[3:])
            if not scope_filter and uid_filter:
                scope_filter = f"dm:{uid_filter}"
        elif ck_filter.startswith("qq:"):
            uid_filter = db.sanitize_uid(ck_filter[3:])

    if scope_filter == "public":
        scope_filter = "user_public"
    elif scope_filter.startswith("dm:"):
        uid_filter = uid_filter or db.sanitize_uid(scope_filter[3:])
    elif scope_filter.startswith("group:"):
        gid_filter = gid_filter or db.sanitize_uid(scope_filter[6:])

    explicit_mem_filter = bool(
        cat_filter
        or dp_filter
        or raw_status
        or (scope_filter and scope_filter != "all")
    )

    # Build SQL WHERE predicates for memories (pushed directly into SQLite)
    mem_clauses = ["m.owner_uid != ''", "LOWER(m.owner_uid) != 'bot'"]
    mem_params = []
    if raw_status == "all":
        pass
    elif raw_status:
        mem_clauses.append("LOWER(COALESCE(m.status, 'active')) = ?")
        mem_params.append(raw_status)
    else:
        mem_clauses.append("m.status = 'active'")

    if scope_filter == "user_public":
        mem_clauses.append("m.scope = 'user_public'")
    elif scope_filter == "dm":
        mem_clauses.append("m.scope LIKE 'dm:%'")
    elif scope_filter and scope_filter != "all":
        mem_clauses.append("m.scope = ?")
        mem_params.append(scope_filter)
    else:
        mem_clauses.append("(m.scope = 'user_public' OR m.scope LIKE 'dm:%')")

    if cat_filter:
        mem_clauses.append("m.category = ?")
        mem_params.append(cat_filter)
    if dp_filter:
        mem_clauses.append("LOWER(COALESCE(m.disclosure_policy, 'normal')) = ?")
        mem_params.append(dp_filter)

    mem_where_sql = " AND ".join(mem_clauses)

    # Build SQL WHERE predicates on joined_users CTE
    user_clauses = []
    user_params = []
    if uid_filter:
        user_clauses.append("ju.uid = ?")
        user_params.append(uid_filter)
    if explicit_mem_filter:
        user_clauses.append("ju.matched_mem_count > 0")
    if filter_mode == "has_memory":
        user_clauses.append("(ju.has_pub = 1 OR ju.has_dm = 1)")
    elif filter_mode == "has_dm":
        user_clauses.append("ju.has_dm = 1")
    elif filter_mode == "has_pending":
        user_clauses.append("ju.pend_total > 0")
    if gid_filter:
        user_clauses.append(
            "("
            "EXISTS (SELECT 1 FROM group_members gm WHERE gm.group_id = ? AND gm.user_id = ju.uid) "
            "OR EXISTS ("
            "  SELECT 1 FROM profiles gp "
            "  WHERE gp.scope = 'user_public' AND gp.entity_id = ju.uid "
            "    AND gp.seen_groups_json LIKE ? ESCAPE '\\'"
            ") "
            "OR EXISTS ("
            "  SELECT 1 FROM raw_messages grm "
            "  WHERE grm.role = 'user' AND grm.distilled = 0 "
            "    AND grm.chat_key LIKE 'g:%' AND grm.group_id = ? AND grm.sender_uid = ju.uid"
            ")"
            ")"
        )
        user_params.extend([gid_filter, _escape_like_pattern(f'"{gid_filter}"'), gid_filter])
    if q_low:
        user_clauses.append(
            "("
            "LOWER(ju.uid) LIKE ? ESCAPE '\\' "
            "OR EXISTS ("
            "  SELECT 1 FROM profiles qp "
            "  WHERE ((qp.scope = 'user_public' AND qp.entity_id = ju.uid) OR qp.scope = 'dm:' || ju.uid) "
            "    AND ("
            "      LOWER(qp.nicknames_json) LIKE ? ESCAPE '\\' "
            "      OR LOWER(qp.summary) LIKE ? ESCAPE '\\' "
            "      OR LOWER(qp.relationship) LIKE ? ESCAPE '\\'"
            "    )"
            ") "
            "OR EXISTS ("
            f"  SELECT 1 FROM memories m WHERE m.owner_uid = ju.uid AND {mem_where_sql} "
            "    AND ("
            "      LOWER(m.text) LIKE ? ESCAPE '\\' "
            "      OR LOWER(m.category) LIKE ? ESCAPE '\\' "
            "      OR LOWER(m.fact_key) LIKE ? ESCAPE '\\' "
            "      OR LOWER(m.keywords_json) LIKE ? ESCAPE '\\'"
            "    )"
            ") "
            "OR EXISTS ("
            "  SELECT 1 FROM raw_messages qrm "
            "  WHERE qrm.role = 'user' AND qrm.distilled = 0 "
            "    AND ((qrm.chat_key LIKE 'g:%' AND qrm.sender_uid = ju.uid) OR qrm.chat_key = 'dm:' || ju.uid) "
            "    AND LOWER(qrm.sender_name) LIKE ? ESCAPE '\\'"
            ")"
            ")"
        )
        user_params.extend([q_like, q_like, q_like, q_like])
        user_params.extend(mem_params)
        user_params.extend([q_like, q_like, q_like, q_like, q_like])

    where_sql = ("WHERE " + " AND ".join(user_clauses)) if user_clauses else ""

    if sort_by == "msg_count":
        order_sql = "ORDER BY ju.msg_count DESC, ju.last_ts DESC, ju.uid ASC"
    elif sort_by == "facts":
        order_sql = "ORDER BY (ju.pub_facts + ju.dm_facts + ju.pub_jokes + ju.dm_jokes) DESC, ju.msg_count DESC, ju.uid ASC"
    else:
        order_sql = "ORDER BY ju.last_ts DESC, ju.msg_count DESC, ju.uid ASC"

    base_cte = (
        "WITH prof_agg AS ("
        "  SELECT "
        "    CASE WHEN entity_id != '' THEN entity_id WHEN scope LIKE 'dm:%' THEN SUBSTR(scope, 4) ELSE '' END AS uid, "
        "    COALESCE(SUM(msg_count), 0) AS msg_count, "
        "    MIN(NULLIF(first_seen_ts, 0)) AS p_first_ts, "
        "    MAX(COALESCE(last_seen_ts, 0)) AS p_last_ts, "
        "    MAX(CASE WHEN scope = 'user_public' AND (TRIM(summary) != '' OR TRIM(relationship) != '') THEN 1 ELSE 0 END) AS has_pub_prof, "
        "    MAX(CASE WHEN scope LIKE 'dm:%' AND (TRIM(summary) != '' OR TRIM(relationship) != '') THEN 1 ELSE 0 END) AS has_dm_prof "
        "  FROM profiles "
        "  WHERE scope = 'user_public' OR scope LIKE 'dm:%' "
        "  GROUP BY uid "
        "  HAVING uid != '' AND LOWER(uid) != 'bot'"
        "), "
        "mem_agg AS ("
        "  SELECT "
        "    m.owner_uid AS uid, "
        "    COUNT(*) AS matched_mem_count, "
        "    SUM(CASE WHEN m.scope = 'user_public' AND LOWER(COALESCE(m.kind, 'stable')) != 'joke' THEN 1 ELSE 0 END) AS pub_facts, "
        "    SUM(CASE WHEN m.scope = 'user_public' AND LOWER(COALESCE(m.kind, 'stable')) = 'joke' THEN 1 ELSE 0 END) AS pub_jokes, "
        "    SUM(CASE WHEN m.scope LIKE 'dm:%' AND LOWER(COALESCE(m.kind, 'stable')) != 'joke' THEN 1 ELSE 0 END) AS dm_facts, "
        "    SUM(CASE WHEN m.scope LIKE 'dm:%' AND LOWER(COALESCE(m.kind, 'stable')) = 'joke' THEN 1 ELSE 0 END) AS dm_jokes, "
        "    MIN(NULLIF(m.created_at, 0)) AS m_first_ts, "
        "    MAX(COALESCE(m.updated_at, 0)) AS m_last_ts "
        f"  FROM memories m WHERE {mem_where_sql} "
        "  GROUP BY m.owner_uid"
        "), "
        "raw_agg AS ("
        "  SELECT uid, SUM(pub_cnt) AS pend_pub, SUM(dm_cnt) AS pend_dm, "
        "         MIN(NULLIF(min_ts, 0)) AS r_first_ts, MAX(COALESCE(max_ts, 0)) AS r_last_ts "
        "  FROM ("
        "    SELECT sender_uid AS uid, COUNT(*) AS pub_cnt, 0 AS dm_cnt, MIN(ts) AS min_ts, MAX(ts) AS max_ts "
        "    FROM raw_messages "
        "    WHERE role = 'user' AND distilled = 0 AND chat_key LIKE 'g:%' "
        "      AND sender_uid != '' AND LOWER(sender_uid) != 'bot' "
        "    GROUP BY sender_uid "
        "    UNION ALL "
        "    SELECT SUBSTR(chat_key, 4) AS uid, 0 AS pub_cnt, COUNT(*) AS dm_cnt, MIN(ts) AS min_ts, MAX(ts) AS max_ts "
        "    FROM raw_messages "
        "    WHERE role = 'user' AND distilled = 0 AND chat_key LIKE 'dm:%' "
        "      AND SUBSTR(chat_key, 4) != '' AND LOWER(SUBSTR(chat_key, 4)) != 'bot' "
        "    GROUP BY SUBSTR(chat_key, 4)"
        "  ) GROUP BY uid"
        "), "
        "all_uids AS ("
        "  SELECT uid FROM prof_agg UNION SELECT uid FROM mem_agg UNION SELECT uid FROM raw_agg"
        "), "
        "joined_users AS ("
        "  SELECT "
        "    u.uid AS uid, "
        "    COALESCE(p.msg_count, 0) AS msg_count, "
        "    COALESCE(m.matched_mem_count, 0) AS matched_mem_count, "
        "    COALESCE(m.pub_facts, 0) AS pub_facts, "
        "    COALESCE(m.pub_jokes, 0) AS pub_jokes, "
        "    COALESCE(m.dm_facts, 0) AS dm_facts, "
        "    COALESCE(m.dm_jokes, 0) AS dm_jokes, "
        "    COALESCE(r.pend_pub, 0) AS pend_pub, "
        "    COALESCE(r.pend_dm, 0) AS pend_dm, "
        "    (COALESCE(r.pend_pub, 0) + COALESCE(r.pend_dm, 0)) AS pend_total, "
        "    CASE WHEN (COALESCE(p.has_pub_prof, 0) = 1 OR COALESCE(m.pub_facts, 0) > 0 OR COALESCE(m.pub_jokes, 0) > 0) THEN 1 ELSE 0 END AS has_pub, "
        "    CASE WHEN (COALESCE(p.has_dm_prof, 0) = 1 OR COALESCE(m.dm_facts, 0) > 0 OR COALESCE(m.dm_jokes, 0) > 0) THEN 1 ELSE 0 END AS has_dm, "
        "    CASE WHEN MIN(COALESCE(p.p_first_ts, 9999999999), COALESCE(m.m_first_ts, 9999999999), COALESCE(r.r_first_ts, 9999999999)) = 9999999999 "
        "         THEN 0 "
        "         ELSE MIN(COALESCE(p.p_first_ts, 9999999999), COALESCE(m.m_first_ts, 9999999999), COALESCE(r.r_first_ts, 9999999999)) END AS first_ts, "
        "    MAX(COALESCE(p.p_last_ts, 0), COALESCE(m.m_last_ts, 0), COALESCE(r.r_last_ts, 0)) AS last_ts "
        "  FROM all_uids u "
        "  LEFT JOIN prof_agg p ON p.uid = u.uid "
        "  LEFT JOIN mem_agg m ON m.uid = u.uid "
        "  LEFT JOIN raw_agg r ON r.uid = u.uid"
        ") "
    )

    base_params = list(mem_params) + list(user_params)

    with db.read_conn(db_path) as conn:
        # 1. Fast SQL aggregate summary stats (zero full-table memory row loads into Python)
        agg_row = conn.execute(
            "WITH prof_all AS ("
            "  SELECT "
            "    CASE WHEN entity_id != '' THEN entity_id WHEN scope LIKE 'dm:%' THEN SUBSTR(scope, 4) ELSE '' END AS uid, "
            "    MAX(CASE WHEN scope = 'user_public' AND (TRIM(summary) != '' OR TRIM(relationship) != '') THEN 1 ELSE 0 END) AS has_pub_prof, "
            "    MAX(CASE WHEN scope LIKE 'dm:%' AND (TRIM(summary) != '' OR TRIM(relationship) != '') THEN 1 ELSE 0 END) AS has_dm_prof "
            "  FROM profiles WHERE scope = 'user_public' OR scope LIKE 'dm:%' "
            "  GROUP BY uid HAVING uid != '' AND LOWER(uid) != 'bot'"
            "), "
            "mem_all AS ("
            "  SELECT owner_uid AS uid, "
            "    SUM(CASE WHEN scope = 'user_public' AND LOWER(COALESCE(kind, 'stable')) != 'joke' THEN 1 ELSE 0 END) AS pub_facts, "
            "    SUM(CASE WHEN scope = 'user_public' AND LOWER(COALESCE(kind, 'stable')) = 'joke' THEN 1 ELSE 0 END) AS pub_jokes, "
            "    SUM(CASE WHEN scope LIKE 'dm:%' AND LOWER(COALESCE(kind, 'stable')) != 'joke' THEN 1 ELSE 0 END) AS dm_facts, "
            "    SUM(CASE WHEN scope LIKE 'dm:%' AND LOWER(COALESCE(kind, 'stable')) = 'joke' THEN 1 ELSE 0 END) AS dm_jokes "
            "  FROM memories WHERE status = 'active' AND owner_uid != '' AND LOWER(owner_uid) != 'bot' "
            "    AND (scope = 'user_public' OR scope LIKE 'dm:%') "
            "  GROUP BY owner_uid"
            "), "
            "raw_all AS ("
            "  SELECT uid, SUM(cnt) AS pend_total FROM ("
            "    SELECT sender_uid AS uid, COUNT(*) AS cnt FROM raw_messages "
            "    WHERE role = 'user' AND distilled = 0 AND chat_key LIKE 'g:%' AND sender_uid != '' AND LOWER(sender_uid) != 'bot' "
            "    GROUP BY sender_uid "
            "    UNION ALL "
            "    SELECT SUBSTR(chat_key, 4) AS uid, COUNT(*) AS cnt FROM raw_messages "
            "    WHERE role = 'user' AND distilled = 0 AND chat_key LIKE 'dm:%' AND SUBSTR(chat_key, 4) != '' AND LOWER(SUBSTR(chat_key, 4)) != 'bot' "
            "    GROUP BY SUBSTR(chat_key, 4)"
            "  ) GROUP BY uid"
            "), "
            "all_uids AS (SELECT uid FROM prof_all UNION SELECT uid FROM mem_all UNION SELECT uid FROM raw_all) "
            "SELECT "
            "  COUNT(*) AS total_users, "
            "  COALESCE(SUM(CASE WHEN COALESCE(p.has_pub_prof, 0) = 1 OR COALESCE(m.pub_facts, 0) > 0 OR COALESCE(m.pub_jokes, 0) > 0 THEN 1 ELSE 0 END), 0) AS with_public, "
            "  COALESCE(SUM(CASE WHEN COALESCE(p.has_dm_prof, 0) = 1 OR COALESCE(m.dm_facts, 0) > 0 OR COALESCE(m.dm_jokes, 0) > 0 THEN 1 ELSE 0 END), 0) AS with_dm, "
            "  COALESCE(SUM(COALESCE(m.pub_facts, 0) + COALESCE(m.dm_facts, 0)), 0) AS total_facts, "
            "  COALESCE(SUM(COALESCE(m.pub_jokes, 0) + COALESCE(m.dm_jokes, 0)), 0) AS total_jokes, "
            "  COALESCE(SUM(COALESCE(r.pend_total, 0)), 0) AS pending_queue "
            "FROM all_uids u LEFT JOIN prof_all p ON p.uid = u.uid LEFT JOIN mem_all m ON m.uid = u.uid LEFT JOIN raw_all r ON r.uid = u.uid"
        ).fetchone()
        if agg_row is not None:
            stats["total_users"] = int(agg_row["total_users"] or 0)
            stats["with_public"] = int(agg_row["with_public"] or 0)
            stats["with_dm"] = int(agg_row["with_dm"] or 0)
            stats["total_facts"] = int(agg_row["total_facts"] or 0)
            stats["total_jokes"] = int(agg_row["total_jokes"] or 0)
            stats["pending_queue"] = int(agg_row["pending_queue"] or 0)

        grp_cnt_row = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE scope LIKE 'group:%' AND status = 'active'"
        ).fetchone()
        stats["group_memories_count"] = int(grp_cnt_row[0] or 0) if grp_cnt_row else 0

        raw_cnt_row = conn.execute("SELECT COUNT(*) FROM raw_messages").fetchone()
        stats["raw_messages_count"] = int(raw_cnt_row[0] or 0) if raw_cnt_row else 0

        stats["conflicts_count"] = _count_conflict_pairs(conn)
        dlq_row = conn.execute(
            "SELECT COUNT(*) FROM raw_messages WHERE distilled = 3"
        ).fetchone()
        stats["dlq_count"] = int(dlq_row[0] or 0) if dlq_row else 0
        try:
            tomb_row = conn.execute("SELECT COUNT(*) FROM memory_tombstones").fetchone()
            stats["tombstones_count"] = int(tomb_row[0] or 0) if tomb_row else 0
        except Exception:
            stats["tombstones_count"] = 0
        try:
            stats["group_state_count"] = _gs_count_active(conn)
            stats["peer_bot_pending"] = _peer_pending_count(conn)
        except Exception:
            stats["group_state_count"] = 0

        # 2. Fast SQL COUNT(*) for total_filtered
        cnt_row = conn.execute(
            f"{base_cte} SELECT COUNT(*) FROM joined_users ju {where_sql}",
            tuple(base_params),
        ).fetchone()
        total_filtered = int(cnt_row[0] or 0) if cnt_row else 0

        # 3. SQL ORDER BY + LIMIT + OFFSET pagination
        page_rows = conn.execute(
            f"{base_cte} SELECT * FROM joined_users ju {where_sql} {order_sql} LIMIT ? OFFSET ?",
            tuple(base_params + [eff_limit, eff_offset]),
        ).fetchall()

        # 4. Hydrate profile metadata ONLY for the paginated page UIDs
        page_uids = [str(r["uid"]) for r in page_rows]
        page_meta = {
            uid: {
                "nicknames": [],
                "seen_groups": [],
                "pub_summary": "",
                "pub_relationship": "",
                "dm_summary": "",
                "dm_relationship": "",
            }
            for uid in page_uids
        }
        if page_uids:
            ph = ",".join("?" for _ in page_uids)
            dm_scopes = [f"dm:{uid}" for uid in page_uids]
            dm_ph = ",".join("?" for _ in dm_scopes)
            prof_rows = conn.execute(
                "SELECT scope, entity_id, nicknames_json, seen_groups_json, relationship, summary "
                "FROM profiles "
                f"WHERE (scope = 'user_public' AND entity_id IN ({ph})) "
                f"   OR scope IN ({dm_ph}) "
                "ORDER BY updated_at ASC",
                tuple(page_uids + dm_scopes),
            ).fetchall()
            for prow in prof_rows:
                pscope = str(prow["scope"] or "")
                puid = db.sanitize_uid(prow["entity_id"] or (pscope[3:] if pscope.startswith("dm:") else ""))
                pm = page_meta.get(puid)
                if pm is None:
                    continue
                for n in db.json_loads_safe(prow["nicknames_json"], []):
                    ns = str(n).strip()
                    if ns and ns not in pm["nicknames"]:
                        pm["nicknames"].append(ns)
                for g in db.json_loads_safe(prow["seen_groups_json"], []):
                    gs = db.sanitize_uid(g)
                    if gs and gs not in pm["seen_groups"]:
                        pm["seen_groups"].append(gs)
                summ = str(prow["summary"] or "").strip()
                rel = str(prow["relationship"] or "").strip()
                if pscope == "user_public":
                    pm["pub_summary"] = summ
                    pm["pub_relationship"] = rel
                elif pscope.startswith("dm:"):
                    pm["dm_summary"] = summ
                    pm["dm_relationship"] = rel

            raw_pub_rows = conn.execute(
                "SELECT sender_uid, group_id, MAX(sender_name) AS sname "
                "FROM raw_messages "
                f"WHERE role = 'user' AND distilled = 0 AND chat_key LIKE 'g:%' AND sender_uid IN ({ph}) "
                "GROUP BY sender_uid, group_id",
                tuple(page_uids),
            ).fetchall()
            for rrow in raw_pub_rows:
                pm = page_meta.get(db.sanitize_uid(rrow["sender_uid"]))
                if pm is None:
                    continue
                gid = db.sanitize_uid(rrow["group_id"])
                if gid and gid not in pm["seen_groups"]:
                    pm["seen_groups"].append(gid)
                sname = str(rrow["sname"] or "").strip()
                if sname and sname not in pm["nicknames"]:
                    pm["nicknames"].append(sname)

            raw_dm_rows = conn.execute(
                "SELECT chat_key, MAX(sender_name) AS sname "
                "FROM raw_messages "
                f"WHERE role = 'user' AND distilled = 0 AND chat_key IN ({dm_ph}) "
                "GROUP BY chat_key",
                tuple(dm_scopes),
            ).fetchall()
            for rrow in raw_dm_rows:
                ck = str(rrow["chat_key"] or "")
                pm = page_meta.get(db.sanitize_uid(ck[3:] if ck.startswith("dm:") else ""))
                if pm is None:
                    continue
                sname = str(rrow["sname"] or "").strip()
                if sname and sname not in pm["nicknames"]:
                    pm["nicknames"].append(sname)

        # 5. Collect group catalog cheaply (profiles + group_members + pending raw_messages; zero memories scan)
        for gr in conn.execute("SELECT entity_id FROM profiles WHERE scope LIKE 'group:%'").fetchall():
            gid = db.sanitize_uid(gr["entity_id"])
            if gid:
                all_groups.add(gid)
        try:
            for gr in conn.execute("SELECT DISTINCT group_id FROM group_members WHERE group_id != ''").fetchall():
                gid = db.sanitize_uid(gr[0])
                if gid:
                    all_groups.add(gid)
        except Exception:
            pass
        for gr in conn.execute(
            "SELECT DISTINCT group_id FROM raw_messages WHERE role = 'user' AND distilled = 0 AND chat_key LIKE 'g:%' AND group_id != ''"
        ).fetchall():
            gid = db.sanitize_uid(gr[0])
            if gid:
                all_groups.add(gid)
        for gr in conn.execute(
            "SELECT seen_groups_json FROM profiles WHERE scope = 'user_public' AND seen_groups_json NOT IN ('', '[]')"
        ).fetchall():
            for g in db.json_loads_safe(gr[0], []):
                gs = db.sanitize_uid(g)
                if gs:
                    all_groups.add(gs)

    for row in page_rows:
        uid = str(row["uid"])
        pm = page_meta[uid]
        nicks = pm["nicknames"]
        display_name = nicks[-1] if nicks else uid
        fts = int(row["first_ts"] or 0)
        lts = int(row["last_ts"] or 0)
        first_seen = db.now_str(fts) if fts > 0 else ""
        last_seen = db.now_str(lts) if lts > 0 else ""
        pub_facts = int(row["pub_facts"] or 0)
        pub_jokes = int(row["pub_jokes"] or 0)
        dm_facts = int(row["dm_facts"] or 0)
        dm_jokes = int(row["dm_jokes"] or 0)
        pend_pub = int(row["pend_pub"] or 0)
        pend_dm = int(row["pend_dm"] or 0)

        items.append({
            "user_id": uid,
            "display_name": display_name,
            "nicknames": nicks,
            "seen_groups": pm["seen_groups"],
            "first_seen": first_seen,
            "last_seen": last_seen,
            "msg_count": int(row["msg_count"] or 0),
            "is_admin": uid in admin_ids,
            "has_public": bool(row["has_pub"]),
            "has_dm": bool(row["has_dm"]),
            "public_summary": pm["pub_summary"],
            "public_relationship": pm["pub_relationship"],
            "public_facts_count": pub_facts,
            "public_jokes_count": pub_jokes,
            "dm_summary": pm["dm_summary"],
            "dm_relationship": pm["dm_relationship"],
            "dm_facts_count": dm_facts,
            "dm_jokes_count": dm_jokes,
            "facts_count": pub_facts + dm_facts,
            "jokes_count": pub_jokes + dm_jokes,
            "pending_public_count": pend_pub,
            "pending_dm_count": pend_dm,
            "pending_total": pend_pub + pend_dm,
        })

    groups_dict = {}
    for gid in sorted(all_groups):
        groups_dict[gid] = group_map.get(gid) or f"QQ 群 {gid}"
    for gid, gname in group_map.items():
        groups_dict.setdefault(str(gid), gname)

    with bot_plugins.host_custom_plugins_disabled():
        plugin_cfg = bot_plugins.load_config(force=True)
        plugin_flags = {
            "memory_recall": bot_plugins.is_enabled("memory_recall", config=plugin_cfg),
            "memory_continuity": bot_plugins.is_enabled("memory_continuity", config=plugin_cfg),
            "memory_extraction": bot_plugins.is_enabled("memory_extraction", config=plugin_cfg),
            "memory_sleep": bot_plugins.is_enabled("memory_sleep", config=plugin_cfg),
        }

    return {
        "stats": stats,
        "users": items,
        "total_filtered": total_filtered,
        "total": total_filtered,
        "limit": eff_limit,
        "offset": eff_offset,
        "has_more": (eff_offset + len(items)) < total_filtered,
        "groups": groups_dict,
        "memory_enabled": _bool_flag(env.get("USER_MEMORY_ENABLED", "1"), True),
        "engine_version": 2,
        "plugin_flags": plugin_flags,
    }


def _memory_user_map():
    """Lightweight user_id -> display_name lookup for enriching sessions & analytics."""
    db_path = _resolve_memory_db_path()
    db = user_memory.db
    out = {}
    try:
        with db.read_conn(db_path) as conn:
            rows = conn.execute(
                "SELECT entity_id, nicknames_json "
                "FROM profiles "
                "WHERE scope = 'user_public' OR scope LIKE 'dm:%' "
                "ORDER BY updated_at ASC, CASE WHEN scope = 'user_public' THEN 1 ELSE 0 END"
            ).fetchall()
    except Exception:
        return out
    for row in rows:
        uid = str(row["entity_id"] or "").strip()
        if not uid:
            continue
        nicks = [
            str(n).strip()
            for n in db.json_loads_safe(row["nicknames_json"], [])
            if str(n).strip()
        ]
        if nicks:
            out[uid] = nicks[-1]
    return out


def get_memory(user_id, group_map=None):
    uid = user_memory._sanitize_uid(user_id)
    if not uid:
        raise StoreError("无效的用户 QQ 号")

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    admin_ids = set(_split_csv(env.get("ADMIN_QQ_IDS", "")))
    db = user_memory.db
    dm_scope = f"dm:{uid}"

    with db.read_conn(db_path) as conn:
        pub_prof = conn.execute(
            "SELECT * FROM profiles WHERE profile_key = ?",
            (f"user_public:{uid}",),
        ).fetchone()
        dm_prof = conn.execute(
            "SELECT * FROM profiles WHERE profile_key = ?",
            (dm_scope,),
        ).fetchone()
        public_mems = _scope_active_memories(conn, "user_public", uid)
        dm_mems = _scope_active_memories(conn, dm_scope, uid)
        active_mems = public_mems + dm_mems
        archived_mems = conn.execute(
            "SELECT * FROM memories WHERE owner_uid = ? AND scope IN ('user_public', ?) "
            "AND status IN ('archived', 'deleted', 'retracted', 'ended', 'superseded') "
            "ORDER BY updated_at DESC LIMIT 100",
            (uid, dm_scope),
        ).fetchall()
        pending_pub = conn.execute(
            "SELECT id, group_id, sender_name, text, ts FROM raw_messages "
            "WHERE sender_uid = ? AND role = 'user' AND distilled = 0 AND chat_key LIKE 'g:%' "
            "ORDER BY id ASC LIMIT 50",
            (uid,),
        ).fetchall()
        pending_dm = conn.execute(
            "SELECT id, sender_name, text, ts FROM raw_messages "
            "WHERE chat_key = ? AND role = 'user' AND distilled = 0 "
            "ORDER BY id ASC LIMIT 50",
            (dm_scope,),
        ).fetchall()
        rel_rows = conn.execute(
            "SELECT id, scope, group_id, src_type, src_id, rel_type, dst_type, dst_id, "
            "note, proof_count, updated_at "
            "FROM relations WHERE src_id = ? OR dst_id = ? "
            "ORDER BY proof_count DESC, updated_at DESC LIMIT 50",
            (uid, uid),
        ).fetchall()

        has_any_raw = False
        if not (pub_prof or dm_prof or active_mems or archived_mems or pending_pub or pending_dm):
            raw_probe = conn.execute(
                "SELECT 1 FROM raw_messages "
                "WHERE (sender_uid = ? AND distilled = 0) OR chat_key = ? LIMIT 1",
                (uid, dm_scope),
            ).fetchone()
            has_any_raw = raw_probe is not None

        if not (
            pub_prof
            or dm_prof
            or active_mems
            or archived_mems
            or pending_pub
            or pending_dm
            or has_any_raw
        ):
            raise NotFoundError(f"找不到用户 {uid} 的记忆档案")

        last_dm_cons_raw = db.get_meta(conn, f"last_consolidated:{dm_scope}", "0")

        # Resolve display names for relation endpoints
        rel_uids = set()
        for r in rel_rows:
            if str(r["src_type"] or "user") == "user" and r["src_id"]:
                rel_uids.add(str(r["src_id"]))
            if str(r["dst_type"] or "user") == "user" and r["dst_id"]:
                rel_uids.add(str(r["dst_id"]))
        rel_name_map = {}
        if rel_uids:
            ph = ",".join("?" for _ in rel_uids)
            nr_rows = conn.execute(
                f"SELECT entity_id, nicknames_json FROM profiles "
                f"WHERE (scope = 'user_public' OR scope LIKE 'dm:%') AND entity_id IN ({ph}) "
                f"ORDER BY updated_at ASC",
                tuple(rel_uids),
            ).fetchall()
            for nr in nr_rows:
                eid = str(nr["entity_id"] or "")
                ns = [str(x).strip() for x in db.json_loads_safe(nr["nicknames_json"], []) if str(x).strip()]
                if eid and ns:
                    rel_name_map[eid] = ns[-1]

    rec = user_memory._empty_record(uid)
    rec["public_nicknames"] = db.json_loads_safe(pub_prof["nicknames_json"], []) if pub_prof else []
    rec["dm_nicknames"] = db.json_loads_safe(dm_prof["nicknames_json"], []) if dm_prof else []
    nicks = []
    seen_groups = []
    first_candidates = []
    last_candidates = []
    msg_count = 0

    for prof in (pub_prof, dm_prof):
        if not prof:
            continue
        for n in db.json_loads_safe(prof["nicknames_json"], []):
            s = str(n).strip()
            if s and s not in nicks:
                nicks.append(s)
        for g in db.json_loads_safe(prof["seen_groups_json"], []):
            gs = db.sanitize_uid(g)
            if gs and gs not in seen_groups:
                seen_groups.append(gs)
        msg_count += int(prof["msg_count"] or 0)
        if prof["first_seen_ts"]:
            first_candidates.append(int(prof["first_seen_ts"]))
        if prof["last_seen_ts"]:
            last_candidates.append(int(prof["last_seen_ts"]))

    for r in pending_pub:
        gs = db.sanitize_uid(r["group_id"])
        if gs and gs not in seen_groups:
            seen_groups.append(gs)
        sn = str(r["sender_name"] or "").strip()
        if sn and sn not in nicks:
            nicks.append(sn)
        if r["ts"]:
            first_candidates.append(int(r["ts"]))
            last_candidates.append(int(r["ts"]))

    for r in pending_dm:
        sn = str(r["sender_name"] or "").strip()
        if sn and sn not in nicks:
            nicks.append(sn)
        if r["ts"]:
            first_candidates.append(int(r["ts"]))
            last_candidates.append(int(r["ts"]))

    rec["nicknames"] = nicks
    rec["seen_groups"] = seen_groups
    rec["msg_count"] = msg_count
    if first_candidates:
        rec["first_seen"] = db.now_str(min(first_candidates))
    if last_candidates:
        rec["last_seen"] = db.now_str(max(last_candidates))
    try:
        rec["last_consolidated_dm_at"] = float(last_dm_cons_raw or 0.0)
    except (ValueError, TypeError):
        rec["last_consolidated_dm_at"] = 0.0

    if pub_prof:
        rec["public_profile"]["summary"] = str(pub_prof["summary"] or "")
        rec["public_profile"]["relationship"] = str(pub_prof["relationship"] or "")
    if dm_prof:
        rec["dm_profile"]["summary"] = str(dm_prof["summary"] or "")
        rec["dm_profile"]["relationship"] = str(dm_prof["relationship"] or "")

    for m in active_mems:
        target = rec["public_profile"] if m["scope"] == "user_public" else rec["dm_profile"]
        item = _format_memory_item(m)
        if item["kind"] == "joke":
            target["inside_jokes"].append(item)
        else:
            target["facts"].append(item)

    rec["pending_public_msgs"] = [
        {
            "id": str(r["id"]),
            "ts": db.now_str(r["ts"]),
            "name": str(r["sender_name"] or uid),
            "text": str(r["text"]),
            "group": str(r["group_id"] or ""),
        }
        for r in pending_pub
    ]
    rec["pending_dm_msgs"] = [
        {
            "id": str(r["id"]),
            "ts": db.now_str(r["ts"]),
            "name": str(r["sender_name"] or uid),
            "text": str(r["text"]),
        }
        for r in pending_dm
    ]
    rec["archived_items"] = [_format_archived_item(m) for m in archived_mems]
    rec["relations"] = [
        {
            "id": int(r["id"]),
            "scope": str(r["scope"] or ""),
            "group_id": str(r["group_id"] or ""),
            "src_id": str(r["src_id"] or ""),
            "src_name": rel_name_map.get(str(r["src_id"] or ""), str(r["src_id"] or "")),
            "rel_type": str(r["rel_type"] or ""),
            "dst_id": str(r["dst_id"] or ""),
            "dst_name": rel_name_map.get(str(r["dst_id"] or ""), str(r["dst_id"] or "")),
            "note": str(r["note"] or ""),
            "proof_count": int(r["proof_count"] or 1),
            "updated_at": db.now_str(int(r["updated_at"] or 0)),
        }
        for r in rel_rows
    ]

    display_name = nicks[-1] if nicks else uid

    preview_group = user_memory.retrieve.build_profile_preview_block(
        user_id=uid,
        sender_name=rec["public_nicknames"][-1] if rec["public_nicknames"] else uid,
        is_group=True,
        admin_ids=admin_ids,
        db_path=db_path,
    )
    preview_dm = user_memory.retrieve.build_profile_preview_block(
        user_id=uid,
        sender_name=display_name,
        is_group=False,
        admin_ids=admin_ids,
        db_path=db_path,
    )

    gmap = dict(group_map or {})
    group_names = {
        str(gid): gmap.get(str(gid)) or f"QQ 群 {gid}"
        for gid in seen_groups
    }

    return {
        "record": rec,
        "display_name": display_name,
        "is_admin": uid in admin_ids,
        "preview_group_prompt": preview_group,
        "preview_dm_prompt": preview_dm,
        "group_names": group_names,
        "loaded_at": db.now_ts(),
        "revisions": {
            "public": _memory_revision(pub_prof, public_mems),
            "dm": _memory_revision(dm_prof, dm_mems),
        },
        "previews": {
            "group": preview_group,
            "dm": preview_dm,
        },
    }


def update_memory(user_id, payload, group_map=None):
    uid = user_memory._sanitize_uid(user_id)
    if not uid:
        raise StoreError("无效的用户 QQ 号")
    if not isinstance(payload, dict):
        raise StoreError("请求体必须是 JSON 对象")

    if "public_profile" in payload:
        pub_clean = _clean_profile_input(payload["public_profile"])
        matches = _scan_sensitive_profile(pub_clean)
        if matches:
            raise SensitiveMemoryError(matches)
        _check_polluted_profile(pub_clean, label="public_profile")
        pub_clean = _redact_profile_input(pub_clean)
    else:
        pub_clean = None

    dm_clean = (
        _redact_profile_input(_clean_profile_input(payload["dm_profile"]))
        if "dm_profile" in payload
        else None
    )
    if dm_clean is not None:
        dm_matches = _scan_sensitive_profile(dm_clean)
        if dm_matches:
            raise SensitiveMemoryError(
                dm_matches,
                message="私聊记忆档案在脱敏后仍命中敏感词或隐私规则，禁止写入长期记忆",
            )
        _check_polluted_profile(dm_clean, label="dm_profile")

    public_nicknames = _clean_nicknames(payload.get("public_nicknames"))
    dm_nicknames = _redact_nicknames(_clean_nicknames(payload.get("dm_nicknames")))
    if dm_nicknames is not None:
        dm_nick_matches = _scan_sensitive_texts(("dm_nicknames", name) for name in dm_nicknames)
        if dm_nick_matches:
            raise SensitiveMemoryError(dm_nick_matches)
        for name in dm_nicknames:
            if user_memory.quality_gate.is_polluted_memory_field(name):
                raise StoreError("私聊称呼包含内部控制词或上游错误文本，禁止写入长期记忆", status_code=400)
    legacy_nicknames = _clean_nicknames(payload.get("nicknames"))
    retract_false_claim = bool(payload.get("retract_false_claim", False))
    revisions = payload.get("revisions", {})
    if not isinstance(revisions, dict):
        raise StoreError("无效的记忆档案版本")

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    now = db.now_ts()
    loaded_at = int(db.parse_ts(payload.get("loaded_at"), 0) or 0)
    pub_pkey = f"user_public:{uid}"
    dm_scope = f"dm:{uid}"
    audit_detail = {}

    with db.write_tx(db_path) as conn:
        if pub_clean is not None or public_nicknames is not None or legacy_nicknames is not None:
            _check_memory_revision(conn, revisions.get("public"), "user_public", pub_pkey, uid)
        if dm_clean is not None or dm_nicknames is not None:
            _check_memory_revision(conn, revisions.get("dm"), dm_scope, dm_scope, uid)

        # Older clients submit the combined display list. Keep known DM-only aliases private.
        if public_nicknames is None and legacy_nicknames is not None:
            nick_rows = conn.execute(
                "SELECT scope, nicknames_json FROM profiles WHERE profile_key IN (?, ?)",
                (pub_pkey, dm_scope),
            )
            stored = {
                row["scope"]: {str(name).strip() for name in db.json_loads_safe(row["nicknames_json"], [])}
                for row in nick_rows
            }
            known_public = stored.get("user_public", set())
            known_private = stored.get(dm_scope, set())
            known_private.update(
                row[0].strip() for row in conn.execute(
                    "SELECT DISTINCT sender_name FROM raw_messages WHERE chat_key = ? AND role = 'user'",
                    (dm_scope,),
                )
            )
            private_only = known_private - known_public
            public_nicknames = [name for name in legacy_nicknames if name not in private_only]
        matches = _scan_sensitive_texts(("public_nicknames", name) for name in public_nicknames or [])
        if matches:
            raise SensitiveMemoryError(matches)
        if public_nicknames is not None:
            public_nicknames = _redact_nicknames(public_nicknames)
            for name in public_nicknames:
                if user_memory.quality_gate.is_polluted_memory_field(name):
                    raise StoreError("公开称呼包含内部控制词或上游错误文本，禁止写入长期记忆", status_code=400)

        pub_exists = (
            conn.execute("SELECT 1 FROM profiles WHERE profile_key = ?", (pub_pkey,)).fetchone()
            is not None
        )
        dm_exists = (
            conn.execute("SELECT 1 FROM profiles WHERE profile_key = ?", (dm_scope,)).fetchone()
            is not None
        )

        if pub_clean is not None:
            if pub_exists or _profile_has_any_content(pub_clean):
                prof_res = _mem_ledger.upsert_profile(
                    conn,
                    profile_key=pub_pkey,
                    scope="user_public",
                    entity_id=uid,
                    summary=pub_clean["summary"],
                    relationship=pub_clean["relationship"],
                    nicknames=(public_nicknames if (not pub_exists and public_nicknames is not None) else None),
                    now_ts=now,
                    actor="webui",
                )
                if not prof_res.get("ok"):
                    _raise_for_ledger_reject(
                        prof_res.get("reason") or "",
                        f"{pub_clean['summary']} {pub_clean['relationship']}",
                    )
                pub_exists = True

            pub_items = list(pub_clean["facts"]) + list(pub_clean["inside_jokes"])
            audit_detail["public_diff"] = _diff_and_sync_scope_memories(
                conn,
                scope="user_public",
                owner_uid=uid,
                group_id="",
                chat_key="",
                submitted_items=pub_items,
                now=now,
                default_kind="stable",
                is_group=False,
                loaded_at=loaded_at,
                retract_false_claim=retract_false_claim,
            )

        if dm_clean is not None:
            if dm_exists or _profile_has_any_content(dm_clean):
                prof_res = _mem_ledger.upsert_profile(
                    conn,
                    profile_key=dm_scope,
                    scope=dm_scope,
                    entity_id=uid,
                    summary=dm_clean["summary"],
                    relationship=dm_clean["relationship"],
                    nicknames=(dm_nicknames if (not dm_exists and dm_nicknames is not None) else None),
                    now_ts=now,
                    actor="webui",
                )
                if not prof_res.get("ok"):
                    _raise_for_ledger_reject(
                        prof_res.get("reason") or "",
                        f"{dm_clean['summary']} {dm_clean['relationship']}",
                    )
                dm_exists = True

            dm_items = list(dm_clean["facts"]) + list(dm_clean["inside_jokes"])
            audit_detail["dm_diff"] = _diff_and_sync_scope_memories(
                conn,
                scope=dm_scope,
                owner_uid=uid,
                group_id="",
                chat_key=dm_scope,
                submitted_items=dm_items,
                now=now,
                default_kind="stable",
                is_group=False,
                loaded_at=loaded_at,
                retract_false_claim=retract_false_claim,
            )

        for pkey, scope, names in (
            (pub_pkey, "user_public", public_nicknames),
            (dm_scope, dm_scope, dm_nicknames),
        ):
            if names is not None:
                nick_res = _mem_ledger.upsert_profile(
                    conn,
                    profile_key=pkey,
                    scope=scope,
                    entity_id=uid,
                    nicknames=names,
                    now_ts=now,
                    actor="webui",
                )
                if not nick_res.get("ok"):
                    _raise_for_ledger_reject(nick_res.get("reason") or "", " ".join(names))

        # Ensure brand-new user record stays readable if created with empty profiles
        if not pub_exists and not dm_exists and not _user_exists_in_db(conn, uid):
            init_res = _mem_ledger.upsert_profile(
                conn,
                profile_key=pub_pkey,
                scope="user_public",
                entity_id=uid,
                summary="",
                relationship="",
                nicknames=[],
                now_ts=now,
                actor="webui",
            )
            if not init_res.get("ok"):
                _raise_for_ledger_reject(init_res.get("reason") or "")

        if payload.get("clear_pending_public"):
            affected_cks = [
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT chat_key FROM raw_messages "
                    "WHERE sender_uid = ? AND chat_key LIKE 'g:%' AND distilled IN (0, 3)",
                    (uid,),
                ).fetchall()
                if r and r[0]
            ]
            cur = conn.execute(
                "UPDATE raw_messages SET distilled = 2 "
                "WHERE sender_uid = ? AND chat_key LIKE 'g:%' AND distilled IN (0, 3)",
                (uid,),
            )
            cleared_fail_keys = []
            for ck in affected_cks:
                rem = conn.execute(
                    "SELECT 1 FROM raw_messages WHERE chat_key = ? AND distilled IN (0, 3) LIMIT 1",
                    (ck,),
                ).fetchone()
                if rem is None:
                    conn.execute(
                        "DELETE FROM meta_kv WHERE key = ?",
                        (f"consolidate_fail:{ck}",),
                    )
                    cleared_fail_keys.append(ck)
            audit_detail["cleared_pending_public"] = int(cur.rowcount or 0)
            if cleared_fail_keys:
                audit_detail["cleared_group_fail_keys"] = cleared_fail_keys

        if payload.get("clear_pending_dm"):
            cur = conn.execute(
                "UPDATE raw_messages SET distilled = 2 WHERE chat_key = ? AND distilled IN (0, 3)",
                (dm_scope,),
            )
            conn.execute(
                "DELETE FROM meta_kv WHERE key = ?",
                (f"consolidate_fail:{dm_scope}",),
            )
            audit_detail["cleared_pending_dm"] = int(cur.rowcount or 0)

        db.log_audit(
            conn,
            run_type="webui",
            chat_key="",
            action="update_user_memory",
            target_id=uid,
            detail=audit_detail,
            created_at=now,
        )

    return get_memory(uid, group_map=group_map)


def delete_memory(user_id):
    uid = user_memory._sanitize_uid(user_id)
    if not uid:
        raise StoreError("无效的用户 QQ 号")

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db

    with db.read_conn(db_path) as conn:
        if not _user_exists_in_db(conn, uid):
            raise NotFoundError(f"找不到用户 {uid} 的记忆档案")

    with db.write_tx(db_path) as conn:
        if not _user_exists_in_db(conn, uid):
            raise NotFoundError(f"找不到用户 {uid} 的记忆档案")
        del_res = _mem_ledger.delete_user(conn, uid, actor="webui")

    return {
        "deleted": True,
        "user_id": uid,
        "deleted_memories": int(del_res.get("deleted_memories") or 0),
        "deleted_group_handoffs": int(del_res.get("deleted_group_handoffs") or 0),
    }


def _is_native_core_engine(env=None):
    merged = dict(os.environ)
    if isinstance(env, dict):
        for k, v in env.items():
            if v is not None and str(v).strip() != "":
                merged[k] = str(v)
    return _infra_env.resolve_core_engine(env=merged) == "native"


def _resolve_runtime_db_path(env=None):
    if isinstance(env, dict) and str(env.get("RUNTIME_DB_PATH") or "").strip():
        return os.path.abspath(os.path.expanduser(str(env["RUNTIME_DB_PATH"]).strip()))
    env_val = str(os.environ.get("RUNTIME_DB_PATH") or "").strip()
    if env_val:
        return os.path.abspath(os.path.expanduser(env_val))
    return os.path.join(PROJECT_DIR, "data", "runtime.db")


SLEEP_DEDUP_KEY = "memory_sleep:singleton"
_NATIVE_SYNC_WAIT_TIMEOUT = 15.0
_NATIVE_SYNC_POLL_INTERVAL = 0.25


def _enqueue_worker_job(
    job_type,
    payload,
    *,
    dedup_key="",
    env=None,
    run_after=0,
    pull_forward=False,
    priority=None,
):
    from hakimi.store import jobs as _jobs
    return _jobs.enqueue_job(
        job_type,
        payload,
        dedup_key=dedup_key,
        run_after=run_after,
        pull_forward=bool(pull_forward),
        priority=priority,
        db_path=_resolve_runtime_db_path(env),
    )


def _wait_for_worker_jobs(job_ids, *, env=None, timeout_secs=None, poll_interval=None):
    """Poll ``runtime.db:worker_jobs`` up to a bounded wall-clock timeout without spawning ``agy``."""
    from hakimi.store import jobs as _jobs

    ids = [int(j) for j in (job_ids or ()) if int(j or 0) > 0]
    if not ids:
        return [], False
    rt_db = _resolve_runtime_db_path(env)
    max_wait = (
        max(0.0, float(_NATIVE_SYNC_WAIT_TIMEOUT if timeout_secs is None else timeout_secs))
    )
    step = max(
        0.02,
        float(_NATIVE_SYNC_POLL_INTERVAL if poll_interval is None else poll_interval),
    )
    deadline = time.monotonic() + max_wait
    latest = []
    while True:
        latest = []
        all_terminal = True
        for jid in ids:
            row = _jobs.get_job(jid, db_path=rt_db)
            if row is None:
                latest.append({"id": jid, "status": "missing", "result": {}})
                continue
            latest.append(row)
            if str(row.get("status") or "") not in ("done", "failed"):
                all_terminal = False
        if all_terminal:
            return latest, False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return latest, True
        time.sleep(min(step, remaining))


def _schedule_forced_window_consolidation(chat_key, db_path):
    """Run manual consolidation with force=True on a daemon thread (non-native mode)."""
    ck = str(chat_key or "").strip()
    if not ck:
        return False
    consolidate = user_memory.consolidate
    with consolidate._inflight_lock:
        if ck in consolidate._inflight_chat_keys:
            return False

    def _worker():
        try:
            consolidate._run_guarded_consolidation(ck, db_path=db_path, force=True)
        except Exception:
            pass
        finally:
            try:
                user_memory.db.close_connections()
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True, name=f"webui-force-cons-{ck[:24]}").start()
    return True


def trigger_consolidation(user_id, scope="public"):
    uid = user_memory._sanitize_uid(user_id)
    if not uid:
        raise StoreError("无效的用户 QQ 号")
    scope = str(scope or "public").strip().lower()
    if scope not in ("public", "dm", "both"):
        raise StoreError("scope 必须为 public、dm 或 both")

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    dm_scope = f"dm:{uid}"

    with db.read_conn(db_path) as conn:
        if not _user_exists_in_db(conn, uid):
            raise NotFoundError(f"找不到用户 {uid} 的记忆档案")
        pub_row = conn.execute(
            "SELECT COUNT(*) FROM raw_messages "
            "WHERE sender_uid = ? AND role = 'user' AND distilled = 0 AND chat_key LIKE 'g:%'",
            (uid,),
        ).fetchone()
        dm_row = conn.execute(
            "SELECT COUNT(*) FROM raw_messages "
            "WHERE chat_key = ? AND role = 'user' AND distilled = 0",
            (dm_scope,),
        ).fetchone()

    pend_pub = int(pub_row[0] or 0) if pub_row else 0
    pend_dm = int(dm_row[0] or 0) if dm_row else 0

    target_scopes = ["public", "dm"] if scope == "both" else [scope]
    runnable = []
    for sc in target_scopes:
        cnt = pend_pub if sc == "public" else pend_dm
        if cnt > 0:
            runnable.append(sc)

    if not runnable:
        return {
            "triggered": False,
            "scopes": [],
            "chat_keys": [],
            "pending_public": pend_pub,
            "pending_dm": pend_dm,
            "message": "该用户当前没有待整理的聊天消息队列，无需触发整理。",
        }

    _sync_live_memory_runtime_config(env)
    chat_keys = []
    with db.read_conn(db_path) as conn:
        if "public" in runnable:
            rows = conn.execute(
                "SELECT DISTINCT chat_key FROM raw_messages "
                "WHERE sender_uid = ? AND role = 'user' AND distilled = 0 AND chat_key LIKE 'g:%'",
                (uid,),
            ).fetchall()
            chat_keys.extend(str(r["chat_key"]) for r in rows if r["chat_key"])
        if "dm" in runnable:
            chat_keys.append(dm_scope)
    chat_keys = list(dict.fromkeys(chat_keys))

    if _is_native_core_engine(env):
        for ck in chat_keys:
            _enqueue_worker_job(
                "memory_consolidate",
                {"chat_key": ck, "source": "webui_user_trigger", "force": True},
                dedup_key=f"mem_cons:{ck}",
                pull_forward=True,
                env=env,
            )
        triggered_ok = bool(chat_keys)
    else:
        def _bg_user_pending():
            try:
                user_memory.consolidate.consolidate_user_pending(
                    uid,
                    scope=scope,
                    db_path=db_path,
                    async_run=False,
                )
            except Exception:
                pass
            finally:
                try:
                    db.close_connections()
                except Exception:
                    pass

        if chat_keys:
            threading.Thread(
                target=_bg_user_pending,
                daemon=True,
                name=f"webui-user-cons-{uid}",
            ).start()
            triggered_ok = True
        else:
            triggered_ok = False
    if triggered_ok:
        msg = f"已提交后台记忆整理任务（范围：{', '.join(runnable)}，窗口：{len(chat_keys)} 个），完成后刷新档案即可看到结果。"
    else:
        msg = "相关会话窗口已在后台整理队列中（或长期记忆开关未启用），请稍后刷新查看。"

    return {
        "triggered": triggered_ok,
        "scopes": runnable if triggered_ok else [],
        "chat_keys": chat_keys,
        "pending_public": pend_pub,
        "pending_dm": pend_dm,
        "message": msg,
    }


def list_group_memories(group_map=None):
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    gmap = {db.sanitize_uid(k): str(v) for k, v in (group_map or {}).items() if db.sanitize_uid(k)}

    groups_info = {}

    def _ensure_group(gid):
        entry = groups_info.get(gid)
        if entry is None:
            entry = {
                "group_id": gid,
                "group_name": gmap.get(gid) or f"QQ 群 {gid}",
                "summary": "",
                "msg_count": 0,
                "last_ts": 0,
                "active_count": 0,
                "archived_count": 0,
                "pending_count": 0,
            }
            groups_info[gid] = entry
        return entry

    for gid in gmap:
        _ensure_group(gid)

    with db.read_conn(db_path) as conn:
        prof_rows = conn.execute(
            "SELECT scope, entity_id, summary, msg_count, last_seen_ts "
            "FROM profiles WHERE scope LIKE 'group:%'"
        ).fetchall()
        for row in prof_rows:
            scope = str(row["scope"] or "")
            gid = db.sanitize_uid(row["entity_id"] or scope[6:])
            if not gid:
                continue
            g = _ensure_group(gid)
            g["summary"] = str(row["summary"] or "")
            g["msg_count"] = int(row["msg_count"] or 0)
            g["last_ts"] = max(g["last_ts"], int(row["last_seen_ts"] or 0))

        mem_rows = conn.execute(
            "SELECT scope, group_id, status, updated_at "
            "FROM memories WHERE scope LIKE 'group:%' "
            "AND status IN ('active', 'archived', 'deleted', 'retracted', 'ended', 'superseded')"
        ).fetchall()
        for row in mem_rows:
            scope = str(row["scope"] or "")
            gid = db.sanitize_uid(row["group_id"] or scope[6:])
            if not gid:
                continue
            g = _ensure_group(gid)
            if str(row["status"] or "") == "active":
                g["active_count"] += 1
            else:
                g["archived_count"] += 1
            g["last_ts"] = max(g["last_ts"], int(row["updated_at"] or 0))

        raw_rows = conn.execute(
            "SELECT chat_key, group_id, "
            "SUM(CASE WHEN distilled = 0 AND role = 'user' THEN 1 ELSE 0 END) AS pending_cnt, "
            "MAX(ts) AS max_ts "
            "FROM raw_messages WHERE chat_key LIKE 'g:%' "
            "GROUP BY chat_key, group_id"
        ).fetchall()
        for row in raw_rows:
            ck = str(row["chat_key"] or "")
            gid = db.sanitize_uid(row["group_id"] or ck[2:])
            if not gid:
                continue
            g = _ensure_group(gid)
            g["pending_count"] += int(row["pending_cnt"] or 0)
            g["last_ts"] = max(g["last_ts"], int(row["max_ts"] or 0))

    groups_list = []
    for gid, g in groups_info.items():
        groups_list.append({
            "group_id": gid,
            "group_name": g["group_name"],
            "summary": g["summary"],
            "msg_count": g["msg_count"],
            "last_seen": db.now_str(g["last_ts"]) if g["last_ts"] > 0 else "",
            "active_count": g["active_count"],
            "archived_count": g["archived_count"],
            "pending_count": g["pending_count"],
        })

    groups_list.sort(
        key=lambda x: (
            1 if (x["active_count"] > 0 or x["summary"]) else 0,
            x["last_seen"],
            x["active_count"],
            x["msg_count"],
        ),
        reverse=True,
    )
    return {"groups": groups_list}


def get_group_memory(group_id, group_map=None):
    gid = user_memory._sanitize_uid(group_id)
    if not gid:
        raise StoreError("无效的群号")

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    scope = f"group:{gid}"
    chat_key = f"g:{gid}"
    gmap = dict(group_map or {})

    with db.read_conn(db_path) as conn:
        prof = conn.execute(
            "SELECT * FROM profiles WHERE profile_key = ?",
            (scope,),
        ).fetchone()
        active_rows = _scope_active_memories(conn, scope)
        archived_rows = conn.execute(
            "SELECT * FROM memories WHERE scope = ? "
            "AND status IN ('archived', 'deleted', 'retracted', 'ended', 'superseded') "
            "ORDER BY updated_at DESC LIMIT 100",
            (scope,),
        ).fetchall()
        handoff_rows = conn.execute(
            "SELECT window_id, chat_key, scope, msg_start_id, msg_end_id, "
            "summary, open_threads, created_at "
            "FROM session_handoffs WHERE chat_key = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 10",
            (chat_key,),
        ).fetchall()
        pend_row = conn.execute(
            "SELECT COUNT(*) AS cnt, MAX(ts) AS max_ts FROM raw_messages "
            "WHERE chat_key = ? AND role = 'user' AND distilled = 0",
            (chat_key,),
        ).fetchone()
        max_raw_row = conn.execute(
            "SELECT MAX(ts) FROM raw_messages WHERE chat_key = ?",
            (chat_key,),
        ).fetchone()

    last_ts = 0
    if prof and prof["last_seen_ts"]:
        last_ts = max(last_ts, int(prof["last_seen_ts"]))
    if max_raw_row and max_raw_row[0]:
        last_ts = max(last_ts, int(max_raw_row[0]))
    if active_rows and active_rows[0]["updated_at"]:
        last_ts = max(last_ts, max(int(r["updated_at"] or 0) for r in active_rows))

    handoffs = [
        {
            "window_id": str(r["window_id"] or ""),
            "chat_key": str(r["chat_key"] or ""),
            "msg_start_id": int(r["msg_start_id"] or 0),
            "msg_end_id": int(r["msg_end_id"] or 0),
            "summary": str(r["summary"] or ""),
            "open_threads": str(r["open_threads"] or ""),
            "created_at": db.now_str(int(r["created_at"] or 0)),
            "created_at_ts": int(r["created_at"] or 0),
        }
        for r in handoff_rows
    ]

    return {
        "group_id": gid,
        "group_name": gmap.get(gid) or f"QQ 群 {gid}",
        "summary": str(prof["summary"] or "") if prof else "",
        "msg_count": int(prof["msg_count"] or 0) if prof else 0,
        "last_seen": db.now_str(last_ts) if last_ts > 0 else "",
        "items": [_format_memory_item(r) for r in active_rows],
        "archived_items": [_format_archived_item(r) for r in archived_rows],
        "handoffs": handoffs,
        "pending_count": int(pend_row["cnt"] or 0) if pend_row else 0,
        "loaded_at": db.now_ts(),
        "revision": _memory_revision(prof, active_rows),
    }


def update_session_handoff(window_id, payload):
    """Edit a window summary (群友纠正后手动改正). Empty summary + empty threads is refused; use delete."""
    wid = str(window_id or "").strip()
    if not wid or len(wid) > 80:
        raise StoreError("无效的摘要 ID")
    if not isinstance(payload, dict):
        raise StoreError("请求体必须是 JSON 对象")
    summary = str(payload.get("summary") or "").strip()
    threads = str(payload.get("open_threads") or "").strip()
    if not summary and not threads:
        raise StoreError("摘要和未完话题不能都为空；要去掉请用删除")
    if len(summary) > 4000 or len(threads) > 2000:
        raise StoreError("摘要过长")
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    with db.write_tx(db_path) as conn:
        row = conn.execute(
            "SELECT chat_key, summary, open_threads FROM session_handoffs WHERE window_id = ?", (wid,)
        ).fetchone()
        if row is None:
            raise StoreError("摘要不存在", status_code=404)
        conn.execute(
            "UPDATE session_handoffs SET summary = ?, open_threads = ? WHERE window_id = ?",
            (summary, threads, wid),
        )
        db.log_audit(
            conn, "webui", str(row["chat_key"] or ""), "edit_session_handoff", wid,
            {"before": str(row["summary"] or "")[:600], "after": summary[:600]},
        )
    return {"window_id": wid, "summary": summary, "open_threads": threads}


def delete_session_handoff(window_id):
    """Delete a wrong window summary so it is no longer used as continuity / rollover material."""
    wid = str(window_id or "").strip()
    if not wid or len(wid) > 80:
        raise StoreError("无效的摘要 ID")
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    with db.write_tx(db_path) as conn:
        row = conn.execute(
            "SELECT chat_key, summary, open_threads FROM session_handoffs WHERE window_id = ?", (wid,)
        ).fetchone()
        if row is None:
            raise StoreError("摘要不存在", status_code=404)
        conn.execute("DELETE FROM session_handoffs WHERE window_id = ?", (wid,))
        db.log_audit(
            conn, "webui", str(row["chat_key"] or ""), "delete_session_handoff", wid,
            {"summary": str(row["summary"] or "")[:600], "open_threads": str(row["open_threads"] or "")[:300]},
        )
    return {"window_id": wid, "deleted": True}


def update_group_memory(group_id, payload, group_map=None):
    gid = user_memory._sanitize_uid(group_id)
    if not gid:
        raise StoreError("无效的群号")
    if not isinstance(payload, dict):
        raise StoreError("请求体必须是 JSON 对象")

    has_summary = "summary" in payload
    summary_val = str(payload.get("summary") or "").strip()[:300] if has_summary else ""

    has_items = "items" in payload
    cleaned_items = []
    if has_items:
        seen_ids = set()
        seen_texts = set()
        for raw_item in payload.get("items") or []:
            cleaned = _clean_v2_item_input(raw_item, is_joke=False, is_group=True)
            if not cleaned:
                continue
            norm_t = _norm_mem_text(cleaned["text"])
            if cleaned["id"]:
                if cleaned["id"] in seen_ids:
                    continue
                seen_ids.add(cleaned["id"])
            elif norm_t in seen_texts:
                continue
            seen_texts.add(norm_t)
            cleaned_items.append(cleaned)

    matches = _scan_sensitive_group_payload(summary_val if has_summary else "", cleaned_items)
    if matches:
        raise SensitiveMemoryError(
            matches,
            message="群共享记忆命中敏感词或隐私规则，禁止写入群聊可见档案",
        )
    _check_polluted_group_payload(summary_val if has_summary else "", cleaned_items)
    if has_summary:
        summary_val = redact_sensitive_text(summary_val).strip()[:300]
    cleaned_items = [_redact_v2_item(it) for it in cleaned_items]
    retract_false_claim = bool(payload.get("retract_false_claim", False))

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    scope = f"group:{gid}"
    chat_key = f"g:{gid}"
    now = db.now_ts()
    loaded_at = int(db.parse_ts(payload.get("loaded_at"), 0) or 0)
    audit_detail = {"group_id": gid}

    with db.write_tx(db_path) as conn:
        _check_memory_revision(conn, payload.get("revision"), scope, scope)
        if has_summary:
            grp_res = _mem_ledger.upsert_profile(
                conn,
                profile_key=scope,
                scope=scope,
                entity_id=gid,
                summary=summary_val,
                group_id=gid,
                now_ts=now,
                actor="webui",
            )
            if not grp_res.get("ok"):
                _raise_for_ledger_reject(grp_res.get("reason") or "", summary_val)
            audit_detail["summary_updated"] = True

        if has_items:
            audit_detail["items_diff"] = _diff_and_sync_scope_memories(
                conn,
                scope=scope,
                owner_uid="",
                group_id=gid,
                chat_key=chat_key,
                submitted_items=cleaned_items,
                now=now,
                default_kind="group_event",
                is_group=True,
                loaded_at=loaded_at,
                retract_false_claim=retract_false_claim,
            )

        db.log_audit(
            conn,
            run_type="webui",
            chat_key=chat_key,
            action="update_group_memory",
            target_id=gid,
            detail=audit_detail,
            created_at=now,
        )

    return get_group_memory(gid, group_map=group_map)


def get_user_memory_traces(user_id, limit=20):
    uid = user_memory._sanitize_uid(user_id)
    if not uid:
        raise StoreError("无效的用户 QQ 号")

    try:
        lim = max(1, min(100, int(limit)))
    except (TypeError, ValueError):
        lim = 20

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    dm_chat_key = f"dm:{uid}"

    with db.read_conn(db_path) as conn:
        trace_rows = conn.execute(
            "SELECT id, chat_key, session_id, sender_uid, query_text, "
            "gate_info_json, selected_json, omitted_json, created_at "
            "FROM recall_traces "
            "WHERE sender_uid = ? "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (uid, lim),
        ).fetchall()

        uid_like_escaped = uid.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        owner_json_pattern = f'%"owner_uid":"{uid_like_escaped}"%'
        audit_rows = conn.execute(
            "SELECT id, run_type, chat_key, action, target_id, detail_json, created_at "
            "FROM audit_logs "
            "WHERE target_id = ? "
            "   OR target_id IN (SELECT id FROM memories WHERE owner_uid = ?) "
            "   OR chat_key = ? "
            "   OR detail_json LIKE ? ESCAPE '\\' "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (uid, uid, dm_chat_key, owner_json_pattern, lim),
        ).fetchall()

    recall_traces = []
    for r in trace_rows:
        cts = int(r["created_at"] or 0)
        recall_traces.append({
            "id": int(r["id"]),
            "chat_key": str(r["chat_key"] or ""),
            "session_id": str(r["session_id"] or ""),
            "sender_uid": str(r["sender_uid"] or ""),
            "query_text": str(r["query_text"] or ""),
            "gate_info": db.json_loads_safe(r["gate_info_json"], {}),
            "selected": db.json_loads_safe(r["selected_json"], []),
            "omitted": db.json_loads_safe(r["omitted_json"], []),
            "created_at": db.now_str(cts),
            "created_at_ts": cts,
        })

    audit_logs = []
    for r in audit_rows:
        cts = int(r["created_at"] or 0)
        audit_logs.append({
            "id": int(r["id"]),
            "run_type": str(r["run_type"] or ""),
            "chat_key": str(r["chat_key"] or ""),
            "action": str(r["action"] or ""),
            "target_id": str(r["target_id"] or ""),
            "detail": db.json_loads_safe(r["detail_json"], {}),
            "created_at": db.now_str(cts),
            "created_at_ts": cts,
        })

    return {
        "user_id": uid,
        "recall_traces": recall_traces,
        "audit_logs": audit_logs,
    }


def list_memory_conflicts():
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db

    with db.read_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM memories WHERE status = 'conflict_pending' "
            "ORDER BY updated_at DESC, id ASC"
        ).fetchall()

        by_id = {str(r["id"]): r for r in rows}
        partner_ids_missing = set()
        owner_uids = set()
        parsed_meta = {}

        for r in rows:
            mid = str(r["id"])
            pid, reason, flagged_ts = _extract_conflict_info(r["history_json"])
            parsed_meta[mid] = (pid, reason, flagged_ts)
            if pid and pid not in by_id:
                partner_ids_missing.add(pid)
            if r["owner_uid"]:
                owner_uids.add(str(r["owner_uid"]))

        if partner_ids_missing:
            ph = ",".join("?" for _ in partner_ids_missing)
            extra_rows = conn.execute(
                f"SELECT * FROM memories WHERE id IN ({ph})",
                tuple(partner_ids_missing),
            ).fetchall()
            for er in extra_rows:
                by_id[str(er["id"])] = er
                if er["owner_uid"]:
                    owner_uids.add(str(er["owner_uid"]))

        name_map = {}
        if owner_uids:
            ph = ",".join("?" for _ in owner_uids)
            p_rows = conn.execute(
                f"SELECT entity_id, nicknames_json FROM profiles "
                f"WHERE (scope = 'user_public' OR scope LIKE 'dm:%') AND entity_id IN ({ph}) "
                f"ORDER BY updated_at ASC",
                tuple(owner_uids),
            ).fetchall()
            for pr in p_rows:
                eid = str(pr["entity_id"] or "")
                nicks = [
                    str(n).strip()
                    for n in db.json_loads_safe(pr["nicknames_json"], [])
                    if str(n).strip()
                ]
                if eid and nicks:
                    name_map[eid] = nicks[-1]

    def _resolve_owner_name(row):
        ouid = str(row["owner_uid"] or "")
        gid = str(row["group_id"] or "")
        if ouid:
            return name_map.get(ouid, ouid)
        if gid:
            return f"QQ 群 {gid}"
        return str(row["scope"] or "")

    def _serialize_side(row):
        base = _format_memory_item(row)
        scope = str(row["scope"] or "")
        upd_ts = int(row["updated_at"] or 0)
        base.update({
            "scope": scope,
            "scope_label": "public" if scope == "user_public" else ("dm" if scope.startswith("dm:") else "group"),
            "owner_uid": str(row["owner_uid"] or ""),
            "owner_name": _resolve_owner_name(row),
            "group_id": str(row["group_id"] or ""),
            "updated_at": db.now_str(upd_ts) or base["updated_at"],
            "updated_at_ts": upd_ts,
        })
        return base

    conflicts = []
    seen_pairs = set()

    for r in rows:
        mid = str(r["id"])
        pid, reason, flagged_ts = parsed_meta[mid]
        if pid and pid != mid:
            pair_key = tuple(sorted((mid, pid)))
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)

        item = _serialize_side(r)
        partner_row = by_id.get(pid) if pid else None
        item["reason"] = reason
        item["flagged_at"] = db.now_str(flagged_ts) if flagged_ts else item["updated_at"]
        item["partner_id"] = pid
        item["partner"] = _serialize_side(partner_row) if partner_row is not None else None
        conflicts.append(item)

    return {"conflicts": conflicts, "total": len(conflicts)}


def resolve_memory_conflict(mem_id, action, partner_id=""):
    mid = str(mem_id or "").strip()
    if not mid:
        raise StoreError("无效的记忆 ID")
    act = str(action or "").strip().lower()
    if act not in ("keep_this", "keep_partner", "keep_both", "archive_both"):
        raise StoreError("无效的冲突处理动作，必须为 keep_this、keep_partner、keep_both 或 archive_both")

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    now = db.now_ts()

    with db.write_tx(db_path) as conn:
        row_a = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
        if row_a is None:
            raise NotFoundError(f"找不到记忆条目：{mid}")

        if str(row_a["status"] or "") != "conflict_pending":
            raise StoreError(
                f"记忆条目 {mid} 当前不是待处理冲突状态（status={row_a['status']}），拒绝操作",
                status_code=409,
            )

        recorded_pid, _, _ = _extract_conflict_info(row_a["history_json"])
        if recorded_pid == mid:
            recorded_pid = ""
        req_pid = str(partner_id or "").strip()
        if req_pid == mid:
            raise StoreError("partner_id 不能与当前记忆 ID 相同", status_code=400)

        if recorded_pid:
            if req_pid and req_pid != recorded_pid:
                raise StoreError("partner_id 与该记忆记录的冲突配对不匹配", status_code=400)
            pid = recorded_pid
        else:
            pid = req_pid

        row_b = (
            conn.execute("SELECT * FROM memories WHERE id = ?", (pid,)).fetchone()
            if pid
            else None
        )
        if pid and row_b is None:
            if req_pid or act == "keep_partner":
                raise NotFoundError("找不到对应的冲突配对记忆")
        elif act == "keep_partner" and row_b is None:
            raise NotFoundError("找不到对应的冲突配对记忆，无法执行 keep_partner")

        if row_b is not None:
            if str(row_b["status"] or "") != "conflict_pending":
                raise StoreError(
                    f"冲突配对记忆 {pid} 当前不是待处理冲突状态（status={row_b['status']}），拒绝操作",
                    status_code=409,
                )
            if (
                str(row_b["scope"] or "") != str(row_a["scope"] or "")
                or str(row_b["owner_uid"] or "") != str(row_a["owner_uid"] or "")
                or str(row_b["group_id"] or "") != str(row_a["group_id"] or "")
            ):
                raise StoreError(
                    "冲突配对记忆的归属（scope / owner_uid / group_id）不一致，拒绝跨用户或跨范围操作",
                    status_code=400,
                )
            partner_recorded_pid, _, _ = _extract_conflict_info(row_b["history_json"])
            if partner_recorded_pid and partner_recorded_pid != mid:
                raise StoreError("冲突配对记忆已关联其他冲突条目，拒绝操作", status_code=400)

        rc_kwargs = {
            "action": act,
            "actor": "webui",
            "now": now,
        }
        try:
            if "partner_id" in inspect.signature(_mem_ledger.resolve_conflict).parameters:
                rc_kwargs["partner_id"] = pid
        except (AttributeError, TypeError, ValueError):
            pass

        rc_res = _mem_ledger.resolve_conflict(conn, mid, **rc_kwargs)
        if not isinstance(rc_res, dict) or not rc_res.get("ok"):
            err_text = (
                str(row_b["text"] or "")
                if (act == "keep_partner" and row_b is not None)
                else str(row_a["text"] or "")
            )
            _raise_for_ledger_error(rc_res, text=err_text, default_msg="处理冲突失败")

    out = {
        "resolved": True,
        "action": str(rc_res.get("action") or act),
        "mem_id": mid,
        "partner_id": pid,
    }
    for extra_k in ("activated", "archived", "deleted", "conflict_group_id"):
        if extra_k in rc_res:
            out[extra_k] = rc_res[extra_k]
    return out


def run_memory_maintenance_flush(async_run=True, idle_mins=0.0, wait_timeout=None):
    env = _resolve_parse_bot_env()
    if idle_mins is None:
        try:
            idle_val = max(0.0, float(env.get("MEMORY_IDLE_FLUSH_MINS", 10) or 10))
        except (TypeError, ValueError):
            idle_val = 10.0
    else:
        try:
            idle_val = max(0.0, float(idle_mins))
        except (TypeError, ValueError):
            idle_val = 0.0

    db_path = _resolve_memory_db_path(env)
    _sync_live_memory_runtime_config(env)

    windows = user_memory.ingest.find_idle_windows(db_path=db_path, idle_mins=idle_val)

    if _is_native_core_engine(env):
        skipped_trivial = 0
        if not async_run:
            try:
                skipped_trivial = user_memory.consolidate.skip_stale_trivial_windows(
                    db_path=db_path,
                    idle_mins=idle_val,
                )
            except Exception:
                skipped_trivial = 0
        if not windows:
            if async_run:
                return {
                    "ok": True,
                    "triggered": False,
                    "async": True,
                    "queued": False,
                    "status": "done",
                    "job_id": 0,
                    "job_ids": [],
                    "windows_queued": 0,
                    "scheduled_count": 0,
                    "chat_keys": [],
                    "message": "当前没有包含有效待整理消息的会话窗口。",
                }
            return {
                "ok": True,
                "queued": False,
                "status": "done",
                "job_id": 0,
                "job_ids": [],
                "timed_out": False,
                "windows_checked": 0,
                "windows_flushed": 0,
                "skipped_trivial_messages": skipped_trivial,
                "results": [],
                "triggered": False,
                "async": False,
                "windows_queued": 0,
                "chat_keys": [],
                "message": "当前没有包含有效待整理消息的会话窗口。",
            }

        scheduled = []
        job_ids = []
        for ck in windows:
            enq = _enqueue_worker_job(
                "memory_consolidate",
                {"chat_key": ck, "source": "webui_flush", "force": True},
                dedup_key=f"mem_cons:{ck}",
                pull_forward=True,
                env=env,
            )
            scheduled.append(ck)
            jid = int(enq.get("id") or 0)
            if jid > 0:
                job_ids.append(jid)

        count = len(scheduled)
        if async_run:
            return {
                "ok": True,
                "triggered": bool(count),
                "async": True,
                "queued": bool(job_ids),
                "status": "pending" if job_ids else "done",
                "job_id": job_ids[0] if job_ids else 0,
                "job_ids": job_ids,
                "windows_queued": count,
                "scheduled_count": count,
                "chat_keys": scheduled,
                "message": (
                    f"已提交 {count} 个会话窗口的后台空闲整理任务，片刻后刷新即可查看结果。"
                    if count else "本次没有新增后台整理任务。"
                ),
            }

        # Sync trigger in native mode: enqueue to hakimi-worker and poll boundedly instead of cold-spawning agy
        final_jobs, timed_out = _wait_for_worker_jobs(
            job_ids,
            env=env,
            timeout_secs=wait_timeout,
        )
        results = []
        flushed = 0
        statuses = [str(j.get("status") or "pending") for j in final_jobs]
        for j in final_jobs:
            res_obj = j.get("result") if isinstance(j.get("result"), dict) else {}
            results.append(res_obj)
            if j.get("status") == "done" and res_obj.get("consolidated"):
                flushed += 1
        if statuses and all(s == "done" for s in statuses):
            agg_status = "done"
        elif any(s == "running" for s in statuses):
            agg_status = "running"
        elif any(s == "pending" for s in statuses):
            agg_status = "pending"
        elif any(s == "failed" for s in statuses):
            agg_status = "failed"
        else:
            agg_status = "pending"

        return {
            "ok": True,
            "queued": True,
            "status": agg_status,
            "job_id": job_ids[0] if job_ids else 0,
            "job_ids": job_ids,
            "timed_out": timed_out,
            "windows_checked": len(windows),
            "windows_flushed": flushed,
            "skipped_trivial_messages": skipped_trivial,
            "results": results,
            "triggered": True,
            "async": False,
            "windows_queued": len(windows),
            "chat_keys": windows,
            "message": (
                f"已完成 {flushed}/{len(windows)} 个会话窗口的记忆整理。"
                if not timed_out
                else f"已提交 {len(windows)} 个会话窗口至后台整理队列（仍在执行中，请稍后刷新查看）。"
            ),
        }

    # Legacy (non-native) fallback path
    if async_run:
        if not windows:
            return {
                "triggered": False,
                "async": True,
                "windows_queued": 0,
                "scheduled_count": 0,
                "chat_keys": [],
                "message": "当前没有包含有效待整理消息的会话窗口。",
            }
        scheduled = []
        for ck in windows:
            if _schedule_forced_window_consolidation(ck, db_path=db_path):
                scheduled.append(ck)
        count = len(scheduled)
        return {
            "triggered": bool(count),
            "async": True,
            "windows_queued": count,
            "scheduled_count": count,
            "chat_keys": scheduled,
            "message": (
                f"已提交 {count} 个会话窗口的后台空闲整理任务，片刻后刷新即可查看结果。"
                if count else "本次没有新增后台整理任务。"
            ),
        }

    # Manual sync flush passes force=True so backoff / cooldown never blocks an explicit admin flush.
    skipped_trivial = 0
    try:
        skipped_trivial = user_memory.consolidate.skip_stale_trivial_windows(
            db_path=db_path,
            idle_mins=idle_val,
        )
    except Exception:
        skipped_trivial = 0

    results = []
    flushed = 0
    for ck in windows:
        res = user_memory.consolidate._run_guarded_consolidation(
            ck,
            db_path=db_path,
            force=True,
        )
        results.append(res)
        if res.get("consolidated"):
            flushed += 1

    return {
        "windows_checked": len(windows),
        "windows_flushed": flushed,
        "skipped_trivial_messages": skipped_trivial,
        "results": results,
        "triggered": True,
        "async": False,
        "windows_queued": len(windows),
        "chat_keys": windows,
    }


def run_memory_maintenance_sleep(async_run=True, force=True, skip_llm=False, wait_timeout=None):
    global _sleep_in_progress
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    _sync_live_memory_runtime_config(env)
    llm_arg = False if skip_llm else None

    if _is_native_core_engine(env):
        job_res = _enqueue_worker_job(
            "memory_sleep",
            {"force": bool(force), "skip_llm": bool(skip_llm), "source": "webui"},
            dedup_key=SLEEP_DEDUP_KEY,
            env=env,
        )
        jid = int(job_res.get("id") or 0)
        dedup = bool(job_res.get("deduplicated"))
        init_status = str(job_res.get("status") or "pending")

        if async_run:
            return {
                "ok": True,
                "queued": True,
                "started": not dedup,
                "triggered": not dedup,
                "async": True,
                "job_id": jid,
                "status": init_status,
                "deduplicated": dedup,
                "reason": "already_running" if dedup else "",
                "message": (
                    "Sleep 深度整理任务已在后台队列中，请稍后刷新查看结果。"
                    if dedup
                    else "已向后台守护进程提交 Sleep 深度整理任务，片刻后刷新即可查看结果。"
                ),
            }

        # Sync trigger in native mode: enqueue to worker_jobs and poll boundedly (never cold-spawn agy in WebUI)
        final_jobs, timed_out = _wait_for_worker_jobs(
            [jid] if jid > 0 else [],
            env=env,
            timeout_secs=wait_timeout,
        )
        job_state = final_jobs[0] if final_jobs else {}
        final_status = str(job_state.get("status") or init_status)
        report = job_state.get("result") if (final_status == "done" and isinstance(job_state.get("result"), dict)) else {}
        return {
            "ok": True,
            "queued": True,
            "started": not dedup,
            "triggered": True,
            "async": False,
            "job_id": jid,
            "status": final_status,
            "deduplicated": dedup,
            "timed_out": timed_out,
            "report": report,
            "message": (
                "Sleep 深度整理已完成。"
                if final_status == "done"
                else (
                    "Sleep 深度整理任务已提交至后台队列（仍在执行中，请稍后刷新查看结果）。"
                    if timed_out
                    else f"Sleep 深度整理任务状态：{final_status}"
                )
            ),
        }

    with _sleep_running_lock:
        if _sleep_in_progress:
            return {
                "started": False,
                "triggered": False,
                "reason": "already_running",
                "async": bool(async_run),
                "message": "Sleep 深度整理已在后台运行中，请稍后再查看结果。",
            }
        _sleep_in_progress = True

    if async_run:
        def _worker():
            global _sleep_in_progress
            try:
                user_memory.run_sleep_cycle(
                    db_path=db_path,
                    force=bool(force),
                    llm_fn=llm_arg,
                )
            except Exception as exc:
                try:
                    sys.stderr.write(f"[webui] memory sleep cycle error: {exc}\n")
                    sys.stderr.flush()
                except Exception:
                    pass
            finally:
                with _sleep_running_lock:
                    _sleep_in_progress = False

        try:
            threading.Thread(target=_worker, daemon=True, name="webui-memory-sleep").start()
        except Exception:
            with _sleep_running_lock:
                _sleep_in_progress = False
            raise
        return {
            "started": True,
            "triggered": True,
            "async": True,
            "message": "已提交后台 Sleep 深度整理任务，片刻后刷新即可查看结果。",
        }

    try:
        report = user_memory.run_sleep_cycle(
            db_path=db_path,
            force=bool(force),
            llm_fn=llm_arg,
        )
    finally:
        with _sleep_running_lock:
            _sleep_in_progress = False
    return {
        "started": True,
        "triggered": True,
        "async": False,
        "report": report,
    }


def restore_memory_item(mem_id, *, clear_tombstone=False):
    mid = str(mem_id or "").strip()
    if not mid:
        raise StoreError("无效的记忆 ID")

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    now = db.now_ts()

    with db.write_tx(db_path) as conn:
        res = _mem_ledger.restore_memory(
            conn,
            mid,
            now_ts=now,
            clear_tombstone=bool(clear_tombstone),
            actor="webui",
        )
        if not res.get("ok"):
            err = str(res.get("error") or "restore_failed")
            if err == "not_found":
                raise NotFoundError(f"找不到记忆条目：{mid}")
            if err == "conflict_pending_use_resolve":
                raise StoreError(
                    "该记忆处于冲突待裁决状态，请通过冲突裁决接口 (/resolve) 处理",
                    status_code=409,
                )
            if err == "retracted_requires_clear_tombstone":
                raise StoreError(
                    "该记忆已作为错误声明撤回并写入防复活墓碑，需显式确认清除墓碑（clear_tombstone=true）后方可恢复",
                    status_code=409,
                )
            if err == "wiki_status_not_restorable":
                raise StoreError("候选版或已归档 Wiki 版本不能通过单条恢复直接激活", status_code=400)
            if err == "polluted_or_sensitive_not_restorable":
                raise StoreError("该记忆包含内部控制词、上游错误或敏感信息，不允许恢复为有效记忆", status_code=400)
            raise StoreError(f"无法恢复记忆条目：{err}", status_code=400)
        updated_row = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()

    item = _format_memory_item(updated_row)
    item["scope"] = str(updated_row["scope"] or "")
    item["owner_uid"] = str(updated_row["owner_uid"] or "")
    item["group_id"] = str(updated_row["group_id"] or "")
    return {
        "restored": True,
        "item": item,
        "cleared_tombstones": int(res.get("cleared_tombstones") or 0),
    }


# ---------------------------------------------------------------------------
# Memory v2.1 DLQ (distilled=3) & False-Claim Tombstones Control Plane
# ---------------------------------------------------------------------------

def list_dlq_messages(limit=100, chat_key=""):
    """List dead-lettered (distilled=3) raw_messages along with failure state metadata."""
    try:
        lim = max(1, min(500, int(limit)))
    except (TypeError, ValueError):
        lim = 100
    ck_filter = str(chat_key or "").strip()

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db

    with db.read_conn(db_path) as conn:
        has_dlq_err = _table_has_column(conn, "raw_messages", "dlq_error")
        dlq_err_sel = ", dlq_error" if has_dlq_err else ""
        if ck_filter:
            rows = conn.execute(
                f"SELECT id, chat_key, group_id, sender_uid, sender_name, role, text, ts, window_id{dlq_err_sel} "
                "FROM raw_messages WHERE distilled = 3 AND chat_key = ? "
                "ORDER BY ts DESC, id DESC LIMIT ?",
                (ck_filter, lim),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT id, chat_key, group_id, sender_uid, sender_name, role, text, ts, window_id{dlq_err_sel} "
                "FROM raw_messages WHERE distilled = 3 "
                "ORDER BY ts DESC, id DESC LIMIT ?",
                (lim,),
            ).fetchall()

        total_row = conn.execute(
            "SELECT COUNT(*) FROM raw_messages WHERE distilled = 3"
        ).fetchone()
        total = int(total_row[0] or 0) if total_row else 0

        fail_meta = {}
        chat_keys = {str(r["chat_key"] or "") for r in rows if r["chat_key"]}
        for ck in chat_keys:
            raw_state = db.get_meta(conn, f"consolidate_fail:{ck}", "")
            if raw_state:
                fail_meta[ck] = db.json_loads_safe(raw_state, {})

        audit_by_id = {}
        audit_by_ck = {}
        msg_id_strs = [str(int(r["id"])) for r in rows]
        if msg_id_strs:
            ph = ",".join("?" for _ in msg_id_strs)
            a_rows = conn.execute(
                f"SELECT target_id, detail_json FROM audit_logs "
                f"WHERE action = 'dlq_quarantine' AND target_id IN ({ph}) "
                f"ORDER BY created_at DESC, id DESC",
                tuple(msg_id_strs),
            ).fetchall()
            for ar in a_rows:
                tid = str(ar["target_id"] or "")
                if tid and tid not in audit_by_id:
                    audit_by_id[tid] = db.json_loads_safe(ar["detail_json"], {})
        if chat_keys:
            ck_list = sorted(chat_keys)
            ph_ck = ",".join("?" for _ in ck_list)
            ac_rows = conn.execute(
                f"SELECT chat_key, detail_json FROM audit_logs "
                f"WHERE action = 'dlq_quarantine' AND chat_key IN ({ph_ck}) "
                f"ORDER BY created_at DESC, id DESC",
                tuple(ck_list),
            ).fetchall()
            for ar in ac_rows:
                ack = str(ar["chat_key"] or "")
                if ack and ack not in audit_by_ck:
                    audit_by_ck[ack] = db.json_loads_safe(ar["detail_json"], {})

    items = []
    for r in rows:
        mid_int = int(r["id"])
        ck = str(r["chat_key"] or "")
        st = fail_meta.get(ck) or {}
        aud = audit_by_id.get(str(mid_int)) or audit_by_ck.get(ck) or {}
        raw_dlq_err = str(_row_col(r, "dlq_error", "") or "").strip() if has_dlq_err else ""
        aud_err = str(aud.get("error") or aud.get("last_error") or aud.get("reason") or "").strip()
        meta_err = str(st.get("last_error") or st.get("reason") or "").strip()
        last_error = raw_dlq_err or aud_err or meta_err
        fail_count = int(st.get("fail_count") or st.get("count") or aud.get("fail_count") or 0)
        ts_val = int(r["ts"] or 0)
        items.append({
            "id": mid_int,
            "chat_key": ck,
            "group_id": str(r["group_id"] or ""),
            "sender_uid": str(r["sender_uid"] or ""),
            "sender_name": str(r["sender_name"] or ""),
            "role": str(r["role"] or "user"),
            "text": str(r["text"] or ""),
            "ts": ts_val,
            "time_str": db.now_str(ts_val),
            "window_id": str(r["window_id"] or ""),
            "dlq_error": raw_dlq_err,
            "last_error": last_error,
            "fail_count": fail_count,
            "next_retry_ts": int(st.get("next_retry_ts") or 0),
        })

    return {"total": total, "items": items}


def replay_dlq_message(msg_id):
    """Atomically replay a quarantined DLQ message (3->0) and clear consolidate_fail:<ck>.

    Invariant (Plan §4.2): resetting ``distilled=0, window_id='', dlq_error=''`` and deleting
    ``meta_kv['consolidate_fail:<chat_key>']`` MUST happen in the same ``write_tx``
    so stale ``next_retry_ts`` or ``single_fail_count`` can never block replay or
    trigger false second quarantine.
    """
    try:
        mid = int(msg_id)
    except (TypeError, ValueError):
        raise StoreError("无效的消息 ID")
    if mid <= 0:
        raise StoreError("无效的消息 ID")

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    now = db.now_ts()

    with db.write_tx(db_path) as conn:
        row = conn.execute(
            "SELECT id, chat_key, distilled, role, text FROM raw_messages WHERE id = ?",
            (mid,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"找不到消息：{mid}")
        if int(row["distilled"] or 0) != 3:
            raise StoreError(
                f"消息 {mid} 当前不是 DLQ 隔离状态（distilled={row['distilled']}）",
                status_code=409,
            )
        if str(row["role"] or "").strip().lower() == "assistant" and user_memory.quality_gate.is_polluted_memory_field(
            str(row["text"] or "")
        ):
            raise StoreError("该 DLQ 消息为包含内部控制词或上游错误的机器人回复，不允许重新入队", status_code=400)
        chat_key = str(row["chat_key"] or "")
        has_dlq_err = _table_has_column(conn, "raw_messages", "dlq_error")
        if has_dlq_err:
            cur = conn.execute(
                "UPDATE raw_messages SET distilled = 0, window_id = '', dlq_error = '' "
                "WHERE id = ? AND distilled = 3",
                (mid,),
            )
        else:
            cur = conn.execute(
                "UPDATE raw_messages SET distilled = 0, window_id = '' "
                "WHERE id = ? AND distilled = 3",
                (mid,),
            )
        if int(cur.rowcount or 0) <= 0:
            raise StoreError(f"消息 {mid} 重放竞争失败，请刷新后重试", status_code=409)
        if chat_key:
            conn.execute(
                "DELETE FROM meta_kv WHERE key = ?",
                (f"consolidate_fail:{chat_key}",),
            )
        db.log_audit(
            conn,
            run_type="webui",
            chat_key=chat_key,
            action="replay_dlq",
            target_id=str(mid),
            detail={"msg_id": mid, "chat_key": chat_key, "text": str(row["text"] or "")[:120]},
            created_at=now,
        )

    enqueued_job_id = 0
    if chat_key:
        try:
            job_res = _enqueue_worker_job(
                "memory_consolidate",
                {"chat_key": chat_key, "source": "webui_dlq_replay", "msg_id": mid, "force": True},
                dedup_key=f"mem_cons:{chat_key}",
                pull_forward=True,
                env=env,
            )
            enqueued_job_id = int(job_res.get("id") or 0)
        except Exception:
            enqueued_job_id = 0
        if not _is_native_core_engine(env):
            try:
                _sync_live_memory_runtime_config(env)
                _schedule_forced_window_consolidation(chat_key, db_path=db_path)
            except Exception:
                pass

    return {
        "replayed": True,
        "id": mid,
        "chat_key": chat_key,
        "job_id": enqueued_job_id,
    }


def discard_dlq_message(msg_id):
    """Permanently discard a quarantined DLQ message (distilled=3 -> 2)."""
    try:
        mid = int(msg_id)
    except (TypeError, ValueError):
        raise StoreError("无效的消息 ID")
    if mid <= 0:
        raise StoreError("无效的消息 ID")

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    now = db.now_ts()

    with db.write_tx(db_path) as conn:
        row = conn.execute(
            "SELECT id, chat_key, distilled, role, text FROM raw_messages WHERE id = ?",
            (mid,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"找不到消息：{mid}")
        if int(row["distilled"] or 0) != 3:
            raise StoreError(
                f"消息 {mid} 当前不是 DLQ 隔离状态（distilled={row['distilled']}）",
                status_code=409,
            )
        chat_key = str(row["chat_key"] or "")
        conn.execute(
            "UPDATE raw_messages SET distilled = 2, window_id = '' WHERE id = ? AND distilled = 3",
            (mid,),
        )
        db.log_audit(
            conn,
            run_type="webui",
            chat_key=chat_key,
            action="discard_dlq",
            target_id=str(mid),
            detail={"msg_id": mid, "chat_key": chat_key, "text": str(row["text"] or "")[:120]},
            created_at=now,
        )

    return {"discarded": True, "id": mid, "chat_key": chat_key}


def list_memory_tombstones(limit=200, scope="", owner_uid=""):
    """List false-claim tombstones stored in ``memory.db:memory_tombstones``."""
    try:
        lim = max(1, min(500, int(limit)))
    except (TypeError, ValueError):
        lim = 200
    sc = str(scope or "").strip()
    uid = user_memory._sanitize_uid(owner_uid) if owner_uid else ""

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db

    clauses = []
    params = []
    if sc:
        clauses.append("scope = ?")
        params.append(sc)
    if uid:
        clauses.append("owner_uid = ?")
        params.append(uid)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""

    with db.read_conn(db_path) as conn:
        rows = conn.execute(
            f"SELECT id, scope, owner_uid, group_id, fact_key, normalized_text, "
            f"retracted_at_ts, cause_event_uid, reason, created_at "
            f"FROM memory_tombstones {where}"
            f"ORDER BY retracted_at_ts DESC, id DESC LIMIT ?",
            tuple(params) + (lim,),
        ).fetchall()
        total_row = conn.execute("SELECT COUNT(*) FROM memory_tombstones").fetchone()
        total = int(total_row[0] or 0) if total_row else 0

    items = []
    for r in rows:
        rts = int(r["retracted_at_ts"] or 0)
        cts = int(r["created_at"] or 0)
        items.append({
            "id": int(r["id"]),
            "scope": str(r["scope"] or ""),
            "owner_uid": str(r["owner_uid"] or ""),
            "group_id": str(r["group_id"] or ""),
            "fact_key": str(r["fact_key"] or ""),
            "normalized_text": str(r["normalized_text"] or ""),
            "retracted_at_ts": rts,
            "retracted_at": db.now_str(rts),
            "cause_event_uid": str(r["cause_event_uid"] or ""),
            "reason": str(r["reason"] or ""),
            "created_at": db.now_str(cts),
        })
    return {"total": total, "items": items}


def delete_memory_tombstone(tombstone_id):
    """Remove a false-claim tombstone so a fact can be re-learned if appropriate."""
    try:
        tid = int(tombstone_id)
    except (TypeError, ValueError):
        raise StoreError("无效的墓碑 ID")
    if tid <= 0:
        raise StoreError("无效的墓碑 ID")

    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    now = db.now_ts()

    with db.write_tx(db_path) as conn:
        row = conn.execute(
            "SELECT id, scope, owner_uid, fact_key, normalized_text FROM memory_tombstones WHERE id = ?",
            (tid,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"找不到墓碑记录：{tid}")
        conn.execute("DELETE FROM memory_tombstones WHERE id = ?", (tid,))
        db.log_audit(
            conn,
            run_type="webui",
            chat_key="",
            action="delete_tombstone",
            target_id=str(tid),
            detail={
                "scope": str(row["scope"] or ""),
                "owner_uid": str(row["owner_uid"] or ""),
                "fact_key": str(row["fact_key"] or ""),
                "normalized_text": str(row["normalized_text"] or "")[:120],
            },
            created_at=now,
        )

    return {"deleted": True, "id": tid}


# ---------------------------------------------------------------------------
# Group state (群状态: gs_items / gs_ops written by group_memory.py's curator)
# ---------------------------------------------------------------------------

_GS_BLOCK_LABELS = {
    "card": "成员卡",
    "meme": "群约定与群梗",
    "open": "未完的事",
    "claim": "对哈基米的说法",
    "self": "自我记忆",
}
_GS_STATUSES = ("active", "archived", "removed")
_GS_UNDOABLE_OPS = ("add", "update", "archive", "seen", "prune")
_GS_REJECT_LABELS = {
    "env_write_failed": "自动加入时写 bot.env 失败，已退回，下次提名再试",
    "bot_bad_uid": "机器人提名：QQ 号无效",
    "bot_is_self": "机器人提名：这是哈基米自己",
    "bot_is_owner": "机器人提名：主人/管理员不能提名",
    "bot_already_listed": "机器人提名：已在名单里",
    "bot_not_in_window": "机器人提名：它在这批消息里没说过话",
    "bot_no_evidence": "机器人提名：没给证据",
    "bot_evidence_not_in_window": "机器人提名：证据不在这批消息里",
    "bot_bad_span": "机器人提名：引用片段无效",
    "bot_span_not_verbatim": "机器人提名：引用不是原话",
    "bot_private_data": "机器人提名：含隐私信息",
    "bot_not_object": "机器人提名：格式不对",
    "bad_block": "分类不对",
    "bad_op": "操作不认识",
    "bad_span": "引用片段无效",
    "bot_line_not_member_fact": "机器人自己的话不能记成群友的事",
    "evidence_not_in_window": "证据消息不在这批窗口里",
    "foreign_target": "改的是别的群/别人的条目",
    "from_other_bot": "其他机器人说的话",
    "instruction": "“记住…”这类指令",
    "no_evidence": "没给证据消息",
    "not_object": "格式不对",
    "not_self_statement": "不是本人说自己",
    "pinned": "条目已钉住",
    "private_data": "含链接/手机号/密码等隐私",
    "reported_speech": "转述别人的话",
    "self_identity_locked": "想改名字/主人/身份",
    "self_needs_bot_or_owner": "自我记忆只收哈基米或主人的话",
    "self_obligation": "打赌、欠债、条约不算经历",
    "promise_needs_person": "没说清答应了谁",
    "promise_off_limits": "想借承诺改说话方式或要权限",
    "self_like_style": "想改说话方式",
    "span_not_verbatim": "引用不是原话",
    "unknown_target": "要改的条目不存在",
}


def _gs_module():
    import group_memory  # noqa: WPS433 - project-root module, imported lazily

    return group_memory


def _gs_chat_label(chat_key, gmap):
    ck = str(chat_key or "")
    if ck == "self":
        return "哈基米自我记忆", ""
    if ck.startswith("g:"):
        gid = ck[2:]
        return (gmap.get(gid) or f"QQ 群 {gid}"), gid
    if ck.startswith("p:") or ck.startswith("u:") or ck.startswith("dm:"):
        return f"私聊 {ck.split(':', 1)[1]}", ""
    return ck, ""


def _gs_format_item(row):
    db = user_memory.db
    d = dict(row)
    ts = int(d.get("ts") or 0)
    return {
        "id": int(d.get("id") or 0),
        "chat_key": str(d.get("chat_key") or ""),
        "block": str(d.get("block") or ""),
        "block_label": _GS_BLOCK_LABELS.get(str(d.get("block") or ""), str(d.get("block") or "")),
        "member_uid": str(d.get("member_uid") or ""),
        "member_name": str(d.get("member_name") or ""),
        "kind": str(d.get("kind") or ""),
        "text": str(d.get("text") or ""),
        "quote": str(d.get("quote") or ""),
        "msg_id": str(d.get("msg_id") or ""),
        "source_chat": str(d.get("source_chat") or ""),
        "ts": ts,
        "time_str": db.now_str(ts) if ts else "",
        "sensitive": bool(int(d.get("sensitive") or 0)),
        "pinned": bool(int(d.get("pinned") or 0)),
        "seen": int(d.get("seen") or 1),
        "status": str(d.get("status") or ""),
        "created_at": db.now_str(int(d.get("created_at") or 0)) if d.get("created_at") else "",
        "updated_at": db.now_str(int(d.get("updated_at") or 0)) if d.get("updated_at") else "",
    }


def _gs_count_active(conn):
    gm = _gs_module()
    if not gm.has_schema(conn):
        return 0
    row = conn.execute("SELECT COUNT(*) FROM gs_items WHERE status='active'").fetchone()
    return int(row[0] or 0) if row else 0


def _peer_pending_count(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='peer_bot_candidates'").fetchone():
        return 0
    """Nominations that need a look: still pending, or auto-added and not yet seen by the owner."""
    listed = set(_peer_listed(_resolve_parse_bot_env()))
    pending = sum(1 for (u,) in conn.execute("SELECT uid FROM peer_bot_candidates WHERE status='pending'")
                  if u not in listed)
    auto = conn.execute(
        "SELECT COUNT(*) FROM peer_bot_candidates WHERE status='accepted' AND decided_by='auto'").fetchone()[0]
    return pending + int(auto or 0)


def list_group_state(chat_key="", block="", status="active", member_uid="", q="", limit=300, group_map=None):
    """Browse the group state the curator keeps: chats, per-block counts and the items themselves."""
    gm = _gs_module()
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    gmap = {re.sub(r"\D", "", str(k)): str(v) for k, v in (group_map or {}).items() if re.sub(r"\D", "", str(k))}

    ck = str(chat_key or "").strip()
    blk = str(block or "").strip()
    if blk and blk not in _GS_BLOCK_LABELS:
        raise StoreError("未知的群状态分类")
    st = str(status or "active").strip() or "active"
    if st != "all" and st not in _GS_STATUSES:
        raise StoreError("未知的条目状态")
    uid = re.sub(r"\D", "", str(member_uid or ""))
    try:
        lim = max(1, min(1000, int(limit)))
    except (TypeError, ValueError):
        lim = 300
    query = str(q or "").strip()

    out = {
        "has_schema": False,
        "block_enabled": _bool_flag(env.get("GROUP_STATE_BLOCK_ENABLED", "1"), True),
        "curator_enabled": _bool_flag(env.get("GROUP_STATE_CURATOR", "1"), True),
        "weekly_prune": _bool_flag(env.get("SELF_MEMORY_WEEKLY_PRUNE", "1"), True),
        "max_chars": int(_gs_max_chars(env)),
        "block_labels": dict(_GS_BLOCK_LABELS),
        "chats": [],
        "chat_key": ck,
        "counts": {},
        "status_counts": {},
        "members": [],
        "items": [],
        "self_core": "",
        "self_notes_rendered": "",
    }

    with db.read_conn(db_path) as conn:
        if not gm.has_schema(conn):
            # Nothing written yet: still show the read-only self block, which comes from config.
            out["chats"] = [{"chat_key": "self", "label": "哈基米自我记忆", "group_id": "", "active": 0,
                             "archived": 0, "removed": 0, "last_ts": 0, "last_time": ""}]
            if ck in ("", "self"):
                out["chat_key"] = "self"
                out["self_core"] = gm.self_core_text(env.get("BOT_QQ_ID", ""), env)
            return out
        out["has_schema"] = True

        chats = {}
        for r in conn.execute(
            "SELECT chat_key, status, COUNT(*) AS n, MAX(ts) AS last_ts FROM gs_items GROUP BY chat_key, status"
        ):
            c = chats.setdefault(str(r["chat_key"]), {"active": 0, "archived": 0, "removed": 0, "last_ts": 0})
            c[str(r["status"])] = c.get(str(r["status"]), 0) + int(r["n"] or 0)
            c["last_ts"] = max(c["last_ts"], int(r["last_ts"] or 0))
        chats.setdefault("self", {"active": 0, "archived": 0, "removed": 0, "last_ts": 0})
        for key, c in chats.items():
            label, gid = _gs_chat_label(key, gmap)
            out["chats"].append({
                "chat_key": key,
                "label": label,
                "group_id": gid,
                "active": c.get("active", 0),
                "archived": c.get("archived", 0),
                "removed": c.get("removed", 0),
                "last_ts": c["last_ts"],
                "last_time": db.now_str(c["last_ts"]) if c["last_ts"] else "",
            })
        out["chats"].sort(key=lambda x: (x["chat_key"] != "self", -x["active"], -x["last_ts"]))
        if not ck:
            first_group = next((c for c in out["chats"] if c["chat_key"] != "self" and c["active"]), None)
            ck = first_group["chat_key"] if first_group else "self"
            out["chat_key"] = ck

        for r in conn.execute(
            "SELECT status, block, COUNT(*) AS n FROM gs_items WHERE chat_key=? GROUP BY status, block", (ck,)
        ):
            s_key, b_key = str(r["status"]), str(r["block"])
            out["status_counts"][s_key] = out["status_counts"].get(s_key, 0) + int(r["n"] or 0)
            if st == "all" or s_key == st:
                out["counts"][b_key] = out["counts"].get(b_key, 0) + int(r["n"] or 0)

        for r in conn.execute(
            "SELECT member_uid, MAX(member_name) AS name, COUNT(*) AS n FROM gs_items "
            "WHERE chat_key=? AND member_uid<>'' AND status='active' GROUP BY member_uid ORDER BY n DESC LIMIT 200",
            (ck,),
        ):
            out["members"].append({"uid": str(r["member_uid"]), "name": str(r["name"] or ""), "count": int(r["n"] or 0)})

        clauses, params = ["chat_key=?"], [ck]
        if st != "all":
            clauses.append("status=?")
            params.append(st)
        if blk:
            clauses.append("block=?")
            params.append(blk)
        if uid:
            clauses.append("member_uid=?")
            params.append(uid)
        if query:
            like = _escape_like_pattern(query)
            clauses.append("(text LIKE ? ESCAPE '\\' OR quote LIKE ? ESCAPE '\\' OR member_name LIKE ? ESCAPE '\\')")
            params.extend([like, like, like])
        rows = conn.execute(
            f"SELECT * FROM gs_items WHERE {' AND '.join(clauses)} "
            f"ORDER BY pinned DESC, ts DESC, id DESC LIMIT ?",
            tuple(params) + (lim,),
        ).fetchall()
        out["items"] = [_gs_format_item(r) for r in rows]

        if ck == "self":
            out["self_core"] = gm.self_core_text(env.get("BOT_QQ_ID", ""), env)
            out["self_notes_rendered"] = gm.render_self_notes(gm.load_self_notes(conn))
    return out


def _gs_max_chars(env):
    try:
        import group_state  # noqa: WPS433

        return group_state.max_chars(env)
    except Exception:
        try:
            return max(200, min(6000, int(env.get("GROUP_STATE_MAX_CHARS", "1200") or 1200)))
        except (TypeError, ValueError):
            return 1200


def list_group_state_ops(chat_key="", limit=40):
    """Change log grouped by batch (newest first), including what the gate rejected."""
    gm = _gs_module()
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    ck = str(chat_key or "").strip()
    try:
        lim = max(1, min(200, int(limit)))
    except (TypeError, ValueError):
        lim = 40

    with db.read_conn(db_path) as conn:
        if not gm.has_schema(conn):
            return {"has_schema": False, "batches": [], "reject_labels": dict(_GS_REJECT_LABELS)}
        where, params = ("WHERE chat_key=? ", [ck]) if ck else ("", [])
        batch_rows = conn.execute(
            f"SELECT batch, MAX(version) AS v FROM gs_ops {where}GROUP BY batch ORDER BY v DESC LIMIT ?",
            tuple(params) + (lim,),
        ).fetchall()
        names = [str(r["batch"]) for r in batch_rows]
        if not names:
            return {"has_schema": True, "batches": [], "reject_labels": dict(_GS_REJECT_LABELS)}
        ph = ",".join("?" * len(names))
        op_rows = conn.execute(
            f"SELECT o.*, i.block AS i_block, i.member_uid AS i_uid, i.member_name AS i_name, i.text AS i_text, "
            f"i.status AS i_status FROM gs_ops o LEFT JOIN gs_items i ON i.id=o.item_id "
            f"WHERE o.batch IN ({ph}) ORDER BY o.version ASC",
            tuple(names),
        ).fetchall()

    grouped = {n: [] for n in names}
    for r in op_rows:
        grouped.setdefault(str(r["batch"]), []).append(r)

    def _load(raw):
        try:
            val = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            val = {}
        return val if isinstance(val, dict) else {}

    batches = []
    for name in names:
        rows = grouped.get(name) or []
        if not rows:
            continue
        ops = []
        counts = {}
        undoable = 0
        for r in rows:
            op = str(r["op"])
            counts[op] = counts.get(op, 0) + 1
            if op in _GS_UNDOABLE_OPS and not int(r["undone"] or 0):
                undoable += 1
            after = _load(r["after_json"])
            before = _load(r["before_json"])
            block = str(r["i_block"] or after.get("block") or "")
            reason = str(r["reason"] or "")
            ops.append({
                "version": int(r["version"]),
                "op": op,
                "actor": str(r["actor"] or ""),
                "item_id": int(r["item_id"]) if r["item_id"] is not None else None,
                "block": block,
                "block_label": _GS_BLOCK_LABELS.get(block, "其他机器人" if block == "bot" else block),
                "member_uid": str(r["i_uid"] or after.get("member_uid") or ""),
                "member_name": str(r["i_name"] or ""),
                "text": str(r["i_text"] or after.get("text") or ""),
                "quote": str(after.get("quote") or ""),
                "item_status": str(r["i_status"] or ""),
                "reason": reason,
                "reason_label": _GS_REJECT_LABELS.get(reason, "") if reason else "",
                "before": before,
                "after": after,
                "undone": bool(int(r["undone"] or 0)),
            })
        first = rows[0]
        created = int(first["created_at"] or 0)
        prefix = name.split(":", 1)[0] if ":" in name else name
        batches.append({
            "batch": name,
            "source": prefix,
            "chat_key": str(first["chat_key"] or ""),
            "created_at": created,
            "time_str": db.now_str(created) if created else "",
            "counts": counts,
            "undoable": undoable,
            "ops": ops,
        })
    return {"has_schema": True, "batches": batches, "reject_labels": dict(_GS_REJECT_LABELS)}


def undo_group_state_batch(batch):
    name = str(batch or "").strip()
    if not name or len(name) > 200:
        raise StoreError("无效的批次")
    gm = _gs_module()
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    with db.write_tx(db_path) as conn:
        if not gm.has_schema(conn):
            raise NotFoundError("群状态库还没有任何记录")
        n = gm.undo_batch(conn, name, actor="webui")
    if not n:
        raise StoreError("这一批没有可回滚的改动（可能已经回滚过）", status_code=409)
    return {"batch": name, "undone": n}


def update_group_state_item(item_id, action):
    try:
        iid = int(item_id)
    except (TypeError, ValueError):
        raise StoreError("无效的条目 ID")
    act = str(action or "").strip()
    if act not in ("archive", "restore", "pin", "unpin"):
        raise StoreError("不支持的操作")
    gm = _gs_module()
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    with db.write_tx(db_path) as conn:
        if not gm.has_schema(conn):
            raise NotFoundError(f"找不到群状态条目：{iid}")
        row = conn.execute("SELECT block, status FROM gs_items WHERE id=?", (iid,)).fetchone()
        if row is None:
            raise NotFoundError(f"找不到群状态条目：{iid}")
        if act in ("pin", "unpin"):
            if str(row["block"]) != "self":
                raise StoreError("只有自我记忆可以钉住")
            res = gm.set_item_pinned(conn, iid, act == "pin", actor="webui")
        else:
            res = gm.set_item_status(conn, iid, "archived" if act == "archive" else "active", actor="webui")
        item_row = conn.execute("SELECT * FROM gs_items WHERE id=?", (iid,)).fetchone()
    return {
        "item": _gs_format_item(item_row),
        "changed": bool(res.get("changed")),
        "batch": str(res.get("batch") or ""),
    }


def undo_group_state_member(chat_key, member_uid, since_days=0):
    ck = str(chat_key or "").strip()
    uid = re.sub(r"\D", "", str(member_uid or ""))
    if not ck or not uid:
        raise StoreError("需要指定群和成员 QQ")
    try:
        days = max(0.0, float(since_days or 0))
    except (TypeError, ValueError):
        raise StoreError("since_days 必须是数字")
    since_ts = int(time.time() - days * 86400) if days > 0 else 0
    gm = _gs_module()
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    with db.write_tx(db_path) as conn:
        if not gm.has_schema(conn):
            return {"undone": 0}
        n = gm.undo_member_since(conn, ck, uid, since_ts, actor="webui")
    return {"undone": n, "member_uid": uid, "since_ts": since_ts}


# --------------------------------------------------------------------------- other bots (nominations)
_PEER_ACTIONS = {"accept": "accepted", "reject": "rejected", "reset": "pending"}


def _peer_listed(env):
    return [x for x in re.split(r"[,，;\s]+", str(env.get("PEER_BOT_QQ_IDS") or "")) if x.isdigit()]


def _latest_sender_names(conn, uids):
    out = {}
    for u in uids:
        try:
            row = conn.execute(
                "SELECT sender_name FROM raw_messages WHERE sender_uid=? AND sender_name!='' ORDER BY ts DESC LIMIT 1",
                (u,),
            ).fetchone()
        except Exception:  # noqa: BLE001 - names are cosmetic
            row = None
        if row and row[0]:
            out[u] = str(row[0])
    return out


def list_peer_bot_candidates(group_map=None):
    """Other-bot nominations from the curator plus the accounts already in PEER_BOT_QQ_IDS."""
    gm = _gs_module()
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    gmap = {re.sub(r"\D", "", str(k)): str(v) for k, v in (group_map or {}).items() if re.sub(r"\D", "", str(k))}
    listed = _peer_listed(env)
    out = {
        "nominate_enabled": _bool_flag(env.get("PEER_BOT_NOMINATE", "1"), True),
        "auto_after": gm.peer_auto_after(env),
        "curator_enabled": _bool_flag(env.get("GROUP_STATE_CURATOR", "1"), True),
        "listed": [],
        "candidates": [],
        "pending_count": 0,
        "auto_count": 0,
    }
    rows = []
    names = {}
    if db_path and os.path.exists(db_path):
        db = user_memory.db
        with db.read_conn(db_path) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='peer_bot_candidates'").fetchone():
                rows = gm.list_peer_candidates(conn)
            want = set(listed) | {str(r.get("said_by") or "") for r in rows if r.get("said_by")}
            want -= {str(r.get("uid")) for r in rows if r.get("name")}
            names = _latest_sender_names(conn, [u for u in want if u])
    for r in rows:
        uid = str(r.get("uid") or "")
        said_by = str(r.get("said_by") or "")
        out["candidates"].append({
            "uid": uid,
            "name": str(r.get("name") or names.get(uid) or ""),
            "chat_key": str(r.get("chat_key") or ""),
            "chat_label": _gs_chat_label(str(r.get("chat_key") or ""), gmap)[0] if r.get("chat_key") else "",
            "reason": str(r.get("reason") or ""),
            "quote": str(r.get("quote") or ""),
            "msg_id": str(r.get("msg_id") or ""),
            "said_by": said_by,
            "said_by_name": names.get(said_by, "") if said_by and said_by != uid else "",
            "self_said": bool(said_by and said_by == uid),
            "seen": int(r.get("seen") or 0),
            "status": str(r.get("status") or "pending"),
            "in_list": uid in listed,
            "created_at": int(r.get("created_at") or 0),
            "updated_at": int(r.get("updated_at") or 0),
            "decided_at": int(r.get("decided_at") or 0),
            "decided_by": str(r.get("decided_by") or ""),
            "auto": str(r.get("decided_by") or "") == "auto",
        })
    known = {c["uid"]: c for c in out["candidates"]}
    for u in listed:
        c = known.get(u)
        out["listed"].append({"uid": u, "name": (c or {}).get("name") or names.get(u, ""),
                              "nominated": bool(c and c.get("reason") and c.get("reason") != "主人手动添加"),
                              "auto": bool(c and c.get("auto"))})
    out["pending_count"] = sum(1 for c in out["candidates"] if c["status"] == "pending" and not c["in_list"])
    out["auto_count"] = sum(1 for c in out["candidates"] if c["auto"] and c["status"] == "accepted")
    return out


def decide_peer_bot_candidate(uid, action, name=""):
    """accept → add to PEER_BOT_QQ_IDS; reject (not a bot) / reset (undecided) → take it off the list.

    bot.env is written inside the DB transaction, so a refused env write leaves the decision unchanged.
    """
    gm = _gs_module()
    decision = _PEER_ACTIONS.get(str(action or "").strip())
    if not decision:
        raise StoreError("未知的操作")
    u = re.sub(r"\D", "", str(uid or ""))
    if not u or len(u) > 12:
        raise StoreError("QQ 号不对")
    env = _resolve_parse_bot_env()
    if u == str(env.get("BOT_QQ_ID") or "").strip():
        raise StoreError("这是哈基米自己的 QQ")
    owners = set(re.split(r"[,，;\s]+", str(env.get("ADMIN_QQ_IDS") or ""))) | {str(env.get("BOT_OWNER_QQ") or "").strip()}
    if decision == "accepted" and u in owners:
        raise StoreError("主人/管理员不能标成机器人")
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    listed = _peer_listed(env)
    if decision == "accepted":
        new_list = listed + ([u] if u not in listed else [])
    else:
        new_list = [x for x in listed if x != u]
    env_result = None
    with db.write_tx(db_path) as conn:
        gm.ensure_schema(conn)
        row = gm.decide_peer_candidate(conn, u, decision, actor="webui", name=str(name or ""))
        if new_list != listed:
            env_result = _get_stores_mod().update_bot_env({"PEER_BOT_QQ_IDS": ",".join(new_list)})
    return {
        "candidate": row,
        "listed": new_list,
        "env_changed": bool(env_result and env_result.get("changed_keys")),
    }


def prune_group_state_self():
    gm = _gs_module()
    env = _resolve_parse_bot_env()
    db_path = _resolve_memory_db_path(env)
    db = user_memory.db
    now = int(time.time())
    with db.write_tx(db_path) as conn:
        gm.ensure_schema(conn)
        # Same bookkeeping as `/self prune`, so the weekly job does not prune again right after.
        if hasattr(db, "set_meta"):
            db.set_meta(conn, "self_prune_last_ts", str(now), updated_at=now)
        rep = gm.prune_self(conn, now_ts=now)
    return {
        "batch": rep.get("batch", ""),
        "kept": list(rep.get("kept") or []),
        "removed": list(rep.get("removed") or []),
        "report": gm.prune_report_text(rep),
    }

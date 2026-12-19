"""Schema v5 DDL, atomic v4 -> v5 migration, strict fast-path, and FTS5 index invariants.

Python 3.9+ stdlib + ``memory_engine.{normalize,tokenizer}`` ONLY.
Strict Architecture B DAG compliant.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Mapping

from . import normalize, tokenizer

# ---------------------------------------------------------------------------
# Schema Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION = "5"
SCHEMA_VERSION_INT = 5
USER_MEMORY_DELETE_GENERATION = "user_memory_delete_generation"
USER_DELETED_WATERMARK_PREFIX = "deleted_user_ts:"

RAW_DISTILLED_PENDING = 0
RAW_DISTILLED_DONE = 1
RAW_DISTILLED_WEBUI_CLEARED = 2
RAW_DISTILLED_DLQ = 3

VALID_PROVENANCES: frozenset[str] = frozenset({"user_stated", "tool_verified", "model_inferred"})
VALID_DISCLOSURE_POLICIES: frozenset[str] = frozenset(
    {"normal", "implicit_only", "on_request_only", "never"}
)
FTS_INDEXABLE_STATUSES: frozenset[str] = frozenset({"active", "archived", "ended"})

_FAST_PATH_REQUIRED_META: tuple[tuple[str, str], ...] = (
    ("schema_version", SCHEMA_VERSION),
    ("mig:v5_complete", "1"),
    ("mig:fts_rowid_aligned", "1"),
    ("mig:backfill_raw_event_uid", "1"),
    ("mig:index_archived_memories", "1"),
)

# ---------------------------------------------------------------------------
# Schema v5 DDL Statements (Fresh DB Creation + Idempotent Table/Index Guards)
# ---------------------------------------------------------------------------

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS raw_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_key TEXT NOT NULL,
        scope TEXT NOT NULL,
        group_id TEXT NOT NULL DEFAULT '',
        sender_uid TEXT NOT NULL DEFAULT '',
        sender_name TEXT NOT NULL DEFAULT '',
        role TEXT NOT NULL DEFAULT 'user',
        text TEXT NOT NULL,
        dedup_hash TEXT NOT NULL DEFAULT '',
        ts INTEGER NOT NULL,
        distilled INTEGER NOT NULL DEFAULT 0,
        window_id TEXT NOT NULL DEFAULT '',
        event_uid TEXT NOT NULL DEFAULT '',
        content_sha256 TEXT NOT NULL DEFAULT '',
        corrects_event_uid TEXT NOT NULL DEFAULT '',
        dlq_error TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_raw_messages_chat_distilled ON raw_messages(chat_key, distilled, id)",
    "CREATE INDEX IF NOT EXISTS idx_raw_messages_chat_ts ON raw_messages(chat_key, ts)",
    "CREATE INDEX IF NOT EXISTS idx_raw_messages_dedup ON raw_messages(chat_key, dedup_hash, ts)",
    "CREATE INDEX IF NOT EXISTS idx_raw_messages_sender_ts ON raw_messages(sender_uid, ts)",
    "CREATE INDEX IF NOT EXISTS idx_raw_messages_window ON raw_messages(window_id)",
    "CREATE INDEX IF NOT EXISTS idx_raw_messages_undistilled ON raw_messages(chat_key, scope, ts) WHERE distilled = 0",
    "CREATE INDEX IF NOT EXISTS idx_raw_messages_chat_id ON raw_messages(chat_key, id)",
    "CREATE INDEX IF NOT EXISTS idx_raw_messages_dlq ON raw_messages(distilled, chat_key, ts DESC) WHERE distilled = 3",
    """
    CREATE TABLE IF NOT EXISTS session_handoffs (
        window_id TEXT PRIMARY KEY,
        chat_key TEXT NOT NULL,
        scope TEXT NOT NULL,
        msg_start_id INTEGER NOT NULL DEFAULT 0,
        msg_end_id INTEGER NOT NULL DEFAULT 0,
        summary TEXT NOT NULL DEFAULT '',
        open_threads TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        participant_uids_json TEXT NOT NULL DEFAULT '[]'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_session_handoffs_chat_created ON session_handoffs(chat_key, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_session_handoffs_scope_created ON session_handoffs(scope, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_handoffs_created ON session_handoffs(created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS profiles (
        profile_key TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        nicknames_json TEXT NOT NULL DEFAULT '[]',
        seen_groups_json TEXT NOT NULL DEFAULT '[]',
        relationship TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT '',
        msg_count INTEGER NOT NULL DEFAULT 0,
        first_seen_ts INTEGER NOT NULL DEFAULT 0,
        last_seen_ts INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER NOT NULL DEFAULT 0,
        profile_updated_at INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_profiles_scope_entity ON profiles(scope, entity_id)",
    "CREATE INDEX IF NOT EXISTS idx_profiles_entity ON profiles(entity_id)",
    "CREATE INDEX IF NOT EXISTS idx_profiles_last_seen ON profiles(last_seen_ts DESC)",
    """
    CREATE TABLE IF NOT EXISTS group_members (
        group_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        last_seen_ts INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (group_id, user_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_group_members_user ON group_members(user_id, last_seen_ts DESC)",
    "CREATE INDEX IF NOT EXISTS idx_group_members_group_seen ON group_members(group_id, last_seen_ts DESC)",
    """
    CREATE TABLE IF NOT EXISTS memories (
        id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        owner_uid TEXT NOT NULL DEFAULT '',
        group_id TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT 'stable',
        category TEXT NOT NULL DEFAULT '其他',
        fact_key TEXT NOT NULL DEFAULT '',
        text TEXT NOT NULL,
        keywords_json TEXT NOT NULL DEFAULT '[]',
        importance INTEGER NOT NULL DEFAULT 3,
        proof_count INTEGER NOT NULL DEFAULT 1,
        occurred_at TEXT NOT NULL DEFAULT '',
        ended_at INTEGER NOT NULL DEFAULT 0,
        last_mentioned_ts INTEGER NOT NULL DEFAULT 0,
        last_recalled_ts INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'active',
        superseded_by TEXT NOT NULL DEFAULT '',
        history_json TEXT NOT NULL DEFAULT '[]',
        source_window_id TEXT NOT NULL DEFAULT '',
        embedding BLOB,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        source_event_ids_json TEXT NOT NULL DEFAULT '[]',
        provenance TEXT NOT NULL DEFAULT 'user_stated',
        root_lineage_id TEXT NOT NULL DEFAULT '',
        wiki_version INTEGER NOT NULL DEFAULT 1,
        conflict_group_id TEXT NOT NULL DEFAULT '',
        confidence REAL NOT NULL DEFAULT 0.8,
        disclosure_policy TEXT NOT NULL DEFAULT 'normal',
        evidence_origin TEXT NOT NULL DEFAULT 'legacy_v3',
        distinct_sessions_json TEXT NOT NULL DEFAULT '[]',
        retracted_at INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memories_scope_status_owner ON memories(scope, status, owner_uid)",
    "CREATE INDEX IF NOT EXISTS idx_memories_scope_status_group ON memories(scope, status, group_id)",
    "CREATE INDEX IF NOT EXISTS idx_memories_fact_key ON memories(scope, owner_uid, group_id, fact_key, status)",
    "CREATE INDEX IF NOT EXISTS idx_memories_status_kind_updated ON memories(status, kind, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_memories_owner_status ON memories(owner_uid, status)",
    "CREATE INDEX IF NOT EXISTS idx_memories_source_window ON memories(source_window_id)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
        mem_id UNINDEXED,
        scope UNINDEXED,
        owner_uid UNINDEXED,
        group_id UNINDEXED,
        tokens,
        keywords,
        raw_text,
        tokenize = 'unicode61 remove_diacritics 0'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS relations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scope TEXT NOT NULL,
        group_id TEXT NOT NULL DEFAULT '',
        src_type TEXT NOT NULL DEFAULT 'user',
        src_id TEXT NOT NULL,
        rel_type TEXT NOT NULL,
        dst_type TEXT NOT NULL DEFAULT 'user',
        dst_id TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        proof_count INTEGER NOT NULL DEFAULT 1,
        source_window_id TEXT NOT NULL DEFAULT '',
        updated_at INTEGER NOT NULL,
        evidence_origin TEXT NOT NULL DEFAULT 'legacy_v3'
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_relations_unique ON relations(scope, group_id, src_type, src_id, rel_type, dst_type, dst_id)",
    "CREATE INDEX IF NOT EXISTS idx_relations_src ON relations(scope, src_type, src_id)",
    "CREATE INDEX IF NOT EXISTS idx_relations_dst ON relations(scope, dst_type, dst_id)",
    "CREATE INDEX IF NOT EXISTS idx_relations_group ON relations(scope, group_id)",
    """
    CREATE TABLE IF NOT EXISTS audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_type TEXT NOT NULL,
        chat_key TEXT NOT NULL DEFAULT '',
        action TEXT NOT NULL,
        target_id TEXT NOT NULL DEFAULT '',
        detail_json TEXT NOT NULL DEFAULT '{}',
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_chat_created ON audit_logs(chat_key, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_run_action ON audit_logs(run_type, action, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_target ON audit_logs(target_id)",
    """
    CREATE TABLE IF NOT EXISTS recall_traces (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_key TEXT NOT NULL,
        session_id TEXT NOT NULL DEFAULT '',
        sender_uid TEXT NOT NULL DEFAULT '',
        query_text TEXT NOT NULL DEFAULT '',
        gate_info_json TEXT NOT NULL DEFAULT '{}',
        selected_json TEXT NOT NULL DEFAULT '[]',
        omitted_json TEXT NOT NULL DEFAULT '[]',
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_recall_traces_chat_created ON recall_traces(chat_key, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_recall_traces_session ON recall_traces(session_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_recall_traces_sender ON recall_traces(sender_uid, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS meta_kv (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS wiki_versions (
        version INTEGER PRIMARY KEY AUTOINCREMENT,
        status TEXT NOT NULL DEFAULT 'candidate',
        model TEXT NOT NULL DEFAULT '',
        parent_version INTEGER NOT NULL DEFAULT 0,
        validation_report_json TEXT NOT NULL DEFAULT '{}',
        created_at INTEGER NOT NULL,
        activated_at INTEGER NOT NULL DEFAULT 0,
        staged_at INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_wiki_versions_status ON wiki_versions(status, version DESC)",
    """
    CREATE TABLE IF NOT EXISTS memory_tombstones (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scope TEXT NOT NULL,
        owner_uid TEXT NOT NULL DEFAULT '',
        group_id TEXT NOT NULL DEFAULT '',
        fact_key TEXT NOT NULL DEFAULT '',
        normalized_text TEXT NOT NULL,
        retracted_at_ts INTEGER NOT NULL,
        cause_event_uid TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tombstones_scope_owner ON memory_tombstones(scope, owner_uid, group_id, retracted_at_ts DESC)",
    "CREATE INDEX IF NOT EXISTS idx_tombstones_scope_owner_fk ON memory_tombstones(scope, owner_uid, group_id, fact_key, retracted_at_ts DESC)",
)

_SCHEMA_STATEMENTS = SCHEMA_STATEMENTS


# ---------------------------------------------------------------------------
# Internal Helpers (No Circular Imports)
# ---------------------------------------------------------------------------

def _is_locked_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _json_loads_list(raw: Any) -> list[Any]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return []
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, list) else []
        except (ValueError, TypeError):
            return []
    return []


def _json_dumps_compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _safe_int_ts(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        num = int(float(val))
        return num if 0 <= num <= 4_102_444_800 else default
    except (TypeError, ValueError, OverflowError):
        return default


def _get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta_kv WHERE key = ?", (str(key),)).fetchone()
    if row is None or row[0] is None:
        return default
    return str(row[0])


def _set_meta(conn: sqlite3.Connection, key: str, value: str, updated_at: int) -> None:
    conn.execute(
        "INSERT INTO meta_kv(key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (str(key), str(value), int(updated_at)),
    )


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {
        str(r[1])
        for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        if len(r) >= 2
    }


def _parse_keywords_list(keywords: Any) -> list[str]:
    if keywords is None:
        return []
    if isinstance(keywords, (list, tuple, set)):
        return [str(k).strip() for k in keywords if str(k).strip()]
    if isinstance(keywords, str):
        s = keywords.strip()
        if not s:
            return []
        if s.startswith("[") and s.endswith("]"):
            parsed = _json_loads_list(s)
            if parsed:
                return [str(k).strip() for k in parsed if str(k).strip()]
            return []
        return [part for part in s.split() if part]
    s = str(keywords).strip()
    return [s] if s else []


def _tokenize_for_fts_safe(raw_text: str, kw_list: list[str]) -> str:
    try:
        tokenized = str(
            tokenizer.tokenize_for_fts(raw_text, extra_keywords=kw_list or None) or ""
        ).strip()
        if tokenized:
            return tokenized
    except Exception:
        pass
    return raw_text


# ---------------------------------------------------------------------------
# FTS5 Index Sync, Ghost-Purge Delete & Strict Rebuild (MEM-C4, MEM-C5, MEM-H4)
# ---------------------------------------------------------------------------

def delete_memory_fts(conn: sqlite3.Connection, mem_id: str) -> None:
    """Remove ``mem_id`` from ``memories_fts`` via fast rowid lookup with ghost-entry fallback."""
    mid = str(mem_id or "").strip()
    if not mid:
        return
    row = conn.execute("SELECT rowid FROM memories WHERE id = ?", (mid,)).fetchone()
    if row is not None:
        cur = conn.execute(
            "DELETE FROM memories_fts WHERE rowid = ? AND mem_id = ?",
            (int(row[0]), mid),
        )
        if int(cur.rowcount or 0) > 0:
            return
    conn.execute("DELETE FROM memories_fts WHERE mem_id = ?", (mid,))


def _extract_row_field(row: Mapping[str, Any] | sqlite3.Row, key: str, default: Any = None) -> Any:
    try:
        if isinstance(row, sqlite3.Row):
            return row[key] if key in row.keys() else default
        return row.get(key, default)
    except Exception:
        return default


def sync_memory_fts(
    conn: sqlite3.Connection,
    mem_id: str | Mapping[str, Any] | sqlite3.Row,
    scope: str = "",
    owner_uid: str = "",
    group_id: str = "",
    text: str = "",
    keywords: list[str] | str = "",
    tokens_str: str = "",
    *,
    status: str | None = None,
    disclosure_policy: str | None = None,
) -> None:
    """Sync ``memories_fts`` for a memory row, enforcing V3 status & disclosure invariants.

    Accepts EITHER ``sync_memory_fts(conn, row)`` (dict / ``sqlite3.Row``) OR the
    classic positional/keyword signature ``sync_memory_fts(conn, mem_id, scope, ...)``.
    If ``status not in ('active', 'archived', 'ended')`` OR ``disclosure_policy == 'never'``,
    deletes from ``memories_fts`` instead of inserting (MEM-C4, MEM-C5, MEM-H4).
    """
    if isinstance(mem_id, (dict, sqlite3.Row)) or hasattr(mem_id, "keys"):
        row_map = mem_id
        mid = str(_extract_row_field(row_map, "id") or _extract_row_field(row_map, "mem_id") or "").strip()
        scope = str(_extract_row_field(row_map, "scope", scope) or "")
        owner_uid = str(_extract_row_field(row_map, "owner_uid", owner_uid) or "")
        group_id = str(_extract_row_field(row_map, "group_id", group_id) or "")
        text = str(_extract_row_field(row_map, "text", text) or "")
        kw_val = _extract_row_field(row_map, "keywords", None)
        if kw_val is None:
            kw_val = _extract_row_field(row_map, "keywords_json", keywords)
        keywords = kw_val if kw_val is not None else ""
        if status is None:
            raw_st = _extract_row_field(row_map, "status", None)
            if raw_st is not None:
                status = str(raw_st)
        if disclosure_policy is None:
            raw_dp = _extract_row_field(row_map, "disclosure_policy", None)
            if raw_dp is not None:
                disclosure_policy = str(raw_dp)
    else:
        mid = str(mem_id or "").strip()

    if not mid:
        return

    explicit_status = str(status).strip().lower() if status is not None else None
    explicit_dp = str(disclosure_policy).strip().lower() if disclosure_policy is not None else None

    if (explicit_status is not None and explicit_status not in FTS_INDEXABLE_STATUSES) or (
        explicit_dp == "never"
    ):
        delete_memory_fts(conn, mid)
        return

    db_row = conn.execute(
        "SELECT rowid, status, disclosure_policy FROM memories WHERE id = ?",
        (mid,),
    ).fetchone()
    if db_row is not None:
        db_status = str(db_row[1] or "").strip().lower()
        db_dp = str(db_row[2] or "normal").strip().lower() or "normal"
        if db_status not in FTS_INDEXABLE_STATUSES or db_dp == "never":
            delete_memory_fts(conn, mid)
            return

    raw_text = str(text or "")
    kw_list = _parse_keywords_list(keywords)
    kw_text = " ".join(kw_list)
    tokens_val = str(tokens_str or "").strip()
    if not tokens_val:
        tokens_val = _tokenize_for_fts_safe(raw_text, kw_list)

    if db_row is not None:
        mem_rowid = int(db_row[0])
        conn.execute("DELETE FROM memories_fts WHERE rowid = ?", (mem_rowid,))
        conn.execute(
            "INSERT INTO memories_fts(rowid, mem_id, scope, owner_uid, group_id, tokens, keywords, raw_text) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                mem_rowid,
                mid,
                str(scope or ""),
                str(owner_uid or ""),
                str(group_id or ""),
                tokens_val,
                kw_text,
                raw_text,
            ),
        )
        return

    conn.execute("DELETE FROM memories_fts WHERE mem_id = ?", (mid,))
    conn.execute(
        "INSERT INTO memories_fts(mem_id, scope, owner_uid, group_id, tokens, keywords, raw_text) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            mid,
            str(scope or ""),
            str(owner_uid or ""),
            str(group_id or ""),
            tokens_val,
            kw_text,
            raw_text,
        ),
    )


def rebuild_fts_index(conn: sqlite3.Connection) -> int:
    """Rebuild ``memories_fts`` with strict ``memories.rowid`` alignment.

    Selects ONLY ``status IN ('active', 'archived', 'ended')`` AND
    ``COALESCE(disclosure_policy, 'normal') != 'never'`` (strictly excluding
    ``deleted``, ``retracted``, ``superseded``, ``conflict_pending``,
    ``wiki_candidate``, ``wiki_archived``, and ``disclosure_policy='never'``).
    """
    conn.execute("DELETE FROM memories_fts")
    rows = conn.execute(
        "SELECT rowid, id, scope, owner_uid, group_id, text, keywords_json "
        "FROM memories "
        "WHERE status IN ('active', 'archived', 'ended') "
        "  AND COALESCE(disclosure_policy, 'normal') != 'never'"
    ).fetchall()
    count = 0
    for row in rows:
        mem_rowid = int(row[0])
        mem_id = str(row[1] or "").strip()
        if not mem_id:
            continue
        scope = str(row[2] or "")
        owner_uid = str(row[3] or "")
        group_id = str(row[4] or "")
        raw_text = str(row[5] or "")
        kw_list = _parse_keywords_list(row[6])
        kw_text = " ".join(kw_list)
        tokens_val = _tokenize_for_fts_safe(raw_text, kw_list)
        conn.execute(
            "INSERT INTO memories_fts(rowid, mem_id, scope, owner_uid, group_id, tokens, keywords, raw_text) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (mem_rowid, mem_id, scope, owner_uid, group_id, tokens_val, kw_text, raw_text),
        )
        count += 1
    return count


# ---------------------------------------------------------------------------
# Strict Schema v5 Fast-Path Check (MEM-H4)
# ---------------------------------------------------------------------------

def schema_exists(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta_kv'"
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def is_schema_ready_fast_path(conn: sqlite3.Connection) -> bool:
    """Return True ONLY when Schema v5 and all mandatory migration stamps are complete."""
    try:
        uv_row = conn.execute("PRAGMA user_version").fetchone()
        uv = int(uv_row[0]) if uv_row else 0
        if uv < SCHEMA_VERSION_INT:
            return False
        if not schema_exists(conn):
            return False
        req_keys = tuple(k for k, _ in _FAST_PATH_REQUIRED_META)
        ph = ",".join("?" for _ in req_keys)
        rows = conn.execute(
            f"SELECT key, value FROM meta_kv WHERE key IN ({ph})",
            req_keys,
        ).fetchall()
        found = {str(r[0]): str(r[1] or "") for r in rows}
        for k, expected in _FAST_PATH_REQUIRED_META:
            if found.get(k) != expected:
                return False
        return True
    except sqlite3.Error:
        return False


# ---------------------------------------------------------------------------
# Backfill Helpers (Idempotent, Transaction-Safe)
# ---------------------------------------------------------------------------

def _read_deleted_watermarks(conn: sqlite3.Connection) -> dict[str, int]:
    watermarks: dict[str, int] = {}
    pfx = USER_DELETED_WATERMARK_PREFIX
    like_pat = f"{normalize.escape_like(pfx)}%"
    for row in conn.execute(
        "SELECT key, value FROM meta_kv WHERE key LIKE ? ESCAPE '\\'",
        (like_pat,),
    ).fetchall():
        uid = normalize.sanitize_uid(str(row[0] or "")[len(pfx) :])
        ts_val = _safe_int_ts(row[1], 0)
        if uid and ts_val > 0:
            watermarks[uid] = max(watermarks.get(uid, 0), ts_val)
    for row in conn.execute(
        "SELECT target_id, MAX(created_at) FROM audit_logs "
        "WHERE action = 'delete_user_memory' AND target_id != '' "
        "GROUP BY target_id"
    ).fetchall():
        uid = normalize.sanitize_uid(row[0])
        ts_val = _safe_int_ts(row[1], 0)
        if uid and ts_val > 0:
            watermarks[uid] = max(watermarks.get(uid, 0), ts_val)
    return watermarks


def _backfill_group_members(conn: sqlite3.Connection, bot_qq: str) -> int:
    """Idempotently backfill ``group_members`` from ``raw_messages`` + ``profiles``, excluding bot & deleted users."""
    deleted_ts = _read_deleted_watermarks(conn)

    # Purge any existing bot entries from group_members
    if bot_qq:
        conn.execute(
            "DELETE FROM group_members WHERE LOWER(user_id) = 'bot' OR user_id = ?",
            (bot_qq,),
        )
    else:
        conn.execute("DELETE FROM group_members WHERE LOWER(user_id) = 'bot'")

    pairs: dict[tuple[str, str], int] = {}

    def _record(raw_gid: Any, raw_uid: Any, raw_ts: Any) -> None:
        gid = normalize.sanitize_uid(raw_gid)
        uid = normalize.sanitize_uid(raw_uid)
        if not gid or not uid:
            return
        if uid.lower() == "bot" or (bot_qq and uid == bot_qq):
            return
        ts_val = _safe_int_ts(raw_ts, 0)
        del_cut = deleted_ts.get(uid, 0)
        if del_cut > 0 and ts_val <= del_cut:
            return
        key = (gid, uid)
        prev = pairs.get(key)
        if prev is None or ts_val > prev:
            pairs[key] = ts_val

    for row in conn.execute(
        "SELECT group_id, sender_uid, MAX(ts) "
        "FROM raw_messages "
        "WHERE group_id != '' AND sender_uid != '' AND role = 'user' AND LOWER(sender_uid) != 'bot' "
        "GROUP BY group_id, sender_uid"
    ).fetchall():
        _record(row[0], row[1], row[2])

    for row in conn.execute(
        "SELECT entity_id, seen_groups_json, last_seen_ts "
        "FROM profiles WHERE scope = 'user_public'"
    ).fetchall():
        uid = normalize.sanitize_uid(row[0])
        if not uid or uid.lower() == "bot" or (bot_qq and uid == bot_qq):
            continue
        ts_val = _safe_int_ts(row[2], 0)
        del_cut = deleted_ts.get(uid, 0)
        if del_cut > 0 and ts_val <= del_cut:
            continue
        for raw_g in _json_loads_list(row[1]):
            _record(raw_g, uid, ts_val)

    if not pairs:
        return 0
    rows_to_upsert = [(gid, uid, ts_val) for (gid, uid), ts_val in pairs.items()]
    conn.executemany(
        "INSERT INTO group_members(group_id, user_id, last_seen_ts) VALUES (?, ?, ?) "
        "ON CONFLICT(group_id, user_id) DO UPDATE SET last_seen_ts = MAX(group_members.last_seen_ts, excluded.last_seen_ts)",
        rows_to_upsert,
    )
    return len(rows_to_upsert)


def _backfill_handoff_participants(conn: sqlite3.Connection, bot_qq: str) -> int:
    """Idempotently populate ``session_handoffs.participant_uids_json`` via one indexed JOIN."""
    rows = conn.execute(
        "SELECT h.window_id, rm.sender_uid "
        "FROM session_handoffs AS h "
        "JOIN raw_messages AS rm "
        "  ON rm.chat_key = h.chat_key "
        " AND rm.id BETWEEN h.msg_start_id AND h.msg_end_id "
        "WHERE h.participant_uids_json = '[]' "
        "  AND h.msg_start_id > 0 "
        "  AND h.msg_end_id >= h.msg_start_id "
        "  AND rm.role = 'user' "
        "  AND rm.sender_uid != '' "
        "  AND LOWER(rm.sender_uid) != 'bot'"
    ).fetchall()
    by_win: dict[str, set[str]] = {}
    for row in rows:
        wid = str(row[0] or "").strip()
        uid = normalize.sanitize_uid(row[1])
        if not wid or not uid:
            continue
        if uid.lower() == "bot" or (bot_qq and uid == bot_qq):
            continue
        bucket = by_win.get(wid)
        if bucket is None:
            by_win[wid] = {uid}
        else:
            bucket.add(uid)
    if not by_win:
        return 0
    updates = [
        (_json_dumps_compact(sorted(uids)), wid)
        for wid, uids in by_win.items()
        if uids
    ]
    conn.executemany(
        "UPDATE session_handoffs SET participant_uids_json = ? WHERE window_id = ?",
        updates,
    )
    return len(updates)


# ---------------------------------------------------------------------------
# Atomic Schema v5 Creation & v4 -> v5 Migration
# ---------------------------------------------------------------------------

def ensure_schema(
    conn: sqlite3.Connection,
    *,
    retries: int = 5,
    bot_qq_id: str | None = None,
) -> None:
    """Create Schema v5 tables/indexes and atomically migrate v2/v3/v4 DBs inside ``BEGIN IMMEDIATE``."""
    attempts = max(1, int(retries))
    if bot_qq_id is None:
        try:
            from hakimi.infra import env as _h_env
            raw_bot_qq = _h_env.snapshot_env().get("BOT_QQ_ID", "")
        except Exception:
            raw_bot_qq = os.environ.get("BOT_QQ_ID", "")
    else:
        raw_bot_qq = bot_qq_id
    eff_bot_qq = normalize.sanitize_uid(raw_bot_qq)

    for attempt in range(attempts):
        started = False
        try:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
                started = True

            cur_ts = int(time.time())

            # 1. Create base tables & fresh-DB indexes
            for stmt in SCHEMA_STATEMENTS:
                conn.execute(stmt)

            # 2. Additive columns for v2/v3/v4/v5 live DBs (strictly guarded via PRAGMA table_info)
            prof_cols = _table_columns(conn, "profiles")
            added_profile_updated_at = False
            if "profile_updated_at" not in prof_cols:
                conn.execute(
                    "ALTER TABLE profiles ADD COLUMN profile_updated_at INTEGER NOT NULL DEFAULT 0"
                )
                added_profile_updated_at = True
            if added_profile_updated_at or not _get_meta(conn, "mig:profile_updated_at"):
                conn.execute(
                    "UPDATE profiles SET profile_updated_at = updated_at "
                    "WHERE profile_updated_at = 0 AND (summary != '' OR relationship != '')"
                )
                _set_meta(conn, "mig:profile_updated_at", "1", cur_ts)

            memory_cols = _table_columns(conn, "memories")
            if "ended_at" not in memory_cols:
                conn.execute("ALTER TABLE memories ADD COLUMN ended_at INTEGER NOT NULL DEFAULT 0")
                archived_rows = conn.execute(
                    "SELECT id, history_json, updated_at FROM memories WHERE status = 'archived'"
                ).fetchall()
                for row in archived_rows:
                    history = _json_loads_list(row[1])
                    last_entry = history[-1] if history else None
                    if isinstance(last_entry, dict) and last_entry.get("action") == "end":
                        end_ts = _safe_int_ts(last_entry.get("ts"), _safe_int_ts(row[2], cur_ts))
                        conn.execute(
                            "UPDATE memories SET status = 'ended', ended_at = ? WHERE id = ?",
                            (end_ts, row[0]),
                        )

            raw_cols = _table_columns(conn, "raw_messages")
            for col_name, col_ddl in (
                ("event_uid", "TEXT NOT NULL DEFAULT ''"),
                ("content_sha256", "TEXT NOT NULL DEFAULT ''"),
                ("corrects_event_uid", "TEXT NOT NULL DEFAULT ''"),
                ("dlq_error", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in raw_cols:
                    conn.execute(f"ALTER TABLE raw_messages ADD COLUMN {col_name} {col_ddl}")

            for col_name, col_ddl in (
                ("source_event_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("provenance", "TEXT NOT NULL DEFAULT 'user_stated'"),
                ("root_lineage_id", "TEXT NOT NULL DEFAULT ''"),
                ("wiki_version", "INTEGER NOT NULL DEFAULT 1"),
                ("conflict_group_id", "TEXT NOT NULL DEFAULT ''"),
                ("confidence", "REAL NOT NULL DEFAULT 0.8"),
                ("disclosure_policy", "TEXT NOT NULL DEFAULT 'normal'"),
                ("evidence_origin", "TEXT NOT NULL DEFAULT 'legacy_v3'"),
                ("distinct_sessions_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("retracted_at", "INTEGER NOT NULL DEFAULT 0"),
                # event chains: the memory this one follows (起因→经过→结果); '' = none
                ("follows_id", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in memory_cols:
                    conn.execute(f"ALTER TABLE memories ADD COLUMN {col_name} {col_ddl}")

            rel_cols = _table_columns(conn, "relations")
            if "evidence_origin" not in rel_cols:
                conn.execute(
                    "ALTER TABLE relations ADD COLUMN evidence_origin TEXT NOT NULL DEFAULT 'legacy_v3'"
                )

            handoff_cols = _table_columns(conn, "session_handoffs")
            if "participant_uids_json" not in handoff_cols:
                conn.execute(
                    "ALTER TABLE session_handoffs ADD COLUMN participant_uids_json TEXT NOT NULL DEFAULT '[]'"
                )

            wv_cols = _table_columns(conn, "wiki_versions")
            if "staged_at" not in wv_cols:
                conn.execute(
                    "ALTER TABLE wiki_versions ADD COLUMN staged_at INTEGER NOT NULL DEFAULT 0"
                )

            # 3. Legacy v4 + new v5 indexes (IF NOT EXISTS)
            for idx_stmt in (
                "CREATE INDEX IF NOT EXISTS idx_raw_messages_event_uid ON raw_messages(event_uid)",
                "CREATE INDEX IF NOT EXISTS idx_memories_wiki_status ON memories(status, wiki_version)",
                "CREATE INDEX IF NOT EXISTS idx_memories_lineage ON memories(root_lineage_id)",
                "CREATE INDEX IF NOT EXISTS idx_memories_follows ON memories(follows_id)",
                "CREATE INDEX IF NOT EXISTS idx_memories_superseded_by ON memories(superseded_by)",
                "CREATE INDEX IF NOT EXISTS idx_raw_messages_ts ON raw_messages(ts)",
                "CREATE INDEX IF NOT EXISTS idx_recall_traces_created_at ON recall_traces(created_at)",
                "CREATE INDEX IF NOT EXISTS idx_audit_logs_action_ts ON audit_logs(action, created_at)",
                "CREATE INDEX IF NOT EXISTS idx_memories_status_scope_owner_grp_upd "
                "ON memories(status, scope, owner_uid, group_id, updated_at)",
                "CREATE INDEX IF NOT EXISTS idx_memories_scope_status_occurred "
                "ON memories(scope, status, occurred_at)",
                # Schema v5 indexes
                "CREATE INDEX IF NOT EXISTS idx_memories_status_dp_scope "
                "ON memories(status, disclosure_policy, scope, owner_uid)",
                "CREATE INDEX IF NOT EXISTS idx_tombstones_scope_owner_fk "
                "ON memory_tombstones(scope, owner_uid, group_id, fact_key, retracted_at_ts DESC)",
                "CREATE INDEX IF NOT EXISTS idx_raw_messages_dlq "
                "ON raw_messages(distilled, chat_key, ts DESC) WHERE distilled = 3",
                "CREATE INDEX IF NOT EXISTS idx_group_members_group_seen "
                "ON group_members(group_id, last_seen_ts DESC)",
            ):
                conn.execute(idx_stmt)

            # 4. Ensure baseline wiki version 1 row exists
            if conn.execute("SELECT 1 FROM wiki_versions LIMIT 1").fetchone() is None:
                conn.execute(
                    "INSERT INTO wiki_versions(version, status, model, parent_version, "
                    "validation_report_json, created_at, activated_at, staged_at) "
                    "VALUES (1, 'active', 'baseline', 0, '{}', ?, ?, ?)",
                    (cur_ts, cur_ts, cur_ts),
                )

            # 5. Idempotent v5 backfills
            v5_done = _get_meta(conn, "mig:v5_complete") == "1"

            if (not v5_done) or (_get_meta(conn, "mig:backfill_raw_event_uid") != "1"):
                conn.execute(
                    "UPDATE raw_messages SET event_uid = 'legacy_raw:' || id "
                    "WHERE event_uid = '' OR event_uid IS NULL"
                )
                _set_meta(conn, "mig:backfill_raw_event_uid", "1", cur_ts)

            if not v5_done:
                # Sanitize corrupt memories.confidence (NaN/NULL/<0/>1 -> 0.8)
                conn.execute(
                    "UPDATE memories SET confidence = 0.8 "
                    "WHERE confidence IS NULL "
                    "   OR typeof(confidence) NOT IN ('real', 'integer') "
                    "   OR confidence < 0.0 "
                    "   OR confidence > 1.0 "
                    "   OR confidence != confidence"
                )
                # Historical false-claim retractions -> status='retracted' + retracted_at
                conn.execute(
                    "UPDATE memories "
                    "SET status = 'retracted', "
                    "    retracted_at = CASE WHEN ended_at > 0 THEN ended_at ELSE updated_at END "
                    "WHERE status IN ('archived', 'ended') "
                    "  AND (instr(history_json, '\"retract_false_claim\":true') > 0 "
                    "       OR instr(history_json, '\"retract_false_claim\": true') > 0)"
                )

            if _get_meta(conn, "mig:group_members_backfilled") != "1":
                _backfill_group_members(conn, eff_bot_qq)
                _set_meta(conn, "mig:group_members_backfilled", "1", cur_ts)

            if _get_meta(conn, "mig:handoff_participants_backfilled") != "1":
                _backfill_handoff_participants(conn, eff_bot_qq)
                _set_meta(conn, "mig:handoff_participants_backfilled", "1", cur_ts)

            # 6. Rebuild strict rowid-aligned FTS5 (active/archived/ended & disclosure_policy != 'never')
            if (not v5_done) or (_get_meta(conn, "mig:fts_rowid_aligned") != "1"):
                rebuild_fts_index(conn)
                _set_meta(conn, "mig:index_archived_memories", "1", cur_ts)
                _set_meta(conn, "mig:fts_rowid_aligned", "1", cur_ts)
            elif _get_meta(conn, "mig:index_archived_memories") != "1":
                missing_arch = conn.execute(
                    "SELECT id, scope, owner_uid, group_id, text, keywords_json, status, disclosure_policy "
                    "FROM memories "
                    "WHERE status = 'archived' "
                    "  AND COALESCE(disclosure_policy, 'normal') != 'never' "
                    "  AND id NOT IN (SELECT mem_id FROM memories_fts WHERE mem_id IS NOT NULL)"
                ).fetchall()
                for row in missing_arch:
                    sync_memory_fts(conn, row)
                _set_meta(conn, "mig:index_archived_memories", "1", cur_ts)

            # 7. Atomically stamp all Schema v5 markers + PRAGMA user_version = 5
            _set_meta(conn, "mig:backfill_raw_event_uid", "1", cur_ts)
            _set_meta(conn, "mig:fts_rowid_aligned", "1", cur_ts)
            _set_meta(conn, "mig:group_members_backfilled", "1", cur_ts)
            _set_meta(conn, "mig:handoff_participants_backfilled", "1", cur_ts)
            _set_meta(conn, "mig:v5_complete", "1", cur_ts)
            _set_meta(conn, "schema_version", SCHEMA_VERSION, cur_ts)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION_INT}")

            if started:
                conn.execute("COMMIT")
            return
        except sqlite3.OperationalError as exc:
            if started and conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            if _is_locked_error(exc) and attempt + 1 < attempts:
                time.sleep(min(2.0, 0.05 * (2 ** attempt)))
                continue
            raise
        except BaseException:
            if started and conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise


__all__ = [
    "FTS_INDEXABLE_STATUSES",
    "RAW_DISTILLED_DLQ",
    "RAW_DISTILLED_DONE",
    "RAW_DISTILLED_PENDING",
    "RAW_DISTILLED_WEBUI_CLEARED",
    "SCHEMA_STATEMENTS",
    "SCHEMA_VERSION",
    "SCHEMA_VERSION_INT",
    "USER_DELETED_WATERMARK_PREFIX",
    "USER_MEMORY_DELETE_GENERATION",
    "VALID_DISCLOSURE_POLICIES",
    "VALID_PROVENANCES",
    "delete_memory_fts",
    "ensure_schema",
    "is_schema_ready_fast_path",
    "rebuild_fts_index",
    "schema_exists",
    "sync_memory_fts",
]

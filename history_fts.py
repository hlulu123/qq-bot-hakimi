"""Jieba pre-tokenised FTS5 side index for the local chat archive (word-boundary history search).

Ported from the offline "hakimi_v3/search.py" candidate, adapted to the EXISTING ``messages`` table
(runtime.db / chat_history.db). No new database is created; three small side objects live next to
``messages`` in the same file:

  hk_terms        FTS5 table holding jieba ``cut_for_search`` tokens (rowid = messages.id)
  hk_pending      ids whose tokens still need (re)building; filled by triggers on ``messages``
  hk_search_meta  analyzer version; a different jieba / normaliser rebuilds the index

``chat_history`` asks, per search term, which ``messages.id`` contain the term as a whole jieba word
(so 京东 no longer matches 北京东路) and keeps its own scoping, recall filtering and ranking.
User text never becomes an FTS expression: only quoted jieba words are matched.

Everything fails soft: when jieba or FTS5 is missing, or the switch ``CHAT_HISTORY_JIEBA_FTS=0``,
callers fall back to plain substring matching.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
import unicodedata

try:  # optional dependency (pip install jieba==0.42.1)
    import jieba as _jieba  # type: ignore
except Exception:  # pragma: no cover - exercised when jieba is not installed
    _jieba = None

_ANALYZER = "hk-jieba-nfkc-v1:" + str(getattr(_jieba, "__version__", "missing"))
_tok_lock = threading.Lock()
_tokenizer = None
_ready_dbs = set()
_WORD_RE = re.compile(r"\w", re.UNICODE)


def enabled():
    """Switch CHAT_HISTORY_JIEBA_FTS (live bot.env + external environment; default on)."""
    try:
        import bot_env

        return bot_env.env_bool("CHAT_HISTORY_JIEBA_FTS", True)
    except Exception:
        v = str(os.environ.get("CHAT_HISTORY_JIEBA_FTS", "1")).strip().lower()
        return v not in ("0", "false", "off", "no")


def normalize(text):
    return unicodedata.normalize("NFKC", str(text or "")).casefold()


def _get_tokenizer():
    global _tokenizer
    if _jieba is None:
        return None
    if _tokenizer is None:
        with _tok_lock:
            if _tokenizer is None:
                try:
                    import logging

                    _jieba.setLogLevel(logging.WARNING)
                    t = _jieba.Tokenizer()
                    t.initialize()
                    _tokenizer = t
                except Exception:
                    return None
    return _tokenizer


def word_freq(word):
    """How common ``word`` is in jieba's dictionary (0 = not a word); ``None`` when jieba is missing."""
    tok = _get_tokenizer()
    return None if tok is None else int(tok.FREQ.get(normalize(word)) or 0)


def unavailable_reason():
    """``None`` when jieba search can run, else a short machine reason."""
    if not enabled():
        return "disabled"
    if _get_tokenizer() is None:
        return "jieba_unavailable"
    return None


def doc_tokens(text):
    tok = _get_tokenizer()
    return " ".join(w for w in tok.cut_for_search(normalize(text)) if w.strip() and _WORD_RE.search(w))


def scope_token(chat_key):
    """Opaque per-chat token stored in ``hk_terms.scope`` (keeps chat keys out of the FTS vocabulary)."""
    return "c" + hashlib.sha256(str(chat_key).encode("utf-8")).hexdigest()[:24]


def _q(word):
    return '"' + word.replace('"', '""') + '"'


def match_expr(terms, any_terms=False):
    """Build an FTS5 expression from user terms using ONLY quoted jieba words.

    * one jieba word  -> the word itself, OR all of its search sub-words (柠檬塔 style new words)
    * several words   -> NEAR(w1 w2 ..., 2) so 北京烤鸭 still finds 北京的烤鸭
    Returns ``None`` when a term yields no indexable word (pure punctuation/emoji).
    """
    tok = _get_tokenizer()
    if tok is None:
        return None
    parts = []
    for term in terms:
        t = normalize(term)
        words = [w for w in tok.cut(t) if w.strip() and _WORD_RE.search(w)]
        if not words:
            if any_terms:
                continue
            return None
        if len(words) == 1:
            w = words[0]
            subs = [s for s in tok.cut_for_search(w) if s != w and s.strip() and _WORD_RE.search(s)]
            if len(subs) >= 2:
                parts.append("(" + _q(w) + " OR (" + " AND ".join(_q(s) for s in subs) + "))")
            else:
                parts.append(_q(w))
        else:
            parts.append("NEAR(" + " ".join(_q(w) for w in words) + ", 2)")
    return (" OR " if any_terms else " AND ").join(parts) if parts else None


# ---------------------------------------------------------------------------
# Setup / maintenance (adds side tables to the existing archive file only)
# ---------------------------------------------------------------------------


def _db_key(conn):
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        return str(row[2] or "") or str(id(conn))
    except Exception:
        return str(id(conn))


def _index_current(conn):
    try:
        return bool(
            conn.execute("SELECT 1 FROM hk_search_meta WHERE analyzer = ?", (_ANALYZER,)).fetchone()
            and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hk_terms'").fetchone()
        )
    except sqlite3.Error:
        return False


def ensure(conn, reset=False):
    """Create side tables / triggers (``conn`` must be in autocommit mode). Returns ``None`` or a reason."""
    reason = unavailable_reason()
    if reason:
        return reason
    key = _db_key(conn)
    try:
        if not reset and _index_current(conn):
            _ready_dbs.add(key)
            return None
        _ready_dbs.discard(key)
        conn.execute("SAVEPOINT hk_setup")
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS hk_terms USING fts5("
                "scope, words, tokenize='unicode61 remove_diacritics 0')"
            )
            conn.execute("CREATE TABLE IF NOT EXISTS hk_search_meta (analyzer TEXT PRIMARY KEY)")
            conn.execute("CREATE TABLE IF NOT EXISTS hk_pending (id INTEGER PRIMARY KEY, chat_key TEXT NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS hk_pending_ck ON hk_pending(chat_key, id)")
            conn.execute(
                "CREATE TRIGGER IF NOT EXISTS hk_terms_ai AFTER INSERT ON messages BEGIN "
                "INSERT OR IGNORE INTO hk_pending(id, chat_key) VALUES (NEW.id, NEW.chat_key); END"
            )
            conn.execute(
                "CREATE TRIGGER IF NOT EXISTS hk_terms_au AFTER UPDATE OF text, chat_key ON messages BEGIN "
                "DELETE FROM hk_terms WHERE rowid = OLD.id; "
                "INSERT OR REPLACE INTO hk_pending(id, chat_key) VALUES (NEW.id, NEW.chat_key); END"
            )
            conn.execute(
                "CREATE TRIGGER IF NOT EXISTS hk_terms_ad AFTER DELETE ON messages BEGIN "
                "DELETE FROM hk_terms WHERE rowid = OLD.id; "
                "DELETE FROM hk_pending WHERE id = OLD.id; END"
            )
            conn.execute("DELETE FROM hk_terms")
            conn.execute("DELETE FROM hk_pending")
            conn.execute("INSERT INTO hk_pending(id, chat_key) SELECT id, chat_key FROM messages")
            conn.execute("DELETE FROM hk_search_meta")
            conn.execute("INSERT INTO hk_search_meta VALUES (?)", (_ANALYZER,))
            conn.execute("RELEASE hk_setup")
        except BaseException:
            conn.execute("ROLLBACK TO hk_setup")
            conn.execute("RELEASE hk_setup")
            raise
        _ready_dbs.add(key)
        return None
    except sqlite3.OperationalError as exc:
        if "fts5" in str(exc).lower():
            return "fts5_unavailable"
        return "setup_failed"
    except Exception:
        return "setup_failed"


def sync(conn, chat_key=None, max_rows=None):
    """Tokenise pending rows (optionally one chat only) in batches of 256."""
    done = 0
    filt, args = ("", ()) if chat_key is None else ("WHERE p.chat_key = ?", (chat_key,))
    while True:
        batch = conn.execute(
            "SELECT m.id, m.chat_key, m.text FROM hk_pending p JOIN messages m ON m.id = p.id "
            f"{filt} ORDER BY p.id LIMIT 256",
            args,
        ).fetchall()
        if not batch:
            # orphan pending ids (message deleted between enqueue and sync)
            conn.execute("DELETE FROM hk_pending WHERE id NOT IN (SELECT id FROM messages)")
            return done
        docs = [(scope_token(ck), doc_tokens(txt), rid) for rid, ck, txt in batch]
        conn.execute("SAVEPOINT hk_sync")
        try:
            conn.executemany("DELETE FROM hk_terms WHERE rowid = ?", [(d[2],) for d in docs])
            conn.executemany("INSERT INTO hk_terms(scope, words, rowid) VALUES (?, ?, ?)", docs)
            conn.executemany("DELETE FROM hk_pending WHERE id = ?", [(d[2],) for d in docs])
            conn.execute("RELEASE hk_sync")
        except BaseException:
            conn.execute("ROLLBACK TO hk_sync")
            conn.execute("RELEASE hk_sync")
            raise
        done += len(docs)
        if max_rows is not None and done >= max_rows:
            return done


def prepare(conn, chat_key):
    """Make sure the index exists and covers ``chat_key``. Returns ``None`` or a reason string."""
    reason = ensure(conn)
    if reason:
        return reason
    try:
        sync(conn, chat_key)
    except Exception:
        return "sync_failed"
    return None

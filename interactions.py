"""Who talks with whom in a group: reply / @ counts between members, read from the chat log.

The chat log (runtime.db ``messages``) keeps ``reply_to_id`` and renders an @ as ``@<QQ>``, so every
message says whom it was aimed at. Counting those per pair gives a social map that exists for every
active member, unlike the explicit relations the memory extractor records ("我和老王是室友"), which
are rare. A count is not a relationship (two people who argue every day reply a lot too): it is shown
as 常来往 next to the recorded relations, never stored as one.

Pure reads, cached per group for a few minutes; recalled / hidden messages and the bot itself are left out.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_DAYS = 30
CACHE_TTL_SECS = 600.0
_AT_RE = re.compile(r"(?<![\w@])@(\d{5,12})(?!\d)")
_cache: Dict[Tuple[str, str, int, str], Tuple[float, Dict[str, Any]]] = {}
_cache_lock = threading.Lock()


def _hidden_ids(conn: sqlite3.Connection, chat_key: str) -> set:
    try:
        return {str(x[0]) for x in conn.execute("SELECT message_id FROM hk_recalled WHERE chat_key = ?", (chat_key,))}
    except sqlite3.Error:
        return set()


def _compute(db_path: str, chat_key: str, since_ts: int, bot_qq: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"pairs": {}, "names": {}, "by_uid": {}}
    if not db_path or not os.path.exists(db_path):
        return out
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return out
    try:
        hidden = _hidden_ids(conn, chat_key)
        rows = conn.execute(
            "SELECT message_id, user_id, sender_name, is_bot, reply_to_id, text, ts FROM messages "
            "WHERE chat_key = ? AND ts >= ? ORDER BY id",
            (chat_key, int(since_ts)),
        ).fetchall()
        author: Dict[str, str] = {}
        names: Dict[str, str] = {}
        for mid, uid, name, is_bot, _r, _t, _ts in rows:
            uid = str(uid or "")
            author[str(mid)] = "" if int(is_bot or 0) else uid
            if uid and name and not int(is_bot or 0):
                names[uid] = str(name)
        missing = sorted({str(r[4]) for r in rows if r[4] and str(r[4]) not in author})
        for i in range(0, len(missing), 400):
            chunk = missing[i : i + 400]
            ph = ",".join("?" * len(chunk))
            for mid, uid, is_bot in conn.execute(
                f"SELECT message_id, user_id, is_bot FROM messages WHERE chat_key = ? AND message_id IN ({ph})",
                (chat_key, *chunk),
            ):
                author[str(mid)] = "" if int(is_bot or 0) else str(uid or "")
    except sqlite3.Error:
        return out
    finally:
        conn.close()

    bot = str(bot_qq or "")
    pairs: Dict[Tuple[str, str], Dict[str, int]] = {}
    for mid, uid, _name, is_bot, reply_to, text, ts in rows:
        uid = str(uid or "")
        if not uid or uid == bot or int(is_bot or 0) or str(mid) in hidden:
            continue
        targets: Dict[str, str] = {}
        if reply_to and str(reply_to) not in hidden:
            t = author.get(str(reply_to), "")
            if t:
                targets[t] = "reply"
        for m in _AT_RE.finditer(str(text or "")):
            targets.setdefault(m.group(1), "at")
        for t, how in targets.items():
            if not t or t == uid or t == bot:
                continue
            key = (uid, t) if uid < t else (t, uid)
            p = pairs.setdefault(key, {"n": 0, "reply": 0, "at": 0, "last": 0})
            p["n"] += 1
            p[how] += 1
            p["last"] = max(p["last"], int(ts or 0))
    by_uid: Dict[str, List[Tuple[str, int, int]]] = {}
    for (a, b), p in pairs.items():
        by_uid.setdefault(a, []).append((b, p["n"], p["last"]))
        by_uid.setdefault(b, []).append((a, p["n"], p["last"]))
    for lst in by_uid.values():
        lst.sort(key=lambda x: (-x[1], -x[2], x[0]))
    out.update(pairs=pairs, names=names, by_uid=by_uid)
    return out


def pair_counts(
    db_path: str,
    chat_key: str,
    *,
    days: int = DEFAULT_DAYS,
    bot_qq: str = "",
    now_ts: Optional[float] = None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """``{"pairs": {(a, b): {n, reply, at, last}}, "names": {uid: name}, "by_uid": {uid: [(other, n, last)]}}``."""
    now = float(now_ts if now_ts is not None else time.time())
    key = (os.path.abspath(str(db_path or "")), str(chat_key or ""), int(days), str(bot_qq or ""))
    if use_cache:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_SECS:
            return hit[1]
    data = _compute(key[0], key[1], int(now - max(1, int(days)) * 86400), key[3])
    if use_cache:
        with _cache_lock:
            if len(_cache) > 64:
                _cache.clear()
            _cache[key] = (now, data)
    return data


def partners_for(
    db_path: str,
    chat_key: str,
    uids: Iterable[str],
    *,
    bot_qq: str = "",
    top: int = 3,
    min_count: int = 3,
    days: int = DEFAULT_DAYS,
    now_ts: Optional[float] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """For each uid, the members it traded the most replies / @ with: [{uid, name, n}] (≥ ``min_count``)."""
    data = pair_counts(db_path, chat_key, days=days, bot_qq=bot_qq, now_ts=now_ts)
    names = data.get("names") or {}
    out: Dict[str, List[Dict[str, Any]]] = {}
    for u in dict.fromkeys(str(x) for x in uids if x):
        lst = [(o, n) for o, n, _ in (data.get("by_uid") or {}).get(u, []) if n >= min_count][: max(0, top)]
        if lst:
            out[u] = [{"uid": o, "name": names.get(o, ""), "n": n} for o, n in lst]
    return out


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


__all__ = ["DEFAULT_DAYS", "clear_cache", "pair_counts", "partners_for"]

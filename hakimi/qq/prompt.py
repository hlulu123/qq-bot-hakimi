"""V4 prompt assembly, concurrent 4-way pre-processing, security fences & taint tracking.

Depends ONLY on ``hakimi.infra``, ``hakimi.store``, ``user_memory``, and root domain
helpers (``prompt_spec``, ``prompt_diet``, ``skill_cards``, ``qq_actions``). Never imports
``hakimi.acp`` or ``hakimi.daemons`` (media normalization is injected as an async callback).
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import datetime
import hashlib
import inspect
import json
import os
import re
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set, Tuple

from hakimi.infra import env as _env
from hakimi.infra import http as _http
from hakimi.infra import permissions as _perm
from hakimi.infra import plugins as _plugins
from hakimi.infra import sanitize as _san
from hakimi.store import messages as _store_msgs
from hakimi.store import sessions as _store_sess
import onebot_common as _onebot_common
import prompt_diet as _prompt_diet
import prompt_spec as _prompt_spec
import qq_actions as _qq_actions
import skill_cards as _skill_cards
import user_memory as _user_memory
import call_detect as _call
import group_state as _group_state

from . import onebot as _onebot
from . import style_guard as _style_guard

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))
MAX_RAW_IMAGE_BYTES = 12 * 1024 * 1024
_REPLY_PREFIX_STRIP_RE = re.compile(r"^(?:\[回复(?:消息)?#[^\[\]]+\]\s*)+")
_CONTEXT_IMAGE_CUE_RE = re.compile(
    r"图|表情|截图|照片|壁纸|头像|立绘|翻译|识别|OCR|看看|看下|这个|这张|那张|上面|刚发|啥意思|什么意思|哪个\s*ai",
    re.IGNORECASE,
)
_ADMIN_DM_MEMORY_CUE_RE = re.compile(
    r"群|谁|记得|印象|档案|上次|之前|昨天|前天|动态|汇总|总结|发生了什么|聊了什么|老梗|偏好|知识页|记忆",
    re.IGNORECASE,
)

NormalizeImageFn = Callable[[bytes], Awaitable[Dict[str, Any]]]


def _should_run_admin_dm_memory(query_text: str) -> bool:
    """Return True iff an Admin DM message asks about group recaps, people, or past memories."""
    q = str(query_text or "").strip()
    if not q:
        return False
    if _ADMIN_DM_MEMORY_CUE_RE.search(q):
        return True
    try:
        from memory_engine import tokenizer as _mem_tok
        now_dt = datetime.datetime.now(TZ_CN)
        intent = _mem_tok.detect_admin_recap_intent(q, known_groups=None, now_dt=now_dt)
        if isinstance(intent, dict) and (intent.get("is_recap") or intent.get("is_cross_group")):
            return True
    except Exception:
        pass
    return False


@dataclasses.dataclass
class PreparedTurn:
    blocks: List[Dict[str, Any]]
    downloaded_images: List[bytes]
    tainted: bool
    taint_reasons: List[str]
    allow_web_search: bool
    stage_ms: Dict[str, int]
    recent_context: List[Dict[str, Any]]
    sender_name: str
    actor_role: str
    is_admin_dm: bool
    plain_text: str
    memory_text: str
    allow_local_tools: bool = False
    peer_uids: List[str] = dataclasses.field(default_factory=list)
    allowed_caps: Set[str] = dataclasses.field(default_factory=set)
    loaded_skills: Set[str] = dataclasses.field(default_factory=set)
    enabled_plugins: Dict[str, bool] = dataclasses.field(default_factory=dict)
    prompt_mode: str = "v4"
    history_watermark_ts: float = 0.0
    history_watermark_msg_id: str = ""
    status_header_params: Dict[str, Any] = dataclasses.field(default_factory=dict)
    attached_image_mids: List[str] = dataclasses.field(default_factory=list)
    emitted_member_entries: List[str] = dataclasses.field(default_factory=list)
    expanded_forward_mids: List[str] = dataclasses.field(default_factory=list)
    unseen_omitted_count: int = 0

    @property
    def untrusted_taint(self) -> List[str]:
        return list(self.taint_reasons) if self.tainted else []

    @property
    def history_watermark(self) -> Tuple[float, str]:
        return (self.history_watermark_ts, self.history_watermark_msg_id)


_ATTR_SENDER_STRIP_RE = re.compile(r"[<>＜＞\"'＂＇\r\n\x00]+")
_ATTR_ID_LEAD_RE = re.compile(r"^[0-9A-Za-z_.-]{1,64}")


def _num_mid(mid: Any) -> Tuple[int, int, str]:
    """Numeric-first sort key for OneBot ``message_id`` values (SYS-M10)."""
    s = str(mid or "").strip()
    digits = s[1:] if s.startswith("-") else s
    if digits and digits.isascii() and digits.isdigit():
        return (0, int(s), s)
    return (1, 0, s)


def _is_row_after_watermark(
    row_ts: float,
    row_mid: str,
    since_ts: float,
    since_msg_id: str,
) -> bool:
    """Return True iff ``(row_ts, row_mid)`` is strictly newer than ``(since_ts, since_msg_id)``."""
    if since_ts <= 0.0:
        return True
    if row_ts > since_ts:
        return True
    if row_ts < since_ts:
        return False
    # Equal timestamp second: break tie strictly by message_id order when available
    if since_msg_id and row_mid:
        if row_mid == since_msg_id:
            return False
        return _num_mid(row_mid) > _num_mid(since_msg_id)
    return False


def _advance_watermark(
    cur_ts: float,
    cur_mid: str,
    cand_ts: float,
    cand_mid: str,
) -> Tuple[float, str]:
    """Monotonically advance ``(ts, msg_id)`` watermark."""
    if cand_ts <= 0.0:
        return (cur_ts, cur_mid)
    cmid = str(cand_mid or "").strip()
    if cand_ts > cur_ts:
        return (float(cand_ts), cmid)
    if cand_ts == cur_ts and cmid:
        if (not cur_mid) or (_num_mid(cmid) > _num_mid(cur_mid)):
            return (float(cand_ts), cmid)
    return (cur_ts, cur_mid)


# Slow-changing blocks (self memory, [群约定与群梗]) already shown to the current agy session.
# chat_key -> {"sid": session id, "sigs": {block: signature}, "turns": turns since last full send}
_STABLE_SENT: Dict[str, Dict[str, Any]] = {}
_STABLE_SENT_MAX = 2000


def _stable_blocks_to_send(
    chat_key: str, session_id: str, fresh: bool, sigs: Dict[str, str], refresh_turns: int
) -> Set[str]:
    """Names of the slow-changing blocks to (re)send this turn: all of them on a new session or every
    ``refresh_turns`` turns, otherwise only those whose content changed. ``refresh_turns<=0`` = always all."""
    if refresh_turns <= 0 or not chat_key or not session_id:
        return {k for k, v in sigs.items() if v}
    st = _STABLE_SENT.get(chat_key)
    if fresh or st is None or st.get("sid") != session_id or int(st.get("turns") or 0) >= refresh_turns:
        if len(_STABLE_SENT) >= _STABLE_SENT_MAX:
            _STABLE_SENT.clear()
        st = {"sid": session_id, "sigs": {}, "turns": 0}
        _STABLE_SENT[chat_key] = st
    st["turns"] = int(st.get("turns") or 0) + 1
    send: Set[str] = set()
    for name, sig in sigs.items():
        if not sig:
            st["sigs"][name] = ""
            continue
        if st["sigs"].get(name) != sig:
            send.add(name)
            st["sigs"][name] = sig
    return send


def _filter_history_rows(
    rows: List[Dict[str, Any]],
    *,
    session_is_fresh: bool = True,
    since_ts: float = 0.0,
    since_msg_id: str = "",
    min_after_ts: float = 0.0,
    cutoff_ts: float = 0.0,
    exclude_msg_ids: Optional[Set[str]] = None,
    max_items: int = 20,
) -> List[Dict[str, Any]]:
    """Apply chronological ordering, future-message cutoff, exclusion IDs, and delta watermark filtering."""
    excl = exclude_msg_ids or set()
    # Deduplicate by message_id (keeping latest entry) while preserving rows without message_id
    deduped: List[Dict[str, Any]] = []
    seen_mids: Dict[str, int] = {}
    for r in rows or ():
        if not isinstance(r, dict):
            continue
        rmid = str(r.get("message_id") or "").strip()
        if rmid:
            if rmid in seen_mids:
                deduped[seen_mids[rmid]] = r
                continue
            seen_mids[rmid] = len(deduped)
        deduped.append(r)

    deduped.sort(key=lambda r: (float(r.get("ts") or 0), _num_mid(r.get("message_id"))))

    filtered: List[Dict[str, Any]] = []
    is_delta = (not session_is_fresh) and (since_ts > 0.0)
    for r in deduped:
        rmid = str(r.get("message_id") or "").strip()
        if rmid and rmid in excl:
            continue
        rts = float(r.get("ts") or 0)
        if min_after_ts > 0.0 and rts <= min_after_ts:
            continue
        if cutoff_ts > 0.0 and rts > cutoff_ts:
            continue
        if is_delta and not _is_row_after_watermark(rts, rmid, since_ts, since_msg_id):
            continue
        filtered.append(r)

    return filtered[-max_items:] if max_items > 0 else filtered


def _format_member_map(
    rows: List[Dict[str, Any]],
    *,
    sender_name: str,
    user_id: str,
    bot_qq_id: str = "",
    max_members: int = 20,
    seen_member_entries: Optional[Set[str]] = None,
    emitted_out: Optional[List[str]] = None,
) -> str:
    """Render concise ``[成员] 昵称(QQ号)、...`` map for group turns aligned with ``prompt_spec.py``."""
    order: List[str] = []
    names: Dict[str, str] = {}
    bot_uid = str(bot_qq_id or "").strip()

    def _add(uid_raw: Any, name_raw: Any) -> None:
        uid = _safe_attr_id(uid_raw)
        if not uid or (bot_uid and uid == bot_uid):
            return
        safe_name = _safe_attr_sender(name_raw or uid, fallback=uid)[:24]
        if uid not in names:
            order.append(uid)
            names[uid] = safe_name
        elif safe_name and safe_name != uid:
            names[uid] = safe_name

    for r in rows:
        if not isinstance(r, dict) or r.get("is_bot"):
            continue
        _add(r.get("user_id"), r.get("sender_name"))
    _add(user_id, sender_name)

    if not order:
        return ""
    entries: List[str] = []
    for uid in order[:max_members]:
        tok = f"{uid}:{names[uid]}"
        if seen_member_entries is not None and tok in seen_member_entries:
            continue
        if emitted_out is not None and tok not in emitted_out:
            emitted_out.append(tok)
        entries.append(f"{names[uid]}({uid})")
    if not entries:
        return ""
    body = _san.neutralize_untrusted_delimiters("、".join(entries))
    return f"[成员] {body}" if body else ""


def render_v4_status_header_safe(*, allow_lookup: bool = True, **kwargs: Any) -> str:
    """Call ``prompt_spec.render_v4_status_header`` passing supported optional kwargs safely."""
    fn = _prompt_spec.render_v4_status_header
    call_kw = dict(kwargs)
    call_kw["allow_lookup"] = bool(allow_lookup)
    try:
        params = inspect.signature(fn).parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if not has_var_kw:
            call_kw = {k: v for k, v in call_kw.items() if k in params}
    except (TypeError, ValueError):
        pass
    return fn(**call_kw)


def _safe_attr_sender(val: Any, fallback: str = "群友") -> str:
    # B-R6 P1-1: Strip attribute-unsafe chars (quotes/angles/fullwidth) BEFORE sanitize_nickname
    # and loop to fixpoint so no post-sanitization deletion can resurrect spoofed tags or 【...】 headers.
    s = "" if val is None else str(val)
    for _ in range(4):
        prev = s
        s = _ATTR_SENDER_STRIP_RE.sub("", s)
        s = _prompt_diet.sanitize_nickname(s, fallback=fallback, max_len=40)
        s = _san.sanitize_untrusted_text(s, single_line=True, max_len=40)
        s = _ATTR_SENDER_STRIP_RE.sub("", s).replace("[", "［").replace("]", "］").strip()
        if s == prev:
            break
    if s:
        s = _prompt_diet.sanitize_nickname(s, fallback=fallback, max_len=40)
        s = _ATTR_SENDER_STRIP_RE.sub("", s).replace("[", "［").replace("]", "］").strip()
    return s or fallback


def _safe_attr_id(val: Any) -> str:
    m = _ATTR_ID_LEAD_RE.match(str(val or "").strip())
    return m.group(0) if m else ""


def _format_hm_safe(ts_val: Any) -> str:
    try:
        iv = int(ts_val or 0)
        if iv <= 0:
            return "--:--"
        return datetime.datetime.fromtimestamp(iv, TZ_CN).strftime("%H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return "--:--"


def _build_recent_context(
    rows: List[Dict[str, Any]],
    *,
    limit: int = 12,
    privileged: bool = False,
) -> List[Dict[str, Any]]:
    """Build ``recent_context`` list expected by ``memory_engine.retrieve.retrieve_context``."""
    out: List[Dict[str, Any]] = []
    for r in rows:
        txt = str(r.get("text") or "").strip()
        if not txt:
            continue
        if r.get("is_bot") and _san.is_history_control_text(txt, privileged=privileged):
            continue
        out.append({
            "sender_uid": str(r.get("user_id") or r.get("sender_uid") or ""),
            "sender_name": str(r.get("sender_name") or ""),
            "text": txt[:300],
            "is_bot": bool(r.get("is_bot")),
            "ts": int(r.get("ts") or 0),
        })
    return out[-limit:] if limit > 0 else out


def _is_renderable_history_row(r: Any, *, privileged: bool = False) -> bool:
    """Unified renderability check shared by unread counting and history line rendering (Section 4.2)."""
    if not isinstance(r, dict):
        return False
    raw_txt = str(r.get("text") or "").strip()
    if not raw_txt:
        return False
    if r.get("is_bot") and _san.is_history_control_text(raw_txt, privileged=privileged):
        return False
    body = _san.sanitize_untrusted_text(raw_txt, single_line=True, max_len=360)
    return bool(body)


def _format_history_lines(
    rows: List[Dict[str, Any]],
    *,
    include_msg_ids: bool = False,
    max_items: int = 20,
    privileged: bool = False,
    sender_labeler: Optional[Callable[[str, str], str]] = None,
) -> str:
    lines: List[str] = []
    for r in rows:
        if not _is_renderable_history_row(r, privileged=privileged):
            continue
        raw_txt = str(r.get("text") or "").strip()
        hm = _format_hm_safe(r.get("ts"))
        sender = _safe_attr_sender(r.get("sender_name") or "群友")[:24]
        uid = _safe_attr_id(r.get("user_id"))
        role_tag = "你" if r.get("is_bot") else (f"{sender}({uid})" if uid else sender)
        if sender_labeler is not None and not r.get("is_bot"):
            role_tag += sender_labeler(uid, sender)
        safe_mid = _safe_attr_id(r.get("message_id")) if include_msg_ids else ""
        mid_tag = f" [msg_id={safe_mid}]" if safe_mid else ""
        body = _san.sanitize_untrusted_text(raw_txt, single_line=True, max_len=360)
        if body:
            lines.append(f"[{hm}] {role_tag}{mid_tag}: {body}")
    return "\n".join(lines[-max_items:] if max_items > 0 else lines)


def _render_batch_chat_block(
    entries: List[Dict[str, Any]],
    sender_labeler: Optional[Callable[[str, str], str]] = None,
) -> str:
    """Render a multi-message batch inside ``<data src=chat batch=N>`` (Section 5.2).

    Every user-controlled field (sender name, message body, quoted snippet) is individually
    sanitized and placed strictly INSIDE the ``<data>`` fence. ``msg_id`` is ALWAYS shown.
    """
    lines: List[str] = []
    for idx, ent in enumerate(entries, 1):
        hm = _format_hm_safe(ent.get("ts"))
        sname = _safe_attr_sender(ent.get("sender_name") or ent.get("user_id") or "群友")[:24]
        uid = _safe_attr_id(ent.get("user_id"))
        mid = _safe_attr_id(ent.get("message_id"))
        who = f"{sname}({uid})" if uid else sname
        if sender_labeler is not None:
            who += sender_labeler(uid, sname)
        mid_tag = f" [msg_id={mid}]" if mid else ""
        trig_tag = str(ent.get("trigger_tag") or "").strip()
        trig_part = f" {trig_tag}" if trig_tag else ""
        raw_body = str(ent.get("body") or "[消息]").strip() or "[消息]"
        safe_body = _san.sanitize_untrusted_text(raw_body, single_line=True, max_len=600) or "[消息]"
        lines.append(f"[{idx}] [{hm}] {who}{mid_tag}{trig_part}: {safe_body}")
        q_line = str(ent.get("quote_subline") or "").strip()
        if q_line:
            safe_q = _san.sanitize_untrusted_text(q_line, single_line=True, max_len=260)
            if safe_q:
                lines.append(f"    ↳ {safe_q}")
    body_text = _san.neutralize_untrusted_delimiters("\n".join(lines))
    return f"<data src=chat batch={len(entries)}>\n{body_text}\n</data>"


def _build_split_hint_block(
    *,
    distinct_senders: int,
    item_count: int,
    sample_mids: List[str],
    sample_uids: List[str],
    allow_reply_quote: bool,
    allow_at_user: bool,
) -> str:
    """Build system-only multi-bubble formatting guidance OUTSIDE ``<data>`` (ZERO user-controlled text)."""
    m1 = _safe_attr_id(sample_mids[0]) if len(sample_mids) >= 1 else "101"
    m2 = _safe_attr_id(sample_mids[1]) if len(sample_mids) >= 2 else "102"
    u1 = _safe_attr_id(sample_uids[0]) if len(sample_uids) >= 1 else "10001"
    u2 = _safe_attr_id(sample_uids[1]) if len(sample_uids) >= 2 else "10002"
    if allow_reply_quote:
        return (
            f"⟦本轮 {distinct_senders} 人共 {item_count} 条消息：在同一个 <reply> 里按人分段回，"
            f"每段开头写 [[QQ:reply msg_id=对应消息]]，段与段之间单独一行 [[QQ:split]]；"
            f"不需要回的人直接略过。格式示例：⟧\n"
            f"[[QQ:reply msg_id={m1}]]回第一位的话\n"
            f"[[QQ:split]]\n"
            f"[[QQ:reply msg_id={m2}]]回第二位的话"
        )
    if allow_at_user:
        return (
            f"⟦本轮 {distinct_senders} 人共 {item_count} 条消息：在同一个 <reply> 里按人分段回，"
            f"每段开头写 [[QQ:at qq=对应QQ]]，段与段之间单独一行 [[QQ:split]]；"
            f"不需要回的人直接略过。格式示例：⟧\n"
            f"[[QQ:at qq={u1}]]回第一位的话\n"
            f"[[QQ:split]]\n"
            f"[[QQ:at qq={u2}]]回第二位的话"
        )
    return (
        f"⟦本轮 {distinct_senders} 人共 {item_count} 条消息：在同一个 <reply> 里按人分段回，"
        f"每段开头写对方名字，段与段之间单独一行 [[QQ:split]]；不需要回的人直接略过。⟧"
    )


def _build_single_split_hint_block(*, max_bubbles: int) -> str:
    """Build concise system-only split guidance for single-sender turns when REPLY_SINGLE_MAX_BUBBLES > 1."""
    cap = max(2, int(max_bubbles))
    return (
        f"⟦如内容适合分条发更自然，可在同一个 <reply> 里用单独一行 [[QQ:split]] 拆成最多 {cap} 条短消息；"
        f"普通一句话无需拆分。⟧"
    )


def _fetch_and_sync_history_sync(
    napcat: _onebot.NapCatHTTPClient,
    *,
    chat_key: str,
    is_group: bool,
    group_id: str,
    user_id: str,
    bot_qq_id: str,
    count: int = 20,
    runtime_db_path: Optional[str] = None,
    privileged: bool = False,
) -> List[Dict[str, Any]]:
    """Fetch recent NapCat history (best-effort), archive into runtime.db, and return chronological rows."""
    # Over-fetch from NapCat so filtering legacy polluted bot rows never shrinks clean context below `count`
    fetch_cnt = min(max(int(count or 15), 1) * 2, 60)
    try:
        if is_group and group_id:
            raw_msgs = napcat.get_group_msg_history(group_id, count=fetch_cnt)
        elif (not is_group) and user_id:
            raw_msgs = napcat.get_friend_msg_history(user_id, count=min(30, fetch_cnt))
        else:
            raw_msgs = []
    except Exception:
        raw_msgs = []

    if raw_msgs:
        recs: List[Dict[str, Any]] = []
        now_ts = int(time.time())
        for m in raw_msgs:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("message_id") or "").strip()
            if not mid:
                continue
            uid = str(m.get("user_id") or "").strip()
            is_bot = bool(bot_qq_id and uid == bot_qq_id)
            sname = _onebot.extract_sender_name(m)
            tx = _onebot.extract_message_texts(m, bot_qq_id=bot_qq_id)
            if not tx["rendered_text"]:
                continue
            if is_bot and _san.is_history_control_text(tx["rendered_text"], privileged=privileged):
                continue
            raw_seq = m.get("message_seq")
            if raw_seq is None or isinstance(raw_seq, bool):
                m_seq = 0
            else:
                try:
                    m_seq = int(raw_seq)
                    if m_seq < -(1 << 63) or m_seq > (1 << 63) - 1:
                        m_seq = 0
                except (TypeError, ValueError, OverflowError):
                    m_seq = 0
            m_ts = _onebot.sanitize_event_timestamp(m.get("time"), now_ts)
            recs.append({
                "chat_key": chat_key,
                "message_id": mid,
                "message_seq": m_seq,
                "ts": m_ts,
                "user_id": uid,
                "sender_name": sname,
                "is_bot": 1 if is_bot else 0,
                "reply_to_id": tx["reply_to_id"],
                "text": tx["rendered_text"],
                "has_image": 1 if tx["has_image"] else 0,
                "image_urls": json.dumps(tx["image_urls"], ensure_ascii=False) if tx["image_urls"] else "",
                "source": "napcat_history",
            })
        if recs:
            try:
                _store_msgs.upsert_messages(recs, db_path=runtime_db_path)
            except Exception:
                pass
            db_rows = _store_msgs.get_recent(chat_key, limit=count, db_path=runtime_db_path)
            if len(db_rows) >= len(recs):
                return db_rows[-count:]
            recs.sort(key=lambda r: (int(r.get("ts") or 0), _num_mid(r.get("message_id"))))
            return recs[-count:]

    return _store_msgs.get_recent(chat_key, limit=count, db_path=runtime_db_path)


def _parse_row_image_urls(raw_val: Any) -> List[str]:
    if not raw_val:
        return []
    items: List[Any] = []
    if isinstance(raw_val, (list, tuple)):
        items = list(raw_val)
    elif isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    items = parsed
            except Exception:
                items = []
        else:
            items = [u.strip() for u in s.split(",") if u.strip()]
    out: List[str] = []
    for u in items:
        cu = _onebot._unescape_cq(str(u or "").strip())
        if cu.startswith(("http://", "https://")) and cu not in out:
            out.append(cu)
    return out


def _is_safe_napcat_file_ref(ref: str) -> bool:
    s = str(ref or "").strip()
    if not s or len(s) > 512:
        return False
    if s.startswith(("http://", "https://", "base64://", "file://")):
        return False
    return not ("/" in s or "\\" in s or ".." in s or "\x00" in s)


def _decode_safe_b64_image(b64_val: Any, *, max_bytes: int = MAX_RAW_IMAGE_BYTES) -> Optional[bytes]:
    s = str(b64_val or "").strip()
    if not s:
        return None
    if s.startswith("base64://"):
        s = s[9:]
    if len(s) > int(max_bytes * 1.4) + 64:
        return None
    try:
        raw = base64.b64decode(s, validate=False)
    except Exception:
        return None
    return raw if (0 < len(raw) <= max_bytes) else None


def _verify_napcat_msg_scope(
    msg_obj: Any,
    *,
    is_group: bool,
    group_id: str,
    user_id: str,
    bot_qq_id: str,
) -> bool:
    """Strictly verify a NapCat ``get_msg`` response belongs to the active chat scope."""
    if not isinstance(msg_obj, dict):
        return False
    if is_group:
        gid = str(group_id or "").strip()
        return bool(gid) and str(msg_obj.get("group_id") or "").strip() == gid
    return bool(_onebot_common.verify_dm_msg_ownership(msg_obj, str(user_id or ""), str(bot_qq_id or "")))


def _expand_forwards_with_images_sync(
    napcat: _onebot.NapCatHTTPClient,
    forward_ids: List[str],
    *,
    bot_qq_id: str = "",
    max_nodes: int = 20,
    max_chars: int = 2500,
    max_depth: int = 2,
    collect_images: bool = False,
    sticker_vision_on: bool = True,
) -> Tuple[str, List[Dict[str, Any]]]:
    if not forward_ids or not hasattr(napcat, "get_forward_msg"):
        return "", []
    cap_nodes = max(3, min(50, int(max_nodes or 20)))
    cap_chars = max(400, min(6000, int(max_chars or 2500)))
    cap_depth = max(1, min(3, int(max_depth or 2)))
    lines: List[str] = []
    img_specs: List[Dict[str, Any]] = []
    seen_fids: Set[str] = set()
    api_calls = [0]
    used_chars = [0]

    def _walk(fid_list: List[str], depth: int) -> None:
        if depth > cap_depth:
            return
        indent = "  " * max(0, depth - 1)
        for fid in fid_list:
            cfid = str(fid or "").strip()
            if not cfid or cfid in seen_fids or api_calls[0] >= 4:
                continue
            seen_fids.add(cfid)
            api_calls[0] += 1
            try:
                nodes = napcat.get_forward_msg(cfid)
            except Exception:
                nodes = []
            if not isinstance(nodes, list):
                continue
            for node in nodes[:cap_nodes]:
                if len(lines) >= cap_nodes or used_chars[0] >= cap_chars:
                    break
                if not isinstance(node, dict):
                    continue
                nd = node.get("data") if isinstance(node.get("data"), dict) else node
                nd_sender = nd.get("sender") if isinstance(nd.get("sender"), dict) else {}
                raw_sender = nd.get("nickname") or nd.get("name") or nd_sender.get("nickname") or "群友"
                sender = _prompt_diet.sanitize_nickname(
                    _san.neutralize_untrusted_delimiters(str(raw_sender)),
                    fallback="群友",
                    max_len=24,
                )
                sender = _san.neutralize_untrusted_delimiters(sender)
                content = nd.get("content") if nd.get("content") is not None else nd.get("message")
                tx = _onebot.extract_message_texts(
                    {"message": content},
                    bot_qq_id=bot_qq_id,
                    sticker_vision_on=sticker_vision_on,
                )
                body = _san.sanitize_untrusted_text(tx["rendered_text"], single_line=True, max_len=240)
                if body:
                    ln = f"{indent}{sender}: {body}"
                    if used_chars[0] + len(ln) + 1 > cap_chars and lines:
                        break
                    lines.append(ln)
                    used_chars[0] += len(ln) + 1
                if collect_images and len(img_specs) < 6:
                    for it in tx.get("image_items") or ():
                        if len(img_specs) >= 6:
                            break
                        if not isinstance(it, dict):
                            continue
                        if it.get("is_mface") and not sticker_vision_on:
                            continue
                        img_specs.append({
                            "url": str(it.get("url") or ""),
                            "file": str(it.get("file") or ""),
                            "is_mface": bool(it.get("is_mface")),
                            "source_mid": "",
                            "label": "转发记录图片",
                            "allow_get_msg_refresh": False,
                        })
                sub_fids = list(tx.get("forward_ids") or [])
                if sub_fids and depth < cap_depth:
                    _walk(sub_fids[:1], depth + 1)

    _walk(list(forward_ids[:2]), 1)
    return "\n".join(lines[:cap_nodes]), img_specs


def _expand_forwards_sync(
    napcat: _onebot.NapCatHTTPClient,
    forward_ids: List[str],
    *,
    bot_qq_id: str = "",
    max_nodes: int = 20,
) -> str:
    txt, _ = _expand_forwards_with_images_sync(
        napcat,
        forward_ids,
        bot_qq_id=bot_qq_id,
        max_nodes=max_nodes,
        collect_images=False,
    )
    return txt


async def _fetch_and_normalize_image_specs(
    image_specs: List[Any],
    *,
    normalize_image_fn: Optional[NormalizeImageFn] = None,
    napcat: Optional[_onebot.NapCatHTTPClient] = None,
    is_group: bool = False,
    group_id: str = "",
    user_id: str = "",
    bot_qq_id: str = "",
    sticker_vision_on: bool = True,
    max_images: int = 4,
    max_bytes: int = MAX_RAW_IMAGE_BYTES,
) -> Tuple[List[Dict[str, Any]], List[bytes], List[Dict[str, Any]], int]:
    """Download & normalize image specs with 3-tier fallback (CDN -> get_msg refresh -> get_image).

    Returns ``(acp_image_blocks, raw_downloaded_bytes, loaded_specs, failed_non_mface_count)``.
    Strictly preserves ``SYS-H3``: when ``normalize_image_fn`` is provided and fails, drops the image
    instead of falling back to unverified raw base64.
    """
    blocks: List[Dict[str, Any]] = []
    raw_list: List[bytes] = []
    loaded_specs: List[Dict[str, Any]] = []
    failed_non_mface = 0
    seen_hashes: Set[str] = set()
    seen_keys: Set[str] = set()
    refreshed_msg_cache: Dict[str, Optional[List[Dict[str, Any]]]] = {}
    cap = max(1, int(max_images or 4))

    for raw_spec in image_specs or ():
        if len(blocks) >= cap:
            break
        if isinstance(raw_spec, str):
            spec: Dict[str, Any] = {
                "url": _onebot._unescape_cq(raw_spec.strip()),
                "file": "",
                "is_mface": False,
                "source_mid": "",
                "msg_img_idx": 0,
                "label": "图片",
                "allow_get_msg_refresh": False,
            }
        elif isinstance(raw_spec, dict):
            spec = dict(raw_spec)
            spec["url"] = _onebot._unescape_cq(str(spec.get("url") or "").strip())
            spec["file"] = _onebot._unescape_cq(str(spec.get("file") or "").strip())
        else:
            continue

        url = str(spec.get("url") or "")
        file_ref = str(spec.get("file") or "")
        is_mface = bool(spec.get("is_mface"))
        dedup_k = url or (f"file:{file_ref}" if file_ref else "")
        if dedup_k:
            if dedup_k in seen_keys:
                continue
            seen_keys.add(dedup_k)

        raw: Optional[bytes] = None
        mime = ""

        # Tier 1: Direct IP-pinned QQ CDN download (up to 12 MB, multi-IP fallback)
        if url.startswith(("http://", "https://")):
            try:
                raw, mime, _err = await asyncio.to_thread(
                    _http.download_public_bytes,
                    url,
                    timeout=8.0,
                    max_bytes=max_bytes,
                    allow_fake_ip_qq_media=True,
                )
            except Exception:
                raw, mime = None, ""

        # Tier 2: Local archive hit had expired rkey URL -> refresh message segments via NapCat get_msg
        src_mid = str(spec.get("source_mid") or "").strip()
        if (
            not raw
            and napcat is not None
            and hasattr(napcat, "get_msg")
            and bool(spec.get("allow_get_msg_refresh"))
            and src_mid
        ):
            if src_mid not in refreshed_msg_cache:
                try:
                    fresh_obj = await asyncio.to_thread(napcat.get_msg, src_mid)
                except Exception:
                    fresh_obj = None
                if _verify_napcat_msg_scope(
                    fresh_obj,
                    is_group=is_group,
                    group_id=group_id,
                    user_id=user_id,
                    bot_qq_id=bot_qq_id,
                ):
                    ftx = _onebot.extract_message_texts(
                        fresh_obj,  # type: ignore[arg-type]
                        bot_qq_id="",
                        sticker_vision_on=sticker_vision_on,
                    )
                    refreshed_msg_cache[src_mid] = list(ftx.get("image_items") or [])
                else:
                    refreshed_msg_cache[src_mid] = None
            fresh_items = refreshed_msg_cache.get(src_mid)
            if fresh_items:
                idx = max(0, int(spec.get("msg_img_idx") or 0))
                picked = fresh_items[idx] if idx < len(fresh_items) else fresh_items[0]
                fresh_url = str(picked.get("url") or "").strip()
                if not file_ref and picked.get("file"):
                    file_ref = str(picked.get("file") or "").strip()
                if fresh_url.startswith(("http://", "https://")) and fresh_url != url:
                    try:
                        raw, mime, _err = await asyncio.to_thread(
                            _http.download_public_bytes,
                            fresh_url,
                            timeout=8.0,
                            max_bytes=max_bytes,
                            allow_fake_ip_qq_media=True,
                        )
                    except Exception:
                        raw, mime = None, ""

        # Tier 3: NapCat get_image fallback using safe file token (returns base64 or fresh CDN URL)
        if (
            not raw
            and napcat is not None
            and hasattr(napcat, "call_api")
            and _is_safe_napcat_file_ref(file_ref)
        ):
            try:
                gi_res = await asyncio.to_thread(
                    napcat.call_api, "get_image", {"file": file_ref}, timeout=6.0
                )
            except Exception:
                gi_res = None
            gi_data = gi_res.get("data") if isinstance(gi_res, dict) and isinstance(gi_res.get("data"), dict) else None
            if gi_data:
                b64_bytes = _decode_safe_b64_image(gi_data.get("base64"), max_bytes=max_bytes)
                if b64_bytes:
                    raw = b64_bytes
                else:
                    gi_url = _onebot._unescape_cq(str(gi_data.get("url") or "").strip())
                    if gi_url.startswith(("http://", "https://")) and gi_url != url:
                        try:
                            raw, mime, _err = await asyncio.to_thread(
                                _http.download_public_bytes,
                                gi_url,
                                timeout=8.0,
                                max_bytes=max_bytes,
                                allow_fake_ip_qq_media=True,
                            )
                        except Exception:
                            raw, mime = None, ""

        if not raw:
            if not is_mface:
                failed_non_mface += 1
            continue

        digest = hashlib.sha256(raw).hexdigest()
        if digest in seen_hashes:
            continue

        if normalize_image_fn is not None:
            try:
                norm = await normalize_image_fn(raw)
                if isinstance(norm, dict) and norm.get("ok") and norm.get("b64"):
                    seen_hashes.add(digest)
                    raw_list.append(raw)
                    loaded_specs.append(spec)
                    blocks.append({
                        "type": "image",
                        "mimeType": str(norm.get("mime") or mime or "image/jpeg"),
                        "data": str(norm["b64"]),
                    })
                elif not is_mface:
                    failed_non_mface += 1
            except Exception:
                if not is_mface:
                    failed_non_mface += 1
            continue

        seen_hashes.add(digest)
        raw_list.append(raw)
        loaded_specs.append(spec)
        blocks.append({
            "type": "image",
            "mimeType": mime or "image/jpeg",
            "data": base64.b64encode(raw).decode("ascii"),
        })

    return blocks, raw_list, loaded_specs, failed_non_mface


async def _fetch_and_normalize_images(
    image_urls: List[str],
    *,
    normalize_image_fn: Optional[NormalizeImageFn] = None,
    max_images: int = 4,
) -> Tuple[List[Dict[str, Any]], List[bytes]]:
    """Download public QQ CDN images with IP-pinned SSRF guard and normalize via MediaHelper.

    Returns ``(acp_image_blocks, raw_downloaded_bytes_list)``.
    When ``normalize_image_fn`` is provided and fails / returns ``not ok``, drops the image
    instead of falling back to unverified raw base64 (SYS-H3).
    """
    blocks, raw_list, _loaded, _failed = await _fetch_and_normalize_image_specs(
        list(image_urls or []),
        normalize_image_fn=normalize_image_fn,
        max_images=max_images,
    )
    return blocks, raw_list


def _mem_db_path_for_state(mem_db_path: Optional[str]) -> str:
    try:
        from memory_engine import db as _mem_db
        return _mem_db.resolve_db_path(mem_db_path)
    except Exception:
        return str(mem_db_path or "")


async def build_turn_prompt(
    *,
    event: Dict[str, Any],
    texts: Dict[str, Any],
    chat_key: str,
    is_group: bool,
    group_id: str,
    user_id: str,
    bot_qq_id: str,
    napcat: _onebot.NapCatHTTPClient,
    actor_role: str = "member",
    is_global_admin: Optional[bool] = None,
    is_admin_dm: bool = False,
    is_ambient: bool = False,
    is_soft_call: bool = False,
    is_followup: bool = False,
    is_poke: bool = False,
    is_join: bool = False,
    is_first_turn: bool = False,
    session_is_fresh: bool = True,
    since_ts: float = 0.0,
    since_msg_id: str = "",
    cutoff_ts: float = 0.0,
    exclude_msg_ids: Optional[Set[str]] = None,
    sent_turn_mids: Optional[Set[str]] = None,
    seen_image_mids: Optional[Set[str]] = None,
    seen_forward_mids: Optional[Set[str]] = None,
    seen_member_entries: Optional[Set[str]] = None,
    batch_items: Optional[List[Dict[str, Any]]] = None,
    multi_bubble_enabled: Optional[bool] = None,
    mcp_pull_enabled: bool = False,
    allow_lookup: Optional[bool] = None,
    prompt_mode: str = "",
    session_id: str = "",
    env: Optional[Dict[str, Any]] = None,
    runtime_db_path: Optional[str] = None,
    mem_db_path: Optional[str] = None,
    normalize_image_fn: Optional[NormalizeImageFn] = None,
    trace_id: str = "",
) -> PreparedTurn:
    """Concurrently pre-process history, images, forwards & Memory v2.1 recall into ACP prompt blocks."""
    timer = _san.StageTimer()
    sender_name = _prompt_diet.sanitize_nickname(
        _onebot.extract_sender_name(event),
        fallback=str(user_id or "群友"),
        max_len=40,
    )
    plain_text = str(texts.get("plain_text") or "").strip()
    memory_text = str(texts.get("memory_text") or plain_text).strip()

    eff_env = env if isinstance(env, dict) else dict(_env.snapshot_env())
    # 〔机器人〕 for other bots, 〔名字像你，不是你〕 for members whose name looks like ours (QQ decides).
    _peer_ids = _call.peer_bot_ids(eff_env)
    _aliases = _call.bot_aliases(eff_env)

    def sender_labeler(uid: str, name: str) -> str:
        return _call.sender_label(uid, name, bot_qq=bot_qq_id, peers=_peer_ids, aliases=_aliases)

    eff_prompt_mode = (
        str(prompt_mode or eff_env.get("BOT_PROMPT_MODE") or "v4").strip().lower() or "v4"
    )
    policy = _perm.load_policy_snapshot()
    enabled_flags = dict(_plugins.builtin_flags_snapshot())
    plugin_settings = dict(_plugins.builtin_settings_snapshot())
    history_count = max(5, min(40, _env.safe_int(eff_env.get("GROUP_HISTORY_COUNT"), 20, min_val=5, max_val=40)))
    unseen_window_enabled = _env.coerce_bool(eff_env.get("UNSEEN_WINDOW_ENABLED", "1"), True)
    unseen_max = _env.safe_int(eff_env.get("GROUP_UNSEEN_MAX"), 30, min_val=1, max_val=100)
    unseen_max_chars = _env.safe_int(eff_env.get("GROUP_UNSEEN_MAX_CHARS"), 2400, min_val=0, max_val=20000)
    context_media_v2 = _env.coerce_bool(eff_env.get("CONTEXT_MEDIA_V2", "1"), True)
    unseen_image_max = _env.safe_int(eff_env.get("UNSEEN_IMAGE_MAX"), 2, min_val=0, max_val=4)
    ctx_img_max_age = float(_env.safe_int(eff_env.get("CONTEXT_IMAGE_MAX_AGE_SECS"), 600, min_val=30, max_val=3600))
    eff_multi_bubble = (
        _env.coerce_bool(eff_env.get("REPLY_MULTI_BUBBLE", "1"), True)
        if multi_bubble_enabled is None
        else bool(multi_bubble_enabled)
    )
    eff_max_bubbles_cfg = _env.safe_int(eff_env.get("REPLY_MAX_BUBBLES"), 4, min_val=1, max_val=8)
    eff_single_max_bubbles = max(
        1,
        min(
            _env.safe_int(eff_env.get("REPLY_SINGLE_MAX_BUBBLES"), 1, min_val=1, max_val=4),
            eff_max_bubbles_cfg,
        ),
    )
    admin_ids = set(_env.split_csv(eff_env.get("ADMIN_QQ_IDS", "")))
    eff_is_global_admin = bool(user_id in admin_ids) if is_global_admin is None else bool(is_global_admin)
    mem_recall_on = (
        bool(enabled_flags.get("memory_recall", True))
        or bool(enabled_flags.get("memory_continuity", True))
    ) and _env.coerce_bool(eff_env.get("USER_MEMORY_ENABLED", "1"), True)
    vision_on = bool(enabled_flags.get("multimodal_vision", True))
    v_cfg = dict(plugin_settings.get("multimodal_vision") or {})
    direct_vision_on = vision_on and bool(v_cfg.get("direct_images", True))
    quoted_vision_on = (
        vision_on
        and bool(v_cfg.get("quoted_images", True))
        and _env.coerce_bool(eff_env.get("VISION_QUOTED_IMAGES", "1"), True)
    )
    context_vision_on = vision_on and bool(v_cfg.get("context_images", True))
    sticker_vision_on = vision_on and bool(v_cfg.get("sticker_vision", True))
    max_turn_images = max(1, min(4, int(v_cfg.get("max_images_per_turn") or 4)))

    f_cfg = dict(plugin_settings.get("forward_msg_read") or {})
    fwd_scope_ok = bool(f_cfg.get("allow_group", True)) if is_group else bool(f_cfg.get("allow_dm", True))
    fwd_read_on = (
        bool(_plugins.is_enabled("forward_msg_read"))
        and bool(enabled_flags.get("forward_msg_read", True))
        and _env.coerce_bool(eff_env.get("FORWARD_MSG_READ_ENABLED", "1"), True)
        and fwd_scope_ok
    )
    fwd_images_on = (
        fwd_read_on
        and vision_on
        and bool(f_cfg.get("read_images", True))
        and _env.coerce_bool(eff_env.get("FORWARD_MSG_READ_IMAGES", "1"), True)
    )
    fwd_max_nodes = max(3, min(50, int(f_cfg.get("max_nodes") or 20)))
    fwd_max_chars = max(400, min(6000, int(f_cfg.get("max_chars") or 2500)))
    fwd_max_depth = max(1, min(3, int(f_cfg.get("max_depth") or 2)))

    # Normalize batch items when cross-user / multi-message batching is active (Section 5.2)
    is_batch_mode = bool(isinstance(batch_items, list) and len(batch_items) >= 2)
    batch_entries: List[Dict[str, Any]] = []
    batch_sender_uids: List[str] = []
    batch_mids: List[str] = []
    if is_batch_mode:
        for b_item in batch_items or ():
            if not isinstance(b_item, dict):
                continue
            b_ev = b_item.get("event") if isinstance(b_item.get("event"), dict) else {}
            b_meta = b_item.get("meta") if isinstance(b_item.get("meta"), dict) else {}
            b_uid = str(b_ev.get("user_id") or "").strip()
            b_mid = str(b_ev.get("message_id") or "").strip()
            b_ts = _onebot.sanitize_event_timestamp(b_ev.get("time"), int(time.time()))
            b_sname = _prompt_diet.sanitize_nickname(
                _onebot.extract_sender_name(b_ev),
                fallback=b_uid or "群友",
                max_len=40,
            )
            b_tx = _onebot.extract_message_texts(
                b_ev,
                bot_qq_id=bot_qq_id,
                sticker_vision_on=sticker_vision_on,
            )
            b_plain = str(b_tx.get("plain_text") or "").strip()
            if b_tx.get("is_bare_at"):
                b_body = "[只@了你]"
            elif not b_plain and b_tx.get("reply_to_id"):
                b_body = "[引用了上述消息并@了你]" if b_tx.get("mentioned_bot") else "[引用了上述消息]"
            elif not b_plain and b_tx.get("has_image"):
                b_body = "[发送了图片]"
            elif not b_plain:
                b_body = str(b_tx.get("rendered_text") or "[消息]")
            else:
                b_body = b_plain
            if b_tx.get("mentioned_bot"):
                b_trig = "@你"
            elif b_tx.get("replied_to_bot"):
                b_trig = "回复你"
            elif b_meta.get("is_followup") or str(b_meta.get("trigger_kind") or "").lower() == "followup":
                b_trig = "续聊"
            elif b_meta.get("is_soft_call") or str(b_meta.get("trigger_kind") or "").lower() == "soft_call":
                b_trig = "软呼"
            else:
                b_trig = "叫你"
            batch_entries.append({
                "event": b_ev,
                "meta": b_meta,
                "texts": b_tx,
                "user_id": b_uid,
                "sender_name": b_sname,
                "message_id": b_mid,
                "ts": b_ts,
                "body": b_body,
                "plain_text": b_plain,
                "trigger_tag": b_trig,
                "quote_subline": "",
            })
            if b_uid and b_uid not in batch_sender_uids:
                batch_sender_uids.append(b_uid)
            if b_mid and b_mid not in batch_mids:
                batch_mids.append(b_mid)
        if len(batch_entries) < 2:
            is_batch_mode = False
    if not is_batch_mode:
        if user_id:
            batch_sender_uids = [str(user_id)]
        _cm = str(event.get("message_id") or "").strip()
        if _cm:
            batch_mids = [_cm]
    distinct_sender_count = max(1, len(batch_sender_uids))
    combined_plain_text = (
        "\n".join(e["plain_text"] for e in batch_entries if e.get("plain_text"))
        if is_batch_mode
        else plain_text
    ) or plain_text
    combined_memory_text = (
        "\n".join(
            str(e["texts"].get("memory_text") or e.get("plain_text") or "").strip()
            for e in batch_entries
            if str(e["texts"].get("memory_text") or e.get("plain_text") or "").strip()
        )
        if is_batch_mode
        else memory_text
    ) or memory_text

    eff_since_ts = float(since_ts or 0.0)
    eff_since_mid = str(since_msg_id or "").strip()
    eff_cutoff_ts = float(cutoff_ts or 0.0)
    cur_ev_mid = str(event.get("message_id") or "").strip()
    excl_ids: Set[str] = {str(x).strip() for x in (exclude_msg_ids or ()) if str(x or "").strip()}
    if cur_ev_mid:
        excl_ids.add(cur_ev_mid)
    for bm in batch_mids:
        excl_ids.add(bm)
    sent_turn_set: Set[str] = {str(x).strip() for x in (sent_turn_mids or ()) if str(x or "").strip()}
    seen_mids: Set[str] = {str(x).strip() for x in (seen_image_mids or ()) if str(x or "").strip()}
    seen_fwd_set: Set[str] = {str(x).strip() for x in (seen_forward_mids or ()) if str(x or "").strip()}
    eff_session_fresh = bool(session_is_fresh)
    is_delta_mode = (not eff_session_fresh) and (eff_since_ts > 0.0)

    # Read session capsule & reset watermark upfront (<0.3ms local SQLite)
    def _load_sess_and_wm() -> Tuple[Optional[Dict[str, Any]], Tuple[str, float, str], float, Dict[str, int]]:
        s_row: Optional[Dict[str, Any]] = None
        wm_tup: Tuple[str, float, str] = ("", 0.0, "")
        persisted_reset = 0.0
        del_map: Dict[str, int] = {}
        try:
            s_row = _store_sess.get_session(chat_key, db_path=runtime_db_path)
        except Exception:
            s_row = None
        try:
            wm_tup = _store_sess.get_watermark(chat_key, db_path=runtime_db_path)
        except Exception:
            wm_tup = ("", 0.0, "")
        try:
            persisted_reset = _store_sess.get_reset_cutoff(chat_key, db_path=runtime_db_path)
        except Exception:
            persisted_reset = 0.0
        if (
            eff_session_fresh
            and s_row
            and str(s_row.get("pending_summary") or "").strip()
        ):
            try:
                from memory_engine import db as _mem_db
                conn_m = _mem_db.get_connection(mem_db_path)
                del_map = dict(_mem_db.get_user_deleted_watermarks(conn_m) or {})
            except Exception:
                del_map = {}
        return s_row, wm_tup, persisted_reset, del_map

    sess_row, (wm_sid, wm_saved_ts, _wm_saved_mid), persisted_reset_ts, del_wm_map = await asyncio.to_thread(
        _load_sess_and_wm
    )
    wm_reset_ts = float(wm_saved_ts) if (wm_sid == "__reset__" and float(wm_saved_ts or 0.0) > 0.0) else 0.0
    reset_cutoff_ts = max(float(persisted_reset_ts or 0.0), wm_reset_ts)

    # Fast local seed for recent_context, peer_users, context_images & incremental delta history (<0.5ms)
    local_fetch_lim = max(history_count * 2, 48 + len(excl_ids))
    cached_recent_raw = await asyncio.to_thread(
        _store_msgs.get_recent, chat_key, limit=local_fetch_lim, db_path=runtime_db_path
    )
    if user_id and (not sender_name or sender_name == str(user_id)):
        for r in reversed(cached_recent_raw or ()):
            if not isinstance(r, dict) or r.get("is_bot"):
                continue
            if str(r.get("user_id") or "").strip() == str(user_id):
                cand_sn = _prompt_diet.sanitize_nickname(r.get("sender_name") or "", fallback="", max_len=40)
                if cand_sn and cand_sn != str(user_id):
                    sender_name = cand_sn
                    break

    # Strictly inject handoff capsule ONLY on fresh Turn 1 (never re-inject pre-warmed capsules on Turns 2..N!)
    handoff_text = ""
    summary_cutoff_row_id = 0
    summary_cutoff_ts = 0
    if eff_session_fresh and sess_row and str(sess_row.get("pending_summary") or "").strip():
        cand_cutoff_ts = int(sess_row.get("summary_cutoff_ts") or 0)
        cand_cutoff_row_id = int(sess_row.get("summary_cutoff_row_id") or 0)
        blocked_by_reset = bool(
            reset_cutoff_ts > 0.0 and (cand_cutoff_ts <= 0 or float(cand_cutoff_ts) <= reset_cutoff_ts)
        )
        blocked_by_delete = False
        if not blocked_by_reset and del_wm_map:
            if not is_group:
                dm_del_wm = int(del_wm_map.get(str(user_id).strip(), 0) or 0)
                if dm_del_wm > 0 and (cand_cutoff_ts <= 0 or cand_cutoff_ts <= dm_del_wm):
                    blocked_by_delete = True
            else:
                participant_uids: Set[str] = set()
                if user_id:
                    participant_uids.add(str(user_id).strip())
                for r in cached_recent_raw or ():
                    if not isinstance(r, dict) or r.get("is_bot"):
                        continue
                    r_id = int(r.get("id") or 0)
                    r_ts = int(r.get("ts") or 0)
                    in_summarized = (
                        (r_id <= cand_cutoff_row_id)
                        if (cand_cutoff_row_id > 0 and r_id > 0)
                        else (cand_cutoff_ts <= 0 or r_ts <= cand_cutoff_ts)
                    )
                    if in_summarized:
                        ruid = str(r.get("user_id") or "").strip()
                        if ruid:
                            participant_uids.add(ruid)
                for puid in participant_uids:
                    p_del = int(del_wm_map.get(puid, 0) or 0)
                    if p_del > 0 and (cand_cutoff_ts <= 0 or cand_cutoff_ts <= p_del):
                        blocked_by_delete = True
                        break
        if (not blocked_by_reset) and (not blocked_by_delete):
            handoff_text = str(sess_row["pending_summary"]).strip()
            summary_cutoff_row_id = cand_cutoff_row_id
            summary_cutoff_ts = cand_cutoff_ts

    quoted_pre_reset_box: List[bool] = [False]
    recent_pool = _filter_history_rows(
        cached_recent_raw,
        session_is_fresh=True,
        since_ts=0.0,
        since_msg_id="",
        min_after_ts=reset_cutoff_ts,
        cutoff_ts=eff_cutoff_ts,
        exclude_msg_ids=excl_ids,
        max_items=40,
    )
    cached_recent = recent_pool[-max(12, history_count):]
    recent_ctx_str = _format_history_lines(
        cached_recent, include_msg_ids=False, max_items=history_count, privileged=is_admin_dm
    )
    recent_ctx_lines = [ln for ln in recent_ctx_str.splitlines() if ln.strip()]

    peer_users: List[Dict[str, str]] = []
    peer_uids: List[str] = []
    seen_peers: Set[str] = set()
    # Seed peer_users / peer_uids with all other batch senders first (Section 5.3)
    for b_uid in batch_sender_uids:
        if not b_uid or b_uid in seen_peers or b_uid == str(user_id) or (bot_qq_id and b_uid == str(bot_qq_id)):
            continue
        seen_peers.add(b_uid)
        b_name = b_uid
        for be in batch_entries:
            if be.get("user_id") == b_uid and be.get("sender_name"):
                b_name = str(be["sender_name"])
                break
        peer_users.append({"uid": b_uid, "name": _prompt_diet.sanitize_nickname(b_name, fallback=b_uid, max_len=24)})
        peer_uids.append(b_uid)
    for r in reversed(cached_recent[-12:]):
        puid = str(r.get("user_id") or "").strip()
        if not puid or puid in seen_peers or puid == str(user_id) or (bot_qq_id and puid == str(bot_qq_id)):
            continue
        seen_peers.add(puid)
        pname = _prompt_diet.sanitize_nickname(r.get("sender_name") or puid, fallback=puid, max_len=24)
        peer_users.append({"uid": puid, "name": pname})
        peer_uids.append(puid)
        if len(peer_uids) >= 8:
            break

    # Stage 1: concurrent 4-way gather (history, images, forwards, memory recall)
    async def _do_history() -> List[Dict[str, Any]]:
        if unseen_window_enabled:
            if is_delta_mode:
                if hasattr(_store_msgs, "get_after"):
                    try:
                        rows_after = await asyncio.to_thread(
                            _store_msgs.get_after,
                            chat_key,
                            eff_since_ts,
                            limit=501,
                            until_ts=eff_cutoff_ts if eff_cutoff_ts > 0.0 else None,
                            db_path=runtime_db_path,
                        )
                        return list(rows_after or ())
                    except Exception:
                        pass
                if cached_recent_raw:
                    return list(cached_recent_raw)
                return []
            elif eff_session_fresh and handoff_text and (summary_cutoff_row_id > 0 or summary_cutoff_ts > 0):
                if summary_cutoff_row_id > 0 and hasattr(_store_msgs, "get_after_row_id"):
                    try:
                        rows_after = await asyncio.to_thread(
                            _store_msgs.get_after_row_id,
                            chat_key,
                            summary_cutoff_row_id,
                            limit=501,
                            db_path=runtime_db_path,
                        )
                        return list(rows_after or ())
                    except Exception:
                        pass
                elif summary_cutoff_ts > 0 and hasattr(_store_msgs, "get_after"):
                    try:
                        rows_after = await asyncio.to_thread(
                            _store_msgs.get_after,
                            chat_key,
                            float(summary_cutoff_ts),
                            limit=501,
                            until_ts=eff_cutoff_ts if eff_cutoff_ts > 0.0 else None,
                            db_path=runtime_db_path,
                        )
                        return list(rows_after or ())
                    except Exception:
                        pass
            base_want = max(unseen_max + 10, history_count)
            fetch_count = min(60, base_want + min(20, len(excl_ids)))
            return await asyncio.to_thread(
                _fetch_and_sync_history_sync,
                napcat,
                chat_key=chat_key,
                is_group=is_group,
                group_id=group_id,
                user_id=user_id,
                bot_qq_id=bot_qq_id,
                count=fetch_count,
                runtime_db_path=runtime_db_path,
                privileged=is_admin_dm,
            )

        if is_delta_mode and cached_recent_raw:
            # Non-fresh stateful session with local DB history: skip synchronous NapCat HTTP + 40-row upsert!
            return list(cached_recent_raw)
        base_want = max(32, history_count) if (eff_session_fresh and handoff_text) else history_count
        fetch_count = min(60, base_want + min(20, len(excl_ids)))
        return await asyncio.to_thread(
            _fetch_and_sync_history_sync,
            napcat,
            chat_key=chat_key,
            is_group=is_group,
            group_id=group_id,
            user_id=user_id,
            bot_qq_id=bot_qq_id,
            count=fetch_count,
            runtime_db_path=runtime_db_path,
            privileged=is_admin_dm,
        )

    async def _do_media_and_forwards() -> Tuple[
        List[Dict[str, Any]], List[bytes], List[Dict[str, Any]], int, int, str, str, bool, List[str]
    ]:
        quote_line = ""
        replied_older = False
        quoted_specs: List[Dict[str, Any]] = []
        quoted_fids: List[str] = []
        expanded_fwd_mids: List[str] = []
        quoted_mids_seen: Set[str] = set()

        async def _resolve_one_quote(reply_id: str, owner_uid: str) -> Tuple[str, str, List[Dict[str, Any]], List[str], bool]:
            """Resolve one quoted message -> (single_line_quote, batch_subline, img_specs, fwd_ids, is_older)."""
            if not reply_id:
                return "", "", [], [], False
            local_row: Optional[Dict[str, Any]] = None
            older_flag = False
            for r in reversed(cached_recent_raw or ()):
                if isinstance(r, dict) and str(r.get("message_id") or "").strip() == reply_id:
                    local_row = r
                    break
            if local_row is None:
                local_row = await asyncio.to_thread(
                    _store_msgs.get_by_message_id, chat_key, reply_id, db_path=runtime_db_path
                )
                if local_row is not None:
                    older_flag = True

            q_sender = ""
            q_uid_str = ""
            q_text = ""
            q_img_specs: List[Dict[str, Any]] = []
            q_fids_local: List[str] = []
            need_get_msg = local_row is None
            if local_row is not None:
                q_uid_str = str(local_row.get("user_id") or "").strip()
                q_sender = (
                    "你"
                    if local_row.get("is_bot")
                    else _safe_attr_sender(
                        local_row.get("sender_name") or q_uid_str or ("群友" if is_group else "对方")
                    )[:24]
                )
                q_text = _REPLY_PREFIX_STRIP_RE.sub("", str(local_row.get("text") or "").strip()).strip()
                q_urls = _parse_row_image_urls(local_row.get("image_urls"))
                q_is_mface = q_text == "[动画表情]"
                for idx, u in enumerate(q_urls[:6]):
                    q_img_specs.append({
                        "url": u,
                        "file": "",
                        "is_mface": q_is_mface,
                        "source_mid": reply_id,
                        "owner_uid": owner_uid,
                        "msg_img_idx": idx,
                        "label": f"引用{q_sender}(#{reply_id})",
                        "allow_get_msg_refresh": True,
                    })
                if (fwd_read_on and "[合并转发]" in q_text) or (
                    quoted_vision_on and bool(local_row.get("has_image")) and not q_urls
                ):
                    need_get_msg = True

            raw_q: Any = None
            if need_get_msg and hasattr(napcat, "get_msg"):
                try:
                    raw_q = await asyncio.to_thread(napcat.get_msg, reply_id)
                except Exception:
                    raw_q = None
                if _verify_napcat_msg_scope(
                    raw_q,
                    is_group=is_group,
                    group_id=group_id,
                    user_id=owner_uid or user_id,
                    bot_qq_id=bot_qq_id,
                ):
                    assert isinstance(raw_q, dict)
                    if local_row is None:
                        older_flag = True
                    q_uid_str = str(raw_q.get("user_id") or "").strip()
                    q_is_bot = bool(bot_qq_id and q_uid_str == str(bot_qq_id))
                    if not q_sender:
                        q_sender = (
                            "你"
                            if q_is_bot
                            else _safe_attr_sender(
                                _onebot.extract_sender_name(raw_q) or ("群友" if is_group else "对方")
                            )[:24]
                        )
                    q_tx = _onebot.extract_message_texts(
                        raw_q,
                        bot_qq_id="",
                        sticker_vision_on=sticker_vision_on,
                    )
                    if not q_text:
                        q_text = _REPLY_PREFIX_STRIP_RE.sub("", str(q_tx.get("rendered_text") or "").strip()).strip()
                    q_fids_local = list(q_tx.get("forward_ids") or [])
                    fresh_q_specs: List[Dict[str, Any]] = []
                    for idx, it in enumerate(q_tx.get("image_items") or ()):
                        if not isinstance(it, dict):
                            continue
                        fresh_q_specs.append({
                            "url": str(it.get("url") or ""),
                            "file": str(it.get("file") or ""),
                            "is_mface": bool(it.get("is_mface")),
                            "source_mid": reply_id,
                            "owner_uid": owner_uid,
                            "msg_img_idx": idx,
                            "label": f"引用{q_sender}(#{reply_id})",
                            "allow_get_msg_refresh": False,
                        })
                    if fresh_q_specs:
                        q_img_specs = fresh_q_specs

            q_ts = float(local_row.get("ts") or 0.0) if local_row is not None else 0.0
            if q_ts <= 0.0 and isinstance(raw_q, dict) and raw_q.get("time") is not None:
                q_ts = float(_onebot.sanitize_event_timestamp(raw_q.get("time"), 0))
            safe_q_id = _safe_attr_id(reply_id)
            single_q = ""
            sub_q = ""
            if q_sender or q_text:
                safe_q_body = _san.sanitize_untrusted_text(q_text or "[消息]", single_line=True, max_len=220)
                who_lbl = f"{q_sender}(#{safe_q_id})" if (q_sender and safe_q_id) else (q_sender or f"#{safe_q_id}")
                single_q = f"[引用 {who_lbl}: {safe_q_body}]"
                uid_part = f"({_safe_attr_id(q_uid_str)})" if (q_uid_str and q_sender != "你") else ""
                mid_part = f" [msg_id={safe_q_id}]" if safe_q_id else ""
                sub_q = f"引用 {q_sender or '消息'}{uid_part}{mid_part}: {safe_q_body}"
            elif safe_q_id:
                single_q = f"[引用消息 #{safe_q_id}]"
                sub_q = f"引用 [msg_id={safe_q_id}]"
            if single_q and reset_cutoff_ts > 0.0 and (q_ts <= 0.0 or q_ts <= reset_cutoff_ts):
                quoted_pre_reset_box[0] = True
            return single_q, sub_q, q_img_specs, q_fids_local, older_flag

        if is_batch_mode:
            # Resolve up to 3 quotes across the batch (Section 5.2 / 5.3)
            resolved_quotes = 0
            for ent in batch_entries:
                rid = str(ent["texts"].get("reply_to_id") or "").strip()
                if not rid or resolved_quotes >= 3:
                    continue
                resolved_quotes += 1
                quoted_mids_seen.add(rid)
                _sq, sub_q, q_specs, q_fids_l, q_old = await _resolve_one_quote(rid, ent["user_id"])
                ent["quote_subline"] = sub_q
                if q_old:
                    replied_older = True
                quoted_specs.extend(q_specs)
                for qf in q_fids_l:
                    if qf and qf not in quoted_fids:
                        quoted_fids.append(qf)
        else:
            reply_id = str(texts.get("reply_to_id") or "").strip()
            if reply_id:
                quoted_mids_seen.add(reply_id)
                quote_line, _sub, q_specs, q_fids_l, q_old = await _resolve_one_quote(reply_id, user_id)
                replied_older = q_old
                quoted_specs.extend(q_specs)
                quoted_fids.extend(q_fids_l)

        ev_ts_anchor = (
            eff_cutoff_ts
            if eff_cutoff_ts > 0.0
            else float(_onebot.sanitize_event_timestamp(event.get("time"), int(time.time())))
        )

        # Expand merged forwards (own across batch + quoted) with SYS-M1 bot_qq_id="" guard
        fwd_text = ""
        fwd_img_specs: List[Dict[str, Any]] = []
        if fwd_read_on:
            all_fids: List[str] = []
            own_fids_iter = (
                [fid for ent in batch_entries for fid in (ent["texts"].get("forward_ids") or ())]
                if is_batch_mode
                else list(texts.get("forward_ids") or [])
            )
            for fid in list(own_fids_iter) + quoted_fids:
                cfid = str(fid or "").strip()
                if cfid and cfid not in all_fids:
                    all_fids.append(cfid)
            if all_fids:
                fwd_text, fwd_img_specs = await asyncio.to_thread(
                    _expand_forwards_with_images_sync,
                    napcat,
                    all_fids,
                    bot_qq_id="",
                    max_nodes=fwd_max_nodes,
                    max_chars=fwd_max_chars,
                    max_depth=fwd_max_depth,
                    collect_images=fwd_images_on,
                    sticker_vision_on=sticker_vision_on,
                )
            elif (
                context_media_v2
                and (not is_ambient)
                and (not is_join)
                and batch_sender_uids
                and hasattr(napcat, "get_msg")
            ):
                # Problem 7: backfill sender's own recent unseen merged forward (max 1/turn)
                fwd_candidates: List[Dict[str, Any]] = []
                if hasattr(_store_msgs, "get_recent_forwards"):
                    try:
                        fwd_candidates = await asyncio.to_thread(
                            _store_msgs.get_recent_forwards,
                            chat_key,
                            user_ids=batch_sender_uids,
                            since_ts=ev_ts_anchor - ctx_img_max_age,
                            until_ts=ev_ts_anchor,
                            reset_cutoff_ts=reset_cutoff_ts,
                            limit=10,
                            db_path=runtime_db_path,
                        )
                    except Exception:
                        fwd_candidates = []
                else:
                    uid_set = set(batch_sender_uids)
                    for r in recent_pool:
                        rts = float(r.get("ts") or 0.0)
                        if (
                            (not r.get("is_bot"))
                            and str(r.get("user_id") or "").strip() in uid_set
                            and "[合并转发]" in str(r.get("text") or "")
                            and (ev_ts_anchor - ctx_img_max_age) <= rts <= ev_ts_anchor
                            and (reset_cutoff_ts <= 0.0 or rts > reset_cutoff_ts)
                        ):
                            fwd_candidates.append(r)

                for cand_r in reversed(fwd_candidates):
                    fmid = str(cand_r.get("message_id") or "").strip()
                    if not fmid or fmid in seen_fwd_set or fmid in excl_ids or fmid in quoted_mids_seen:
                        continue
                    fuid = str(cand_r.get("user_id") or "").strip()
                    try:
                        raw_f = await asyncio.to_thread(napcat.get_msg, fmid)
                    except Exception:
                        raw_f = None
                    if not _verify_napcat_msg_scope(
                        raw_f,
                        is_group=is_group,
                        group_id=group_id,
                        user_id=fuid or user_id,
                        bot_qq_id=bot_qq_id,
                    ):
                        continue
                    assert isinstance(raw_f, dict)
                    f_tx = _onebot.extract_message_texts(raw_f, bot_qq_id="", sticker_vision_on=sticker_vision_on)
                    bf_ids = [str(x).strip() for x in (f_tx.get("forward_ids") or ()) if str(x or "").strip()]
                    if not bf_ids:
                        continue
                    bf_text, bf_imgs = await asyncio.to_thread(
                        _expand_forwards_with_images_sync,
                        napcat,
                        bf_ids[:1],
                        bot_qq_id="",
                        max_nodes=fwd_max_nodes,
                        max_chars=fwd_max_chars,
                        max_depth=fwd_max_depth,
                        collect_images=fwd_images_on,
                        sticker_vision_on=sticker_vision_on,
                    )
                    if bf_text or bf_imgs:
                        fwd_text = bf_text
                        fwd_img_specs = bf_imgs
                        expanded_fwd_mids.append(fmid)
                        break

        if not vision_on:
            return [], [], [], 0, 0, fwd_text, quote_line, replied_older, expanded_fwd_mids

        cand_specs: List[Dict[str, Any]] = []
        senders_with_primary: Set[str] = set()

        # Level 1) Direct images (fair round-robin across batch items so every image-bearing item gets >= 1 first)
        if direct_vision_on:
            if is_batch_mode:
                per_item_lists: List[List[Dict[str, Any]]] = []
                for ent in batch_entries:
                    etx = ent["texts"]
                    e_mid = ent["message_id"]
                    e_uid = ent["user_id"]
                    e_name = _safe_attr_sender(ent["sender_name"] or e_uid or "群友")[:20]
                    e_specs: List[Dict[str, Any]] = []
                    raw_d = etx.get("image_items")
                    if isinstance(raw_d, list) and raw_d:
                        for idx, it in enumerate(raw_d[:6]):
                            if not isinstance(it, dict):
                                continue
                            if it.get("is_mface") and not sticker_vision_on:
                                continue
                            is_mf = bool(it.get("is_mface"))
                            if not is_mf and e_uid:
                                senders_with_primary.add(e_uid)
                            lbl = f"{e_name}(#{e_mid})发的表情" if (is_mf and e_mid) else (
                                f"{e_name}(#{e_mid})发的图" if e_mid else f"{e_name}发的图"
                            )
                            e_specs.append({
                                "url": str(it.get("url") or ""),
                                "file": str(it.get("file") or ""),
                                "is_mface": is_mf,
                                "source_mid": e_mid,
                                "owner_uid": e_uid,
                                "msg_img_idx": idx,
                                "label": lbl,
                                "allow_get_msg_refresh": False,
                            })
                    else:
                        for idx, u in enumerate(list(etx.get("image_urls") or [])[:6]):
                            if e_uid:
                                senders_with_primary.add(e_uid)
                            lbl = f"{e_name}(#{e_mid})发的图" if e_mid else f"{e_name}发的图"
                            e_specs.append({
                                "url": str(u or ""),
                                "file": "",
                                "is_mface": False,
                                "source_mid": e_mid,
                                "owner_uid": e_uid,
                                "msg_img_idx": idx,
                                "label": lbl,
                                "allow_get_msg_refresh": False,
                            })
                    if e_specs:
                        # Put non-mface first within each item so round 1 picks a real photo before mface
                        e_specs.sort(key=lambda s: 1 if s.get("is_mface") else 0)
                        per_item_lists.append(e_specs)
                # Round-robin: first take 1st image from each item, then 2nd, etc.
                if per_item_lists:
                    max_len = max(len(lst) for lst in per_item_lists)
                    for round_i in range(max_len):
                        for lst in per_item_lists:
                            if round_i < len(lst):
                                cand_specs.append(lst[round_i])
            else:
                raw_direct_items = texts.get("image_items")
                if isinstance(raw_direct_items, list) and raw_direct_items:
                    for idx, it in enumerate(raw_direct_items[:6]):
                        if not isinstance(it, dict):
                            continue
                        if it.get("is_mface") and not sticker_vision_on:
                            continue
                        is_mf = bool(it.get("is_mface"))
                        if not is_mf and user_id:
                            senders_with_primary.add(str(user_id))
                        cand_specs.append({
                            "url": str(it.get("url") or ""),
                            "file": str(it.get("file") or ""),
                            "is_mface": is_mf,
                            "source_mid": cur_ev_mid,
                            "owner_uid": str(user_id),
                            "msg_img_idx": idx,
                            "label": "当前消息表情" if is_mf else "当前消息图片",
                            "allow_get_msg_refresh": False,
                        })
                else:
                    for idx, u in enumerate(list(texts.get("image_urls") or [])[:6]):
                        if user_id:
                            senders_with_primary.add(str(user_id))
                        cand_specs.append({
                            "url": str(u or ""),
                            "file": "",
                            "is_mface": False,
                            "source_mid": cur_ev_mid,
                            "owner_uid": str(user_id),
                            "msg_img_idx": idx,
                            "label": "当前消息图片",
                            "allow_get_msg_refresh": False,
                        })

        # Level 2) Quoted message images
        if quoted_vision_on and quoted_specs:
            for qs in quoted_specs:
                if qs.get("is_mface") and not sticker_vision_on:
                    continue
                if (not qs.get("is_mface")) and qs.get("owner_uid"):
                    senders_with_primary.add(str(qs["owner_uid"]))
                cand_specs.append(qs)

        # Level 3) Merged-forward embedded images
        if fwd_images_on and fwd_img_specs:
            for fs in fwd_img_specs:
                if (not fs.get("is_mface")) and (not is_batch_mode) and user_id:
                    senders_with_primary.add(str(user_id))
                cand_specs.append(fs)

        # Level 4 & 5) Recent unquoted split context images
        if context_media_v2:
            if context_vision_on and (not is_ambient) and (not is_join) and unseen_image_max > 0:
                if hasattr(_store_msgs, "get_recent_images"):
                    try:
                        img_rows = await asyncio.to_thread(
                            _store_msgs.get_recent_images,
                            chat_key,
                            since_ts=ev_ts_anchor - ctx_img_max_age,
                            until_ts=ev_ts_anchor,
                            reset_cutoff_ts=reset_cutoff_ts,
                            limit=20,
                            db_path=runtime_db_path,
                        )
                    except Exception:
                        img_rows = list(recent_pool)
                else:
                    img_rows = list(recent_pool)

                batch_uid_set = set(batch_sender_uids)
                wants_grp_ctx = bool(is_poke or _CONTEXT_IMAGE_CUE_RE.search(combined_plain_text))
                own_ctx_specs: List[Dict[str, Any]] = []
                grp_ctx_specs: List[Dict[str, Any]] = []
                grp_burst_uid = ""
                ctx_skip_mids = seen_mids | quoted_mids_seen | set(batch_mids)

                for r in reversed(img_rows):
                    if r.get("is_bot"):
                        continue
                    rmid = str(r.get("message_id") or "").strip()
                    if rmid and rmid in ctx_skip_mids:
                        continue
                    rts = float(r.get("ts") or 0.0)
                    if rts <= 0.0:
                        continue
                    if reset_cutoff_ts > 0.0 and rts <= reset_cutoff_ts:
                        continue
                    age = ev_ts_anchor - rts
                    if age < -5.0 or age > ctx_img_max_age:
                        continue
                    r_urls = _parse_row_image_urls(r.get("image_urls"))
                    if not r_urls:
                        continue
                    r_txt = str(r.get("text") or "").strip()
                    r_is_mface = r_txt == "[动画表情]"
                    if r_is_mface and not sticker_vision_on:
                        continue
                    ruid = str(r.get("user_id") or "").strip()
                    rsender = _safe_attr_sender(r.get("sender_name") or ruid or "群友")[:20]

                    # Level 4: batch sender's own unseen image (per-sender has_primary_yet!)
                    if ruid and ruid in batch_uid_set:
                        if ruid in senders_with_primary:
                            continue
                        if len(own_ctx_specs) < unseen_image_max:
                            row_specs = [
                                {
                                    "url": u,
                                    "file": "",
                                    "is_mface": r_is_mface,
                                    "source_mid": rmid,
                                    "owner_uid": ruid,
                                    "msg_img_idx": idx,
                                    "label": f"{rsender}刚发的图片(#{rmid})" if rmid else f"{rsender}刚发的图片",
                                    "allow_get_msg_refresh": True,
                                }
                                for idx, u in enumerate(r_urls[:unseen_image_max])
                            ]
                            own_ctx_specs = row_specs + own_ctx_specs
                    # Level 5: other users' unseen images (only when cue or poke present)
                    elif is_group and wants_grp_ctx and len(grp_ctx_specs) < unseen_image_max:
                        if not grp_burst_uid:
                            grp_burst_uid = ruid
                        if ruid == grp_burst_uid:
                            row_specs = [
                                {
                                    "url": u,
                                    "file": "",
                                    "is_mface": r_is_mface,
                                    "source_mid": rmid,
                                    "owner_uid": ruid,
                                    "msg_img_idx": idx,
                                    "label": f"群友{rsender}刚发的图片(#{rmid})" if rmid else f"群友{rsender}刚发的图片",
                                    "allow_get_msg_refresh": True,
                                }
                                for idx, u in enumerate(r_urls[:unseen_image_max])
                            ]
                            grp_ctx_specs = row_specs + grp_ctx_specs

                # Combined Level 4 + Level 5 budget <= unseen_image_max (prefer non-mface, Level 4 before Level 5)
                own_primary = [s for s in own_ctx_specs if not s.get("is_mface")]
                own_pick = (own_primary if own_primary else own_ctx_specs)[-unseen_image_max:]
                rem_ctx_budget = max(0, unseen_image_max - len(own_pick))
                grp_pick: List[Dict[str, Any]] = []
                if rem_ctx_budget > 0 and grp_ctx_specs:
                    grp_primary = [s for s in grp_ctx_specs if not s.get("is_mface")]
                    grp_pick = (grp_primary if grp_primary else grp_ctx_specs)[-rem_ctx_budget:]
                cand_specs.extend(own_pick)
                cand_specs.extend(grp_pick)
        else:
            # Legacy CONTEXT_MEDIA_V2=0 fallback
            has_primary_yet = any(not s.get("is_mface") for s in cand_specs)
            if context_vision_on and (not is_ambient) and (not is_join) and (not has_primary_yet):
                own_max_age = 60.0 if is_group else 120.0
                grp_max_age = 90.0
                wants_grp_ctx = bool(is_poke or _CONTEXT_IMAGE_CUE_RE.search(plain_text))
                own_ctx_specs = []
                grp_ctx_specs = []
                grp_burst_uid = ""
                for r in reversed(recent_pool):
                    if r.get("is_bot"):
                        continue
                    rmid = str(r.get("message_id") or "").strip()
                    if rmid and (rmid in quoted_mids_seen or rmid in seen_mids):
                        continue
                    rts = float(r.get("ts") or 0.0)
                    if rts <= 0.0:
                        continue
                    age = ev_ts_anchor - rts
                    if age < -5.0:
                        continue
                    if age > max(own_max_age, grp_max_age):
                        break
                    r_urls = _parse_row_image_urls(r.get("image_urls"))
                    if not r_urls:
                        continue
                    r_txt = str(r.get("text") or "").strip()
                    r_is_mface = r_txt == "[动画表情]"
                    if r_is_mface and not sticker_vision_on:
                        continue
                    ruid = str(r.get("user_id") or "").strip()
                    rsender = _safe_attr_sender(r.get("sender_name") or ruid or "群友")[:20]
                    if ruid and ruid == str(user_id) and age <= own_max_age and len(own_ctx_specs) < max_turn_images:
                        row_specs = [
                            {
                                "url": u,
                                "file": "",
                                "is_mface": r_is_mface,
                                "source_mid": rmid,
                                "msg_img_idx": idx,
                                "label": f"{sender_name}刚发的图片(#{rmid})" if rmid else f"{sender_name}刚发的图片",
                                "allow_get_msg_refresh": True,
                            }
                            for idx, u in enumerate(r_urls[:max_turn_images])
                        ]
                        own_ctx_specs = row_specs + own_ctx_specs
                    elif is_group and wants_grp_ctx and age <= grp_max_age and len(grp_ctx_specs) < 2:
                        if not grp_burst_uid:
                            grp_burst_uid = ruid
                        if ruid == grp_burst_uid:
                            row_specs = [
                                {
                                    "url": u,
                                    "file": "",
                                    "is_mface": r_is_mface,
                                    "source_mid": rmid,
                                    "msg_img_idx": idx,
                                    "label": f"群友{rsender}刚发的图片(#{rmid})" if rmid else f"群友{rsender}刚发的图片",
                                    "allow_get_msg_refresh": True,
                                }
                                for idx, u in enumerate(r_urls[:2])
                            ]
                            grp_ctx_specs = row_specs + grp_ctx_specs
                if own_ctx_specs:
                    own_primary = [s for s in own_ctx_specs if not s.get("is_mface")]
                    cand_specs.extend((own_primary if own_primary else own_ctx_specs)[-max_turn_images:])
                elif grp_ctx_specs:
                    grp_primary = [s for s in grp_ctx_specs if not s.get("is_mface")]
                    cand_specs.extend((grp_primary if grp_primary else grp_ctx_specs)[-2:])

        # Prioritize non-mface images so QQ store reaction stickers never starve real screenshots/photos
        primary_specs = [s for s in cand_specs if not s.get("is_mface")]
        mface_specs = [s for s in cand_specs if s.get("is_mface")]
        selected_specs = (primary_specs + mface_specs)[:max_turn_images]
        expected_primary = sum(1 for s in selected_specs if not s.get("is_mface"))

        if not selected_specs:
            return [], [], [], 0, 0, fwd_text, quote_line, replied_older, expanded_fwd_mids

        t0 = time.monotonic()
        imgs, raw_imgs, loaded_specs, failed_primary = await _fetch_and_normalize_image_specs(
            selected_specs,
            normalize_image_fn=normalize_image_fn,
            napcat=napcat,
            is_group=is_group,
            group_id=group_id,
            user_id=user_id,
            bot_qq_id=bot_qq_id,
            sticker_vision_on=sticker_vision_on,
            max_images=max_turn_images,
        )
        timer.record("vision_ms", time.monotonic() - t0)
        return imgs, raw_imgs, loaded_specs, failed_primary, expected_primary, fwd_text, quote_line, replied_older, expanded_fwd_mids

    async def _quoted_text_for_memory() -> str:
        """Text of the messages this turn quotes, for the memory search (MEMORY_RECALL_QUERY_CONTEXT).

        Looked up locally (recent cache, then runtime.db) because _do_media_and_forwards resolves
        quotes concurrently. The bot's own quoted replies are left out unless
        MEMORY_RECALL_QUOTE_SELF=1: searching with its own words feeds its own gags back.
        """
        if not _env.env_bool("MEMORY_RECALL_QUERY_CONTEXT", False, env=eff_env):
            return ""
        include_self = _env.env_bool("MEMORY_RECALL_QUOTE_SELF", False, env=eff_env)
        if is_batch_mode:
            rids = [str(e["texts"].get("reply_to_id") or "").strip() for e in batch_entries]
        else:
            rids = [str(texts.get("reply_to_id") or "").strip()]
        parts: List[str] = []
        seen: Set[str] = set()
        for rid in rids:
            if not rid or rid in seen or len(seen) >= 3:
                continue
            seen.add(rid)
            row: Optional[Dict[str, Any]] = None
            for r in reversed(cached_recent_raw or ()):
                if isinstance(r, dict) and str(r.get("message_id") or "").strip() == rid:
                    row = r
                    break
            if row is None:
                try:
                    row = await asyncio.to_thread(
                        _store_msgs.get_by_message_id, chat_key, rid, db_path=runtime_db_path
                    )
                except Exception:
                    row = None
            if not row or (row.get("is_bot") and not include_self):
                continue
            q_body = _REPLY_PREFIX_STRIP_RE.sub("", str(row.get("text") or "").strip()).strip()
            if q_body:
                parts.append(q_body[:200])
        return "\n".join(parts)

    async def _do_memory() -> Tuple[str, str, str, bool, List[str]]:
        if not mem_recall_on:
            return "", "", "", False, []
        if is_admin_dm and not _should_run_admin_dm_memory(combined_memory_text or combined_plain_text):
            return "", "", "", False, []
        suppress_continuity = bool(handoff_text) or (reset_cutoff_ts > 0.0)
        mem_enabled_flags = (
            {**enabled_flags, "memory_continuity": False} if suppress_continuity else enabled_flags
        )
        t0 = time.monotonic()
        try:
            mem_kw: Dict[str, Any] = dict(
                sender_id=user_id,
                sender_name=sender_name,
                query=combined_memory_text or combined_plain_text,
                is_group=is_group,
                group_id=group_id,
                peer_users=peer_users,
                admin_ids=admin_ids,
                session_id=session_id,
                is_first_turn=bool(is_first_turn and eff_session_fresh),
                napcat_recent_lines=recent_ctx_lines,
                db_path=mem_db_path,
                record_trace=True,
                is_admin=eff_is_global_admin,
                current_user_text=combined_plain_text,
                is_lurking=bool(is_ambient),
                prompt_mode=eff_prompt_mode,
                recent_context=recent_ctx_str,
                enabled_plugins=mem_enabled_flags,
                plugin_settings=plugin_settings,
            )
            mem_quote_text = await _quoted_text_for_memory()
            if mem_quote_text:
                mem_kw["quoted_text"] = mem_quote_text
            if is_batch_mode and len(batch_sender_uids) >= 2:
                try:
                    m_params = inspect.signature(_user_memory.build_prompt_memory_blocks).parameters
                    if "batch_senders" in m_params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in m_params.values()
                    ):
                        mem_kw["batch_senders"] = list(batch_sender_uids)
                except (TypeError, ValueError):
                    pass
            res = await asyncio.to_thread(_user_memory.build_prompt_memory_blocks, **mem_kw)
            wiki_index = ""
            wiki_has_untrusted = False
            wiki_taints: List[str] = []
            if (
                eff_prompt_mode == "v4"
                and (is_first_turn and eff_session_fresh)
                and (not is_admin_dm)
                and (not mcp_pull_enabled)
                and enabled_flags.get("memory_recall", True)
            ):
                def _call_wiki_index() -> Any:
                    base_kw = dict(
                        is_group=is_group,
                        group_id=group_id,
                        user_id=user_id,
                        peer_uids=peer_uids,
                        db_path=mem_db_path,
                        wrap_fence=False,
                        enabled_plugins=enabled_flags,
                        plugin_settings=plugin_settings,
                    )
                    try:
                        return _user_memory.build_wiki_index_block(**base_kw, return_meta=True)
                    except TypeError:
                        return _user_memory.build_wiki_index_block(**base_kw)

                wiki_raw = await asyncio.to_thread(_call_wiki_index)
                if isinstance(wiki_raw, dict):
                    wiki_index = str(wiki_raw.get("block") or wiki_raw.get("body") or "").strip()
                    if wiki_raw.get("has_untrusted_group_data"):
                        wiki_has_untrusted = True
                    for r in (wiki_raw.get("taint_reasons") or ()):
                        rs = str(r or "").strip()
                        if rs and rs not in wiki_taints:
                            wiki_taints.append(rs)
                else:
                    wiki_index = str(wiki_raw or "").strip()
            timer.record("memory_ms", time.monotonic() - t0)
            res_dict = res if isinstance(res, dict) else {}
            cont_blk = str(res_dict.get("continuity_block") or "").strip()
            mem_blk = str(res_dict.get("memory_block") or "").strip()
            has_untrusted = bool(res_dict.get("has_untrusted_group_data")) or wiki_has_untrusted
            mem_taints = [
                str(r).strip() for r in (res_dict.get("taint_reasons") or ()) if str(r or "").strip()
            ]
            for r in wiki_taints:
                if r not in mem_taints:
                    mem_taints.append(r)
            # Fail-closed: preserve legacy L0/public-scope detection if user_memory didn't populate reasons
            selected = res_dict.get("selected") or []
            own_dm_scope = f"dm:{user_id}"
            if (
                any(
                    bool(str(it.get("scope") or "").strip())
                    and str(it.get("scope") or "") not in (own_dm_scope, "dm_private")
                    for it in selected
                    if isinstance(it, dict)
                )
                or bool((res_dict.get("l0_block") or res_dict.get("briefing_block")) and is_admin_dm)
            ):
                has_untrusted = True
                if "user_public_memory" not in mem_taints:
                    mem_taints.append("user_public_memory")
            if wiki_index and (is_admin_dm or wiki_has_untrusted):
                has_untrusted = True
                if "wiki_index" not in mem_taints and not wiki_taints:
                    mem_taints.append("wiki_index")
            return cont_blk, mem_blk, wiki_index, has_untrusted, mem_taints
        except Exception:
            timer.record("memory_ms", time.monotonic() - t0)
            return "", "", "", False, []

    (
        raw_history_rows,
        (
            image_blocks,
            downloaded_images,
            loaded_image_specs,
            failed_primary_images,
            expected_primary_images,
            forward_text,
            quote_context_line,
            has_replied_older,
            expanded_fwd_mids,
        ),
        (continuity_block, memory_block, wiki_index_block, mem_has_untrusted, mem_taint_reasons),
    ) = await asyncio.gather(
        _do_history(),
        _do_media_and_forwards(),
        _do_memory(),
    )
    timer.record("pre_ms", timer.elapsed_ms() / 1000.0)

    # Apply future-message cutoff, reset cutoff, excluded message IDs, delta watermark, and seam / unseen window
    has_seam_cutoff = bool(eff_session_fresh and handoff_text and (summary_cutoff_row_id > 0 or summary_cutoff_ts > 0))
    unseen_omitted_count = 0
    unseen_omission_note = ""
    if unseen_window_enabled:
        history_excl = set(excl_ids) | set(sent_turn_set)
        filtered_all = _filter_history_rows(
            raw_history_rows,
            session_is_fresh=eff_session_fresh,
            since_ts=eff_since_ts,
            since_msg_id=eff_since_mid,
            min_after_ts=reset_cutoff_ts,
            cutoff_ts=eff_cutoff_ts,
            exclude_msg_ids=history_excl,
            max_items=0,
        )
        if has_seam_cutoff:
            filtered_all = [
                r
                for r in filtered_all
                if (
                    int(r.get("id") or 0) > summary_cutoff_row_id
                    if (summary_cutoff_row_id > 0 and int(r.get("id") or 0) > 0)
                    else (summary_cutoff_ts > 0 and float(r.get("ts") or 0.0) > float(summary_cutoff_ts))
                )
            ]
        # Unified renderability filter BEFORE counting and slicing so omitted count matches displayed lines exactly
        renderable_rows = [r for r in filtered_all if _is_renderable_history_row(r, privileged=is_admin_dm)]
        # Raw window: up to GROUP_UNSEEN_MAX lines, newest first, within GROUP_UNSEEN_MAX_CHARS (GPT v3: ~1500-2400 chars).
        unseen_cap = unseen_max
        if unseen_max_chars > 0:
            used_chars = 0
            fit = 0
            for r_u in reversed(renderable_rows[-unseen_max:]):
                used_chars += min(len(str(r_u.get("text") or "")), 360) + 18
                if used_chars > unseen_max_chars and fit >= 3:
                    break
                fit += 1
            unseen_cap = max(1, min(unseen_max, fit))
        if len(renderable_rows) > unseen_cap:
            omitted_rows = renderable_rows[:-unseen_cap]
            history_rows = renderable_rows[-unseen_cap:]
            if is_delta_mode or has_seam_cutoff:
                unseen_omitted_count = len(omitted_rows)
                more_than_500 = (
                    (unseen_omitted_count > 500)
                    or (len(renderable_rows) > 500)
                    or (len(raw_history_rows) >= 501 and len(renderable_rows) > 400)
                )
                earliest_hm = _format_hm_safe(omitted_rows[0].get("ts")) if omitted_rows else "--:--"
                cnt_txt = "超过 500 条" if more_than_500 else f"{unseen_omitted_count} 条"
                if (allow_lookup is False) or (allow_lookup is None and is_ambient):
                    unseen_omission_note = f"⟦更早还有 {cnt_txt}未列出⟧"
                else:
                    since_part = f"（{earliest_hm} 起）" if earliest_hm != "--:--" else ""
                    unseen_omission_note = (
                        f"⟦未读较多：只列出最新 {unseen_cap} 条，更早还有 {cnt_txt}{since_part}，"
                        f"需要时用 qq_lookup 的 history 翻⟧"
                    )
        else:
            history_rows = renderable_rows
    else:
        recent_clean = _filter_history_rows(
            raw_history_rows,
            session_is_fresh=eff_session_fresh,
            since_ts=eff_since_ts,
            since_msg_id=eff_since_mid,
            min_after_ts=reset_cutoff_ts,
            cutoff_ts=eff_cutoff_ts,
            exclude_msg_ids=excl_ids,
            max_items=max(32, history_count) if has_seam_cutoff else history_count,
        )
        if has_seam_cutoff:
            after_cnt = sum(
                1
                for r in recent_clean
                if (
                    int(r.get("id") or 0) > summary_cutoff_row_id
                    if (summary_cutoff_row_id > 0 and int(r.get("id") or 0) > 0)
                    else (summary_cutoff_ts > 0 and float(r.get("ts") or 0.0) > float(summary_cutoff_ts))
                )
            )
            history_rows = recent_clean[-max(12, min(32, after_cnt)):]
        else:
            history_rows = recent_clean

    # First turn after a rollover: also show the last lines *before* the summary cutoff. The summary alone
    # loses tone, who-said-what and running jokes; overlapping with it is fine (ROLLOVER_HANDOFF_RAW_LINES=0 → off).
    handoff_raw_str = ""
    handoff_raw_lines = _env.safe_int(eff_env.get("ROLLOVER_HANDOFF_RAW_LINES"), 30, min_val=0, max_val=80)
    if has_seam_cutoff and handoff_raw_lines > 0:
        try:
            if summary_cutoff_row_id > 0:
                before_raw = await asyncio.to_thread(
                    _store_msgs.get_after_row_id,
                    chat_key,
                    0,
                    until_row_id=summary_cutoff_row_id,
                    limit=handoff_raw_lines * 2,
                    db_path=runtime_db_path,
                )
            else:
                before_raw = await asyncio.to_thread(
                    _store_msgs.get_after,
                    chat_key,
                    0.0,
                    limit=handoff_raw_lines * 2,
                    until_ts=float(summary_cutoff_ts),
                    db_path=runtime_db_path,
                )
            before_rows = [
                r
                for r in _filter_history_rows(
                    list(before_raw or ()),
                    session_is_fresh=True,
                    min_after_ts=reset_cutoff_ts,
                    cutoff_ts=eff_cutoff_ts,
                    exclude_msg_ids=set(excl_ids),
                    max_items=0,
                )
                if _is_renderable_history_row(r, privileged=is_admin_dm)
            ][-handoff_raw_lines:]
            budget, keep = 6000, 0
            for r_b in reversed(before_rows):
                budget -= min(len(str(r_b.get("text") or "")), 360) + 18
                if budget < 0:
                    break
                keep += 1
            if keep:
                handoff_raw_str = _format_history_lines(
                    before_rows[-keep:],
                    include_msg_ids=False,
                    max_items=0,
                    privileged=is_admin_dm,
                    sender_labeler=sender_labeler,
                )
        except Exception:
            handoff_raw_str = ""

    # Enrich peer_uids from refreshed cutoff-safe history_rows as well (for downstream [[QQ:wiki]] lookups)
    for r in reversed(history_rows):
        puid = str(r.get("user_id") or "").strip()
        if not puid or puid in seen_peers or puid == str(user_id) or (bot_qq_id and puid == str(bot_qq_id)):
            continue
        seen_peers.add(puid)
        peer_uids.append(puid)
        if len(peer_uids) >= 8:
            break

    recent_context = _build_recent_context(
        history_rows if history_rows else cached_recent[-12:], limit=12, privileged=is_admin_dm
    )
    include_mids = _qq_actions.should_include_message_ids(
        actor_role, group_id=group_id if is_group else None, is_dm=not is_group, policy=policy
    )
    allow_web = bool(
        enabled_flags.get("web_search", True)
        and _perm.is_allowed(
            "web_search",
            actor_role=actor_role,
            group_id=group_id if is_group else None,
            is_dm=not is_group,
            policy=policy,
            is_global_admin=eff_is_global_admin,
        )
    )

    # Taint tracking (MEM-C3 / Plan M0/M4 security invariant)
    taint_reasons: List[str] = []

    def _add_taint(reason: str) -> None:
        if reason and reason not in taint_reasons:
            taint_reasons.append(reason)

    if is_group:
        _add_taint("group_chat")
    elif not is_admin_dm:
        _add_taint("non_admin_dm")
    if forward_text:
        _add_taint("forward_msg")
    if image_blocks:
        _add_taint("inline_image" if is_admin_dm else "untrusted_image")
    if handoff_text and is_admin_dm:
        _add_taint("handoff_summary")
    elif eff_session_fresh and continuity_block and is_admin_dm:
        _add_taint("continuity_replay")
    if quoted_pre_reset_box[0] and is_admin_dm:
        _add_taint("quoted_pre_reset_msg")
    for r in mem_taint_reasons:
        _add_taint(r)
    if mem_has_untrusted and not mem_taint_reasons:
        _add_taint("user_public_memory")
    tainted = bool(taint_reasons) or bool(mem_has_untrusted)

    allow_local_tools_eff = bool(
        is_admin_dm
        and _perm.is_allowed(
            "admin_dm_local_tools",
            actor_role=actor_role,
            group_id=None,
            is_dm=True,
            policy=policy,
            is_global_admin=eff_is_global_admin,
        )
    )

    # Compute allowed capabilities upfront for both status header denial tags and skill card preloading
    allowed_caps: Set[str] = set()
    loaded_skills: Set[str] = set()
    skill_block = ""
    try:
        allowed_caps = _skill_cards.compute_allowed_caps(
            actor_role=actor_role,
            group_id=group_id if is_group else None,
            is_dm=not is_group,
            policy=policy,
            is_global_admin=eff_is_global_admin,
            enabled_plugins=enabled_flags,
        )
        card_ids = _skill_cards.select_cards_local(
            is_group=is_group,
            is_poke=is_poke,
            is_join=is_join,
            directly_addressed=(not is_ambient) and (not is_soft_call) and (not is_followup),
            soft_calling=bool(is_soft_call or is_followup),
            is_lurking=is_ambient,
            is_admin=eff_is_global_admin,
            user_text=combined_plain_text,
            has_replied_older=bool(has_replied_older),
            recently_rolled_over=bool(handoff_text),
            has_images=bool(image_blocks),
            allowed_caps=allowed_caps,
            enabled_plugins=enabled_flags,
        )
        if mcp_pull_enabled:
            card_ids = [c for c in card_ids if c == "admin_mod"]
        rendered_cards = []
        for cid in card_ids:
            body = _skill_cards.render_card_body(cid, allowed_caps, enabled_plugins=enabled_flags)
            if body:
                rendered_cards.append(body)
                loaded_skills.add(cid)
        skill_block = "\n\n".join(rendered_cards).strip()
    except Exception:
        skill_block = ""

    # Assemble V4 sections (mode_label matches GEMINI.md decision table; render_v4_status_header adds 群·/私·)
    if is_group:
        if is_join:
            mode_label = "进群"
        elif is_poke:
            mode_label = "管理员戳一戳" if (eff_is_global_admin and actor_role == "admin") else "戳一戳"
        elif is_ambient:
            mode_label = "潜水"
        elif is_followup:
            mode_label = "续聊"
        elif is_soft_call:
            mode_label = "软呼"
        else:
            mode_label = "管理员点名" if (eff_is_global_admin and actor_role == "admin") else "点名"
    else:
        mode_label = "戳一戳" if is_poke else "对话"
    eff_allow_lookup = (not bool(is_ambient)) if allow_lookup is None else bool(allow_lookup)
    meme_denied = bool(
        enabled_flags.get("sticker_library", True)
        and allowed_caps
        and ("send_sticker_library" not in allowed_caps)
    )
    poke_denied = bool(
        enabled_flags.get("qq_actions", True)
        and allowed_caps
        and ("poke" not in allowed_caps)
    )
    status_header_params: Dict[str, Any] = {
        "is_group": is_group,
        "mode_label": mode_label,
        "sender_name": sender_name,
        "sender_id": user_id,
        "is_admin": eff_is_global_admin,
        "is_join": is_join,
        "allow_local_tools": allow_local_tools_eff,
        "web_search_denied": not allow_web,
        "meme_denied": meme_denied,
        "poke_denied": poke_denied,
        "batch_size": len(batch_entries) if is_batch_mode else 1,
        "batch_distinct_senders": distinct_sender_count,
    }
    status_header = render_v4_status_header_safe(
        **status_header_params,
        allow_lookup=eff_allow_lookup,
    )

    # Remove redundant legacy action prompt block on V4 turns (keep V4 skill_cards + [[QQ:skill]])
    action_block = ""
    if eff_prompt_mode != "v4":
        action_block = _qq_actions.build_action_prompt_block(
            actor_role=actor_role,
            group_id=group_id if is_group else None,
            is_dm=not is_group,
            policy=policy,
            is_global_admin=eff_is_global_admin,
        )

    # Per-turn group state + read-only identity (ported from the offline prototype; existing memory.db only).
    identity_text = ""
    self_notes_text = ""
    group_state_block = ""
    gs_meme_text = ""
    gs_meme_sig = ""
    if eff_prompt_mode == "v4" and _group_state.enabled(eff_env):
        # The bot's own memory, every turn: read-only core from config + appendable notes from memory.db.
        try:
            identity_text, self_notes_text = await asyncio.to_thread(
                _group_state.self_memory_text, str(bot_qq_id or ""), eff_env, _mem_db_path_for_state(mem_db_path),
                chat_key,
            )
        except Exception:
            identity_text, self_notes_text = _group_state.identity_line(bot_qq_id, eff_env), ""
        if is_group and mem_recall_on:
            try:
                gs_names: Dict[str, str] = {}
                gs_recent: List[str] = []
                # "刚说过话的其他人" means just now: after a quiet night the history window reaches back days.
                recent_secs = _env.safe_int(eff_env.get("GROUP_STATE_RECENT_SECS"), 7200, min_val=0, max_val=7 * 86400)
                recent_floor = (time.time() - recent_secs) if recent_secs > 0 else 0.0
                for r in reversed(history_rows):
                    ruid = str(r.get("user_id") or "").strip()
                    if not ruid:
                        continue
                    gs_names.setdefault(ruid, str(r.get("sender_name") or ""))
                    try:
                        r_ts = float(r.get("ts") or 0.0)
                    except (TypeError, ValueError):
                        r_ts = 0.0
                    if ruid not in gs_recent and (recent_floor <= 0.0 or r_ts >= recent_floor):
                        gs_recent.append(ruid)
                gs_names[str(user_id)] = sender_name
                for be in batch_entries if is_batch_mode else ():
                    buid = str(be.get("user_id") or "").strip()
                    if buid:
                        gs_names[buid] = str(be.get("sender_name") or buid)
                gs_targets: List[str] = []
                gs_events = [event] + ([be.get("event") or {} for be in batch_entries] if is_batch_mode else [])
                for ev_i in gs_events:
                    msg_i = ev_i.get("message") if isinstance(ev_i, dict) else None
                    for seg in msg_i if isinstance(msg_i, list) else ():
                        if isinstance(seg, dict) and seg.get("type") == "at":
                            q = str((seg.get("data") or {}).get("qq") or "").strip()
                            if q.isdigit() and q != str(bot_qq_id):
                                gs_targets.append(q)
                reply_mid = str(texts.get("reply_to_id") or "").strip()
                if reply_mid:
                    for r in history_rows:
                        if str(r.get("message_id") or "") == reply_mid:
                            gs_targets.append(str(r.get("user_id") or ""))
                            break
                gs = await asyncio.to_thread(
                    _group_state.build_group_state,
                    db_path=_mem_db_path_for_state(mem_db_path),
                    chat_key=chat_key,
                    group_id=str(group_id or ""),
                    speaker_uids=list(batch_sender_uids or [str(user_id)]),
                    names=gs_names,
                    target_uids=gs_targets,
                    recent_uids=gs_recent,
                    query_text=combined_plain_text,
                    bot_qq_id=str(bot_qq_id or ""),
                    env=eff_env,
                    already_shown=memory_block,
                )
                group_state_block = str(gs.get("block") or "")
                gs_meme_text = str(gs.get("meme_text") or "")
                gs_meme_sig = str(gs.get("meme_sig") or "")
                if gs.get("claim_texts"):
                    memory_block = _group_state.drop_claim_lines(memory_block, gs["claim_texts"])
            except Exception:
                group_state_block = ""
                gs_meme_text = ""
    # Self memory and [群约定与群梗] were rebuilt and resent every turn (~46% of those lines repeated):
    # send them on the first turn of a session, then only when they change (refresh every N turns).
    stable_skipped: List[str] = []
    if eff_prompt_mode == "v4" and (identity_text or self_notes_text or gs_meme_text):
        refresh_turns = _env.safe_int(eff_env.get("PROMPT_STABLE_REFRESH_TURNS"), 15, min_val=0, max_val=200)
        sigs = {
            "identity": hashlib.sha1(identity_text.encode("utf-8")).hexdigest() if identity_text else "",
            "self_notes": hashlib.sha1(self_notes_text.encode("utf-8")).hexdigest() if self_notes_text else "",
            "meme": hashlib.sha1(gs_meme_sig.encode("utf-8")).hexdigest() if gs_meme_text else "",
        }
        send_now = _stable_blocks_to_send(chat_key, str(session_id or ""), eff_session_fresh, sigs, refresh_turns)
        if identity_text and "identity" not in send_now:
            identity_text = ""
            stable_skipped.append("自我记忆")
        if self_notes_text and "self_notes" not in send_now:
            self_notes_text = ""
            if "自我记忆" not in stable_skipped:
                stable_skipped.append("自我记忆")
        if gs_meme_text and "meme" not in send_now and group_state_block.startswith(gs_meme_text):
            group_state_block = group_state_block[len(gs_meme_text):].lstrip("\n")
            stable_skipped.append("群约定与群梗")
    if memory_block:
        # Recalled debts / bets / pacts about the bot keep a "not binding" tag even when the person who made
        # the claim is not in this turn (the 950万罐头 "条约" came back exactly that way, untagged).
        try:
            memory_block = _group_state.mark_claim_lines(memory_block, _group_state.bot_call_names(eff_env))
        except Exception:
            pass

    parts: List[str] = [status_header]
    if identity_text:
        parts.append(identity_text)
    if stable_skipped:
        parts.append(f"⟦{'、'.join(stable_skipped)}没变，见本会话前面⟧")
    if self_notes_text:
        parts.append(
            "<data src=self_notes>\n"
            + _san.neutralize_untrusted_delimiters(self_notes_text)
            + "\n</data>"
        )
    if action_block:
        parts.append(action_block)
    if skill_block:
        parts.append(skill_block)
    if handoff_text:
        parts.append(
            "<data src=handoff>\n"
            + _san.neutralize_untrusted_delimiters(handoff_text)
            + "\n</data>"
        )
        if handoff_raw_str:
            parts.append("<data src=handoff_raw>\n" + handoff_raw_str + "\n</data>")
    elif eff_session_fresh and continuity_block:
        parts.append(
            "<data src=continuity>\n"
            + _san.neutralize_untrusted_delimiters(continuity_block)
            + "\n</data>"
        )
    combined_mem = "\n\n".join(p for p in (memory_block, wiki_index_block) if p).strip()
    if combined_mem:
        parts.append(
            "<data src=memory>\n"
            + _san.neutralize_untrusted_delimiters(combined_mem)
            + "\n</data>"
        )
    if group_state_block:
        parts.append(
            "<data src=group_state>\n"
            + _san.neutralize_untrusted_delimiters(group_state_block)
            + "\n</data>"
        )

    emitted_members: List[str] = []
    if is_group:
        # Section 4.4: under unseen window, source member map from recent_pool (+ batch senders) instead of shrunk history_rows
        member_rows_src: List[Dict[str, Any]] = list(recent_pool if unseen_window_enabled else history_rows)
        if is_batch_mode:
            for be in batch_entries:
                member_rows_src.append({
                    "user_id": be.get("user_id") or "",
                    "sender_name": be.get("sender_name") or "",
                    "is_bot": 0,
                })
        members_line = _format_member_map(
            member_rows_src,
            sender_name=sender_name,
            user_id=user_id,
            bot_qq_id=bot_qq_id,
            seen_member_entries=None if eff_session_fresh else seen_member_entries,
            emitted_out=emitted_members,
        )
        if members_line:
            parts.append("<data src=members>\n" + members_line + "\n</data>")

    hist_str = _format_history_lines(
        history_rows,
        include_msg_ids=include_mids,
        max_items=max(len(history_rows), unseen_max if unseen_window_enabled else history_count),
        privileged=is_admin_dm,
        sender_labeler=sender_labeler,
    )
    if hist_str:
        hist_tag = '<data src=history mode="delta">' if is_delta_mode else "<data src=history>"
        parts.append(f"{hist_tag}\n{hist_str}\n</data>")
    if unseen_omission_note:
        # System-only notice strictly OUTSIDE <data> fence (Section 4.2)
        parts.append(unseen_omission_note)
    if forward_text:
        parts.append(
            "<data src=forward>\n"
            + _san.neutralize_untrusted_delimiters(forward_text)
            + "\n</data>"
        )

    attach_sys_note = ""
    if loaded_image_specs:
        img_tags = [
            f"⟦图{idx + 1}⟧={_san.sanitize_untrusted_text(str(sp.get('label') or '图片'), single_line=True, max_len=48)}"
            for idx, sp in enumerate(loaded_image_specs)
        ]
        attach_sys_note = f"[附图: {', '.join(img_tags)}]"
    elif expected_primary_images > 0 and failed_primary_images > 0:
        attach_sys_note = f"[注: 有 {failed_primary_images} 张图片因体积超限或链接失效未能加载]"

    attached_mids: List[str] = []
    for sp in loaded_image_specs:
        smid = str(sp.get("source_mid") or "").strip()
        if smid and smid not in attached_mids:
            attached_mids.append(smid)
    if (not is_batch_mode) and cur_ev_mid and image_blocks and texts.get("has_image") and cur_ev_mid not in attached_mids:
        attached_mids.append(cur_ev_mid)

    if is_batch_mode:
        parts.append(_render_batch_chat_block(batch_entries, sender_labeler=sender_labeler))
    else:
        cur_msg_body = plain_text
        if is_join:
            join_uids = [
                _safe_attr_id(u)
                for u in (event.get("join_user_ids") or ())
                if _safe_attr_id(u)
            ]
            if len(join_uids) > 1:
                cur_msg_body = f"新群友 {', '.join(join_uids[:8])} 等共 {len(join_uids)} 位刚刚加入了本群"
            elif plain_text and "位新成员入群" in plain_text:
                cur_msg_body = plain_text
            else:
                cur_msg_body = f"新群友 {sender_name}({user_id}) 刚刚加入了本群"
        elif is_poke:
            cur_msg_body = f"{sender_name} 戳了戳你"
        elif texts.get("is_bare_at"):
            cur_msg_body = "[只@了你]"
        elif not cur_msg_body and texts.get("reply_to_id"):
            cur_msg_body = "[引用了上述消息并@了你]" if texts.get("mentioned_bot") else "[引用了上述消息]"
        elif not cur_msg_body and image_blocks:
            cur_msg_body = "[发送了图片]"
        elif not cur_msg_body:
            cur_msg_body = texts.get("rendered_text") or "[消息]"

        chat_lines: List[str] = []
        if quote_context_line:
            chat_lines.append(quote_context_line)
        chat_lines.append(cur_msg_body)

        safe_cur = _san.sanitize_untrusted_text("\n".join(chat_lines), single_line=False, max_len=2400)
        safe_sender_attr = _safe_attr_sender(sender_name)
        safe_uid_attr = _safe_attr_id(user_id)
        safe_mid_attr = _safe_attr_id(event.get("message_id")) if include_mids else ""
        mid_attr = f" msg_id={safe_mid_attr}" if safe_mid_attr else ""
        parts.append(f"<data src=chat sender={safe_sender_attr}({safe_uid_attr}){mid_attr}>\n{safe_cur}\n</data>")

    if attach_sys_note:
        parts.append(attach_sys_note)

    if is_batch_mode and eff_multi_bubble and distinct_sender_count >= 2 and (not is_ambient):
        allow_reply_quote = bool(
            _perm.is_allowed(
                "reply_quote",
                actor_role=actor_role,
                group_id=group_id if is_group else None,
                is_dm=not is_group,
                policy=policy,
                is_global_admin=eff_is_global_admin,
            )
        )
        allow_at_member = bool(
            _perm.is_allowed(
                "at_member",
                actor_role=actor_role,
                group_id=group_id if is_group else None,
                is_dm=not is_group,
                policy=policy,
                is_global_admin=eff_is_global_admin,
            )
        )
        sample_mids: List[str] = []
        sample_uids: List[str] = []
        seen_s_uids: Set[str] = set()
        for be in batch_entries:
            su = str(be.get("user_id") or "").strip()
            sm = str(be.get("message_id") or "").strip()
            if su and su not in seen_s_uids:
                seen_s_uids.add(su)
                sample_uids.append(su)
                if sm:
                    sample_mids.append(sm)
            if len(sample_uids) >= 2:
                break
        if len(sample_mids) < 2:
            for be in batch_entries:
                sm = str(be.get("message_id") or "").strip()
                if sm and sm not in sample_mids:
                    sample_mids.append(sm)
                if len(sample_mids) >= 2:
                    break
        parts.append(
            _build_split_hint_block(
                distinct_senders=distinct_sender_count,
                item_count=len(batch_entries),
                sample_mids=sample_mids,
                sample_uids=sample_uids,
                allow_reply_quote=allow_reply_quote,
                allow_at_user=allow_at_member,
            )
        )
    elif (
        eff_multi_bubble
        and eff_single_max_bubbles >= 2
        and (not is_ambient)
        and (not is_poke)
        and (not is_join)
    ):
        parts.append(_build_single_split_hint_block(max_bubbles=eff_single_max_bubbles))

    if (
        (not is_admin_dm)
        and bool(enabled_flags.get("style_hygiene", True))
        and bool((plugin_settings.get("style_hygiene") or {}).get("inject_motif_guard", True))
    ):
        own_recent = await asyncio.to_thread(
            _style_guard.load_own_recent, str(runtime_db_path or _env.resolve_runtime_db_path()), chat_key
        )
        style_hint = _style_guard.build_style_hint(
            own_recent,
            motifs=_env.split_csv(eff_env.get("BOT_OVERUSED_MOTIFS") or _style_guard.DEFAULT_MOTIFS),
            lookback=_env.safe_int(
                eff_env.get("BOT_OVERUSED_LOOKBACK"), _style_guard.LOOKBACK, min_val=2, max_val=30
            ),
        )
        if style_hint:
            parts.append(style_hint)

    # Compute next incremental history watermark across injected history + current trigger event(s)
    wm_ts, wm_mid = (0.0, "") if eff_session_fresh else (eff_since_ts, eff_since_mid)
    for r in history_rows:
        wm_ts, wm_mid = _advance_watermark(
            wm_ts, wm_mid, float(r.get("ts") or 0), str(r.get("message_id") or "").strip()
        )
    if is_batch_mode:
        for be in batch_entries:
            b_ts_v = float(be.get("ts") or 0.0)
            if eff_cutoff_ts > 0.0 and b_ts_v > eff_cutoff_ts:
                b_ts_v = eff_cutoff_ts
            wm_ts, wm_mid = _advance_watermark(wm_ts, wm_mid, b_ts_v, str(be.get("message_id") or "").strip())
    ev_raw_ts = event.get("time")
    if ev_raw_ts is not None:
        ev_ts_val = float(
            _onebot.sanitize_event_timestamp(
                ev_raw_ts, int(eff_cutoff_ts) if eff_cutoff_ts > 0.0 else int(time.time())
            )
        )
    elif eff_cutoff_ts > 0.0:
        ev_ts_val = eff_cutoff_ts
    else:
        ev_ts_val = 0.0
    if eff_cutoff_ts > 0.0 and ev_ts_val > eff_cutoff_ts:
        ev_ts_val = eff_cutoff_ts
    wm_ts, wm_mid = _advance_watermark(wm_ts, wm_mid, ev_ts_val, cur_ev_mid)

    prompt_text = "\n\n".join(p for p in parts if p)
    blocks: List[Dict[str, Any]] = [{"type": "text", "text": prompt_text}]
    blocks.extend(image_blocks)

    return PreparedTurn(
        blocks=blocks,
        downloaded_images=downloaded_images,
        tainted=tainted,
        taint_reasons=taint_reasons,
        allow_web_search=allow_web,
        stage_ms={k: v for k, v in timer.snapshot().items() if isinstance(v, int)},
        recent_context=recent_context,
        sender_name=sender_name,
        actor_role=actor_role,
        is_admin_dm=is_admin_dm,
        plain_text=combined_plain_text,
        memory_text=combined_memory_text,
        allow_local_tools=allow_local_tools_eff,
        peer_uids=peer_uids,
        allowed_caps=allowed_caps,
        loaded_skills=loaded_skills,
        enabled_plugins=enabled_flags,
        prompt_mode=eff_prompt_mode,
        history_watermark_ts=wm_ts,
        history_watermark_msg_id=wm_mid,
        status_header_params=status_header_params,
        attached_image_mids=attached_mids,
        emitted_member_entries=emitted_members,
        expanded_forward_mids=expanded_fwd_mids,
        unseen_omitted_count=unseen_omitted_count,
    )

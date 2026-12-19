"""Single-authority per-chat turn scheduler, timed non-mention batching, cross-user coalescing & repeat-chain coordinator.

Implements:
- P1.5 (Section 7.7): Per-group timed non-@ batching (follow-up 10s within 60s rolling window,
  ambient 120s fixed interval, shared daily limit 300), removing all 6 redundant legacy gates.
- P3 (Sections 5.1 & 5.4): Cross-user role-tier x trigger-class batching (global_admin direct /
  group_admin direct / member direct / autonomous soft-call & follow-up), split queue caps
  (12 direct+soft+followup+poke+join vs 4 ambient) with drop reasons, ambient absorption, and
  original batch-item preservation.
"""
from __future__ import annotations

import asyncio
import collections
from collections.abc import Mapping
import dataclasses
import datetime
import time
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Set, Tuple

from hakimi.infra import env as _env
from hakimi.infra import permissions as _perm
import call_detect as _call
import repeat_chain as _rc

from . import onebot as _onebot

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))

_DEPRECATED_AMBIENT_KEYS: Tuple[str, ...] = (
    "GUARD_AMBIENT_GAP_SECS",
    "GUARD_AMBIENT_TRAILING",
    "GUARD_AMBIENT_TRAILING_MAX_WAIT_SECS",
    "GUARD_AMBIENT_MAX_AGE_SECS",
    "GUARD_AMBIENT_BACKOFF",
    "GUARD_AMBIENT_MAX_GAP_SECS",
    "GUARD_AMBIENT_MAX_PER_HOUR",
    "GUARD_AMBIENT_MIN_MSGS",
    "GUARD_AMBIENT_PROB",
    "AMBIENT_WINDOW_SECS",
    "AMBIENT_MAX_PER_WINDOW",
    "ACTIVE_CONV_MAX_PER_WINDOW",
)


def _today_cn() -> str:
    return datetime.datetime.now(TZ_CN).strftime("%Y-%m-%d")


def warn_deprecated_env_keys(
    env: Optional[Mapping[str, Any]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> List[str]:
    """Return deprecated env keys present in ``env`` and emit one startup warning line."""
    src = env if isinstance(env, Mapping) else _env.parse_file()
    found = [k for k in _DEPRECATED_AMBIENT_KEYS if k in src and str(src.get(k) or "").strip() != ""]
    if found and callable(log_fn):
        log_fn(f"WARNING: 检测到已废弃并被忽略的配置项（可从 bot.env 安全移除）：{', '.join(found)}")
    return found


@dataclasses.dataclass
class _PendingItem:
    priority: int
    ts: float
    event: Dict[str, Any]
    meta: Dict[str, Any]


def _is_pure_ambient_meta(meta: Mapping[str, Any]) -> bool:
    if not isinstance(meta, Mapping):
        return False
    if meta.get("is_poke") or meta.get("is_join") or meta.get("is_soft_call") or meta.get("is_followup"):
        return False
    tk = str(meta.get("trigger_kind") or "").strip().lower()
    if tk in ("direct", "soft_call", "followup", "poke", "join"):
        return False
    return bool(meta.get("is_ambient")) or tk == "ambient"


def _is_soft_or_followup_meta(meta: Mapping[str, Any]) -> bool:
    if not isinstance(meta, Mapping):
        return False
    if meta.get("is_poke") or meta.get("is_join"):
        return False
    tk = str(meta.get("trigger_kind") or "").strip().lower()
    return bool(meta.get("is_soft_call") or meta.get("is_followup") or tk in ("soft_call", "followup"))


def _normalize_role_tier(event: Dict[str, Any], meta: Dict[str, Any]) -> str:
    m = meta if isinstance(meta, dict) else {}
    ev = event if isinstance(event, dict) else {}
    raw_bucket = str(m.get("role_bucket") or "").strip().lower()
    if raw_bucket == "global_admin" or bool(m.get("is_global_admin")):
        return "global_admin"
    if raw_bucket in ("group_admin", "admin"):
        return "group_admin"
    if raw_bucket == "member":
        return "member"
    raw_actor = str(m.get("actor_role") or "").strip().lower()
    if raw_actor == "admin":
        return "group_admin"
    sender = ev.get("sender") if isinstance(ev.get("sender"), dict) else {}
    s_role = str(sender.get("role") or "").strip().lower()
    if s_role in ("owner", "admin"):
        return "group_admin"
    return "member"


def _derive_coalesce_key(
    event: Dict[str, Any],
    meta: Dict[str, Any],
    *,
    batch_merge_enabled: bool = True,
) -> Tuple[str, ...]:
    """Derive batching key.

    - ``poke`` and ``join`` NEVER coalesce (return ``()``).
    - When ``batch_merge_enabled=True`` (Section 5.1): returns ``(role_tier, trigger_class)``:
        * ``("global_admin", "direct")``
        * ``("group_admin", "direct")``
        * ``("member", "direct")``
        * ``("autonomous", "soft_or_followup")``
        * ``("ambient", "ambient")``
    - When ``batch_merge_enabled=False`` (legacy rollback switch): returns ``(user_id, role_bucket)``.
    """
    m = meta if isinstance(meta, dict) else {}
    ev = event if isinstance(event, dict) else {}

    notice_type = str(ev.get("notice_type") or "").strip().lower()
    sub_type = str(ev.get("sub_type") or "").strip().lower()
    is_poke = bool(m.get("is_poke")) or (notice_type == "notify" and sub_type == "poke")
    is_join = bool(m.get("is_join")) or (notice_type == "group_increase")
    raw_trigger = str(m.get("trigger_kind") or "").strip().lower()
    if is_poke or is_join or raw_trigger in ("poke", "join"):
        return ()

    if not batch_merge_enabled:
        uid = str(m.get("user_id") or ev.get("user_id") or "").strip()
        if not uid:
            return ()
        sender = ev.get("sender") if isinstance(ev.get("sender"), dict) else {}
        role_bucket = str(
            m.get("role_bucket") or m.get("actor_role") or sender.get("role") or "member"
        ).strip().lower()
        return (uid, role_bucket)

    if _is_pure_ambient_meta(m):
        return ("ambient", "ambient")
    if _is_soft_or_followup_meta(m):
        return ("autonomous", "soft_or_followup")

    uid = str(m.get("user_id") or ev.get("user_id") or "").strip()
    if not uid:
        return ()
    return (_normalize_role_tier(ev, m), "direct")


def _batch_sort_priority(item: _PendingItem) -> int:
    """Section 5.1 batch scheduling order (smaller runs first)."""
    ck = _derive_coalesce_key(item.event, item.meta, batch_merge_enabled=True)
    if ck == ("global_admin", "direct"):
        return 0
    if ck == ("group_admin", "direct"):
        return 1
    if ck == ("member", "direct"):
        return 2
    if not ck:
        # poke / join
        return 3
    if ck == ("autonomous", "soft_or_followup"):
        return 4
    if ck == ("ambient", "ambient"):
        return 5
    return max(0, int(item.priority)) + 2


def _item_event_ts(it: _PendingItem) -> float:
    ev = it.event if isinstance(it.event, dict) else {}
    raw_t = ev.get("time")
    if raw_t is not None:
        san = _onebot.sanitize_event_timestamp(raw_t, 0)
        if san > 0:
            return float(san)
    return float(it.ts or 0.0)


def coalesce_pending_events(
    items: List[_PendingItem],
    *,
    bot_qq_id: str = "",
    max_images: int = 4,
    preserve_batch_items: bool = True,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Coalesce queued OneBot v11 events.

    When ``len(items) >= 2`` and ``preserve_batch_items=True`` (Section 5.5):
    - Keeps ``items[-1].event`` as the primary event (without collapsing into a fake concatenated message).
    - Attaches ``meta["batch_items"]`` with every original event & metadata intact so ``prompt.py``
      renders per-item quotes, images, forwards, and message IDs cleanly.
    """
    mids = [
        str(it.event.get("message_id") or "").strip()
        for it in items
        if isinstance(it.event, dict) and str(it.event.get("message_id") or "").strip()
    ]
    if len(items) == 1:
        ev0 = dict(items[0].event)
        m0 = dict(items[0].meta)
        uid0 = str(ev0.get("user_id") or "").strip()
        m0["coalesced_sender_ids"] = [uid0] if uid0 else []
        m0["coalesced_msg_ids"] = mids
        m0["coalesced_count"] = 1
        m0["batch_distinct_senders"] = 1 if uid0 else 0
        m0["is_poke"] = bool(m0.get("is_poke"))
        m0["is_join"] = bool(m0.get("is_join"))
        m0["is_followup"] = bool(m0.get("is_followup") or str(m0.get("trigger_kind") or "").lower() == "followup")
        m0.pop("batch_items", None)
        return ev0, m0

    # Ordered distinct sender IDs (preserving appearance order)
    ordered_senders: List[str] = []
    for it in items:
        uid = str(it.event.get("user_id") or "").strip()
        if uid and uid not in ordered_senders:
            ordered_senders.append(uid)

    valid_ts = [
        _onebot.sanitize_event_timestamp(it.event.get("time"), 0)
        for it in items
        if isinstance(it.event, dict) and it.event.get("time") is not None
    ]
    valid_ts = [t for t in valid_ts if t > 0]
    latest = dict(items[-1].event)
    latest["time"] = max(valid_ts) if valid_ts else int(time.time())

    # Derive trigger booleans strictly from batch items:
    # In role×trigger partitioned mode all items share the same trigger class;
    # in legacy fallback mode preserve strict non-promotion (soft_call/followup never promoted to direct unless direct present).
    has_direct = any(
        (not _is_pure_ambient_meta(it.meta)) and (not _is_soft_or_followup_meta(it.meta))
        for it in items
    )
    has_soft = any(
        bool(it.meta.get("is_soft_call")) or str(it.meta.get("trigger_kind") or "").lower() == "soft_call"
        for it in items
    )
    has_followup = any(
        bool(it.meta.get("is_followup")) or str(it.meta.get("trigger_kind") or "").lower() == "followup"
        for it in items
    )

    merged_meta = dict(items[-1].meta)
    merged_meta["coalesced_sender_ids"] = ordered_senders
    merged_meta["coalesced_msg_ids"] = mids
    merged_meta["coalesced_count"] = len(items)
    merged_meta["batch_distinct_senders"] = len(ordered_senders)
    merged_meta["is_ambient"] = not (has_direct or has_soft or has_followup)
    merged_meta["is_soft_call"] = (not has_direct) and has_soft
    merged_meta["is_followup"] = (not has_direct) and (not has_soft) and has_followup
    merged_meta["is_poke"] = any(bool(it.meta.get("is_poke")) for it in items)
    merged_meta["is_join"] = any(bool(it.meta.get("is_join")) for it in items)

    if preserve_batch_items:
        merged_meta["batch_items"] = [
            {
                "event": dict(it.event),
                "meta": dict(it.meta),
                "ts": _item_event_ts(it),
            }
            for it in items
        ]
        return latest, merged_meta

    # Legacy synthetic-message merge path (when BATCH_MERGE_ENABLED=0)
    merged_segs: List[Dict[str, Any]] = []
    seen_reply = False
    seen_at_bot = False
    img_count = 0
    fwd_count = 0

    for idx, it in enumerate(items):
        ev = it.event
        raw_msg = ev.get("message")
        if raw_msg is None:
            raw_msg = ev.get("raw_message", "")
        segs = _onebot._normalize_segments(raw_msg)
        sender_name = _onebot.extract_sender_name(ev)
        has_text_or_face = False
        prefix_added = False
        for seg in segs:
            st = str(seg.get("type") or "").strip().lower()
            dt = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if st == "reply":
                if not seen_reply and str(dt.get("id") or "").strip():
                    merged_segs.insert(0, seg)
                    seen_reply = True
            elif st == "at":
                qq = str(dt.get("qq") or "").strip()
                if bot_qq_id and qq == str(bot_qq_id):
                    if not seen_at_bot:
                        merged_segs.append(seg)
                        seen_at_bot = True
                else:
                    merged_segs.append(seg)
            elif st == "image":
                if img_count < max_images:
                    merged_segs.append(seg)
                    img_count += 1
            elif st == "forward":
                if fwd_count < 2:
                    merged_segs.append(seg)
                    fwd_count += 1
            elif st in ("record", "video", "file", "json"):
                merged_segs.append(seg)
            elif st in ("text", "face", "mface"):
                if not prefix_added and len(items) > 1:
                    sep = "\n" if idx > 0 and merged_segs else ""
                    merged_segs.append({"type": "text", "data": {"text": f"{sep}{sender_name}: "}})
                    prefix_added = True
                merged_segs.append(seg)
                has_text_or_face = True
        if not has_text_or_face and seen_at_bot and idx == len(items) - 1 and not any(
            s.get("type") == "text"
            and str((s.get("data") if isinstance(s.get("data"), dict) else {}).get("text") or "").strip()
            for s in merged_segs
        ):
            merged_segs.append({"type": "text", "data": {"text": "[只@了你]"}})

    latest["message"] = merged_segs
    merged_meta.pop("batch_items", None)
    return latest, merged_meta


class ChatTurnCoordinator:
    """Authoritative concurrency, timed non-@ pacing, role×trigger batching & cancellation manager."""

    def __init__(
        self,
        *,
        max_queue_per_chat: Optional[int] = None,
        max_direct_queue: int = 12,
        max_ambient_queue: int = 4,
        max_tracked_chats: int = 512,
    ) -> None:
        self._locks: Dict[str, asyncio.Lock] = {}
        self._active_tasks: Dict[str, asyncio.Task] = {}
        self._active_loops: Set[str] = set()
        self._queues: Dict[str, Deque[_PendingItem]] = {}
        if max_queue_per_chat is not None:
            cap = max(2, int(max_queue_per_chat))
            self._max_direct_queue = cap
            self._max_ambient_queue = cap
            self._max_queue = cap
            self._legacy_single_cap = True
        else:
            self._max_direct_queue = max(2, int(max_direct_queue))
            self._max_ambient_queue = max(1, int(max_ambient_queue))
            self._max_queue = self._max_direct_queue + self._max_ambient_queue
            self._legacy_single_cap = False
        self._max_tracked_chats = max(32, int(max_tracked_chats))

        # Timed non-@ batching & follow-up state (per group_id)
        self._ambient_last_ts: Dict[str, float] = {}
        self._active_conv_state: Dict[str, Dict[str, float]] = {}  # gid -> {uid: last time we replied to them}
        self._ambient_daily: Dict[Tuple[str, str], int] = {}
        self._repeat_windows: Dict[str, Deque[Tuple[float, str, Tuple[Any, ...]]]] = {}
        self._repeat_last_sent: Dict[Tuple[str, Tuple[Any, ...]], float] = {}

        # Poke burst coalescing & group join welcome cooldown
        self._poke_counts: Dict[Tuple[str, str], Tuple[float, int]] = {}
        # Other bots may wake us only within a small budget (see ``_decide_peer_bot``).
        self._last_human_ts: Dict[str, float] = {}
        self._peer_wake_log: Dict[str, List[Tuple[float, str]]] = {}
        self._join_last_ts: Dict[str, float] = {}

    def _evict_idle_state(self) -> None:
        """Bounded eviction of idle per-chat lock/queue entries (SYS-M10)."""
        if len(self._queues) > self._max_tracked_chats:
            empty_keys = [
                k for k, q in list(self._queues.items())
                if not q and k not in self._active_loops
            ]
            for k in empty_keys:
                self._queues.pop(k, None)
                if len(self._queues) <= self._max_tracked_chats:
                    break
        if len(self._locks) > self._max_tracked_chats:
            idle_locks = [
                k for k, lk in list(self._locks.items())
                if (not lk.locked())
                and k not in self._active_loops
                and k not in self._active_tasks
                and not self._queues.get(k)
            ]
            for k in idle_locks:
                self._locks.pop(k, None)
                self._queues.pop(k, None)
                if len(self._locks) <= self._max_tracked_chats:
                    break
        for mp in (
            self._ambient_last_ts,
            self._active_conv_state,
            self._repeat_windows,
        ):
            if len(mp) > self._max_tracked_chats:
                excess = len(mp) - self._max_tracked_chats
                for k in list(mp.keys())[:excess]:
                    mp.pop(k, None)

    def try_claim_loop(self, chat_key: str) -> bool:
        """Synchronously claim chat-loop ownership to eliminate double ``_run_chat_loop`` races (SYS-H7)."""
        ck = str(chat_key or "").strip()
        if not ck or ck in self._active_loops:
            return False
        self._active_loops.add(ck)
        return True

    def release_loop(self, chat_key: str) -> None:
        """Release chat-loop ownership and prune empty/idle state."""
        ck = str(chat_key or "").strip()
        if not ck:
            return
        self._active_loops.discard(ck)
        q = self._queues.get(ck)
        if q is not None and not q:
            self._queues.pop(ck, None)
        self._evict_idle_state()

    def get_lock(self, chat_key: str) -> asyncio.Lock:
        lk = self._locks.get(chat_key)
        if lk is None:
            lk = asyncio.Lock()
            self._locks[chat_key] = lk
            if len(self._locks) > self._max_tracked_chats:
                self._evict_idle_state()
        return lk

    def is_busy(self, chat_key: str) -> bool:
        lk = self._locks.get(chat_key)
        return bool(chat_key in self._active_loops or (lk is not None and lk.locked()))

    def set_active_task(self, chat_key: str, task: Optional[asyncio.Task]) -> None:
        if task is None:
            self._active_tasks.pop(chat_key, None)
        else:
            self._active_tasks[chat_key] = task

    def get_active_task(self, chat_key: str) -> Optional[asyncio.Task]:
        return self._active_tasks.get(str(chat_key or "").strip())

    def has_queued(self, chat_key: str) -> bool:
        q = self._queues.get(str(chat_key or "").strip())
        return bool(q)

    def peek_queued_msg_ids(self, chat_key: str) -> Set[str]:
        """Return message IDs of ALL items currently waiting in ``chat_key``'s queue (Section 5.1)."""
        q = self._queues.get(str(chat_key or "").strip())
        if not q:
            return set()
        out: Set[str] = set()
        for it in list(q):
            ev = it.event if isinstance(it.event, dict) else {}
            mid = str(ev.get("message_id") or "").strip()
            if mid:
                out.add(mid)
        return out

    def clear_queue(self, chat_key: str) -> int:
        q = self._queues.pop(str(chat_key or "").strip(), None)
        return len(q) if q else 0

    def cancel_active_turn(self, chat_key: str) -> bool:
        """Cancel currently running turn task for ``chat_key`` (used by ``/stop``)."""
        task = self._active_tasks.get(chat_key)
        if task is not None and not task.done():
            task.cancel()
            return True
        return False

    def enqueue_while_busy_ex(
        self,
        chat_key: str,
        event: Dict[str, Any],
        *,
        priority: int = 1,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Queue an inbound event with separate direct (12) vs ambient (4) caps; returns ``(accepted, drop_info)``."""
        q = self._queues.get(chat_key)
        if q is None:
            q = collections.deque()
            self._queues[chat_key] = q
            if len(self._queues) > self._max_tracked_chats:
                self._evict_idle_state()

        ev_copy = dict(event)
        meta_copy = dict(meta or {})
        item = _PendingItem(priority=int(priority), ts=time.time(), event=ev_copy, meta=meta_copy)
        item_is_ambient = _is_pure_ambient_meta(meta_copy)
        drop_info: Optional[Dict[str, Any]] = None

        if self._legacy_single_cap:
            if len(q) >= self._max_queue:
                worst_idx = 0
                worst_prio = q[0].priority
                for idx in range(1, len(q)):
                    if q[idx].priority > worst_prio:
                        worst_prio = q[idx].priority
                        worst_idx = idx
                if worst_prio >= item.priority:
                    evicted = q[worst_idx]
                    del q[worst_idx]
                    drop_info = {
                        "reason": "evicted",
                        "chat_key": chat_key,
                        "mid": str(evicted.event.get("message_id") or ""),
                        "user_id": str(evicted.event.get("user_id") or ""),
                        "queue_class": "ambient" if _is_pure_ambient_meta(evicted.meta) else "direct",
                    }
                else:
                    return False, {
                        "reason": "rejected",
                        "chat_key": chat_key,
                        "mid": str(ev_copy.get("message_id") or ""),
                        "user_id": str(ev_copy.get("user_id") or ""),
                        "queue_class": "ambient" if item_is_ambient else "direct",
                    }
            q.append(item)
            return True, drop_info

        # Split queue cap: direct+soft+followup+poke+join (12) vs ambient (4)
        cap = self._max_ambient_queue if item_is_ambient else self._max_direct_queue
        same_class_indices = [
            idx for idx, it in enumerate(q)
            if _is_pure_ambient_meta(it.meta) == item_is_ambient
        ]
        if len(same_class_indices) >= cap:
            item_rank = _batch_sort_priority(item)
            worst_idx = same_class_indices[0]
            worst_rank = _batch_sort_priority(q[worst_idx])
            for idx in same_class_indices[1:]:
                r = _batch_sort_priority(q[idx])
                if r > worst_rank:
                    worst_rank = r
                    worst_idx = idx
            if worst_rank >= item_rank:
                evicted = q[worst_idx]
                del q[worst_idx]
                drop_info = {
                    "reason": "evicted",
                    "chat_key": chat_key,
                    "mid": str(evicted.event.get("message_id") or ""),
                    "user_id": str(evicted.event.get("user_id") or ""),
                    "queue_class": "ambient" if item_is_ambient else "direct",
                }
            else:
                return False, {
                    "reason": "rejected",
                    "chat_key": chat_key,
                    "mid": str(ev_copy.get("message_id") or ""),
                    "user_id": str(ev_copy.get("user_id") or ""),
                    "queue_class": "ambient" if item_is_ambient else "direct",
                }

        q.append(item)
        return True, drop_info

    def enqueue_while_busy(
        self,
        chat_key: str,
        event: Dict[str, Any],
        *,
        priority: int = 1,
        meta: Optional[Dict[str, Any]] = None,
        drop_out: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Backward-compatible boolean wrapper around ``enqueue_while_busy_ex``."""
        ok, drop_info = self.enqueue_while_busy_ex(chat_key, event, priority=priority, meta=meta)
        if drop_out is not None and isinstance(drop_info, dict):
            drop_out.clear()
            drop_out.update(drop_info)
        return ok

    def prepend_pending(
        self,
        chat_key: str,
        event: Dict[str, Any],
        *,
        priority: int = 1,
        meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Insert an already-claimed trigger event at the head of ``chat_key``'s queue (used by ``BATCH_GATHER_MS``)."""
        q = self._queues.get(chat_key)
        if q is None:
            q = collections.deque()
            self._queues[chat_key] = q
        q.appendleft(_PendingItem(priority=int(priority), ts=time.time(), event=dict(event), meta=dict(meta or {})))

    def pop_coalesced_pending(
        self,
        chat_key: str,
        *,
        bot_qq_id: str = "",
        batch_merge_enabled: Optional[bool] = None,
        max_batch_items: Optional[int] = None,
        max_bubbles: Optional[int] = None,
        multi_bubble_enabled: Optional[bool] = None,
        is_group: Optional[bool] = None,
        env: Optional[Mapping[str, Any]] = None,
    ) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """Pop the next batch of queued events obeying role-tier × trigger-class partitioning (Section 5.1)."""
        q = self._queues.get(chat_key)
        if not q:
            return None

        eff_env = env if isinstance(env, Mapping) else _env.snapshot_env()
        eff_is_group = bool(chat_key.startswith("g:")) if is_group is None else bool(is_group)
        eff_batch_merge = (
            _env.env_bool("BATCH_MERGE_ENABLED", True, env=eff_env)
            if batch_merge_enabled is None
            else bool(batch_merge_enabled)
        )
        eff_max_items = (
            _env.env_int("BATCH_MAX_ITEMS", 4, min_val=1, max_val=8, env=eff_env)
            if max_batch_items is None
            else max(1, int(max_batch_items))
        )
        eff_multi_bubble = (
            _env.env_bool("REPLY_MULTI_BUBBLE", True, env=eff_env)
            if multi_bubble_enabled is None
            else bool(multi_bubble_enabled)
        )
        eff_max_bubbles = (
            _env.env_int("REPLY_MAX_BUBBLES", 4, min_val=1, max_val=8, env=eff_env)
            if max_bubbles is None
            else max(1, int(max_bubbles))
        )
        if eff_multi_bubble:
            eff_max_items = max(1, min(eff_max_items, eff_max_bubbles))

        use_role_partition = bool(eff_batch_merge and eff_is_group)

        # Pick highest-priority item (FIFO tie-break)
        best_idx = 0
        best_rank = _batch_sort_priority(q[0]) if use_role_partition else q[0].priority
        for idx in range(1, len(q)):
            r = _batch_sort_priority(q[idx]) if use_role_partition else q[idx].priority
            if r < best_rank:
                best_rank = r
                best_idx = idx

        first = q[best_idx]
        ck = _derive_coalesce_key(first.event, first.meta, batch_merge_enabled=use_role_partition)
        if not ck:
            # Poke / join / missing-sender: NEVER coalesce (1-item batch only)
            batch = [first]
            del q[best_idx]
        else:
            matched_indices = [
                i for i in range(len(q))
                if _derive_coalesce_key(q[i].event, q[i].meta, batch_merge_enabled=use_role_partition) == ck
            ]
            if use_role_partition:
                # Cap batch size; excess stays in queue for the next batch
                matched_indices = matched_indices[:eff_max_items]
            matched_set = set(matched_indices)
            batch = [q[i] for i in matched_indices]
            remaining = [q[i] for i in range(len(q)) if i not in matched_set]
            q.clear()
            q.extend(remaining)

        # Section 5.1: When popping a non-ambient group batch, absorb queued pure-ambient items
        # whose trigger timestamp <= batch max timestamp (they are already in runtime.db and will
        # appear in this batch's unread window). Follow-up items are NEVER absorbed!
        absorbed_ambient_mids: List[str] = []
        picked_is_ambient = bool(batch) and all(_is_pure_ambient_meta(it.meta) for it in batch)
        if use_role_partition and (not picked_is_ambient) and q:
            batch_max_ts = max(_item_event_ts(it) for it in batch)
            kept: List[_PendingItem] = []
            for rem_it in list(q):
                if _is_pure_ambient_meta(rem_it.meta) and _item_event_ts(rem_it) <= batch_max_ts:
                    rmid = str(rem_it.event.get("message_id") or "").strip()
                    absorbed_ambient_mids.append(rmid or "unknown")
                else:
                    kept.append(rem_it)
            q.clear()
            q.extend(kept)

        if not q:
            self._queues.pop(chat_key, None)

        ev_out, meta_out = coalesce_pending_events(
            batch,
            bot_qq_id=bot_qq_id,
            preserve_batch_items=use_role_partition,
        )
        if absorbed_ambient_mids:
            meta_out["absorbed_ambient_mids"] = absorbed_ambient_mids
        return ev_out, meta_out

    def check_repeat_chain(
        self,
        group_id: str,
        user_id: str,
        message: Any,
        *,
        bot_qq_id: str = "",
        enabled: bool = True,
        min_count: int = 2,
        window_secs: float = 60.0,
        cooldown_secs: float = 120.0,
    ) -> Optional[Any]:
        """Track group message streaks and return the repeatable segment payload when triggered."""
        if not enabled or not group_id or not user_id or user_id == bot_qq_id:
            return None
        sig = _rc.signature(message)
        if sig is None:
            self._repeat_windows.pop(group_id, None)
            return None
        sig_key, seg_payload = sig
        now = time.time()
        win = self._repeat_windows.setdefault(group_id, collections.deque(maxlen=20))
        while win and (now - win[0][0]) > max(5.0, float(window_secs)):
            win.popleft()
        win.append((now, str(user_id), sig_key))

        users_seen = set()
        for _ts, uid, sk in reversed(win):
            if sk != sig_key:
                break
            users_seen.add(uid)
        if len(users_seen) < max(2, int(min_count)):
            return None

        cd_key = (group_id, sig_key)
        last_sent = self._repeat_last_sent.get(cd_key, 0.0)
        if (now - last_sent) < max(10.0, float(cooldown_secs)):
            return None
        self._repeat_last_sent[cd_key] = now
        if len(self._repeat_last_sent) > 256:
            cutoff = now - max(60.0, float(cooldown_secs))
            self._repeat_last_sent = {k: v for k, v in self._repeat_last_sent.items() if v >= cutoff}
        return seg_payload

    def has_active_conv(
        self,
        group_id: str,
        user_id: str,
        *,
        window_secs: float = 60.0,
        now: Optional[float] = None,
    ) -> bool:
        """Return True if ``user_id`` was replied to by the bot in ``group_id`` within ``window_secs``."""
        gid = str(group_id or "").strip()
        uid = str(user_id or "").strip()
        if not gid or not uid or float(window_secs) <= 0.0:
            return False
        last_ts = (self._active_conv_state.get(gid) or {}).get(uid)
        if last_ts is None:
            return False
        now_f = float(time.time() if now is None else now)
        return (now_f - last_ts) <= float(window_secs)

    def is_non_at_daily_limit_reached(
        self,
        group_id: str,
        *,
        daily_limit: int = 300,
        day_key: Optional[str] = None,
    ) -> bool:
        lim = max(0, int(daily_limit))
        if lim <= 0:
            return False
        dk = str(day_key or "").strip() or _today_cn()
        return self._ambient_daily.get((str(group_id or "").strip(), dk), 0) >= lim

    def consume_non_at_quota(
        self,
        group_id: str,
        *,
        daily_limit: int = 300,
        now: Optional[float] = None,
        day_key: Optional[str] = None,
    ) -> bool:
        """Consume 1 unit of the shared daily non-@ quota (followup + ambient) and stamp check timestamp."""
        gid = str(group_id or "").strip()
        if not gid:
            return False
        dk = str(day_key or "").strip() or _today_cn()
        if self.is_non_at_daily_limit_reached(gid, daily_limit=daily_limit, day_key=dk):
            return False
        now_f = float(time.time() if now is None else now)
        self._ambient_daily[(gid, dk)] = self._ambient_daily.get((gid, dk), 0) + 1
        if len(self._ambient_daily) > 128:
            self._ambient_daily = {k: v for k, v in self._ambient_daily.items() if k[1] == dk}
        self._ambient_last_ts[gid] = now_f
        return True

    def mark_group_viewed(self, group_id: str, *, now: Optional[float] = None) -> None:
        """Record that a direct/@ turn just observed ``group_id``'s unread window."""
        gid = str(group_id or "").strip()
        if gid:
            self._ambient_last_ts[gid] = float(time.time() if now is None else now)

    def compute_non_at_delay(
        self,
        group_id: str,
        *,
        mode: str,
        listening_cfg: Optional[Mapping[str, Any]] = None,
        now: Optional[float] = None,
    ) -> float:
        """Return seconds to wait before firing the timed non-@ batch for ``group_id``."""
        gid = str(group_id or "").strip()
        cfg = listening_cfg or {}
        now_f = float(time.time() if now is None else now)
        if mode == "followup":
            raw_gap = cfg.get("active_conv_min_gap_secs")
            return max(0.0, float(10.0 if raw_gap is None else raw_gap))
        # Ambient fixed interval (no silent backoff doubling!)
        raw_amb = cfg.get("ambient_min_gap_secs")
        gap = max(1.0, float(120.0 if raw_amb is None else raw_amb))
        last_ts = self._ambient_last_ts.get(gid, 0.0)
        if last_ts <= 0.0:
            self._ambient_last_ts[gid] = now_f
            return gap
        rem = (last_ts + gap) - now_f
        return max(0.0, rem)

    def decide_group_dispatch(
        self,
        *,
        group_id: str,
        user_id: str,
        texts: Dict[str, Any],
        bot_names: Tuple[str, ...] = ("哈基米", "hajimi"),
        soft_call_cues: Tuple[str, ...] = (),
        listening_cfg: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
        peer_bot_ids: Iterable[str] = (),
        peer_bot_names: Tuple[str, ...] = (),
        position_only: bool = True,
    ) -> Tuple[str, str]:
        """Decide how a group message should be handled:
        - ``("direct", reason)``: immediate mention / reply / name_wakeup / soft_call_wakeup
        - ``("defer_followup", "active_conv_defer")``: batch for ``ACTIVE_CONV_MIN_GAP_SECS`` (default 10s)
        - ``("defer_ambient", "ambient_defer")``: batch until ``AMBIENT_MIN_GAP_SECS`` (default 120s)
        - ``("drop", reason)``: not meaningful, disabled, mentioned other, or daily limit reached
        """
        cfg = listening_cfg or {}
        plain = str(texts.get("plain_text") or "").strip()
        mentioned_bot = bool(texts.get("mentioned_bot"))
        replied_to_bot = bool(texts.get("replied_to_bot"))
        mentioned_other = bool(texts.get("mentioned_other"))
        is_meaningful = bool(texts.get("is_meaningful"))

        if not is_meaningful:
            return "drop", "not_meaningful"

        uid = str(user_id or "").strip()
        gid = str(group_id or "").strip()
        if uid in {str(x).strip() for x in peer_bot_ids if str(x or "").strip()}:
            return self._decide_peer_bot(
                gid, uid, addressed=(mentioned_bot or replied_to_bot), cfg=cfg,
                now=float(time.time() if now is None else now),
            )
        self._last_human_ts[gid] = float(time.time() if now is None else now)

        if mentioned_bot:
            return "direct", "mention"
        if replied_to_bot:
            return "direct", "reply_to_bot"

        name_wake = bool(cfg.get("name_wakeup", True))
        soft_wake = bool(cfg.get("soft_call_wakeup", True))
        low = plain.lower()
        if position_only:
            # A name counts only in calling position; other bots' names are masked first.
            if plain and not mentioned_other and (name_wake or soft_wake):
                level, _why = _call.name_call_level(
                    plain,
                    aliases=bot_names if name_wake else (),
                    cues=soft_call_cues if soft_wake else (),
                    mask_names=peer_bot_names,
                )
                if level == "call":
                    return "direct", "name_wakeup"
                if level == "soft":
                    return "direct", "soft_call_wakeup"
        else:
            if name_wake and plain and not mentioned_other:
                for nm in bot_names:
                    n_clean = str(nm or "").strip().lower()
                    if n_clean and n_clean in low:
                        return "direct", "name_wakeup"
            if soft_wake and soft_call_cues and plain and not mentioned_other:
                for cue in soft_call_cues:
                    c_clean = str(cue or "").strip().lower()
                    if c_clean and c_clean in low:
                        return "direct", "soft_call_wakeup"

        # Non-@ message: check shared daily limit first
        _raw_daily = cfg.get("ambient_daily_limit")
        daily_limit = max(0, int(_raw_daily)) if _raw_daily is not None else 300
        if self.is_non_at_daily_limit_reached(group_id, daily_limit=daily_limit):
            return "drop", "ambient_daily_limit"

        if mentioned_other:
            return "drop", "mentioned_other"

        # 1) Active follow-up window (续聊): speaker was just replied to by bot within ACTIVE_CONV_WINDOW_SECS
        now_f = float(time.time() if now is None else now)
        _raw_ac_win = cfg.get("active_conv_window_secs")
        ac_win = max(0.0, float(_raw_ac_win)) if _raw_ac_win is not None else 60.0
        ac_enabled = bool(cfg.get("active_conv_followup", True)) and ac_win > 0.0
        if ac_enabled and self.has_active_conv(group_id, user_id, window_secs=ac_win, now=now_f):
            return "defer_followup", "active_conv_defer"

        # 2) Ambient fixed-interval batching (潜水)
        ambient_on = bool(cfg.get("ambient_listen", True))
        if not ambient_on:
            return "drop", "ambient_disabled"

        return "defer_ambient", "ambient_defer"

    def _decide_peer_bot(
        self, gid: str, uid: str, *, addressed: bool, cfg: Dict[str, Any], now: float,
    ) -> Tuple[str, str]:
        """Another bot wakes us only by @ / reply, within a budget, and never twice without a person between.

        - ``peer_bot_wake_per_hour`` (0 = never, the old rule): group-wide cap on bot-woken turns.
        - ``peer_bot_wake_cooldown_secs``: the same bot at most once per window.
        - a person must have spoken in the group since our last bot-woken turn, so two bots can
          trade at most one round each per human message.
        """
        if not addressed:
            return "drop", "peer_bot"
        per_hour = int(cfg.get("peer_bot_wake_per_hour", 2) or 0)
        if per_hour <= 0:
            return "drop", "peer_bot"
        cooldown = float(cfg.get("peer_bot_wake_cooldown_secs", 900.0) or 0.0)
        log = [x for x in self._peer_wake_log.get(gid, []) if now - x[0] < 3600.0]
        self._peer_wake_log[gid] = log
        if len(log) >= per_hour:
            return "drop", "peer_bot_hourly_cap"
        if cooldown > 0 and any(p == uid and now - ts < cooldown for ts, p in log):
            return "drop", "peer_bot_cooldown"
        if log and self._last_human_ts.get(gid, 0.0) <= log[-1][0]:
            return "drop", "peer_bot_no_human_since"
        log.append((now, uid))
        return "direct", "peer_bot_addressed"

    def record_turn_outcome(
        self,
        group_id: str,
        *,
        is_ambient: bool = False,
        is_followup: bool = False,
        is_silent: bool = False,
        replied_user_ids: Optional[Iterable[str]] = None,
        now: Optional[float] = None,
    ) -> None:
        """Update per-group follow-up window state after a turn completes (no silent backoff doubling)."""
        gid = str(group_id or "").strip()
        if not gid:
            return
        now_f = float(time.time() if now is None else now)
        speakers = {str(u).strip() for u in (replied_user_ids or ()) if str(u or "").strip()}
        if is_silent:
            # Model chose <silent/> on a follow-up turn -> immediately close the window of the people in it
            # (everyone's when the caller does not say who). Unrelated ambient <silent/> on a bystander's
            # message must not clear an active follow-up.
            if is_followup:
                windows = self._active_conv_state.get(gid) or {}
                for uid in speakers or set(windows):
                    windows.pop(uid, None)
                if not windows:
                    self._active_conv_state.pop(gid, None)
            return
        # Bot spoke! Open/extend the rolling follow-up window for everyone in the replied batch. Each person
        # has their own clock: answering B must not end the window A still has.
        if speakers:
            windows = {u: t for u, t in (self._active_conv_state.get(gid) or {}).items() if now_f - t < 3600.0}
            windows.update({u: now_f for u in speakers})
            self._active_conv_state[gid] = windows
        self._ambient_last_ts[gid] = now_f

    def can_accept_poke(self, chat_key: str, user_id: str, *, cooldown_secs: float = 15.0) -> bool:
        """Read-only cooldown check before accepting (claiming/enqueueing) a poke event."""
        now = time.time()
        key = (chat_key, str(user_id))
        last_ts, _cnt = self._poke_counts.get(key, (0.0, 0))
        return (now - last_ts) >= max(3.0, float(cooldown_secs))

    def record_poke(self, chat_key: str, user_id: str, *, cooldown_secs: float = 15.0) -> Tuple[bool, int]:
        """Throttle repeated pokes; returns ``(should_respond, burst_count)``."""
        now = time.time()
        key = (chat_key, str(user_id))
        last_ts, cnt = self._poke_counts.get(key, (0.0, 0))
        if (now - last_ts) < max(3.0, float(cooldown_secs)):
            self._poke_counts[key] = (last_ts, cnt + 1)
            return False, cnt + 1
        self._poke_counts[key] = (now, 1)
        if len(self._poke_counts) > 256:
            self._poke_counts = {k: v for k, v in self._poke_counts.items() if (now - v[0]) < 300.0}
        return True, 1

    def can_accept_join(self, group_id: str, *, cooldown_secs: float = 60.0) -> bool:
        """Read-only cooldown check before waking LLM for a group join welcome."""
        gid = str(group_id or "").strip()
        if not gid:
            return False
        cd = max(0.0, float(cooldown_secs))
        if cd <= 0.0:
            return True
        now = time.time()
        last_ts = self._join_last_ts.get(gid, 0.0)
        return (now - last_ts) >= cd

    def record_join(self, group_id: str) -> None:
        """Stamp last group-join welcome dispatch timestamp for ``group_id``."""
        gid = str(group_id or "").strip()
        if not gid:
            return
        now = time.time()
        self._join_last_ts[gid] = now
        if len(self._join_last_ts) > 256:
            cutoff = now - 3600.0
            self._join_last_ts = {k: v for k, v in self._join_last_ts.items() if v >= cutoff}

    def stats(self) -> Dict[str, Any]:
        for _ in range(3):
            try:
                locks_snap = list(self._locks.items())
                loops_snap = list(self._active_loops)
                queues_snap = list(self._queues.items())
                tasks_snap = list(self._active_tasks.values())
                busy = sorted({k for k, lk in locks_snap if lk.locked()} | set(loops_snap))
                queued = {k: len(q) for k, q in queues_snap if q}
                active = sum(1 for t in tasks_snap if not t.done())
                return {
                    "busy_chats": busy,
                    "queued_counts": queued,
                    "active_tasks": active,
                }
            except RuntimeError:
                continue
        return {"busy_chats": [], "queued_counts": {}, "active_tasks": 0}

    get_status = stats


def _unfreeze_mapping(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        return {k: _unfreeze_mapping(v) for k, v in obj.items()}
    if isinstance(obj, tuple):
        return [_unfreeze_mapping(v) for v in obj]
    return obj


def resolve_group_listening_config(
    group_id: str,
    *,
    env: Optional[Mapping[str, Any]] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolve effective listening settings for ``group_id`` using ONLY the 5 active non-@ knobs + per-group flags."""
    e = dict(env) if isinstance(env, Mapping) else dict(_env.snapshot_env())
    defaults: Dict[str, Any] = {
        # The 5 non-@ config keys (Section 7.7 & Section 8)
        "ambient_listen": _env.coerce_bool(e.get("GUARD_AMBIENT_LISTEN", "1"), True),
        "ambient_min_gap_secs": _env.safe_float(e.get("AMBIENT_MIN_GAP_SECS"), 120.0, min_val=1.0),
        "active_conv_window_secs": _env.safe_float(e.get("ACTIVE_CONV_WINDOW_SECS"), 60.0, min_val=0.0),
        "active_conv_min_gap_secs": _env.safe_float(e.get("ACTIVE_CONV_MIN_GAP_SECS"), 10.0, min_val=0.0),
        "ambient_daily_limit": _env.safe_int(e.get("GUARD_AMBIENT_DAILY_LIMIT"), 300, min_val=0),
        "peer_bot_wake_per_hour": _env.safe_int(e.get("PEER_BOT_WAKE_PER_HOUR"), 2, min_val=0),
        "peer_bot_wake_cooldown_secs": _env.safe_float(e.get("PEER_BOT_WAKE_COOLDOWN_SECS"), 900.0, min_val=0.0),
        "active_conv_followup": True,
        # Wakeup / poke / join / repeat
        "name_wakeup": True,
        "soft_call_wakeup": _env.coerce_bool(e.get("GUARD_SOFT_CALL_WAKEUP", "1"), True),
        "poke_listen": _env.coerce_bool(e.get("GUARD_POKE_LISTEN", "1"), True),
        "poke_cooldown_secs": _env.safe_float(e.get("GUARD_POKE_COOLDOWN_SECS"), 15.0, min_val=3.0),
        "join_listen": _env.coerce_bool(e.get("GUARD_JOIN_LISTEN", "1"), True),
        "join_batch_secs": _env.safe_float(e.get("GUARD_JOIN_BATCH_SECS"), 6.0, min_val=0.0, max_val=60.0),
        "join_cooldown_secs": _env.safe_float(e.get("GUARD_JOIN_COOLDOWN_SECS"), 60.0, min_val=0.0, max_val=600.0),
        "repeat_enabled": _env.coerce_bool(e.get("REPEAT_ENABLED", "1"), True),
        "repeat_min_count": _env.safe_int(e.get("REPEAT_MIN_COUNT"), 2, min_val=2),
        "repeat_window_secs": _env.safe_float(e.get("REPEAT_WINDOW_SECS"), 180.0, min_val=5.0),
        "repeat_cooldown_secs": _env.safe_float(e.get("REPEAT_COOLDOWN_SECS"), 60.0, min_val=10.0),
    }
    try:
        eff_pol_arg = _unfreeze_mapping(policy) if (policy is not None and not isinstance(policy, dict)) else policy
        res = _perm.resolve_group_listening(group_id, policy=eff_pol_arg, env_overrides=e)
        vals = res.get("effective_values") or res.get("values") if isinstance(res, Mapping) else None
        if isinstance(vals, Mapping):
            for k in (
                "ambient_listen",
                "ambient_min_gap_secs",
                "active_conv_window_secs",
                "active_conv_min_gap_secs",
                "ambient_daily_limit",
                "active_conv_followup",
                "soft_call_wakeup",
                "poke_listen",
                "join_cooldown_secs",
            ):
                if vals.get(k) is not None:
                    defaults[k] = vals[k]
            if vals.get("poke_wakeup_cooldown_secs") is not None:
                defaults["poke_cooldown_secs"] = float(vals["poke_wakeup_cooldown_secs"])
            if vals.get("join_welcome") is not None:
                defaults["join_listen"] = bool(vals["join_welcome"])
    except Exception:
        pass
    return defaults

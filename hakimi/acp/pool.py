"""Layer 2 ACP session pools: multi-session chat pool, isolated admin DM pool & warm worker pool.

Locked by empirical antigravity-1.5.14 P1-P9 probes:
- ``ACPSessionPool``:
  - ``chat_pool``: shares up to ``K=5`` group sessions per ``hajimi-chat`` process (~75% RAM savings)
  - ``admin_dm_pool``: physically separate ``agy acp`` process (``cwd=workspace``, ``privileged=True``)
- ``WarmWorkerACPPool``:
  - 1-2 warm ``hajimi-worker-notools`` processes eliminating 219MB cold-start tax
  - Exposes ``run_oneshot_sync`` compatible with ``consolidate.set_acp_oneshot_runner()``
  - Waits for ``session/close`` OK -> cleans 4 disk artifacts -> rotates every 50 jobs or RSS > 450MB
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import os
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from hakimi.infra import env as _env
from hakimi.infra import proc as _proc
from hakimi.infra import sanitize as _san
from hakimi.store import sessions as _sessions
from . import client as _client
from . import sandbox as _sandbox


def _ensure_gemini_dir(gdir: str, *, scrub_mcp: bool = False) -> None:
    """Best-effort initialization of an isolated ``--gemini-dir`` via ``agy_home.ensure_home``."""
    clean = str(gdir or "").strip()
    if not clean:
        return
    try:
        import agy_home as _agy_home  # type: ignore[import-not-found]
        _agy_home.ensure_home(clean)
        if scrub_mcp and hasattr(_agy_home, "scrub_global_mcp_configs"):
            _agy_home.scrub_global_mcp_configs(clean)
    except Exception:
        try:
            os.makedirs(clean, mode=0o700, exist_ok=True)
        except OSError:
            pass


class _PooledSlot:
    def __init__(self, cli: _client.ACPClient, *, privileged: bool, slot_id: str = "") -> None:
        self.cli = cli
        self.privileged = privileged
        self.slot_id = str(slot_id or getattr(cli, "slot_id", "") or "").strip()
        self.chat_sids: Dict[str, str] = {}  # chat_key -> agy_sid
        self.reserved_chats: Set[str] = set()  # in-flight acquisitions guarded from eviction
        self.chat_last_used: Dict[str, float] = {}
        self.chat_configured: Dict[str, Tuple[str, str]] = {}  # chat_key -> (model, thought_level)
        self.tainted: bool = False
        self.draining: bool = False


def _is_sid_busy(cli: Any, sid: str) -> bool:
    if not sid:
        return False
    active = getattr(cli, "_active_turn_sids", None)
    if isinstance(active, set) and sid in active:
        return True
    tbufs = getattr(cli, "_turn_buffers", None)
    if isinstance(tbufs, dict) and sid in tbufs:
        return True
    loading = getattr(cli, "_loading_sids", None)
    if isinstance(loading, set) and sid in loading:
        return True
    return False


def _is_slot_busy(slot: _PooledSlot) -> bool:
    if slot.reserved_chats:
        return True
    active = getattr(slot.cli, "_active_turn_sids", None)
    if isinstance(active, set) and bool(active):
        return True
    tbufs = getattr(slot.cli, "_turn_buffers", None)
    if isinstance(tbufs, dict) and bool(tbufs):
        return True
    loading = getattr(slot.cli, "_loading_sids", None)
    if isinstance(loading, set) and bool(loading):
        return True
    return False


def _has_other_active_turns(
    slot: _PooledSlot,
    *,
    exclude: str = "",
    exclude_sid: str = "",
) -> bool:
    if any(ck != exclude for ck in slot.reserved_chats):
        return True
    ex_sid = exclude_sid or (slot.chat_sids.get(exclude, "") if exclude else "")
    has_other_fn = getattr(slot.cli, "has_other_active_turns", None)
    if callable(has_other_fn):
        if has_other_fn(exclude_sid=ex_sid):
            return True
    else:
        active = getattr(slot.cli, "_active_turn_sids", None)
        if isinstance(active, set) and any(s != ex_sid for s in active):
            return True
        tbufs = getattr(slot.cli, "_turn_buffers", None)
        if isinstance(tbufs, dict) and any(s != ex_sid for s in tbufs):
            return True
        loading = getattr(slot.cli, "_loading_sids", None)
        if isinstance(loading, set) and any(s != ex_sid for s in loading):
            return True
    return False


class ACPSessionPool:
    """Manages group chat multi-session processes and isolated privileged admin DM process."""

    def __init__(
        self,
        *,
        chat_cwd: str,
        admin_cwd: str,
        agy_bin: str = "",
        chat_agent: str = "hajimi-chat",
        gemini_dir: str = "",
        chat_gemini_dir: str = "",
        admin_gemini_dir: str = "",
        max_sessions_per_proc: int = 5,
        idle_evict_secs: float = 1800.0,
        runtime_db_path: Optional[str] = None,
        on_admin_permission: Optional[_client.PermissionCallback] = None,
        on_privileged_taint: Optional[Any] = None,
        slot_mcp_factory: Optional[Any] = None,
        on_slot_stopped: Optional[Any] = None,
    ) -> None:
        self.chat_cwd = os.path.abspath(os.path.expanduser(chat_cwd))
        self.admin_cwd = os.path.abspath(os.path.expanduser(admin_cwd))
        self.agy_bin = str(agy_bin or "").strip() or _env.resolve_agy_bin()
        self.backend = _env.resolve_backend(bin_path=self.agy_bin)
        self.chat_agent = str(chat_agent or "").strip()

        explicit_gdir = str(gemini_dir or "").strip()
        explicit_chat = str(chat_gemini_dir or "").strip()
        explicit_admin = str(admin_gemini_dir or "").strip()
        if explicit_gdir:
            base_gdir = _env.sanitize_chat_gemini_dir(explicit_gdir)
            self.chat_gemini_dir = (
                _env.sanitize_chat_gemini_dir(explicit_chat) if explicit_chat else base_gdir
            )
            admin_cand = (
                explicit_admin
                if explicit_admin
                else f"{self.chat_gemini_dir}-admin"
            )
            self.admin_gemini_dir = _env.ensure_distinct_admin_gemini_dir(admin_cand, self.chat_gemini_dir)
            self.gemini_dir = self.chat_gemini_dir
        else:
            self.chat_gemini_dir = (
                _env.sanitize_chat_gemini_dir(explicit_chat)
                if explicit_chat
                else _env.resolve_chat_gemini_dir()
            )
            admin_cand = (
                explicit_admin
                if explicit_admin
                else _env.resolve_admin_gemini_dir()
            )
            self.admin_gemini_dir = _env.ensure_distinct_admin_gemini_dir(admin_cand, self.chat_gemini_dir)
            self.gemini_dir = self.chat_gemini_dir

        eff_max = max(1, int(max_sessions_per_proc))
        if self.backend == "codebuddy":
            # Empirically verified: CodeBuddy ACP binds one active session per stdio process.
            eff_max = 1
        self.max_sessions_per_proc = eff_max
        self.idle_evict_secs = max(60.0, float(idle_evict_secs))
        self.runtime_db_path = runtime_db_path
        self.on_admin_permission = on_admin_permission
        self.on_privileged_taint = on_privileged_taint
        self.slot_mcp_factory = slot_mcp_factory
        self.on_slot_stopped = on_slot_stopped

        self._lock: Optional[asyncio.Lock] = None
        self._admin_spawn_lock: Optional[asyncio.Lock] = None
        self._chat_spawn_lock: Optional[asyncio.Lock] = None
        self._chat_locks: Dict[str, asyncio.Lock] = {}
        self._chat_slots: List[_PooledSlot] = []
        self._draining_slots: Set[_PooledSlot] = set()
        self._drain_tasks: Set[asyncio.Task] = set()
        self._admin_slot: Optional[_PooledSlot] = None
        self._chat_to_slot: Dict[str, _PooledSlot] = {}

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _get_admin_spawn_lock(self) -> asyncio.Lock:
        if self._admin_spawn_lock is None:
            self._admin_spawn_lock = asyncio.Lock()
        return self._admin_spawn_lock

    def _get_chat_spawn_lock(self) -> asyncio.Lock:
        if self._chat_spawn_lock is None:
            self._chat_spawn_lock = asyncio.Lock()
        return self._chat_spawn_lock

    def _get_chat_lock(self, chat_key: str) -> asyncio.Lock:
        lk = self._chat_locks.get(chat_key)
        if lk is None:
            lk = asyncio.Lock()
            self._chat_locks[chat_key] = lk
        return lk

    def _notify_slot_stopped(self, slot: Optional[_PooledSlot]) -> None:
        if slot is None or not slot.slot_id or not callable(self.on_slot_stopped):
            return
        try:
            self.on_slot_stopped(slot.slot_id)
        except Exception:
            pass

    def slot_owns_sid(self, slot_id: str, sid: str) -> bool:
        """Thread-safe verification that ``slot_id`` is alive and currently owns ``sid``."""
        clean_slot = str(slot_id or "").strip()
        clean_sid = str(sid or "").strip()
        if not clean_slot or not clean_sid:
            return False
        cands: List[_PooledSlot] = []
        for _ in range(3):
            try:
                cands = list(self._chat_slots) + list(self._draining_slots)
                adm = self._admin_slot
                if adm is not None:
                    cands.append(adm)
                break
            except RuntimeError:
                continue
        for s in cands:
            if s.slot_id == clean_slot and s.cli.is_alive:
                try:
                    if clean_sid in s.cli.owned_sids:
                        return True
                except RuntimeError:
                    continue
        return False

    async def _spawn_slot(self, *, privileged: bool, allow_local_tools: Optional[bool] = None) -> _PooledSlot:
        eff_local_caps = bool(allow_local_tools) if (privileged and allow_local_tools is not None) else privileged
        gdir = self.admin_gemini_dir if privileged else self.chat_gemini_dir
        if self.backend != "codebuddy":
            await asyncio.to_thread(_ensure_gemini_dir, gdir, scrub_mcp=(not privileged))
        slot_id = ""
        mcp_servers: List[Dict[str, Any]] = []
        if callable(self.slot_mcp_factory):
            res = self.slot_mcp_factory(privileged)
            if isinstance(res, tuple) and len(res) == 2:
                slot_id = str(res[0] or "").strip()
                mcp_servers = list(res[1] or [])
        cli = _client.ACPClient(
            cwd=self.admin_cwd if privileged else self.chat_cwd,
            agy_bin=self.agy_bin,
            agent="" if privileged else self.chat_agent,
            gemini_dir="" if self.backend == "codebuddy" else gdir,
            admin_gemini_dir="" if self.backend == "codebuddy" else self.admin_gemini_dir,
            privileged=privileged,
            allow_local_tools_caps=eff_local_caps,
            on_permission=self.on_admin_permission if privileged else None,
            on_privileged_taint=self.on_privileged_taint,
            slot_id=slot_id,
            default_mcp_servers=mcp_servers,
            backend=self.backend,
        )
        try:
            await cli.start()
        except BaseException:
            if slot_id and callable(self.on_slot_stopped):
                try:
                    self.on_slot_stopped(slot_id)
                except Exception:
                    pass
            raise
        return _PooledSlot(cli, privileged=privileged, slot_id=slot_id)

    async def acquire_session(
        self,
        chat_key: str,
        *,
        privileged: bool = False,
        allow_local_tools: Optional[bool] = None,
        model: str = "",
        thought_level: str = "",
        force_new: bool = False,
    ) -> Tuple[_client.ACPClient, str, bool]:
        """Acquire or create/resume the ACP session for ``chat_key``.

        Returns ``(acp_client, agy_sid, is_new_session)``.
        Global ``self._lock`` ONLY guards fast (<1ms) dict lookups/mutations; slow
        subprocess spawn, ``initialize()``, ``load_session()``, ``new_session()``,
        and ``configure_session()`` execute outside ``self._lock`` under per-chat lock.
        """
        async with self._get_chat_lock(chat_key):
            want_local_caps = bool(allow_local_tools) if (privileged and allow_local_tools is not None) else privileged
            for _attempt in range(2):
                slot: Optional[_PooledSlot] = None

                async with self._get_lock():
                    cand_existing = self._chat_to_slot.get(chat_key)
                    if cand_existing is not None and (
                        not cand_existing.cli.is_alive
                        or cand_existing.tainted
                        or cand_existing.draining
                        or cand_existing.privileged != privileged
                        or (privileged and cand_existing.cli.allow_local_tools_caps != want_local_caps)
                    ):
                        self._chat_to_slot.pop(chat_key, None)
                        cand_existing.chat_sids.pop(chat_key, None)
                        cand_existing.reserved_chats.discard(chat_key)
                        cand_existing.chat_last_used.pop(chat_key, None)
                        cand_existing.chat_configured.pop(chat_key, None)
                        cand_existing = None
                    if cand_existing is not None:
                        cand_existing.reserved_chats.add(chat_key)
                        slot = cand_existing

                if slot is None:
                    if privileged:
                        async with self._get_admin_spawn_lock():
                            old_admin: Optional[_PooledSlot] = None
                            async with self._get_lock():
                                if (
                                    self._admin_slot is not None
                                    and self._admin_slot.cli.is_alive
                                    and not self._admin_slot.tainted
                                    and not self._admin_slot.draining
                                    and self._admin_slot.cli.allow_local_tools_caps == want_local_caps
                                ):
                                    slot = self._admin_slot
                                    slot.reserved_chats.add(chat_key)
                                    self._chat_to_slot[chat_key] = slot
                                else:
                                    old_admin = self._admin_slot
                                    self._admin_slot = None
                                    if old_admin is not None:
                                        for ck in list(old_admin.chat_sids.keys()) + list(old_admin.reserved_chats):
                                            if self._chat_to_slot.get(ck) is old_admin:
                                                self._chat_to_slot.pop(ck, None)
                                        old_admin.chat_sids.clear()
                                        old_admin.reserved_chats.clear()
                            if old_admin is not None:
                                try:
                                    await old_admin.cli.stop()
                                finally:
                                    self._notify_slot_stopped(old_admin)
                            if slot is None:
                                new_admin = await self._spawn_slot(
                                    privileged=True, allow_local_tools=want_local_caps
                                )
                                async with self._get_lock():
                                    self._admin_slot = new_admin
                                    new_admin.reserved_chats.add(chat_key)
                                    self._chat_to_slot[chat_key] = new_admin
                                    slot = new_admin
                    else:
                        evicted_slots: List[_PooledSlot] = []
                        drain_to_spawn: List[_PooledSlot] = []
                        try:
                            async with self._get_chat_spawn_lock():
                                async with self._get_lock():
                                    alive_slots: List[_PooledSlot] = []
                                    for s in self._chat_slots:
                                        if s.cli.is_alive and not s.tainted and not s.draining:
                                            alive_slots.append(s)
                                        elif s.draining:
                                            # Already owned by a background drain task
                                            continue
                                        elif s.cli.is_alive and _is_slot_busy(s):
                                            # Tainted while sibling turns are still in flight -> drain gracefully
                                            s.draining = True
                                            for ck in list(s.chat_sids.keys()) + list(s.reserved_chats):
                                                if self._chat_to_slot.get(ck) is s:
                                                    self._chat_to_slot.pop(ck, None)
                                            if s not in self._draining_slots:
                                                self._draining_slots.add(s)
                                                drain_to_spawn.append(s)
                                        else:
                                            evicted_slots.append(s)
                                            for ck in list(s.chat_sids.keys()) + list(s.reserved_chats):
                                                if self._chat_to_slot.get(ck) is s:
                                                    self._chat_to_slot.pop(ck, None)
                                            s.chat_sids.clear()
                                            s.reserved_chats.clear()
                                    self._chat_slots = alive_slots
                                    for cand in alive_slots:
                                        if cand.draining or cand.tainted or not cand.cli.is_alive:
                                            continue
                                        if len(set(cand.chat_sids.keys()) | cand.reserved_chats) < self.max_sessions_per_proc:
                                            slot = cand
                                            slot.reserved_chats.add(chat_key)
                                            self._chat_to_slot[chat_key] = slot
                                            break
                                if slot is None:
                                    new_slot = await self._spawn_slot(privileged=False)
                                    async with self._get_lock():
                                        new_slot.reserved_chats.add(chat_key)
                                        self._chat_slots.append(new_slot)
                                        self._chat_to_slot[chat_key] = new_slot
                                        slot = new_slot
                        finally:
                            for ds in drain_to_spawn:
                                self._spawn_drain_task(ds, grace_timeout=30.0)
                            for bad_slot in evicted_slots:
                                try:
                                    await bad_slot.cli.stop()
                                except Exception:
                                    pass
                                finally:
                                    self._notify_slot_stopped(bad_slot)

                assert slot is not None
                try:
                    is_new = False
                    old_sid = ""
                    timeout_tainted = False
                    async with self._get_lock():
                        cur_sid = slot.chat_sids.get(chat_key, "")
                        timeout_tainted = bool(cur_sid and cur_sid in slot.cli._tainted_timeout_sids)
                        if force_new or timeout_tainted:
                            old_sid = slot.chat_sids.pop(chat_key, "")
                            slot.chat_configured.pop(chat_key, None)
                            sid = ""
                        else:
                            sid = cur_sid

                    if old_sid:
                        closed_ok = await slot.cli.close_session(old_sid)
                        if closed_ok and slot.cli.gemini_dir and old_sid in slot.cli.owned_sids:
                            slot.cli.owned_sids.discard(old_sid)
                            await asyncio.to_thread(
                                _sandbox.cleanup_session_artifacts,
                                slot.cli.gemini_dir,
                                old_sid,
                                {old_sid},
                            )

                    if not sid:
                        # Try resuming persisted active_agy_sid from runtime.db:sessions
                        persisted = await asyncio.to_thread(
                            _sessions.get_session, chat_key, db_path=self.runtime_db_path
                        )
                        prev_sid = str((persisted or {}).get("active_agy_sid") or "").strip()
                        prev_tainted = bool((persisted or {}).get("untrusted_taint"))
                        if not force_new and not timeout_tainted:
                            if prev_sid and await slot.cli.load_session(prev_sid):
                                sid = prev_sid
                        if not sid:
                            if prev_sid and prev_sid != old_sid and slot.cli.gemini_dir:
                                await asyncio.to_thread(
                                    _sandbox.cleanup_session_artifacts,
                                    slot.cli.gemini_dir,
                                    prev_sid,
                                    None,
                                )
                            sid = await slot.cli.new_session()
                            is_new = True
                        async with self._get_lock():
                            if self._chat_to_slot.get(chat_key) is slot and not slot.draining and not slot.tainted:
                                slot.chat_sids[chat_key] = sid
                                slot.chat_configured.pop(chat_key, None)
                        carry_priv_taint = bool(force_new and privileged and prev_tainted)
                        # Never clear pending_summary before prompt() succeeds (caller clears on success)
                        await asyncio.to_thread(
                            _sessions.upsert_session,
                            chat_key,
                            active_agy_sid=sid,
                            agent_name="default" if privileged else (self.chat_agent or "default"),
                            model=model or None,
                            thought_level=thought_level or None,
                            bump_generation=force_new,
                            clear_pending_summary=False,
                            clear_taint=bool(force_new and not carry_priv_taint),
                            turns_since_rollover=0 if force_new else None,
                            rollover_due=False if force_new else None,
                            db_path=self.runtime_db_path,
                        )
                        if carry_priv_taint:
                            await asyncio.to_thread(
                                _sessions.set_untrusted_taint,
                                chat_key,
                                ["prior_window_taint"],
                                db_path=self.runtime_db_path,
                            )
                            if callable(self.on_privileged_taint):
                                try:
                                    self.on_privileged_taint(sid, "prior_window_taint")
                                except Exception:
                                    pass

                    desired_cfg = (str(model or "").strip(), str(thought_level or "").strip())
                    need_cfg = False
                    if desired_cfg[0] or desired_cfg[1]:
                        async with self._get_lock():
                            need_cfg = slot.chat_configured.get(chat_key) != desired_cfg
                    if need_cfg:
                        await slot.cli.configure_session(
                            sid, model=desired_cfg[0], thought_level=desired_cfg[1]
                        )
                        async with self._get_lock():
                            if self._chat_to_slot.get(chat_key) is slot:
                                slot.chat_configured[chat_key] = desired_cfg

                    retry_fresh = False
                    async with self._get_lock():
                        slot.reserved_chats.discard(chat_key)
                        if (slot.draining or slot.tainted or not slot.cli.is_alive) and _attempt == 0:
                            slot.chat_sids.pop(chat_key, None)
                            slot.chat_last_used.pop(chat_key, None)
                            slot.chat_configured.pop(chat_key, None)
                            if self._chat_to_slot.get(chat_key) is slot:
                                self._chat_to_slot.pop(chat_key, None)
                            retry_fresh = True
                        else:
                            slot.chat_last_used[chat_key] = time.monotonic()
                    if retry_fresh:
                        continue
                    return slot.cli, sid, is_new
                except BaseException:
                    async with self._get_lock():
                        slot.reserved_chats.discard(chat_key)
                        if chat_key not in slot.chat_sids and self._chat_to_slot.get(chat_key) is slot:
                            self._chat_to_slot.pop(chat_key, None)
                    raise
            raise RuntimeError("acquire_session_exhausted")

    def _spawn_drain_task(self, slot: _PooledSlot, *, grace_timeout: float = 30.0) -> None:
        task = asyncio.create_task(self._drain_and_stop_slot(slot, grace_timeout=grace_timeout))
        self._drain_tasks.add(task)
        task.add_done_callback(self._drain_tasks.discard)

    async def _drain_and_stop_slot(self, slot: _PooledSlot, *, grace_timeout: float = 30.0) -> None:
        """Wait for all active sibling turns on a draining slot to finish (up to ``grace_timeout``), then stop it."""
        deadline = time.monotonic() + max(0.05, float(grace_timeout))
        try:
            while slot.cli.is_alive:
                async with self._get_lock():
                    busy = _is_slot_busy(slot)
                if not busy:
                    break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                await asyncio.sleep(min(0.05, rem))
        except asyncio.CancelledError:
            pass
        finally:
            async with self._get_lock():
                self._draining_slots.discard(slot)
                if slot in self._chat_slots:
                    self._chat_slots.remove(slot)
                for ck in list(slot.chat_sids.keys()) + list(slot.reserved_chats):
                    if self._chat_to_slot.get(ck) is slot:
                        self._chat_to_slot.pop(ck, None)
                slot.chat_sids.clear()
                slot.reserved_chats.clear()
                slot.chat_last_used.clear()
                slot.chat_configured.clear()
            try:
                await slot.cli.stop()
            except Exception:
                pass
            finally:
                self._notify_slot_stopped(slot)

    async def mark_tainted_and_recycle(
        self,
        chat_key: str,
        *,
        force_kill: bool = False,
        drain_grace_timeout: float = 30.0,
    ) -> None:
        """Detach ``chat_key`` from its slot, clear persisted session, and recycle or gracefully drain the slot.

        - Stops and removes ``slot`` immediately when ``force_kill=True``, ``slot`` is the privileged
          admin slot, ``slot.cli`` is no longer alive, or no other chat on ``slot`` has an active turn.
        - Otherwise (non-privileged shared slot with innocent sibling chats actively in flight), marks
          ``slot.draining = True``, unroutes future turns away from ``slot``, and drains in the background
          before stopping ``slot.cli`` so sibling sessions finish cleanly without ``EOFError``.
        """
        slot: Optional[_PooledSlot] = None
        old_sid = ""
        kill_now = False
        spawn_drain = False
        async with self._get_lock():
            slot = self._chat_to_slot.pop(chat_key, None)
            if slot is not None:
                old_sid = slot.chat_sids.pop(chat_key, "")
                slot.reserved_chats.discard(chat_key)
                slot.chat_last_used.pop(chat_key, None)
                slot.chat_configured.pop(chat_key, None)
                if old_sid:
                    drop_fn = getattr(slot.cli, "drop_session", None)
                    if callable(drop_fn):
                        drop_fn(old_sid)
                is_admin = bool(slot.privileged or (slot is self._admin_slot))
                is_alive = bool(slot.cli.is_alive)
                has_other_active = _has_other_active_turns(slot, exclude=chat_key, exclude_sid=old_sid)
                if force_kill or is_admin or (not is_alive) or (not has_other_active):
                    kill_now = True
                    slot.tainted = True
                    slot.draining = False
                    for ck in list(slot.chat_sids.keys()) + list(slot.reserved_chats):
                        if self._chat_to_slot.get(ck) is slot:
                            self._chat_to_slot.pop(ck, None)
                    slot.chat_sids.clear()
                    slot.reserved_chats.clear()
                    slot.chat_last_used.clear()
                    slot.chat_configured.clear()
                    if slot in self._chat_slots:
                        self._chat_slots.remove(slot)
                    self._draining_slots.discard(slot)
                    if slot is self._admin_slot:
                        self._admin_slot = None
                else:
                    slot.tainted = True
                    slot.draining = True
                    if slot in self._chat_slots:
                        self._chat_slots.remove(slot)
                    # Unroute all chats from this draining slot so future/idle turns acquire fresh healthy slots,
                    # while busy siblings finish their in-flight turns cleanly on slot.cli.
                    for ck in list(slot.chat_sids.keys()) + list(slot.reserved_chats):
                        if self._chat_to_slot.get(ck) is slot:
                            self._chat_to_slot.pop(ck, None)
                    for ck, csid in list(slot.chat_sids.items()):
                        if ck not in slot.reserved_chats and not _is_sid_busy(slot.cli, csid):
                            slot.chat_sids.pop(ck, None)
                            slot.chat_last_used.pop(ck, None)
                            slot.chat_configured.pop(ck, None)
                    if slot not in self._draining_slots:
                        self._draining_slots.add(slot)
                        spawn_drain = True

        if slot is not None:
            if kill_now:
                try:
                    await slot.cli.stop()
                finally:
                    self._notify_slot_stopped(slot)
            elif spawn_drain:
                self._spawn_drain_task(slot, grace_timeout=drain_grace_timeout)

        if chat_key:
            try:
                await asyncio.to_thread(
                    _sessions.upsert_session,
                    chat_key,
                    active_agy_sid="",
                    bump_generation=True,
                    db_path=self.runtime_db_path,
                )
            except Exception:
                pass

    async def reset_session(
        self,
        chat_key: str,
        *,
        clear_persisted: bool = True,
        preserve_taint: bool = False,
    ) -> str:
        """Close/evict ONLY ``chat_key``'s session without touching sibling chats or stopping the subprocess.

        Calls ``client.drop_session(old_sid)`` (and closes on server when alive), clears persisted
        session record in ``runtime_db`` when ``clear_persisted=True``, and returns ``old_sid``.
        """
        old_sid = ""
        was_tainted = False
        slot: Optional[_PooledSlot] = None
        async with self._get_chat_lock(chat_key):
            async with self._get_lock():
                slot = self._chat_to_slot.pop(chat_key, None)
                if slot is not None:
                    old_sid = slot.chat_sids.pop(chat_key, "")
                    slot.reserved_chats.discard(chat_key)
                    slot.chat_last_used.pop(chat_key, None)
                    slot.chat_configured.pop(chat_key, None)
            if slot is not None and old_sid:
                drop_fn = getattr(slot.cli, "drop_session", None)
                if callable(drop_fn):
                    drop_fn(old_sid)
                if slot.cli.is_alive:
                    try:
                        closed_ok = await slot.cli.close_session(old_sid)
                    except Exception:
                        closed_ok = False
                    if closed_ok and slot.cli.gemini_dir and old_sid in slot.cli.owned_sids:
                        slot.cli.owned_sids.discard(old_sid)
                        await asyncio.to_thread(
                            _sandbox.cleanup_session_artifacts,
                            slot.cli.gemini_dir,
                            old_sid,
                            {old_sid},
                        )
            try:
                persisted = await asyncio.to_thread(
                    _sessions.get_session, chat_key, db_path=self.runtime_db_path
                )
                was_tainted = bool((persisted or {}).get("untrusted_taint"))
                if not old_sid:
                    old_sid = str((persisted or {}).get("active_agy_sid") or "").strip()
            except Exception:
                pass
            if slot is None and old_sid:
                for gdir in (self.chat_gemini_dir, self.admin_gemini_dir):
                    if gdir:
                        await asyncio.to_thread(
                            _sandbox.cleanup_session_artifacts,
                            gdir,
                            old_sid,
                            None,
                        )
            if clear_persisted:
                keep_taint = bool(preserve_taint and was_tainted)
                await asyncio.to_thread(
                    _sessions.upsert_session,
                    chat_key,
                    active_agy_sid="",
                    turns_since_rollover=0,
                    rollover_due=False,
                    bump_generation=True,
                    clear_pending_summary=True,
                    clear_taint=(not keep_taint),
                    db_path=self.runtime_db_path,
                )
                if keep_taint:
                    await asyncio.to_thread(
                        _sessions.set_untrusted_taint,
                        chat_key,
                        ["prior_window_taint"],
                        db_path=self.runtime_db_path,
                    )
        return old_sid

    async def evict_idle(self) -> int:
        """Close sessions idle beyond ``idle_evict_secs`` and stop empty processes."""
        now = time.monotonic()
        sessions_to_close: List[Tuple[_PooledSlot, str]] = []
        slots_to_stop: List[_PooledSlot] = []
        async with self._get_lock():
            all_slots = list(self._chat_slots) + ([self._admin_slot] if self._admin_slot else [])
            for slot in all_slots:
                for ck, ts in list(slot.chat_last_used.items()):
                    if ck in slot.reserved_chats:
                        continue
                    cur_sid = slot.chat_sids.get(ck, "")
                    if _is_sid_busy(slot.cli, cur_sid):
                        slot.chat_last_used[ck] = now
                        continue
                    if (now - ts) >= self.idle_evict_secs:
                        old_sid = slot.chat_sids.pop(ck, "")
                        slot.chat_last_used.pop(ck, None)
                        slot.chat_configured.pop(ck, None)
                        if self._chat_to_slot.get(ck) is slot:
                            self._chat_to_slot.pop(ck, None)
                        sessions_to_close.append((slot, old_sid))
                if (
                    not slot.chat_sids
                    and not _is_slot_busy(slot)
                    and not slot.privileged
                    and slot in self._chat_slots
                ):
                    self._chat_slots.remove(slot)
                    slots_to_stop.append(slot)
            # Prune idle per-chat locks so _chat_locks stays bounded
            for ck in list(self._chat_locks.keys()):
                if ck not in self._chat_to_slot and not self._chat_locks[ck].locked():
                    self._chat_locks.pop(ck, None)

        for slot, old_sid in sessions_to_close:
            if old_sid and slot.cli.is_alive:
                await slot.cli.close_session(old_sid)
        for slot in slots_to_stop:
            try:
                await slot.cli.stop()
            finally:
                self._notify_slot_stopped(slot)
        return len(sessions_to_close)

    def active_stats(self) -> Dict[str, Any]:
        def _snapshot_slot(s: _PooledSlot) -> Dict[str, Any]:
            cli = s.cli
            sessions: List[str] = []
            for _ in range(3):
                try:
                    sessions = list(s.chat_sids.keys())
                    break
                except RuntimeError:
                    continue
            return {"pid": cli.pid, "sessions": sessions, "alive": cli.is_alive}

        chat_procs: List[Dict[str, Any]] = []
        try:
            slots_snap = list(self._chat_slots)
        except RuntimeError:
            slots_snap = []
        for s in slots_snap:
            try:
                chat_procs.append(_snapshot_slot(s))
            except RuntimeError:
                continue

        admin_slot = self._admin_slot
        admin_proc: Optional[Dict[str, Any]] = None
        if admin_slot is not None:
            try:
                admin_proc = _snapshot_slot(admin_slot)
            except RuntimeError:
                cli_a = admin_slot.cli
                admin_proc = {"pid": cli_a.pid, "sessions": [], "alive": cli_a.is_alive}

        try:
            active_chats = len(self._chat_to_slot)
        except Exception:
            active_chats = 0
        return {"chat_procs": chat_procs, "admin_proc": admin_proc, "active_chats": active_chats}

    def get_status(self) -> Dict[str, Any]:
        return self.active_stats()

    async def stop_all(self) -> None:
        tasks = list(self._drain_tasks)
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._drain_tasks.clear()
        async with self._get_lock():
            slots = list(self._chat_slots)
            for ds in self._draining_slots:
                if ds not in slots:
                    slots.append(ds)
            if self._admin_slot is not None and self._admin_slot not in slots:
                slots.append(self._admin_slot)
            self._chat_slots.clear()
            self._draining_slots.clear()
            self._admin_slot = None
            self._chat_to_slot.clear()
        for slot in slots:
            try:
                await slot.cli.stop()
            except Exception:
                pass
            finally:
                self._notify_slot_stopped(slot)


class WarmWorkerACPPool:
    """Warm 1-2 process ``hajimi-worker-notools`` ACP pool for singleton ``hakimi-worker``.

    Eliminates 219MB cold-start overhead while guaranteeing:
    - Strict neutral tool-free agent ``hajimi-worker-notools``
    - ``session/close`` OK + 4-artifact disk cleanup after every task
    - Graceful process rotation every ``max_jobs_per_proc`` (50) or ``rss > max_rss_mb`` (450MB)
    - Thread-safe synchronous ``run_oneshot_sync()`` ready for ``consolidate.set_acp_oneshot_runner()``
    """

    def __init__(
        self,
        *,
        worker_cwd: str,
        agy_bin: str = "",
        gemini_dir: str = "",
        pool_size: int = 1,
        max_jobs_per_proc: int = 50,
        max_rss_mb: float = 450.0,
    ) -> None:
        self.worker_cwd = os.path.abspath(os.path.expanduser(worker_cwd))
        self.agy_bin = str(agy_bin or "").strip() or _env.resolve_agy_bin()
        self.backend = _env.resolve_backend(bin_path=self.agy_bin)
        explicit_gdir = str(gemini_dir or "").strip()
        self.gemini_dir = (
            _env.sanitize_chat_gemini_dir(explicit_gdir)
            if explicit_gdir
            else _env.resolve_chat_gemini_dir()
        )
        self.pool_size = max(1, min(2, int(pool_size)))
        self.max_jobs_per_proc = max(5, int(max_jobs_per_proc))
        eff_max_rss = float(max_rss_mb)
        if self.backend == "codebuddy" and eff_max_rss <= 450.0:
            # Node.js CodeBuddy CLI baseline RSS is ~450-550MB; avoid thrashing warm pool every job.
            eff_max_rss = 900.0
        self.max_rss_mb = max(150.0, eff_max_rss)

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._sem: Optional[asyncio.Semaphore] = None
        self._clients: List[_client.ACPClient] = []
        self._live_clients: Set[_client.ACPClient] = set()
        self._clients_lock: Optional[asyncio.Lock] = None
        self._bg_thread: Optional[threading.Thread] = None
        self._sync_ready = threading.Event()
        self._stop_event: Optional[threading.Event] = None

    def set_stop_event(self, ev: Optional[threading.Event]) -> None:
        self._stop_event = ev

    async def _ensure_init_async(self) -> None:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.pool_size)
        if self._clients_lock is None:
            self._clients_lock = asyncio.Lock()
        _sandbox.ensure_worker_agent_file(self.worker_cwd)

    async def _stop_client(self, cli: _client.ACPClient) -> None:
        try:
            await cli.stop()
        finally:
            self._live_clients.discard(cli)

    async def _acquire_client(self) -> _client.ACPClient:
        await self._ensure_init_async()
        assert self._clients_lock is not None
        while True:
            async with self._clients_lock:
                cli = self._clients.pop() if self._clients else None
            if cli is None:
                break
            if cli.is_alive and cli._completed_jobs < self.max_jobs_per_proc:
                rss = await asyncio.to_thread(_proc.get_process_rss_mb, cli.pid)
                if rss <= 0.0 or rss < self.max_rss_mb:
                    return cli
            await self._stop_client(cli)
        if self.backend != "codebuddy":
            await asyncio.to_thread(_ensure_gemini_dir, self.gemini_dir, scrub_mcp=True)
        cli = _client.ACPClient(
            cwd=self.worker_cwd,
            agy_bin=self.agy_bin,
            agent=_sandbox.WORKER_AGENT_NAME,
            gemini_dir="" if self.backend == "codebuddy" else self.gemini_dir,
            admin_gemini_dir="" if self.backend == "codebuddy" else _env.resolve_admin_gemini_dir(),
            privileged=False,
            backend=self.backend,
            no_session_persistence=(self.backend == "codebuddy"),
            allow_web_search_tools=False,
        )
        self._live_clients.add(cli)
        try:
            await cli.start()
        except BaseException:
            await self._stop_client(cli)
            raise
        return cli

    async def _release_client(self, cli: _client.ACPClient, *, healthy: bool) -> None:
        assert self._clients_lock is not None
        if not healthy or not cli.is_alive or cli._completed_jobs >= self.max_jobs_per_proc:
            await self._stop_client(cli)
            return
        rss = await asyncio.to_thread(_proc.get_process_rss_mb, cli.pid)
        if rss > 0.0 and rss >= self.max_rss_mb:
            await self._stop_client(cli)
            return
        async with self._clients_lock:
            if len(self._clients) < self.pool_size:
                self._clients.append(cli)
                return
        await self._stop_client(cli)

    async def run_oneshot_async(
        self,
        prompt_blocks: Any,
        *,
        cwd: str = "",
        agy_bin: str = "",
        agent: str = "",
        model: Optional[str] = None,
        thought_level: Optional[str] = None,
        timeout: float = 90.0,
    ) -> Tuple[str, Optional[Dict[str, int]], str]:
        _ = (cwd, agy_bin, agent)  # Unified under neutral hajimi-worker-notools warm pool
        blocks = [{"type": "text", "text": prompt_blocks}] if isinstance(prompt_blocks, str) else list(prompt_blocks or [])
        if not blocks:
            return "", None, "empty_prompt"
        await self._ensure_init_async()
        assert self._sem is not None
        async with self._sem:
            cli: Optional[_client.ACPClient] = None
            sid = ""
            healthy = False
            try:
                cli = await self._acquire_client()
                sid = await cli.new_session(timeout=min(30.0, float(timeout)))
                await cli.configure_session(
                    sid,
                    model=str(model or "").strip(),
                    thought_level=str(thought_level or "").strip(),
                    timeout=min(15.0, float(timeout)),
                )
                text, usage, err = await cli.prompt(
                    sid, blocks, timeout=float(timeout), allow_web_search=False
                )
                healthy = (err == "") or (err not in ("timeout", "tool_call_aborted", "permission_request_rejected") and cli.is_alive)
                return text, usage, err
            except Exception as exc:
                return "", None, _san.sanitize_error_text(str(exc) or type(exc).__name__, 120)
            finally:
                if cli is not None:
                    async def _cleanup() -> None:
                        closed_ok = False
                        if sid and cli.is_alive:
                            try:
                                closed_ok = await cli.close_session(sid)
                            except Exception:
                                closed_ok = False
                        await self._release_client(cli, healthy=healthy and closed_ok)
                        cleanup_gdir = cli.gemini_dir or self.gemini_dir
                        if (
                            self.backend != "codebuddy"
                            and sid
                            and cleanup_gdir
                            and (closed_ok or not cli.is_alive)
                            and sid in cli.owned_sids
                        ):
                            cli.owned_sids.discard(sid)
                            await asyncio.to_thread(
                                _sandbox.cleanup_session_artifacts, cleanup_gdir, sid, {sid}
                            )

                    try:
                        await asyncio.shield(_cleanup())
                    except Exception:
                        try:
                            await self._stop_client(cli)
                        except Exception:
                            pass

    def start_sync_bridge(self) -> None:
        """Start a dedicated background event loop thread so sync code can invoke ``run_oneshot_sync``."""
        if self._bg_thread is not None and self._bg_thread.is_alive():
            return

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            self._sync_ready.set()
            loop.run_forever()
            pending = asyncio.all_tasks(loop)
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

        self._bg_thread = threading.Thread(target=_runner, name="hakimi-warm-acp", daemon=True)
        self._bg_thread.start()
        self._sync_ready.wait(timeout=5.0)

    def run_oneshot_sync(
        self,
        prompt_blocks: Any,
        *,
        cwd: str = "",
        agy_bin: str = "",
        agent: str = "",
        model: Optional[str] = None,
        thought_level: Optional[str] = None,
        timeout: float = 90.0,
    ) -> Tuple[str, Optional[Dict[str, int]], str]:
        """Synchronous transport adapter compatible with ``consolidate.set_acp_oneshot_runner()``."""
        self.start_sync_bridge()
        assert self._loop is not None
        fut = asyncio.run_coroutine_threadsafe(
            self.run_oneshot_async(
                prompt_blocks,
                cwd=cwd,
                agy_bin=agy_bin,
                agent=agent,
                model=model,
                thought_level=thought_level,
                timeout=timeout,
            ),
            self._loop,
        )
        deadline = time.monotonic() + max(5.0, float(timeout) + 10.0)
        stop_ev = self._stop_event
        try:
            while True:
                if stop_ev is not None and stop_ev.is_set():
                    fut.cancel()
                    return "", None, "worker_stopping"
                rem = deadline - time.monotonic()
                if rem <= 0:
                    fut.cancel()
                    return "", None, "timeout"
                try:
                    return fut.result(timeout=min(0.4, rem))
                except (concurrent.futures.TimeoutError, TimeoutError):
                    continue
        except Exception as exc:
            fut.cancel()
            return "", None, _san.sanitize_error_text(str(exc) or type(exc).__name__, 120)

    async def stop_all(self) -> None:
        if self._clients_lock is not None:
            async with self._clients_lock:
                self._clients.clear()
        clis = list(self._live_clients)
        for cli in clis:
            try:
                await self._stop_client(cli)
            except Exception:
                pass

    def stop_sync_bridge(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                fut = asyncio.run_coroutine_threadsafe(self.stop_all(), loop)
                fut.result(timeout=5.0)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
        if self._bg_thread is not None and self._bg_thread.is_alive():
            self._bg_thread.join(timeout=3.0)
        self._loop = None
        self._bg_thread = None
        self._sem = None
        self._clients_lock = None
        self._sync_ready.clear()

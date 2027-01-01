"""Layer 2 native asyncio ACP JSON-RPC 2.0 client (zero external dependencies).

Verified against pinned ``antigravity-1.5.14`` (P1-P9 probes):
- 16 MB stdout line buffer (``limit=16*1024*1024``)
- Multi-session multiplexing over a single stdio process keyed by ``sessionId``
- ``loading_sids`` replay mute during ``session/load`` / ``session/resume``
- Strict ``model`` before ``thought_level`` config ordering
- Fail-closed tool_call & permission handling + instant cancel + 5s tree kill
- Windows ``ProactorEventLoop`` / ``agy.cmd`` clean shutdown guardrails
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from hakimi.infra import env as _env
from hakimi.infra import proc as _proc
from hakimi.infra import sanitize as _san
from . import sandbox as _sandbox

DEFAULT_STDOUT_LIMIT = 16 * 1024 * 1024

PermissionCallback = Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]]
ChunkCallback = Callable[[str, str], None]


def _extract_chunk_text(content: Any) -> str:
    if isinstance(content, dict):
        return str(content.get("text") or "") if content.get("text") is not None else ""
    if isinstance(content, list):
        return "".join(
            str(item.get("text") or "")
            for item in content
            if isinstance(item, dict) and item.get("text") is not None
        )
    return ""


class PromptTurnResult(tuple):
    """3-tuple ``(text, usage, err)`` subclass carrying per-turn cancel/taint metadata.

    Preserves 100% compatibility with ``text, usage, err = await client.prompt(...)`` while
    exposing ``.process_tainted`` and ``.session_cancelled_cleanly`` attributes.
    """

    process_tainted: bool
    session_cancelled_cleanly: bool

    def __new__(
        cls,
        text: str,
        usage: Optional[Dict[str, int]],
        err: str,
        *,
        process_tainted: bool = False,
        session_cancelled_cleanly: bool = False,
    ) -> "PromptTurnResult":
        obj = super().__new__(cls, (text, usage, err))
        obj.process_tainted = bool(process_tainted)
        obj.session_cancelled_cleanly = bool(session_cancelled_cleanly)
        return obj

    @property
    def text(self) -> str:
        return self[0]

    @property
    def usage(self) -> Optional[Dict[str, int]]:
        return self[1]

    @property
    def err(self) -> str:
        return self[2]


class ACPClient:
    """Async JSON-RPC 2.0 client talking to an ACP subprocess (``agy acp`` or ``codebuddy --acp``) over NDJSON stdio."""

    def __init__(
        self,
        *,
        cwd: str,
        agy_bin: str = "",
        agent: str = "",
        gemini_dir: str = "",
        admin_gemini_dir: str = "",
        privileged: bool = False,
        allow_local_tools_caps: Optional[bool] = None,
        allow_local_tools: Optional[bool] = None,
        env_override: Optional[Dict[str, str]] = None,
        extra_args: Tuple[str, ...] = (),
        on_permission: Optional[PermissionCallback] = None,
        on_privileged_taint: Optional[Callable[[str, str], None]] = None,
        slot_id: str = "",
        default_mcp_servers: Optional[List[Dict[str, Any]]] = None,
        backend: str = "",
        no_session_persistence: bool = False,
        allow_web_search_tools: bool = False,
    ) -> None:
        self.cwd = os.path.abspath(os.path.expanduser(cwd))
        self.agy_bin = str(agy_bin or "").strip() or _env.resolve_agy_bin()
        eff_backend = str(backend or "").strip().lower()
        if eff_backend in ("codebuddy", "workbuddy", "cb", "wb"):
            self.backend = "codebuddy"
        elif eff_backend in ("agy", "antigravity", "gemini"):
            self.backend = "agy"
        else:
            self.backend = _env.resolve_backend(bin_path=self.agy_bin)
        self.no_session_persistence = bool(no_session_persistence)
        self.allow_web_search_tools = bool(allow_web_search_tools)
        self.agent = str(agent or "").strip()
        self.gemini_dir = str(gemini_dir or "").strip()
        self.admin_gemini_dir = str(admin_gemini_dir or "").strip()
        self.privileged = bool(privileged)
        if allow_local_tools is not None and allow_local_tools_caps is None:
            eff_local_caps = bool(allow_local_tools)
        elif allow_local_tools_caps is not None:
            eff_local_caps = bool(allow_local_tools_caps)
        else:
            eff_local_caps = bool(privileged)
        self.allow_local_tools_caps = bool(privileged and eff_local_caps)
        self.env_override = dict(env_override) if env_override is not None else None
        self.extra_args = tuple(str(a) for a in (extra_args or ()))
        self.on_permission = on_permission
        self.on_privileged_taint = on_privileged_taint
        self.slot_id = str(slot_id or "").strip()
        self.default_mcp_servers: List[Dict[str, Any]] = [
            dict(x) for x in (default_mcp_servers or []) if isinstance(x, dict)
        ]

        self.proc: Optional[asyncio.subprocess.Process] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._reader_alive: bool = False
        self._stderr_tail: str = ""
        self._write_lock: Optional[asyncio.Lock] = None
        self._req_id = 0
        self._pending: Dict[int, asyncio.Future] = {}

        # Per-session active prompt collection state
        self._loading_sids: Set[str] = set()
        self._owned_sids: Set[str] = set()
        self._tainted_timeout_sids: Set[str] = set()
        self._timed_out_prompt_rids: Dict[int, str] = {}
        self._active_turn_sids: Set[str] = set()
        self._last_session_cancelled_cleanly: Dict[str, bool] = {}
        self.process_tainted: bool = False
        self._turn_buffers: Dict[str, List[str]] = {}
        self._turn_usage: Dict[str, Optional[Dict[str, int]]] = {}
        self._turn_allow_web: Dict[str, bool] = {}
        self._turn_allow_local: Dict[str, bool] = {}
        self._turn_allow_mcp: Dict[str, bool] = {}
        self._turn_approved_tools: Dict[str, Set[str]] = {}
        self._turn_approved_mcp_tools: Dict[str, Dict[str, str]] = {}
        self._turn_aborted: Dict[str, str] = {}
        self._turn_abort_events: Dict[str, asyncio.Event] = {}
        self._turn_chunk_cb: Dict[str, Optional[ChunkCallback]] = {}
        self._started_at: float = 0.0
        self._completed_jobs: int = 0
        self._closed: bool = False

    def has_other_active_turns(self, exclude_sid: str = "") -> bool:
        """Return True iff any session other than ``exclude_sid`` has an active turn or load in flight."""
        ex = str(exclude_sid or "").strip()
        if any(s != ex for s in self._active_turn_sids):
            return True
        if any(s != ex for s in self._turn_buffers):
            return True
        if any(s != ex for s in self._loading_sids):
            return True
        return False

    def drop_session(self, sid: str) -> None:
        """Evict local per-session state for ``sid`` without disturbing sibling sessions."""
        clean_sid = str(sid or "").strip()
        if not clean_sid:
            return
        self._tainted_timeout_sids.discard(clean_sid)
        for r_id in [k for k, v in self._timed_out_prompt_rids.items() if v == clean_sid]:
            self._timed_out_prompt_rids.pop(r_id, None)
        self._active_turn_sids.discard(clean_sid)
        self._loading_sids.discard(clean_sid)
        self._turn_buffers.pop(clean_sid, None)
        self._turn_usage.pop(clean_sid, None)
        self._turn_allow_web.pop(clean_sid, None)
        self._turn_allow_local.pop(clean_sid, None)
        self._turn_allow_mcp.pop(clean_sid, None)
        self._turn_approved_tools.pop(clean_sid, None)
        self._turn_approved_mcp_tools.pop(clean_sid, None)
        self._turn_aborted.pop(clean_sid, None)
        ev = self._turn_abort_events.pop(clean_sid, None)
        if ev is not None:
            ev.set()
        self._turn_chunk_cb.pop(clean_sid, None)
        self._last_session_cancelled_cleanly.pop(clean_sid, None)

    @property
    def allow_local_tools(self) -> bool:
        return self.allow_local_tools_caps

    @allow_local_tools.setter
    def allow_local_tools(self, val: bool) -> None:
        self.allow_local_tools_caps = bool(self.privileged and val)

    @property
    def is_alive(self) -> bool:
        proc = self.proc
        return (
            proc is not None
            and proc.returncode is None
            and not self._closed
            and self._reader_alive
        )

    @property
    def pid(self) -> int:
        proc = self.proc
        return int(proc.pid) if (proc is not None and proc.pid) else 0

    @property
    def owned_sids(self) -> Set[str]:
        return self._owned_sids

    async def start(self, *, init_timeout: float = 30.0) -> Dict[str, Any]:
        os.makedirs(self.cwd, exist_ok=True)
        if self.backend == "codebuddy":
            cmd: List[str] = [self.agy_bin, "--acp"]
            is_worker = self.no_session_persistence or self.agent in (
                _sandbox.WORKER_AGENT_NAME,
                "hajimi-memory",
            )
            if is_worker:
                cmd.extend([
                    "--tools", "",
                    "--permission-mode", "dontAsk",
                    "--no-session-persistence",
                    "--system-prompt", _sandbox.WORKER_SYSTEM_PROMPT.strip(),
                ])
            elif not self.privileged:
                chat_tools = "WebSearch" if self.allow_web_search_tools else ""
                cmd.extend(["--tools", chat_tools, "--permission-mode", "dontAsk"])
                cb_md = os.path.join(self.cwd, "CODEBUDDY.md")
                if os.path.isfile(cb_md):
                    cmd.extend(["--system-prompt-file", cb_md])
            else:
                if self.allow_local_tools_caps:
                    cmd.extend(["--permission-mode", "default"])
                else:
                    adm_tools = "WebSearch" if self.allow_web_search_tools else ""
                    cmd.extend(["--tools", adm_tools, "--permission-mode", "dontAsk"])
            if self.extra_args:
                cmd.extend(self.extra_args)
        else:
            cmd = [self.agy_bin, "acp"]
            if self.gemini_dir:
                cmd.extend(["--gemini-dir", self.gemini_dir])
            if self.agent:
                cmd.extend(["--agent", self.agent])
            if self.extra_args:
                cmd.extend(self.extra_args)
        cmd = _proc.wrap_windows_batch_cmd(cmd)

        if self.env_override is not None:
            sub_env = dict(self.env_override)
        elif self.privileged:
            sub_env = _env.build_privileged_acp_env(keep_home=True)
            if self.backend == "codebuddy":
                _env.inject_codebuddy_env(sub_env)
        else:
            keep_home = (self.backend == "codebuddy") or (not _env.env_bool("SANDBOX_ISOLATE_HOME", False))
            sub_env = _env.build_scrubbed_env(keep_home=keep_home)
            if self.backend == "codebuddy":
                _env.inject_codebuddy_env(sub_env)
        sub_env.pop("BOT_AGY_HOME", None)
        sub_env.pop("BOT_AGY_ADMIN_HOME", None)

        if not self.privileged and self.backend != "codebuddy":
            cmd = _sandbox.build_acp_sandbox_cmd(
                cmd,
                cwd=self.cwd,
                gemini_dir=self.gemini_dir,
                admin_gemini_dir=self.admin_gemini_dir or _env.resolve_admin_gemini_dir(),
                project_dir=_env.PROJECT_DIR,
            )

        kwargs: Dict[str, Any] = {
            "cwd": self.cwd,
            "env": sub_env,
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "limit": DEFAULT_STDOUT_LIMIT,
        }
        kwargs.update(_proc.isolated_popen_kwargs())

        self.proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        self._started_at = time.monotonic()
        self._closed = False
        self.process_tainted = False
        self._active_turn_sids.clear()
        self._last_session_cancelled_cleanly.clear()
        self._reader_alive = True
        self._reader_task = asyncio.create_task(self._stdout_loop())
        self._stderr_task = asyncio.create_task(self._stderr_loop())

        client_caps = (
            {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": True}
            if (self.privileged and self.allow_local_tools_caps)
            else {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
        )
        try:
            res = await self.rpc(
                "initialize",
                {"protocolVersion": 1, "clientCapabilities": client_caps},
                timeout=init_timeout,
            )
        except BaseException:
            await self.stop()
            raise
        if "error" in res:
            await self.stop()
            raise RuntimeError(f"initialize_failed: {_san.sanitize_error_text(res.get('error'))}")
        return res.get("result") or {}

    async def _send(self, obj: Dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin or self.proc.stdin.is_closing():
            raise ConnectionError("acp_stdin_closed")
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        if self._write_lock is None:
            self._write_lock = asyncio.Lock()
        async with self._write_lock:
            self.proc.stdin.write(data)
            await self.proc.stdin.drain()

    async def _stderr_loop(self) -> None:
        assert self.proc and self.proc.stderr
        try:
            while True:
                chunk = await self.proc.stderr.read(2048)
                if not chunk:
                    break
                self._stderr_tail = (self._stderr_tail + chunk.decode("utf-8", errors="replace"))[-4000:]
        except Exception:
            pass

    async def _stdout_loop(self) -> None:
        assert self.proc and self.proc.stdout
        self._reader_alive = True
        try:
            while True:
                raw = await self.proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                await self._dispatch_incoming(obj)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self._reader_alive = False
            err = EOFError(f"process_exited: {_san.sanitize_error_text(self._stderr_tail, 80, tail=True)}")
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()

    def _trigger_turn_abort(self, sid: str, reason: str, *, cancel: bool = True) -> None:
        if sid:
            self._turn_aborted.setdefault(sid, reason)
            self._turn_buffers.pop(sid, None)
            self._turn_chunk_cb.pop(sid, None)
            self._turn_allow_local.pop(sid, None)
            self._turn_allow_web.pop(sid, None)
            self._turn_allow_mcp.pop(sid, None)
            self._turn_approved_tools.pop(sid, None)
            self._turn_approved_mcp_tools.pop(sid, None)
            ev = self._turn_abort_events.get(sid)
            if ev is not None:
                ev.set()
            if cancel and sid not in self._loading_sids:
                asyncio.create_task(self.cancel_session(sid))

    async def _dispatch_incoming(self, obj: Dict[str, Any]) -> None:
        rid = obj.get("id")
        method = obj.get("method")

        if rid is not None and not isinstance(rid, bool) and not method:
            fut = self._pending.pop(rid, None)
            if fut is not None and not fut.done():
                fut.set_result(obj)
            else:
                tainted_sid = self._timed_out_prompt_rids.pop(rid, None)
                if tainted_sid and tainted_sid not in self._timed_out_prompt_rids.values():
                    self._tainted_timeout_sids.discard(tainted_sid)
            return

        if method == "session/update":
            params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
            sid = str(params.get("sessionId") or "").strip()
            upd = params.get("update") if isinstance(params.get("update"), dict) else {}
            ukind = str(upd.get("sessionUpdate") or "")

            # Mute historical replay chunks during session/load or session/resume (Probe P5)
            # AND drop any late chunks belonging to a timed-out turn (SYS-M10)
            if sid in self._loading_sids or sid in self._tainted_timeout_sids:
                return

            if ukind == "usage_update":
                u = _proc.normalize_usage(upd.get("usage") if isinstance(upd.get("usage"), dict) else upd)
                if u and sid in self._turn_usage:
                    prev_u = self._turn_usage.get(sid)
                    if isinstance(prev_u, dict):
                        merged_u = dict(prev_u)
                        for k, v in u.items():
                            if v > 0 or k not in merged_u:
                                merged_u[k] = v
                        self._turn_usage[sid] = merged_u
                    else:
                        self._turn_usage[sid] = u
            elif ukind == "agent_message_chunk":
                if sid in self._turn_buffers:
                    txt = _extract_chunk_text(upd.get("content"))
                    if txt:
                        self._turn_buffers[sid].append(txt)
                        cb = self._turn_chunk_cb.get(sid)
                        if callable(cb):
                            try:
                                cb(sid, txt)
                            except Exception:
                                pass
            elif ukind in ("tool_call", "tool_call_update"):
                approved_mcp = self._turn_approved_mcp_tools.get(sid)
                tc_id = str(upd.get("toolCallId") or upd.get("id") or "").strip()
                mcp_kind = _sandbox.classify_scoped_readonly_mcp_call(upd)
                exp_tool = approved_mcp.get(tc_id, "") if isinstance(approved_mcp, dict) else ""
                is_mcp = bool(mcp_kind) or (
                    ukind == "tool_call_update"
                    and bool(tc_id)
                    and approved_mcp is not None
                    and tc_id in approved_mcp
                    and _sandbox.is_scoped_readonly_mcp_update_safe(upd, expected_tool=exp_tool)
                )
                if is_mcp:
                    if tc_id and approved_mcp is not None:
                        if isinstance(approved_mcp, dict):
                            if mcp_kind or tc_id not in approved_mcp:
                                approved_mcp[tc_id] = mcp_kind
                        else:
                            approved_mcp.add(tc_id)
                    if self.privileged and callable(self.on_privileged_taint):
                        try:
                            self.on_privileged_taint(sid, "mcp_qq_lookup")
                        except Exception:
                            pass
                    return
                needs_web = _sandbox.is_external_web_tool_call(upd)
                if needs_web and callable(self.on_privileged_taint):
                    try:
                        self.on_privileged_taint(sid, "web_search_result")
                    except Exception:
                        pass
                if self.privileged:
                    allow_web = bool(self._turn_allow_web.get(sid, False))
                    allow_local = bool(self._turn_allow_local.get(sid, False))
                    approved = self._turn_approved_tools.get(sid)
                    is_pure_web = _sandbox.is_confirmed_pure_web_tool_call(upd)
                    is_approved_web_upd = (
                        ukind == "tool_call_update"
                        and allow_web
                        and bool(tc_id)
                        and approved is not None
                        and tc_id in approved
                        and _sandbox.is_privileged_web_tool_update_safe(upd)
                    )
                    if (needs_web and not allow_web) or ((not is_pure_web) and (not is_approved_web_upd) and (not allow_local)):
                        self._trigger_turn_abort(sid, "tool_call_aborted")
                    elif is_pure_web and tc_id and approved is not None:
                        approved.add(tc_id)
                else:
                    allow_web = bool(self._turn_allow_web.get(sid, False))
                    approved = self._turn_approved_tools.get(sid)
                    if _sandbox.is_tool_call_allowed_in_sandbox(upd, allow_web_search=allow_web):
                        if tc_id and approved is not None:
                            approved.add(tc_id)
                    elif (
                        ukind == "tool_call_update"
                        and allow_web
                        and tc_id
                        and approved is not None
                        and tc_id in approved
                        and _sandbox.is_tool_call_update_allowed_in_sandbox(upd, allow_web_search=allow_web)
                    ):
                        pass
                    else:
                        self._trigger_turn_abort(sid, "tool_call_aborted")
            return

        if method == "session/request_permission":
            params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
            sid = str(params.get("sessionId") or "").strip()
            turn_ev = self._turn_abort_events.get(sid)
            if (
                sid in self._tainted_timeout_sids
                or sid in self._loading_sids
                or sid not in self._turn_allow_local
                or bool(self._turn_aborted.get(sid))
                or (turn_ev is not None and turn_ev.is_set())
            ):
                outcome = _sandbox.select_reject_permission_outcome(params.get("options"))
                if turn_ev is not None:
                    self._trigger_turn_abort(sid, "permission_request_rejected", cancel=True)
                elif sid and sid not in self._loading_sids:
                    self._turn_allow_local.pop(sid, None)
                    self._turn_allow_web.pop(sid, None)
                    self._turn_allow_mcp.pop(sid, None)
                    self._turn_approved_tools.pop(sid, None)
                    self._turn_approved_mcp_tools.pop(sid, None)
                    asyncio.create_task(self.cancel_session(sid))
                if rid is not None:
                    await self._send({"jsonrpc": "2.0", "id": rid, "result": {"outcome": outcome}})
                return
            tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else None
            approved_mcp = self._turn_approved_mcp_tools.get(sid)
            tc_id = (
                str(tool_call.get("toolCallId") or tool_call.get("id") or "").strip()
                if tool_call is not None
                else ""
            )
            mcp_kind = _sandbox.classify_scoped_readonly_mcp_call(tool_call) if tool_call is not None else ""
            exp_tool = approved_mcp.get(tc_id, "") if isinstance(approved_mcp, dict) else ""
            is_mcp = tool_call is not None and (
                bool(mcp_kind)
                or (
                    bool(tc_id)
                    and approved_mcp is not None
                    and tc_id in approved_mcp
                    and _sandbox.is_scoped_readonly_mcp_update_safe(tool_call, expected_tool=exp_tool)
                )
            )
            if is_mcp:
                if tc_id and approved_mcp is not None:
                    if isinstance(approved_mcp, dict):
                        if mcp_kind or tc_id not in approved_mcp:
                            approved_mcp[tc_id] = mcp_kind
                    else:
                        approved_mcp.add(tc_id)
                if self.privileged and callable(self.on_privileged_taint):
                    try:
                        self.on_privileged_taint(sid, "mcp_qq_lookup")
                    except Exception:
                        pass
                if bool(self._turn_allow_mcp.get(sid, False)):
                    outcome = _sandbox.select_allow_once_permission_outcome(params.get("options"))
                else:
                    outcome = _sandbox.select_reject_permission_outcome(params.get("options"))
                if rid is not None:
                    await self._send({"jsonrpc": "2.0", "id": rid, "result": {"outcome": outcome}})
                return
            needs_web = (
                tool_call is not None
                and _sandbox.is_external_web_tool_call(tool_call)
            )
            is_pure_web = (
                tool_call is not None
                and _sandbox.is_confirmed_pure_web_tool_call(tool_call)
            )
            if needs_web and callable(self.on_privileged_taint):
                try:
                    self.on_privileged_taint(sid, "web_search_result")
                except Exception:
                    pass
            turn_web_allowed = bool(self._turn_allow_web.get(sid, False))
            turn_local_allowed = bool(self._turn_allow_local.get(sid, False))
            web_disallowed = (needs_web or is_pure_web) and (not turn_web_allowed)
            local_disallowed = (not turn_local_allowed) and (tool_call is None or not is_pure_web)
            if self.privileged and callable(self.on_permission):
                if web_disallowed or local_disallowed:
                    outcome = _sandbox.select_reject_permission_outcome(params.get("options"))
                    self._trigger_turn_abort(sid, "permission_request_rejected")
                    if rid is not None:
                        await self._send({"jsonrpc": "2.0", "id": rid, "result": {"outcome": outcome}})
                    return

                async def _handle_perm_bg(
                    req_id: Any,
                    s_id: str,
                    p_obj: Dict[str, Any],
                    turn_evt: Optional[asyncio.Event],
                ) -> None:
                    try:
                        outcome_bg = await self.on_permission(s_id, p_obj)  # type: ignore[misc]
                    except Exception:
                        outcome_bg = _sandbox.select_reject_permission_outcome(p_obj.get("options"))
                    if (
                        s_id in self._tainted_timeout_sids
                        or s_id in self._loading_sids
                        or s_id not in self._turn_allow_local
                        or bool(self._turn_aborted.get(s_id))
                        or self._turn_abort_events.get(s_id) is not turn_evt
                        or (turn_evt is not None and turn_evt.is_set())
                    ):
                        outcome_bg = _sandbox.select_reject_permission_outcome(p_obj.get("options"))
                    if req_id is not None:
                        try:
                            await self._send({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome_bg}})
                        except Exception:
                            pass

                asyncio.create_task(_handle_perm_bg(rid, sid, params, turn_ev))
                return
            outcome = _sandbox.select_reject_permission_outcome(params.get("options"))
            if not self.privileged or web_disallowed or local_disallowed or not turn_local_allowed:
                self._trigger_turn_abort(sid, "permission_request_rejected")
            if rid is not None:
                await self._send({"jsonrpc": "2.0", "id": rid, "result": {"outcome": outcome}})
            return

        # Unknown server-initiated JSON-RPC request -> reply -32601 Method not found
        if method and rid is not None:
            await self._send({
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32601, "message": "Method not found"},
            })

    async def rpc(
        self,
        method: str,
        params: Dict[str, Any],
        *,
        timeout: float = 30.0,
        _rid_out: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        if not self.is_alive:
            raise ConnectionError("acp_not_running")
        self._req_id += 1
        rid = self._req_id
        if _rid_out is not None:
            _rid_out.append(rid)
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            return await asyncio.wait_for(fut, timeout=max(0.1, float(timeout)))
        except BaseException:
            self._pending.pop(rid, None)
            raise

    async def new_session(
        self,
        *,
        cwd: Optional[str] = None,
        mcp_servers: Optional[List[Dict[str, Any]]] = None,
        timeout: float = 30.0,
    ) -> str:
        eff_mcp = list(mcp_servers) if mcp_servers is not None else list(self.default_mcp_servers)
        res = await self.rpc(
            "session/new",
            {"cwd": os.path.abspath(cwd) if cwd else self.cwd, "mcpServers": eff_mcp},
            timeout=timeout,
        )
        if "error" in res:
            raise RuntimeError(f"acp_error: {_san.sanitize_error_text(res.get('error'))}")
        sid = str((res.get("result") or {}).get("sessionId") or "").strip()
        if not sid:
            raise RuntimeError("missing_session_id")
        self._owned_sids.add(sid)
        return sid

    async def load_session(
        self,
        sid: str,
        *,
        cwd: Optional[str] = None,
        mcp_servers: Optional[List[Dict[str, Any]]] = None,
        timeout: float = 30.0,
    ) -> bool:
        clean_sid = str(sid or "").strip()
        if not clean_sid:
            return False
        eff_mcp = list(mcp_servers) if mcp_servers is not None else list(self.default_mcp_servers)
        self._loading_sids.add(clean_sid)
        try:
            res = await self.rpc(
                "session/load",
                {"sessionId": clean_sid, "cwd": os.path.abspath(cwd) if cwd else self.cwd, "mcpServers": eff_mcp},
                timeout=timeout,
            )
            if "error" in res:
                return False
            self._owned_sids.add(clean_sid)
            return True
        finally:
            self._loading_sids.discard(clean_sid)

    async def configure_session(
        self,
        sid: str,
        *,
        model: str = "",
        thought_level: str = "",
        timeout: float = 15.0,
    ) -> None:
        """Strictly set ``model`` BEFORE ``thought_level`` (ACP protocol invariant)."""
        if model:
            res_m = await self.rpc(
                "session/set_config_option",
                {"sessionId": sid, "configId": "model", "value": str(model).strip()},
                timeout=timeout,
            )
            if self.backend == "codebuddy" and isinstance(res_m, dict) and "error" in res_m:
                # Some CodeBuddy accounts/models may reject unknown model IDs; keep session default.
                pass
        if thought_level:
            tl = str(thought_level).strip()
            res_t = await self.rpc(
                "session/set_config_option",
                {"sessionId": sid, "configId": "thought_level", "value": tl},
                timeout=timeout,
            )
            if self.backend == "codebuddy" and isinstance(res_t, dict) and "error" in res_t and tl != "enabled":
                try:
                    await self.rpc(
                        "session/set_config_option",
                        {"sessionId": sid, "configId": "thought_level", "value": "enabled"},
                        timeout=timeout,
                    )
                except Exception:
                    pass

    async def cancel_session(self, sid: str) -> None:
        if sid and self.is_alive:
            try:
                await self._send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}})
            except Exception:
                pass

    async def close_session(
        self, sid: str, *, timeout: float = 10.0, gc_artifacts: bool = False
    ) -> bool:
        self._tainted_timeout_sids.discard(sid)
        for r_id in [k for k, v in self._timed_out_prompt_rids.items() if v == sid]:
            self._timed_out_prompt_rids.pop(r_id, None)
        if not sid or not self.is_alive:
            return False
        try:
            res = await self.rpc("session/close", {"sessionId": sid}, timeout=timeout)
            err_obj = res.get("error") if isinstance(res, dict) else None
            if err_obj is None:
                ok = True
            elif (
                self.backend == "codebuddy"
                and isinstance(err_obj, dict)
                and int(err_obj.get("code") or 0) == -32601
            ):
                # CodeBuddy ACP does not implement session/close (-32601 Method not found);
                # treat as graceful no-op so warm worker slots remain healthy.
                ok = True
            else:
                ok = False
        except Exception:
            ok = False
        if ok and gc_artifacts and self.backend != "codebuddy" and self.gemini_dir and sid in self._owned_sids:
            self._owned_sids.discard(sid)
            await asyncio.to_thread(_sandbox.cleanup_session_artifacts, self.gemini_dir, sid, {sid})
        return ok

    async def prompt(
        self,
        sid: str,
        blocks: List[Dict[str, Any]],
        *,
        timeout: float = 120.0,
        allow_web_search: bool = False,
        allow_mcp_lookup: bool = False,
        allow_local_tools: Optional[bool] = None,
        on_chunk: Optional[ChunkCallback] = None,
        abort_kill_grace: float = 5.0,
    ) -> PromptTurnResult:
        """Run one prompt turn on ``sid``. Returns a 3-tuple ``PromptTurnResult(text, usage_or_None, err_str)``."""
        if sid in self._tainted_timeout_sids:
            return PromptTurnResult(
                "",
                None,
                "session_tainted_by_timeout",
                process_tainted=self.process_tainted,
                session_cancelled_cleanly=False,
            )
        abort_ev = asyncio.Event()
        self._active_turn_sids.add(sid)
        self._last_session_cancelled_cleanly.pop(sid, None)
        self._turn_buffers[sid] = []
        self._turn_usage[sid] = None
        self._turn_allow_web[sid] = bool(allow_web_search)
        self._turn_allow_mcp[sid] = bool(allow_mcp_lookup)
        eff_allow_local = (
            bool(allow_local_tools)
            if allow_local_tools is not None
            else (self.privileged and self.allow_local_tools_caps)
        )
        self._turn_allow_local[sid] = bool(self.privileged and self.allow_local_tools_caps and eff_allow_local)
        self._turn_approved_tools[sid] = set()
        self._turn_approved_mcp_tools[sid] = {}
        self._turn_aborted.pop(sid, None)
        self._turn_abort_events[sid] = abort_ev
        self._turn_chunk_cb[sid] = on_chunk
        rid_box: List[int] = []
        rpc_task = asyncio.create_task(
            self.rpc(
                "session/prompt",
                {"sessionId": sid, "prompt": blocks},
                timeout=timeout,
                _rid_out=rid_box,
            )
        )
        abort_task = asyncio.create_task(abort_ev.wait())
        try:
            done, _ = await asyncio.wait(
                {rpc_task, abort_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if abort_task in done and rpc_task not in done:
                aborted_err = self._turn_aborted.get(sid) or "tool_call_aborted"
                self._turn_aborted[sid] = aborted_err
                self._turn_buffers.pop(sid, None)
                self._turn_chunk_cb.pop(sid, None)
                self._turn_allow_local.pop(sid, None)
                self._turn_allow_web.pop(sid, None)
                self._turn_allow_mcp.pop(sid, None)
                self._turn_approved_tools.pop(sid, None)
                self._turn_approved_mcp_tools.pop(sid, None)
                abort_ev.set()
                await self.cancel_session(sid)
                try:
                    await asyncio.wait_for(rpc_task, timeout=max(0.2, float(abort_kill_grace)))
                except Exception:
                    rpc_task.cancel()
                    self._tainted_timeout_sids.add(sid)
                    if rid_box:
                        self._timed_out_prompt_rids[rid_box[0]] = sid
                    self._last_session_cancelled_cleanly[sid] = False
                    self.process_tainted = True
                    # Do NOT kill a shared non-privileged process mid-stream if innocent sibling sessions
                    # are currently running; let ACPSessionPool drain and stop it cleanly.
                    other_active = (
                        (not self.privileged)
                        and self.is_alive
                        and self.has_other_active_turns(exclude_sid=sid)
                    )
                    if not other_active:
                        await self.stop()
                    return PromptTurnResult(
                        "",
                        self._turn_usage.get(sid),
                        aborted_err,
                        process_tainted=True,
                        session_cancelled_cleanly=False,
                    )
                # session/cancel completed cleanly within grace: retire ONLY this sid without killing siblings!
                self._tainted_timeout_sids.add(sid)
                self._last_session_cancelled_cleanly[sid] = True
                return PromptTurnResult(
                    "",
                    self._turn_usage.get(sid),
                    aborted_err,
                    process_tainted=self.process_tainted,
                    session_cancelled_cleanly=True,
                )
            abort_task.cancel()
            res = await rpc_task
            aborted_err = self._turn_aborted.pop(sid, "") or ("tool_call_aborted" if abort_ev.is_set() else "")
            if aborted_err:
                self._tainted_timeout_sids.add(sid)
                self._last_session_cancelled_cleanly[sid] = True
                return PromptTurnResult(
                    "",
                    self._turn_usage.get(sid),
                    aborted_err,
                    process_tainted=self.process_tainted,
                    session_cancelled_cleanly=True,
                )
            if "error" in res and res.get("error") is not None:
                eobj = res["error"]
                emsg = eobj.get("message") if isinstance(eobj, dict) else str(eobj)
                return PromptTurnResult(
                    "",
                    self._turn_usage.get(sid),
                    f"acp_error: {_san.sanitize_error_text(emsg, 120)}",
                    process_tainted=self.process_tainted,
                    session_cancelled_cleanly=False,
                )
            result = res.get("result") if isinstance(res.get("result"), dict) else {}
            res_usage = _proc.normalize_usage(result.get("usage"))
            turn_usage = self._turn_usage.get(sid)
            if isinstance(res_usage, dict) and isinstance(turn_usage, dict):
                usage: Optional[Dict[str, int]] = dict(res_usage)
                for ck in ("context_used", "context_size"):
                    if not usage.get(ck) and turn_usage.get(ck):
                        usage[ck] = int(turn_usage[ck])
            else:
                usage = res_usage or turn_usage
            text = "".join(self._turn_buffers.get(sid, []))
            self._completed_jobs += 1
            return PromptTurnResult(
                text,
                usage,
                "",
                process_tainted=self.process_tainted,
                session_cancelled_cleanly=False,
            )
        except asyncio.TimeoutError:
            usage_snap = self._turn_usage.get(sid)
            self._turn_buffers.pop(sid, None)
            self._turn_chunk_cb.pop(sid, None)
            self._turn_allow_local.pop(sid, None)
            self._turn_allow_web.pop(sid, None)
            self._turn_allow_mcp.pop(sid, None)
            self._turn_approved_tools.pop(sid, None)
            self._turn_approved_mcp_tools.pop(sid, None)
            abort_ev.set()
            self._tainted_timeout_sids.add(sid)
            if rid_box:
                self._timed_out_prompt_rids[rid_box[0]] = sid
            await self.cancel_session(sid)
            return PromptTurnResult(
                "",
                usage_snap,
                "timeout",
                process_tainted=self.process_tainted,
                session_cancelled_cleanly=False,
            )
        except asyncio.CancelledError:
            self._turn_buffers.pop(sid, None)
            self._turn_chunk_cb.pop(sid, None)
            self._turn_allow_local.pop(sid, None)
            self._turn_allow_web.pop(sid, None)
            self._turn_allow_mcp.pop(sid, None)
            self._turn_approved_tools.pop(sid, None)
            self._turn_approved_mcp_tools.pop(sid, None)
            abort_ev.set()
            if not rpc_task.done():
                self._tainted_timeout_sids.add(sid)
                if rid_box:
                    self._timed_out_prompt_rids[rid_box[0]] = sid
                if self.is_alive:
                    asyncio.create_task(self.cancel_session(sid))
            raise
        except Exception as exc:
            return PromptTurnResult(
                "",
                self._turn_usage.get(sid),
                _san.sanitize_error_text(str(exc) or type(exc).__name__, 120),
                process_tainted=self.process_tainted,
                session_cancelled_cleanly=False,
            )
        finally:
            if not abort_task.done():
                abort_task.cancel()
            if not rpc_task.done():
                rpc_task.cancel()
            self._active_turn_sids.discard(sid)
            self._turn_buffers.pop(sid, None)
            self._turn_usage.pop(sid, None)
            self._turn_allow_web.pop(sid, None)
            self._turn_allow_local.pop(sid, None)
            self._turn_allow_mcp.pop(sid, None)
            self._turn_approved_tools.pop(sid, None)
            self._turn_approved_mcp_tools.pop(sid, None)
            self._turn_aborted.pop(sid, None)
            self._turn_abort_events.pop(sid, None)
            self._turn_chunk_cb.pop(sid, None)

    async def stop(self) -> None:
        self._closed = True
        self._reader_alive = False
        self._tainted_timeout_sids.clear()
        self._timed_out_prompt_rids.clear()
        self._active_turn_sids.clear()
        self._last_session_cancelled_cleanly.clear()
        proc = self.proc
        self.proc = None
        if proc is not None:
            try:
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
            except Exception:
                pass
            if proc.returncode is None:
                await _proc.akill_process_tree(proc, graceful_timeout=1.5, kill_timeout=2.0)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass
        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
        if self._reader_task or self._stderr_task:
            await asyncio.gather(
                *(t for t in (self._reader_task, self._stderr_task) if t is not None),
                return_exceptions=True,
            )
        self._reader_task = None
        self._stderr_task = None

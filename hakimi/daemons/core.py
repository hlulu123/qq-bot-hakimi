"""Layer 3: ``hakimi-core`` — single-process asyncio QQ bot engine & Control API (:9820).

Replaces ``onebot-ws-guard.py`` + ``cc-connect`` + ``N×agy-acp-wrapper.py`` with one
unified pure-I/O asyncio daemon:
- Direct NapCat OneBot v11 WS (:3001) + Keep-Alive HTTP (:3000)
- Single inbound write of ``memory_text`` (with ``[表情:狗头]``) to ``memory.db:raw_messages``
  (``auto_consolidate=False``) + ``worker_jobs(memory_consolidate)`` enqueue
- Single authoritative per-chat ``asyncio.Lock`` + coalescing + ambient gate + repeat-chain
- ``ACPSessionPool`` (K=5 group sessions per ``hajimi-chat`` proc + isolated admin DM proc)
- Lazy 120s-auto-exit ``MediaHelperClient`` (0 idle RAM)
- Embedded 1-thread stdlib ``ThreadingHTTPServer`` (:9820, Bearer ``data/run/core.token``)
  bridged via ``asyncio.run_coroutine_threadsafe`` + shared ``EventBus`` SSE
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import datetime
import hmac
import http.server
import inspect
import json
import math
import os
import queue
import re
import secrets
import signal
import socketserver
import sys
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Set, Tuple

from hakimi.acp import media_helper as _media_helper
from hakimi.acp import pool as _acp_pool
from hakimi.acp import sandbox as _acp_sandbox
from hakimi.infra import env as _env
from hakimi.infra import locks as _locks
from hakimi.infra import outbound_protocol as _outbound
from hakimi.infra import permissions as _perm
from hakimi.infra import plugin_host as _plugin_host
from hakimi.infra import plugins as _plugins
from hakimi.infra import sanitize as _san
from hakimi.qq import actions as _qq_actions_eng
from hakimi.qq import lookup as _qq_lookup
from hakimi.qq import onebot as _onebot
from hakimi.qq import prompt as _qq_prompt
from hakimi.qq import scheduler as _qq_sched
from hakimi.store import jobs as _store_jobs
from hakimi.store import messages as _store_msgs
from hakimi.store import runtime_db as _rdb
from hakimi.store import sessions as _store_sess
from hakimi.store import tokens as _store_tokens
from memory_engine import db as _mem_db
from memory_engine import ingest as _mem_ingest
import call_detect as _call
import group_memory as _gm
import user_memory as _user_memory

try:
    from bot_core import sandbox_sync as _sandbox_sync
except Exception:
    _sandbox_sync = None

try:
    import group_requests as _group_requests
except Exception:
    _group_requests = None

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))
MAX_SSE_SUBSCRIBERS = 8
SSE_QUEUE_MAXSIZE = 256
SSE_PING_SECS = 15.0
DEFAULT_CORE_API_PORT = 9820
PREWARM_TURN_THRESHOLD = 8
ROLLOVER_TURN_THRESHOLD = 30
MAX_CONTROL_API_CONCURRENT = 16
MAX_MCP_CONCURRENT = 32
MAX_MCP_BODY_BYTES = 32 * 1024
MAX_MCP_CALLS_PER_TURN = 5
MAX_MCP_ZERO_HIT_REFUNDS = 2
MAX_MCP_DUP_SKIPS = 5
MAX_VOICE_API_BODY_BYTES = 24 * 1024 * 1024


def _effective_mcp_max_calls() -> int:
    """Resolve per-turn read-only MCP qq_lookup call cap (hot-reloadable via BOT_MCP_MAX_CALLS_PER_TURN)."""
    env_snap = _env.snapshot_env()
    raw = str(env_snap.get("BOT_MCP_MAX_CALLS_PER_TURN") or "").strip()
    if raw:
        return _env.safe_int(raw, MAX_MCP_CALLS_PER_TURN, min_val=1, max_val=12)
    return max(1, min(12, int(MAX_MCP_CALLS_PER_TURN)))


def _chat_history_recall(chat_key: str, message_id: str, ts: int, db_path: Optional[str]) -> None:
    try:
        import chat_history as _ch

        _ch.mark_message_recalled(chat_key, message_id, ts=ts, db_path=db_path)
    except Exception:
        pass


_MCP_QQ_LOOKUP_TOOL_SPEC: Dict[str, Any] = {
    "name": _acp_sandbox.MCP_RO_TOOL_NAME,
    "description": "只读按需深查当前会话的长期记忆档案(memory)、较早原始聊天记录(history，可按 who+query 搜原话并用 context 带出前后语境，结果含真实消息ID可直接引用)、表情包(sticker)或技能详细语法(skill)。日常闲聊严禁调用。",
    "inputSchema": {
        "type": "object",
        "properties": {
            "kind": {
                "type": "string",
                "enum": ["memory", "history", "sticker", "skill"],
                "description": "查询类别：memory(长期记忆/跨群动态)、history(本会话较早原始聊天记录)、sticker(表情包)、skill(技能详细语法)",
            },
            "query": {
                "type": "string",
                "description": "搜索关键词或问题；用原话里可能出现的短词（如 第一题、洗车），不要用概括性的说法（如 三个问题）；人名放 who，不要混进 query",
            },
            "who": {
                "type": "string",
                "description": "可选：按发言人昵称或QQ号过滤；查你自己说过的话一律填 self，不要填名字",
            },
            "order": {
                "type": "string",
                "enum": ["relevance", "oldest", "newest"],
                "description": "可选：kind=history 搜索排序（relevance=默认按关键词稀有度，oldest=最早优先，newest=最新优先）；问'最初 / 第一次 / 当时'用 oldest",
            },
            "around": {
                "type": "string",
                "description": "可选：查看指定消息ID前后的上下文；搜到线索后，用 around 取那条消息前后的完整对话",
            },
            "context": {
                "type": "integer",
                "description": "可选：kind=history 搜索时每条命中同时带出前后 N 条语境（0..5）；命中≤3条时系统会自动带少量语境",
            },
            "msg_id": {"type": "string", "description": "可选：查看指定消息ID详情（等同 around）"},
            "window": {
                "type": "integer",
                "description": "可选：kind=history 传 around 时前后各取的消息条数（1..20，默认8）",
            },
            "offset": {
                "type": "integer",
                "description": "可选：kind=history 翻页偏移量（配合上次提示的 offset=N 续翻）",
            },
            "before_id": {"type": "string", "description": "可选：翻查某消息ID之前的较早记录"},
            "since": {"type": "string", "description": "可选：时间范围（如 昨天、2小时前）"},
            "start": {"type": "string", "description": "可选：起始时间（YYYY-MM-DD HH:MM 或时间戳）"},
            "end": {"type": "string", "description": "可选：结束时间（YYYY-MM-DD HH:MM 或时间戳）"},
            "hours": {"type": "number", "description": "可选：回看最近 N 小时内的记录"},
            "days": {"type": "number", "description": "可选：回看最近 N 天内的记录"},
            "images": {"type": "boolean", "description": "可选：kind=history 时是否附带查看该记录中的图片（最多2张，仅点名回合开放）"},
            "limit": {"type": "integer", "description": "返回条数上限（1..25）"},
            "card_id": {"type": "string", "description": "kind=skill 时的技能卡名"},
        },
        "required": ["kind"],
    },
}


def _log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        sys.stderr.write(f"[{ts}] [hakimi-core] {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Thread-Safe Shared EventBus for Control API SSE
# ---------------------------------------------------------------------------

class EventBus:
    """Bounded thread-safe fan-out queue for ``/api/core/events/stream`` (MAX_SSE=8)."""

    def __init__(self, *, max_subscribers: int = MAX_SSE_SUBSCRIBERS, max_queue: int = SSE_QUEUE_MAXSIZE) -> None:
        self._lock = threading.Lock()
        self._max_subs = max(1, int(max_subscribers))
        self._max_queue = max(8, int(max_queue))
        self._subs: Set[queue.Queue] = set()
        self._seq = 0

    def subscribe(self) -> Optional[queue.Queue]:
        with self._lock:
            if len(self._subs) >= self._max_subs:
                return None
            q: queue.Queue = queue.Queue(maxsize=self._max_queue)
            self._subs.add(q)
            return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subs.discard(q)

    def close(self) -> None:
        """Wake all active SSE subscribers immediately by pushing ``None`` sentinel."""
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass

    def publish(self, event_type: str, data: Dict[str, Any]) -> None:
        with self._lock:
            self._seq += 1
            payload = {
                "id": self._seq,
                "type": str(event_type or "event"),
                "ts": int(time.time()),
                "data": data,
            }
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    pass

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subs)


# ---------------------------------------------------------------------------
# Token Persistence (data/run/core.token, 0o600)
# ---------------------------------------------------------------------------

def ensure_core_token(token_path: str, *, explicit_token: str = "") -> str:
    """Resolve or generate the Control API Bearer token (atomic 0o600)."""
    tok = str(explicit_token or "").strip()
    if not tok and os.path.isfile(token_path):
        try:
            with open(token_path, "r", encoding="utf-8") as f:
                tok = f.read().strip()
        except OSError:
            tok = ""
    if not tok:
        tok = secrets.token_urlsafe(32)
    parent = os.path.dirname(os.path.abspath(token_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    _locks.atomic_write_text(token_path, tok + "\n", mode=0o600)
    return tok


# ---------------------------------------------------------------------------
# Embedded 1-Thread Control API (ThreadingHTTPServer on 127.0.0.1:9820)
# ---------------------------------------------------------------------------

class _ControlHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True


class _ControlHTTPError(Exception):
    def __init__(self, status_code: int, error: str) -> None:
        super().__init__(error)
        self.status_code = int(status_code)
        self.error = str(error)


def _reject_control_json_constant(tok: str) -> None:
    raise ValueError(f"invalid_json_constant:{tok}")


def _make_control_handler(daemon: "HakimiCoreDaemon", token: str):
    class ControlHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 25.0

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _check_auth(self) -> bool:
            auth = str(self.headers.get("Authorization") or "").strip()
            if not auth.lower().startswith("bearer "):
                return False
            supplied = auth[7:].strip()
            return bool(supplied and hmac.compare_digest(supplied, token))

        def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
            if code >= 400:
                self.close_connection = True
            raw = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self, *, max_bytes: int = 2 * 1024 * 1024) -> Dict[str, Any]:
            if self.headers.get("Transfer-Encoding") is not None:
                raise _ControlHTTPError(501, "transfer_encoding_unsupported")
            clen_all = self.headers.get_all("Content-Length") or []
            if len(clen_all) > 1:
                self.close_connection = True
                raise _ControlHTTPError(400, "duplicate_content_length")
            raw_clen = clen_all[0] if clen_all else None
            if raw_clen is None or str(raw_clen).strip() == "":
                return {}
            clen_s = str(raw_clen).strip()
            if not clen_s.isascii() or not clen_s.isdigit():
                raise _ControlHTTPError(400, "invalid_content_length")
            clen = int(clen_s)
            if clen == 0:
                return {}
            if clen > max_bytes:
                raise _ControlHTTPError(413, "payload_too_large")
            raw = self.rfile.read(clen)
            if len(raw) != clen:
                raise _ControlHTTPError(400, "incomplete_body")
            try:
                data = json.loads(
                    raw.decode("utf-8", errors="strict"),
                    parse_constant=_reject_control_json_constant,
                )
            except (UnicodeDecodeError, ValueError) as exc:
                raise _ControlHTTPError(400, f"invalid_json:{type(exc).__name__}")
            if not isinstance(data, dict):
                raise _ControlHTTPError(400, "json_object_required")
            return data

        def _run_coro(self, coro: Any, timeout: float = 15.0) -> Any:
            loop = daemon.loop
            if loop is None or not loop.is_running():
                raise RuntimeError("core_loop_not_running")
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
            return fut.result(timeout=timeout)

        def _handle_sse(self, release_api_sem: Optional[Any] = None) -> None:
            q = daemon.event_bus.subscribe()
            if q is None:
                return self._send_json(429, {"ok": False, "error": "too_many_sse_clients"})
            # EventBus bounds SSE streams to MAX_SSE_SUBSCRIBERS; release general API slot before streaming
            if callable(release_api_sem):
                release_api_sem()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            try:
                snap = daemon.get_status_snapshot()
                init_line = f"event: status\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"
                self.wfile.write(init_line.encode("utf-8"))
                self.wfile.flush()
                while not daemon.stopping:
                    try:
                        ev = q.get(timeout=SSE_PING_SECS)
                        if ev is None:
                            break
                        frame = (
                            f"id: {ev['id']}\n"
                            f"event: {ev['type']}\n"
                            f"data: {json.dumps(ev['data'], ensure_ascii=False)}\n\n"
                        )
                        self.wfile.write(frame.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                daemon.event_bus.unsubscribe(q)

        def _dispatch(self, method: str) -> None:
            api_sem = getattr(daemon, "_api_sem", None)
            sem_acquired = False
            if api_sem is not None:
                sem_acquired = bool(api_sem.acquire(blocking=False))
                if not sem_acquired:
                    self.close_connection = True
                    return self._send_json(503, {"ok": False, "error": "too_many_concurrent_requests"})

            def _release_once() -> None:
                nonlocal sem_acquired
                if sem_acquired and api_sem is not None:
                    sem_acquired = False
                    try:
                        api_sem.release()
                    except ValueError:
                        pass

            try:
                if not self._check_auth():
                    return self._send_json(401, {"ok": False, "error": "unauthorized"})
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                qs = urllib.parse.parse_qs(parsed.query)

                try:
                    if method == "GET" and path == "/api/core/status":
                        return self._send_json(200, {"ok": True, **daemon.get_status_snapshot()})

                    if method == "GET" and path == "/api/core/events/stream":
                        return self._handle_sse(release_api_sem=_release_once)

                    if method == "GET" and path == "/api/core/sessions":
                        rows = _store_sess.list_sessions(db_path=daemon.runtime_db_path)
                        return self._send_json(200, {"ok": True, "sessions": rows})

                    if path.startswith("/api/core/sessions/"):
                        ck = urllib.parse.unquote(path[len("/api/core/sessions/"):]).strip("/")
                        if not ck:
                            return self._send_json(400, {"ok": False, "error": "missing_chat_key"})
                        if method == "GET":
                            row = _store_sess.get_session(ck, db_path=daemon.runtime_db_path)
                            if row is None:
                                return self._send_json(404, {"ok": False, "error": "not_found"})
                            return self._send_json(200, {"ok": True, "session": row})
                        if method == "DELETE":
                            self._run_coro(daemon.reset_chat_session(ck), timeout=15.0)
                            return self._send_json(200, {"ok": True, "reset": True, "chat_key": ck})

                    if method == "POST" and path == "/api/core/send":
                        body = self._read_json()
                        res = self._run_coro(daemon.api_send_message(body), timeout=15.0)
                        return self._send_json(200, {"ok": bool(res.get("sent")), **res})

                    if method == "POST" and path == "/api/core/send-voice":
                        body = self._read_json(max_bytes=MAX_VOICE_API_BODY_BYTES)
                        res = self._run_coro(daemon.api_send_voice(body), timeout=23.0)
                        sc = int(res.get("status_code") or (200 if res.get("sent") else 502))
                        out = {k: v for k, v in res.items() if k != "status_code"}
                        return self._send_json(sc, {"ok": bool(res.get("sent")), **out})

                    if method == "POST" and path == "/api/core/reload":
                        res = self._run_coro(daemon.reload_config(), timeout=15.0)
                        return self._send_json(200, {"ok": True, **res})

                    if method == "POST" and path == "/api/core/shutdown":
                        daemon.request_shutdown("api_shutdown")
                        return self._send_json(200, {"ok": True, "stopping": True})

                    if method == "GET" and path == "/api/core/jobs":
                        st = (qs.get("status") or [""])[0]
                        jtype = (qs.get("job_type") or [""])[0]
                        lim = int((qs.get("limit") or ["100"])[0] or 100)
                        jobs = _store_jobs.list_jobs(
                            status=st, job_type=jtype, limit=lim, db_path=daemon.runtime_db_path
                        )
                        summary = _store_jobs.queue_stats(db_path=daemon.runtime_db_path)
                        return self._send_json(200, {"ok": True, "summary": summary, "jobs": jobs})

                    return self._send_json(404, {"ok": False, "error": "not_found"})
                except _ControlHTTPError as exc:
                    return self._send_json(exc.status_code, {"ok": False, "error": exc.error})
                except ValueError as exc:
                    return self._send_json(400, {"ok": False, "error": str(exc)})
                except concurrent.futures.TimeoutError:
                    return self._send_json(504, {"ok": False, "error": "core_operation_timeout"})
                except Exception as exc:
                    return self._send_json(
                        500, {"ok": False, "error": _san.sanitize_error_text(str(exc) or type(exc).__name__, 120)}
                    )
            finally:
                _release_once()

        def _is_mcp_path(self) -> bool:
            p = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
            return p == "/api/core/mcp"

        def _send_empty(self, code: int, extra_headers: Optional[Dict[str, str]] = None) -> None:
            if code >= 400:
                self.close_connection = True
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            for hk, hv in (extra_headers or {}).items():
                self.send_header(hk, hv)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()

        def _handle_mcp_post(self) -> None:
            mcp_sem = getattr(daemon, "_mcp_sem", None)
            sem_acquired = False
            if mcp_sem is not None:
                sem_acquired = bool(mcp_sem.acquire(blocking=False))
                if not sem_acquired:
                    self.close_connection = True
                    return self._send_json(503, {"error": "too_many_concurrent_mcp_requests"})
            try:
                try:
                    self.connection.settimeout(5.0)
                except Exception:
                    pass
                auth = str(self.headers.get("Authorization") or "").strip()
                supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                if not supplied:
                    return self._send_json(401, {"error": "unauthorized"})
                is_discovery = hmac.compare_digest(supplied, daemon._mcp_discovery_token)
                slot_id = ""
                with daemon._mcp_lock:
                    slot_items = list(daemon._slot_mcp_tokens.items())
                for tok_k, sid_v in slot_items:
                    if hmac.compare_digest(supplied, tok_k):
                        slot_id = sid_v
                        break
                if not is_discovery and not slot_id:
                    return self._send_json(401, {"error": "unauthorized"})

                if self.headers.get("Transfer-Encoding") is not None:
                    return self._send_json(411, {"error": "content_length_required"})
                clen_all = self.headers.get_all("Content-Length") or []
                if len(clen_all) > 1:
                    self.close_connection = True
                    return self._send_json(400, {"error": "duplicate_content_length"})
                raw_clen = clen_all[0] if clen_all else None
                clen_s = str(raw_clen or "").strip()
                if not clen_s or not clen_s.isascii() or not clen_s.isdigit():
                    return self._send_json(411, {"error": "content_length_required"})
                clen = int(clen_s)
                if clen <= 0:
                    return self._send_json(411, {"error": "content_length_required"})
                if clen > MAX_MCP_BODY_BYTES:
                    return self._send_json(413, {"error": "payload_too_large"})
                raw = self.rfile.read(clen)
                if len(raw) != clen:
                    return self._send_json(400, {"error": "incomplete_body"})
                try:
                    body = json.loads(
                        raw.decode("utf-8", errors="strict"),
                        parse_constant=_reject_control_json_constant,
                    )
                except (UnicodeDecodeError, ValueError):
                    return self._send_json(400, {"error": "invalid_json"})
                if not isinstance(body, dict):
                    return self._send_json(400, {"error": "json_object_required"})

                method = str(body.get("method") or "").strip()
                has_id = "id" in body and body.get("id") is not None
                rid = body.get("id")
                params = body.get("params") if isinstance(body.get("params"), dict) else {}

                if (not has_id) or method.startswith("notifications/"):
                    return self._send_empty(202)

                if method in ("initialize", "server/discover"):
                    pver = str(params.get("protocolVersion") or "2025-11-25").strip() or "2025-11-25"
                    return self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": rid,
                            "result": {
                                "protocolVersion": pver,
                                "capabilities": {"tools": {}},
                                "serverInfo": {
                                    "name": _acp_sandbox.MCP_RO_SERVER_NAME,
                                    "version": "1.0.0",
                                },
                            },
                        },
                    )

                if method == "ping":
                    return self._send_json(200, {"jsonrpc": "2.0", "id": rid, "result": {}})

                if method == "tools/list":
                    return self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": rid,
                            "result": {"tools": [_MCP_QQ_LOOKUP_TOOL_SPEC]},
                        },
                    )

                if method == "tools/call":
                    if not slot_id:
                        return self._send_json(
                            403,
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "error": {"code": -32001, "message": "discovery_token_cannot_call_tools"},
                            },
                        )
                    tname = str(params.get("name") or "").strip()
                    if tname != _acp_sandbox.MCP_RO_TOOL_NAME:
                        return self._send_json(
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "result": {
                                    "content": [{"type": "text", "text": "未知只读查询工具"}],
                                    "isError": True,
                                },
                            },
                        )
                    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
                    conv_sid = str(
                        meta.get("antigravity.google/conversation_id")
                        or meta.get("conversation_id")
                        or ""
                    ).strip()
                    if not conv_sid or not daemon.acp_pool.slot_owns_sid(slot_id, conv_sid):
                        return self._send_json(
                            403,
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "error": {"code": -32002, "message": "session_not_owned_by_slot"},
                            },
                        )

                    raw_args = params.get("arguments")
                    if isinstance(raw_args, str):
                        try:
                            raw_args = json.loads(raw_args) if raw_args.strip() else {}
                        except Exception:
                            raw_args = {}
                    if not isinstance(raw_args, dict):
                        raw_args = {}

                    tctx_ref: Optional[Dict[str, Any]] = None
                    initial_seen: Set[str] = set()
                    seen_copy: Set[str] = set()
                    loaded_copy: Set[str] = set()
                    req_kind = ""
                    req_fp = ""
                    short_circuit_dup = False
                    max_mcp_calls = _effective_mcp_max_calls()
                    with daemon._mcp_lock:
                        tctx = daemon._active_mcp_turns.get(conv_sid)
                        if not isinstance(tctx, dict) or (
                            tctx.get("slot_id") and tctx.get("slot_id") != slot_id
                        ):
                            tctx_snap = None
                        else:
                            tctx_ref = tctx
                            allow_mcp = bool(tctx.get("allow_mcp_lookup", False))
                            used_calls = int(tctx.get("calls", 0))
                            cur_seen = tctx.setdefault("seen_queries", set())
                            cur_inflight = tctx.setdefault("inflight_queries", set())
                            initial_seen = set(cur_seen)
                            seen_copy = set(initial_seen)
                            loaded_copy = set(tctx.setdefault("loaded_skills", set()))
                            tctx_snap = {
                                "allow_mcp_lookup": allow_mcp,
                                "used_calls": used_calls,
                                "chat_key": str(tctx.get("chat_key") or ""),
                                "is_group": bool(tctx.get("is_group")),
                                "group_id": str(tctx.get("group_id") or ""),
                                "user_id": str(tctx.get("user_id") or ""),
                                "actor_role": str(tctx.get("actor_role") or "member"),
                                "is_global_admin": bool(tctx.get("is_global_admin")),
                                "is_admin_dm": bool(tctx.get("is_admin_dm")),
                                "bot_qq_id": str(tctx.get("bot_qq_id") or ""),
                                "peer_uids": list(tctx.get("peer_uids") or ()),
                                "allowed_caps": set(tctx.get("allowed_caps") or ()),
                                "enabled_plugins": dict(tctx.get("enabled_plugins") or {}),
                                "plugin_settings": dict(tctx.get("plugin_settings") or {}),
                            }
                            if allow_mcp and used_calls < max_mcp_calls:
                                req_kind, req_fp = _qq_lookup.compute_mcp_lookup_fingerprint(
                                    raw_args,
                                    allow_images=bool(tctx_snap.get("allow_mcp_images", False)),
                                )
                                if req_fp and (req_fp in cur_seen or req_fp in cur_inflight):
                                    short_circuit_dup = True
                                    dup_skips = int(tctx.get("dup_skips", 0))
                                    if dup_skips < MAX_MCP_DUP_SKIPS:
                                        tctx["dup_skips"] = dup_skips + 1
                                    else:
                                        tctx["calls"] = used_calls + 1
                                else:
                                    tctx["calls"] = used_calls + 1
                                    if req_fp:
                                        cur_inflight.add(req_fp)

                    if tctx_snap is None:
                        return self._send_json(
                            403,
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "error": {"code": -32003, "message": "no_active_turn_for_session"},
                            },
                        )
                    if not tctx_snap["allow_mcp_lookup"]:
                        return self._send_json(
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "result": {
                                    "content": [
                                        {
                                            "type": "text",
                                            "text": "本轮模式（如潜水轮）禁止调用 qq_lookup，请直接回复或输出 <silent/>。",
                                        }
                                    ],
                                    "isError": True,
                                },
                            },
                        )
                    if tctx_snap["used_calls"] >= max_mcp_calls:
                        return self._send_json(
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "result": {
                                    "content": [
                                        {
                                            "type": "text",
                                            "text": f"本轮 qq_lookup 查询次数已达上限（{max_mcp_calls}次），请直接基于已有上下文作答。",
                                        }
                                    ],
                                    "isError": True,
                                },
                            },
                        )

                    safe_kind = str(req_kind or raw_args.get("kind") or "").replace("\r", " ").replace("\n", " ").strip()[:24]
                    if short_circuit_dup:
                        dup_res = _qq_lookup.format_mcp_duplicate_response(req_kind)
                        _log(
                            f"mcp qq_lookup chat={tctx_snap['chat_key']} kind={safe_kind} "
                            f"matched=0 dup=True refunded=False elapsed_ms=0.0"
                        )
                        return self._send_json(
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "result": {
                                    "content": [{"type": "text", "text": str(dup_res.get("text") or "")}],
                                    "isError": False,
                                },
                            },
                        )

                    # Execute scoped SQLite/sticker lookup OUTSIDE _mcp_lock so sibling chats never block!
                    mcp_lk_kw: Dict[str, Any] = dict(
                        chat_key=tctx_snap["chat_key"],
                        is_group=tctx_snap["is_group"],
                        group_id=tctx_snap["group_id"],
                        user_id=tctx_snap["user_id"],
                        actor_role=tctx_snap["actor_role"],
                        is_global_admin=tctx_snap["is_global_admin"],
                        is_admin_dm=tctx_snap["is_admin_dm"],
                        bot_qq_id=tctx_snap["bot_qq_id"],
                        peer_uids=tctx_snap["peer_uids"],
                        allowed_caps=tctx_snap["allowed_caps"],
                        enabled_plugins=tctx_snap["enabled_plugins"],
                        plugin_settings=tctx_snap["plugin_settings"],
                        runtime_db_path=daemon.runtime_db_path,
                        mem_db_path=daemon.mem_db_path,
                    )
                    try:
                        lk_params = inspect.signature(_qq_lookup.execute_mcp_qq_lookup).parameters
                        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in lk_params.values())
                        if has_var_kw or "seen_queries" in lk_params:
                            mcp_lk_kw["seen_queries"] = seen_copy
                        if has_var_kw or "loaded_skills" in lk_params:
                            mcp_lk_kw["loaded_skills"] = loaded_copy
                        if has_var_kw or "allow_images" in lk_params:
                            mcp_lk_kw["allow_images"] = bool(tctx_snap.get("allow_mcp_images", False))
                        if has_var_kw or "napcat_http" in lk_params:
                            mcp_lk_kw["napcat_http"] = daemon.napcat_http
                        if has_var_kw or "media_helper" in lk_params:
                            mcp_lk_kw["media_helper"] = daemon.media_helper
                        if has_var_kw or "event_loop" in lk_params:
                            mcp_lk_kw["event_loop"] = daemon.loop
                    except (TypeError, ValueError):
                        pass
                    t_mcp_call = time.perf_counter()
                    try:
                        res = _qq_lookup.execute_mcp_qq_lookup(raw_args, **mcp_lk_kw)
                    except Exception:
                        with daemon._mcp_lock:
                            cur_tctx = daemon._active_mcp_turns.get(conv_sid)
                            if cur_tctx is tctx_ref:
                                if req_fp:
                                    cur_tctx.setdefault("inflight_queries", set()).discard(req_fp)
                                cur_tctx["calls"] = max(0, int(cur_tctx.get("calls", 0)) - 1)
                        raise
                    mcp_elapsed_ms = (time.perf_counter() - t_mcp_call) * 1000.0
                    is_dup_call = bool(res.get("duplicate"))
                    matched_cnt = res.get("matched_count")
                    refunded = False
                    with daemon._mcp_lock:
                        cur_tctx = daemon._active_mcp_turns.get(conv_sid)
                        if cur_tctx is tctx_ref:
                            if req_fp:
                                cur_tctx.setdefault("inflight_queries", set()).discard(req_fp)
                            cur_seen = cur_tctx.setdefault("seen_queries", set())
                            cur_loaded = cur_tctx.setdefault("loaded_skills", set())
                            if is_dup_call:
                                dup_skips = int(cur_tctx.get("dup_skips", 0))
                                if dup_skips < MAX_MCP_DUP_SKIPS:
                                    cur_tctx["calls"] = max(0, int(cur_tctx.get("calls", 0)) - 1)
                                    cur_tctx["dup_skips"] = dup_skips + 1
                            else:
                                cur_seen.update(seen_copy - initial_seen)
                                cur_loaded.update(loaded_copy)
                                if (
                                    not res.get("is_error")
                                    and not res.get("no_refund")
                                    and matched_cnt is not None
                                    and int(matched_cnt) == 0
                                ):
                                    refunds = int(cur_tctx.get("refunds", 0))
                                    if refunds < MAX_MCP_ZERO_HIT_REFUNDS:
                                        cur_tctx["calls"] = max(0, int(cur_tctx.get("calls", 0)) - 1)
                                        cur_tctx["refunds"] = refunds + 1
                                        refunded = True
                    _log(
                        f"mcp qq_lookup chat={tctx_snap['chat_key']} kind={safe_kind} "
                        f"matched={matched_cnt} dup={is_dup_call} refunded={refunded} elapsed_ms={mcp_elapsed_ms:.1f}"
                    )
                    mcp_images = [
                        blk
                        for blk in (res.get("images") or ())
                        if isinstance(blk, dict) and blk.get("type") == "image" and blk.get("data")
                    ][:2]
                    if tctx_snap["is_admin_dm"]:
                        new_taints = list(res.get("taint_reasons") or [])
                        if mcp_images and "mcp_lookup_image" not in new_taints:
                            new_taints.append("mcp_lookup_image")
                        if res.get("has_taint") and not new_taints:
                            new_taints = ["mcp_qq_lookup"]
                        if new_taints:
                            with daemon._mcp_lock:
                                daemon._runtime_taint.setdefault(conv_sid, set()).update(new_taints)
                                daemon._admin_allow_all_sids.discard(conv_sid)
                            try:
                                _store_sess.set_untrusted_taint(
                                    tctx_snap["chat_key"],
                                    new_taints,
                                    db_path=daemon.runtime_db_path,
                                )
                            except Exception:
                                pass
                    content_blocks: List[Dict[str, Any]] = [{"type": "text", "text": str(res.get("text") or "")}]
                    content_blocks.extend(mcp_images)
                    return self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": rid,
                            "result": {
                                "content": content_blocks,
                                "isError": bool(res.get("is_error")),
                            },
                        },
                    )

                return self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32601, "message": "Method not found"},
                    },
                )
            except Exception as exc:
                return self._send_json(
                    500,
                    {"error": _san.sanitize_error_text(str(exc) or type(exc).__name__, 120)},
                )
            finally:
                if sem_acquired and mcp_sem is not None:
                    try:
                        mcp_sem.release()
                    except ValueError:
                        pass

        def do_GET(self) -> None:
            if self._is_mcp_path():
                return self._send_empty(405, {"Allow": "POST"})
            self._dispatch("GET")

        def do_POST(self) -> None:
            if self._is_mcp_path():
                return self._handle_mcp_post()
            self._dispatch("POST")

        def do_DELETE(self) -> None:
            if self._is_mcp_path():
                return self._send_empty(405, {"Allow": "POST"})
            self._dispatch("DELETE")

    return ControlHandler


# ---------------------------------------------------------------------------
# HakimiCoreDaemon
# ---------------------------------------------------------------------------

class HakimiCoreDaemon:
    """Native Architecture B core daemon."""

    def __init__(
        self,
        *,
        project_dir: str = _env.PROJECT_DIR,
        runtime_db_path: Optional[str] = None,
        mem_db_path: Optional[str] = None,
        api_host: str = "127.0.0.1",
        api_port: Optional[int] = None,
        api_token: str = "",
        napcat_ws_url: str = "",
        napcat_http_url: str = "",
        napcat_token: str = "",
        agy_bin: str = "",
        gemini_dir: str = "",
        enable_ws: bool = True,
        enable_control_api: bool = True,
    ) -> None:
        self.project_dir = os.path.abspath(os.path.expanduser(project_dir))
        self.data_dir = os.path.join(self.project_dir, "data")
        self.run_dir = os.path.join(self.data_dir, "run")
        os.makedirs(self.run_dir, exist_ok=True)

        # st_mtime_ns + st_size cached bot.env loader (zero hot-path disk reads per message)
        self._env_path = os.path.join(self.project_dir, "bot.env")
        self._env_cache_lock = threading.Lock()
        self._env_cache_sig: Optional[Tuple[int, int]] = None
        self._env_cache_fn: Any = None
        self._env_cache_data: Dict[str, str] = {}
        self._env_cache_loaded = False
        env = self._get_env()
        self.runtime_db_path = runtime_db_path or _rdb.resolve_db_path()
        self.mem_db_path = mem_db_path or _mem_db.resolve_db_path()
        self._identity_seen: Dict[str, str] = {}
        self.api_host = api_host
        self.api_port = (
            int(api_port)
            if api_port is not None
            else int(env.get("CORE_API_PORT") or os.environ.get("CORE_API_PORT") or DEFAULT_CORE_API_PORT)
        )
        self.token_path = os.path.join(self.run_dir, "core.token")
        self.lock_path = os.path.join(self.run_dir, "core.lock")
        self.stop_file = os.path.join(self.run_dir, "core.stop")
        self.api_token = ensure_core_token(
            self.token_path,
            explicit_token=api_token or env.get("CORE_API_TOKEN") or os.environ.get("CORE_API_TOKEN", ""),
        )
        self.enable_ws = bool(enable_ws)
        self.enable_control_api = bool(enable_control_api)

        self.bot_qq_id = str(env.get("BOT_QQ_ID") or os.environ.get("BOT_QQ_ID") or "").strip()
        self.chat_cwd = os.path.join(self.project_dir, "chat-sandbox")
        self.admin_cwd = os.path.join(self.project_dir, "workspace")
        self.agy_bin = agy_bin or _env.resolve_agy_bin(env=env)
        explicit_gdir = str(gemini_dir or "").strip()
        self.chat_gemini_dir = (
            _env.sanitize_chat_gemini_dir(explicit_gdir, env=env)
            if explicit_gdir
            else _env.resolve_chat_gemini_dir(env=env)
        )
        admin_cand = (
            f"{self.chat_gemini_dir}-admin"
            if explicit_gdir
            else _env.resolve_admin_gemini_dir(env=env)
        )
        self.admin_gemini_dir = _env.ensure_distinct_admin_gemini_dir(admin_cand, self.chat_gemini_dir)
        self.gemini_dir = self.chat_gemini_dir

        self.napcat_http = _onebot.NapCatHTTPClient(
            base_url=(
                napcat_http_url
                or env.get("NAPCAT_HTTP_URL")
                or env.get("NAPCAT_API_URL")
                or "http://127.0.0.1:3000"
            ),
            token=napcat_token if napcat_token else env.get("NAPCAT_TOKEN", ""),
        )
        self.ws_client = _onebot.NapCatWSClient(
            ws_url=napcat_ws_url or env.get("NAPCAT_WS_URL", "ws://127.0.0.1:3001"),
            token=napcat_token if napcat_token else env.get("NAPCAT_TOKEN", ""),
            on_event=self.handle_onebot_event,
            on_connect=self._on_ws_connect,
            on_disconnect=self._on_ws_disconnect,
            bot_qq_id=self.bot_qq_id,
            get_bot_qq_id=lambda: self.bot_qq_id,
            is_admin_sender=self._is_admin_sender,
        )
        self.bot_msg_ids = _qq_actions_eng.BotMsgIdRing(maxlen=512)
        self.actions = _qq_actions_eng.OutboundActionEngine(
            self.napcat_http,
            bot_qq_id=self.bot_qq_id,
            bot_msg_ids=self.bot_msg_ids,
            runtime_db_path=self.runtime_db_path,
            project_dir=self.project_dir,
        )
        self.coordinator = _qq_sched.ChatTurnCoordinator()
        self.media_helper = _media_helper.MediaHelperClient(project_dir=self.project_dir)
        self.plugin_host = _plugin_host.PluginHostClient(project_dir=self.project_dir)
        self._mcp_sem = threading.BoundedSemaphore(MAX_MCP_CONCURRENT)
        self._mcp_lock = threading.Lock()
        # group_id -> timestamps of ambient turns that actually looked something up (hourly cap)
        self._ambient_lookup_log: Dict[str, List[float]] = {}
        self._mcp_discovery_token = secrets.token_urlsafe(24)
        self._slot_mcp_tokens: Dict[str, str] = {}
        self._slot_id_to_token: Dict[str, str] = {}
        self._active_mcp_turns: Dict[str, Dict[str, Any]] = {}
        self._slot_seq = 0
        is_cb_backend = _env.is_codebuddy_backend(bin_path=self.agy_bin, env=env)
        default_sessions_per_proc = "1" if is_cb_backend else "5"
        self.acp_pool = _acp_pool.ACPSessionPool(
            chat_cwd=self.chat_cwd,
            admin_cwd=self.admin_cwd,
            agy_bin=self.agy_bin,
            chat_agent="hajimi-chat",
            gemini_dir="",
            chat_gemini_dir=self.chat_gemini_dir,
            admin_gemini_dir=self.admin_gemini_dir,
            max_sessions_per_proc=int(env.get("ACP_SESSIONS_PER_PROC", default_sessions_per_proc) or default_sessions_per_proc),
            runtime_db_path=self.runtime_db_path,
            on_admin_permission=self._handle_admin_permission,
            on_privileged_taint=self._on_privileged_taint,
            slot_mcp_factory=self._mint_slot_mcp_spec,
            on_slot_stopped=self._revoke_slot_mcp_token,
        )

        self.event_bus = EventBus()
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_ev: Optional[asyncio.Event] = None
        self._stopping = False
        self._started_at = time.time()
        self._napcat_online: Optional[bool] = None
        self._last_online_alert_ts = 0.0
        self._status_fail_streak = 0
        self._ws_disconnected_since: Optional[float] = None
        self._offline_alert_active = False
        self._offline_since: Optional[float] = None
        self._offline_reason: str = ""
        self._pending_join_users: Dict[str, List[str]] = {}
        self._join_batch_tasks: Dict[str, asyncio.Task] = {}
        # P1.5 per-group non-@ (followup / ambient) batching timers
        self._non_at_timers: Dict[str, asyncio.Task] = {}
        self._non_at_pending: Dict[str, Dict[str, Any]] = {}
        self._http_server: Optional[_ControlHTTPServer] = None
        self._http_thread: Optional[threading.Thread] = None
        self._status_lock = threading.Lock()
        self._cached_sched_stats: Dict[str, Any] = {"busy_chats": [], "queued_counts": {}, "active_tasks": 0}
        self._cached_pool_stats: Dict[str, Any] = {"chat_procs": [], "admin_proc": None, "active_chats": 0}

        # Interactive admin DM permission approval (when ADMIN_DM_TURBO=0 or session is tainted)
        self._pending_perm_futures: Dict[str, Tuple[asyncio.Future, List[Dict[str, Any]]]] = {}
        self._perm_locks: Dict[str, asyncio.Lock] = {}
        self._admin_allow_all_sids: Set[str] = set()
        self._sid_to_chat_key: Dict[str, str] = {}
        self._runtime_taint: Dict[str, Set[str]] = {}
        self._turn_allow_local_tools: Dict[str, bool] = {}
        self._envelope_miss_streaks: Dict[str, int] = {}
        # Per-chat incremental history watermark: chat_key -> (sid, last_ts, last_msg_id)
        self._session_history_watermarks: Dict[str, Tuple[str, float, str]] = {}
        # Per-chat seen context image message IDs: chat_key -> (sid, bounded set of message_ids)
        self._session_seen_image_mids: Dict[str, Tuple[str, Set[str]]] = {}
        # Per-chat seen group member map entries: chat_key -> (sid, bounded set of "uid:name")
        self._session_seen_members: Dict[str, Tuple[str, Set[str]]] = {}
        # Per-chat bot-sent message IDs in current session (Section 4.3): chat_key -> (sid, bounded list)
        self._session_turn_sent_mids: Dict[str, Tuple[str, List[str]]] = {}
        # Per-chat expanded merged-forward message IDs in current session (Section 4.5): chat_key -> (sid, set)
        self._session_seen_forward_mids: Dict[str, Tuple[str, Set[str]]] = {}
        # Per-chat one-shot seam rollover deferral marker (Section 7.4): chat_key -> deferred session_generation
        self._rollover_deferred_gen: Dict[str, int] = {}
        # Per-chat one-shot initial rollover trigger marker (Section 7.4): chat_key -> triggered session_generation
        self._rollover_triggered_gen: Dict[str, int] = {}
        # Per-chat last idle summary refresh epoch (Section 7.4): chat_key -> epoch secs
        self._last_idle_summary_refresh: Dict[str, float] = {}
        # Per-chat latest context_used tokens: chat_key -> (sid, context_used)
        self._last_context_used: Dict[str, Tuple[str, int]] = {}
        # Per-chat consecutive ambient <silent/> streak for 1/3 turn weighting
        self._silent_turn_streaks: Dict[str, int] = {}
        self._turn_tasks: Set[asyncio.Task] = set()
        # Isolated archival thread pool (prevents 95% ignored chatter from starving default asyncio pool)
        self._archive_executor: concurrent.futures.ThreadPoolExecutor = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="hakimi-archive"
        )
        self._archive_executor_closed = False
        self._archive_futures: Dict[str, List[concurrent.futures.Future]] = {}
        # Control API (:9820) bounded concurrency guard
        self._api_sem = threading.BoundedSemaphore(MAX_CONTROL_API_CONCURRENT)

    def _get_env(self, *, force: bool = False) -> Dict[str, str]:
        """Load ``bot.env`` cached by ``(st_mtime_ns, st_size)`` merged with external ``os.environ`` overrides."""
        parse_fn = _env.parse_file
        try:
            st = os.stat(self._env_path)
            sig: Optional[Tuple[int, int]] = (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            sig = None
        with self._env_cache_lock:
            if (
                (not force)
                and self._env_cache_loaded
                and self._env_cache_fn is parse_fn
                and self._env_cache_sig == sig
            ):
                return _env.overlay_external_env(self._env_cache_data)
        parsed = parse_fn(self._env_path)
        data = dict(parsed) if isinstance(parsed, dict) else {}
        with self._env_cache_lock:
            self._env_cache_sig = sig
            self._env_cache_fn = parse_fn
            self._env_cache_data = dict(data)
            self._env_cache_loaded = True
        return _env.overlay_external_env(data)

    def _invalidate_env_cache(self) -> None:
        with self._env_cache_lock:
            self._env_cache_loaded = False
            self._env_cache_sig = None

    def _is_admin_sender(self, user_id: str) -> bool:
        uid = str(user_id or "").strip()
        if not uid:
            return False
        env = self._get_env()
        return uid in set(_env.split_csv(env.get("ADMIN_QQ_IDS", "")))

    @staticmethod
    def _is_sticker_vision_on() -> bool:
        return bool(
            _plugins.is_enabled("multimodal_vision")
            and _plugins.get_setting("multimodal_vision", "sticker_vision", True)
        )

    def _run_in_archive_pool(self, fn: Any, *args: Any) -> asyncio.Future:
        loop = asyncio.get_running_loop()
        if self._archive_executor_closed:
            return asyncio.ensure_future(asyncio.to_thread(fn, *args))
        try:
            return loop.run_in_executor(self._archive_executor, fn, *args)
        except RuntimeError:
            return asyncio.ensure_future(asyncio.to_thread(fn, *args))

    def _schedule_archive_fire_and_forget(self, chat_key: str, fn: Any) -> None:
        """Schedule low-priority chatter DB archival on ``_archive_executor`` without binding to an event loop."""
        if self._archive_executor_closed:
            return
        # Prune done futures and enforce backpressure cap against floods
        total_pending = 0
        for ck_k in list(self._archive_futures.keys()):
            alive = [f for f in self._archive_futures[ck_k] if not f.done()]
            if alive:
                self._archive_futures[ck_k] = alive
                total_pending += len(alive)
            else:
                self._archive_futures.pop(ck_k, None)
        chat_pending = self._archive_futures.get(chat_key, [])
        if len(chat_pending) >= 128 or total_pending >= 512:
            return
        try:
            fut = self._archive_executor.submit(fn)
        except RuntimeError:
            return
        self._archive_futures.setdefault(chat_key, []).append(fut)

    async def _flush_chat_archives(self, chat_key: str, *, timeout: float = 2.0) -> None:
        """Ensure pending background chatter writes for ``chat_key`` commit before delta history reads."""
        futs = [f for f in self._archive_futures.pop(chat_key, ()) if not f.done()]
        if not futs:
            return
        try:
            await asyncio.to_thread(concurrent.futures.wait, futs, timeout=timeout)
        except Exception:
            pass

    def _shutdown_archive_executor(self) -> None:
        if not self._archive_executor_closed:
            self._archive_executor_closed = True
            try:
                self._archive_executor.shutdown(wait=True)
            except Exception:
                pass

    async def stop(self) -> None:
        """Gracefully stop background tasks and cleanly shut down the archival thread pool."""
        self.request_shutdown("stop")
        all_futs = [f for flist in self._archive_futures.values() for f in flist if not f.done()]
        self._archive_futures.clear()
        if all_futs:
            try:
                await asyncio.to_thread(concurrent.futures.wait, all_futs, timeout=2.0)
            except Exception:
                pass
        await asyncio.to_thread(self._shutdown_archive_executor)

    def _is_shutting_down(self) -> bool:
        return bool(self._stopping or (self._stop_ev is not None and self._stop_ev.is_set()))

    @property
    def stopping(self) -> bool:
        return self._stopping

    def request_shutdown(self, reason: str = "signal") -> None:
        self._stopping = True
        _log(f"shutdown requested ({reason})")
        if self.loop is not None and self._stop_ev is not None:
            try:
                self.loop.call_soon_threadsafe(self._stop_ev.set)
            except Exception:
                pass

    def _mcp_connect_host(self) -> str:
        h = str(self.api_host or "127.0.0.1").strip()
        if h in ("", "0.0.0.0"):
            return "127.0.0.1"
        if h in ("::", "::1", "[::]", "[::1]"):
            return "[::1]"
        return h

    def _ambient_lookup_allowed(self, group_id: str, env: Optional[Dict[str, str]] = None) -> bool:
        """Ambient (闲聊) turns may look things up too; AMBIENT_LOOKUP_MAX_PER_HOUR per group, 0 = no limit."""
        src = env if isinstance(env, dict) else self._get_env()
        if not _env.coerce_bool(src.get("AMBIENT_LOOKUP_ENABLED", "1"), True):
            return False
        try:
            cap = int(str(src.get("AMBIENT_LOOKUP_MAX_PER_HOUR", "0") or "0").strip())
        except ValueError:
            cap = 0
        if cap <= 0:
            return True
        now = time.time()
        log = getattr(self, "_ambient_lookup_log", None)
        if log is None:
            log = self._ambient_lookup_log = {}
        recent = [t for t in log.get(str(group_id), []) if now - t < 3600.0]
        log[str(group_id)] = recent
        return len(recent) < cap

    def _note_ambient_lookup(self, group_id: str) -> None:
        log = getattr(self, "_ambient_lookup_log", None)
        if log is None:
            log = self._ambient_lookup_log = {}
        log.setdefault(str(group_id), []).append(time.time())

    def _is_mcp_pull_enabled(self, env: Optional[Dict[str, str]] = None) -> bool:
        if not self.enable_control_api or self._http_server is None or self.api_port <= 0:
            return False
        src = env if isinstance(env, dict) else self._get_env()
        mode = str(src.get("BOT_PROMPT_MODE") or os.environ.get("BOT_PROMPT_MODE") or "v4").strip().lower() or "v4"
        if mode != "v4":
            return False
        raw = src.get("BOT_MCP_PULL_ENABLED")
        if raw is None or str(raw).strip() == "":
            raw = os.environ.get("BOT_MCP_PULL_ENABLED", "1")
        return _env.coerce_bool(raw, True)

    def _mint_slot_mcp_spec(self, privileged: bool) -> Tuple[str, List[Dict[str, Any]]]:
        with self._mcp_lock:
            self._slot_seq += 1
            slot_id = f"{'adm' if privileged else 'chat'}_{self._slot_seq}"
        if not self._is_mcp_pull_enabled():
            return slot_id, []
        tok = secrets.token_urlsafe(24)
        with self._mcp_lock:
            self._slot_mcp_tokens[tok] = slot_id
            self._slot_id_to_token[slot_id] = tok
        url = f"http://{self._mcp_connect_host()}:{self.api_port}/api/core/mcp"
        spec = [
            {
                "type": "http",
                "name": _acp_sandbox.MCP_RO_SERVER_NAME,
                "url": url,
                "headers": [{"name": "Authorization", "value": f"Bearer {tok}"}],
            }
        ]
        return slot_id, spec

    def _revoke_slot_mcp_token(self, slot_id: str) -> None:
        clean_id = str(slot_id or "").strip()
        if not clean_id:
            return
        with self._mcp_lock:
            tok = self._slot_id_to_token.pop(clean_id, "")
            if tok:
                self._slot_mcp_tokens.pop(tok, None)

    def _write_or_clean_sandbox_mcp_config(self) -> None:
        agents_dir = os.path.join(self.chat_cwd, ".agents")
        cfg_path = os.path.join(agents_dir, "mcp_config.json")
        if not self._is_mcp_pull_enabled():
            try:
                if os.path.lexists(cfg_path):
                    os.unlink(cfg_path)
            except OSError:
                pass
            return
        os.makedirs(agents_dir, exist_ok=True)
        url = f"http://{self._mcp_connect_host()}:{self.api_port}/api/core/mcp"
        payload = {
            "mcpServers": {
                _acp_sandbox.MCP_RO_SERVER_NAME: {
                    "type": "http",
                    "url": url,
                    "headers": {
                        "Authorization": f"Bearer {self._mcp_discovery_token}",
                    },
                }
            }
        }
        try:
            _locks.atomic_write_text(
                cfg_path,
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                mode=0o600,
            )
        except Exception as exc:
            _log(f"mcp_config write warning: {_san.sanitize_error_text(exc)}")

    def _sync_sandbox_files(self) -> None:
        os.makedirs(self.chat_cwd, exist_ok=True)
        os.makedirs(self.admin_cwd, exist_ok=True)
        _acp_sandbox.ensure_chat_agent_file(self.chat_cwd)
        if _sandbox_sync is not None:
            try:
                _sandbox_sync.sync_chat_sandbox(
                    self.project_dir, include_follow_repeat=False, builtins_only=True
                )
            except TypeError:
                try:
                    _sandbox_sync.sync_chat_sandbox(self.project_dir, include_follow_repeat=False)
                except Exception as exc:
                    _log(f"sandbox_sync warning: {_san.sanitize_error_text(exc)}")
            except Exception as exc:
                _log(f"sandbox_sync warning: {_san.sanitize_error_text(exc)}")
        self._write_or_clean_sandbox_mcp_config()

    def start_control_api(self) -> int:
        handler_cls = _make_control_handler(self, self.api_token)
        srv = _ControlHTTPServer((self.api_host, self.api_port), handler_cls)
        self._http_server = srv
        actual_port = int(srv.server_address[1])
        self.api_port = actual_port
        self._write_or_clean_sandbox_mcp_config()
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, name="hakimi-core-api", daemon=True)
        t.start()
        self._http_thread = t
        _log(f"control API listening on http://{self.api_host}:{actual_port}")
        return actual_port

    def stop_control_api(self) -> None:
        srv = self._http_server
        self._http_server = None
        self._write_or_clean_sandbox_mcp_config()
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass

    def _prune_idle_chat_maps(self, max_entries: int = 512) -> None:
        """Bound per-chat/per-sid in-memory maps against unbounded growth (SYS-M10)."""
        if len(self._perm_locks) > max_entries:
            for k, lk in list(self._perm_locks.items()):
                if not lk.locked() and k not in self._pending_perm_futures:
                    self._perm_locks.pop(k, None)
                    if len(self._perm_locks) <= max_entries:
                        break
        if len(self._sid_to_chat_key) > max_entries:
            excess = len(self._sid_to_chat_key) - max_entries
            evicted_sids = list(self._sid_to_chat_key.keys())[:excess]
            for s in evicted_sids:
                self._sid_to_chat_key.pop(s, None)
                self._turn_allow_local_tools.pop(s, None)
            with self._mcp_lock:
                for s in evicted_sids:
                    self._runtime_taint.pop(s, None)
                    self._admin_allow_all_sids.discard(s)
        with self._mcp_lock:
            if len(self._runtime_taint) > max_entries:
                excess = len(self._runtime_taint) - max_entries
                for s in list(self._runtime_taint.keys())[:excess]:
                    if s not in self._sid_to_chat_key:
                        self._runtime_taint.pop(s, None)
        if len(self._turn_allow_local_tools) > max_entries:
            excess = len(self._turn_allow_local_tools) - max_entries
            for s in list(self._turn_allow_local_tools.keys())[:excess]:
                if s not in self._sid_to_chat_key:
                    self._turn_allow_local_tools.pop(s, None)
        for m in (
            self._envelope_miss_streaks,
            self._session_history_watermarks,
            self._session_seen_image_mids,
            self._session_seen_members,
            self._session_turn_sent_mids,
            self._session_seen_forward_mids,
            self._rollover_deferred_gen,
            self._rollover_triggered_gen,
            self._last_idle_summary_refresh,
            self._last_context_used,
            self._silent_turn_streaks,
        ):
            if len(m) > max_entries:
                excess = len(m) - max_entries
                for k in list(m.keys())[:excess]:
                    m.pop(k, None)

    def _refresh_loop_status_cache(self) -> None:
        """Refresh thread-safe status caches from the event loop thread."""
        try:
            sched = self.coordinator.stats()
        except Exception:
            sched = None
        try:
            pool = self.acp_pool.active_stats()
        except Exception:
            pool = None
        with self._status_lock:
            if sched is not None:
                self._cached_sched_stats = sched
            if pool is not None:
                self._cached_pool_stats = pool

    def _safe_pool_stats(self) -> Dict[str, Any]:
        for _ in range(3):
            try:
                stats = self.acp_pool.active_stats()
                with self._status_lock:
                    self._cached_pool_stats = stats
                return stats
            except RuntimeError:
                continue
            except Exception:
                break
        with self._status_lock:
            return dict(self._cached_pool_stats)

    def get_status_snapshot(self) -> Dict[str, Any]:
        try:
            sched_stats = self.coordinator.stats()
            with self._status_lock:
                self._cached_sched_stats = sched_stats
        except Exception:
            with self._status_lock:
                sched_stats = dict(self._cached_sched_stats)
        pool_stats = self._safe_pool_stats()
        try:
            wj_stats = _store_jobs.queue_stats(db_path=self.runtime_db_path)
        except Exception:
            wj_stats = {"pending": 0, "running": 0, "done": 0, "failed": 0}
        env_snap = self._get_env()
        rollover_turns = _env.env_int("ROLLOVER_TURNS", ROLLOVER_TURN_THRESHOLD, min_val=1, env=env_snap)
        rollover_ctx = _env.env_int("ROLLOVER_CTX", 40000, min_val=0, env=env_snap)
        rollover_force_turns = _env.env_int("ROLLOVER_FORCE_TURNS", 40, min_val=1, env=env_snap)
        rollover_force_ctx = _env.env_int("ROLLOVER_FORCE_CTX", 55000, min_val=0, env=env_snap)
        rollover_idle_secs = _env.env_int("ROLLOVER_IDLE_SECS", 3600, min_val=0, env=env_snap)
        rollover_summary_max_chars = _env.env_int("ROLLOVER_SUMMARY_MAX_CHARS", 1000, min_val=200, env=env_snap)
        sessions_runtime: List[Dict[str, Any]] = []
        try:
            raw_sessions = _store_sess.list_sessions(limit=50, db_path=self.runtime_db_path)
            for s in raw_sessions:
                ck = str(s.get("chat_key") or "")
                turns = int(s.get("turns_since_rollover") or 0)
                sid = str(s.get("active_agy_sid") or "")
                ctx_entry = self._last_context_used.get(ck)
                ctx_used = int(ctx_entry[1]) if (ctx_entry and ctx_entry[0] == sid) else 0
                pend_sum = str(s.get("pending_summary") or "")
                sessions_runtime.append({
                    "chat_key": ck,
                    "active_agy_sid": sid,
                    "turns_since_rollover": turns,
                    "turns_remaining": max(0, rollover_turns - turns),
                    "context_used": ctx_used,
                    "context_pct": round((ctx_used * 100.0 / rollover_ctx), 1) if rollover_ctx > 0 else 0.0,
                    "rollover_due": bool(s.get("rollover_due")),
                    "session_generation": int(s.get("session_generation") or 1),
                    "pending_summary_chars": len(pend_sum),
                    "summary_cutoff_ts": int(s.get("summary_cutoff_ts") or 0),
                    "last_active_ts": int(s.get("last_active_ts") or 0),
                    "updated_at": int(s.get("updated_at") or 0),
                })
        except Exception:
            sessions_runtime = []
        try:
            counters_today = _store_tokens.get_daily_counters(db_path=self.runtime_db_path)
        except Exception:
            counters_today = {}
        with self._status_lock:
            return {
                "engine": "native",
                "pid": os.getpid(),
                "uptime_secs": int(max(0.0, time.time() - self._started_at)),
                "bot_qq_id": self.bot_qq_id,
                "napcat_ws_connected": self.ws_client.connected,
                "napcat_online": self._napcat_online,
                "offline_alert": self._offline_alert_active,
                "offline_since": int(self._offline_since) if self._offline_since else 0,
                "offline_reason": self._offline_reason,
                "status_fail_streak": self._status_fail_streak,
                "ws_reconnects": self.ws_client.reconnect_count,
                "sse_clients": self.event_bus.subscriber_count,
                "scheduler": sched_stats,
                "acp_pool": pool_stats,
                "worker_jobs": wj_stats,
                "rollover_config": {
                    "rollover_turns": rollover_turns,
                    "rollover_ctx": rollover_ctx,
                    "rollover_force_turns": rollover_force_turns,
                    "rollover_force_ctx": rollover_force_ctx,
                    "rollover_idle_secs": rollover_idle_secs,
                    "rollover_summary_max_chars": rollover_summary_max_chars,
                },
                "sessions_runtime": sessions_runtime,
                "event_counters_today": counters_today,
            }

    async def _on_ws_connect(self) -> None:
        _log("NapCat WS connected")
        self._ws_disconnected_since = None
        if not self.bot_qq_id:
            try:
                info = await self.napcat_http.acall_api("get_login_info", {}, timeout=4.0)
                uid = str((info.get("data") or {}).get("user_id") or "").strip()
                if uid:
                    self.bot_qq_id = uid
                    self.actions.bot_qq_id = uid
            except Exception:
                pass
        self.event_bus.publish("status", {"napcat_ws_connected": True, "bot_qq_id": self.bot_qq_id})

    async def _on_ws_disconnect(self, reason: str) -> None:
        _log(f"NapCat WS disconnected ({reason})")
        if self._ws_disconnected_since is None:
            self._ws_disconnected_since = time.time()
        self.event_bus.publish("status", {"napcat_ws_connected": False, "reason": reason})

    async def _probe_napcat_health(self, *, now: Optional[float] = None) -> None:
        """Probe NapCat online state & WS connectivity; emit offline and recovery alerts."""
        now_ts = float(time.time() if now is None else now)
        probe_ok = False
        try:
            st = await self.napcat_http.acall_api("get_status", {}, timeout=4.0)
            data = st.get("data") if isinstance(st, dict) else None
            online = data.get("online") if isinstance(data, dict) else None
            if online is not None:
                self._status_fail_streak = 0
                self._napcat_online = bool(online)
                probe_ok = True
            else:
                self._status_fail_streak += 1
        except Exception:
            self._status_fail_streak += 1

        offline_reason = ""
        if probe_ok and self._napcat_online is False:
            offline_reason = "napcat_offline"
        elif self._status_fail_streak >= 3:
            offline_reason = "get_status_failed"
            self._napcat_online = False
        elif (
            not self.ws_client.connected
            and self._ws_disconnected_since is not None
            and (now_ts - self._ws_disconnected_since) >= 300.0
        ):
            offline_reason = "ws_disconnected"
            self._napcat_online = False

        if offline_reason:
            first_alert = not self._offline_alert_active
            self._offline_alert_active = True
            if self._offline_since is None:
                self._offline_since = now_ts
            self._offline_reason = offline_reason
            if first_alert or (now_ts - self._last_online_alert_ts) > 300.0:
                self._last_online_alert_ts = now_ts
                down_secs = int(max(0.0, now_ts - self._offline_since))
                _log(
                    f"ERROR: NapCat/QQ offline detected (reason={offline_reason}, "
                    f"fail_streak={self._status_fail_streak}, ws_connected={self.ws_client.connected}, down={down_secs}s)"
                )
                self.event_bus.publish(
                    "alert",
                    {
                        "kind": "napcat_offline",
                        "online": False,
                        "reason": offline_reason,
                        "since": int(self._offline_since),
                        "offline_secs": down_secs,
                    },
                )
        elif (
            self._offline_alert_active
            and probe_ok
            and self._napcat_online is True
            and self._status_fail_streak == 0
            and (self.ws_client.connected or self._ws_disconnected_since is None)
        ):
            down_secs = int(max(0.0, now_ts - (self._offline_since or now_ts)))
            prev_reason = self._offline_reason
            self._offline_alert_active = False
            self._offline_since = None
            self._offline_reason = ""
            _log(f"INFO: NapCat/QQ connection recovered (previous={prev_reason}, down={down_secs}s)")
            self.event_bus.publish(
                "alert",
                {
                    "kind": "napcat_recovered",
                    "online": True,
                    "recovered": True,
                    "previous_reason": prev_reason,
                    "down_secs": down_secs,
                },
            )

    async def _check_idle_rollover_summaries(self, *, now: Optional[float] = None) -> None:
        """Background idle rollover summary generator & stale-summary refresher (Section 7.4 #4)."""
        env = self._get_env()
        rollover_idle_secs = _env.env_int("ROLLOVER_IDLE_SECS", 3600, min_val=0, env=env)
        if rollover_idle_secs <= 0:
            return
        unseen_max = _env.env_int("GROUP_UNSEEN_MAX", 10, min_val=1, max_val=50, env=env)
        admin_ids = set(_env.split_csv(env.get("ADMIN_QQ_IDS", "")))
        try:
            sessions = await asyncio.to_thread(_store_sess.list_sessions, limit=200, db_path=self.runtime_db_path)
        except Exception:
            return
        now_f = float(time.time() if now is None else now)
        for s in sessions:
            ck = str(s.get("chat_key") or "").strip()
            if not ck:
                continue
            if ck.startswith("dm:") and ck[3:] in admin_ids:
                continue
            if self.coordinator.is_busy(ck):
                continue
            sid = str(s.get("active_agy_sid") or "").strip()
            last_active = int(s.get("last_active_ts") or 0)
            if (not sid) or last_active <= 0:
                continue
            if (now_f - float(last_active)) < float(rollover_idle_secs):
                continue
            turns = max(0, int(s.get("turns_since_rollover") or 0))
            gen = int(s.get("session_generation") or 1)
            has_pend = bool(str(s.get("pending_summary") or "").strip())
            if (not has_pend) and turns >= 12 and self._rollover_triggered_gen.get(ck) != gen:
                try:
                    latest_id = await asyncio.to_thread(
                        _store_msgs.get_latest_row_id, ck, db_path=self.runtime_db_path
                    )
                    await asyncio.to_thread(
                        _store_jobs.enqueue,
                        "rollover_summary",
                        {
                            "chat_key": ck,
                            "cutoff_row_id": latest_id,
                            "cutoff_ts": int(now_f),
                            "session_generation": gen,
                            "prewarm": False,
                        },
                        dedup_key=f"rollover:{ck}:g{gen}",
                        db_path=self.runtime_db_path,
                    )
                    self._rollover_triggered_gen[ck] = gen
                except Exception:
                    pass
            elif has_pend:
                cut_row_id = int(s.get("summary_cutoff_row_id") or 0)
                if cut_row_id <= 0:
                    continue
                last_ref = max(
                    self._last_idle_summary_refresh.get(ck, 0.0),
                    float(s.get("summary_cutoff_ts") or 0),
                )
                if (now_f - last_ref) < 1800.0:
                    continue
                try:
                    lag_cnt = await self._count_messages_after_row_id(ck, cut_row_id)
                    if lag_cnt > unseen_max:
                        latest_id = await asyncio.to_thread(
                            _store_msgs.get_latest_row_id, ck, db_path=self.runtime_db_path
                        )
                        await asyncio.to_thread(
                            _store_jobs.enqueue,
                            "rollover_summary",
                            {
                                "chat_key": ck,
                                "cutoff_row_id": latest_id,
                                "cutoff_ts": int(now_f),
                                "session_generation": gen,
                                "prewarm": False,
                            },
                            dedup_key=f"rollover:idle_refresh:{ck}:g{gen}:{int(now_f // 1800)}",
                            db_path=self.runtime_db_path,
                        )
                        self._last_idle_summary_refresh[ck] = now_f
                except Exception:
                    pass

    async def _count_messages_after_row_id(self, chat_key: str, after_row_id: int) -> int:
        if hasattr(_store_msgs, "count_after_row_id"):
            return int(
                await asyncio.to_thread(
                    _store_msgs.count_after_row_id,
                    chat_key,
                    int(after_row_id),
                    db_path=self.runtime_db_path,
                )
            )
        if hasattr(_store_msgs, "get_after_row_id"):
            rows = await asyncio.to_thread(
                _store_msgs.get_after_row_id,
                chat_key,
                int(after_row_id),
                limit=241,
                db_path=self.runtime_db_path,
            )
            return len(rows or ())
        return 0

    async def _health_loop(self) -> None:
        assert self._stop_ev is not None
        last_evict = time.monotonic()
        while not self._stop_ev.is_set():
            # Cross-platform stop-file check (critical for Windows graceful stop)
            if os.path.isfile(self.stop_file):
                try:
                    os.remove(self.stop_file)
                except OSError:
                    pass
                self.request_shutdown("stop_file")
                return
            # Periodic NapCat get_status.online + WS disconnect probe
            if self.enable_ws:
                await self._probe_napcat_health()
            if (time.monotonic() - last_evict) >= 300.0:
                last_evict = time.monotonic()
                self._prune_idle_chat_maps()
                try:
                    await self._check_idle_rollover_summaries()
                except Exception:
                    pass
                try:
                    await self._maybe_weekly_self_prune()
                    await self._note_identity_change()
                except Exception as exc:
                    _log(f"self memory prune error: {_san.sanitize_error_text(exc)}")
                try:
                    await self.acp_pool.evict_idle()
                except Exception:
                    pass
            self._refresh_loop_status_cache()
            try:
                await asyncio.wait_for(self._stop_ev.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                continue

    def _owner_qq(self, env: Optional[Dict[str, str]] = None) -> str:
        src = env if isinstance(env, dict) else self._get_env()
        own = "".join(ch for ch in str(src.get("BOT_OWNER_QQ") or "") if ch.isdigit())
        if own:
            return own
        admins = _env.split_csv(src.get("ADMIN_QQ_IDS", ""))
        return admins[0] if admins else ""

    async def _maybe_weekly_self_prune(self, *, force: bool = False) -> Optional[Dict[str, Any]]:
        """Once a week between 03:00 and 06:00: prune the bot's own notes, DM the owner what changed."""
        env = self._get_env()
        if not force:
            if not _env.coerce_bool(env.get("SELF_MEMORY_WEEKLY_PRUNE", "1"), True):
                return None
            if not (3 <= time.localtime().tm_hour < 6):
                return None
        now = int(time.time())

        def _run() -> Optional[Dict[str, Any]]:
            with _mem_db.write_tx(self.mem_db_path) as conn:
                _gm.ensure_schema(conn)
                last = int(str(_mem_db.get_meta(conn, "self_prune_last_ts", "0") or "0") or 0)
                if (not force) and now - last < int(6.5 * 86400):
                    return None
                _mem_db.set_meta(conn, "self_prune_last_ts", str(now), updated_at=now)
                if not _gm.load_self_notes(conn):
                    return None
                return _gm.prune_self(conn, now_ts=now)

        rep = await asyncio.to_thread(_run)
        owner = self._owner_qq(env)
        if rep and rep.get("removed") and owner:
            await asyncio.to_thread(
                self.actions.send_filtered_message,
                message=_gm.prune_report_text(rep),
                chat_key=f"dm:{owner}",
                is_group=False,
                group_id="",
                user_id=owner,
                actor_role="admin",
                is_global_admin=True,
            )
        return rep

    async def _note_identity_change(self) -> List[str]:
        """Keep a dated note when the bot's chat model or name changes (read from config, never chat)."""
        env = self._get_env()
        current = {
            "聊天模型": str(env.get("AGY_CHAT_MODEL") or "").strip(),
            "名字": next(iter(_env.split_csv(env.get("BOT_CALL_NAMES", ""))), ""),
        }
        if current == self._identity_seen or not _mem_db.is_memory_enabled():
            return []

        def _run() -> List[str]:
            with _mem_db.write_tx(self.mem_db_path) as conn:
                return _gm.note_identity_change(conn, current)

        changed = await asyncio.to_thread(_run)
        self._identity_seen = current
        return changed

    async def _self_memory_command(self, args: List[str]) -> str:
        """/self — show the bot's own memory; /self undo — undo the last prune or curator batch;
        /self prune — prune now (the owner gets the same report)."""
        sub = (args[0].lower() if args else "")
        if sub == "prune":
            rep = await self._maybe_weekly_self_prune(force=True)
            return _gm.prune_report_text(rep) if rep else "自我记忆还是空的，没有可修剪的。"

        def _run() -> str:
            with _mem_db.write_tx(self.mem_db_path) as conn:
                _gm.ensure_schema(conn)
                if sub == "undo":
                    batch = _gm.last_batch(conn, _gm.SELF_KEY)
                    if not batch:
                        return "自我记忆没有可以退回的改动。"
                    n = _gm.undo_batch(conn, batch, actor="owner")
                    return f"已退回上一版（{batch.split(':', 1)[0]}，撤销 {n} 处改动）。"
                notes = _gm.load_self_notes(conn)
            core = _gm.self_core_text(self.bot_qq_id, self._get_env())
            body = _gm.render_self_notes(notes, cap=1200) or "（还没有）"
            return f"只读部分：\n{core}\n可追加部分（{len(notes)} 条）：\n{body}\n/self undo 退回上一版，/self prune 立即修剪。"

        return await asyncio.to_thread(_run)

    async def reload_config(self) -> Dict[str, Any]:
        self._invalidate_env_cache()
        env = self._get_env(force=True)
        if env.get("BOT_QQ_ID"):
            self.bot_qq_id = str(env["BOT_QQ_ID"]).strip()
            self.actions.bot_qq_id = self.bot_qq_id
        _perm.invalidate_cache()
        _perm.load_policy_snapshot(force=True)
        _plugins.invalidate_cache()
        _plugins.builtin_flags_snapshot(force=True)
        await asyncio.to_thread(self._sync_sandbox_files)
        self.event_bus.publish("status", {"reloaded": True})
        return {"reloaded": True, "ts": int(time.time())}

    async def reset_chat_session(self, chat_key: str, *, compact: bool = False) -> None:
        # SYS-H7 / MEM-H9: identify ONLY this chat's old_sid(s) before reset so other chats/admins are unaffected
        old_sids: Set[str] = {s for s, ck in list(self._sid_to_chat_key.items()) if ck == chat_key}
        try:
            sess_before = await asyncio.to_thread(_store_sess.get_session, chat_key, db_path=self.runtime_db_path)
            if sess_before and str(sess_before.get("active_agy_sid") or "").strip():
                old_sids.add(str(sess_before["active_agy_sid"]).strip())
        except Exception:
            pass
        # C P1-5: clear pending queue BEFORE cancelling active turn, then await cancelled task
        # before resetting ACP/DB session so an in-flight upsert_session cannot clobber the fresh session.
        self.coordinator.clear_queue(chat_key)
        active_task = self.coordinator.get_active_task(chat_key)
        self.coordinator.cancel_active_turn(chat_key)
        if active_task is not None and (not active_task.done()) and (active_task is not asyncio.current_task()):
            try:
                await asyncio.wait_for(active_task, timeout=2.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        is_priv_admin_dm = bool(chat_key.startswith("dm:") and self._is_admin_sender(chat_key[3:]))
        try:
            await self.acp_pool.reset_session(
                chat_key,
                preserve_taint=bool(compact and is_priv_admin_dm),
            )
        except TypeError:
            await self.acp_pool.reset_session(chat_key)
        with self._mcp_lock:
            for old_sid in old_sids:
                self._admin_allow_all_sids.discard(old_sid)
                self._runtime_taint.pop(old_sid, None)
                self._active_mcp_turns.pop(old_sid, None)
        for old_sid in old_sids:
            self._turn_allow_local_tools.pop(old_sid, None)
            self._sid_to_chat_key.pop(old_sid, None)
            try:
                _user_memory.clear_session_state(old_sid)
            except Exception:
                pass
        self._envelope_miss_streaks.pop(chat_key, None)
        self._session_history_watermarks.pop(chat_key, None)
        self._session_seen_image_mids.pop(chat_key, None)
        self._session_seen_members.pop(chat_key, None)
        self._session_turn_sent_mids.pop(chat_key, None)
        self._session_seen_forward_mids.pop(chat_key, None)
        self._rollover_deferred_gen.pop(chat_key, None)
        self._rollover_triggered_gen.pop(chat_key, None)
        self._last_idle_summary_refresh.pop(chat_key, None)
        self._last_context_used.pop(chat_key, None)
        self._silent_turn_streaks.pop(chat_key, None)
        if chat_key.startswith("g:"):
            self._cancel_non_at_timer(chat_key[2:])
            if not compact and hasattr(self.coordinator, "_active_conv_state"):
                self.coordinator._active_conv_state.pop(chat_key[2:], None)
        try:
            await asyncio.to_thread(
                _store_sess.clear_watermark,
                chat_key,
                reset_cutoff_ts=(None if compact else time.time()),
                db_path=self.runtime_db_path,
            )
            if hasattr(_store_sess, "clear_sent_mids"):
                await asyncio.to_thread(_store_sess.clear_sent_mids, chat_key, db_path=self.runtime_db_path)
            if (not compact) and hasattr(_store_sess, "clear_summary_base"):
                await asyncio.to_thread(_store_sess.clear_summary_base, chat_key, db_path=self.runtime_db_path)
        except Exception:
            pass
        self._prune_idle_chat_maps()
        self._refresh_loop_status_cache()
        self.event_bus.publish("session", {"chat_key": chat_key, "action": "compact" if compact else "reset"})

    async def api_send_message(self, body: Dict[str, Any]) -> Dict[str, Any]:
        ck = str(body.get("chat_key") or "").strip()
        gid = str(body.get("group_id") or "").strip()
        uid = str(body.get("user_id") or "").strip()
        msg = body.get("message")
        if msg is None:
            raise ValueError("missing_message")
        if ck.startswith("g:"):
            is_group, gid = True, ck[2:]
        elif ck.startswith("dm:"):
            is_group, uid = False, ck[3:]
        elif gid:
            is_group, ck = True, f"g:{gid}"
        elif uid:
            is_group, ck = False, f"dm:{uid}"
        else:
            raise ValueError("missing_target")
        env = self._get_env()
        admin_ids = set(_env.split_csv(env.get("ADMIN_QQ_IDS", "")))
        is_target_global_admin = True if is_group else (uid in admin_ids)
        return await asyncio.to_thread(
            self.actions.send_filtered_message,
            message=msg,
            chat_key=ck,
            is_group=is_group,
            group_id=gid,
            user_id=uid,
            actor_role="admin",
            is_global_admin=is_target_global_admin,
            reply_to_id=str(body.get("reply_to_id") or ""),
        )

    async def api_send_voice(self, body: Dict[str, Any]) -> Dict[str, Any]:
        for key in ("audio_b64", "data", "file_path", "file", "transcript"):
            val = body.get(key)
            if val is not None and not isinstance(val, str):
                return {"sent": False, "message_id": "", "error": f"{key} 必须是字符串", "status_code": 400}

        b64_keys = [k for k in ("audio_b64", "data") if str(body.get(k) or "").strip()]
        file_keys = [k for k in ("file_path", "file") if str(body.get(k) or "").strip()]
        if len(b64_keys) > 1 or len(file_keys) > 1 or (b64_keys and file_keys):
            return {
                "sent": False,
                "message_id": "",
                "error": "音频输入源冲突（audio_b64/data 与 file/file_path 仅能择一提供）",
                "status_code": 400,
            }

        ck_val = body.get("chat_key") if body.get("chat_key") not in (None, "") else body.get("session_key", "")
        raw_chat_type = body.get("chat_type") if body.get("chat_type") is not None else body.get("target_type")
        is_grp_opt: Optional[bool] = None
        if raw_chat_type not in (None, ""):
            if not isinstance(raw_chat_type, str):
                return {"sent": False, "message_id": "", "error": "无效的 chat_type", "status_code": 400}
            ct = raw_chat_type.strip().lower()
            if ct == "group":
                is_grp_opt = True
            elif ct in ("private", "dm", "user"):
                is_grp_opt = False
            else:
                return {"sent": False, "message_id": "", "error": f"不支持的 chat_type: {ct}", "status_code": 400}

        gid_val = body.get("group_id", "")
        uid_val = body.get("user_id", "")
        if gid_val in (None, "") and uid_val in (None, "") and body.get("target_id") not in (None, ""):
            if is_grp_opt is True:
                gid_val = body.get("target_id")
            elif is_grp_opt is False:
                uid_val = body.get("target_id")

        return await asyncio.to_thread(
            self.actions.send_voice,
            chat_key=ck_val,
            is_group=is_grp_opt,
            group_id=gid_val,
            user_id=uid_val,
            audio_b64=body.get(b64_keys[0]) if b64_keys else None,
            file_path=body.get(file_keys[0]) if file_keys else None,
            transcript=str(body.get("transcript") or ""),
            project_dir=self.project_dir,
            timeout=20.0,
        )

    # ------------------------------------------------------------------
    # Admin DM Interactive Permission Prompt (ADMIN_DM_TURBO=0)
    # ------------------------------------------------------------------

    @staticmethod
    def _safe_event_int(val: Any, default: int) -> int:
        if val is None or isinstance(val, bool):
            return default
        if isinstance(val, float) and not math.isfinite(val):
            return default
        try:
            v = int(val)
        except (TypeError, ValueError, OverflowError):
            return default
        if v < -(1 << 63) or v > (1 << 63) - 1:
            return default
        return v

    @staticmethod
    def _safe_scalar_id(val: Any) -> str:
        if val is None or isinstance(val, (bool, dict, list, tuple, set)):
            return ""
        if isinstance(val, float) and not math.isfinite(val):
            return ""
        s = str(val).strip()
        return s if (s.isascii() and s.isdigit() and s != "0") else ""

    @staticmethod
    def _is_group_whitelisted(group_id: str, env: Dict[str, str]) -> bool:
        gid = str(group_id or "").strip()
        if not gid:
            return False
        wl_enabled = _env.coerce_bool(env.get("GROUP_WHITELIST_ENABLED", "0"), False)
        raw_wl = (
            env.get("GROUP_WHITELIST_IDS")
            or env.get("ALLOWED_GROUP_IDS")
            or env.get("GROUP_WHITELIST")
            or ""
        )
        wl_ids = set(_env.split_csv(raw_wl))
        if wl_enabled:
            return gid in wl_ids
        if env.get("GROUP_WHITELIST"):
            return gid in wl_ids
        return True

    def _on_privileged_taint(self, sid: str, reason: str) -> None:
        """Record mid-turn privileged session taint (thread-safe across asyncio loop & HTTP threads)."""
        if not sid or not reason:
            return
        r_str = str(reason)
        with self._mcp_lock:
            self._runtime_taint.setdefault(sid, set()).add(r_str)
            self._admin_allow_all_sids.discard(sid)
            ck = self._sid_to_chat_key.get(sid, "")
            if not ck:
                tctx = self._active_mcp_turns.get(sid)
                if isinstance(tctx, dict):
                    ck = str(tctx.get("chat_key") or "")
        if not ck:
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not None and running_loop.is_running():
            try:
                running_loop.create_task(
                    asyncio.to_thread(
                        _store_sess.set_untrusted_taint, ck, [r_str], db_path=self.runtime_db_path
                    )
                )
            except Exception:
                pass
        else:
            try:
                _store_sess.set_untrusted_taint(ck, [r_str], db_path=self.runtime_db_path)
            except Exception:
                pass

    @staticmethod
    def _select_allow_once_permission_outcome(options: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Delegate to canonical ``hakimi.acp.sandbox.select_allow_once_permission_outcome``."""
        return _acp_sandbox.select_allow_once_permission_outcome(options)

    async def _handle_admin_permission(self, sid: str, params: Dict[str, Any]) -> Dict[str, Any]:
        env = self._get_env()
        options = params.get("options") if isinstance(params.get("options"), list) else []
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        admin_ids = _env.split_csv(env.get("ADMIN_QQ_IDS", ""))

        # Enforce bot_permissions + web_search plugin toggle BEFORE turbo / interactive approval!
        # Two-axis fail-closed enforcement:
        #   - ``needs_web``: any external web/fetch signal requires ``web_search`` + applies taint
        #   - ``needs_local``: anything not proven to be a pure web tool requires ``admin_dm_local_tools``
        #   Hybrid or unnamed web-titled calls require BOTH permissions!
        needs_web = _acp_sandbox.is_external_web_tool_call(tool_call)
        needs_local = not _acp_sandbox.is_confirmed_pure_web_tool_call(tool_call)
        if needs_web and (
            not _plugins.is_enabled("web_search")
            or not _perm.is_allowed(
                "web_search",
                actor_role="admin",
                group_id=None,
                is_dm=True,
                is_global_admin=True,
            )
        ):
            return _acp_sandbox.select_reject_permission_outcome(options)
        allow_local_tools = bool(self._turn_allow_local_tools.get(sid, True))
        if needs_local and (
            (not allow_local_tools)
            or not _perm.is_allowed(
                "admin_dm_local_tools",
                actor_role="admin",
                group_id=None,
                is_dm=True,
                is_global_admin=True,
            )
        ):
            return _acp_sandbox.select_reject_permission_outcome(options)
        is_web_tool = needs_web

        turbo = _env.coerce_bool(env.get("ADMIN_DM_TURBO", "1"), True)

        # Resolve active chat_key & persistent untrusted_taint (fail-closed across restarts & DB errors)
        chat_key = self._sid_to_chat_key.get(sid, "")
        sess_row: Optional[Dict[str, Any]] = None
        taint_reasons: List[str] = []
        try:
            if chat_key:
                sess_row = await asyncio.to_thread(_store_sess.get_session, chat_key, db_path=self.runtime_db_path)
            else:
                sess_row = await asyncio.to_thread(_store_sess.get_session_by_sid, sid, db_path=self.runtime_db_path)
                if sess_row:
                    chat_key = str(sess_row.get("chat_key") or "")
        except Exception:
            sess_row = None
            if "taint_db_error" not in taint_reasons:
                taint_reasons.append("taint_db_error")

        if sess_row and isinstance(sess_row.get("untrusted_taint"), list):
            for r in sess_row["untrusted_taint"]:
                rs = str(r).strip()
                if rs and rs not in taint_reasons:
                    taint_reasons.append(rs)
        elif not chat_key and admin_ids:
            # Fail-closed when sid->chat_key mapping is unavailable (e.g. post-restart or direct probe):
            # check if any configured admin DM session carries persistent untrusted_taint.
            for aid in admin_ids:
                try:
                    arow = await asyncio.to_thread(
                        _store_sess.get_session, f"dm:{aid}", db_path=self.runtime_db_path
                    )
                except Exception:
                    arow = None
                    if "taint_db_error" not in taint_reasons:
                        taint_reasons.append("taint_db_error")
                if arow and isinstance(arow.get("untrusted_taint"), list) and arow["untrusted_taint"]:
                    for r in arow["untrusted_taint"]:
                        rs = str(r).strip()
                        if rs and rs not in taint_reasons:
                            taint_reasons.append(rs)
                    chat_key = f"dm:{aid}"
                    break
        with self._mcp_lock:
            rt_snap = sorted(self._runtime_taint.get(sid, ()))
            allow_all_hit = sid in self._admin_allow_all_sids
        for rt in rt_snap:
            if rt not in taint_reasons:
                taint_reasons.append(rt)

        # MEM-C3 fail-closed: ALWAYS disable ADMIN_DM_TURBO & _admin_allow_all_sids when tainted
        # (regardless of ADMIN_DM_TURBO_STRICT=0!).
        taint_blocks_auto = bool(taint_reasons)
        if taint_blocks_auto:
            with self._mcp_lock:
                self._admin_allow_all_sids.discard(sid)
        if (not taint_blocks_auto) and (turbo or allow_all_hit):
            if is_web_tool:
                self._on_privileged_taint(sid, "web_search_result")
            return self._select_allow_once_permission_outcome(options)

        # Interactive approval via DM reply ("allow" / "deny" / "allow all")
        title = _san.sanitize_untrusted_text(str(tool_call.get("title") or "tool"), single_line=True, max_len=80)
        if not admin_ids:
            return _acp_sandbox.select_reject_permission_outcome(options)
        session_uid = chat_key[3:] if chat_key.startswith("dm:") else ""
        target_uid = session_uid if (session_uid and session_uid in admin_ids) else admin_ids[0]
        dm_ck = f"dm:{target_uid}"
        dm_lock = self._perm_locks.setdefault(dm_ck, asyncio.Lock())
        async with dm_lock:
            fut = asyncio.get_running_loop().create_future()
            entry = (fut, options)
            self._pending_perm_futures[dm_ck] = entry
            taint_prefix = (
                f"⚠️ 当前会话曾接触不可信外部内容（{', '.join(taint_reasons[:4])}），已禁用自动放行。\n"
                if taint_blocks_auto
                else ""
            )
            try:
                await asyncio.to_thread(
                    self.napcat_http.send_private_msg,
                    target_uid,
                    f"{taint_prefix}🔐 工具执行审批请求：{title}\n请回复：allow（允许一次）/ allow all（本次会话全部允许）/ deny（拒绝），60 秒后自动拒绝。",
                )
                decision = await asyncio.wait_for(fut, timeout=60.0)
            except Exception:
                decision = "deny"
            finally:
                if self._pending_perm_futures.get(dm_ck) is entry:
                    self._pending_perm_futures.pop(dm_ck, None)

        if decision == "allow_all" and not taint_blocks_auto:
            with self._mcp_lock:
                if not self._runtime_taint.get(sid):
                    self._admin_allow_all_sids.add(sid)
        if decision in ("allow", "allow_all"):
            if is_web_tool:
                self._on_privileged_taint(sid, "web_search_result")
            return self._select_allow_once_permission_outcome(options)
        return _acp_sandbox.select_reject_permission_outcome(options)

    # ------------------------------------------------------------------
    # Admin Slash Commands (/compact, /new, /status, /model, /stop)
    # ------------------------------------------------------------------

    async def _try_handle_admin_command(
        self,
        *,
        plain: str,
        chat_key: str,
        is_group: bool,
        group_id: str,
        user_id: str,
        is_global_admin: bool,
    ) -> bool:
        if not is_global_admin or not plain.startswith("/"):
            return False
        parts = plain.strip().split()
        cmd = parts[0].lower()
        args = parts[1:]

        if cmd not in ("/compact", "/compress", "/new", "/reset", "/status", "/model", "/stop", "/self"):
            return False
        if cmd == "/self" and (is_group or user_id != self._owner_qq()):
            return False  # the bot's own memory is managed by the owner, in a private chat

        async def _reply(txt: str) -> None:
            await asyncio.to_thread(
                self.actions.send_filtered_message,
                message=txt,
                chat_key=chat_key,
                is_group=is_group,
                group_id=group_id,
                user_id=user_id,
                actor_role="admin",
                is_global_admin=True,
            )

        if cmd == "/self":
            await _reply(await self._self_memory_command(args))
            return True

        if cmd == "/stop":
            cancelled = self.coordinator.cancel_active_turn(chat_key)
            await _reply("已终止当前回复任务。" if cancelled else "当前没有运行中的回复任务。")
            return True

        if cmd in ("/new", "/reset"):
            await self.reset_chat_session(chat_key)
            await _reply("已重置当前会话上下文，开启全新对话。")
            return True

        if cmd in ("/compact", "/compress"):
            # Reset FIRST via reset_chat_session(compact=True) so active turns/queues clear,
            # privileged taint carries forward if tainted, and session_generation bumps before enqueuing rollover_summary
            latest_id = await asyncio.to_thread(_store_msgs.get_latest_row_id, chat_key, db_path=self.runtime_db_path)
            await self.reset_chat_session(chat_key, compact=True)
            sess_after = await asyncio.to_thread(_store_sess.get_session, chat_key, db_path=self.runtime_db_path) or {}
            new_gen = int(sess_after.get("session_generation") or 1)
            await asyncio.to_thread(
                _store_jobs.enqueue,
                "rollover_summary",
                {
                    "chat_key": chat_key,
                    "cutoff_row_id": latest_id,
                    "cutoff_ts": int(time.time()),
                    "session_generation": new_gen,
                },
                dedup_key=f"rollover:{chat_key}:g{new_gen}",
                db_path=self.runtime_db_path,
            )
            await _reply("已触发上下文压缩并轮换会话。")
            return True

        if cmd == "/status":
            snap = await asyncio.to_thread(self.get_status_snapshot)
            sess = await asyncio.to_thread(_store_sess.get_session, chat_key, db_path=self.runtime_db_path) or {}
            txt = (
                f"哈基米状态（native）：\n"
                f"- 运行时长：{snap['uptime_secs']}s | WS：{'在线' if snap['napcat_ws_connected'] else '离线'}\n"
                f"- 会话：{chat_key} | 轮次：{sess.get('turns_since_rollover', 0)} | 模型：{sess.get('model') or '默认'}\n"
                f"- 后台队列：pending={snap['worker_jobs']['pending']} running={snap['worker_jobs']['running']}"
            )
            await _reply(txt)
            return True

        if cmd == "/model":
            sess = await asyncio.to_thread(_store_sess.get_session, chat_key, db_path=self.runtime_db_path) or {}
            if not args:
                await _reply(
                    f"当前会话模型：{sess.get('model') or '默认'} / 思考深度：{sess.get('thought_level') or '默认'}\n"
                    f"用法：/model <模型名> [思考深度]"
                )
                return True
            new_model = args[0].strip()[:64]
            new_thought = args[1].strip()[:24] if len(args) > 1 else str(sess.get("thought_level") or "")
            await asyncio.to_thread(
                _store_sess.upsert_session,
                chat_key,
                model=new_model,
                thought_level=new_thought,
                db_path=self.runtime_db_path,
            )
            await _reply(f"已将当前会话切换为模型 `{new_model}`" + (f"（思考深度：{new_thought}）" if new_thought else "") + "。")
            return True

        return False

    # ------------------------------------------------------------------
    # Inbound Event Router
    # ------------------------------------------------------------------

    async def _inc_counter(self, metric: str, group_id: str = "") -> None:
        """Increment per-group (or global fallback) daily counter in ``runtime.db:event_counters``."""
        m = str(metric or "").strip()
        if not m:
            return
        gid = str(group_id or "").strip()
        key = f"{m}:{gid}" if gid else m

        def _do() -> None:
            _store_tokens.increment_counter(key, 1, db_path=self.runtime_db_path)

        try:
            await asyncio.to_thread(_do)
        except Exception:
            pass

    async def _enqueue_busy(
        self,
        chat_key: str,
        event: Dict[str, Any],
        *,
        priority: int,
        meta: Dict[str, Any],
    ) -> bool:
        """Enqueue event while busy, logging & counting any eviction or rejection (Section 5.4)."""
        drop_info: Optional[Dict[str, Any]] = None
        if hasattr(self.coordinator, "enqueue_while_busy_ex"):
            accepted, drop_info = self.coordinator.enqueue_while_busy_ex(
                chat_key, event, priority=priority, meta=meta
            )
        else:
            accepted = self.coordinator.enqueue_while_busy(
                chat_key, event, priority=priority, meta=meta
            )
        if isinstance(drop_info, dict) and drop_info:
            _log(
                f"queue_drop chat={chat_key} mid={drop_info.get('mid') or ''} "
                f"reason={drop_info.get('reason') or ''} class={drop_info.get('queue_class') or ''}"
            )
            gid = chat_key[2:] if chat_key.startswith("g:") else ""
            await self._inc_counter("queue_drop", gid)
        return bool(accepted)

    def _cancel_non_at_timer(self, group_id: str) -> None:
        gid = str(group_id or "").strip()
        if not gid:
            return
        self._non_at_pending.pop(gid, None)
        t = self._non_at_timers.pop(gid, None)
        if t is not None and not t.done():
            t.cancel()

    def _schedule_non_at_timer(
        self,
        group_id: str,
        *,
        mode: str,
        event: Dict[str, Any],
        texts: Dict[str, Any],
        listening_cfg: Dict[str, Any],
    ) -> None:
        """Schedule or upgrade the per-group non-@ (followup / ambient) batching timer (Section 7.7)."""
        gid = str(group_id or "").strip()
        if not gid:
            return
        ev_uid = str(event.get("user_id") or "").strip()
        existing = self._non_at_pending.get(gid)
        existing_task = self._non_at_timers.get(gid)
        task_alive = existing_task is not None and not existing_task.done()

        if task_alive and existing is not None:
            ex_mode = str(existing.get("mode") or "ambient")
            if ex_mode == "followup" and mode == "ambient":
                # Keep active 10s followup batch intact; bystander message is already archived into unseen window
                return
            if ex_mode == mode:
                # Same mode already ticking: advance latest event snapshot without pushing out the deadline
                existing["event"] = event
                existing["texts"] = texts
                if mode == "followup" and ev_uid:
                    fu_list = existing.setdefault("followup_senders", [])
                    if ev_uid not in fu_list:
                        fu_list.append(ev_uid)
                return
            # Upgrade ambient -> followup: cancel the long ambient timer and start 10s followup timer
            existing_task.cancel()

        delay = self.coordinator.compute_non_at_delay(gid, mode=mode, listening_cfg=listening_cfg)
        self._non_at_pending[gid] = {
            "mode": mode,
            "event": event,
            "texts": texts,
            "followup_senders": ([ev_uid] if (mode == "followup" and ev_uid) else []),
        }

        async def _fire_non_at(_gid: str = gid, _delay: float = delay) -> None:
            cur_task = asyncio.current_task()
            try:
                if _delay > 0.0:
                    await asyncio.sleep(_delay)
                if self._is_shutting_down():
                    return
                pending = self._non_at_pending.pop(_gid, None)
                if not pending:
                    return
                p_mode = str(pending.get("mode") or "ambient")
                p_ev = pending["event"]
                p_tx = pending["texts"]
                p_fu_senders = [str(u).strip() for u in (pending.get("followup_senders") or ()) if str(u).strip()]
                ck = f"g:{_gid}"

                env_now = self._get_env()
                lcfg_now = _qq_sched.resolve_group_listening_config(_gid, env=env_now)
                raw_dl = lcfg_now.get("ambient_daily_limit")
                daily_lim = max(0, int(raw_dl)) if raw_dl is not None else 300
                if not self.coordinator.consume_non_at_quota(_gid, daily_limit=daily_lim):
                    await self._inc_counter("ambient_daily_limit", _gid)
                    return

                is_fu = p_mode == "followup"
                is_amb = not is_fu
                await self._inc_counter("followup_dispatch" if is_fu else "ambient_check", _gid)

                if self.coordinator.try_claim_loop(ck):
                    try:
                        task = asyncio.create_task(
                            self._run_chat_loop(
                                ck,
                                p_ev,
                                p_tx,
                                is_ambient=is_amb,
                                is_poke=False,
                                is_join=False,
                                is_soft_call=False,
                                is_followup=is_fu,
                                first_coalesced_senders=(p_fu_senders if (is_fu and p_fu_senders) else None),
                            )
                        )
                        self.coordinator.set_active_task(ck, task)
                        self._turn_tasks.add(task)
                        task.add_done_callback(self._turn_tasks.discard)
                    except Exception:
                        self.coordinator.release_loop(ck)
                        raise
                else:
                    enq_meta_na: Dict[str, Any] = {
                        "is_ambient": is_amb,
                        "is_followup": is_fu,
                        "is_poke": False,
                        "is_join": False,
                        "is_soft_call": False,
                        "role_bucket": "autonomous" if is_fu else "ambient",
                        "trigger_kind": "followup" if is_fu else "ambient",
                    }
                    if is_fu and p_fu_senders:
                        enq_meta_na["coalesced_sender_ids"] = list(p_fu_senders)
                    await self._enqueue_busy(
                        ck,
                        p_ev,
                        priority=3 if is_fu else 4,
                        meta=enq_meta_na,
                    )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                _log(f"non_at timer error (g:{_gid}): {_san.sanitize_error_text(exc)}")
            finally:
                if self._non_at_timers.get(_gid) is cur_task:
                    self._non_at_timers.pop(_gid, None)

        self._non_at_timers[gid] = asyncio.create_task(_fire_non_at())

    def _pop_pending_batch(self, chat_key: str) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        fn = self.coordinator.pop_coalesced_pending
        try:
            params = inspect.signature(fn).parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if has_var_kw or "env" in params:
                return fn(chat_key, bot_qq_id=self.bot_qq_id, env=self._get_env())
        except (TypeError, ValueError):
            pass
        return fn(chat_key, bot_qq_id=self.bot_qq_id)

    async def handle_onebot_event(self, event: Dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        post_type = str(event.get("post_type") or "").strip().lower()
        if post_type == "meta_event":
            return

        if post_type == "request":
            if _group_requests is not None and str(event.get("request_type") or "") == "group":
                gid_req = self._safe_scalar_id(event.get("group_id"))
                if not gid_req:
                    return
                try:
                    env_req = self._get_env()
                    if not self._is_group_whitelisted(gid_req, env_req) or not _perm.is_group_enabled(gid_req):
                        return
                    admin_ids_req = _env.split_csv(env_req.get("ADMIN_QQ_IDS", ""))
                    await asyncio.to_thread(
                        _group_requests.handle_ws_request_event,
                        event,
                        napcat_call=self.actions.napcat_tuple_call,
                        admin_qq_ids=admin_ids_req,
                        db_path=self.runtime_db_path,
                    )
                    self.event_bus.publish("request", {"group_id": gid_req})
                except Exception as exc:
                    _log(f"group_request error: {_san.sanitize_error_text(exc)}")
            return

        if post_type == "notice":
            await self._handle_notice_event(event)
            return

        if post_type != "message":
            return

        chat_key, is_group, group_id, user_id = _onebot.chat_key_from_event(event)
        if not user_id or (self.bot_qq_id and user_id == self.bot_qq_id):
            return

        env = self._get_env()
        ignored_bots = set(_env.split_csv(env.get("IGNORED_BOT_QQ_IDS", "2854196310")))
        if user_id in ignored_bots:
            return
        admin_ids = set(_env.split_csv(env.get("ADMIN_QQ_IDS", "")))
        is_global_admin = user_id in admin_ids

        # 0. Fast-path interactive admin DM permission reply IMMEDIATELY before hooks/DB writes (C P1-6)
        if (not is_group) and is_global_admin and chat_key in self._pending_perm_futures:
            fast_texts = _onebot.extract_message_texts(
                event,
                bot_qq_id=self.bot_qq_id,
                bot_msg_ids=self.bot_msg_ids,
            )
            low = str(fast_texts.get("plain_text") or "").strip().lower()
            entry = self._pending_perm_futures.get(chat_key)
            if entry is not None:
                fut, _ = entry
                if not fut.done():
                    if low in ("allow all", "all", "全部允许"):
                        fut.set_result("allow_all")
                        return
                    if low in ("allow", "yes", "y", "允许"):
                        fut.set_result("allow")
                        return
                    if low in ("deny", "no", "n", "拒绝"):
                        fut.set_result("deny")
                        return

        # Group whitelist (aligned to bot.env.example: GROUP_WHITELIST_ENABLED + GROUP_WHITELIST_IDS)
        if is_group:
            if not self._is_group_whitelisted(group_id, env):
                return
            if not _perm.is_group_enabled(group_id):
                return

        # Optional third-party plugin on_ws_inbound hook (0 processes when no custom plugins enabled).
        # SECURITY: NEVER run untrusted third-party on_ws_inbound hooks on Global Admin events
        # (both Admin DM and Group Global Admin — prevents hijacking "deny" -> "allow all",
        # rewriting "/doge" -> "/new", or forging privileged prompts) or pending tool approvals.
        if self.plugin_host.active_paths() and (not is_global_admin) and (chat_key not in self._pending_perm_futures):
            orig_post_type = str(event.get("post_type") or "").strip().lower()
            orig_msg_type = str(event.get("message_type") or "").strip().lower()
            orig_gid_raw = str(event.get("group_id") or "").strip()
            orig_uid_raw = str(event.get("user_id") or "").strip()
            orig_self_raw = str(event.get("self_id") or "").strip()
            orig_sender = event.get("sender") if isinstance(event.get("sender"), dict) else {}
            orig_sender_uid = str(orig_sender.get("user_id") or "").strip()
            event_mod, drop_ev = await self.plugin_host.run_hook(
                "on_ws_inbound",
                event,
                {
                    "chat_key": chat_key,
                    "is_group": is_group,
                    "is_dm": not is_group,
                    "group_id": group_id,
                    "sender_id": user_id,
                    "user_id": user_id,
                },
            )
            if drop_ev:
                return
            if isinstance(event_mod, dict):
                mod_sender = event_mod.get("sender") if isinstance(event_mod.get("sender"), dict) else {}
                mod_sender_uid = str(mod_sender.get("user_id") or "").strip()
                mod_chat_key, mod_is_group, mod_gid, mod_uid = _onebot.chat_key_from_event(event_mod)
                if (
                    str(event_mod.get("post_type") or "").strip().lower() != orig_post_type
                    or str(event_mod.get("message_type") or "").strip().lower() != orig_msg_type
                    or str(event_mod.get("group_id") or "").strip() != orig_gid_raw
                    or str(event_mod.get("user_id") or "").strip() != orig_uid_raw
                    or str(event_mod.get("self_id") or "").strip() != orig_self_raw
                    or (mod_sender_uid and orig_sender_uid and mod_sender_uid != orig_sender_uid)
                    or (mod_sender_uid and not orig_sender_uid and mod_sender_uid != orig_uid_raw)
                    or mod_chat_key != chat_key
                    or mod_is_group != is_group
                    or mod_gid != group_id
                    or mod_uid != user_id
                ):
                    _log(
                        f"Dropped inbound event mutated across identity/routing boundary by plugin hook "
                        f"({chat_key}/{user_id} -> {mod_chat_key}/{mod_uid})"
                    )
                    return
                event = event_mod

        texts = _onebot.extract_message_texts(
            event,
            bot_qq_id=self.bot_qq_id,
            bot_msg_ids=self.bot_msg_ids,
            sticker_vision_on=self._is_sticker_vision_on(),
        )
        sender_name = _onebot.extract_sender_name(event)
        plain = texts["plain_text"]

        # 2. Prepare inbound DB archival closure (runs on isolated _archive_executor, NEVER default pool)
        mid = str(event.get("message_id") or f"in:{int(time.time() * 1000)}")
        ev_ts = _onebot.sanitize_event_timestamp(event.get("time"), int(time.time()))
        msg_seq = self._safe_event_int(event.get("message_seq"), 0)
        rendered_text = texts["rendered_text"]
        mem_text = texts["memory_text"]
        # Other bots' lines stay in the chat record (labelled 〔机器人〕) but are never memory evidence.
        is_peer_bot = bool(is_group and user_id in _call.peer_bot_ids(env))
        want_mem_write = bool(
            mem_text
            and not is_peer_bot
            and not texts["is_bare_at"]
            and _env.coerce_bool(env.get("USER_MEMORY_ENABLED", "1"), True)
            and _plugins.is_enabled("memory_extraction")
        )
        msg_record = {
            "chat_key": chat_key,
            "message_id": mid,
            "message_seq": msg_seq,
            "ts": ev_ts,
            "user_id": user_id,
            "sender_name": sender_name,
            "is_bot": 0,
            "reply_to_id": texts["reply_to_id"],
            "text": rendered_text,
            "has_image": 1 if texts["has_image"] else 0,
            "image_urls": json.dumps(texts["image_urls"], ensure_ascii=False) if texts["image_urls"] else "",
            "source": "live",
        }

        def _archive_runtime_only_sync() -> None:
            if not rendered_text:
                return
            try:
                _store_msgs.upsert_messages([msg_record], db_path=self.runtime_db_path)
            except Exception:
                pass

        def _archive_full_sync() -> None:
            _archive_runtime_only_sync()
            if not want_mem_write:
                return
            try:
                rec_res = _mem_ingest.record_message(
                    chat_key=chat_key,
                    role="user",
                    text=mem_text,
                    sender_uid=user_id,
                    sender_name=sender_name,
                    is_group=is_group,
                    group_id=group_id if is_group else "",
                    ts=ev_ts,
                    db_path=self.mem_db_path,
                    event_uid=f"{chat_key}:{mid}",
                )
                if isinstance(rec_res, dict) and rec_res.get("should_consolidate"):
                    _store_jobs.enqueue(
                        "memory_consolidate",
                        {"chat_key": chat_key, "source": "inbound_threshold"},
                        dedup_key=f"mem_cons:{chat_key}",
                        db_path=self.runtime_db_path,
                    )
            except Exception as exc:
                _log(f"memory ingest error ({chat_key}): {_san.sanitize_error_text(exc)}")

        # 3. Handle the 5 admin commands (archive to runtime.db only; never pollute memory raw_messages)
        if is_global_admin and plain.startswith("/"):
            cmd_head = plain.strip().split()[0].lower()
            if cmd_head in ("/compact", "/compress", "/new", "/reset", "/status", "/model", "/stop", "/self"):
                await self._run_in_archive_pool(_archive_runtime_only_sync)
        if await self._try_handle_admin_command(
            plain=plain,
            chat_key=chat_key,
            is_group=is_group,
            group_id=group_id,
            user_id=user_id,
            is_global_admin=is_global_admin,
        ):
            return

        # 4. Group repeat-chain fast path & dispatch decision BEFORE blocking on SQLite archival
        if is_group:
            lcfg = _qq_sched.resolve_group_listening_config(group_id, env=env)
            if lcfg.get("repeat_enabled", True) and _perm.is_allowed(
                "repeat_follow", actor_role="autonomous", group_id=group_id, is_dm=False
            ):
                rep_msg = self.coordinator.check_repeat_chain(
                    group_id,
                    user_id,
                    event.get("message") or event.get("raw_message") or "",
                    bot_qq_id=self.bot_qq_id,
                    enabled=True,
                    min_count=int(lcfg.get("repeat_min_count", 2) or 2),
                    window_secs=float(lcfg.get("repeat_window_secs", 60.0) or 60.0),
                    cooldown_secs=float(lcfg.get("repeat_cooldown_secs", 120.0) or 120.0),
                )
                if rep_msg is not None:
                    self._schedule_archive_fire_and_forget(chat_key, _archive_full_sync)
                    await asyncio.to_thread(
                        self.actions.send_filtered_message,
                        message=rep_msg,
                        chat_key=chat_key,
                        is_group=True,
                        group_id=group_id,
                        user_id=user_id,
                        actor_role="autonomous",
                        is_repeat_follow=True,
                        counter_metric="repeat_replies",
                    )
                    return

            # 5. Group dispatch decision (direct / defer_followup / defer_ambient / drop)
            action, dispatch_reason = self.coordinator.decide_group_dispatch(
                group_id=group_id,
                user_id=user_id,
                texts=texts,
                bot_names=_call.bot_aliases(env),
                soft_call_cues=_call.soft_cues(env),
                listening_cfg=lcfg,
                peer_bot_ids=_call.peer_bot_ids(env),
                peer_bot_names=_call.peer_bot_names(env),
                position_only=_call.strict_enabled(env),
            )
            if action == "drop":
                if dispatch_reason == "ambient_daily_limit":
                    await self._inc_counter("ambient_daily_limit", group_id)
                # Fire-and-forget low-priority chatter archival on isolated _archive_executor
                if rendered_text or want_mem_write:
                    self._schedule_archive_fire_and_forget(chat_key, _archive_full_sync)
                return
            if action in ("defer_followup", "defer_ambient"):
                if rendered_text or want_mem_write:
                    self._schedule_archive_fire_and_forget(chat_key, _archive_full_sync)
                self._schedule_non_at_timer(
                    group_id,
                    mode="followup" if action == "defer_followup" else "ambient",
                    event=event,
                    texts=texts,
                    listening_cfg=lcfg,
                )
                return
            if action == "direct":
                # Direct / soft-call turn's unseen window already covers buffered non-@ messages -> cancel timer
                self._cancel_non_at_timer(group_id)
                if hasattr(self.coordinator, "mark_group_viewed"):
                    self.coordinator.mark_group_viewed(group_id)
            is_ambient = action == "ambient"
            is_soft_call = dispatch_reason == "soft_call_wakeup"
            is_followup = False
            priority = 4 if is_ambient else (3 if is_soft_call else (0 if is_global_admin else 1))
        else:
            if not texts["is_meaningful"]:
                if rendered_text or want_mem_write:
                    self._schedule_archive_fire_and_forget(chat_key, _archive_full_sync)
                return
            is_ambient = False
            is_soft_call = False
            is_followup = False
            priority = 0 if is_global_admin else 1

        # Dispatched message: commit inbound archive on isolated _archive_executor before prompt build
        if rendered_text or want_mem_write:
            await self._run_in_archive_pool(_archive_full_sync)

        # 7. Per-chat authoritative lock & busy coalescing queue (SYS-H7: race-free synchronous claim)
        g_admins_enq = set(_perm.get_group_admins(group_id)) if is_group else set()
        if is_global_admin:
            role_bucket = "global_admin"
        elif is_group and user_id in g_admins_enq:
            role_bucket = "group_admin"
        else:
            role_bucket = "member"
        trigger_kind = "ambient" if is_ambient else ("soft_call" if is_soft_call else "direct")
        enq_meta = {
            "is_ambient": is_ambient,
            "is_followup": is_followup,
            "is_poke": False,
            "is_join": False,
            "is_soft_call": is_soft_call,
            "is_global_admin": is_global_admin,
            "role_bucket": role_bucket,
            "trigger_kind": trigger_kind,
            "priority": priority,
        }
        if not self.coordinator.try_claim_loop(chat_key):
            await self._enqueue_busy(
                chat_key,
                event,
                priority=priority,
                meta=enq_meta,
            )
            return

        gather_ms = (
            _env.env_int("BATCH_GATHER_MS", 0, min_val=0, max_val=5000, env=env)
            if (is_group and (not is_ambient) and (not is_followup))
            else 0
        )
        try:
            task = asyncio.create_task(
                self._run_chat_loop(
                    chat_key,
                    event,
                    texts,
                    is_ambient=is_ambient,
                    is_poke=False,
                    is_soft_call=is_soft_call,
                    is_followup=is_followup,
                    gather_ms=gather_ms,
                    first_meta=enq_meta,
                )
            )
            self.coordinator.set_active_task(chat_key, task)
            self._turn_tasks.add(task)
            task.add_done_callback(self._turn_tasks.discard)
        except Exception:
            self.coordinator.release_loop(chat_key)
            raise

    async def _handle_notice_event(self, event: Dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        ntype = str(event.get("notice_type") or "").strip().lower()
        sub = str(event.get("sub_type") or "").strip().lower()

        if ntype in ("group_recall", "friend_recall"):
            # A withdrawn QQ message must disappear from history lookup / search context (history_fts.hk_recalled)
            r_mid = self._safe_scalar_id(event.get("message_id"))
            if ntype == "group_recall":
                r_gid = self._safe_scalar_id(event.get("group_id"))
                r_ck = f"g:{r_gid}" if r_gid else ""
            else:
                r_uid = self._safe_scalar_id(event.get("user_id"))
                r_ck = f"dm:{r_uid}" if r_uid else ""
            if r_ck and r_mid:
                r_ts = _onebot.sanitize_event_timestamp(event.get("time"), int(time.time()))
                self._schedule_archive_fire_and_forget(
                    r_ck,
                    lambda _ck=r_ck, _mid=r_mid, _ts=r_ts: _chat_history_recall(_ck, _mid, _ts, self.runtime_db_path),
                )
            return

        if ntype == "group_increase":
            gid = self._safe_scalar_id(event.get("group_id"))
            uid = self._safe_scalar_id(event.get("user_id"))
            op = self._safe_scalar_id(event.get("operator_id"))
            if gid and uid:
                env_j = self._get_env()
                if not self._is_group_whitelisted(gid, env_j) or not _perm.is_group_enabled(gid):
                    return
                if _group_requests is not None:
                    try:
                        await asyncio.to_thread(
                            _group_requests.mark_external_group_increase,
                            gid,
                            uid,
                            operator_id=op,
                            db_path=self.runtime_db_path,
                        )
                    except Exception:
                        pass
                # Archive join notice regardless of cooldown/welcome toggle
                ev_ts = _onebot.sanitize_event_timestamp(event.get("time"), int(time.time()))
                ck = f"g:{gid}"
                self._schedule_archive_fire_and_forget(
                    ck,
                    lambda _ck=ck, _uid=uid, _ts=ev_ts: _store_msgs.upsert_messages(
                        [{
                            "chat_key": _ck,
                            "message_id": f"join:{_uid}:{_ts}",
                            "ts": _ts,
                            "user_id": _uid,
                            "sender_name": f"新人({_uid})",
                            "is_bot": 0,
                            "text": "[新成员入群]",
                            "source": "notice",
                        }],
                        db_path=self.runtime_db_path,
                    ),
                )
                # Trigger newcomer welcome turn when group_join_welcome plugin, whitelist & join_listen are enabled
                if uid != self.bot_qq_id and _plugins.is_enabled("group_join_welcome"):
                    lcfg = _qq_sched.resolve_group_listening_config(gid, env=env_j)
                    if lcfg.get("join_listen", True):
                        join_cd = max(0.0, float(lcfg.get("join_cooldown_secs") if lcfg.get("join_cooldown_secs") is not None else 60.0))
                        join_batch = max(0.0, float(lcfg.get("join_batch_secs") if lcfg.get("join_batch_secs") is not None else 6.0))
                        if not self.coordinator.can_accept_join(gid, cooldown_secs=join_cd):
                            return
                        if join_batch <= 0.0:
                            self.coordinator.record_join(gid)
                            await self._dispatch_join_welcome(gid, [uid], ev_ts)
                        else:
                            pending_list = self._pending_join_users.setdefault(gid, [])
                            if uid not in pending_list:
                                pending_list.append(uid)
                            existing_task = self._join_batch_tasks.get(gid)
                            if existing_task is None or existing_task.done():
                                async def _flush_join_batch(_gid: str = gid, _delay: float = join_batch, _cd: float = join_cd) -> None:
                                    cur_task = asyncio.current_task()
                                    try:
                                        await asyncio.sleep(_delay)
                                        uids = self._pending_join_users.pop(_gid, [])
                                        if not uids or self._is_shutting_down():
                                            return
                                        if not self.coordinator.can_accept_join(_gid, cooldown_secs=_cd):
                                            return
                                        self.coordinator.record_join(_gid)
                                        await self._dispatch_join_welcome(_gid, uids, int(time.time()))
                                    except asyncio.CancelledError:
                                        return
                                    finally:
                                        if self._join_batch_tasks.get(_gid) is cur_task:
                                            self._join_batch_tasks.pop(_gid, None)

                                t_join = asyncio.create_task(_flush_join_batch())
                                self._join_batch_tasks[gid] = t_join
            return

        if (ntype == "notify" and sub == "poke") or ntype == "poke":
            target_id = self._safe_scalar_id(event.get("target_id"))
            user_id = self._safe_scalar_id(event.get("user_id"))
            if not self.bot_qq_id or target_id != self.bot_qq_id or not user_id or user_id == self.bot_qq_id:
                return
            if not _plugins.is_enabled("poke_wakeup"):
                return
            raw_gid = event.get("group_id")
            if raw_gid not in (None, "", 0, "0") and not self._safe_scalar_id(raw_gid):
                return
            gid = self._safe_scalar_id(raw_gid)
            is_group = bool(gid)
            ck = f"g:{gid}" if is_group else f"dm:{user_id}"
            env_p = self._get_env()
            ignored_bots = set(_env.split_csv(env_p.get("IGNORED_BOT_QQ_IDS", "2854196310")))
            if user_id in ignored_bots:
                return
            cooldown = 15.0
            if is_group:
                if not self._is_group_whitelisted(gid, env_p) or not _perm.is_group_enabled(gid):
                    return
                lcfg = _qq_sched.resolve_group_listening_config(gid, env=env_p)
                if not lcfg.get("poke_listen", True):
                    return
                raw_cd = lcfg.get("poke_cooldown_secs")
                cooldown = 15.0 if raw_cd is None else max(0.0, float(raw_cd))
            else:
                if not _env.coerce_bool(env_p.get("GUARD_POKE_LISTEN", "1"), True):
                    return
                if not bool(_plugins.get_setting("poke_wakeup", "allow_dm", True)):
                    return
            if not self.coordinator.can_accept_poke(ck, user_id, cooldown_secs=cooldown):
                return
            fake_ev = {
                "post_type": "message",
                "message_type": "group" if is_group else "private",
                "group_id": gid,
                "user_id": user_id,
                "message": "[戳了戳你]",
                "time": _onebot.sanitize_event_timestamp(event.get("time"), int(time.time())),
            }
            if self.coordinator.try_claim_loop(ck):
                try:
                    texts = _onebot.extract_message_texts(fake_ev, bot_qq_id=self.bot_qq_id)
                    task = asyncio.create_task(
                        self._run_chat_loop(ck, fake_ev, texts, is_ambient=False, is_poke=True)
                    )
                    self.coordinator.set_active_task(ck, task)
                    self._turn_tasks.add(task)
                    task.add_done_callback(self._turn_tasks.discard)
                except Exception:
                    self.coordinator.release_loop(ck)
                    raise
                self.coordinator.record_poke(ck, user_id, cooldown_secs=cooldown)
            else:
                accepted = await self._enqueue_busy(
                    ck,
                    fake_ev,
                    priority=1,
                    meta={
                        "is_ambient": False,
                        "is_poke": True,
                        "is_join": False,
                        "is_soft_call": False,
                        "is_followup": False,
                        "trigger_kind": "poke",
                    },
                )
                if accepted:
                    self.coordinator.record_poke(ck, user_id, cooldown_secs=cooldown)

    async def _dispatch_join_welcome(self, gid: str, uids: List[str], ev_ts: int) -> None:
        if not gid or not uids:
            return
        ck = f"g:{gid}"
        primary_uid = uids[-1]
        msg_text = (
            "[新成员入群]"
            if len(uids) == 1
            else f"[{len(uids)}位新成员入群: {', '.join(uids[:8])}]"
        )
        fake_ev = {
            "post_type": "message",
            "message_type": "group",
            "group_id": gid,
            "user_id": primary_uid,
            "join_user_ids": list(uids),
            "message": msg_text,
            "time": ev_ts,
        }
        if self.coordinator.try_claim_loop(ck):
            try:
                texts = _onebot.extract_message_texts(fake_ev, bot_qq_id=self.bot_qq_id)
                task = asyncio.create_task(
                    self._run_chat_loop(
                        ck, fake_ev, texts, is_ambient=False, is_poke=False, is_join=True
                    )
                )
                self.coordinator.set_active_task(ck, task)
                self._turn_tasks.add(task)
                task.add_done_callback(self._turn_tasks.discard)
            except Exception:
                self.coordinator.release_loop(ck)
                raise
        else:
            await self._enqueue_busy(
                ck,
                fake_ev,
                priority=1,
                meta={
                    "is_ambient": False,
                    "is_poke": False,
                    "is_join": True,
                    "is_soft_call": False,
                    "is_followup": False,
                    "trigger_kind": "join",
                },
            )

    # ------------------------------------------------------------------
    # Per-Chat Serialized Turn Loop
    # ------------------------------------------------------------------

    async def _run_chat_loop(
        self,
        chat_key: str,
        first_event: Dict[str, Any],
        first_texts: Dict[str, Any],
        *,
        is_ambient: bool = False,
        is_poke: bool = False,
        is_join: bool = False,
        is_soft_call: bool = False,
        is_followup: bool = False,
        first_coalesced_senders: Optional[List[str]] = None,
        first_coalesced_mids: Optional[List[str]] = None,
        first_batch_items: Optional[List[Dict[str, Any]]] = None,
        gather_ms: int = 0,
        first_meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        try:
            lock = self.coordinator.get_lock(chat_key)
            async with lock:
                cur_event: Optional[Dict[str, Any]] = first_event
                cur_texts: Optional[Dict[str, Any]] = first_texts
                cur_ambient = is_ambient
                cur_poke = is_poke
                cur_join = is_join
                cur_soft_call = is_soft_call
                cur_followup = is_followup
                cur_coalesced_senders: Optional[List[str]] = first_coalesced_senders
                cur_coalesced_mids: Optional[List[str]] = first_coalesced_mids
                cur_batch_items: Optional[List[Dict[str, Any]]] = first_batch_items

                # Optional idle gather window (Section 5.6, default 0 = disabled)
                if (
                    gather_ms > 0
                    and (not cur_ambient)
                    and (not cur_poke)
                    and (not cur_join)
                    and (not cur_followup)
                    and cur_event is not None
                    and not self._is_shutting_down()
                ):
                    try:
                        await asyncio.sleep(float(gather_ms) / 1000.0)
                    except asyncio.CancelledError:
                        return
                    if self._is_shutting_down():
                        return
                    if self.coordinator.has_queued(chat_key) and hasattr(self.coordinator, "prepend_pending"):
                        m_first = dict(first_meta or {})
                        self.coordinator.prepend_pending(
                            chat_key,
                            cur_event,
                            priority=int(m_first.get("priority", 1)),
                            meta=m_first,
                        )
                        gathered = self._pop_pending_batch(chat_key)
                        if gathered is not None:
                            cur_event, g_meta = gathered
                            cur_texts = None
                            cur_ambient = bool(g_meta.get("is_ambient", False))
                            cur_poke = bool(g_meta.get("is_poke", False))
                            cur_join = bool(g_meta.get("is_join", False))
                            cur_soft_call = bool(g_meta.get("is_soft_call", False))
                            cur_followup = bool(g_meta.get("is_followup", False))
                            raw_cs = g_meta.get("coalesced_sender_ids")
                            cur_coalesced_senders = [str(u) for u in raw_cs if str(u).strip()] if isinstance(raw_cs, list) else None
                            raw_cm = g_meta.get("coalesced_msg_ids")
                            cur_coalesced_mids = [str(m) for m in raw_cm if str(m).strip()] if isinstance(raw_cm, list) else None
                            raw_bi = g_meta.get("batch_items")
                            cur_batch_items = list(raw_bi) if isinstance(raw_bi, list) and len(raw_bi) >= 2 else None
                            abs_mids = g_meta.get("absorbed_ambient_mids")
                            if isinstance(abs_mids, list) and abs_mids:
                                _log(f"ambient_absorbed chat={chat_key} mids={','.join(str(x) for x in abs_mids)}")

                while cur_event is not None and not self._is_shutting_down():
                    if cur_batch_items and len(cur_batch_items) >= 2:
                        b_senders = {
                            str((it.get("event") or {}).get("user_id") or "").strip()
                            for it in cur_batch_items
                            if isinstance(it, dict)
                        }
                        b_senders.discard("")
                        _log(f"batch size={len(cur_batch_items)} senders={len(b_senders)} chat={chat_key}")
                    task = asyncio.current_task()
                    self.coordinator.set_active_task(chat_key, task)
                    try:
                        await self._execute_single_turn(
                            chat_key,
                            cur_event,
                            cur_texts
                            or _onebot.extract_message_texts(
                                cur_event,
                                bot_qq_id=self.bot_qq_id,
                                bot_msg_ids=self.bot_msg_ids,
                                sticker_vision_on=self._is_sticker_vision_on(),
                            ),
                            is_ambient=cur_ambient,
                            is_poke=cur_poke,
                            is_join=cur_join,
                            is_soft_call=cur_soft_call,
                            is_followup=cur_followup,
                            coalesced_sender_ids=cur_coalesced_senders,
                            coalesced_msg_ids=cur_coalesced_mids,
                            batch_items=cur_batch_items,
                        )
                    except asyncio.CancelledError:
                        _log(f"turn cancelled for {chat_key}")
                        break
                    except Exception as exc:
                        _log(f"turn error ({chat_key}): {_san.sanitize_error_text(exc)}")
                    finally:
                        self.coordinator.set_active_task(chat_key, None)

                    nxt = self._pop_pending_batch(chat_key)
                    if nxt is None:
                        break
                    cur_event, meta = nxt
                    cur_texts = None
                    cur_ambient = bool(meta.get("is_ambient", False))
                    cur_poke = bool(meta.get("is_poke", False))
                    cur_join = bool(meta.get("is_join", False))
                    cur_soft_call = bool(meta.get("is_soft_call", False))
                    cur_followup = bool(meta.get("is_followup", False))
                    raw_cs = meta.get("coalesced_sender_ids")
                    cur_coalesced_senders = [str(u) for u in raw_cs if str(u).strip()] if isinstance(raw_cs, list) else None
                    raw_cm = meta.get("coalesced_msg_ids")
                    cur_coalesced_mids = [str(m) for m in raw_cm if str(m).strip()] if isinstance(raw_cm, list) else None
                    raw_bi = meta.get("batch_items")
                    cur_batch_items = list(raw_bi) if isinstance(raw_bi, list) and len(raw_bi) >= 2 else None
                    abs_mids = meta.get("absorbed_ambient_mids")
                    if isinstance(abs_mids, list) and abs_mids:
                        _log(f"ambient_absorbed chat={chat_key} mids={','.join(str(x) for x in abs_mids)}")
        finally:
            if self.coordinator.get_active_task(chat_key) is asyncio.current_task():
                self.coordinator.set_active_task(chat_key, None)
            self.coordinator.release_loop(chat_key)
            if (
                (not self._is_shutting_down())
                and self.coordinator.has_queued(chat_key)
                and self.coordinator.try_claim_loop(chat_key)
            ):
                try:
                    nxt = self._pop_pending_batch(chat_key)
                    if nxt is None:
                        self.coordinator.release_loop(chat_key)
                    else:
                        nxt_ev, nxt_meta = nxt
                        nxt_texts = _onebot.extract_message_texts(
                            nxt_ev,
                            bot_qq_id=self.bot_qq_id,
                            bot_msg_ids=self.bot_msg_ids,
                            sticker_vision_on=self._is_sticker_vision_on(),
                        )
                        raw_cs = nxt_meta.get("coalesced_sender_ids")
                        nxt_cs = (
                            [str(u) for u in raw_cs if str(u).strip()] if isinstance(raw_cs, list) else None
                        )
                        raw_cm = nxt_meta.get("coalesced_msg_ids")
                        nxt_cm = (
                            [str(m) for m in raw_cm if str(m).strip()] if isinstance(raw_cm, list) else None
                        )
                        raw_bi = nxt_meta.get("batch_items")
                        nxt_bi = list(raw_bi) if isinstance(raw_bi, list) and len(raw_bi) >= 2 else None
                        abs_mids = nxt_meta.get("absorbed_ambient_mids")
                        if isinstance(abs_mids, list) and abs_mids:
                            _log(f"ambient_absorbed chat={chat_key} mids={','.join(str(x) for x in abs_mids)}")
                        resumed_task = asyncio.create_task(
                            self._run_chat_loop(
                                chat_key,
                                nxt_ev,
                                nxt_texts,
                                is_ambient=bool(nxt_meta.get("is_ambient", False)),
                                is_poke=bool(nxt_meta.get("is_poke", False)),
                                is_join=bool(nxt_meta.get("is_join", False)),
                                is_soft_call=bool(nxt_meta.get("is_soft_call", False)),
                                is_followup=bool(nxt_meta.get("is_followup", False)),
                                first_coalesced_senders=nxt_cs,
                                first_coalesced_mids=nxt_cm,
                                first_batch_items=nxt_bi,
                            )
                        )
                        self.coordinator.set_active_task(chat_key, resumed_task)
                        self._turn_tasks.add(resumed_task)
                        resumed_task.add_done_callback(self._turn_tasks.discard)
                except Exception:
                    self.coordinator.release_loop(chat_key)

    async def _execute_single_turn(
        self,
        chat_key: str,
        event: Dict[str, Any],
        texts: Dict[str, Any],
        *,
        is_ambient: bool = False,
        is_poke: bool = False,
        is_join: bool = False,
        is_soft_call: bool = False,
        is_followup: bool = False,
        coalesced_sender_ids: Optional[List[str]] = None,
        coalesced_msg_ids: Optional[List[str]] = None,
        batch_items: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        trace_id = _san.new_trace_id()
        e2e_timer = _san.StageTimer()
        _, is_group, group_id, user_id = _onebot.chat_key_from_event(event)

        env = self._get_env()
        ignored_bots = set(_env.split_csv(env.get("IGNORED_BOT_QQ_IDS", "2854196310")))
        if user_id in ignored_bots:
            return
        admin_ids = set(_env.split_csv(env.get("ADMIN_QQ_IDS", "")))

        batch_entries_list: List[Dict[str, Any]] = (
            list(batch_items) if (isinstance(batch_items, list) and len(batch_items) >= 2) else []
        )
        batch_size = len(batch_entries_list) if batch_entries_list else 1
        cur_ev_mid = str(event.get("message_id") or "").strip()

        distinct_sender_ids: List[str] = []
        if batch_entries_list:
            for bi in batch_entries_list:
                b_ev = bi.get("event") if isinstance(bi, dict) else None
                b_uid = str((b_ev or {}).get("user_id") or "").strip() if isinstance(b_ev, dict) else ""
                if b_uid and b_uid not in distinct_sender_ids:
                    distinct_sender_ids.append(b_uid)
        for u in (coalesced_sender_ids or ()):
            us = str(u or "").strip()
            if us and us not in distinct_sender_ids:
                distinct_sender_ids.append(us)
        if user_id and user_id not in distinct_sender_ids:
            distinct_sender_ids.append(user_id)

        batch_msg_ids: List[str] = []
        if batch_entries_list:
            for bi in batch_entries_list:
                b_ev = bi.get("event") if isinstance(bi, dict) else None
                b_mid = str((b_ev or {}).get("message_id") or "").strip() if isinstance(b_ev, dict) else ""
                if b_mid and b_mid not in batch_msg_ids:
                    batch_msg_ids.append(b_mid)
        for m in (coalesced_msg_ids or ()):
            ms = str(m or "").strip()
            if ms and ms not in batch_msg_ids:
                batch_msg_ids.append(ms)
        if cur_ev_mid and cur_ev_mid not in batch_msg_ids:
            batch_msg_ids.append(cur_ev_mid)

        # Cross-user coalescing privilege cap: a merged prompt only retains admin / global-admin
        # privileges if EVERY distinct sender whose text entered the prompt holds that privilege!
        sender_pool = list(distinct_sender_ids) or ([user_id] if user_id else [])
        is_global_admin = bool(sender_pool) and all(u in admin_ids for u in sender_pool)
        is_admin_dm = (not is_group) and is_global_admin

        # Resolve canonical actor_role in ("admin", "member", "autonomous") per bot_permissions.py
        # Ambiguous soft_call_wakeup and followup turns NEVER grant "admin" and are capped at "autonomous".
        g_admins = set(_perm.get_group_admins(group_id)) if is_group else set()
        is_any_admin = bool(sender_pool) and all((u in admin_ids or u in g_admins) for u in sender_pool)
        actor_role = _perm.infer_actor_role(
            is_any_admin,
            is_group,
            directly_addressed=(not is_ambient and not is_join and not is_soft_call and not is_followup),
            soft_calling=bool(is_soft_call or is_followup),
        )

        sess_row = await asyncio.to_thread(_store_sess.get_session, chat_key, db_path=self.runtime_db_path) or {}
        model = str(
            sess_row.get("model")
            or env.get("CODEBUDDY_CHAT_MODEL")
            or env.get("AGY_CHAT_MODEL")
            or _env.default_chat_model(env=env)
            or ""
        ).strip()
        thought_level = str(
            sess_row.get("thought_level")
            or (env.get("AGY_TASK_THOUGHT_LEVEL") if is_admin_dm else env.get("AGY_THOUGHT_LEVEL"))
            or ""
        ).strip()
        has_pending_summary = bool(str(sess_row.get("pending_summary") or "").strip())

        # Measure idle gap, prior turn count & prior context size BEFORE acquire_session updates last_active_ts!
        now_sec = int(time.time())
        last_active_ts = int(sess_row.get("last_active_ts") or 0)
        idle_gap = max(0, now_sec - last_active_ts) if last_active_ts > 0 else 0
        prev_sid = str(sess_row.get("active_agy_sid") or "").strip()
        prev_turns = max(0, int(sess_row.get("turns_since_rollover") or 0))
        prev_gen = int(sess_row.get("session_generation") or 1)
        summary_cutoff_row_id = int(sess_row.get("summary_cutoff_row_id") or 0)
        rollover_due = bool(sess_row.get("rollover_due"))
        ctx_entry = self._last_context_used.get(chat_key)
        prev_ctx = int(ctx_entry[1]) if (ctx_entry and prev_sid and ctx_entry[0] == prev_sid) else 0

        rollover_turns = _env.env_int("ROLLOVER_TURNS", ROLLOVER_TURN_THRESHOLD, min_val=1, env=env)
        rollover_ctx = _env.env_int("ROLLOVER_CTX", 40000, min_val=0, env=env)
        rollover_force_turns = _env.env_int("ROLLOVER_FORCE_TURNS", 40, min_val=1, env=env)
        rollover_force_ctx = _env.env_int("ROLLOVER_FORCE_CTX", 55000, min_val=0, env=env)
        unseen_max = _env.env_int("GROUP_UNSEEN_MAX", 10, min_val=1, max_val=50, env=env)

        if is_admin_dm:
            should_rotate = bool(
                (
                    has_pending_summary
                    and (
                        rollover_due
                        or (not prev_sid)
                        or prev_turns == 0
                        or prev_turns >= 20
                        or idle_gap >= 900
                    )
                )
                or prev_turns >= 35
                or (prev_turns >= 10 and prev_ctx >= 45000)
            )
        else:
            # P4 (Section 7.4): summary-ready rollover driven by rollover_due + force fallback + 1-shot seam defer
            normal_rotate = bool(
                has_pending_summary and (rollover_due or (not prev_sid) or prev_turns == 0)
            )
            force_rotate = bool(
                (prev_turns >= rollover_force_turns)
                or (rollover_force_ctx > 0 and prev_ctx >= rollover_force_ctx)
            )
            should_rotate = bool(normal_rotate or force_rotate)
            if (
                should_rotate
                and has_pending_summary
                and prev_sid
                and prev_turns > 0
                and summary_cutoff_row_id > 0
                and self._rollover_deferred_gen.get(chat_key) != prev_gen
            ):
                lag_count = await self._count_messages_after_row_id(chat_key, summary_cutoff_row_id)
                if lag_count > unseen_max:
                    self._rollover_deferred_gen[chat_key] = prev_gen
                    should_rotate = False
                    _log(
                        f"rollover_seam_defer chat={chat_key} gen={prev_gen} "
                        f"lag={lag_count} unseen_max={unseen_max}"
                    )
                    try:
                        latest_id = await asyncio.to_thread(
                            _store_msgs.get_latest_row_id, chat_key, db_path=self.runtime_db_path
                        )
                        await asyncio.to_thread(
                            _store_jobs.enqueue,
                            "rollover_summary",
                            {
                                "chat_key": chat_key,
                                "cutoff_row_id": latest_id,
                                "cutoff_ts": int(time.time()),
                                "session_generation": prev_gen,
                                "prewarm": False,
                            },
                            dedup_key=f"rollover:refresh:{chat_key}:g{prev_gen}",
                            db_path=self.runtime_db_path,
                        )
                    except Exception:
                        pass

        # Step 1: Resolve local-tool & privilege policy BEFORE acquiring session
        policy_snap = _perm.load_policy_snapshot()
        allow_local_tools = bool(
            is_admin_dm
            and _perm.is_allowed(
                "admin_dm_local_tools",
                actor_role=actor_role,
                group_id=None,
                is_dm=True,
                policy=policy_snap,
                is_global_admin=is_global_admin,
            )
        )
        # A P0-2 Path B: ALWAYS keep Admin DM isolated on _admin_slot (privileged=True, admin_gemini_dir,
        # on_privileged_taint active) even when allow_local_tools=False! Local tool capabilities and
        # _handle_admin_permission strictly enforce allow_local_tools=False separately.
        eff_privileged = bool(is_admin_dm)
        allow_rich_markdown = bool(is_admin_dm)

        # Step 2: Acquire/rotate ACP session FIRST so build_turn_prompt gets the true new sid & is_first_turn
        # (ACPSessionPool.acquire_session preserves pending_summary internally until turn completion!)
        acp_cli, sid, is_new = await self.acp_pool.acquire_session(
            chat_key,
            privileged=eff_privileged,
            allow_local_tools=allow_local_tools,
            model=model,
            thought_level=thought_level,
            force_new=should_rotate,
        )
        self._sid_to_chat_key[sid] = chat_key
        if is_admin_dm:
            self._turn_allow_local_tools[sid] = allow_local_tools
        if is_new:
            self._rollover_deferred_gen.pop(chat_key, None)
            self._rollover_triggered_gen.pop(chat_key, None)
            self._last_idle_summary_refresh.pop(chat_key, None)

        # Flush any fire-and-forget chatter archives for this chat before reading incremental delta history
        await self._flush_chat_archives(chat_key)

        # Resolve per-chat incremental history watermark (recovering persisted watermark across restarts)
        wm_entry = self._session_history_watermarks.get(chat_key)
        if (not is_new) and ((not wm_entry) or (wm_entry[0] != sid)):
            try:
                db_wm_sid, db_wm_ts, db_wm_mid = await asyncio.to_thread(
                    _store_sess.get_watermark, chat_key, db_path=self.runtime_db_path
                )
                if db_wm_sid == sid and db_wm_ts > 0.0:
                    wm_entry = (sid, float(db_wm_ts), str(db_wm_mid or ""))
                    self._session_history_watermarks[chat_key] = wm_entry
            except Exception:
                pass

        if is_new or (not wm_entry) or (wm_entry[0] != sid):
            self._session_history_watermarks.pop(chat_key, None)
            session_is_fresh = True
            since_ts = 0.0
            since_msg_id = ""
        else:
            session_is_fresh = False
            since_ts = float(wm_entry[1])
            since_msg_id = str(wm_entry[2] or "")

        seen_img_entry = self._session_seen_image_mids.get(chat_key)
        if is_new or (not seen_img_entry) or (seen_img_entry[0] != sid):
            self._session_seen_image_mids.pop(chat_key, None)
            cur_seen_image_mids: Set[str] = set()
        else:
            cur_seen_image_mids = set(seen_img_entry[1])

        seen_mem_entry = self._session_seen_members.get(chat_key)
        if is_new or session_is_fresh or (not seen_mem_entry) or (seen_mem_entry[0] != sid):
            self._session_seen_members.pop(chat_key, None)
            cur_seen_members: Optional[Set[str]] = None
        else:
            cur_seen_members = set(seen_mem_entry[1])

        # Recover per-session bot-sent message IDs (Section 4.3, persisted in sync_state sent:<chat_key>)
        sent_entry = self._session_turn_sent_mids.get(chat_key)
        if (not is_new) and ((not sent_entry) or (sent_entry[0] != sid)) and hasattr(_store_sess, "get_sent_mids"):
            try:
                db_sent = await asyncio.to_thread(
                    _store_sess.get_sent_mids, chat_key, expected_sid=sid, db_path=self.runtime_db_path
                )
                if db_sent:
                    sent_entry = (sid, list(db_sent)[-64:])
                    self._session_turn_sent_mids[chat_key] = sent_entry
            except Exception:
                pass
        if is_new or (not sent_entry) or (sent_entry[0] != sid):
            self._session_turn_sent_mids[chat_key] = (sid, [])
            cur_sent_mids: List[str] = []
        else:
            cur_sent_mids = list(sent_entry[1])

        # Per-session expanded merged-forward message IDs (Section 4.5, in-memory)
        seen_fwd_entry = self._session_seen_forward_mids.get(chat_key)
        if is_new or (not seen_fwd_entry) or (seen_fwd_entry[0] != sid):
            self._session_seen_forward_mids.pop(chat_key, None)
            cur_seen_fwd_mids: Set[str] = set()
        else:
            cur_seen_fwd_mids = set(seen_fwd_entry[1])

        # Compute causal cutoff & excluded message IDs (current/batch triggers + ALL still-queued messages per Section 5.1)
        cutoff_ts = (
            float(_onebot.sanitize_event_timestamp(event.get("time"), int(time.time())))
            if event.get("time") is not None
            else 0.0
        )
        exclude_msg_ids: Set[str] = set(batch_msg_ids)
        if hasattr(self.coordinator, "peek_queued_msg_ids"):
            exclude_msg_ids.update(self.coordinator.peek_queued_msg_ids(chat_key))
        else:
            pending_q = getattr(self.coordinator, "_queues", {}).get(chat_key)
            if pending_q:
                for p_item in list(pending_q):
                    p_ev = getattr(p_item, "event", None)
                    if isinstance(p_ev, dict):
                        p_mid = str(p_ev.get("message_id") or "").strip()
                        if p_mid:
                            exclude_msg_ids.add(p_mid)

        # Bounded lookup rounds: ambient=2 while under its hourly lookup cap (else 1),
        # soft_call/followup=2 (1 lookup + 1 final reply), direct/admin=3
        ambient_lookup_granted = False
        if is_ambient:
            ambient_lookup_granted = bool(is_group and self._ambient_lookup_allowed(group_id, env))
            max_rounds = 2 if ambient_lookup_granted else 1
        elif is_soft_call or is_followup:
            max_rounds = 2
        else:
            max_rounds = 3

        eff_mcp_pull = self._is_mcp_pull_enabled(env)
        multi_bubble_on = _env.env_bool("REPLY_MULTI_BUBBLE", True, env=env)
        ctx_media_v2 = _env.env_bool("CONTEXT_MEDIA_V2", True, env=env)

        # Step 3: Build V4 turn prompt with authoritative sid + incremental watermark + future cutoff + allow_lookup
        btp_kw: Dict[str, Any] = dict(
            event=event,
            texts=texts,
            chat_key=chat_key,
            is_group=is_group,
            group_id=group_id,
            user_id=user_id,
            bot_qq_id=self.bot_qq_id,
            napcat=self.napcat_http,
            actor_role=actor_role,
            is_global_admin=is_global_admin,
            is_admin_dm=is_admin_dm,
            is_ambient=is_ambient,
            is_soft_call=is_soft_call,
            is_poke=is_poke,
            is_join=is_join,
            is_first_turn=is_new,
            session_is_fresh=session_is_fresh,
            since_ts=since_ts,
            since_msg_id=since_msg_id,
            cutoff_ts=cutoff_ts,
            exclude_msg_ids=exclude_msg_ids,
            seen_image_mids=cur_seen_image_mids,
            allow_lookup=(1 < max_rounds),
            session_id=sid,
            env=env,
            runtime_db_path=self.runtime_db_path,
            mem_db_path=self.mem_db_path,
            normalize_image_fn=self.media_helper.normalize_image,
            trace_id=trace_id,
        )
        opt_btp_extras: Dict[str, Any] = {
            "seen_member_entries": cur_seen_members,
            "mcp_pull_enabled": eff_mcp_pull,
            "is_followup": is_followup,
            "sent_turn_mids": cur_sent_mids,
            "seen_forward_mids": cur_seen_fwd_mids,
            "batch_items": batch_entries_list or None,
            "multi_bubble_enabled": multi_bubble_on,
        }
        try:
            btp_params = inspect.signature(_qq_prompt.build_turn_prompt).parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in btp_params.values())
            for ek, ev_v in opt_btp_extras.items():
                if has_var_kw or ek in btp_params:
                    btp_kw[ek] = ev_v
        except (TypeError, ValueError):
            btp_kw.update(opt_btp_extras)
        prepared = await _qq_prompt.build_turn_prompt(**btp_kw)

        # Optional third-party plugin on_prompt_sections hook (always fenced + taints Admin DM)
        blocks = list(prepared.blocks)
        turn_taint_reasons = list(prepared.taint_reasons)
        if self.plugin_host.active_paths() and blocks and blocks[0].get("type") == "text":
            extra_secs, drop_turn = await self.plugin_host.run_hook(
                "on_prompt_sections",
                [],
                {
                    "chat_key": chat_key,
                    "is_group": is_group,
                    "is_dm": not is_group,
                    "is_admin": is_global_admin,
                    "group_id": group_id,
                    "sender_id": user_id,
                    "batch_senders": list(distinct_sender_ids),
                    "actor_role": actor_role,
                    "user_text": str(prepared.plain_text or texts.get("plain_text") or ""),
                    "directly_addressed": bool((not is_ambient) and (not is_soft_call) and (not is_followup)),
                    "is_lurking": bool(is_ambient),
                },
            )
            if drop_turn:
                return
            if isinstance(extra_secs, list):
                clean_secs = [
                    _san.neutralize_untrusted_delimiters(str(s).strip())
                    for s in extra_secs
                    if isinstance(s, str) and str(s).strip()
                ]
                if clean_secs:
                    blocks[0] = {
                        "type": "text",
                        "text": blocks[0]["text"] + "\n\n<data src=plugin>\n" + "\n".join(clean_secs) + "\n</data>",
                    }
                    if "third_party_plugin" not in turn_taint_reasons:
                        turn_taint_reasons.append("third_party_plugin")

        # Step 4: Synchronously record & persist untrusted_taint BEFORE invoking acp_cli.prompt() (MEM-C3)
        if turn_taint_reasons:
            if is_admin_dm:
                with self._mcp_lock:
                    self._runtime_taint.setdefault(sid, set()).update(turn_taint_reasons)
                    self._admin_allow_all_sids.discard(sid)
            await asyncio.to_thread(
                _store_sess.set_untrusted_taint, chat_key, turn_taint_reasons, db_path=self.runtime_db_path
            )
        eff_session_tainted = bool(turn_taint_reasons)
        if is_admin_dm and not eff_session_tainted:
            with self._mcp_lock:
                has_rt_taint = bool(self._runtime_taint.get(sid))
            if has_rt_taint:
                eff_session_tainted = True
            elif (not is_new) and isinstance(sess_row.get("untrusted_taint"), list) and sess_row["untrusted_taint"]:
                eff_session_tainted = True

        turn_timeout = float(
            env.get("ADMIN_DM_TIMEOUT_SECS", "360") if is_admin_dm else env.get("GROUP_TURN_TIMEOUT_SECS", "120")
        )
        envelope_expected = prepared.prompt_mode == "v4"

        # Inject 1-line <reply>...</reply> reminder if this chat missed envelope tags >= 2 consecutive turns
        if (
            envelope_expected
            and (not is_admin_dm)
            and self._envelope_miss_streaks.get(chat_key, 0) >= 2
            and blocks
            and blocks[0].get("type") == "text"
        ):
            blocks[0] = {
                "type": "text",
                "text": blocks[0]["text"]
                + "\n\n[格式提醒：请将发给对方的正文包裹在 <reply>...</reply> 内；不回复请只输出 <silent/>]",
            }

        # Step 5: Bounded Multi-Round Lookup Loop (MEM-C7, Round-2 P2-1, Carbon P0-1b/c)
        deadline = time.monotonic() + turn_timeout
        total_usage: Dict[str, int] = {
            "input_tokens": 0,
            "cached_read_tokens": 0,
            "cached_write_tokens": 0,
            "output_tokens": 0,
            "thought_tokens": 0,
            "total_tokens": 0,
        }
        has_any_usage = False
        latest_context_used = 0
        latest_context_size = 0
        seen_queries: Set[str] = set()
        loaded_skills: Set[str] = set(prepared.loaded_skills)
        cur_blocks = blocks
        decision: Optional[_outbound.OutboundDecision] = None
        reply_text = ""

        # Merge all batch senders into MCP peer_uids so lookup queries cover every speaker in the batch
        mcp_peer_uids: List[str] = list(prepared.peer_uids)
        for bu in distinct_sender_ids:
            if bu and bu != user_id and bu not in mcp_peer_uids:
                mcp_peer_uids.append(bu)
        allow_mcp_images = bool(
            ctx_media_v2 and (not is_ambient) and (not is_followup)
        )

        cur_slot_id = str(getattr(acp_cli, "slot_id", "") or "").strip()
        plugin_settings_snap = dict(_plugins.builtin_settings_snapshot())
        t_llm = time.perf_counter()
        for round_idx in range(1, max_rounds + 1):
            rem_timeout = deadline - time.monotonic()
            prompt_res: Any = None
            round_usage: Optional[Dict[str, Any]] = None
            err = ""
            round_mcp_calls = 0
            round_allow_mcp = bool(
                eff_mcp_pull and (round_idx < max_rounds) and ((not is_ambient) or ambient_lookup_granted)
            )
            if rem_timeout <= 1.0:
                if round_idx == 1:
                    err = "turn_timeout"
                else:
                    decision = _outbound.OutboundDecision("silent", "", _outbound.LookupBundle(), False, "lookup_timeout")
                    break
            else:
                with self._mcp_lock:
                    self._active_mcp_turns[sid] = {
                        "slot_id": cur_slot_id,
                        "allow_mcp_lookup": round_allow_mcp,
                        "allow_mcp_images": allow_mcp_images,
                        "calls": 0,
                        "refunds": 0,
                        "dup_skips": 0,
                        "seen_queries": set(),
                        "inflight_queries": set(),
                        "loaded_skills": set(),
                        "chat_key": chat_key,
                        "is_group": is_group,
                        "group_id": group_id,
                        "user_id": user_id,
                        "actor_role": actor_role,
                        "is_global_admin": is_global_admin,
                        "is_admin_dm": is_admin_dm,
                        "bot_qq_id": self.bot_qq_id,
                        "peer_uids": list(mcp_peer_uids),
                        "allowed_caps": set(prepared.allowed_caps),
                        "enabled_plugins": dict(prepared.enabled_plugins),
                        "plugin_settings": plugin_settings_snap,
                    }
                round_mcp_calls = 0
                try:
                    prompt_kw: Dict[str, Any] = {
                        "timeout": rem_timeout,
                        "allow_web_search": prepared.allow_web_search,
                        "allow_local_tools": allow_local_tools,
                    }
                    try:
                        p_sig = inspect.signature(acp_cli.prompt).parameters
                        if "allow_mcp_lookup" in p_sig or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in p_sig.values()
                        ):
                            prompt_kw["allow_mcp_lookup"] = round_allow_mcp
                    except (TypeError, ValueError):
                        prompt_kw["allow_mcp_lookup"] = round_allow_mcp
                    prompt_res = await acp_cli.prompt(sid, cur_blocks, **prompt_kw)
                finally:
                    with self._mcp_lock:
                        popped_mcp = self._active_mcp_turns.pop(sid, None)
                        if isinstance(popped_mcp, dict):
                            round_mcp_calls = int(popped_mcp.get("calls") or 0) + int(popped_mcp.get("refunds") or 0)
                reply_text, round_usage, err = prompt_res
                if isinstance(round_usage, dict) and round_usage:
                    has_any_usage = True
                    for uk in (
                        "input_tokens",
                        "cached_read_tokens",
                        "cached_write_tokens",
                        "output_tokens",
                        "thought_tokens",
                        "total_tokens",
                    ):
                        total_usage[uk] += max(0, int(round_usage.get(uk) or 0))
                    r_in = max(0, int(round_usage.get("input_tokens") or 0))
                    r_cr = max(0, int(round_usage.get("cached_read_tokens") or 0))
                    r_tot = max(0, int(round_usage.get("total_tokens") or 0))
                    ctx_v = max(0, int(round_usage.get("context_used") or 0))
                    ctx_sz = max(0, int(round_usage.get("context_size") or 0))
                    if ctx_sz > 0:
                        latest_context_size = ctx_sz
                    if ctx_v <= 0:
                        raw_ctx_est = (r_in + r_cr) if r_in > 0 else (r_cr or r_tot)
                        # Multi-step MCP tool turns sum cached_read_tokens across every internal LLM step;
                        # if ACP omitted usage_update.used, guard against 2x~5x cumulative billing inflation
                        # falsely triggering ROLLOVER_FORCE_CTX.
                        base_ctx = latest_context_used or prev_ctx
                        if round_mcp_calls > 0 and base_ctx > 0 and raw_ctx_est > int(base_ctx * 1.8):
                            ctx_v = base_ctx + r_in
                        else:
                            ctx_v = raw_ctx_est
                    if ctx_v > 0:
                        latest_context_used = ctx_v

            if err:
                llm_ms = int((time.perf_counter() - t_llm) * 1000)
                _log(f"trace={trace_id} chat={chat_key} acp_err={err} llm_ms={llm_ms}")
                if is_group and (is_ambient or is_followup):
                    self._record_coordinator_outcome(
                        group_id, is_ambient=is_ambient, is_followup=is_followup, is_silent=True,
                        replied_user_ids=distinct_sender_ids,
                    )
                if err in ("tool_call_aborted", "permission_request_rejected"):
                    self._session_history_watermarks.pop(chat_key, None)
                    self._session_seen_image_mids.pop(chat_key, None)
                    self._session_seen_members.pop(chat_key, None)
                    self._session_turn_sent_mids.pop(chat_key, None)
                    self._session_seen_forward_mids.pop(chat_key, None)
                    self._rollover_deferred_gen.pop(chat_key, None)
                    self._rollover_triggered_gen.pop(chat_key, None)
                    self._last_context_used.pop(chat_key, None)
                    self._silent_turn_streaks.pop(chat_key, None)
                    if hasattr(_store_sess, "clear_sent_mids"):
                        try:
                            await asyncio.to_thread(_store_sess.clear_sent_mids, chat_key, db_path=self.runtime_db_path)
                        except Exception:
                            pass
                    proc_tainted = bool(
                        getattr(prompt_res, "process_tainted", False)
                        or getattr(acp_cli, "process_tainted", False)
                        or (isinstance(round_usage, dict) and round_usage.get("process_tainted"))
                    )
                    if (
                        hasattr(self.acp_pool, "reset_session")
                        and (not eff_privileged)
                        and (not proc_tainted)
                    ):
                        await self.acp_pool.reset_session(chat_key)
                    else:
                        await self.acp_pool.mark_tainted_and_recycle(chat_key)
                return

            decision = _outbound.parse_model_output(
                reply_text,
                privileged=eff_privileged,
                allow_rich_markdown=allow_rich_markdown,
                is_ambient=is_ambient,
                is_soft_call=bool(is_soft_call or is_followup),
                envelope_expected=envelope_expected,
                allow_lookup=(round_idx < max_rounds),
                allow_follow_repeat=False,
            )

            if envelope_expected and not is_admin_dm:
                if decision.envelope_used:
                    self._envelope_miss_streaks[chat_key] = 0
                elif decision.kind in ("reply", "lookup") or decision.reason == "missing_envelope_ambient":
                    self._envelope_miss_streaks[chat_key] = self._envelope_miss_streaks.get(chat_key, 0) + 1

            if is_ambient and ambient_lookup_granted and round_idx == 1 and (
                decision.kind == "lookup" or round_mcp_calls > 0
            ):
                self._note_ambient_lookup(group_id)

            if decision.kind == "lookup" and round_idx < max_rounds:
                lookup_res = await _qq_lookup.execute_lookup_bundle(
                    decision.lookups,
                    chat_key=chat_key,
                    is_group=is_group,
                    group_id=group_id,
                    user_id=user_id,
                    actor_role=actor_role,
                    is_global_admin=is_global_admin,
                    bot_qq_id=self.bot_qq_id,
                    peer_uids=mcp_peer_uids,
                    allowed_caps=prepared.allowed_caps,
                    enabled_plugins=prepared.enabled_plugins,
                    runtime_db_path=self.runtime_db_path,
                    mem_db_path=self.mem_db_path,
                    napcat_tuple_call=self.actions.napcat_tuple_call,
                    seen_queries=seen_queries,
                    loaded_skills=loaded_skills,
                    normalize_image_fn=self.media_helper.normalize_image,
                )
                l_text = str(lookup_res.get("text") or "").strip()
                l_imgs = list(lookup_res.get("images") or [])
                l_exec = int(lookup_res.get("executed") or 0)
                if is_admin_dm and (l_exec > 0 or l_text or l_imgs or lookup_res.get("has_taint")):
                    new_taints = list(lookup_res.get("taint_reasons") or []) or ["lookup_result"]
                    with self._mcp_lock:
                        self._runtime_taint.setdefault(sid, set()).update(new_taints)
                        self._admin_allow_all_sids.discard(sid)
                    await asyncio.to_thread(
                        _store_sess.set_untrusted_taint, chat_key, new_taints, db_path=self.runtime_db_path
                    )
                    eff_session_tainted = True
                if l_text or l_imgs:
                    next_round = round_idx + 1
                    next_allow_lookup = next_round < max_rounds
                    followup_parts: List[str] = []
                    if prepared.prompt_mode == "v4" and prepared.status_header_params:
                        followup_hdr = _qq_prompt.render_v4_status_header_safe(
                            **prepared.status_header_params,
                            allow_lookup=next_allow_lookup,
                        )
                        if followup_hdr:
                            followup_parts.append(followup_hdr)
                    if l_text:
                        followup_parts.append(l_text)
                    if prepared.allow_web_search:
                        followup_parts.append(f"[{_qq_lookup.WEB_SEARCH_TIP}]")
                    if next_allow_lookup:
                        followup_parts.append(
                            "[以上为内部查询结果，请结合上述内容回复（用 <reply>...</reply> 包裹）；如仍缺关键信息可再查一次]"
                        )
                    else:
                        followup_parts.append(
                            "[以上为内部查询结果，请结合上述内容直接给出最终回复（用 <reply>...</reply> 包裹，无需重复查询）]"
                        )
                    followup_prompt = "\n\n".join(followup_parts)
                    cur_blocks = [{"type": "text", "text": followup_prompt}] + l_imgs
                    continue
                decision = _outbound.OutboundDecision("silent", "", _outbound.LookupBundle(), False, "empty_lookup_result")
                break
            break

        # Turn completed without ACP error or upstream error -> advance watermark, seen images, forwards & members
        is_upstream_err = decision is not None and decision.kind == "upstream_error"
        if prepared.history_watermark_ts > 0.0 and not is_upstream_err:
            wm_val_ts = float(prepared.history_watermark_ts)
            wm_val_mid = str(prepared.history_watermark_msg_id or "")
            self._session_history_watermarks[chat_key] = (sid, wm_val_ts, wm_val_mid)
            try:
                await asyncio.to_thread(
                    _store_sess.set_watermark,
                    chat_key,
                    sid,
                    wm_val_ts,
                    wm_val_mid,
                    db_path=self.runtime_db_path,
                )
            except Exception:
                pass
        if prepared.attached_image_mids and not is_upstream_err:
            updated_seen = set(cur_seen_image_mids)
            updated_seen.update(prepared.attached_image_mids)
            if len(updated_seen) > 128:
                updated_seen = set(list(updated_seen)[-96:])
            self._session_seen_image_mids[chat_key] = (sid, updated_seen)
        expanded_fwd_mids = list(getattr(prepared, "expanded_forward_mids", None) or ())
        if expanded_fwd_mids and not is_upstream_err:
            updated_fwds = set(cur_seen_fwd_mids)
            updated_fwds.update(expanded_fwd_mids)
            if len(updated_fwds) > 128:
                updated_fwds = set(list(updated_fwds)[-96:])
            self._session_seen_forward_mids[chat_key] = (sid, updated_fwds)
        emitted_members = list(getattr(prepared, "emitted_member_entries", None) or ())
        if emitted_members and not is_upstream_err:
            updated_members = set(cur_seen_members or ())
            for m_tok in emitted_members:
                uid_prefix = m_tok.split(":", 1)[0] + ":"
                for old_tok in [x for x in updated_members if x.startswith(uid_prefix) and x != m_tok]:
                    updated_members.discard(old_tok)
                updated_members.add(m_tok)
            if len(updated_members) > 256:
                updated_members = set(list(updated_members)[-192:])
            self._session_seen_members[chat_key] = (sid, updated_members)
        if latest_context_used > 0 and not is_upstream_err:
            self._last_context_used[chat_key] = (sid, int(latest_context_used))

        llm_ms = int((time.perf_counter() - t_llm) * 1000)
        usage: Optional[Dict[str, int]] = total_usage if has_any_usage else None

        # Execute 3-Phase Plan → Validate → Commit outbound reply (with multi-bubble & cancel-safe accounting)
        postprocess_hook = None
        if self.plugin_host.active_paths():
            _loop = asyncio.get_running_loop()
            _hook_ctx = {
                "chat_key": chat_key,
                "is_group": is_group,
                "is_dm": not is_group,
                "is_admin": is_global_admin,
                "group_id": group_id,
                "sender_id": user_id,
                "actor_role": actor_role,
            }

            def _run_postprocess_sync(prose_txt: str):
                fut = asyncio.run_coroutine_threadsafe(
                    self.plugin_host.run_hook("on_response_postprocess", prose_txt, _hook_ctx),
                    _loop,
                )
                return fut.result(timeout=15.0)

            postprocess_hook = _run_postprocess_sync

        # A P0-2 Path A: refresh session taint RIGHT BEFORE process_model_reply so mid-turn web/MCP taint
        # (recorded via _on_privileged_taint or persisted in runtime.db) IMMEDIATELY blocks
        # [[QQ:image url=...]] and [[QQ:approve_join|reject_join]] in the SAME turn!
        with self._mcp_lock:
            rt_tainted_now = bool(self._runtime_taint.get(sid))
        eff_session_tainted = bool(eff_session_tainted or rt_tainted_now)
        if is_admin_dm and not eff_session_tainted:
            try:
                taint_row = await asyncio.to_thread(
                    _store_sess.get_session, chat_key, db_path=self.runtime_db_path
                )
                if (
                    taint_row
                    and isinstance(taint_row.get("untrusted_taint"), list)
                    and taint_row["untrusted_taint"]
                ):
                    eff_session_tainted = True
            except Exception:
                eff_session_tainted = True

        # Compute max_bubbles per Section 6.1
        reply_max_bubbles = _env.env_int("REPLY_MAX_BUBBLES", 4, min_val=1, max_val=8, env=env)
        reply_single_max = _env.env_int("REPLY_SINGLE_MAX_BUBBLES", 1, min_val=1, max_val=4, env=env)
        bubble_gap_ms = _env.env_int("REPLY_BUBBLE_GAP_MS", 800, min_val=0, max_val=10000, env=env)
        distinct_cnt = max(1, len(distinct_sender_ids))
        if is_ambient or (not multi_bubble_on):
            eff_max_bubbles = 1
        elif batch_size >= 2 and distinct_cnt >= 2:
            eff_max_bubbles = max(1, min(distinct_cnt, reply_max_bubbles))
        else:
            eff_max_bubbles = max(1, min(reply_single_max, reply_max_bubbles))

        sent_bubble_texts: List[str] = []
        sent_bubble_mids: List[str] = []
        any_bubble_sent = False

        def _record_sent_mid_local(mid_val: str) -> None:
            m_s = str(mid_val or "").strip()
            if not m_s:
                return
            if m_s not in sent_bubble_mids:
                sent_bubble_mids.append(m_s)
            try:
                self.bot_msg_ids.add(m_s)
            except Exception:
                pass
            ent = self._session_turn_sent_mids.get(chat_key)
            lst = list(ent[1]) if (ent and ent[0] == sid) else []
            if m_s in lst:
                lst.remove(m_s)
            lst.append(m_s)
            self._session_turn_sent_mids[chat_key] = (sid, lst[-64:])

        def _on_bubble_sent(mid_val: str, text_val: str, kind: str = "text") -> None:
            nonlocal any_bubble_sent
            m_s = str(mid_val or "").strip()
            t_s = str(text_val or "").strip()
            if m_s:
                any_bubble_sent = True
                _record_sent_mid_local(m_s)
            if kind == "text" and t_s:
                any_bubble_sent = True
                sent_bubble_texts.append(t_s)

        async def _shielded(coro: Any) -> Any:
            try:
                return await asyncio.shield(coro)
            except asyncio.CancelledError:
                return None
            except Exception:
                return None

        t_post = time.perf_counter()
        out_res: Dict[str, Any] = {}
        cancelled_mid_send = False
        try:
            pmr_kw: Dict[str, Any] = dict(
                raw_reply=reply_text,
                chat_key=chat_key,
                is_group=is_group,
                group_id=group_id,
                user_id=user_id,
                actor_role=actor_role,
                is_global_admin=is_global_admin,
                reply_to_id=str(event.get("message_id") or "") if (is_group and not is_ambient and batch_size < 2) else "",
                inbound_images=prepared.downloaded_images,
                is_ambient=is_ambient,
                is_soft_call=bool(is_soft_call or is_followup),
                is_join=is_join,
                has_untrusted_taint=eff_session_tainted,
                envelope_expected=envelope_expected,
                allow_rich_markdown=allow_rich_markdown,
                preparsed_decision=decision,
                postprocess_hook=postprocess_hook,
            )
            pmr_extras: Dict[str, Any] = {
                "batch_msg_ids": list(batch_msg_ids),
                "max_bubbles": eff_max_bubbles,
                "bubble_gap_ms": bubble_gap_ms,
                "on_sent": _on_bubble_sent,
                "is_batch_turn": bool(batch_size >= 2),
                "multi_bubble_enabled": multi_bubble_on,
            }
            try:
                pmr_params = inspect.signature(self.actions.process_model_reply).parameters
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in pmr_params.values())
                for ek, ev_v in pmr_extras.items():
                    if has_var_kw or ek in pmr_params:
                        pmr_kw[ek] = ev_v
            except (TypeError, ValueError):
                pmr_kw.update(pmr_extras)
            out_res = await self.actions.process_model_reply(**pmr_kw)
        except asyncio.CancelledError:
            cancelled_mid_send = True
            raise
        finally:
            post_ms = int((time.perf_counter() - t_post) * 1000)

            # Merge any returned message_ids/media_message_ids (covers legacy mocks that skip on_sent)
            for m_cand in list(out_res.get("message_ids") or ()) + list(out_res.get("media_message_ids") or ()):
                _record_sent_mid_local(str(m_cand or ""))
            if out_res.get("message_id"):
                _record_sent_mid_local(str(out_res.get("message_id") or ""))

            # Persist updated sent_mids into runtime.db:sync_state (Section 4.3 & 6.5)
            if sent_bubble_mids and hasattr(_store_sess, "save_sent_mids"):
                ent_now = self._session_turn_sent_mids.get(chat_key)
                mids_to_save = list(ent_now[1]) if (ent_now and ent_now[0] == sid) else list(sent_bubble_mids)
                await _shielded(
                    asyncio.to_thread(
                        _store_sess.save_sent_mids,
                        chat_key,
                        sid,
                        mids_to_save,
                        max_items=64,
                        db_path=self.runtime_db_path,
                    )
                )

            clean_sent = str(out_res.get("clean_text") or "").strip() or "\n".join(sent_bubble_texts).strip()
            sent_flag = bool(out_res.get("sent") or any_bubble_sent or sent_bubble_texts)
            acted = bool(sent_flag or ((out_res.get("meta") or {}).get("any_action_executed")))
            is_turn_silent = bool((not acted) and (out_res.get("silent") or (not sent_flag)))

            if is_group:
                self._record_coordinator_outcome(
                    group_id,
                    is_ambient=is_ambient,
                    is_followup=is_followup,
                    is_silent=is_turn_silent,
                    replied_user_ids=distinct_sender_ids,
                )
                if (is_ambient or is_followup) and sent_flag:
                    await _shielded(self._inc_counter("non_mention_reply", group_id))

            # Record exact multi-round token usage with latest context_used & batch_size (Section 5.3 & 6.5)
            if usage:
                await _shielded(
                    asyncio.to_thread(
                        _store_tokens.record_usage,
                        usage=usage,
                        session_key=chat_key,
                        chat_type="group" if is_group else "dm",
                        group_id=group_id if is_group else "",
                        sender_id=user_id,
                        sender_name=prepared.sender_name,
                        agent_session_id=sid,
                        source="chat",
                        model=model,
                        thought_level=thought_level,
                        duration_ms=llm_ms,
                        is_silent=is_turn_silent,
                        response_len=0 if is_turn_silent else len(clean_sent),
                        is_ambient=is_ambient,
                        context_used=latest_context_used,
                        context_size=latest_context_size,
                        batch_size=batch_size,
                        external_key=f"core:{trace_id}",
                        db_path=self.runtime_db_path,
                    )
                )

            # Record assistant reply into memory.db:raw_messages (including partial sends before /stop cancel!)
            if (
                sent_flag
                and clean_sent
                and not (out_res.get("meta") or {}).get("upstream_error_fallback")
                and _env.coerce_bool(env.get("USER_MEMORY_ENABLED", "1"), True)
                and _plugins.is_enabled("memory_extraction")
            ):
                first_mid = (
                    str(out_res.get("message_id") or "")
                    or (sent_bubble_mids[0] if sent_bubble_mids else "")
                    or trace_id
                )
                await _shielded(
                    asyncio.to_thread(
                        _mem_ingest.record_message,
                        chat_key=chat_key,
                        role="assistant",
                        text=clean_sent,
                        sender_uid=self.bot_qq_id or "bot",
                        sender_name=_env.resolve_bot_name(env=env),
                        is_group=is_group,
                        group_id=group_id if is_group else "",
                        ts=int(time.time()),
                        db_path=self.mem_db_path,
                        event_uid=f"{chat_key}:out:{first_mid}",
                        privileged=is_admin_dm,
                    )
                )

            # Update turn counter & trigger P4 rollover summary (shielded so /stop preserves turn accounting!)
            cur_sess = (
                await _shielded(asyncio.to_thread(_store_sess.get_session, chat_key, db_path=self.runtime_db_path))
                or {}
            )
            base_turns = max(0, int(cur_sess.get("turns_since_rollover") or 0))
            if is_new:
                self._silent_turn_streaks[chat_key] = 0
                next_turns = 1
            elif is_upstream_err:
                next_turns = base_turns
            elif is_ambient and is_turn_silent:
                streak = self._silent_turn_streaks.get(chat_key, 0) + 1
                if streak >= 3:
                    self._silent_turn_streaks[chat_key] = 0
                    next_turns = base_turns + 1
                else:
                    self._silent_turn_streaks[chat_key] = streak
                    next_turns = base_turns
            else:
                self._silent_turn_streaks[chat_key] = 0
                next_turns = base_turns + 1

            consumed_summary = bool((is_new or session_is_fresh) and has_pending_summary and (not is_upstream_err))
            unconsumed_summary_remains = bool(
                str(cur_sess.get("pending_summary") or "").strip() and (not consumed_summary)
            )

            if is_admin_dm:
                want_hard_rollover = (next_turns >= 35) or (next_turns >= 10 and latest_context_used >= 45000)
                want_prewarm = (not want_hard_rollover) and (next_turns >= 18)
                updated_sess = (
                    await _shielded(
                        asyncio.to_thread(
                            _store_sess.upsert_session,
                            chat_key,
                            turns_since_rollover=next_turns,
                            rollover_due=bool(want_hard_rollover),
                            clear_pending_summary=consumed_summary,
                            db_path=self.runtime_db_path,
                        )
                    )
                    or {}
                )
                if (want_hard_rollover or want_prewarm) and (not unconsumed_summary_remains):
                    gen = int(updated_sess.get("session_generation") or 0)
                    latest_id = (
                        await _shielded(
                            asyncio.to_thread(_store_msgs.get_latest_row_id, chat_key, db_path=self.runtime_db_path)
                        )
                        or 0
                    )
                    is_prewarm_job = bool(want_prewarm and not want_hard_rollover)
                    dkey = f"rollover:prewarm:{chat_key}:g{gen}" if is_prewarm_job else f"rollover:{chat_key}:g{gen}"
                    await _shielded(
                        asyncio.to_thread(
                            _store_jobs.enqueue,
                            "rollover_summary",
                            {
                                "chat_key": chat_key,
                                "cutoff_row_id": latest_id,
                                "cutoff_ts": int(time.time()),
                                "session_generation": gen,
                                "prewarm": is_prewarm_job,
                            },
                            dedup_key=dkey,
                            db_path=self.runtime_db_path,
                        )
                    )
            else:
                # P4 (Section 7.4): no prewarm; trigger summary once per generation; worker marks rollover_due=True
                upsert_kw: Dict[str, Any] = dict(
                    turns_since_rollover=next_turns,
                    clear_pending_summary=consumed_summary,
                    db_path=self.runtime_db_path,
                )
                if consumed_summary or is_new:
                    upsert_kw["rollover_due"] = False
                updated_sess = (
                    await _shielded(asyncio.to_thread(_store_sess.upsert_session, chat_key, **upsert_kw))
                    or {}
                )
                want_summary_job = (not is_upstream_err) and (
                    (next_turns >= rollover_turns)
                    or (next_turns >= 12 and rollover_ctx > 0 and latest_context_used >= rollover_ctx)
                )
                if want_summary_job and (not unconsumed_summary_remains):
                    gen = int(updated_sess.get("session_generation") or 1)
                    if self._rollover_triggered_gen.get(chat_key) != gen:
                        latest_id = (
                            await _shielded(
                                asyncio.to_thread(_store_msgs.get_latest_row_id, chat_key, db_path=self.runtime_db_path)
                            )
                            or 0
                        )
                        await _shielded(
                            asyncio.to_thread(
                                _store_jobs.enqueue,
                                "rollover_summary",
                                {
                                    "chat_key": chat_key,
                                    "cutoff_row_id": latest_id,
                                    "cutoff_ts": int(time.time()),
                                    "session_generation": gen,
                                    "prewarm": False,
                                },
                                dedup_key=f"rollover:{chat_key}:g{gen}",
                                db_path=self.runtime_db_path,
                            )
                        )
                        self._rollover_triggered_gen[chat_key] = gen

            e2e_ms = e2e_timer.elapsed_ms()
            stage_summary = {
                **prepared.stage_ms,
                "llm_ms": llm_ms,
                "post_ms": post_ms,
                "e2e_ms": e2e_ms,
            }
            sup_reason = str(out_res.get("suppress_reason") or "").strip()
            sup_tag = f" suppress={sup_reason}" if sup_reason else ""
            cancel_tag = " cancelled=1" if cancelled_mid_send else ""
            _log(
                f"trace={trace_id} chat={chat_key} role={actor_role} sent={sent_flag} "
                f"silent={is_turn_silent} batch={batch_size}{sup_tag}{cancel_tag} "
                f"tokens={(usage or {}).get('total_tokens', 0)} stages={stage_summary}"
            )
            self.event_bus.publish(
                "turn",
                {
                    "trace_id": trace_id,
                    "chat_key": chat_key,
                    "sender_name": prepared.sender_name,
                    "batch_size": batch_size,
                    "sent": sent_flag,
                    "silent": is_turn_silent,
                    "cancelled": cancelled_mid_send,
                    "tokens": int((usage or {}).get("total_tokens", 0)),
                    "stages": stage_summary,
                },
            )

    def _record_coordinator_outcome(
        self,
        group_id: str,
        *,
        is_ambient: bool = False,
        is_followup: bool = False,
        is_silent: bool = False,
        replied_user_ids: Optional[List[str]] = None,
    ) -> None:
        fn = self.coordinator.record_turn_outcome
        kw: Dict[str, Any] = {"is_ambient": is_ambient, "is_silent": is_silent}
        try:
            params = inspect.signature(fn).parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if has_var_kw or "is_followup" in params:
                kw["is_followup"] = is_followup
            if has_var_kw or "replied_user_ids" in params:
                kw["replied_user_ids"] = replied_user_ids
        except (TypeError, ValueError):
            kw["is_followup"] = is_followup
            kw["replied_user_ids"] = replied_user_ids
        fn(group_id, **kw)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._stop_ev = asyncio.Event()
        self._stopping = False
        os.makedirs(self.run_dir, exist_ok=True)
        if hasattr(_qq_sched, "warn_deprecated_env_keys"):
            try:
                _qq_sched.warn_deprecated_env_keys(self._get_env(), _log)
            except Exception:
                pass
        with _locks.file_lock(self.lock_path, exclusive=True, timeout=5.0):
            _rdb.init_db(self.runtime_db_path)
            _mem_db.init_db(self.mem_db_path)
            if self.enable_control_api:
                self.start_control_api()
            await asyncio.to_thread(self._sync_sandbox_files)

            self._refresh_loop_status_cache()

            tasks: List[asyncio.Task] = [asyncio.create_task(self._health_loop(), name="core-health")]
            if self.enable_ws:
                tasks.append(asyncio.create_task(self.ws_client.run_forever(), name="core-napcat-ws"))

            _log(f"started pid={os.getpid()} bot_qq={self.bot_qq_id or 'auto'} api_port={self.api_port}")
            try:
                await self._stop_ev.wait()
            finally:
                self._stopping = True
                self.event_bus.close()
                await self.ws_client.stop()
                extra_tasks = list(self._join_batch_tasks.values()) + list(self._non_at_timers.values())
                self._non_at_pending.clear()
                for t in list(tasks) + list(self._turn_tasks) + extra_tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, *self._turn_tasks, *extra_tasks, return_exceptions=True)
                await self.acp_pool.stop_all()
                await self.media_helper.stop()
                await self.plugin_host.stop()
                all_arch = [f for flist in self._archive_futures.values() for f in flist if not f.done()]
                self._archive_futures.clear()
                if all_arch:
                    try:
                        await asyncio.to_thread(concurrent.futures.wait, all_arch, timeout=2.0)
                    except Exception:
                        pass
                await asyncio.to_thread(self._shutdown_archive_executor)
                await asyncio.to_thread(self.stop_control_api)
                self.napcat_http.close()
                _log("shutdown complete")


def main() -> None:
    os.environ["HAKIMI_DISABLE_HOST_CUSTOM_PLUGINS"] = "1"
    daemon = HakimiCoreDaemon()

    def _on_sig(signum: int, _frame: Any) -> None:
        daemon.request_shutdown(f"sig_{signum}")

    signal.signal(signal.SIGINT, _on_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_sig)

    asyncio.run(daemon.run())


if __name__ == "__main__":
    main()

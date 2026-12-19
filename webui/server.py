#!/usr/bin/env python3
"""Local HTTP + SSE Server for QQ Bot「哈基米」Web UI (Python 3.9 stdlib only).

Usage:
    python3 -m webui.server
    python3 webui/server.py --host 127.0.0.1 --port 8765
"""

import argparse
import base64
import hashlib
import hmac
import html
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import signal
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if __package__ in (None, ""):
    _PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _PROJECT_ROOT not in sys.path:
        sys.path.insert(0, _PROJECT_ROOT)
    from webui import control_client, napcat_api, services, stores  # noqa: E402
else:
    from . import control_client, napcat_api, services, stores  # noqa: E402

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
MAX_BODY_BYTES = 5 * 1024 * 1024  # 5 MB safety limit
MAX_STICKER_UPLOAD_BYTES = 18 * 1024 * 1024  # 18 MB limit for base64 sticker uploads
MAX_VOICE_UPLOAD_BYTES = 24 * 1024 * 1024  # 24 MB limit for base64 MP3/WAV voice uploads
MAX_SSE_CONNECTIONS = 16
MAX_SSE_LINE_BYTES = 65536
REQUEST_SOCKET_TIMEOUT = 30.0
AUTH_COOKIE_NAME = "hajimi_webui_token"

_ALLOWED_STICKER_MIMES = frozenset({
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/bmp",
})

_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}

_SHUTDOWN_EVENT = threading.Event()
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_READONLY_POST_PATHS = frozenset({
    "/api/tools/test-repeat",
    "/api/permissions/evaluate",
    "/api/group-requests/policy/test",
})
_CORE_RELOAD_EXACT_PATHS = frozenset({
    "/api/config",
    "/api/config/env",
    "/api/config/sync-toml",
    "/api/workbench",
    "/api/napcat/whitelist",
    "/api/group-requests/policy",
    "/api/permissions",
    "/api/permissions/template",
    "/api/permissions/reset",
    "/api/plugins",
    "/api/plugins/preset",
    "/api/plugins/reset",
    "/api/plugins/rescan",
    "/api/persona",
    "/api/persona/gemini",
    "/api/settings",
    "/api/groups",
    "/api/skills",
    "/api/env",
    "/api/bot/reload",
})
_CORE_RELOAD_PREFIX_PATHS = (
    "/api/permissions/groups/",
    "/api/plugins/",
)


def _should_reload_core_for_path(req_path):
    """Return True ONLY for routes that mutate hakimi-core config/policy/persona/plugins."""
    norm = str(req_path or "").strip().rstrip("/")
    if not norm:
        return False
    if norm in _CORE_RELOAD_EXACT_PATHS:
        return True
    return any(norm.startswith(pfx) for pfx in _CORE_RELOAD_PREFIX_PATHS)
_ASCII_PORT_RE = re.compile(r"^[0-9]+$")
_LOG_QUERY_TOKEN_RE = re.compile(r"([?&](?:token|code)=)[^&\s]+", re.IGNORECASE)


def _build_csp_header():
    """Build a practical CSP allowing 'self' + static HTML inline theme script hashes."""
    script_src = "'self'"
    hashes = []
    seen_hashes = set()
    for fname in ("index.html", "join-monitor.html"):
        html_path = os.path.join(STATIC_DIR, fname)
        try:
            with open(html_path, "r", encoding="utf-8") as f:
                html = f.read()
            for m in re.finditer(r"<script(?:\s+[^>]*)?>([\s\S]*?)</script>", html, re.IGNORECASE):
                tag_open_end = html.find(">", m.start())
                tag_open = html[m.start():tag_open_end + 1] if tag_open_end != -1 else ""
                if re.search(r"\bsrc\s*=", tag_open, re.IGNORECASE):
                    continue
                body = m.group(1)
                if body and body.strip():
                    digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii")
                    token = f"'sha256-{digest}'"
                    if token not in seen_hashes:
                        seen_hashes.add(token)
                        hashes.append(token)
        except OSError:
            pass
    if hashes:
        script_src = "'self' " + " ".join(hashes)
    return (
        f"default-src 'self'; "
        f"script-src {script_src}; "
        f"style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' data: blob: https: http:; "
        f"media-src 'self' data: blob:; "
        f"font-src 'self' data:; "
        f"connect-src 'self'; "
        f"frame-src 'self' http://127.0.0.1:* http://localhost:*; "
        f"object-src 'none'; "
        f"base-uri 'self'; "
        f"form-action 'self'; "
        f"frame-ancestors 'self'"
    )


_CSP_HEADER = _build_csp_header()


def _reject_json_constant(token):
    raise ValueError(f"Disallowed JSON constant: {token}")


def _is_truthy_env(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _is_loopback_bind_host(host):
    h = str(host or "").strip().lower().strip("[]")
    if not h:
        return True
    if h in ("127.0.0.1", "localhost", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(h.split("%", 1)[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return ip.is_loopback
    except ValueError:
        return False


def _is_loopback_peer(peer_ip):
    s = str(peer_ip or "").strip().strip("[]").split("%", 1)[0]
    if not s:
        return False
    try:
        ip = ipaddress.ip_address(s)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return ip.is_loopback
    except ValueError:
        return False


def _get_webui_token_path():
    return os.path.join(services.RUN_DIR, "webui.token")


def _load_or_create_webui_token(token_path=None):
    """Return (token, token_file_path_or_empty) using WEBUI_AUTH_TOKEN env or persistent 0o600 token file."""
    env_tok = os.environ.get("WEBUI_AUTH_TOKEN", "").strip()
    if env_tok and not any(ch.isspace() or ord(ch) < 32 for ch in env_tok):
        return env_tok, ""

    tpath = token_path or _get_webui_token_path()
    try:
        if os.path.isfile(tpath):
            with open(tpath, "r", encoding="utf-8-sig") as f:
                existing = f.read().strip()
            if existing and len(existing) >= 16 and not any(ch.isspace() or ord(ch) < 32 for ch in existing):
                if os.name != "nt":
                    try:
                        os.chmod(tpath, 0o600)
                    except OSError:
                        pass
                return existing, tpath
    except OSError:
        pass

    tok = secrets.token_hex(32)
    try:
        parent = os.path.dirname(os.path.abspath(tpath))
        if parent:
            os.makedirs(parent, exist_ok=True)
        stores._atomic_write_text(tpath, tok + "\n", mode=0o600)
        return tok, tpath
    except OSError:
        return tok, ""


def _parse_host_header(raw_host):
    """Parse HTTP Host header into (normalized_host, port_or_None); return (None, None) if invalid."""
    h = str(raw_host or "").strip().lower()
    if not h or any(c in h for c in (" ", "\t", "\r", "\n", "/", "\\", "@", "?", "#")):
        return None, None
    if h.startswith("["):
        end = h.find("]")
        if end == -1:
            return None, None
        host = h[: end + 1]
        rest = h[end + 1 :]
        if not rest:
            return host, None
        if not rest.startswith(":"):
            return None, None
        port_s = rest[1:]
        if not _ASCII_PORT_RE.match(port_s):
            return None, None
        port = int(port_s)
        return (host, port) if 1 <= port <= 65535 else (None, None)
    if ":" in h:
        host, port_s = h.rsplit(":", 1)
        if not host or ":" in host or not _ASCII_PORT_RE.match(port_s):
            return None, None
        port = int(port_s)
        return (host, port) if 1 <= port <= 65535 else (None, None)
    return h, None


_LOGIN_FAIL_LOCK = threading.Lock()
_LOGIN_FAIL_LOG = {}  # ip -> [monotonic_ts, ...]
_LOGIN_MAX_FAILS = 10
_LOGIN_WINDOW_SECS = 60.0

_EXCHANGE_CODE_LOCK = threading.Lock()
_EXCHANGE_CODES = {}  # code -> expire_monotonic_ts
_EXCHANGE_CODE_TTL_SECS = 60.0


def _check_login_rate_limit(client_ip):
    ip = str(client_ip or "unknown")
    now = time.monotonic()
    with _LOGIN_FAIL_LOCK:
        stamps = [t for t in _LOGIN_FAIL_LOG.get(ip, []) if (now - t) < _LOGIN_WINDOW_SECS]
        _LOGIN_FAIL_LOG[ip] = stamps
        return len(stamps) < _LOGIN_MAX_FAILS


def _record_login_failure(client_ip):
    ip = str(client_ip or "unknown")
    now = time.monotonic()
    with _LOGIN_FAIL_LOCK:
        stamps = [t for t in _LOGIN_FAIL_LOG.get(ip, []) if (now - t) < _LOGIN_WINDOW_SECS]
        stamps.append(now)
        _LOGIN_FAIL_LOG[ip] = stamps
        if len(_LOGIN_FAIL_LOG) > 512:
            for k in list(_LOGIN_FAIL_LOG.keys())[:128]:
                _LOGIN_FAIL_LOG.pop(k, None)


def _issue_exchange_code():
    code = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _EXCHANGE_CODE_LOCK:
        for k, exp in list(_EXCHANGE_CODES.items()):
            if exp <= now:
                _EXCHANGE_CODES.pop(k, None)
        _EXCHANGE_CODES[code] = now + _EXCHANGE_CODE_TTL_SECS
    return code


def _consume_exchange_code(code):
    c = str(code or "").strip()
    if not c:
        return False
    now = time.monotonic()
    with _EXCHANGE_CODE_LOCK:
        exp = _EXCHANGE_CODES.pop(c, None)
    return bool(exp is not None and exp > now)


def _is_trusted_https_proxy(handler):
    if not _is_truthy_env("WEBUI_TRUST_PROXY"):
        return False
    xfp = (handler.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    return xfp == "https"


def _cookie_header_value(expected_token, *, is_https=False):
    val = f"{AUTH_COOKIE_NAME}={expected_token}; Path=/; HttpOnly; SameSite=Strict"
    if is_https:
        val += "; Secure"
    return val


def _parse_origin_url(raw_url):
    """Parse Origin or Referer URL into (scheme, normalized_host, normalized_port) or None."""
    s = str(raw_url or "").strip()
    if not s or s.lower() == "null":
        return None
    if any(ch in s for ch in ("\r", "\n", "\x00")):
        return None
    try:
        parsed = urllib.parse.urlsplit(s)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https"):
            return None
        if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
            return None
        host, port = _parse_host_header(parsed.netloc)
        if not host:
            return None
        eff_port = port if port is not None else (80 if scheme == "http" else 443)
        return scheme, host, eff_port
    except ValueError:
        return None


def _parse_bool_param(val, default=False):
    if val is None or val == "":
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _parse_int_param(val, default, min_val=None, max_val=None):
    try:
        num = int(str(val).strip())
    except (ValueError, TypeError):
        num = default
    if min_val is not None:
        num = max(min_val, num)
    if max_val is not None:
        num = min(max_val, num)
    return num


class HajimiHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = (os.name != "nt")

    def __init__(
        self,
        server_address,
        RequestHandlerClass,
        bind_and_activate=True,
        *,
        allow_remote=None,
        auth_token=None,
        require_auth=None,
    ):
        raw_host = str(server_address[0] if server_address else "127.0.0.1").strip() or "127.0.0.1"
        clean_host = raw_host[1:-1] if (raw_host.startswith("[") and raw_host.endswith("]")) else raw_host
        bind_port = int(server_address[1]) if len(server_address) >= 2 else 8765

        is_loopback = _is_loopback_bind_host(clean_host)
        remote_allowed = _is_truthy_env("WEBUI_ALLOW_REMOTE") if allow_remote is None else bool(allow_remote)
        if not is_loopback and not remote_allowed:
            raise ValueError(
                f"拒绝监听非回环地址 {clean_host}：必须显式传递 --allow-remote 或设置 WEBUI_ALLOW_REMOTE=1"
            )

        self.bind_host = clean_host
        self.is_loopback_bind = is_loopback
        self.allow_remote = remote_allowed

        # Non-loopback bindings ALWAYS enforce token authentication.
        # Loopback bindings default to no login token; set WEBUI_REQUIRE_AUTH=1 to turn it back on.
        if not is_loopback:
            self.require_auth = True
        elif require_auth is not None:
            self.require_auth = bool(require_auth)
        else:
            self.require_auth = _is_truthy_env("WEBUI_REQUIRE_AUTH")

        if auth_token is not None:
            self.auth_token = str(auth_token).strip()
            self.auth_token_path = ""
        elif self.require_auth:
            self.auth_token, self.auth_token_path = _load_or_create_webui_token()
        else:
            self.auth_token = ""
            self.auth_token_path = ""

        self._sse_lock = threading.Lock()
        self._active_sse_count = 0
        self.max_sse_connections = MAX_SSE_CONNECTIONS
        self._conn_sem = threading.BoundedSemaphore(64)

        self.address_family = socket.AF_INET6 if ":" in clean_host else socket.AF_INET
        super().__init__((clean_host, bind_port), RequestHandlerClass, bind_and_activate=bind_and_activate)

    def process_request_thread(self, request, client_address):
        acquired = self._conn_sem.acquire(timeout=0.2)
        if not acquired:
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: text/plain; charset=utf-8\r\n"
                    b"Content-Length: 19\r\n"
                    b"Connection: close\r\n\r\n"
                    b"Server busy (limit)"
                )
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

    def verify_request(self, request, client_address):
        if not getattr(self, "allow_remote", False):
            peer_ip = client_address[0] if client_address else ""
            if not _is_loopback_peer(peer_ip):
                return False
        return super().verify_request(request, client_address)

    def acquire_sse_slot(self):
        with self._sse_lock:
            if self._active_sse_count >= self.max_sse_connections:
                return False
            self._active_sse_count += 1
            return True

    def release_sse_slot(self):
        with self._sse_lock:
            self._active_sse_count = max(0, self._active_sse_count - 1)

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, socket.timeout)):
            return
        super().handle_error(request, client_address)


class HajimiRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = REQUEST_SOCKET_TIMEOUT

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(REQUEST_SOCKET_TIMEOUT)
        except OSError:
            pass

    def handle_one_request(self):
        try:
            return super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, socket.timeout):
            self.close_connection = True

    def finish(self):
        try:
            super().finish()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError):
            pass

    def log_message(self, format, *args):
        # Keep console output concise; log non-2xx or mutating API calls (redacting query tokens)
        try:
            status = str(args[1]) if len(args) > 1 else ""
            req_line = _LOG_QUERY_TOKEN_RE.sub(r"\1[REDACTED]", str(args[0]) if args else "")
        except Exception:
            status = ""
            req_line = ""
        if status.startswith(("4", "5")) or any(req_line.startswith(m) for m in ("POST ", "PUT ", "PATCH ", "DELETE ")):
            ts = time.strftime("%H:%M:%S")
            sys.stderr.write(f"[{ts}] [webui] {req_line} -> {status}\n")
            sys.stderr.flush()

    # ------------------------------------------------------------------
    # Localhost security guards (DNS-rebinding + CSRF + Token Auth)
    # ------------------------------------------------------------------

    def _allowed_hosts_and_port(self):
        allowed = set(_LOOPBACK_HOSTS)
        srv_addr = getattr(self.server, "server_address", None)
        srv_host = str(srv_addr[0]).strip().lower() if srv_addr and len(srv_addr) >= 1 else ""
        srv_port = int(srv_addr[1]) if srv_addr and len(srv_addr) >= 2 and srv_addr[1] else None
        if srv_host and srv_host not in ("0.0.0.0", "::", ""):
            if ":" in srv_host and not srv_host.startswith("["):
                allowed.add(f"[{srv_host}]")
            else:
                allowed.add(srv_host)
        return allowed, srv_port

    def _validate_host(self):
        """Reject missing, duplicate, DNS-rebinding, or port-mismatched Host headers."""
        host_headers = self.headers.get_all("Host") or []
        if len(host_headers) > 1:
            self._send_error_json("拒绝访问：存在重复的 Host 请求头", status_code=HTTPStatus.BAD_REQUEST)
            return None
        raw_host = host_headers[0] if host_headers else None
        host, port = _parse_host_header(raw_host)
        allowed, srv_port = self._allowed_hosts_and_port()
        if not host:
            self._send_error_json("拒绝访问：非法的 Host 请求头", status_code=HTTPStatus.FORBIDDEN)
            return None
        # When bound remotely (--allow-remote), accept configured host or loopback; otherwise loopback/bound host only
        if not getattr(self.server, "allow_remote", False) and host not in allowed:
            self._send_error_json("拒绝访问：非法的 Host 请求头", status_code=HTTPStatus.FORBIDDEN)
            return None
        eff_host_port = port if port is not None else 80
        if srv_port is not None and eff_host_port != srv_port:
            self._send_error_json("拒绝访问：Host 端口不匹配", status_code=HTTPStatus.FORBIDDEN)
            return None
        return host, eff_host_port, allowed, srv_port

    def _validate_framing(self):
        """Reject Transfer-Encoding (HTTP/1.1 smuggling) and duplicate Content-Length headers."""
        te_headers = [v.strip() for v in (self.headers.get_all("Transfer-Encoding") or []) if v and v.strip()]
        if te_headers:
            self.close_connection = True
            self._send_error_json(
                "拒绝请求：不支持 Transfer-Encoding 传输编码，请使用明确 Content-Length",
                status_code=HTTPStatus.NOT_IMPLEMENTED,
            )
            return False
        cl_headers = self.headers.get_all("Content-Length") or []
        if len(cl_headers) > 1:
            self.close_connection = True
            self._send_error_json("拒绝请求：存在重复的 Content-Length 请求头", status_code=HTTPStatus.BAD_REQUEST)
            return False
        if len(cl_headers) == 1:
            raw_cl = cl_headers[0].strip()
            if raw_cl and not _ASCII_PORT_RE.match(raw_cl):
                self.close_connection = True
                self._send_error_json("无效的 Content-Length", status_code=HTTPStatus.BAD_REQUEST)
                return False
        return True

    def _validate_sec_fetch_site(self):
        raw_sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if raw_sfs and raw_sfs not in ("same-origin", "none"):
            self._send_error_json("拒绝跨站请求（非法 Sec-Fetch-Site）", status_code=HTTPStatus.FORBIDDEN)
            return False
        return True

    def _is_authenticated(self):
        if not getattr(self.server, "require_auth", True):
            return True
        expected = getattr(self.server, "auth_token", "") or ""
        if not expected:
            return False

        # 1. X-WebUI-Token header
        x_tok = (self.headers.get("X-WebUI-Token") or "").strip()
        if x_tok and hmac.compare_digest(x_tok, expected):
            return True

        # 2. Authorization: Bearer <token>
        auth_hdr = (self.headers.get("Authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            b_tok = auth_hdr[7:].strip()
            if b_tok and hmac.compare_digest(b_tok, expected):
                return True

        # 3. HttpOnly session cookie
        raw_cookie = self.headers.get("Cookie") or ""
        if raw_cookie:
            try:
                jar = SimpleCookie()
                jar.load(raw_cookie)
                morsel = jar.get(AUTH_COOKIE_NAME)
                if morsel is not None and morsel.value and hmac.compare_digest(morsel.value.strip(), expected):
                    return True
            except Exception:
                for part in raw_cookie.split(";"):
                    k, sep, v = part.partition("=")
                    if sep and k.strip() == AUTH_COOKIE_NAME:
                        if hmac.compare_digest(v.strip(), expected):
                            return True
        return False

    def _validate_login_origin(self, host_info):
        """Reject cross-site Origin / Referer / Sec-Fetch-Site on login BEFORE touching rate limits (SYS-M8)."""
        if not self._validate_sec_fetch_site():
            self.close_connection = True
            return False
        req_host, _req_port, allowed_hosts, srv_port = host_info
        allowed_schemes = ("http", "https") if _is_trusted_https_proxy(self) else ("http",)
        origin = self.headers.get("Origin")
        referer = self.headers.get("Referer")
        if origin is not None:
            parsed = _parse_origin_url(origin)
            if not parsed:
                self.close_connection = True
                self._send_error_json("拒绝跨站登录请求（非法 Origin）", status_code=HTTPStatus.FORBIDDEN)
                return False
            orig_scheme, orig_host, orig_port = parsed
            if orig_scheme not in allowed_schemes:
                self.close_connection = True
                self._send_error_json("拒绝跨站登录请求（Origin 协议不匹配）", status_code=HTTPStatus.FORBIDDEN)
                return False
            if orig_host != req_host and orig_host not in allowed_hosts:
                self.close_connection = True
                self._send_error_json("拒绝跨站登录请求（Origin 不在允许列表）", status_code=HTTPStatus.FORBIDDEN)
                return False
            if srv_port is not None and not (orig_scheme == "https" and orig_port == 443) and orig_port != srv_port:
                self.close_connection = True
                self._send_error_json("拒绝跨站登录请求（Origin 端口不匹配）", status_code=HTTPStatus.FORBIDDEN)
                return False
        elif referer is not None and referer.strip():
            parsed = _parse_origin_url(referer)
            if not parsed:
                self.close_connection = True
                self._send_error_json("拒绝跨站登录请求（非法 Referer）", status_code=HTTPStatus.FORBIDDEN)
                return False
            ref_scheme, ref_host, ref_port = parsed
            if ref_scheme not in allowed_schemes:
                self.close_connection = True
                self._send_error_json("拒绝跨站登录请求（Referer 协议不匹配）", status_code=HTTPStatus.FORBIDDEN)
                return False
            if ref_host != req_host and ref_host not in allowed_hosts:
                self.close_connection = True
                self._send_error_json("拒绝跨站登录请求（Referer 不在允许列表）", status_code=HTTPStatus.FORBIDDEN)
                return False
            if srv_port is not None and not (ref_scheme == "https" and ref_port == 443) and ref_port != srv_port:
                self.close_connection = True
                self._send_error_json("拒绝跨站登录请求（Referer 端口不匹配）", status_code=HTTPStatus.FORBIDDEN)
                return False
        return True

    def _try_handle_query_token_login(self, path, qs, host_info=None):
        """Validate `GET /?token=<tok>` or one-time `GET /?code=<code>` -> set HttpOnly cookie & 302 redirect."""
        has_token = "token" in qs
        has_code = "code" in qs
        if not has_token and not has_code:
            return False
        if not getattr(self.server, "require_auth", True):
            return False
        if host_info is not None and not self._validate_login_origin(host_info):
            return True
        client_ip = (self.client_address[0] if self.client_address else "")
        if not _check_login_rate_limit(client_ip):
            self._send_error_json("登录尝试过于频繁，请稍后再试", status_code=HTTPStatus.TOO_MANY_REQUESTS)
            return True
        expected = getattr(self.server, "auth_token", "") or ""
        ok_auth = False
        if has_code:
            ok_auth = _consume_exchange_code((qs.get("code", [""])[0] or "").strip())
        elif has_token:
            provided = (qs.get("token", [""])[0] or "").strip()
            ok_auth = bool(expected and provided and hmac.compare_digest(provided, expected))
        if not ok_auth or not expected:
            _record_login_failure(client_ip)
            self._send_auth_required(is_api=False)
            return True

        remaining_pairs = [
            (k, v)
            for k, vals in qs.items()
            if k not in ("token", "code")
            for v in vals
        ]
        clean_loc = (
            path
            if (path.startswith("/") and not path.startswith("//") and "\\" not in path)
            else "/"
        )
        if remaining_pairs:
            clean_loc = f"{clean_loc}?{urllib.parse.urlencode(remaining_pairs)}"
        try:
            self.send_response(HTTPStatus.FOUND)
            self.send_header(
                "Set-Cookie",
                _cookie_header_value(expected, is_https=_is_trusted_https_proxy(self)),
            )
            self.send_header("Location", clean_loc)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self._send_security_headers()
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        return True

    def _handle_post_token_login(self, host_info=None):
        """Validate `POST /auth/login` form submission -> set HttpOnly SameSite=Strict cookie & 303 redirect."""
        if not getattr(self.server, "require_auth", True):
            self.close_connection = True
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self._send_security_headers()
            self.end_headers()
            return
        if host_info is not None and not self._validate_login_origin(host_info):
            return
        client_ip = (self.client_address[0] if self.client_address else "")
        if not _check_login_rate_limit(client_ip):
            self.close_connection = True
            self._send_error_json("登录尝试过于频繁，请 1 分钟后再试", status_code=HTTPStatus.TOO_MANY_REQUESTS)
            return
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        if not _ASCII_PORT_RE.match(raw_len):
            self.close_connection = True
            self._send_auth_required(is_api=False)
            return
        length = int(raw_len)
        if length <= 0 or length > 8192:
            self.close_connection = True
            self._send_auth_required(is_api=False)
            return
        try:
            body_bytes = self.rfile.read(length)
            form = urllib.parse.parse_qs(body_bytes.decode("utf-8", errors="replace"), keep_blank_values=True)
            provided = (form.get("token", [""])[0] or "").strip()
        except Exception:
            self._send_auth_required(is_api=False)
            return
        expected = getattr(self.server, "auth_token", "") or ""
        if not expected or not provided or not hmac.compare_digest(provided, expected):
            _record_login_failure(client_ip)
            self._send_auth_required(is_api=False)
            return
        try:
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header(
                "Set-Cookie",
                _cookie_header_value(expected, is_https=_is_trusted_https_proxy(self)),
            )
            self.send_header("Location", "/")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self._send_security_headers()
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _send_auth_required(self, is_api=True):
        accept = (self.headers.get("Accept") or "").lower()
        if not is_api and "text/html" in accept and "application/json" not in accept:
            token_hint = html.escape(getattr(self.server, "auth_token_path", "") or "data/run/webui.token")
            page = (
                "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>哈基米 Console · 访问鉴权</title>"
                "<style>body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#111318;color:#eef1f6;"
                "display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px}"
                ".card{max-width:420px;width:100%;background:#1a1e27;border:1px solid #2b3242;border-radius:14px;padding:24px}"
                "h1{margin:0 0 8px;font-size:18px}p{margin:0 0 16px;color:#9aa4b8;font-size:13px;line-height:1.6}"
                "code{background:#111318;padding:2px 6px;border-radius:6px;font-size:12px}"
                "input{width:100%;box-sizing:border-box;padding:10px 12px;border-radius:8px;border:1px solid #343d52;"
                "background:#111318;color:#fff;font-family:monospace;margin-bottom:12px}"
                "button{width:100%;padding:10px;border:0;border-radius:8px;background:#6366f1;color:#fff;font-weight:600;cursor:pointer}"
                "</style></head><body><div class='card'><h1>需要本地访问令牌</h1>"
                f"<p>请输入 <code>{token_hint}</code> 中的访问令牌（或通过启动器自动打开控制台）。</p>"
                "<form method='POST' action='/auth/login'><input name='token' type='password' placeholder='粘贴本地 WebUI Token' autocomplete='off' required>"
                "<button type='submit'>验证并进入控制台</button></form></div></body></html>"
            ).encode("utf-8")
            self.close_connection = True
            try:
                self.send_response(HTTPStatus.UNAUTHORIZED)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("WWW-Authenticate", 'Bearer realm="hajimi-webui"')
                self.send_header("Connection", "close")
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(page)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return

        self.close_connection = True
        body = json.dumps(
            {"ok": False, "error": "未授权访问：请先通过本地令牌登录（?token= / Authorization: Bearer / X-WebUI-Token）"},
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
        try:
            self.send_response(HTTPStatus.UNAUTHORIZED)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("WWW-Authenticate", 'Bearer realm="hajimi-webui"')
            self.send_header("Connection", "close")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _validate_csrf(self, method, path, host_info):
        """Protect mutating /api/* endpoints from cross-origin & simple-request CSRF."""
        if not path.startswith("/api/"):
            return True
        if not self._validate_sec_fetch_site():
            return False
        if method not in _MUTATING_METHODS:
            return True

        req_host, _req_port, allowed_hosts, srv_port = host_info
        origin = self.headers.get("Origin")
        referer = self.headers.get("Referer")

        allowed_schemes = ("http", "https") if _is_trusted_https_proxy(self) else ("http",)

        if origin is not None:
            parsed = _parse_origin_url(origin)
            if not parsed:
                self._send_error_json("拒绝跨站请求（非法 Origin）", status_code=HTTPStatus.FORBIDDEN)
                return False
            orig_scheme, orig_host, orig_port = parsed
            if orig_scheme not in allowed_schemes:
                self._send_error_json("拒绝跨站请求（Origin 协议不匹配）", status_code=HTTPStatus.FORBIDDEN)
                return False
            if orig_host != req_host and orig_host not in allowed_hosts:
                self._send_error_json("拒绝跨站请求（Origin 不在允许列表）", status_code=HTTPStatus.FORBIDDEN)
                return False
            if srv_port is not None and not (orig_scheme == "https" and orig_port == 443) and orig_port != srv_port:
                self._send_error_json("拒绝跨站请求（Origin 端口不匹配）", status_code=HTTPStatus.FORBIDDEN)
                return False
        elif referer is not None and referer.strip():
            parsed = _parse_origin_url(referer)
            if not parsed:
                self._send_error_json("拒绝跨站请求（非法 Referer）", status_code=HTTPStatus.FORBIDDEN)
                return False
            ref_scheme, ref_host, ref_port = parsed
            if ref_scheme not in allowed_schemes:
                self._send_error_json("拒绝跨站请求（Referer 协议不匹配）", status_code=HTTPStatus.FORBIDDEN)
                return False
            if ref_host != req_host and ref_host not in allowed_hosts:
                self._send_error_json("拒绝跨站请求（Referer 不在允许列表）", status_code=HTTPStatus.FORBIDDEN)
                return False
            if srv_port is not None and not (ref_scheme == "https" and ref_port == 443) and ref_port != srv_port:
                self._send_error_json("拒绝跨站请求（Referer 端口不匹配）", status_code=HTTPStatus.FORBIDDEN)
                return False

        # Require non-simple custom CSRF header on ALL mutating requests (including bodyless POST/DELETE/PUT)
        xrw = (self.headers.get("X-Requested-With") or "").strip()
        csrf_hdr = (self.headers.get("X-Hajimi-CSRF") or "").strip()
        if xrw != "XMLHttpRequest" and csrf_hdr != "1":
            self._send_error_json(
                "拒绝跨站请求：写入接口必须携带 X-Requested-With: XMLHttpRequest 请求头",
                status_code=HTTPStatus.FORBIDDEN,
            )
            return False

        # Require application/json Content-Type whenever a mutating /api/* request carries a body
        has_body = False
        raw_len = self.headers.get("Content-Length")
        if raw_len is not None and raw_len.strip() != "":
            s_len = raw_len.strip()
            if not _ASCII_PORT_RE.match(s_len):
                self._send_error_json("无效的 Content-Length", status_code=HTTPStatus.BAD_REQUEST)
                return False
            if int(s_len) > 0:
                has_body = True
        if has_body:
            ctype = (self.headers.get("Content-Type") or "").strip().lower()
            if not ctype.startswith("application/json"):
                self._send_error_json(
                    "拒绝请求：写入接口仅接受 application/json 请求体",
                    status_code=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                )
                return False

        return True

    # ------------------------------------------------------------------
    # Response helpers
    # ------------------------------------------------------------------

    def _send_security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _CSP_HEADER)

    def _send_json(self, status_code, payload, close=None):
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        should_close = bool(close) if close is not None else int(status_code) >= 400
        if should_close:
            self.close_connection = True
        try:
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if should_close:
                self.send_header("Connection", "close")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _send_ok(self, data, status_code=HTTPStatus.OK):
        if getattr(self, "_invalidate_overview_before_ok", False):
            services.invalidate_overview_cache()
            self._invalidate_overview_before_ok = False
            req_path = urllib.parse.urlparse(getattr(self, "path", "") or "").path.rstrip("/")
            if _should_reload_core_for_path(req_path):
                try:
                    if services.control_client.is_native_engine(stores.parse_bot_env()):
                        services.control_client.reload_core()
                except Exception:
                    pass
        self._send_json(status_code, {"ok": True, "data": data})

    def _send_error_json(self, message, status_code=HTTPStatus.BAD_REQUEST, extra=None):
        payload = {"ok": False, "error": str(message or "请求失败")}
        if isinstance(extra, dict):
            payload.update(extra)
        self._send_json(status_code, payload)

    def _send_binary(self, data, ctype, cache="private, max-age=300"):
        safe_ctype = str(ctype or "").strip().lower()
        if safe_ctype not in _ALLOWED_STICKER_MIMES:
            safe_ctype = "application/octet-stream"
        body = bytes(data) if not isinstance(data, bytes) else data
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", safe_ctype)
            self.send_header("Content-Length", str(len(body)))
            if cache:
                self.send_header("Cache-Control", cache)
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _read_json_body(self, allow_empty=False, max_bytes=None, require_object=True):
        if any(v and v.strip() for v in (self.headers.get_all("Transfer-Encoding") or [])):
            self.close_connection = True
            raise stores.StoreError("不支持 Transfer-Encoding 传输编码", status_code=501)
        limit = MAX_BODY_BYTES if max_bytes is None else int(max_bytes)
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len.strip() == "":
            if allow_empty:
                return {}
            return {}
        s_len = raw_len.strip()
        if not _ASCII_PORT_RE.match(s_len):
            raise stores.StoreError("无效的 Content-Length", status_code=400)
        length = int(s_len)
        if length < 0 or length > limit:
            limit_mb = max(1, (limit + (1024 * 1024) - 1) // (1024 * 1024))
            raise stores.StoreError(f"请求体过大（上限 {limit_mb} MB）", status_code=413)
        if length == 0:
            return {}
        # Chunked read with wall-clock deadline prevents slow-loris body trickle
        read_deadline = time.monotonic() + 15.0
        chunks = []
        remaining = length
        while remaining > 0:
            if time.monotonic() > read_deadline:
                self.close_connection = True
                raise stores.StoreError("读取请求体超时", status_code=408)
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except Exception:
            raise stores.StoreError("无效的 JSON 请求体（禁止非法格式或 NaN/Infinity）", status_code=400)
        if require_object and not isinstance(parsed, dict):
            raise stores.StoreError("请求体必须是 JSON 对象", status_code=400)
        return parsed

    def _serve_static(self, rel_path):
        clean = urllib.parse.unquote(rel_path).lstrip("/")
        if not clean:
            clean = "index.html"
        if ".." in clean.split("/") or "\\" in clean:
            self._send_error_json("非法静态资源路径", status_code=403)
            return

        parts = [p for p in clean.split("/") if p]
        if not parts or any(p in (".", "..") or ":" in p for p in parts):
            self._send_error_json("非法静态资源路径", status_code=403)
            return

        target = os.path.join(STATIC_DIR, *parts)
        if not stores._is_confined(target, STATIC_DIR) or not os.path.isfile(target):
            self._send_error_json("静态文件不存在", status_code=404)
            return

        ext = os.path.splitext(target)[1].lower()
        ctype = _MIME_TYPES.get(ext) or mimetypes.guess_type(target)[0] or "application/octet-stream"
        try:
            with open(target, "rb") as f:
                data = f.read()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    # ------------------------------------------------------------------
    # SSE Live Log Stream (`GET /api/logs/stream`)
    # ------------------------------------------------------------------

    def _acquire_sse_or_reject(self):
        self.close_connection = True
        acquire = getattr(self.server, "acquire_sse_slot", None)
        if callable(acquire) and not acquire():
            self._send_error_json(
                f"实时流连接数已达上限（最多 {getattr(self.server, 'max_sse_connections', MAX_SSE_CONNECTIONS)} 路），请关闭多余标签页后重试",
                status_code=HTTPStatus.TOO_MANY_REQUESTS,
            )
            return False
        return True

    def _release_sse(self):
        release = getattr(self.server, "release_sse_slot", None)
        if callable(release):
            release()

    def _handle_log_stream(self, qs):
        if not self._acquire_sse_or_reject():
            return
        try:
            self._handle_log_stream_inner(qs)
        finally:
            self._release_sse()

    def _handle_log_stream_inner(self, qs):
        raw_source = (qs.get("source", ["all"])[0] or "all").strip().lower()
        initial = _parse_int_param(qs.get("initial", ["20"])[0], 20, min_val=0, max_val=500)
        source, files = services.resolve_log_stream_sources(source=raw_source)

        if not self._begin_sse():
            return

        def _write_sse(raw_str):
            self.wfile.write(raw_str.encode("utf-8"))
            self.wfile.flush()

        def _send_entry(entry):
            payload = json.dumps(entry, ensure_ascii=False, allow_nan=False)
            _write_sse(f"data: {payload}\n\n")

        # Initialize per-file byte offsets & buffered partial bytes
        states = {}
        initial_entries = []

        for src_name, fpath, parser in files:
            cur_size = 0
            if os.path.isfile(fpath):
                try:
                    cur_size = os.path.getsize(fpath)
                except OSError:
                    cur_size = 0
                if initial > 0:
                    for off, line in services._read_tail_lines_with_offsets(fpath, max_lines=initial):
                        initial_entries.append(parser(line, offset=off))
            states[src_name] = {
                "path": fpath,
                "parser": parser,
                "offset": cur_size,
                "partial": b"",
                "partial_offset": cur_size,
            }

        try:
            if initial_entries:
                if source == "all":
                    initial_entries.sort(key=services._entry_sort_ts)
                    initial_entries = initial_entries[-initial:]
                for entry in initial_entries:
                    _send_entry(entry)
            else:
                _write_sse(": connected\n\n")

            last_ping = time.monotonic()

            while not _SHUTDOWN_EVENT.is_set():
                sent_any = False
                for src_name, st in states.items():
                    fpath = st["path"]
                    if not os.path.isfile(fpath):
                        st["offset"] = 0
                        st["partial"] = b""
                        continue
                    try:
                        size = os.path.getsize(fpath)
                    except OSError:
                        continue
                    if size < st["offset"]:
                        # File truncated or rotated
                        st["offset"] = 0
                        st["partial"] = b""
                        st["partial_offset"] = 0
                    if size > st["offset"]:
                        try:
                            with open(fpath, "rb") as f:
                                f.seek(st["offset"])
                                chunk = f.read(min(size - st["offset"], 128 * 1024))
                        except OSError:
                            continue
                        if not chunk:
                            continue

                        if not st["partial"]:
                            st["partial_offset"] = st["offset"]
                        st["offset"] += len(chunk)
                        buf = st["partial"] + chunk
                        base_off = st["partial_offset"]

                        pos = 0
                        while True:
                            nl = buf.find(b"\n", pos)
                            if nl == -1:
                                st["partial"] = buf[pos:]
                                st["partial_offset"] = base_off + pos
                                break
                            line_bytes = buf[pos:nl]
                            line_off = base_off + pos
                            pos = nl + 1
                            text = line_bytes.decode("utf-8", errors="replace").rstrip("\r")
                            if text:
                                _send_entry(st["parser"](text, offset=line_off))
                                sent_any = True
                        if len(st["partial"]) > 64 * 1024:
                            # Guard against unbounded partial buffer on non-newline binary output
                            st["partial"] = b""

                now = time.monotonic()
                if sent_any:
                    last_ping = now
                elif (now - last_ping) >= 15.0:
                    _write_sse(": ping\n\n")
                    last_ping = now

                _SHUTDOWN_EVENT.wait(0.4)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    # ------------------------------------------------------------------
    # NapCat SSE Proxies (`GET /api/napcat/sys-stream`, `GET /api/napcat/log-stream`)
    # ------------------------------------------------------------------

    def _begin_sse(self):
        self.close_connection = True
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self._send_security_headers()
            self.end_headers()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _write_sse_raw(self, text):
        self.wfile.write(text.encode("utf-8"))
        self.wfile.flush()

    def _handle_napcat_sys_stream(self):
        if not self._acquire_sse_or_reject():
            return
        try:
            if not self._begin_sse():
                return
            self._write_sse_raw(": connected\n\n")
            while not _SHUTDOWN_EVENT.is_set():
                upstream = None
                try:
                    upstream = napcat_api.open_sse("/api/base/GetSysStatusRealTime", timeout=15.0)
                    while not _SHUTDOWN_EVENT.is_set():
                        try:
                            raw_line = upstream.readline(MAX_SSE_LINE_BYTES)
                        except socket.timeout:
                            self._write_sse_raw(": ping\n\n")
                            continue
                        if not raw_line:
                            break
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line.startswith("data:"):
                            continue
                        payload_str = line[5:].strip()
                        if not payload_str:
                            continue
                        try:
                            parsed = json.loads(payload_str)
                            if isinstance(parsed, dict):
                                norm = napcat_api._normalize_sys_status(parsed)
                                napcat_api.update_sys_status_cache(parsed)
                                self._write_sse_raw(f"data: {json.dumps(norm, ensure_ascii=False, allow_nan=False)}\n\n")
                        except Exception:
                            continue
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
                except Exception as e:
                    err_msg = stores.redact_log_secrets(str(e))[:200]
                    err_payload = json.dumps({"error": err_msg}, ensure_ascii=False, allow_nan=False)
                    self._write_sse_raw(f"event: status_error\ndata: {err_payload}\n\n")
                    for _ in range(10):
                        if _SHUTDOWN_EVENT.is_set():
                            return
                        _SHUTDOWN_EVENT.wait(0.3)
                finally:
                    if upstream is not None:
                        try:
                            upstream.close()
                        except Exception:
                            pass
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return
        finally:
            self._release_sse()

    def _handle_napcat_log_stream(self):
        if not self._acquire_sse_or_reject():
            return
        try:
            if not self._begin_sse():
                return
            ansi_re = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
            lvl_re = re.compile(r"\[(info|warn|warning|error|debug|fatal)\]", re.IGNORECASE)
            self._write_sse_raw(": connected\n\n")
            while not _SHUTDOWN_EVENT.is_set():
                upstream = None
                try:
                    upstream = napcat_api.open_sse("/api/Log/GetLogRealTime", timeout=15.0)
                    while not _SHUTDOWN_EVENT.is_set():
                        try:
                            raw_line = upstream.readline(MAX_SSE_LINE_BYTES)
                        except socket.timeout:
                            self._write_sse_raw(": ping\n\n")
                            continue
                        if not raw_line:
                            break
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if not line.startswith("data:"):
                            continue
                        raw_msg = line[5:]
                        if raw_msg.startswith(" "):
                            raw_msg = raw_msg[1:]
                        clean_msg = stores.redact_log_secrets(ansi_re.sub("", raw_msg).strip())
                        if not clean_msg:
                            continue
                        m_lvl = lvl_re.search(clean_msg)
                        level = (m_lvl.group(1).upper() if m_lvl else "INFO")
                        if level == "WARNING":
                            level = "WARN"
                        entry = {
                            "ts": time.strftime("%H:%M:%S"),
                            "level": level,
                            "text": clean_msg,
                        }
                        self._write_sse_raw(f"data: {json.dumps(entry, ensure_ascii=False, allow_nan=False)}\n\n")
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
                except Exception as e:
                    err_msg = stores.redact_log_secrets(str(e))[:200]
                    err_payload = json.dumps({"error": err_msg}, ensure_ascii=False, allow_nan=False)
                    self._write_sse_raw(f"event: log_error\ndata: {err_payload}\n\n")
                    for _ in range(10):
                        if _SHUTDOWN_EVENT.is_set():
                            return
                        _SHUTDOWN_EVENT.wait(0.3)
                finally:
                    if upstream is not None:
                        try:
                            upstream.close()
                        except Exception:
                            pass
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return
        finally:
            self._release_sse()

    # ------------------------------------------------------------------
    # Core Alerts Live SSE Proxy (`GET /api/core/alerts/stream`)
    # ------------------------------------------------------------------

    def _handle_core_alerts_stream(self):
        if not self._acquire_sse_or_reject():
            return
        try:
            if not self._begin_sse():
                return
            self._write_sse_raw(": connected\n\n")
            opener = control_client._NO_PROXY_OPENER
            while not _SHUTDOWN_EVENT.is_set():
                upstream = None
                try:
                    env = stores.parse_bot_env()
                    base_url, token = control_client._resolve_endpoint(env)
                    if not token:
                        self._write_sse_raw(": waiting_core_token\n\n")
                        for _ in range(10):
                            if _SHUTDOWN_EVENT.is_set():
                                return
                            _SHUTDOWN_EVENT.wait(0.3)
                        continue
                    req = urllib.request.Request(
                        f"{base_url}/api/core/events/stream",
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Accept": "text/event-stream",
                            "Cache-Control": "no-cache",
                        },
                        method="GET",
                    )
                    upstream = opener.open(req, timeout=15.0)
                    current_event = "message"
                    data_lines = []

                    def _flush_frame():
                        nonlocal current_event, data_lines
                        if not data_lines:
                            current_event = "message"
                            return
                        payload_raw = "\n".join(data_lines)
                        ev_name = current_event
                        current_event = "message"
                        data_lines = []
                        if ev_name == "alert":
                            formatted_lines = "".join(f"data: {ln}\n" for ln in payload_raw.splitlines() or [""])
                            self._write_sse_raw(f"event: alert\n{formatted_lines}\n")
                        elif ev_name == "status":
                            try:
                                snap = json.loads(payload_raw)
                                if isinstance(snap, dict) and snap.get("offline_alert"):
                                    alert_obj = {
                                        "kind": "napcat_offline",
                                        "online": False,
                                        "reason": str(snap.get("offline_reason") or "napcat_offline"),
                                        "since": int(snap.get("offline_since") or 0),
                                    }
                                    self._write_sse_raw(
                                        f"event: alert\ndata: {json.dumps(alert_obj, ensure_ascii=False, allow_nan=False)}\n\n"
                                    )
                            except Exception:
                                pass

                    while not _SHUTDOWN_EVENT.is_set():
                        try:
                            raw_line = upstream.readline(MAX_SSE_LINE_BYTES)
                        except socket.timeout:
                            self._write_sse_raw(": ping\n\n")
                            continue
                        if not raw_line:
                            _flush_frame()
                            break
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if not line:
                            _flush_frame()
                            continue
                        if line.startswith(":"):
                            continue
                        if line.startswith("event:"):
                            current_event = line[6:].strip() or "message"
                        elif line.startswith("data:"):
                            val = line[5:]
                            if val.startswith(" "):
                                val = val[1:]
                            data_lines.append(val)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
                except Exception:
                    try:
                        self._write_sse_raw(": waiting_core\n\n")
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        return
                    for _ in range(10):
                        if _SHUTDOWN_EVENT.is_set():
                            return
                        _SHUTDOWN_EVENT.wait(0.3)
                finally:
                    if upstream is not None:
                        try:
                            upstream.close()
                        except Exception:
                            pass
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return
        finally:
            self._release_sse()

    # ------------------------------------------------------------------
    # Group Join Requests Live SSE Stream (`GET /api/group-requests/stream`)
    # ------------------------------------------------------------------

    def _handle_group_requests_stream(self, qs):
        if not self._acquire_sse_or_reject():
            return
        try:
            self._handle_group_requests_stream_inner(qs)
        finally:
            self._release_sse()

    def _handle_group_requests_stream_inner(self, qs):
        gr = services._get_group_requests_mod()
        self.close_connection = True

        raw_since = (qs.get("since", [""])[0] or "").strip()
        if not raw_since:
            raw_since = (self.headers.get("Last-Event-ID") or "").strip()
        since_seq = None
        if raw_since:
            try:
                since_seq = max(0, int(raw_since))
            except ValueError:
                since_seq = None

        if not self._begin_sse():
            return

        def _parse_event_payload(ev):
            val = ev.get("payload")
            if val is None and "payload_json" in ev:
                val = ev.get("payload_json")
            if isinstance(val, dict):
                return val
            if isinstance(val, str) and val.strip():
                try:
                    parsed_p = json.loads(val)
                    return parsed_p if isinstance(parsed_p, dict) else {}
                except Exception:
                    return {}
            return {}

        try:
            ctx = services._build_group_requests_context()
            group_map = dict(ctx.get("group_map") or {})
            role_map = dict(ctx.get("role_map") or {})
            last_ctx_refresh = time.monotonic()

            try:
                list_res = gr.list_requests(status="all", limit=1, offset=0) or {}
            except Exception:
                list_res = {}
            try:
                summary = gr.get_summary() or {}
            except Exception:
                summary = {}

            counts = list_res.get("counts") or {
                "pending": 0,
                "approved": 0,
                "rejected": 0,
                "failed": 0,
                "total": 0,
            }
            if list_res.get("latest_seq") is not None:
                latest_seq = int(list_res.get("latest_seq") or 0)
            else:
                try:
                    latest_seq = int(gr.get_latest_seq() or 0)
                except Exception:
                    latest_seq = 0

            snapshot = {
                "counts": counts,
                "latest_seq": latest_seq,
                "napcat_online": bool(ctx.get("napcat_online")),
                "ws_guard_running": bool(ctx.get("ws_guard_running")),
                "hakimi_core_running": bool(ctx.get("ws_guard_running")),
                "policy_enabled": bool(summary.get("policy_enabled", True)),
            }
            self._write_sse_raw(
                f"event: snapshot\ndata: {json.dumps(snapshot, ensure_ascii=False, allow_nan=False)}\n\n"
            )

            last_seq = since_seq if since_seq is not None else latest_seq
            last_ping = time.monotonic()

            while not _SHUTDOWN_EVENT.is_set():
                now = time.monotonic()
                if (now - last_ctx_refresh) >= 30.0:
                    try:
                        ctx = services._build_group_requests_context()
                        group_map = dict(ctx.get("group_map") or {})
                        role_map = dict(ctx.get("role_map") or {})
                    except Exception:
                        pass
                    last_ctx_refresh = now

                sent_any = False
                try:
                    events, new_seq = gr.get_events_since(last_seq, limit=50)
                except Exception:
                    events, new_seq = [], last_seq

                if events:
                    try:
                        cur_counts = (
                            (gr.list_requests(status="all", limit=1, offset=0) or {}).get("counts")
                            or counts
                        )
                    except Exception:
                        cur_counts = counts
                    counts = cur_counts

                    for ev in events:
                        if not isinstance(ev, dict):
                            continue
                        ev_seq = int(ev.get("seq") or 0)
                        req_obj = None
                        req_lookup = ev.get("request_id")
                        if req_lookup is None or str(req_lookup).strip() == "":
                            req_lookup = ev.get("flag")
                        if req_lookup is not None and str(req_lookup).strip() != "":
                            try:
                                req_obj = gr.get_request(req_lookup)
                            except Exception:
                                req_obj = None
                        if isinstance(req_obj, dict):
                            req_obj = services._enrich_group_request_item(req_obj, group_map, role_map)

                        ev_out = {
                            "seq": ev_seq,
                            "event_type": str(ev.get("event_type") or ""),
                            "request_id": ev.get("request_id"),
                            "flag": str(ev.get("flag") or ""),
                            "group_id": str(ev.get("group_id") or ""),
                            "payload": _parse_event_payload(ev),
                            "created_at": ev.get("created_at"),
                            "request": req_obj,
                            "counts": counts,
                        }
                        self._write_sse_raw(
                            f"id: {ev_seq}\nevent: request_event\ndata: {json.dumps(ev_out, ensure_ascii=False, allow_nan=False)}\n\n"
                        )
                        if ev_seq > last_seq:
                            last_seq = ev_seq
                        sent_any = True

                    if new_seq is not None and int(new_seq) > last_seq:
                        last_seq = int(new_seq)
                elif new_seq is not None and int(new_seq) < last_seq:
                    # DB reset or truncated: realign cursor so future events are not missed
                    last_seq = int(new_seq)

                now = time.monotonic()
                if sent_any:
                    last_ping = now
                elif (now - last_ping) >= 15.0:
                    self._write_sse_raw(": ping\n\n")
                    last_ping = now

                _SHUTDOWN_EVENT.wait(0.4)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    # ------------------------------------------------------------------
    # Route dispatch
    # ------------------------------------------------------------------

    def _dispatch(self, method):
        try:
            with stores.bot_plugins.host_custom_plugins_disabled():
                return self._dispatch_inner(method)
        finally:
            try:
                from memory_engine import db as _mem_db
                _mem_db.close_connections()
            except Exception:
                pass

    def _dispatch_inner(self, method):
        self._invalidate_overview_before_ok = False
        host_info = self._validate_host()
        if host_info is None:
            return
        if not self._validate_framing():
            return

        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path or "/"
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        # Static routes (GET)
        if method == "GET":
            if path.startswith("/static/"):
                return self._serve_static(path[len("/static/"):])
            if path == "/favicon.ico":
                ico = os.path.join(STATIC_DIR, "favicon.ico")
                if os.path.isfile(ico):
                    return self._serve_static("favicon.ico")
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Content-Length", "0")
                self._send_security_headers()
                self.end_headers()
                return
            if path in ("/", "/index.html", "/join-monitor", "/join-monitor/"):
                if self._try_handle_query_token_login(path, qs, host_info=host_info):
                    return
                if not self._is_authenticated():
                    return self._send_auth_required(is_api=False)
                if path in ("/", "/index.html"):
                    return self._serve_static("index.html")
                return self._serve_static("join-monitor.html")

        if method == "POST" and path == "/auth/login":
            return self._handle_post_token_login(host_info=host_info)

        if not path.startswith("/api/"):
            return self._send_error_json("接口路径不存在", status_code=404)

        if not self._is_authenticated():
            return self._send_auth_required(is_api=True)

        if not self._validate_csrf(method, path, host_info):
            return

        # Close keep-alive if a DELETE carries an unread body so stream framing never desyncs
        if method == "DELETE":
            raw_del_len = (self.headers.get("Content-Length") or "0").strip()
            if _ASCII_PORT_RE.match(raw_del_len) and int(raw_del_len) > 0:
                self.close_connection = True

        self._invalidate_overview_before_ok = (
            method in _MUTATING_METHODS and path not in _READONLY_POST_PATHS
        )

        try:
            # --- Overview & Analytics ---
            if method == "POST" and path == "/api/auth/exchange-code":
                self._read_json_body(allow_empty=True)
                return self._send_ok({"code": _issue_exchange_code(), "ttl_secs": int(_EXCHANGE_CODE_TTL_SECS)})

            if method == "GET" and path == "/api/core/jobs":
                st = qs.get("status", [""])[0]
                jt = qs.get("job_type", [""])[0]
                lim = _parse_int_param(qs.get("limit", ["100"])[0], 100, min_val=1, max_val=500)
                return self._send_ok(services.get_worker_jobs(status=st, job_type=jt, limit=lim))

            if method == "GET" and path == "/api/core/alerts/stream":
                return self._handle_core_alerts_stream()

            if method == "GET" and path == "/api/overview":
                force = _parse_bool_param(qs.get("refresh", [""])[0], False)
                return self._send_ok(services.get_overview(force=force))

            if method == "GET" and path == "/api/analytics":
                return self._send_ok(services.get_analytics())

            # --- Token Usage Analytics ---
            if method == "GET" and path == "/api/tokens":
                rng = qs.get("range", ["24h"])[0] or "24h"
                flt = qs.get("filter", ["all"])[0] or "all"
                q = qs.get("q", [""])[0]
                sort_by = qs.get("sort", ["total_tokens"])[0] or "total_tokens"
                return self._send_ok(
                    services.get_token_usage(
                        range_key=rng,
                        chat_filter=flt,
                        query=q,
                        sort_by=sort_by,
                    )
                )

            if method == "POST" and path == "/api/tokens/sync":
                body = self._read_json_body(allow_empty=True)
                force = bool(body.get("force", False)) if isinstance(body, dict) else False
                return self._send_ok(services.sync_token_usage_logs(force=force))

            if method == "GET" and path == "/api/tokens/prompt-audit":
                root_choice = qs.get("root", ["auto"])[0] or "auto"
                conv_id = qs.get("conv", [""])[0] or ""
                days = _parse_int_param(qs.get("days", ["7"])[0], 7, min_val=1, max_val=90)
                return self._send_ok(
                    services.get_prompt_audit(root_choice=root_choice, conv_id=conv_id, days=days)
                )

            if method == "GET" and path.startswith("/api/tokens/chat/"):
                skey = urllib.parse.unquote(path[len("/api/tokens/chat/"):]).strip("/")
                rng = qs.get("range", ["24h"])[0] or "24h"
                limit = _parse_int_param(qs.get("limit", ["50"])[0], 50, min_val=1, max_val=200)
                return self._send_ok(
                    services.get_token_chat_detail(skey, range_key=rng, limit=limit)
                )

            # --- Runtime Architecture, Doctor & BOT_AGY_HOME ---
            if method == "GET" and path == "/api/runtime/status":
                raw_days = (qs.get("days", ["7"])[0] or "7").strip()
                try:
                    wd = max(0.0, min(365.0, float(raw_days)))
                except (TypeError, ValueError):
                    wd = 7.0
                return self._send_ok(services.get_runtime_status(window_days=wd))

            if method == "GET" and path == "/api/runtime/doctor":
                force = _parse_bool_param(qs.get("refresh", [""])[0], False)
                return self._send_ok(services.run_doctor_checks(force=force))

            if method == "POST" and path == "/api/runtime/agy-home/ensure":
                self._read_json_body(allow_empty=True)
                return self._send_ok(services.ensure_bot_agy_home())

            if method == "POST" and path == "/api/runtime/agy-home/pin-agy":
                self._read_json_body(allow_empty=True)
                return self._send_ok(services.pin_agy_binary())

            # --- Service Control ---
            if method == "POST" and path.startswith("/api/control/"):
                action = urllib.parse.unquote(path[len("/api/control/"):]).strip("/")
                self._read_json_body(allow_empty=True)
                return self._send_ok(services.run_control(action))

            # --- Sessions & NapCat History ---
            if method == "GET" and path == "/api/sessions":
                return self._send_ok(services.list_sessions())

            if method == "GET" and path == "/api/sessions/archive":
                chat_key = qs.get("chat_key", [""])[0]
                session_key = qs.get("session_key", [""])[0]
                target_id = qs.get("target_id", [""])[0]
                is_group_raw = qs.get("is_group", [""])[0]
                is_group = _parse_bool_param(is_group_raw, False) if is_group_raw != "" else None
                q = qs.get("q", [""])[0]
                limit = _parse_int_param(qs.get("limit", ["80"])[0], 80, min_val=1, max_val=200)
                offset = _parse_int_param(qs.get("offset", ["0"])[0], 0, min_val=0)
                return self._send_ok(
                    services.get_session_archive(
                        chat_key=chat_key,
                        session_key=session_key,
                        is_group=is_group,
                        target_id=target_id,
                        query=q,
                        limit=limit,
                        offset=offset,
                    )
                )

            if method == "POST" and path == "/api/sessions/send":
                body = self._read_json_body()
                return self._send_ok(services.send_session_message(body))

            if method == "POST" and path == "/api/sessions/send-voice":
                body = self._read_json_body(max_bytes=MAX_VOICE_UPLOAD_BYTES)
                return self._send_ok(services.send_session_voice(body))

            if path.startswith("/api/sessions/"):
                sid = urllib.parse.unquote(path[len("/api/sessions/"):]).strip("/")
                if method == "GET" and sid not in ("archive", "send", "send-voice"):
                    limit = _parse_int_param(qs.get("limit", ["120"])[0], 120, min_val=1, max_val=1000)
                    hide_silent = _parse_bool_param(qs.get("hide_silent", [""])[0], False)
                    q = qs.get("q", [""])[0]
                    return self._send_ok(services.get_session_detail(sid, limit=limit, hide_silent=hide_silent, query=q))
                if method == "DELETE" and sid not in ("archive", "send", "send-voice"):
                    return self._send_ok(services.delete_session(sid))

            if method == "GET" and path == "/api/napcat/group-history":
                gid = qs.get("group_id", [""])[0]
                count = _parse_int_param(qs.get("count", ["30"])[0], 30, min_val=1, max_val=100)
                return self._send_ok(services.get_napcat_group_history(gid, count=count))

            if method == "GET" and path == "/api/napcat/info":
                force = _parse_bool_param(qs.get("refresh", [""])[0], False)
                return self._send_ok(services.get_napcat_info(force=force))

            if method == "GET" and path == "/api/napcat/sys-stream":
                return self._handle_napcat_sys_stream()

            if method == "GET" and path == "/api/napcat/log-stream":
                return self._handle_napcat_log_stream()

            if method == "GET" and path == "/api/napcat/qrcode":
                return self._send_ok(services.get_napcat_qrcode())

            if method == "POST" and path == "/api/napcat/login/refresh-qr":
                self._read_json_body(allow_empty=True)
                return self._send_ok(services.refresh_napcat_qrcode())

            if method == "POST" and path == "/api/napcat/login/quick":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    raise stores.StoreError("无效的快捷登录请求")
                return self._send_ok(services.napcat_quick_login(body.get("uin", "")))

            if method == "POST" and path == "/api/napcat/login/auto-account":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    raise stores.StoreError("无效的自动登录设置请求")
                return self._send_ok(services.napcat_set_auto_login_qq(body.get("uin", "")))

            if method == "PUT" and path == "/api/napcat/ob11-config":
                body = self._read_json_body()
                return self._send_ok(services.update_napcat_ob11_config(body))

            if method == "PUT" and path == "/api/napcat/core-config":
                body = self._read_json_body()
                return self._send_ok(services.update_napcat_core_config(body))

            if method == "POST" and path == "/api/napcat/plugins/status":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    raise stores.StoreError("无效的插件状态更新请求")
                return self._send_ok(
                    services.set_napcat_plugin_status(body.get("id", ""), bool(body.get("enable", False)))
                )

            if method == "GET" and path == "/api/napcat/log-files":
                return self._send_ok(services.get_napcat_log_files())

            if method == "GET" and path == "/api/napcat/log-file":
                log_id = qs.get("id", [""])[0]
                return self._send_ok(services.get_napcat_log_file(log_id))

            if method == "GET" and path == "/api/napcat/debug/schemas":
                return self._send_ok(services.get_napcat_debug_schemas())

            if method == "POST" and path == "/api/napcat/debug/call":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    raise stores.StoreError("无效的接口调试请求")
                return self._send_ok(services.call_napcat_debug_api(body.get("action", ""), body.get("params")))

            if method == "POST" and path == "/api/napcat/process/restart":
                self._read_json_body(allow_empty=True)
                return self._send_ok(services.restart_napcat_process())

            if method == "PUT" and path == "/api/napcat/whitelist":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    raise stores.StoreError("无效的群聊白名单更新请求")
                enabled = body.get("enabled", False)
                group_ids = body.get("group_ids", [])
                reload_core = bool(body.get("reload_core", body.get("restart_ws_guard", False)))
                return self._send_ok(
                    services.update_group_whitelist_action(
                        enabled=enabled,
                        group_ids=group_ids,
                        reload_core=reload_core,
                    )
                )

            if method == "GET" and path == "/api/napcat/logs":
                lines = _parse_int_param(qs.get("lines", ["120"])[0], 120, min_val=20, max_val=500)
                return self._send_ok(services.get_napcat_logs(lines=lines))

            if method == "POST" and path.startswith("/api/napcat/container/"):
                action = urllib.parse.unquote(path[len("/api/napcat/container/"):]).strip("/")
                self._read_json_body(allow_empty=True)
                return self._send_ok(services.control_napcat_container(action))

            # --- Categorized Control Workbench & Presets ---
            if method == "GET" and path == "/api/workbench":
                return self._send_ok(stores.get_workbench_state())

            if method == "PUT" and path == "/api/workbench":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    raise stores.StoreError("无效的工作台更新请求")
                env_updates = body.get("env_updates") if "env_updates" in body else body.get("env", {})
                toml_updates = body.get("toml_updates") if "toml_updates" in body else body.get("toml", {})
                apply_restart = str(body.get("apply_restart") or "").strip().lower()

                res = stores.update_workbench(env_updates=env_updates, toml_updates=toml_updates)
                control_action = ""
                if apply_restart == "auto":
                    if res.get("restart_scope") == "full":
                        control_action = "restart-bot"
                elif apply_restart in ("core", "reload-core"):
                    control_action = "reload-core"
                elif apply_restart in ("full", "restart-bot"):
                    control_action = "restart-bot"

                control_result = None
                if control_action:
                    try:
                        control_result = services.run_control(control_action)
                    except stores.StoreError as ce:
                        control_result = {
                            "action": control_action,
                            "ok": False,
                            "error": ce.message,
                            "message": ce.message,
                        }
                res["control_result"] = control_result
                return self._send_ok(res)

            if method == "POST" and path == "/api/workbench/presets":
                body = self._read_json_body()
                return self._send_ok(stores.save_custom_preset(body))

            if method == "DELETE" and path.startswith("/api/workbench/presets/"):
                preset_id = urllib.parse.unquote(path[len("/api/workbench/presets/"):]).strip("/")
                return self._send_ok(stores.delete_custom_preset(preset_id))

            # --- Group Member Join Requests (Live Monitor & Approval) ---
            if method == "GET" and path == "/api/group-requests/stream":
                return self._handle_group_requests_stream(qs)

            if method == "GET" and path == "/api/group-requests":
                status = qs.get("status", ["all"])[0] or "all"
                group_id = qs.get("group_id", [""])[0]
                sub_type = qs.get("sub_type", [""])[0]
                q = qs.get("q", [""])[0]
                limit = _parse_int_param(qs.get("limit", ["100"])[0], 100, min_val=1, max_val=500)
                offset = _parse_int_param(qs.get("offset", ["0"])[0], 0, min_val=0)
                sync_flag = _parse_bool_param(qs.get("sync", [""])[0], False)
                return self._send_ok(
                    services.list_group_requests(
                        status=status,
                        group_id=group_id,
                        sub_type=sub_type,
                        query=q,
                        limit=limit,
                        offset=offset,
                        sync=sync_flag,
                    )
                )

            if method == "GET" and path == "/api/group-requests/policy":
                return self._send_ok(services.get_group_requests_policy())

            if method == "PUT" and path == "/api/group-requests/policy":
                body = self._read_json_body()
                return self._send_ok(services.update_group_requests_policy(body))

            if method == "POST" and path == "/api/group-requests/policy/test":
                body = self._read_json_body()
                return self._send_ok(services.test_group_requests_policy(body))

            if method == "POST" and path == "/api/group-requests/sync":
                body = self._read_json_body(allow_empty=True)
                count = body.get("count", 50) if isinstance(body, dict) else 50
                return self._send_ok(services.sync_group_requests(count=count))

            if method == "POST" and path == "/api/group-requests/batch":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    raise stores.StoreError("无效的批量审批请求")
                return self._send_ok(
                    services.batch_group_requests(
                        body.get("ids"),
                        action=body.get("action", "approve"),
                        reason=body.get("reason", ""),
                    )
                )

            if method == "POST" and path == "/api/group-requests/clear":
                body = self._read_json_body(allow_empty=True)
                before_days = body.get("before_days", 0) if isinstance(body, dict) else 0
                return self._send_ok(services.clear_group_requests(before_days=before_days))

            if method == "POST" and path.startswith("/api/group-requests/"):
                rest = path[len("/api/group-requests/"):].strip("/")
                parts = [urllib.parse.unquote(p) for p in rest.split("/") if p]
                if len(parts) == 2 and parts[0] not in ("policy", "sync", "batch", "clear", "stream"):
                    req_id, action = parts[0], parts[1]
                    if action == "approve":
                        body = self._read_json_body(allow_empty=True)
                        send_welcome = bool(body.get("send_welcome", True)) if isinstance(body, dict) else True
                        return self._send_ok(
                            services.approve_group_request(req_id, send_welcome=send_welcome)
                        )
                    if action == "reject":
                        body = self._read_json_body(allow_empty=True)
                        reason = body.get("reason", "") if isinstance(body, dict) else ""
                        return self._send_ok(
                            services.reject_group_request(req_id, reason=reason)
                        )

            # --- Bot Permissions (hot-reloaded) ---
            if method == "GET" and path == "/api/permissions":
                force = _parse_bool_param(qs.get("refresh", [""])[0], False)
                return self._send_ok(services.get_permissions_overview(force_groups=force))

            if method == "PUT" and path == "/api/permissions":
                body = self._read_json_body()
                stores.update_permissions(body)
                return self._send_ok(services.get_permissions_overview())

            if method == "POST" and path == "/api/permissions/template":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    raise stores.StoreError("无效的模板请求")
                stores.apply_permissions_template(
                    template_id=body.get("template_id"),
                    keep_groups=bool(body.get("keep_groups", True)),
                    keep_limits=bool(body.get("keep_limits", True)),
                )
                return self._send_ok(services.get_permissions_overview())

            if method == "POST" and path == "/api/permissions/reset":
                body = self._read_json_body(allow_empty=True)
                keep_groups = bool(body.get("keep_groups", False)) if isinstance(body, dict) else False
                stores.reset_permissions(keep_groups=keep_groups)
                return self._send_ok(services.get_permissions_overview())

            if method == "POST" and path == "/api/permissions/evaluate":
                body = self._read_json_body()
                return self._send_ok(stores.evaluate_permission(body))

            if path.startswith("/api/permissions/groups/"):
                gid = urllib.parse.unquote(path[len("/api/permissions/groups/"):]).strip("/")
                if method == "PUT":
                    body = self._read_json_body()
                    stores.update_group_permissions(gid, body)
                    return self._send_ok(services.get_permissions_overview())
                if method == "DELETE":
                    stores.delete_group_permissions(gid)
                    return self._send_ok(services.get_permissions_overview())

            # --- Modular Plugins (hot-reloaded) ---
            if method == "GET" and path == "/api/plugins":
                refresh = _parse_bool_param(qs.get("refresh", [""])[0], False)
                return self._send_ok(stores.get_plugins_state(force=refresh))

            if method == "PUT" and path == "/api/plugins":
                body = self._read_json_body()
                return self._send_ok(stores.update_plugins(body))

            if method == "POST" and path == "/api/plugins/preset":
                body = self._read_json_body()
                if not isinstance(body, dict):
                    raise stores.StoreError("无效的插件预设请求")
                return self._send_ok(stores.apply_plugin_preset(body.get("preset_id", "")))

            if method == "POST" and path == "/api/plugins/reset":
                self._read_json_body(allow_empty=True)
                return self._send_ok(stores.reset_plugins())

            if method == "POST" and path == "/api/plugins/rescan":
                self._read_json_body(allow_empty=True)
                return self._send_ok(stores.rescan_plugins())

            if method == "PUT" and path.startswith("/api/plugins/"):
                plugin_id = urllib.parse.unquote(path[len("/api/plugins/"):]).strip("/")
                if "/" not in plugin_id and plugin_id not in ("", "preset", "reset", "rescan"):
                    body = self._read_json_body()
                    return self._send_ok(stores.update_single_plugin(plugin_id, body))

            # --- Sticker Library ---
            if method == "GET" and path == "/api/stickers":
                return self._send_ok(stores.get_stickers_state())

            if method == "POST" and path == "/api/stickers/upload":
                body = self._read_json_body(max_bytes=MAX_STICKER_UPLOAD_BYTES)
                return self._send_ok(stores.upload_sticker(body))

            if method == "POST" and path == "/api/stickers/annotate":
                body = self._read_json_body(allow_empty=True)
                return self._send_ok(stores.annotate_stickers(body))

            if method == "POST" and path == "/api/stickers/batch":
                body = self._read_json_body()
                return self._send_ok(stores.batch_stickers(body))

            if path.startswith("/api/stickers/"):
                rest = path[len("/api/stickers/"):].strip("/")
                parts = [urllib.parse.unquote(p) for p in rest.split("/") if p]
                if len(parts) == 1 and parts[0] not in ("upload", "annotate", "batch"):
                    sid = parts[0]
                    if method == "PUT":
                        body = self._read_json_body()
                        return self._send_ok(stores.update_sticker_entry(sid, body))
                    if method == "DELETE":
                        return self._send_ok(stores.delete_sticker_entry(sid))
                elif len(parts) == 2 and parts[0] not in ("upload", "annotate", "batch"):
                    sid, sub = parts[0], parts[1]
                    if sub == "image" and method == "GET":
                        raw, mime = stores.read_sticker_image_bytes(sid)
                        return self._send_binary(raw, mime)
                    if sub == "annotate" and method == "POST":
                        self._read_json_body(allow_empty=True)
                        return self._send_ok(stores.annotate_sticker_entry(sid))

            # --- Persona ---
            if method == "GET" and path == "/api/persona":
                return self._send_ok(stores.get_persona())

            if method == "PUT" and path == "/api/persona/gemini":
                body = self._read_json_body()
                content = body.get("content")
                create_backup = bool(body.get("create_backup", body.get("backup", True)))
                sync_sandbox = bool(body.get("sync_sandbox", True))
                return self._send_ok(
                    stores.save_gemini(content, create_backup=create_backup, sync_to_sandbox=sync_sandbox)
                )

            if method == "PUT" and path == "/api/persona/character-card":
                body = self._read_json_body()
                content = body.get("content")
                create_backup = bool(body.get("create_backup", body.get("backup", True)))
                return self._send_ok(stores.save_character_card(content, create_backup=create_backup))

            if method == "GET" and path.startswith("/api/persona/backup/"):
                bid = urllib.parse.unquote(path[len("/api/persona/backup/"):]).strip("/")
                target = qs.get("target", ["gemini"])[0] or "gemini"
                return self._send_ok(stores.get_persona_backup_diff(bid, target=target))

            # --- User & Group Memories (v2 SQLite engine) ---
            if method == "GET" and path == "/api/memories":
                q = qs.get("q", [""])[0]
                search = qs.get("search", [""])[0]
                flt = qs.get("filter", ["all"])[0] or "all"
                gid = qs.get("group_id", [""])[0]
                sort_by = qs.get("sort", ["last_seen"])[0] or "last_seen"
                category = qs.get("category", [""])[0]
                scope = qs.get("scope", [""])[0]
                chat_key = qs.get("chat_key", [""])[0]
                disclosure_policy = qs.get("disclosure_policy", [""])[0]
                mem_status = qs.get("status", [""])[0]
                lifecycle_state = qs.get("lifecycle_state", [""])[0]
                limit = _parse_int_param(qs.get("limit", ["200"])[0], 200, min_val=1, max_val=1000)
                offset = _parse_int_param(qs.get("offset", ["0"])[0], 0, min_val=0)
                gmap = services.napcat_get_group_list().get("group_map", {})
                return self._send_ok(
                    stores.list_memories(
                        q=q,
                        filter_mode=flt,
                        group_id=gid,
                        sort_by=sort_by,
                        group_map=gmap,
                        category=category,
                        scope=scope,
                        chat_key=chat_key,
                        disclosure_policy=disclosure_policy,
                        status=mem_status,
                        lifecycle_state=lifecycle_state,
                        search=search,
                        limit=limit,
                        offset=offset,
                    )
                )

            if path.startswith("/api/memories/"):
                rest = path[len("/api/memories/"):].strip("/")
                parts = [urllib.parse.unquote(p) for p in rest.split("/") if p]

                # Exact fixed-prefix routes MUST take precedence over <uid>
                if parts == ["groups"] and method == "GET":
                    gmap = services.napcat_get_group_list().get("group_map", {})
                    return self._send_ok(stores.list_group_memories(group_map=gmap))

                if len(parts) == 2 and parts[0] == "groups":
                    gid = parts[1]
                    if method == "GET":
                        gmap = services.napcat_get_group_list().get("group_map", {})
                        return self._send_ok(stores.get_group_memory(gid, group_map=gmap))
                    if method == "PUT":
                        body = self._read_json_body()
                        gmap = services.napcat_get_group_list().get("group_map", {})
                        return self._send_ok(stores.update_group_memory(gid, body, group_map=gmap))

                # --- Window summaries (session_handoffs): edit / delete after a correction ---
                if len(parts) == 2 and parts[0] == "handoffs":
                    if method == "PUT":
                        body = self._read_json_body()
                        return self._send_ok(stores.update_session_handoff(parts[1], body))
                    if method == "DELETE":
                        self._read_json_body(allow_empty=True)
                        return self._send_ok(stores.delete_session_handoff(parts[1]))

                # --- Group state (群状态: member cards / memes / open items / claims / self notes) ---
                if parts == ["gstate"] and method == "GET":
                    gmap = services.napcat_get_group_list().get("group_map", {})
                    return self._send_ok(
                        stores.list_group_state(
                            chat_key=qs.get("chat_key", [""])[0],
                            block=qs.get("block", [""])[0],
                            status=qs.get("status", ["active"])[0] or "active",
                            member_uid=qs.get("member_uid", [""])[0],
                            q=qs.get("q", [""])[0],
                            limit=_parse_int_param(qs.get("limit", ["300"])[0], 300, min_val=1, max_val=1000),
                            group_map=gmap,
                        )
                    )

                if parts == ["gstate", "ops"] and method == "GET":
                    return self._send_ok(
                        stores.list_group_state_ops(
                            chat_key=qs.get("chat_key", [""])[0],
                            limit=_parse_int_param(qs.get("limit", ["40"])[0], 40, min_val=1, max_val=200),
                        )
                    )

                if parts == ["gstate", "undo"] and method == "POST":
                    body = self._read_json_body()
                    if not isinstance(body, dict):
                        raise stores.StoreError("请求体必须是 JSON 对象")
                    return self._send_ok(stores.undo_group_state_batch(body.get("batch", "")))

                if parts == ["gstate", "undo-member"] and method == "POST":
                    body = self._read_json_body()
                    if not isinstance(body, dict):
                        raise stores.StoreError("请求体必须是 JSON 对象")
                    return self._send_ok(
                        stores.undo_group_state_member(
                            body.get("chat_key", ""),
                            body.get("member_uid", ""),
                            since_days=body.get("since_days", 0),
                        )
                    )

                if parts == ["gstate", "prune-self"] and method == "POST":
                    self._read_json_body(allow_empty=True)
                    return self._send_ok(stores.prune_group_state_self())

                if len(parts) == 3 and parts[0] == "gstate" and parts[1] == "items" and method == "POST":
                    body = self._read_json_body()
                    if not isinstance(body, dict):
                        raise stores.StoreError("请求体必须是 JSON 对象")
                    return self._send_ok(stores.update_group_state_item(parts[2], body.get("action", "")))

                # --- Other bots the curator nominated (confirm → PEER_BOT_QQ_IDS) ---
                if parts == ["gstate", "bots"] and method == "GET":
                    gmap = services.napcat_get_group_list().get("group_map", {})
                    return self._send_ok(stores.list_peer_bot_candidates(group_map=gmap))

                if len(parts) == 3 and parts[0] == "gstate" and parts[1] == "bots" and method == "POST":
                    body = self._read_json_body()
                    if not isinstance(body, dict):
                        raise stores.StoreError("请求体必须是 JSON 对象")
                    return self._send_ok(
                        stores.decide_peer_bot_candidate(parts[2], body.get("action", ""), name=body.get("name", ""))
                    )

                if parts == ["conflicts"] and method == "GET":
                    return self._send_ok(stores.list_memory_conflicts())

                if len(parts) == 3 and parts[0] == "conflicts" and parts[2] == "resolve" and method == "POST":
                    mem_id = parts[1]
                    body = self._read_json_body()
                    if not isinstance(body, dict):
                        raise stores.StoreError("请求体必须是 JSON 对象")
                    return self._send_ok(
                        stores.resolve_memory_conflict(
                            mem_id,
                            body.get("action", ""),
                            partner_id=body.get("partner_id", ""),
                        )
                    )

                if parts == ["maintenance", "flush"] and method == "POST":
                    body = self._read_json_body(allow_empty=True)
                    if not isinstance(body, dict):
                        body = {}
                    try:
                        idle_mins = float(body.get("idle_mins", 0.0))
                    except (TypeError, ValueError):
                        raise stores.StoreError("idle_mins 必须是数字")
                    return self._send_ok(
                        stores.run_memory_maintenance_flush(
                            async_run=bool(body.get("async", True)),
                            idle_mins=idle_mins,
                        )
                    )

                if parts == ["maintenance", "sleep"] and method == "POST":
                    body = self._read_json_body(allow_empty=True)
                    if not isinstance(body, dict):
                        body = {}
                    return self._send_ok(
                        stores.run_memory_maintenance_sleep(
                            async_run=bool(body.get("async", True)),
                            force=bool(body.get("force", True)),
                            skip_llm=bool(body.get("skip_llm", False)),
                        )
                    )

                if parts == ["dlq"] and method == "GET":
                    limit = _parse_int_param(qs.get("limit", ["100"])[0], 100, min_val=1, max_val=500)
                    ck = qs.get("chat_key", [""])[0]
                    return self._send_ok(stores.list_dlq_messages(limit=limit, chat_key=ck))

                if len(parts) == 3 and parts[0] == "dlq" and parts[2] == "replay" and method == "POST":
                    self._read_json_body(allow_empty=True)
                    return self._send_ok(stores.replay_dlq_message(parts[1]))

                if len(parts) == 3 and parts[0] == "dlq" and parts[2] == "discard" and method == "POST":
                    self._read_json_body(allow_empty=True)
                    return self._send_ok(stores.discard_dlq_message(parts[1]))

                if parts == ["tombstones"] and method == "GET":
                    limit = _parse_int_param(qs.get("limit", ["200"])[0], 200, min_val=1, max_val=500)
                    scope = qs.get("scope", [""])[0]
                    owner_uid = qs.get("owner_uid", [""])[0]
                    return self._send_ok(
                        stores.list_memory_tombstones(limit=limit, scope=scope, owner_uid=owner_uid)
                    )

                if len(parts) == 2 and parts[0] == "tombstones" and method == "DELETE":
                    return self._send_ok(stores.delete_memory_tombstone(parts[1]))

                if len(parts) == 3 and parts[0] == "items" and parts[2] == "restore" and method == "POST":
                    mem_id = parts[1]
                    body = self._read_json_body(allow_empty=True)
                    clear_tomb = bool(body.get("clear_tombstone", False)) if isinstance(body, dict) else False
                    return self._send_ok(stores.restore_memory_item(mem_id, clear_tombstone=clear_tomb))

                if len(parts) == 2 and parts[1] == "traces" and method == "GET":
                    uid = parts[0]
                    limit = _parse_int_param(qs.get("limit", ["20"])[0], 20, min_val=1, max_val=100)
                    return self._send_ok(stores.get_user_memory_traces(uid, limit=limit))

                if len(parts) == 2 and parts[1] == "consolidate" and method == "POST":
                    uid = parts[0]
                    body = self._read_json_body(allow_empty=True)
                    scope = body.get("scope", "public") if isinstance(body, dict) else "public"
                    return self._send_ok(stores.trigger_consolidation(uid, scope=scope))

                if len(parts) == 1 and parts[0] not in ("groups", "conflicts", "maintenance", "items", "dlq", "tombstones", "gstate"):
                    uid = parts[0]
                    if method == "GET":
                        gmap = services.napcat_get_group_list().get("group_map", {})
                        return self._send_ok(stores.get_memory(uid, group_map=gmap))
                    if method == "PUT":
                        body = self._read_json_body()
                        gmap = services.napcat_get_group_list().get("group_map", {})
                        return self._send_ok(stores.update_memory(uid, body, group_map=gmap))
                    if method == "DELETE":
                        return self._send_ok(stores.delete_memory(uid))

            # --- Config & Tools ---
            if method == "GET" and path == "/api/config":
                return self._send_ok(stores.get_config())

            if method == "PUT" and path == "/api/config/env":
                body = self._read_json_body()
                if isinstance(body, dict) and "updates" in body and isinstance(body["updates"], dict):
                    updates = body["updates"]
                    sync_toml = bool(body.get("sync_toml", True))
                elif isinstance(body, dict):
                    sync_toml = bool(body.get("sync_toml", True))
                    updates = {k: v for k, v in body.items() if k != "sync_toml"}
                else:
                    raise stores.StoreError("无效的配置更新请求")
                return self._send_ok(stores.update_bot_env(updates, sync_toml=sync_toml))

            if method == "POST" and path == "/api/config/sync-toml":
                self._read_json_body(allow_empty=True)
                return self._send_ok(stores.sync_env_to_toml())

            if method == "POST" and path == "/api/tools/test-repeat":
                body = self._read_json_body()
                text = body.get("text", "") if isinstance(body, dict) else ""
                return self._send_ok(stores.test_repeat_text(text))

            # --- Logs ---
            if method == "GET" and path == "/api/logs/tail":
                source = qs.get("source", ["all"])[0] or "all"
                lines = _parse_int_param(qs.get("lines", ["150"])[0], 150, min_val=1, max_val=2000)
                level = qs.get("level", [""])[0]
                q = qs.get("q", [""])[0]
                return self._send_ok(services.tail_logs(source=source, lines=lines, level=level, query=q))

            if method == "GET" and path == "/api/logs/stream":
                return self._handle_log_stream(qs)

            # --- Workspace & Backups ---
            if method == "GET" and path == "/api/workspace":
                return self._send_ok(stores.list_workspace())

            if method == "GET" and path == "/api/workspace/file":
                rel_path = qs.get("path", [""])[0]
                root = qs.get("root", [""])[0]
                return self._send_ok(stores.read_workspace_file(rel_path, root=root))

            return self._send_error_json(f"未找到路由：{method} {path}", status_code=404)

        except stores.SensitiveMemoryError as e:
            raw_matches = e.matches if isinstance(e.matches, (list, tuple, set)) else ([e.matches] if e.matches else [])
            matched_tokens = set()
            norm_matches = []
            for m in raw_matches:
                if isinstance(m, dict):
                    tok = str(m.get("matched") or "").strip()
                    norm_matches.append(m)
                else:
                    tok = str(m or "").strip()
                    if tok:
                        norm_matches.append({"field": "text", "matched": tok})
                if tok:
                    matched_tokens.add(tok)
            matched_preview = "、".join(sorted(matched_tokens)[:5])
            msg = f"{e.message}（命中：{matched_preview}）" if matched_preview else e.message
            return self._send_error_json(msg, status_code=e.status_code, extra={"matches": norm_matches})
        except stores.StoreError as e:
            return self._send_error_json(e.message, status_code=e.status_code, extra=e.extra)
        except Exception:
            ts = time.strftime("%H:%M:%S")
            sys.stderr.write(f"[{ts}] [webui] Unhandled exception on {method} {path}:\n")
            traceback.print_exc(file=sys.stderr)
            sys.stderr.flush()
            return self._send_error_json("服务器内部错误", status_code=500)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_OPTIONS(self):
        if self._validate_host() is None:
            return
        if not self._validate_framing():
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Allow", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header("Content-Length", "0")
        self._send_security_headers()
        self.end_headers()


def create_server(host=None, port=None, allow_remote=None, auth_token=None, require_auth=None):
    bind_host = (host or os.environ.get("WEBUI_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    bind_port = int(port if port is not None else (os.environ.get("WEBUI_PORT") or 8765))
    return HajimiHTTPServer(
        (bind_host, bind_port),
        HajimiRequestHandler,
        allow_remote=allow_remote,
        auth_token=auth_token,
        require_auth=require_auth,
    )


def run_server(host=None, port=None, allow_remote=None):
    os.environ["HAKIMI_DISABLE_HOST_CUSTOM_PLUGINS"] = "1"
    bind_host = (host or os.environ.get("WEBUI_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    bind_port = int(port if port is not None else (os.environ.get("WEBUI_PORT") or 8765))

    try:
        server = create_server(host=bind_host, port=bind_port, allow_remote=allow_remote)
    except ValueError as exc:
        print(f"启动失败：{exc}", file=sys.stderr, flush=True)
        sys.exit(2)

    def _handle_signal(signum, _frame):
        _SHUTDOWN_EVENT.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _handle_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_signal)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _handle_signal)

    actual_port = server.server_address[1]
    url_host = f"[{server.bind_host}]" if ":" in server.bind_host else server.bind_host
    bind_desc = (
        "仅监听本机回环地址，按 Ctrl+C 停止"
        if server.is_loopback_bind
        else "已开启远程监听（--allow-remote，强制令牌鉴权），按 Ctrl+C 停止"
    )
    auth_desc = (
        f"已开启令牌鉴权（令牌文件: {server.auth_token_path}）"
        if server.require_auth and server.auth_token_path
        else ("已开启令牌鉴权（WEBUI_AUTH_TOKEN）" if server.require_auth else "本机访问免登录（需要令牌时设置 WEBUI_REQUIRE_AUTH=1）")
    )
    if not server.require_auth:
        # Drop the stale token file so `bot_runner webui open` stops attaching a useless one-time code.
        try:
            os.remove(_get_webui_token_path())
        except OSError:
            pass

    print("==========================================", flush=True)
    print("  QQ 机器人「哈基米」本地 Web 控制台", flush=True)
    print(f"  访问地址: http://{url_host}:{actual_port}", flush=True)
    print(f"  项目目录: {stores.PROJECT_DIR}", flush=True)
    print(f"  鉴权状态: {auth_desc}", flush=True)
    print(f"  {bind_desc}", flush=True)
    print("==========================================", flush=True)

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        _SHUTDOWN_EVENT.set()
        server.server_close()


def _reconfigure_stdio():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main():
    os.environ["HAKIMI_DISABLE_HOST_CUSTOM_PLUGINS"] = "1"
    _reconfigure_stdio()
    parser = argparse.ArgumentParser(description="QQ Bot「哈基米」本地 Web UI 后端")
    parser.add_argument(
        "--host",
        default=os.environ.get("WEBUI_HOST", "127.0.0.1"),
        help="监听地址（默认 127.0.0.1）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("WEBUI_PORT", "8765")),
        help="监听端口（默认 8765）",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        default=None,
        help="允许监听非回环地址（强制启用令牌鉴权）",
    )
    args = parser.parse_args()
    run_server(host=args.host, port=args.port, allow_remote=True if args.allow_remote else None)


if __name__ == "__main__":
    main()

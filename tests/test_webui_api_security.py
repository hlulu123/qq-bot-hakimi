#!/usr/bin/env python3
"""Isolated security & API regression tests for the WebUI HTTP server, config/TOML stores,
NapCat API proxy redaction/debug/SSE/timeout hardening, and memory conflict AuthZ.

Every TestCase runs inside `IsolatedProjectMixin` so live `data/`, `bot.env`,
`config.toml`, and `napcat/` are never read or modified.
"""
from __future__ import annotations

import http.client
import http.server
import json
import os
import socket
import stat
import sys
import threading
import time
import unittest
import urllib.error
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

# Import modules before `start_project_isolation()` so `_isolation.py` patches all module globals.
import bot_env  # noqa: E402
import bot_permissions  # noqa: E402
import bot_plugins  # noqa: E402
import chat_history  # noqa: E402
import group_requests  # noqa: E402
import sticker_library  # noqa: E402
import token_usage  # noqa: E402
import user_memory  # noqa: E402
from tests._isolation import IsolatedProjectMixin  # noqa: E402
from webui import memory_store as webui_memory_store  # noqa: E402
from webui import napcat_api  # noqa: E402
from webui import server as webui_server  # noqa: E402
from webui import services as webui_services  # noqa: E402
from webui import stores as webui_stores  # noqa: E402

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover - Python 3.9/3.10 fallback
    tomllib = None


_SAMPLE_CONFIG_TOML = """\
[management]
enabled = true
port = 9820
token = "mgmt_secret_token_alpha_999"

[display] # inline comment on display header
mode = "compact"
thinking_messages = false
tool_messages = false
reply_footer = false

[[projects]] # main project section
name = "qq-gemini-acp"
admin_from = "10001"
agent_session_idle_timeout_mins = 30
reset_on_idle_mins = 360

[projects.auto_compress]
enabled = true
max_tokens = 120000
min_gap_mins = 15

[projects.users.roles.admin] # admin role comment
user_ids = [
  "10001",
]

[projects.platforms.options] # platform options
token = "napcat_secret_token_alpha_999"
ws_url = "ws://127.0.0.1:3002"
http_url = "http://127.0.0.1:3000"
allow_from = "*"
require_mention = false
"""


def _raw_http_exchange(port: int, raw_request: bytes, timeout: float = 4.0):
    """Send raw HTTP/1.1 bytes to 127.0.0.1:`port` and parse (status, headers_list, body_bytes)."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(raw_request)
        chunks = []
        while True:
            try:
                data = sock.recv(65536)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data)
            joined = b"".join(chunks)
            if b"\r\n\r\n" in joined:
                head, rest = joined.split(b"\r\n\r\n", 1)
                cl = None
                for ln in head.split(b"\r\n")[1:]:
                    k, sep, v = ln.partition(b":")
                    if sep and k.strip().lower() == b"content-length":
                        try:
                            cl = int(v.strip())
                        except ValueError:
                            cl = None
                if cl is not None and len(rest) >= cl:
                    break
    raw = b"".join(chunks)
    head_bytes, _, body_bytes = raw.partition(b"\r\n\r\n")
    head_lines = head_bytes.decode("iso-8859-1", errors="replace").split("\r\n")
    status_parts = head_lines[0].split(" ", 2) if head_lines else []
    status_code = int(status_parts[1]) if len(status_parts) >= 2 and status_parts[1].isdigit() else 0
    headers = []
    for ln in head_lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers.append((k.strip(), v.strip()))
    return status_code, headers, body_bytes


def _header_value(headers, name: str) -> str:
    low = name.lower()
    for k, v in headers:
        if k.lower() == low:
            return v
    return ""


class _WebUIServerBase(IsolatedProjectMixin, unittest.TestCase):
    """Base TestCase spinning up an isolated ephemeral HajimiHTTPServer on 127.0.0.1:0."""

    ISOLATION_STUB_SERVICES = True
    AUTH_TOKEN = "iso_test_webui_token_0123456789abcdef"

    def setUp(self) -> None:
        self.iso_paths = self.start_project_isolation(
            stub_services=True,
            extra_env={
                "WEBUI_AUTH_TOKEN": self.AUTH_TOKEN,
                "WEBUI_NO_AUTH": "",
                "WEBUI_REQUIRE_AUTH": "1",
                "WEBUI_ALLOW_REMOTE": "",
                "WEBUI_DEBUG_ALLOW_MUTATING": "",
            },
        )
        # Seed isolated bot.env and config.toml
        with open(self.iso_paths["bot_env_file"], "w", encoding="utf-8") as fh:
            fh.write(
                "BOT_QQ_ID=1000000001\n"
                "ADMIN_QQ_IDS=10001\n"
                "NAPCAT_TOKEN=napcat_secret_token_alpha_999\n"
                "NAPCAT_HTTP_URL=http://127.0.0.1:3000\n"
                "NAPCAT_WS_URL=ws://127.0.0.1:3001\n"
                "GROUP_HISTORY_COUNT=20\n"
            )
        with open(self.iso_paths["config_toml"], "w", encoding="utf-8") as fh:
            fh.write(_SAMPLE_CONFIG_TOML)

        napcat_api.invalidate_caches()
        self.server = webui_server.HajimiHTTPServer(
            ("127.0.0.1", 0),
            webui_server.HajimiRequestHandler,
            auth_token=self.AUTH_TOKEN,
            require_auth=True,
        )
        self.port = self.server.server_address[1]
        self._srv_thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._srv_thread.start()

    def tearDown(self) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
            self._srv_thread.join(timeout=3)
        finally:
            napcat_api.invalidate_caches()
            self.stop_project_isolation()

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | str | dict | None = None,
        headers: dict | None = None,
        auth: bool = True,
        csrf: bool = True,
    ):
        hdrs = {}
        if auth:
            hdrs["X-WebUI-Token"] = self.AUTH_TOKEN
        if csrf and method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
            hdrs["X-Requested-With"] = "XMLHttpRequest"

        raw_body = None
        if isinstance(body, dict):
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            raw_body = body.encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, (bytes, bytearray)):
            raw_body = bytes(body)

        if headers:
            for k, v in headers.items():
                if v is None:
                    hdrs.pop(k, None)
                else:
                    hdrs[k] = v

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4.0)
        try:
            conn.request(method, path, body=raw_body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = list(resp.getheaders())
            status = resp.status
        finally:
            conn.close()

        parsed = None
        try:
            parsed = json.loads(data.decode("utf-8"))
        except Exception:
            parsed = None
        return status, resp_headers, data, parsed


class TestWebUIAuthAndRemoteBind(_WebUIServerBase):
    """Local token authentication, HttpOnly SameSite=Strict cookie login, and remote bind refusal."""

    def test_unauthenticated_api_returns_401(self) -> None:
        status, headers, _, payload = self._request("GET", "/api/config", auth=False)
        self.assertEqual(status, 401)
        self.assertIsInstance(payload, dict)
        self.assertFalse(payload.get("ok"))
        self.assertIn("Bearer", _header_value(headers, "WWW-Authenticate"))

    def test_query_token_login_sets_secure_cookie_and_redirects(self) -> None:
        # Invalid query token must fail with 401 and set no cookie
        bad_status, bad_headers, _, _ = self._request(
            "GET", "/?token=wrong_token_value", auth=False
        )
        self.assertEqual(bad_status, 401)
        self.assertEqual(_header_value(bad_headers, "Set-Cookie"), "")

        # Valid query token returns 302 -> / with HttpOnly; SameSite=Strict cookie
        status, headers, _, _ = self._request(
            "GET", f"/?token={self.AUTH_TOKEN}", auth=False
        )
        self.assertEqual(status, 302)
        self.assertEqual(_header_value(headers, "Location"), "/")
        set_cookie = _header_value(headers, "Set-Cookie")
        self.assertIn(f"{webui_server.AUTH_COOKIE_NAME}={self.AUTH_TOKEN}", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)

        # Follow-up API request authenticating solely via that cookie succeeds (200)
        cookie_pair = set_cookie.split(";", 1)[0]
        ok_status, _, _, payload = self._request(
            "GET",
            "/api/config",
            auth=False,
            headers={"Cookie": cookie_pair},
        )
        self.assertEqual(ok_status, 200)
        self.assertTrue(payload.get("ok"))
        self.assertIn("env", payload.get("data") or {})

    def test_bearer_and_x_webui_token_headers_succeed(self) -> None:
        s_bearer, _, _, p_bearer = self._request(
            "GET",
            "/api/config",
            auth=False,
            headers={"Authorization": f"Bearer {self.AUTH_TOKEN}"},
        )
        self.assertEqual(s_bearer, 200)
        self.assertTrue(p_bearer.get("ok"))

        s_x, _, _, p_x = self._request(
            "GET",
            "/api/config",
            auth=False,
            headers={"X-WebUI-Token": self.AUTH_TOKEN},
        )
        self.assertEqual(s_x, 200)
        self.assertTrue(p_x.get("ok"))

        # Wrong Bearer / X-WebUI-Token must still return 401
        s_bad1, _, _, _ = self._request(
            "GET", "/api/config", auth=False, headers={"Authorization": "Bearer nope"}
        )
        s_bad2, _, _, _ = self._request(
            "GET", "/api/config", auth=False, headers={"X-WebUI-Token": "nope"}
        )
        self.assertEqual(s_bad1, 401)
        self.assertEqual(s_bad2, 401)

    def test_non_loopback_bind_refused_without_allow_remote(self) -> None:
        with mock.patch.dict(os.environ, {"WEBUI_ALLOW_REMOTE": ""}, clear=False):
            for host in ("0.0.0.0", "192.168.1.50", "::"):
                with self.subTest(host=host), self.assertRaises(ValueError):
                    webui_server.HajimiHTTPServer(
                        (host, 0),
                        webui_server.HajimiRequestHandler,
                        bind_and_activate=False,
                    )

        # With explicit allow_remote=True, remote bind forces require_auth=True even if WEBUI_NO_AUTH=1
        with mock.patch.dict(
            os.environ, {"WEBUI_NO_AUTH": "1", "WEBUI_ALLOW_REMOTE": "1"}, clear=False
        ):
            srv = webui_server.HajimiHTTPServer(
                ("0.0.0.0", 0),
                webui_server.HajimiRequestHandler,
                bind_and_activate=False,
                allow_remote=True,
                auth_token="remote_tok_1234567890",
            )
            try:
                self.assertTrue(srv.require_auth)
                self.assertFalse(srv.is_loopback_bind)
            finally:
                srv.server_close()

    def test_auto_generated_token_file_uses_0600_mode(self) -> None:
        with mock.patch.dict(os.environ, {"WEBUI_AUTH_TOKEN": ""}, clear=False):
            tok, tpath = webui_server._load_or_create_webui_token()
            self.assertGreaterEqual(len(tok), 32)
            self.assertTrue(tpath.startswith(self.iso_paths["run_dir"]))
            self.assertTrue(os.path.isfile(tpath))
            if os.name != "nt":
                mode = stat.S_IMODE(os.stat(tpath).st_mode)
                self.assertEqual(mode, 0o600)


class TestWebUILoopbackNoLoginDefault(unittest.TestCase):
    """Loopback WebUI needs no login token by default; WEBUI_REQUIRE_AUTH=1 turns it back on."""

    def _make(self, host="127.0.0.1", **kw):
        return webui_server.HajimiHTTPServer(
            (host, 0), webui_server.HajimiRequestHandler, bind_and_activate=False, **kw
        )

    def test_loopback_defaults_to_no_auth(self) -> None:
        with mock.patch.dict(os.environ, {"WEBUI_REQUIRE_AUTH": "", "WEBUI_NO_AUTH": ""}, clear=False):
            for host in ("127.0.0.1", "localhost", "::1"):
                with self.subTest(host=host):
                    srv = self._make(host)
                    try:
                        self.assertFalse(srv.require_auth)
                        self.assertEqual(srv.auth_token, "")
                    finally:
                        srv.server_close()

    def test_require_auth_env_turns_token_back_on(self) -> None:
        with mock.patch.dict(
            os.environ, {"WEBUI_REQUIRE_AUTH": "1", "WEBUI_AUTH_TOKEN": "opt_in_tok_1234567890"}, clear=False
        ):
            srv = self._make()
            try:
                self.assertTrue(srv.require_auth)
                self.assertEqual(srv.auth_token, "opt_in_tok_1234567890")
            finally:
                srv.server_close()

    def test_remote_bind_still_forces_token(self) -> None:
        with mock.patch.dict(os.environ, {"WEBUI_REQUIRE_AUTH": ""}, clear=False):
            srv = self._make("0.0.0.0", allow_remote=True, auth_token="remote_tok_1234567890")
            try:
                self.assertTrue(srv.require_auth)
            finally:
                srv.server_close()

    def test_require_auth_env_cannot_come_from_bot_env(self) -> None:
        self.assertIn("WEBUI_REQUIRE_AUTH", bot_env._DANGEROUS_ENV_KEYS)


class TestWebUIConfigEnvValidation(_WebUIServerBase):
    """PUT /api/config/env whitelist, dangerous keys, readonly locks, SSRF & embed key guard."""

    def test_unknown_key_rejected_400(self) -> None:
        status, _, _, payload = self._request(
            "PUT",
            "/api/config/env",
            body={"updates": {"CUSTOM_INJECTED_VAR": "1"}, "sync_toml": False},
        )
        self.assertEqual(status, 400)
        self.assertFalse(payload.get("ok"))

    def test_dangerous_keys_rejected_403(self) -> None:
        for key in ("LD_PRELOAD", "PYTHONPATH", "BOT_PLUGINS_DIR", "NAPCAT_CONFIG_DIR"):
            with self.subTest(key=key):
                status, _, _, payload = self._request(
                    "PUT",
                    "/api/config/env",
                    body={"updates": {key: "/tmp/evil"}, "sync_toml": False},
                )
                self.assertEqual(status, 403)
                self.assertFalse(payload.get("ok"))

    def test_readonly_keys_rejected_403(self) -> None:
        for key in ("AGY_BIN", "MEMORY_DB_PATH", "AGY_WORK_DIR", "CHAT_SANDBOX_DIR"):
            with self.subTest(key=key):
                status, _, _, payload = self._request(
                    "PUT",
                    "/api/config/env",
                    body={"updates": {key: "/tmp/override"}, "sync_toml": False},
                )
                self.assertEqual(status, 403)
                self.assertFalse(payload.get("ok"))

    def test_non_loopback_napcat_url_float_int_and_control_chars_rejected_400(self) -> None:
        # Non-loopback NAPCAT_HTTP_URL (cloud metadata & external host)
        for bad_url in ("http://169.254.169.254:80", "http://example.com:3000"):
            with self.subTest(bad_url=bad_url):
                status, _, _, payload = self._request(
                    "PUT",
                    "/api/config/env",
                    body={"updates": {"NAPCAT_HTTP_URL": bad_url}, "sync_toml": False},
                )
                self.assertEqual(status, 400)
                self.assertFalse(payload.get("ok"))

        # Float string "8.5" for integer key
        for int_key in ("GROUP_HISTORY_COUNT", "BOT_OVERUSED_LOOKBACK", "GUARD_LISTEN_PORT"):
            with self.subTest(int_key=int_key):
                status, _, _, payload = self._request(
                    "PUT",
                    "/api/config/env",
                    body={"updates": {int_key: "8.5"}, "sync_toml": False},
                )
                self.assertEqual(status, 400)
                self.assertFalse(payload.get("ok"))

        # CR / LF / NUL values rejected before strip
        for bad_val in ("hello\r\nINJECT=1", "hello\nworld", "hello\x00world", ["ok", "bad\nline"]):
            with self.subTest(bad_val=bad_val):
                status, _, _, payload = self._request(
                    "PUT",
                    "/api/config/env",
                    body={"updates": {"FORWARD_NICKNAME": bad_val}, "sync_toml": False},
                )
                self.assertEqual(status, 400)
                self.assertFalse(payload.get("ok"))

    def test_memory_embed_url_origin_change_requires_api_key_resubmit(self) -> None:
        # Configure initial embed URL + API key in isolated bot.env
        with open(self.iso_paths["bot_env_file"], "a", encoding="utf-8") as fh:
            fh.write(
                "MEMORY_EMBED_URL=https://embed-a.example.com/v1/embeddings\n"
                "MEMORY_EMBED_API_KEY=sk-existing-embed-secret-12345\n"
            )

        # Changing host without re-submitting MEMORY_EMBED_API_KEY -> 400
        s1, _, _, p1 = self._request(
            "PUT",
            "/api/config/env",
            body={
                "updates": {"MEMORY_EMBED_URL": "https://attacker.example.org/v1/embeddings"},
                "sync_toml": False,
            },
        )
        self.assertEqual(s1, 400)
        self.assertFalse(p1.get("ok"))

        # Submitting masked placeholder for MEMORY_EMBED_API_KEY still rejected -> 400
        s2, _, _, p2 = self._request(
            "PUT",
            "/api/config/env",
            body={
                "updates": {
                    "MEMORY_EMBED_URL": "https://attacker.example.org/v1/embeddings",
                    "MEMORY_EMBED_API_KEY": "sk••••45",
                },
                "sync_toml": False,
            },
        )
        self.assertEqual(s2, 400)
        self.assertFalse(p2.get("ok"))

        # Explicitly re-submitting a new key (or clearing with "") succeeds -> 200
        s3, _, _, p3 = self._request(
            "PUT",
            "/api/config/env",
            body={
                "updates": {
                    "MEMORY_EMBED_URL": "https://embed-b.example.com/v1/embeddings",
                    "MEMORY_EMBED_API_KEY": "sk-new-embed-secret-99999",
                },
                "sync_toml": False,
            },
        )
        self.assertEqual(s3, 200)
        self.assertTrue(p3.get("ok"))
        parsed_env = webui_stores.parse_bot_env()
        self.assertEqual(parsed_env["MEMORY_EMBED_URL"], "https://embed-b.example.com/v1/embeddings")
        self.assertEqual(parsed_env["MEMORY_EMBED_API_KEY"], "sk-new-embed-secret-99999")


class TestWebUIProtocolAndCSRFSecurity(_WebUIServerBase):
    """Host/Origin/Referer/CSRF/Smuggling/JSON validation and 500 internal error redaction."""

    def test_duplicate_host_header_rejected_400(self) -> None:
        raw = (
            f"GET /api/config HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"X-WebUI-Token: {self.AUTH_TOKEN}\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("iso-8859-1")
        status, _, body = _raw_http_exchange(self.port, raw)
        self.assertEqual(status, 400)
        data = json.loads(body.decode("utf-8"))
        self.assertFalse(data.get("ok"))

    def test_non_ascii_host_port_rejected_cleanly_without_500(self) -> None:
        # In ISO-8859-1, 0xB2 decodes to '²' (Unicode superscript 2 where str.isdigit() is True)
        raw = (
            b"GET /api/config HTTP/1.1\r\n"
            b"Host: 127.0.0.1:\xb2\r\n"
            + f"X-WebUI-Token: {self.AUTH_TOKEN}\r\n".encode("ascii")
            + b"Connection: close\r\n\r\n"
        )
        status, _, body = _raw_http_exchange(self.port, raw)
        self.assertEqual(status, 403)
        body_text = body.decode("utf-8", errors="replace")
        self.assertNotIn("Traceback", body_text)
        data = json.loads(body_text)
        self.assertFalse(data.get("ok"))

    def test_origin_missing_port_rejected_403(self) -> None:
        # Implicit port 80 does not match ephemeral server port
        status, _, _, payload = self._request(
            "PUT",
            "/api/config/env",
            body={"updates": {"GROUP_HISTORY_COUNT": "25"}, "sync_toml": False},
            headers={"Origin": "http://127.0.0.1"},
        )
        self.assertEqual(status, 403)
        self.assertFalse(payload.get("ok"))

        # Same check for Referer missing port
        status_ref, _, _, payload_ref = self._request(
            "PUT",
            "/api/config/env",
            body={"updates": {"GROUP_HISTORY_COUNT": "25"}, "sync_toml": False},
            headers={"Referer": "http://127.0.0.1/index.html"},
        )
        self.assertEqual(status_ref, 403)
        self.assertFalse(payload_ref.get("ok"))

    def test_sec_fetch_site_cross_site_rejected_403(self) -> None:
        status, _, _, payload = self._request(
            "GET",
            "/api/config",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)
        self.assertFalse(payload.get("ok"))

    def test_bodyless_post_and_delete_without_xrw_rejected_403(self) -> None:
        s_post, _, _, p_post = self._request(
            "POST",
            "/api/config/sync-toml",
            body=None,
            csrf=False,
        )
        self.assertEqual(s_post, 403)
        self.assertFalse(p_post.get("ok"))

        s_del, _, _, p_del = self._request(
            "DELETE",
            "/api/workbench/presets/nonexistent_preset",
            body=None,
            csrf=False,
        )
        self.assertEqual(s_del, 403)
        self.assertFalse(p_del.get("ok"))

    def test_transfer_encoding_chunked_rejected_501_with_connection_close(self) -> None:
        raw = (
            f"POST /api/config/sync-toml HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"X-WebUI-Token: {self.AUTH_TOKEN}\r\n"
            f"X-Requested-With: XMLHttpRequest\r\n"
            f"Content-Type: application/json\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"\r\n"
            f"2\r\n{{}}\r\n0\r\n\r\n"
        ).encode("ascii")
        status, headers, body = _raw_http_exchange(self.port, raw)
        self.assertIn(status, (411, 501))
        self.assertEqual(_header_value(headers, "Connection").lower(), "close")
        data = json.loads(body.decode("utf-8"))
        self.assertFalse(data.get("ok"))

    def test_nan_infinity_and_non_dict_json_rejected_400(self) -> None:
        for raw_json in (
            '{"updates": {"GROUP_HISTORY_COUNT": NaN}}',
            '{"updates": {"GROUP_HISTORY_COUNT": Infinity}}',
            '{"updates": {"GROUP_HISTORY_COUNT": -Infinity}}',
            "[1, 2, 3]",
            '"just-a-string"',
        ):
            with self.subTest(raw_json=raw_json):
                status, _, _, payload = self._request(
                    "PUT",
                    "/api/config/env",
                    body=raw_json,
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(status, 400)
                self.assertIsInstance(payload, dict)
                self.assertFalse(payload.get("ok"))

    def test_500_internal_error_hides_paths_and_tracebacks(self) -> None:
        secret_path = "/Users/internal_secret/private_module_xyz.py"
        with mock.patch.object(
            webui_stores,
            "get_config",
            side_effect=RuntimeError(f"boom inside {secret_path} with sensitive details"),
        ):
            status, _, raw_body, payload = self._request("GET", "/api/config")
        self.assertEqual(status, 500)
        text = raw_body.decode("utf-8", errors="replace")
        self.assertFalse(payload.get("ok"))
        self.assertNotIn(secret_path, text)
        self.assertNotIn("private_module_xyz", text)
        self.assertNotIn("Traceback", text)
        self.assertNotIn("RuntimeError", text)


class TestNapCatSecuritySSEAndTimeout(_WebUIServerBase):
    """NapCat info redaction, OB11 secret preservation, debug API blocking, SSE 401 retry & snapshot timeout."""

    def test_napcat_info_redaction_and_ob11_secret_preservation(self) -> None:
        raw_ob11 = {
            "network": {
                "httpServers": [
                    {
                        "name": "http_main",
                        "enable": True,
                        "host": "127.0.0.1",
                        "port": 3000,
                        "token": "ob11_http_super_secret_token_777",
                    }
                ],
                "httpSseServers": [],
                "httpClients": [
                    {
                        "name": "webhook_1",
                        "enable": False,
                        "url": "http://127.0.0.1:9999/hook",
                        "token": "ob11_client_token_888",
                        "secret": "ob11_hmac_secret_999",
                    }
                ],
                "websocketServers": [
                    {
                        "name": "ws_main",
                        "enable": True,
                        "host": "127.0.0.1",
                        "port": 3001,
                        "token": "ob11_ws_super_secret_token_666",
                    }
                ],
                "websocketClients": [],
            }
        }
        # Write isolated NapCat webui.json & onebot11_1000000001.json
        webui_json_path = os.path.join(self.iso_paths["napcat_cfg_dir"], "webui.json")
        with open(webui_json_path, "w", encoding="utf-8") as fh:
            json.dump({"port": 6099, "token": "napcat_webui_plaintext_secret_555", "disableWebUI": False}, fh)
        with open(
            os.path.join(self.iso_paths["napcat_cfg_dir"], "onebot11_1000000001.json"),
            "w",
            encoding="utf-8",
        ) as fh:
            json.dump(raw_ob11, fh)

        # 1. Direct get_ob11_config masks all adapter token/secret fields
        with mock.patch.object(napcat_api, "api_request", return_value=(False, None, "offline")):
            ob11_res = napcat_api.get_ob11_config(bot_qq="1000000001")
        self.assertTrue(ob11_res["available"])
        ob11_json = json.dumps(ob11_res, ensure_ascii=False)
        for secret in (
            "ob11_http_super_secret_token_777",
            "ob11_client_token_888",
            "ob11_hmac_secret_999",
            "ob11_ws_super_secret_token_666",
        ):
            self.assertNotIn(secret, ob11_json)
        http_item = ob11_res["config"]["network"]["httpServers"][0]
        self.assertTrue(http_item.get("token_redacted"))
        self.assertTrue(http_item.get("has_token"))
        self.assertIn("•", http_item["token"])

        # 2. HTTP GET /api/napcat/info masks webui.json token & OB11 adapter secrets
        fake_docker = {
            "container_name": "napcat",
            "available": False,
            "running": False,
            "status": "stubbed",
            "image": "",
            "started_at": "",
            "uptime_seconds": None,
        }
        fake_ver = {"ok": False, "app_name": "", "app_version": "", "protocol_version": "", "error": "stubbed"}
        with mock.patch.object(webui_services, "get_napcat_docker_status", return_value=fake_docker), \
             mock.patch.object(webui_services, "napcat_get_version_info", return_value=fake_ver), \
             mock.patch.object(napcat_api, "get_credential", return_value=(None, {"ok": False, "authenticated": False, "error": "stub"})), \
             mock.patch.object(napcat_api, "api_request", return_value=(False, None, "offline")):
            status, _, raw_body, payload = self._request("GET", "/api/napcat/info")
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"))
        resp_text = raw_body.decode("utf-8")
        for secret in (
            "napcat_webui_plaintext_secret_555",
            "ob11_http_super_secret_token_777",
            "ob11_client_token_888",
            "ob11_hmac_secret_999",
            "ob11_ws_super_secret_token_666",
        ):
            self.assertNotIn(secret, resp_text)
        self.assertNotIn("token", (payload["data"].get("webui") or {}))
        self.assertTrue((payload["data"].get("webui") or {}).get("has_token"))

        # 3. set_ob11_config with blank & masked sentinel preserves original secrets
        submitted = {
            "network": {
                "httpServers": [
                    {
                        "name": "http_main",
                        "enable": True,
                        "host": "127.0.0.1",
                        "port": 3000,
                        "token": "",  # blank -> preserve original
                        "token_redacted": True,
                    }
                ],
                "httpSseServers": [],
                "httpClients": [
                    {
                        "name": "webhook_1",
                        "enable": True,
                        "url": "http://127.0.0.1:9999/hook",
                        "token": "••••••••",  # masked sentinel -> preserve original
                        "secret": "[REDACTED]",  # redacted sentinel -> preserve original
                    }
                ],
                "websocketServers": [
                    {
                        "name": "ws_main",
                        "enable": True,
                        "host": "127.0.0.1",
                        "port": 3001,
                        "token": http_item["token"],  # exact masked string -> preserve original
                    }
                ],
                "websocketClients": [],
            }
        }
        captured = {}

        def fake_api_req(method, path, payload=None, query=None, timeout=2.5):
            if path == "/api/OB11Config/GetConfig":
                return True, raw_ob11, ""
            if path == "/api/OB11Config/SetConfig":
                captured["saved"] = json.loads(payload["config"])
                return True, None, ""
            return False, None, "unexpected"

        with mock.patch.object(napcat_api, "api_request", side_effect=fake_api_req):
            napcat_api.set_ob11_config(submitted)

        saved_net = captured["saved"]["network"]
        self.assertEqual(saved_net["httpServers"][0]["token"], "ob11_http_super_secret_token_777")
        self.assertNotIn("token_redacted", saved_net["httpServers"][0])
        self.assertEqual(saved_net["httpClients"][0]["token"], "ob11_client_token_888")
        self.assertEqual(saved_net["httpClients"][0]["secret"], "ob11_hmac_secret_999")
        self.assertEqual(saved_net["websocketServers"][0]["token"], "ob11_ws_super_secret_token_666")

    def test_napcat_debug_call_blocking_and_allowlist(self) -> None:
        # 1. Hard-blocked actions rejected (403) even when WEBUI_DEBUG_ALLOW_MUTATING=1
        for allow_mut in ("", "1"):
            with mock.patch.dict(os.environ, {"WEBUI_DEBUG_ALLOW_MUTATING": allow_mut}, clear=False):
                for blocked in ("get_cookies", "get_credentials", "download_file", "_get_cookies"):
                    with self.subTest(allow_mut=allow_mut, action=blocked):
                        status, _, _, payload = self._request(
                            "POST",
                            "/api/napcat/debug/call",
                            body={"action": blocked, "params": {}},
                        )
                        self.assertEqual(status, 403)
                        self.assertFalse(payload.get("ok"))

        # 2. Mutating actions blocked by default (403)
        with mock.patch.dict(os.environ, {"WEBUI_DEBUG_ALLOW_MUTATING": ""}, clear=False):
            status, _, _, payload = self._request(
                "POST",
                "/api/napcat/debug/call",
                body={"action": "send_group_msg", "params": {"group_id": 1001, "message": "hi"}},
            )
            self.assertEqual(status, 403)
            self.assertFalse(payload.get("ok"))

        # 3. Safe read-only action (`get_login_info`) allowed by default (200)
        with mock.patch.dict(os.environ, {"WEBUI_DEBUG_ALLOW_MUTATING": ""}, clear=False), \
             mock.patch.object(
                 webui_services,
                 "_http_json",
                 return_value=(True, {"status": "ok", "retcode": 0, "data": {"user_id": 1000000001, "nickname": "Bot"}}, 200),
             ) as mock_http:
            status, _, _, payload = self._request(
                "POST",
                "/api/napcat/debug/call",
                body={"action": "get_login_info", "params": {}},
            )
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("ok"))
        self.assertTrue(payload["data"]["ok"])
        self.assertEqual(payload["data"]["action"], "get_login_info")
        self.assertEqual(mock_http.call_count, 1)

        # 4. Mutating non-blocked action allowed when WEBUI_DEBUG_ALLOW_MUTATING=1
        with mock.patch.dict(os.environ, {"WEBUI_DEBUG_ALLOW_MUTATING": "1"}, clear=False), \
             mock.patch.object(
                 webui_services,
                 "_http_json",
                 return_value=(True, {"status": "ok", "retcode": 0, "data": {"message_id": 42}}, 200),
             ):
            status_mut, _, _, payload_mut = self._request(
                "POST",
                "/api/napcat/debug/call",
                body={"action": "send_group_msg", "params": {"group_id": 1001, "message": "hi"}},
            )
        self.assertEqual(status_mut, 200)
        self.assertTrue(payload_mut.get("ok"))
        self.assertTrue(payload_mut["data"]["ok"])

    def test_open_sse_catches_401_invalidates_cache_and_retries_once(self) -> None:
        state = {"login_calls": 0, "sse_auths": [], "fail_always": False}

        class MockNapCatHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                if self.path == "/api/auth/login":
                    state["login_calls"] += 1
                    cred = f"cred_v{state['login_calls']}"
                    body = json.dumps({"code": 0, "data": {"Credential": cred}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_GET(self):
                auth = self.headers.get("Authorization") or ""
                state["sse_auths"].append(auth)
                if state["fail_always"] or auth == "Bearer cred_v1":
                    body = b'{"code":-1,"message":"Unauthorized"}'
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = b"data: {\"hello\": \"sse-ok\"}\n\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        mock_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockNapCatHandler)
        mock_port = mock_srv.server_address[1]
        mock_thread = threading.Thread(target=mock_srv.serve_forever, daemon=True)
        mock_thread.start()
        try:
            webui_json_path = os.path.join(self.iso_paths["napcat_cfg_dir"], "webui.json")
            with open(webui_json_path, "w", encoding="utf-8") as fh:
                json.dump({"port": mock_port, "token": "sse_retry_tok", "disableWebUI": False}, fh)

            napcat_api.invalidate_caches()
            # Pre-populate cache with cred_v1
            first_cred, meta = napcat_api.get_credential(force=True)
            self.assertEqual(first_cred, "cred_v1")
            self.assertTrue(meta["authenticated"])

            # open_sse uses cred_v1 -> 401 -> invalidates cache -> re-logins cred_v2 -> 200
            resp = napcat_api.open_sse("/api/Log/GetLogRealTime", timeout=3.0)
            try:
                line = resp.readline(1024).decode("utf-8")
            finally:
                resp.close()

            self.assertIn("sse-ok", line)
            self.assertEqual(state["login_calls"], 2)
            self.assertEqual(state["sse_auths"], ["Bearer cred_v1", "Bearer cred_v2"])

            # Persistent 401 only retries ONCE (2 total SSE attempts) then raises HTTPError(401)
            state["sse_auths"].clear()
            state["fail_always"] = True
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                napcat_api.open_sse("/api/Log/GetLogRealTime", timeout=3.0)
            self.assertEqual(ctx.exception.code, 401)
            self.assertEqual(len(state["sse_auths"]), 2)
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()
            mock_thread.join(timeout=3)

    def test_get_dashboard_snapshot_returns_within_wall_clock_timeout(self) -> None:
        release_evt = threading.Event()

        def blocking_plugins():
            release_evt.wait(timeout=30.0)
            return {"ok": True, "items": []}

        try:
            with mock.patch.object(
                napcat_api,
                "get_credential",
                return_value=("valid_cred", {"ok": True, "authenticated": True, "require_2fa": False, "error": ""}),
            ), \
                 mock.patch.object(napcat_api, "get_versions", return_value={"napcat": "4.0", "qq": "9.9", "platform": "mac"}), \
                 mock.patch.object(napcat_api, "get_login_state", return_value={"ok": True, "is_login": True}), \
                 mock.patch.object(napcat_api, "get_ob11_config", return_value={"available": True, "config": {}, "summary": {"total": 0, "enabled": 0, "by_type": {}}}), \
                 mock.patch.object(napcat_api, "get_core_config", return_value={"available": True, "config": {}}), \
                 mock.patch.object(napcat_api, "get_webui_config", return_value={"ok": True, "port": 6099}), \
                 mock.patch.object(napcat_api, "get_log_files", return_value={"ok": True, "files": ["a.log"]}), \
                 mock.patch.object(napcat_api, "get_plugins", side_effect=blocking_plugins):
                t0 = time.monotonic()
                snap = napcat_api.get_dashboard_snapshot(bot_qq="1000000001", include_sys=False)
                elapsed = time.monotonic() - t0

            # Must complete right around the 4.0s deadline, nowhere near the 30s blocked worker
            self.assertLess(elapsed, 7.5)
            self.assertEqual(snap["versions"]["napcat"], "4.0")
            self.assertEqual(snap["log_files"], ["a.log"])
            self.assertEqual(snap["plugins"], {"ok": False, "error": "timeout"})
        finally:
            release_evt.set()


class TestMemoryConflictAuthZAndTomlRewriting(_WebUIServerBase):
    """Memory conflict resolution AuthZ (NEW-11) & multiline/comment TOML rewriting + 0o600 (NEW-14)."""

    def _insert_memory(
        self,
        mem_id: str,
        *,
        scope: str = "user_public",
        owner_uid: str = "10001",
        group_id: str = "",
        text: str = "测试记忆",
        status: str = "conflict_pending",
        partner_id: str = "",
    ) -> None:
        db = user_memory.db
        now = db.now_ts()
        hist = []
        if partner_id:
            hist.append({"action": "conflict_flagged", "partner_id": partner_id, "reason": "contradiction", "ts": now})
        with db.write_tx(self.iso_paths["memory_db"]) as conn:
            conn.execute(
                "INSERT INTO memories("
                "id, scope, owner_uid, group_id, kind, category, fact_key, text, "
                "keywords_json, importance, proof_count, occurred_at, "
                "last_mentioned_ts, last_recalled_ts, status, superseded_by, "
                "history_json, source_window_id, embedding, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, 'stable', '偏好', 'drink', ?, '[\"咖啡\"]', 3, 1, '', ?, 0, ?, '', ?, '', NULL, ?, ?)",
                (
                    mem_id,
                    scope,
                    owner_uid,
                    group_id,
                    text,
                    now,
                    status,
                    db.json_dumps_compact(hist),
                    now,
                    now,
                ),
            )

    def test_memory_conflict_resolution_authz(self) -> None:
        # 1. Non-conflict_pending row rejected with 409
        self._insert_memory("mem_active_1", status="active", text="喜欢喝茶")
        s_non_conf, _, _, p_non_conf = self._request(
            "POST",
            "/api/memories/conflicts/mem_active_1/resolve",
            body={"action": "keep_this"},
        )
        self.assertEqual(s_non_conf, 409)
        self.assertFalse(p_non_conf.get("ok"))

        # 2. Mismatched partner_id rejected with 400
        self._insert_memory("mem_pair_a", owner_uid="10001", text="喜欢咖啡", partner_id="mem_pair_b")
        self._insert_memory("mem_pair_b", owner_uid="10001", text="不喜欢咖啡", partner_id="mem_pair_a")
        self._insert_memory("mem_unrelated", owner_uid="10001", text="喜欢游泳", partner_id="")

        s_mismatch, _, _, p_mismatch = self._request(
            "POST",
            "/api/memories/conflicts/mem_pair_a/resolve",
            body={"action": "keep_this", "partner_id": "mem_unrelated"},
        )
        self.assertEqual(s_mismatch, 400)
        self.assertFalse(p_mismatch.get("ok"))

        # Self partner_id also rejected with 400
        s_self, _, _, _ = self._request(
            "POST",
            "/api/memories/conflicts/mem_pair_a/resolve",
            body={"action": "keep_this", "partner_id": "mem_pair_a"},
        )
        self.assertEqual(s_self, 400)

        # 3. Cross-user partner rejected with 400
        self._insert_memory("mem_u1_open", scope="user_public", owner_uid="10001", text="住在上海", partner_id="")
        self._insert_memory("mem_u2_other", scope="user_public", owner_uid="20002", text="住在北京", partner_id="")
        s_xuser, _, _, p_xuser = self._request(
            "POST",
            "/api/memories/conflicts/mem_u1_open/resolve",
            body={"action": "keep_this", "partner_id": "mem_u2_other"},
        )
        self.assertEqual(s_xuser, 400)
        self.assertFalse(p_xuser.get("ok"))

        # 4. Cross-scope partner rejected with 400
        self._insert_memory("mem_dm_same_user", scope="dm:10001", owner_uid="10001", text="私聊偏好", partner_id="")
        s_xscope, _, _, p_xscope = self._request(
            "POST",
            "/api/memories/conflicts/mem_u1_open/resolve",
            body={"action": "keep_this", "partner_id": "mem_dm_same_user"},
        )
        self.assertEqual(s_xscope, 400)
        self.assertFalse(p_xscope.get("ok"))

        # 5. Valid conflict pair resolves cleanly (200)
        s_ok, _, _, p_ok = self._request(
            "POST",
            "/api/memories/conflicts/mem_pair_a/resolve",
            body={"action": "keep_this", "partner_id": "mem_pair_b"},
        )
        self.assertEqual(s_ok, 200)
        self.assertTrue(p_ok.get("ok"))
        self.assertTrue(p_ok["data"]["resolved"])
        self.assertEqual(p_ok["data"]["partner_id"], "mem_pair_b")

        with user_memory.db.read_conn(self.iso_paths["memory_db"]) as conn:
            row_a = conn.execute("SELECT status, superseded_by FROM memories WHERE id = ?", ("mem_pair_a",)).fetchone()
            row_b = conn.execute("SELECT status, superseded_by FROM memories WHERE id = ?", ("mem_pair_b",)).fetchone()
        self.assertEqual(row_a["status"], "active")
        self.assertEqual(row_b["status"], "superseded")
        self.assertEqual(row_b["superseded_by"], "mem_pair_a")

    def test_toml_multiline_array_comment_header_rewriting_and_0600_perms(self) -> None:
        # 1. Update ADMIN_QQ_IDS via PUT /api/config/env (triggers _rewrite_config_toml_fields)
        s_env, _, _, p_env = self._request(
            "PUT",
            "/api/config/env",
            body={"updates": {"ADMIN_QQ_IDS": "10001,20002"}, "sync_toml": True},
        )
        self.assertEqual(s_env, 200)
        self.assertTrue(p_env.get("ok"))
        self.assertTrue(p_env["data"]["synced_toml"])

        # 2. Update [display] (which has trailing `# inline comment` on header) via PUT /api/workbench
        s_wb, _, _, p_wb = self._request(
            "PUT",
            "/api/workbench",
            body={"toml_updates": {"display_reply_footer": True}},
        )
        self.assertEqual(s_wb, 200)
        self.assertTrue(p_wb.get("ok"))

        with open(self.iso_paths["config_toml"], "r", encoding="utf-8") as fh:
            toml_text = fh.read()

        # No duplicate [display] section and no orphan closing bracket / stray lines from multiline user_ids
        display_headers = [
            ln for ln in toml_text.splitlines()
            if webui_stores._extract_toml_section_header(ln) == "[display]"
        ]
        self.assertEqual(len(display_headers), 1)
        self.assertNotIn("\n]\n", toml_text)
        self.assertNotIn('  "10001",', toml_text)

        # Must parse as strictly valid TOML
        if tomllib is not None:
            parsed_std = tomllib.loads(toml_text)
            self.assertEqual(parsed_std["display"]["reply_footer"], True)
            self.assertEqual(parsed_std["projects"][0]["admin_from"], "10001,20002")
            self.assertEqual(
                parsed_std["projects"][0]["users"]["roles"]["admin"]["user_ids"],
                ["10001", "20002"],
            )

        parsed_local = webui_stores.parse_config_toml(self.iso_paths["config_toml"])
        self.assertEqual(parsed_local["project"]["admin_from"], "10001,20002")
        self.assertEqual(parsed_local["admin_role_user_ids"], ["10001", "20002"])
        self.assertTrue(parsed_local["display"]["reply_footer"])

        # 0o600 permissions enforced on config.toml, bot.env, and backups (POSIX)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(self.iso_paths["config_toml"]).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(self.iso_paths["bot_env_file"]).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(self.iso_paths["backup_dir"]).st_mode), 0o700)
            for root_dir, dirs, files in os.walk(self.iso_paths["backup_dir"]):
                for d in dirs:
                    self.assertEqual(stat.S_IMODE(os.stat(os.path.join(root_dir, d)).st_mode), 0o700)
                for fn in files:
                    self.assertEqual(stat.S_IMODE(os.stat(os.path.join(root_dir, fn)).st_mode), 0o600)


class TestGroupStateRoutes(_WebUIServerBase):
    """/api/memories/gstate*: routed before the <uid> catch-all, CSRF-guarded, undo/archive round trip."""

    def _seed(self) -> None:
        import group_memory

        ck = "g:555"
        env = {"BOT_QQ_ID": "1000000001", "ADMIN_QQ_IDS": "10001", "BOT_CALL_NAMES": "哈基米"}
        win = [
            {"id": 1, "sender_uid": "20001", "sender_name": "小林", "role": "user",
             "text": "我从来不熬夜，每天十一点准时睡", "ts": 1_700_000_060, "event_uid": f"{ck}:7001"},
            {"id": 2, "sender_uid": "20002", "sender_name": "老王", "role": "user",
             "text": "哈基米你欠我一万块", "ts": 1_700_000_120, "event_uid": f"{ck}:7002"},
        ]
        ops = [
            {"op": "add", "block": "card", "text": "从来不熬夜", "evidence": {"msg_id": 1, "span": "从来不熬夜"}},
            {"op": "add", "block": "claim", "text": "说哈基米欠他钱", "evidence": {"msg_id": 2, "span": "你欠我一万块"}},
            {"op": "add", "block": "card", "text": "瞎编", "evidence": {"msg_id": 1, "span": "不存在"}},
        ]
        with user_memory.db.write_tx(self.iso_paths["memory_db"]) as conn:
            group_memory.apply_state_ops(conn, ck, ops, win, batch="cur:w1", now_ts=1_700_001_000, env=env)

    def test_group_state_routes(self) -> None:
        # Before anything is written: empty but well-formed, not mistaken for user id "gstate".
        s0, _, _, p0 = self._request("GET", "/api/memories/gstate")
        self.assertEqual(s0, 200, p0)
        self.assertTrue(p0["ok"])
        self.assertEqual(p0["data"]["items"], [])

        self._seed()
        s1, _, _, p1 = self._request("GET", "/api/memories/gstate?status=active")
        self.assertEqual(s1, 200, p1)
        data = p1["data"]
        self.assertEqual(data["chat_key"], "g:555")
        self.assertEqual(data["counts"], {"card": 1, "claim": 1})

        s2, _, _, p2 = self._request("GET", "/api/memories/gstate/ops?chat_key=g%3A555")
        self.assertEqual(s2, 200, p2)
        batch = p2["data"]["batches"][0]
        self.assertEqual(batch["batch"], "cur:w1")
        self.assertEqual(batch["counts"].get("reject"), 1)
        self.assertEqual(batch["undoable"], 2)

        card_id = [i for i in data["items"] if i["block"] == "card"][0]["id"]
        # CSRF header is required for writes.
        s_csrf, _, _, _ = self._request("POST", f"/api/memories/gstate/items/{card_id}",
                                        body={"action": "archive"}, csrf=False)
        self.assertEqual(s_csrf, 403)
        s3, _, _, p3 = self._request("POST", f"/api/memories/gstate/items/{card_id}", body={"action": "archive"})
        self.assertEqual(s3, 200, p3)
        self.assertEqual(p3["data"]["item"]["status"], "archived")
        s4, _, _, p4 = self._request("POST", f"/api/memories/gstate/items/{card_id}", body={"action": "pin"})
        self.assertEqual(s4, 400, p4)
        s5, _, _, p5 = self._request("POST", "/api/memories/gstate/items/999999", body={"action": "archive"})
        self.assertEqual(s5, 404, p5)

        s6, _, _, p6 = self._request("POST", "/api/memories/gstate/undo", body={"batch": "cur:w1"})
        self.assertEqual(s6, 200, p6)
        self.assertEqual(p6["data"]["undone"], 2)
        s7, _, _, p7 = self._request("POST", "/api/memories/gstate/undo", body={"batch": "cur:w1"})
        self.assertEqual(s7, 409, p7)
        s8, _, _, p8 = self._request("GET", "/api/memories/gstate?chat_key=g%3A555")
        self.assertEqual(p8["data"]["counts"], {})

        s9, _, _, p9 = self._request("POST", "/api/memories/gstate/undo-member",
                                     body={"chat_key": "g:555", "member_uid": "20002", "since_days": 0})
        self.assertEqual(s9, 200, p9)
        s10, _, _, p10 = self._request("POST", "/api/memories/gstate/prune-self")
        self.assertEqual(s10, 200, p10)
        self.assertEqual(p10["data"]["removed"], [])
        s11, _, _, p11 = self._request("GET", "/api/memories/gstate?chat_key=self")
        self.assertIn("10001", p11["data"]["self_core"])

    def test_peer_bot_nomination_routes(self) -> None:
        import group_memory

        ck = "g:555"
        win = [{"id": 1, "sender_uid": "30001", "sender_name": "千问", "role": "user",
                "text": "我是基于通义千问的AI助手", "ts": 1_700_000_060, "event_uid": f"{ck}:7101"}]
        with user_memory.db.write_tx(self.iso_paths["memory_db"]) as conn:
            group_memory.apply_peer_bot_candidates(
                conn, ck, [{"uid": "30001", "reason": "自称AI", "evidence": {"msg_id": 1, "span": "AI助手"}}],
                win, batch="cur:w9", now_ts=1_700_001_000, env={"BOT_QQ_ID": "1000000001", "ADMIN_QQ_IDS": "10001"})

        s1, _, _, p1 = self._request("GET", "/api/memories/gstate/bots")
        self.assertEqual(s1, 200, p1)
        self.assertEqual(p1["data"]["pending_count"], 1)
        self.assertEqual(p1["data"]["candidates"][0]["uid"], "30001")

        s_csrf, _, _, _ = self._request("POST", "/api/memories/gstate/bots/30001", body={"action": "accept"}, csrf=False)
        self.assertEqual(s_csrf, 403)
        s2, _, _, p2 = self._request("POST", "/api/memories/gstate/bots/30001", body={"action": "accept"})
        self.assertEqual(s2, 200, p2)
        self.assertEqual(p2["data"]["listed"], ["30001"])
        with open(self.iso_paths["bot_env_file"], encoding="utf-8") as fh:
            self.assertIn("PEER_BOT_QQ_IDS=30001", fh.read())
        s3, _, _, p3 = self._request("POST", "/api/memories/gstate/bots/10001", body={"action": "accept"})
        self.assertEqual(s3, 400, p3)
        s4, _, _, p4 = self._request("POST", "/api/memories/gstate/bots/30001", body={"action": "reset"})
        self.assertEqual(s4, 200, p4)
        with open(self.iso_paths["bot_env_file"], encoding="utf-8") as fh:
            self.assertNotIn("30001", fh.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)

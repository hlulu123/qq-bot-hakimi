#!/usr/bin/env python3
"""Isolated unit & API regression tests for WebUI feature sync, V2/lean-agent sandbox
compilation, runtime/doctor/prompt-audit/archive endpoints, and frontend navigation
& CSP structure.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import sys
import threading
import unittest
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

# Import modules before project isolation starts so _isolation patches module globals.
import agy_home  # noqa: E402
import agy_session_alias  # noqa: E402
import bot_env  # noqa: E402
import bot_plugins  # noqa: E402
import chat_history  # noqa: E402
import silence_judge  # noqa: E402
import sticker_library  # noqa: E402
import token_usage  # noqa: E402
from tests._isolation import IsolatedProjectMixin  # noqa: E402
from webui import config_schema  # noqa: E402
from webui import napcat_api  # noqa: E402
from webui import server as webui_server  # noqa: E402
from webui import services as webui_services  # noqa: E402
from webui import stores as webui_stores  # noqa: E402


_SAMPLE_TOML = """\
[management]
enabled = true
port = 9820
token = "mgmt_dummy_token_123456"

[display]
mode = "compact"
thinking_messages = false
tool_messages = false
reply_footer = false

[[projects]]
name = "qq-gemini-acp"
admin_from = "10001"
agent_session_idle_timeout_mins = 30
reset_on_idle_mins = 360

[projects.auto_compress]
enabled = true
max_tokens = 120000
min_gap_mins = 15

[projects.users.roles.admin]
user_ids = [
  "10001",
]

[projects.platforms.options]
token = "napcat_dummy_token_123456"
ws_url = "ws://127.0.0.1:3002"
http_url = "http://127.0.0.1:3000"
allow_from = "*"
require_mention = false
"""


class TestWebUISandboxAndSchemaSync(IsolatedProjectMixin, unittest.TestCase):
    """Verify BOT_SILENCE_JUDGE_MODEL schema + V2/hajimi-chat.md sandbox sync."""

    def setUp(self) -> None:
        self.iso_paths = self.start_project_isolation(stub_services=True)
        self.ws_dir = os.path.join(self.iso_paths["tmp_dir"], "workspace")
        self.sb_dir = os.path.join(self.iso_paths["tmp_dir"], "chat-sandbox")
        os.makedirs(self.ws_dir, exist_ok=True)
        os.makedirs(self.sb_dir, exist_ok=True)
        self.ws_gemini = os.path.join(self.ws_dir, "GEMINI.md")
        self.sb_gemini = os.path.join(self.sb_dir, "GEMINI.md")
        with open(self.ws_gemini, "w", encoding="utf-8") as fh:
            fh.write("# Persona\n\nYou are a helpful test cat.\n")

        with open(self.iso_paths["bot_env_file"], "w", encoding="utf-8") as fh:
            fh.write(
                "BOT_QQ_ID=1000000001\n"
                "ADMIN_QQ_IDS=10001\n"
                "BOT_PROMPT_MODE=v2\n"
                "BOT_LEAN_AGENT=1\n"
                "BOT_SILENCE_JUDGE_MODE=shadow\n"
                "BOT_SILENCE_JUDGE_MODEL=gemini-3-flash\n"
                "MEMORY_AGY_TRANSPORT=acp\n"
            )
        with open(self.iso_paths["config_toml"], "w", encoding="utf-8") as fh:
            fh.write(_SAMPLE_TOML)

    def tearDown(self) -> None:
        self.stop_project_isolation()

    def test_rollover_turns_schema_and_validation(self):
        schema_map = {
            item["key"]: item
            for grp in config_schema.CONFIG_SCHEMA
            for item in grp.get("items", [])
        }
        self.assertIn("ROLLOVER_TURNS", schema_map)
        self.assertNotIn("BOT_SILENCE_JUDGE_MODEL", schema_map)
        meta = schema_map["ROLLOVER_TURNS"]
        self.assertEqual(meta["type"], "number")
        self.assertEqual(meta["restart"], "none")

        res = webui_stores.update_bot_env({"ROLLOVER_TURNS": "28"})
        self.assertIsInstance(res, dict)
        self.assertEqual(res["restart_scope"], "none")
        self.assertEqual(webui_stores.parse_bot_env().get("ROLLOVER_TURNS"), "28")

        with self.assertRaises(config_schema.StoreError):
            webui_stores.update_bot_env({"AGY_CHAT_MODEL": "bad\nmodel"})

    def test_sync_sandbox_compiles_v2_and_lean_agent_md(self):
        with (
            mock.patch.object(webui_stores, "WORKSPACE_DIR", self.ws_dir),
            mock.patch.object(webui_stores, "GEMINI_PATH", self.ws_gemini),
            mock.patch.object(webui_stores, "SANDBOX_DIR", self.sb_dir),
            mock.patch.object(webui_stores, "SANDBOX_GEMINI_PATH", self.sb_gemini),
        ):
            pre = webui_stores.get_persona()
            self.assertEqual(pre["prompt_mode"], "v2")
            self.assertFalse(pre["synced"])
            self.assertFalse(pre["lean_agent"]["in_sync"])

            synced = webui_stores.sync_sandbox()
            self.assertTrue(synced.get("in_sync"))
            self.assertTrue(synced.get("lean_agent_in_sync"))
            self.assertEqual(synced.get("prompt_mode"), "v2")
            self.assertTrue(os.path.isfile(self.sb_gemini))

            lean_path = os.path.join(self.sb_dir, ".agents", "agents", "hajimi-chat.md")
            self.assertTrue(os.path.isfile(lean_path))

            with open(self.ws_gemini, "r", encoding="utf-8") as fh:
                ws_text = fh.read()
            with open(self.sb_gemini, "r", encoding="utf-8") as fh:
                sb_content = fh.read()
            # Default CORE_ENGINE=native omits FOLLOW_REPEAT from compiled sandbox constitution
            expected_v2 = bot_plugins.render_sandbox_gemini_md(
                ws_text, prompt_mode="v2", include_follow_repeat=False
            )
            self.assertEqual(sb_content, expected_v2)

            with open(lean_path, "r", encoding="utf-8") as fh:
                lean_content = fh.read()
            self.assertEqual(lean_content, bot_plugins.render_lean_chat_agent_md(expected_v2))

            post = webui_stores.get_persona()
            self.assertTrue(post["synced"])
            self.assertEqual(post["prompt_mode"], "v2")
            self.assertTrue(post["lean_agent"]["in_sync"])
            self.assertEqual(post["compiled_gemini_md"], expected_v2)
            self.assertEqual(post["lean_agent_md"], lean_content)

            # Tampering with hajimi-chat.md marks lean_agent out of sync.
            with open(lean_path, "w", encoding="utf-8") as fh:
                fh.write("# tampered\n")
            drifted = webui_stores.get_persona()
            self.assertFalse(drifted["lean_agent"]["in_sync"])


class TestWebUIRuntimeAndSyncEndpoints(IsolatedProjectMixin, unittest.TestCase):
    """End-to-end HTTP tests for /api/runtime/*, /api/tokens/prompt-audit, /api/sessions/archive."""

    AUTH_TOKEN = "test_sync_webui_token_abcdef0123456789"

    def setUp(self) -> None:
        self.iso_paths = self.start_project_isolation(
            stub_services=True,
            extra_env={
                "WEBUI_AUTH_TOKEN": self.AUTH_TOKEN,
                "WEBUI_NO_AUTH": "",
                "WEBUI_REQUIRE_AUTH": "1",
                "WEBUI_ALLOW_REMOTE": "",
            },
        )
        self.bot_agy_dir = os.path.join(self.iso_paths["tmp_dir"], "bot-agy-home")
        with open(self.iso_paths["bot_env_file"], "w", encoding="utf-8") as fh:
            fh.write(
                "BOT_QQ_ID=1000000001\n"
                "ADMIN_QQ_IDS=10001\n"
                "NAPCAT_TOKEN=napcat_dummy_token_123456\n"
                "NAPCAT_HTTP_URL=http://127.0.0.1:3000\n"
                "NAPCAT_WS_URL=ws://127.0.0.1:3001\n"
                "BOT_PROMPT_MODE=v2\n"
                "BOT_LEAN_AGENT=1\n"
                f"BOT_AGY_HOME={self.bot_agy_dir}\n"
                "BOT_SILENCE_JUDGE_MODE=shadow\n"
                "BOT_SILENCE_JUDGE_MODEL=gemini-3-flash\n"
                "MEMORY_AGY_TRANSPORT=acp\n"
            )
        with open(self.iso_paths["config_toml"], "w", encoding="utf-8") as fh:
            fh.write(_SAMPLE_TOML)

        # Flat format matching agy_session_alias.py contract
        with open(self.iso_paths["agy_session_alias_file"], "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "11111111-2222-3333-4444-555555555555": {
                        "current": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                        "agent": "hajimi-chat",
                        "history": [
                            "11111111-2222-3333-4444-555555555555",
                            "22222222-2222-3333-4444-555555555555",
                        ],
                        "updated_at": 1730000000,
                    }
                },
                fh,
            )

        sess_file = os.path.join(self.iso_paths["sessions_dir"], "qq-gemini-acp.json")
        with open(sess_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "sessions": {
                        "sess-1": {
                            "id": "sess-1",
                            "name": "Test Group",
                            "agent_session_id": "11111111-2222-3333-4444-555555555555",
                            "updated_at": "2026-01-01T00:00:00Z",
                            "history": [],
                        }
                    },
                    "user_sessions": {"qq:g:200001": ["sess-1"]},
                    "active_session": {"qq:g:200001": "sess-1"},
                },
                fh,
            )

        chat_history.upsert_records(
            [
                {
                    "chat_key": "g:200001",
                    "message_id": "m1",
                    "message_seq": "1",
                    "ts": 1730000100.0,
                    "user_id": "300001",
                    "sender_name": "Alice",
                    "is_bot": 0,
                    "reply_to_id": "",
                    "text": "hello archive searchable keyword alpha",
                    "has_image": 0,
                    "image_urls": "[]",
                    "source": "ws",
                },
                {
                    "chat_key": "g:200001",
                    "message_id": "m2",
                    "message_seq": "2",
                    "ts": 1730000200.0,
                    "user_id": "1000000001",
                    "sender_name": "Bot",
                    "is_bot": 1,
                    "reply_to_id": "m1",
                    "text": "reply from bot beta",
                    "has_image": 0,
                    "image_urls": "[]",
                    "source": "bot",
                },
            ],
            db_path=self.iso_paths["chat_history_db"],
        )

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

    def _req(self, method: str, path: str, body=None, auth: bool = True, csrf: bool = True):
        headers = {}
        if auth:
            headers["X-WebUI-Token"] = self.AUTH_TOKEN
        if csrf and method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
            headers["X-Requested-With"] = "XMLHttpRequest"
        raw = None
        if isinstance(body, dict):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(data) if data else {}
            except ValueError:
                parsed = data
            return resp.status, parsed
        finally:
            conn.close()

    def test_runtime_status_doctor_and_overview_fields(self):
        st, _ = self._req("GET", "/api/runtime/status", auth=False)
        self.assertEqual(st, 401)
        st, _ = self._req("GET", "/api/runtime/doctor", auth=False)
        self.assertEqual(st, 401)

        st, env_resp = self._req("GET", "/api/runtime/status")
        self.assertEqual(st, 200)
        self.assertTrue(env_resp.get("ok"))
        data = env_resp["data"]
        for key in (
            "agy_home",
            "rollover",
            "sessions_runtime",
            "memory_budget",
            "event_counters_today",
            "prompt_mode",
            "memory_agy_transport",
        ):
            self.assertIn(key, data)
        self.assertEqual(data["prompt_mode"], "v2")
        self.assertEqual(data["memory_agy_transport"], "acp")
        self.assertEqual(data["rollover"]["rollover_turns"], 30)
        self.assertIsInstance(data["sessions_runtime"], list)
        self.assertIn("reset_time_local", data["memory_budget"])

        st, doc_resp = self._req("GET", "/api/runtime/doctor?force=1")
        self.assertEqual(st, 200)
        doc = doc_resp["data"]
        self.assertIsInstance(doc.get("checks"), list)
        self.assertEqual(len(doc["checks"]), 9)
        self.assertIn("total_count", doc)

        st, ov_resp = self._req("GET", "/api/overview")
        self.assertEqual(st, 200)
        ov = ov_resp["data"]
        rt = ov.get("runtime", {})
        self.assertEqual(rt.get("prompt_mode"), "v2")
        self.assertEqual(rt.get("memory_agy_transport"), "acp")
        self.assertIn("stickers_summary", ov)
        self.assertIn("memory_budget", ov)
        self.assertIn("event_counters_today", ov)
        self.assertIn("alerts", ov)

    def test_runtime_mutating_endpoints_auth_csrf_and_safety(self):
        st, _ = self._req("POST", "/api/runtime/agy-home/ensure", body={}, auth=False)
        self.assertEqual(st, 401)
        st, _ = self._req("POST", "/api/runtime/agy-home/ensure", body={}, auth=True, csrf=False)
        self.assertEqual(st, 403)

        st, res = self._req("POST", "/api/runtime/agy-home/ensure", body={})
        self.assertEqual(st, 200)
        self.assertTrue(res.get("ok"))
        self.assertTrue(res["data"].get("ok"))
        self.assertTrue(os.path.isdir(self.bot_agy_dir))

        st, _ = self._req("POST", "/api/runtime/agy-home/pin-agy", body={}, auth=True, csrf=False)
        self.assertEqual(st, 403)

        with open(self.iso_paths["bot_env_file"], "r", encoding="utf-8") as fh:
            before_env = fh.read()
        fake_proc = mock.Mock(
            returncode=0,
            stdout="[pin-agy] pinned OK\nAGY_BIN=~/.gemini-hajimi/bin/agy-pinned\n",
            stderr="",
        )
        with mock.patch.object(webui_services.subprocess, "run", return_value=fake_proc):
            st, pin_resp = self._req("POST", "/api/runtime/agy-home/pin-agy", body={})
        self.assertEqual(st, 200)
        pin_res = pin_resp["data"]
        self.assertTrue(pin_res.get("ok"))
        self.assertEqual(pin_res.get("suggested_env_line"), "AGY_BIN=~/.gemini-hajimi/bin/agy-pinned")
        with open(self.iso_paths["bot_env_file"], "r", encoding="utf-8") as fh:
            after_env = fh.read()
        self.assertEqual(before_env, after_env)

    def test_sessions_alias_enrichment_and_archive_query(self):
        # 1. Native engine (default CORE_ENGINE=native) reads runtime.db:sessions
        from hakimi.store import runtime_db as rt_db
        from hakimi.store import sessions as rt_sessions

        rt_path = os.path.join(self.iso_paths["data_dir"], "runtime.db")
        rt_db.init_db(rt_path)
        rt_sessions.upsert_session(
            "g:200001",
            active_agy_sid="native-sid-200001",
            model="gemini-3-flash",
            db_path=rt_path,
        )
        st_nat, s_nat = self._req("GET", "/api/sessions")
        self.assertEqual(st_nat, 200)
        self.assertEqual(s_nat["data"].get("source"), "runtime-db")
        nat_sessions = s_nat["data"].get("sessions", [])
        self.assertEqual(len(nat_sessions), 1)
        self.assertEqual(nat_sessions[0].get("chat_key"), "g:200001")
        self.assertEqual(nat_sessions[0].get("agent_session_id"), "native-sid-200001")

        # 2. Native session detail also reads runtime.db messages & metadata
        st_det, det_resp = self._req("GET", "/api/sessions/g:200001")
        self.assertEqual(st_det, 200)
        self.assertEqual(det_resp["data"].get("source"), "runtime-db")
        self.assertEqual(det_resp["data"].get("chat_key"), "g:200001")
        self.assertEqual(det_resp["data"].get("agent_session_id"), "native-sid-200001")

        st, _ = self._req("GET", "/api/sessions/archive?chat_key=g:200001", auth=False)
        self.assertEqual(st, 401)

        st, arch_resp = self._req("GET", "/api/sessions/archive?chat_key=g:200001&limit=20")
        self.assertEqual(st, 200)
        arch = arch_resp["data"]
        self.assertEqual(arch.get("total"), 2)
        self.assertEqual(len(arch.get("messages", [])), 2)

        st, filtered_resp = self._req("GET", "/api/sessions/archive?chat_key=g:200001&q=keyword")
        self.assertEqual(st, 200)
        filtered = filtered_resp["data"]
        self.assertEqual(filtered.get("total"), 1)
        self.assertIn("alpha", filtered["messages"][0].get("text") or "")

    def test_prompt_audit_auth_and_conv_id_validation(self):
        st, _ = self._req("GET", "/api/tokens/prompt-audit", auth=False)
        self.assertEqual(st, 401)

        st, res = self._req("GET", "/api/tokens/prompt-audit?conv_id=../../etc/passwd")
        self.assertIn(st, (200, 400))
        if st == 200:
            self.assertNotIn("root:", json.dumps(res))


class TestWebUIFrontendHierarchyAndCSP(unittest.TestCase):
    """Static structural regression checks for the reorganized two-level WebUI."""

    STATIC_DIR = os.path.join(PROJECT_DIR, "webui", "static")

    def test_no_inline_event_handlers_in_any_js(self):
        hits = []
        for root, _, files in os.walk(self.STATIC_DIR):
            for fname in sorted(files):
                if not fname.endswith(".js"):
                    continue
                path = os.path.join(root, fname)
                with open(path, "r", encoding="utf-8") as fh:
                    for lineno, line in enumerate(fh, 1):
                        if re.search(r'\bon[a-z]+\s*=\s*["\']', line, re.IGNORECASE):
                            hits.append(f"{fname}:{lineno}")
        self.assertEqual(hits, [], f"CSP violation: inline event handlers found: {hits}")

    def test_nav_groups_and_runtime_view_wired(self):
        with open(os.path.join(self.STATIC_DIR, "app.js"), "r", encoding="utf-8") as fh:
            app_js = fh.read()
        self.assertIn("const NAV_GROUPS =", app_js)
        for group_label in ("监控与运维", "群聊与互动", "人格与资产", "系统与配置"):
            self.assertIn(group_label, app_js)
        for route_id in (
            "overview",
            "tokens",
            "logs",
            "sessions",
            "requests",
            "permissions",
            "persona",
            "memory",
            "stickers",
            "napcat",
            "plugins",
            "settings",
            "runtime",
        ):
            self.assertIn(f"id: '{route_id}'", app_js)
        for alias in ("doctor", "audit", "judge", "workbench", "config"):
            self.assertIn(f"{alias}:", app_js)

        runtime_js_path = os.path.join(self.STATIC_DIR, "views", "runtime.js")
        self.assertTrue(os.path.isfile(runtime_js_path))
        with open(runtime_js_path, "r", encoding="utf-8") as fh:
            rt_js = fh.read()
        self.assertIn("export async function mount(", rt_js)

    def test_settings_js_groups_and_schema_coverage(self):
        with open(os.path.join(self.STATIC_DIR, "views", "settings.js"), "r", encoding="utf-8") as fh:
            settings_js = fh.read()
        for grp in ("快速切换", "互动与发言", "模型与记忆", "系统与架构"):
            self.assertIn(grp, settings_js)

        env_map_m = re.search(r"const ENV_TAB_MAP = \{([\s\S]*?)\};", settings_js)
        self.assertIsNotNone(env_map_m)
        mapped = set(re.findall(r"^\s*([A-Z0-9_]+)\s*:", env_map_m.group(1), re.M))

        unmapped_non_memory = []
        for grp in config_schema.CONFIG_SCHEMA:
            if grp.get("id") == "memory":
                continue
            for item in grp.get("items", []):
                if item["key"] not in mapped:
                    unmapped_non_memory.append(item["key"])
        self.assertEqual(
            unmapped_non_memory,
            [],
            f"Unmapped non-memory CONFIG_SCHEMA keys: {unmapped_non_memory}",
        )

    def test_mcp_and_bot_name_webui_sync(self):
        schema_map = {
            item["key"]: item
            for grp in config_schema.CONFIG_SCHEMA
            for item in grp.get("fields", grp.get("items", []))
        }
        self.assertIn("BOT_NAME", schema_map)
        self.assertEqual(schema_map["BOT_NAME"]["restart"], "none")
        self.assertIn("BOT_MCP_MAX_CALLS_PER_TURN", schema_map)
        self.assertEqual(schema_map["BOT_MCP_MAX_CALLS_PER_TURN"]["restart"], "none")
        self.assertEqual(schema_map["BOT_MCP_MAX_CALLS_PER_TURN"]["default"], "5")

        # Structured log parsing for MCP qq_lookup, chat-history search & tool_call_aborted
        e_abort = webui_services.parse_native_log_line(
            "hakimi-core",
            "[2026-12-08 08:02:30] [hakimi-core] trace=62ecb83a0136 chat=g:500000001 acp_err=tool_call_aborted llm_ms=18560",
        )
        self.assertEqual(e_abort["level"], "WARN")
        self.assertEqual(e_abort["fields"].get("chat"), "g:500000001")

        e_mcp = webui_services.parse_native_log_line(
            "hakimi-core",
            "[2026-12-08 08:04:14] [hakimi-core] mcp qq_lookup chat=g:500000001 kind=history matched=4 dup=False refunded=False elapsed_ms=133.6",
        )
        self.assertEqual(e_mcp["level"], "INFO")
        self.assertEqual(e_mcp["fields"].get("kind"), "history")
        self.assertEqual(e_mcp["fields"].get("matched"), "4")
        self.assertEqual(e_mcp["fields"].get("duration"), "133.6ms")

        e_hist = webui_services.parse_native_log_line(
            "hakimi-core",
            "[chat-history] search chat=g:500000001 N=28295 hits=4 shown=4 order=oldest elapsed_ms=39.4",
        )
        self.assertEqual(e_hist["fields"].get("hits"), "4")
        self.assertEqual(e_hist["fields"].get("order"), "oldest")
        self.assertEqual(e_hist["fields"].get("duration"), "39.4ms")

        with open(os.path.join(self.STATIC_DIR, "views", "logs.js"), "r", encoding="utf-8") as fh:
            logs_js = fh.read()
        self.assertIn('value="lookup"', logs_js)
        self.assertIn("tool_call_aborted", logs_js)

        with open(os.path.join(self.STATIC_DIR, "views", "sessions.js"), "r", encoding="utf-8") as fh:
            sess_js = fh.read()
        self.assertIn("data/runtime.db", sess_js)
        self.assertNotIn("data/chat_history.db", sess_js)


if __name__ == "__main__":
    unittest.main()

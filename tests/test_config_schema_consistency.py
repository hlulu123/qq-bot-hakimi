#!/usr/bin/env python3
"""Single-source-of-truth configuration consistency, hot-reload scope, real runtime
rollover stats, dynamic local-midnight memory budget alert, and core alerts SSE tests.

Runs on Python 3.9+ stdlib only and uses full project isolation (never touches live bot.env).
"""
from __future__ import annotations

import ast
import datetime
import http.client
import json
import os
import re
import sys
import threading
import time
import unittest
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import bot_env  # noqa: E402
import bot_permissions  # noqa: E402
import setup_wizard  # noqa: E402
from hakimi.store import runtime_db as rt_db  # noqa: E402
from hakimi.store import sessions as rt_sessions  # noqa: E402
from hakimi.store import tokens as rt_tokens  # noqa: E402
from tests._isolation import IsolatedProjectMixin  # noqa: E402
from webui import config_schema  # noqa: E402
from webui import server as webui_server  # noqa: E402
from webui import services as webui_services  # noqa: E402
from webui import stores as webui_stores  # noqa: E402


_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,}$")
_SKIP_DIRS = frozenset({
    ".git",
    "__pycache__",
    ".venv",
    "tests",
    "tools",
    "installer",
    "docs",
    "data",
    "backup",
    "workspace",
    "chat-sandbox",
    "napcat",
    "webui",
})
_NON_RUNTIME_PY = frozenset({
    "setup_wizard.py",
    "build_packages.py",
    "silence_judge.py",
    "prompt_diet.py",
    "agy_oneshot.py",
    "agy_session_alias.py",
})
_NON_ENV_LITERALS = frozenset({
    "GET", "POST", "PUT", "DELETE", "PATCH", "HEAD",
    "INFO", "WARN", "WARNING", "ERROR", "DEBUG",
    "UTF", "ASCII",
})
_STARTUP_ONLY_EXPECTED = frozenset({
    "NAPCAT_HTTP_URL",
    "NAPCAT_WS_URL",
    "NAPCAT_TOKEN",
    "AGY_BIN",
    "AGY_WORK_DIR",
    "BOT_AGY_HOME",
    "BOT_MCP_PULL_ENABLED",
    "WORKER_ACP_POOL_SIZE",
    "ACP_SESSIONS_PER_PROC",
    "SANDBOX_ISOLATE_HOME",
    "MEMORY_DB_PATH",
    "USER_MEMORY_DIR",
    "MEMORY_EXTRACTOR_CWD",
})


def _iter_runtime_py_files():
    out = []
    for root, dirs, files in os.walk(PROJECT_DIR):
        rel = os.path.relpath(root, PROJECT_DIR)
        parts = set(rel.split(os.sep))
        if (parts & _SKIP_DIRS) or rel.startswith("B站"):
            dirs[:] = []
            continue
        for fn in sorted(files):
            if not fn.endswith(".py"):
                continue
            rel_file = os.path.normpath(os.path.join(rel, fn))
            if rel_file in _NON_RUNTIME_PY:
                continue
            out.append((rel_file, os.path.join(root, fn)))
    return out


def _scan_runtime_env_reads():
    """Return dict[env_key, set[rel_path]] for env lookups across runtime Python files."""
    reads = {}
    env_funcs = {
        "getenv", "env_str", "env_int", "env_float", "env_bool", "env_csv",
        "get_env_str", "get_env_int", "get_env_float", "get_env_bool",
        "get_str", "get_int", "get_float", "get_bool", "get_csv",
        "_env_str", "_env_int", "_env_float", "_env_bool", "_env_csv",
        "_raw_env", "env_bool", "env_int",
    }
    env_objs = {"environ", "env", "env_snap", "live_env", "e", "_env", "bot_env", "os"}

    for rel_file, abs_path in _iter_runtime_py_files():
        with open(abs_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        tree = ast.parse(src, filename=rel_file)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fname = ""
                obj_name = ""
                if isinstance(node.func, ast.Attribute):
                    fname = node.func.attr
                    if isinstance(node.func.value, ast.Name):
                        obj_name = node.func.value.id
                    elif isinstance(node.func.value, ast.Attribute):
                        obj_name = node.func.value.attr
                elif isinstance(node.func, ast.Name):
                    fname = node.func.id
                is_env_call = (
                    fname in env_funcs
                    or (fname in ("get", "pop") and (obj_name in env_objs or "env" in obj_name.lower()))
                )
                if is_env_call and node.args:
                    first = node.args[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        k = first.value
                        if _ENV_KEY_RE.match(k) and k not in _NON_ENV_LITERALS:
                            reads.setdefault(k, set()).add(rel_file)
            elif isinstance(node, ast.Subscript):
                obj_name = ""
                if isinstance(node.value, ast.Attribute):
                    obj_name = node.value.attr
                elif isinstance(node.value, ast.Name):
                    obj_name = node.value.id
                if obj_name in ("environ", "env", "env_snap", "live_env"):
                    sl = node.slice
                    if isinstance(sl, ast.Constant) and isinstance(sl.value, str):
                        k = sl.value
                        if _ENV_KEY_RE.match(k) and k not in _NON_ENV_LITERALS:
                            reads.setdefault(k, set()).add(rel_file)
    return reads


def _scan_runtime_string_literals():
    """Return set of all uppercase ENV-like string literals referenced anywhere in runtime code."""
    found = set()
    for _rel_file, abs_path in _iter_runtime_py_files():
        with open(abs_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if _ENV_KEY_RE.match(node.value):
                    found.add(node.value)
    return found


class TestConfigSchemaSingleSourceOfTruth(unittest.TestCase):
    """Bidirectional consistency checks across CONFIG_SCHEMA, runtime code, templates, wizard & presets."""

    def test_schema_metadata_completeness_and_dynamic_hot_reload(self):
        schema_keys = set()
        for grp in config_schema.CONFIG_SCHEMA:
            for item in grp.get("fields", []):
                key = item["key"]
                self.assertNotIn(key, schema_keys, f"Duplicate CONFIG_SCHEMA key: {key}")
                schema_keys.add(key)
                self.assertIn("default", item, f"{key} missing explicit 'default'")
                self.assertIsInstance(item["default"], str, f"{key} 'default' must be str")
                self.assertIn(item.get("restart"), ("none", "full"), f"{key} invalid restart={item.get('restart')!r}")
                readers = item.get("readers")
                self.assertIsInstance(readers, list, f"{key} missing 'readers' list")
                self.assertTrue(len(readers) > 0, f"{key} has empty 'readers'")
                for rel_reader in readers:
                    self.assertTrue(
                        os.path.isfile(os.path.join(PROJECT_DIR, rel_reader)),
                        f"{key} declares non-existent reader file: {rel_reader}",
                    )

        full_keys = {k for k, v in config_schema._SCHEMA_BY_KEY.items() if v["restart"] == "full"}
        self.assertEqual(full_keys, _STARTUP_ONLY_EXPECTED)

        expected_hot = frozenset(
            k for k, v in config_schema._SCHEMA_BY_KEY.items() if v["restart"] == "none"
        )
        self.assertEqual(config_schema.HOT_RELOAD_ENV_KEYS, expected_hot)
        self.assertEqual(schema_keys & config_schema.DEPRECATED_ENV_KEYS, set())

    def test_every_schema_key_is_actually_read_in_runtime_code(self):
        runtime_literals = _scan_runtime_string_literals()
        unread = sorted(k for k in config_schema._SCHEMA_BY_KEY if k not in runtime_literals)
        self.assertEqual(
            unread,
            [],
            f"CONFIG_SCHEMA contains keys not read anywhere in runtime code: {unread}",
        )

    def test_every_runtime_env_read_is_registered_or_whitelisted(self):
        runtime_reads = _scan_runtime_env_reads()
        allowed = (
            set(config_schema._SCHEMA_BY_KEY.keys())
            | set(config_schema.PROCESS_ONLY_ENV_DOCS.keys())
            | set(config_schema.INTERNAL_RUNTIME_ENV_KEYS)
            | set(config_schema.DEPRECATED_ENV_KEYS)
        )
        unregistered = {
            k: sorted(files)
            for k, files in sorted(runtime_reads.items())
            if k not in allowed
        }
        self.assertEqual(
            unregistered,
            {},
            f"Runtime env reads missing from CONFIG_SCHEMA / INTERNAL_RUNTIME_ENV_KEYS: {unregistered}",
        )

    def test_templates_wizard_permissions_and_presets_are_subsets_of_schema(self):
        schema_keys = set(config_schema._SCHEMA_BY_KEY.keys())
        user_facing_allowed = schema_keys | set(config_schema.PROCESS_ONLY_ENV_DOCS.keys())
        arch_allowed = user_facing_allowed | set(config_schema.INTERNAL_RUNTIME_ENV_KEYS)

        # 1. bot.env.example & installer/templates/bot.env.example identical and strictly valid
        ex1_path = os.path.join(PROJECT_DIR, "bot.env.example")
        ex2_path = os.path.join(PROJECT_DIR, "installer", "templates", "bot.env.example")
        with open(ex1_path, "r", encoding="utf-8") as f1, open(ex2_path, "r", encoding="utf-8") as f2:
            self.assertEqual(f1.read(), f2.read(), "bot.env.example and installer template diverged")

        ex_keys = set(bot_env.parse_file(ex1_path).keys())
        self.assertEqual(
            sorted(ex_keys - user_facing_allowed),
            [],
            "bot.env.example contains keys not in CONFIG_SCHEMA | PROCESS_ONLY_ENV_DOCS",
        )
        self.assertEqual(
            sorted(ex_keys & config_schema.DEPRECATED_ENV_KEYS),
            [],
            "bot.env.example contains deprecated keys",
        )

        # 2. setup_wizard._STANDARD_ENV_KEYS and render_bot_env(...)
        self.assertEqual(
            sorted(setup_wizard._STANDARD_ENV_KEYS - user_facing_allowed),
            [],
            "setup_wizard._STANDARD_ENV_KEYS contains dead/unknown keys",
        )
        rendered = setup_wizard.render_bot_env(
            PROJECT_DIR, "10000009", ["10000001"], "tok_test_12345678", ["哈基米"], "/bin/agy", existing_env={}
        )
        rendered_keys = {
            line.split("=", 1)[0].strip()
            for line in rendered.splitlines()
            if line.strip() and not line.lstrip().startswith("#") and "=" in line
        }
        self.assertEqual(
            sorted(rendered_keys - user_facing_allowed),
            [],
            "setup_wizard.render_bot_env emitted dead/unknown keys",
        )

        # 3. bot_permissions.GROUP_LISTENING_SPECS & GROUP_LISTENING_PRESETS
        spec_env_keys = {
            s["env_key"] for s in bot_permissions.GROUP_LISTENING_SPECS if s.get("env_key")
        }
        self.assertEqual(
            sorted(spec_env_keys - schema_keys),
            [],
            "bot_permissions.GROUP_LISTENING_SPECS references unknown/dead env_key",
        )
        valid_spec_keys = set(bot_permissions.GROUP_LISTENING_SPEC_MAP.keys())
        for preset in bot_permissions.GROUP_LISTENING_PRESETS:
            bad = set((preset.get("listening") or {}).keys()) - valid_spec_keys
            self.assertEqual(bad, set(), f"GROUP_LISTENING_PRESETS[{preset['id']}] has dead keys: {bad}")

        # 4. config_schema.BUILTIN_PRESETS & ARCH_SYNC_ENV_KEYS
        for preset in config_schema.BUILTIN_PRESETS:
            bad_env = set((preset.get("env") or {}).keys()) - schema_keys
            self.assertEqual(bad_env, set(), f"BUILTIN_PRESETS[{preset['id']}] has dead keys: {bad_env}")
        self.assertEqual(
            sorted(set(config_schema.ARCH_SYNC_ENV_KEYS) - arch_allowed),
            [],
            "ARCH_SYNC_ENV_KEYS contains unknown/dead keys",
        )


class TestHotReloadRuntimeStatsAndMemoryBudget(IsolatedProjectMixin, unittest.TestCase):
    """Verify hot-reload scope, real rollover/session runtime stats, dynamic local midnight
    memory budget alert, and /api/core/alerts/stream SSE proxy.
    """

    AUTH_TOKEN = "test_consistency_token_0123456789abcdef"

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
        with open(self.iso_paths["bot_env_file"], "w", encoding="utf-8") as fh:
            fh.write(
                "BOT_QQ_ID=1000000001\n"
                "ADMIN_QQ_IDS=10001\n"
                "NAPCAT_TOKEN=napcat_secret_token_123456\n"
                "NAPCAT_HTTP_URL=http://127.0.0.1:3000\n"
                "NAPCAT_WS_URL=ws://127.0.0.1:3001\n"
                "ROLLOVER_TURNS=30\n"
                "ROLLOVER_CTX=40000\n"
                "ROLLOVER_FORCE_TURNS=40\n"
                "ROLLOVER_FORCE_CTX=55000\n"
                "ROLLOVER_IDLE_SECS=3600\n"
                "ROLLOVER_SUMMARY_MAX_CHARS=1000\n"
                "AMBIENT_MIN_GAP_SECS=120\n"
                "GUARD_AMBIENT_DAILY_LIMIT=300\n"
            )

    def tearDown(self) -> None:
        self.stop_project_isolation()

    def test_hot_reload_restart_scope_matches_schema(self):
        # Hot-reload keys return restart_scope == "none"
        res_hot = webui_stores.update_bot_env(
            {"AMBIENT_MIN_GAP_SECS": "90", "ROLLOVER_TURNS": "35", "BATCH_MAX_ITEMS": "3"},
            sync_toml=False,
        )
        self.assertEqual(res_hot["restart_scope"], "none")
        self.assertEqual(
            set(res_hot["changed_keys"]),
            {"AMBIENT_MIN_GAP_SECS", "ROLLOVER_TURNS", "BATCH_MAX_ITEMS"},
        )

        # Startup-only keys return restart_scope == "full"
        res_full = webui_stores.update_bot_env({"ACP_SESSIONS_PER_PROC": "6"}, sync_toml=False)
        self.assertEqual(res_full["restart_scope"], "full")

        # Legacy "ws-guard" scope is completely gone
        for key, item in config_schema._SCHEMA_BY_KEY.items():
            scope = webui_stores._compute_restart_scope([key])
            self.assertIn(scope, ("none", "full"))
            self.assertEqual(scope, item["restart"])

    def test_runtime_status_returns_real_rollover_and_sessions_from_core_or_db(self):
        rt_path = os.path.join(self.iso_paths["data_dir"], "runtime.db")
        rt_db.init_db(rt_path)
        rt_sessions.upsert_session(
            "g:555001",
            active_agy_sid="sid-555001",
            turns_since_rollover=12,
            rollover_due=False,
            db_path=rt_path,
        )
        rt_sessions.stage_pending_summary_cas(
            "g:555001",
            expected_generation=1,
            summary="近期主线摘要测试内容",
            cutoff_row_id=42,
            cutoff_ts=int(time.time()),
            rollover_due=True,
            db_path=rt_path,
        )
        rt_tokens.increment_counter("ambient_checks", 7, db_path=rt_path)
        rt_tokens.increment_counter("queue_drop", 1, db_path=rt_path)

        # Fallback path (core offline -> reads runtime.db + real ROLLOVER_* env keys)
        with mock.patch.object(webui_services.control_client, "get_status", return_value=(False, {})):
            st = webui_services.get_runtime_status()
        self.assertEqual(st["rollover"]["rollover_turns"], 30)
        self.assertEqual(st["rollover"]["rollover_ctx"], 40000)
        self.assertEqual(st["rollover"]["rollover_force_turns"], 40)
        self.assertEqual(st["rollover"]["rollover_force_ctx"], 55000)
        self.assertEqual(st["rollover"]["rollover_idle_secs"], 3600)
        self.assertEqual(st["rollover"]["rollover_summary_max_chars"], 1000)
        self.assertNotIn("v4_rollover", st)
        self.assertNotIn("lean_agent", st)
        self.assertNotIn("silence_judge", st)

        sess_rows = st["sessions_runtime"]
        self.assertEqual(len(sess_rows), 1)
        self.assertEqual(sess_rows[0]["chat_key"], "g:555001")
        self.assertEqual(sess_rows[0]["turns_since_rollover"], 12)
        self.assertEqual(sess_rows[0]["turns_remaining"], 18)
        self.assertTrue(sess_rows[0]["rollover_due"])
        self.assertEqual(sess_rows[0]["pending_summary_chars"], len("近期主线摘要测试内容"))
        self.assertEqual(st["event_counters_today"].get("ambient_checks"), 7)
        self.assertEqual(st["event_counters_today"].get("queue_drop"), 1)

        # Live core path overrides rollover_config, sessions_runtime & offline alert
        fake_core = {
            "rollover_config": {
                "rollover_turns": 25,
                "rollover_ctx": 35000,
                "rollover_force_turns": 35,
                "rollover_force_ctx": 50000,
                "rollover_idle_secs": 1800,
                "rollover_summary_max_chars": 900,
            },
            "sessions_runtime": [
                {
                    "chat_key": "g:555001",
                    "turns_since_rollover": 20,
                    "turns_remaining": 5,
                    "context_used": 28000,
                    "context_pct": 80.0,
                    "rollover_due": False,
                    "pending_summary_chars": 0,
                    "last_active_ts": int(time.time()),
                }
            ],
            "event_counters_today": {"followup_dispatches": 9},
            "offline_alert": True,
            "offline_since": 1700000000,
            "offline_reason": "ws_disconnected",
        }
        with mock.patch.object(webui_services.control_client, "get_status", return_value=(True, fake_core)):
            st_live = webui_services.get_runtime_status()
        self.assertEqual(st_live["rollover"]["rollover_turns"], 25)
        self.assertEqual(st_live["sessions_runtime"][0]["context_used"], 28000)
        self.assertEqual(st_live["sessions_runtime"][0]["context_pct"], 80.0)
        self.assertTrue(st_live["offline_alert"])
        self.assertEqual(st_live["offline_reason"], "ws_disconnected")
        self.assertEqual(st_live["event_counters_today"].get("followup_dispatches"), 9)

    def test_memory_budget_status_dynamic_local_midnight_and_exhausted_banner(self):
        rt_path = os.path.join(self.iso_paths["data_dir"], "runtime.db")
        rt_db.init_db(rt_path)
        now_ts = time.time()
        local_dt = datetime.datetime.fromtimestamp(now_ts).astimezone()
        next_day = local_dt.date() + datetime.timedelta(days=1)
        expected_reset_dt = datetime.datetime(next_day.year, next_day.month, next_day.day, 0, 1).astimezone()
        expected_reset_ts = int(expected_reset_dt.timestamp())
        expected_reset_str = expected_reset_dt.strftime("%H:%M")

        # 1. Unlimited when MEMORY_DAILY_TOKEN_BUDGET=0
        st_unlim = webui_services.get_memory_budget_status(
            {"MEMORY_DAILY_TOKEN_BUDGET": "0", "RUNTIME_DB_PATH": rt_path},
            now_ts=now_ts,
        )
        self.assertFalse(st_unlim["enabled"])
        self.assertIsNone(st_unlim["remaining"])
        self.assertFalse(st_unlim["exhausted"])
        self.assertEqual(st_unlim["banner_text"], "")
        self.assertEqual(st_unlim["reset_ts"], expected_reset_ts)
        self.assertEqual(st_unlim["reset_time_local"], expected_reset_str)

        # 2. Unset defaults to 2,000,000; record memory_extract tokens below and above budget
        rt_tokens.record_usage(
            usage={"input_tokens": 500000, "output_tokens": 100000, "total_tokens": 600000},
            source="memory_extract",
            ts=now_ts,
            db_path=rt_path,
        )
        st_ok = webui_services.get_memory_budget_status(
            {"MEMORY_DAILY_TOKEN_BUDGET": "1000000", "RUNTIME_DB_PATH": rt_path},
            now_ts=now_ts,
        )
        self.assertTrue(st_ok["enabled"])
        self.assertEqual(st_ok["used_today"], 600000)
        self.assertEqual(st_ok["remaining"], 400000)
        self.assertFalse(st_ok["exhausted"])
        self.assertEqual(st_ok["banner_text"], "")

        # Record memory_sleep pushing over 1,000,000
        rt_tokens.record_usage(
            usage={"input_tokens": 350000, "output_tokens": 150000, "total_tokens": 500000},
            source="memory_sleep",
            ts=now_ts,
            db_path=rt_path,
        )
        st_full = webui_services.get_memory_budget_status(
            {"MEMORY_DAILY_TOKEN_BUDGET": "1000000", "RUNTIME_DB_PATH": rt_path},
            now_ts=now_ts,
        )
        self.assertTrue(st_full["exhausted"])
        self.assertEqual(st_full["used_today"], 1100000)
        self.assertEqual(st_full["remaining"], 0)
        self.assertEqual(
            st_full["banner_text"],
            f"今日记忆预算已用完，将在 {expected_reset_str} 重置",
        )

    def test_core_alerts_stream_auth_and_forwarding(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class _MockCoreSSE(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path != "/api/core/events/stream":
                    self.send_response(404)
                    self.end_headers()
                    return
                if self.headers.get("Authorization") != "Bearer core_test_tok":
                    self.send_response(401)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                frame = (
                    'event: alert\n'
                    'data: {"kind":"napcat_offline","online":false,"reason":"ws_disconnected","since":1700000000}\n\n'
                ).encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()

        mock_core = HTTPServer(("127.0.0.1", 0), _MockCoreSSE)
        mock_core_port = mock_core.server_address[1]
        core_t = threading.Thread(target=mock_core.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        core_t.start()

        srv = webui_server.HajimiHTTPServer(
            ("127.0.0.1", 0),
            webui_server.HajimiRequestHandler,
            auth_token=self.AUTH_TOKEN,
            require_auth=True,
        )
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            # 1. Unauthenticated request must return 401
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/core/alerts/stream")
            resp = conn.getresponse()
            resp.read()
            conn.close()
            self.assertEqual(resp.status, 401)

            # 2. Authenticated SSE forwards event: alert from core
            with mock.patch.object(
                webui_server.control_client,
                "_resolve_endpoint",
                return_value=(f"http://127.0.0.1:{mock_core_port}", "core_test_tok"),
            ):
                conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn2.request("GET", "/api/core/alerts/stream", headers={"X-WebUI-Token": self.AUTH_TOKEN})
                resp2 = conn2.getresponse()
                self.assertEqual(resp2.status, 200)
                self.assertIn("text/event-stream", resp2.getheader("Content-Type") or "")
                collected = ""
                for _ in range(10):
                    line = resp2.readline().decode("utf-8", errors="replace")
                    collected += line
                    if "napcat_offline" in collected:
                        break
                conn2.close()
                self.assertIn("event: alert", collected)
                self.assertIn('"kind":"napcat_offline"', collected)
                self.assertIn('"reason":"ws_disconnected"', collected)
        finally:
            webui_server._SHUTDOWN_EVENT.set()
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)
            webui_server._SHUTDOWN_EVENT.clear()
            mock_core.shutdown()
            mock_core.server_close()
            core_t.join(timeout=3)

    def test_webui_restart_never_freezes_bot_env_keys_in_external_env_keys(self):
        import bot_runner
        from hakimi.daemons import runner as h_runner
        from hakimi.infra import env as h_env

        with open(self.iso_paths["bot_env_file"], "w", encoding="utf-8") as fh:
            fh.write(
                "BOT_QQ_ID=999000\n"
                "AMBIENT_MIN_GAP_SECS=30\n"
                "MEMORY_DAILY_TOKEN_BUDGET=4000000\n"
                "REPLY_SINGLE_MAX_BUBBLES=2\n"
                "GUARD_AMBIENT_GAP_SECS=30\n"
                "CUSTOM_DISK_ONLY_KEY=disk_val\n"
            )

        # 1. _webui_env records genuine external keys BEFORE overlaying bot.env
        clean_shell_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            "EXTERNAL_DOCKER_OVERRIDE": "from_docker",
            "MEMORY_MODEL": "docker-model",
        }
        with mock.patch.dict(os.environ, clean_shell_env, clear=True):
            w_env = bot_runner._webui_env(self.iso_paths["tmp_dir"])
        self.assertEqual(w_env.get("AMBIENT_MIN_GAP_SECS"), "30")
        ext_set = {k for k in w_env.get("HAKIMI_EXTERNAL_ENV_KEYS", "").split(",") if k}
        self.assertIn("EXTERNAL_DOCKER_OVERRIDE", ext_set)
        self.assertIn("MEMORY_MODEL", ext_set)
        self.assertNotIn("AMBIENT_MIN_GAP_SECS", ext_set)
        self.assertNotIn("MEMORY_DAILY_TOKEN_BUDGET", ext_set)
        self.assertNotIn("REPLY_SINGLE_MAX_BUBBLES", ext_set)
        self.assertNotIn("GUARD_AMBIENT_GAP_SECS", ext_set)
        self.assertNotIn("CUSTOM_DISK_ONLY_KEY", ext_set)

        # 2. _run_bot_runner strips bot.env keys while preserving genuine external overrides
        seen_envs = []

        def _fake_run(_cmd, **kwargs):
            seen_envs.append(dict(kwargs.get("env") or {}))
            return mock.Mock(returncode=0, stdout="ok", stderr="")

        with mock.patch.dict(os.environ, w_env, clear=True), \
             mock.patch.object(webui_services.subprocess, "run", side_effect=_fake_run):
            rc, _out = webui_services._run_bot_runner("restart")
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen_envs), 1)
        r_env = seen_envs[0]
        self.assertNotIn("AMBIENT_MIN_GAP_SECS", r_env)
        self.assertNotIn("MEMORY_DAILY_TOKEN_BUDGET", r_env)
        self.assertNotIn("REPLY_SINGLE_MAX_BUBBLES", r_env)
        self.assertNotIn("GUARD_AMBIENT_GAP_SECS", r_env)
        self.assertNotIn("CUSTOM_DISK_ONLY_KEY", r_env)
        self.assertEqual(r_env.get("MEMORY_MODEL"), "docker-model")
        self.assertEqual(r_env.get("EXTERNAL_DOCKER_OVERRIDE"), "from_docker")

        # 3. End-to-end: daemon started from r_env immediately hot-reloads bot.env edits
        with mock.patch.dict(os.environ, r_env, clear=True):
            d_env = h_runner._build_daemon_env(self.iso_paths["tmp_dir"])
        with open(self.iso_paths["bot_env_file"], "w", encoding="utf-8") as fh:
            fh.write(
                "BOT_QQ_ID=999000\n"
                "AMBIENT_MIN_GAP_SECS=120\n"
                "MEMORY_DAILY_TOKEN_BUDGET=8000000\n"
                "MEMORY_MODEL=file-model\n"
            )
        merged = h_env.overlay_external_env(h_env.parse_file(self.iso_paths["bot_env_file"]), proc_env=d_env)
        self.assertEqual(merged.get("AMBIENT_MIN_GAP_SECS"), "120")
        self.assertEqual(merged.get("MEMORY_DAILY_TOKEN_BUDGET"), "8000000")
        self.assertNotIn("REPLY_SINGLE_MAX_BUBBLES", merged)  # deleted key reverts to default!
        self.assertEqual(merged.get("MEMORY_MODEL"), "docker-model")  # genuine external override still wins!


if __name__ == "__main__":
    unittest.main(verbosity=2)

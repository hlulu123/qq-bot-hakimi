#!/usr/bin/env python3
"""Unit tests for the WorkBuddy / CodeBuddy Code (codebuddy --acp) backend adapter."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import bot_env  # noqa: E402
from bot_core import sandbox_sync  # noqa: E402
from hakimi.acp import client as acp_client  # noqa: E402
from hakimi.acp import pool as acp_pool  # noqa: E402
from hakimi.acp import sandbox as acp_sandbox  # noqa: E402
from hakimi.infra import env as h_env  # noqa: E402
from hakimi.infra import proc as h_proc  # noqa: E402


class TestCodeBuddyBackendDetection(unittest.TestCase):
    def test_explicit_bot_backend_wins(self):
        self.assertEqual(h_env.resolve_backend(env={"BOT_BACKEND": "codebuddy"}), "codebuddy")
        self.assertEqual(h_env.resolve_backend(env={"BOT_BACKEND": "workbuddy"}), "codebuddy")
        self.assertEqual(h_env.resolve_backend(env={"BOT_BACKEND": "agy"}), "agy")
        self.assertEqual(bot_env.resolve_backend(env={"BOT_BACKEND": "workbuddy"}), "codebuddy")
        self.assertEqual(bot_env.resolve_backend(env={"BOT_BACKEND": "agy"}), "agy")

    def test_binary_path_heuristics(self):
        self.assertEqual(h_env.resolve_backend(bin_path=r"C:\npm\codebuddy.cmd", env={}), "codebuddy")
        self.assertEqual(h_env.resolve_backend(bin_path="/usr/local/bin/cbc", env={}), "codebuddy")
        self.assertEqual(h_env.resolve_backend(bin_path="/usr/local/bin/agy", env={}), "agy")
        self.assertEqual(h_env.resolve_backend(bin_path="python3", env={}), "agy")

    def test_explicit_bin_path_overrides_disk_env_when_env_omitted(self):
        with mock.patch.object(h_env, "snapshot_env", return_value={"BOT_BACKEND": "codebuddy"}):
            self.assertEqual(h_env.resolve_backend(bin_path="python3"), "agy")
            self.assertEqual(h_env.resolve_backend(bin_path="/usr/local/bin/agy"), "agy")
            self.assertEqual(h_env.resolve_backend(bin_path="/usr/local/bin/codebuddy"), "codebuddy")

    def test_upstream_default_is_agy_and_auto_mode_detects_cli(self):
        def _only_cb(name, **kw):
            return "/usr/bin/codebuddy" if name == "codebuddy" else None

        # Unset BOT_BACKEND stays strictly on upstream default 'agy' even if codebuddy is on PATH
        with mock.patch("shutil.which", side_effect=_only_cb):
            self.assertEqual(h_env.resolve_backend(env={}), "agy")
            self.assertEqual(bot_env.resolve_backend(env={}), "agy")
            # Explicit CODEBUDDY_BIN routes to codebuddy
            self.assertEqual(h_env.resolve_backend(env={"CODEBUDDY_BIN": "codebuddy"}), "codebuddy")
            self.assertEqual(bot_env.resolve_backend(env={"CODEBUDDY_BIN": "codebuddy"}), "codebuddy")
            # BOT_BACKEND=auto detects codebuddy when agy is absent
            self.assertEqual(h_env.resolve_backend(env={"BOT_BACKEND": "auto"}), "codebuddy")
            self.assertEqual(bot_env.resolve_backend(env={"BOT_BACKEND": "auto"}), "codebuddy")

        # BOT_BACKEND=auto prefers agy when both CLIs are present, and falls back to agy when neither exists
        with mock.patch("shutil.which", side_effect=lambda name, **kw: f"/usr/bin/{name}"):
            self.assertEqual(h_env.resolve_backend(env={"BOT_BACKEND": "auto"}), "agy")
            self.assertEqual(bot_env.resolve_backend(env={"BOT_BACKEND": "auto"}), "agy")
        with mock.patch("shutil.which", return_value=None):
            self.assertEqual(h_env.resolve_backend(env={"BOT_BACKEND": "auto"}), "agy")
            self.assertEqual(bot_env.resolve_backend(env={"BOT_BACKEND": "auto"}), "agy")

    def test_default_models_by_backend(self):
        self.assertEqual(h_env.default_memory_model(env={"BOT_BACKEND": "codebuddy"}), "hy4flash-free")
        self.assertEqual(h_env.default_chat_model(env={"BOT_BACKEND": "codebuddy"}), "hy4flash-free")
        self.assertEqual(h_env.default_memory_model(env={"BOT_BACKEND": "agy"}), "gemini-4-neon")
        self.assertEqual(h_env.default_chat_model(env={"BOT_BACKEND": "agy"}), "")

    def test_inject_codebuddy_env_passthrough(self):
        dst = {}
        h_env.inject_codebuddy_env(
            dst,
            env={
                "CODEBUDDY_API_KEY": "cb-test-key",
                "CODEBUDDY_BASE_URL": "https://example.invalid/v1",
                "NAPCAT_TOKEN": "should-not-leak",
            },
        )
        self.assertEqual(dst.get("CODEBUDDY_API_KEY"), "cb-test-key")
        self.assertEqual(dst.get("CODEBUDDY_BASE_URL"), "https://example.invalid/v1")
        self.assertNotIn("NAPCAT_TOKEN", dst)

    def test_windows_msys2_venv_python_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            bin_dir = os.path.join(td, ".venv", "bin")
            os.makedirs(bin_dir, exist_ok=True)
            py_exe = os.path.join(bin_dir, "python.exe")
            with open(py_exe, "wb") as f:
                f.write(b"MZ")
            with mock.patch.object(h_env.os, "name", "nt"), mock.patch.object(
                h_env.os, "access", return_value=True
            ):
                self.assertEqual(h_env.resolve_python_bin(td), py_exe)
            with mock.patch.object(bot_env.os, "name", "nt"), mock.patch.object(
                bot_env, "_is_executable_file", side_effect=lambda p: p == py_exe
            ):
                self.assertEqual(bot_env.resolve_python_bin(td), py_exe)


class TestCodeBuddyUsageAndWindowsShim(unittest.TestCase):
    def test_codebuddy_meta_usage_merged_with_context_window(self):
        payload = {
            "sessionUpdate": "usage_update",
            "used": 6338,
            "size": 960000,
            "_meta": {
                "usage": {
                    "prompt_tokens": 6338,
                    "completion_tokens": 403,
                    "total_tokens": 6741,
                    "prompt_cache_hit_tokens": 1200,
                    "cache_creation_input_tokens": 50,
                    "completion_thinking_tokens": 388,
                }
            },
        }
        norm = h_proc.normalize_usage(payload)
        self.assertIsNotNone(norm)
        self.assertEqual(norm["input_tokens"], 6338)
        self.assertEqual(norm["output_tokens"], 403)
        self.assertEqual(norm["total_tokens"], 6741)
        self.assertEqual(norm["cached_read_tokens"], 1200)
        self.assertEqual(norm["cached_write_tokens"], 50)
        self.assertEqual(norm["thought_tokens"], 388)
        self.assertEqual(norm["context_used"], 6338)
        self.assertEqual(norm["context_size"], 960000)

    def test_unwrap_windows_npm_cmd_preserves_empty_args(self):
        with tempfile.TemporaryDirectory() as td:
            script_dir = os.path.join(td, "node_modules", "@tencent-ai", "codebuddy-code", "bin")
            os.makedirs(script_dir, exist_ok=True)
            script_js = os.path.join(script_dir, "codebuddy.js")
            with open(script_js, "w", encoding="utf-8") as f:
                f.write("// shim target\n")
            cmd_shim = os.path.join(td, "codebuddy.cmd")
            with open(cmd_shim, "w", encoding="utf-8") as f:
                f.write(
                    '@ECHO off\r\n'
                    'node "%dp0%\\node_modules\\@tencent-ai\\codebuddy-code\\bin\\codebuddy.js" %*\r\n'
                )
            with mock.patch.object(h_proc.os, "name", "nt"), mock.patch(
                "shutil.which", return_value=r"C:\Program Files\nodejs\node.exe"
            ):
                wrapped = h_proc.wrap_windows_batch_cmd([cmd_shim, "--acp", "--tools", ""])
            self.assertEqual(
                wrapped,
                [r"C:\Program Files\nodejs\node.exe", os.path.normpath(script_js), "--acp", "--tools", ""],
            )


class TestCodeBuddySandboxAndSync(unittest.TestCase):
    def test_double_underscore_mcp_and_websearch_allowed_fail_closed(self):
        mcp_call = {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc1",
            "name": "mcp__hakimi_ro__qq_lookup",
            "rawInput": {"kind": "history", "query": "开会", "limit": 5},
        }
        self.assertEqual(acp_sandbox.classify_scoped_readonly_mcp_call(mcp_call), acp_sandbox.MCP_RO_EAGER_TOOL_NAME)
        self.assertTrue(acp_sandbox.is_tool_call_allowed_in_sandbox(mcp_call, allow_mcp_lookup=True))
        self.assertFalse(acp_sandbox.is_tool_call_allowed_in_sandbox(mcp_call, allow_mcp_lookup=False))

        web_call = {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc2",
            "name": "WebSearch",
            "rawInput": {"query": "Python 3.13 release notes"},
        }
        self.assertTrue(acp_sandbox.is_tool_call_allowed_in_sandbox(web_call, allow_web_search=True))
        self.assertFalse(acp_sandbox.is_tool_call_allowed_in_sandbox(web_call, allow_web_search=False))

        bash_call = {
            "sessionUpdate": "tool_call",
            "toolCallId": "tc3",
            "name": "Bash",
            "rawInput": {"command": "whoami"},
        }
        self.assertFalse(acp_sandbox.is_tool_call_allowed_in_sandbox(bash_call, allow_web_search=True, allow_mcp_lookup=True))

    def test_sandbox_sync_writes_codebuddy_md(self):
        with tempfile.TemporaryDirectory() as td:
            ws = os.path.join(td, "workspace")
            sb = os.path.join(td, "chat-sandbox")
            os.makedirs(ws, exist_ok=True)
            with open(os.path.join(ws, "GEMINI.md"), "w", encoding="utf-8") as f:
                f.write("# Test Persona\n你是测试机器人。\n")
            res = sandbox_sync.sync_chat_sandbox(
                td,
                workspace_gemini_path=os.path.join(ws, "GEMINI.md"),
                sandbox_dir=sb,
                builtins_only=True,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(os.path.isfile(os.path.join(sb, "GEMINI.md")))
            self.assertTrue(os.path.isfile(os.path.join(sb, "CODEBUDDY.md")))
            self.assertTrue(os.path.isfile(os.path.join(ws, "CODEBUDDY.md")))
            with open(os.path.join(sb, "GEMINI.md"), "rb") as fg, open(os.path.join(sb, "CODEBUDDY.md"), "rb") as fc:
                self.assertEqual(fg.read(), fc.read())


class TestCodeBuddyClientAndPool(unittest.IsolatedAsyncioTestCase):
    async def test_pool_caps_sessions_per_proc_to_one_for_codebuddy(self):
        with tempfile.TemporaryDirectory() as td:
            pool = acp_pool.ACPSessionPool(
                chat_cwd=os.path.join(td, "chat"),
                admin_cwd=os.path.join(td, "admin"),
                agy_bin=r"C:\npm\codebuddy.cmd",
                max_sessions_per_proc=5,
            )
            self.assertEqual(pool.backend, "codebuddy")
            self.assertEqual(pool.max_sessions_per_proc, 1)

    async def test_close_session_tolerates_method_not_found_on_codebuddy(self):
        with tempfile.TemporaryDirectory() as td:
            cli = acp_client.ACPClient(
                cwd=td,
                agy_bin="codebuddy",
                backend="codebuddy",
            )
            cli._reader_alive = True
            cli.proc = mock.MagicMock(returncode=None)

            async def fake_rpc(method, params, timeout=10.0, _rid_out=None):
                self.assertEqual(method, "session/close")
                return {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Method not found"}}

            cli.rpc = fake_rpc  # type: ignore[method-assign]
            ok = await cli.close_session("01a2b7c1-755f-7338-a389-ec514c1204bd", gc_artifacts=True)
            self.assertTrue(ok)

    async def test_configure_session_falls_back_thought_level_to_enabled(self):
        with tempfile.TemporaryDirectory() as td:
            cli = acp_client.ACPClient(cwd=td, agy_bin="codebuddy", backend="codebuddy")
            calls = []

            async def fake_rpc(method, params, timeout=15.0, _rid_out=None):
                calls.append((method, params))
                if params.get("configId") == "thought_level" and params.get("value") == "medium":
                    return {"jsonrpc": "2.0", "id": 2, "error": {"code": -32602, "message": "Invalid option"}}
                return {"jsonrpc": "2.0", "id": 1, "result": {}}

            cli.rpc = fake_rpc  # type: ignore[method-assign]
            await cli.configure_session("sid-1", model="hy4flash-free", thought_level="medium")
            self.assertEqual(
                [(p["configId"], p["value"]) for _, p in calls],
                [("model", "hy4flash-free"), ("thought_level", "medium"), ("thought_level", "enabled")],
            )


if __name__ == "__main__":
    unittest.main()

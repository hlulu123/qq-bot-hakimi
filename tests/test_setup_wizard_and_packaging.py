#!/usr/bin/env python3
"""Isolated unit tests for setup_wizard.py and build_packages.py (Phase 4 suite).

Covers:
- End-to-end setup_wizard.apply_setup inside isolated TemporaryDirectory:
  * 0o600 file permissions (POSIX) on bot.env, config.toml,
    napcat/config/onebot11.json, onebot11_<BOT_QQ>.json, and webui.json
  * enableCors is False in generated OneBot11 config
  * Custom non-default HTTP/WS/WebUI/guard ports respected across
    onebot11*.json, docker-compose.napcat.yml, and config.toml
  * chat-sandbox/GEMINI.md generated via bot_plugins.render_sandbox_gemini_md
  * Token preservation vs reset_tokens=True
- setup_wizard.patch_existing_config_toml:
  * Multiline user_ids = [...] replaced cleanly with zero orphan lines (valid TOML)
  * Section headers with trailing comments ([display] # comment,
    [projects.platforms.options] # note) recognized without duplicate sections
  * Missing [management] section auto-created cleanly
- build_packages:
  * Lazy loading: importing build_packages does NOT read live files or SQLite DBs
  * audit_staged_package catches forbidden exact names, forbidden suffixes,
    personal onebot11_*.json, leaked *_TOKEN/*_KEY/*_SECRET and SQLite privacy IDs,
    leaked binary bytes, and validates Windows .bat/.ps1 and macOS .command formats
  * Optional LICENSE / THIRD_PARTY_LICENSES staging works cleanly when present
    and does not fail when absent

Runs strictly inside tempfile.TemporaryDirectory via IsolatedProjectMixin.
Never touches live data/, bot.env, config.toml, napcat/, or backup/.
"""
from __future__ import annotations

import ast
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import unittest
from unittest import mock

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover - Python 3.9/3.10
    tomllib = None

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import bot_env  # noqa: E402
import bot_plugins  # noqa: E402
import build_packages  # noqa: E402
import setup_wizard  # noqa: E402
from tests._isolation import IsolatedProjectMixin  # noqa: E402


def _assert_valid_toml(testcase: unittest.TestCase, toml_text: str, tmp_dir: str) -> dict:
    """Validate TOML syntax strictly via tomllib (if Py3.11+) + structural & bot_env checks."""
    if tomllib is not None:
        tomllib.loads(toml_text)

    # Structural validation on Python 3.9+ (catches orphan array items / unbalanced brackets)
    in_array = False
    buf = ""
    seen_tables = set()
    for lineno, line in enumerate(toml_text.splitlines(), 1):
        nc = bot_env._strip_toml_comment(line).strip()
        if not nc:
            continue
        if in_array:
            buf += " " + nc
            if bot_env._toml_bracket_balance(buf) <= 0:
                in_array = False
                buf = ""
            continue
        if nc.startswith("[[") and nc.endswith("]]"):
            continue
        if nc.startswith("[") and nc.endswith("]"):
            sec = setup_wizard._parse_toml_section_header(nc)
            testcase.assertIsNotNone(sec, f"Invalid section header at line {lineno}: {line!r}")
            testcase.assertNotIn(sec, seen_tables, f"Duplicate TOML table {sec} at line {lineno}")
            seen_tables.add(sec)
            continue
        testcase.assertIn(
            "=",
            nc,
            f"Orphan non-assignment line at line {lineno}: {line!r}",
        )
        _, rhs = nc.split("=", 1)
        rhs = rhs.strip()
        if rhs.startswith("[") and bot_env._toml_bracket_balance(rhs) > 0:
            in_array = True
            buf = rhs

    testcase.assertFalse(in_array, "Unclosed multiline array in TOML")

    tmp_toml = os.path.join(tmp_dir, "_validate_check.toml")
    with open(tmp_toml, "w", encoding="utf-8") as fh:
        fh.write(toml_text)
    return bot_env.parse_config_toml(tmp_toml)


class _SetupAndPackagingTestBase(IsolatedProjectMixin, unittest.TestCase):
    """Base TestCase providing full isolated project directory per test."""

    def setUp(self) -> None:
        self.paths = self.start_project_isolation()
        self.proj_dir = self.paths["tmp_dir"]
        self._env_file_patch = mock.patch.object(
            bot_env, "ENV_FILE", self.paths["bot_env_file"]
        )
        self._env_file_patch.start()

    def tearDown(self) -> None:
        self._env_file_patch.stop()
        self.stop_project_isolation()


class TestSetupWizardApplySetup(_SetupAndPackagingTestBase):
    """End-to-end tests for setup_wizard.apply_setup inside isolated TemporaryDirectory."""

    def test_apply_setup_permissions_cors_custom_ports_and_sandbox_render(self) -> None:
        # Prepare workspace/GEMINI.md and custom pre-existing napcat/config/webui.json port
        ws_dir = os.path.join(self.proj_dir, "workspace")
        os.makedirs(ws_dir, exist_ok=True)
        ws_gemini = os.path.join(ws_dir, "GEMINI.md")
        src_persona = "# 哈基米人设\n测试沙箱渲染内容。\n"
        with open(ws_gemini, "w", encoding="utf-8") as fh:
            fh.write(src_persona)

        napcat_cfg_dir = os.path.join(self.proj_dir, "napcat", "config")
        os.makedirs(napcat_cfg_dir, exist_ok=True)
        with open(os.path.join(napcat_cfg_dir, "webui.json"), "w", encoding="utf-8") as fh:
            json.dump({"port": 16099, "token": "placeholder"}, fh)

        existing_env = {
            "NAPCAT_HTTP_URL": "http://127.0.0.1:13000",
            "NAPCAT_WS_URL": "ws://127.0.0.1:13001",
            "GUARD_LISTEN_PORT": "13002",
        }
        choices = {
            "bot_qq": "100008888",
            "admin_qqs": ["200001111", "200002222"],
            "bot_name": "小测试猫",
            "napcat_mode": "docker",
            "agy_bin": "/usr/local/bin/agy",
            "agy_found": True,
        }

        from bot_core import sandbox_sync as _sandbox_sync
        import prompt_spec as _prompt_spec

        with mock.patch.object(
            _sandbox_sync,
            "sync_chat_sandbox",
            wraps=_sandbox_sync.sync_chat_sandbox,
        ) as mock_sync, mock.patch.object(
            bot_plugins,
            "render_sandbox_gemini_md",
            side_effect=AssertionError("setup_wizard must use builtins_only=True host-isolated sync"),
        ) as mock_render:
            res = setup_wizard.apply_setup(
                self.proj_dir,
                choices=choices,
                existing_env=existing_env,
                reset_tokens=False,
            )

        self.assertTrue(res["sandbox_synced"])
        mock_sync.assert_called_once()
        mock_render.assert_not_called()

        # Verify chat-sandbox/GEMINI.md and hajimi-chat.md are compiled & synced while workspace/GEMINI.md stays intact
        sb_gemini = os.path.join(self.proj_dir, "chat-sandbox", "GEMINI.md")
        sb_agent = os.path.join(self.proj_dir, "chat-sandbox", ".agents", "agents", "hajimi-chat.md")
        self.assertTrue(os.path.isfile(sb_gemini))
        self.assertTrue(os.path.isfile(sb_agent))
        with open(sb_gemini, "r", encoding="utf-8") as fh:
            sb_content = fh.read()
        self.assertTrue(sb_content.startswith("# 哈基米人设"))
        self.assertIn("安全与权限 > 诚实不编造 > 角色扮演", sb_content)
        self.assertLessEqual(len(sb_content), 5200)
        with open(sb_agent, "r", encoding="utf-8") as fh:
            agent_content = fh.read()
        self.assertIn("name: hajimi-chat", agent_content)
        self.assertIn("安全与权限 > 诚实不编造 > 角色扮演", agent_content)
        with open(ws_gemini, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), src_persona)

        # Verify 0o600 permissions on POSIX for all 5 sensitive generated config files
        bot_env_path = os.path.join(self.proj_dir, "bot.env")
        config_toml_path = os.path.join(self.proj_dir, "config.toml")
        onebot_default = os.path.join(napcat_cfg_dir, "onebot11.json")
        onebot_qq = os.path.join(napcat_cfg_dir, "onebot11_100008888.json")
        webui_json = os.path.join(napcat_cfg_dir, "webui.json")
        compose_path = os.path.join(self.proj_dir, "docker-compose.napcat.yml")

        secret_files = [bot_env_path, config_toml_path, onebot_default, onebot_qq, webui_json]
        for fpath in secret_files:
            self.assertTrue(os.path.isfile(fpath), f"Expected file missing: {fpath}")
            if os.name != "nt":
                mode = stat.S_IMODE(os.stat(fpath).st_mode)
                self.assertEqual(
                    mode,
                    0o600,
                    f"Expected 0o600 on {os.path.basename(fpath)}, got {oct(mode)}",
                )

        # Verify enableCors is False & custom HTTP/WS ports respected in both onebot11*.json
        for ob_path in (onebot_default, onebot_qq):
            with open(ob_path, "r", encoding="utf-8") as fh:
                ob_cfg = json.load(fh)
            http_srv = ob_cfg["network"]["httpServers"][0]
            ws_srv = ob_cfg["network"]["websocketServers"][0]
            self.assertIs(http_srv["enableCors"], False)
            self.assertEqual(http_srv["port"], 13000)
            self.assertEqual(ws_srv["port"], 13001)
            self.assertEqual(http_srv["host"], "0.0.0.0")
            self.assertEqual(ws_srv["host"], "0.0.0.0")
            self.assertEqual(http_srv["token"], res["napcat_token"])
            self.assertEqual(ws_srv["token"], res["napcat_token"])

        # Verify custom webui.json port preserved and placeholder token replaced
        with open(webui_json, "r", encoding="utf-8") as fh:
            wj = json.load(fh)
        self.assertEqual(wj["port"], 16099)
        self.assertEqual(wj["host"], "::")
        self.assertNotEqual(wj["token"], "placeholder")
        self.assertEqual(len(wj["token"]), 16)

        # Verify custom ports respected in docker-compose.napcat.yml (loopback-only)
        with open(compose_path, "r", encoding="utf-8") as fh:
            compose_txt = fh.read()
        self.assertIn('"127.0.0.1:13000:13000"', compose_txt)
        self.assertIn('"127.0.0.1:13001:13001"', compose_txt)
        self.assertIn('"127.0.0.1:16099:16099"', compose_txt)

        # Verify custom ports and valid TOML in config.toml + full bot.env consistency
        with open(config_toml_path, "r", encoding="utf-8") as fh:
            toml_txt = fh.read()
        parsed_toml = _assert_valid_toml(self, toml_txt, self.proj_dir)
        plat_opts = parsed_toml["[projects.platforms.options]"]
        self.assertEqual(plat_opts["http_url"], "http://127.0.0.1:13000")
        self.assertEqual(plat_opts["ws_url"], "ws://127.0.0.1:13002")
        self.assertEqual(plat_opts["token"], res["napcat_token"])

        parsed_env = bot_env.parse_file(bot_env_path)
        self.assertEqual(bot_env.check_config_consistency(parsed_env, parsed_toml), [])

        # Native mode binds 127.0.0.1 directly and preserves strong tokens when reset_tokens=False
        choices_native = dict(choices, napcat_mode="native")
        res2 = setup_wizard.apply_setup(
            self.proj_dir,
            choices=choices_native,
            existing_env=parsed_env,
            reset_tokens=False,
        )
        self.assertEqual(res2["napcat_token"], res["napcat_token"])
        self.assertEqual(res2["management_token"], res["management_token"])
        self.assertEqual(res2["napcat_webui_token"], res["napcat_webui_token"])
        with open(onebot_default, "r", encoding="utf-8") as fh:
            ob_native = json.load(fh)
        self.assertEqual(ob_native["network"]["httpServers"][0]["host"], "127.0.0.1")
        self.assertIs(ob_native["network"]["httpServers"][0]["enableCors"], False)
        with open(webui_json, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["host"], "127.0.0.1")

        # reset_tokens=True rotates all three tokens
        res3 = setup_wizard.apply_setup(
            self.proj_dir,
            choices=choices_native,
            existing_env=parsed_env,
            reset_tokens=True,
        )
        self.assertNotEqual(res3["napcat_token"], res["napcat_token"])
        self.assertNotEqual(res3["management_token"], res["management_token"])
        self.assertNotEqual(res3["napcat_webui_token"], res["napcat_webui_token"])


class TestPatchExistingConfigToml(_SetupAndPackagingTestBase):
    """Tests for setup_wizard.patch_existing_config_toml edge cases."""

    def test_multiline_user_ids_replaced_with_zero_orphan_lines(self) -> None:
        existing_toml = (
            'language = "zh"\n'
            'data_dir = "/old/data"\n'
            "\n"
            "[management]\n"
            "enabled = true\n"
            "port = 9820\n"
            'token = "old_mgmt_tok"\n'
            "\n"
            "[[projects]]\n"
            'name = "qq-gemini-acp"\n'
            'admin_from = "10001,10002"\n'
            "\n"
            "[projects.users.roles.admin]\n"
            "user_ids = [\n"
            '  "10001",\n'
            '  "10002",\n'
            "]\n"
            "disabled_commands = []\n"
            "\n"
            "[projects.agent.options]\n"
            'work_dir = "/old/work"\n'
            'cmd = "/old/python"\n'
            "args = [\n"
            '  "/old/wrapper.py",\n'
            "]\n"
            "\n"
            "[projects.platforms.options]\n"
            'ws_url = "ws://127.0.0.1:3002"\n'
            'token = "old_napcat_tok"\n'
            'http_url = "http://127.0.0.1:3000"\n'
            "require_mention = true\n"
        )

        patched = setup_wizard.patch_existing_config_toml(
            existing_toml,
            project_dir=self.proj_dir,
            admin_qqs=["30001", "30002", "30003"],
            napcat_token="new_napcat_tok_abcdef",
            management_token="new_mgmt_tok_abcdef",
            existing_env={
                "GUARD_LISTEN_PORT": "3502",
                "NAPCAT_HTTP_URL": "http://127.0.0.1:3500",
            },
        )

        # Must be strictly valid TOML with zero orphan array lines
        parsed = _assert_valid_toml(self, patched, self.proj_dir)
        self.assertNotIn('"10001"', patched)
        self.assertNotIn('"10002"', patched)
        self.assertNotIn('"/old/wrapper.py"', patched)

        self.assertEqual(
            parsed["[projects.users.roles.admin]"]["user_ids"],
            ["30001", "30002", "30003"],
        )
        self.assertEqual(parsed["[[projects]]"]["admin_from"], "30001,30002,30003")
        self.assertEqual(parsed["[projects.platforms.options]"]["token"], "new_napcat_tok_abcdef")
        self.assertEqual(parsed["[projects.platforms.options]"]["ws_url"], "ws://127.0.0.1:3502")
        self.assertEqual(parsed["[projects.platforms.options]"]["http_url"], "http://127.0.0.1:3500")
        # User customization preserved
        self.assertIs(parsed["[projects.platforms.options]"]["require_mention"], True)
        self.assertEqual(parsed["[management]"]["token"], "new_mgmt_tok_abcdef")

    def test_section_headers_with_trailing_comments_recognized_without_duplicates(self) -> None:
        existing_toml = (
            'language = "zh"\n'
            'data_dir = "/old/data"\n'
            "\n"
            "[display] # comment on display\n"
            'mode = "compact"\n'
            "reply_footer = false\n"
            "\n"
            "[management] # local management api\n"
            "enabled = true\n"
            "port = 9821\n"
            'token = "old_mgmt"\n'
            "\n"
            "[[projects]] # main project\n"
            'name = "qq-gemini-acp"\n'
            'admin_from = "10001"\n'
            "\n"
            "[projects.users.roles.admin] # admin list\n"
            'user_ids = ["10001"]\n'
            "\n"
            "[projects.platforms.options] # note\n"
            'ws_url = "ws://127.0.0.1:3002"\n'
            'token = "old_tok"\n'
            'http_url = "http://127.0.0.1:3000"\n'
        )

        patched = setup_wizard.patch_existing_config_toml(
            existing_toml,
            project_dir=self.proj_dir,
            admin_qqs=["50001"],
            napcat_token="fresh_tok_12345678",
            management_token="fresh_mgmt_12345678",
        )

        parsed = _assert_valid_toml(self, patched, self.proj_dir)

        # Ensure zero duplicate section headers were appended
        self.assertEqual(len(re.findall(r"^\[display\]", patched, re.MULTILINE)), 1)
        self.assertEqual(len(re.findall(r"^\[management\]", patched, re.MULTILINE)), 1)
        self.assertEqual(
            len(re.findall(r"^\[projects\.platforms\.options\]", patched, re.MULTILINE)), 1
        )
        self.assertEqual(
            len(re.findall(r"^\[projects\.users\.roles\.admin\]", patched, re.MULTILINE)), 1
        )

        # Values patched in place under the commented headers
        self.assertEqual(parsed["[display]"]["mode"], "compact")
        self.assertIs(parsed["[display]"]["reply_footer"], False)
        self.assertEqual(parsed["[management]"]["port"], 9821)
        self.assertEqual(parsed["[management]"]["token"], "fresh_mgmt_12345678")
        self.assertEqual(parsed["[projects.platforms.options]"]["token"], "fresh_tok_12345678")
        self.assertEqual(parsed["[projects.users.roles.admin]"]["user_ids"], ["50001"])

    def test_missing_management_section_auto_created_cleanly(self) -> None:
        existing_toml = (
            'language = "zh"\n'
            'data_dir = "/old/data"\n'
            "\n"
            "[[projects]]\n"
            'name = "qq-gemini-acp"\n'
            'admin_from = "10001"\n'
            "\n"
            "[projects.users.roles.admin]\n"
            'user_ids = ["10001"]\n'
            "\n"
            "[projects.platforms.options]\n"
            'ws_url = "ws://127.0.0.1:3002"\n'
            'token = "old_tok"\n'
            'http_url = "http://127.0.0.1:3000"\n'
        )

        patched = setup_wizard.patch_existing_config_toml(
            existing_toml,
            project_dir=self.proj_dir,
            admin_qqs=["60001"],
            napcat_token="tok_no_mgmt_12345678",
            management_token="created_mgmt_tok_87654321",
        )

        parsed = _assert_valid_toml(self, patched, self.proj_dir)
        self.assertIn("[management]", parsed)
        self.assertIs(parsed["[management]"]["enabled"], True)
        self.assertEqual(parsed["[management]"]["port"], 9820)
        self.assertEqual(parsed["[management]"]["token"], "created_mgmt_tok_87654321")
        self.assertEqual(parsed["[projects.platforms.options]"]["token"], "tok_no_mgmt_12345678")


class TestBuildPackagesLazyAndAudit(_SetupAndPackagingTestBase):
    """Tests for build_packages lazy import, audit_staged_package, and optional license staging."""

    def test_import_build_packages_is_lazy_and_reads_zero_live_files(self) -> None:
        # Execute a clean subprocess tracing open(), os.listdir(), and sqlite3.connect()
        # during `import build_packages` (after bot_env is imported with isolated BOT_ENV_FILE).
        probe_code = """
import builtins, json, os, sqlite3, sys

proj_dir = os.path.abspath(sys.argv[1])
sys.path.insert(0, proj_dir)

# Pre-import bot_env with isolated BOT_ENV_FILE so we strictly measure build_packages import
import bot_env  # noqa: F401

sensitive_prefixes = (
    os.path.join(proj_dir, "data"),
    os.path.join(proj_dir, "napcat"),
    os.path.join(proj_dir, "bot.env"),
    os.path.join(proj_dir, "config.toml"),
    os.path.join(proj_dir, ".build_secrets.local"),
)
hits = []

def _check(op, target):
    try:
        p = os.path.abspath(os.fspath(target))
    except Exception:
        return
    for pref in sensitive_prefixes:
        if p == pref or p.startswith(pref + os.sep):
            hits.append((op, p))

orig_open = builtins.open
def spy_open(file, *args, **kwargs):
    _check("open", file)
    return orig_open(file, *args, **kwargs)

orig_listdir = os.listdir
def spy_listdir(path="."):
    _check("listdir", path)
    return orig_listdir(path)

orig_connect = sqlite3.connect
def spy_connect(database, *args, **kwargs):
    hits.append(("sqlite3.connect", str(database)))
    return orig_connect(database, *args, **kwargs)

builtins.open = spy_open
os.listdir = spy_listdir
sqlite3.connect = spy_connect
try:
    import build_packages
finally:
    builtins.open = orig_open
    os.listdir = orig_listdir
    sqlite3.connect = orig_connect

print(json.dumps({
    "hits": hits,
    "forbidden_cache_is_none": build_packages._FORBIDDEN_STRINGS_CACHE is None,
    "binary_cache_is_none": build_packages._BINARY_FORBIDDEN_BYTES_CACHE is None,
}))
"""
        sub_env = os.environ.copy()
        sub_env["BOT_ENV_FILE"] = self.paths["bot_env_file"]
        res = subprocess.run(
            [sys.executable, "-c", probe_code, PROJECT_DIR],
            env=sub_env,
            capture_output=True,
            text=True,
            timeout=15.0,
            check=True,
        )
        data = json.loads(res.stdout.strip())
        self.assertEqual(data["hits"], [], f"import build_packages touched live paths: {data['hits']}")
        self.assertTrue(data["forbidden_cache_is_none"])
        self.assertTrue(data["binary_cache_is_none"])

    def _make_fake_source_project(self) -> str:
        """Create a synthetic source project with fake secrets and SQLite DBs inside tmp_dir."""
        src = os.path.join(self.proj_dir, "fake_src_project")
        os.makedirs(os.path.join(src, "data", "sessions"), exist_ok=True)
        os.makedirs(os.path.join(src, "napcat", "config"), exist_ok=True)

        with open(os.path.join(src, "bot.env"), "w", encoding="utf-8") as fh:
            fh.write(
                "BOT_QQ_ID=888111222\n"
                "ADMIN_QQ_IDS=999111222\n"
                "NAPCAT_TOKEN=fake_napcat_tok_887766\n"
                "MEMORY_EMBED_API_KEY=fake_embed_key_112233\n"
                "CUSTOM_WEBHOOK_SECRET=fake_webhook_sec_445566\n"
            )
        with open(os.path.join(src, "config.toml"), "w", encoding="utf-8") as fh:
            fh.write(
                "[management]\n"
                'token = "fake_mgmt_tok_778899"\n'
                "[[projects]]\n"
                'admin_from = "999111222"\n'
                "[projects.platforms.options]\n"
                'token = "fake_napcat_tok_887766"\n'
            )

        # Synthetic SQLite DBs with privacy IDs in monitored columns
        mem_db = os.path.join(src, "data", "memory.db")
        conn = sqlite3.connect(mem_db)
        try:
            conn.execute("CREATE TABLE memories (group_id TEXT, user_id TEXT, content TEXT)")
            conn.execute(
                "INSERT INTO memories VALUES (?, ?, ?)",
                ("777123456", "666123456", "private memo"),
            )
            conn.commit()
        finally:
            conn.close()

        hist_db = os.path.join(src, "data", "chat_history.db")
        conn2 = sqlite3.connect(hist_db)
        try:
            conn2.execute("CREATE TABLE messages (sender_id TEXT, chat_key TEXT)")
            conn2.execute(
                "INSERT INTO messages VALUES (?, ?)",
                ("555123456", "qq:g:444123456"),
            )
            conn2.commit()
        finally:
            conn2.close()

        return src

    def _make_clean_stage(self, name: str, platform_name: str) -> str:
        stage = os.path.join(self.proj_dir, f"stage_{name}")
        os.makedirs(stage, exist_ok=True)
        with open(os.path.join(stage, "hello.py"), "w", encoding="utf-8") as fh:
            fh.write("print('clean package')\n")
        # Legitimate python module named napcat_api.py in webui/ must be allowed
        os.makedirs(os.path.join(stage, "webui"), exist_ok=True)
        with open(os.path.join(stage, "webui", "napcat_api.py"), "w", encoding="utf-8") as fh:
            fh.write("OK = True\n")

        if platform_name == "windows":
            with open(os.path.join(stage, "run.bat"), "wb") as fh:
                fh.write(b"@echo off\r\necho ok\r\n")
            with open(os.path.join(stage, "install.ps1"), "wb") as fh:
                fh.write(b"\xef\xbb\xbfWrite-Host 'ok'\r\n")
        else:
            cmd_path = os.path.join(stage, "run.command")
            with open(cmd_path, "wb") as fh:
                fh.write(b"#!/bin/bash\necho ok\n")
            if os.name != "nt":
                os.chmod(cmd_path, 0o755)
        return stage

    def test_audit_staged_package_catches_forbidden_files_secrets_db_ids_and_formats(self) -> None:
        fake_src = self._make_fake_source_project()

        with mock.patch.object(build_packages, "PROJECT_DIR", fake_src), \
             mock.patch.object(build_packages, "_FORBIDDEN_STRINGS_CACHE", None), \
             mock.patch.object(build_packages, "_BINARY_FORBIDDEN_BYTES_CACHE", None):
            forbidden = build_packages.get_forbidden_strings(force_reload=True)
            for expected in (
                "fake_napcat_tok_887766",
                "fake_embed_key_112233",
                "fake_webhook_sec_445566",
                "fake_mgmt_tok_778899",
                "888111222",
                "999111222",
                "777123456",
                "666123456",
                "555123456",
                "444123456",
            ):
                self.assertIn(expected, forbidden)

            # Baseline clean stages pass for both platforms
            clean_mac = self._make_clean_stage("clean_mac", "macos")
            clean_win = self._make_clean_stage("clean_win", "windows")
            build_packages.audit_staged_package(clean_mac, "macos")
            build_packages.audit_staged_package(clean_win, "windows")

            # 1. Forbidden exact filenames
            for bad_name in ("bot.env", "config.toml", "onebot11.json", "webui.json", "webui.token"):
                with self.subTest(forbidden_exact=bad_name):
                    st = self._make_clean_stage(f"exact_{bad_name.replace('.', '_')}", "macos")
                    with open(os.path.join(st, bad_name), "w", encoding="utf-8") as fh:
                        fh.write("{}\n")
                    with self.assertRaises(RuntimeError) as ctx:
                        build_packages.audit_staged_package(st, "macos")
                    self.assertIn(bad_name, str(ctx.exception))

            # 2. Forbidden suffixes (.log, .db, .pid, .sqlite, .pyc)
            for bad_file in ("runtime.log", "memory.db", "service.pid", "cache.sqlite", "mod.pyc"):
                with self.subTest(forbidden_suffix=bad_file):
                    st = self._make_clean_stage(f"suf_{bad_file.replace('.', '_')}", "macos")
                    with open(os.path.join(st, bad_file), "w", encoding="utf-8") as fh:
                        fh.write("x\n")
                    with self.assertRaises(RuntimeError) as ctx:
                        build_packages.audit_staged_package(st, "macos")
                    self.assertIn(bad_file, str(ctx.exception))

            # 3. Personal onebot11_*.json config
            st_personal = self._make_clean_stage("personal_ob", "macos")
            ob_personal = os.path.join(st_personal, "napcat", "config", "onebot11_123456789.json")
            os.makedirs(os.path.dirname(ob_personal), exist_ok=True)
            with open(ob_personal, "w", encoding="utf-8") as fh:
                fh.write("{}\n")
            with self.assertRaises(RuntimeError) as ctx:
                build_packages.audit_staged_package(st_personal, "macos")
            self.assertIn("onebot11_123456789.json", str(ctx.exception))

            # 4. Leaked *_TOKEN / *_KEY / *_SECRET & SQLite privacy IDs in staged text
            for label, leak in (
                ("token", "fake_napcat_tok_887766"),
                ("key", "fake_embed_key_112233"),
                ("secret", "fake_webhook_sec_445566"),
                ("db_group_id", "777123456"),
                ("db_user_id", "666123456"),
                ("db_sender_id", "555123456"),
                ("db_chat_key_gid", "444123456"),
            ):
                with self.subTest(leak=label):
                    st = self._make_clean_stage(f"leak_{label}", "macos")
                    with open(os.path.join(st, "notes.txt"), "w", encoding="utf-8") as fh:
                        fh.write(f"leaked={leak}\n")
                    with self.assertRaises(RuntimeError) as ctx:
                        build_packages.audit_staged_package(st, "macos")
                    self.assertIn(leak, str(ctx.exception))

            # 5. Leaked secret bytes inside staged Go binary (.tools/cc-connect)
            st_bin = self._make_clean_stage("bin_leak", "macos")
            go_bin = os.path.join(st_bin, ".tools", "cc-connect")
            os.makedirs(os.path.dirname(go_bin), exist_ok=True)
            with open(go_bin, "wb") as fh:
                fh.write(b"\x7fELF\x00binary_stub_fake_napcat_tok_887766_end")
            with self.assertRaises(RuntimeError) as ctx:
                build_packages.audit_staged_package(st_bin, "macos")
            self.assertIn("fake_napcat_tok_887766", str(ctx.exception))

            # 6. Windows .bat format: rejects UTF-8 BOM and rejects bare LF
            st_bat_bom = self._make_clean_stage("bat_bom", "windows")
            with open(os.path.join(st_bat_bom, "run.bat"), "wb") as fh:
                fh.write(b"\xef\xbb\xbf@echo off\r\n")
            with self.assertRaises(RuntimeError) as ctx:
                build_packages.audit_staged_package(st_bat_bom, "windows")
            self.assertIn("BOM", str(ctx.exception))

            st_bat_lf = self._make_clean_stage("bat_lf", "windows")
            with open(os.path.join(st_bat_lf, "run.bat"), "wb") as fh:
                fh.write(b"@echo off\necho hi\n")
            with self.assertRaises(RuntimeError) as ctx:
                build_packages.audit_staged_package(st_bat_lf, "windows")
            self.assertIn("CRLF", str(ctx.exception))

            # 7. Windows .ps1 format: requires UTF-8 BOM and CRLF
            st_ps1_nobom = self._make_clean_stage("ps1_nobom", "windows")
            with open(os.path.join(st_ps1_nobom, "install.ps1"), "wb") as fh:
                fh.write(b"Write-Host 'ok'\r\n")
            with self.assertRaises(RuntimeError) as ctx:
                build_packages.audit_staged_package(st_ps1_nobom, "windows")
            self.assertIn("BOM", str(ctx.exception))

            st_ps1_lf = self._make_clean_stage("ps1_lf", "windows")
            with open(os.path.join(st_ps1_lf, "install.ps1"), "wb") as fh:
                fh.write(b"\xef\xbb\xbfWrite-Host 'ok'\n")
            with self.assertRaises(RuntimeError) as ctx:
                build_packages.audit_staged_package(st_ps1_lf, "windows")
            self.assertIn("CRLF", str(ctx.exception))

            # 8. macOS .command format: rejects CRLF and rejects missing +x
            st_cmd_crlf = self._make_clean_stage("cmd_crlf", "macos")
            cmd_crlf = os.path.join(st_cmd_crlf, "run.command")
            with open(cmd_crlf, "wb") as fh:
                fh.write(b"#!/bin/bash\r\necho hi\r\n")
            if os.name != "nt":
                os.chmod(cmd_crlf, 0o755)
            with self.assertRaises(RuntimeError) as ctx:
                build_packages.audit_staged_package(st_cmd_crlf, "macos")
            self.assertIn("CRLF", str(ctx.exception))

            if os.name != "nt":
                st_cmd_nox = self._make_clean_stage("cmd_nox", "macos")
                cmd_nox = os.path.join(st_cmd_nox, "run.command")
                os.chmod(cmd_nox, 0o644)
                with self.assertRaises(RuntimeError) as ctx:
                    build_packages.audit_staged_package(st_cmd_nox, "macos")
                self.assertIn("+x", str(ctx.exception))

    def test_binary_scan_skips_single_repeated_char_runs_but_text_scan_does_not(self) -> None:
        # Go runtime tables contain runs like "8888888888", so a chat-log number such as
        # "88888888" is no signal inside a compiled binary; it still fails text files.
        forbidden = ["88888888", "fake_napcat_tok_887766", "123456789"]
        labels = {label for label, _ in build_packages._load_binary_forbidden_bytes(forbidden)}
        self.assertNotIn("88888888", labels)
        self.assertIn("fake_napcat_tok_887766", labels)
        self.assertIn("123456789", labels)

        with mock.patch.object(build_packages, "_FORBIDDEN_STRINGS_CACHE", forbidden), \
             mock.patch.object(build_packages, "_BINARY_FORBIDDEN_BYTES_CACHE", None):
            st_bin = self._make_clean_stage("bin_repeated_run", "macos")
            go_bin = os.path.join(st_bin, ".tools", "cc-connect")
            os.makedirs(os.path.dirname(go_bin), exist_ok=True)
            with open(go_bin, "wb") as fh:
                fh.write(b"\x7fELF\x00777778888888888899999\x00")
            build_packages.audit_staged_package(st_bin, "macos")

            st_bin_leak = self._make_clean_stage("bin_real_leak", "macos")
            go_bin_leak = os.path.join(st_bin_leak, ".tools", "cc-connect")
            os.makedirs(os.path.dirname(go_bin_leak), exist_ok=True)
            with open(go_bin_leak, "wb") as fh:
                fh.write(b"\x7fELF\x00id=123456789\x00")
            with self.assertRaises(RuntimeError) as ctx:
                build_packages.audit_staged_package(st_bin_leak, "macos")
            self.assertIn("123456789", str(ctx.exception))

            st_txt = self._make_clean_stage("txt_repeated_run", "macos")
            with open(os.path.join(st_txt, "notes.txt"), "w", encoding="utf-8") as fh:
                fh.write("id=88888888\n")
            with self.assertRaises(RuntimeError) as ctx:
                build_packages.audit_staged_package(st_txt, "macos")
            self.assertIn("88888888", str(ctx.exception))

    def test_every_imported_root_module_is_packaged(self) -> None:
        root = build_packages.PROJECT_DIR
        local = {f[:-3] for f in os.listdir(root) if f.endswith(".py")}
        files = [os.path.join(root, f) for f in build_packages.CORE_PY_FILES]
        for pkg in ("hakimi", "bot_core", "memory_engine", "webui"):
            for folder, _dirs, names in os.walk(os.path.join(root, pkg)):
                files += [os.path.join(folder, n) for n in names if n.endswith(".py")]
        missing = set()
        for path in files:
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                    names = [node.module]
                for name in names:
                    top = name.split(".")[0]
                    if top in local and f"{top}.py" not in build_packages.CORE_PY_FILES:
                        missing.add(f"{top}.py")
        self.assertEqual(missing, set())

    def test_optional_license_and_third_party_licenses_staging(self) -> None:
        # Build a minimal synthetic project layout inside tmp_dir for _stage_common()
        fake_proj = os.path.join(self.proj_dir, "stage_src")
        fake_installer = os.path.join(fake_proj, "installer")
        fake_tpl = os.path.join(fake_installer, "templates")
        os.makedirs(os.path.join(fake_tpl, "napcat"), exist_ok=True)

        for fname in build_packages.CORE_PY_FILES:
            with open(os.path.join(fake_proj, fname), "w", encoding="utf-8") as fh:
                fh.write(f"# stub {fname}\n")
        for subpkg in ("hakimi", "bot_core", "memory_engine", "plugins", "webui"):
            os.makedirs(os.path.join(fake_proj, subpkg), exist_ok=True)
            with open(os.path.join(fake_proj, subpkg, "__init__.py"), "w", encoding="utf-8") as fh:
                fh.write("")
        os.makedirs(os.path.join(fake_proj, "workspace"), exist_ok=True)
        with open(os.path.join(fake_proj, "workspace", "GEMINI.md"), "w", encoding="utf-8") as fh:
            fh.write("# Persona\n")
        for rel_tpl in (
            "CHARACTER_CARD_PUBLIC.md",
            "README_PACKAGE.md",
            "bot.env.example",
            "config.toml.example",
            "docker-compose.napcat.yml.example",
            os.path.join("napcat", "onebot11.json.example"),
            os.path.join("napcat", "webui.json.example"),
        ):
            with open(os.path.join(fake_tpl, rel_tpl), "w", encoding="utf-8") as fh:
                fh.write("# template\n")

        with mock.patch.object(build_packages, "PROJECT_DIR", fake_proj), \
             mock.patch.object(build_packages, "INSTALLER_DIR", fake_installer):
            # Case 1: Absent LICENSE / THIRD_PARTY_LICENSES / optional patches/cc-connect-local.patch must not fail
            stage_absent = os.path.join(self.proj_dir, "stage_absent")
            build_packages._stage_common(stage_absent)
            self.assertFalse(os.path.exists(os.path.join(stage_absent, "LICENSE")))
            self.assertFalse(os.path.exists(os.path.join(stage_absent, "THIRD_PARTY_LICENSES")))
            self.assertFalse(os.path.exists(os.path.join(stage_absent, "patches", "cc-connect-local.patch")))
            self.assertTrue(os.path.isfile(os.path.join(stage_absent, "bot_runner.py")))
            self.assertTrue(os.path.isfile(os.path.join(stage_absent, "hakimi", "__init__.py")))
            self.assertTrue(os.path.isfile(os.path.join(stage_absent, "data", "run", ".gitkeep")))

            # Case 2: Present LICENSE, THIRD_PARTY_LICENSES, and optional patch are copied cleanly (filtering junk)
            os.makedirs(os.path.join(fake_proj, "patches"), exist_ok=True)
            with open(
                os.path.join(fake_proj, "patches", "cc-connect-local.patch"),
                "w",
                encoding="utf-8",
            ) as fh:
                fh.write("# patch\n")
            with open(os.path.join(fake_proj, "LICENSE"), "w", encoding="utf-8") as fh:
                fh.write("MIT License\nCopyright (c) Test\n")
            tp_dir = os.path.join(fake_proj, "THIRD_PARTY_LICENSES")
            os.makedirs(tp_dir, exist_ok=True)
            with open(os.path.join(tp_dir, "cc-connect-LICENSE.txt"), "w", encoding="utf-8") as fh:
                fh.write("MIT License - cc-connect\n")
            with open(os.path.join(tp_dir, ".DS_Store"), "w", encoding="utf-8") as fh:
                fh.write("junk")

            stage_present = os.path.join(self.proj_dir, "stage_present")
            build_packages._stage_common(stage_present)

            staged_license = os.path.join(stage_present, "LICENSE")
            staged_tp = os.path.join(stage_present, "THIRD_PARTY_LICENSES", "cc-connect-LICENSE.txt")
            staged_patch = os.path.join(stage_present, "patches", "cc-connect-local.patch")
            self.assertTrue(os.path.isfile(staged_license))
            self.assertTrue(os.path.isfile(staged_tp))
            self.assertTrue(os.path.isfile(staged_patch))
            self.assertFalse(
                os.path.exists(os.path.join(stage_present, "THIRD_PARTY_LICENSES", ".DS_Store"))
            )
            with open(staged_license, "r", encoding="utf-8") as fh:
                self.assertIn("MIT License", fh.read())
            with open(staged_tp, "r", encoding="utf-8") as fh:
                self.assertIn("cc-connect", fh.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)

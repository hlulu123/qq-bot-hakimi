"""Shared test-isolation helpers ensuring unit tests never touch live project data.

Redirects all file/DB paths (env vars AND already-imported module globals) into a
per-test temporary directory, and provides standard stubs for NapCat / Docker / ps
when exercising WebUI overview/service paths.
"""

import contextlib
import os
import shutil
import sys
import tempfile
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)


ISOLATED_ENV_KEYS = (
    "BOT_ENV_FILE",
    "BOT_PLUGINS_FILE",
    "BOT_PERMISSIONS_FILE",
    "AGY_SESSION_ALIAS_FILE",
    "MEMORY_DB_PATH",
    "USER_MEMORY_DIR",
    "CHAT_HISTORY_DB",
    "TOKEN_USAGE_DB",
    "GROUP_REQUESTS_DB",
    "GROUP_REQUESTS_POLICY_FILE",
    "STICKER_LIBRARY_DIR",
    "CC_SESSIONS_DIR",
    "NAPCAT_CONFIG_DIR",
    "WEBUI_AUTH_TOKEN",
)


def build_isolated_paths(tmp_dir):
    """Return a dict of isolated env vars pointing strictly inside `tmp_dir`."""
    data_dir = os.path.join(tmp_dir, "data")
    run_dir = os.path.join(data_dir, "run")
    sessions_dir = os.path.join(data_dir, "sessions")
    napcat_cfg_dir = os.path.join(tmp_dir, "napcat_config")
    os.makedirs(run_dir, exist_ok=True)
    os.makedirs(sessions_dir, exist_ok=True)
    os.makedirs(napcat_cfg_dir, exist_ok=True)

    env_file = os.path.join(tmp_dir, "bot.env")
    if not os.path.exists(env_file):
        with open(env_file, "w", encoding="utf-8") as f:
            f.write("")

    return {
        "tmp_dir": tmp_dir,
        "data_dir": data_dir,
        "run_dir": run_dir,
        "sessions_dir": sessions_dir,
        "napcat_cfg_dir": napcat_cfg_dir,
        "bot_env_file": env_file,
        "config_toml": os.path.join(tmp_dir, "config.toml"),
        "plugins_file": os.path.join(data_dir, "bot_plugins.json"),
        "permissions_file": os.path.join(data_dir, "bot_permissions.json"),
        "agy_session_alias_file": os.path.join(data_dir, "agy_session_alias.json"),
        "memory_db": os.path.join(data_dir, "memory.db"),
        "user_memory_dir": os.path.join(data_dir, "user_memory"),
        "chat_history_db": os.path.join(data_dir, "chat_history.db"),
        "token_usage_db": os.path.join(data_dir, "token_usage.db"),
        "group_requests_db": os.path.join(data_dir, "group_requests.db"),
        "group_requests_policy": os.path.join(data_dir, "group_requests_policy.json"),
        "sticker_library_dir": os.path.join(data_dir, "stickers"),
        "cc_log": os.path.join(data_dir, "cc-connect.log"),
        "ws_guard_log": os.path.join(data_dir, "ws-guard.log"),
        "presets_file": os.path.join(data_dir, "webui_presets.json"),
        "backup_dir": os.path.join(tmp_dir, "backup"),
    }


def build_subprocess_isolated_env(tmp_dir, extra=None):
    """Return a clean dict of env vars suitable for isolated E2E subprocesses."""
    paths = build_isolated_paths(tmp_dir)
    env = {
        "BOT_ENV_FILE": paths["bot_env_file"],
        "BOT_PLUGINS_FILE": paths["plugins_file"],
        "BOT_PERMISSIONS_FILE": paths["permissions_file"],
        "AGY_SESSION_ALIAS_FILE": paths["agy_session_alias_file"],
        "MEMORY_DB_PATH": paths["memory_db"],
        "USER_MEMORY_DIR": paths["user_memory_dir"],
        "CHAT_HISTORY_DB": paths["chat_history_db"],
        "TOKEN_USAGE_DB": paths["token_usage_db"],
        "GROUP_REQUESTS_DB": paths["group_requests_db"],
        "GROUP_REQUESTS_POLICY_FILE": paths["group_requests_policy"],
        "STICKER_LIBRARY_DIR": paths["sticker_library_dir"],
        "CC_SESSIONS_DIR": paths["sessions_dir"],
        "NAPCAT_CONFIG_DIR": paths["napcat_cfg_dir"],
    }
    if extra:
        env.update(extra)
    return env


def _invalidate_module_caches():
    for mod_name, fn_name in (
        ("bot_permissions", "invalidate_cache"),
        ("bot_plugins", "invalidate_cache"),
        ("group_requests", "invalidate_policy_cache"),
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
    bp = sys.modules.get("build_packages")
    if bp is not None:
        if hasattr(bp, "_FORBIDDEN_STRINGS_CACHE"):
            bp._FORBIDDEN_STRINGS_CACHE = None
        if hasattr(bp, "_BINARY_FORBIDDEN_BYTES_CACHE"):
            bp._BINARY_FORBIDDEN_BYTES_CACHE = None
    ws = sys.modules.get("webui.services")
    if ws is not None:
        for attr in ("_overview_cache", "_proc_cache", "_docker_cache", "_group_cache", "_friend_cache", "_bot_role_cache", "_analytics_cache"):
            c = getattr(ws, attr, None)
            if isinstance(c, dict):
                c["ts"] = 0.0
                if "data" in c:
                    c["data"] = None
                if "key" in c:
                    c["key"] = None


@contextlib.contextmanager
def isolated_project_env(tmp_dir=None, stub_services=False, extra_env=None):
    """Context manager redirecting all persistent state & module globals to `tmp_dir`."""
    owned_tmp = tmp_dir is None
    if owned_tmp:
        tmp_dir = tempfile.mkdtemp(prefix="hajimi_iso_")
    paths = build_isolated_paths(tmp_dir)

    env_overrides = {
        "BOT_ENV_FILE": paths["bot_env_file"],
        "BOT_PLUGINS_FILE": paths["plugins_file"],
        "BOT_PERMISSIONS_FILE": paths["permissions_file"],
        "AGY_SESSION_ALIAS_FILE": paths["agy_session_alias_file"],
        "MEMORY_DB_PATH": paths["memory_db"],
        "USER_MEMORY_DIR": paths["user_memory_dir"],
        "CHAT_HISTORY_DB": paths["chat_history_db"],
        "TOKEN_USAGE_DB": paths["token_usage_db"],
        "GROUP_REQUESTS_DB": paths["group_requests_db"],
        "GROUP_REQUESTS_POLICY_FILE": paths["group_requests_policy"],
        "STICKER_LIBRARY_DIR": paths["sticker_library_dir"],
        "CC_SESSIONS_DIR": paths["sessions_dir"],
        "NAPCAT_CONFIG_DIR": paths["napcat_cfg_dir"],
        # Neutralize feature-mode flags that import-time bot_env.load_env() may have loaded from live bot.env
        "BOT_PROMPT_MODE": "lean",
        "BOT_LEAN_AGENT": "0",
        "BOT_LEAN_AGENT_ONLY": "",
        "BOT_AGY_HOME": "",
        "BOT_AGY_ADMIN_HOME": "",
        "BOT_SILENCE_JUDGE_MODE": "off",
        "MEMORY_AGY_TRANSPORT": "print",
        "MEMORY_DAILY_TOKEN_BUDGET": "0",
        "MEMORY_DLQ_TRANSIENT_MAX_FAILS": "",
        "MEMORY_HIGH_SIGNAL_COOLDOWN_SECS": "",
        "MEMORY_FLUSH_MAX_MSGS": "",
        "MEMORY_FLUSH_MAX_AGE_MINS": "",
        "INTERNAL_IPC_SECRET": "",
        "CORE_API_TOKEN": "",
        "CORE_API_TOKEN_PATH": os.path.join(paths["run_dir"], "core.token"),
        "WEBUI_TRUST_PROXY": "",
        "NAPCAT_ALLOW_NON_LOOPBACK_BIND": "",
        "RUNTIME_DB_PATH": os.path.join(paths["data_dir"], "runtime.db"),
    }
    if extra_env:
        env_overrides.update(extra_env)

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, env_overrides, clear=False))

        # Patch already-imported modules' path globals so nothing defaults back to live data/.
        def _maybe_patch(mod_name, attr, value):
            mod = sys.modules.get(mod_name)
            if mod is not None and hasattr(mod, attr):
                stack.enter_context(mock.patch.object(mod, attr, value))

        _maybe_patch("bot_env", "ENV_FILE", paths["bot_env_file"])
        _maybe_patch("agy_session_alias", "DEFAULT_ALIAS_FILE", paths["agy_session_alias_file"])
        _maybe_patch("user_memory", "MEMORY_DB_PATH", paths["memory_db"])
        _maybe_patch("user_memory", "MEMORY_DIR", paths["user_memory_dir"])
        _maybe_patch("chat_history", "HISTORY_DB_PATH", paths["chat_history_db"])
        _maybe_patch("chat_history", "SESSIONS_DIR", paths["sessions_dir"])
        _maybe_patch("token_usage", "TOKEN_USAGE_DB_PATH", paths["token_usage_db"])
        _maybe_patch("token_usage", "DEFAULT_DB_PATH", paths["token_usage_db"])
        _maybe_patch("token_usage", "DEFAULT_CC_LOG_PATH", paths["cc_log"])
        _maybe_patch("token_usage", "DEFAULT_SESSIONS_DIR", paths["sessions_dir"])
        _maybe_patch("group_requests", "DEFAULT_DB_PATH", paths["group_requests_db"])
        _maybe_patch("group_requests", "DEFAULT_POLICY_FILE", paths["group_requests_policy"])
        _maybe_patch("bot_permissions", "PERMISSIONS_FILE", paths["permissions_file"])
        _maybe_patch("bot_plugins", "PLUGINS_FILE", paths["plugins_file"])

        _maybe_patch("webui.stores", "BOT_ENV_PATH", paths["bot_env_file"])
        _maybe_patch("webui.stores", "CONFIG_TOML_PATH", paths["config_toml"])
        _maybe_patch("webui.stores", "DATA_DIR", paths["data_dir"])
        _maybe_patch("webui.stores", "BACKUP_DIR", paths["backup_dir"])
        # Plugin/persona saves recompile the sandbox prompt; never let a test rewrite the live one.
        _maybe_patch("webui.stores", "SANDBOX_DIR", os.path.join(paths["tmp_dir"], "chat-sandbox"))
        _maybe_patch("webui.stores", "WEBUI_PRESETS_PATH", paths["presets_file"])
        _maybe_patch(
            "webui.stores",
            "NAPCAT_WEBUI_CONFIG_PATH",
            os.path.join(paths["napcat_cfg_dir"], "webui.json"),
        )
        _maybe_patch("webui.memory_store", "BOT_ENV_PATH", paths["bot_env_file"])
        _maybe_patch("webui.control_client", "DEFAULT_TOKEN_PATH", os.path.join(paths["run_dir"], "core.token"))
        _maybe_patch("hakimi.store.runtime_db", "DEFAULT_DB_PATH", os.path.join(paths["data_dir"], "runtime.db"))

        _maybe_patch("webui.services", "DATA_DIR", paths["data_dir"])
        _maybe_patch("webui.services", "RUN_DIR", paths["run_dir"])
        _maybe_patch("webui.services", "SESSIONS_DIR", paths["sessions_dir"])
        _maybe_patch("webui.services", "CC_LOG_PATH", paths["cc_log"])
        _maybe_patch("webui.services", "WS_GUARD_LOG_PATH", paths["ws_guard_log"])
        _maybe_patch("webui.services", "GUARD_SUP_PID_FILE", os.path.join(paths["run_dir"], "ws-guard-supervisor.pid"))
        _maybe_patch("webui.services", "GUARD_WORKER_PID_FILE", os.path.join(paths["run_dir"], "ws-guard-worker.pid"))
        _maybe_patch("webui.services", "CC_CONNECT_PID_FILE", os.path.join(paths["run_dir"], "cc-connect.pid"))
        _maybe_patch("webui.services", "START_PID_FILE", os.path.join(paths["run_dir"], "start.pid"))
        _maybe_patch("webui.services", "WEBUI_PID_FILE", os.path.join(paths["run_dir"], "webui.pid"))

        if stub_services:
            ws = sys.modules.get("webui.services")
            if ws is not None:
                if hasattr(ws, "napcat_get_group_list"):
                    stack.enter_context(
                        mock.patch.object(
                            ws,
                            "napcat_get_group_list",
                            return_value={"ok": False, "groups": [], "group_map": {}, "error": "stubbed"},
                        )
                    )
                if hasattr(ws, "napcat_get_friend_list"):
                    stack.enter_context(
                        mock.patch.object(ws, "napcat_get_friend_list", return_value=[])
                    )
                if hasattr(ws, "napcat_get_login_info"):
                    stack.enter_context(
                        mock.patch.object(ws, "napcat_get_login_info", return_value={"ok": False, "user_id": "", "nickname": ""})
                    )
                if hasattr(ws, "napcat_get_status"):
                    stack.enter_context(
                        mock.patch.object(ws, "napcat_get_status", return_value={"ok": False, "online": False, "good": False})
                    )
                if hasattr(ws, "napcat_get_bot_group_roles"):
                    stack.enter_context(
                        mock.patch.object(ws, "napcat_get_bot_group_roles", return_value={})
                    )
                if hasattr(ws, "get_napcat_docker_status"):
                    stack.enter_context(
                        mock.patch.object(
                            ws,
                            "get_napcat_docker_status",
                            return_value={"available": False, "installed": False, "running": False, "status": "stubbed", "mode": "docker"},
                        )
                    )
                if hasattr(ws, "inspect_processes"):
                    stack.enter_context(
                        mock.patch.object(
                            ws,
                            "inspect_processes",
                            return_value={
                                "ws_guard_supervisor": {"running": False, "pid": None},
                                "ws_guard_worker": {"running": False, "pid": None},
                                "cc_connect": {"running": False, "pid": None},
                                "acp_wrappers": [],
                                "start_loop_pid": None,
                                "acp_total_rss_mb": 0.0,
                            },
                        )
                    )
                if hasattr(ws, "_cc_call"):
                    stack.enter_context(
                        mock.patch.object(ws, "_cc_call", return_value=(False, None, "stubbed"))
                    )
                if hasattr(ws, "_probe_http_reachable"):
                    stack.enter_context(
                        mock.patch.object(ws, "_probe_http_reachable", return_value=False)
                    )
            napi = sys.modules.get("webui.napcat_api")
            if napi is not None and hasattr(napi, "get_versions"):
                stack.enter_context(
                    mock.patch.object(napi, "get_versions", return_value={"ok": False, "napcat": "", "qq": ""})
                )

        _invalidate_module_caches()
        try:
            yield paths
        finally:
            _invalidate_module_caches()
            if owned_tmp:
                shutil.rmtree(tmp_dir, ignore_errors=True)


class IsolatedProjectMixin:
    """unittest.TestCase mixin wrapping each test in `isolated_project_env`."""

    ISOLATION_STUB_SERVICES = False

    def start_project_isolation(self, tmp_dir=None, stub_services=None, extra_env=None):
        if stub_services is None:
            stub_services = bool(getattr(self, "ISOLATION_STUB_SERVICES", False))
        self._iso_cm = isolated_project_env(
            tmp_dir=tmp_dir,
            stub_services=stub_services,
            extra_env=extra_env,
        )
        self.iso_paths = self._iso_cm.__enter__()
        return self.iso_paths

    def stop_project_isolation(self):
        cm = getattr(self, "_iso_cm", None)
        if cm is not None:
            self._iso_cm = None
            cm.__exit__(None, None, None)

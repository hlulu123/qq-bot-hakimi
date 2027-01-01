"""Single-source locked compiler for ``chat-sandbox/GEMINI.md`` and ``hajimi-chat.md``.

Replaces four divergent implementations previously scattered across
``agy-acp-wrapper.py``, ``bot_runner.py``, ``webui/stores.py``, and
``setup_wizard.py``.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

import bot_env
import file_lock

_VALID_PROMPT_MODES = frozenset({"lean", "full", "v2", "v4"})


def _resolve_bot_env_path(project_dir: str) -> str:
    proj_root = os.path.abspath(project_dir) if project_dir else ""
    env_override = str(os.environ.get("BOT_ENV_FILE") or "").strip()
    if env_override and (
        not proj_root
        or os.path.normcase(proj_root) == os.path.normcase(os.path.abspath(bot_env.PROJECT_DIR))
    ):
        return os.path.abspath(os.path.expanduser(env_override))
    return os.path.join(proj_root, "bot.env") if proj_root else ""


def resolve_prompt_mode(
    project_dir: str,
    *,
    explicit_mode: Optional[str] = None,
    prefer_disk_env: bool = True,
) -> str:
    """Resolve active ``BOT_PROMPT_MODE`` consistently across CLI, core, and WebUI."""
    if explicit_mode is not None:
        m = str(explicit_mode).strip().lower()
        if m in _VALID_PROMPT_MODES:
            return m

    disk_mode = ""
    if project_dir:
        bot_env_path = _resolve_bot_env_path(project_dir)
        if bot_env_path and os.path.isfile(bot_env_path):
            try:
                disk_mode = str(bot_env.parse_file(bot_env_path).get("BOT_PROMPT_MODE") or "").strip().lower()
            except Exception:
                disk_mode = ""

    env_mode = str(os.environ.get("BOT_PROMPT_MODE") or "").strip().lower()
    if prefer_disk_env:
        cand = disk_mode or env_mode or "v4"
    else:
        cand = env_mode or disk_mode or "v4"
    return cand if cand in _VALID_PROMPT_MODES else "v4"


def _load_plugin_config_for_project(project_dir: str, plugin_config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    import bot_plugins

    if isinstance(plugin_config, dict):
        return plugin_config

    proj_root = os.path.abspath(project_dir)
    script_root = os.path.abspath(bot_env.PROJECT_DIR)
    if (
        not os.environ.get("BOT_PLUGINS_FILE", "").strip()
        and os.path.normcase(proj_root) != os.path.normcase(script_root)
    ):
        other_cfg_path = os.path.join(proj_root, "data", "bot_plugins.json")
        if os.path.isfile(other_cfg_path):
            try:
                with open(other_cfg_path, "r", encoding="utf-8-sig") as cf:
                    return bot_plugins.normalize_config(json.load(cf))
            except Exception:
                return bot_plugins.default_config()
        return bot_plugins.default_config()
    return bot_plugins.load_config(force=True)


def _resolve_core_engine(project_dir: str, *, prefer_disk_env: bool = True) -> str:
    """Resolve active ``CORE_ENGINE`` consistently via ``hakimi.infra.env.resolve_core_engine``."""
    from hakimi.infra import env as _henv

    proj_root = os.path.abspath(project_dir) if project_dir else ""
    disk_env: Dict[str, str] = {}
    if proj_root:
        bot_env_path = _resolve_bot_env_path(proj_root)
        if bot_env_path and os.path.isfile(bot_env_path):
            try:
                disk_env = dict(bot_env.parse_file(bot_env_path))
            except Exception:
                disk_env = {}
    merged_env: Dict[str, str] = dict(os.environ)
    if prefer_disk_env:
        if str(disk_env.get("CORE_ENGINE") or "").strip():
            merged_env["CORE_ENGINE"] = disk_env["CORE_ENGINE"]
    else:
        if not str(merged_env.get("CORE_ENGINE") or "").strip() and str(disk_env.get("CORE_ENGINE") or "").strip():
            merged_env["CORE_ENGINE"] = disk_env["CORE_ENGINE"]
    return _henv.resolve_core_engine(env=merged_env)


def _resolve_mcp_pull_enabled(project_dir: str, *, prefer_disk_env: bool = True) -> bool:
    """Resolve ``BOT_MCP_PULL_ENABLED`` (default True) across disk bot.env and os.environ."""
    proj_root = os.path.abspath(project_dir) if project_dir else ""
    disk_raw: Optional[str] = None
    if proj_root:
        bot_env_path = _resolve_bot_env_path(proj_root)
        if bot_env_path and os.path.isfile(bot_env_path):
            try:
                val = bot_env.parse_file(bot_env_path).get("BOT_MCP_PULL_ENABLED")
                if val is not None and str(val).strip() != "":
                    disk_raw = str(val).strip()
            except Exception:
                disk_raw = None
    env_val = os.environ.get("BOT_MCP_PULL_ENABLED")
    env_raw = str(env_val).strip() if (env_val is not None and str(env_val).strip() != "") else None
    picked = (disk_raw if disk_raw is not None else env_raw) if prefer_disk_env else (env_raw if env_raw is not None else disk_raw)
    if picked is None:
        return True
    return bot_env.coerce_bool(picked, True)


def _load_raw_plugin_config_for_project(
    project_dir: str,
    plugin_config: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    if isinstance(plugin_config, dict):
        return plugin_config

    proj_root = os.path.abspath(project_dir) if project_dir else ""
    script_root = os.path.abspath(bot_env.PROJECT_DIR)
    if (
        proj_root
        and not os.environ.get("BOT_PLUGINS_FILE", "").strip()
        and os.path.normcase(proj_root) != os.path.normcase(script_root)
    ):
        other_cfg_path = os.path.join(proj_root, "data", "bot_plugins.json")
        if os.path.isfile(other_cfg_path):
            try:
                with open(other_cfg_path, "r", encoding="utf-8-sig") as cf:
                    loaded = json.load(cf)
                return loaded if isinstance(loaded, dict) else {"plugins": {}}
            except Exception:
                return {"plugins": {}}
        return {"plugins": {}}
    return None


def _apply_builtin_sandbox_filters(
    base_text: str,
    *,
    flags: Dict[str, bool],
    settings_map: Dict[str, Dict[str, Any]],
    include_follow_repeat: Optional[bool],
) -> str:
    """Apply all built-in plugins' ``filter_sandbox_gemini_lines()`` with host custom plugins disabled."""
    import bot_plugins

    if not base_text:
        return ""

    has_trailing_nl = base_text.endswith("\n")
    lines = base_text.splitlines()
    modified = False

    with bot_plugins.host_custom_plugins_disabled():
        plugins = [p for p in bot_plugins.list_plugins() if getattr(p, "builtin", False)]
        for inst in plugins:
            pid = str(getattr(inst, "id", "") or "")
            if not pid:
                continue
            enabled = bool(flags.get(pid, getattr(inst, "default_enabled", True)))
            if pid == "repeat_chain" and include_follow_repeat is False:
                enabled = False
            settings = dict(settings_map.get(pid) or {})
            try:
                new_lines = inst.filter_sandbox_gemini_lines(list(lines), enabled, settings)
                if isinstance(new_lines, list) and new_lines != lines:
                    lines = new_lines
                    modified = True
            except Exception:
                pass

    if not modified:
        return base_text

    cleaned = []
    blank_run = 0
    for line in lines:
        if line.strip() == "":
            blank_run += 1
            if blank_run <= 1:
                cleaned.append("")
        else:
            blank_run = 0
            cleaned.append(line)
    while cleaned and cleaned[-1] == "":
        cleaned.pop()

    out_text = "\n".join(cleaned)
    if has_trailing_nl:
        out_text += "\n"
    return out_text


def compile_sandbox_artifacts(
    project_dir: str,
    workspace_text: str,
    *,
    prompt_mode: Optional[str] = None,
    plugin_config: Optional[Dict[str, Any]] = None,
    prefer_disk_env: bool = True,
    include_follow_repeat: Optional[bool] = None,
    builtins_only: bool = True,
) -> Dict[str, Any]:
    """Single canonical compiler for ``chat-sandbox/GEMINI.md`` and ``hajimi-chat.md``.

    Guarantees byte-for-byte identical compilation across ``sync_chat_sandbox``,
    ``webui/stores.py`` (``get_persona``, ``get_persona_sync_status``, ``save_gemini``,
    ``get_plugins_state``), and ``bot_runner.py`` (``_compile_sandbox_artifacts`` / ``doctor``)
    with zero host execution of third-party custom plugins.
    """
    import bot_plugins

    proj_root = os.path.abspath(project_dir) if project_dir else ""
    src_text = str(workspace_text or "")

    eff_mode = resolve_prompt_mode(
        proj_root,
        explicit_mode=prompt_mode,
        prefer_disk_env=prefer_disk_env,
    )
    eff_engine = _resolve_core_engine(proj_root, prefer_disk_env=prefer_disk_env)

    # Native engine runs repeat-chain on a zero-LLM fast path, so do not teach FOLLOW_REPEAT.
    eff_include_fr = include_follow_repeat
    if eff_include_fr is None:
        eff_include_fr = False if eff_engine == "native" else None

    if builtins_only:
        # Strict host-isolation path: ZERO exec_module of third-party custom plugins in host!
        from hakimi.infra import plugins as _hplug

        raw_cfg = _load_raw_plugin_config_for_project(proj_root, plugin_config=plugin_config)
        flags = dict(_hplug.builtin_flags_snapshot(force=(raw_cfg is None), config=raw_cfg))
        settings_map = _hplug.builtin_settings_snapshot(force=False, config=raw_cfg)
        web_search_enabled = bool(flags.get("web_search", True))

        if not src_text:
            compiled_text = ""
        else:
            try:
                import prompt_spec as _prompt_spec
                if eff_mode == "v4":
                    compiled_text = _prompt_spec.render_v4_constitution(
                        src_text,
                        enabled_plugins=flags,
                        plugin_settings=settings_map,
                        include_follow_repeat=eff_include_fr,
                    )
                else:
                    base_text = (
                        _prompt_spec.render_v2_constitution(src_text)
                        if eff_mode == "v2"
                        else src_text
                    )
                    compiled_text = _apply_builtin_sandbox_filters(
                        base_text,
                        flags=flags,
                        settings_map=settings_map,
                        include_follow_repeat=eff_include_fr,
                    )
            except Exception:
                compiled_text = src_text
    else:
        with bot_plugins.host_custom_plugins_disabled():
            cfg = _load_plugin_config_for_project(proj_root, plugin_config=plugin_config)
            try:
                compiled_text = bot_plugins.render_sandbox_gemini_md(
                    src_text,
                    config=cfg,
                    prompt_mode=eff_mode,
                    include_follow_repeat=eff_include_fr,
                )
            except Exception:
                compiled_text = src_text
            web_search_enabled = bool(bot_plugins.is_enabled("web_search", config=cfg))

    mcp_pull_on = bool(
        eff_engine == "native"
        and eff_mode == "v4"
        and _resolve_mcp_pull_enabled(proj_root, prefer_disk_env=prefer_disk_env)
    )
    try:
        lean_agent_text = bot_plugins.render_lean_chat_agent_md(
            compiled_text,
            allow_web_search=web_search_enabled,
            allow_mcp_pull=mcp_pull_on,
        )
    except TypeError:
        try:
            lean_agent_text = bot_plugins.render_lean_chat_agent_md(
                compiled_text,
                allow_web_search=web_search_enabled,
            )
        except TypeError:
            lean_agent_text = bot_plugins.render_lean_chat_agent_md(compiled_text)

    return {
        "prompt_mode": eff_mode,
        "core_engine": eff_engine,
        "compiled_text": compiled_text,
        "lean_agent_text": lean_agent_text,
        "web_search_enabled": web_search_enabled,
        "include_follow_repeat": eff_include_fr,
    }


def _write_if_changed(dst_path: str, want_bytes: bytes) -> bool:
    """Atomically write ``want_bytes`` to ``dst_path`` only when content changed."""
    try:
        with open(dst_path, "rb") as f:
            if f.read() == want_bytes:
                return False
    except OSError:
        pass
    bot_env.atomic_write_bytes(dst_path, want_bytes)
    return True


def sync_chat_sandbox(
    project_dir: str,
    *,
    workspace_gemini_path: Optional[str] = None,
    sandbox_dir: Optional[str] = None,
    prompt_mode: Optional[str] = None,
    plugin_config: Optional[Dict[str, Any]] = None,
    prefer_disk_env: bool = True,
    lock_path: Optional[str] = None,
    include_follow_repeat: Optional[bool] = None,
    builtins_only: bool = True,
) -> Dict[str, Any]:
    """Compile and atomically sync ``chat-sandbox/GEMINI.md`` and ``hajimi-chat.md``.

    Acquires the shared cross-process persona lock so ``webui``, ``bot_runner``,
    ``setup_wizard``, and ``agy-acp-wrapper`` never race writing sandbox files.
    Defaults to ``builtins_only=True`` (strict host isolation): reads plugin config
    purely via static AST + JSON (``hakimi.infra.plugins``) and NEVER calls
    ``bot_plugins.load_config()`` / ``discover_plugins()`` / ``exec_module`` on custom plugins!
    """
    proj_root = os.path.abspath(project_dir)
    src = os.path.abspath(workspace_gemini_path) if workspace_gemini_path else os.path.join(proj_root, "workspace", "GEMINI.md")
    sdir = os.path.abspath(sandbox_dir) if sandbox_dir else os.path.join(proj_root, "chat-sandbox")
    lpath = lock_path or os.path.join(proj_root, "data", ".webui_persona.lock")

    os.makedirs(sdir, exist_ok=True)
    if not os.path.isfile(src):
        return {
            "ok": False,
            "missing_source": True,
            "changed": False,
            "gemini_changed": False,
            "lean_agent_changed": False,
            "prompt_mode": resolve_prompt_mode(proj_root, explicit_mode=prompt_mode, prefer_disk_env=prefer_disk_env),
            "workspace_text": "",
            "compiled_text": "",
        }

    with file_lock.file_lock(lpath, exclusive=True, timeout=15.0):
        with open(src, "r", encoding="utf-8-sig") as f:
            src_text = f.read()

        artifacts = compile_sandbox_artifacts(
            proj_root,
            src_text,
            prompt_mode=prompt_mode,
            plugin_config=plugin_config,
            prefer_disk_env=prefer_disk_env,
            include_follow_repeat=include_follow_repeat,
            builtins_only=builtins_only,
        )
        eff_mode = str(artifacts["prompt_mode"])
        eff_engine = str(artifacts["core_engine"])
        compiled_text = str(artifacts["compiled_text"])
        lean_agent_text = str(artifacts["lean_agent_text"])

        os.makedirs(sdir, exist_ok=True)
        dst_gemini = os.path.join(sdir, "GEMINI.md")
        dst_codebuddy = os.path.join(sdir, "CODEBUDDY.md")
        dst_agent = os.path.join(sdir, ".agents", "agents", "hajimi-chat.md")
        os.makedirs(os.path.dirname(dst_agent), exist_ok=True)

        compiled_bytes = compiled_text.encode("utf-8")
        gem_changed = _write_if_changed(dst_gemini, compiled_bytes)
        cb_changed = _write_if_changed(dst_codebuddy, compiled_bytes)
        agent_changed = _write_if_changed(dst_agent, lean_agent_text.encode("utf-8"))

        # Keep workspace/CODEBUDDY.md in sync with workspace/GEMINI.md for Admin DM sessions.
        ws_dir = os.path.dirname(src)
        ws_cb_changed = False
        dst_ws_codebuddy = os.path.join(ws_dir, "CODEBUDDY.md")
        if ws_dir and os.path.isdir(ws_dir):
            try:
                ws_cb_changed = _write_if_changed(dst_ws_codebuddy, src_text.encode("utf-8"))
            except OSError:
                ws_cb_changed = False

        return {
            "ok": True,
            "missing_source": False,
            "changed": bool(gem_changed or cb_changed or agent_changed or ws_cb_changed),
            "gemini_changed": gem_changed,
            "codebuddy_changed": cb_changed,
            "workspace_codebuddy_changed": ws_cb_changed,
            "lean_agent_changed": agent_changed,
            "prompt_mode": eff_mode,
            "core_engine": eff_engine,
            "workspace_text": src_text,
            "compiled_text": compiled_text,
            "dst_gemini": dst_gemini,
            "dst_codebuddy": dst_codebuddy,
            "dst_agent": dst_agent,
        }

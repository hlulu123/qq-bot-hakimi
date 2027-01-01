"""Layer 0 environment parsing, immutable config snapshots, and runtime path resolution.

STRICT CONTRACT: NEVER calls load_env() at import time! Callers invoke ``load_env()`` explicitly.
Python 3.9+ stdlib only. Zero business dependencies.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import stat
import sys
import threading
import types
from typing import Any, Dict, Mapping, Optional

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TRUTHY = frozenset({"1", "true", "yes", "on", "y"})
_FALSY = frozenset({"0", "false", "no", "off", "n"})
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EXPORT_PREFIX_RE = re.compile(r"^export\s+")
_DANGEROUS_KEYS = frozenset({
    "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH",
    "DYLD_FRAMEWORK_PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
    "NODE_OPTIONS", "BASH_ENV", "ENV", "ZDOTDIR",
})
_SECRET_SUBSTRS = ("TOKEN", "SECRET", "KEY", "PASS", "AUTH", "COOKIE")
_PRIVILEGED_ACP_STRIP_KEYS = frozenset({
    "NAPCAT_TOKEN",
    "CORE_API_TOKEN",
    "WEBUI_TOKEN",
    "WEBUI_AUTH_TOKEN",
    "INTERNAL_IPC_SECRET",
    "MEMORY_EMBED_API_KEY",
    "BOT_ROUTER_API_KEY",
    "BOT_AGY_HOME",
})
_BOT_ENV_SECRET_SUBSTRS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "API_KEY",
    "COOKIE",
    "CREDENTIAL",
    "PRIVATE_KEY",
)
_PRIVILEGED_SECRET_KEY_RE = re.compile(
    r"(?:TOKEN|SECRET|API_KEY|ACCESS_KEY|PRIVATE_KEY|PASSWORD|PASSWD|COOKIE|CREDENTIAL|AUTHORIZATION)",
    re.IGNORECASE,
)
_HOME_ENV_KEYS = frozenset({"HOME", "USER", "LOGNAME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"})
EXTERNAL_ENV_KEYS_VAR = "HAKIMI_EXTERNAL_ENV_KEYS"
_RUNNER_RUNTIME_ENV_KEYS = frozenset({
    "BOT_ENV_FILE",
    "RUNTIME_DB_PATH",
    "HAKIMI_DISABLE_HOST_CUSTOM_PLUGINS",
    "HAKIMI_EXTERNAL_ENV_KEYS",
    "PYTHONUTF8",
    "PYTHONUNBUFFERED",
    "PYTHONPATH",
})
_PARSE_FILE_CACHE_LOCK = threading.Lock()
_PARSE_FILE_CACHE: Dict[str, tuple[tuple[int, int, int], Dict[str, str]]] = {}
_PARSE_FILE_CACHE_MAX = 64


def is_ascii_digits(value: Any) -> bool:
    s = str(value or "")
    return bool(s) and s.isascii() and s.isdigit()


def coerce_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return bool(default)
    s = str(val).strip().lower()
    if s in _TRUTHY:
        return True
    if s in _FALSY:
        return False
    return bool(default)


def safe_int(value: Any, default: int = 0, *, min_val: Optional[int] = None, max_val: Optional[int] = None) -> int:
    if value is None or isinstance(value, bool):
        res = int(default)
    else:
        try:
            if isinstance(value, int):
                res = value
            else:
                s = str(value).strip()
                if not s:
                    res = int(default)
                else:
                    try:
                        res = int(s)
                    except ValueError:
                        f = float(s)
                        res = int(f) if math.isfinite(f) else int(default)
        except (TypeError, ValueError, OverflowError):
            res = int(default)
    if min_val is not None and res < min_val:
        res = min_val
    if max_val is not None and res > max_val:
        res = max_val
    return res


def safe_float(value: Any, default: float = 0.0, *, min_val: Optional[float] = None, max_val: Optional[float] = None) -> float:
    if value is None or isinstance(value, bool):
        res = float(default)
    else:
        try:
            s = str(value).strip() if not isinstance(value, (int, float)) else value
            f = float(default) if (isinstance(s, str) and not s) else float(s)
            res = f if math.isfinite(f) else float(default)
        except (TypeError, ValueError, OverflowError):
            res = float(default)
    if min_val is not None and res < min_val:
        res = min_val
    if max_val is not None and res > max_val:
        res = max_val
    return res


def env_bool(name: str, default: bool = False, *, env: Optional[Mapping[str, str]] = None) -> bool:
    src = snapshot_env() if env is None else env
    raw = src.get(name)
    return bool(default) if (raw is None or not str(raw).strip()) else coerce_bool(raw, default)


def env_int(name: str, default: int = 0, *, min_val: Optional[int] = None, max_val: Optional[int] = None, env: Optional[Mapping[str, str]] = None) -> int:
    src = snapshot_env() if env is None else env
    return safe_int(src.get(name), default, min_val=min_val, max_val=max_val)


def env_float(name: str, default: float = 0.0, *, min_val: Optional[float] = None, max_val: Optional[float] = None, env: Optional[Mapping[str, str]] = None) -> float:
    src = snapshot_env() if env is None else env
    return safe_float(src.get(name), default, min_val=min_val, max_val=max_val)


def get_str(name: str, default: str = "", *, env: Optional[Mapping[str, str]] = None) -> str:
    src = snapshot_env() if env is None else env
    raw = src.get(name)
    return str(raw).strip() if (raw is not None and str(raw).strip()) else str(default)


def split_csv(raw: Any) -> list[str]:
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


def is_dangerous_env_key(key: str) -> bool:
    return str(key or "").strip().upper() in _DANGEROUS_KEYS


def mask_secret(val: Any) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return s[:3] + "*" * (len(s) - 6) + s[-3:]


def _parse_line(line: str) -> Optional[tuple[str, str]]:
    s = str(line or "").strip()
    if not s or s.startswith("#") or "=" not in s:
        return None
    if _EXPORT_PREFIX_RE.match(s):
        s = _EXPORT_PREFIX_RE.sub("", s, count=1)
    key, raw_val = s.split("=", 1)
    key = key.strip()
    if not _ENV_KEY_RE.match(key):
        return None
    val_l = raw_val.lstrip()
    if not val_l:
        return key, ""
    if val_l[0] == "#" and raw_val and raw_val[0] in (" ", "\t"):
        return key, ""
    val = val_l.rstrip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        return key, val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return key, val[1:-1]
    for idx, ch in enumerate(val):
        if ch == "#" and idx > 0 and val[idx - 1] in (" ", "\t"):
            return key, val[:idx].rstrip()
    return key, val


def default_env_file(project_dir: str = PROJECT_DIR) -> str:
    override = os.environ.get("BOT_ENV_FILE", "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(project_dir, "bot.env")


def parse_file(path: Optional[str] = None) -> Dict[str, str]:
    target = default_env_file() if path is None else os.path.abspath(os.path.expanduser(str(path)))
    if not target:
        return {}
    try:
        st = os.stat(target)
    except OSError:
        with _PARSE_FILE_CACHE_LOCK:
            _PARSE_FILE_CACHE.pop(target, None)
        return {}
    if not stat.S_ISREG(st.st_mode):
        with _PARSE_FILE_CACHE_LOCK:
            _PARSE_FILE_CACHE.pop(target, None)
        return {}
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    with _PARSE_FILE_CACHE_LOCK:
        cached = _PARSE_FILE_CACHE.get(target)
        if cached is not None and cached[0] == sig:
            return dict(cached[1])
    data: Dict[str, str] = {}
    try:
        with open(target, "r", encoding="utf-8-sig") as f:
            for line in f:
                parsed = _parse_line(line)
                if parsed and not is_dangerous_env_key(parsed[0]):
                    data[parsed[0]] = parsed[1]
    except OSError:
        return {}
    with _PARSE_FILE_CACHE_LOCK:
        if len(_PARSE_FILE_CACHE) >= _PARSE_FILE_CACHE_MAX and target not in _PARSE_FILE_CACHE:
            _PARSE_FILE_CACHE.clear()
        _PARSE_FILE_CACHE[target] = (sig, dict(data))
    return data


def load_env(path: Optional[str] = None, *, override: bool = False) -> Mapping[str, str]:
    """Explicitly load ``bot.env`` into ``os.environ`` and return an immutable snapshot."""
    parsed = parse_file(path)
    for k, v in parsed.items():
        if override or k not in os.environ:
            os.environ[k] = v
    return types.MappingProxyType(parsed)


def overlay_external_env(
    file_env: Mapping[str, str],
    proc_env: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Merge ``bot.env`` values with genuine external process environment overrides.

    When ``HAKIMI_EXTERNAL_ENV_KEYS`` is present in ``proc_env``, ONLY keys recorded as
    externally inherited (plus runner runtime keys) override ``bot.env`` or remain visible
    after being deleted from ``bot.env``.
    """
    merged = dict(file_env or {})
    pe = os.environ if proc_env is None else proc_env
    if EXTERNAL_ENV_KEYS_VAR in pe:
        allowed = set(split_csv(pe.get(EXTERNAL_ENV_KEYS_VAR, ""))) | _RUNNER_RUNTIME_ENV_KEYS
        for k, v in pe.items():
            if k in allowed:
                merged[k] = v
    else:
        merged.update(pe)
    return merged


def snapshot_env(path: Optional[str] = None) -> Mapping[str, str]:
    """Return an immutable ``MappingProxyType`` merging ``bot.env`` with external ``os.environ`` overrides."""
    merged = overlay_external_env(parse_file(path))
    return types.MappingProxyType(merged)


def resolve_internal_ipc_secret(*, fallback_napcat: bool = True, env: Optional[Mapping[str, str]] = None) -> str:
    src = snapshot_env() if env is None else env
    sec = str(src.get("INTERNAL_IPC_SECRET") or "").strip()
    if sec:
        return sec
    if fallback_napcat:
        return str(src.get("NAPCAT_TOKEN") or "").strip()
    return ""


DEFAULT_BOT_NAME = "及其猫"


def resolve_bot_name(*, env: Optional[Mapping[str, str]] = None, default: str = DEFAULT_BOT_NAME) -> str:
    """Return configured bot display name (``BOT_NAME``), falling back to ``default``."""
    src = snapshot_env() if env is None else env
    raw = str(src.get("BOT_NAME") or "").strip()
    return raw or str(default or DEFAULT_BOT_NAME)


def resolve_core_engine(env: Optional[Mapping[str, str]] = None) -> str:
    """Return active engine mode: ``'native'`` or ``'cc_connect'`` (authoritative default: ``'native'``)."""
    src = snapshot_env() if env is None else env
    raw = str(src.get("CORE_ENGINE") or "native").strip().lower()
    return "cc_connect" if raw in ("cc_connect", "cc-connect", "legacy") else "native"


def resolve_runtime_db_path(project_dir: str = PROJECT_DIR, *, env: Optional[Mapping[str, str]] = None) -> str:
    src = snapshot_env() if env is None else env
    ov = str(src.get("RUNTIME_DB_PATH") or "").strip()
    if ov:
        return os.path.abspath(os.path.expanduser(ov))
    return os.path.join(project_dir, "data", "runtime.db")


def resolve_python_bin(project_dir: str = PROJECT_DIR) -> str:
    cands = (
        (
            os.path.join(project_dir, ".venv", "Scripts", "python.exe"),
            os.path.join(project_dir, ".venv", "bin", "python.exe"),
        )
        if os.name == "nt"
        else (os.path.join(project_dir, ".venv", "bin", "python3"),)
    )
    for venv_py in cands:
        if os.path.isfile(venv_py) and os.access(venv_py, os.X_OK):
            return venv_py
    return sys.executable or ("python" if os.name == "nt" else "python3")


_CODEBUDDY_BIN_NAMES = ("codebuddy", "cbc", "codebuddy-code", "workbuddy")
_CODEBUDDY_PASSTHROUGH_ENV_KEYS = frozenset({
    "CODEBUDDY_API_KEY",
    "CODEBUDDY_AUTH_TOKEN",
    "CODEBUDDY_BASE_URL",
    "CODEBUDDY_MODEL",
    "CODEBUDDY_CONFIG_DIR",
    "CODEBUDDY_INTERNET_ENVIRONMENT",
    "WORKBUDDY_API_KEY",
    "WORKBUDDY_BASE_URL",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
})


def is_codebuddy_bin_path(bin_path: str) -> bool:
    """Return True if ``bin_path`` looks like a CodeBuddy / WorkBuddy CLI binary."""
    base = os.path.basename(str(bin_path or "").strip()).lower()
    if not base:
        return False
    stem = os.path.splitext(base)[0]
    return stem in _CODEBUDDY_BIN_NAMES or "codebuddy" in stem or "workbuddy" in stem


def is_agy_bin_path(bin_path: str) -> bool:
    """Return True if ``bin_path`` looks like an Antigravity CLI binary."""
    base = os.path.basename(str(bin_path or "").strip()).lower()
    if not base:
        return False
    stem = os.path.splitext(base)[0]
    return stem in ("agy", "agy-pinned", "antigravity") or "antigravity" in stem or stem.startswith("agy")


def resolve_codebuddy_bin(*, env: Optional[Mapping[str, str]] = None) -> str:
    """Locate the CodeBuddy / WorkBuddy Code CLI binary."""
    src = snapshot_env() if env is None else env
    for key in ("CODEBUDDY_BIN", "WORKBUDDY_BIN", "AGY_BIN"):
        raw = str(src.get(key) or "").strip()
        if not raw:
            continue
        if key == "AGY_BIN" and not is_codebuddy_bin_path(raw):
            continue
        expanded = os.path.expanduser(raw)
        if os.path.isfile(expanded):
            return os.path.abspath(expanded)
        found = shutil.which(expanded)
        if found:
            return found
        if key != "AGY_BIN":
            return expanded
    names = ("codebuddy.cmd", "codebuddy", "cbc.cmd", "cbc", "codebuddy-code.cmd", "codebuddy-code") if os.name == "nt" else ("codebuddy", "cbc", "codebuddy-code")
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "")
        local_app = os.environ.get("LOCALAPPDATA", "")
        for cand in (
            os.path.join(appdata, "npm", "codebuddy.cmd") if appdata else "",
            os.path.join(local_app, "codebuddy", "codebuddy.exe") if local_app else "",
        ):
            if cand and os.path.isfile(cand):
                return cand
    return "codebuddy.cmd" if os.name == "nt" else "codebuddy"


def resolve_backend(
    *,
    bin_path: str = "",
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Return active ACP backend: ``'agy'`` (default) or ``'codebuddy'``.

    Priority:
    1. Explicit ``bin_path`` when ``env`` is omitted (e.g. direct ``ACPClient(agy_bin=...)`` calls)
    2. Explicit ``BOT_BACKEND`` env (``codebuddy`` / ``workbuddy`` / ``agy`` / ``antigravity`` / ``auto``)
    3. Explicit ``bin_path`` hint (``codebuddy`` / ``cbc`` vs ``agy`` / fake test harness)
    4. Explicit ``CODEBUDDY_BIN`` / ``WORKBUDDY_BIN`` or ``AGY_BIN`` in env
    5. When ``BOT_BACKEND=auto``: auto-detect installed CLI (prefers ``agy``, falls back to ``codebuddy``)
    6. Default: ``'agy'`` (preserves upstream Antigravity behavior)
    """
    if bin_path and env is None:
        if is_codebuddy_bin_path(bin_path):
            return "codebuddy"
        if is_agy_bin_path(bin_path):
            return "agy"
        return "agy"

    src = snapshot_env() if env is None else env
    raw_be = str(src.get("BOT_BACKEND") or "").strip().lower()
    if raw_be in ("codebuddy", "workbuddy", "cb", "wb"):
        return "codebuddy"
    if raw_be in ("agy", "antigravity", "gemini"):
        return "agy"

    if bin_path:
        if is_codebuddy_bin_path(bin_path):
            return "codebuddy"
        if is_agy_bin_path(bin_path):
            return "agy"
        # Non-codebuddy explicit test binary (e.g. python fake_acp.py) defaults to agy contract
        return "agy"

    if str(src.get("CODEBUDDY_BIN") or src.get("WORKBUDDY_BIN") or "").strip():
        return "codebuddy"
    raw_agy = str(src.get("AGY_BIN") or "").strip()
    if raw_agy:
        return "codebuddy" if is_codebuddy_bin_path(raw_agy) else "agy"

    if raw_be == "auto":
        if shutil.which("agy"):
            return "agy"
        for name in ("codebuddy", "cbc", "codebuddy-code"):
            if shutil.which(name):
                return "codebuddy"
    return "agy"


def is_codebuddy_backend(*, bin_path: str = "", env: Optional[Mapping[str, str]] = None) -> bool:
    return resolve_backend(bin_path=bin_path, env=env) == "codebuddy"


def default_memory_model(*, env: Optional[Mapping[str, str]] = None) -> str:
    return "hy4flash-free" if is_codebuddy_backend(env=env) else "gemini-4-neon"


def default_chat_model(*, env: Optional[Mapping[str, str]] = None) -> str:
    return "hy4flash-free" if is_codebuddy_backend(env=env) else ""


def resolve_agy_bin(*, env: Optional[Mapping[str, str]] = None) -> str:
    src = snapshot_env() if env is None else env
    if resolve_backend(env=src) == "codebuddy":
        return resolve_codebuddy_bin(env=src)
    raw = str(src.get("AGY_BIN") or "").strip()
    if raw:
        expanded = os.path.expanduser(raw)
        if os.path.isfile(expanded):
            return os.path.abspath(expanded)
        found = shutil.which(expanded)
        if found:
            return found
        return expanded
    found = shutil.which("agy")
    return found or "agy"


def inject_codebuddy_env(dst: Dict[str, str], *, env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Pass through CodeBuddy/WorkBuddy auth & proxy vars to a CodeBuddy ACP child process."""
    src = snapshot_env() if env is None else env
    for key in _CODEBUDDY_PASSTHROUGH_ENV_KEYS:
        val = src.get(key)
        if val is None or not str(val).strip():
            val = os.environ.get(key)
        if val is not None and str(val).strip():
            dst[key] = str(val).strip()
    return dst


def resolve_bot_agy_home(*, env: Optional[Mapping[str, str]] = None) -> str:
    src = snapshot_env() if env is None else env
    raw = str(src.get("BOT_AGY_HOME") or "").strip()
    if not raw:
        return ""
    default_chat = os.path.abspath(os.path.expanduser("~/.gemini-hajimi"))
    if any(c in raw for c in ("\r", "\n", "\x00")):
        return default_chat
    cand = os.path.abspath(os.path.expanduser(raw))
    if _is_unsafe_gemini_dir(cand):
        return default_chat
    return cand


def _norm_real_path(path: str) -> str:
    rp = os.path.normcase(os.path.realpath(os.path.abspath(os.path.expanduser(path))))
    if sys.platform == "darwin":
        rp = rp.lower()
    return rp


def _gemini_dirs_overlap(path_a: str, path_b: str) -> bool:
    """Return True if ``path_a`` and ``path_b`` resolve to the same path or nest under one another."""
    if not path_a or not path_b:
        return False
    ra = _norm_real_path(path_a)
    rb = _norm_real_path(path_b)
    if ra == rb:
        return True
    try:
        return os.path.commonpath([ra, rb]) in (ra, rb)
    except ValueError:
        return False


def _is_unsafe_gemini_dir(path: str, *, project_dir: str = PROJECT_DIR) -> bool:
    """Return True if ``path`` resolves to ``~/.gemini``, inside ``<project_dir>/data/``, dangerous root, or has control chars."""
    if not path or any(c in path for c in ("\r", "\n", "\x00")):
        return True
    abs_p = os.path.abspath(path)
    real_p = _norm_real_path(abs_p)
    root_abs = _norm_real_path(os.sep)
    home_abs = os.path.abspath(os.path.expanduser("~"))
    home_real = _norm_real_path(home_abs)
    proj_abs = os.path.abspath(project_dir)
    proj_real = _norm_real_path(proj_abs)
    default_gemini_abs = os.path.abspath(os.path.expanduser("~/.gemini"))
    default_gemini_real = _norm_real_path(default_gemini_abs)
    data_abs = os.path.abspath(os.path.join(project_dir, "data"))
    data_real = _norm_real_path(data_abs)

    exact_forbidden = (root_abs, home_abs, home_real, proj_abs, proj_real)
    subtree_forbidden = (default_gemini_abs, default_gemini_real, data_abs, data_real)
    for cand in (abs_p, real_p):
        cand_norm = _norm_real_path(cand)
        if cand in exact_forbidden or cand_norm in exact_forbidden:
            return True
        for forbidden in subtree_forbidden:
            forb_norm = _norm_real_path(forbidden)
            if cand == forbidden or cand_norm == forb_norm:
                return True
            try:
                if os.path.commonpath([cand_norm, forb_norm]) == forb_norm:
                    return True
            except ValueError:
                pass
    return False


def _gemini_env_source(env: Optional[Mapping[str, str]] = None) -> Mapping[str, str]:
    if env is not None:
        return env
    return snapshot_env()


def resolve_chat_gemini_dir(env: Optional[Mapping[str, str]] = None) -> str:
    """Return isolated non-privileged chat ``--gemini-dir`` (never ``~/.gemini`` or ``<project>/data/``)."""
    src = _gemini_env_source(env)
    default_chat = os.path.abspath(os.path.expanduser("~/.gemini-hajimi"))
    raw = str(src.get("BOT_AGY_HOME") or "").strip()
    if raw and not any(c in raw for c in ("\r", "\n", "\x00")):
        cand = os.path.abspath(os.path.expanduser(raw))
        if not _is_unsafe_gemini_dir(cand):
            return cand
    return default_chat


def resolve_admin_gemini_dir(env: Optional[Mapping[str, str]] = None) -> str:
    """Return isolated privileged admin ``--gemini-dir`` (distinct and non-overlapping with chat dir,
    never ``~/.gemini`` or ``<project>/data/``)."""
    src = _gemini_env_source(env)
    chat_dir = resolve_chat_gemini_dir(env=src)
    default_admin = os.path.abspath(os.path.expanduser("~/.gemini-hajimi-admin"))
    isolated_admin = os.path.abspath(os.path.expanduser("~/.gemini-hajimi-admin-isolated"))

    def _is_valid_admin(cand: str) -> bool:
        return bool(cand) and (not _is_unsafe_gemini_dir(cand)) and (not _gemini_dirs_overlap(cand, chat_dir))

    raw_admin = str(src.get("BOT_AGY_ADMIN_HOME") or "").strip()
    if raw_admin and not any(c in raw_admin for c in ("\r", "\n", "\x00")):
        cand = os.path.abspath(os.path.expanduser(raw_admin))
        if _is_valid_admin(cand):
            return cand
        if _is_valid_admin(default_admin):
            return default_admin
        if _is_valid_admin(isolated_admin):
            return isolated_admin

    raw_chat = str(src.get("BOT_AGY_HOME") or "").strip()
    if raw_chat and not any(c in raw_chat for c in ("\r", "\n", "\x00")):
        cand_derived = f"{chat_dir}-admin"
        if _is_valid_admin(cand_derived):
            return cand_derived

    if _is_valid_admin(default_admin):
        return default_admin
    if _is_valid_admin(isolated_admin):
        return isolated_admin
    return f"{chat_dir}-admin"


def sanitize_chat_gemini_dir(cand: str, *, env: Optional[Mapping[str, str]] = None) -> str:
    """Validate an explicit chat ``--gemini-dir`` candidate, falling back safely if unsafe."""
    raw = str(cand or "").strip()
    if raw and not any(c in raw for c in ("\r", "\n", "\x00")):
        cand_abs = os.path.abspath(os.path.expanduser(raw))
        if not _is_unsafe_gemini_dir(cand_abs):
            return cand_abs
    return resolve_chat_gemini_dir(env=env)


def ensure_distinct_admin_gemini_dir(admin_cand: str, chat_dir: str) -> str:
    """Ensure ``admin_cand`` is safe (never ``~/.gemini`` / ``<project>/data``) and never aliases or nests with ``chat_dir``."""
    chat_abs = sanitize_chat_gemini_dir(chat_dir) if chat_dir else resolve_chat_gemini_dir()
    if admin_cand and not any(c in admin_cand for c in ("\r", "\n", "\x00")):
        cand_abs = os.path.abspath(os.path.expanduser(admin_cand))
        if not _is_unsafe_gemini_dir(cand_abs) and not _gemini_dirs_overlap(cand_abs, chat_abs):
            return cand_abs
    derived = f"{chat_abs}-admin"
    if not _is_unsafe_gemini_dir(derived) and not _gemini_dirs_overlap(derived, chat_abs):
        return derived
    default_admin = os.path.abspath(os.path.expanduser("~/.gemini-hajimi-admin"))
    if not _is_unsafe_gemini_dir(default_admin) and not _gemini_dirs_overlap(default_admin, chat_abs):
        return default_admin
    return os.path.abspath(os.path.expanduser("~/.gemini-hajimi-admin-isolated"))


def agy_home_args(*, env: Optional[Mapping[str, str]] = None) -> list[str]:
    home = resolve_bot_agy_home(env=env)
    return ["--gemini-dir", home] if home else []


def build_privileged_acp_env(
    extra: Optional[Dict[str, str]] = None,
    *,
    keep_home: bool = True,
) -> Dict[str, str]:
    """Build an environment for privileged admin ACP processes with dangerous keys and bot secrets stripped."""
    bot_env_secret_keys = {
        str(k).strip().upper()
        for k in parse_file().keys()
        if any(sub in str(k).strip().upper() for sub in _BOT_ENV_SECRET_SUBSTRS)
    }
    out: Dict[str, str] = {}
    for k, v in os.environ.items():
        ku = str(k).strip().upper()
        if is_dangerous_env_key(ku):
            continue
        if (
            ku in _PRIVILEGED_ACP_STRIP_KEYS
            or ku in bot_env_secret_keys
            or _PRIVILEGED_SECRET_KEY_RE.search(ku)
        ):
            continue
        if not keep_home and ku in _HOME_ENV_KEYS:
            continue
        out[k] = v
    if extra:
        for k, v in extra.items():
            if v is not None and not is_dangerous_env_key(str(k)):
                out[str(k)] = str(v)
    return out


def build_scrubbed_env(*, extra: Optional[Mapping[str, str]] = None, keep_home: bool = True) -> Dict[str, str]:
    """Build a minimal secret-free environment for untrusted child processes (media_helper, plugin_host, sandbox)."""
    keep_keys = {
        "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "TEMP", "TMP",
        "SYSTEMROOT", "COMSPEC", "WINDIR", "PATHEXT", "PYTHONUTF8", "PYTHONIOENCODING",
    }
    if keep_home:
        keep_keys.update(_HOME_ENV_KEYS)
    out: Dict[str, str] = {}
    for k, v in os.environ.items():
        if k.upper() in keep_keys and not any(s in k.upper() for s in _SECRET_SUBSTRS):
            out[k] = v
    out["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        for k, v in extra.items():
            if v is not None:
                out[str(k)] = str(v)
    return out

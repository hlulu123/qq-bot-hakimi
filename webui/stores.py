"""File-backed stores for QQ Bot「哈基米」Web UI (Python 3.9 stdlib only).

Covers:
- Config store (`bot.env`, `config.toml`, consistency checks, atomic backups, sync)
- Persona store (`workspace/GEMINI.md`, `chat-sandbox/GEMINI.md`, `docs/CHARACTER_CARD.md`, backups & unified diffs)
- User memory store (`data/memory.db` SQLite WAL + FTS5 v2 engine, metadata-preserving edits, sensitive-content guard, prompt previews, group memory, conflicts, recall traces, maintenance)
- Repeat-chain tester (reads live `bot.env` settings & applies `repeat_chain.py` rules)
- Workspace & backup read-only file browser (realpath-confined)
"""

import base64
import contextlib
import copy
import datetime
import difflib
import hashlib
import inspect
import ipaddress
import json
import math
import os
import re
import shutil
import socket
import sys
import threading
import time
import unicodedata
import urllib.parse
from typing import Any, Dict, Tuple

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import bot_env  # noqa: E402,F401
from bot_core import sandbox_sync as _sandbox_sync  # noqa: E402
import bot_permissions  # noqa: E402
import bot_plugins  # noqa: E402
from file_lock import file_lock  # noqa: E402
import repeat_chain  # noqa: E402
import user_memory  # noqa: E402

try:
    import sticker_library  # noqa: E402
except Exception:
    sticker_library = None

from .config_schema import (  # noqa: E402,F401
    ARCH_SYNC_ENV_KEYS,
    BUILTIN_PRESETS,
    CONFIG_SCHEMA,
    DEPRECATED_ENV_KEYS,
    ForbiddenError,
    HOT_RELOAD_ENV_KEYS,
    INTERNAL_RUNTIME_ENV_KEYS,
    NotFoundError,
    PROCESS_ONLY_ENV_DOCS,
    SensitiveMemoryError,
    StoreError,
    _BUILTIN_PRESET_IDS,
    _CHAT_MODEL_OPTIONS,
    _ENV_DEFAULTS,
    _MEMORY_MODEL_OPTIONS,
    _READONLY_ENV_KEYS,
    _SCHEMA_BY_KEY,
    _THOUGHT_OPTIONS,
    _WORKBENCH_TOML_SPEC,
)

BOT_ENV_PATH = (
    os.path.abspath(os.path.expanduser(os.environ.get("BOT_ENV_FILE", "").strip()))
    if os.environ.get("BOT_ENV_FILE", "").strip()
    else os.path.join(PROJECT_DIR, "bot.env")
)
CONFIG_TOML_PATH = os.path.join(PROJECT_DIR, "config.toml")
WORKSPACE_DIR = os.path.join(PROJECT_DIR, "workspace")
SANDBOX_DIR = os.path.join(PROJECT_DIR, "chat-sandbox")
DOCS_DIR = os.path.join(PROJECT_DIR, "docs")
BACKUP_DIR = os.path.join(PROJECT_DIR, "backup")
DATA_DIR = os.path.join(PROJECT_DIR, "data")

GEMINI_PATH = os.path.join(WORKSPACE_DIR, "GEMINI.md")
SANDBOX_GEMINI_PATH = os.path.join(SANDBOX_DIR, "GEMINI.md")
CHARACTER_CARD_PATH = os.path.join(DOCS_DIR, "CHARACTER_CARD.md")
WEBUI_PRESETS_PATH = os.path.join(DATA_DIR, "webui_presets.json")
_DEFAULT_NAPCAT_CONFIG_DIR = (
    os.environ.get("NAPCAT_CONFIG_DIR", "").strip()
    or os.path.join(PROJECT_DIR, "napcat", "config")
)
NAPCAT_WEBUI_CONFIG_PATH = os.path.join(os.path.expanduser(_DEFAULT_NAPCAT_CONFIG_DIR), "webui.json")

MAX_PREVIEW_BYTES = 200 * 1024  # 200 KB

_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_PRESET_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")
_SECRET_KEY_RE = re.compile(r"(?:^|_)(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL)(?:$|_)", re.IGNORECASE)
_ASCII_INT_RE = re.compile(r"^-?[0-9]+$")
_ASCII_UINT_RE = re.compile(r"^[0-9]+$")
_presets_lock = threading.RLock()
_config_tx_lock = threading.RLock()
_persona_tx_lock = threading.RLock()
_held_locks_tls = threading.local()

_PREVIEWABLE_EXTS = {
    ".md", ".txt", ".py", ".json", ".toml", ".env", ".sh", ".command",
    ".bat", ".cmd", ".ps1",
    ".yml", ".yaml", ".log", ".patch", ".js", ".css", ".html", ".svg",
    ".csv", ".ini", ".cfg",
}

_IGNORED_BROWSER_NAMES = {
    ".ds_store", "thumbs.db", "desktop.ini",
    "__pycache__", ".git", "node_modules", ".cc-connect",
}

_SECRET_CORE_PAT = (
    r"(?:token|secret|password|passwd|api[_-]?key|access[_-]?key|private[_-]?key|secret[_-]?key|auth[_-]?key|credential)"
)
_SECRET_SUFFIX_PAT = r"(?:[_-][A-Za-z0-9_-]+)?"
_SECRET_FIELD_NAME_PAT = r"[A-Za-z0-9_.-]*" + _SECRET_CORE_PAT + _SECRET_SUFFIX_PAT
_TOML_SECRET_KEY_PAT = (
    r"""[A-Za-z0-9_."'-]*""" + _SECRET_CORE_PAT + _SECRET_SUFFIX_PAT + r"""["']?"""
)
_REDACT_ENV_RE = re.compile(
    r"^(\s*(?:export\s+|\$env:)?[A-Za-z0-9_]*" + _SECRET_CORE_PAT + r"(?:_[A-Za-z0-9_]*)?\s*=\s*)(.+)$",
    re.IGNORECASE,
)
_REDACT_TOML_DQ_RE = re.compile(
    r'^(\s*' + _TOML_SECRET_KEY_PAT + r'\s*=\s*")((?:\\.|[^"\\])*)(".*)$',
    re.IGNORECASE,
)
_REDACT_TOML_SQ_RE = re.compile(
    r"^(\s*" + _TOML_SECRET_KEY_PAT + r"\s*=\s*')([^']*)('.*)$",
    re.IGNORECASE,
)
_REDACT_TOML_INLINE_DQ_RE = re.compile(
    r'((?:^|[{,\s])' + _TOML_SECRET_KEY_PAT + r'\s*=\s*")((?:\\.|[^"\\])+)(")',
    re.IGNORECASE,
)
_REDACT_TOML_INLINE_SQ_RE = re.compile(
    r"((?:^|[{,\s])" + _TOML_SECRET_KEY_PAT + r"\s*=\s*')([^']+)(')",
    re.IGNORECASE,
)
_REDACT_TOML_TDQ_RE = re.compile(
    r'((?:^|[{,\s])' + _TOML_SECRET_KEY_PAT + r'\s*=\s*""")([\s\S]*?)("""|\Z)',
    re.IGNORECASE | re.MULTILINE,
)
_REDACT_TOML_TSQ_RE = re.compile(
    r"((?:^|[{,\s])" + _TOML_SECRET_KEY_PAT + r"\s*=\s*''')([\s\S]*?)('''|\Z)",
    re.IGNORECASE | re.MULTILINE,
)
_REDACT_JSON_KV_RE = re.compile(
    r'("' + _SECRET_FIELD_NAME_PAT + r'"\s*:\s*")((?:\\.|[^"\\])+)(")',
    re.IGNORECASE,
)
_REDACT_YAML_KV_RE = re.compile(
    r'^(\s*' + _SECRET_FIELD_NAME_PAT + r'\s*:\s*)(["\']?)([^\r\n#]+?)(\2\s*(?:#.*)?)$',
    re.IGNORECASE,
)
_REDACT_BEARER_RE = re.compile(
    r'(\bAuthorization["\']?\s*[:=]\s*["\']?Bearer\s+)([^\s"\',;\]\}]+)',
    re.IGNORECASE,
)
_REDACT_BARE_BEARER_RE = re.compile(
    r'(\bBearer\s+)([A-Za-z0-9._~+/=-]{6,})',
)
_REDACT_URL_USERINFO_RE = re.compile(
    r'(\b[A-Za-z][A-Za-z0-9+.-]{1,15}://)([^\s/"\'<>@]+)@',
)
_REDACT_QUERY_SECRET_RE = re.compile(
    r"([?&](?:access_token|token|api_key|secret|password|credential|code)=)([^&\s\"'#]+)",
    re.IGNORECASE,
)
_LOG_SECRET_KEY_PAT = (
    r'(?:"' + _SECRET_FIELD_NAME_PAT + r'"'
    r"|'" + _SECRET_FIELD_NAME_PAT + r"'"
    r'|\b' + _SECRET_FIELD_NAME_PAT + r'\b)'
)
_REDACT_LOG_KV_RE = re.compile(
    r'(' + _LOG_SECRET_KEY_PAT + r'\s*[=:]\s*)(?:"((?:\\.|[^"\\])+)"|\'([^\']+)\'|([^\s,&;\'"\}\]]+))',
    re.IGNORECASE,
)

_LOOPBACK_HOST_SET = frozenset({"127.0.0.1", "localhost", "::1"})
_METADATA_HOST_SET = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata.tencentyun.com",
    "metadata",
    "instance-data",
    "instance-data.ec2.internal",
    "169.254.169.254",
    "169.254.170.2",
    "100.100.100.200",
    "fd00:ec2::254",
})
_FULLWIDTH_HOST_DOTS = frozenset({"\u3002", "\uff0e", "\uff61", "\ufe52"})
_DISALLOWED_HOST_UNICODE_CATS = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp", "Zs"})


# ---------------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------------

_is_ascii_digits = bot_env.is_ascii_digits


def _ensure_dir_mode(path, mode=0o700):
    os.makedirs(path, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _ensure_file_mode(path, mode=0o600):
    if os.name != "nt":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


@contextlib.contextmanager
def _file_tx_lock(rlock, lock_path, exclusive=True, timeout=10.0):
    """Thread-reentrant + cross-process file lock for atomic read-modify-write transactions."""
    abs_lp = os.path.abspath(lock_path)
    held = getattr(_held_locks_tls, "paths", None)
    if held is None:
        held = set()
        _held_locks_tls.paths = held
    with rlock:
        if abs_lp in held:
            yield
            return
        parent = os.path.dirname(abs_lp)
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            with file_lock(abs_lp, exclusive=exclusive, timeout=timeout):
                held.add(abs_lp)
                try:
                    yield
                finally:
                    held.discard(abs_lp)
        except TimeoutError:
            raise StoreError("配置文件正被其他进程修改，等待锁超时，请稍后重试", status_code=409)


def _ts_tag():
    return time.strftime("%Y%m%d-%H%M%S")


def _mtime_iso(path):
    try:
        ts = os.path.getmtime(path)
        return datetime.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
    except OSError:
        return ""


def _sha256_text(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _mask_secret(value):
    s = str(value or "").strip()
    if not s:
        return ""
    if len(s) <= 12:
        return "••••••••"
    return f"{s[:2]}••••{s[-2:]}"


def _is_masked_placeholder(val):
    s = str(val or "").strip()
    if not s:
        return False
    if "••••" in s or "****" in s:
        return True
    if set(s) <= {"•", "*", "●"}:
        return True
    return s in ("[REDACTED]", "<redacted>")


def redact_log_secrets(text):
    """Scrub tokens, Bearer headers, query secrets, and key-value secrets from log text."""
    if not text:
        return ""
    s = str(text)

    def _repl_bearer(m):
        return f"{m.group(1)}••••••••"

    def _repl_query(m):
        return f"{m.group(1)}••••••••"

    def _repl_kv(m):
        prefix = m.group(1)
        dq, sq, bare = m.group(2), m.group(3), m.group(4)
        val = dq if dq is not None else (sq if sq is not None else bare)
        if not val or _is_masked_placeholder(val):
            return m.group(0)
        if bare is not None and bare.lower() in ("true", "false", "null", "none"):
            return m.group(0)
        masked = _mask_secret(val)
        if dq is not None:
            return f'{prefix}"{masked}"'
        if sq is not None:
            return f"{prefix}'{masked}'"
        return f"{prefix}{masked}"

    def _repl_userinfo(m):
        scheme = m.group(1)
        userinfo = m.group(2)
        if ":" in userinfo:
            user_part, _sep, pass_part = userinfo.partition(":")
            if pass_part:
                if _is_masked_placeholder(pass_part):
                    return m.group(0)
                return f"{scheme}{user_part}:••••••••@"
            if not user_part or _is_masked_placeholder(user_part):
                return m.group(0)
            return f"{scheme}••••••••@"
        if _is_masked_placeholder(userinfo):
            return m.group(0)
        return f"{scheme}••••••••@"

    s = _REDACT_URL_USERINFO_RE.sub(_repl_userinfo, s)
    s = _REDACT_BEARER_RE.sub(_repl_bearer, s)
    s = _REDACT_BARE_BEARER_RE.sub(_repl_bearer, s)
    s = _REDACT_QUERY_SECRET_RE.sub(_repl_query, s)
    s = _REDACT_JSON_KV_RE.sub(
        lambda m: m.group(0) if _is_masked_placeholder(m.group(2)) else f"{m.group(1)}{_mask_secret(m.group(2))}{m.group(3)}",
        s,
    )
    s = _REDACT_LOG_KV_RE.sub(_repl_kv, s)
    return s


def _normalize_ascii_host(host):
    """Validate and IDNA-normalize a hostname to canonical lowercase ASCII.

    Rejects fullwidth/ideographic dots, non-ASCII digits, halfwidth/fullwidth ASCII forms,
    control/format/whitespace Unicode characters, and invalid IDNA labels.
    """
    h = str(host or "").strip().strip("[]").lower()
    if not h:
        return None
    if not h.isascii():
        for ch in h:
            if ch in _FULLWIDTH_HOST_DOTS:
                return None
            if not ch.isascii():
                if ch.isdigit() or ("\uff01" <= ch <= "\uff5e"):
                    return None
                if unicodedata.category(ch) in _DISALLOWED_HOST_UNICODE_CATS:
                    return None
        try:
            h = h.encode("idna").decode("ascii").lower()
        except (UnicodeError, ValueError):
            return None
    if ".." in h or h.startswith("."):
        return None
    h = h.rstrip(".")
    if not h or not h.isascii():
        return None
    if any(ord(c) <= 32 or ord(c) == 127 for c in h):
        return None
    return h


def _parse_url_host_and_port(netloc):
    """Parse URL netloc into (host_lower, port_or_None) with strict ASCII port validation."""
    nl = str(netloc or "").strip()
    if not nl or any(ch in nl for ch in ("@", " ", "\t", "\r", "\n", "\\", "/", "?", "#")):
        return None, None
    if nl.startswith("["):
        end = nl.find("]")
        if end == -1:
            return None, None
        host = nl[1:end].strip().lower()
        rest = nl[end + 1:]
        if not host:
            return None, None
        if not rest:
            return host, None
        if not rest.startswith(":"):
            return None, None
        port_s = rest[1:]
        if not (port_s.isascii() and _ASCII_UINT_RE.match(port_s)):
            return None, None
        port = int(port_s)
        return (host, port) if 1 <= port <= 65535 else (None, None)
    if ":" in nl:
        host, port_s = nl.rsplit(":", 1)
        if not host or ":" in host or not (port_s.isascii() and _ASCII_UINT_RE.match(port_s)):
            return None, None
        port = int(port_s)
        return (host.lower(), port) if 1 <= port <= 65535 else (None, None)
    return nl.lower(), None


def validate_loopback_url(raw_url, allowed_schemes=("http", "https"), label="URL"):
    """Validate that `raw_url` uses an allowed scheme, strictly loopback host, valid ASCII port, no userinfo/query/fragment."""
    s = str(raw_url or "").strip()
    if not s:
        raise StoreError(f"{label} 不能为空", status_code=400)
    if any(ch in s for ch in ("\r", "\n", "\x00", " ", "\t")):
        raise StoreError(f"{label} 包含非法空白或控制字符", status_code=400)
    if "?" in s or "#" in s:
        raise StoreError(f"{label} 不允许包含查询参数或锚点（query/fragment）", status_code=400)
    try:
        parsed = urllib.parse.urlsplit(s)
    except ValueError:
        raise StoreError(f"{label} 格式无效", status_code=400)
    scheme = (parsed.scheme or "").lower()
    if scheme not in allowed_schemes:
        allowed_desc = "/".join(allowed_schemes)
        raise StoreError(f"{label} 仅允许 {allowed_desc} 协议", status_code=400)
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise StoreError(f"{label} 不允许包含认证信息（userinfo）", status_code=400)
    if parsed.query or parsed.fragment:
        raise StoreError(f"{label} 不允许包含查询参数或锚点", status_code=400)
    host, port = _parse_url_host_and_port(parsed.netloc)
    if not host or host not in _LOOPBACK_HOST_SET:
        raise StoreError(
            f"{label} 仅允许指向本机回环地址（127.0.0.1 / localhost / [::1]）",
            status_code=400,
        )
    if ":" in parsed.netloc and not parsed.netloc.startswith("[") and port is None:
        raise StoreError(f"{label} 端口无效（需为 1~65535 纯数字）", status_code=400)
    return s


_EMBED_IPV4_THIS_NET = ipaddress.ip_network("0.0.0.0/8")
_EMBED_IPV4_ALIBABA_META_IP = ipaddress.IPv4Address("100.100.100.200")
_EMBED_IPV6_AWS_META_NET = ipaddress.ip_network("fd00:ec2::254/128")
_EMBED_IPV6_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")
_EMBED_IPV6_NAT64_LOCAL_NET = ipaddress.ip_network("64:ff9b:1::/48")
_EMBED_IPV6_V4_COMPAT_NET = ipaddress.ip_network("::/96")
_EMBED_IPV6_V4_TRANSLATED_NET = ipaddress.ip_network("::ffff:0:0:0/96")


def _is_blocked_embed_ip(ip_obj):
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None and _is_blocked_embed_ip(ip_obj.ipv4_mapped):
            return True
        if ip_obj.sixtofour is not None and _is_blocked_embed_ip(ip_obj.sixtofour):
            return True
        if ip_obj.teredo is not None:
            srv_ip, cli_ip = ip_obj.teredo
            if _is_blocked_embed_ip(srv_ip) or _is_blocked_embed_ip(cli_ip):
                return True
        if ip_obj in _EMBED_IPV6_NAT64_LOCAL_NET:
            return True
        if ip_obj in _EMBED_IPV6_NAT64_NET or ip_obj in _EMBED_IPV6_V4_TRANSLATED_NET:
            if _is_blocked_embed_ip(ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)):
                return True
        if ip_obj in _EMBED_IPV6_V4_COMPAT_NET and not ip_obj.is_loopback and not ip_obj.is_unspecified:
            if _is_blocked_embed_ip(ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)):
                return True
        if ip_obj in _EMBED_IPV6_AWS_META_NET:
            return True
    if isinstance(ip_obj, ipaddress.IPv4Address):
        if ip_obj == _EMBED_IPV4_ALIBABA_META_IP or ip_obj in _EMBED_IPV4_THIS_NET:
            return True
    if ip_obj.is_link_local or ip_obj.is_unspecified or ip_obj.is_multicast:
        return True
    return False


def _validate_embed_url(raw_url, label="MEMORY_EMBED_URL"):
    """Validate optional external HTTP(S) model URL: http(s), valid host, no userinfo, no link-local/cloud metadata."""
    s = str(raw_url or "").strip()
    if not s:
        return ""
    if any(ch in s for ch in ("\r", "\n", "\x00", " ", "\t")):
        raise StoreError(f"{label} 包含非法空白或控制字符", status_code=400)
    try:
        parsed = urllib.parse.urlsplit(s)
    except ValueError:
        raise StoreError(f"{label} 格式无效", status_code=400)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise StoreError(f"{label} 仅允许 http 或 https 协议", status_code=400)
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise StoreError(f"{label} 不允许包含认证信息（userinfo）", status_code=400)
    host, _port = _parse_url_host_and_port(parsed.netloc)
    if not host:
        raise StoreError(f"{label} 缺少合法主机名或端口无效", status_code=400)
    if "%" in host:
        raise StoreError(f"{label} 不允许包含 IPv6 区域标识", status_code=400)
    host_clean = _normalize_ascii_host(host)
    if not host_clean:
        raise StoreError(f"{label} 主机名无效或包含非法非 ASCII 字符", status_code=400)
    if host_clean in _METADATA_HOST_SET or host_clean.endswith(".internal"):
        raise StoreError(f"{label} 禁止指向云元数据或内部保留地址", status_code=400)
    # Reject non-canonical IPv4 literals (octal 0177.0.0.1, decimal 2130706433, hex, short 127.1) (SYS-M5)
    if ":" not in host_clean:
        try:
            packed_v4 = socket.inet_aton(host_clean)
        except OSError:
            packed_v4 = None
        if packed_v4 is not None:
            canon_v4 = ipaddress.IPv4Address(packed_v4)
            if str(canon_v4) != host_clean:
                raise StoreError(
                    f"{label} 禁止使用非标准 IPv4 字面量（八进制/十六进制/十进制整数或省略写法）",
                    status_code=400,
                )
    try:
        ip_obj = ipaddress.ip_address(host_clean)
    except ValueError:
        if ":" in host_clean:
            raise StoreError(f"{label} 包含无效的 IPv6 地址字面量", status_code=400)
        ip_obj = None
    if ip_obj is not None and _is_blocked_embed_ip(ip_obj):
        raise StoreError(f"{label} 禁止指向链路本地、云元数据或未指定地址", status_code=400)
    return s


def _embed_url_origin(raw_url):
    s = str(raw_url or "").strip()
    if not s:
        return None
    try:
        parsed = urllib.parse.urlsplit(s)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    host, port = _parse_url_host_and_port(parsed.netloc)
    host_clean = _normalize_ascii_host(host) if host else None
    if not scheme or not host_clean:
        return None
    eff_port = port if port is not None else (443 if scheme in ("https", "wss") else 80)
    return (scheme, host_clean, eff_port)


def _is_secret_env_key(key):
    ks = str(key or "").strip()
    if not ks:
        return False
    if _SECRET_KEY_RE.search(ks):
        return True
    sitem = _SCHEMA_BY_KEY.get(ks)
    return bool(sitem and sitem.get("type") == "secret")


def _mask_secret_env(env):
    if not isinstance(env, dict):
        return {}
    return {
        k: (_mask_secret(v) if _is_secret_env_key(k) else v)
        for k, v in env.items()
    }


def _strip_secret_env(env):
    if not isinstance(env, dict):
        return {}
    return {
        k: v
        for k, v in env.items()
        if not _is_secret_env_key(k)
    }


def _posix_relpath(path, start):
    return os.path.relpath(path, start).replace(os.sep, "/").replace("\\", "/")


def _is_confined(target_path, allowed_root):
    try:
        root_real = os.path.normcase(os.path.realpath(allowed_root))
        target_real = os.path.normcase(os.path.realpath(target_path))
        return os.path.commonpath([root_real, target_real]) == root_real
    except (OSError, ValueError):
        return False


def _atomic_write_text(path, content, mode=None):
    bot_env.atomic_write_text(path, content, mode=mode)


def _norm_id_csv(raw):
    cleaned = re.sub(r'[\[\]"\'\s]', "", str(raw or ""))
    items = sorted({x for x in cleaned.split(",") if x})
    return ",".join(items)


def _split_csv(raw):
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


def _bool_flag(val, default=False):
    if val is None:
        return default
    return str(val).strip().lower() not in ("", "0", "false", "no", "off")


def _get_memory_db_path(env=None):
    raw = ""
    if isinstance(env, dict):
        raw = (env.get("MEMORY_DB_PATH") or "").strip()
    else:
        raw = (os.environ.get("MEMORY_DB_PATH") or "").strip()
        if not raw:
            env = parse_bot_env()
            raw = (env.get("MEMORY_DB_PATH") or "").strip() if isinstance(env, dict) else ""
    if not raw:
        raw = (user_memory.get_db_path() or "").strip()
    if not raw:
        return os.path.join(PROJECT_DIR, "data", "memory.db")
    if raw == ":memory:" or raw.startswith("file:"):
        return raw
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        return os.path.abspath(os.path.join(PROJECT_DIR, expanded))
    return expanded


def _env_with_defaults(env=None):
    base = dict(_ENV_DEFAULTS)
    if env is None:
        env = parse_bot_env()
    base.update(env)
    return base


# ---------------------------------------------------------------------------
# Config Store (bot.env & config.toml)
# ---------------------------------------------------------------------------

_parse_env_line_strict = bot_env._parse_line


def parse_bot_env(path=None):
    """Parse bot.env fresh from disk, preserving exact values without mutating os.environ."""
    return bot_env.parse_file(BOT_ENV_PATH if path is None else path)


def _format_env_value(value):
    s = str(value if value is not None else "")
    if "\n" in s or "\r" in s:
        raise StoreError("配置值不能包含换行符")
    try:
        return bot_env.format_env_value(s)
    except ValueError as exc:
        raise StoreError(str(exc))


# Delegate TOML scalar/comment/bracket parsing to shared bot_env implementation
_strip_toml_comment = bot_env._strip_toml_comment
_parse_toml_scalar = bot_env._parse_toml_scalar
_toml_bracket_delta = bot_env._toml_bracket_balance


def _extract_toml_section_header(line):
    """Extract normalized TOML section header (`[sec]` or `[[sec]]`), stripping trailing comments."""
    code = _strip_toml_comment(line).strip()
    if not code:
        return None
    if code.startswith("[[") and code.endswith("]]"):
        inner = code[2:-2].strip()
        if inner:
            return f"[[{inner}]]"
        return None
    if code.startswith("[") and code.endswith("]"):
        inner = code[1:-1].strip()
        if inner and not inner.startswith("["):
            return f"[{inner}]"
    return None


def parse_config_toml(path=None):
    """Parse key sections of config.toml fresh from disk via shared bot_env parser."""
    if path is None:
        path = CONFIG_TOML_PATH
    sections = bot_env.parse_config_toml(path)
    if not isinstance(sections, dict):
        sections = {}

    mgmt = sections.get("[management]", {})
    proj = sections.get("[[projects]]", {})
    admin_role = sections.get("[projects.users.roles.admin]", {})
    plat_opts = sections.get("[projects.platforms.options]", {})
    auto_comp = sections.get("[projects.auto_compress]", {})
    disp = sections.get("[display]", {})

    user_ids = admin_role.get("user_ids", [])
    if isinstance(user_ids, str):
        user_ids = _split_csv(user_ids)
    elif not isinstance(user_ids, list):
        user_ids = []

    return {
        "management": {
            "enabled": bool(mgmt.get("enabled", True)),
            "port": int(mgmt.get("port", 9820) or 9820),
            "token": str(mgmt.get("token", "") or ""),
        },
        "display": {
            "mode": str(disp.get("mode", "compact") or "compact"),
            "thinking_messages": bool(disp.get("thinking_messages", False)),
            "tool_messages": bool(disp.get("tool_messages", False)),
            "reply_footer": bool(disp.get("reply_footer", False)),
        },
        "auto_compress": {
            "enabled": bool(auto_comp.get("enabled", True)),
            "max_tokens": auto_comp.get("max_tokens", 120000),
            "min_gap_mins": auto_comp.get("min_gap_mins"),
            "hard_max_tokens": auto_comp.get("hard_max_tokens"),
            "hard_min_gap_mins": auto_comp.get("hard_min_gap_mins"),
        },
        "project": {
            "name": str(proj.get("name", "qq-gemini-acp") or "qq-gemini-acp"),
            "admin_from": str(proj.get("admin_from", "") or ""),
            "agent_session_idle_timeout_mins": proj.get("agent_session_idle_timeout_mins"),
            "reset_on_idle_mins": proj.get("reset_on_idle_mins"),
            "auto_compress_max_tokens": auto_comp.get("max_tokens"),
        },
        "admin_role_user_ids": [str(x) for x in user_ids],
        "platform_options": {
            "token": str(plat_opts.get("token", "") or ""),
            "ws_url": str(plat_opts.get("ws_url", "") or ""),
            "http_url": str(plat_opts.get("http_url", "") or ""),
            "allow_from": str(plat_opts.get("allow_from", "") or ""),
            "require_mention": plat_opts.get("require_mention"),
        },
    }


def read_workbench_toml(path=None):
    """Read the 9 workbench-controlled config.toml keys with safe typed defaults."""
    if path is None:
        path = CONFIG_TOML_PATH
    toml = parse_config_toml(path)
    plat = toml.get("platform_options") or {}
    proj = toml.get("project") or {}
    comp = toml.get("auto_compress") or {}
    disp = toml.get("display") or {}

    def _safe_int(val, default):
        try:
            if val is None or isinstance(val, bool):
                return default
            return int(val)
        except (ValueError, TypeError):
            return default

    return {
        "require_mention": bool(plat.get("require_mention")) if plat.get("require_mention") is not None else False,
        "agent_session_idle_timeout_mins": _safe_int(proj.get("agent_session_idle_timeout_mins"), 30),
        "reset_on_idle_mins": _safe_int(proj.get("reset_on_idle_mins"), 0),
        "auto_compress_enabled": bool(comp.get("enabled", True)),
        "auto_compress_max_tokens": _safe_int(comp.get("max_tokens"), 120000),
        "auto_compress_min_gap_mins": _safe_int(comp.get("min_gap_mins"), 15),
        "auto_compress_hard_max_tokens": _safe_int(comp.get("hard_max_tokens"), 0),
        "auto_compress_hard_min_gap_mins": _safe_int(comp.get("hard_min_gap_mins"), 3),
        "display_thinking_messages": bool(disp.get("thinking_messages", False)),
        "display_tool_messages": bool(disp.get("tool_messages", False)),
        "display_reply_footer": bool(disp.get("reply_footer", False)),
    }


def _make_config_backup_dir():
    _ensure_dir_mode(BACKUP_DIR, 0o700)
    base = f"webui-config-{_ts_tag()}"
    candidate = os.path.join(BACKUP_DIR, base)
    idx = 1
    while os.path.exists(candidate):
        candidate = os.path.join(BACKUP_DIR, f"{base}-{idx}")
        idx += 1
    _ensure_dir_mode(candidate, 0o700)
    return candidate


def _backup_file_once(src_path, backup_dir, dest_name):
    if not backup_dir or not os.path.isfile(src_path):
        return
    _ensure_dir_mode(BACKUP_DIR, 0o700)
    _ensure_dir_mode(backup_dir, 0o700)
    dst = os.path.join(backup_dir, dest_name)
    if not os.path.exists(dst):
        shutil.copy2(src_path, dst)
        _ensure_file_mode(dst, 0o600)


def check_config_consistency():
    """Validate bot.env essentials (plus legacy config.toml consistency when config.toml exists)."""
    env = parse_bot_env()
    has_toml = os.path.isfile(CONFIG_TOML_PATH)
    toml = parse_config_toml() if has_toml else {}

    bot_qq_id = (env.get("BOT_QQ_ID") or "").strip()
    want_admins = _norm_id_csv(env.get("ADMIN_QQ_IDS", ""))
    env_token = (env.get("NAPCAT_TOKEN") or "").strip()

    checks = []
    problems = []

    def _add(name, ok, detail, problem_msg=None):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            problems.append(problem_msg or detail)

    _add(
        "BOT_QQ_ID 非空",
        bool(bot_qq_id),
        f"当前值：{bot_qq_id}" if bot_qq_id else "bot.env 里 BOT_QQ_ID 为空",
        "bot.env 里 BOT_QQ_ID 为空",
    )
    _add(
        "ADMIN_QQ_IDS 非空",
        bool(want_admins),
        f"当前值：{want_admins}" if want_admins else "bot.env 里 ADMIN_QQ_IDS 为空",
        "bot.env 里 ADMIN_QQ_IDS 为空",
    )
    if has_toml:
        cfg_admin_from = _norm_id_csv((toml.get("project") or {}).get("admin_from", ""))
        cfg_admin_role = _norm_id_csv(",".join(toml.get("admin_role_user_ids") or []))
        cfg_token = ((toml.get("platform_options") or {}).get("token") or "").strip()
        _add(
            "admin_from 一致性",
            cfg_admin_from == want_admins and bool(want_admins),
            f"config.toml=[{cfg_admin_from}] vs bot.env=[{want_admins}]",
            f"config.toml admin_from=[{cfg_admin_from}] 与 bot.env ADMIN_QQ_IDS=[{want_admins}] 不一致",
        )
        _add(
            "roles.admin.user_ids 一致性",
            cfg_admin_role == want_admins and bool(want_admins),
            f"config.toml=[{cfg_admin_role}] vs bot.env=[{want_admins}]",
            f"config.toml users.roles.admin.user_ids=[{cfg_admin_role}] 与 bot.env ADMIN_QQ_IDS=[{want_admins}] 不一致",
        )
        _add(
            "NAPCAT_TOKEN 一致性",
            bool(env_token) and cfg_token == env_token,
            f"config.toml={_mask_secret(cfg_token) or '(空)'} vs bot.env={_mask_secret(env_token) or '(空)'}",
            "config.toml platforms.options.token 与 bot.env NAPCAT_TOKEN 不一致",
        )
    else:
        _add(
            "NAPCAT_TOKEN 非空",
            bool(env_token),
            f"当前值：{_mask_secret(env_token)}" if env_token else "bot.env 里 NAPCAT_TOKEN 为空",
            "bot.env 里 NAPCAT_TOKEN 为空",
        )

    return {
        "valid": len(problems) == 0,
        "problems": problems,
        "checks": checks,
    }


def _rewrite_local_ws_url_port(raw_ws_url, new_port):
    """Replace port in a local ws(s)://127.0.0.1|localhost|[::1] URL; return None for non-local URLs."""
    port_s = str(new_port or "").strip()
    if not _is_ascii_digits(port_s):
        return None
    port_num = int(port_s)
    if not (1 <= port_num <= 65535):
        return None
    cur = str(raw_ws_url or "").strip()
    if not cur:
        return f"ws://127.0.0.1:{port_num}"
    m = re.match(r"^(wss?://(?:127\.0\.0\.1|localhost|\[::1\])):(\d+)(/.*)?$", cur, re.IGNORECASE)
    if m:
        return f"{m.group(1)}:{port_num}{m.group(3) or ''}"
    m2 = re.match(r"^(wss?://(?:127\.0\.0\.1|localhost|\[::1\]))(/.*)?$", cur, re.IGNORECASE)
    if m2:
        return f"{m2.group(1)}:{port_num}{m2.group(2) or ''}"
    return None


def _rewrite_config_toml_fields(
    admin_ids_list=None,
    napcat_token=None,
    backup_dir=None,
    http_url=None,
    guard_listen_port=None,
):
    """Surgically update synced fields in config.toml (admin_from, user_ids, token, http_url, ws_url)."""
    if not os.path.isfile(CONFIG_TOML_PATH):
        raise NotFoundError("找不到 config.toml")

    with open(CONFIG_TOML_PATH, "r", encoding="utf-8") as f:
        lines = f.readlines()

    _backup_file_once(CONFIG_TOML_PATH, backup_dir, "config.toml")

    sync_admins = admin_ids_list is not None
    sync_token = napcat_token is not None
    http_url_clean = str(http_url or "").strip() if http_url is not None else ""
    sync_http_url = bool(http_url_clean)
    sync_ws_port = guard_listen_port is not None and _is_ascii_digits(str(guard_listen_port).strip())

    admin_csv = ",".join(admin_ids_list or [])
    admin_arr = "[" + ", ".join(json.dumps(x, ensure_ascii=False) for x in (admin_ids_list or [])) + "]"
    token_quoted = json.dumps(str(napcat_token or ""), ensure_ascii=False)
    admin_from_quoted = json.dumps(admin_csv, ensure_ascii=False)
    http_url_quoted = json.dumps(http_url_clean, ensure_ascii=False)

    current_sec = ""
    out_lines = []
    updated = {
        "admin_from": False,
        "user_ids": False,
        "token": False,
        "http_url": False,
        "ws_url": False,
    }

    i = 0
    n = len(lines)
    array_depth = 0
    while i < n:
        line = lines[i]
        if array_depth > 0:
            out_lines.append(line)
            array_depth = max(0, array_depth + _toml_bracket_delta(line))
            i += 1
            continue

        sec_hdr = _extract_toml_section_header(line)
        if sec_hdr is not None:
            current_sec = sec_hdr
            out_lines.append(line)
            i += 1
            continue

        if sync_admins and current_sec == "[[projects]]" and re.match(r"^\s*admin_from\s*=", line):
            out_lines.append(f"admin_from = {admin_from_quoted}\n")
            updated["admin_from"] = True
            i += 1
            continue
        if sync_admins and current_sec == "[projects.users.roles.admin]" and re.match(r"^\s*user_ids\s*=", line):
            rhs = line.split("=", 1)[1]
            drop_depth = _toml_bracket_delta(rhs)
            out_lines.append(f"user_ids = {admin_arr}\n")
            updated["user_ids"] = True
            i += 1
            while drop_depth > 0 and i < n:
                drop_depth += _toml_bracket_delta(lines[i])
                i += 1
            continue
        if sync_token and current_sec == "[projects.platforms.options]" and re.match(r"^\s*token\s*=", line):
            out_lines.append(f"token = {token_quoted}\n")
            updated["token"] = True
            i += 1
            continue
        if sync_http_url and current_sec == "[projects.platforms.options]" and re.match(r"^\s*http_url\s*=", line):
            out_lines.append(f"http_url = {http_url_quoted}\n")
            updated["http_url"] = True
            i += 1
            continue
        if sync_ws_port and current_sec == "[projects.platforms.options]" and re.match(r"^\s*ws_url\s*=", line):
            rhs = line.split("=", 1)[1]
            cur_ws_url = _parse_toml_scalar(rhs)
            new_ws_url = _rewrite_local_ws_url_port(cur_ws_url, guard_listen_port)
            if new_ws_url:
                out_lines.append(f"ws_url = {json.dumps(new_ws_url, ensure_ascii=False)}\n")
                updated["ws_url"] = True
            else:
                out_lines.append(line)
            i += 1
            continue

        out_lines.append(line)
        if "=" in _strip_toml_comment(line):
            array_depth = max(0, _toml_bracket_delta(line.split("=", 1)[1]))
        i += 1

    _atomic_write_text(CONFIG_TOML_PATH, "".join(out_lines), mode=0o600)
    return updated


def _coerce_workbench_toml_value(logical_key, raw_val):
    spec = _WORKBENCH_TOML_SPEC.get(logical_key)
    if not spec:
        raise StoreError(f"不支持的 config.toml 配置项：{logical_key}")

    if spec["type"] == "bool":
        if isinstance(raw_val, bool):
            return raw_val
        if isinstance(raw_val, int) and raw_val in (0, 1):
            return bool(raw_val)
        if isinstance(raw_val, str):
            low = raw_val.strip().lower()
            if low in ("true", "1", "yes", "on"):
                return True
            if low in ("false", "0", "no", "off"):
                return False
        raise StoreError(f"{spec['label']} 必须是布尔值")

    if spec["type"] == "int":
        if isinstance(raw_val, bool):
            raise StoreError(f"{spec['label']} 必须是整数")
        try:
            if isinstance(raw_val, float):
                if not raw_val.is_integer():
                    raise ValueError("not integer")
                num = int(raw_val)
            else:
                s = str(raw_val).strip()
                fnum = float(s)
                if not fnum.is_integer():
                    raise ValueError("not integer")
                num = int(fnum)
        except (ValueError, TypeError):
            raise StoreError(f"{spec['label']} 必须是整数")
        if "min" in spec and num < spec["min"]:
            raise StoreError(f"{spec['label']} 不能小于 {spec['min']}")
        if "max" in spec and num > spec["max"]:
            raise StoreError(f"{spec['label']} 不能大于 {spec['max']}")
        return num

    return str(raw_val)


def _validate_workbench_toml_updates(toml_updates, current_toml=None):
    if toml_updates is None:
        return {}, []
    if not isinstance(toml_updates, dict):
        raise StoreError("toml_updates 必须是键值对象")
    if current_toml is None:
        current_toml = read_workbench_toml()
    normalized = {}
    for raw_key, raw_val in toml_updates.items():
        key = str(raw_key or "").strip()
        if not key:
            continue
        normalized[key] = _coerce_workbench_toml_value(key, raw_val)
    changed = [k for k, v in normalized.items() if current_toml.get(k) != v]
    return normalized, changed


def _rewrite_workbench_toml_fields(updates_map, backup_dir=None, path=None):
    """Surgically update workbench-managed config.toml fields preserving comments & formatting."""
    if path is None:
        path = CONFIG_TOML_PATH
    if not updates_map:
        return []
    if not os.path.isfile(path):
        raise NotFoundError("找不到 config.toml")

    with open(path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    _backup_file_once(path, backup_dir, "config.toml")

    remaining_by_sec = {}
    for logical_key, val in updates_map.items():
        spec = _WORKBENCH_TOML_SPEC[logical_key]
        formatted = ("true" if val else "false") if spec["type"] == "bool" else str(int(val))
        remaining_by_sec.setdefault(spec["section"], {})[spec["key"]] = (logical_key, formatted)

    out_lines = []
    current_sec = ""
    last_content_idx = 0
    seen_sections = set()
    replaced_keys = []

    def _flush_missing_for_section(sec_name):
        nonlocal last_content_idx
        rem = remaining_by_sec.pop(sec_name, None)
        if not rem:
            return
        insert_lines = []
        for toml_key, (logical_key, formatted) in rem.items():
            insert_lines.append(f"{toml_key} = {formatted}\n")
            replaced_keys.append(logical_key)
        if insert_lines:
            if last_content_idx > 0 and not out_lines[last_content_idx - 1].endswith("\n"):
                out_lines[last_content_idx - 1] += "\n"
            out_lines[last_content_idx:last_content_idx] = insert_lines

    array_depth = 0
    for line in lines:
        if array_depth > 0:
            out_lines.append(line)
            array_depth = max(0, array_depth + _toml_bracket_delta(line))
            if line.strip() and not line.strip().startswith("#"):
                last_content_idx = len(out_lines)
            continue

        stripped = line.strip()
        sec_hdr = _extract_toml_section_header(line)
        if sec_hdr is not None:
            if current_sec:
                _flush_missing_for_section(current_sec)
            current_sec = sec_hdr
            seen_sections.add(current_sec)
            out_lines.append(line)
            last_content_idx = len(out_lines)
            continue

        sec_rem = remaining_by_sec.get(current_sec)
        matched_key = None
        if sec_rem and stripped and not stripped.startswith("#") and "=" in stripped:
            for toml_key in list(sec_rem.keys()):
                m = re.match(
                    r"^(\s*)" + re.escape(toml_key) + r"(\s*=\s*)([^#\r\n]*?)(?:([ \t]*#[^\r\n]*))?(\r?\n)?$",
                    line,
                )
                if m:
                    logical_key, formatted = sec_rem.pop(toml_key)
                    indent, eq_part, inline_comment, nl = m.group(1), m.group(2), m.group(4) or "", m.group(5) or "\n"
                    out_lines.append(f"{indent}{toml_key}{eq_part}{formatted}{inline_comment}{nl}")
                    replaced_keys.append(logical_key)
                    matched_key = toml_key
                    last_content_idx = len(out_lines)
                    break

        if matched_key is None:
            out_lines.append(line)
            if stripped and not stripped.startswith("#"):
                last_content_idx = len(out_lines)
            if "=" in _strip_toml_comment(line):
                array_depth = max(0, _toml_bracket_delta(line.split("=", 1)[1]))

    if current_sec:
        _flush_missing_for_section(current_sec)

    # Append any sections that did not exist at all in config.toml
    for sec_name, rem in list(remaining_by_sec.items()):
        if not rem:
            continue
        if out_lines and not out_lines[-1].endswith("\n"):
            out_lines[-1] += "\n"
        if out_lines and out_lines[-1].strip():
            out_lines.append("\n")
        out_lines.append(f"{sec_name}\n")
        for toml_key, (logical_key, formatted) in rem.items():
            out_lines.append(f"{toml_key} = {formatted}\n")
            replaced_keys.append(logical_key)

    _atomic_write_text(path, "".join(out_lines), mode=0o600)
    return replaced_keys


def get_config():
    """Return full config payload for GET /api/config."""
    raw_env = parse_bot_env()
    env = _env_with_defaults(raw_env)
    toml = parse_config_toml()
    wb_toml = read_workbench_toml()
    consistency = check_config_consistency()

    env_raw_text, _ = _read_text_optional(BOT_ENV_PATH)
    toml_raw_text, _ = _read_text_optional(CONFIG_TOML_PATH)
    env_raw_safe, _ = _redact_preview_secrets("bot.env", env_raw_text)
    toml_raw_safe, _ = _redact_preview_secrets("config.toml", toml_raw_text)

    # Include any extra keys in bot.env not yet listed in CONFIG_SCHEMA
    known_keys = set(_SCHEMA_BY_KEY.keys())
    extra_keys = [k for k in raw_env.keys() if k not in known_keys]

    file_mode = ""
    try:
        file_mode = oct(os.stat(BOT_ENV_PATH).st_mode & 0o777)
    except OSError:
        pass

    with bot_plugins.host_custom_plugins_disabled():
        plugin_cfg = bot_plugins.load_config(force=True)
        plugin_flags = {
            p.id: {
                "enabled": bot_plugins.is_enabled(p.id, config=plugin_cfg),
                "name": p.name,
            }
            for p in bot_plugins.list_plugins()
        }

    return {
        "env": _mask_secret_env(env),
        "env_raw": env_raw_safe,
        "toml_raw": toml_raw_safe,
        "schema": CONFIG_SCHEMA,
        "extra_keys": extra_keys,
        "toml": {
            "management_enabled": toml["management"]["enabled"],
            "management_port": toml["management"]["port"],
            "management_token_masked": _mask_secret(toml["management"]["token"]),
            "project_name": toml["project"]["name"],
            "admin_from": toml["project"]["admin_from"],
            "admin_role_user_ids": toml["admin_role_user_ids"],
            "napcat_token_masked": _mask_secret(toml["platform_options"]["token"]),
            "ws_url": toml["platform_options"]["ws_url"],
            "http_url": toml["platform_options"]["http_url"],
            "require_mention": wb_toml["require_mention"],
            "agent_session_idle_timeout_mins": wb_toml["agent_session_idle_timeout_mins"],
            "reset_on_idle_mins": wb_toml["reset_on_idle_mins"],
            "auto_compress_enabled": wb_toml["auto_compress_enabled"],
            "auto_compress_max_tokens": wb_toml["auto_compress_max_tokens"],
            "auto_compress_min_gap_mins": wb_toml["auto_compress_min_gap_mins"],
            "auto_compress_hard_max_tokens": wb_toml["auto_compress_hard_max_tokens"],
            "auto_compress_hard_min_gap_mins": wb_toml["auto_compress_hard_min_gap_mins"],
            "display_thinking_messages": wb_toml["display_thinking_messages"],
            "display_tool_messages": wb_toml["display_tool_messages"],
            "display_reply_footer": wb_toml["display_reply_footer"],
        },
        "consistency": consistency,
        "plugin_flags": plugin_flags,
        "bot_env_mode": file_mode,
        "bot_env_mtime": _mtime_iso(BOT_ENV_PATH),
        "config_toml_mtime": _mtime_iso(CONFIG_TOML_PATH),
    }


def _env_values_equal(cur_val, new_val, schema_item=None):
    cur_s = str(cur_val if cur_val is not None else "").strip()
    new_s = str(new_val if new_val is not None else "").strip()
    if schema_item:
        stype = schema_item.get("type")
        if stype == "boolean":
            return _bool_flag(cur_s) == _bool_flag(new_s)
        if stype == "number" and cur_s != "" and new_s != "":
            try:
                return float(cur_s) == float(new_s)
            except ValueError:
                pass
    return cur_s == new_s


# Legacy path-override keys removed from CONFIG_SCHEMA that must still be rejected with 403 Forbidden.
_LEGACY_READONLY_PATH_KEYS = frozenset({"CHAT_SANDBOX_DIR"})


def _compute_restart_scope(changed_env_keys, changed_toml_keys=None):
    # Hot-reloaded keys (restart == "none" in CONFIG_SCHEMA) take effect immediately without restart.
    changed_env_keys = [k for k in (changed_env_keys or []) if k not in HOT_RELOAD_ENV_KEYS]
    has_env = bool(changed_env_keys)
    has_toml = bool(changed_toml_keys)
    if not has_env and not has_toml:
        return "none"
    return "full"


def _validate_env_updates(updates, current_env=None):
    if updates is None:
        return {}, []
    if not isinstance(updates, dict):
        raise StoreError("updates 必须是键值对象")

    if current_env is None:
        current_env = parse_bot_env()
    effective_env = _env_with_defaults(current_env)
    normalized_updates = {}

    for raw_key, raw_val in updates.items():
        key = str(raw_key or "").strip()
        if not _ENV_KEY_RE.match(key):
            raise StoreError(f"非法配置键名：{key}", status_code=400)
        if bot_env.is_dangerous_env_key(key):
            raise ForbiddenError(f"安全策略禁止通过 WebUI 修改高危环境变量：{key}")
        schema_item = _SCHEMA_BY_KEY.get(key)
        if key in _READONLY_ENV_KEYS or key in _LEGACY_READONLY_PATH_KEYS or (schema_item and schema_item.get("readonly")):
            label = schema_item["label"] if schema_item else key
            raise ForbiddenError(
                f"出于安全限制，配置项 {key}（{label}）在 WebUI 中为只读，请直接修改本地 bot.env 文件"
            )
        if schema_item is None:
            raise StoreError(f"不允许通过 WebUI 修改未在配置白名单中的键：{key}", status_code=400)

        # Reject CR / LF / NUL BEFORE stripping whitespace
        if isinstance(raw_val, list):
            parts = []
            for item in raw_val:
                item_raw = "" if item is None else str(item)
                if "\r" in item_raw or "\n" in item_raw or "\x00" in item_raw:
                    raise StoreError(f"配置项 {key} 不允许包含换行符或空字节", status_code=400)
                s_item = item_raw.strip()
                if s_item:
                    parts.append(s_item)
            val = ",".join(parts)
        elif isinstance(raw_val, bool):
            if schema_item["type"] == "number":
                raise StoreError(f"{schema_item['label']}（{key}）必须是整数", status_code=400)
            val = "1" if raw_val else "0"
        elif isinstance(raw_val, float):
            if not math.isfinite(raw_val) or not raw_val.is_integer():
                raise StoreError(f"{schema_item['label']}（{key}）必须是整数", status_code=400)
            val = str(int(raw_val))
        elif raw_val is None:
            val = ""
        else:
            raw_str = str(raw_val)
            if "\r" in raw_str or "\n" in raw_str or "\x00" in raw_str:
                raise StoreError(f"配置项 {key} 不允许包含换行符或空字节", status_code=400)
            val = raw_str.strip()

        if "\n" in val or "\r" in val or "\x00" in val:
            raise StoreError(f"配置项 {key} 不允许包含换行符或空字节", status_code=400)

        if _is_secret_env_key(key) and _is_masked_placeholder(val):
            # Never overwrite a secret with a masked placeholder
            continue

        stype = schema_item.get("type")
        if stype == "number" and val != "":
            if not _ASCII_INT_RE.match(val):
                raise StoreError(f"{schema_item['label']}（{key}）必须是纯 ASCII 整数", status_code=400)
            num = int(val)
            if "min" in schema_item and num < schema_item["min"]:
                raise StoreError(f"{schema_item['label']}（{key}）不能小于 {schema_item['min']}", status_code=400)
            if "max" in schema_item and num > schema_item["max"]:
                raise StoreError(f"{schema_item['label']}（{key}）不能大于 {schema_item['max']}", status_code=400)
            val = str(num)
        elif stype == "select" and val != "":
            opts = schema_item.get("options") or []
            if opts and val not in opts:
                raise StoreError(f"{schema_item['label']}（{key}）必须为 {', '.join(opts)} 之一", status_code=400)
        elif stype == "boolean":
            val = "1" if _bool_flag(val) else "0"

        if key == "NAPCAT_HTTP_URL":
            val = validate_loopback_url(val, allowed_schemes=("http", "https"), label="NAPCAT_HTTP_URL")
        elif key == "NAPCAT_WS_URL":
            val = validate_loopback_url(val, allowed_schemes=("ws", "wss"), label="NAPCAT_WS_URL")
        elif key == "MEMORY_EMBED_URL":
            val = _validate_embed_url(val, label="MEMORY_EMBED_URL")
        elif key == "BOT_ROUTER_URL":
            val = _validate_embed_url(val, label="BOT_ROUTER_URL")
        elif key == "BOT_AGY_HOME" and val != "":
            _, home_err = bot_env.validate_bot_agy_home(val)
            if home_err:
                raise StoreError(f"{schema_item['label']}（{key}）无效：{home_err}", status_code=400)

        normalized_updates[key] = val

    # Prevent exfiltrating existing API keys / tokens when changing endpoint URL origin (SYS-M6)
    for _url_key, _secret_key in (
        ("MEMORY_EMBED_URL", "MEMORY_EMBED_API_KEY"),
        ("BOT_ROUTER_URL", "BOT_ROUTER_API_KEY"),
        ("NAPCAT_HTTP_URL", "NAPCAT_TOKEN"),
        ("NAPCAT_WS_URL", "NAPCAT_TOKEN"),
    ):
        if _url_key in normalized_updates:
            new_u = normalized_updates[_url_key]
            old_u = (current_env.get(_url_key) or "").strip()
            old_k = (current_env.get(_secret_key) or "").strip()
            if (
                new_u
                and old_k
                and _embed_url_origin(new_u) != _embed_url_origin(old_u)
                and _secret_key not in normalized_updates
            ):
                raise StoreError(
                    f"修改 {_url_key} 主机或端口时必须重新提交或显式清空 {_secret_key}，以防止旧密钥泄露到新地址",
                    status_code=400,
                )

    changed_keys = [
        k for k, v in normalized_updates.items()
        if not _env_values_equal(effective_env.get(k, ""), v, _SCHEMA_BY_KEY.get(k))
    ]
    return normalized_updates, changed_keys


def _write_bot_env_updates(changed_map, backup_dir=None):
    """Write only changed keys into bot.env preserving comments/order & mode 0o600."""
    if not changed_map:
        return
    _backup_file_once(BOT_ENV_PATH, backup_dir, "bot.env")

    lines = []
    if os.path.isfile(BOT_ENV_PATH):
        with open(BOT_ENV_PATH, "r", encoding="utf-8-sig") as f:
            lines = f.readlines()

    remaining = dict(changed_map)
    new_lines = []
    for line in lines:
        parsed = _parse_env_line_strict(line)
        if parsed and parsed[0] in remaining:
            key = parsed[0]
            val = remaining.pop(key)
            prefix = "export " if line.lstrip().startswith("export ") else ""
            new_lines.append(f"{prefix}{key}={_format_env_value(val)}\n")
        else:
            new_lines.append(line)

    if remaining:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] += "\n"
        for key, val in remaining.items():
            new_lines.append(f"{key}={_format_env_value(val)}\n")

    _atomic_write_text(BOT_ENV_PATH, "".join(new_lines), mode=0o600)


def _maybe_sync_env_to_toml(changed_keys, fresh_env, backup_path, *, skip_if_missing_toml=False, allow_empty_admins_token=True):
    """Best-effort sync of overlapping bot.env keys into legacy config.toml when present."""
    sync_admins_token = "ADMIN_QQ_IDS" in changed_keys or "NAPCAT_TOKEN" in changed_keys
    sync_http_url = "NAPCAT_HTTP_URL" in changed_keys
    sync_ws_port = "GUARD_LISTEN_PORT" in changed_keys
    if not (sync_admins_token or sync_http_url or sync_ws_port):
        return False
    if (skip_if_missing_toml or not sync_admins_token) and not os.path.isfile(CONFIG_TOML_PATH):
        return False
    admins = _split_csv(fresh_env.get("ADMIN_QQ_IDS", "")) if sync_admins_token else None
    token = (fresh_env.get("NAPCAT_TOKEN") or "").strip() if sync_admins_token else None
    if sync_admins_token and not allow_empty_admins_token and not (admins and token):
        admins, token = None, None
    http_url = (fresh_env.get("NAPCAT_HTTP_URL") or "").strip() if sync_http_url else None
    guard_port = (fresh_env.get("GUARD_LISTEN_PORT") or "").strip() if sync_ws_port else None
    if not any(x is not None for x in (admins, token, http_url, guard_port)):
        return False
    updated_map = _rewrite_config_toml_fields(
        admin_ids_list=admins,
        napcat_token=token,
        backup_dir=backup_path,
        http_url=http_url,
        guard_listen_port=guard_port,
    )
    return bool(sync_admins_token or any(updated_map.values()))


def update_bot_env(updates, sync_toml=True):
    """Backup and update bot.env in-place preserving comments/order & mode 0o600."""
    with _file_tx_lock(_config_tx_lock, BOT_ENV_PATH + ".lock", exclusive=True):
        current_env = parse_bot_env()
        normalized_updates, changed_keys = _validate_env_updates(updates, current_env=current_env)

        if not changed_keys:
            consistency = check_config_consistency()
            synced = False
            backup_rel = ""
            if sync_toml and not consistency["valid"] and os.path.isfile(CONFIG_TOML_PATH):
                sync_res = sync_env_to_toml()
                synced = True
                backup_rel = sync_res.get("backup_dir", "")
                consistency = sync_res["consistency"]
            return {
                "changed_keys": [],
                "restart_scope": "none",
                "synced_toml": synced,
                "backup_dir": backup_rel,
                "consistency": consistency,
                "env": _mask_secret_env(_env_with_defaults(parse_bot_env())),
            }

        backup_path = _make_config_backup_dir()
        _write_bot_env_updates({k: normalized_updates[k] for k in changed_keys}, backup_dir=backup_path)
        fresh_env = parse_bot_env()
        _sync_live_memory_runtime_config(fresh_env)

        synced_toml = (
            _maybe_sync_env_to_toml(changed_keys, fresh_env, backup_path, skip_if_missing_toml=False)
            if sync_toml
            else False
        )

        if any(k in changed_keys for k in ("BOT_PROMPT_MODE", "BOT_MCP_PULL_ENABLED")):
            _sync_sandbox_with_plugins()

        return {
            "changed_keys": changed_keys,
            "restart_scope": _compute_restart_scope(changed_keys),
            "synced_toml": synced_toml,
            "backup_dir": _posix_relpath(backup_path, PROJECT_DIR),
            "consistency": check_config_consistency(),
            "env": _mask_secret_env(_env_with_defaults(fresh_env)),
        }


def sync_env_to_toml():
    """Explicitly sync ADMIN_QQ_IDS, NAPCAT_TOKEN, NAPCAT_HTTP_URL, and GUARD_LISTEN_PORT from bot.env into config.toml."""
    with _file_tx_lock(_config_tx_lock, BOT_ENV_PATH + ".lock", exclusive=True):
        env = parse_bot_env()
        admins = _split_csv(env.get("ADMIN_QQ_IDS", ""))
        token = (env.get("NAPCAT_TOKEN") or "").strip()
        if not admins:
            raise StoreError("bot.env 中的 ADMIN_QQ_IDS 为空，无法同步")
        if not token:
            raise StoreError("bot.env 中的 NAPCAT_TOKEN 为空，无法同步")
        http_url = (env.get("NAPCAT_HTTP_URL") or "").strip() or None
        guard_port = (env.get("GUARD_LISTEN_PORT") or "").strip() or None

        backup_path = _make_config_backup_dir()
        updated = _rewrite_config_toml_fields(
            admins,
            token,
            backup_dir=backup_path,
            http_url=http_url,
            guard_listen_port=guard_port,
        )

        return {
            "updated": updated,
            "backup_dir": _posix_relpath(backup_path, PROJECT_DIR),
            "consistency": check_config_consistency(),
        }


# ---------------------------------------------------------------------------
# Workbench Presets & Unified Workbench State / Updater
# ---------------------------------------------------------------------------

_PRESET_EXCLUDED_ENV_KEYS = frozenset(ARCH_SYNC_ENV_KEYS)


def _is_preset_safe_env_key(key):
    ks = str(key or "").strip()
    if (
        not ks
        or not _ENV_KEY_RE.match(ks)
        or ks in _PRESET_EXCLUDED_ENV_KEYS
        or bot_env.is_dangerous_env_key(ks)
        or _is_secret_env_key(ks)
    ):
        return False
    sitem = _SCHEMA_BY_KEY.get(ks)
    return bool(sitem and sitem.get("type") != "secret" and not sitem.get("readonly"))


def _sanitize_custom_preset_record(item):
    if not isinstance(item, dict):
        return None
    pid = str(item.get("id") or "").strip()
    name = str(item.get("name") or "").strip()
    if not pid or not name or pid in _BUILTIN_PRESET_IDS:
        return None
    env_clean = {}
    raw_env = item.get("env")
    if isinstance(raw_env, dict):
        for k, v in raw_env.items():
            ks = str(k or "").strip()
            if not _is_preset_safe_env_key(ks):
                continue
            if isinstance(v, bool):
                env_clean[ks] = "1" if v else "0"
            elif isinstance(v, float) and v.is_integer():
                env_clean[ks] = str(int(v))
            elif v is not None:
                env_clean[ks] = str(v).strip()
    toml_clean = {}
    raw_toml = item.get("toml")
    if isinstance(raw_toml, dict):
        for k, v in raw_toml.items():
            ks = str(k or "").strip()
            if ks not in _WORKBENCH_TOML_SPEC:
                continue
            try:
                toml_clean[ks] = _coerce_workbench_toml_value(ks, v)
            except StoreError:
                continue
    return {
        "id": pid,
        "name": name[:40],
        "tagline": str(item.get("tagline") or "").strip()[:80],
        "badge": str(item.get("badge") or "自定义").strip()[:12] or "自定义",
        "builtin": False,
        "env": env_clean,
        "toml": toml_clean,
        "created_at": str(item.get("created_at") or ""),
        "updated_at": str(item.get("updated_at") or ""),
    }


def _load_custom_presets_strict_unlocked():
    """Read custom presets strictly for mutating writes (refuses to overwrite corrupt files)."""
    existing = []
    if not os.path.isfile(WEBUI_PRESETS_PATH):
        return existing
    try:
        with open(WEBUI_PRESETS_PATH, "r", encoding="utf-8") as f:
            raw_file = json.load(f)
        if not isinstance(raw_file, (dict, list)):
            raise StoreError("自定义预设文件格式损坏，拒绝覆盖，请先检查 data/webui_presets.json", status_code=409)
        raw_items = raw_file.get("presets") if isinstance(raw_file, dict) else raw_file
        if not isinstance(raw_items, list):
            raise StoreError("自定义预设文件结构损坏，拒绝覆盖，请先检查 data/webui_presets.json", status_code=409)
        for it in raw_items:
            clean = _sanitize_custom_preset_record(it)
            if clean:
                existing.append(clean)
        return existing
    except StoreError:
        raise
    except Exception as exc:
        raise StoreError(f"读取自定义预设文件失败，拒绝覆盖：{exc}", status_code=409) from exc


def _read_custom_presets_unlocked():
    if not os.path.isfile(WEBUI_PRESETS_PATH):
        return []
    try:
        with open(WEBUI_PRESETS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    raw_list = data.get("presets") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    if not isinstance(raw_list, list):
        return []
    out, seen = [], set()
    for item in raw_list:
        clean = _sanitize_custom_preset_record(item)
        if clean and clean["id"] not in seen:
            seen.add(clean["id"])
            out.append(clean)
    return out


def list_custom_presets():
    """Load custom workbench presets from data/webui_presets.json safely."""
    with _file_tx_lock(_presets_lock, WEBUI_PRESETS_PATH + ".lock", exclusive=False):
        return _read_custom_presets_unlocked()


def _write_custom_presets_unlocked(items):
    payload = {
        "version": 1,
        "updated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "presets": items,
    }
    _atomic_write_text(WEBUI_PRESETS_PATH, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def save_custom_preset(payload):
    """Create or update a custom workbench preset in data/webui_presets.json."""
    if not isinstance(payload, dict):
        raise StoreError("请求体必须是 JSON 对象")

    name = str(payload.get("name") or "").strip()
    if not name:
        raise StoreError("预设名称不能为空")
    if len(name) > 40:
        raise StoreError("预设名称不能超过 40 字")

    tagline = str(payload.get("tagline") or "").strip()[:80]
    badge = str(payload.get("badge") or "自定义").strip()[:12] or "自定义"

    raw_id = str(payload.get("id") or "").strip()
    if raw_id:
        if not _PRESET_ID_RE.match(raw_id):
            raise StoreError("预设 ID 仅支持字母、数字、下划线和连字符（1~48 位）")
        if raw_id in _BUILTIN_PRESET_IDS:
            raise StoreError("不能修改或覆盖内置场景预设")
        pid = raw_id
    else:
        suffix = hashlib.sha1(f"{name}:{time.time()}".encode("utf-8")).hexdigest()[:6]
        pid = f"custom-{_ts_tag()}-{suffix}"

    raw_env = payload.get("env") or {}
    raw_toml = payload.get("toml") or {}
    if not isinstance(raw_env, dict):
        raise StoreError("env 必须是键值对象")
    if not isinstance(raw_toml, dict):
        raise StoreError("toml 必须是键值对象")

    safe_env_in = {str(k or "").strip(): v for k, v in raw_env.items() if _is_preset_safe_env_key(k)}
    norm_env, _ = _validate_env_updates(safe_env_in)
    norm_toml, _ = _validate_workbench_toml_updates(raw_toml)

    if not norm_env and not norm_toml:
        raise StoreError("自定义预设至少需要包含一项 env 或 config.toml 配置")

    now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")

    with _file_tx_lock(_presets_lock, WEBUI_PRESETS_PATH + ".lock", exclusive=True):
        existing = _load_custom_presets_strict_unlocked()
        updated = False
        new_rec = {
            "id": pid,
            "name": name,
            "tagline": tagline,
            "badge": badge,
            "builtin": False,
            "env": norm_env,
            "toml": norm_toml,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        for idx, it in enumerate(existing):
            if it["id"] == pid:
                new_rec["created_at"] = it.get("created_at") or now_iso
                existing[idx] = new_rec
                updated = True
                break
        if not updated:
            existing.append(new_rec)
        _write_custom_presets_unlocked(existing)

    return {"preset": new_rec, "state": get_workbench_state()}


def delete_custom_preset(preset_id):
    """Delete a custom workbench preset (builtin presets are protected)."""
    pid = str(preset_id or "").strip()
    if not pid:
        raise StoreError("预设 ID 不能为空")
    if pid in _BUILTIN_PRESET_IDS:
        raise StoreError("内置场景预设不可删除")

    with _file_tx_lock(_presets_lock, WEBUI_PRESETS_PATH + ".lock", exclusive=True):
        existing = _load_custom_presets_strict_unlocked()
        kept = [it for it in existing if it["id"] != pid]
        if len(kept) == len(existing):
            raise NotFoundError(f"找不到自定义预设：{pid}")
        _write_custom_presets_unlocked(kept)

    return {"deleted": True, "id": pid, "state": get_workbench_state()}


def _detect_active_preset_id(env_map, toml_map, presets):
    matches = []
    for idx, preset in enumerate(presets):
        p_env = preset.get("env") or {}
        p_toml = preset.get("toml") or {}
        if not p_env and not p_toml:
            continue
        ok = True
        for k, want in p_env.items():
            cur = env_map.get(k, _ENV_DEFAULTS.get(k, ""))
            if not _env_values_equal(cur, want, _SCHEMA_BY_KEY.get(k)):
                ok = False
                break
        if not ok:
            continue
        for k, want in p_toml.items():
            spec = _WORKBENCH_TOML_SPEC.get(k)
            if not spec:
                continue
            cur = toml_map.get(k, spec["default"])
            if spec["type"] == "bool":
                if bool(cur) != _bool_flag(want, bool(spec["default"])):
                    ok = False
                    break
            elif spec["type"] == "int":
                try:
                    if int(cur) != int(want):
                        ok = False
                        break
                except (ValueError, TypeError):
                    ok = False
                    break
        if ok:
            score = len(p_env) + len(p_toml)
            is_builtin = 1 if preset.get("builtin") else 0
            matches.append((score, is_builtin, -idx, preset["id"]))
    if not matches:
        return None
    matches.sort(reverse=True)
    return matches[0][3]


def get_workbench_state():
    """Return unified Workbench state (bot.env + config.toml + presets + options)."""
    env = _env_with_defaults(parse_bot_env())
    wb_toml = read_workbench_toml()
    custom_presets = list_custom_presets()
    all_presets = [dict(p) for p in BUILTIN_PRESETS] + custom_presets
    active_preset_id = _detect_active_preset_id(env, wb_toml, all_presets)

    model_opts = list(_MEMORY_MODEL_OPTIONS)
    cur_model = (env.get("MEMORY_MODEL") or "").strip()
    if cur_model and cur_model not in model_opts:
        model_opts.append(cur_model)
    chat_model_opts = list(_CHAT_MODEL_OPTIONS)
    cur_chat = (env.get("AGY_CHAT_MODEL") or "").strip()
    if cur_chat and cur_chat not in chat_model_opts:
        chat_model_opts.append(cur_chat)

    return {
        "env": _strip_secret_env(env),
        "toml": wb_toml,
        "presets": all_presets,
        "active_preset_id": active_preset_id,
        "consistency": check_config_consistency(),
        "thought_options": list(_THOUGHT_OPTIONS),
        "memory_model_options": model_opts,
        "chat_model_options": chat_model_opts,
    }


def update_workbench(env_updates=None, toml_updates=None):
    """Atomically validate, backup, and update bot.env + config.toml from Workbench."""
    if env_updates is None:
        env_updates = {}
    if toml_updates is None:
        toml_updates = {}
    if not isinstance(env_updates, dict):
        raise StoreError("env_updates 必须是键值对象")
    if not isinstance(toml_updates, dict):
        raise StoreError("toml_updates 必须是键值对象")

    with _file_tx_lock(_config_tx_lock, BOT_ENV_PATH + ".lock", exclusive=True):
        current_env = parse_bot_env()
        current_toml = read_workbench_toml()

        # Validate both files completely before mutating anything on disk
        norm_env, changed_env_keys = _validate_env_updates(env_updates, current_env=current_env)
        norm_toml, changed_toml_keys = _validate_workbench_toml_updates(toml_updates, current_toml=current_toml)

        restart_scope = _compute_restart_scope(changed_env_keys, changed_toml_keys)

        if not changed_env_keys and not changed_toml_keys:
            return {
                "changed_env_keys": [],
                "changed_toml_keys": [],
                "changed_keys": [],
                "restart_scope": "none",
                "backup_dir": "",
                "state": get_workbench_state(),
            }

        backup_path = _make_config_backup_dir()

        if changed_env_keys:
            _write_bot_env_updates({k: norm_env[k] for k in changed_env_keys}, backup_dir=backup_path)
            fresh_env = parse_bot_env()
            _sync_live_memory_runtime_config(fresh_env)
            _maybe_sync_env_to_toml(
                changed_env_keys,
                fresh_env,
                backup_path,
                skip_if_missing_toml=True,
                allow_empty_admins_token=False,
            )

        if changed_toml_keys:
            _rewrite_workbench_toml_fields(
                {k: norm_toml[k] for k in changed_toml_keys},
                backup_dir=backup_path,
            )

        if any(k in changed_env_keys for k in ("BOT_PROMPT_MODE", "BOT_MCP_PULL_ENABLED")):
            _sync_sandbox_with_plugins()

        return {
            "changed_env_keys": changed_env_keys,
            "changed_toml_keys": changed_toml_keys,
            "changed_keys": changed_env_keys + changed_toml_keys,
            "restart_scope": restart_scope,
            "backup_dir": _posix_relpath(backup_path, PROJECT_DIR),
            "state": get_workbench_state(),
        }


def get_group_whitelist():
    """Read group chat whitelist state from bot.env."""
    env = parse_bot_env()
    enabled = _bool_flag(env.get("GROUP_WHITELIST_ENABLED", "0"), False)
    raw_ids = _split_csv(env.get("GROUP_WHITELIST_IDS", ""))
    clean_ids = []
    seen = set()
    for x in raw_ids:
        sx = str(x).strip()
        if sx and sx not in seen:
            seen.add(sx)
            clean_ids.append(sx)
    return {
        "enabled": enabled,
        "group_ids": clean_ids,
    }


def update_group_whitelist(enabled, group_ids):
    """Persist GROUP_WHITELIST_ENABLED and GROUP_WHITELIST_IDS into bot.env atomically."""
    en_bool = _bool_flag(enabled, False)
    if isinstance(group_ids, str):
        raw_list = _split_csv(group_ids)
    elif isinstance(group_ids, list):
        raw_list = group_ids
    else:
        raise StoreError("group_ids 必须是群号列表")

    clean_ids = []
    seen = set()
    for item in raw_list:
        gid = str(item or "").strip()
        if not gid:
            continue
        if not _is_ascii_digits(gid):
            raise StoreError(f"群号格式不正确：{gid}（应为纯数字）")
        if gid not in seen:
            seen.add(gid)
            clean_ids.append(gid)

    res = update_bot_env(
        {
            "GROUP_WHITELIST_ENABLED": "1" if en_bool else "0",
            "GROUP_WHITELIST_IDS": ",".join(clean_ids),
        },
        sync_toml=False,
    )
    return {
        "whitelist": get_group_whitelist(),
        "changed_keys": res.get("changed_keys", []),
        "backup_dir": res.get("backup_dir", ""),
    }


def _resolve_napcat_webui_config_path(env=None):
    """Resolve NapCat webui.json path from process env NAPCAT_CONFIG_DIR or default (never bot.env)."""
    cfg_dir = (os.environ.get("NAPCAT_CONFIG_DIR") or "").strip()
    if cfg_dir:
        expanded = os.path.expanduser(cfg_dir)
        if os.path.isfile(expanded):
            return expanded
        return os.path.join(expanded, "webui.json")
    return NAPCAT_WEBUI_CONFIG_PATH


def get_napcat_webui_meta():
    """Safely read NapCat webui.json (respecting process env NAPCAT_CONFIG_DIR) for the Embedded Console."""
    cfg_path = _resolve_napcat_webui_config_path()
    port = 6099
    token = ""
    disabled = False
    exists = False
    prefix = "/webui/"
    try:
        env_port = (os.environ.get("NAPCAT_WEBUI_PORT") or "").strip()
        if _is_ascii_digits(env_port):
            ep = int(env_port)
            if 1 <= ep <= 65535:
                port = ep
    except (ValueError, TypeError):
        pass
    try:
        if os.path.isfile(cfg_path):
            exists = True
            with open(cfg_path, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                try:
                    p = int(raw.get("port") or port)
                    if 1 <= p <= 65535:
                        port = p
                except (ValueError, TypeError):
                    pass
                token = str(raw.get("token") or "")
                disabled = bool(raw.get("disableWebUI", False))
                raw_prefix = str(raw.get("prefix") or "").strip()
                if raw_prefix:
                    prefix = "/" + raw_prefix.strip("/") + "/"
    except Exception:
        pass
    return {
        "port": port,
        "url": f"http://127.0.0.1:{port}{prefix}",
        "token": token,
        "disabled": disabled,
        "exists": exists,
    }


# ---------------------------------------------------------------------------
# Persona Store (GEMINI.md, chat-sandbox/GEMINI.md, CHARACTER_CARD.md, backups)
# ---------------------------------------------------------------------------

def _read_text_optional(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read(), True
    except OSError:
        return "", False


def list_persona_backups():
    """List subdirectories under backup/ that contain GEMINI.md or CHARACTER_CARD.md."""
    results = []
    if not os.path.isdir(BACKUP_DIR):
        return results

    for name in os.listdir(BACKUP_DIR):
        if name.startswith("."):
            continue
        full = os.path.join(BACKUP_DIR, name)
        if not os.path.isdir(full):
            continue
        gem_direct = os.path.join(full, "GEMINI.md")
        gem_nested = os.path.join(full, "workspace", "GEMINI.md")
        card_direct = os.path.join(full, "CHARACTER_CARD.md")

        gem_path = gem_direct if os.path.isfile(gem_direct) else (gem_nested if os.path.isfile(gem_nested) else None)
        card_path = card_direct if os.path.isfile(card_direct) else None
        if not gem_path and not card_path:
            continue

        ref_path = gem_path or card_path
        try:
            st = os.stat(ref_path)
            mtime_ts = st.st_mtime
            size = st.st_size
        except OSError:
            mtime_ts = 0.0
            size = 0

        try:
            files = sorted(f for f in os.listdir(full) if not f.startswith("."))
        except OSError:
            files = []

        results.append({
            "id": name,
            "name": name,
            "has_gemini": bool(gem_path),
            "has_character_card": bool(card_path),
            "size": size,
            "mtime": datetime.datetime.fromtimestamp(mtime_ts).astimezone().isoformat(timespec="seconds") if mtime_ts else "",
            "mtime_ts": mtime_ts,
            "files": files,
        })

    results.sort(key=lambda x: (x["mtime_ts"], x["name"]), reverse=True)
    return results


_SANDBOX_IGNORED_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})
_SANDBOX_ALLOWED_AGENT_FILE = "hajimi-chat.md"


def _scan_sandbox_extra_files(sandbox_dir=None):
    """Return unexpected entries inside chat-sandbox/.

    Allowed structure:
      - GEMINI.md (regular file, not symlink)
      - .agents/agents/hajimi-chat.md (managed lean chat agent file, real dirs/file)
      - OS metadata files (.DS_Store, Thumbs.db, desktop.ini)
    Any other file, directory, symlink, or unexpected entry inside .agents/ is reported.
    """
    root = SANDBOX_DIR if sandbox_dir is None else sandbox_dir
    extra = []
    if not os.path.isdir(root):
        return extra

    try:
        top_entries = sorted(os.listdir(root))
    except OSError:
        return extra

    for entry in top_entries:
        if entry.lower() in _SANDBOX_IGNORED_NAMES:
            continue
        full = os.path.join(root, entry)
        if entry == "GEMINI.md":
            if os.path.islink(full) or not os.path.isfile(full):
                extra.append(entry)
            continue
        if entry == ".agents":
            if os.path.islink(full) or not os.path.isdir(full):
                extra.append(entry)
                continue
            try:
                sub_entries = sorted(os.listdir(full))
            except OSError:
                extra.append(entry)
                continue
            for sub in sub_entries:
                if sub.lower() in _SANDBOX_IGNORED_NAMES:
                    continue
                sub_full = os.path.join(full, sub)
                sub_rel = f".agents/{sub}"
                if sub.lower() == "mcp_config.json":
                    if sub != "mcp_config.json" or os.path.islink(sub_full) or not os.path.isfile(sub_full):
                        extra.append(sub_rel)
                    continue
                if sub != "agents" or os.path.islink(sub_full) or not os.path.isdir(sub_full):
                    extra.append(sub_rel)
                    continue
                try:
                    agent_entries = sorted(os.listdir(sub_full))
                except OSError:
                    extra.append(sub_rel)
                    continue
                for a_entry in agent_entries:
                    if a_entry.lower() in _SANDBOX_IGNORED_NAMES:
                        continue
                    a_full = os.path.join(sub_full, a_entry)
                    a_rel = f".agents/agents/{a_entry}"
                    if (
                        a_entry != _SANDBOX_ALLOWED_AGENT_FILE
                        or os.path.islink(a_full)
                        or not os.path.isfile(a_full)
                    ):
                        extra.append(a_rel)
            continue
        extra.append(entry)
    return extra


def _resolve_prompt_mode(env=None) -> str:
    src = env if isinstance(env, dict) else parse_bot_env()
    raw = str(src.get("BOT_PROMPT_MODE") or os.environ.get("BOT_PROMPT_MODE") or "v4").strip().lower()
    return raw if raw in ("lean", "full", "v2", "v4") else "v4"


def _sandbox_lean_agent_path() -> str:
    return os.path.join(SANDBOX_DIR, ".agents", "agents", _SANDBOX_ALLOWED_AGENT_FILE)


def _compile_persona_sync(gem_text, gem_exists, sb_text, sb_exists, env, plugin_config=None):
    """Compile sandbox artifacts (pure-native, zero host custom-plugin exec) and return sync tuple."""
    prompt_mode = _resolve_prompt_mode(env)
    sandbox_extra = _scan_sandbox_extra_files(SANDBOX_DIR)
    agent_path = _sandbox_lean_agent_path()
    agent_text, agent_exists = _read_text_optional(agent_path)
    if gem_exists:
        artifacts = _sandbox_sync.compile_sandbox_artifacts(
            PROJECT_DIR,
            gem_text,
            prompt_mode=prompt_mode,
            plugin_config=plugin_config,
            prefer_disk_env=True,
            include_follow_repeat=False,
            builtins_only=True,
        )
        compiled_text = str(artifacts["compiled_text"])
        expected_agent_text = str(artifacts["lean_agent_text"])
        prompt_mode = str(artifacts["prompt_mode"])
    else:
        compiled_text = ""
        expected_agent_text = ""
    in_sync = bool(gem_exists and sb_exists and sb_text == compiled_text)
    lean_agent_in_sync = bool(gem_exists and agent_exists and agent_text == expected_agent_text)
    return {
        "prompt_mode": prompt_mode,
        "sandbox_extra": sandbox_extra,
        "agent_path": agent_path,
        "agent_exists": agent_exists,
        "compiled_text": compiled_text,
        "expected_agent_text": expected_agent_text,
        "in_sync": in_sync,
        "lean_agent_in_sync": lean_agent_in_sync,
    }


def get_persona_sync_status(plugin_config=None):
    """Lightweight persona/sandbox sync check without walking backup/ or reading CHARACTER_CARD.md."""
    gem_text, gem_exists = _read_text_optional(GEMINI_PATH)
    sb_text, sb_exists = _read_text_optional(SANDBOX_GEMINI_PATH)
    cs = _compile_persona_sync(gem_text, gem_exists, sb_text, sb_exists, parse_bot_env(), plugin_config=plugin_config)
    saved_tokens = (
        max(0, bot_plugins.estimate_tokens(gem_text) - bot_plugins.estimate_tokens(cs["compiled_text"]))
        if gem_exists
        else 0
    )
    return {
        "gemini_exists": gem_exists,
        "sandbox_exists": sb_exists,
        "in_sync": cs["in_sync"],
        "prompt_mode": cs["prompt_mode"],
        "lean_agent_exists": cs["agent_exists"],
        "lean_agent_in_sync": cs["lean_agent_in_sync"],
        "saved_tokens": saved_tokens,
        "sandbox_clean": len(cs["sandbox_extra"]) == 0,
        "sandbox_extra_files": cs["sandbox_extra"],
    }


def get_persona():
    gem_text, gem_exists = _read_text_optional(GEMINI_PATH)
    sb_text, sb_exists = _read_text_optional(SANDBOX_GEMINI_PATH)
    card_text, card_exists = _read_text_optional(CHARACTER_CARD_PATH)
    env = parse_bot_env()
    cs = _compile_persona_sync(gem_text, gem_exists, sb_text, sb_exists, env)
    compiled_text = cs["compiled_text"]
    expected_agent_text = cs["expected_agent_text"]
    prompt_mode = cs["prompt_mode"]
    in_sync = cs["in_sync"]
    lean_agent_in_sync = cs["lean_agent_in_sync"]
    sandbox_extra = cs["sandbox_extra"]
    agent_mtime = _mtime_iso(cs["agent_path"])

    workspace_chars = len(gem_text)
    compiled_chars = len(compiled_text)
    workspace_tokens = bot_plugins.estimate_tokens(gem_text)
    compiled_tokens = bot_plugins.estimate_tokens(compiled_text)
    sandbox_prompt = {
        "workspace_chars": workspace_chars,
        "workspace_tokens": workspace_tokens,
        "compiled_chars": compiled_chars,
        "compiled_tokens": compiled_tokens,
        "saved_chars": max(0, workspace_chars - compiled_chars),
        "saved_tokens": max(0, workspace_tokens - compiled_tokens),
        "in_sync": in_sync,
        "prompt_mode": prompt_mode,
        "lean_agent_enabled": True,
        "lean_agent_in_sync": lean_agent_in_sync,
    }
    gem_mtime = _mtime_iso(GEMINI_PATH)
    sb_mtime = _mtime_iso(SANDBOX_GEMINI_PATH)
    card_mtime = _mtime_iso(CHARACTER_CARD_PATH)

    active_rules = {
        "call_names": _split_csv(env.get("BOT_CALL_NAMES", "")),
        "soft_cues": _split_csv(env.get("BOT_SOFT_CALL_CUES", "")),
    }

    return {
        "gemini_md": gem_text,
        "gemini_mtime": gem_mtime,
        "sandbox_gemini_md": sb_text,
        "compiled_gemini_md": compiled_text,
        "lean_agent_md": expected_agent_text,
        "sandbox_mtime": sb_mtime,
        "synced": in_sync,
        "prompt_mode": prompt_mode,
        "sandbox_prompt": sandbox_prompt,
        "sandbox_extra_files": sandbox_extra,
        "character_card_md": card_text,
        "character_card_mtime": card_mtime,
        "active_rules": active_rules,
        "gemini": {
            "exists": gem_exists,
            "path": "workspace/GEMINI.md",
            "content": gem_text,
            "chars": len(gem_text),
            "lines": gem_text.count("\n") + (1 if gem_text else 0),
            "bytes": len(gem_text.encode("utf-8")),
            "sha256": _sha256_text(gem_text)[:12],
            "mtime": gem_mtime,
        },
        "sandbox": {
            "exists": sb_exists,
            "path": "chat-sandbox/GEMINI.md",
            "in_sync": in_sync,
            "sha256": _sha256_text(sb_text)[:12] if sb_exists else "",
            "mtime": sb_mtime,
            "extra_files": sandbox_extra,
            "clean": len(sandbox_extra) == 0,
            "prompt_mode": prompt_mode,
        },
        "lean_agent": {
            "exists": cs["agent_exists"],
            "path": "chat-sandbox/.agents/agents/hajimi-chat.md",
            "enabled": True,
            "in_sync": lean_agent_in_sync,
            "chars": len(expected_agent_text),
            "tokens": bot_plugins.estimate_tokens(expected_agent_text),
            "mtime": agent_mtime,
        },
        "character_card": {
            "exists": card_exists,
            "path": "docs/CHARACTER_CARD.md",
            "content": card_text,
            "chars": len(card_text),
            "lines": card_text.count("\n") + (1 if card_text else 0),
            "bytes": len(card_text.encode("utf-8")),
            "sha256": _sha256_text(card_text)[:12],
            "mtime": card_mtime,
        },
        "backups": list_persona_backups(),
    }


def _persona_lock_path():
    return os.path.join(DATA_DIR, ".webui_persona.lock")


def _backup_persona_file(src_path, prefix, filename):
    if not os.path.isfile(src_path):
        return ""
    _ensure_dir_mode(BACKUP_DIR, 0o700)
    backup_id = f"{prefix}-{_ts_tag()}"
    bdir = os.path.join(BACKUP_DIR, backup_id)
    _ensure_dir_mode(bdir, 0o700)
    dst = os.path.join(bdir, filename)
    shutil.copy2(src_path, dst)
    _ensure_file_mode(dst, 0o600)
    return backup_id


def _sync_sandbox_with_plugins() -> Tuple[bool, str]:
    """Compile workspace/GEMINI.md via active built-in plugin config (zero host exec_module) and write atomically."""
    try:
        with _persona_tx_lock:
            res = _sandbox_sync.sync_chat_sandbox(
                PROJECT_DIR,
                workspace_gemini_path=GEMINI_PATH,
                sandbox_dir=SANDBOX_DIR,
                prompt_mode=_resolve_prompt_mode(parse_bot_env()),
                include_follow_repeat=False,
                lock_path=_persona_lock_path(),
                builtins_only=True,
            )
            if res.get("missing_source"):
                return False, "找不到 workspace/GEMINI.md"
            return bool(res.get("ok")), ""
    except Exception as exc:
        return False, str(exc)


def sync_sandbox():
    """Immediately compile workspace/GEMINI.md (with active built-in plugins & prompt mode) -> chat-sandbox/ atomically."""
    with _persona_tx_lock:
        prompt_mode = _resolve_prompt_mode(parse_bot_env())
        try:
            res = _sandbox_sync.sync_chat_sandbox(
                PROJECT_DIR,
                workspace_gemini_path=GEMINI_PATH,
                sandbox_dir=SANDBOX_DIR,
                prompt_mode=prompt_mode,
                include_follow_repeat=False,
                lock_path=_persona_lock_path(),
                builtins_only=True,
            )
        except TimeoutError as exc:
            raise StoreError("并发写锁超时，请稍后重试", status_code=409) from exc
        if res.get("missing_source"):
            raise NotFoundError("找不到 workspace/GEMINI.md")
        gem_text = str(res.get("workspace_text") or "")
        compiled = str(res.get("compiled_text") or "")
        return {
            "in_sync": True,
            "lean_agent_in_sync": True,
            "prompt_mode": str(res.get("prompt_mode") or prompt_mode),
            "bytes": len(compiled.encode("utf-8")),
            "sha256": _sha256_text(compiled)[:12],
            "mtime": _mtime_iso(SANDBOX_GEMINI_PATH),
            "workspace_chars": len(gem_text),
            "compiled_chars": len(compiled),
            "saved_chars": max(0, len(gem_text) - len(compiled)),
            "saved_tokens": max(0, bot_plugins.estimate_tokens(gem_text) - bot_plugins.estimate_tokens(compiled)),
        }


def save_gemini(content, create_backup=True, sync_to_sandbox=True):
    if not isinstance(content, str) or not content.strip():
        raise StoreError("GEMINI.md 内容不能为空")

    with _file_tx_lock(_persona_tx_lock, _persona_lock_path(), exclusive=True):
        backup_id = _backup_persona_file(GEMINI_PATH, "webui-persona", "GEMINI.md") if create_backup else ""
        _atomic_write_text(GEMINI_PATH, content)
        synced = False
        if sync_to_sandbox:
            artifacts = _sandbox_sync.compile_sandbox_artifacts(
                PROJECT_DIR,
                content,
                prompt_mode=_resolve_prompt_mode(parse_bot_env()),
                prefer_disk_env=True,
                include_follow_repeat=False,
                builtins_only=True,
            )
            os.makedirs(SANDBOX_DIR, exist_ok=True)
            _atomic_write_text(SANDBOX_GEMINI_PATH, str(artifacts["compiled_text"]))
            agent_path = _sandbox_lean_agent_path()
            os.makedirs(os.path.dirname(agent_path), exist_ok=True)
            _atomic_write_text(agent_path, str(artifacts["lean_agent_text"]))
            synced = True

        data = get_persona()
        data["saved"] = {"backup_id": backup_id, "synced_sandbox": synced}
        return data


def save_character_card(content, create_backup=True):
    if not isinstance(content, str) or not content.strip():
        raise StoreError("CHARACTER_CARD.md 内容不能为空")

    with _file_tx_lock(_persona_tx_lock, _persona_lock_path(), exclusive=True):
        backup_id = _backup_persona_file(CHARACTER_CARD_PATH, "webui-card", "CHARACTER_CARD.md") if create_backup else ""
        _atomic_write_text(CHARACTER_CARD_PATH, content)
        data = get_persona()
        data["saved"] = {"backup_id": backup_id}
        return data


def get_persona_backup_diff(backup_id, target="gemini"):
    """Read a backup under backup/<backup_id> and produce structured unified diff against current file."""
    bid = str(backup_id or "").strip()
    if not bid or "/" in bid or "\\" in bid or bid in (".", ".."):
        raise StoreError("无效的备份 ID")

    bdir = os.path.join(BACKUP_DIR, bid)
    if not _is_confined(bdir, BACKUP_DIR) or not os.path.isdir(bdir):
        raise NotFoundError(f"找不到备份：{bid}")

    gem_bfile = os.path.join(bdir, "GEMINI.md")
    if not os.path.isfile(gem_bfile):
        alt = os.path.join(bdir, "workspace", "GEMINI.md")
        gem_bfile = alt if os.path.isfile(alt) else ""
    card_bfile = os.path.join(bdir, "CHARACTER_CARD.md")
    if not os.path.isfile(card_bfile):
        card_bfile = ""

    if target == "character_card":
        bfile = card_bfile
        cur_path = CHARACTER_CARD_PATH
        fname = "CHARACTER_CARD.md"
    else:
        bfile = gem_bfile or card_bfile
        cur_path = GEMINI_PATH if gem_bfile else CHARACTER_CARD_PATH
        fname = "GEMINI.md" if gem_bfile else "CHARACTER_CARD.md"

    if not bfile or not _is_confined(bfile, BACKUP_DIR) or not os.path.isfile(bfile):
        raise NotFoundError(f"备份 {bid} 中不包含 {fname}")

    old_text, _ = _read_text_optional(bfile)
    cur_text, _ = _read_text_optional(cur_path)
    gem_backup_text, gem_ok = _read_text_optional(gem_bfile) if gem_bfile else ("", False)
    card_backup_text, card_ok = _read_text_optional(card_bfile) if card_bfile else ("", False)

    old_lines = old_text.splitlines()
    cur_lines = cur_text.splitlines()
    raw_diff = list(
        difflib.unified_diff(
            old_lines,
            cur_lines,
            fromfile=f"backup/{bid}/{fname}",
            tofile=f"当前/{fname}",
            lineterm="",
            n=3,
        )
    )

    diff_lines = []
    added = 0
    removed = 0
    for line in raw_diff:
        if line.startswith("--- ") or line.startswith("+++ "):
            continue
        if line.startswith("@@"):
            diff_lines.append({"type": "hunk", "text": line})
        elif line.startswith("+"):
            diff_lines.append({"type": "add", "text": line})
            added += 1
        elif line.startswith("-"):
            diff_lines.append({"type": "del", "text": line})
            removed += 1
        else:
            diff_lines.append({"type": "ctx", "text": line})

    return {
        "id": bid,
        "backup_id": bid,
        "target": target,
        "filename": fname,
        "mtime": _mtime_iso(bfile),
        "gemini_md": gem_backup_text if gem_ok else None,
        "character_card_md": card_backup_text if card_ok else "",
        "backup_content": old_text,
        "identical": old_text == cur_text,
        "stats": {
            "added": added,
            "removed": removed,
            "backup_lines": len(old_lines),
            "current_lines": len(cur_lines),
        },
        "diff_lines": diff_lines,
        "diff": diff_lines,
    }


# ---------------------------------------------------------------------------
# User & Group Memory Store (re-exported from webui.memory_store)
# ---------------------------------------------------------------------------

from . import memory_store as _memory_store  # noqa: E402
from .memory_store import (  # noqa: E402,F401
    _DATE_YMD_RE,
    _USER_MEMORY_KINDS,
    _append_mem_history,
    _clean_profile_input,
    _clean_v2_item_input,
    _count_conflict_pairs,
    _diff_and_sync_scope_memories,
    _extract_conflict_info,
    _format_archived_item,
    _format_memory_item,
    _memory_user_map,
    _norm_mem_text,
    _normalize_date_input,
    _normalize_keywords_input,
    _profile_has_any_content,
    _scan_sensitive_group_payload,
    _scan_sensitive_profile,
    _scan_sensitive_texts,
    _sleep_in_progress,
    _sleep_running_lock,
    _sync_live_memory_runtime_config,
    _table_has_column,
    _user_exists_in_db,
    delete_memory,
    delete_memory_tombstone,
    discard_dlq_message,
    get_group_memory,
    get_memory,
    get_memory_summary_stats,
    get_user_memory_traces,
    list_dlq_messages,
    list_group_memories,
    decide_peer_bot_candidate,
    list_group_state,
    list_group_state_ops,
    list_peer_bot_candidates,
    prune_group_state_self,
    undo_group_state_batch,
    undo_group_state_member,
    update_group_state_item,
    list_memories,
    list_memory_conflicts,
    list_memory_tombstones,
    replay_dlq_message,
    resolve_memory_conflict,
    restore_memory_item,
    run_memory_maintenance_flush,
    run_memory_maintenance_sleep,
    trigger_consolidation,
    update_group_memory,
    update_memory,
    update_session_handoff,
    delete_session_handoff,
)

_memory_store._stores_mod = sys.modules[__name__]


# ---------------------------------------------------------------------------
# Repeat Chain Tester (reads live bot.env + repeat_chain.py regexes)
# ---------------------------------------------------------------------------

def test_repeat_text(text):
    raw = str(text if text is not None else "")
    env = parse_bot_env()

    enabled = _bool_flag(env.get("REPEAT_ENABLED", "1"), True)
    min_count = max(2, int(env.get("REPEAT_MIN_COUNT", "2") or 2))
    window_secs = float(env.get("REPEAT_WINDOW_SECS", "180") or 180)
    cooldown_secs = float(env.get("REPEAT_COOLDOWN_SECS", "60") or 60)
    max_chars = int(env.get("REPEAT_MAX_CHARS", "60") or 60)
    photos = _bool_flag(env.get("REPEAT_PHOTOS", "1"), True)
    block_words = [w.lower() for w in _split_csv(env.get("REPEAT_BLOCK_WORDS", ""))]
    call_names = [
        w.lower()
        for w in _split_csv(env.get("BOT_CALL_NAMES", "哈基米,及其猫,机器猫,本猫,紫毛猫,紫发猫"))
    ]
    soft_cues = [
        w.lower()
        for w in _split_csv(
            env.get("BOT_SOFT_CALL_CUES", "猫猫,小猫,小紫,紫毛,紫发,那只猫,某猫,咪咪,哈基,及其,猫娘")
        )
    ]

    settings = {
        "enabled": enabled,
        "min_count": min_count,
        "window_secs": window_secs,
        "cooldown_secs": cooldown_secs,
        "max_chars": max_chars,
        "photos": photos,
        "block_words": block_words,
    }

    def _result(qualifies, reason, key_desc=""):
        return {
            "qualifies": qualifies,
            "reason": reason,
            "key_desc": key_desc,
            "settings": settings,
        }

    if "[CQ:" in raw:
        return _result(False, "文本包含原始 CQ 码（如 @、回复、卡片等）；含 @/回复/文件/语音/卡片的消息不会参与复读。")

    trimmed = repeat_chain._cq_unescape(raw).strip()
    if not trimmed:
        return _result(False, "文本为空或仅含空白字符，无法构成复读队形。")

    if len(trimmed) > max_chars:
        return _result(
            False,
            f"字数超限：当前 {len(trimmed)} 字，超过 REPEAT_MAX_CHARS（{max_chars} 字）上限。",
        )

    if trimmed.startswith("/"):
        return _result(False, "以 `/` 开头的斜杠命令不会参与复读。")

    if repeat_chain._LOW_SIGNAL_RE.match(trimmed):
        return _result(False, "仅包含标点或无意义符号，被低信号规则过滤。")

    unsafe_match = repeat_chain._UNSAFE_RE.search(trimmed)
    if unsafe_match:
        return _result(False, f"包含网址链接或 @ 符号（命中 `{unsafe_match.group(0)}`），安全规则禁止复读。")

    for run in repeat_chain._DIGIT_RUN_RE.findall(trimmed):
        if len(set(run)) > 1:
            return _result(
                False,
                f"包含 6 位以上非单一重复数字串（`{run}`），疑似 QQ 号/手机号/验证码，禁止复读（类似 `666666` 同数字连发则允许）。",
            )

    low = trimmed.lower()
    for w in call_names:
        if w in low:
            return _result(False, f"命中直接点名词「{w}」：属于叫机器人说话，按正常对话处理而非复读。")
    for w in soft_cues:
        if w in low:
            return _result(False, f"命中软点名词「{w}」：疑似在提机器人，按正常对话处理而非复读。")
    for w in block_words:
        if w in low:
            return _result(False, f"命中自定义复读屏蔽词「{w}」（REPEAT_BLOCK_WORDS）。")

    if not enabled:
        return _result(
            False,
            "文本本身通过了全部复读内容规则，但当前 bot.env 中 REPEAT_ENABLED=0（复读功能已关闭）。",
            key_desc=trimmed,
        )

    return _result(
        True,
        f"符合复读条件！当群内至少 2 位不同成员连续发送 {min_count} 条相同内容（相邻间隔 ≤ {window_secs:g} 秒、同群冷却 ≥ {cooldown_secs:g} 秒）时，原生引擎将自动跟风复读。",
        key_desc=trimmed,
    )


# ---------------------------------------------------------------------------
# Workspace & Backup Browser (read-only, realpath-confined)
# ---------------------------------------------------------------------------

_ALLOWED_BROWSER_ROOTS = [
    ("workspace", "管理员工作区 (workspace/)", WORKSPACE_DIR),
    ("chat-sandbox", "群聊安全沙箱 (chat-sandbox/)", SANDBOX_DIR),
    ("docs", "人设与文档 (docs/)", DOCS_DIR),
    ("backup", "历史备份 (backup/)", BACKUP_DIR),
]


def _list_flat_files(root_dir, rel_base=None, max_depth=3, depth=0):
    """List files/dirs inside root_dir with rel_path relative to rel_base (default root_dir)."""
    if rel_base is None:
        rel_base = root_dir
    out = []
    if not os.path.isdir(root_dir) or depth > max_depth:
        return out
    try:
        names = sorted(os.listdir(root_dir))
    except OSError:
        return out

    for name in names:
        if name.lower() in _IGNORED_BROWSER_NAMES:
            continue
        full = os.path.join(root_dir, name)
        rel = _posix_relpath(full, rel_base)
        rel_low = rel.lower()
        if (
            name.lower() == "mcp_config.json"
            and (rel_low == ".agents/mcp_config.json" or rel_low.endswith("/.agents/mcp_config.json"))
        ) or (os.path.islink(full) and os.path.basename(os.path.realpath(full)).lower() == "mcp_config.json"):
            continue
        try:
            st = os.lstat(full)
        except OSError:
            continue
        is_dir = os.path.isdir(full) and not os.path.islink(full)
        mtime = datetime.datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds")
        if is_dir:
            out.append({
                "name": name,
                "rel_path": rel,
                "path": _posix_relpath(full, PROJECT_DIR),
                "is_dir": True,
                "size": 0,
                "mtime": mtime,
                "previewable": False,
            })
            if depth < max_depth:
                out.extend(_list_flat_files(full, rel_base=rel_base, max_depth=max_depth, depth=depth + 1))
        else:
            ext = os.path.splitext(name)[1].lower()
            previewable = (
                ext in _PREVIEWABLE_EXTS or name in ("bot.env", "GEMINI.md", "CHARACTER_CARD.md")
            ) and st.st_size <= MAX_PREVIEW_BYTES
            out.append({
                "name": name,
                "rel_path": rel,
                "path": _posix_relpath(full, PROJECT_DIR),
                "is_dir": False,
                "size": st.st_size,
                "mtime": mtime,
                "ext": ext,
                "previewable": previewable,
            })
    return out


def list_workspace():
    env = parse_bot_env()
    turbo = _bool_flag(env.get("ADMIN_DM_TURBO", "1"), True)

    workspace_files = _list_flat_files(WORKSPACE_DIR, max_depth=2)
    sandbox_files = _list_flat_files(SANDBOX_DIR, max_depth=2)
    sandbox_extra = _scan_sandbox_extra_files(SANDBOX_DIR)

    backups = []
    if os.path.isdir(BACKUP_DIR):
        for bname in os.listdir(BACKUP_DIR):
            if bname.startswith("."):
                continue
            bfull = os.path.join(BACKUP_DIR, bname)
            if not os.path.isdir(bfull) or os.path.islink(bfull):
                continue
            bfiles = [
                f for f in _list_flat_files(bfull, rel_base=BACKUP_DIR, max_depth=2)
                if not f["is_dir"]
            ]
            backups.append({
                "name": bname,
                "mtime": _mtime_iso(bfull),
                "file_count": len(bfiles),
                "files": bfiles,
            })
        backups.sort(key=lambda x: (x["mtime"], x["name"]), reverse=True)

    pol = bot_permissions.load_policy(force=True)
    dm_local_ok = bot_permissions.is_allowed(
        "admin_dm_local_tools", actor_role="admin", is_dm=True, policy=pol, is_global_admin=True
    )
    grp_web_ok = bot_permissions.is_allowed("web_search", actor_role="member", is_dm=False, policy=pol)

    permissions = [
        {
            "scope": "管理员私聊",
            "session_pattern": "qq:<ADMIN_QQ_ID>",
            "workdir": "workspace/",
            "local_tools": (
                "允许（可读写文件、执行命令）"
                if dm_local_ok
                else "已在权限管理中临时关闭（仅聊天）"
            ),
            "web_search": (
                "允许"
                if bot_permissions.is_allowed(
                    "web_search", actor_role="admin", is_dm=True, policy=pol, is_global_admin=True
                )
                else "已关闭"
            ),
            "approval": (
                ("Turbo 自动放行（ADMIN_DM_TURBO=1）" if turbo else "逐条发送确认（ADMIN_DM_TURBO=0）")
                if dm_local_ok
                else "权限管理总开关已关闭，包装层静默拒绝本地工具"
            ),
            "privileged": dm_local_ok,
            "turbo": turbo if dm_local_ok else None,
        },
        {
            "scope": "群聊（含管理员在群里）",
            "session_pattern": "qq:g:<GROUP_ID>",
            "workdir": "chat-sandbox/",
            "local_tools": (
                "禁止本地工具（仅放行只读联网搜索；调用本地工具立即取消本轮）"
                if grp_web_ok
                else "禁止本地工具与联网搜索（仅纯聊天）"
            ),
            "web_search": "允许" if grp_web_ok else "已关闭",
            "approval": "包装层静默拦截，群里不弹确认",
            "privileged": False,
        },
        {
            "scope": "普通用户私聊",
            "session_pattern": "qq:<USER_ID>",
            "workdir": "chat-sandbox/",
            "local_tools": (
                "禁止本地工具（仅放行只读联网搜索；调用本地工具立即取消本轮）"
                if bot_permissions.is_allowed("web_search", actor_role="member", is_dm=True, policy=pol)
                else "禁止本地工具与联网搜索（仅纯聊天）"
            ),
            "web_search": "允许" if bot_permissions.is_allowed("web_search", actor_role="member", is_dm=True, policy=pol) else "已关闭",
            "approval": "包装层静默拦截，不弹确认",
            "privileged": False,
        },
    ]

    return {
        "workspace_dir": WORKSPACE_DIR,
        "sandbox_dir": SANDBOX_DIR,
        "backup_dir": BACKUP_DIR,
        "workspace_files": workspace_files,
        "sandbox_files": sandbox_files,
        "sandbox_clean": len(sandbox_extra) == 0,
        "sandbox_extra_files": sandbox_extra,
        "backups": backups,
        "permissions": permissions,
        "admin_dm_turbo": turbo,
    }


_NON_SECRET_PREVIEW_EXTS = (".md", ".py", ".js", ".css", ".html", ".svg", ".patch", ".csv")


def _redact_preview_secrets(filename, text):
    low = str(filename or "").lower().strip()
    base_ext = os.path.splitext(low)[1]
    is_env = low.endswith(".env") or ".env." in low
    is_toml = low.endswith(".toml") or ".toml." in low
    is_json = low.endswith(".json") or ".json." in low
    is_yaml = low.endswith((".yml", ".yaml")) or ".yml." in low or ".yaml." in low
    is_shell = low.endswith((".sh", ".command", ".bash", ".zsh", ".ps1", ".bat", ".cmd"))
    is_log = low.endswith((".log", ".ini", ".cfg", ".conf", ".txt"))
    # Also run generic secret redaction on .bak / unknown / extensionless backup files (SYS-L2)
    is_generic_backup = (
        not (is_env or is_toml or is_json or is_yaml or is_shell or is_log)
        and base_ext not in _NON_SECRET_PREVIEW_EXTS
    )

    if not (is_env or is_toml or is_json or is_yaml or is_shell or is_log or is_generic_backup):
        return text, False

    redacted = False
    work_text = text

    # Multi-line / single-line triple-quoted TOML secret strings must be scrubbed before line splitting.
    if is_toml or is_generic_backup:
        def _repl_toml_triple(m):
            nonlocal redacted
            inner = m.group(2)
            stripped = inner.strip()
            if not stripped or _is_masked_placeholder(stripped):
                return m.group(0)
            redacted = True
            masked = "••••••••" if ("\n" in inner or "\r" in inner) else _mask_secret(stripped)
            return f"{m.group(1)}{masked}{m.group(3)}"

        work_text = _REDACT_TOML_TDQ_RE.sub(_repl_toml_triple, work_text)
        work_text = _REDACT_TOML_TSQ_RE.sub(_repl_toml_triple, work_text)

    out = []
    for line in work_text.splitlines(True):
        orig = line
        nl = "\n" if line.endswith("\n") else ""
        body = line[:-1] if nl else line
        if body.endswith("\r"):
            body = body[:-1]
            nl = "\r\n"
        orig_body = body

        if is_env or is_shell or is_log or is_generic_backup:
            m1 = _REDACT_ENV_RE.match(body)
            if m1 and m1.group(2).strip():
                raw_v = m1.group(2).strip()
                # Strip surrounding quotes when masking so quotes don't leak characters
                unq = raw_v[1:-1] if (len(raw_v) >= 2 and raw_v[0] == raw_v[-1] and raw_v[0] in ('"', "'")) else raw_v
                if unq and not _is_masked_placeholder(unq):
                    out.append(f"{m1.group(1)}{_mask_secret(unq)}{nl}")
                    redacted = True
                    continue

        if is_toml or is_generic_backup:
            m2 = _REDACT_TOML_DQ_RE.match(body)
            if m2 and m2.group(2).strip() and not _is_masked_placeholder(m2.group(2)):
                body = f"{m2.group(1)}{_mask_secret(m2.group(2).strip())}{m2.group(3)}"
                redacted = True
            else:
                m3 = _REDACT_TOML_SQ_RE.match(body)
                if m3 and m3.group(2).strip() and not _is_masked_placeholder(m3.group(2)):
                    body = f"{m3.group(1)}{_mask_secret(m3.group(2).strip())}{m3.group(3)}"
                    redacted = True

            def _repl_toml_inline(m):
                nonlocal redacted
                val = m.group(2).strip()
                if not val or _is_masked_placeholder(val):
                    return m.group(0)
                redacted = True
                return f"{m.group(1)}{_mask_secret(val)}{m.group(3)}"

            body = _REDACT_TOML_INLINE_DQ_RE.sub(_repl_toml_inline, body)
            body = _REDACT_TOML_INLINE_SQ_RE.sub(_repl_toml_inline, body)

        if is_yaml or is_generic_backup:
            my = _REDACT_YAML_KV_RE.match(body)
            if my and my.group(3).strip() and not _is_masked_placeholder(my.group(3)):
                if my.group(2) or my.group(3).strip().lower() not in ("true", "false", "null", "~"):
                    body = f"{my.group(1)}{my.group(2)}{_mask_secret(my.group(3).strip())}{my.group(4)}"
                    redacted = True

        if is_json or is_generic_backup:
            new_body = _REDACT_JSON_KV_RE.sub(
                lambda m: m.group(0)
                if _is_masked_placeholder(m.group(2))
                else f"{m.group(1)}{_mask_secret(m.group(2).strip())}{m.group(3)}",
                body,
            )
            if new_body != body:
                body = new_body
                redacted = True

        # Always run generic log/URL-userinfo/Bearer/KV secret redaction as a fallback pass (including .env & .toml)
        scrubbed = redact_log_secrets(body)
        if scrubbed != body:
            body = scrubbed
            redacted = True

        out.append((body + nl) if body != orig_body else orig)
    return "".join(out), redacted


_ROOT_DIR_MAP = {key: path for key, _, path in _ALLOWED_BROWSER_ROOTS}


def read_workspace_file(rel_path, root=""):
    clean = str(rel_path or "").strip().lstrip("/")
    root_key = str(root or "").strip()
    if not clean or ".." in clean.split("/") or "\\" in clean:
        raise StoreError("非法文件路径")

    parts = [p for p in clean.split("/") if p]
    if not parts or any(p in (".", "..") or ":" in p for p in parts):
        raise StoreError("非法文件路径")

    if root_key:
        if root_key not in _ROOT_DIR_MAP:
            raise StoreError("不支持的根目录", status_code=403)
        base_dir = _ROOT_DIR_MAP[root_key]
        # Avoid double prefix if caller passes root="workspace" & path="workspace/GEMINI.md"
        sub_parts = parts[1:] if (len(parts) > 1 and parts[0] == root_key) else parts
        target = os.path.join(base_dir, *sub_parts)
        if not _is_confined(target, base_dir):
            raise StoreError("路径越界，禁止访问", status_code=403)
        display_path = _posix_relpath(target, PROJECT_DIR)
    else:
        target = os.path.join(PROJECT_DIR, *parts)
        allowed = any(_is_confined(target, rpath) for _, _, rpath in _ALLOWED_BROWSER_ROOTS)
        if not allowed:
            raise StoreError("仅允许预览 workspace/、chat-sandbox/、docs/ 与 backup/ 目录下的文件", status_code=403)
        display_path = "/".join(parts)

    real_target = os.path.realpath(target)
    sandbox_dot_agents = os.path.join(_ROOT_DIR_MAP.get("chat-sandbox", ""), ".agents")
    if (
        os.path.basename(target).lower() == "mcp_config.json"
        or os.path.basename(real_target).lower() == "mcp_config.json"
        or (
            sandbox_dot_agents
            and _is_confined(real_target, sandbox_dot_agents)
            and os.path.basename(real_target) != "hajimi-chat.md"
        )
    ):
        raise StoreError("禁止预览内部运行时 MCP 配置文件", status_code=403)
    if not os.path.isfile(real_target):
        raise NotFoundError(f"找不到文件：{display_path}")

    size = os.path.getsize(real_target)
    truncated = size > MAX_PREVIEW_BYTES
    with open(real_target, "rb") as f:
        raw = f.read(MAX_PREVIEW_BYTES)

    # Detect binary content
    if b"\x00" in raw[:4096]:
        return {
            "path": display_path,
            "name": os.path.basename(target),
            "size": size,
            "mtime": _mtime_iso(real_target),
            "binary": True,
            "truncated": truncated,
            "redacted": False,
            "content": "",
        }

    text = raw.decode("utf-8", errors="replace")
    text, redacted = _redact_preview_secrets(os.path.basename(real_target), text)
    if not redacted and real_target != os.path.abspath(target):
        text, redacted = _redact_preview_secrets("symlink.bak", text)

    return {
        "path": display_path,
        "name": os.path.basename(target),
        "size": size,
        "mtime": _mtime_iso(target),
        "binary": False,
        "truncated": truncated,
        "redacted": redacted,
        "content": text,
    }


# ---------------------------------------------------------------------------
# Bot Permissions Store (`data/bot_permissions.json`, hot-reloaded)
# ---------------------------------------------------------------------------

def get_permissions_state(napcat_groups=None, bot_roles=None):
    """Build complete permissions payload for Web UI (hot-reloaded from disk)."""
    pol = bot_permissions.load_policy(force=True)
    env = _env_with_defaults()
    roles_map = bot_roles if isinstance(bot_roles, dict) else {}
    with bot_plugins.host_custom_plugins_disabled():
        plugin_cfg = bot_plugins.load_config(force=True)
    wl_enabled = _bool_flag(env.get("GROUP_WHITELIST_ENABLED", "0"), False)
    wl_ids = _split_csv(env.get("GROUP_WHITELIST_IDS", ""))
    wl_set = set(wl_ids)
    try:
        wb_toml = read_workbench_toml()
    except Exception:
        wb_toml = {}
    require_mention = bool(wb_toml.get("require_mention", False))

    napcat_by_id = {}
    for g in (napcat_groups or []):
        if isinstance(g, dict) and g.get("group_id"):
            napcat_by_id[str(g["group_id"])] = g

    policy_groups = pol.get("groups") or {}
    all_gids = []
    seen = set()
    for g in (napcat_groups or []):
        gid = str(g.get("group_id") or "").strip()
        if gid and gid not in seen:
            seen.add(gid)
            all_gids.append(gid)
    for gid in sorted(policy_groups.keys()):
        if gid not in seen:
            seen.add(gid)
            all_gids.append(gid)

    global_listening_res = bot_permissions.resolve_group_listening(
        None, policy=pol, env_overrides=env, plugin_cfg=plugin_cfg
    )

    groups_out = []
    override_groups_count = 0
    override_rules_count = 0
    muted_groups_count = 0
    listening_override_groups_count = 0
    for gid in all_gids:
        ng = napcat_by_id.get(gid)
        pg = policy_groups.get(gid) or {}
        overrides = pg.get("overrides") if isinstance(pg.get("overrides"), dict) else {}
        enabled = bot_permissions.is_group_enabled(gid, policy=pol)
        admins = bot_permissions.get_group_admins(gid, policy=pol)
        limits_ov = dict(pg.get("limits") or {}) if isinstance(pg.get("limits"), dict) else {}
        listening_res = bot_permissions.resolve_group_listening(
            gid, policy=pol, env_overrides=env, plugin_cfg=plugin_cfg
        )
        listening_ov = listening_res["overrides"]
        custom_count = (
            len(overrides)
            + len(limits_ov)
            + len(listening_ov)
            + (0 if enabled else 1)
            + (1 if admins else 0)
        )
        if custom_count > 0:
            override_groups_count += 1
            override_rules_count += custom_count
        if not enabled:
            muted_groups_count += 1
        if listening_ov:
            listening_override_groups_count += 1
        gname = (
            (ng.get("group_name") if ng else "")
            or pg.get("label")
            or f"群 {gid}"
        )
        groups_out.append({
            "group_id": gid,
            "group_name": gname,
            "label": pg.get("label") or "",
            "member_count": int(ng.get("member_count") or 0) if ng else 0,
            "in_napcat": bool(ng),
            "bot_role": roles_map.get(gid, "unknown"),
            "enabled": enabled,
            "whitelist_blocked": bool(wl_enabled and gid not in wl_set),
            "admins": admins,
            "override_count": custom_count,
            "cap_override_count": len(overrides),
            "listening_override_count": len(listening_ov),
            "limit_override_count": len(limits_ov),
            "overrides": overrides,
            "effective": bot_permissions.get_effective_matrix(group_id=gid, policy=pol),
            "limits": limits_ov,
            "effective_limits": bot_permissions.get_limits(pol, group_id=gid),
            "listening": listening_ov,
            "effective_listening": listening_res["values"],
            "effective_listening_values": listening_res.get("effective_values") or listening_res["values"],
            "plugin_master": listening_res.get("plugin_master") or {},
        })

    glob = pol.get("global") or {}
    enabled_global = sum(
        1 for c in bot_permissions.CAPABILITY_CATALOG
        if (glob.get(c["id"]) or {}).get("enabled")
    )
    high_risk_enabled = sum(
        1 for c in bot_permissions.CAPABILITY_CATALOG
        if c["risk"] in ("high", "critical")
        and (glob.get(c["id"]) or {}).get("enabled")
    )

    plugin_status = {}
    with bot_plugins.host_custom_plugins_disabled():
        for c in bot_permissions.CAPABILITY_CATALOG:
            cap_id = c["id"]
            owner = bot_plugins.get_capability_plugin(cap_id)
            if owner is not None:
                plugin_status[cap_id] = {
                    "plugin_id": owner.id,
                    "plugin_name": owner.name,
                    "enabled": bot_plugins.is_enabled(owner.id, config=plugin_cfg),
                }

    return {
        "policy": pol,
        "catalog": bot_permissions.CAPABILITY_CATALOG,
        "categories": bot_permissions.CAPABILITY_CATEGORIES,
        "roles": bot_permissions.ROLE_META,
        "limit_specs": bot_permissions.LIMIT_SPECS,
        "group_limit_specs": [
            s for s in bot_permissions.LIMIT_SPECS if s["key"] in bot_permissions.GROUP_LIMIT_KEYS
        ],
        "listening_specs": bot_permissions.GROUP_LISTENING_SPECS,
        "listening_presets": bot_permissions.GROUP_LISTENING_PRESETS,
        "global_listening": global_listening_res["values"],
        "global_listening_effective": global_listening_res.get("effective_values") or global_listening_res["values"],
        "global_plugin_master": global_listening_res.get("plugin_master") or {},
        "templates": bot_permissions.PERMISSION_TEMPLATES,
        "groups": groups_out,
        "whitelist": {
            "enabled": wl_enabled,
            "group_ids": wl_ids,
        },
        "plugin_status": plugin_status,
        "env_flags": {
            "BOT_QQ_ID": str(env.get("BOT_QQ_ID") or "").strip(),
            "ADMIN_QQ_IDS": _split_csv(env.get("ADMIN_QQ_IDS", "")),
            "ADMIN_DM_TURBO": _bool_flag(env.get("ADMIN_DM_TURBO", "1"), True),
            "REPEAT_ENABLED": _bool_flag(env.get("REPEAT_ENABLED", "1"), True),
            "REPEAT_PHOTOS": _bool_flag(env.get("REPEAT_PHOTOS", "1"), True),
            "FORWARD_LONG_MSG_GROUP": _bool_flag(env.get("FORWARD_LONG_MSG_GROUP", "1"), True),
            "FORWARD_LONG_MSG_DM": _bool_flag(env.get("FORWARD_LONG_MSG_DM", "0"), False),
            "require_mention": require_mention,
        },
        "summary": {
            "total_capabilities": len(bot_permissions.CAPABILITY_CATALOG),
            "enabled_global": enabled_global,
            "high_risk_enabled": high_risk_enabled,
            "override_groups": override_groups_count,
            "override_rules": override_rules_count,
            "muted_groups": muted_groups_count,
            "listening_override_groups": listening_override_groups_count,
            "updated_at": pol.get("updated_at") or "",
            "hot_reload": True,
        },
        "file_path": _posix_relpath(bot_permissions.get_permissions_file(), PROJECT_DIR),
    }


def update_permissions(payload):
    if not isinstance(payload, dict):
        raise StoreError("无效的权限更新请求")
    if "global" in payload and not isinstance(payload["global"], dict):
        raise StoreError("global 必须是对象")
    if "limits" in payload and not isinstance(payload["limits"], dict):
        raise StoreError("limits 必须是对象")
    if "groups" in payload and not isinstance(payload["groups"], dict):
        raise StoreError("groups 必须是对象")

    def _mutate(cur):
        merged = dict(cur)
        if "global" in payload:
            new_glob = copy.deepcopy(cur.get("global") or {})
            for cid, patch_entry in payload["global"].items():
                if isinstance(patch_entry, dict) and isinstance(new_glob.get(cid), dict):
                    merged_cap = copy.deepcopy(new_glob[cid])
                    if "enabled" in patch_entry and patch_entry["enabled"] is not None:
                        merged_cap["enabled"] = patch_entry["enabled"]
                    if isinstance(patch_entry.get("roles"), dict):
                        roles_cur = dict(merged_cap.get("roles") or {})
                        roles_cur.update(patch_entry["roles"])
                        merged_cap["roles"] = roles_cur
                    new_glob[cid] = merged_cap
                else:
                    new_glob[cid] = patch_entry
            merged["global"] = new_glob
        if "limits" in payload:
            new_lim = dict(cur.get("limits") or {})
            new_lim.update(payload["limits"])
            merged["limits"] = new_lim
        if "groups" in payload:
            merged["groups"] = payload["groups"]
        return merged

    try:
        return bot_permissions.mutate_policy(_mutate)
    except ValueError as exc:
        raise StoreError(str(exc), status_code=400)


def update_group_permissions(group_id, payload):
    gid = str(group_id or "").strip()
    if not bot_permissions.is_valid_group_id(gid):
        raise StoreError("群号格式无效（需为 5~15 位纯数字）")
    if not isinstance(payload, dict):
        raise StoreError("无效的群权限更新请求")

    if "admins" in payload and payload.get("admins") is not None and not isinstance(payload.get("admins"), (list, str)):
        raise StoreError("admins 必须是数组或逗号分隔字符串")
    if "overrides" in payload and payload.get("overrides") is not None and not isinstance(payload.get("overrides"), dict):
        raise StoreError("overrides 必须是对象")
    if "limits" in payload and payload.get("limits") is not None and not isinstance(payload.get("limits"), dict):
        raise StoreError("limits 必须是对象")
    if "listening" in payload and payload.get("listening") is not None and not isinstance(payload.get("listening"), dict):
        raise StoreError("listening 必须是对象")

    def _mutate(cur):
        groups = dict(cur.get("groups") or {})
        existing = dict(groups.get(gid) or {})

        if "label" in payload:
            label = str(payload.get("label") or "").strip()
        else:
            label = str(existing.get("label") or "").strip()

        if "enabled" in payload and payload.get("enabled") is not None:
            enabled = bot_permissions._to_bool(payload.get("enabled"), True)
        else:
            enabled = bool(existing.get("enabled", True))

        if "admins" in payload:
            admins = [] if payload.get("admins") is None else payload.get("admins")
        else:
            admins = existing.get("admins") or []

        if "overrides" in payload and payload.get("overrides") is not None:
            overrides = payload.get("overrides")
        else:
            overrides = existing.get("overrides") or {}

        if "limits" in payload and payload.get("limits") is not None:
            limits = payload.get("limits")
        else:
            limits = existing.get("limits") or {}

        if "listening" in payload and payload.get("listening") is not None:
            listening = payload.get("listening")
        else:
            listening = existing.get("listening") or {}

        groups[gid] = {
            "label": label,
            "enabled": enabled,
            "admins": admins,
            "overrides": overrides,
            "limits": limits,
            "listening": listening,
        }
        cur["groups"] = groups
        return cur

    try:
        return bot_permissions.mutate_policy(_mutate)
    except ValueError as exc:
        raise StoreError(str(exc), status_code=400)


def delete_group_permissions(group_id):
    gid = str(group_id or "").strip()
    if not bot_permissions.is_valid_group_id(gid):
        raise StoreError("群号格式无效")
    removed_flag = [False]

    def _mutate(cur):
        groups = dict(cur.get("groups") or {})
        removed_flag[0] = gid in groups
        groups.pop(gid, None)
        cur["groups"] = groups
        return cur

    try:
        saved = bot_permissions.mutate_policy(_mutate)
    except ValueError as exc:
        raise StoreError(str(exc), status_code=400)
    return {"removed": removed_flag[0], "group_id": gid, "policy": saved}


def apply_permissions_template(template_id, keep_groups=True, keep_limits=True):
    try:
        return bot_permissions.apply_template(
            template_id,
            keep_groups=bool(keep_groups),
            keep_limits=bool(keep_limits),
        )
    except ValueError as exc:
        raise StoreError(str(exc), status_code=400)


def reset_permissions(keep_groups=False):
    def _mutate(cur):
        nxt = bot_permissions.default_policy()
        if keep_groups:
            nxt["groups"] = cur.get("groups") or {}
        return nxt

    try:
        return bot_permissions.mutate_policy(_mutate)
    except ValueError as exc:
        raise StoreError(str(exc), status_code=400)


def evaluate_permission(payload):
    if not isinstance(payload, dict):
        raise StoreError("无效的权限试算请求")
    cap = str(payload.get("capability") or "").strip()
    role = str(payload.get("actor_role") or "member").strip().lower()
    is_dm = bool(payload.get("is_dm", False))
    gid = str(payload.get("group_id") or "").strip() if not is_dm else ""
    if "is_global_admin" in payload and payload.get("is_global_admin") is not None:
        raw_iga = payload.get("is_global_admin")
        if isinstance(raw_iga, bool):
            is_global_admin = raw_iga
        elif isinstance(raw_iga, str):
            is_global_admin = raw_iga.strip().lower() in ("1", "true", "yes", "on")
        else:
            is_global_admin = bool(raw_iga)
    else:
        is_global_admin = (role == "admin")
    if not cap:
        raise StoreError("请指定要试算的能力 ID")
    pol = bot_permissions.load_policy(force=True)
    res = bot_permissions.check_permission(
        cap,
        actor_role=role,
        group_id=gid or None,
        is_dm=is_dm,
        policy=pol,
        is_global_admin=is_global_admin,
    )
    res["effective"] = bot_permissions.resolve_capability(cap, group_id=gid or None, policy=pol)
    return res


# ---------------------------------------------------------------------------
# Modular Plugin Management Store (`data/bot_plugins.json`, hot-reloaded)
# ---------------------------------------------------------------------------

def _attach_sandbox_sync_result(
    state: Dict[str, Any], synced: bool, err: str
) -> Dict[str, Any]:
    if err:
        state["sandbox_synced"] = False
        state["sandbox_sync_error"] = err
    else:
        state["sandbox_synced"] = bool(synced and state.get("sandbox_synced", True))
        state["sandbox_sync_error"] = ""
    return state


def _finish_plugin_mutation() -> Dict[str, Any]:
    synced, err = _sync_sandbox_with_plugins()
    return _attach_sandbox_sync_result(get_plugins_state(force=True), synced, err)


def get_plugins_state(force: bool = False) -> Dict[str, Any]:
    """Build complete plugin management state for WebUI「插件管理」."""
    disk_env = parse_bot_env()
    raw_env = _env_with_defaults(disk_env)
    env_map = {k: str(v) for k, v in raw_env.items() if not _SECRET_KEY_RE.search(k)}
    gem_text, gem_exists = _read_text_optional(GEMINI_PATH)
    sb_text, sb_exists = _read_text_optional(SANDBOX_GEMINI_PATH)

    prompt_mode = _resolve_prompt_mode(disk_env)
    with bot_plugins.host_custom_plugins_disabled():
        ui_kwargs: Dict[str, Any] = {
            "env_map": env_map,
            "workspace_gemini_text": gem_text,
            "force": bool(force),
            "prompt_mode": prompt_mode,
        }
        try:
            sig_params = inspect.signature(bot_plugins.build_ui_state).parameters
            if "include_follow_repeat" in sig_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
            ):
                ui_kwargs["include_follow_repeat"] = False
        except (TypeError, ValueError):
            pass
        state = bot_plugins.build_ui_state(**ui_kwargs)
    compiled = (
        str(
            _sandbox_sync.compile_sandbox_artifacts(
                PROJECT_DIR,
                gem_text,
                prompt_mode=prompt_mode,
                plugin_config=state.get("config"),
                prefer_disk_env=True,
                include_follow_repeat=False,
                builtins_only=True,
            )["compiled_text"]
        )
        if gem_exists
        else ""
    )
    state["sandbox_synced"] = bool(gem_exists and sb_exists and sb_text == compiled)
    state["sandbox_sync_error"] = ""
    return state


def update_plugins(body: Dict[str, Any]) -> Dict[str, Any]:
    """Bulk-update plugin toggles/settings and re-compile chat-sandbox/GEMINI.md."""
    if not isinstance(body, dict) or not isinstance(body.get("plugins"), dict):
        raise StoreError("无效的插件批量更新请求：缺少 plugins 对象", status_code=400)
    with bot_plugins.host_custom_plugins_disabled():
        try:
            bot_plugins.bulk_update(body["plugins"])
        except ValueError as exc:
            raise StoreError(str(exc), status_code=400)
    return _finish_plugin_mutation()


def update_single_plugin(plugin_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Update a single plugin's enabled flag and/or settings, then sync sandbox."""
    pid = str(plugin_id or "").strip()
    with bot_plugins.host_custom_plugins_disabled():
        if not pid or bot_plugins.get_plugin(pid) is None:
            raise NotFoundError(f"未知插件：{pid}")
        if not isinstance(body, dict):
            raise StoreError("无效的插件更新请求", status_code=400)
        if (
            "settings" in body
            and body.get("settings") is not None
            and not isinstance(body.get("settings"), dict)
        ):
            raise StoreError("settings 必须是对象", status_code=400)
        try:
            bot_plugins.update_plugin(
                pid,
                enabled=body.get("enabled") if "enabled" in body else None,
                settings=body.get("settings") if isinstance(body.get("settings"), dict) else None,
            )
        except ValueError as exc:
            raise StoreError(str(exc), status_code=400)
    return _finish_plugin_mutation()


def apply_plugin_preset(preset_id: str) -> Dict[str, Any]:
    """Apply a built-in plugin preset and re-compile chat-sandbox/GEMINI.md."""
    pid = str(preset_id or "").strip()
    if not pid:
        raise StoreError("请指定要应用的插件预设 preset_id", status_code=400)
    with bot_plugins.host_custom_plugins_disabled():
        try:
            bot_plugins.apply_preset(pid)
        except ValueError as exc:
            raise StoreError(str(exc), status_code=400)
    return _finish_plugin_mutation()


def reset_plugins() -> Dict[str, Any]:
    """Reset all plugins to default config atomically and re-compile chat-sandbox/GEMINI.md."""
    def _reset(cur: Dict[str, Any]) -> Dict[str, Any]:
        nxt = bot_plugins.default_config()
        nxt["registry_epoch"] = int(cur.get("registry_epoch") or 0)
        return nxt

    with bot_plugins.host_custom_plugins_disabled():
        try:
            bot_plugins.mutate_config(_reset)
        except ValueError as exc:
            raise StoreError(str(exc), status_code=400)
    return _finish_plugin_mutation()


def rescan_plugins() -> Dict[str, Any]:
    """Force re-discovery of plugins/*.py, bump registry_epoch for cross-process sync, and re-sync sandbox."""
    with bot_plugins.host_custom_plugins_disabled():
        if hasattr(bot_plugins, "rescan_plugins"):
            bot_plugins.rescan_plugins()
        else:
            bot_plugins.discover_plugins(force=True)
        bot_plugins.invalidate_cache()
    return _finish_plugin_mutation()


# ---------------------------------------------------------------------------
# Local Sticker Library Store (`sticker_library.py`)
# ---------------------------------------------------------------------------

_STICKER_ID_RE = re.compile(r"^[0-9]{1,9}\Z")
_STICKER_DATA_URL_RE = re.compile(r"^data:[^;,/]+/[^;,]+(?:;[^,]*)?;base64,", re.IGNORECASE)
_MAX_STICKER_IMAGE_BYTES = 12 * 1024 * 1024
_MAX_STICKER_BATCH_IDS = 500
_DEFAULT_STICKER_STATUS_LABELS = {
    "pending": "待标注",
    "annotating": "标注中",
    "ready": "已标注",
    "failed": "标注失败",
}


def _require_sticker_library():
    if sticker_library is None:
        raise StoreError("表情包库模块不可用", status_code=500)
    return sticker_library


def _call_sticker_api(fn, *args, **kwargs):
    sl = _require_sticker_library()
    err_cls = getattr(sl, "StickerError", None)
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        if isinstance(err_cls, type) and issubclass(err_cls, BaseException) and isinstance(exc, err_cls):
            raise StoreError(
                getattr(exc, "message", None) or str(exc) or "表情包操作失败",
                status_code=int(getattr(exc, "status_code", 400) or 400),
            )
        raise


def _validate_sticker_id(sid) -> int:
    if isinstance(sid, bool) or sid is None:
        raise StoreError("无效的表情包编号", status_code=400)
    if isinstance(sid, int):
        s = str(sid)
    elif isinstance(sid, str):
        s = sid
    else:
        raise StoreError("无效的表情包编号", status_code=400)
    if not _STICKER_ID_RE.match(s):
        raise StoreError("无效的表情包编号", status_code=400)
    return int(s)


def _validate_sticker_ids(ids) -> list:
    if not isinstance(ids, list):
        raise StoreError("ids 必须是列表", status_code=400)
    if len(ids) > _MAX_STICKER_BATCH_IDS:
        raise StoreError(f"单次最多操作 {_MAX_STICKER_BATCH_IDS} 个表情包", status_code=400)
    out = []
    seen = set()
    for item in ids:
        sid = _validate_sticker_id(item)
        if sid not in seen:
            seen.add(sid)
            out.append(sid)
    return out


def _get_sticker_plugin_info() -> Dict[str, Any]:
    with bot_plugins.host_custom_plugins_disabled():
        inst = bot_plugins.get_plugin("sticker_library")
        if inst is None:
            return {
                "enabled": False,
                "effective_enabled": False,
                "missing_requires": [],
                "settings": {},
                "installed": False,
            }
        cfg = bot_plugins.load_config(force=True)
        plugins_cfg = cfg.get("plugins") if isinstance(cfg, dict) else {}
        entry_cfg = plugins_cfg.get("sticker_library") if isinstance(plugins_cfg, dict) else None
        if isinstance(entry_cfg, dict) and "enabled" in entry_cfg:
            raw_enabled = bool(entry_cfg["enabled"])
        else:
            raw_enabled = bool(bot_plugins.is_enabled("sticker_library"))
        effective_enabled = bool(bot_plugins.is_enabled("sticker_library"))
        missing_requires = [
            req_id
            for req_id in (getattr(inst, "requires", None) or ())
            if not bot_plugins.is_enabled(req_id)
        ]
        settings = bot_plugins.get_settings("sticker_library")
    return {
        "enabled": raw_enabled,
        "effective_enabled": effective_enabled,
        "missing_requires": missing_requires,
        "settings": settings if isinstance(settings, dict) else {},
        "installed": True,
    }


def _sticker_public(entry) -> Dict[str, Any]:
    if not isinstance(entry, dict):
        return None
    out = copy.deepcopy(entry)
    sid = out.get("id", "")
    sha = str(out.get("sha256") or "")[:8]
    out["image_url"] = f"/api/stickers/{sid}/image?v={sha}"
    return out


def get_stickers_state() -> Dict[str, Any]:
    sl = _require_sticker_library()
    raw_items = _call_sticker_api(sl.list_stickers) or []
    items = [_sticker_public(e) for e in raw_items if isinstance(e, dict)]
    stats = _call_sticker_api(sl.get_stats)
    status_labels = dict(getattr(sl, "STATUS_LABELS", None) or _DEFAULT_STICKER_STATUS_LABELS)
    plugin_info = _get_sticker_plugin_info()

    bot_permissions.load_policy(force=True)
    permissions = {
        cap: bool((bot_permissions.resolve_capability(cap) or {}).get("enabled", False))
        for cap in ("send_sticker_library", "collect_sticker")
    }
    return {
        "items": items,
        "stats": stats,
        "status_labels": status_labels,
        "plugin": plugin_info,
        "permissions": permissions,
    }


def upload_sticker(body) -> Dict[str, Any]:
    sl = _require_sticker_library()
    if not isinstance(body, dict):
        raise StoreError("无效的上传请求", status_code=400)

    raw_data = body.get("data")
    if not isinstance(raw_data, str) or not raw_data.strip():
        raise StoreError("图片数据不是有效的 base64", status_code=400)

    b64_str = raw_data.strip()
    m = _STICKER_DATA_URL_RE.match(b64_str)
    if m:
        b64_str = b64_str[m.end():]
    if not b64_str:
        raise StoreError("图片数据不是有效的 base64", status_code=400)

    try:
        raw = base64.b64decode(b64_str, validate=False)
    except Exception:
        raise StoreError("图片数据不是有效的 base64", status_code=400)

    if not raw:
        raise StoreError("图片数据不是有效的 base64", status_code=400)
    if len(raw) > _MAX_STICKER_IMAGE_BYTES:
        raise StoreError("图片体积超过 12 MB 上限", status_code=413)

    raw_name = str(body.get("filename") or "").strip().replace("\\", "/")
    filename = os.path.basename(raw_name)[:80]

    plugin_info = _get_sticker_plugin_info()
    settings = plugin_info["settings"] if plugin_info.get("installed") else {}
    max_library_size = settings.get("max_library_size")

    res = _call_sticker_api(
        sl.add_sticker_bytes,
        raw,
        source="webui",
        filename=filename,
        max_library_size=max_library_size,
    )
    if not isinstance(res, dict) or not res.get("ok"):
        err_msg = (res.get("error") if isinstance(res, dict) else "") or "导入失败"
        raise StoreError(err_msg, status_code=400)

    out_res = dict(res)
    if isinstance(out_res.get("sticker"), dict):
        out_res["sticker"] = _sticker_public(out_res["sticker"])

    worker_started = False
    if out_res.get("created") and bool(settings.get("auto_annotate", True)):
        worker_started = _start_sticker_annotation_worker(sl)

    return {
        "result": out_res,
        "stats": _call_sticker_api(sl.get_stats),
        "worker_started": worker_started,
    }


def _sync_live_bot_agy_home_from_disk():
    """Keep WebUI's in-process BOT_AGY_HOME aligned with bot.env before sticker annotation."""
    disk_env = parse_bot_env()
    if "BOT_AGY_HOME" in disk_env:
        os.environ["BOT_AGY_HOME"] = str(disk_env.get("BOT_AGY_HOME") or "")
    else:
        os.environ.pop("BOT_AGY_HOME", None)


def _start_sticker_annotation_worker(sl) -> bool:
    _sync_live_bot_agy_home_from_disk()
    return bool(_call_sticker_api(sl.start_annotation_worker))


def update_sticker_entry(sid, body) -> Dict[str, Any]:
    sl = _require_sticker_library()
    sticker_id = _validate_sticker_id(sid)
    if not isinstance(body, dict):
        raise StoreError("无效的更新请求", status_code=400)
    entry = _call_sticker_api(sl.update_sticker, sticker_id, body)
    return {"sticker": _sticker_public(entry)}


def delete_sticker_entry(sid) -> Dict[str, Any]:
    sl = _require_sticker_library()
    sticker_id = _validate_sticker_id(sid)
    deleted = bool(_call_sticker_api(sl.delete_sticker, sticker_id))
    if not deleted:
        raise NotFoundError("表情包不存在")
    return {"deleted": True}


def annotate_sticker_entry(sid) -> Dict[str, Any]:
    sl = _require_sticker_library()
    sticker_id = _validate_sticker_id(sid)
    existing = _call_sticker_api(sl.get_sticker, sticker_id)
    if not existing:
        raise NotFoundError("表情包不存在")
    _call_sticker_api(sl.mark_for_annotation, [sticker_id], force=True)
    updated = _call_sticker_api(sl.get_sticker, sticker_id) or existing
    worker_started = _start_sticker_annotation_worker(sl)
    return {
        "sticker": _sticker_public(updated),
        "worker_started": worker_started,
    }


def annotate_stickers(body) -> Dict[str, Any]:
    sl = _require_sticker_library()
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise StoreError("无效的标注请求", status_code=400)
    raw_ids = body.get("ids")
    ids = _validate_sticker_ids(raw_ids) if raw_ids is not None else None
    force = bool(body.get("force", False))
    queued = int(_call_sticker_api(sl.mark_for_annotation, ids=ids, force=force) or 0)
    worker_started = _start_sticker_annotation_worker(sl)
    return {
        "queued": queued,
        "worker_started": worker_started,
    }


def batch_stickers(body) -> Dict[str, Any]:
    sl = _require_sticker_library()
    if not isinstance(body, dict):
        raise StoreError("无效的批量操作请求", status_code=400)
    action = str(body.get("action") or "").strip().lower()
    if action not in ("delete", "enable", "disable", "annotate"):
        raise StoreError(f"不支持的批量操作：{action or '(空)'}", status_code=400)
    ids = _validate_sticker_ids(body.get("ids"))
    if not ids:
        return {"affected": 0}
    if action == "delete":
        affected = int(_call_sticker_api(sl.delete_stickers, ids) or 0)
    elif action == "enable":
        affected = int(_call_sticker_api(sl.set_enabled, ids, True) or 0)
    elif action == "disable":
        affected = int(_call_sticker_api(sl.set_enabled, ids, False) or 0)
    else:
        affected = int(_call_sticker_api(sl.mark_for_annotation, ids, force=True) or 0)
        _start_sticker_annotation_worker(sl)
    return {"affected": affected}


def read_sticker_image_bytes(sid) -> Tuple[bytes, str]:
    sl = _require_sticker_library()
    sticker_id = _validate_sticker_id(sid)
    res = _call_sticker_api(sl.read_sticker_image, sticker_id)
    if not isinstance(res, tuple) or len(res) != 2:
        raise NotFoundError("表情包图片不存在")
    raw, mime = res
    if raw is None or not isinstance(raw, (bytes, bytearray)):
        raise NotFoundError("表情包图片不存在")
    return bytes(raw), str(mime or "")

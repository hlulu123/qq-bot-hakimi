"""Load the shared bot settings file (bot.env) and provide cross-platform helpers.

bot.env is the single source of truth for settings shared by
agy-acp-wrapper.py, onebot-ws-guard.py, user_memory.py, bot_runner.py,
setup_wizard.py, webui, and helper scripts. Values already present in the
environment win over the file, so a caller can still override one setting
for a single run.

Import this module before reading any settings from os.environ.
"""

import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = _SCRIPT_DIR
ENV_FILE = os.environ.get("BOT_ENV_FILE", "").strip() or os.path.join(_SCRIPT_DIR, "bot.env")

if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import file_lock  # noqa: E402

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EXPORT_PREFIX_RE = re.compile(r"^export\s+")
_WIN_EXEC_EXTS = (".exe", ".cmd", ".bat", ".com")
_TRUTHY_STRS = frozenset({"1", "true", "yes", "on", "y"})
_FALSY_STRS = frozenset({"0", "false", "no", "off", "n"})

_DANGEROUS_ENV_KEYS = frozenset({
    "PATH",
    "NODE_OPTIONS",
    "NODE_PATH",
    "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "FTP_PROXY",
    "SOCKS_PROXY",
    "CGI_HTTP_PROXY",
    "BOT_PLUGINS_DIR",
    "NAPCAT_CONFIG_DIR",
    "BOT_ENV_FILE",
    "WEBUI_HOST",
    "WEBUI_PORT",
    "WEBUI_AUTH_TOKEN",
    "WEBUI_ALLOW_REMOTE",
    "WEBUI_NO_AUTH",
    "WEBUI_REQUIRE_AUTH",
    "CC_MANAGEMENT_HOST",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "GIT_SSH_COMMAND",
    "GIT_EXEC_PATH",
    "GIT_TEMPLATE_DIR",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_EXTERNAL_DIFF",
    "GIT_PAGER",
    "SHELL",
    "ENV",
    "BASH_ENV",
    "ZDOTDIR",
    "FPATH",
    "CDPATH",
    "IFS",
    "PROMPT_COMMAND",
    "PS4",
    "CLASSPATH",
    "JAVA_TOOL_OPTIONS",
    "_JAVA_OPTIONS",
    "GRADLE_OPTS",
    "MAVEN_OPTS",
    "RUBYOPT",
    "PERL5OPT",
    "PERL5LIB",
    "EDITOR",
    "VISUAL",
    "PAGER",
    "COMSPEC",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
})
_DANGEROUS_ENV_PREFIXES = (
    "LD_",
    "DYLD_",
    "PYTHON",
    "BASH_FUNC_",
)
_DANGEROUS_ENV_SUFFIXES = (
    "_PROXY",
)

_SANDBOX_SAFE_EXACT_KEYS = frozenset({
    "LANG",
    "TERM",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "USER",
    "LOGNAME",
    "COLORTERM",
    "NO_COLOR",
    "FORCE_COLOR",
})
_SANDBOX_HOME_XDG_KEYS = frozenset({
    "HOME",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
})
_SANDBOX_WIN_SAFE_KEYS = frozenset({
    "SystemRoot",
    "SYSTEMROOT",
    "COMSPEC",
    "ComSpec",
    "PATHEXT",
    "WINDIR",
    "windir",
    "LOCALAPPDATA",
    "APPDATA",
    "USERPROFILE",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "CommonProgramFiles",
    "OS",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
})
_SANDBOX_FORBIDDEN_EXACT_KEYS = frozenset({
    "NAPCAT_TOKEN",
    "MEMORY_EMBED_API_KEY",
    "BOT_ROUTER_API_KEY",
    "BOT_ROUTER_URL",
    "ADMIN_QQ_IDS",
    "WEBUI_AUTH_TOKEN",
    "WEBUI_HOST",
    "WEBUI_PORT",
    "WEBUI_ALLOW_REMOTE",
    "BOT_QQ_ID",
    "BOT_ENV_FILE",
    "BOT_PLUGINS_DIR",
    "NAPCAT_CONFIG_DIR",
    "AGY_BIN",
    "AGY_WORK_DIR",
    "CHAT_SANDBOX_DIR",
    "USER_MEMORY_DIR",
    "USER_MEMORY_ENABLED",
    "NODE_OPTIONS",
})
_SANDBOX_FORBIDDEN_PREFIXES = (
    "BOT_",
    "MEMORY_",
    "NAPCAT_",
    "CC_",
    "GUARD_",
    "WEBUI_",
    "ADMIN_",
    "GROUP_REQUESTS_",
    "STICKER_",
    "LD_",
    "DYLD_",
    "BASH_FUNC_",
)
_SANDBOX_FORBIDDEN_SUFFIXES = (
    "_TOKEN",
    "_KEY",
    "_SECRET",
    "_PASSWORD",
    "_PASSWD",
    "_CREDENTIAL",
    "_CREDENTIALS",
    "_PROXY",
)


def is_ascii_digits(value, *, strip=False):
    """Return True iff ``value`` is a non-empty ASCII decimal digit string."""
    s = str(value if value is not None else "")
    if strip:
        s = s.strip()
    return bool(s) and s.isascii() and s.isdigit()


_is_ascii_digits = is_ascii_digits


def coerce_bool(val, default=False):
    """Coerce bool / numeric / string flag values into a boolean."""
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        if isinstance(val, float) and not math.isfinite(val):
            return default
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in _TRUTHY_STRS:
            return True
        if low in _FALSY_STRS or low == "":
            return False
    return default


_EXTERNAL_ENV_KEYS_VAR = "HAKIMI_EXTERNAL_ENV_KEYS"
_RUNNER_RUNTIME_KEYS = frozenset({
    "BOT_ENV_FILE",
    "RUNTIME_DB_PATH",
    "HAKIMI_DISABLE_HOST_CUSTOM_PLUGINS",
    "HAKIMI_EXTERNAL_ENV_KEYS",
    "PYTHONUTF8",
    "PYTHONUNBUFFERED",
    "PYTHONPATH",
})


def _live_env(path=None):
    """Return fresh ``bot.env`` merged with genuine external ``os.environ`` overrides."""
    target = path
    if target is None:
        override = os.environ.get("BOT_ENV_FILE", "").strip()
        target = override if override else ENV_FILE
    merged = parse_file(target)
    if _EXTERNAL_ENV_KEYS_VAR in os.environ:
        allowed = {
            k.strip()
            for k in os.environ.get(_EXTERNAL_ENV_KEYS_VAR, "").split(",")
            if k.strip()
        } | _RUNNER_RUNTIME_KEYS
        for k, v in os.environ.items():
            if k in allowed:
                merged[k] = v
    else:
        merged.update(os.environ)
    return merged


def int_env(name, default, env=None):
    """Read an integer (accepting numeric strings like '10' or '10.0') from env."""
    source = _live_env() if env is None else env
    raw = source.get(name, "")
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
        if not math.isfinite(val):
            return default
        return int(val)
    except (TypeError, ValueError, OverflowError):
        return default


def float_env(name, default, env=None):
    """Read a finite float from env with fallback to ``default``."""
    source = _live_env() if env is None else env
    raw = source.get(name, "")
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
        return val if math.isfinite(val) else default
    except (TypeError, ValueError):
        return default


def parse_port_int(raw, default_port):
    """Parse a valid TCP/UDP port integer (1..65535), else ``default_port``."""
    s = str(raw if raw is not None else "").strip()
    if is_ascii_digits(s):
        v = int(s)
        if 1 <= v <= 65535:
            return v
    return int(default_port)


def port_from_url(url, default_port):
    """Extract a valid port (1..65535) from a URL string, else ``default_port``."""
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
        if parsed.port and 1 <= int(parsed.port) <= 65535:
            return int(parsed.port)
    except Exception:
        pass
    return int(default_port)


def mask_secret(val, empty_label="(空)"):
    """Mask sensitive token/secret strings for safe display in logs and UI."""
    s = str(val or "").strip()
    if not s:
        return empty_label
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}****{s[-4:]}"


def _has_unsafe_env_value(value):
    s = str("" if value is None else value)
    return ("\r" in s) or ("\n" in s) or ("\x00" in s)


def is_dangerous_env_key(key):
    """Return True if ``key`` is invalid or unsafe to load/write from bot.env."""
    if not isinstance(key, str):
        return True
    k = key.strip()
    if not k or not _ENV_KEY_RE.match(k):
        return True
    up = k.upper()
    if up in _DANGEROUS_ENV_KEYS:
        return True
    if any(up.startswith(pfx) for pfx in _DANGEROUS_ENV_PREFIXES):
        return True
    if any(up.endswith(suf) for suf in _DANGEROUS_ENV_SUFFIXES):
        return True
    return False


def _is_sandbox_forbidden_env_key(key):
    if not isinstance(key, str):
        return True
    k = key.strip()
    if not k:
        return True
    up = k.upper()
    if up in _SANDBOX_FORBIDDEN_EXACT_KEYS:
        return True
    if any(up.startswith(pfx) for pfx in _SANDBOX_FORBIDDEN_PREFIXES):
        return True
    if any(up.endswith(suf) for suf in _SANDBOX_FORBIDDEN_SUFFIXES):
        return True
    return False


# ---------------------------------------------------------------------------
# bot.env parsing, formatting, and typed getters
# ---------------------------------------------------------------------------

def _parse_double_quoted(raw):
    """Parse a double-quoted env value with POSIX-compatible backslash unescaping."""
    out = []
    i = 1
    n = len(raw)
    closed = False
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in ('"', "$", "`", "\\"):
                out.append(nxt)
                i += 2
                continue
            # Preserve unknown escapes (e.g., Windows paths like "C:\Users\...") literally.
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            closed = True
            i += 1
            break
        out.append(ch)
        i += 1
    if not closed:
        return raw
    rest = raw[i:].lstrip()
    if rest and not rest.startswith("#"):
        if raw.endswith('"') and len(raw) >= 2:
            return raw[1:-1]
        return raw
    return "".join(out)


def _parse_single_quoted(raw):
    """Parse a single-quoted literal env value (no backslash escaping)."""
    end = raw.find("'", 1)
    if end == -1:
        return raw
    rest = raw[end + 1:].lstrip()
    if rest and not rest.startswith("#"):
        if raw.endswith("'") and len(raw) >= 2:
            return raw[1:-1]
        return raw
    return raw[1:end]


def _strip_unquoted_inline_comment(raw):
    """Strip an unquoted inline `# comment` only when `#` is preceded by whitespace."""
    for idx, ch in enumerate(raw):
        if ch == "#" and idx > 0 and raw[idx - 1] in (" ", "\t"):
            return raw[:idx].rstrip()
    return raw


def _parse_line(line):
    if not isinstance(line, str):
        return None
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    if _EXPORT_PREFIX_RE.match(stripped):
        stripped = _EXPORT_PREFIX_RE.sub("", stripped, count=1)
    key, raw_val = stripped.split("=", 1)
    key = key.strip()
    if not _ENV_KEY_RE.match(key):
        return None
    val_l = raw_val.lstrip()
    if not val_l:
        return key, ""
    if val_l[0] == "#":
        if raw_val and raw_val[0] in (" ", "\t"):
            return key, ""
        return key, val_l.rstrip()
    val = val_l.rstrip()
    if val[0] == '"':
        return key, _parse_double_quoted(val)
    if val[0] == "'":
        return key, _parse_single_quoted(val)
    return key, _strip_unquoted_inline_comment(val)


def parse_file(path=None):
    """Parse a bot.env file fresh from disk without mutating os.environ."""
    target = ENV_FILE if path is None else path
    data = {}
    if not target or not os.path.isfile(target):
        return data
    try:
        with open(target, "r", encoding="utf-8-sig") as f:
            for line in f:
                parsed = _parse_line(line)
                if parsed:
                    data[parsed[0]] = parsed[1]
    except OSError:
        pass
    return data


def format_env_value(value, force_quote=False):
    """Format a bot.env value cleanly so it round-trips with ``_parse_line`` and POSIX shells."""
    s = str("" if value is None else value).replace("\r", "").replace("\n", "").replace("\x00", "")
    if s == "":
        return ""
    needs_quote = force_quote or any(
        ch in s for ch in (" ", "\t", "#", '"', "'", "$", "`", ";", "&", "|", "(", ")", "<", ">")
    )
    if not needs_quote:
        return s
    # Clean double quotes when no characters need escaping
    if not any(ch in s for ch in ('"', "$", "`", "\\")):
        return f'"{s}"'
    # Clean single quotes for literal values (including Windows paths with spaces & backslashes)
    if "'" not in s:
        return f"'{s}'"
    # Fallback: double-quoted with backslash escaping matching _parse_line
    escaped = (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )
    return f'"{escaped}"'


def env_bool(name, default=False, env=None):
    """Read a boolean flag from ``env`` (default live ``bot.env`` + external ``os.environ``)."""
    source = _live_env() if env is None else env
    raw = source.get(name)
    if raw is None:
        return bool(default)
    low = str(raw).strip().lower()
    if not low:
        return bool(default)
    if low in _TRUTHY_STRS:
        return True
    if low in _FALSY_STRS:
        return False
    return bool(default)


def load(path=None):
    target = ENV_FILE if path is None else path
    try:
        with open(target, "r", encoding="utf-8-sig") as f:
            lines = f.readlines()
    except OSError:
        return False
    for line in lines:
        parsed = _parse_line(line)
        if not parsed:
            continue
        key, val = parsed
        if is_dangerous_env_key(key) or _has_unsafe_env_value(val):
            continue
        os.environ.setdefault(key, val)
    return True


# ---------------------------------------------------------------------------
# Atomic file writes (preserving permissions on POSIX)
# ---------------------------------------------------------------------------

def atomic_write_bytes(path, data, mode=None):
    """Atomically write ``data`` bytes to ``path``.

    On POSIX, if ``mode`` is ``None``, preserves the existing file's mode when
    overwriting or defaults to ``0o644`` for newly created non-secret files.
    """
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    target_mode = mode
    if target_mode is None and os.name != "nt":
        try:
            target_mode = stat.S_IMODE(os.stat(abs_path).st_mode)
        except OSError:
            target_mode = 0o644

    fd, tmp_path = tempfile.mkstemp(prefix=".botenv_", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        if target_mode is not None and os.name != "nt":
            try:
                os.chmod(tmp_path, target_mode)
            except OSError:
                pass
        file_lock.atomic_replace(tmp_path, abs_path)
        if target_mode is not None and os.name != "nt":
            try:
                os.chmod(abs_path, target_mode)
            except OSError:
                pass
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def atomic_write_text(path, content, mode=None):
    """Atomically write UTF-8 text to ``path`` (preserving mode or defaulting to 0o644)."""
    data = str(content).encode("utf-8")
    atomic_write_bytes(path, data, mode=mode)


def update_keys(updates, path=None, *, transform=None, timeout=10.0):
    """Rewrite only these keys in bot.env, keeping comments, order and mode 0o600.

    Holds the same ``bot.env.lock`` as the WebUI, so the two never overwrite each other. With
    ``transform`` (a function of the freshly parsed env returning the updates) the read and the
    write happen under one lock. Returns the updates written ({} when nothing changed).
    """
    target = os.path.abspath(os.path.expanduser(str(path or ENV_FILE)))
    with file_lock.file_lock(target + ".lock", exclusive=True, timeout=timeout):
        current = parse_file(target)
        wanted = dict(transform(dict(current)) if transform is not None else (updates or {}))
        changed = {}
        for k, v in wanted.items():
            key = str(k)
            if not _ENV_KEY_RE.match(key) or is_dangerous_env_key(key):
                raise ValueError(f"refused env key: {key}")
            val = str("" if v is None else v)
            if current.get(key) != val:
                changed[key] = val
        if not changed:
            return {}
        lines = []
        if os.path.isfile(target):
            with open(target, "r", encoding="utf-8-sig") as f:
                lines = f.readlines()
        remaining = dict(changed)
        out = []
        for line in lines:
            parsed = _parse_line(line)
            if parsed and parsed[0] in remaining:
                key = parsed[0]
                prefix = "export " if line.lstrip().startswith("export ") else ""
                out.append(f"{prefix}{key}={format_env_value(remaining.pop(key))}\n")
            else:
                out.append(line)
        if remaining:
            if out and not out[-1].endswith("\n"):
                out[-1] += "\n"
            for key, val in remaining.items():
                out.append(f"{key}={format_env_value(val)}\n")
        atomic_write_text(target, "".join(out), mode=0o600)
        return changed


# ---------------------------------------------------------------------------
# Lightweight stdlib config.toml parser & consistency checker
# ---------------------------------------------------------------------------

def _strip_toml_comment(line):
    in_quote = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote == '"' and ch == "\\":
            escaped = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "#":
            return line[:idx]
    return line


def _toml_bracket_balance(text):
    depth = 0
    in_quote = None
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if in_quote == '"' and ch == "\\":
            escaped = True
            continue
        if in_quote:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
    return depth


def _parse_toml_scalar(raw):
    s = _strip_toml_comment(raw).strip()
    if not s:
        return ""
    if s.startswith('"') and s.endswith('"') and len(s) >= 2:
        try:
            return json.loads(s)
        except Exception:
            return s[1:-1]
    if s.startswith("'") and s.endswith("'") and len(s) >= 2:
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        try:
            cleaned = re.sub(r",\s*\]$", "]", s)
            parsed = json.loads(cleaned)
            if isinstance(parsed, list):
                return parsed
        except Exception:
            pass
        items = []
        for tok in inner.split(","):
            t = tok.strip()
            if not t:
                continue
            if t.startswith('"') and t.endswith('"') and len(t) >= 2:
                try:
                    items.append(json.loads(t))
                except Exception:
                    items.append(t[1:-1])
            elif t.startswith("'") and t.endswith("'") and len(t) >= 2:
                items.append(t[1:-1])
            else:
                items.append(t)
        return items
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"[+-]?[0-9]+(?:_[0-9]+)*", s):
        return int(s.replace("_", ""))
    if re.fullmatch(r"[+-]?[0-9]+(?:_[0-9]+)*\.[0-9]+(?:_[0-9]+)*", s):
        return float(s.replace("_", ""))
    return s


def _normalize_toml_section_inner(inner):
    inner = inner.strip()
    if '"' not in inner and "'" not in inner:
        inner = re.sub(r"\s*\.\s*", ".", inner)
    return inner


def _decode_toml_multiline(raw_body, quote_seq):
    # Per TOML 1.0, a newline immediately following the opening delimiter is trimmed.
    if raw_body.startswith("\r\n"):
        raw_body = raw_body[2:]
    elif raw_body.startswith("\n"):
        raw_body = raw_body[1:]
    if quote_seq == '"""':
        # Handle line-ending backslash (trim whitespace/newlines) and basic escapes
        raw_body = re.sub(r"\\[ \t]*\r?\n[ \t\r\n]*", "", raw_body)

        def _esc(m):
            tok = m.group(0)
            if tok.startswith("\\"):
                return tok
            return {'"': '\\"', "\r": "\\r", "\n": "\\n", "\t": "\\t"}[tok]

        try:
            return json.loads('"' + re.sub(r'\\.|["\r\n\t]', _esc, raw_body) + '"')
        except Exception:
            return raw_body
    return raw_body


def parse_config_toml(path):
    """Parse sections and key/value pairs from config.toml (stdlib only, Python 3.9+).

    Supports multiline arrays, triple-quoted multiline strings, whitespace in
    ``[ section ]`` headers, underscored numeric literals, and trailing comments
    on ``[section]`` headers.
    Returns a dict mapping section headers (e.g. '', '[management]', '[[projects]]',
    '[projects.users.roles.admin]', '[projects.platforms.options]') to key->value dicts.
    """
    sections = {"": {}}
    if not path or not os.path.isfile(path):
        return sections
    current_sec = ""
    pending_key = None
    pending_val = ""
    pending_quote = None
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for raw_line in f:
                if pending_quote is not None:
                    end_idx = raw_line.find(pending_quote)
                    if end_idx >= 0:
                        pending_val += raw_line[:end_idx]
                        sections.setdefault(current_sec, {})[pending_key] = _decode_toml_multiline(
                            pending_val, pending_quote
                        )
                        pending_key = None
                        pending_val = ""
                        pending_quote = None
                    else:
                        pending_val += raw_line
                    continue
                no_comment = _strip_toml_comment(raw_line).strip()
                if pending_key is not None:
                    if no_comment:
                        pending_val += " " + no_comment
                    if _toml_bracket_balance(pending_val) <= 0:
                        sections.setdefault(current_sec, {})[pending_key] = _parse_toml_scalar(pending_val)
                        pending_key = None
                        pending_val = ""
                    continue
                if not no_comment:
                    continue
                if no_comment.startswith("[[") and no_comment.endswith("]]"):
                    current_sec = "[[" + _normalize_toml_section_inner(no_comment[2:-2]) + "]]"
                    sections.setdefault(current_sec, {})
                    continue
                if no_comment.startswith("[") and no_comment.endswith("]"):
                    current_sec = "[" + _normalize_toml_section_inner(no_comment[1:-1]) + "]"
                    sections.setdefault(current_sec, {})
                    continue
                if "=" in no_comment:
                    # Inspect raw line before comment stripping in case value is triple-quoted
                    raw_key, raw_rhs = raw_line.split("=", 1)
                    key = raw_key.strip()
                    raw_rhs_lstrip = raw_rhs.lstrip()
                    if not key:
                        continue
                    if raw_rhs_lstrip.startswith('"""') or raw_rhs_lstrip.startswith("'''"):
                        qseq = raw_rhs_lstrip[:3]
                        rest = raw_rhs_lstrip[3:]
                        end_idx = rest.find(qseq)
                        if end_idx >= 0:
                            sections.setdefault(current_sec, {})[key] = _decode_toml_multiline(
                                rest[:end_idx], qseq
                            )
                        else:
                            pending_key = key
                            pending_val = rest
                            pending_quote = qseq
                        continue
                    _, val = no_comment.split("=", 1)
                    val_s = val.strip()
                    if val_s.startswith("[") and _toml_bracket_balance(val_s) > 0:
                        pending_key = key
                        pending_val = val_s
                    else:
                        sections.setdefault(current_sec, {})[key] = _parse_toml_scalar(val_s)
    except OSError:
        pass
    return sections


def _norm_id_csv(raw):
    if isinstance(raw, (list, tuple, set)):
        raw_str = ",".join(str(x) for x in raw)
    else:
        raw_str = str(raw or "")
    cleaned = re.sub(r'[\[\]"\'\s]', "", raw_str)
    items = sorted({x for x in cleaned.split(",") if x})
    return ",".join(items)


def check_config_consistency(env, toml_cfg):
    """Validate consistency between parsed ``bot.env`` and ``config.toml`` dicts.

    Returns a list of human-readable error strings (empty if valid).
    """
    env = env or {}
    toml_cfg = toml_cfg or {}
    problems = []

    bot_qq = str(env.get("BOT_QQ_ID") or "").strip()
    if not bot_qq:
        problems.append("bot.env 里 BOT_QQ_ID 为空")
    elif not _is_ascii_digits(bot_qq):
        problems.append(f"bot.env 里 BOT_QQ_ID=[{bot_qq}] 必须是纯数字 QQ 号")

    want_admins = _norm_id_csv(env.get("ADMIN_QQ_IDS", ""))
    if not want_admins:
        problems.append("bot.env 里 ADMIN_QQ_IDS 为空")
    else:
        bad_admins = [x for x in want_admins.split(",") if not _is_ascii_digits(x)]
        if bad_admins:
            problems.append(f"bot.env 里 ADMIN_QQ_IDS 包含非数字 QQ 号：{','.join(bad_admins)}")

    proj = toml_cfg.get("[[projects]]", {}) or {}
    admin_role = toml_cfg.get("[projects.users.roles.admin]", {}) or {}
    plat_opts = toml_cfg.get("[projects.platforms.options]", {}) or {}

    cfg_admin_from = _norm_id_csv(proj.get("admin_from", ""))
    cfg_admin_role = _norm_id_csv(admin_role.get("user_ids", []))
    cfg_token = str(plat_opts.get("token", "") or "").strip()
    env_token = str(env.get("NAPCAT_TOKEN") or "").strip()

    if cfg_admin_from != want_admins:
        problems.append(
            f"config.toml admin_from=[{cfg_admin_from}] 与 bot.env ADMIN_QQ_IDS=[{want_admins}] 不一致"
        )
    if cfg_admin_role != want_admins:
        problems.append(
            f"config.toml users.roles.admin.user_ids=[{cfg_admin_role}] 与 bot.env ADMIN_QQ_IDS=[{want_admins}] 不一致"
        )
    if not env_token:
        problems.append("bot.env 里 NAPCAT_TOKEN 为空")
    elif cfg_token != env_token:
        problems.append("config.toml platforms.options.token 与 bot.env NAPCAT_TOKEN 不一致")

    return problems


# ---------------------------------------------------------------------------
# Executable & subprocess helpers
# ---------------------------------------------------------------------------

def _is_executable_file(path):
    if not path or not os.path.isfile(path):
        return False
    if os.name == "nt":
        return os.path.splitext(path)[1].lower() in _WIN_EXEC_EXTS
    return os.access(path, os.X_OK)


def _build_standard_path(base_path="", local_app="", program_files=""):
    path_parts = [p for p in str(base_path or "").split(os.pathsep) if p and not _has_unsafe_env_value(p)]
    seen = {os.path.normcase(os.path.normpath(p)) for p in path_parts}

    def _add(entry, prepend=False):
        if not entry:
            return
        expanded = os.path.expanduser(entry)
        norm = os.path.normcase(os.path.normpath(expanded))
        if norm in seen:
            return
        if os.path.isdir(expanded):
            if prepend:
                path_parts.insert(0, expanded)
            else:
                path_parts.append(expanded)
            seen.add(norm)

    if os.name == "nt":
        if local_app:
            _add(os.path.join(local_app, "agy", "bin"))
            _add(os.path.join(local_app, "Programs", "antigravity"))
        _add(os.path.join(os.path.expanduser("~"), ".local", "bin"))
        _add(os.path.join(program_files or r"C:\Program Files", "Docker", "Docker", "resources", "bin"))
    else:
        for d in (
            os.path.join(os.path.expanduser("~"), ".local", "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ):
            _add(d, prepend=False)

    return os.pathsep.join(path_parts)


def build_subprocess_env(extra=None):
    """Return a copy of os.environ with sensible cross-platform PATH additions.

    Missing system directories are appended so active virtualenvs (e.g. .venv/bin)
    keep precedence in PATH.
    """
    env = os.environ.copy()
    env["PATH"] = _build_standard_path(
        base_path=env.get("PATH", ""),
        local_app=env.get("LOCALAPPDATA", ""),
        program_files=env.get("ProgramFiles", r"C:\Program Files"),
    )
    if os.name == "nt":
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
    if extra:
        env.update(extra)
    return env


def build_sandbox_subprocess_env(extra=None, isolated_home=None):
    """Build a strictly whitelisted subprocess env stripped of all bot secrets & tokens.

    Intended for unprivileged `agy acp`, vision annotation, and background memory
    extractor subprocesses. Never leaks NAPCAT_TOKEN, MEMORY_EMBED_API_KEY,
    ADMIN_QQ_IDS, WEBUI_AUTH_TOKEN, or any `*_TOKEN`/`*_KEY`/`*_SECRET`/`*_PASSWORD`/
    `BOT_*`/`MEMORY_*`/`NAPCAT_*`/`CC_*`/`GUARD_*`/`WEBUI_*` variables.
    """
    src = os.environ
    env = {}

    for k in _SANDBOX_SAFE_EXACT_KEYS:
        if k in src and not _has_unsafe_env_value(src[k]):
            env[k] = src[k]

    for k, v in src.items():
        if (
            isinstance(k, str)
            and k.startswith("LC_")
            and _ENV_KEY_RE.match(k)
            and not _is_sandbox_forbidden_env_key(k)
            and not _has_unsafe_env_value(v)
        ):
            env[k] = v

    if os.name == "nt":
        for k in _SANDBOX_WIN_SAFE_KEYS:
            if k in src and not _has_unsafe_env_value(src[k]):
                env[k] = src[k]

    iso = str(isolated_home or "").strip()
    if iso and not _has_unsafe_env_value(iso):
        iso_abs = os.path.abspath(iso)
        env["HOME"] = iso_abs
        env["XDG_CONFIG_HOME"] = os.path.join(iso_abs, ".config")
        env["XDG_CACHE_HOME"] = os.path.join(iso_abs, ".cache")
        env["XDG_DATA_HOME"] = os.path.join(iso_abs, ".local", "share")
        if os.name == "nt":
            env["USERPROFILE"] = iso_abs
            env["LOCALAPPDATA"] = os.path.join(iso_abs, "AppData", "Local")
            env["APPDATA"] = os.path.join(iso_abs, "AppData", "Roaming")
    else:
        for k in _SANDBOX_HOME_XDG_KEYS:
            if k in src and not _has_unsafe_env_value(src[k]):
                env[k] = src[k]

    env["PATH"] = _build_standard_path(
        base_path=src.get("PATH", ""),
        local_app=src.get("LOCALAPPDATA", ""),
        program_files=src.get("ProgramFiles", r"C:\Program Files"),
    )
    if os.name == "nt":
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")

    if isinstance(extra, dict):
        for k, v in extra.items():
            if not isinstance(k, str) or not _ENV_KEY_RE.match(k):
                continue
            if _is_sandbox_forbidden_env_key(k):
                continue
            if v is None:
                continue
            sv = str(v)
            if _has_unsafe_env_value(sv):
                continue
            env[k] = sv

    # Final defense-in-depth scrub guaranteeing zero secret/bot keys survive
    for k in list(env.keys()):
        if _is_sandbox_forbidden_env_key(k):
            env.pop(k, None)

    return env


def subprocess_creationflags(detached=False):
    """Return Windows subprocess creationflags (0 on POSIX).

    Note: Never combine ``DETACHED_PROCESS`` with ``CREATE_NO_WINDOW`` — Win32
    ignores ``CREATE_NO_WINDOW`` when ``DETACHED_PROCESS`` is set, leaving the
    child without a console handle so grandchild console processes (e.g.
    ``.venv\\Scripts\\python.exe`` or ``node.exe``) spawn visible blank
    ``OpenConsole.exe`` windows on Windows 11 / Windows Terminal.
    """
    if os.name != "nt":
        return 0
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    if not detached:
        return no_win
    new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    return new_group | no_win


def hidden_popen_kwargs(detached=False):
    """Return Popen kwargs to suppress console windows on Windows ({} on POSIX)."""
    flags = subprocess_creationflags(detached=detached)
    return {"creationflags": flags} if flags else {}


_CODEBUDDY_BIN_NAMES = ("codebuddy", "cbc", "codebuddy-code", "workbuddy")


def is_codebuddy_bin_path(bin_path):
    """Return True if ``bin_path`` looks like a CodeBuddy / WorkBuddy CLI binary."""
    base = os.path.basename(str(bin_path or "").strip()).lower()
    if not base:
        return False
    stem = os.path.splitext(base)[0]
    return stem in _CODEBUDDY_BIN_NAMES or "codebuddy" in stem or "workbuddy" in stem


def is_agy_bin_path(bin_path):
    """Return True if ``bin_path`` looks like an Antigravity CLI binary."""
    base = os.path.basename(str(bin_path or "").strip()).lower()
    if not base:
        return False
    stem = os.path.splitext(base)[0]
    return stem in ("agy", "agy-pinned", "antigravity") or "antigravity" in stem or stem.startswith("agy")


def resolve_backend(explicit_bin="", env=None):
    """Return active ACP backend: ``'agy'`` (default) or ``'codebuddy'``."""
    if explicit_bin and env is None:
        if is_codebuddy_bin_path(explicit_bin):
            return "codebuddy"
        if is_agy_bin_path(explicit_bin):
            return "agy"
        return "agy"

    live = _live_env() if env is None else env
    raw_be = str(live.get("BOT_BACKEND") or "").strip().lower()
    if raw_be in ("codebuddy", "workbuddy", "cb", "wb"):
        return "codebuddy"
    if raw_be in ("agy", "antigravity", "gemini"):
        return "agy"
    if explicit_bin:
        if is_codebuddy_bin_path(explicit_bin):
            return "codebuddy"
        if is_agy_bin_path(explicit_bin):
            return "agy"
        return "agy"
    if str(live.get("CODEBUDDY_BIN") or live.get("WORKBUDDY_BIN") or "").strip():
        return "codebuddy"
    raw_agy = str(live.get("AGY_BIN") or "").strip()
    if raw_agy:
        return "codebuddy" if is_codebuddy_bin_path(raw_agy) else "agy"
    if raw_be == "auto":
        env_path = build_subprocess_env().get("PATH", "")
        if shutil.which("agy", path=env_path):
            return "agy"
        for name in ("codebuddy", "cbc", "codebuddy-code"):
            if shutil.which(name, path=env_path):
                return "codebuddy"
    return "agy"


def is_codebuddy_backend(explicit_bin="", env=None):
    return resolve_backend(explicit_bin=explicit_bin, env=env) == "codebuddy"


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


def inject_codebuddy_env(dst, env=None):
    """Pass through CodeBuddy/WorkBuddy auth & proxy vars to a CodeBuddy ACP child process."""
    src = _live_env() if env is None else env
    for key in _CODEBUDDY_PASSTHROUGH_ENV_KEYS:
        val = src.get(key)
        if val is None or not str(val).strip():
            val = os.environ.get(key)
        if val is not None and str(val).strip():
            dst[key] = str(val).strip()
    return dst


def resolve_codebuddy_bin(explicit=""):
    """Locate the CodeBuddy / WorkBuddy Code CLI binary across macOS, Linux, and Windows."""
    live = _live_env()
    raw = (explicit or live.get("CODEBUDDY_BIN", "") or live.get("WORKBUDDY_BIN", "")).strip()
    if not raw:
        raw_agy = live.get("AGY_BIN", "").strip()
        if raw_agy and is_codebuddy_bin_path(raw_agy):
            raw = raw_agy
    env_path = build_subprocess_env().get("PATH", "")

    if raw:
        expanded = os.path.expanduser(raw)
        if _is_executable_file(expanded):
            return expanded
        found = shutil.which(raw, path=env_path)
        if found:
            return found

    names = (
        ("codebuddy.cmd", "codebuddy", "cbc.cmd", "cbc", "codebuddy-code.cmd", "codebuddy-code")
        if os.name == "nt"
        else ("codebuddy", "cbc", "codebuddy-code")
    )
    for name in names:
        found = shutil.which(name, path=env_path)
        if found:
            return found

    candidates = []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "")
        local_app = os.environ.get("LOCALAPPDATA", "")
        if appdata:
            candidates.append(os.path.join(appdata, "npm", "codebuddy.cmd"))
        if local_app:
            candidates.extend([
                os.path.join(local_app, "codebuddy", "codebuddy.exe"),
                os.path.join(local_app, "Programs", "codebuddy", "codebuddy.exe"),
            ])
    else:
        candidates.extend([
            os.path.expanduser("~/.local/bin/codebuddy"),
            "/opt/homebrew/bin/codebuddy",
            "/usr/local/bin/codebuddy",
            "/usr/bin/codebuddy",
        ])

    for cand in candidates:
        if _is_executable_file(cand):
            return cand

    return raw or ("codebuddy.cmd" if os.name == "nt" else "codebuddy")


def resolve_agy_bin(explicit=""):
    """Locate the active ACP CLI binary (Antigravity ``agy`` or CodeBuddy / WorkBuddy)."""
    if explicit:
        if is_codebuddy_bin_path(explicit):
            return resolve_codebuddy_bin(explicit=explicit)
    elif resolve_backend() == "codebuddy":
        return resolve_codebuddy_bin()

    raw = (explicit or _live_env().get("AGY_BIN", "")).strip()
    env_path = build_subprocess_env().get("PATH", "")

    if raw:
        expanded = os.path.expanduser(raw)
        if _is_executable_file(expanded):
            return expanded
        found = shutil.which(raw, path=env_path)
        if found:
            return found

    for name in ("agy", "antigravity"):
        found = shutil.which(name, path=env_path)
        if found:
            return found

    candidates = []
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        user_home = os.path.expanduser("~")
        if local_app:
            candidates.extend([
                os.path.join(local_app, "agy", "bin", "agy.exe"),
                os.path.join(local_app, "agy", "bin", "agy.cmd"),
                os.path.join(local_app, "Programs", "antigravity", "agy.exe"),
            ])
        candidates.extend([
            os.path.join(user_home, ".local", "bin", "agy.exe"),
            os.path.join(user_home, ".local", "bin", "agy.cmd"),
        ])
    else:
        candidates.extend([
            os.path.expanduser("~/.local/bin/agy"),
            "/opt/homebrew/bin/agy",
            "/usr/local/bin/agy",
            "/usr/bin/agy",
        ])

    for cand in candidates:
        if _is_executable_file(cand):
            return cand

    return raw or ("agy.exe" if os.name == "nt" else "agy")


_BOT_AGY_HOME_WARNED = set()
_BOT_AGY_HOME_PROTECTED_SUBDIRS = ("data", "backup", "napcat", "workspace", "chat-sandbox")


def _has_control_chars(value):
    """True if ``value`` holds a line break or any other control character."""
    return any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in value)


def _norm_real_path(path):
    return os.path.normcase(os.path.realpath(path))


def _path_is_same_or_under(child_real, parent_real):
    try:
        return os.path.commonpath([child_real, parent_real]) == parent_real
    except ValueError:
        return False


def _bot_agy_home_boundary_error(abs_path, project_dir=PROJECT_DIR):
    """Return an error reason if ``abs_path`` is an unsafe root for ``BOT_AGY_HOME``."""
    real_path = os.path.realpath(abs_path)
    if _has_control_chars(real_path):
        return "含有换行或控制字符"
    abs_norm = os.path.normcase(abs_path)
    cand_real = os.path.normcase(real_path)
    if os.path.dirname(abs_norm) == abs_norm or os.path.dirname(cand_real) == cand_real:
        return "不能是文件系统根目录"
    user_home = os.path.expanduser("~")
    if user_home and os.path.isabs(user_home):
        home_real = _norm_real_path(user_home)
        if cand_real == home_real:
            return "不能直接使用用户主目录"
        default_gemini = _norm_real_path(os.path.join(user_home, ".gemini"))
        if _path_is_same_or_under(cand_real, default_gemini):
            return "不能指向默认的 ~/.gemini 目录"
    if project_dir:
        proj_real = _norm_real_path(project_dir)
        if _path_is_same_or_under(proj_real, cand_real):
            return "不能指向项目目录或其上级目录"
        for sub in _BOT_AGY_HOME_PROTECTED_SUBDIRS:
            sub_real = _norm_real_path(os.path.join(project_dir, sub))
            if _path_is_same_or_under(cand_real, sub_real):
                return "不能放在项目受保护子目录内"
    return ""


def is_safe_bot_agy_home_for_project(path, project_dir=PROJECT_DIR):
    """True when resolved ``path`` passes all safety boundary checks for ``project_dir``."""
    if not path:
        return False
    return not _bot_agy_home_boundary_error(path, project_dir=project_dir)


def validate_bot_agy_home(raw_value, *, project_dir=PROJECT_DIR):
    """Pure validator for ``BOT_AGY_HOME``: return ``(abs_path, error_reason)``.

    Empty / spaces-only returns ``("", "")``. Invalid values return ``("", reason)``
    without touching ``os.environ`` or writing to stderr.
    """
    raw = "" if raw_value is None else str(raw_value)
    if not raw:
        return "", ""
    if _has_control_chars(raw):
        return "", "含有换行或控制字符"
    value = raw.strip()
    if not value:
        return "", ""
    expanded = os.path.expanduser(value)
    if _has_control_chars(expanded):
        return "", "含有换行或控制字符"
    if not os.path.isabs(expanded):
        return "", "必须是绝对路径或以 ~ 开头"
    abs_path = os.path.abspath(expanded)
    reason = _bot_agy_home_boundary_error(abs_path, project_dir=project_dir)
    if reason:
        return "", reason
    return abs_path, ""


def _warn_bot_agy_home(reason):
    # The wrapper's stderr can end up quoted in a QQ chat, so the rejected value
    # (a local path) is never echoed. One line per reason per process.
    if reason in _BOT_AGY_HOME_WARNED:
        return
    _BOT_AGY_HOME_WARNED.add(reason)
    try:
        sys.stderr.write(f"[bot_env] BOT_AGY_HOME 无效（{reason}），已按未设置处理\n")
        sys.stderr.flush()
    except Exception:
        pass


def resolve_bot_agy_home():
    """Return the bot-only agy root (``BOT_AGY_HOME``) as an absolute path, or ``""``.

    Empty means "not enabled": the bot keeps sharing agy's default ``~/.gemini``.
    Relative paths, unsafe system/project roots, and values holding control characters
    are treated as empty.
    """
    path, reason = validate_bot_agy_home(_live_env().get("BOT_AGY_HOME", ""))
    if reason:
        _warn_bot_agy_home(reason)
        return ""
    return path


def agy_home_args():
    """Return the ``agy acp`` arguments selecting the bot-only root (``[]`` if unset)."""
    home = resolve_bot_agy_home()
    return ["--gemini-dir", home] if home else []


def resolve_python_bin(project_dir=_SCRIPT_DIR):
    """Prefer the project's local .venv interpreter if available; else sys.executable."""
    cands = (
        (
            os.path.join(project_dir, ".venv", "Scripts", "python.exe"),
            os.path.join(project_dir, ".venv", "bin", "python.exe"),
        )
        if os.name == "nt"
        else (os.path.join(project_dir, ".venv", "bin", "python3"),)
    )
    for venv_py in cands:
        if _is_executable_file(venv_py):
            return venv_py
    return sys.executable or ("python" if os.name == "nt" else "python3")


def resolve_cc_connect_bin(project_dir=_SCRIPT_DIR):
    """Locate the local patched cc-connect binary across macOS, Linux, and Windows."""
    candidates = []
    if os.name == "nt":
        candidates.append(os.path.join(project_dir, ".tools", "cc-connect.exe"))
    else:
        candidates.append(os.path.join(project_dir, ".tools", "cc-connect"))
    for cand in candidates:
        if _is_executable_file(cand):
            return cand
    found = shutil.which("cc-connect", path=build_subprocess_env().get("PATH", ""))
    if found:
        return found
    if os.name != "nt" and _is_executable_file("/opt/homebrew/bin/cc-connect"):
        return "/opt/homebrew/bin/cc-connect"
    return candidates[0]


def resolve_internal_ipc_secret(fallback_napcat=True):
    """Return dedicated INTERNAL_IPC_SECRET for internal HMAC channels (never written to NapCat).

    Falls back to NAPCAT_TOKEN only when INTERNAL_IPC_SECRET is unset and ``fallback_napcat`` is True.
    """
    live = _live_env()
    sec = str(live.get("INTERNAL_IPC_SECRET") or "").strip()
    if sec:
        return sec
    if fallback_napcat:
        return str(live.get("NAPCAT_TOKEN") or "").strip()
    return ""


# Never mutate os.environ at import time so hot-reloading bot.env works without restarting daemons.
LOADED = bool(parse_file())

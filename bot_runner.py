#!/usr/bin/env python3
"""Cross-platform native runner, lifecycle manager, and diagnostics CLI for the QQ Bot.

Zero external dependencies (Python 3.9+ stdlib only; macOS, Linux, Windows).

Subcommands:
    start             Run native hakimi-supervisor (hakimi-core + hakimi-worker) in foreground
    start-bg          Start native hakimi-supervisor completely in background
    stop              Stop native bot daemons (hakimi-supervisor, hakimi-core, hakimi-worker)
    stop-all          Stop native bot daemons and Web UI
    restart           Stop and start-bg (validates bot.env before stopping)
    restart-ws-guard  Hot-reload hakimi-core config & policies via Control API
    status [--json]   Show native process states, PIDs, and local port reachability
    webui <action>    Manage local Web UI (start|stop|restart|status|fg|open)
    napcat <action>   Manage NapCat container / check native reachability (up|down|status|logs)
    sync-sandbox      Atomically compile workspace/GEMINI.md -> chat-sandbox/GEMINI.md & hajimi-chat.md
    doctor            Run full environment, config, NapCat, and service diagnostics
    pin-agy           Pin verified agy CLI binary into BOT_AGY_HOME/bin/
"""

import argparse
import datetime
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser


def _configure_stdio_utf8():
    """Ensure UTF-8 stdout/stderr across Windows consoles and redirected logs."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_configure_stdio_utf8()

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)


def _peek_project_dir_from_argv(argv):
    """Inspect CLI argv for --project-dir before importing bot_env so BOT_ENV_FILE is isolated."""
    for idx, tok in enumerate(argv):
        if tok == "--project-dir" and idx + 1 < len(argv):
            return os.path.abspath(os.path.expanduser(argv[idx + 1])), True
        if tok.startswith("--project-dir="):
            val = tok.split("=", 1)[1]
            if val:
                return os.path.abspath(os.path.expanduser(val)), True
    return _SCRIPT_DIR, False


if __name__ == "__main__":
    _cli_project_dir, _cli_project_explicit = _peek_project_dir_from_argv(sys.argv[1:])
    if _cli_project_explicit:
        os.environ["BOT_ENV_FILE"] = os.path.join(_cli_project_dir, "bot.env")
    else:
        os.environ.setdefault("BOT_ENV_FILE", os.path.join(_cli_project_dir, "bot.env"))

import bot_env  # noqa: E402
from bot_core import proc_util as _proc_util  # noqa: E402
from bot_core import safe_primitives as _safe_primitives  # noqa: E402
from bot_core import sandbox_sync as _sandbox_sync  # noqa: E402
import file_lock  # noqa: E402


# ---------------------------------------------------------------------------
# Path, PID file & log rotation helpers
# ---------------------------------------------------------------------------

def _paths(project_dir):
    root = os.path.abspath(project_dir)
    data_dir = os.path.join(root, "data")
    run_dir = os.path.join(data_dir, "run")
    return {
        "root": root,
        "env": os.path.join(root, "bot.env"),
        "compose": os.path.join(root, "docker-compose.napcat.yml"),
        "data_dir": data_dir,
        "run_dir": run_dir,
        "workspace_dir": os.path.join(root, "workspace"),
        "sandbox_dir": os.path.join(root, "chat-sandbox"),
        "workspace_gemini": os.path.join(root, "workspace", "GEMINI.md"),
        "sandbox_gemini": os.path.join(root, "chat-sandbox", "GEMINI.md"),
        "napcat_webui_json": os.path.join(root, "napcat", "config", "webui.json"),
        "webui_log": os.path.join(data_dir, "webui.log"),
        "pid_webui": os.path.join(run_dir, "webui.pid"),
        "webui_token": os.path.join(run_dir, "webui.token"),
        "lifecycle_lock": os.path.join(run_dir, "lifecycle.lock"),
        "bot_lock": os.path.join(run_dir, "bot.lock"),
        "webui_lock": os.path.join(run_dir, "webui.lock"),
    }


def _now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _is_ascii_digits(val):
    return bot_env.is_ascii_digits(val, strip=True)


_parse_port_int = bot_env.parse_port_int
_atomic_write_bytes = bot_env.atomic_write_bytes
_is_executable = bot_env._is_executable_file
_mask_secret = bot_env.mask_secret
_port_from_url = bot_env.port_from_url

_LOG_MAX_BYTES = 10 * 1024 * 1024
_LOG_BACKUPS = 3


def _get_process_create_time(pid):
    """Return an OS-specific process creation timestamp token for PID reuse detection, or None."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None

    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetProcessTimes.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
            ]
            k32.GetProcessTimes.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL

            handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return None
            try:
                ct, et, kt, ut = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
                if k32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                    val = (ct.dwHighDateTime << 32) | ct.dwLowDateTime
                    return f"win:{val}"
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return None
        return None

    # Linux: /proc/<pid>/stat field 22 (starttime in jiffies since boot)
    if os.path.isdir("/proc"):
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
                raw = f.read()
            rparen = raw.rfind(")")
            if rparen != -1:
                fields = raw[rparen + 1:].split()
                if len(fields) > 19 and _is_ascii_digits(fields[19]):
                    return f"proc:{fields[19]}"
        except OSError:
            pass

    # macOS / POSIX fallback: locale & timezone-invariant ps lstart (LC_ALL=C, TZ=UTC)
    try:
        res = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            env=_proc_util.posix_ps_env(),
        )
        if res.returncode == 0:
            norm = " ".join((res.stdout or "").split())
            if norm:
                return f"lstart:{norm}"
    except Exception:
        pass
    return None


def _get_process_cmdline(pid):
    """Return the full command line of ``pid``, or None if unavailable."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None

    if os.name == "nt":
        try:
            ps_cmd = (
                f"$p = Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\"; "
                "if ($p) { $p.CommandLine }"
            )
            res = _proc_util.run_powershell_utf8(ps_cmd, timeout=4.0)
            if res.returncode == 0:
                out = (res.stdout or "").strip()
                if out:
                    return out
        except Exception:
            pass
        return None

    if os.path.isdir("/proc"):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read()
            if raw:
                return " ".join(p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p)
        except OSError:
            pass

    for col in ("command=", "args="):
        try:
            res = subprocess.run(
                ["ps", "-ww", "-o", col, "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if res.returncode == 0:
                out = (res.stdout or "").strip()
                if out:
                    return out
        except Exception:
            continue
    return None


def _read_pid_meta(path):
    """Read a JSON-metadata or legacy plain-integer .pid file.

    Returns dict {"pid", "create_time", "role", "project_dir", "legacy"} or None.
    """
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            raw = f.read().strip()
    except OSError:
        return None
    if not raw:
        return None

    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except Exception:
            return None
        if not isinstance(obj, dict):
            return None
        raw_pid = obj.get("pid")
        if isinstance(raw_pid, bool):
            return None
        try:
            pid_i = int(raw_pid)
        except (TypeError, ValueError):
            return None
        if pid_i <= 0:
            return None
        ct = obj.get("create_time")
        return {
            "pid": pid_i,
            "create_time": str(ct).strip() if ct not in (None, "") else None,
            "role": str(obj.get("role") or "").strip(),
            "project_dir": str(obj.get("project_dir") or "").strip(),
            "legacy": False,
        }

    if _is_ascii_digits(raw):
        val = int(raw)
        if val > 0:
            return {
                "pid": val,
                "create_time": None,
                "role": "",
                "project_dir": "",
                "legacy": True,
            }
    return None


def _read_pid(path):
    meta = _read_pid_meta(path)
    return meta["pid"] if meta else None


def _write_pid(path, pid, role="", project_dir="", create_time=None):
    pid_i = int(pid)
    if create_time is None:
        create_time = _get_process_create_time(pid_i)
    payload = {
        "pid": pid_i,
        "create_time": create_time,
        "role": str(role or ""),
        "project_dir": os.path.abspath(project_dir) if project_dir else "",
    }
    _atomic_write_bytes(path, (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))


def _remove_pid(path, expected_pid=None):
    try:
        if expected_pid is not None:
            cur = _read_pid(path)
            if cur is not None and cur != int(expected_pid):
                return
        if os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass


def _touch_stop_file(path):
    if not path:
        return
    try:
        _atomic_write_bytes(path, f"stop {_now_str()}\n".encode("utf-8"))
    except OSError:
        pass


def _rotate_log_if_needed(log_path, max_bytes=_LOG_MAX_BYTES, backups=_LOG_BACKUPS, force=False):
    """Rotate ``log_path`` -> ``log_path.1``..``log_path.<backups>`` if size >= ``max_bytes`` (or forced).

    Stages ``log_path`` to a temporary sibling FIRST so locked active files on Windows
    never destroy existing ``.1``..``.N`` backups.
    """
    if not log_path or backups <= 0:
        return False
    if not force:
        if max_bytes <= 0:
            return False
        try:
            if not os.path.isfile(log_path) or os.path.getsize(log_path) < max_bytes:
                return False
        except OSError:
            return False
    elif not os.path.isfile(log_path):
        return False

    stage_path = f"{log_path}.rotating.{os.getpid()}"
    try:
        file_lock.atomic_replace(log_path, stage_path)
    except OSError:
        return False

    for idx in range(backups, 1, -1):
        src = f"{log_path}.{idx - 1}"
        dst = f"{log_path}.{idx}"
        if os.path.exists(src):
            try:
                file_lock.atomic_replace(src, dst)
            except OSError:
                pass

    try:
        file_lock.atomic_replace(stage_path, f"{log_path}.1")
        return True
    except OSError:
        try:
            if not os.path.exists(log_path):
                file_lock.atomic_replace(stage_path, log_path)
        except OSError:
            pass
        return False


def _read_tail_lines(path, count=20):
    """Read the last ``count`` lines of ``path`` by seeking backward in chunks from EOF."""
    if count <= 0 or not os.path.isfile(path):
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            if pos == 0:
                return []
            buf = bytearray()
            nl_count = 0
            while pos > 0 and nl_count <= count:
                read_len = min(8192, pos)
                pos -= read_len
                f.seek(pos, os.SEEK_SET)
                chunk = f.read(read_len)
                nl_count += chunk.count(b"\n")
                buf[:0] = chunk
        return bytes(buf).decode("utf-8", errors="replace").splitlines()[-count:]
    except OSError:
        return []


def _append_log_line(path, text):
    try:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a", encoding="utf-8", errors="replace") as f:
            f.write(text if text.endswith("\n") else text + "\n")
            f.flush()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Config parsing (bot.env) & validation
# ---------------------------------------------------------------------------

def parse_bot_env(env_path):
    """Parse bot.env fresh from disk (UTF-8 with optional BOM)."""
    return bot_env.parse_file(env_path)


def validate_config(project_dir, **_ignored):
    """Validate pure-native bot.env configuration.

    Returns: (ok: bool, problems: list[str], info: dict)
    """
    p = _paths(project_dir)
    problems = []
    info = {
        "env_exists": os.path.isfile(p["env"]),
        "env": {},
    }

    if not info["env_exists"]:
        problems.append(f"找不到 {p['env']}（请先运行 setup_wizard.py 生成配置）")
        return False, problems, info

    env = parse_bot_env(p["env"])
    info["env"] = env

    bot_qq = str(env.get("BOT_QQ_ID") or "").strip()
    if not bot_qq:
        problems.append("bot.env 里 BOT_QQ_ID 为空")
    elif not _is_ascii_digits(bot_qq):
        problems.append(f"bot.env 里 BOT_QQ_ID=[{bot_qq}] 必须是纯数字 QQ 号")

    raw_admins = str(env.get("ADMIN_QQ_IDS") or "").strip()
    admin_ids = [x.strip() for x in raw_admins.split(",") if x.strip()]
    if not admin_ids:
        problems.append("bot.env 里 ADMIN_QQ_IDS 为空")
    else:
        bad_admins = [x for x in admin_ids if not _is_ascii_digits(x)]
        if bad_admins:
            problems.append(f"bot.env 里 ADMIN_QQ_IDS 包含非数字 QQ 号：{','.join(bad_admins)}")

    if not str(env.get("NAPCAT_TOKEN") or "").strip():
        problems.append("bot.env 里 NAPCAT_TOKEN 为空")

    return (len(problems) == 0), problems, info


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _is_dangerous_env_key(key):
    """Return True if ``key`` must never be injected from bot.env into child subprocesses."""
    k = str(key or "").strip()
    if not k or not _ENV_KEY_RE.match(k):
        return True
    return bool(bot_env.is_dangerous_env_key(k))


def _is_safe_env_value(val):
    """Reject control-injection characters (CR/LF/NUL) in environment values."""
    if val is None:
        return False
    s = str(val)
    return not any(ch in s for ch in ("\r", "\n", "\x00"))


def _filter_safe_env_overlay(env_dict):
    """Filter a parsed bot.env mapping, dropping dangerous env keys and CR/LF/NUL values."""
    safe = {}
    if not isinstance(env_dict, dict):
        return safe
    for k, v in env_dict.items():
        if _is_dangerous_env_key(k) or not _is_safe_env_value(v):
            continue
        safe[str(k).strip()] = str(v)
    return safe


def _build_project_env(project_dir, env_dict=None, extra=None):
    """Build subprocess environment with project's bot.env overlaid cleanly (dangerous keys filtered)."""
    p = _paths(project_dir)
    parsed = env_dict if env_dict is not None else parse_bot_env(p["env"])
    overlay = _filter_safe_env_overlay(parsed)
    overlay["BOT_ENV_FILE"] = p["env"]
    env = bot_env.build_subprocess_env(extra=overlay)

    node_bin = os.path.join(p["root"], ".tools", "node_modules", ".bin")
    if os.path.isdir(node_bin):
        cur_path = env.get("PATH", "")
        parts = [x for x in cur_path.split(os.pathsep) if x]
        norm_set = {os.path.normcase(os.path.normpath(x)) for x in parts}
        if os.path.normcase(os.path.normpath(node_bin)) not in norm_set:
            env["PATH"] = node_bin + os.pathsep + cur_path

    if extra:
        for k, v in extra.items():
            if _is_safe_env_value(v) and _ENV_KEY_RE.match(str(k or "")):
                env[str(k)] = str(v)
    return env


def _build_docker_env(env_cfg=None):
    """Build minimal environment for Docker CLI subprocesses (never leaks bot.env secrets)."""
    base_sys = bot_env.build_subprocess_env()
    allow_exact = {
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE",
        "TERM", "TMPDIR", "TEMP", "TMP", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME",
        "SSH_AUTH_SOCK", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT",
        "WINDIR", "COMSPEC", "PROGRAMFILES", "PROGRAMDATA", "SYSTEMDRIVE",
    }
    allow_prefixes = ("DOCKER_", "COMPOSE_", "ORBSTACK_", "COLIMA_", "WSL")
    minimal = {
        k: v
        for k, v in base_sys.items()
        if (k.upper() in allow_exact or any(k.upper().startswith(pref) for pref in allow_prefixes))
        and _is_safe_env_value(v)
    }
    if isinstance(env_cfg, dict):
        bot_qq = str(env_cfg.get("BOT_QQ_ID") or "").strip()
        if _is_ascii_digits(bot_qq):
            minimal["BOT_QQ_ID"] = bot_qq
    return minimal


# ---------------------------------------------------------------------------
# Cross-platform process management
# ---------------------------------------------------------------------------

def _posix_child_pids(parent_pid):
    """Return direct and descendant child PIDs of parent_pid on POSIX."""
    if os.name == "nt":
        return []
    try:
        proc = subprocess.run(["ps", "-eo", "pid=,ppid="], capture_output=True, text=True, timeout=3.0)
        if proc.returncode != 0:
            return []
        children_map = {}
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2:
                try:
                    children_map.setdefault(int(parts[1]), []).append(int(parts[0]))
                except ValueError:
                    continue
        found = []
        queue = list(children_map.get(int(parent_pid), []))
        seen = set()
        while queue:
            cur = queue.pop(0)
            if cur in seen or cur == os.getpid():
                continue
            seen.add(cur)
            found.append(cur)
            queue.extend(children_map.get(cur, []))
        return found
    except Exception:
        return []


def _is_alive_reaping(pid, proc=None):
    """Check if pid is alive, reaping zombie direct children on POSIX so wait loops exit immediately."""
    if proc is not None:
        if proc.poll() is not None:
            return False
    elif os.name != "nt":
        try:
            reaped_pid, _ = os.waitpid(int(pid), os.WNOHANG)
            if reaped_pid == int(pid):
                return False
        except OSError:
            pass
    return file_lock.is_pid_alive(pid)


_ROLE_CMD_MARKERS = {
    "hakimi-supervisor": (("hakimi.daemons.runner", "bot_runner.py"), "--project-dir"),
    "hakimi-core": ("hakimi.daemons.core", "--project-dir"),
    "hakimi-worker": ("hakimi.daemons.worker", "--project-dir"),
    "webui": ("webui.server", ""),
}

_BOT_RUNNER_NON_START_SUBCMDS_RE = re.compile(
    r"(?:^|\s)(?:start-bg|stop|stop-all|restart|restart-ws-guard|status|webui|napcat|sync-sandbox|doctor|pin-agy)(?:\s|$)"
)
_BOT_RUNNER_START_SUBCMD_RE = re.compile(r"(?:^|\s)start(?:\s|$)")


def _cmdline_matches_role_and_project(cmdline, role="", project_dir=""):
    """Verify a live process command line matches expected native role and project directory."""
    cmd_norm = os.path.normcase(str(cmdline or ""))
    if not cmd_norm:
        return False

    proj_norms = set()
    if project_dir:
        proj_norms.add(os.path.normcase(os.path.abspath(project_dir)))
        proj_norms.add(os.path.normcase(os.path.realpath(project_dir)))

    r = str(role or "").strip()
    if r in _ROLE_CMD_MARKERS:
        marker_spec, flag_hint = _ROLE_CMD_MARKERS[r]
        markers = (marker_spec,) if isinstance(marker_spec, str) else tuple(marker_spec)
        matched = [os.path.normcase(m) for m in markers if m and os.path.normcase(m) in cmd_norm]
        if not matched:
            return False
        if (
            r == "hakimi-supervisor"
            and os.path.normcase("hakimi.daemons.runner") not in cmd_norm
            and all(m == os.path.normcase("bot_runner.py") for m in matched)
        ):
            idx = cmd_norm.find(os.path.normcase("bot_runner.py"))
            tail = cmd_norm[idx + len("bot_runner.py"):] if idx >= 0 else cmd_norm
            if _BOT_RUNNER_NON_START_SUBCMDS_RE.search(tail) or not _BOT_RUNNER_START_SUBCMD_RE.search(tail):
                return False
        if flag_hint and proj_norms:
            if any(pn in cmd_norm for pn in proj_norms):
                return True
            if flag_hint in cmd_norm:
                return False
        return True

    if proj_norms:
        return any(pn in cmd_norm for pn in proj_norms)
    return True


def _verify_pid_identity(pid, expected_meta=None, expected_role="", expected_project_dir="", proc=None):
    """Verify ``pid`` still belongs to the expected managed process (prevents PID reuse kills)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if proc is not None and getattr(proc, "pid", None) == pid:
        return proc.poll() is None

    role = str(expected_role or (expected_meta or {}).get("role") or "").strip()
    proj = str(expected_project_dir or (expected_meta or {}).get("project_dir") or "").strip()
    want_ct = (expected_meta or {}).get("create_time")

    ct_verified = False
    if want_ct:
        live_ct = _get_process_create_time(pid)
        if live_ct is not None:
            if str(live_ct) != str(want_ct):
                return False
            ct_verified = True

    cmdline = _get_process_cmdline(pid)
    if cmdline is not None:
        return _cmdline_matches_role_and_project(cmdline, role=role, project_dir=proj)

    if ct_verified:
        return True
    if expected_meta is not None or role or proj:
        return False
    return True


def _is_managed_pid_alive(pid_path, role="", project_dir=""):
    """Read ``pid_path`` and return ``(pid, meta)`` iff the live process matches expected identity."""
    meta = _read_pid_meta(pid_path)
    if not meta:
        return None, None
    pid = meta["pid"]
    if not file_lock.is_pid_alive(pid):
        return None, None
    if not _verify_pid_identity(pid, expected_meta=meta, expected_role=role, expected_project_dir=project_dir):
        return None, None
    return pid, meta


def terminate_pid(
    pid,
    timeout=15.0,
    tree=False,
    proc=None,
    expected_meta=None,
    expected_role="",
    expected_project_dir="",
    stop_file=None,
):
    """Cross-platform graceful -> forceful process termination with PID reuse protection.

    Returns True if the process is no longer alive (or refused due to PID identity mismatch).
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return True
    if pid <= 0 or pid == os.getpid():
        return True
    if not _is_alive_reaping(pid, proc=proc):
        return True

    if expected_meta is not None or expected_role or expected_project_dir:
        if not _verify_pid_identity(
            pid,
            expected_meta=expected_meta,
            expected_role=expected_role,
            expected_project_dir=expected_project_dir,
            proc=proc,
        ):
            return True

    timeout = max(0.5, float(timeout))
    if stop_file:
        _touch_stop_file(stop_file)

    if os.name != "nt":
        targets = (list(reversed(_posix_child_pids(pid))) + [pid]) if tree else [pid]
        pgid = None
        if tree:
            try:
                cand_pgid = os.getpgid(pid)
                if cand_pgid == pid and cand_pgid != os.getpgrp():
                    pgid = cand_pgid
            except OSError:
                pgid = None

        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass
        for tpid in targets:
            try:
                os.kill(tpid, signal.SIGTERM)
            except OSError:
                pass

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not _is_alive_reaping(pid, proc=proc):
                if not tree or not any(file_lock.is_pid_alive(c) for c in targets if c != pid):
                    return True
            time.sleep(0.15)

        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        for tpid in targets:
            if _is_alive_reaping(tpid, proc=proc if tpid == pid else None):
                try:
                    os.kill(tpid, signal.SIGKILL)
                except OSError:
                    pass

        kill_deadline = time.monotonic() + 2.0
        while time.monotonic() < kill_deadline:
            if not _is_alive_reaping(pid, proc=proc):
                return True
            time.sleep(0.1)
        return not _is_alive_reaping(pid, proc=proc)

    # Windows graceful shutdown: stop-file signal & CTRL_BREAK_EVENT before taskkill /F
    if stop_file:
        stop_deadline = time.monotonic() + min(timeout, 18.0)
        while time.monotonic() < stop_deadline:
            if not _is_alive_reaping(pid, proc=proc):
                return True
            time.sleep(0.15)

    ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
    if ctrl_break is not None and _is_alive_reaping(pid, proc=proc):
        try:
            os.kill(pid, ctrl_break)
            cb_deadline = time.monotonic() + min(timeout, 3.0)
            while time.monotonic() < cb_deadline:
                if not _is_alive_reaping(pid, proc=proc):
                    return True
                time.sleep(0.15)
        except OSError:
            pass

    flags = bot_env.subprocess_creationflags(detached=False)
    base_cmd = ["taskkill", "/PID", str(pid)] + (["/T"] if tree else [])
    graceful_rc = 1
    graceful_err = ""
    try:
        res = subprocess.run(
            base_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
            creationflags=flags,
        )
        graceful_rc = res.returncode
        graceful_err = (res.stdout or "") + "\n" + (res.stderr or "")
    except Exception:
        pass

    if not _is_alive_reaping(pid, proc=proc):
        return True

    if graceful_rc == 0:
        wait_secs = timeout
    elif "/F" in graceful_err or "cannot be terminated" in graceful_err.lower():
        wait_secs = 0.5
    else:
        wait_secs = min(timeout, 2.5)

    deadline = time.monotonic() + wait_secs
    while time.monotonic() < deadline:
        if not _is_alive_reaping(pid, proc=proc):
            return True
        time.sleep(0.15)

    if _is_alive_reaping(pid, proc=proc):
        force_cmd = ["taskkill", "/F", "/PID", str(pid)] + (["/T"] if tree else [])
        try:
            subprocess.run(
                force_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10.0,
                creationflags=flags,
            )
        except Exception:
            pass
        kill_deadline = time.monotonic() + 3.0
        while time.monotonic() < kill_deadline:
            if not _is_alive_reaping(pid, proc=proc):
                return True
            time.sleep(0.15)

    return not _is_alive_reaping(pid, proc=proc)


def _find_matching_pids(required_substrings, exclude_substrings=(), required_regexes=()):
    """Discover running PIDs whose command line matches all required substrings & regexes."""
    me = os.getpid()
    req_norm = [os.path.normcase(str(s)) for s in required_substrings if s]
    exc_norm = [os.path.normcase(str(s)) for s in exclude_substrings if s]
    req_res = [
        rx if isinstance(rx, re.Pattern) else re.compile(str(rx), re.IGNORECASE)
        for rx in (required_regexes or ())
    ]
    if not req_norm and not req_res:
        return []

    def _matches(cmd_raw):
        cmd = os.path.normcase(cmd_raw)
        if not all(sub in cmd for sub in req_norm):
            return False
        if any(ex in cmd for ex in exc_norm):
            return False
        return all(rx.search(cmd_raw) for rx in req_res)

    found = []
    if os.name != "nt":
        for ps_col in ("command=", "args="):
            try:
                proc = subprocess.run(
                    ["ps", "-ww", "-eo", f"pid=,{ps_col}"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                )
                if proc.returncode != 0:
                    continue
                for line in proc.stdout.splitlines():
                    m = re.match(r"^\s*([0-9]+)\s+(.*)$", line)
                    if not m:
                        continue
                    pid_i = int(m.group(1))
                    if pid_i != me and _matches(m.group(2)):
                        found.append(pid_i)
                return found
            except Exception:
                continue
        return found

    try:
        ps_cmd = (
            "Get-CimInstance Win32_Process | "
            "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"
        )
        res_ps = _proc_util.run_powershell_utf8(ps_cmd, timeout=5.0)
        if res_ps.returncode == 0:
            for line in (res_ps.stdout or "").splitlines():
                if "\t" not in line:
                    continue
                pid_s, cmd_s = line.split("\t", 1)
                if _is_ascii_digits(pid_s):
                    pid_i = int(pid_s.strip())
                    if pid_i != me and _matches(cmd_s):
                        found.append(pid_i)
    except Exception:
        pass
    return found


def _find_orphan_webui_pids(project_dir, port=None):
    """Find running webui.server processes belonging to this project/port (word-bounded port match)."""
    p = _paths(project_dir)
    found = []
    seen = set()

    def _collect(req, regexes=()):
        for pid in _find_matching_pids(
            required_substrings=req,
            exclude_substrings=["bot_runner.py"],
            required_regexes=regexes,
        ):
            if pid not in seen:
                seen.add(pid)
                found.append(pid)

    _collect(["webui.server", p["root"]])
    if port is not None:
        port_s = str(int(port))
        port_re = re.compile(rf"(?:^|\s)--port(?:=|\s+){re.escape(port_s)}(?:\s|$)")
        _collect(["webui.server"], regexes=(port_re,))
    return found


def _tcp_port_open(host, port, timeout=0.5):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _spawn_detached(cmd, cwd, env, log_path=None):
    """Spawn a detached background process across macOS, Linux, and Windows."""
    kwargs = {
        "cwd": cwd,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    kwargs.update(_proc_util.isolated_popen_kwargs(detached=False))

    logf = None
    try:
        if log_path:
            parent = os.path.dirname(os.path.abspath(log_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            logf = open(log_path, "a", encoding="utf-8", errors="replace")
            kwargs["stdout"] = logf
            kwargs["stderr"] = subprocess.STDOUT
        else:
            kwargs["stdout"] = subprocess.DEVNULL
            kwargs["stderr"] = subprocess.DEVNULL
        return subprocess.Popen(cmd, **kwargs)
    finally:
        if logf is not None:
            try:
                logf.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Sandbox sync
# ---------------------------------------------------------------------------

def _compile_sandbox_artifacts(project_dir, src_path):
    """Compile effective (chat-sandbox/GEMINI.md bytes, hajimi-chat.md bytes) from workspace/GEMINI.md."""
    with open(src_path, "r", encoding="utf-8-sig") as f:
        src_text = f.read()
    try:
        res = _sandbox_sync.compile_sandbox_artifacts(
            project_dir,
            src_text,
            prefer_disk_env=True,
            builtins_only=True,
        )
        compiled = str(res.get("compiled_text") or "")
        lean_md = str(res.get("lean_agent_text") or "")
    except Exception:
        compiled = src_text
        lean_md = ""
    return compiled.encode("utf-8"), (lean_md.encode("utf-8") if lean_md else b"")


def sync_sandbox(project_dir, quiet=False, *, builtins_only=True):
    """Atomically compile and sync workspace/GEMINI.md -> chat-sandbox/GEMINI.md & hajimi-chat.md."""
    p = _paths(project_dir)
    src = p["workspace_gemini"]
    if not os.path.isfile(src):
        if not quiet:
            print(f"提示：找不到 {src}，跳过人设沙箱同步。", file=sys.stderr)
        return False

    res = _sandbox_sync.sync_chat_sandbox(
        p["root"],
        workspace_gemini_path=src,
        sandbox_dir=p["sandbox_dir"],
        builtins_only=bool(builtins_only),
    )
    if not res.get("ok"):
        if not quiet:
            print(f"提示：找不到 {src}，跳过人设沙箱同步。", file=sys.stderr)
        return False

    if not quiet:
        if res.get("changed"):
            print("已将 workspace/GEMINI.md 按当前插件配置同步到 chat-sandbox/GEMINI.md 与精简 Agent（hajimi-chat.md）")
        else:
            print("chat-sandbox/GEMINI.md 与精简 Agent 已与当前人设及插件配置一致，无需更新。")
    return True


# ---------------------------------------------------------------------------
# Subcommands: start / start-bg / stop / stop-all / restart / restart-ws-guard
# ---------------------------------------------------------------------------

def _print_validation_errors(problems, header="配置校验失败，未启动："):
    print(header, file=sys.stderr)
    for item in problems:
        print(f"  - {item}", file=sys.stderr)


def _run_with_lock(lock_path, timeout, busy_msg, fn):
    try:
        with file_lock.file_lock(lock_path, exclusive=True, timeout=timeout):
            return fn()
    except TimeoutError:
        print(busy_msg, file=sys.stderr)
        return 1


def cmd_start(project_dir, extra_args=None):
    """Run native hakimi-supervisor (hakimi-core + hakimi-worker) in foreground (or delegate --background)."""
    extra = [str(a).strip() for a in (extra_args or []) if str(a).strip()]
    if any(flag in extra for flag in ("--background", "-b", "--bg")):
        return cmd_start_bg(project_dir)

    p = _paths(project_dir)
    from hakimi.daemons import runner as _native_runner

    np = _native_runner.native_paths(p["root"])
    proc_box = []

    def _prepare():
        ok, problems, _info = validate_config(p["root"])
        if not ok:
            _print_validation_errors(problems)
            return 1
        nat_st = _native_runner.native_status(p["root"])
        active = (nat_st.get("core") or {}).get("pid") or (nat_st.get("supervisor") or {}).get("pid")
        if active:
            print(f"机器人已在运行中（PID {active}），请先执行 stop 再前台启动。", file=sys.stderr)
            return 1
        sync_sandbox(p["root"], quiet=False, builtins_only=True)
        os.makedirs(np["run_dir"], exist_ok=True)
        for sf in (np["stop_supervisor"], np["stop_core"], np["stop_worker"]):
            try:
                if os.path.exists(sf):
                    os.remove(sf)
            except OSError:
                pass
        py_bin = bot_env.resolve_python_bin(p["root"])
        sup_env = _native_runner._build_daemon_env(p["root"])
        if not os.path.isdir(os.path.join(p["root"], "hakimi")):
            cur_pp = sup_env.get("PYTHONPATH", "")
            sup_env["PYTHONPATH"] = _SCRIPT_DIR + (os.pathsep + cur_pp if cur_pp else "")
        sup_cmd = [
            py_bin,
            "-m",
            "hakimi.daemons.runner",
            "supervise",
            "--project-dir",
            p["root"],
            "--foreground",
        ]
        try:
            proc = subprocess.Popen(sup_cmd, cwd=p["root"], env=sup_env)
        except OSError as exc:
            print(f"启动 hakimi-supervisor 失败：{exc}", file=sys.stderr)
            return 1
        _native_runner._write_pid_file(
            np["pid_supervisor"], proc.pid, role="hakimi-supervisor", project_dir=p["root"]
        )
        proc_box.append(proc)
        return 0

    prep_rc = _run_with_lock(
        p["lifecycle_lock"], 15.0, "另一个启动/停止/重启操作正在进行中，等待锁超时，请稍后重试。", _prepare
    )
    if prep_rc != 0:
        return prep_rc

    proc = proc_box[0]
    prev_handlers = {}
    in_main_thread = threading.current_thread() is threading.main_thread()

    def _forward_sig(signum, _frame):
        if proc.poll() is None:
            try:
                if os.name != "nt":
                    os.kill(proc.pid, signum)
                else:
                    proc.terminate()
            except OSError:
                pass

    if in_main_thread:
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _forward_sig)
                except (ValueError, OSError):
                    pass

    try:
        while True:
            try:
                return int(proc.wait())
            except KeyboardInterrupt:
                _forward_sig(signal.SIGINT, None)
    finally:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=10.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=3.0)
                except Exception:
                    pass
        _native_runner._remove_pid_file(np["pid_supervisor"], expected_pid=proc.pid)
        if in_main_thread:
            for sig, prev in prev_handlers.items():
                try:
                    signal.signal(sig, prev)
                except (ValueError, OSError):
                    pass


def _cmd_start_bg_locked(project_dir):
    """Start native bot daemons detached in the background (caller holds lifecycle.lock)."""
    p = _paths(project_dir)
    ok, problems, _info = validate_config(p["root"])
    if not ok:
        _print_validation_errors(problems)
        return 1
    sync_sandbox(p["root"], quiet=False, builtins_only=True)
    from hakimi.daemons import runner as _native_runner
    return _native_runner.start_native_bot(p["root"], foreground=False)


def cmd_start_bg(project_dir):
    """Start native bot daemons detached in the background (serialized by lifecycle.lock)."""
    p = _paths(project_dir)
    return _run_with_lock(
        p["lifecycle_lock"],
        15.0,
        "另一个启动/重启操作正在进行中，等待锁超时，请稍后重试。",
        lambda: _cmd_start_bg_locked(p["root"]),
    )


def _cmd_stop_locked(project_dir):
    """Cleanly stop native daemons (hakimi-supervisor, hakimi-core, hakimi-worker)."""
    p = _paths(project_dir)
    from hakimi.daemons import runner as _native_runner

    nat_res = _native_runner.stop_native_bot(p["root"], timeout=12.0)
    stopped_any = False
    for key, label in (
        ("supervisor", "hakimi-supervisor"),
        ("core", "hakimi-core"),
        ("worker", "hakimi-worker"),
    ):
        if nat_res.get(key):
            print(f"{label} 已停止")
            stopped_any = True
    if not stopped_any:
        print("（没有检测到需要停止的机器人后台进程）")
    return 0


def cmd_stop(project_dir):
    """Cleanly stop native bot daemons (serialized by lifecycle.lock)."""
    p = _paths(project_dir)
    return _run_with_lock(
        p["lifecycle_lock"],
        20.0,
        "另一个启动/停止/重启操作正在进行中，等待锁超时，请稍后重试。",
        lambda: _cmd_stop_locked(p["root"]),
    )


def cmd_stop_all(project_dir):
    p = _paths(project_dir)

    def _run():
        rc1 = _cmd_stop_locked(p["root"])
        with file_lock.file_lock(p["webui_lock"], exclusive=True, timeout=15.0):
            rc2 = _cmd_webui_locked(p["root"], "stop")
        return 0 if (rc1 == 0 and rc2 == 0) else 1

    return _run_with_lock(
        p["lifecycle_lock"], 20.0, "另一个启动/停止/重启操作正在进行中，等待锁超时，请稍后重试。", _run
    )


def cmd_restart(project_dir):
    p = _paths(project_dir)

    def _run():
        ok, problems, _ = validate_config(p["root"])
        if not ok:
            _print_validation_errors(problems, header="配置校验未通过，拒绝重启（避免停机后无法启动）：")
            return 1
        _cmd_stop_locked(p["root"])
        time.sleep(0.5)
        return _cmd_start_bg_locked(p["root"])

    return _run_with_lock(
        p["lifecycle_lock"], 20.0, "另一个启动/重启操作正在进行中，等待锁超时，请稍后重试。", _run
    )


def cmd_restart_ws_guard(project_dir):
    """Hot-reload hakimi-core config & policies via Control API (CLI alias preserved)."""
    p = _paths(project_dir)
    from hakimi.daemons import runner as _native_runner

    ok, msg = _native_runner.reload_native_core(p["root"])
    print(msg)
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# Subcommand: webui {start|stop|restart|status|fg|open}
# ---------------------------------------------------------------------------

def _webui_settings(project_dir):
    # WEBUI_HOST / WEBUI_PORT are blocked from bot.env overlay for bind-safety;
    # read strictly from process environment variables with loopback default.
    _ = project_dir
    host = (os.environ.get("WEBUI_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    port = _parse_port_int((os.environ.get("WEBUI_PORT") or "8765").strip(), 8765)
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    url = _safe_primitives.format_host_port_url("http", display_host, port)
    return host, port, display_host, url


def _read_webui_token(token_path):
    """Read local WebUI access token from data/run/webui.token if present and valid."""
    if not token_path or not os.path.isfile(token_path):
        return ""
    try:
        with open(token_path, "r", encoding="utf-8-sig") as f:
            tok = f.read().strip()
    except OSError:
        return ""
    if not tok or any(ch.isspace() or ord(ch) < 32 for ch in tok):
        return ""
    return tok


def _build_webui_open_url(base_url, token="", *, code=""):
    if code:
        sep = "&" if "?" in base_url else "?"
        return f"{base_url}{sep}{urllib.parse.urlencode({'code': code})}"
    if not token:
        return base_url
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}{urllib.parse.urlencode({'token': token})}"


def _request_webui_exchange_code(base_url, token, timeout=2.0):
    """Exchange master WebUI token for a short-lived one-time ?code= via local API (SYS-M7)."""
    tok = str(token or "").strip()
    if not tok or not base_url:
        return ""
    endpoint = f"{str(base_url).rstrip('/')}/api/auth/exchange-code"
    req = urllib.request.Request(
        endpoint,
        data=b"{}",
        headers={
            "X-WebUI-Token": tok,
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=max(0.5, float(timeout))) as resp:
            if resp.status < 200 or resp.status >= 300:
                return ""
            raw = resp.read(65536)
        payload = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        if isinstance(payload, dict):
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            return str(data.get("code") or "").strip()
    except Exception:
        return ""
    return ""


def _webui_env(project_dir):
    p = _paths(project_dir)
    # Record genuine external env keys BEFORE overlaying bot.env so WebUI can distinguish
    # real shell/Docker overrides from bot.env keys when spawning bot_runner restart/start-bg.
    ext_keys = os.environ.get("HAKIMI_EXTERNAL_ENV_KEYS")
    if ext_keys is None:
        ext_keys = ",".join(
            sorted(k for k in os.environ.keys() if k and k != "HAKIMI_EXTERNAL_ENV_KEYS")
        )
    env = _build_project_env(p["root"])
    env["HAKIMI_EXTERNAL_ENV_KEYS"] = ext_keys
    if not os.path.isdir(os.path.join(p["root"], "webui")):
        cur_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = _SCRIPT_DIR + (os.pathsep + cur_pp if cur_pp else "")
    return env


def _cmd_webui_locked(project_dir, action):
    """Execute webui lifecycle action (mutating actions expect caller to hold webui.lock)."""
    p = _paths(project_dir)
    os.makedirs(p["run_dir"], exist_ok=True)
    os.makedirs(p["data_dir"], exist_ok=True)

    host, port, display_host, url = _webui_settings(p["root"])
    pid_file = p["pid_webui"]
    log_file = p["webui_log"]

    def _running_pid():
        return _is_managed_pid_alive(pid_file, role="webui", project_dir=p["root"])

    act = (action or "status").strip().lower()

    if act == "status":
        pid, _ = _running_pid()
        if not pid:
            orphans = _find_orphan_webui_pids(p["root"], port=port)
            pid = orphans[0] if orphans else None
        if pid:
            extra = "" if _tcp_port_open(display_host, port, timeout=0.5) else "（端口暂未就绪）"
            print(f"Web UI 运行中（PID {pid}）：{url}{extra}")
            return 0
        print("Web UI 未运行")
        return 1

    if act == "stop":
        pid, meta = _running_pid()
        stopped_pids = []
        if pid:
            terminate_pid(
                pid, timeout=6.0, tree=True, expected_meta=meta, expected_role="webui", expected_project_dir=p["root"]
            )
            stopped_pids.append(pid)
        _remove_pid(pid_file)
        for orphan in _find_orphan_webui_pids(p["root"], port=port):
            if orphan not in stopped_pids and file_lock.is_pid_alive(orphan):
                terminate_pid(
                    orphan, timeout=6.0, tree=True, expected_role="webui", expected_project_dir=p["root"]
                )
                stopped_pids.append(orphan)
        if not stopped_pids:
            print("Web UI 未在运行")
        else:
            print(f"Web UI 已停止（原 PID {', '.join(str(x) for x in stopped_pids)}）")
        return 0

    if act == "start":
        pid, _ = _running_pid()
        if pid:
            print(f"Web UI 已在运行（PID {pid}）：{url}")
            return 0
        if _tcp_port_open(display_host, port, timeout=0.5):
            orphans = _find_orphan_webui_pids(p["root"], port=port)
            if orphans:
                print(f"Web UI 已在运行（PID {orphans[0]}）：{url}")
            else:
                print(f"端口 {display_host}:{port} 已在监听中（Web UI 可能已在运行，未重复启动）：{url}")
            return 0

        _rotate_log_if_needed(log_file)
        _append_log_line(log_file, f"\n===== START WEBUI {_now_str()} =====")
        py_bin = bot_env.resolve_python_bin(p["root"])
        proc = _spawn_detached(
            [py_bin, "-m", "webui.server", "--host", host, "--port", str(port)],
            cwd=p["root"],
            env=_webui_env(p["root"]),
            log_path=log_file,
        )
        _write_pid(pid_file, proc.pid, role="webui", project_dir=p["root"])

        for _ in range(20):
            if proc.poll() is not None:
                print(f"Web UI 启动失败，请查看日志：{log_file}", file=sys.stderr)
                for line in _read_tail_lines(log_file, count=20):
                    print(f"  {line}", file=sys.stderr)
                _remove_pid(pid_file, expected_pid=proc.pid)
                return 1
            if _tcp_port_open(display_host, port, timeout=0.3):
                print(f"Web UI 已启动（PID {proc.pid}）：{url}")
                print(f"日志文件：{log_file}")
                return 0
            time.sleep(0.25)

        print(f"Web UI 进程已启动（PID {proc.pid}），地址：{url}")
        return 0

    if act == "restart":
        _cmd_webui_locked(p["root"], "stop")
        return _cmd_webui_locked(p["root"], "start")

    if act == "fg":
        pid, _ = _running_pid()
        if not pid:
            orphans = _find_orphan_webui_pids(p["root"], port=port)
            pid = orphans[0] if orphans else None
        if pid:
            print(f"后台 Web UI 已在运行（PID {pid}），请先执行 webui stop", file=sys.stderr)
            return 1
        if _tcp_port_open(display_host, port, timeout=0.5):
            print(f"端口 {display_host}:{port} 已被占用，无法前台启动 Web UI", file=sys.stderr)
            return 1
        py_bin = bot_env.resolve_python_bin(p["root"])
        print(f"前台运行 Web UI：{url}（Ctrl+C 退出）")
        proc = subprocess.Popen(
            [py_bin, "-m", "webui.server", "--host", host, "--port", str(port)],
            cwd=p["root"],
            env=_webui_env(p["root"]),
        )
        try:
            return proc.wait()
        except KeyboardInterrupt:
            terminate_pid(proc.pid, timeout=5.0, tree=True, proc=proc)
            return 0

    if act == "open":
        started_now = False
        pid, _ = _running_pid()
        if not pid and not _tcp_port_open(display_host, port, timeout=0.5):
            rc = _cmd_webui_locked(p["root"], "start")
            if rc != 0:
                return rc
            started_now = True
        else:
            print(f"Web UI 已在运行：{url}")

        token = _read_webui_token(p["webui_token"])
        if started_now and not token:
            wait_end = time.monotonic() + 1.5
            while time.monotonic() < wait_end and not token:
                time.sleep(0.15)
                token = _read_webui_token(p["webui_token"])
        code = ""
        if token:
            code = _request_webui_exchange_code(url, token)
            if not code and started_now:
                wait_code_end = time.monotonic() + 1.0
                while time.monotonic() < wait_code_end and not code:
                    time.sleep(0.15)
                    code = _request_webui_exchange_code(url, token)
        # Never embed master ?token= in browser URL or command args (SYS-M7)
        open_url = _build_webui_open_url(url, code=code)
        try:
            webbrowser.open(open_url)
            if code:
                print(f"已在浏览器打开：{url}（已自动附带一次性登录验证码）")
            elif token:
                print(f"已在浏览器打开：{url}（未能获取一次性验证码，请手动输入 {p['webui_token']} 中的本地访问令牌）")
            else:
                print(f"已在浏览器打开：{url}")
        except Exception as exc:
            token_hint = f"（本地访问令牌见 {p['webui_token']}）" if token else ""
            print(f"无法自动打开浏览器（{exc}），请手动访问：{url}{token_hint}")
        return 0

    print(f"不支持的 webui 操作：{action}（支持：start|stop|restart|status|fg|open）", file=sys.stderr)
    return 1


def cmd_webui(project_dir, action):
    p = _paths(project_dir)
    act = (action or "status").strip().lower()
    if act in ("start", "stop", "restart", "open"):
        return _run_with_lock(
            p["webui_lock"],
            15.0,
            "另一个 Web UI 启停操作正在进行中，等待锁超时，请稍后重试。",
            lambda: _cmd_webui_locked(p["root"], act),
        )
    return _cmd_webui_locked(p["root"], act)


# ---------------------------------------------------------------------------
# Subcommand: napcat {up|down|status|logs}
# ---------------------------------------------------------------------------

def _napcat_ports(project_dir, env_cfg=None):
    p = _paths(project_dir)
    if env_cfg is None:
        env_cfg = parse_bot_env(p["env"])
    http_port = _port_from_url(env_cfg.get("NAPCAT_HTTP_URL"), 3000)
    ws_port = _port_from_url(env_cfg.get("NAPCAT_WS_URL"), 3001)
    webui_port = 6099
    if os.path.isfile(p["napcat_webui_json"]):
        try:
            with open(p["napcat_webui_json"], "r", encoding="utf-8-sig") as f:
                wj = json.load(f)
            if isinstance(wj, dict) and wj.get("port"):
                webui_port = int(wj["port"])
        except Exception:
            pass
    return http_port, ws_port, webui_port


def _detect_docker_compose(env):
    """Return compose command prefix (['docker', 'compose'] or ['docker-compose']) or None."""
    docker_bin = shutil.which("docker", path=env.get("PATH", ""))
    flags = bot_env.subprocess_creationflags(detached=False)
    if docker_bin:
        try:
            res = subprocess.run(
                [docker_bin, "compose", "version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                env=env,
                creationflags=flags,
            )
            if res.returncode == 0:
                return [docker_bin, "compose"]
        except Exception:
            pass
    dc_bin = shutil.which("docker-compose", path=env.get("PATH", ""))
    return [dc_bin] if dc_bin else None


def _inspect_napcat_docker(env):
    """Inspect docker availability and napcat container state."""
    docker_bin = shutil.which("docker", path=env.get("PATH", ""))
    info = {
        "docker_installed": bool(docker_bin),
        "docker_running": False,
        "container_exists": False,
        "container_running": False,
        "status": "not_installed" if not docker_bin else "unknown",
        "image": "",
        "error": "",
    }
    if not docker_bin:
        return info

    flags = bot_env.subprocess_creationflags(detached=False)
    try:
        res = subprocess.run(
            [docker_bin, "inspect", "--format", "{{.State.Status}}\t{{.Config.Image}}", "napcat"],
            capture_output=True,
            text=True,
            timeout=3.0,
            env=env,
            creationflags=flags,
        )
        if res.returncode == 0 and res.stdout.strip():
            parts = res.stdout.strip().split("\t")
            st = parts[0].strip()
            img = parts[1].strip() if len(parts) > 1 else ""
            info.update({
                "docker_running": True,
                "container_exists": True,
                "container_running": st == "running",
                "status": st,
                "image": img,
            })
            return info
        err = (res.stderr or "").strip()
        if "No such object" in err or "Error: No such" in err:
            info.update({"docker_running": True, "container_exists": False, "status": "not_created"})
        else:
            info["status"] = "daemon_unavailable"
            info["error"] = err
    except subprocess.TimeoutExpired:
        info["status"] = "timeout"
        info["error"] = "docker inspect 超时"
    except Exception as exc:
        info["status"] = "error"
        info["error"] = str(exc)
    return info


def cmd_napcat(project_dir, action, tail=80, follow=False):
    p = _paths(project_dir)
    env_cfg = parse_bot_env(p["env"])
    env = _build_docker_env(env_cfg)
    http_port, ws_port, webui_port = _napcat_ports(p["root"], env_cfg)

    act = (action or "status").strip().lower()
    compose_cmd = _detect_docker_compose(env)
    has_compose_file = os.path.isfile(p["compose"])

    def _print_native_ports():
        h_ok = _tcp_port_open("127.0.0.1", http_port)
        w_ok = _tcp_port_open("127.0.0.1", ws_port)
        u_ok = _tcp_port_open("127.0.0.1", webui_port)
        print("本机端口连通性：")
        print(f"  HTTP  (127.0.0.1:{http_port}) : {'已连通' if h_ok else '未连通'}")
        print(f"  WS    (127.0.0.1:{ws_port}) : {'已连通' if w_ok else '未连通'}")
        print(f"  WebUI (127.0.0.1:{webui_port}) : {'已连通' if u_ok else '未连通'}  (http://127.0.0.1:{webui_port}/webui/)")
        return h_ok, w_ok, u_ok

    if not compose_cmd or not has_compose_file:
        reason = "未检测到 Docker / docker compose" if not compose_cmd else f"找不到 {p['compose']}"
        print(f"提示：{reason}（若使用本机原生 NapCat，无需 Docker）。")
        h_ok, w_ok, _ = _print_native_ports()
        if act == "status":
            if h_ok or w_ok:
                print("检测到本机原生 NapCat 正在运行。")
                return 0
            print("当前未检测到运行中的 NapCat。请启动原生 NapCat，或安装 OrbStack / Docker Desktop 后运行 napcat up。")
            return 1
        print("无法通过 Docker 执行该操作；请直接管理本机原生 NapCat，或安装 Docker 后重试。", file=sys.stderr)
        return 1

    base = compose_cmd + ["-f", p["compose"]]

    if act == "up":
        print("正在通过 Docker 启动 NapCat 容器……")
        res = subprocess.run(base + ["up", "-d"], cwd=p["root"], env=env)
        if res.returncode == 0:
            print(f"NapCat 容器已启动。WebUI 地址：http://127.0.0.1:{webui_port}/webui/")
        return res.returncode

    if act == "down":
        print("正在停止并移除 NapCat 容器（登录态和配置保留在 napcat/ 目录）……")
        return subprocess.run(base + ["down"], cwd=p["root"], env=env).returncode

    if act == "status":
        dinfo = _inspect_napcat_docker(env)
        if dinfo["docker_running"]:
            img_note = f" ({dinfo['image']})" if dinfo["image"] else ""
            print(f"Docker 状态：正常 | 容器 napcat：{dinfo['status']}{img_note}")
        else:
            print(f"Docker 引擎未运行或不可访问：{dinfo['error'] or dinfo['status']}")
        h_ok, w_ok, _ = _print_native_ports()
        return 0 if (dinfo["container_running"] or (h_ok and w_ok)) else 1

    if act == "logs":
        cmd = base + ["logs", "--tail", str(max(1, int(tail or 80)))] + (["-f"] if follow else [])
        try:
            return subprocess.run(cmd, cwd=p["root"], env=env).returncode
        except KeyboardInterrupt:
            return 0

    print(f"不支持的 napcat 操作：{action}（支持：up|down|status|logs）", file=sys.stderr)
    return 1


# ---------------------------------------------------------------------------
# Subcommand: status [--json]
# ---------------------------------------------------------------------------

def collect_status(project_dir):
    """Gather structured pure-native runtime status for processes and local ports."""
    p = _paths(project_dir)
    env_cfg = parse_bot_env(p["env"])

    webui_host, webui_port, webui_disp_host, webui_url = _webui_settings(p["root"])
    webui_pid, _ = _is_managed_pid_alive(p["pid_webui"], role="webui", project_dir=p["root"])
    if not webui_pid:
        webui_orphans = _find_orphan_webui_pids(p["root"], port=webui_port)
        webui_pid = webui_orphans[0] if webui_orphans else None
    webui_alive = bool(webui_pid)

    napcat_http_port, napcat_ws_port, napcat_webui_port = _napcat_ports(p["root"], env_cfg)
    core_api_port = _parse_port_int(env_cfg.get("CORE_API_PORT"), 9820)

    try:
        from hakimi.daemons import runner as _native_runner
        nat = _native_runner.native_status(p["root"])
    except Exception:
        nat = {
            "engine": "native",
            "supervisor": {"running": False, "pid": None},
            "core": {"running": False, "pid": None, "api_port": core_api_port, "api_reachable": False},
            "worker": {"running": False, "pid": None},
        }

    ports = {
        "napcat_http": {"port": napcat_http_port, "reachable": _tcp_port_open("127.0.0.1", napcat_http_port)},
        "napcat_ws": {"port": napcat_ws_port, "reachable": _tcp_port_open("127.0.0.1", napcat_ws_port)},
        "napcat_webui": {"port": napcat_webui_port, "reachable": _tcp_port_open("127.0.0.1", napcat_webui_port)},
        "core_api": {"port": core_api_port, "reachable": bool((nat.get("core") or {}).get("api_reachable"))},
        "webui": {"port": webui_port, "reachable": _tcp_port_open(webui_disp_host, webui_port)},
    }

    return {
        "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "project_dir": p["root"],
        "core_engine": "native",
        "processes": {
            "hakimi_supervisor": nat.get("supervisor") or {"running": False, "pid": None},
            "hakimi_core": nat.get("core") or {"running": False, "pid": None, "api_port": core_api_port, "api_reachable": False},
            "hakimi_worker": nat.get("worker") or {"running": False, "pid": None},
            "webui": {
                "running": webui_alive,
                "pid": webui_pid if webui_alive else None,
                "host": webui_host,
                "port": webui_port,
                "url": webui_url,
            },
        },
        "ports": ports,
    }


def cmd_status(project_dir, as_json=False):
    st = collect_status(project_dir)
    if as_json:
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0

    procs = st["processes"]
    ports = st["ports"]
    hs = procs.get("hakimi_supervisor") or {}
    hc = procs.get("hakimi_core") or {}
    hw = procs.get("hakimi_worker") or {}
    wu = procs.get("webui") or {}

    def _badge(ok_flag):
        return "[运行中]" if ok_flag else "[未运行]"

    print("==========================================")
    print("  QQ 机器人运行状态")
    print("==========================================")
    print(f"项目目录: {st['project_dir']}  (引擎: native)")
    print("")
    print("【核心进程】")
    print(f"  hakimi-supervisor {_badge(hs.get('running'))}  PID: {hs.get('pid') or '-'}")
    print(
        f"  hakimi-core       {_badge(hc.get('running'))}  "
        f"PID: {hc.get('pid') or '-'}  |  Control API: 127.0.0.1:{hc.get('api_port', 9820)}"
    )
    print(f"  hakimi-worker     {_badge(hw.get('running'))}  PID: {hw.get('pid') or '-'}")
    print(f"  Web UI            {_badge(wu.get('running'))}  PID: {wu.get('pid') or '-'}  |  地址: {wu.get('url', '-')}")
    print("")
    print("【本地端口连通性】")
    for label, key in (
        ("NapCat HTTP API", "napcat_http"),
        ("NapCat WebSocket", "napcat_ws"),
        ("NapCat WebUI", "napcat_webui"),
        ("hakimi-core API", "core_api"),
        ("机器人 Web UI", "webui"),
    ):
        item = ports[key]
        state = "已连通" if item["reachable"] else "未连通"
        print(f"  {label:<16} 127.0.0.1:{item['port']:<5}  {state}")
    print("==========================================")
    return 0


# ---------------------------------------------------------------------------
# Subcommand: pin-agy & doctor
# ---------------------------------------------------------------------------

def _probe_version(cmd, env, timeout=5.0):
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            creationflags=bot_env.subprocess_creationflags(detached=False),
        )
        out = (res.stdout or res.stderr or "").strip()
        first_line = out.splitlines()[0].strip() if out else ""
        return res.returncode == 0, first_line
    except Exception as exc:
        return False, str(exc)


def _is_same_python_env(py_bin):
    """Compare interpreter by abspath + sys.prefix (NOT realpath) so .venv symlinks probe accurately."""
    if not py_bin or not sys.executable:
        return False
    abs_target = os.path.normcase(os.path.abspath(py_bin))
    abs_cur = os.path.normcase(os.path.abspath(sys.executable))
    if abs_target != abs_cur:
        return False
    target_prefix = os.path.dirname(os.path.dirname(abs_target))
    has_venv_cfg = os.path.isfile(os.path.join(target_prefix, "pyvenv.cfg"))
    cur_prefix = os.path.normcase(os.path.abspath(sys.prefix))
    if has_venv_cfg:
        return target_prefix == cur_prefix
    cur_base = os.path.normcase(os.path.abspath(getattr(sys, "base_prefix", sys.prefix)))
    return cur_prefix == cur_base


def _check_pillow(py_bin, env):
    if _is_same_python_env(py_bin):
        try:
            import PIL  # noqa: F401
            return True, getattr(PIL, "__version__", "已安装")
        except Exception:
            return False, ""
    ok, out = _probe_version(
        [py_bin, "-c", "import PIL; print(getattr(PIL, '__version__', 'ok'))"],
        env=env,
        timeout=4.0,
    )
    return ok, out if ok else ""


def _probe_python_version(py_bin, env):
    if _is_same_python_env(py_bin):
        v = sys.version_info
        return (v.major, v.minor, v.micro), f"{v.major}.{v.minor}.{v.micro}"
    ok, out = _probe_version(
        [py_bin, "-c", "import sys; v=sys.version_info; print(f'{v.major}.{v.minor}.{v.micro}')"],
        env=env,
        timeout=4.0,
    )
    if ok and out:
        m = re.match(r"^([0-9]+)\.([0-9]+)\.([0-9]+)", out.strip())
        if m:
            tup = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return tup, f"{tup[0]}.{tup[1]}.{tup[2]}"
    return None, out or "未知"


def _check_bot_agy_home(raw_value, project_dir=None):
    """Return ``(tag, detail, next_step)`` for the doctor line about ``BOT_AGY_HOME``."""
    proj = bot_env.PROJECT_DIR if project_dir is None else project_dir
    home, reason = bot_env.validate_bot_agy_home(raw_value, project_dir=proj)
    if not home and not reason:
        return "INFO", "未启用（与你自己的 agy 共用 ~/.gemini）", ""
    if reason:
        return (
            "WARN",
            f"BOT_AGY_HOME 写法无效（{reason}），已按未启用处理（与你自己的 agy 共用 ~/.gemini）",
            "把 bot.env 里的 BOT_AGY_HOME 改成绝对路径或以 ~ 开头的独立目录，例如 ~/.gemini-hajimi",
        )
    cli_dir = os.path.join(home, "antigravity-cli")
    if not os.path.lexists(home):
        return "WARN", f"{home}（目录还不存在，机器人下次启动会话时会自动创建）", ""
    if not os.path.isdir(home):
        return "FAIL", f"{home}（不是目录）", "BOT_AGY_HOME 指向的不是目录，请换一个路径或清空"
    if os.path.lexists(cli_dir) and not os.path.isdir(cli_dir):
        return "FAIL", f"{cli_dir}（不是目录）", "BOT_AGY_HOME 下的 antigravity-cli 不是目录，请排查或换一个路径"
    blocked = [d for d in (home, cli_dir) if os.path.isdir(d) and not os.access(d, os.R_OK | os.W_OK | os.X_OK)]
    if blocked:
        return "FAIL", f"{blocked[0]}（不可写）", "修复 BOT_AGY_HOME 目录的权限，或清空 BOT_AGY_HOME 后重启"
    if not os.path.isfile(os.path.join(cli_dir, "settings.json")):
        return "WARN", f"{home}（可写，但缺少 antigravity-cli/settings.json，默认模型可能不对）", ""
    return "OK", f"{home}（目录、settings.json 都在，可写）", ""


def _is_pinned_agy_bin(agy_bin, bot_agy_home):
    """Return True if resolved ``agy_bin`` resides strictly inside ``<bot_agy_home>/bin/``."""
    if not agy_bin or not bot_agy_home:
        return False
    try:
        bin_dir = os.path.normcase(os.path.realpath(os.path.expanduser(os.path.join(bot_agy_home, "bin"))))
        cand_real = os.path.normcase(os.path.realpath(os.path.expanduser(agy_bin)))
        return cand_real != bin_dir and os.path.commonpath([cand_real, bin_dir]) == bin_dir
    except (OSError, ValueError):
        return False


def _extract_exec_target_from_script(script_path):
    """If ``script_path`` is a small shim doing ``[AGY_CLI_DISABLE_AUTO_UPDATE=...] exec <bin> "$@"``, return target path."""
    try:
        st = os.stat(script_path)
        if st.st_size <= 0 or st.st_size > 16384:
            return ""
        with open(script_path, "rb") as f:
            raw = f.read(16384)
    except OSError:
        return ""

    text = raw.decode("utf-8", errors="replace")
    low_ext = os.path.splitext(script_path)[1].lower()

    if low_ext in (".cmd", ".bat"):
        for line in text.splitlines():
            s = line.strip()
            if not s or s.lower().startswith(("rem ", "@echo", "set ")):
                continue
            m = re.match(r'^"([^"\r\n]+)"\s+%\*\s*$', s)
            if m:
                cand = os.path.expanduser(m.group(1))
                if not os.path.isabs(cand):
                    cand = os.path.join(os.path.dirname(script_path), cand)
                if _is_executable(cand):
                    return os.path.realpath(cand)
        return ""

    if not raw.startswith(b"#!"):
        return ""

    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        try:
            tokens = shlex.split(s, comments=True)
        except ValueError:
            continue
        if not tokens:
            continue
        idx = 0
        while idx < len(tokens) and tokens[idx].startswith("AGY_CLI_DISABLE_AUTO_UPDATE="):
            idx += 1
        if idx >= len(tokens) or tokens[idx] != "exec":
            continue
        j = idx + 1
        while j < len(tokens):
            if tokens[j] == "--":
                j += 1
                break
            if tokens[j] == "-a":
                j += 2
                continue
            if tokens[j] in ("-c", "-l"):
                j += 1
                continue
            break
        if j >= len(tokens):
            continue
        if any(r not in ("$@", "$*") for r in tokens[j + 1 :]):
            continue
        cand = os.path.expanduser(tokens[j])
        if not os.path.isabs(cand):
            cand = os.path.join(os.path.dirname(script_path), cand)
        if _is_executable(cand):
            return os.path.realpath(cand)
    return ""


def _resolve_real_agy_binary(source_path):
    """Resolve symlinks and simple ``exec`` wrapper scripts (e.g. Homebrew cask shim) to the real binary."""
    cur = os.path.realpath(os.path.expanduser(str(source_path)))
    seen = {cur}
    for _ in range(4):
        nxt = _extract_exec_target_from_script(cur)
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        cur = nxt
    return cur


def _extract_version_tag(ver_str):
    """Extract a filesystem-safe version label from ``agy --version`` output."""
    s = str(ver_str or "").strip()
    m = re.search(r"(\d+(?:\.\d+)+(?:[-+._][A-Za-z0-9]+)*)", s)
    raw = m.group(1) if m else "pinned"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip(".-")
    return safe[:48] or "pinned"


def _file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _copy_binary_atomic(src_path, dst_path):
    """Atomically copy ``src_path`` to ``dst_path`` (0o755); return True if copied, False if unchanged."""
    src_size = os.path.getsize(src_path)
    if os.path.isfile(dst_path) and not os.path.islink(dst_path):
        try:
            if os.path.getsize(dst_path) == src_size and _file_sha256(dst_path) == _file_sha256(src_path):
                if os.name != "nt":
                    os.chmod(dst_path, 0o755)
                return False
        except OSError:
            pass

    parent = os.path.dirname(os.path.abspath(dst_path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".pin_agy_", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fout, open(src_path, "rb") as fin:
            shutil.copyfileobj(fin, fout, 1024 * 1024)
            fout.flush()
            os.fsync(fout.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, 0o755)
        file_lock.atomic_replace(tmp_path, dst_path)
        if os.name != "nt":
            os.chmod(dst_path, 0o755)
        return True
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _friendly_tilde_path(path):
    home = os.path.expanduser("~")
    if home and len(home) > 1:
        norm_home = os.path.normcase(os.path.abspath(home))
        norm_path = os.path.normcase(os.path.abspath(path))
        if norm_path.startswith(norm_home + os.sep):
            return "~" + os.sep + os.path.abspath(path)[len(os.path.abspath(home)) + 1 :]
    return path


def cmd_pin_agy(project_dir, home_override=None, agy_bin_override=None):
    """Copy the verified ``agy`` binary into ``<BOT_AGY_HOME>/bin/`` with an auto-update-disabled launcher.

    Never modifies ``bot.env`` automatically; prints the recommended ``AGY_BIN=...`` line instead.
    """
    p = _paths(project_dir)
    env_cfg = parse_bot_env(p["env"])
    if agy_bin_override is None and home_override is None and bot_env.is_codebuddy_backend(env=env_cfg):
        print("当前使用 WorkBuddy / CodeBuddy 后端（codebuddy --acp），由 npm 管理版本，无需执行 pin-agy。")
        return 0
    env = _build_project_env(p["root"], env_dict=env_cfg)

    raw_home = (
        home_override
        if home_override is not None
        else (env_cfg.get("BOT_AGY_HOME", "") or os.environ.get("BOT_AGY_HOME", ""))
    )
    home, home_err = bot_env.validate_bot_agy_home(raw_home, project_dir=p["root"])
    if home_err:
        print(f"[ERROR] BOT_AGY_HOME 无效（{home_err}），已拒绝执行版本固定。", file=sys.stderr)
        return 2
    if not home:
        print(
            "[ERROR] 未设置 BOT_AGY_HOME 且未传入 --home；为避免写入默认 ~/.gemini，请先指定独立目录（例如 --home ~/.gemini-hajimi）。",
            file=sys.stderr,
        )
        return 2

    if agy_bin_override is not None:
        raw_override = str(agy_bin_override)
        if not raw_override.strip() or any(ch in raw_override for ch in ("\x00", "\r", "\n")):
            print("[ERROR] --agy-bin 参数无效", file=sys.stderr)
            return 2
        cand_override = os.path.expanduser(raw_override.strip())
        if _is_executable(cand_override):
            source_agy = cand_override
        elif os.sep not in raw_override and "/" not in raw_override and "\\" not in raw_override:
            which_agy = shutil.which(raw_override.strip(), path=env.get("PATH", ""))
            if which_agy and _is_executable(which_agy):
                source_agy = which_agy
            else:
                print("[ERROR] 找不到 --agy-bin 指定的可执行文件", file=sys.stderr)
                return 1
        else:
            print("[ERROR] 找不到 --agy-bin 指定的可执行文件", file=sys.stderr)
            return 1
    else:
        explicit_agy = env_cfg.get("AGY_BIN", "").strip()
        source_agy = bot_env.resolve_agy_bin(explicit=explicit_agy)
        if not _is_executable(source_agy):
            which_agy = shutil.which(source_agy, path=env.get("PATH", ""))
            if which_agy and _is_executable(which_agy):
                source_agy = which_agy
            else:
                print(f"[ERROR] 找不到可执行的源 agy：{source_agy}", file=sys.stderr)
                return 1

    real_bin = _resolve_real_agy_binary(source_agy)
    if not _is_executable(real_bin):
        print("[ERROR] 解析后的 agy 二进制不可执行", file=sys.stderr)
        return 1

    probe_env = bot_env.build_sandbox_subprocess_env(extra={"AGY_CLI_DISABLE_AUTO_UPDATE": "true"})
    ver_ok, ver_str = _probe_version([real_bin, "--version"], env=probe_env, timeout=10.0)
    ver_tag = _extract_version_tag(ver_str if ver_ok else "")

    bin_dir = os.path.join(home, "bin")
    try:
        os.makedirs(bin_dir, exist_ok=True)
    except OSError as exc:
        print(f"[ERROR] 创建固定目录失败：{exc.strerror or type(exc).__name__}", file=sys.stderr)
        return 1

    if os.name == "nt":
        _, ext = os.path.splitext(real_bin)
        bin_ext = ext if ext.lower() in (".exe", ".cmd", ".bat", ".com") else ".exe"
        dst_bin = os.path.join(bin_dir, f"antigravity-{ver_tag}{bin_ext}")
        launcher_path = os.path.join(bin_dir, "agy-pinned.cmd")
    else:
        dst_bin = os.path.join(bin_dir, f"antigravity-{ver_tag}")
        launcher_path = os.path.join(bin_dir, "agy-pinned")

    same_target = False
    if os.path.exists(dst_bin) and not os.path.islink(dst_bin):
        try:
            same_target = os.path.samefile(real_bin, dst_bin)
        except OSError:
            same_target = os.path.normcase(os.path.realpath(real_bin)) == os.path.normcase(os.path.realpath(dst_bin))

    if same_target:
        copied = False
    else:
        try:
            copied = _copy_binary_atomic(real_bin, dst_bin)
        except OSError as exc:
            print(f"[ERROR] 复制 agy 二进制失败：{exc.strerror or type(exc).__name__}", file=sys.stderr)
            return 1

    try:
        if os.name == "nt":
            if any(ch in dst_bin for ch in ('"', "\r", "\n", "%")):
                print("[ERROR] 目标路径包含 Windows 批处理不支持的字符", file=sys.stderr)
                return 1
            launcher_text = (
                "@echo off\r\n"
                "rem Pinned Antigravity CLI launcher generated by bot_runner.py pin-agy\r\n"
                f"rem Version: {ver_tag}\r\n"
                'set "AGY_CLI_DISABLE_AUTO_UPDATE=true"\r\n'
                f'"{dst_bin}" %*\r\n'
            )
            bot_env.atomic_write_text(launcher_path, launcher_text)
        else:
            launcher_text = (
                "#!/bin/sh\n"
                "# Pinned Antigravity CLI launcher generated by bot_runner.py pin-agy\n"
                f"# Version: {ver_tag}\n"
                f'AGY_CLI_DISABLE_AUTO_UPDATE="true" exec {shlex.quote(dst_bin)} "$@"\n'
            )
            bot_env.atomic_write_text(launcher_path, launcher_text, mode=0o755)
    except OSError as exc:
        print(f"[ERROR] 写入启动脚本失败：{exc.strerror or type(exc).__name__}", file=sys.stderr)
        return 1

    suggested = bot_env.format_env_value(_friendly_tilde_path(launcher_path))
    action_label = "已复制固定版本二进制" if copied else "目标二进制已存在且内容一致（未重复复制）"
    print("==========================================")
    print("  Antigravity CLI 版本固定 (pin-agy)")
    print("==========================================")
    print(f"  版本标签: {ver_tag}{(' (' + ver_str + ')') if (ver_ok and ver_str) else ''}")
    print(f"  固定文件: {dst_bin}（{action_label}）")
    print(f"  启动脚本: {launcher_path}（已禁用自动更新）")
    print("")
    print("注意：本命令不会自动修改 bot.env。")
    print("请确认无误后在 bot.env 中设置并重启机器人：")
    print(f"  AGY_BIN={suggested}")
    print("==========================================")
    return 0


def cmd_doctor(project_dir):
    """Run friendly, comprehensive Chinese diagnostics across environment & pure-native runtime."""
    p = _paths(project_dir)
    env_cfg = parse_bot_env(p["env"])
    env = _build_project_env(p["root"], env_dict=env_cfg)
    docker_env = _build_docker_env(env_cfg)

    py_bin = bot_env.resolve_python_bin(p["root"])
    venv_dir = os.path.join(p["root"], ".venv")
    venv_active = os.path.normcase(os.path.abspath(py_bin)).startswith(os.path.normcase(os.path.abspath(venv_dir)))
    py_ver_tup, py_ver_str = _probe_python_version(py_bin, env)
    py_ok = bool(py_ver_tup is not None and py_ver_tup[:2] >= (3, 9))

    next_steps = []
    core_ok = True

    def _line(tag, title, detail):
        print(f"  [{tag}] {title}: {detail}")

    print("==========================================")
    print("  QQ 机器人环境与配置自检 (doctor)")
    print("==========================================")
    print(f"项目目录: {p['root']}")
    print("")

    # 1. OS & Python
    os_name = f"{platform.system()} {platform.release()} ({platform.machine()})"
    venv_note = (
        "已启用项目 .venv"
        if venv_active
        else ("存在 .venv 但当前未激活" if os.path.isdir(venv_dir) else "使用系统 Python（未创建 .venv）")
    )
    _line("OK" if py_ok else "FAIL", "1. 系统与 Python", f"{os_name} | Python {py_ver_str} | {venv_note}")
    print(f"       解释器路径: {py_bin}")
    if not py_ok:
        core_ok = False
        next_steps.append("请安装 Python 3.9 及以上版本后重试。")

    # 2. Optional Pillow
    pil_ok, pil_ver = _check_pillow(py_bin, env)
    if pil_ok:
        _line("OK", "2. 可选依赖 Pillow", f"已安装 (v{pil_ver})，支持 GIF 动图表情包抽帧识别")
    else:
        _line("WARN", "2. 可选依赖 Pillow", "未安装（不影响核心聊天，但无法识别 GIF 动图表情包）")
        next_steps.append(f"如需识别 GIF 动图表情包，可安装 Pillow：\"{py_bin}\" -m pip install \"Pillow>=10.4,<12\"")

    # 3. ACP CLI (WorkBuddy/CodeBuddy or Antigravity agy)
    is_cb = bot_env.is_codebuddy_backend(env=env_cfg)
    explicit_cli = (
        env_cfg.get("CODEBUDDY_BIN", "").strip()
        or env_cfg.get("WORKBUDDY_BIN", "").strip()
        or env_cfg.get("AGY_BIN", "").strip()
    ) if is_cb else env_cfg.get("AGY_BIN", "").strip()
    agy_bin = (
        bot_env.resolve_codebuddy_bin(explicit=explicit_cli)
        if is_cb
        else bot_env.resolve_agy_bin(explicit=explicit_cli)
    )
    agy_found = _is_executable(agy_bin)
    if not agy_found:
        which_agy = shutil.which(agy_bin, path=env.get("PATH", ""))
        if which_agy and _is_executable(which_agy):
            agy_bin = which_agy
            agy_found = True
    bot_home_valid, _ = bot_env.validate_bot_agy_home(env_cfg.get("BOT_AGY_HOME", ""), project_dir=p["root"])
    cli_label = "3. WorkBuddy / CodeBuddy CLI (codebuddy)" if is_cb else "3. Antigravity CLI (agy)"
    if agy_found:
        from hakimi.infra import proc as _hproc
        ver_ok, ver_str = _probe_version(_hproc.wrap_windows_batch_cmd([agy_bin, "--version"]), env=env, timeout=8.0)
        ver_note = ver_str if ver_ok and ver_str else "已找到可执行文件"
        pin_note = (
            "（已固定版本）"
            if ((not is_cb) and explicit_cli and bot_home_valid and _is_pinned_agy_bin(agy_bin, bot_home_valid))
            else ""
        )
        _line("OK", cli_label, f"{agy_bin} ({ver_note}){pin_note}")
    else:
        core_ok = False
        _line("FAIL", cli_label, f"未找到可执行文件（当前解析：{agy_bin}）")
        if is_cb:
            next_steps.append("请先安装 CodeBuddy Code CLI（npm i -g @tencent-ai/codebuddy-code）并运行 codebuddy 完成登录，然后检查 bot.env 中的 CODEBUDDY_BIN。")
        else:
            next_steps.append("请先安装 Antigravity CLI (agy) 并完成登录，然后检查 bot.env 中的 AGY_BIN。")

    # 4. Core engine (pure-native)
    _line("OK", "4. 核心引擎 (CORE_ENGINE)", "原生 Python 引擎模式 (native)")

    # 5. bot.env validation
    cfg_ok, cfg_problems, _ = validate_config(p["root"])
    if cfg_ok:
        _line(
            "OK",
            "5. 配置文件一致性",
            f"bot.env 校验通过（原生模式 CORE_ENGINE=native，机器人 QQ {env_cfg.get('BOT_QQ_ID', '-')}，Token {_mask_secret(env_cfg.get('NAPCAT_TOKEN'))}）",
        )
    else:
        core_ok = False
        _line("FAIL", "5. 配置文件一致性", f"发现 {len(cfg_problems)} 项问题：")
        for prob in cfg_problems:
            print(f"       - {prob}")
        next_steps.append("运行配置向导生成或修复配置：python setup_wizard.py")

    # 6. Persona & chat-sandbox sync
    ws_md = p["workspace_gemini"]
    sb_md = p["sandbox_gemini"]
    if not os.path.isfile(ws_md):
        _line("WARN", "6. 人设与沙箱同步", f"缺少 {ws_md}（将无法加载自定义人设）")
    elif not os.path.isfile(sb_md):
        _line("WARN", "6. 人设与沙箱同步", "缺少 chat-sandbox/GEMINI.md（尚未同步）")
        next_steps.append("同步人设到沙箱目录：python bot_runner.py sync-sandbox")
    else:
        try:
            want_bytes, want_agent_bytes = _compile_sandbox_artifacts(p["root"], ws_md)
            with open(sb_md, "rb") as f2:
                synced = want_bytes == f2.read()
            agent_md = os.path.join(p["sandbox_dir"], ".agents", "agents", "hajimi-chat.md")
            if want_agent_bytes:
                if os.path.isfile(agent_md):
                    with open(agent_md, "rb") as fa:
                        agent_synced = want_agent_bytes == fa.read()
                else:
                    agent_synced = False
            else:
                agent_synced = True
        except OSError:
            synced = False
            agent_synced = False
        extra_files = []
        try:
            extra_files = [
                name
                for name in os.listdir(p["sandbox_dir"])
                if name not in ("GEMINI.md", "CODEBUDDY.md") and not name.startswith(".")
            ]
        except OSError:
            pass
        cb_md = os.path.join(p["sandbox_dir"], "CODEBUDDY.md")
        cb_synced = True
        if is_cb:
            try:
                with open(cb_md, "rb") as fcb:
                    cb_synced = want_bytes == fcb.read()
            except OSError:
                cb_synced = False
        if synced and cb_synced and agent_synced and not extra_files:
            sync_ok_msg = (
                "chat-sandbox/CODEBUDDY.md、GEMINI.md 与精简 Agent（hajimi-chat.md）已与人设原稿及当前插件配置同步，沙箱洁净"
                if is_cb
                else "chat-sandbox/GEMINI.md 与精简 Agent（hajimi-chat.md）已与人设原稿及当前插件配置同步，沙箱洁净"
            )
            _line("OK", "6. 人设与沙箱同步", sync_ok_msg)
        else:
            msgs = []
            if not synced:
                msgs.append("GEMINI.md 内容不一致")
            if not cb_synced:
                msgs.append("CODEBUDDY.md 未同步")
            if not agent_synced:
                msgs.append("hajimi-chat.md 未同步")
            if not synced or not cb_synced or not agent_synced:
                next_steps.append("同步人设到沙箱目录：python bot_runner.py sync-sandbox")
            if extra_files:
                msgs.append(f"沙箱存在多余文件：{', '.join(extra_files[:5])}")
            _line("WARN", "6. 人设与沙箱同步", "；".join(msgs))

    # 7. Docker & NapCat reachability
    dinfo = _inspect_napcat_docker(docker_env)
    http_port, ws_port, webui_port = _napcat_ports(p["root"], env_cfg)
    h_ok = _tcp_port_open("127.0.0.1", http_port)
    w_ok = _tcp_port_open("127.0.0.1", ws_port)
    u_ok = _tcp_port_open("127.0.0.1", webui_port)

    if dinfo["container_running"]:
        docker_desc = "Docker 容器 napcat 运行中"
    elif dinfo["docker_running"]:
        docker_desc = f"Docker 已就绪（napcat 容器状态：{dinfo['status']}）"
    elif dinfo["docker_installed"]:
        docker_desc = "已安装 Docker，但后台服务未启动"
    else:
        docker_desc = "未安装 Docker（若使用本机原生 NapCat 属正常）"

    port_desc = (
        f"HTTP({http_port}):{'通' if h_ok else '断'} / "
        f"WS({ws_port}):{'通' if w_ok else '断'} / "
        f"WebUI({webui_port}):{'通' if u_ok else '断'}"
    )
    _line("OK" if (h_ok and w_ok) else "WARN", "7. Docker 与 NapCat", f"{docker_desc} | {port_desc}")
    if not (h_ok and w_ok):
        if dinfo["docker_installed"] and os.path.isfile(p["compose"]):
            next_steps.append("启动 NapCat 容器：python bot_runner.py napcat up（然后访问 http://127.0.0.1:6099/webui/ 扫码登录）")
        else:
            next_steps.append("请启动本机原生 NapCat（或安装 Docker 后运行 python bot_runner.py napcat up），并确认 3000/3001 端口已开启。")

    # 8. Running status (pure-native)
    st = collect_status(p["root"])
    procs = st.get("processes") or {}
    ports_st = st.get("ports") or {}
    hc_st = procs.get("hakimi_core") or {"running": False}
    hw_st = procs.get("hakimi_worker") or {"running": False}
    wu_st = procs.get("webui") or {"running": False}
    core_api_ok = bool((ports_st.get("core_api") or {}).get("reachable"))
    wu_port_ok = bool((ports_st.get("webui") or {}).get("reachable"))
    run_summary = (
        f"hakimi-core:{'运行中' if hc_st.get('running') else '未运行'}(控制口{'通' if core_api_ok else '断'}) | "
        f"hakimi-worker:{'运行中' if hw_st.get('running') else '未运行'} | "
        f"WebUI:{'运行中' if wu_st.get('running') else '未运行'}(端口{'通' if wu_port_ok else '断'})"
    )
    bot_running = bool(hc_st.get("running"))
    _line("OK" if (hc_st.get("running") and hw_st.get("running")) else "INFO", "8. 机器人服务状态", run_summary)

    # 9. Bot-only agy root (only applicable to Antigravity backend)
    if is_cb:
        _line("OK", "9. ACP 后端模式", "WorkBuddy / CodeBuddy Code (codebuddy --acp)，无需 BOT_AGY_HOME 隔离目录")
    else:
        home_tag, home_detail, home_step = _check_bot_agy_home(env_cfg.get("BOT_AGY_HOME", ""), project_dir=p["root"])
        _line(home_tag, "9. 机器人专用 agy 目录", home_detail)
        if home_tag == "FAIL":
            core_ok = False
        if home_step:
            next_steps.append(home_step)

    if core_ok and not bot_running:
        next_steps.append("启动机器人：python bot_runner.py start-bg（后台）或 python bot_runner.py start（前台）")
    if not wu_st.get("running"):
        next_steps.append("打开可视化控制面板：python bot_runner.py webui open")

    print("")
    print("==========================================")
    print("检查结果：核心运行前置条件已全部通过！" if core_ok else "检查结果：存在核心前置条件未就绪（标记为 [FAIL] 的项）。")
    if next_steps:
        print("")
        print("建议下一步：")
        for idx, step in enumerate(next_steps, 1):
            print(f"  {idx}. {step}")
    print("==========================================")
    return 0 if core_ok else 1


# ---------------------------------------------------------------------------
# CLI argument parsing
# ---------------------------------------------------------------------------

def _build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--project-dir",
        default=argparse.SUPPRESS,
        help="项目根目录路径（默认为 bot_runner.py 所在目录）",
    )

    parser = argparse.ArgumentParser(
        prog="bot_runner.py",
        description="QQ 机器人跨平台启动、守护与诊断工具（原生 Python 引擎 · macOS / Linux / Windows）",
    )
    parser.add_argument(
        "--project-dir",
        default=_SCRIPT_DIR,
        help="项目根目录路径（默认为 bot_runner.py 所在目录）",
    )

    sub = parser.add_subparsers(dest="command")

    p_start = sub.add_parser("start", parents=[common], help="前台运行原生机器人（hakimi-core + hakimi-worker）")
    p_start.add_argument(
        "-b",
        "--background",
        "--bg",
        action="store_true",
        dest="background",
        help="在后台启动原生机器人（等价于 start-bg）",
    )
    p_start.add_argument("extra_args", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)

    sub.add_parser("start-bg", parents=[common], help="完全在后台启动原生机器人服务")
    sub.add_parser("stop", parents=[common], help="停止原生机器人服务（hakimi-supervisor/core/worker）")
    sub.add_parser("stop-all", parents=[common], help="停止机器人服务与 Web UI")
    sub.add_parser("restart", parents=[common], help="重启机器人服务（先校验 bot.env 再停启）")
    sub.add_parser("restart-ws-guard", parents=[common], help="热重载 hakimi-core 配置与策略（保留兼容命令名）")

    p_status = sub.add_parser("status", parents=[common], help="查看各进程与本地端口状态")
    p_status.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    p_webui = sub.add_parser("webui", parents=[common], help="管理本地可视化 Web UI")
    p_webui.add_argument("action", choices=["start", "stop", "restart", "status", "fg", "open"], help="Web UI 操作")

    p_napcat = sub.add_parser("napcat", parents=[common], help="管理 NapCat 容器或检查原生 NapCat")
    p_napcat.add_argument("action", choices=["up", "down", "status", "logs"], help="NapCat 操作")
    p_napcat.add_argument("-n", "--tail", type=int, default=80, help="logs 显示行数（默认 80）")
    p_napcat.add_argument("-f", "--follow", action="store_true", help="logs 持续跟踪输出")

    sub.add_parser("sync-sandbox", parents=[common], help="同步 workspace/GEMINI.md 到 chat-sandbox/GEMINI.md")
    sub.add_parser("doctor", parents=[common], help="执行完整环境与配置自检")

    p_pin = sub.add_parser("pin-agy", parents=[common], help="固定当前 agy 版本到 BOT_AGY_HOME/bin/")
    p_pin.add_argument("--home", default=None, help="目标独立目录（默认读取 bot.env 的 BOT_AGY_HOME）")
    p_pin.add_argument("--agy-bin", default=None, help="源 agy 路径（默认自动解析）")

    return parser


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    _, project_explicit = _peek_project_dir_from_argv(raw_argv)
    parser = _build_parser()
    args = parser.parse_args(raw_argv)
    project_dir = os.path.abspath(os.path.expanduser(getattr(args, "project_dir", _SCRIPT_DIR)))
    if project_explicit:
        env_path = os.path.join(project_dir, "bot.env")
        os.environ["BOT_ENV_FILE"] = env_path
        bot_env.ENV_FILE = env_path

    cmd = args.command
    if not cmd:
        parser.print_help()
        return 1

    if cmd == "start":
        extra = list(args.extra_args or [])
        if extra and extra[0] == "--":
            extra = extra[1:]
        if getattr(args, "background", False) and "--background" not in extra:
            extra.insert(0, "--background")
        return cmd_start(project_dir, extra_args=extra)
    if cmd == "start-bg":
        return cmd_start_bg(project_dir)
    if cmd == "stop":
        return cmd_stop(project_dir)
    if cmd == "stop-all":
        return cmd_stop_all(project_dir)
    if cmd == "restart":
        return cmd_restart(project_dir)
    if cmd == "restart-ws-guard":
        return cmd_restart_ws_guard(project_dir)
    if cmd == "status":
        return cmd_status(project_dir, as_json=bool(args.as_json))
    if cmd == "webui":
        return cmd_webui(project_dir, args.action)
    if cmd == "napcat":
        return cmd_napcat(project_dir, args.action, tail=args.tail, follow=args.follow)
    if cmd == "sync-sandbox":
        return 0 if sync_sandbox(project_dir, quiet=False) else 1
    if cmd == "doctor":
        return cmd_doctor(project_dir)
    if cmd == "pin-agy":
        return cmd_pin_agy(project_dir, home_override=args.home, agy_bin_override=args.agy_bin)

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())

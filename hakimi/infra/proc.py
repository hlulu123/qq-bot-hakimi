"""Layer 0 cross-platform process supervision, tree cleanup & usage normalization.

Python 3.9+ stdlib only. Handles Windows .cmd/.bat (agy.cmd) and UTF-8 PowerShell.
"""
from __future__ import annotations

import asyncio
import inspect
import math
import os
import signal
import subprocess
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple


def _windows_no_window_flags() -> int:
    if os.name != "nt":
        return 0
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))


def isolated_popen_kwargs(*, detached: bool = False, extra_win_flags: int = 0) -> Dict[str, Any]:
    """Return platform-appropriate Popen kwargs so a child owns its own process group.

    Note: ``detached`` is accepted for API compatibility, but ``DETACHED_PROCESS``
    is intentionally omitted on Windows because Win32 ignores ``CREATE_NO_WINDOW``
    when combined with ``DETACHED_PROCESS``, causing grandchild console processes
    to pop up visible ``OpenConsole.exe`` windows on Windows 11.
    """
    if os.name == "nt":
        new_grp = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
        return {"creationflags": _windows_no_window_flags() | new_grp | int(extra_win_flags)}
    return {"start_new_session": True}


def _unwrap_windows_npm_cmd(cmd: Sequence[str]) -> Optional[List[str]]:
    """If ``cmd[0]`` is a Windows npm ``.cmd`` shim (e.g. ``codebuddy.cmd``), resolve directly to
    ``[node, <script>, *args]`` so ``cmd.exe`` never mangles empty args like ``--tools ""``."""
    if os.name != "nt" or not cmd:
        return None
    exe = str(cmd[0] or "").strip()
    if not exe.lower().endswith(".cmd") or not os.path.isfile(exe):
        return None
    try:
        with open(exe, "r", encoding="utf-8", errors="ignore") as f:
            body = f.read(4096)
    except OSError:
        return None
    if "%dp0%" not in body.lower():
        return None
    import re
    import shutil

    m = re.search(r'"%dp0%\\([^"]+)"\s+%\*', body, re.IGNORECASE)
    if not m:
        return None
    dp0 = os.path.dirname(os.path.abspath(exe))
    rel_script = m.group(1).lstrip("\\/")
    script_path = os.path.normpath(os.path.join(dp0, rel_script))
    if not os.path.isfile(script_path):
        return None
    local_node = os.path.join(dp0, "node.exe")
    node_bin = local_node if os.path.isfile(local_node) else (shutil.which("node") or "")
    if not node_bin:
        return None
    return [node_bin, script_path, *[str(x) for x in cmd[1:]]]


def wrap_windows_batch_cmd(cmd: Sequence[str]) -> List[str]:
    """Wrap .cmd/.bat executables safely on Windows (unwrapping npm shims directly to ``node``)."""
    argv = [str(x) for x in cmd]
    if os.name == "nt" and argv and argv[0].lower().endswith((".cmd", ".bat")):
        unwrapped = _unwrap_windows_npm_cmd(argv)
        if unwrapped is not None:
            return unwrapped
        comspec = os.environ.get("COMSPEC") or "cmd.exe"
        return [comspec, "/d", "/c", *argv]
    return argv


def _pid_exists_posix(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        wpid, _ = os.waitpid(pid, os.WNOHANG)
        if wpid == pid:
            return False
    except ChildProcessError:
        pass
    except OSError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def kill_process_tree(
    proc: Any,
    *,
    graceful_timeout: float = 1.5,
    kill_timeout: float = 2.0,
) -> bool:
    """Terminate/kill ``proc`` (Process object OR raw int PID) and its process group/tree.

    Returns True if the target process is confirmed dead.
    """
    is_raw_pid = isinstance(proc, int) and not isinstance(proc, bool)
    pid = int(proc) if is_raw_pid else getattr(proc, "pid", None)
    if not pid or pid <= 0:
        return True

    if is_raw_pid:
        if os.name != "nt":
            own_pgid = False
            try:
                child_pgid = os.getpgid(pid)
                own_pgid = child_pgid == pid and child_pgid != os.getpgrp()
            except OSError:
                own_pgid = False

            def _send(sig: int) -> None:
                if own_pgid:
                    try:
                        os.killpg(pid, sig)
                        return
                    except (ProcessLookupError, OSError):
                        pass
                try:
                    os.kill(pid, sig)
                except (ProcessLookupError, OSError):
                    pass

            if _pid_exists_posix(pid):
                _send(signal.SIGTERM)
                deadline = time.monotonic() + max(0.05, float(graceful_timeout))
                while time.monotonic() < deadline and _pid_exists_posix(pid):
                    time.sleep(0.05)
            if _pid_exists_posix(pid):
                _send(getattr(signal, "SIGKILL", signal.SIGTERM))
                deadline = time.monotonic() + max(0.1, float(kill_timeout))
                while time.monotonic() < deadline and _pid_exists_posix(pid):
                    time.sleep(0.05)
            return not _pid_exists_posix(pid)

        # Windows raw PID tree kill
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=max(1.0, float(kill_timeout) + 2.0),
                creationflags=_windows_no_window_flags(),
            )
        except Exception:
            pass
        return True

    poll_fn = getattr(proc, "poll", None)
    is_running = (lambda: poll_fn() is None) if callable(poll_fn) else (lambda: getattr(proc, "returncode", None) is None)

    if os.name != "nt":
        own_pgid = False
        try:
            child_pgid = os.getpgid(pid)
            own_pgid = child_pgid == pid and child_pgid != os.getpgrp()
        except OSError:
            own_pgid = False

        if is_running():
            if own_pgid:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except (ProcessLookupError, OSError):
                    try:
                        proc.terminate()
                    except OSError:
                        pass
            else:
                try:
                    proc.terminate()
                except OSError:
                    pass
            if callable(poll_fn):
                try:
                    proc.wait(timeout=max(0.05, float(graceful_timeout)))
                except Exception:
                    pass
            if is_running():
                sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
                if own_pgid:
                    try:
                        os.killpg(pid, sigkill)
                    except (ProcessLookupError, OSError):
                        try:
                            proc.kill()
                        except OSError:
                            pass
                else:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                if callable(poll_fn):
                    try:
                        proc.wait(timeout=max(0.1, float(kill_timeout)))
                    except Exception:
                        pass

        if own_pgid:
            try:
                os.killpg(pid, signal.SIGTERM)
            except (ProcessLookupError, OSError):
                return
            deadline = time.monotonic() + 0.3
            while time.monotonic() < deadline:
                try:
                    os.killpg(pid, 0)
                except (ProcessLookupError, OSError):
                    return
                time.sleep(0.03)
            try:
                os.killpg(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            except OSError:
                pass
        return

    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            creationflags=_windows_no_window_flags(),
        )
    except Exception:
        if is_running():
            try:
                proc.kill()
            except OSError:
                pass
    try:
        if is_running():
            proc.kill()
        if callable(poll_fn):
            proc.wait(timeout=max(0.1, float(kill_timeout)))
    except Exception:
        pass


async def akill_process_tree(
    proc: Any,
    graceful_timeout: float = 1.5,
    kill_timeout: float = 2.0,
) -> None:
    """Async non-blocking process-tree killer (ZERO synchronous ``time.sleep()``).

    Supports ``asyncio.subprocess.Process``, sync ``subprocess.Popen``, and raw int PIDs
    across both POSIX (process-group SIGTERM -> SIGKILL) and Windows (``taskkill /F /T``).
    """
    if proc is None:
        return
    is_raw_pid = isinstance(proc, int) and not isinstance(proc, bool)
    pid = int(proc) if is_raw_pid else getattr(proc, "pid", None)
    if not pid or pid <= 0:
        return

    if is_raw_pid:
        if os.name != "nt":
            own_pgid = False
            try:
                child_pgid = os.getpgid(pid)
                own_pgid = child_pgid == pid and child_pgid != os.getpgrp()
            except OSError:
                own_pgid = False

            def _send_raw(sig: int) -> None:
                if own_pgid:
                    try:
                        os.killpg(pid, sig)
                        return
                    except (ProcessLookupError, OSError):
                        pass
                try:
                    os.kill(pid, sig)
                except (ProcessLookupError, OSError):
                    pass

            if _pid_exists_posix(pid):
                _send_raw(signal.SIGTERM)
                deadline = time.monotonic() + max(0.05, float(graceful_timeout))
                while time.monotonic() < deadline and _pid_exists_posix(pid):
                    await asyncio.sleep(0.05)
            if _pid_exists_posix(pid):
                _send_raw(getattr(signal, "SIGKILL", signal.SIGTERM))
                deadline = time.monotonic() + max(0.1, float(kill_timeout))
                while time.monotonic() < deadline and _pid_exists_posix(pid):
                    await asyncio.sleep(0.05)
            return

        try:
            tk = await asyncio.create_subprocess_exec(
                "taskkill", "/F", "/T", "/PID", str(pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=_windows_no_window_flags(),
            )
            try:
                await asyncio.wait_for(tk.wait(), timeout=max(1.0, float(kill_timeout) + 2.0))
            except asyncio.TimeoutError:
                try:
                    tk.kill()
                except OSError:
                    pass
        except Exception:
            pass
        return

    poll_fn = getattr(proc, "poll", None)
    is_async_proc = isinstance(proc, asyncio.subprocess.Process) or inspect.iscoroutinefunction(
        getattr(proc, "wait", None)
    )

    def _is_running() -> bool:
        if callable(poll_fn):
            return poll_fn() is None
        return getattr(proc, "returncode", None) is None

    async def _await_exit(timeout_s: float) -> None:
        wait_t = max(0.05, float(timeout_s))
        if is_async_proc:
            try:
                await asyncio.wait_for(proc.wait(), timeout=wait_t)
            except (asyncio.TimeoutError, Exception):
                pass
        elif callable(getattr(proc, "wait", None)):
            try:
                await asyncio.to_thread(proc.wait, timeout=wait_t)
            except Exception:
                pass

    if os.name != "nt":
        own_pgid = False
        try:
            child_pgid = os.getpgid(pid)
            own_pgid = child_pgid == pid and child_pgid != os.getpgrp()
        except OSError:
            own_pgid = False

        if _is_running():
            if own_pgid:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except (ProcessLookupError, OSError):
                    try:
                        proc.terminate()
                    except OSError:
                        pass
            else:
                try:
                    proc.terminate()
                except OSError:
                    pass
            await _await_exit(graceful_timeout)

            if _is_running():
                sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
                if own_pgid:
                    try:
                        os.killpg(pid, sigkill)
                    except (ProcessLookupError, OSError):
                        try:
                            proc.kill()
                        except OSError:
                            pass
                else:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                await _await_exit(kill_timeout)

        if own_pgid:
            try:
                os.killpg(pid, signal.SIGTERM)
            except (ProcessLookupError, OSError):
                return
            deadline = time.monotonic() + 0.3
            while time.monotonic() < deadline:
                try:
                    os.killpg(pid, 0)
                except (ProcessLookupError, OSError):
                    return
                await asyncio.sleep(0.03)
            try:
                os.killpg(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            except OSError:
                pass
        return

    # Windows async tree kill
    try:
        tk = await asyncio.create_subprocess_exec(
            "taskkill", "/F", "/T", "/PID", str(pid),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=_windows_no_window_flags(),
        )
        try:
            await asyncio.wait_for(tk.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            try:
                tk.kill()
            except OSError:
                pass
    except Exception:
        if _is_running():
            try:
                proc.kill()
            except OSError:
                pass
    if _is_running():
        try:
            proc.kill()
        except OSError:
            pass
    await _await_exit(kill_timeout)


def safe_close_pipe(
    stream: Any,
    reader_thread: Any = None,
    *,
    join_timeout: float = 0.0,
) -> bool:
    """Close ``stream`` ONLY if ``reader_thread`` is not blocked reading it."""
    if stream is None:
        return True
    if reader_thread is not None:
        if join_timeout > 0.0 and getattr(reader_thread, "is_alive", lambda: False)():
            try:
                reader_thread.join(timeout=float(join_timeout))
            except Exception:
                pass
        if getattr(reader_thread, "is_alive", lambda: False)():
            return False
    try:
        stream.close()
        return True
    except Exception:
        return False


def posix_ps_env(base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["LC_ALL"] = "C"
    env["TZ"] = "UTC"
    return env


def run_powershell_utf8(
    command: str,
    *,
    timeout: float = 10.0,
    creationflags: Optional[int] = None,
) -> subprocess.CompletedProcess:
    wrapped = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$OutputEncoding = [System.Text.Encoding]::UTF8; "
        + str(command or "")
    )
    flags = _windows_no_window_flags() if creationflags is None else int(creationflags)
    run_kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt" or flags:
        run_kwargs["creationflags"] = flags
    return subprocess.run(["powershell", "-NoProfile", "-Command", wrapped], **run_kwargs)


def get_process_rss_mb(pid: int) -> float:
    """Best-effort RSS in MiB for ``pid`` (returns 0.0 on failure)."""
    try:
        pid_i = int(pid)
        if pid_i <= 0:
            return 0.0
    except (TypeError, ValueError):
        return 0.0
    if os.name != "nt":
        proc_status = f"/proc/{pid_i}/status"
        if os.path.isfile(proc_status):
            try:
                with open(proc_status, "r", encoding="utf-8", errors="replace") as f:
                    for ln in f:
                        if ln.startswith("VmRSS:"):
                            parts = ln.split()
                            if len(parts) >= 2:
                                return round(int(parts[1]) / 1024.0, 1)
            except Exception:
                pass
        try:
            res = subprocess.run(
                ["ps", "-o", "rss=", "-p", str(pid_i)],
                capture_output=True,
                text=True,
                timeout=1.5,
                env=posix_ps_env(),
            )
            if res.returncode == 0 and res.stdout.strip():
                return round(int(res.stdout.strip()) / 1024.0, 1)
        except Exception:
            pass
        return 0.0
    try:
        res = run_powershell_utf8(
            f"(Get-Process -Id {pid_i} -ErrorAction SilentlyContinue).WorkingSet64",
            timeout=2.0,
        )
        if res.returncode == 0 and res.stdout.strip():
            return round(int(res.stdout.strip()) / (1024.0 * 1024.0), 1)
    except Exception:
        pass
    return 0.0


def normalize_usage(raw: Any) -> Optional[Dict[str, int]]:
    """Normalize ACP / Gemini / CodeBuddy / OpenAI token usage payloads into canonical snake_case ints."""
    if not isinstance(raw, dict) or not raw:
        return None

    # CodeBuddy ACP ``usage_update`` carries context ``used``/``size`` at top level
    # and detailed token counts under ``_meta.usage``. Merge both cleanly.
    merged: Dict[str, Any] = dict(raw)
    meta = raw.get("_meta")
    if isinstance(meta, dict):
        meta_usage = meta.get("usage")
        if isinstance(meta_usage, dict):
            for mk, mv in meta_usage.items():
                if mk not in merged or merged[mk] is None:
                    merged[mk] = mv
    prompt_det = merged.get("prompt_tokens_details")
    if isinstance(prompt_det, dict):
        if "cached_tokens" in prompt_det and "cached_tokens" not in merged:
            merged["cached_tokens"] = prompt_det["cached_tokens"]
    comp_det = merged.get("completion_tokens_details")
    if isinstance(comp_det, dict):
        if "reasoning_tokens" in comp_det and "reasoning_tokens" not in merged:
            merged["reasoning_tokens"] = comp_det["reasoning_tokens"]

    def _pick(*keys: str) -> Tuple[int, bool]:
        for k in keys:
            if k in merged and merged[k] is not None and not isinstance(merged[k], bool):
                try:
                    fval = float(merged[k])
                    if not math.isfinite(fval):
                        continue
                    n = int(fval)
                    return (n if n >= 0 else 0), True
                except (TypeError, ValueError, OverflowError):
                    continue
        return 0, False

    inp, has_inp = _pick("inputTokens", "input_tokens", "promptTokenCount", "prompt_tokens")
    cached_read, has_cr = _pick(
        "cachedReadTokens",
        "cache_read_tokens",
        "cached_read_tokens",
        "cachedContentTokenCount",
        "cache_read_input_tokens",
        "prompt_cache_hit_tokens",
        "cached_tokens",
    )
    cached_write, has_cw = _pick(
        "cachedWriteTokens",
        "cache_write_tokens",
        "cached_write_tokens",
        "cache_creation_input_tokens",
        "prompt_cache_write_tokens",
    )
    out, has_out = _pick("outputTokens", "output_tokens", "candidatesTokenCount", "completion_tokens")
    thought, has_th = _pick(
        "thoughtTokens",
        "thinking_tokens",
        "thought_tokens",
        "thoughtsTokenCount",
        "completion_thinking_tokens",
        "reasoning_tokens",
    )
    total, has_tot = _pick("totalTokens", "total_tokens", "totalTokenCount")
    ctx_used, has_ctx_used = _pick("context_used", "contextUsed", "used")
    ctx_size, has_ctx_size = _pick("context_size", "contextSize", "size")

    if not any((has_inp, has_cr, has_cw, has_out, has_th, has_tot, has_ctx_used, has_ctx_size)):
        return None
    summed = inp + cached_read + cached_write + out + thought
    if total <= 0:
        total = summed
    res: Dict[str, int] = {
        "input_tokens": inp,
        "cached_read_tokens": cached_read,
        "cached_write_tokens": cached_write,
        "output_tokens": out,
        "thought_tokens": thought,
        "total_tokens": total,
    }
    if has_ctx_used:
        res["context_used"] = ctx_used
    if has_ctx_size:
        res["context_size"] = ctx_size
    return res

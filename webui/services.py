"""Runtime service integrations, analytics, log parsers, and control actions
for QQ Bot「哈基米」Web UI (Python 3.9 stdlib only).

Integrates with:
- NapCat OneBot v11 HTTP API (short 2s timeouts, 15s group list cache, Docker & Native support)
- Native hakimi-core Control API + `data/runtime.db` (sessions, messages, worker_jobs, analytics)
- Local process table (`ps` on POSIX / `Get-CimInstance Win32_Process` on Windows) cross-checked with `data/run/*.pid`
- Unified structured log parser for native `hakimi-core.log`, `hakimi-worker.log`, and supervisor logs
- Service controls via `bot_runner.py` and `control_client`
"""

import concurrent.futures
import copy
import datetime
import functools
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import control_client, napcat_api, stores
import bot_env  # noqa: E402
from bot_core import sqlite_util as _sqlite_util  # noqa: E402
from bot_core import text_sanitize as _text_sanitize  # noqa: E402
import file_lock  # noqa: E402
import onebot_common  # noqa: E402
import qq_actions  # noqa: E402
import token_usage  # noqa: E402

try:
    import group_requests  # noqa: E402
except ImportError:
    group_requests = None

try:
    import agy_home  # noqa: E402
except ImportError:
    agy_home = None

try:
    import agy_session_alias  # noqa: E402
except ImportError:
    agy_session_alias = None

try:
    import silence_judge  # noqa: E402
except ImportError:
    silence_judge = None

try:
    import chat_history  # noqa: E402
except ImportError:
    chat_history = None

try:
    import sticker_library  # noqa: E402
except ImportError:
    sticker_library = None

try:
    import bot_runner  # noqa: E402
except ImportError:
    bot_runner = None

PROJECT_DIR = stores.PROJECT_DIR
DATA_DIR = stores.DATA_DIR
RUN_DIR = os.path.join(DATA_DIR, "run")
SESSIONS_DIR = os.path.join(DATA_DIR, "sessions")
CC_LOG_PATH = os.path.join(DATA_DIR, "cc-connect.log")
WS_GUARD_LOG_PATH = os.path.join(DATA_DIR, "ws-guard.log")
WEBUI_PID_FILE = os.path.join(RUN_DIR, "webui.pid")
BOT_RUNNER_SCRIPT = os.path.join(PROJECT_DIR, "bot_runner.py")

# 15-second thread-safe cache for NapCat group list
_group_cache_lock = threading.Lock()
_group_cache = {"ts": 0.0, "groups": [], "group_map": {}, "ok": False, "error": ""}
_GROUP_CACHE_TTL = 15.0

# 15-second thread-safe cache for NapCat friend list
_friend_cache_lock = threading.Lock()
_friend_cache = {"ts": 0.0, "friends": [], "ok": False, "error": ""}
_FRIEND_CACHE_TTL = 15.0

# 60-second thread-safe cache for bot's own role in each QQ group
_bot_role_cache_lock = threading.Lock()
_bot_role_cache = {"ts": 0.0, "roles": {}}
_BOT_ROLE_CACHE_TTL = 60.0

# 10-second thread-safe cache for Docker inspect
_docker_cache_lock = threading.Lock()
_docker_cache = {"ts": 0.0, "data": None}
_DOCKER_CACHE_TTL = 10.0

# 2.5-second thread-safe cache for Windows PowerShell process queries
_win_proc_cache_lock = threading.Lock()
_win_proc_cache = {"ts": 0.0, "procs": {}}
_WIN_PROC_CACHE_TTL = 2.5

# 3-second thread-safe cache for inspect_processes()
_proc_cache_lock = threading.Lock()
_proc_cache = {"ts": 0.0, "data": None}
_PROC_CACHE_TTL = 3.0

# 3-second thread-safe cache for get_overview() (+ single-flight compute lock)
_overview_cache_lock = threading.Lock()
_overview_compute_lock = threading.Lock()
_overview_cache = {"ts": 0.0, "data": None}
_OVERVIEW_CACHE_TTL = 3.0

# 15-second thread-safe cache for get_analytics() keyed by runtime.db stat + local hour
_analytics_cache_lock = threading.Lock()
_analytics_cache = {"ts": 0.0, "key": None, "data": None}
_ANALYTICS_CACHE_TTL = 15.0

# Mutexes preventing concurrent service lifecycle / container control races
_control_lock = threading.Lock()
_napcat_container_lock = threading.Lock()

_MAX_HTTP_JSON_BYTES = 4 * 1024 * 1024  # 4 MB cap for local service HTTP responses


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP 3xx redirects so Bearer tokens are never forwarded off-host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"重定向已被安全策略拦截 ({code})", headers, fp
        )


_LOCAL_HTTP_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


_is_ascii_digits = bot_env.is_ascii_digits

_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_QR_BLOCK_RE = re.compile(r"[▄▀█░▓]{6,}")
_QR_TEXT_RE = re.compile(r"(二维码|扫码|请扫描|等待扫码|qrcode|qr\s*code|qlogin)", re.IGNORECASE)
_LOGIN_HINT_RE = re.compile(
    r"(二维码|扫码|请扫描|等待扫码|qrcode|qr\s*code|qlogin|登录|login|掉线|offline|expired|webui|token)",
    re.IGNORECASE,
)

_PS_LINE_RE = re.compile(
    r"^\s*(\d+)\s+(\d+)\s+([\d.]+)\s+(\d+)\s+"
    r"([A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s+(.*)$"
)

_SENDER_HEADER_RE = re.compile(
    r'^\[cc-connect\s+sender_id=(\S+)(?:\s+sender_name="([^"]*)")?\s+platform=(\S+)\s+chat_id=([^\]]+)\]\s*',
    re.DOTALL,
)

_NO_REPLY_RE = re.compile(
    r'^[\s`"\'\[\(\*（【]*NO_REPLY[\s`"\'\]\)\*）】\.。!！~～]*$',
    re.IGNORECASE,
)

_NATIVE_LOG_LINE_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}|\d{2}:\d{2}:\d{2})\]\s+\[([^\]]+)\]\s+(.*)$"
)
_NATIVE_TIME_ONLY_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})$")
_NATIVE_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})$")
_START_BANNER_TS_RE = re.compile(r"^=+\s*START\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\b")
_ANY_LINE_DATE_RE = re.compile(r"(?:^=+\s*START\s+|^\[)(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\b")
_ISO_FRAC_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$")


class ServiceError(stores.StoreError):
    pass


# ---------------------------------------------------------------------------
# Time & formatting helpers (Python 3.9 safe)
# ---------------------------------------------------------------------------

def _now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _ts_to_iso(ts_val):
    """Format a positive Unix timestamp (seconds or ms) into local ISO-8601 string."""
    if isinstance(ts_val, bool) or not isinstance(ts_val, (int, float)):
        return ""
    try:
        ts_f = float(ts_val)
        if ts_f != ts_f or ts_f in (float("inf"), float("-inf")):
            return ""
        if 100_000_000_000 <= ts_f <= 100_000_000_000_000:
            ts_f /= 1000.0
        if 0 < ts_f <= 4_102_444_800:
            return datetime.datetime.fromtimestamp(ts_f).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    return ""


def _core_api_port(env=None):
    src = env if isinstance(env, dict) else stores.parse_bot_env()
    return _env_int(src, "CORE_API_PORT", 9820, minimum=1)


def _env_int(env, key, default, minimum=0):
    try:
        raw = env.get(key)
        return max(minimum, int(raw if raw not in (None, "") else default))
    except (TypeError, ValueError):
        return default


def _is_agy_pinned(explicit_agy, valid_home, resolved_agy=None):
    if not (explicit_agy and valid_home and bot_runner is not None):
        return False
    try:
        target = resolved_agy or bot_env.resolve_agy_bin(explicit=explicit_agy)
        return bool(bot_runner._is_pinned_agy_bin(target, valid_home))
    except Exception:
        return False


def _parse_iso_dt(ts_str):
    """Python 3.9-safe ISO 8601 parser handling arbitrary fractional second lengths and Z."""
    s = str(ts_str or "").strip()
    if not s:
        return None
    m = _ISO_FRAC_RE.match(s)
    if not m:
        return None
    base, frac, tz = m.group(1).replace(" ", "T"), m.group(2), m.group(3)
    iso = f"{base}.{(frac + '000000')[:6]}" if frac else base
    if tz:
        if tz == "Z":
            tz = "+00:00"
        elif len(tz) == 5 and ":" not in tz:
            tz = tz[:3] + ":" + tz[3:]
        iso += tz
    try:
        return datetime.datetime.fromisoformat(iso)
    except ValueError:
        return None


def _http_json(url, method="GET", headers=None, payload=None, timeout=2.5):
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with _LOCAL_HTTP_OPENER.open(req, timeout=timeout) as resp:
            raw_bytes = resp.read(_MAX_HTTP_JSON_BYTES + 1)
            if len(raw_bytes) > _MAX_HTTP_JSON_BYTES:
                return False, "服务端响应体积超过 4MB 上限", resp.status
            raw = raw_bytes.decode("utf-8", errors="replace")
            return True, (json.loads(raw) if raw.strip() else {}), resp.status
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read(4096).decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        try:
            parsed = json.loads(err_body)
            msg = parsed.get("error") or parsed.get("message") or f"HTTP {e.code}"
        except Exception:
            msg = f"HTTP {e.code}: {err_body or e.reason}"
        return False, msg, e.code
    except Exception as e:
        return False, str(e), 0


def _pid_alive(pid):
    return file_lock.is_pid_alive(pid)


_extract_url_port = bot_env.port_from_url


def _invalidate_proc_cache():
    with _win_proc_cache_lock:
        _win_proc_cache["ts"] = 0.0
        _win_proc_cache["procs"] = {}
    with _proc_cache_lock:
        _proc_cache["ts"] = 0.0
        _proc_cache["data"] = None


def invalidate_overview_cache():
    """Clear the short-lived server-side /api/overview TTL cache."""
    with _overview_cache_lock:
        _overview_cache["ts"] = 0.0
        _overview_cache["data"] = None


def _read_pid_file(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            raw = f.read().strip()
        if not raw:
            return None
        if raw.startswith("{"):
            obj = json.loads(raw)
            if isinstance(obj, dict) and obj.get("pid") is not None:
                val = int(obj["pid"])
                return val if val > 0 else None
            return None
        val = int(raw)
        return val if val > 0 else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# NapCat OneBot v11 Client & Docker Inspector
# ---------------------------------------------------------------------------

def _napcat_cfg():
    env = stores.parse_bot_env()
    base = (env.get("NAPCAT_HTTP_URL") or "http://127.0.0.1:3000").strip().rstrip("/")
    try:
        stores.validate_loopback_url(base, allowed_schemes=("http", "https"), label="NAPCAT_HTTP_URL")
    except stores.StoreError as exc:
        raise ServiceError(exc.message, status_code=400)
    token = (env.get("NAPCAT_TOKEN") or "").strip()
    bot_qq = (env.get("BOT_QQ_ID") or "").strip()
    return base, token, bot_qq


def _napcat_call(endpoint, payload=None, timeout=2.0):
    base, token, _ = _napcat_cfg()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    method = "POST" if payload is not None else "GET"
    ok, res, _ = _http_json(f"{base}{endpoint}", method=method, headers=headers, payload=payload, timeout=timeout)
    if not ok:
        return False, res
    if isinstance(res, dict):
        status = str(res.get("status") or "").lower()
        retcode = res.get("retcode", 0)
        if status == "failed" or (isinstance(retcode, int) and retcode != 0):
            return False, res.get("message") or res.get("wording") or f"NapCat retcode={retcode}"
        return True, res.get("data")
    return True, res


def napcat_get_login_info():
    ok, data = _napcat_call("/get_login_info", timeout=2.0)
    if not ok or not isinstance(data, dict):
        return {"ok": False, "user_id": "", "nickname": "", "error": str(data)}
    return {
        "ok": True,
        "user_id": str(data.get("user_id") or ""),
        "nickname": str(data.get("nickname") or ""),
        "error": "",
    }


def napcat_get_status():
    ok, data = _napcat_call("/get_status", timeout=2.0)
    if not ok or not isinstance(data, dict):
        return {"ok": False, "online": False, "good": False, "stat": {}, "error": str(data)}
    stat = data.get("stat") if isinstance(data.get("stat"), dict) else {}
    return {
        "ok": True,
        "online": bool(data.get("online")),
        "good": bool(data.get("good")),
        "stat": stat,
        "error": "",
    }


def napcat_get_version_info():
    ok, data = _napcat_call("/get_version_info", timeout=1.5)
    if not ok or not isinstance(data, dict):
        return {"ok": False, "app_name": "", "app_version": "", "protocol_version": "", "error": str(data)}
    return {
        "ok": True,
        "app_name": str(data.get("app_name") or ""),
        "app_version": str(data.get("app_version") or ""),
        "protocol_version": str(data.get("protocol_version") or ""),
        "error": "",
    }


def napcat_get_online_clients():
    ok, data = _napcat_call("/get_online_clients", timeout=1.5)
    if not ok or not isinstance(data, list):
        return []
    return [c for c in data if isinstance(c, dict)]


def napcat_get_group_list(force=False):
    now = time.time()
    with _group_cache_lock:
        if not force and (now - _group_cache["ts"]) < _GROUP_CACHE_TTL and _group_cache["ts"] > 0:
            return {
                "ok": _group_cache["ok"],
                "groups": list(_group_cache["groups"]),
                "group_map": dict(_group_cache["group_map"]),
                "cached": True,
                "error": _group_cache["error"],
            }

    ok, data = _napcat_call("/get_group_list", timeout=2.0)
    groups = []
    gmap = {}
    err = ""
    if ok and isinstance(data, list):
        for g in data:
            if not isinstance(g, dict):
                continue
            gid = str(g.get("group_id") or "").strip()
            gname = str(g.get("group_name") or "").strip()
            if gid:
                gmap[gid] = gname or f"群 {gid}"
                groups.append({
                    "group_id": gid,
                    "group_name": gname or f"群 {gid}",
                    "member_count": int(g.get("member_count") or 0),
                    "max_member_count": int(g.get("max_member_count") or 0),
                })
    else:
        err = str(data)

    with _group_cache_lock:
        _group_cache.update({
            "ts": now,
            "groups": groups,
            "group_map": gmap,
            "ok": ok,
            "error": err,
        })

    return {"ok": ok, "groups": groups, "group_map": gmap, "cached": False, "error": err}


def napcat_get_friend_list(force=False):
    """Fetch NapCat friend list with 15s thread-safe cache; returns list of {user_id, nickname, remark}."""
    now = time.time()
    with _friend_cache_lock:
        if not force and (now - _friend_cache["ts"]) < _FRIEND_CACHE_TTL and _friend_cache["ts"] > 0:
            return list(_friend_cache["friends"])

    ok, data = _napcat_call("/get_friend_list", timeout=2.0)
    friends = []
    err = ""
    if ok and isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("user_id") or "").strip()
            if not uid:
                continue
            friends.append({
                "user_id": uid,
                "nickname": str(item.get("nickname") or "").strip(),
                "remark": str(item.get("remark") or "").strip(),
            })
    else:
        err = str(data)

    with _friend_cache_lock:
        _friend_cache.update({
            "ts": now,
            "friends": friends,
            "ok": ok,
            "error": err,
        })

    return list(friends)


def napcat_get_bot_group_roles(group_ids, force=False):
    """Query NapCat for the bot's own QQ role ('owner'|'admin'|'member') per group."""
    now = time.time()
    gids = [str(g).strip() for g in (group_ids or []) if _is_ascii_digits(str(g).strip())]
    if not gids:
        return {}
    with _bot_role_cache_lock:
        if (
            not force
            and (now - _bot_role_cache["ts"]) < _BOT_ROLE_CACHE_TTL
            and all(g in _bot_role_cache["roles"] for g in gids)
        ):
            return {g: _bot_role_cache["roles"][g] for g in gids}

    env = stores.parse_bot_env()
    bot_qq = str(env.get("BOT_QQ_ID") or "").strip()
    if not _is_ascii_digits(bot_qq):
        return {g: "unknown" for g in gids}

    def _fetch_role(gid):
        ok, data = _napcat_call(
            "/get_group_member_info",
            payload={"group_id": int(gid), "user_id": int(bot_qq), "no_cache": False},
            timeout=1.2,
        )
        if ok and isinstance(data, dict):
            role = str(data.get("role") or "").strip().lower()
            return gid, (role if role in ("owner", "admin", "member") else "unknown")
        return gid, "unknown"

    target_gids = gids[:40]
    roles = {}
    if len(target_gids) == 1:
        gid, role = _fetch_role(target_gids[0])
        roles[gid] = role
    else:
        deadline = time.monotonic() + 3.5
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(target_gids)))
        try:
            futs = {pool.submit(_fetch_role, gid): gid for gid in target_gids}
            remaining = max(0.0, deadline - time.monotonic())
            done, not_done = concurrent.futures.wait(futs.keys(), timeout=remaining)
            for fut in done:
                gid = futs[fut]
                try:
                    g_out, role = fut.result(timeout=0)
                    roles[g_out] = role
                except Exception:
                    roles[gid] = "unknown"
            for fut in not_done:
                fut.cancel()
                roles[futs[fut]] = "unknown"
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    with _bot_role_cache_lock:
        _bot_role_cache["ts"] = now
        _bot_role_cache["roles"].update(roles)
    return roles


def get_permissions_overview(force_groups=False):
    """Combine bot_permissions store with live NapCat group list & bot roles."""
    glist = napcat_get_group_list(force=force_groups)
    napcat_groups = glist.get("groups") or []
    bot_roles = (
        napcat_get_bot_group_roles([g["group_id"] for g in napcat_groups], force=force_groups)
        if glist.get("ok")
        else {}
    )
    data = stores.get_permissions_state(napcat_groups=napcat_groups, bot_roles=bot_roles)
    data["napcat_online"] = bool(glist.get("ok"))
    return data


def _invalidate_napcat_caches():
    with _docker_cache_lock:
        _docker_cache["ts"] = 0.0
        _docker_cache["data"] = None
    with _group_cache_lock:
        _group_cache["ts"] = 0.0
    with _friend_cache_lock:
        _friend_cache["ts"] = 0.0
    with _bot_role_cache_lock:
        _bot_role_cache["ts"] = 0.0
        _bot_role_cache["roles"].clear()
    napcat_api.invalidate_caches()
    invalidate_overview_cache()


def _format_onebot_segments(segments, raw_message=""):
    if not isinstance(segments, list) or not segments:
        return str(raw_message or "")
    parts = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        st = str(seg.get("type") or "")
        dt = seg.get("data") if isinstance(seg.get("data"), dict) else {}
        if st == "text":
            parts.append(str(dt.get("text") or ""))
        elif st == "at":
            qq = str(dt.get("qq") or "")
            name = str(dt.get("name") or "")
            parts.append("@全体成员" if qq == "all" else f"@{name or qq}")
        elif st == "reply":
            parts.append(f"[回复 #{dt.get('id', '')}]")
        elif st == "face":
            parts.append("[QQ表情]")
        elif st == "mface":
            parts.append(str(dt.get("summary") or "[商城表情]"))
        elif st == "image":
            summary = str(dt.get("summary") or "").strip()
            is_sticker = str(dt.get("sub_type", "")) == "1" or "表情" in summary
            parts.append(summary or ("[表情包]" if is_sticker else "[图片]"))
        elif st == "forward":
            parts.append("[合并转发]")
        elif st == "record":
            parts.append("[语音]")
        elif st == "video":
            parts.append("[视频]")
        elif st == "file":
            parts.append(f"[文件: {dt.get('name') or dt.get('file') or ''}]")
        else:
            parts.append(f"[{st}]")
    return "".join(parts).strip()


def get_napcat_group_history(group_id, count=30):
    gid_str = str(group_id or "").strip()
    if not _is_ascii_digits(gid_str):
        raise ServiceError("group_id 必须是有效的 QQ 群号")
    cnt = min(max(int(count or 30), 1), 100)
    fetch_cnt = min(cnt * 2, 200)

    ok, data = _napcat_call("/get_group_msg_history", payload={"group_id": int(gid_str), "count": fetch_cnt}, timeout=2.5)
    if not ok:
        raise ServiceError(f"NapCat 获取群聊历史失败：{data}", status_code=502)

    raw_msgs = (data or {}).get("messages") if isinstance(data, dict) else []
    if not isinstance(raw_msgs, list):
        raw_msgs = []

    _, _, bot_qq = _napcat_cfg()
    gmap = napcat_get_group_list().get("group_map", {})

    formatted = []
    for m in raw_msgs:
        if not isinstance(m, dict):
            continue
        uid = str(m.get("user_id") or "")
        sender = m.get("sender") if isinstance(m.get("sender"), dict) else {}
        sender_name = str(sender.get("card") or sender.get("nickname") or uid)
        ts = m.get("time")
        ts_iso = _ts_to_iso(ts)
        segs = m.get("message") if isinstance(m.get("message"), list) else []
        text = _format_onebot_segments(segs, m.get("raw_message", ""))
        is_bot_row = bool(bot_qq and uid == bot_qq)
        if is_bot_row and _text_sanitize.is_history_control_text(text, privileged=False):
            continue

        formatted.append({
            "message_id": m.get("message_id"),
            "time": ts,
            "timestamp": ts_iso,
            "user_id": uid,
            "sender_id": uid,
            "sender_name": sender_name,
            "sender": {
                "user_id": uid,
                "nickname": str(sender.get("nickname") or ""),
                "card": str(sender.get("card") or ""),
                "role": str(sender.get("role") or ""),
            },
            "is_bot": is_bot_row,
            "role": "assistant" if is_bot_row else "user",
            "text": text,
            "content": text,
            "raw_message": str(m.get("raw_message") or ""),
            "message": segs,
        })

    if len(formatted) > cnt:
        formatted = formatted[-cnt:]

    return {
        "group_id": gid_str,
        "group_name": gmap.get(gid_str) or f"QQ 群 {gid_str}",
        "count": len(formatted),
        "messages": formatted,
    }


def _to_plain_text_segments(message):
    """Wrap message as OneBot v11 plain-text segment array so raw CQ codes are never executed."""
    text = str(message if message is not None else "").replace("\x00", "")
    return [{"type": "text", "data": {"text": text}}]


def napcat_send_group_msg(group_id, message):
    gid = str(group_id or "").strip()
    if not _is_ascii_digits(gid):
        raise ServiceError("无效的群号")
    segs = _to_plain_text_segments(message)
    ok, data = _napcat_call("/send_group_msg", payload={"group_id": int(gid), "message": segs}, timeout=3.0)
    if not ok:
        raise ServiceError(f"NapCat 群消息发送失败：{data}", status_code=502)
    return data


def napcat_send_private_msg(user_id, message):
    uid = str(user_id or "").strip()
    if not _is_ascii_digits(uid):
        raise ServiceError("无效的用户 QQ 号")
    segs = _to_plain_text_segments(message)
    ok, data = _napcat_call("/send_private_msg", payload={"user_id": int(uid), "message": segs}, timeout=3.0)
    if not ok:
        raise ServiceError(f"NapCat 私聊发送失败：{data}", status_code=502)
    return data


def get_napcat_docker_status(force=False):
    now = time.time()
    with _docker_cache_lock:
        if not force and _docker_cache["data"] is not None and (now - _docker_cache["ts"]) < _DOCKER_CACHE_TTL:
            return dict(_docker_cache["data"])

    env = _build_docker_cli_env()
    result = {
        "container_name": "napcat",
        "available": False,
        "running": False,
        "status": "unknown",
        "image": "",
        "started_at": "",
        "uptime_seconds": None,
    }
    try:
        proc = subprocess.run(
            ["docker", "inspect", "--format", "{{.State.Status}}\t{{.State.StartedAt}}\t{{.Config.Image}}", "napcat"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            env=env,
            creationflags=bot_env.subprocess_creationflags(),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parts = proc.stdout.strip().split("\t")
            status = parts[0].strip() if len(parts) > 0 else "unknown"
            started_at = parts[1].strip() if len(parts) > 1 else ""
            image = parts[2].strip() if len(parts) > 2 else ""
            uptime_sec = None
            dt = _parse_iso_dt(started_at)
            if dt and status == "running":
                uptime_sec = max(0.0, (datetime.datetime.now(datetime.timezone.utc) - dt.astimezone(datetime.timezone.utc)).total_seconds())
            result = {
                "container_name": "napcat",
                "available": True,
                "running": status == "running",
                "status": status,
                "image": image,
                "started_at": started_at,
                "uptime_seconds": round(uptime_sec, 1) if uptime_sec is not None else None,
            }
    except Exception:
        pass

    with _docker_cache_lock:
        _docker_cache["ts"] = now
        _docker_cache["data"] = result
    return dict(result)


def update_group_whitelist_action(enabled, group_ids, restart_ws_guard=False, reload_core=False):
    res = stores.update_group_whitelist(enabled, group_ids)
    control_result = None
    if restart_ws_guard or reload_core:
        control_result = run_control("reload-core")
    invalidate_overview_cache()
    return {
        "whitelist": res["whitelist"],
        "changed_keys": res.get("changed_keys", []),
        "backup_dir": res.get("backup_dir", ""),
        "core_needs_reload": False,
        "control_result": control_result,
    }


def _probe_http_reachable(url, timeout=1.2):
    try:
        stores.validate_loopback_url(url, allowed_schemes=("http", "https"), label="探测地址")
        req = urllib.request.Request(url, method="GET")
        with _LOCAL_HTTP_OPENER.open(req, timeout=timeout) as resp:
            return 200 <= resp.status < 500
    except urllib.error.HTTPError as e:
        return 200 <= e.code < 500
    except Exception:
        return False


def get_napcat_info(force=False):
    """Aggregate NapCat WebUI API dashboard, Docker/Native state, OneBot status/login/groups/friends."""
    env = stores.parse_bot_env()
    webui_meta = stores.get_napcat_webui_meta()
    bot_qq_env = (env.get("BOT_QQ_ID") or "").strip()

    docker_info = get_napcat_docker_status(force=force)
    status_info = napcat_get_status()
    login_info = napcat_get_login_info()
    version_info = napcat_get_version_info()
    group_res = napcat_get_group_list(force=force)
    friends = napcat_get_friend_list(force=force)
    online_clients = napcat_get_online_clients() if status_info.get("ok") else []
    groups = group_res.get("groups") or []

    # Direct authenticated NapCat WebUI API snapshot (versions, login_state/QR, OB11 config, core config, plugins)
    dashboard = napcat_api.get_dashboard_snapshot(bot_qq=bot_qq_env, include_sys=False)
    webui_api_status = dashboard.get("webui_api") or {}
    nc_versions = dashboard.get("versions") or {}
    login_state = dashboard.get("login_state") or {}

    http_url = (env.get("NAPCAT_HTTP_URL") or "http://127.0.0.1:3000").strip()
    ws_url = (env.get("NAPCAT_WS_URL") or "ws://127.0.0.1:3001").strip()
    http_port = _extract_url_port(http_url, 3000)
    ws_port = _extract_url_port(ws_url, 3001)
    mgmt_port = _core_api_port(env)
    guard_port = mgmt_port

    napcat_online = bool(
        (status_info.get("ok") and status_info.get("online"))
        or (login_state.get("ok") and login_state.get("is_login"))
    )
    napcat_good = bool(status_info.get("ok") and status_info.get("good")) if status_info.get("ok") else napcat_online
    onebot_reachable = bool(status_info.get("ok") or login_info.get("ok"))

    webui_reachable = bool(webui_api_status.get("ok"))
    if not webui_reachable and not webui_meta.get("disabled"):
        webui_reachable = _probe_http_reachable(webui_meta["url"], timeout=1.2)

    if docker_info["available"]:
        napcat_mode = "docker"
    elif webui_reachable or onebot_reachable:
        napcat_mode = "native"
    else:
        napcat_mode = "unconfigured"

    raw_webui_token = str(webui_meta.get("token") or "")
    webui_out = {k: v for k, v in webui_meta.items() if k != "token"}
    webui_out["has_token"] = bool(raw_webui_token)
    webui_out["token_masked"] = stores._mask_secret(raw_webui_token)
    webui_out["reachable"] = webui_reachable
    webui_out["api_authenticated"] = bool(webui_api_status.get("authenticated"))
    webui_out["require_2fa"] = bool(webui_api_status.get("require_2fa"))
    webui_out["api_error"] = str(webui_api_status.get("error") or "")

    container_obj = {
        "name": "napcat",
        "available": docker_info["available"],
        "running": docker_info["running"],
        "status": docker_info["status"],
        "image": docker_info.get("image", ""),
        "started_at": docker_info["started_at"],
        "uptime_seconds": docker_info["uptime_seconds"],
    }

    uid_resolved = login_info.get("user_id") or login_state.get("uin") or bot_qq_env
    nick_resolved = login_info.get("nickname") or login_state.get("nick") or ""
    uptime_s = docker_info["uptime_seconds"]
    if docker_info["running"] and uptime_s:
        hrs = int(uptime_s // 3600)
        mins = int((uptime_s % 3600) // 60)
        container_status_str = f"Up {hrs}h {mins}m" if hrs > 0 else f"Up {mins}m"
    elif napcat_mode == "native":
        container_status_str = "native"
    else:
        container_status_str = docker_info["status"] or "unknown"

    versions_out = {
        "napcat": nc_versions.get("napcat") or version_info.get("app_version") or "",
        "qq": nc_versions.get("qq") or "",
        "protocol": version_info.get("protocol_version") or "v11",
        "app_name": version_info.get("app_name") or "NapCat.Onebot",
        "platform": nc_versions.get("platform") or "",
    }

    return {
        "timestamp": _now_iso(),
        "mode": napcat_mode,
        "online": napcat_online,
        "good": napcat_good,
        "docker_status": docker_info["status"],
        "container_status": container_status_str,
        "image": docker_info.get("image", ""),
        "uptime_seconds": uptime_s,
        "user_id": uid_resolved,
        "nickname": nick_resolved,
        "webui": webui_out,
        "webui_url": webui_out["url"],
        "webui_api": webui_api_status,
        "versions": versions_out,
        "login_state": login_state,
        "ob11_config": dashboard.get("ob11_config") or {},
        "napcat_config": dashboard.get("napcat_config") or {},
        "webui_config": dashboard.get("webui_config") or {},
        "plugins": dashboard.get("plugins") or {},
        "log_files": dashboard.get("log_files") or [],
        "sys_status": dashboard.get("sys_status"),
        "online_clients": online_clients,
        "container": container_obj,
        "docker": dict(container_obj),
        "status": {
            "ok": bool(status_info.get("ok")),
            "online": napcat_online,
            "good": napcat_good,
            "stat": status_info.get("stat") or {},
            "error": status_info.get("error", ""),
        },
        "login_info": {
            "ok": bool(login_info.get("ok") or login_state.get("is_login")),
            "user_id": uid_resolved,
            "nickname": nick_resolved,
            "uid": login_state.get("uid") or "",
            "avatar_url": login_state.get("avatar_url") or "",
            "error": login_info.get("error", ""),
        },
        "groups": groups,
        "group_count": len(groups),
        "friends": friends,
        "friend_count": len(friends),
        "group_whitelist": stores.get_group_whitelist(),
        "core_needs_reload": False,
        "ports": {
            "http": http_port,
            "ws": ws_port,
            "webui": webui_out["port"],
            "hakimi_core": mgmt_port,
        },
        "endpoints": {
            "http_url": http_url,
            "ws_url": ws_url,
            "webui_url": webui_out["url"],
            "webui_port": webui_out["port"],
        },
        "http_url": http_url,
        "ws_url": ws_url,
    }


def get_napcat_qrcode():
    """Fetch current NapCat QQ login state + scannable SVG QR code."""
    return napcat_api.get_login_state(include_qr_svg=True)


def refresh_napcat_qrcode():
    """Ask NapCat to refresh QQ login QR code and return updated SVG + login state."""
    return napcat_api.refresh_qrcode()


def napcat_quick_login(uin):
    res = napcat_api.quick_login(uin)
    _invalidate_napcat_caches()
    return res


def napcat_set_auto_login_qq(uin):
    return napcat_api.set_auto_login_qq(uin)


def update_napcat_ob11_config(config_obj):
    res = napcat_api.set_ob11_config(config_obj)
    _invalidate_napcat_caches()
    return res


def update_napcat_core_config(updates):
    return napcat_api.set_core_config(updates)


def set_napcat_plugin_status(plugin_id, enable):
    return napcat_api.set_plugin_status(plugin_id, enable)


def get_napcat_log_files():
    return napcat_api.get_log_files()


def get_napcat_log_file(log_id):
    return napcat_api.get_log_file_content(log_id)


def get_napcat_debug_schemas():
    return napcat_api.get_debug_schemas()


_SAFE_ACTION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")

# Unconditionally blocked OneBot actions (credentials, local file I/O, lifecycle, raw packet)
_DEBUG_BLOCKED_ACTIONS = frozenset({
    "get_cookies",
    "get_credentials",
    "get_csrf_token",
    "get_clientkey",
    "get_rkey",
    "nc_get_rkey",
    "download_file",
    "get_file",
    "get_image",
    "clean_cache",
    "set_restart",
    "set_restart_plugin",
    "_set_model_show",
    "set_model_show",
    "send_packet",
    "bot_exit",
    "reload_event_filter",
    "upload_group_file",
    "upload_private_file",
    "create_group_file_folder",
    "delete_group_file",
    "move_group_file",
    "delete_friend",
    "set_group_leave",
    "set_group_kick",
    "set_group_ban",
    "set_group_admin",
})

# Default read-only OneBot actions permitted by /api/napcat/debug/call
_DEBUG_READONLY_ACTIONS = frozenset({
    "get_login_info",
    "get_status",
    "get_version_info",
    "get_online_clients",
    "get_group_list",
    "get_group_info",
    "get_group_member_list",
    "get_group_member_info",
    "get_group_honor_info",
    "get_group_msg_history",
    "get_group_system_msg",
    "get_group_at_all_remain",
    "get_essence_msg_list",
    "get_friend_list",
    "get_stranger_info",
    "get_msg",
    "get_forward_msg",
    "can_send_image",
    "can_send_record",
})


def _debug_allow_mutating_enabled():
    return os.environ.get("WEBUI_DEBUG_ALLOW_MUTATING", "").strip().lower() in ("1", "true", "yes", "on")


def call_napcat_debug_api(action, params=None):
    """Execute a restricted OneBot v11 action via OneBot HTTP API (or NapCat WebUI Debug fallback)."""
    act = str(action or "").strip().lstrip("/")
    if not act or ".." in act or not _SAFE_ACTION_RE.match(act):
        raise ServiceError("无效的 OneBot 接口名（仅允许字母、数字、下划线、点、连字符）", status_code=400)
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ServiceError("接口参数 params 必须是 JSON 对象", status_code=400)

    act_low = act.lower()
    # Strip OneBot v11 transport suffixes (_async / _rate_limited) and leading underscores
    # before evaluating blocklist so `get_cookies_async` / `_get_rkey_rate_limited` cannot bypass it.
    act_base = re.sub(r"(?:_async|_rate_limited)+$", "", act_low).lstrip("_")
    if (
        act_low in _DEBUG_BLOCKED_ACTIONS
        or act_low.lstrip("_") in _DEBUG_BLOCKED_ACTIONS
        or act_base in _DEBUG_BLOCKED_ACTIONS
    ):
        raise stores.ForbiddenError(f"安全策略永久禁止通过接口调试调用高危 OneBot 动作：{act}")

    if act_low not in _DEBUG_READONLY_ACTIONS:
        if not _debug_allow_mutating_enabled():
            raise stores.ForbiddenError(
                f"接口调试默认仅允许只读 OneBot 动作（已拒绝：{act}）；如需调试其他非高危动作请设置环境变量 WEBUI_DEBUG_ALLOW_MUTATING=1"
            )
        ts = time.strftime("%H:%M:%S")
        param_keys = sorted(str(k) for k in params.keys())[:20]
        sys.stderr.write(
            f"[{ts}] [webui-audit] debug/call mutating action={act} param_keys={param_keys}\n"
        )
        sys.stderr.flush()

    t0 = time.monotonic()
    base, token, _ = _napcat_cfg()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    ok, raw_resp, http_status = _http_json(
        f"{base}/{act}",
        method="POST",
        headers=headers,
        payload=params,
        timeout=8.0,
    )
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)

    if ok:
        retcode = raw_resp.get("retcode") if isinstance(raw_resp, dict) else 0
        status_str = str(raw_resp.get("status") or "ok") if isinstance(raw_resp, dict) else "ok"
        return {
            "ok": status_str.lower() != "failed" and (retcode in (0, None)),
            "via": "onebot_http",
            "action": act,
            "http_status": http_status,
            "status": status_str,
            "retcode": retcode,
            "elapsed_ms": elapsed_ms,
            "response": raw_resp,
            "error": "" if (status_str.lower() != "failed" and retcode in (0, None)) else (
                (raw_resp.get("message") or raw_resp.get("wording") or f"retcode={retcode}")
                if isinstance(raw_resp, dict) else ""
            ),
        }

    # Fallback to NapCat WebUI Debug endpoint if OneBot HTTP adapter is stopped/unreachable
    t1 = time.monotonic()
    ok2, data2, err2 = napcat_api.api_request(
        "POST",
        "/api/Debug/call",
        payload={"action": act, "params": params},
        timeout=8.0,
    )
    elapsed2 = round((time.monotonic() - t1) * 1000.0, 1)
    if ok2:
        return {
            "ok": True,
            "via": "napcat_webui_debug",
            "action": act,
            "http_status": 200,
            "status": "ok",
            "retcode": 0,
            "elapsed_ms": elapsed2,
            "response": data2,
            "error": "",
        }

    return {
        "ok": False,
        "via": "onebot_http",
        "action": act,
        "http_status": http_status,
        "status": "failed",
        "retcode": -1,
        "elapsed_ms": elapsed_ms,
        "response": None,
        "error": f"OneBot HTTP 调用失败：{raw_resp}；NapCat Debug 兜底失败：{err2}",
    }


def restart_napcat_process():
    res = napcat_api.restart_napcat_process()
    _invalidate_napcat_caches()
    return res


def get_napcat_logs(lines=120):
    """Fetch recent `docker logs` for napcat, stripping ANSI escapes & detecting QR/login hints."""
    try:
        n = int(lines)
    except (ValueError, TypeError):
        n = 120
    n = min(max(n, 20), 500)

    def _err_resp(msg):
        return {
            "ok": False,
            "lines": [],
            "requested_lines": n,
            "count": 0,
            "clean_lines": [],
            "clean_text": "",
            "raw": "",
            "has_qr_hint": False,
            "has_login_hint": False,
            "login_hints": [],
            "error": msg,
        }

    env = _build_docker_cli_env()
    try:
        proc = subprocess.run(
            ["docker", "logs", "--tail", str(n), "--timestamps", "napcat"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4.0,
            env=env,
            creationflags=bot_env.subprocess_creationflags(),
        )
    except FileNotFoundError:
        return _err_resp("未检测到 Docker 命令（如使用本机原生 NapCat，请直接在 NapCat WebUI 或本地终端窗口查看日志与扫码二维码）")
    except subprocess.TimeoutExpired:
        return _err_resp("读取 NapCat 容器日志超时（>4s）")
    except Exception as e:
        return _err_resp(f"执行 docker logs 失败：{e}")

    raw_text = stores.redact_log_secrets(proc.stdout or "")
    raw_lines = raw_text.splitlines()
    clean_lines = [stores.redact_log_secrets(_ANSI_ESCAPE_RE.sub("", line).rstrip("\r")) for line in raw_lines]

    has_qr_hint = False
    login_hints = []
    for cl in clean_lines:
        if _QR_BLOCK_RE.search(cl) or _QR_TEXT_RE.search(cl):
            has_qr_hint = True
        if _LOGIN_HINT_RE.search(cl) and not _QR_BLOCK_RE.search(cl):
            login_hints.append(cl)

    return {
        "ok": proc.returncode == 0,
        "lines": clean_lines,
        "requested_lines": n,
        "count": len(clean_lines),
        "clean_lines": clean_lines,
        "clean_text": "\n".join(clean_lines),
        "raw": raw_text,
        "has_qr_hint": has_qr_hint,
        "has_login_hint": bool(login_hints) or has_qr_hint,
        "login_hints": login_hints[-12:],
        "error": "" if proc.returncode == 0 else (clean_lines[-1] if clean_lines else f"docker logs 返回码 {proc.returncode}"),
    }


def control_napcat_container(action):
    """Start, stop, or restart the local `napcat` Docker container safely."""
    act = str(action or "").strip().lower()
    if act not in ("start", "stop", "restart"):
        raise ServiceError(f"不支持的 NapCat 容器操作：{action}", status_code=400)

    if not _napcat_container_lock.acquire(timeout=2.0):
        raise ServiceError("另一项 NapCat 容器控制操作正在执行中，请稍后再试", status_code=409)
    try:
        return _control_napcat_container_locked(act)
    finally:
        _napcat_container_lock.release()


def _build_docker_cli_env():
    """Return a minimal scrubbed environment for Docker CLI (never leaks bot.env secrets)."""
    base = bot_env.build_sandbox_subprocess_env()
    for k, v in os.environ.items():
        ku = str(k).upper()
        if ku.startswith(("DOCKER_", "COMPOSE_", "BUILDKIT_", "XDG_")) or ku in (
            "HOME",
            "USER",
            "LOGNAME",
            "TMPDIR",
            "TEMP",
            "TMP",
            "PATH",
            "LANG",
            "LC_ALL",
            "LC_CTYPE",
            "SSH_AUTH_SOCK",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "SYSTEMROOT",
            "COMSPEC",
        ):
            base[k] = v
    return base


def _run_docker_cli(args, timeout, env):
    proc = subprocess.run(
        ["docker"] + list(args),
        cwd=PROJECT_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        creationflags=bot_env.subprocess_creationflags(),
    )
    return proc.returncode, _ANSI_ESCAPE_RE.sub("", (proc.stdout or "")).strip()


def _control_napcat_container_locked(act):
    env = _build_docker_cli_env()
    timeouts = {"start": 20.0, "stop": 25.0, "restart": 30.0}
    ok_msgs = {
        "start": "NapCat 容器已启动，请稍候几秒等待 QQ 连接就绪。",
        "stop": "NapCat 容器已停止。",
        "restart": "NapCat 容器已重启，请稍候几秒刷新在线状态。",
    }
    fail_labels = {"stop": "停止", "restart": "重启"}

    try:
        rc, output = _run_docker_cli([act, "napcat"], timeouts[act], env)
        if rc == 0:
            _invalidate_napcat_caches()
            return {"action": act, "ok": True, "message": ok_msgs[act], "output": output}

        if act == "start":
            compose_path = os.path.join(PROJECT_DIR, "docker-compose.napcat.yml")
            if not os.path.isfile(compose_path):
                raise ServiceError(f"docker start 失败且未找到 docker-compose.napcat.yml：{output}", status_code=500)
            crc, coutput = _run_docker_cli(["compose", "-f", compose_path, "up", "-d"], 45.0, env)
            if crc != 0:
                raise ServiceError(f"启动 NapCat 容器失败：{coutput or output}", status_code=500)
            _invalidate_napcat_caches()
            return {
                "action": act,
                "ok": True,
                "message": "已通过 docker-compose.napcat.yml 启动 NapCat 容器。",
                "output": coutput,
            }

        raise ServiceError(f"{fail_labels[act]} NapCat 容器失败：{output}", status_code=500)
    except ServiceError:
        raise
    except subprocess.TimeoutExpired:
        raise ServiceError(f"NapCat 容器操作（{act}）执行超时", status_code=504)
    except Exception as e:
        raise ServiceError(f"NapCat 容器操作（{act}）失败：{e}", status_code=500)


# ---------------------------------------------------------------------------
# Native Sessions (hakimi-core Control API + runtime.db)
# ---------------------------------------------------------------------------

def _cc_call(*args, **kwargs):
    """Compatibility stub retained for legacy test patches; native runtime has no cc-connect."""
    return False, "native_engine_only", 0


def _parse_session_key(session_key, admin_ids):
    sk = str(session_key or "").strip()
    if sk.startswith("qq:g:"):
        return True, sk[5:], False
    if sk.startswith("g:"):
        return True, sk[2:], False
    if sk.startswith("dm:"):
        uid = sk[3:]
        return False, uid, (uid in admin_ids)
    if sk.startswith("qq:"):
        uid = sk[3:]
        return False, uid, (uid in admin_ids)
    return False, sk, False


def _read_session_aliases_readonly():
    """Read data/agy_session_alias.json without modifying or quarantining it."""
    if agy_session_alias is None:
        return {}
    try:
        path = agy_session_alias.get_alias_file()
        if not os.path.isfile(path):
            return {}
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _resolve_alias_meta(agent_sid, aliases):
    sid = str(agent_sid or "").strip()
    if not sid or not isinstance(aliases, dict) or sid not in aliases:
        return {"agy_session_id": sid, "agy_agent": "", "rollover_count": 0, "alias_updated_at": 0}
    cur = sid
    seen = {cur}
    agent = ""
    history_sids = set()
    updated_at = 0
    hops = 0
    while cur in aliases:
        ent = aliases.get(cur)
        if not isinstance(ent, dict):
            break
        raw_agent = str(ent.get("agent") or "").strip()
        if raw_agent:
            agent = raw_agent
        hist = ent.get("history")
        if isinstance(hist, list):
            for h in hist:
                if isinstance(h, str) and h:
                    history_sids.add(h)
        try:
            ts_val = int(ent.get("updated_at") or 0)
            if ts_val > updated_at:
                updated_at = ts_val
        except (TypeError, ValueError):
            pass
        tgt = str(ent.get("current") or "").strip()
        if not tgt or tgt == cur or tgt in seen:
            break
        seen.add(tgt)
        cur = tgt
        hops += 1
    return {
        "agy_session_id": cur,
        "agy_agent": agent,
        "rollover_count": max(hops, len(history_sids)),
        "alias_updated_at": updated_at,
    }


def _is_silent_assistant_text(content, is_admin_dm=False):
    return bool(
        _NO_REPLY_RE.match(content)
        or _text_sanitize.is_silent_marker_only(content)
        or (
            (not is_admin_dm)
            and (
                _text_sanitize.has_leading_silent_bleed(content, include_follow_repeat=True)
                or _text_sanitize.is_history_control_text(content, privileged=False)
                or (bool(content) and not _text_sanitize.strip_thought_leaks(content, privileged=False))
                or _text_sanitize.is_quota_error_text(content)
                or _text_sanitize.is_upstream_error_text(content)
            )
        )
    )


def _enrich_session_item(raw, group_map, mem_names, admin_ids, aliases=None):
    sid = str(raw.get("id") or "")
    skey = str(raw.get("session_key") or "")
    is_group, target_id, is_admin_dm = _parse_session_key(skey, admin_ids)

    raw_chat_name = str(raw.get("chat_name") or "").strip()
    raw_user_name = str(raw.get("user_name") or "").strip()
    raw_name = str(raw.get("name") or "").strip()

    if is_group:
        resolved_name = group_map.get(target_id) or raw_chat_name or raw_name or f"QQ 群 {target_id}"
    else:
        resolved_name = raw_user_name or mem_names.get(target_id) or raw_name or f"QQ 用户 {target_id}"

    last_msg = raw.get("last_message")
    last_msg_clean = None
    if isinstance(last_msg, dict):
        lm_content = _SENDER_HEADER_RE.sub("", str(last_msg.get("content") or "")).strip()
        last_msg_clean = {
            "role": str(last_msg.get("role") or ""),
            "content": lm_content,
            "is_silent": bool(
                last_msg.get("role") == "assistant"
                and _is_silent_assistant_text(lm_content, is_admin_dm=is_admin_dm)
            ),
            "timestamp": str(last_msg.get("timestamp") or ""),
        }

    agent_sid = str(raw.get("agent_session_id") or "").strip()
    alias_meta = _resolve_alias_meta(agent_sid, aliases or {})

    return {
        "id": sid,
        "session_key": skey,
        "platform": str(raw.get("platform") or "qq"),
        "agent_type": str(raw.get("agent_type") or "acp-native"),
        "agent_session_id": agent_sid,
        "agy_session_id": alias_meta["agy_session_id"],
        "agy_agent": alias_meta["agy_agent"],
        "rollover_count": alias_meta["rollover_count"],
        "alias_updated_at": alias_meta["alias_updated_at"],
        "is_group": is_group,
        "type": "group" if is_group else "private",
        "target_id": target_id,
        "group_id": target_id if is_group else "",
        "user_id": "" if is_group else target_id,
        "is_admin_dm": is_admin_dm,
        "work_dir_mode": "workspace" if is_admin_dm else "chat-sandbox",
        "name": resolved_name,
        "display_name": resolved_name,
        "chat_name": raw_chat_name or (resolved_name if is_group else ""),
        "user_name": raw_user_name or ("" if is_group else resolved_name),
        "live": bool(raw.get("live", False)),
        "active": bool(raw.get("active", False)),
        "history_count": int(raw.get("history_count") or 0),
        "message_count": int(raw.get("history_count") or 0),
        "created_at": str(raw.get("created_at") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
        "last_user_activity": str(raw.get("last_user_activity") or raw.get("updated_at") or ""),
        "last_message": last_msg_clean,
    }


def list_sessions():
    env = stores.parse_bot_env()
    admin_ids = set(stores._split_csv(env.get("ADMIN_QQ_IDS", "")))
    group_map = napcat_get_group_list().get("group_map", {})
    mem_names = stores._memory_user_map()

    ok, data = control_client.list_sessions(env)
    rows = data.get("sessions") if (ok and isinstance(data, dict) and isinstance(data.get("sessions"), list)) else None
    source = "hakimi-core" if rows is not None else "runtime-db"
    if rows is None:
        try:
            from hakimi.store import sessions as _rt_sess
            rows = _rt_sess.list_sessions(db_path=_resolve_analytics_runtime_db_path(env))
        except Exception:
            rows = []

    enriched = []
    for r in rows or []:
        ck = str(r.get("chat_key") or "")
        is_grp = ck.startswith("g:")
        tid = ck[2:] if is_grp else (ck[3:] if ck.startswith("dm:") else ck)
        disp = (group_map.get(tid) or f"QQ 群 {tid}") if is_grp else (mem_names.get(tid) or f"QQ {tid}")
        upd_iso = _ts_to_iso(int(r.get("updated_at") or 0))
        enriched.append({
            "id": ck,
            "name": disp,
            "session_key": ck,
            "chat_key": ck,
            "platform": "qq",
            "is_group": is_grp,
            "target_id": tid,
            "is_admin": (not is_grp) and (tid in admin_ids),
            "display_name": disp,
            "agent_type": "acp-native",
            "agent_session_id": str(r.get("active_agy_sid") or ""),
            "model": str(r.get("model") or ""),
            "thought_level": str(r.get("thought_level") or ""),
            "turns_since_rollover": int(r.get("turns_since_rollover") or 0),
            "active": True,
            "live": bool(ok and r.get("active_agy_sid")),
            "history_count": int(r.get("turns_since_rollover") or 0),
            "updated_at": upd_iso,
            "last_message": "",
        })
    enriched.sort(key=lambda s: (1 if s["live"] else 0, s["updated_at"]), reverse=True)
    return {
        "sessions": enriched,
        "source": source,
        "total": len(enriched),
        "live_count": sum(1 for s in enriched if s["live"]),
        "active_count": len(enriched),
    }


def parse_session_messages(history, limit=120, hide_silent=False, query="", is_admin_dm=False):
    """Clean legacy sender prefixes & tag NO_REPLY / FOLLOW_REPEAT messages."""
    q_low = (query or "").strip().lower()
    silent_count = 0
    replied_count = 0
    follow_repeat_count = 0
    parsed_all = []

    for idx, msg in enumerate(history or []):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        raw_content = str(msg.get("content") or "")
        ts = str(msg.get("timestamp") or "")

        sender_id = str(msg.get("sender_id") or "")
        sender_name = str(msg.get("sender_name") or "")
        platform = str(msg.get("platform") or "qq")
        chat_id = str(msg.get("chat_id") or "")
        content = raw_content

        m = _SENDER_HEADER_RE.match(raw_content)
        if m:
            sender_id = m.group(1) or ""
            sender_name = m.group(2) or ""
            platform = m.group(3) or "qq"
            chat_id = m.group(4) or ""
            content = raw_content[m.end():]

        stripped = content.strip()
        is_silent = bool(role == "assistant" and _is_silent_assistant_text(stripped, is_admin_dm=is_admin_dm))
        is_follow_repeat = bool(
            role == "assistant"
            and (stripped.upper() == "FOLLOW_REPEAT" or _text_sanitize.is_follow_repeat_only(stripped))
        )
        media_only = bool(role == "user" and stripped == "")

        if role == "assistant":
            if is_silent:
                silent_count += 1
            else:
                replied_count += 1
            if is_follow_repeat:
                follow_repeat_count += 1

        if hide_silent and is_silent:
            continue
        if q_low and q_low not in f"{content} {sender_name} {sender_id}".lower():
            continue

        parsed_all.append({
            "index": idx,
            "role": role,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "platform": platform,
            "chat_id": chat_id,
            "content": content,
            "media_only": media_only,
            "is_silent": is_silent,
            "is_follow_repeat": is_follow_repeat,
            "timestamp": ts,
        })

    if limit and limit > 0 and len(parsed_all) > limit:
        parsed_all = parsed_all[-limit:]

    return {
        "messages": parsed_all,
        "total_history": len(history or []),
        "returned": len(parsed_all),
        "silent_count": silent_count,
        "replied_count": replied_count,
        "follow_repeat_count": follow_repeat_count,
    }


def _normalize_native_chat_key(session_id):
    sid = str(session_id or "").strip()
    if sid.startswith(("g:", "dm:")):
        return sid
    if sid.startswith("qq:g:"):
        return f"g:{sid[5:]}"
    if sid.startswith("qq:"):
        return f"dm:{sid[3:]}"
    return ""


def get_session_detail(session_id, limit=120, hide_silent=False, query=""):
    sid = str(session_id or "").strip()
    if not sid or "/" in sid or ".." in sid:
        raise ServiceError("无效的会话 ID")

    lim = min(max(int(limit or 120), 1), 1000)
    fetch_lim = min(lim * 3, 1500) if (hide_silent or query) else lim

    env = stores.parse_bot_env()
    admin_ids = set(stores._split_csv(env.get("ADMIN_QQ_IDS", "")))
    group_map = napcat_get_group_list().get("group_map", {})
    mem_names = stores._memory_user_map()

    from hakimi.store import messages as _rt_msgs
    from hakimi.store import runtime_db as _rt_db
    from hakimi.store import sessions as _rt_sess

    rt_db_path = _resolve_analytics_runtime_db_path(env)
    norm_ck = _normalize_native_chat_key(sid)

    sess_row = _rt_sess.get_session(sid, db_path=rt_db_path)
    if sess_row is None and norm_ck and norm_ck != sid:
        sess_row = _rt_sess.get_session(norm_ck, db_path=rt_db_path)
    if sess_row is None:
        sess_row = _rt_sess.get_session_by_sid(sid, db_path=rt_db_path)

    ck = str((sess_row or {}).get("chat_key") or norm_ck or sid).strip()
    total_msg_count = 0
    try:
        with _rt_db.read_conn(rt_db_path) as conn:
            cnt_row = conn.execute("SELECT COUNT(*) FROM messages WHERE chat_key = ?", (ck,)).fetchone()
            total_msg_count = int(cnt_row[0] or 0) if cnt_row else 0
    except Exception:
        total_msg_count = 0

    if sess_row is None and total_msg_count == 0:
        raise stores.NotFoundError(f"找不到会话：{sid}")

    sess_row = sess_row or {
        "chat_key": ck,
        "active_agy_sid": "",
        "agent_name": "hajimi-chat",
        "model": "",
        "thought_level": "",
        "history_sids": [],
        "turns_since_rollover": 0,
        "rollover_due": False,
        "session_generation": 1,
        "pending_summary": "",
        "untrusted_taint": [],
        "last_active_ts": 0,
        "updated_at": 0,
    }

    raw_msgs = (
        _rt_msgs.search_fts(ck, query, limit=min(fetch_lim, 100), db_path=rt_db_path)
        if query
        else _rt_msgs.get_recent(ck, limit=min(fetch_lim, 500), db_path=rt_db_path)
    )

    is_group, target_id, _ = _parse_session_key(ck, admin_ids)
    history = [
        {
            "role": "assistant" if m.get("is_bot") else "user",
            "sender_id": str(m.get("user_id") or ""),
            "sender_name": str(m.get("sender_name") or ""),
            "platform": "qq",
            "chat_id": target_id,
            "content": str(m.get("text") or ""),
            "timestamp": _ts_to_iso(int(m.get("ts") or 0)),
        }
        for m in (raw_msgs or [])
    ]

    upd_ts = int(sess_row.get("updated_at") or sess_row.get("last_active_ts") or 0)
    if upd_ts <= 0 and raw_msgs:
        upd_ts = int(raw_msgs[-1].get("ts") or 0)
    upd_iso = _ts_to_iso(upd_ts)
    active_sid = str(sess_row.get("active_agy_sid") or "")
    core_ok, _ = control_client.get_status(env)
    disp = (group_map.get(target_id) or f"QQ 群 {target_id}") if is_group else (mem_names.get(target_id) or f"QQ 用户 {target_id}")
    raw_session = {
        "id": ck,
        "name": disp,
        "session_key": ck,
        "chat_key": ck,
        "platform": "qq",
        "agent_type": "acp-native",
        "agent_session_id": active_sid,
        "active": True,
        "live": bool(core_ok and active_sid),
        "history_count": total_msg_count,
        "history": history,
        "updated_at": upd_iso,
        "last_user_activity": upd_iso,
        "last_message": history[-1] if history else None,
    }
    session_meta = _enrich_session_item(raw_session, group_map, mem_names, admin_ids)
    session_meta.update({
        "chat_key": ck,
        "agent_session_id": active_sid,
        "agy_session_id": active_sid,
        "agy_agent": str(sess_row.get("agent_name") or "hajimi-chat"),
        "model": str(sess_row.get("model") or ""),
        "thought_level": str(sess_row.get("thought_level") or ""),
        "turns_since_rollover": int(sess_row.get("turns_since_rollover") or 0),
        "rollover_due": bool(sess_row.get("rollover_due")),
        "session_generation": int(sess_row.get("session_generation") or 1),
        "rollover_count": len(sess_row.get("history_sids") or []),
        "pending_summary": str(sess_row.get("pending_summary") or ""),
        "untrusted_taint": list(sess_row.get("untrusted_taint") or []),
    })

    parsed = parse_session_messages(
        history,
        limit=lim,
        hide_silent=hide_silent,
        query=query,
        is_admin_dm=bool(session_meta.get("is_admin_dm")),
    )

    return {
        "session": session_meta,
        "id": session_meta["id"],
        "session_key": session_meta["session_key"],
        "chat_key": ck,
        "agent_session_id": session_meta["agent_session_id"],
        "source": "runtime-db",
        "messages": parsed["messages"],
        "total_history": total_msg_count,
        "history_count": total_msg_count,
        "silent_count": parsed["silent_count"],
        "replied_count": parsed["replied_count"],
        "follow_repeat_count": parsed["follow_repeat_count"],
    }


def delete_session(session_id):
    sid = str(session_id or "").strip()
    if not sid or "/" in sid or ".." in sid:
        raise ServiceError("无效的会话 ID")
    env = stores.parse_bot_env()
    ok, data = control_client.delete_session(sid, env=env)
    if ok:
        return {"deleted": True, "session_id": sid, "detail": data}
    try:
        from hakimi.store import sessions as _rt_sess
        if _rt_sess.delete_session(sid, db_path=_resolve_analytics_runtime_db_path(env)):
            return {"deleted": True, "session_id": sid, "detail": {"source": "runtime-db"}}
    except Exception:
        pass
    raise ServiceError(f"删除会话失败：{data}", status_code=502)


def send_session_message(payload):
    if not isinstance(payload, dict):
        raise ServiceError("请求体必须是 JSON 对象")

    message = str(payload.get("message") or payload.get("text") or "").strip()
    if not message:
        raise ServiceError("发送消息内容不能为空")

    session_key = str(payload.get("session_key") or "").strip()
    chat_type = str(payload.get("chat_type") or payload.get("target_type") or "").strip().lower()
    target_id = str(payload.get("target_id") or payload.get("group_id") or payload.get("user_id") or "").strip()
    channel = str(payload.get("channel") or payload.get("via") or payload.get("mode") or "hakimi-core").strip().lower()
    force_direct = bool(
        payload.get("direct_napcat")
        or payload.get("force_direct")
        or channel == "napcat-direct"
    )

    if not session_key and target_id:
        session_key = f"g:{target_id}" if chat_type == "group" else f"dm:{target_id}"

    if not target_id and session_key:
        is_grp, tid, _ = _parse_session_key(session_key, set())
        target_id = tid
        if not chat_type:
            chat_type = "group" if is_grp else "private"

    is_group = bool(chat_type == "group" or session_key.startswith(("qq:g:", "g:")))
    env = stores.parse_bot_env()

    if session_key.startswith(("g:", "dm:")):
        ck = session_key
    elif target_id:
        ck = f"g:{target_id}" if is_group else f"dm:{target_id}"
    else:
        ck = ""

    def _direct_send(path_label, fallback_used=False, fallback_reason=""):
        if not target_id:
            raise ServiceError("缺少目标群号或 QQ 号")
        res = napcat_send_group_msg(target_id, message) if is_group else napcat_send_private_msg(target_id, message)
        out = {
            "sent": True,
            "channel": "napcat",
            "requested_channel": channel,
            "path": path_label,
            "fallback_used": fallback_used,
            "target_id": target_id,
            "chat_key": ck,
            "result": res,
        }
        if fallback_reason:
            out["fallback_reason"] = fallback_reason
        return out

    if force_direct:
        return _direct_send("napcat_direct_explicit")

    if not ck:
        raise ServiceError("缺少目标群号或 QQ 号")

    if channel == "napcat":
        # Prefer hakimi-core Control API (OutboundActionEngine + BotMsgIdRing) when Core is reachable
        core_ok, _ = control_client.get_status(env)
        if not core_ok:
            return _direct_send("napcat_direct_fallback", fallback_used=True, fallback_reason="core_offline")

    ok, data = control_client.send_message({"chat_key": ck, "message": message}, env=env)
    if not ok:
        raise ServiceError(f"通过 hakimi-core 发送消息失败：{data}", status_code=502)
    return {
        "sent": True,
        "channel": "hakimi-core",
        "requested_channel": channel,
        "path": "hakimi-core",
        "fallback_used": False,
        "target_id": target_id,
        "chat_key": ck,
        "result": data,
    }


def send_session_voice(payload):
    """Validate MP3/WAV audio (base64 or confined workspace file) and send as a QQ voice message."""
    if not isinstance(payload, dict):
        raise ServiceError("请求体必须是 JSON 对象", status_code=400)

    for key in ("audio_b64", "data", "file_path", "file", "transcript"):
        val = payload.get(key)
        if val is not None and not isinstance(val, str):
            raise ServiceError(f"{key} 必须是字符串", status_code=400)

    b64_keys = [k for k in ("audio_b64", "data") if str(payload.get(k) or "").strip()]
    file_keys = [k for k in ("file_path", "file") if str(payload.get(k) or "").strip()]
    if len(b64_keys) > 1 or len(file_keys) > 1 or (b64_keys and file_keys):
        raise ServiceError("音频输入源冲突（audio_b64/data 与 file/file_path 仅能择一提供）", status_code=400)
    if not b64_keys and not file_keys:
        raise ServiceError("缺少音频输入（请提供 audio_b64 或 file_path）", status_code=400)

    for tkey in ("session_key", "chat_key", "group_id", "user_id", "target_id"):
        tval = payload.get(tkey)
        if isinstance(tval, (bool, dict, list)):
            raise ServiceError(f"无效的目标参数 {tkey}", status_code=400)

    raw_sk = str(payload.get("chat_key") or payload.get("session_key") or "").strip()
    chat_type = str(payload.get("chat_type") or payload.get("target_type") or "").strip().lower()
    if chat_type and chat_type not in ("group", "private", "dm", "user"):
        raise ServiceError(f"不支持的会话类型：{chat_type}", status_code=400)

    gid_arg = str(payload.get("group_id") or "").strip()
    uid_arg = str(payload.get("user_id") or "").strip()
    tid_arg = str(payload.get("target_id") or "").strip()
    if gid_arg and uid_arg:
        raise ServiceError("group_id 与 user_id 不能同时指定", status_code=400)

    norm_ck = _normalize_native_chat_key(raw_sk)
    if raw_sk and not norm_ck:
        raise ServiceError("无效的 chat_key 或 session_key", status_code=400)

    if norm_ck:
        is_group = norm_ck.startswith("g:")
        target_id = norm_ck[2:] if is_group else norm_ck[3:]
        if (chat_type == "group" and not is_group) or (chat_type in ("private", "dm", "user") and is_group):
            raise ServiceError("会话类型与 chat_key 冲突", status_code=400)
        if (gid_arg and (not is_group or gid_arg != target_id)) or (uid_arg and (is_group or uid_arg != target_id)):
            raise ServiceError("目标群号/QQ号与 chat_key 冲突", status_code=400)
        if tid_arg and tid_arg != target_id:
            raise ServiceError("target_id 与 chat_key 冲突", status_code=400)
        ck = norm_ck
    elif gid_arg:
        if chat_type in ("private", "dm", "user"):
            raise ServiceError("group_id 与私聊类型冲突", status_code=400)
        is_group, target_id, ck = True, gid_arg, f"g:{gid_arg}"
    elif uid_arg:
        if chat_type == "group":
            raise ServiceError("user_id 与群聊类型冲突", status_code=400)
        is_group, target_id, ck = False, uid_arg, f"dm:{uid_arg}"
    elif tid_arg:
        is_group = (chat_type == "group")
        target_id = tid_arg
        ck = f"g:{tid_arg}" if is_group else f"dm:{tid_arg}"
    else:
        raise ServiceError("缺少目标群号或 QQ 号", status_code=400)

    if not _is_ascii_digits(target_id) or int(target_id) <= 0:
        raise ServiceError("无效的目标群号" if is_group else "无效的目标 QQ 号", status_code=400)

    eff_proj = os.path.dirname(os.path.abspath(stores.BOT_ENV_PATH))
    b64_val = payload.get(b64_keys[0]) if b64_keys else None
    file_val = payload.get(file_keys[0]) if file_keys else None
    if b64_val is not None:
        raw_audio, audio_err = qq_actions.decode_audio_b64(b64_val)
    else:
        pol = stores.bot_permissions.load_policy()
        lim = stores.bot_permissions.get_limits(pol, group_id=target_id if is_group else None)
        allowed_dirs = lim.get("allowed_local_image_dirs") or ["workspace"]
        raw_audio, audio_err = qq_actions.resolve_allowed_local_audio(
            file_val, project_dir=eff_proj, allowed_dirs=allowed_dirs
        )
    if not raw_audio:
        sc = 413 if "超过体积上限" in str(audio_err) else 400
        raise ServiceError(audio_err or "无效的音频数据", status_code=sc)
    audio_fmt = qq_actions.detect_audio_format(raw_audio)

    channel = str(payload.get("channel") or payload.get("via") or payload.get("mode") or "hakimi-core").strip().lower()
    force_direct = bool(
        payload.get("direct_napcat")
        or payload.get("force_direct")
        or channel == "napcat-direct"
    )
    transcript = str(payload.get("transcript") or "").strip()
    env = stores.parse_bot_env()

    def _napcat_tuple_adapter(ep, body_obj, timeout=20.0):
        ok_nc, res_nc = _napcat_call("/" + str(ep).lstrip("/"), payload=body_obj, timeout=timeout)
        return (True, res_nc, "") if ok_nc else (False, None, str(res_nc))

    def _direct_voice_send(path_label, fallback_used=False, fallback_reason=""):
        ok_d, data_d, err_d = qq_actions.send_voice_bytes(
            raw_audio,
            is_group,
            group_id=target_id if is_group else "",
            dm_user_id="" if is_group else target_id,
            call_api=_napcat_tuple_adapter,
            timeout=20.0,
        )
        if not ok_d:
            raise ServiceError(f"NapCat 语音发送失败：{err_d}", status_code=502)
        out = {
            "sent": True,
            "channel": "napcat",
            "requested_channel": channel,
            "path": path_label,
            "fallback_used": fallback_used,
            "target_id": target_id,
            "chat_key": ck,
            "format": audio_fmt,
            "bytes": len(raw_audio),
            "message_id": qq_actions._extract_sent_msg_id(data_d),
            "result": data_d,
        }
        if fallback_reason:
            out["fallback_reason"] = fallback_reason
        return out

    if force_direct:
        return _direct_voice_send("napcat_direct_explicit")

    if channel == "napcat":
        core_ok, _ = control_client.get_status(env)
        if not core_ok:
            return _direct_voice_send("napcat_direct_fallback", fallback_used=True, fallback_reason="core_offline")

    core_req = {"chat_key": ck}
    if file_val is not None:
        core_req["file_path"] = file_val
    else:
        core_req["audio_b64"] = b64_val
    if transcript:
        core_req["transcript"] = transcript

    ok, data = control_client.send_voice(core_req, env=env)
    if not ok or not (isinstance(data, dict) and data.get("sent")):
        raw_status = int((data or {}).get("status") or 0) if isinstance(data, dict) else 0
        err_status = raw_status if raw_status in (400, 413, 429, 502, 503, 504) else 502
        err_detail = (data.get("error") if isinstance(data, dict) else "") or str(data)
        raise ServiceError(f"通过 hakimi-core 发送语音失败：{err_detail}", status_code=err_status)

    return {
        "sent": True,
        "channel": "hakimi-core",
        "requested_channel": channel,
        "path": "hakimi-core",
        "fallback_used": False,
        "target_id": target_id,
        "chat_key": ck,
        "format": str(data.get("format") or audio_fmt),
        "bytes": int(data.get("bytes") or len(raw_audio)),
        "message_id": str(data.get("message_id") or ""),
        "result": data,
    }


# ---------------------------------------------------------------------------
# Process Inspector (POSIX `ps` / Windows `Get-CimInstance Win32_Process`)
# ---------------------------------------------------------------------------

_WIN_DATE_MS_RE = re.compile(r"/Date\((-?\d+)")
_WIN_DMTF_RE = re.compile(r"^(\d{14})\.")


def _parse_ps_lstart(lstart_str):
    try:
        dt = datetime.datetime.strptime(lstart_str.strip(), "%a %b %d %H:%M:%S %Y")
        return max(0.0, (datetime.datetime.now() - dt).total_seconds())
    except Exception:
        return None


def _parse_win_creation_date(raw):
    """Parse PowerShell ConvertTo-Json CreationDate into (started_str, uptime_seconds)."""
    if not raw:
        return "", None
    s = str(raw).strip()
    if not s:
        return "", None

    # Format 1: Windows PowerShell 5.1 JSON DateTime: "/Date(1700000000123)/"
    m_ms = _WIN_DATE_MS_RE.search(s)
    if m_ms:
        try:
            epoch = int(m_ms.group(1)) / 1000.0
            dt = datetime.datetime.fromtimestamp(epoch).astimezone()
            return dt.isoformat(timespec="seconds"), max(0.0, time.time() - epoch)
        except Exception:
            return s, None

    # Format 2: ISO 8601 (PowerShell 7+)
    dt = _parse_iso_dt(s)
    if dt is not None:
        try:
            if dt.tzinfo is not None:
                now = datetime.datetime.now(datetime.timezone.utc)
                uptime = max(0.0, (now - dt.astimezone(datetime.timezone.utc)).total_seconds())
            else:
                uptime = max(0.0, (datetime.datetime.now() - dt).total_seconds())
            return dt.isoformat(timespec="seconds"), uptime
        except Exception:
            return s, None

    # Format 3: WMI DMTF "YYYYMMDDHHMMSS.ffffff+ZZZ"
    m_dmtf = _WIN_DMTF_RE.match(s)
    if m_dmtf:
        try:
            dt_naive = datetime.datetime.strptime(m_dmtf.group(1), "%Y%m%d%H%M%S")
            uptime = max(0.0, (datetime.datetime.now() - dt_naive).total_seconds())
            return dt_naive.isoformat(timespec="seconds"), uptime
        except Exception:
            return s, None

    return s, None


def _query_processes_posix():
    procs = {}
    try:
        out = subprocess.check_output(
            ["ps", "-axo", "pid,ppid,pcpu,rss,lstart,command"],
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.5,
            env=bot_env.build_subprocess_env({"LC_ALL": "C"}),
            creationflags=bot_env.subprocess_creationflags(),
        )
        for line in out.splitlines()[1:]:
            m = _PS_LINE_RE.match(line)
            if not m:
                continue
            pid = int(m.group(1))
            ppid = int(m.group(2))
            cpu = float(m.group(3))
            rss_kb = int(m.group(4))
            lstart = m.group(5)
            cmd = m.group(6)
            uptime_s = _parse_ps_lstart(lstart)
            procs[pid] = {
                "pid": pid,
                "ppid": ppid,
                "cpu": cpu,
                "rss_kb": rss_kb,
                "rss_mb": round(rss_kb / 1024.0, 1),
                "started": lstart,
                "started_at": lstart,
                "uptime_seconds": round(uptime_s, 1) if uptime_s is not None else None,
                "command": cmd,
            }
    except Exception:
        pass
    return procs


def _query_processes_windows():
    now = time.monotonic()
    with _win_proc_cache_lock:
        if _win_proc_cache["ts"] > 0 and (now - _win_proc_cache["ts"]) < _WIN_PROC_CACHE_TTL:
            return {pid: dict(info) for pid, info in _win_proc_cache["procs"].items()}

    procs = {}
    ps_cmd = (
        "Get-CimInstance Win32_Process | "
        "Select-Object ProcessId,ParentProcessId,WorkingSetSize,CreationDate,CommandLine | "
        "ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            env=bot_env.build_subprocess_env(),
            creationflags=bot_env.subprocess_creationflags(),
        )
        raw = (proc.stdout or "").strip()
        if proc.returncode == 0 and raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                parsed = [parsed]
            if isinstance(parsed, list):
                def _as_int(v):
                    try:
                        return int(v or 0)
                    except (ValueError, TypeError):
                        return 0

                for item in parsed:
                    if not isinstance(item, dict):
                        continue
                    pid = _as_int(item.get("ProcessId"))
                    if pid <= 0:
                        continue
                    ppid = _as_int(item.get("ParentProcessId"))
                    rss_kb = max(0, _as_int(item.get("WorkingSetSize")) // 1024)
                    started_str, uptime_s = _parse_win_creation_date(item.get("CreationDate"))
                    procs[pid] = {
                        "pid": pid,
                        "ppid": ppid,
                        "cpu": 0.0,
                        "rss_kb": rss_kb,
                        "rss_mb": round(rss_kb / 1024.0, 1),
                        "started": started_str,
                        "started_at": started_str,
                        "uptime_seconds": round(uptime_s, 1) if uptime_s is not None else None,
                        "command": str(item.get("CommandLine") or ""),
                    }
    except Exception:
        pass

    with _win_proc_cache_lock:
        _win_proc_cache["ts"] = time.monotonic()
        _win_proc_cache["procs"] = procs
    return {pid: dict(info) for pid, info in procs.items()}


def _synthetic_proc(pid):
    return {
        "pid": int(pid),
        "ppid": 0,
        "cpu": 0.0,
        "rss_kb": 0,
        "rss_mb": 0.0,
        "started": "",
        "started_at": "",
        "uptime_seconds": None,
        "command": "",
    }


def _cmd_lower(cmd):
    return str(cmd or "").replace("\\", "/").lower()


def _find_native_proc(procs, pid_file_name, cmd_marker):
    pid_from_file = _read_pid_file(os.path.join(RUN_DIR, pid_file_name))
    if pid_from_file and pid_from_file in procs and cmd_marker in _cmd_lower(procs[pid_from_file]["command"]):
        return procs[pid_from_file]
    for p in procs.values():
        clow = _cmd_lower(p["command"])
        if cmd_marker in clow and "bot_runner.py" not in clow:
            return p
    if pid_from_file and _pid_alive(pid_from_file):
        return procs.get(pid_from_file) or _synthetic_proc(pid_from_file)
    return None


def inspect_processes(force=False):
    """Inspect native hakimi processes cross-checked against data/run/*.pid (3s TTL cache)."""
    now_mono = time.monotonic()
    with _proc_cache_lock:
        if (
            not force
            and _proc_cache["data"] is not None
            and (now_mono - _proc_cache["ts"]) < _PROC_CACHE_TTL
        ):
            return copy.deepcopy(_proc_cache["data"])

    procs = _query_processes_windows() if os.name == "nt" else _query_processes_posix()
    hakimi_sup = _find_native_proc(procs, "hakimi-supervisor.pid", "hakimi.daemons.runner")
    hakimi_core = _find_native_proc(procs, "hakimi-core.pid", "hakimi.daemons.core")
    hakimi_worker = _find_native_proc(procs, "hakimi-worker.pid", "hakimi.daemons.worker")

    result = {
        "hakimi_supervisor": hakimi_sup,
        "hakimi_core": hakimi_core,
        "hakimi_worker": hakimi_worker,
        "start_loop_pid": None,
        "ws_guard_supervisor": None,
        "ws_guard_worker": None,
        "cc_connect": None,
        "acp_wrappers": [],
        "acp_total_rss_mb": 0.0,
    }
    with _proc_cache_lock:
        _proc_cache["ts"] = time.monotonic()
        _proc_cache["data"] = copy.deepcopy(result)
    return result


# ---------------------------------------------------------------------------
# Unified Structured Log Parser (Native Daemons)
# ---------------------------------------------------------------------------

def _make_log_id(source, offset, raw_line):
    digest = hashlib.sha1(raw_line.encode("utf-8", errors="replace")).hexdigest()[:8]
    return f"{source}:{offset}:{digest}"


def _read_tail_lines_with_offsets(path, max_lines=200, max_bytes=512 * 1024):
    """Read last `max_lines` of a file along with each line's starting byte offset."""
    if not os.path.isfile(path):
        return []
    try:
        size = os.path.getsize(path)
        start = max(0, size - max_bytes)
        with open(path, "rb") as f:
            f.seek(start)
            chunk = f.read()
    except OSError:
        return []

    items = []
    pos = 0
    if start > 0:
        nl = chunk.find(b"\n")
        if nl != -1:
            pos = nl + 1

    while pos < len(chunk):
        nl = chunk.find(b"\n", pos)
        if nl == -1:
            raw = chunk[pos:]
            line_off = start + pos
            pos = len(chunk)
        else:
            raw = chunk[pos:nl]
            line_off = start + pos
            pos = nl + 1
        text = raw.decode("utf-8", errors="replace").rstrip("\r")
        if text:
            items.append((line_off, text))

    return items[-max_lines:]


def _entry_sort_ts(entry):
    raw_time = str(entry.get("time") or entry.get("ts") or "").strip()
    if not raw_time:
        return 0.0
    dt = _parse_iso_dt(raw_time)
    if dt is None and _NATIVE_TIME_ONLY_RE.match(raw_time):
        today = datetime.date.today().isoformat()
        dt = _parse_iso_dt(f"{today} {raw_time}")
    return dt.timestamp() if dt else 0.0


def get_worker_jobs(status="", job_type="", limit=100):
    """Fetch background ``worker_jobs`` via Control API or direct ``runtime.db`` read."""
    env = stores.parse_bot_env()
    ok, data = control_client.get_jobs(status=status, job_type=job_type, limit=limit, env=env)
    if ok and isinstance(data, dict):
        return {
            "source": "hakimi-core",
            "summary": data.get("summary") or {},
            "jobs": data.get("jobs") or [],
        }
    try:
        from hakimi.store import jobs as _rt_jobs
        rt_db = _resolve_analytics_runtime_db_path(env)
        return {
            "source": "runtime-db",
            "summary": _rt_jobs.queue_stats(db_path=rt_db),
            "jobs": _rt_jobs.list_jobs(status=status, job_type=job_type, limit=limit, db_path=rt_db),
        }
    except Exception:
        return {"source": "unavailable", "summary": {}, "jobs": []}


def parse_native_log_line(source, raw_line, offset=0, *, default_date=""):
    """Unified structured parser for native daemon & fallback log lines."""
    src = str(source or "hakimi-core").strip()
    line = stores.redact_log_secrets(raw_line.rstrip("\r\n"))
    entry_id = _make_log_id(src, offset, line)

    m = _NATIVE_LOG_LINE_RE.match(line)
    if m:
        ts, tag, msg = m.group(1), m.group(2), m.group(3)
        if default_date and _NATIVE_TIME_ONLY_RE.match(ts):
            ts = f"{default_date} {ts}"
    else:
        bm = _START_BANNER_TS_RE.match(line)
        if bm:
            ts, tag, msg = f"{bm.group(1)} {bm.group(2)}", "", line
        else:
            ts, tag, msg = "", "", line

    low = msg.lower()
    if any(k in low for k in ("error", "traceback", "exception", "failed", "fatal", "panic", "失败")):
        level = "ERROR"
    elif any(k in low for k in ("warn", "warning", "exited", "closed", "timeout", "terminated", "rejected", "retry", "fallback", "lost lease", "offline", "异常退出", "acp_err=", "aborted")):
        level = "WARN"
    else:
        level = "INFO"

    fields = {}
    if tag and tag != src:
        fields["tag"] = tag
    gm = re.search(r"\b(g:\d+|dm:\d+|u:\d+)\b", msg)
    if gm:
        fields["chat"] = gm.group(1)
    rm = re.search(r"\brole=([a-zA-Z0-9_-]+)\b", msg)
    if rm:
        fields["role"] = rm.group(1)
    sm = re.search(r"\bsent=(True|False)\b", msg)
    if sm:
        sent_ok = sm.group(1) == "True"
        fields["sent"] = "true" if sent_ok else "false"
        fields["silent"] = "false" if sent_ok else "true"
    tm = re.search(r"\btokens=(\d+)\b", msg)
    if tm:
        fields["tokens"] = tm.group(1)
    em = re.search(r"['\"]?e2e_ms['\"]?\s*[:=]\s*(\d+)", msg)
    if em:
        e2e_ms = int(em.group(1))
        fields["duration"] = f"{e2e_ms / 1000.0:.1f}s"
    else:
        el_m = re.search(r"\belapsed_ms=([0-9]+(?:\.[0-9]+)?)\b", msg)
        if el_m:
            fields["duration"] = f"{float(el_m.group(1)):.1f}ms"
    if "qq_lookup" in low:
        km = re.search(r"\bkind=([a-zA-Z0-9_-]+)\b", msg)
        if km:
            fields["kind"] = km.group(1)
        mm = re.search(r"\bmatched=(\d+)\b", msg)
        if mm:
            fields["matched"] = mm.group(1)
    hm = re.search(r"\bhits=(\d+)\b", msg)
    if hm:
        fields["hits"] = hm.group(1)
    om = re.search(r"\border=(relevance|oldest|newest)\b", msg)
    if om:
        fields["order"] = om.group(1)
    pm = re.search(r"\bpid=(\d+)\b", msg)
    if pm:
        fields["pid"] = pm.group(1)

    return {
        "id": entry_id,
        "source": src,
        "time": ts,
        "ts": ts,
        "level": level,
        "msg": msg,
        "fields": fields,
        "raw": line,
    }


def _file_mtime_date_str(path):
    try:
        st = os.stat(path)
        return datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d")
    except OSError:
        return ""


def _infer_log_anchor_before_offset(path, before_offset=0, max_scan_bytes=256 * 1024):
    """Scan backwards up to ``max_scan_bytes`` before ``before_offset`` for the latest YYYY-MM-DD HH:MM:SS anchor."""
    if not path or before_offset <= 0 or not os.path.isfile(path):
        return "", ""
    try:
        start = max(0, int(before_offset) - max_scan_bytes)
        length = int(before_offset) - start
        if length <= 0:
            return "", ""
        with open(path, "rb") as f:
            f.seek(start)
            chunk = f.read(length)
    except OSError:
        return "", ""
    text = chunk.decode("utf-8", errors="replace")
    last_date = ""
    last_hms = ""
    for raw_l in text.splitlines():
        am = _ANY_LINE_DATE_RE.match(raw_l)
        if am:
            last_date = am.group(1)
            last_hms = am.group(2)
    return last_date, last_hms


def _hms_to_seconds(hms):
    m = _NATIVE_TIME_ONLY_RE.match(str(hms or ""))
    if not m:
        return -1
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))


def _make_native_log_parser(src_name, fpath):
    """Return a stateful per-file parser that infers YYYY-MM-DD for legacy [HH:MM:SS] lines."""
    state = {
        "initialized": False,
        "date": "",
        "date_from_file": False,
        "last_hms": "",
        "mtime_date": "",
    }

    def _ensure_init(offset):
        if state["initialized"]:
            return
        state["initialized"] = True
        mtime_date = _file_mtime_date_str(fpath)
        state["mtime_date"] = mtime_date
        anchor_date, anchor_hms = _infer_log_anchor_before_offset(fpath, before_offset=offset)
        if anchor_date:
            state["date"] = anchor_date
            state["date_from_file"] = True
            state["last_hms"] = anchor_hms
        else:
            state["date"] = mtime_date or datetime.date.today().isoformat()
            state["date_from_file"] = False

    def _parse(raw_line, offset=0):
        _ensure_init(offset)
        line_stripped = raw_line.rstrip("\r\n")
        bm = _START_BANNER_TS_RE.match(line_stripped)
        if bm:
            state["date"] = bm.group(1)
            state["date_from_file"] = True
            state["last_hms"] = bm.group(2)
            return parse_native_log_line(src_name, raw_line, offset=offset)

        m = _NATIVE_LOG_LINE_RE.match(line_stripped)
        if m:
            raw_ts = m.group(1)
            dm = _NATIVE_DATE_PREFIX_RE.match(raw_ts)
            if dm:
                state["date"] = dm.group(1)
                state["date_from_file"] = True
                state["last_hms"] = dm.group(2)
                return parse_native_log_line(src_name, raw_line, offset=offset)
            if _NATIVE_TIME_ONLY_RE.match(raw_ts):
                if state["date_from_file"] and state["date"] and state["last_hms"]:
                    prev_s = _hms_to_seconds(state["last_hms"])
                    cur_s = _hms_to_seconds(raw_ts)
                    if prev_s >= 0 and cur_s >= 0 and (prev_s - cur_s) > (6 * 3600):
                        try:
                            next_day = (
                                datetime.date.fromisoformat(state["date"]) + datetime.timedelta(days=1)
                            ).isoformat()
                            cap_day = max(
                                state["mtime_date"] or "",
                                datetime.date.today().isoformat(),
                            )
                            if not cap_day or next_day <= cap_day:
                                state["date"] = next_day
                        except ValueError:
                            pass
                state["last_hms"] = raw_ts
                eff_date = state["date"] or _file_mtime_date_str(fpath) or datetime.date.today().isoformat()
                return parse_native_log_line(src_name, raw_line, offset=offset, default_date=eff_date)

        return parse_native_log_line(src_name, raw_line, offset=offset)

    return _parse


def _find_supervisor_log_path():
    for fname in ("hakimi-supervisor.log", "supervisor.log", "bot-runner.log"):
        cand = os.path.join(DATA_DIR, fname)
        if os.path.isfile(cand):
            return cand
    return ""


def resolve_log_stream_sources(source="all", *, env=None):
    """Return ``(normalized_source, [(src_name, file_path, parser_fn), ...])`` for logs tail/stream."""
    src = str(source or "all").strip().lower()
    if src not in ("all", "hakimi-core", "hakimi-worker", "supervisor", "cc-connect", "ws-guard"):
        src = "all"

    eff_env = env if isinstance(env, dict) else stores.parse_bot_env()
    is_native = control_client.is_native_engine(eff_env)

    core_log_path = os.path.join(DATA_DIR, "hakimi-core.log")
    worker_log_path = os.path.join(DATA_DIR, "hakimi-worker.log")
    sup_log_path = _find_supervisor_log_path()

    def _spec(name, path):
        return (name, path, _make_native_log_parser(name, path))

    if src == "all":
        if is_native:
            files = [_spec("hakimi-core", core_log_path), _spec("hakimi-worker", worker_log_path)]
            if sup_log_path:
                files.append(_spec("supervisor", sup_log_path))
        else:
            files = [_spec("cc-connect", CC_LOG_PATH), _spec("ws-guard", WS_GUARD_LOG_PATH)]
    else:
        path_map = {
            "hakimi-core": core_log_path,
            "hakimi-worker": worker_log_path,
            "supervisor": sup_log_path or os.path.join(DATA_DIR, "hakimi-supervisor.log"),
            "cc-connect": CC_LOG_PATH,
            "ws-guard": WS_GUARD_LOG_PATH,
        }
        files = [_spec(src, path_map[src])]

    return src, files


def tail_logs(source="all", lines=150, level="", query="", max_bytes=512 * 1024):
    src, files = resolve_log_stream_sources(source=source)
    lim = min(max(int(lines or 150), 1), 2000)
    lvl_filter = str(level or "").strip().upper()
    q_low = str(query or "").strip().lower()
    read_bytes = max(1024, int(max_bytes or (512 * 1024)))

    entries = []
    for _src_name, fpath, parser in files:
        if os.path.isfile(fpath):
            for off, line in _read_tail_lines_with_offsets(fpath, max_lines=lim, max_bytes=read_bytes):
                entries.append(parser(line, offset=off))

    if src == "all":
        entries.sort(key=_entry_sort_ts)

    if lvl_filter and lvl_filter != "ALL":
        entries = [e for e in entries if e["level"] == lvl_filter]
    if q_low:
        entries = [e for e in entries if q_low in e["raw"].lower() or q_low in e["msg"].lower()]

    if len(entries) > lim:
        entries = entries[-lim:]

    return {
        "source": src,
        "count": len(entries),
        "entries": entries,
    }


# ---------------------------------------------------------------------------
# Analytics Aggregator
# ---------------------------------------------------------------------------

def _percentile(sorted_vals, pct):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def _file_stat_sig(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _resolve_analytics_runtime_db_path(env=None):
    if isinstance(env, dict) and str(env.get("RUNTIME_DB_PATH") or "").strip():
        return os.path.abspath(os.path.expanduser(str(env["RUNTIME_DB_PATH"]).strip()))
    env_val = str(os.environ.get("RUNTIME_DB_PATH") or "").strip()
    if env_val:
        return os.path.abspath(os.path.expanduser(env_val))
    return os.path.join(DATA_DIR, "runtime.db")


def get_analytics(force=False):
    env = stores.parse_bot_env()
    now_local = datetime.datetime.now().astimezone().replace(minute=0, second=0, microsecond=0)
    rt_db = _resolve_analytics_runtime_db_path(env)
    rt_sig = _file_stat_sig(rt_db)
    wal_sig = _file_stat_sig(rt_db + "-wal")
    cache_key = ("native", rt_sig[0], rt_sig[1], wal_sig[0], wal_sig[1], now_local.strftime("%Y-%m-%dT%H"))
    now_mono = time.monotonic()

    with _analytics_cache_lock:
        if (
            not force
            and _analytics_cache["data"] is not None
            and _analytics_cache["key"] == cache_key
            and (now_mono - _analytics_cache["ts"]) < _ANALYTICS_CACHE_TTL
        ):
            return copy.deepcopy(_analytics_cache["data"])

    group_map = napcat_get_group_list().get("group_map", {})
    mem_names = stores._memory_user_map()

    def _chat_display(session_key):
        sk = str(session_key or "")
        is_grp, tid, _ = _parse_session_key(sk, set())
        if is_grp:
            return group_map.get(tid) or f"QQ 群 {tid}", True
        if sk.startswith(("dm:", "qq:")):
            return mem_names.get(tid) or f"QQ {tid}", False
        return sk or "未知会话", False

    # Prepare last 24 local hourly buckets
    hour_keys = []
    hourly_buckets = {}
    for offset in range(23, -1, -1):
        hdt = now_local - datetime.timedelta(hours=offset)
        hkey = hdt.strftime("%Y-%m-%dT%H:00")
        hour_keys.append(hkey)
        hourly_buckets[hkey] = {
            "hour": hdt.strftime("%H:00"),
            "label": hdt.strftime("%H:00"),
            "hour_iso": hkey,
            "total": 0,
            "replied": 0,
            "silent": 0,
            "dur_sum": 0.0,
            "dur_cnt": 0,
        }

    turns = []
    durations = []
    chat_stats = {}
    repeat_joins = 0
    repeat_offers = 0
    forward_cards = 0

    if rt_db and os.path.isfile(rt_db):
        try:
            cutoff_ts = (now_local - datetime.timedelta(days=7)).timestamp()
            cutoff_day = (now_local - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
            with _sqlite_util.read_conn(rt_db) as conn:
                rows = conn.execute(
                    "SELECT ts, hour_key, session_key, chat_type, group_id, "
                    "sender_id, sender_name, agent_session_id, is_silent, "
                    "duration_ms, response_len "
                    "FROM token_events "
                    "WHERE ts >= ? AND source IN ('chat', 'history_followup') "
                    "ORDER BY ts DESC, id DESC LIMIT 2000",
                    (cutoff_ts,),
                ).fetchall()
                for r in reversed(rows):
                    ts_f = float(r["ts"] or 0.0)
                    dur_ms = int(r["duration_ms"] or 0)
                    dur = (dur_ms / 1000.0) if dur_ms > 0 else 0.0
                    resp_len = int(r["response_len"] or 0)
                    silent = bool(int(r["is_silent"] or 0))
                    skey = str(r["session_key"] or "").strip()
                    if not skey:
                        gid = str(r["group_id"] or "").strip()
                        suid = str(r["sender_id"] or "").strip()
                        skey = f"g:{gid}" if gid else (f"dm:{suid}" if suid else "unknown")
                    sid = str(r["agent_session_id"] or "")
                    user = str(r["sender_name"] or r["sender_id"] or "")

                    if dur_ms > 0:
                        durations.append(dur)

                    dt_local = datetime.datetime.fromtimestamp(ts_f).astimezone() if ts_f > 0 else None
                    hkey = str(r["hour_key"] or "").strip()
                    if (not hkey or hkey not in hourly_buckets) and dt_local is not None:
                        hkey = dt_local.strftime("%Y-%m-%dT%H:00")
                    if hkey in hourly_buckets:
                        hb = hourly_buckets[hkey]
                        hb["total"] += 1
                        hb["silent" if silent else "replied"] += 1
                        if dur_ms > 0:
                            hb["dur_sum"] += dur
                            hb["dur_cnt"] += 1

                    ts_iso = dt_local.isoformat(timespec="seconds") if dt_local is not None else ""
                    time_short = dt_local.strftime("%H:%M:%S") if dt_local is not None else ""

                    cs = chat_stats.setdefault(
                        skey,
                        {"total": 0, "replied": 0, "silent": 0, "dur_sum": 0.0, "dur_cnt": 0},
                    )
                    cs["total"] += 1
                    cs["silent" if silent else "replied"] += 1
                    if dur_ms > 0:
                        cs["dur_sum"] += dur
                        cs["dur_cnt"] += 1

                    turns.append({
                        "time": ts_iso,
                        "time_short": time_short,
                        "session_id": sid,
                        "session": skey,
                        "user": user,
                        "duration_sec": round(dur, 2),
                        "response_len": resp_len,
                        "silent": silent,
                    })

                cnt_rows = conn.execute(
                    "SELECT metric, COALESCE(SUM(count), 0) AS total "
                    "FROM event_counters WHERE day_key >= ? GROUP BY metric",
                    (cutoff_day,),
                ).fetchall()
                for cr in cnt_rows:
                    mname = str(cr["metric"] or "").strip()
                    mval = int(cr["total"] or 0)
                    if mname in ("repeat_replies", "repeat_joins"):
                        repeat_joins += mval
                    elif mname == "repeat_offers":
                        repeat_offers += mval
                    elif mname == "forward_sends":
                        forward_cards += mval
        except (sqlite3.Error, OSError):
            pass

    total_turns = len(turns)
    silent_turns = sum(1 for t in turns if t["silent"])
    replied_turns = total_turns - silent_turns
    reply_rate = round((replied_turns / total_turns) * 100.0, 1) if total_turns > 0 else 0.0

    durations_sorted = sorted(durations)
    avg_dur = round(sum(durations_sorted) / len(durations_sorted), 2) if durations_sorted else 0.0
    p50_dur = round(_percentile(durations_sorted, 50), 2)
    p95_dur = round(_percentile(durations_sorted, 95), 2)

    hourly = [
        {
            "hour": hb["hour"],
            "label": hb["label"],
            "hour_iso": hb["hour_iso"],
            "total": hb["total"],
            "replied": hb["replied"],
            "silent": hb["silent"],
            "avg_sec": round(hb["dur_sum"] / hb["dur_cnt"], 2) if hb["dur_cnt"] > 0 else 0.0,
        }
        for hkey in hour_keys
        for hb in (hourly_buckets[hkey],)
    ]

    top_chats = []
    for skey, cs in chat_stats.items():
        name, is_grp = _chat_display(skey)
        tot = cs["total"]
        rep = cs["replied"]
        top_chats.append({
            "session_key": skey,
            "name": name,
            "is_group": is_grp,
            "total": tot,
            "replied": rep,
            "silent": cs["silent"],
            "reply_rate": round((rep / tot) * 100.0, 1) if tot > 0 else 0.0,
            "avg_duration_s": round(cs["dur_sum"] / cs["dur_cnt"], 2) if cs["dur_cnt"] > 0 else None,
        })
    top_chats.sort(key=lambda c: (c["total"], c["replied"]), reverse=True)

    recent_turns = []
    for t in reversed(turns[-25:]):
        name, is_grp = _chat_display(t["session"])
        item = dict(t)
        item["name"] = name
        item["is_group"] = is_grp
        recent_turns.append(item)

    result = {
        "summary": {
            "total_turns": total_turns,
            "replied_turns": replied_turns,
            "silent_turns": silent_turns,
            "reply_rate": reply_rate,
            "avg_duration_sec": avg_dur,
            "p50_duration_sec": p50_dur,
            "p95_duration_sec": p95_dur,
            "repeat_joins": repeat_joins,
            "repeat_turns": repeat_joins,
            "repeat_offers": repeat_offers,
            "forward_cards": forward_cards,
        },
        "hourly": hourly,
        "top_chats": top_chats[:12],
        "recent_turns": recent_turns,
    }
    with _analytics_cache_lock:
        _analytics_cache["ts"] = time.monotonic()
        _analytics_cache["key"] = cache_key
        _analytics_cache["data"] = copy.deepcopy(result)
    return result


# ---------------------------------------------------------------------------
# Token Usage Analytics (SQLite Ledger)
# ---------------------------------------------------------------------------

def get_token_usage(range_key="24h", chat_filter="all", query="", sort_by="total_tokens"):
    return token_usage.get_usage_dashboard(
        range_key=range_key,
        chat_filter=chat_filter,
        query=query,
        sort_by=sort_by,
        group_map=napcat_get_group_list().get("group_map", {}),
        user_meta={},
        mem_names=stores._memory_user_map(),
        cc_log_path=CC_LOG_PATH,
        sessions_dir=SESSIONS_DIR,
    )


def get_token_chat_detail(session_key, range_key="24h", limit=50):
    skey = str(session_key or "").strip()
    if not skey or "/" in skey or ".." in skey:
        raise ServiceError("无效的会话标识")
    return token_usage.get_chat_detail(
        skey,
        range_key=range_key,
        limit=limit,
        group_map=napcat_get_group_list().get("group_map", {}),
        user_meta={},
        mem_names=stores._memory_user_map(),
        cc_log_path=CC_LOG_PATH,
        sessions_dir=SESSIONS_DIR,
    )


def sync_token_usage_logs(force=False):
    return token_usage.sync_from_cc_log(
        cc_log_path=CC_LOG_PATH,
        sessions_dir=SESSIONS_DIR,
        force=bool(force),
    )


# ---------------------------------------------------------------------------
# Group Member Join Requests (Monitoring, Approval & Auto-Approval Policy)
# ---------------------------------------------------------------------------

def _get_group_requests_mod():
    global group_requests
    if group_requests is None:
        try:
            import group_requests as _gr
            group_requests = _gr
        except ImportError as exc:
            raise ServiceError(f"入群申请模块不可用：{exc}", status_code=503)
    return group_requests


def _napcat_call_for_requests(endpoint, payload=None, timeout=5.0):
    """Bridge OneBot v11 POST calls for group_requests -> (ok, data, err)."""
    base, token, _ = _napcat_cfg()
    return onebot_common.napcat_api_post(
        base,
        token,
        endpoint,
        payload if isinstance(payload, dict) else {},
        timeout=float(timeout or 5.0),
    )


def _build_group_requests_context(force_groups=False):
    """Fetch NapCat online state, group list, bot group roles, and ws-guard status (fail-soft)."""
    napcat_online = False
    groups_list = []
    group_map = {}
    role_map = {}
    ws_guard_running = False

    try:
        glist = napcat_get_group_list(force=force_groups)
        napcat_online = bool(glist.get("ok"))
        groups_list = list(glist.get("groups") or [])
        group_map = dict(glist.get("group_map") or {})
    except Exception:
        pass

    if napcat_online and groups_list:
        try:
            gids = [str(g.get("group_id") or "").strip() for g in groups_list if g.get("group_id")]
            role_map = napcat_get_bot_group_roles(gids, force=force_groups) or {}
        except Exception:
            role_map = {}

    try:
        procs = inspect_processes()
        core_p = procs.get("hakimi_core")
        ws_guard_running = bool(core_p and core_p.get("pid") is not None)
    except Exception:
        ws_guard_running = False

    return {
        "napcat_online": napcat_online,
        "groups_list": groups_list,
        "group_map": group_map,
        "role_map": role_map,
        "ws_guard_running": ws_guard_running,
        "hakimi_core_running": ws_guard_running,
    }


def _enrich_group_request_item(item, group_map=None, role_map=None):
    if not isinstance(item, dict):
        return item
    enriched = dict(item)
    gid = str(enriched.get("group_id") or "").strip()
    gmap = group_map or {}
    rmap = role_map or {}
    if not str(enriched.get("group_name") or "").strip() and gid and gid in gmap:
        enriched["group_name"] = gmap[gid]
    enriched["bot_role"] = rmap.get(gid, "")
    return enriched


def _build_group_requests_groups(gr, policy, ctx, extra_items=None):
    """Build merged group directory with bot_role, pending_count, and effective_policy."""
    groups_list = ctx.get("groups_list") or []
    group_map = ctx.get("group_map") or {}
    role_map = ctx.get("role_map") or {}

    pending_counts = {}
    pending_gids = set()
    extra_names = {}
    try:
        p_res = gr.list_requests(status="pending", limit=1000, offset=0)
        for it in (p_res.get("items") or []):
            if not isinstance(it, dict):
                continue
            gid = str(it.get("group_id") or "").strip()
            if not gid:
                continue
            pending_counts[gid] = pending_counts.get(gid, 0) + 1
            pending_gids.add(gid)
            gn = str(it.get("group_name") or "").strip()
            if gn and gid not in extra_names:
                extra_names[gid] = gn
    except Exception:
        pass

    napcat_by_id = {}
    ordered_ids = []
    seen = set()

    for g in groups_list:
        gid = str(g.get("group_id") or "").strip()
        if not gid or gid in seen:
            continue
        seen.add(gid)
        ordered_ids.append(gid)
        napcat_by_id[gid] = g

    for it in (extra_items or []):
        if not isinstance(it, dict):
            continue
        gid = str(it.get("group_id") or "").strip()
        if gid:
            gn = str(it.get("group_name") or "").strip()
            if gn and gid not in extra_names:
                extra_names[gid] = gn
            if gid not in seen:
                seen.add(gid)
                ordered_ids.append(gid)

    for gid in sorted(pending_gids):
        if gid not in seen:
            seen.add(gid)
            ordered_ids.append(gid)

    pol_groups = (
        policy.get("groups")
        if isinstance(policy, dict) and isinstance(policy.get("groups"), dict)
        else {}
    )
    for raw_gid, gcfg in pol_groups.items():
        gid = str(raw_gid or "").strip()
        if gid and gid not in seen:
            seen.add(gid)
            ordered_ids.append(gid)
        if gid and isinstance(gcfg, dict):
            lbl = str(gcfg.get("label") or gcfg.get("group_name") or "").strip()
            if lbl and gid not in extra_names:
                extra_names[gid] = lbl

    groups_out = []
    for gid in ordered_ids:
        ng = napcat_by_id.get(gid)
        gname = (
            (str(ng.get("group_name") or "").strip() if ng else "")
            or group_map.get(gid, "")
            or extra_names.get(gid, "")
            or f"群 {gid}"
        )
        try:
            eff_pol = gr.resolve_group_policy(gid, policy=policy)
        except Exception:
            eff_pol = {}
        groups_out.append({
            "group_id": gid,
            "group_name": gname,
            "member_count": int(ng.get("member_count") or 0) if ng else 0,
            "bot_role": role_map.get(gid, ""),
            "pending_count": int(pending_counts.get(gid, 0)),
            "effective_policy": eff_pol,
        })

    role_rank = {"owner": 2, "admin": 1}
    groups_out.sort(
        key=lambda x: (
            -x["pending_count"],
            -role_rank.get(x["bot_role"], 0),
            -x["member_count"],
            x["group_id"],
        )
    )
    return groups_out


_EMPTY_REQ_COUNTS = {"pending": 0, "approved": 0, "rejected": 0, "failed": 0, "total": 0}


def _fetch_request_counts(gr):
    return (gr.list_requests(status="all", limit=1, offset=0) or {}).get("counts") or dict(_EMPTY_REQ_COUNTS)


def _build_policy_groups_response(gr, policy):
    ctx = _build_group_requests_context()
    extra_items = []
    try:
        extra_items = (gr.list_requests(status="all", limit=500, offset=0) or {}).get("items") or []
    except Exception:
        pass
    return {"policy": policy, "groups": _build_group_requests_groups(gr, policy, ctx, extra_items=extra_items)}


def list_group_requests(
    status="all",
    group_id="",
    sub_type="",
    query="",
    limit=100,
    offset=0,
    sync=False,
):
    gr = _get_group_requests_mod()
    ctx = _build_group_requests_context()
    if sync:
        try:
            gr.sync_from_napcat(
                napcat_call=_napcat_call_for_requests,
                group_map=ctx["group_map"],
                count=50,
            )
        except Exception:
            pass

    lim = min(max(int(limit or 100), 1), 500)
    off = max(int(offset or 0), 0)
    res = gr.list_requests(
        status=str(status or "all"),
        group_id=str(group_id or ""),
        sub_type=str(sub_type or ""),
        query=str(query or ""),
        limit=lim,
        offset=off,
    )
    policy = gr.load_policy(force=True)
    items = [
        _enrich_group_request_item(it, ctx["group_map"], ctx["role_map"])
        for it in (res.get("items") or [])
    ]
    groups = _build_group_requests_groups(gr, policy, ctx, extra_items=items)

    return {
        "items": items,
        "counts": res.get("counts") or dict(_EMPTY_REQ_COUNTS),
        "policy": policy,
        "groups": groups,
        "napcat_online": ctx["napcat_online"],
        "ws_guard_running": ctx["ws_guard_running"],
        "hakimi_core_running": ctx["ws_guard_running"],
        "latest_seq": int(res.get("latest_seq") or 0),
    }


def sync_group_requests(count=50):
    gr = _get_group_requests_mod()
    try:
        cnt = min(max(int(count or 50), 1), 200)
    except (TypeError, ValueError):
        cnt = 50
    ctx = _build_group_requests_context(force_groups=True)
    raw_sync = gr.sync_from_napcat(
        napcat_call=_napcat_call_for_requests,
        group_map=ctx["group_map"],
        count=cnt,
    )
    sync_out = dict(raw_sync) if isinstance(raw_sync, dict) else {"ok": False, "error": "同步失败"}
    # Keep canonical group_requests keys and provide friendly aliases for frontend toasts
    sync_out.setdefault("inserted", int(sync_out.get("synced_new") or 0))
    sync_out.setdefault("fetched", int(sync_out.get("total_fetched") or 0))

    res = gr.list_requests(status="all", limit=100, offset=0)
    items = [
        _enrich_group_request_item(it, ctx["group_map"], ctx["role_map"])
        for it in (res.get("items") or [])
    ]
    return {
        "sync": sync_out,
        "counts": res.get("counts") or dict(_EMPTY_REQ_COUNTS),
        "items": items,
        "latest_seq": int(res.get("latest_seq") or 0),
    }


def _execute_single_group_request(req_id, approve, reason="", send_welcome=True):
    gr = _get_group_requests_mod()
    rid = str(req_id or "").strip()
    if not rid:
        raise stores.StoreError("缺少入群申请 ID", status_code=400)
    try:
        res = gr.execute_decision(
            rid,
            approve=bool(approve),
            reason=str(reason or "").strip(),
            decision_source="webui",
            operator_id="webui",
            napcat_call=_napcat_call_for_requests,
            send_welcome=bool(send_welcome) if approve else False,
        )
    except ValueError as exc:
        raise stores.StoreError(str(exc), status_code=404)

    ctx = _build_group_requests_context()
    req_obj = res.get("request")
    if req_obj is None:
        req_obj = gr.get_request(rid)
    enriched_req = _enrich_group_request_item(req_obj, ctx["group_map"], ctx["role_map"])
    counts = _fetch_request_counts(gr)

    if not res.get("ok"):
        already = bool(res.get("already_handled"))
        err_msg = str(
            res.get("error")
            or ("该入群申请已被处理" if already else ("审批执行失败" if approve else "拒绝执行失败"))
        )
        raise stores.StoreError(
            err_msg,
            status_code=409 if already else 502,
            extra={
                "already_handled": already,
                "request": enriched_req,
                "counts": counts,
            },
        )

    return {
        "ok": True,
        "already_handled": bool(res.get("already_handled")),
        "request": enriched_req,
        "error": str(res.get("error") or ""),
        "welcome_sent": bool(res.get("welcome_sent")),
        "counts": counts,
    }


def approve_group_request(req_id, send_welcome=True):
    return _execute_single_group_request(req_id, approve=True, reason="", send_welcome=send_welcome)


def reject_group_request(req_id, reason=""):
    return _execute_single_group_request(req_id, approve=False, reason=reason, send_welcome=False)


def batch_group_requests(ids, action="approve", reason=""):
    gr = _get_group_requests_mod()
    act = str(action or "approve").strip().lower()
    if act not in ("approve", "reject"):
        raise stores.StoreError("批量操作 action 必须为 approve 或 reject", status_code=400)
    if not isinstance(ids, list) or not ids:
        raise stores.StoreError("ids 必须是非空列表", status_code=400)

    clean_ids = []
    seen = set()
    for raw in ids:
        rid = str(raw if raw is not None else "").strip()
        if rid and rid not in seen:
            seen.add(rid)
            clean_ids.append(rid)

    if not clean_ids:
        raise stores.StoreError("ids 必须包含至少一个有效的申请 ID", status_code=400)
    if len(clean_ids) > 50:
        raise stores.StoreError("单次批量处理最多支持 50 条申请", status_code=400)

    approve = act == "approve"
    reason_str = str(reason or "").strip()
    ctx = _build_group_requests_context()

    results = []
    succeeded = 0
    failed = 0
    for rid in clean_ids:
        try:
            res = gr.execute_decision(
                rid,
                approve=approve,
                reason=reason_str,
                decision_source="webui",
                operator_id="webui",
                napcat_call=_napcat_call_for_requests,
                send_welcome=approve,
            )
            ok = bool(res.get("ok"))
            if ok:
                succeeded += 1
            else:
                failed += 1
            req_obj = res.get("request")
            if req_obj is None:
                req_obj = gr.get_request(rid)
            results.append({
                "id": rid,
                "ok": ok,
                "already_handled": bool(res.get("already_handled")),
                "error": str(res.get("error") or ""),
                "welcome_sent": bool(res.get("welcome_sent")),
                "request": _enrich_group_request_item(req_obj, ctx["group_map"], ctx["role_map"]),
            })
        except Exception as exc:
            failed += 1
            results.append({
                "id": rid,
                "ok": False,
                "already_handled": False,
                "error": str(exc),
                "welcome_sent": False,
                "request": None,
            })

    return {
        "processed": len(clean_ids),
        "succeeded": succeeded,
        "failed": failed,
        "results": results,
        "counts": _fetch_request_counts(gr),
    }


def get_group_requests_policy():
    gr = _get_group_requests_mod()
    return _build_policy_groups_response(gr, gr.load_policy(force=True))


def _validate_group_request_rule_enums(gr, rule_obj, *, scope_label="global"):
    if not isinstance(rule_obj, dict):
        return
    if "mode" in rule_obj and rule_obj["mode"] is not None:
        m = str(rule_obj["mode"]).strip().lower()
        if m not in gr.VALID_MODES:
            raise stores.StoreError(
                f"{scope_label}.mode 无效（{rule_obj['mode']}），可选值：{', '.join(gr.VALID_MODES)}",
                status_code=400,
            )
    if "handle_invite" in rule_obj and rule_obj["handle_invite"] is not None:
        hm = str(rule_obj["handle_invite"]).strip().lower()
        if hm not in gr.VALID_INVITE_MODES:
            raise stores.StoreError(
                f"{scope_label}.handle_invite 无效（{rule_obj['handle_invite']}），可选值：{', '.join(gr.VALID_INVITE_MODES)}",
                status_code=400,
            )


def update_group_requests_policy(payload):
    gr = _get_group_requests_mod()
    if not isinstance(payload, dict):
        raise stores.StoreError("策略更新请求体必须是 JSON 对象", status_code=400)

    if "global" in payload:
        if not isinstance(payload["global"], dict):
            raise stores.StoreError("global 必须是对象", status_code=400)
        _validate_group_request_rule_enums(gr, payload["global"], scope_label="global")
    if "groups" in payload:
        if not isinstance(payload["groups"], dict):
            raise stores.StoreError("groups 必须是对象", status_code=400)
        for raw_gid, g_val in payload["groups"].items():
            if g_val is not None:
                _validate_group_request_rule_enums(gr, g_val, scope_label=f"groups.{raw_gid}")

    def _apply(merged):
        if "enabled" in payload:
            merged["enabled"] = bool(payload["enabled"])
        if "global" in payload:
            new_glob = dict(merged.get("global") or {})
            new_glob.update(payload["global"])
            merged["global"] = new_glob
        if "groups" in payload:
            merged["groups"] = {
                str(k).strip(): v
                for k, v in payload["groups"].items()
                if str(k or "").strip() and v is not None
            }
        return merged

    try:
        saved = gr.mutate_policy(_apply)
    except ValueError as exc:
        raise stores.StoreError(str(exc), status_code=400)

    return _build_policy_groups_response(gr, saved)


def test_group_requests_policy(payload):
    gr = _get_group_requests_mod()
    if not isinstance(payload, dict):
        raise stores.StoreError("策略试算请求体必须是 JSON 对象", status_code=400)

    draft_policy = payload.get("policy")
    if draft_policy is not None and not isinstance(draft_policy, dict):
        raise stores.StoreError("policy 必须是对象", status_code=400)

    if isinstance(draft_policy, dict):
        policy = copy.deepcopy(gr.load_policy(force=True))
        if "enabled" in draft_policy:
            policy["enabled"] = bool(draft_policy["enabled"])
        if isinstance(draft_policy.get("global"), dict):
            policy.setdefault("global", {}).update(draft_policy["global"])
        if isinstance(draft_policy.get("groups"), dict):
            policy["groups"] = draft_policy["groups"]
    else:
        policy = gr.load_policy(force=True)

    req = dict(payload["request"]) if isinstance(payload.get("request"), dict) else {
        k: v for k, v in payload.items() if k != "policy"
    }
    req.setdefault("sub_type", "add")
    req.setdefault("group_id", "")
    req.setdefault("user_id", "")
    req.setdefault("comment", "")

    try:
        return gr.evaluate_request_policy(req, policy=policy)
    except ValueError as exc:
        raise stores.StoreError(str(exc), status_code=400)


def clear_group_requests(before_days=0):
    gr = _get_group_requests_mod()
    try:
        days = int(before_days or 0)
    except (TypeError, ValueError):
        raise stores.StoreError("before_days 必须是整数", status_code=400)
    if days < 0:
        raise stores.StoreError("before_days 不能为负数", status_code=400)
    deleted = int(gr.clear_handled_requests(before_days=days) or 0)
    return {"deleted": deleted, "counts": _fetch_request_counts(gr)}


# ---------------------------------------------------------------------------
# Overview Aggregator
# ---------------------------------------------------------------------------

def _resolve_silence_judge_log_path(env=None):
    """Resolve silence judge shadow log path while respecting isolated DATA_DIR overrides."""
    if silence_judge is None:
        return ""
    default_data = os.path.abspath(os.path.join(PROJECT_DIR, "data"))
    if os.path.abspath(DATA_DIR) != default_data:
        return os.path.join(DATA_DIR, "silence_judge_shadow.jsonl")
    return silence_judge.get_shadow_log_path(project_dir=PROJECT_DIR, env=env)


def _get_overview_silence_judge_summary(env, judge_mode, judge_model):
    if silence_judge is None:
        return {}
    try:
        sj_path = _resolve_silence_judge_log_path(env)
        sj_sum = silence_judge.summarize_shadow_agreement(sj_path, window_days=7.0)
        return {
            "mode": judge_mode,
            "model": judge_model,
            "total": sj_sum.get("total", 0),
            "ok_count": sj_sum.get("ok_count", 0),
            "agreement_rate": sj_sum.get("agreement_rate", 0.0),
            "false_silence_rate": sj_sum.get("false_silence_rate", 0.0),
            "active_bypassed": sj_sum.get("active_bypassed", 0),
        }
    except Exception:
        return {"mode": judge_mode, "model": judge_model}


def get_overview(force=False):
    now_mono = time.monotonic()
    with _overview_cache_lock:
        if (
            not force
            and _overview_cache["data"] is not None
            and (now_mono - _overview_cache["ts"]) < _OVERVIEW_CACHE_TTL
        ):
            return copy.deepcopy(_overview_cache["data"])

    with _overview_compute_lock:
        now_mono2 = time.monotonic()
        with _overview_cache_lock:
            if (
                not force
                and _overview_cache["data"] is not None
                and (now_mono2 - _overview_cache["ts"]) < _OVERVIEW_CACHE_TTL
            ):
                return copy.deepcopy(_overview_cache["data"])
        return _compute_overview_locked()


def _compute_overview_locked():
    env = stores.parse_bot_env()
    core_port = _core_api_port(env)
    webui_meta = stores.get_napcat_webui_meta()

    procs = inspect_processes()
    login_info = napcat_get_login_info()
    nc_status = napcat_get_status()
    nc_groups = napcat_get_group_list()
    docker_info = get_napcat_docker_status()

    sess_data = list_sessions()
    consistency = stores.check_config_consistency()
    plugins_state = stores.get_plugins_state()
    persona_sync = stores.get_persona_sync_status(plugin_config=plugins_state.get("config"))
    mem_data = stores.get_memory_summary_stats()
    mem_stats = mem_data["stats"]

    recent_tail = tail_logs(source="hakimi-core", lines=5, max_bytes=16384).get("entries") or []
    last_event = recent_tail[-1]["msg"] if recent_tail else ""

    http_url = (env.get("NAPCAT_HTTP_URL") or "http://127.0.0.1:3000").strip()
    ws_url = (env.get("NAPCAT_WS_URL") or "ws://127.0.0.1:3001").strip()
    http_port = _extract_url_port(http_url, 3000)
    ws_port = _extract_url_port(ws_url, 3001)

    napcat_ok = bool(login_info["ok"] and nc_status["ok"] and nc_status.get("online"))
    onebot_reachable = bool(login_info["ok"] or nc_status["ok"])
    native_webui_reachable = False
    if not napcat_ok and not docker_info["running"] and not docker_info["available"] and not webui_meta.get("disabled"):
        native_webui_reachable = _probe_http_reachable(webui_meta["url"], timeout=0.6)

    if docker_info["available"]:
        napcat_mode = "docker"
    elif napcat_ok or onebot_reachable or native_webui_reachable:
        napcat_mode = "native"
    else:
        napcat_mode = "unconfigured"

    napcat_running = napcat_ok or docker_info["running"] or native_webui_reachable
    nc_vers = napcat_api.get_versions() if napcat_running else {"napcat": "", "qq": "", "platform": ""}
    nc_friends = napcat_get_friend_list() if napcat_ok else []
    napcat_service = {
        "ok": napcat_ok,
        "running": napcat_running,
        "mode": napcat_mode,
        "online": bool(nc_status.get("online")),
        "good": bool(nc_status.get("good")),
        "status": "online" if napcat_ok else ("degraded" if napcat_running else "offline"),
        "docker_status": docker_info.get("status", "unknown"),
        "container_status": "native" if napcat_mode == "native" else docker_info.get("status", "unknown"),
        "docker_started_at": docker_info.get("started_at", ""),
        "uptime_seconds": docker_info.get("uptime_seconds", 0),
        "napcat_version": nc_vers.get("napcat", ""),
        "qq_version": nc_vers.get("qq", ""),
        "user_id": login_info.get("user_id") or env.get("BOT_QQ_ID", ""),
        "qq": login_info.get("user_id") or env.get("BOT_QQ_ID", ""),
        "nickname": (
            login_info.get("nickname")
            or str(env.get("BOT_NAME") or "").strip()
            or (stores._split_csv(env.get("BOT_CALL_NAMES", "哈基米"))[0:1] or ["哈基米"])[0]
        ),
        "group_count": len(nc_groups.get("groups") or []),
        "groups_count": len(nc_groups.get("groups") or []),
        "friend_count": len(nc_friends),
        "friends_count": len(nc_friends),
        "http_url": http_url,
        "ws_url": ws_url,
        "http_port": http_port,
        "ws_port": ws_port,
        "webui_url": webui_meta["url"],
        "webui_port": webui_meta["port"],
        "error": login_info.get("error") or nc_status.get("error") or "",
    }

    sup_proc = procs.get("hakimi_supervisor")
    core_proc = procs.get("hakimi_core")
    worker_proc = procs.get("hakimi_worker")
    core_ok, core_live = control_client.get_status(env)
    core_live = core_live if isinstance(core_live, dict) else {}
    core_running = bool(core_ok or (core_proc is not None and core_proc.get("pid") is not None))
    worker_running = bool(worker_proc is not None and worker_proc.get("pid") is not None)
    acp_pool_info = core_live.get("acp_pool") if (core_ok and isinstance(core_live.get("acp_pool"), dict)) else {}
    raw_chat_procs = acp_pool_info.get("chat_procs")
    chat_procs_list = [p for p in raw_chat_procs if isinstance(p, dict)] if isinstance(raw_chat_procs, list) else []
    raw_admin_proc = acp_pool_info.get("admin_proc")
    admin_proc_dict = raw_admin_proc if isinstance(raw_admin_proc, dict) else None

    acp_proc_entries = []
    for p in chat_procs_list:
        if p.get("alive", True):
            item = dict(p)
            item.setdefault("role", "chat")
            acp_proc_entries.append(item)
    if admin_proc_dict is not None and admin_proc_dict.get("alive", True):
        item = dict(admin_proc_dict)
        item.setdefault("role", "admin")
        acp_proc_entries.append(item)

    acp_proc_count = len(acp_proc_entries)
    try:
        acp_active_chats = max(0, int(acp_pool_info.get("active_chats") or 0))
    except (TypeError, ValueError):
        acp_active_chats = 0
    legacy_acp_count = 0
    for _acp_k in ("active_sessions", "size"):
        if acp_pool_info.get(_acp_k) is not None:
            try:
                legacy_acp_count = max(0, int(acp_pool_info.get(_acp_k) or 0))
                break
            except (TypeError, ValueError):
                pass
    acp_count = acp_proc_count if acp_proc_count > 0 else (acp_active_chats if acp_active_chats > 0 else legacy_acp_count)
    acp_active_count = acp_active_chats if acp_active_chats > 0 else (legacy_acp_count if legacy_acp_count > 0 else acp_proc_count)

    worker_jobs_stats = (
        core_live.get("worker_jobs")
        if (core_ok and isinstance(core_live.get("worker_jobs"), dict))
        else {}
    )
    if not worker_jobs_stats:
        try:
            from hakimi.store import jobs as _rt_jobs

            worker_jobs_stats = _rt_jobs.queue_stats(db_path=_resolve_analytics_runtime_db_path(env)) or {}
        except Exception:
            worker_jobs_stats = {}

    hakimi_core_service = {
        "ok": bool(core_ok),
        "running": core_running,
        "status": "running" if core_ok else ("degraded" if core_running else "stopped"),
        "pid": core_proc.get("pid") if core_proc else (core_live.get("pid") if core_ok else None),
        "rss_mb": core_proc.get("rss_mb", 0.0) if core_proc else 0.0,
        "started": core_proc.get("started", "") if core_proc else "",
        "version": "hakimi-core (native)",
        "listen_port": core_port,
        "uptime_seconds": core_live.get("uptime_secs") if core_ok else (core_proc.get("uptime_seconds") if core_proc else None),
        "napcat_ws_connected": bool(core_live.get("napcat_ws_connected")) if core_ok else False,
        "offline_alert": bool(core_live.get("offline_alert")) if core_ok else False,
        "offline_since": int(core_live.get("offline_since") or 0) if core_ok else 0,
        "offline_reason": str(core_live.get("offline_reason") or "") if core_ok else "",
        "supervisor_pid": sup_proc.get("pid") if sup_proc else None,
        "supervisor_alive": bool(sup_proc is not None and sup_proc.get("pid") is not None),
        "sessions_count": sess_data["total"],
        "active_sessions": sess_data["live_count"],
        "live_sessions": sess_data["live_count"],
        "acp_processes": acp_count,
        "acp_pool": acp_pool_info,
        "worker_jobs": worker_jobs_stats,
        "last_event": last_event,
        "error": "" if core_ok else str(core_live.get("error") or ""),
    }
    hakimi_worker_service = {
        "ok": worker_running,
        "running": worker_running,
        "status": "running" if worker_running else "stopped",
        "pid": worker_proc.get("pid") if worker_proc else None,
        "rss_mb": worker_proc.get("rss_mb", 0.0) if worker_proc else 0.0,
        "started": worker_proc.get("started", "") if worker_proc else "",
        "uptime_seconds": worker_proc.get("uptime_seconds") if worker_proc else None,
        "jobs": worker_jobs_stats,
    }

    acp_service = {
        "ok": bool(core_ok or acp_count > 0 or acp_active_count > 0),
        "running": bool(core_ok and (acp_count > 0 or acp_active_count > 0)),
        "count": acp_count,
        "process_count": acp_proc_count if acp_proc_count > 0 else acp_count,
        "active_count": acp_active_count,
        "active_chats": acp_active_chats,
        "rss_mb": 0.0,
        "total_rss_mb": 0.0,
        "workers": acp_proc_entries,
        "processes": acp_proc_entries,
    }

    up_count = sum(1 for x in (napcat_ok, core_ok, worker_running) if x)
    overall = "healthy" if up_count == 3 else ("stopped" if up_count == 0 else "degraded")

    group_sess_cnt = sum(1 for s in sess_data["sessions"] if s["is_group"])
    dm_sess_cnt = sess_data["total"] - group_sess_cnt

    services_obj = {
        "napcat": napcat_service,
        "hakimi_core": hakimi_core_service,
        "hakimi_worker": hakimi_worker_service,
        "acp": acp_service,
        "acp_wrappers": acp_service,
    }

    call_names = stores._split_csv(env.get("BOT_CALL_NAMES", "哈基米"))
    admin_ids = stores._split_csv(env.get("ADMIN_QQ_IDS", ""))

    poke_plugin_on = True
    join_plugin_on = True
    vision_quoted_plugin_on = True
    forward_read_plugin_on = True
    for _p in plugins_state.get("plugins") or []:
        if not isinstance(_p, dict):
            continue
        _pid = _p.get("id")
        _eff = bool(_p.get("effective_enabled", _p.get("enabled", True)))
        if _pid == "poke_wakeup":
            poke_plugin_on = _eff
        elif _pid == "group_join_welcome":
            join_plugin_on = _eff
        elif _pid == "multimodal_vision":
            _v_set = _p.get("settings") if isinstance(_p.get("settings"), dict) else {}
            vision_quoted_plugin_on = _eff and bool(_v_set.get("quoted_images", True))
        elif _pid == "forward_msg_read":
            forward_read_plugin_on = _eff

    raw_agy_home = str(env.get("BOT_AGY_HOME") or "").strip()
    valid_agy_home, agy_home_err = bot_env.validate_bot_agy_home(raw_agy_home, project_dir=PROJECT_DIR)
    agy_pinned = _is_agy_pinned(str(env.get("AGY_BIN") or "").strip(), valid_agy_home)

    prompt_mode = stores._resolve_prompt_mode(env)
    mem_transport = str(env.get("MEMORY_AGY_TRANSPORT") or "acp").strip().lower()
    if mem_transport not in ("print", "acp"):
        mem_transport = "acp"

    memory_budget = get_memory_budget_status(env)
    event_counters_today = (
        dict(core_live.get("event_counters_today") or {})
        if (core_ok and isinstance(core_live.get("event_counters_today"), dict))
        else _read_event_counters_today(env)
    )
    alerts_info = {
        "offline_alert": bool(core_live.get("offline_alert")) if core_ok else False,
        "offline_since": int(core_live.get("offline_since") or 0) if core_ok else 0,
        "offline_reason": str(core_live.get("offline_reason") or "") if core_ok else "",
    }

    runtime = {
        "core_engine": "native",
        "dlq_count": int(mem_stats.get("dlq_count") or 0),
        "tombstones_count": int(mem_stats.get("tombstones_count") or 0),
        "thought_level": env.get("AGY_THOUGHT_LEVEL", "medium"),
        "task_thought_level": env.get("AGY_TASK_THOUGHT_LEVEL", "xhigh"),
        "admin_dm_turbo": stores._bool_flag(env.get("ADMIN_DM_TURBO", "1"), True),
        "repeat_enabled": stores._bool_flag(env.get("REPEAT_ENABLED", "1"), True),
        "forward_group": stores._bool_flag(env.get("FORWARD_LONG_MSG_GROUP", "1"), True),
        "forward_dm": stores._bool_flag(env.get("FORWARD_LONG_MSG_DM", "0"), False),
        "memory_enabled": stores._bool_flag(env.get("USER_MEMORY_ENABLED", "1"), True),
        "memory_model": env.get("MEMORY_MODEL", "gemini-4-neon"),
        "memory_agy_transport": mem_transport,
        "prompt_mode": prompt_mode,
        "unseen_window_enabled": stores._bool_flag(env.get("UNSEEN_WINDOW_ENABLED", "1"), True),
        "batch_merge_enabled": stores._bool_flag(env.get("BATCH_MERGE_ENABLED", "1"), True),
        "reply_multi_bubble": stores._bool_flag(env.get("REPLY_MULTI_BUBBLE", "1"), True),
        "bot_agy_home_enabled": bool(raw_agy_home and valid_agy_home and not agy_home_err),
        "bot_agy_home_configured": bool(raw_agy_home),
        "bot_agy_home_valid": bool(not agy_home_err),
        "bot_agy_home_error": str(agy_home_err or ""),
        "agy_pinned": agy_pinned,
        "ambient_listen_enabled": stores._bool_flag(env.get("GUARD_AMBIENT_LISTEN", "1"), True),
        "ambient_min_gap_secs": _env_int(env, "AMBIENT_MIN_GAP_SECS", 120, minimum=0),
        "active_conv_window_secs": _env_int(env, "ACTIVE_CONV_WINDOW_SECS", 60, minimum=0),
        "active_conv_min_gap_secs": _env_int(env, "ACTIVE_CONV_MIN_GAP_SECS", 10, minimum=0),
        "ambient_daily_limit": _env_int(env, "GUARD_AMBIENT_DAILY_LIMIT", 300, minimum=0),
        "poke_listen_enabled": (
            stores._bool_flag(env.get("GUARD_POKE_LISTEN", "1"), True) and poke_plugin_on
        ),
        "guard_poke_cooldown_secs": float(env.get("GUARD_POKE_COOLDOWN_SECS", "15") or 15),
        "join_listen_enabled": (
            stores._bool_flag(env.get("GUARD_JOIN_LISTEN", "1"), True) and join_plugin_on
        ),
        "guard_join_batch_secs": float(env.get("GUARD_JOIN_BATCH_SECS", "6") or 6),
        "guard_join_cooldown_secs": float(env.get("GUARD_JOIN_COOLDOWN_SECS", "60") or 60),
        "quoted_image_vision_enabled": (
            stores._bool_flag(env.get("VISION_QUOTED_IMAGES", "1"), True)
            and vision_quoted_plugin_on
        ),
        "forward_msg_read_enabled": (
            stores._bool_flag(env.get("FORWARD_MSG_READ_ENABLED", "1"), True)
            and forward_read_plugin_on
        ),
        "forward_msg_read_images_enabled": (
            stores._bool_flag(env.get("FORWARD_MSG_READ_IMAGES", "1"), True)
            and stores._bool_flag(env.get("FORWARD_MSG_READ_ENABLED", "1"), True)
            and forward_read_plugin_on
        ),
    }

    p_sum = plugins_state.get("summary") or {}
    plugins_summary = {
        "enabled_count": int(p_sum.get("enabled_count") or 0),
        "disabled_count": int(p_sum.get("disabled_count") or 0),
        "total_count": int(p_sum.get("total_count") or 0),
        "active_preset": str(plugins_state.get("active_preset") or "custom"),
        "per_turn_active_tokens": int(p_sum.get("per_turn_active_tokens") or 0),
        "per_turn_max_tokens": int(p_sum.get("per_turn_max_tokens") or 0),
        "per_turn_saved_tokens": int(p_sum.get("per_turn_saved_tokens") or 0),
        "per_turn_save_pct": int(p_sum.get("per_turn_save_pct") or 0),
        "sandbox_gemini_saved_tokens": int(p_sum.get("sandbox_gemini_saved_tokens") or 0),
        "background_llm_active_count": int(p_sum.get("background_llm_active_count") or 0),
        "extra_turns_active_count": int(p_sum.get("extra_turns_active_count") or 0),
    }

    sandbox_in_sync = bool(persona_sync.get("in_sync"))
    lean_agent_in_sync = bool(persona_sync.get("lean_agent_in_sync", True))
    sb_saved_tokens = int(persona_sync.get("saved_tokens") or 0)
    sandbox_clean = bool(persona_sync.get("sandbox_clean"))
    sandbox_extra_files = list(persona_sync.get("sandbox_extra_files") or [])
    effective_sandbox_ok = sandbox_in_sync and lean_agent_in_sync
    if effective_sandbox_ok:
        sync_detail = (
            f"chat-sandbox/GEMINI.md 已按当前插件配置同步（已精简约 {sb_saved_tokens} tokens）"
            if sb_saved_tokens > 0
            else "workspace/GEMINI.md 与 chat-sandbox/GEMINI.md 内容一致"
        )
    elif sandbox_in_sync and not lean_agent_in_sync:
        sync_detail = "chat-sandbox 精简 Agent（hajimi-chat.md）与当前人设/插件不同步，建议一键同步"
    else:
        sync_detail = "chat-sandbox/GEMINI.md 与当前人设或插件编译结果不一致，建议一键同步"

    lean_agent_path = os.path.join(stores.SANDBOX_DIR, ".agents", "agents", "hajimi-chat.md")
    has_lean_agent = os.path.isfile(lean_agent_path) and not os.path.islink(lean_agent_path)
    sandbox_clean_detail = (
        "仅含 GEMINI.md 与精简 Agent（hajimi-chat.md）"
        if has_lean_agent
        else "仅含 GEMINI.md"
    )

    config_health = {
        "ok": consistency["valid"] and effective_sandbox_ok and sandbox_clean,
        "valid": consistency["valid"],
        "lean_agent_in_sync": lean_agent_in_sync,
        "problems": consistency["problems"],
        "checks": consistency["checks"] + [
            {"name": "chat-sandbox 人设同步", "ok": effective_sandbox_ok, "detail": sync_detail},
            {
                "name": "chat-sandbox 目录洁净",
                "ok": sandbox_clean,
                "detail": sandbox_clean_detail
                if sandbox_clean
                else f"发现多余文件：{', '.join(sandbox_extra_files)}",
            },
        ],
        "persona_in_sync": sandbox_in_sync,
        "sandbox_clean": sandbox_clean,
        "sandbox_extra_files": sandbox_extra_files,
    }

    memory_summary = {
        "total_users": mem_stats["total_users"],
        "with_public": mem_stats["with_public"],
        "public_users": mem_stats["with_public"],
        "with_dm": mem_stats["with_dm"],
        "dm_users": mem_stats["with_dm"],
        "total_facts": mem_stats["total_facts"],
        "total_jokes": mem_stats["total_jokes"],
        "active_memories": mem_stats.get("active_memories", mem_stats["total_facts"] + mem_stats["total_jokes"]),
        "group_memories_count": mem_stats.get("group_memories_count", 0),
        "groups_count": mem_stats.get("groups_count", 0),
        "conflicts_count": mem_stats.get("conflicts_count", 0),
        "conflict_count": mem_stats.get("conflicts_count", 0),
        "pending_queue": mem_stats["pending_queue"],
        "memory_enabled": runtime["memory_enabled"],
        "plugin_flags": mem_data.get("plugin_flags") or {},
    }

    sessions_summary = {
        "total_count": sess_data["total"],
        "live_count": sess_data["live_count"],
        "active_count": sess_data["active_count"],
        "group_count": group_sess_cnt,
        "dm_count": dm_sess_cnt,
        "source": sess_data["source"],
    }

    token_summary = token_usage.get_overview_summary(
        group_map=nc_groups.get("group_map"),
        user_meta={},
        mem_names=stores._memory_user_map(),
        cc_log_path=CC_LOG_PATH,
        sessions_dir=SESSIONS_DIR,
    )

    group_requests_summary = {}
    try:
        group_requests_summary = _get_group_requests_mod().get_summary() or {}
    except Exception:
        group_requests_summary = {}

    stickers_summary = {}
    if sticker_library is not None:
        try:
            st_raw = sticker_library.get_stats() or {}
            stickers_summary = {
                "total": int(st_raw.get("total") or 0),
                "ready": int(st_raw.get("ready") or 0),
                "pending": int(st_raw.get("pending") or 0),
                "annotating": int(st_raw.get("annotating") or 0),
                "failed": int(st_raw.get("failed") or 0),
                "disabled": int(st_raw.get("disabled") or 0),
                "pending_review": int(st_raw.get("pending_review") or 0),
                "worker_running": bool(st_raw.get("worker_running", False)),
            }
        except Exception:
            stickers_summary = {}

    result = {
        "timestamp": _now_iso(),
        "engine": "native" if control_client.is_native_engine(env) else "legacy",
        "overall": overall,
        "bot": {
            "qq": napcat_service["qq"],
            "qq_id": napcat_service["qq"],
            "nickname": napcat_service["nickname"],
            "call_names": call_names,
            "admin_qq_ids": admin_ids,
            "admin_dm_turbo": runtime["admin_dm_turbo"],
            "repeat_enabled": runtime["repeat_enabled"],
            "memory_enabled": runtime["memory_enabled"],
            "thought_levels": {
                "chat": runtime["thought_level"],
                "task": runtime["task_thought_level"],
            },
        },
        "services": services_obj,
        "components": services_obj,
        "sessions_summary": sessions_summary,
        "memory_summary": memory_summary,
        "memory_budget": memory_budget,
        "event_counters_today": event_counters_today,
        "alerts": alerts_info,
        "plugins_summary": plugins_summary,
        "token_summary": token_summary,
        "group_requests_summary": group_requests_summary,
        "stickers_summary": stickers_summary,
        "config_health": config_health,
        "runtime": runtime,
        "ports": {
            "napcat_http": http_port,
            "napcat_ws": ws_port,
            "napcat_webui": webui_meta["port"],
            "hakimi_core": core_port,
        },
        "counts": {
            "groups": napcat_service["groups_count"],
            "sessions": sess_data["total"],
            "live_sessions": sess_data["live_count"],
            "memory_users": mem_stats["total_users"],
            "memory_facts": mem_stats["total_facts"],
        },
        "recent_events": recent_tail,
    }
    with _overview_cache_lock:
        _overview_cache["ts"] = time.monotonic()
        _overview_cache["data"] = copy.deepcopy(result)
    return result


# ---------------------------------------------------------------------------
# Service Control Actions (bot_runner.py + control_client)
# ---------------------------------------------------------------------------

def _run_bot_runner(subcommand, timeout=30.0):
    if not os.path.isfile(BOT_RUNNER_SCRIPT):
        raise ServiceError("找不到 bot_runner.py，无法执行服务控制操作", status_code=500)
    py_bin = bot_env.resolve_python_bin(PROJECT_DIR)
    runner_env = bot_env.build_subprocess_env()
    # Strip all bot.env-managed / deprecated / disk-defined keys inherited from WebUI's
    # startup env unless they were genuinely provided as external shell/Docker overrides
    # (recorded in HAKIMI_EXTERNAL_ENV_KEYS before bot.env overlay). Never inject bot.env
    # values into runner_env so hakimi-core / hakimi-worker / memory_engine hot-reload
    # directly from bot.env on disk without freezing keys in HAKIMI_EXTERNAL_ENV_KEYS.
    disk_env = stores.parse_bot_env()
    strip_keys = set(getattr(stores, "_SCHEMA_BY_KEY", {}).keys())
    if not strip_keys:
        for _grp in getattr(stores, "CONFIG_SCHEMA", ()):
            if isinstance(_grp, dict):
                for _item in _grp.get("fields") or ():
                    if isinstance(_item, dict) and _item.get("key"):
                        strip_keys.add(_item["key"])
    strip_keys.update(getattr(stores, "ARCH_SYNC_ENV_KEYS", ()))
    strip_keys.update(getattr(stores, "DEPRECATED_ENV_KEYS", ()))
    try:
        from . import config_schema as _cfg_schema

        strip_keys.update(getattr(_cfg_schema, "DEPRECATED_ENV_KEYS", ()))
    except Exception:
        pass
    strip_keys.update(disk_env.keys())
    strip_keys.difference_update(
        {
            "BOT_ENV_FILE",
            "HAKIMI_EXTERNAL_ENV_KEYS",
            "HAKIMI_DISABLE_HOST_CUSTOM_PLUGINS",
            "PYTHONPATH",
            "PYTHONUTF8",
            "PYTHONUNBUFFERED",
        }
    )
    ext_raw = runner_env.get("HAKIMI_EXTERNAL_ENV_KEYS")
    genuine_ext_keys = (
        {k.strip() for k in str(ext_raw).split(",") if k.strip()}
        if ext_raw is not None
        else set()
    )
    for _strip_key in strip_keys:
        if _strip_key not in genuine_ext_keys:
            runner_env.pop(_strip_key, None)
    try:
        proc = subprocess.run(
            [py_bin, BOT_RUNNER_SCRIPT, subcommand],
            cwd=PROJECT_DIR,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=runner_env,
            creationflags=bot_env.subprocess_creationflags(),
        )
    except subprocess.TimeoutExpired:
        raise ServiceError(f"执行服务控制（{subcommand}）超时（>{int(timeout)}s）", status_code=504)
    except Exception as e:
        raise ServiceError(f"执行 bot_runner.py {subcommand} 失败：{e}", status_code=500)
    finally:
        _invalidate_proc_cache()
        invalidate_overview_cache()

    output = _ANSI_ESCAPE_RE.sub("", ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip())
    return proc.returncode, output


def run_control(action):
    act = str(action or "").strip().lower()
    if not _control_lock.acquire(timeout=5.0):
        raise ServiceError("另一项服务控制操作正在执行中，请稍候再试", status_code=409)
    try:
        return _run_control_locked(act, action)
    finally:
        _control_lock.release()


def _run_control_locked(act, action):
    if act == "sync-sandbox":
        res = stores.sync_sandbox()
        invalidate_overview_cache()
        saved_tok = int(res.get("saved_tokens") or 0)
        msg = (
            f"已按当前插件配置编译并同步 workspace/GEMINI.md 到 chat-sandbox/GEMINI.md（精简约 {saved_tok} tokens）"
            if saved_tok > 0
            else "已将 workspace/GEMINI.md 同步到 chat-sandbox/GEMINI.md"
        )
        return {"action": act, "ok": True, "message": msg, "detail": res}

    if act in ("reload-cc-connect", "reload-core", "restart-ws-guard"):
        ok, data = control_client.reload_core()
        invalidate_overview_cache()
        if ok:
            return {
                "action": act,
                "ok": True,
                "mode": "native-control-api",
                "supervisor_pid": _read_pid_file(os.path.join(RUN_DIR, "hakimi-supervisor.pid")),
                "detail": data,
                "message": "已通过 Native Control API 完成 hakimi-core 配置热重载。",
            }
        rc, output = _run_bot_runner("restart-ws-guard", timeout=25.0)
        if rc != 0:
            raise ServiceError(f"热重载 hakimi-core 失败：{output or data}", status_code=502)
        return {
            "action": act,
            "ok": True,
            "mode": "bot-runner",
            "supervisor_pid": _read_pid_file(os.path.join(RUN_DIR, "hakimi-supervisor.pid")),
            "output": output,
            "message": "已触发 hakimi-core 配置热重载。",
        }

    if act == "stop-bot":
        rc, output = _run_bot_runner("stop", timeout=30.0)
        return {
            "action": act,
            "ok": rc == 0,
            "returncode": rc,
            "output": output,
            "message": "已停止机器人服务" if rc == 0 else f"停止机器人服务返回异常（退出码 {rc}）",
        }

    if act == "start-bot":
        procs = inspect_processes(force=True)
        existing_proc = procs.get("hakimi_core")
        if existing_proc is not None and existing_proc.get("pid") is not None:
            return {
                "action": act,
                "ok": True,
                "already_running": True,
                "pid": existing_proc["pid"],
                "message": f"hakimi-core 已在运行中（PID {existing_proc['pid']}），无需重复启动。",
            }

        rc, output = _run_bot_runner("start-bg", timeout=30.0)
        time.sleep(0.5)
        after = inspect_processes(force=True)
        pid = (after.get("hakimi_core") or {}).get("pid")
        ok = rc == 0
        return {
            "action": act,
            "ok": ok,
            "started": ok,
            "returncode": rc,
            "pid": pid,
            "output": output,
            "message": f"机器人服务已在后台启动{f'（PID {pid}）' if pid else ''}，请稍候几秒刷新状态。"
            if ok
            else f"机器人服务启动失败：{output or f'退出码 {rc}'}",
        }

    if act == "restart-bot":
        rc, output = _run_bot_runner("restart", timeout=45.0)
        time.sleep(0.5)
        after = inspect_processes(force=True)
        pid = (after.get("hakimi_core") or {}).get("pid")
        ok = rc == 0
        return {
            "action": act,
            "ok": ok,
            "returncode": rc,
            "pid": pid,
            "output": output,
            "message": "机器人服务已完成完整重启，请稍候几秒刷新状态。"
            if ok
            else f"重启未完全成功：{output or f'退出码 {rc}'}",
        }

    raise ServiceError(f"不支持的控制操作：{action}", status_code=400)


# ---------------------------------------------------------------------------
# Local Chat History Archive (read-only query against data/runtime.db)
# ---------------------------------------------------------------------------

_CHAT_KEY_STRICT_RE = re.compile(r"^(g|group|dm):([0-9]{4,20})$")


def _resolve_archive_chat_key(chat_key="", session_key="", is_group=None, target_id=""):
    ck = str(chat_key or "").strip()
    if ck:
        m = _CHAT_KEY_STRICT_RE.match(ck)
        if m:
            prefix = "g" if m.group(1) in ("g", "group") else "dm"
            return f"{prefix}:{m.group(2)}"
    sk = str(session_key or "").strip()
    for pfx in ("qq:g:", "onebot:g:"):
        if sk.startswith(pfx):
            gid = sk[len(pfx):].strip()
            if _is_ascii_digits(gid):
                return f"g:{gid}"
    for pfx in ("qq:", "onebot:"):
        if sk.startswith(pfx):
            uid = sk[len(pfx):].strip()
            if _is_ascii_digits(uid):
                return f"dm:{uid}"
    tid = str(target_id or "").strip()
    if _is_ascii_digits(tid):
        return f"{'g' if is_group else 'dm'}:{tid}"
    return ""


def get_session_archive(chat_key="", session_key="", is_group=None, target_id="", query="", limit=80, offset=0):
    """Read-only view of archived QQ chat messages in data/runtime.db."""
    resolved_key = _resolve_archive_chat_key(
        chat_key=chat_key, session_key=session_key, is_group=is_group, target_id=target_id
    )
    if not resolved_key:
        raise ServiceError("缺少有效的会话标识（chat_key / session_key / target_id）", status_code=400)

    env = stores.parse_bot_env()
    enabled = stores._bool_flag(env.get("CHAT_HISTORY_ENABLED", "1"), True)
    retention_days = _env_int(env, "CHAT_HISTORY_RETENTION_DAYS", 0, minimum=0)

    def _unavailable():
        return {
            "available": False,
            "enabled": enabled,
            "retention_days": retention_days,
            "chat_key": resolved_key,
            "total": 0,
            "messages": [],
        }

    db_path = (
        chat_history._resolve_history_db_path()
        if (chat_history is not None and hasattr(chat_history, "_resolve_history_db_path"))
        else (chat_history.HISTORY_DB_PATH if chat_history is not None else os.path.join(DATA_DIR, "chat_history.db"))
    )
    if not os.path.isfile(db_path):
        return _unavailable()

    lim = max(1, min(200, int(limit or 80)))
    off = max(0, int(offset or 0))
    q = str(query or "").strip()
    bot_display_name = str(env.get("BOT_NAME") or "").strip() or "及其猫"
    try:
        with _sqlite_util.read_conn(db_path) as conn:
            conn.create_function("py_lower", 1, lambda s: "" if s is None else str(s).lower())
            where = "chat_key = ?"
            params = [resolved_key]
            if q:
                terms = [t for t in re.split(r"\s+", q) if t][:8]
                for term in terms:
                    q_esc = term.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    like = f"%{q_esc}%"
                    where += (
                        " AND (py_lower(text) LIKE ? ESCAPE '\\'"
                        " OR py_lower(sender_name) LIKE ? ESCAPE '\\'"
                        " OR py_lower(user_id) LIKE ? ESCAPE '\\')"
                    )
                    params.extend([like, like, like])
            total_row = conn.execute(f"SELECT COUNT(1) AS cnt FROM messages WHERE {where}", params).fetchone()
            raw_total = int(total_row["cnt"] if total_row else 0)
            admin_ids = set(stores._split_csv(env.get("ADMIN_QQ_IDS", "")))
            is_admin_dm_arch = bool(resolved_key.startswith("dm:") and resolved_key[3:] in admin_ids)

            # Over-fetch in batches so filtering legacy polluted bot rows NEVER truncates a requested page!
            clean_rows = []
            clean_seen = 0
            db_off = 0
            batch_sz = max(lim * 2, 50)
            max_scan = off + lim + 5000
            filtered_out_scan = 0
            while len(clean_rows) < lim and db_off < max_scan:
                batch = conn.execute(
                    f"SELECT id, message_id, ts, user_id, sender_name, is_bot, reply_to_id, text, has_image, source "
                    f"FROM messages WHERE {where} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
                    params + [batch_sz, db_off],
                ).fetchall()
                if not batch:
                    break
                db_off += len(batch)
                for row in batch:
                    row_text = str(row["text"] or "")
                    if bool(row["is_bot"]) and _text_sanitize.is_history_control_text(
                        row_text, privileged=is_admin_dm_arch
                    ):
                        filtered_out_scan += 1
                        continue
                    if clean_seen >= off:
                        clean_rows.append(row)
                        if len(clean_rows) >= lim:
                            break
                    clean_seen += 1
                if len(batch) < batch_sz:
                    break

            polluted_bot_total = filtered_out_scan
            try:
                bot_rows_all = conn.execute(
                    f"SELECT text FROM messages WHERE {where} AND is_bot = 1 LIMIT 20000",
                    params,
                ).fetchall()
                polluted_bot_total = sum(
                    1
                    for br in bot_rows_all
                    if _text_sanitize.is_history_control_text(str(br["text"] or ""), privileged=is_admin_dm_arch)
                )
            except sqlite3.Error:
                pass
    except sqlite3.Error:
        return _unavailable()

    messages = []
    for row in reversed(clean_rows):
        ts_val = int(row["ts"] or 0)
        messages.append({
            "id": int(row["id"] or 0),
            "message_id": str(row["message_id"] or ""),
            "ts": ts_val,
            "time_iso": _ts_to_iso(ts_val),
            "user_id": str(row["user_id"] or ""),
            "sender_name": str(row["sender_name"] or "") or (bot_display_name if bool(row["is_bot"]) else ""),
            "is_bot": bool(row["is_bot"]),
            "reply_to_id": str(row["reply_to_id"] or ""),
            "text": str(row["text"] or ""),
            "has_image": bool(row["has_image"]),
            "source": str(row["source"] or "live"),
        })

    return {
        "available": True,
        "enabled": enabled,
        "retention_days": retention_days,
        "chat_key": resolved_key,
        "total": max(len(messages), raw_total - polluted_bot_total),
        "offset": off,
        "limit": lim,
        "messages": messages,
    }


# ---------------------------------------------------------------------------
# Runtime Architecture, BOT_AGY_HOME, Lean Agent, Silence Judge & Doctor
# ---------------------------------------------------------------------------

_doctor_cache_lock = threading.Lock()
_doctor_cache = {"ts": 0.0, "data": None}
_DOCTOR_CACHE_TTL = 5.0

_PROMPT_AUDIT_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _friendly_path(path):
    s = str(path or "").strip()
    if not s:
        return ""
    if bot_runner is not None and hasattr(bot_runner, "_friendly_tilde_path"):
        try:
            return bot_runner._friendly_tilde_path(s)
        except Exception:
            pass
    home = os.path.expanduser("~")
    if home and home != "~":
        try:
            abs_p = os.path.abspath(s)
            abs_h = os.path.abspath(home)
            if os.path.normcase(abs_p).startswith(os.path.normcase(abs_h) + os.sep):
                return "~" + abs_p[len(abs_h):]
        except Exception:
            pass
    return s


def _count_conv_dbs(root_dir):
    if not root_dir:
        return 0
    conv_dir = os.path.join(root_dir, "antigravity-cli", "conversations")
    if not os.path.isdir(conv_dir):
        return 0
    try:
        return sum(1 for name in os.listdir(conv_dir) if name.endswith(".db"))
    except OSError:
        return 0


_DEFAULT_MEMORY_DAILY_TOKEN_BUDGET = 2_000_000


def _read_event_counters_today(env=None, db_path=None):
    """Read today's runtime.db:event_counters map (fail-soft)."""
    rt_db = db_path or _resolve_analytics_runtime_db_path(env)
    try:
        from hakimi.store import tokens as _rt_tokens

        return _rt_tokens.get_daily_counters(db_path=rt_db) or {}
    except Exception:
        return {}


def get_memory_budget_status(env=None, *, now_ts=None, db_path=None):
    """Compute today's memory LLM token budget usage & dynamic host-local midnight reset time.

    Reads ``MEMORY_DAILY_TOKEN_BUDGET`` (default 2,000,000 when unset; ``0`` = unlimited),
    today's ``("memory_extract", "memory_sleep")`` tokens from ``runtime.db:token_events``,
    and ``runtime.db:meta_kv[memory_budget_exhausted]``.
    """
    live_env = env if isinstance(env, dict) else stores.parse_bot_env()
    raw_budget = live_env.get("MEMORY_DAILY_TOKEN_BUDGET")
    if raw_budget is None or str(raw_budget).strip() == "":
        ext_raw = os.environ.get("HAKIMI_EXTERNAL_ENV_KEYS")
        if ext_raw is None or "MEMORY_DAILY_TOKEN_BUDGET" in {
            k.strip() for k in str(ext_raw).split(",") if k.strip()
        }:
            raw_budget = os.environ.get("MEMORY_DAILY_TOKEN_BUDGET")
    if raw_budget is None or str(raw_budget).strip() == "":
        budget = _DEFAULT_MEMORY_DAILY_TOKEN_BUDGET
    else:
        try:
            budget = max(0, int(str(raw_budget).strip()))
        except (TypeError, ValueError):
            budget = _DEFAULT_MEMORY_DAILY_TOKEN_BUDGET

    now_f = float(time.time() if now_ts is None else now_ts)
    local_dt = datetime.datetime.fromtimestamp(now_f).astimezone()
    today_key = local_dt.strftime("%Y-%m-%d")
    next_day = local_dt.date() + datetime.timedelta(days=1)
    # Construct naive tomorrow 00:01 and convert via host local TZ so DST changes stay exact.
    reset_dt = datetime.datetime(next_day.year, next_day.month, next_day.day, 0, 1).astimezone()
    reset_ts = int(reset_dt.timestamp())
    reset_str = reset_dt.strftime("%H:%M")

    rt_db = db_path or _resolve_analytics_runtime_db_path(live_env)
    used = 0
    try:
        from hakimi.store import tokens as _rt_tokens

        used = int(
            _rt_tokens.get_daily_source_tokens(
                ("memory_extract", "memory_sleep"),
                day_key=today_key,
                db_path=rt_db,
            )
            or 0
        )
    except Exception:
        used = 0

    meta_exhausted = False
    meta_budget = 0
    try:
        from hakimi.store import runtime_db as _rt_db

        raw_meta = _rt_db.get_meta("memory_budget_exhausted", db_path=rt_db)
        if raw_meta:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict) and str(parsed.get("day") or "") == today_key:
                meta_exhausted = True
                meta_budget = int(parsed.get("budget") or 0)
                used = max(used, int(parsed.get("used_today") or 0))
    except Exception:
        meta_exhausted = False
        meta_budget = 0

    enabled = budget > 0
    # Only honor meta_exhausted if the user hasn't subsequently raised budget above both used and meta_budget
    meta_still_exhausted = bool(meta_exhausted and (meta_budget <= 0 or meta_budget >= budget))
    exhausted = bool(enabled and (used >= budget or meta_still_exhausted))
    remaining = max(0, budget - used) if enabled else None
    banner_text = f"今日记忆预算已用完，将在 {reset_str} 重置" if exhausted else ""

    return {
        "enabled": enabled,
        "budget": budget,
        "used_today": used,
        "remaining": remaining,
        "exhausted": exhausted,
        "reset_ts": reset_ts,
        "reset_time_local": reset_str,
        "banner_text": banner_text,
    }


def get_runtime_status(window_days=7.0):
    """Unified live status for rollover config, sessions runtime, memory budget, observability
    counters, offline alerts, and BOT_AGY_HOME / pin-agy.
    """
    _ = window_days
    env = stores.parse_bot_env()
    prompt_mode = stores._resolve_prompt_mode(env)
    mem_transport = str(env.get("MEMORY_AGY_TRANSPORT") or "acp").strip().lower()
    if mem_transport not in ("print", "acp"):
        mem_transport = "acp"

    # 1. BOT_AGY_HOME & pin-agy
    raw_home = str(env.get("BOT_AGY_HOME") or "").strip()
    valid_home, home_err = bot_env.validate_bot_agy_home(raw_home, project_dir=PROJECT_DIR)
    default_root = os.path.abspath(os.path.expanduser("~/.gemini"))
    explicit_agy = str(env.get("AGY_BIN") or "").strip()
    resolved_agy = bot_env.resolve_agy_bin(explicit=explicit_agy)
    agy_pinned = _is_agy_pinned(explicit_agy, valid_home, resolved_agy=resolved_agy)

    launcher_name = "agy-pinned.cmd" if os.name == "nt" else "agy-pinned"
    pinned_launcher_path = os.path.join(valid_home, "bin", launcher_name) if valid_home else ""
    pinned_launcher_exists = bool(pinned_launcher_path and os.path.isfile(pinned_launcher_path))

    home_dir_exists = bool(valid_home and os.path.isdir(valid_home))
    settings_path = os.path.join(valid_home, "antigravity-cli", "settings.json") if valid_home else ""
    settings_exists = bool(settings_path and os.path.isfile(settings_path))

    restore_preview = []
    restore_error = ""
    if valid_home and home_dir_exists and agy_home is not None:
        try:
            alias_path = agy_session_alias.get_alias_file() if agy_session_alias is not None else ""
            refs = agy_home.referenced_session_ids(SESSIONS_DIR, alias_file=alias_path)
            restore_preview = agy_home.plan_restore(valid_home, default_root, refs)[:50]
        except Exception as exc:
            restore_error = str(exc)

    agy_home_info = {
        "enabled": bool(raw_home and valid_home and not home_err),
        "configured": bool(raw_home),
        "raw_value": raw_home,
        "display_path": _friendly_path(valid_home) if valid_home else raw_home,
        "valid": bool(not home_err),
        "error": str(home_err or ""),
        "dir_exists": home_dir_exists,
        "settings_exists": settings_exists,
        "bot_conv_count": _count_conv_dbs(valid_home) if home_dir_exists else 0,
        "default_conv_count": _count_conv_dbs(default_root),
        "agy_bin_display": _friendly_path(resolved_agy),
        "agy_bin_explicit": bool(explicit_agy),
        "agy_pinned": agy_pinned,
        "pinned_launcher_exists": pinned_launcher_exists,
        "pinned_launcher_display": _friendly_path(pinned_launcher_path) if pinned_launcher_path else "",
        "restore_preview": restore_preview,
        "restore_preview_count": len(restore_preview),
        "restore_error": restore_error,
    }

    # 2. Real rollover config, sessions runtime, observability counters & offline alert from core / runtime.db
    core_ok, core_live = control_client.get_status(env)
    core_live = core_live if isinstance(core_live, dict) else {}

    fallback_rollover = {
        "rollover_turns": _env_int(env, "ROLLOVER_TURNS", 30, minimum=1),
        "rollover_ctx": _env_int(env, "ROLLOVER_CTX", 40000, minimum=0),
        "rollover_force_turns": _env_int(env, "ROLLOVER_FORCE_TURNS", 40, minimum=1),
        "rollover_force_ctx": _env_int(env, "ROLLOVER_FORCE_CTX", 55000, minimum=0),
        "rollover_idle_secs": _env_int(env, "ROLLOVER_IDLE_SECS", 3600, minimum=0),
        "rollover_summary_max_chars": _env_int(env, "ROLLOVER_SUMMARY_MAX_CHARS", 1000, minimum=100),
    }
    if core_ok and isinstance(core_live.get("rollover_config"), dict):
        rc = core_live["rollover_config"]
        rollover_cfg = {
            k: int(rc.get(k, fallback_rollover[k])) for k in fallback_rollover
        }
    else:
        rollover_cfg = fallback_rollover

    rt_db = _resolve_analytics_runtime_db_path(env)
    if core_ok and isinstance(core_live.get("sessions_runtime"), list):
        sessions_runtime = list(core_live["sessions_runtime"])
    else:
        sessions_runtime = []
        try:
            from hakimi.store import sessions as _rt_sess

            raw_sessions = _rt_sess.list_sessions(limit=50, db_path=rt_db)
            r_turns = int(rollover_cfg["rollover_turns"] or 30)
            r_ctx = int(rollover_cfg["rollover_ctx"] or 40000)
            for s in raw_sessions or []:
                turns = int(s.get("turns_since_rollover") or 0)
                pend_sum = str(s.get("pending_summary") or "")
                ctx_used = int(s.get("context_used") or 0)
                sessions_runtime.append({
                    "chat_key": str(s.get("chat_key") or ""),
                    "active_agy_sid": str(s.get("active_agy_sid") or ""),
                    "turns_since_rollover": turns,
                    "turns_remaining": max(0, r_turns - turns),
                    "context_used": ctx_used,
                    "context_pct": round((ctx_used * 100.0 / r_ctx), 1) if r_ctx > 0 else 0.0,
                    "rollover_due": bool(s.get("rollover_due")),
                    "session_generation": int(s.get("session_generation") or 1),
                    "pending_summary_chars": len(pend_sum),
                    "summary_cutoff_ts": int(s.get("summary_cutoff_ts") or 0),
                    "last_active_ts": int(s.get("last_active_ts") or 0),
                    "updated_at": int(s.get("updated_at") or 0),
                })
        except Exception:
            sessions_runtime = []

    if core_ok and isinstance(core_live.get("event_counters_today"), dict):
        event_counters_today = dict(core_live["event_counters_today"])
    else:
        event_counters_today = _read_event_counters_today(env, db_path=rt_db)

    offline_alert = bool(core_live.get("offline_alert")) if core_ok else False
    offline_since = int(core_live.get("offline_since") or 0) if core_ok else 0
    offline_reason = str(core_live.get("offline_reason") or "") if core_ok else ""
    memory_budget = get_memory_budget_status(env, db_path=rt_db)

    router_url = str(env.get("BOT_ROUTER_URL") or "").strip()
    router_model = str(env.get("BOT_ROUTER_MODEL") or "").strip()

    return {
        "timestamp": _now_iso(),
        "core_online": bool(core_ok),
        "prompt_mode": prompt_mode,
        "memory_agy_transport": mem_transport,
        "memory_model": str(env.get("MEMORY_MODEL") or "gemini-4-neon"),
        "router_configured": bool(router_url and router_model),
        "router_model": router_model,
        "rollover": rollover_cfg,
        "sessions_runtime": sessions_runtime,
        "memory_budget": memory_budget,
        "event_counters_today": event_counters_today,
        "offline_alert": offline_alert,
        "offline_since": offline_since,
        "offline_reason": offline_reason,
        "agy_home": agy_home_info,
    }


def run_doctor_checks(force=False):
    """Structured 9-item environment & runtime diagnostics mirroring bot_runner.py doctor."""
    now_mono = time.monotonic()
    with _doctor_cache_lock:
        if (
            not force
            and _doctor_cache["data"] is not None
            and (now_mono - _doctor_cache["ts"]) < _DOCTOR_CACHE_TTL
        ):
            return copy.deepcopy(_doctor_cache["data"])

    env_cfg = stores.parse_bot_env()
    sub_env = bot_env.build_subprocess_env()
    py_bin = bot_env.resolve_python_bin(PROJECT_DIR)
    venv_dir = os.path.join(PROJECT_DIR, ".venv")
    venv_active = os.path.normcase(os.path.abspath(py_bin)).startswith(
        os.path.normcase(os.path.abspath(venv_dir))
    )

    checks = []
    next_steps = []
    core_ok = True

    def _add(cid, idx, title, status, detail, action_route="", action_tab="", action_label=""):
        checks.append({
            "id": cid,
            "index": idx,
            "title": title,
            "status": status,  # ok | warn | fail | info
            "detail": detail,
            "action_route": action_route,
            "action_tab": action_tab,
            "action_label": action_label,
        })

    # 1. OS & Python
    os_name = f"{platform.system()} {platform.release()} ({platform.machine()})"
    py_ver_str = platform.python_version()
    py_ok = sys.version_info[:2] >= (3, 9)
    if bot_runner is not None and hasattr(bot_runner, "_probe_python_version"):
        try:
            ver_tup, ver_s = bot_runner._probe_python_version(py_bin, sub_env)
            if ver_s:
                py_ver_str = ver_s
            if ver_tup is not None:
                py_ok = ver_tup[:2] >= (3, 9)
        except Exception:
            pass
    venv_note = "已启用项目 .venv" if venv_active else ("存在 .venv 但当前未激活" if os.path.isdir(venv_dir) else "使用系统 Python")
    _add("python", 1, "系统与 Python", "ok" if py_ok else "fail", f"{os_name} · Python {py_ver_str} · {venv_note}")
    if not py_ok:
        core_ok = False
        next_steps.append("请安装 Python 3.9 及以上版本后重试。")

    # 2. Pillow
    pil_ok, pil_ver = False, ""
    if bot_runner is not None and hasattr(bot_runner, "_check_pillow"):
        try:
            pil_ok, pil_ver = bot_runner._check_pillow(py_bin, sub_env)
        except Exception:
            pil_ok = False
    else:
        try:
            import PIL  # noqa: F401
            pil_ok = True
            pil_ver = getattr(PIL, "__version__", "")
        except Exception:
            pil_ok = False
    if pil_ok:
        _add("pillow", 2, "可选依赖 Pillow", "ok", f"已安装 (v{pil_ver})，支持 GIF 动图表情包抽帧与 dHash 去重")
    else:
        _add("pillow", 2, "可选依赖 Pillow", "warn", "未安装（不影响文字聊天，但无法识别 GIF 动图表情包）")
        next_steps.append("如需识别 GIF 动图表情包，请安装 Pillow>=10.4,<12。")

    # 3. ACP CLI (WorkBuddy/CodeBuddy or Antigravity agy)
    is_cb = bot_env.is_codebuddy_backend(env=env_cfg)
    explicit_agy = (
        str(env_cfg.get("CODEBUDDY_BIN") or env_cfg.get("WORKBUDDY_BIN") or env_cfg.get("AGY_BIN") or "").strip()
        if is_cb
        else str(env_cfg.get("AGY_BIN") or "").strip()
    )
    agy_bin = (
        bot_env.resolve_codebuddy_bin(explicit=explicit_agy)
        if is_cb
        else bot_env.resolve_agy_bin(explicit=explicit_agy)
    )
    agy_found = bool(agy_bin and os.path.isfile(agy_bin) and os.access(agy_bin, os.X_OK))
    if not agy_found:
        w = shutil.which(agy_bin, path=sub_env.get("PATH", ""))
        if w and os.path.isfile(w) and os.access(w, os.X_OK):
            agy_bin = w
            agy_found = True
    bot_home_valid, _ = bot_env.validate_bot_agy_home(env_cfg.get("BOT_AGY_HOME", ""), project_dir=PROJECT_DIR)
    cli_title = "WorkBuddy / CodeBuddy CLI (codebuddy)" if is_cb else "Antigravity CLI (agy)"
    if agy_found:
        ver_note = "可执行"
        if bot_runner is not None and hasattr(bot_runner, "_probe_version"):
            try:
                from hakimi.infra import proc as _hproc
                vok, vs = bot_runner._probe_version(_hproc.wrap_windows_batch_cmd([agy_bin, "--version"]), env=sub_env, timeout=6.0)
                if vok and vs:
                    ver_note = vs
            except Exception:
                pass
        pin_note = "" if is_cb else ("（已固定版本）" if _is_agy_pinned(explicit_agy, bot_home_valid, resolved_agy=agy_bin) else "")
        _add(
            "agy",
            3,
            cli_title,
            "ok",
            f"{_friendly_path(agy_bin)} ({ver_note}){pin_note}",
            action_route="runtime",
            action_tab="agy_home",
            action_label="运行配置" if is_cb else "锁版管理",
        )
    else:
        core_ok = False
        _add("agy", 3, cli_title, "fail", f"未找到可执行文件（当前解析：{_friendly_path(agy_bin)}）")
        if is_cb:
            next_steps.append("请先安装 CodeBuddy Code CLI（npm i -g @tencent-ai/codebuddy-code）并登录，再检查 bot.env 中的 CODEBUDDY_BIN。")
        else:
            next_steps.append("请先安装 Antigravity CLI (agy) 并登录，再检查 bot.env 中的 AGY_BIN。")

    # 4. Native runtime storage
    rt_db_path = _resolve_analytics_runtime_db_path(env_cfg)
    try:
        mem_db_path = stores._get_memory_db_path()
    except Exception:
        mem_db_path = os.path.join(DATA_DIR, "memory.db")

    def _probe_sqlite_accessible(db_path):
        p = str(db_path or "").strip()
        if not p:
            return False, "路径未配置"
        if os.path.isfile(p):
            try:
                c = sqlite3.connect(f"file:{urllib.parse.quote(p)}?mode=ro", uri=True, timeout=2.0)
                try:
                    c.execute("SELECT 1").fetchone()
                finally:
                    c.close()
                return True, "正常"
            except Exception as exc:
                return False, f"不可读 ({type(exc).__name__})"
        parent = os.path.dirname(os.path.abspath(p))
        if parent and os.path.isdir(parent) and os.access(parent, os.W_OK):
            return True, "待初始化（目录可写）"
        return False, "父目录不可写"

    rt_ok, rt_note = _probe_sqlite_accessible(rt_db_path)
    mem_ok, mem_note = _probe_sqlite_accessible(mem_db_path)
    db_ok = rt_ok and mem_ok
    if not db_ok:
        core_ok = False
        next_steps.append("请检查 data/runtime.db 与 data/memory.db 文件权限与完整性。")
    _add(
        "native_storage",
        4,
        "Native 引擎与数据库",
        "ok" if db_ok else "fail",
        f"Native 模式（无需 cc-connect）· runtime.db:{rt_note} · memory.db:{mem_note}",
    )

    # 5. bot.env validation
    bot_qq_id = str(env_cfg.get("BOT_QQ_ID") or "").strip()
    admin_ids_raw = str(env_cfg.get("ADMIN_QQ_IDS") or "").strip()
    env_problems = []
    if not bot_qq_id:
        env_problems.append("bot.env 里 BOT_QQ_ID 为空")
    if not admin_ids_raw:
        env_problems.append("bot.env 里 ADMIN_QQ_IDS 为空")
    if not env_problems:
        _add("config", 5, "配置文件校验", "ok", "bot.env 关键字段校验通过（Native 模式不依赖 config.toml）")
    else:
        core_ok = False
        _add(
            "config",
            5,
            "配置文件校验",
            "fail",
            "；".join(env_problems),
            action_route="settings",
            action_tab="system",
            action_label="前往修复",
        )
        next_steps.append("前往「行为配置 → 基础与连接」填写 BOT_QQ_ID 与 ADMIN_QQ_IDS。")

    # 6. Persona & chat-sandbox sync
    psync = stores.get_persona_sync_status()
    if not psync.get("gemini_exists"):
        _add("sandbox", 6, "人设与沙盒同步", "warn", "缺少 workspace/GEMINI.md", action_route="persona", action_label="前往人设")
    elif psync.get("in_sync") and psync.get("sandbox_clean") and psync.get("lean_agent_in_sync"):
        _add(
            "sandbox",
            6,
            "人设与沙盒同步",
            "ok",
            f"GEMINI.md 与 hajimi-chat.md 已同步（模式：{psync.get('prompt_mode', 'lean')}），沙盒洁净",
        )
    else:
        issues = []
        if not psync.get("in_sync"):
            issues.append("GEMINI.md 未同步")
        if not psync.get("lean_agent_in_sync"):
            issues.append("hajimi-chat.md 未同步")
        if not psync.get("sandbox_clean"):
            issues.append(f"存在多余文件：{', '.join((psync.get('sandbox_extra_files') or [])[:3])}")
        _add(
            "sandbox",
            6,
            "人设与沙盒同步",
            "warn",
            "；".join(issues),
            action_route="persona",
            action_tab="compiled",
            action_label="检查编译",
        )
        next_steps.append("点击「同步沙盒」重新编译 chat-sandbox/GEMINI.md 与 hajimi-chat.md。")

    # 7. Docker & NapCat
    docker_info = get_napcat_docker_status()
    http_url = (env_cfg.get("NAPCAT_HTTP_URL") or "http://127.0.0.1:3000").strip()
    http_port = _extract_url_port(http_url, 3000)
    webui_meta = stores.get_napcat_webui_meta()
    h_ok = _probe_http_reachable(http_url, timeout=0.6)
    u_ok = _probe_http_reachable(webui_meta["url"], timeout=0.6) if not webui_meta.get("disabled") else False
    nc_status = napcat_get_status()
    nc_online = bool(nc_status.get("ok") and nc_status.get("online"))
    docker_desc = (
        f"Docker 容器 napcat ({docker_info.get('status') or 'unknown'})"
        if docker_info.get("available")
        else "原生模式 / 未检测 Docker"
    )
    napcat_detail = f"{docker_desc} · QQ {'在线' if nc_online else '未登录/离线'} · HTTP({http_port}):{'通' if h_ok else '断'} · WebUI({webui_meta['port']}):{'通' if u_ok else '断'}"
    _add(
        "napcat",
        7,
        "Docker 与 NapCat",
        "ok" if nc_online else "warn",
        napcat_detail,
        action_route="napcat",
        action_label="QQ 连接",
    )
    if not nc_online:
        next_steps.append("前往「QQ 连接」启动 NapCat 或扫码登录机器人 QQ。")

    # 8. Running native daemons
    procs = inspect_processes(force=force)
    core_api_ok, core_status = control_client.get_status(env_cfg)
    core_proc = procs.get("hakimi_core")
    worker_proc = procs.get("hakimi_worker")
    core_up = bool(core_api_ok or (core_proc is not None and core_proc.get("pid") is not None))
    worker_up = bool(worker_proc is not None and worker_proc.get("pid") is not None)
    ws_conn = bool(core_status.get("napcat_ws_connected")) if (core_api_ok and isinstance(core_status, dict)) else False
    svc_status = "ok" if (core_up and worker_up) else ("warn" if (core_up or worker_up) else "info")
    _add(
        "services",
        8,
        "Native 守护进程状态",
        svc_status,
        f"hakimi-core:{'运行中' if core_up else '未运行'} (Control API:{'正常' if core_api_ok else '离线'}) · "
        f"hakimi-worker:{'运行中' if worker_up else '未运行'} · NapCat WS:{'已连' if ws_conn else '未连'}",
        action_route="overview",
        action_label="运行总览",
    )
    if core_ok and not (core_up and worker_up):
        next_steps.append("可在「运行总览」点击「启动机器人」拉起 hakimi-core 与 hakimi-worker 服务。")

    # 9. BOT_AGY_HOME (or WorkBuddy/CodeBuddy backend note)
    if is_cb:
        _add(
            "bot_agy_home",
            9,
            "ACP 后端模式",
            "ok",
            "WorkBuddy / CodeBuddy Code (codebuddy --acp)，无需 BOT_AGY_HOME 隔离目录",
            action_route="runtime",
            action_tab="agy_home",
            action_label="运行状态",
        )
    else:
        raw_home = str(env_cfg.get("BOT_AGY_HOME") or "").strip()
        if bot_runner is not None and hasattr(bot_runner, "_check_bot_agy_home"):
            try:
                tag, detail, step = bot_runner._check_bot_agy_home(raw_home, project_dir=PROJECT_DIR)
                st_map = {"OK": "ok", "WARN": "warn", "FAIL": "fail", "INFO": "info"}
                st_val = st_map.get(str(tag).upper(), "info")
                if st_val == "fail":
                    core_ok = False
                if step:
                    next_steps.append(step)
                home_dir = os.path.expanduser("~")
                friendly_detail = detail
                if home_dir and home_dir != "~" and home_dir in friendly_detail:
                    friendly_detail = friendly_detail.replace(home_dir, "~")
                _add(
                    "bot_agy_home",
                    9,
                    "机器人专用 agy 目录",
                    st_val,
                    friendly_detail,
                    action_route="runtime",
                    action_tab="agy_home",
                    action_label="管理目录",
                )
            except Exception:
                _add("bot_agy_home", 9, "机器人专用 agy 目录", "info", "未启用（沿用默认 ~/.gemini）")
        else:
            _add("bot_agy_home", 9, "机器人专用 agy 目录", "info", "未启用（沿用默认 ~/.gemini）")

    result = {
        "ok": core_ok,
        "engine": "native",
        "checked_at": _now_iso(),
        "pass_count": sum(1 for c in checks if c["status"] == "ok"),
        "warn_count": sum(1 for c in checks if c["status"] == "warn"),
        "fail_count": sum(1 for c in checks if c["status"] == "fail"),
        "total_count": len(checks),
        "checks": checks,
        "next_steps": next_steps,
    }
    with _doctor_cache_lock:
        _doctor_cache["ts"] = time.monotonic()
        _doctor_cache["data"] = copy.deepcopy(result)
    return result


def _require_bot_agy_home(missing_msg):
    env = stores.parse_bot_env()
    raw_home = str(env.get("BOT_AGY_HOME") or "").strip()
    valid_home, home_err = bot_env.validate_bot_agy_home(raw_home, project_dir=PROJECT_DIR)
    if home_err:
        raise ServiceError(f"BOT_AGY_HOME 配置无效：{home_err}", status_code=400)
    if not valid_home:
        raise ServiceError(missing_msg, status_code=400)
    return valid_home


def ensure_bot_agy_home():
    """Initialize BOT_AGY_HOME directory and seed settings.json if absent."""
    if agy_home is None:
        raise ServiceError("缺少 agy_home 模块", status_code=500)
    valid_home = _require_bot_agy_home(
        "尚未配置 BOT_AGY_HOME，请先在「行为配置 → 精简架构与隔离」中设置独立目录（如 ~/.gemini-hajimi）"
    )
    res = agy_home.ensure_home(valid_home)
    invalidate_overview_cache()
    with _doctor_cache_lock:
        _doctor_cache["ts"] = 0.0
    if not res.get("ok"):
        raise ServiceError(f"初始化独立目录失败：{res.get('error') or '未知错误'}", status_code=500)
    settings_state = res.get("settings") or ""
    msg_map = {
        "copied": "已初始化独立目录并从 ~/.gemini 复制 settings.json",
        "kept": "独立目录已就绪（保留现有 settings.json）",
        "source_missing": "已创建独立目录（~/.gemini/antigravity-cli/settings.json 尚未存在）",
    }
    return {
        "ok": True,
        "display_path": _friendly_path(valid_home),
        "settings": settings_state,
        "message": msg_map.get(settings_state, "独立目录已就绪"),
    }


def pin_agy_binary():
    """Run `bot_runner.py pin-agy` to copy verified agy into BOT_AGY_HOME/bin/ without modifying bot.env."""
    if not _control_lock.acquire(timeout=5.0):
        raise ServiceError("另一项服务操作正在执行中，请稍候再试", status_code=409)
    try:
        _require_bot_agy_home("请先配置 BOT_AGY_HOME（如 ~/.gemini-hajimi）后再固定 agy 版本")
        rc, output = _run_bot_runner("pin-agy", timeout=45.0)
        with _doctor_cache_lock:
            _doctor_cache["ts"] = 0.0
        suggested_line = next(
            (s for line in (output or "").splitlines() if (s := line.strip()).startswith("AGY_BIN=")),
            "",
        )
        if rc != 0:
            raise ServiceError(output or f"固定 agy 版本失败（退出码 {rc}）", status_code=400)
        return {
            "ok": True,
            "returncode": rc,
            "output": stores.redact_log_secrets(output),
            "suggested_env_line": suggested_line,
            "message": "已将当前 agy 固定到独立目录（未自动修改 bot.env，请按提示更新 AGY_BIN 并重启）",
        }
    finally:
        _control_lock.release()


def _load_prompt_audit_module():
    tools_dir = os.path.join(PROJECT_DIR, "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import prompt_audit  # noqa: E402
    return prompt_audit


def get_prompt_audit(root_choice="auto", conv_id="", days=7):
    """Read-only Prompt Diet request breakdown powered by tools/prompt_audit.py."""
    try:
        pa = _load_prompt_audit_module()
    except Exception as exc:
        return {
            "available": False,
            "error": f"无法加载 prompt_audit 工具：{type(exc).__name__}",
            "roots_available": [],
            "conversations": [],
        }

    env = stores.parse_bot_env()
    raw_home = str(env.get("BOT_AGY_HOME") or "").strip()
    valid_home, home_err = bot_env.validate_bot_agy_home(raw_home, project_dir=PROJECT_DIR)
    bot_conv_dir = (
        os.path.join(valid_home, "antigravity-cli", "conversations")
        if (valid_home and not home_err)
        else ""
    )
    default_conv_dir = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli", "conversations")

    roots = {}
    if bot_conv_dir and os.path.isdir(bot_conv_dir):
        roots["bot"] = {"id": "bot", "label": f"机器人专用 ({_friendly_path(valid_home)})", "dir": bot_conv_dir}
    if os.path.isdir(default_conv_dir):
        roots["default"] = {"id": "default", "label": "默认目录 (~/.gemini)", "dir": default_conv_dir}

    choice = str(root_choice or "auto").strip().lower()
    if choice in roots:
        active_root = choice
    elif "bot" in roots and _count_conv_dbs(valid_home) > 0:
        active_root = "bot"
    elif "default" in roots:
        active_root = "default"
    elif "bot" in roots:
        active_root = "bot"
    else:
        return {
            "available": False,
            "error": "未找到本地 agy 会话数据库目录",
            "roots_available": [],
            "conversations": [],
        }

    conv_dir = roots[active_root]["dir"]
    db_files = pa.recent_dbs(limit=25, directory=conv_dir)
    qq_convs = []
    conv_path_by_id = {}
    for dbp in db_files:
        try:
            info = pa.describe_conversation(dbp)
        except Exception:
            continue
        if not info.get("qq"):
            continue
        cid = str(info.get("id") or "")
        if not cid:
            continue
        conv_path_by_id[cid] = dbp
        qq_convs.append({
            "id": cid,
            "chat": str(info.get("chat") or ""),
            "user_turns": int(info.get("user_turns") or 0),
            "mtime": float(info.get("mtime") or 0.0),
            "mtime_iso": _ts_to_iso(info.get("mtime")),
        })

    if not qq_convs:
        return {
            "available": True,
            "root": active_root,
            "roots_available": [{"id": r["id"], "label": r["label"]} for r in roots.values()],
            "conversations": [],
            "selected_conv": None,
            "request": None,
            "turn_shares": {"turns": 0, "total_chars": 0, "avg_chars": 0, "sections": []},
        }

    req_cid = str(conv_id or "").strip()
    if req_cid and req_cid in conv_path_by_id:
        selected_id = req_cid
    elif req_cid and _PROMPT_AUDIT_UUID_RE.match(req_cid):
        cand_path = os.path.join(conv_dir, f"{req_cid}.db")
        if os.path.isfile(cand_path) and stores._is_confined(cand_path, conv_dir):
            selected_id = req_cid
            conv_path_by_id[req_cid] = cand_path
        else:
            selected_id = qq_convs[0]["id"]
    else:
        selected_id = qq_convs[0]["id"]

    selected_path = conv_path_by_id[selected_id]
    try:
        audit_res = pa.audit_conversation(selected_path)
    except Exception as exc:
        return {
            "available": False,
            "root": active_root,
            "roots_available": [{"id": r["id"], "label": r["label"]} for r in roots.values()],
            "error": f"解析会话数据库失败：{type(exc).__name__}",
            "conversations": qq_convs,
        }

    req_obj = audit_res.get("request")
    req_safe = None
    if isinstance(req_obj, dict):
        sections = sorted(
            req_obj.get("sections") or [],
            key=lambda s: int(s.get("tokens") or 0),
            reverse=True,
        )
        tools_list = sorted(
            req_obj.get("tools") or [],
            key=lambda t: int(t.get("tokens") or 0),
            reverse=True,
        )
        section_tags = {str(s.get("tag") or "") for s in sections}
        is_custom_agent = bool(sections and "identity" not in section_tags)
        req_safe = {
            "blob_bytes": int(req_obj.get("blob_bytes") or 0),
            "system_prompt_chars": int(req_obj.get("system_prompt_chars") or 0),
            "system_prompt_tokens": int(req_obj.get("system_prompt_tokens") or 0),
            "untagged_chars": int(req_obj.get("untagged_chars") or 0),
            "sections": sections,
            "tool_count": len(tools_list),
            "tool_tokens": int(req_obj.get("tool_tokens") or 0),
            "tools": tools_list,
            "total_prefix_tokens": int(req_obj.get("system_prompt_tokens") or 0) + int(req_obj.get("tool_tokens") or 0),
            "has_mcp": bool((req_obj.get("mcp_servers_text") or "").strip()),
            "rule_basenames": [os.path.basename(str(p)) for p in (req_obj.get("rule_files") or [])],
            "user_requests": int(req_obj.get("user_requests") or 0),
            "is_custom_agent": is_custom_agent,
        }

    # Aggregate recent turn injected section shares
    try:
        win_days = max(1, min(90, int(days or 7)))
    except (TypeError, ValueError):
        win_days = 7
    cutoff = time.time() - win_days * 86400.0
    turn_texts = []
    for item in qq_convs[:15]:
        if item["mtime"] < cutoff:
            continue
        p_db = conv_path_by_id.get(item["id"])
        if not p_db:
            continue
        try:
            turn_texts.extend(pa.user_turns(p_db)[-20:])
        except Exception:
            continue
    turn_shares = pa.section_shares(turn_texts[-120:]) if turn_texts else {
        "turns": 0, "total_chars": 0, "avg_chars": 0, "sections": []
    }

    selected_meta = next((c for c in qq_convs if c["id"] == selected_id), {
        "id": selected_id, "chat": "", "user_turns": int(audit_res.get("user_turns") or 0), "mtime_iso": ""
    })

    return {
        "available": True,
        "root": active_root,
        "roots_available": [{"id": r["id"], "label": r["label"]} for r in roots.values()],
        "conversations": qq_convs[:15],
        "selected_conv": selected_meta,
        "days": win_days,
        "request": req_safe,
        "turn_shares": turn_shares,
    }

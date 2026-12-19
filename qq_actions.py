"""QQ OneBot v11 action directives, NapCat HTTP executor, and outbound CQ/segment guard.

Works together with ``bot_permissions.py`` to provide defense-in-depth:
1. ``build_action_prompt_block(...)`` tells the model ONLY the QQ actions currently
   permitted for this turn (actor role + group override) and their exact syntax.
2. ``process_model_output(...)`` parses ``[[QQ:...]]`` directives from the model's
   reply, enforces permissions, limits, target isolation, SSRF/path safety, and
   executes side-effect actions via NapCat HTTP API while converting approved
   inline directives (``reply`` / ``at``) into clean CQ tokens.
3. ``filter_outbound_onebot_send(...)`` runs inside ``onebot-ws-guard.py`` as a
   hard gateway barrier on EVERY outbound ``send_*_msg`` request, blocking any
   unauthorized ``at`` / ``at_all`` / ``reply`` / ``image`` / injected CQ codes
   and converting validated CQ tokens into canonical OneBot v11 segment arrays.
"""

import base64
from collections.abc import Mapping
import os
import posixpath
import re
import secrets
import stat
import struct
import sys
import threading
import time
import urllib.parse

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import bot_env  # noqa: E402,F401
from bot_core import safe_primitives as _safe_primitives  # noqa: E402
from bot_core import text_sanitize as _text_sanitize  # noqa: E402
import bot_permissions  # noqa: E402
import onebot_common  # noqa: E402

try:
    import bot_plugins  # noqa: E402
except Exception:
    bot_plugins = None

try:
    import group_requests  # noqa: E402
except Exception:
    group_requests = None

try:
    import sticker_library  # noqa: E402
except Exception:
    sticker_library = None


def _plugin_enabled(plugin_id, default=True):
    try:
        from hakimi.infra import plugins as _h_plugins
        return bool(_h_plugins.is_enabled(plugin_id))
    except Exception:
        pass
    if bot_plugins is None:
        return default
    try:
        with bot_plugins.host_custom_plugins_disabled():
            return bool(bot_plugins.is_enabled(plugin_id))
    except Exception:
        return default


def _plugin_setting(plugin_id, key, default=None):
    try:
        from hakimi.infra import plugins as _h_plugins
        return _h_plugins.get_setting(plugin_id, key, default)
    except Exception:
        pass
    if bot_plugins is None:
        return default
    try:
        with bot_plugins.host_custom_plugins_disabled():
            return bot_plugins.get_setting(plugin_id, key, default)
    except Exception:
        return default

MAX_IMAGE_BYTES = _safe_primitives.env_int("MAX_RAW_IMAGE_BYTES", 12 * 1024 * 1024, min_val=1024)
ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
MAX_AUDIO_BYTES = _safe_primitives.env_int(
    "MAX_RAW_AUDIO_BYTES", 16 * 1024 * 1024, min_val=1024, max_val=64 * 1024 * 1024
)
ALLOWED_AUDIO_EXTS = {".mp3", ".wav"}

# Matches [[QQ:action key=value key2="quoted value"]] (single source of truth shared with sanitize.py -> O(N), zero ReDoS)
DIRECTIVE_RE = _text_sanitize.QQ_DIRECTIVE_RE
ARG_TOKEN_RE = onebot_common.ARG_TOKEN_RE
# Neutralize user-typed [[QQ:...]] in inbound prompt/history
INBOUND_DIRECTIVE_RE = re.compile(r"\[\[\s*(?=QQ\s*:)", re.IGNORECASE)
# Raw CQ code pattern (OneBot v11 forbids unescaped '[' inside params -> [^\[\]]* is O(N), zero ReDoS)
CQ_CODE_RE = re.compile(r"\[CQ:([a-zA-Z0-9_]+)(?:,([^\[\]]*))?\]")

_QQ_NUM_RE = re.compile(r"^[0-9]{5,15}$")
_MSG_ID_RE = re.compile(r"^-?[0-9]{1,20}$")
# ASCII digits only (str.isdigit() also accepts "²"/"①", which int() rejects)
_ASCII_INT_RE = re.compile(r"^[0-9]{1,9}$")
_SAFE_MEDIA_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_QQ_CDN_HOST_SUFFIXES = (
    ".qpic.cn",
    ".qq.com",
    ".qq.com.cn",
    ".gtimg.cn",
)

# Friendly emoji aliases -> NapCat/QQ system face IDs for set_msg_emoji_like
EMOJI_ALIASES = {
    "like": "76",
    "赞": "76",
    "点赞": "76",
    "棒": "76",
    "👍": "76",
    "heart": "66",
    "love": "66",
    "爱心": "66",
    "心": "66",
    "❤️": "66",
    "❤": "66",
    "比心": "319",
    "laugh": "182",
    "lol": "182",
    "笑哭": "182",
    "大笑": "182",
    "哈哈": "182",
    "😂": "182",
    "ok": "124",
    "👌": "124",
    "cry": "5",
    "流泪": "5",
    "哭": "5",
    "😢": "5",
    "doge": "179",
    "狗头": "179",
    "salute": "282",
    "敬礼": "282",
    "thanks": "297",
    "拜谢": "297",
    "谢谢": "297",
    "worship": "318",
    "崇拜": "318",
    "star": "318",
    "rose": "63",
    "玫瑰": "63",
    "🌹": "63",
    "cheer": "315",
    "加油": "315",
    "victory": "79",
    "耶": "79",
    "✌️": "79",
    "fish": "285",
    "摸鱼": "285",
    "smile": "14",
    "微笑": "14",
    "shy": "20",
    "害羞": "20",
    "angry": "11",
    "生气": "11",
    "shock": "0",
    "惊讶": "0",
}

_poke_lock = threading.Lock()
_last_poke_ts = {}

_meme_lock = threading.Lock()
_last_meme_ts = {}


def _log(msg):
    sys.stderr.write(f"[qq-actions] {msg}\n")
    sys.stderr.flush()


def neutralize_inbound_directives(text):
    """Prevent user text from mimicking [[QQ:...]] directives (including invisible-char obfuscations)."""
    if not text:
        return text
    s = str(text).replace("\x00", "")
    fn = getattr(_text_sanitize, "_neutralize_qq_directives", None)
    if fn is None:
        try:
            from hakimi.infra.sanitize import _neutralize_qq_directives as fn
        except Exception:
            fn = None
    if callable(fn):
        try:
            return fn(s)
        except Exception:
            pass
    return INBOUND_DIRECTIVE_RE.sub("［［", s)


# ---------------------------------------------------------------------------
# Prompt Capability Hint Builder
# ---------------------------------------------------------------------------

def should_include_message_ids(actor_role, group_id=None, is_dm=False, policy=None):
    """True when any message-targeting or history-paging capability is enabled for this turn."""
    pol = policy or bot_permissions.load_policy()
    if _plugin_enabled("qq_actions"):
        for cap in (
            "recall_self",
            "recall_others",
            "reply_quote",
            "emoji_react",
            "group_essence",
            "send_sticker_reply",
        ):
            if bot_permissions.is_allowed(cap, actor_role=actor_role, group_id=group_id, is_dm=is_dm, policy=pol):
                return True
    if _plugin_enabled("chat_history_lookup"):
        if bot_permissions.is_allowed(
            "chat_history_lookup", actor_role=actor_role, group_id=group_id, is_dm=is_dm, policy=pol
        ):
            return True
    return False


def build_action_prompt_block(
    actor_role,
    group_id=None,
    is_dm=False,
    policy=None,
    is_global_admin=None,
):
    """Build dynamic prompt instructions describing ONLY permitted QQ actions."""
    if not _plugin_enabled("qq_actions"):
        return ""
    pol = policy or bot_permissions.load_policy()
    limits = bot_permissions.get_limits(pol, group_id=None if is_dm else group_id)

    def _ok(cap):
        return bot_permissions.is_allowed(
            cap,
            actor_role=actor_role,
            group_id=group_id,
            is_dm=is_dm,
            policy=pol,
            is_global_admin=is_global_admin,
        )

    allowed_specs = []
    denied_names = []

    if _ok("recall_self") or _ok("recall_others"):
        if _ok("recall_self") and _ok("recall_others"):
            allowed_specs.append("撤回消息：`[[QQ:recall target=last]]`（撤回自己刚发的一条）或 `[[QQ:recall msg_id=消息ID]]`（可撤回自己或群友消息）")
        elif _ok("recall_self"):
            allowed_specs.append("撤回自己消息：`[[QQ:recall target=last]]` 或 `[[QQ:recall msg_id=自己的消息ID]]`（仅限撤回你自己的消息）")
            denied_names.append("撤回他人消息")
        else:
            allowed_specs.append("撤回他人消息：`[[QQ:recall msg_id=消息ID]]`")
            denied_names.append("撤回自己消息")
    else:
        denied_names.append("撤回消息")

    if not is_dm:
        if _ok("at_member"):
            allowed_specs.append(f"@指定群友：`[[QQ:at qq=QQ号]]`（写在回复正文里对应位置，单条最多 {limits['max_at_per_msg']} 人；平时不必刻意 @，仅在点名提醒或需要明确对象时用）")
        else:
            denied_names.append("@指定群友")

        if _ok("at_all"):
            allowed_specs.append("@全体成员：`[[QQ:at qq=all]]`（仅管理员明确要求时使用）")
        else:
            denied_names.append("@全体成员")

    if _ok("reply_quote"):
        allowed_specs.append("引用回复：`[[QQ:reply msg_id=消息ID]]`（放在回复或某一段的最前面，每段一条；本群任何带编号的消息都能引，包括翻记录翻到的旧消息和群状态里 #编号 的原话，适合翻旧账、接旧梗或指明回哪条）")
    else:
        denied_names.append("引用回复")

    img_modes = []
    if _ok("send_image_url"):
        img_modes.append('网络图片 `[[QQ:image url="公网图片URL"]]`')
    else:
        denied_names.append("发送网络图片")
    if _ok("send_image_local"):
        dirs_hint = "/".join(limits.get("allowed_local_image_dirs") or ["workspace"])
        img_modes.append(f'本地图片 `[[QQ:image file="相对路径"]]`（仅限 {dirs_hint} 目录内真实图片）')
    else:
        denied_names.append("发送本地图片")
    if _ok("send_sticker_reply"):
        img_modes.append("转发当前聊天里的表情包/图片 `[[QQ:sticker msg_id=消息ID]]`")
    else:
        denied_names.append("发表情包/跟图")
    if img_modes:
        allowed_specs.append(f"发图（每轮最多 {limits['max_images_per_turn']} 张）：" + "；".join(img_modes))

    if _ok("poke"):
        allowed_specs.append("戳一戳：`[[QQ:poke qq=QQ号]]`（轻度互动，勿连续刷屏）")
    else:
        denied_names.append("戳一戳")

    if _ok("emoji_react"):
        allowed_specs.append("贴表情回应：`[[QQ:react msg_id=消息ID emoji=赞/爱心/笑哭/ok/doge/敬礼/拜谢/流泪/比心/加油 或数字ID]]`")
    else:
        denied_names.append("贴表情回应")

    if not is_dm:
        if _ok("group_ban"):
            allowed_specs.append(f"群禁言/解禁：`[[QQ:ban qq=QQ号 duration=秒数]]`（0=解禁，上限 {limits['max_ban_secs']} 秒，严禁禁言管理员）")
        else:
            denied_names.append("禁言")
        if _ok("group_kick"):
            allowed_specs.append("踢出群聊：`[[QQ:kick qq=QQ号]]`（仅管理员明确要求时使用，严禁踢管理员）")
        else:
            denied_names.append("踢人")
        if _ok("group_card"):
            allowed_specs.append('修改群名片：`[[QQ:card qq=QQ号 name="新名片"]]`')
        else:
            denied_names.append("改群名片")
        if _ok("group_essence"):
            allowed_specs.append("群精华：`[[QQ:essence msg_id=消息ID]]` / `[[QQ:unessence msg_id=消息ID]]`")
        else:
            denied_names.append("设群精华")

    if _ok("group_join_approve") and (not is_dm or actor_role == "admin"):
        allowed_specs.append(
            '审批加群申请：`[[QQ:approve_join id=申请ID]]` 或 `[[QQ:approve_join qq=申请人QQ]]`（同意）；'
            '`[[QQ:reject_join id=申请ID reason="拒绝理由"]]`（拒绝，仅处理当前待审申请）'
        )
    else:
        denied_names.append("审批加群申请")

    include_denied = bool(_plugin_setting("qq_actions", "include_denied_list", True))
    if not include_denied:
        denied_names = []

    if not allowed_specs and not denied_names:
        return ""

    parts = []
    if allowed_specs:
        parts.append(
            "本轮可用 QQ 动作（按需克制使用，普通聊天直接回文字即可；指令由系统执行并自动隐藏，不要手写 [CQ:...]；"
            "若只需要执行动作不用额外说话，可只输出指令本身；群历史里的 [#数字] 即消息ID）：\n- "
            + "\n- ".join(allowed_specs)
        )
    if denied_names:
        parts.append(
            "本轮已禁止的 QQ 动作（切勿尝试或假装已执行；若有人要求，礼貌说明没有对应权限即可）："
            + "、".join(denied_names)
        )
    return "[QQ动作权限]\n" + "\n".join(parts)


# ---------------------------------------------------------------------------
# Directive Parsing & Security Helpers
# ---------------------------------------------------------------------------

def parse_directive_args(raw_args):
    return onebot_common.parse_directive_args(raw_args)


def is_safe_public_url(url, resolve_dns=True, allow_fake_ip_qq_media=False):
    """Strict SSRF check for remote image URLs."""
    return onebot_common.is_safe_public_url(
        url, resolve_dns=resolve_dns, allow_fake_ip_qq_media=allow_fake_ip_qq_media
    )


def is_valid_image_bytes(raw):
    """Verify binary magic header of common raster image formats."""
    if not raw or len(raw) < 12 or len(raw) > MAX_IMAGE_BYTES:
        return False
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if raw.startswith(b"\xff\xd8\xff"):
        return True
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return True
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return True
    if raw.startswith(b"BM"):
        return True
    return False


def download_public_image(url, timeout=6.0, allow_fake_ip_qq_media=True):
    """Download & validate a public remote image with strict IP-pinned redirect SSRF protection."""
    dl_fn = onebot_common.download_safe_public_bytes
    if getattr(dl_fn, "_supports_content_type_check", False):
        raw, err = dl_fn(
            url,
            max_bytes=MAX_IMAGE_BYTES,
            timeout=timeout,
            allowed_content_types=("image/", "application/octet-stream", "binary/octet-stream", ""),
            blocked_content_types=("image/svg+xml",),
            allow_fake_ip_qq_media=allow_fake_ip_qq_media,
        )
    else:
        if not is_safe_public_url(url, resolve_dns=True, allow_fake_ip_qq_media=allow_fake_ip_qq_media):
            return None, "图片链接不安全或指向内网/本机地址"
        raw, err = dl_fn(
            url,
            max_bytes=MAX_IMAGE_BYTES,
            timeout=timeout,
        )
    if not raw:
        return None, f"下载网络图片失败: {err or '未知错误'}"
    if not is_valid_image_bytes(raw):
        return None, "下载内容不是有效图片格式"
    return raw, ""


_AUDIO_DATA_URL_RE = re.compile(r"^data:[^,]{0,128};base64,", re.IGNORECASE)
_MP3_BITRATES_V1 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_MP3_BITRATES_V2 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
_MP3_SRATES = {
    3: (44100, 48000, 32000),  # MPEG-1
    2: (22050, 24000, 16000),  # MPEG-2
    0: (11025, 12000, 8000),   # MPEG-2.5
}


def _is_valid_wav_bytes(raw):
    """Validate RIFF/WAVE structure, 2-byte chunk alignment, fmt parameters, and non-empty data chunk."""
    n = len(raw)
    if n < 44 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        return False
    off = 12
    chunks_seen = 0
    saw_fmt = False
    while off + 8 <= n and chunks_seen < 256:
        chunks_seen += 1
        cid = raw[off : off + 4]
        csize = struct.unpack_from("<I", raw, off + 4)[0]
        body_off = off + 8
        if cid == b"fmt ":
            if csize < 16 or body_off + csize > n:
                return False
            fmt_tag, channels, sample_rate = struct.unpack_from("<HHI", raw, body_off)
            if fmt_tag == 0 or not (1 <= channels <= 8) or not (4000 <= sample_rate <= 384000):
                return False
            saw_fmt = True
        elif cid == b"data":
            # Support both standard WAV and streaming TTS WAV (chunk_size=0xFFFFFFFF with actual PCM bytes present)
            return bool(saw_fmt and csize > 0 and body_off < n)
        if body_off + csize > n:
            return False
        next_off = body_off + csize + (csize & 1)
        if next_off <= off:
            return False
        off = next_off
    return False


def _parse_mp3_frame_header(buf, pos):
    """Parse a 4-byte MPEG-1/2/2.5 Layer III frame header; return (version_bits, frame_len) or (None, 0)."""
    if pos + 4 > len(buf):
        return None, 0
    b0, b1, b2 = buf[pos], buf[pos + 1], buf[pos + 2]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return None, 0
    ver = (b1 >> 3) & 0x03
    layer = (b1 >> 1) & 0x03
    if ver == 1 or layer != 1:  # layer == 0b01 strictly enforces Layer III (excludes ADTS AAC 0b00)
        return None, 0
    br_idx = (b2 >> 4) & 0x0F
    sr_idx = (b2 >> 2) & 0x03
    if br_idx == 0 or br_idx == 0x0F or sr_idx == 3:
        return None, 0
    pad = (b2 >> 1) & 0x01
    sr = _MP3_SRATES[ver][sr_idx]
    if ver == 3:
        br = _MP3_BITRATES_V1[br_idx] * 1000
        flen = (144 * br) // sr + pad
    else:
        br = _MP3_BITRATES_V2[br_idx] * 1000
        flen = (72 * br) // sr + pad
    if flen < 24:
        return None, 0
    return ver, flen


def _is_valid_mp3_bytes(raw):
    """Validate MP3 binary structure (optional ID3v2 tags + MPEG-1/2/2.5 Layer III frame sync verification)."""
    n = len(raw)
    if n < 24:
        return False
    pos = 0
    id3_count = 0
    while pos + 10 <= n and raw[pos : pos + 3] == b"ID3":
        id3_count += 1
        if id3_count > 8:
            return False
        if raw[pos + 3] >= 0xFF or raw[pos + 4] >= 0xFF:
            return False
        sz_bytes = raw[pos + 6 : pos + 10]
        if any((b & 0x80) != 0 for b in sz_bytes):
            return False
        tag_sz = (
            ((sz_bytes[0] & 0x7F) << 21)
            | ((sz_bytes[1] & 0x7F) << 14)
            | ((sz_bytes[2] & 0x7F) << 7)
            | (sz_bytes[3] & 0x7F)
        )
        footer_sz = 10 if (raw[pos + 5] & 0x10) else 0
        pos += 10 + tag_sz + footer_sz
    if pos + 4 > n:
        return False
    zero_limit = min(n - 4, pos + 32768)
    while pos < zero_limit and raw[pos] == 0:
        pos += 1
    scan_limit = min(n - 4, pos + 32768)
    cur = pos
    while cur <= scan_limit:
        cand = raw.find(b"\xff", cur, scan_limit + 1)
        if cand == -1:
            break
        ver, flen = _parse_mp3_frame_header(raw, cand)
        if ver is not None:
            next_pos = cand + flen
            if next_pos <= n:
                if next_pos == n:
                    return True
                ver2, _ = _parse_mp3_frame_header(raw, next_pos)
                if ver2 == ver:
                    return True
                tail = raw[next_pos:]
                if tail.startswith((b"TAG", b"ID3", b"APETAGEX", b"LYRICSBEGIN")):
                    return True
                if len(tail) <= 256 and not tail.strip(b"\x00"):
                    return True
        cur = cand + 1
    return False


def detect_audio_format(raw):
    """Return ``'wav'``, ``'mp3'``, or ``''`` after verifying binary headers and ``MAX_AUDIO_BYTES``."""
    if not isinstance(raw, (bytes, bytearray)):
        return ""
    buf = bytes(raw) if isinstance(raw, bytearray) else raw
    if not buf or len(buf) > MAX_AUDIO_BYTES:
        return ""
    if _is_valid_wav_bytes(buf):
        return "wav"
    if _is_valid_mp3_bytes(buf):
        return "mp3"
    return ""


def is_valid_audio_bytes(raw):
    """Return True iff ``raw`` is a valid WAV or MP3 payload within ``MAX_AUDIO_BYTES``."""
    return bool(detect_audio_format(raw))


def decode_audio_b64(raw_b64):
    """Decode base64 (or ``base64://`` / ``data:...;base64,``) into validated MP3/WAV bytes."""
    if not isinstance(raw_b64, str):
        return None, "音频 base64 数据必须是字符串"
    s = raw_b64.strip()
    if not s:
        return None, "音频 base64 数据为空"
    if s.lower().startswith("base64://"):
        s = s[9:].strip()
    else:
        m = _AUDIO_DATA_URL_RE.match(s)
        if m:
            s = s[m.end() :].strip()
    if not s:
        return None, "音频 base64 数据为空"
    max_b64_chars = ((MAX_AUDIO_BYTES + 2) // 3) * 4 + (MAX_AUDIO_BYTES // 16) + 256
    if len(s) > max_b64_chars:
        return None, "音频数据超过体积上限"
    compact = re.sub(r"[ \t\r\n]+", "", s)
    if not compact or (len(compact) % 4) == 1:
        return None, "音频数据不是有效的 base64"
    try:
        raw = base64.b64decode(compact, validate=True)
    except Exception:
        return None, "音频数据不是有效的 base64"
    if not raw:
        return None, "音频数据为空"
    if len(raw) > MAX_AUDIO_BYTES:
        return None, "音频数据超过体积上限"
    if not detect_audio_format(raw):
        return None, "音频内容不是有效的 MP3 或 WAV 格式"
    return raw, ""


def _resolve_confined_local_roots(project_dir, allowed_dirs):
    """Resolve realpath-confined subdirectories inside ``project_dir`` (excluding forbidden dirs)."""
    dirs = allowed_dirs if isinstance(allowed_dirs, list) and allowed_dirs else ["workspace"]
    proj_real = os.path.realpath(project_dir)
    proj_real_nc = os.path.normcase(proj_real)
    forbidden_dirs = getattr(bot_permissions, "_FORBIDDEN_LOCAL_DIRS", frozenset())

    valid_dirs = []
    allowed_roots = []
    for raw_d in dirs:
        ds = str(raw_d or "").strip()
        if not ds or "\x00" in ds or ":" in ds:
            continue
        raw_posix = ds.replace("\\", "/")
        if raw_posix.startswith("/") or raw_posix.startswith("."):
            continue
        raw_parts = [p for p in raw_posix.split("/") if p != ""]
        if not raw_parts or any(p in (".", "..") for p in raw_parts):
            continue
        norm_d = posixpath.normpath(raw_posix).strip("/")
        if not norm_d or norm_d in (".", "..") or norm_d.startswith("/") or norm_d.startswith("."):
            continue
        parts = norm_d.split("/")
        if any(not p or p in (".", "..") for p in parts):
            continue
        if parts[0].lower() in forbidden_dirs:
            continue
        root = os.path.realpath(os.path.join(proj_real, *parts))
        root_nc = os.path.normcase(root)
        try:
            if os.path.commonpath([proj_real_nc, root_nc]) != proj_real_nc:
                continue
        except ValueError:
            continue
        if root_nc == proj_real_nc:
            continue
        rel_after_real = os.path.relpath(root, proj_real).replace("\\", "/")
        top_real = rel_after_real.split("/", 1)[0].lower()
        if not top_real or top_real in (".", "..") or top_real in forbidden_dirs:
            continue
        valid_dirs.append(norm_d)
        allowed_roots.append(root)
    return proj_real, valid_dirs, allowed_roots


def _iter_confined_candidates(raw_str, proj_real, valid_dirs, allowed_roots):
    candidates = []
    if os.path.isabs(raw_str):
        candidates.append(raw_str)
    else:
        norm_rel = raw_str.replace("\\", "/").lstrip("/")
        candidates.append(os.path.join(proj_real, norm_rel))
        for d in valid_dirs:
            candidates.append(os.path.join(proj_real, d, norm_rel))
    for cand in candidates:
        real_cand = os.path.realpath(cand)
        real_cand_nc = os.path.normcase(real_cand)
        for root in allowed_roots:
            root_nc = os.path.normcase(root)
            try:
                if os.path.commonpath([root_nc, real_cand_nc]) == root_nc and real_cand_nc != root_nc:
                    yield real_cand
                    break
            except ValueError:
                continue


def resolve_allowed_local_image(raw_path, project_dir, allowed_dirs):
    """Confine local image path strictly inside configured project subdirectories."""
    s = str(raw_path or "").strip()
    if not s or "\x00" in s:
        return None, "本地图片路径为空或非法"

    proj_real, valid_dirs, allowed_roots = _resolve_confined_local_roots(project_dir, allowed_dirs)
    if not allowed_roots:
        return None, "未配置合法的本地图片允许目录"

    for real_cand in _iter_confined_candidates(s, proj_real, valid_dirs, allowed_roots):
        if not os.path.isfile(real_cand):
            continue
        ext = os.path.splitext(real_cand)[1].lower()
        if ext not in ALLOWED_IMAGE_EXTS:
            return None, f"不支持的本地图片格式: {ext or '未知'}"
        try:
            size = os.path.getsize(real_cand)
            if size <= 0 or size > MAX_IMAGE_BYTES:
                return None, "本地图片为空或超过体积上限"
            with open(real_cand, "rb") as f:
                data = f.read(MAX_IMAGE_BYTES + 1)
            if not is_valid_image_bytes(data):
                return None, "文件内容不是有效图片"
            return data, ""
        except OSError as exc:
            return None, f"读取本地图片失败: {exc}"

    return None, "本地图片不存在或超出允许目录范围"


def resolve_allowed_local_audio(raw_path, project_dir=_SCRIPT_DIR, allowed_dirs=None):
    """Confine local MP3/WAV audio path strictly inside allowed project subdirectories (FIFO & symlink safe)."""
    if not isinstance(raw_path, str):
        return None, "本地音频路径为空或非法"
    s = raw_path.strip()
    if not s or "\x00" in s:
        return None, "本地音频路径为空或非法"

    proj_real, valid_dirs, allowed_roots = _resolve_confined_local_roots(project_dir, allowed_dirs)
    if not allowed_roots:
        return None, "未配置合法的本地音频允许目录"

    open_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    for real_cand in _iter_confined_candidates(s, proj_real, valid_dirs, allowed_roots):
        if not os.path.lexists(real_cand):
            continue
        ext = os.path.splitext(real_cand)[1].lower()
        if ext not in ALLOWED_AUDIO_EXTS:
            return None, f"不支持的本地音频格式: {ext or '未知'}（仅支持 .mp3 / .wav）"
        try:
            fd = os.open(real_cand, open_flags)
        except OSError as exc:
            return None, f"读取本地音频失败: {exc}"
        fd_owned = True
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return None, "本地音频路径不是常规文件"
            if st.st_size <= 0:
                return None, "本地音频文件为空"
            if st.st_size > MAX_AUDIO_BYTES:
                return None, "本地音频超过体积上限"
            fd_owned = False
            with os.fdopen(fd, "rb") as f:
                data = f.read(MAX_AUDIO_BYTES + 1)
        except OSError as exc:
            return None, f"读取本地音频失败: {exc}"
        finally:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if len(data) > MAX_AUDIO_BYTES:
            return None, "本地音频超过体积上限"
        if not detect_audio_format(data):
            return None, "文件内容不是有效的 MP3 或 WAV 音频"
        return data, ""

    return None, "本地音频不存在或超出允许目录范围"


def _default_napcat_post(endpoint, payload, timeout=4.0):
    live = bot_env._live_env()
    base_url = str(live.get("NAPCAT_HTTP_URL") or "http://127.0.0.1:3000").rstrip("/")
    token = str(live.get("NAPCAT_TOKEN") or "")
    return onebot_common.napcat_api_post(base_url, token, endpoint, payload, timeout=timeout)


def _clean_qq(val):
    return str(val or "").strip().lstrip("@").strip()


def _clean_msg_id(val):
    return str(val or "").strip().lstrip("#").strip()


def _verify_msg_in_chat(msg_id_str, is_group, group_id, dm_user_id, bot_qq_id, call_api):
    """Fetch message via NapCat get_msg and verify it belongs to the current chat."""
    msg_id_str = _clean_msg_id(msg_id_str)
    if not _MSG_ID_RE.match(msg_id_str):
        return False, None, "无效的消息 ID"
    mid = int(msg_id_str)
    ok, data, err = call_api("get_msg", {"message_id": mid}, timeout=3.0)
    if not ok or not isinstance(data, dict):
        return False, None, f"查询消息失败({err or '未找到'})"

    mtype = str(data.get("message_type") or "").strip().lower()
    if is_group:
        gid = str(group_id or "").strip()
        mgid = str(data.get("group_id") or "").strip()
        if not gid or mgid != gid:
            return False, None, "目标消息不属于当前群聊，已拒绝跨群操作"
        return True, data, ""
    else:
        if mtype == "group" or data.get("group_id"):
            return False, None, "目标消息属于群聊，不能在私聊中操作"
        if not onebot_common.verify_dm_msg_ownership(data, dm_user_id, bot_qq_id):
            return False, None, "目标消息不属于当前私聊，已拒绝跨会话操作"
        return True, data, ""


def _local_archive_has_msg(chat_key, msg_id, runtime_db_path=None):
    """True iff ``msg_id`` exists in the local history archive under exactly ``chat_key`` (fail-closed)."""
    if not chat_key or chat_key in ("g:", "dm:"):
        return False
    try:
        import chat_history as _ch

        return _ch.lookup_message_local(chat_key, msg_id, db_path=runtime_db_path) is not None
    except Exception:
        return False


def _find_last_bot_msg_id(is_group, group_id, dm_user_id, bot_qq_id, call_api):
    if not bot_qq_id:
        return None
    if is_group and group_id:
        ok, data, _ = call_api(
            "get_group_msg_history", {"group_id": int(group_id), "count": 25}, timeout=3.0
        )
    elif dm_user_id:
        ok, data, _ = call_api(
            "get_friend_msg_history", {"user_id": int(dm_user_id), "count": 20}, timeout=3.0
        )
    else:
        return None
    if not ok or not isinstance(data, dict):
        return None
    msgs = data.get("messages")
    if not isinstance(msgs, list):
        return None
    for m in reversed(msgs):
        if str(m.get("user_id") or "") == str(bot_qq_id):
            mid = str(m.get("message_id") or "").strip()
            if _MSG_ID_RE.match(mid):
                return mid
    return None


def _extract_first_image_url(msg_obj):
    segs = msg_obj.get("message") if isinstance(msg_obj, dict) else None
    if not isinstance(segs, list):
        return ""
    for seg in segs:
        if not isinstance(seg, dict):
            continue
        st = seg.get("type", "")
        dt = seg.get("data") if isinstance(seg.get("data"), dict) else {}
        if st in ("image", "mface"):
            url = str(dt.get("url") or "").strip()
            if url:
                return url
    return ""


def _resolve_emoji_id(raw_val):
    s = str(raw_val or "").strip()
    if not s:
        return ""
    if s.isascii() and s.isdigit():
        return s
    low = s.lower()
    if low in EMOJI_ALIASES:
        return EMOJI_ALIASES[low]
    if s in EMOJI_ALIASES:
        return EMOJI_ALIASES[s]
    # Single Unicode emoji character -> decimal codepoint (supported by NapCat)
    if len(s) == 1 and ord(s) > 127:
        return str(ord(s))
    return ""


def _send_image_bytes(img_bytes, is_group, group_id, dm_user_id, call_api):
    b64 = base64.b64encode(img_bytes).decode("ascii")
    segs = [{"type": "image", "data": {"file": "base64://" + b64}}]
    if is_group and group_id:
        return call_api("send_group_msg", {"group_id": int(group_id), "message": segs}, timeout=12.0)
    if dm_user_id:
        return call_api("send_private_msg", {"user_id": int(dm_user_id), "message": segs}, timeout=12.0)
    return False, None, "缺少发送目标"


def send_voice_bytes(audio_bytes, is_group, group_id="", dm_user_id="", call_api=None, timeout=20.0):
    """Validate MP3/WAV bytes and send as a OneBot v11 ``record`` (QQ voice PTT) via NapCat ``base64://``."""
    if not isinstance(audio_bytes, (bytes, bytearray)) or not audio_bytes:
        return False, None, "音频数据为空"
    raw = bytes(audio_bytes) if isinstance(audio_bytes, bytearray) else audio_bytes
    if len(raw) > MAX_AUDIO_BYTES:
        return False, None, "音频数据超过体积上限"
    if not detect_audio_format(raw):
        return False, None, "音频内容不是有效的 MP3 或 WAV 格式"
    eff_call = call_api or _default_napcat_post
    eff_timeout = max(1.0, float(timeout or 20.0))
    b64 = base64.b64encode(raw).decode("ascii")
    segs = [{"type": "record", "data": {"file": "base64://" + b64}}]
    if is_group:
        if isinstance(group_id, bool):
            return False, None, "无效的目标群号"
        gid_s = str(group_id or "").strip()
        if not gid_s:
            return False, None, "缺少发送目标"
        if not bot_env.is_ascii_digits(gid_s) or int(gid_s) <= 0:
            return False, None, "无效的目标群号"
        return eff_call("send_group_msg", {"group_id": int(gid_s), "message": segs}, timeout=eff_timeout)
    if isinstance(dm_user_id, bool):
        return False, None, "无效的目标 QQ 号"
    uid_s = str(dm_user_id or "").strip()
    if not uid_s:
        return False, None, "缺少发送目标"
    if not bot_env.is_ascii_digits(uid_s) or int(uid_s) <= 0:
        return False, None, "无效的目标 QQ 号"
    return eff_call("send_private_msg", {"user_id": int(uid_s), "message": segs}, timeout=eff_timeout)


def _strip_raw_cq_codes(text):
    """Remove any unapproved raw [CQ:...] written directly by the model (fixed-point loop)."""
    if not text or "[CQ:" not in text:
        return text
    cur = text
    for _ in range(8):
        nxt = CQ_CODE_RE.sub("", cur)
        if nxt == cur:
            break
        cur = nxt
        if "[CQ:" not in cur:
            break
    return cur


def _collapse_extra_blank_lines(text):
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# Main Model-Output Directive Processor (runs in agy-acp-wrapper.py)
# ---------------------------------------------------------------------------

def _global_admin_ids_from_env():
    raw = str(bot_env._live_env().get("ADMIN_QQ_IDS") or "")
    return {x.strip() for x in re.split(r"[\s,;]+", raw) if x.strip()}


def _whitelist_allows_group(gid):
    parse_fn = getattr(bot_env, "parse_env_file", None) or bot_env.parse_file
    try:
        fresh = parse_fn()
    except Exception:
        fresh = {}
    if isinstance(fresh, Mapping) and "GROUP_WHITELIST_ENABLED" in fresh:
        enabled = bot_env.coerce_bool(fresh.get("GROUP_WHITELIST_ENABLED"), False)
    else:
        enabled = bot_env.env_bool("GROUP_WHITELIST_ENABLED", False)
    if not enabled:
        return True
    if isinstance(fresh, Mapping) and "GROUP_WHITELIST_IDS" in fresh:
        raw = str(fresh.get("GROUP_WHITELIST_IDS") or "")
    else:
        raw = os.environ.get("GROUP_WHITELIST_IDS", "")
    wl = {x.strip() for x in re.split(r"[\s,;]+", raw) if x.strip()}
    return bool(gid) and (gid in wl)


_is_ascii_digits = bot_env.is_ascii_digits


def _resolve_native_runtime_db_path(runtime_db_path=None):
    """Resolve runtime.db path safely without touching live data/runtime.db during isolated tests."""
    if runtime_db_path:
        return str(runtime_db_path)
    rt_env = os.environ.get("RUNTIME_DB_PATH", "").strip()
    if rt_env:
        return rt_env
    env_file = os.environ.get("BOT_ENV_FILE", "").strip()
    if env_file:
        abs_env_dir = os.path.dirname(os.path.abspath(env_file))
        if os.path.normcase(abs_env_dir) != os.path.normcase(os.path.abspath(_SCRIPT_DIR)):
            return os.path.join(abs_env_dir, "data", "runtime.db")
    return None


def _extract_sent_msg_id(data):
    if isinstance(data, dict):
        mid = data.get("message_id")
        return str(mid).strip() if mid is not None and str(mid).strip() else ""
    return ""


def _enqueue_or_start_sticker_annotation(sticker_id, runtime_db_path=None):
    """In native engine mode enqueue a worker_jobs task (zero LLM threads in hakimi-core; Red P1-6)."""
    core_engine = "legacy"
    try:
        from hakimi.infra import env as _h_env
        core_engine = _h_env.resolve_core_engine()
    except Exception:
        pass
    if core_engine == "native":
        try:
            from hakimi.store import jobs as _h_jobs
            db_p = _resolve_native_runtime_db_path(runtime_db_path)
            _h_jobs.enqueue(
                "sticker_annotate",
                {"sticker_id": sticker_id},
                dedup_key=f"sticker_annotate:{sticker_id}",
                db_path=db_p,
            )
            return
        except Exception as exc:
            _log(f"WARN collect_sticker enqueue sticker_annotate failed: {exc}")
            return
    if sticker_library is not None:
        try:
            sticker_library.start_annotation_worker()
        except Exception as exc:
            _log(f"WARN collect_sticker start_annotation_worker failed: {exc}")


def plan_model_output(
    text,
    actor_role,
    is_group,
    group_id="",
    dm_user_id="",
    bot_qq_id="",
    admin_qq_ids=None,
    project_dir=_SCRIPT_DIR,
    policy=None,
    napcat_call=None,
    turn_images=None,
    is_global_admin=None,
    block_external_url_and_join=False,
    runtime_db_path=None,
    shared_budget=None,
    trusted_reply_msg_ids=None,
    max_at_total=None,
):
    """Pure Phase-1 planner: parses and authorizes ``[[QQ:...]]`` directives with ZERO writes.

    Performs ZERO NapCat mutating API calls, ZERO cooldown deductions, and ZERO sticker/DB writes.
    Returns a structured plan dict with ``prose``, ``inline_cq_map``, ``reply_cq``, ``turn_nonce``,
    ``pre_text_actions``, ``post_text_actions``, ``had_prose``, ``notes``, ``inline_executed``,
    ``blocked``, ``failed``, ``has_directives``, and ``context``.
    """
    pol = policy if isinstance(policy, Mapping) else bot_permissions.load_policy()
    call_api = napcat_call or _default_napcat_post
    admins = {str(x).strip() for x in (admin_qq_ids or ()) if str(x).strip()}
    bot_qq = str(bot_qq_id or "").strip()
    gid = str(group_id or "").strip() if is_group else ""
    uid = str(dm_user_id or "").strip()
    is_dm = not is_group
    chat_key = f"g:{gid}" if is_group else f"dm:{uid}"
    limits = bot_permissions.get_limits(pol, group_id=gid if is_group else None)
    turn_img_list = list(turn_images) if isinstance(turn_images, (list, tuple)) else []

    if is_global_admin is not None:
        eff_is_global_admin = bool(is_global_admin)
    elif is_dm:
        eff_is_global_admin = str(actor_role or "").strip().lower() == "admin"
    else:
        env_global_admins = _global_admin_ids_from_env()
        eff_is_global_admin = bool(uid and uid in env_global_admins)

    inline_executed = []
    blocked = []
    failed = []
    notes = []
    pre_text_actions = []
    post_text_actions = []

    raw_text = str(text or "").replace("\x00", "")
    turn_nonce = secrets.token_hex(8)

    fenced_blocks = []
    _masked_parts = []
    for _is_fence, _chunk in _text_sanitize.split_fenced_blocks(raw_text, close_unclosed=True):
        if _is_fence:
            _fidx = len(fenced_blocks)
            fenced_blocks.append(_chunk)
            _masked_parts.append(f"\x00FENCE_{turn_nonce}_{_fidx}\x00")
        else:
            _masked_parts.append(_chunk)
    work_text = "".join(_masked_parts)
    fence_restore_re = re.compile(rf"\x00FENCE_{turn_nonce}_([0-9]+)\x00")
    cq_restore_re = re.compile(rf"\x00QQCQ_{turn_nonce}_([0-9]+)\x00")

    def _restore_fences(s):
        if not fenced_blocks or not s:
            return s
        return fence_restore_re.sub(
            lambda m: fenced_blocks[int(m.group(1))]
            if int(m.group(1)) < len(fenced_blocks)
            else "",
            s,
        )

    plan_ctx = {
        "actor_role": actor_role,
        "is_group": is_group,
        "group_id": gid,
        "dm_user_id": uid,
        "chat_key": chat_key,
        "bot_qq_id": bot_qq,
        "project_dir": project_dir,
        "turn_images": turn_img_list,
        "runtime_db_path": runtime_db_path,
    }

    if not _plugin_enabled("qq_actions"):
        prose = _restore_fences(_collapse_extra_blank_lines(DIRECTIVE_RE.sub("", work_text)))
        return {
            "prose": prose,
            "inline_cq_map": {},
            "cq_placeholders": [],
            "reply_cq": "",
            "turn_nonce": turn_nonce,
            "pre_text_actions": [],
            "post_text_actions": [],
            "had_prose": bool(prose.strip()),
            "has_directives": False,
            "inline_executed": [],
            "blocked": [],
            "failed": [],
            "notes": ["plugin_disabled:qq_actions"],
            "context": plan_ctx,
        }

    has_directives = bool(DIRECTIVE_RE.search(work_text))
    if not has_directives:
        prose_restored = _restore_fences(work_text)
        return {
            "prose": prose_restored,
            "inline_cq_map": {},
            "cq_placeholders": [],
            "reply_cq": "",
            "turn_nonce": turn_nonce,
            "pre_text_actions": [],
            "post_text_actions": [],
            "had_prose": bool(prose_restored.strip()),
            "has_directives": False,
            "inline_executed": [],
            "blocked": [],
            "failed": [],
            "notes": [],
            "context": plan_ctx,
        }

    max_actions = int(limits.get("max_actions_per_turn", 3))
    max_at = int(limits.get("max_at_per_msg", 3))
    max_images = int(limits.get("max_images_per_turn", 2))
    max_ban_secs = int(limits.get("max_ban_secs", 86400))
    poke_cd = int(limits.get("poke_cooldown_secs", 15))
    allowed_dirs = limits.get("allowed_local_image_dirs") or ["workspace"]

    budget = shared_budget if isinstance(shared_budget, dict) else None
    planned_side = int(budget.get("actions", 0) or 0) if budget is not None else 0
    planned_images = int(budget.get("images", 0) or 0) if budget is not None else 0
    planned_memes = int(budget.get("memes", 0) or 0) if budget is not None else 0
    planned_faces = int(budget.get("faces", 0) or 0) if budget is not None else 0
    at_total = int(budget.get("ats", 0) or 0) if budget is not None else 0
    at_all_used = int(budget.get("at_all", 0) or 0) if budget is not None else 0
    at_count = 0
    eff_max_at_total = (
        int(max_at_total)
        if (max_at_total is not None and int(max_at_total) > 0)
        else max_at
    )
    trusted_mids = {
        _clean_msg_id(m) for m in (trusted_reply_msg_ids or ()) if _clean_msg_id(m)
    }
    reply_cq = ""
    cq_placeholders = []
    inline_cq_map = {}
    side_effect_queue = []

    def _perm(cap_id):
        return bot_permissions.check_permission(
            cap_id,
            actor_role=actor_role,
            group_id=gid or None,
            is_dm=is_dm,
            policy=pol,
            is_global_admin=eff_is_global_admin,
        )

    def _replace_directive(match):
        nonlocal at_count, at_total, at_all_used, reply_cq
        action = match.group(1).strip().lower()
        args = parse_directive_args(match.group(2) or "")

        if action == "at":
            target_qq = _clean_qq(args.get("qq") or args.get("user_id") or args.get("target") or "").lower()
            if target_qq == "all":
                res = _perm("at_all")
                if not res["allowed"]:
                    blocked.append({"action": "at_all", "reason": res["reason"]})
                    notes.append("blocked:at_all")
                    _log(f"BLOCKED at_all ({actor_role}@{gid or 'dm'}): {res['reason']}")
                    return ""
                if at_all_used >= 1:
                    blocked.append({"action": "at_all", "reason": "单条消息最多 @全体成员 1 次"})
                    notes.append("blocked:duplicate_at_all")
                    _log(f"BLOCKED duplicate at_all ({actor_role}@{gid or 'dm'})")
                    return ""
                at_all_used += 1
                if budget is not None:
                    budget["at_all"] = at_all_used
                token = "[CQ:at,qq=all]"
                idx = len(cq_placeholders)
                cq_placeholders.append(token)
                inline_cq_map[idx] = token
                inline_executed.append({"action": "at_all", "target": "all"})
                return f"\x00QQCQ_{turn_nonce}_{idx}\x00"
            if not _QQ_NUM_RE.match(target_qq):
                failed.append({"action": "at", "reason": f"无效的 QQ 号: {target_qq}"})
                return ""
            res = _perm("at_member")
            if not res["allowed"]:
                blocked.append({"action": "at_member", "target": target_qq, "reason": res["reason"]})
                notes.append(f"blocked:at_member:{target_qq}")
                _log(f"BLOCKED at_member qq={target_qq} ({actor_role}@{gid or 'dm'}): {res['reason']}")
                return ""
            if at_count >= max_at:
                blocked.append({"action": "at_member", "target": target_qq, "reason": f"超过单条消息 @ 上限 ({max_at})"})
                notes.append("blocked:max_at")
                _log(f"BLOCKED at_member qq={target_qq}: exceeded max_at_per_msg={max_at}")
                return ""
            if at_total >= eff_max_at_total:
                blocked.append(
                    {"action": "at_member", "target": target_qq, "reason": f"超过本轮累计 @ 上限 ({eff_max_at_total})"}
                )
                notes.append("blocked:max_at_total")
                _log(f"BLOCKED at_member qq={target_qq}: exceeded max_at_total={eff_max_at_total}")
                return ""
            at_count += 1
            at_total += 1
            if budget is not None:
                budget["ats"] = at_total
            token = f"[CQ:at,qq={target_qq}]"
            idx = len(cq_placeholders)
            cq_placeholders.append(token)
            inline_cq_map[idx] = token
            inline_executed.append({"action": "at_member", "target": target_qq})
            return f"\x00QQCQ_{turn_nonce}_{idx}\x00"

        if action == "reply":
            mid = _clean_msg_id(args.get("msg_id") or args.get("id") or "")
            res = _perm("reply_quote")
            if not res["allowed"]:
                blocked.append({"action": "reply_quote", "msg_id": mid, "reason": res["reason"]})
                notes.append("blocked:reply_quote")
                _log(f"BLOCKED reply_quote ({actor_role}@{gid or 'dm'}): {res['reason']}")
                return ""
            if not _MSG_ID_RE.match(mid):
                failed.append({"action": "reply_quote", "reason": f"无效的消息 ID: {mid}"})
                return ""
            if not reply_cq:
                if mid not in trusted_mids:
                    ok_msg, _mobj, err = _verify_msg_in_chat(mid, is_group, gid, uid, bot_qq, call_api)
                    # NapCat could not resolve it (old/expired/timeout) -> accept ONLY if the local
                    # archive has this exact id under the CURRENT chat_key. A NapCat answer saying the
                    # message belongs to another chat is never overridden.
                    if not ok_msg and str(err or "").startswith("查询消息失败") and _local_archive_has_msg(
                        chat_key, mid, runtime_db_path
                    ):
                        ok_msg = True
                    if not ok_msg:
                        failed.append({"action": "reply_quote", "msg_id": mid, "reason": err})
                        _log(f"FAILED reply_quote msg_id={mid}: {err}")
                        return ""
                reply_cq = f"[CQ:reply,id={mid}]"
                inline_executed.append({"action": "reply_quote", "msg_id": mid})
            return ""

        if action in ("history", "wiki", "skill", "split"):
            # Internal read-only lookup & structural directives; never leak to QQ or trigger permission blocks.
            return ""

        side_effect_queue.append((action, args))
        return ""

    prose_masked = DIRECTIVE_RE.sub(_replace_directive, work_text)
    prose_masked = _collapse_extra_blank_lines(prose_masked)
    prose = _restore_fences(prose_masked)
    had_prose = bool(cq_restore_re.sub("", prose).strip())

    # Plan side-effect actions (ZERO NapCat writes, ZERO cooldown deductions)
    for action, args in side_effect_queue:
        if planned_side >= max_actions:
            reason = f"超过单轮最大 QQ 动作数上限 ({max_actions})"
            blocked.append({"action": action, "reason": reason})
            notes.append(f"blocked:max_actions:{action}")
            _log(f"BLOCKED {action}: {reason}")
            continue

        if action == "recall":
            target = str(args.get("target") or "").strip().lower()
            mid = _clean_msg_id(args.get("msg_id") or args.get("id") or "")
            if target == "last" or not mid:
                res = _perm("recall_self")
                if not res["allowed"]:
                    blocked.append({"action": "recall_self", "reason": res["reason"]})
                    notes.append("blocked:recall_self")
                    _log(f"BLOCKED recall_self ({actor_role}@{chat_key}): {res['reason']}")
                    continue
                mid = _find_last_bot_msg_id(is_group, gid, uid, bot_qq, call_api)
                if not mid:
                    failed.append({"action": "recall_self", "reason": "未找到机器人近期发出的消息"})
                    continue
                pre_text_actions.append({"action": "recall", "cap_id": "recall_self", "msg_id": mid})
                planned_side += 1
            else:
                ok_msg, mobj, err = _verify_msg_in_chat(mid, is_group, gid, uid, bot_qq, call_api)
                if not ok_msg:
                    failed.append({"action": "recall", "msg_id": mid, "reason": err})
                    _log(f"FAILED recall msg_id={mid}: {err}")
                    continue
                msg_author = str(mobj.get("user_id") or "").strip()
                is_own = bool(bot_qq and msg_author == bot_qq)
                cap_id = "recall_self" if is_own else "recall_others"
                res = _perm(cap_id)
                if not res["allowed"]:
                    blocked.append({"action": cap_id, "msg_id": mid, "reason": res["reason"]})
                    notes.append(f"blocked:{cap_id}")
                    _log(f"BLOCKED {cap_id} msg_id={mid} ({actor_role}@{chat_key}): {res['reason']}")
                    continue
                if not is_own and actor_role != "admin" and msg_author in admins:
                    reason = "非管理员不可撤回管理员消息"
                    blocked.append({"action": "recall_others", "msg_id": mid, "reason": reason})
                    notes.append("blocked:recall_admin")
                    _log(f"BLOCKED recall_others msg_id={mid}: {reason}")
                    continue
                pre_text_actions.append({"action": "recall", "cap_id": cap_id, "msg_id": mid})
                planned_side += 1

        elif action == "poke":
            res = _perm("poke")
            if not res["allowed"]:
                blocked.append({"action": "poke", "reason": res["reason"]})
                notes.append("blocked:poke")
                _log(f"BLOCKED poke ({actor_role}@{chat_key}): {res['reason']}")
                continue
            target_qq = _clean_qq(args.get("qq") or args.get("user_id") or (uid if is_dm else ""))
            if not _QQ_NUM_RE.match(target_qq):
                failed.append({"action": "poke", "reason": f"无效的目标 QQ: {target_qq}"})
                continue
            if is_dm and target_qq != uid:
                blocked.append({"action": "poke", "reason": "私聊仅允许戳当前对话对象"})
                notes.append("blocked:poke_cross_dm")
                continue
            # Read-only cooldown peek (NEVER mutate _last_poke_ts during Plan)
            now_mono = time.monotonic()
            with _poke_lock:
                last_ts = _last_poke_ts.get(chat_key, -1e9)
            if poke_cd > 0 and (now_mono - last_ts) < poke_cd:
                blocked.append({"action": "poke", "reason": f"戳一戳冷却中（{poke_cd}秒）"})
                notes.append("blocked:poke_cooldown")
                _log(f"BLOCKED poke ({chat_key}): cooldown {poke_cd}s")
                continue
            post_text_actions.append({"action": "poke", "target": target_qq, "poke_cd": poke_cd})
            planned_side += 1

        elif action == "react":
            res = _perm("emoji_react")
            if not res["allowed"]:
                blocked.append({"action": "emoji_react", "reason": res["reason"]})
                notes.append("blocked:emoji_react")
                _log(f"BLOCKED emoji_react ({actor_role}@{chat_key}): {res['reason']}")
                continue
            mid = _clean_msg_id(args.get("msg_id") or args.get("id") or "")
            eid = _resolve_emoji_id(args.get("emoji") or args.get("emoji_id") or "")
            if not eid:
                failed.append({"action": "emoji_react", "reason": "未识别的表情 ID"})
                continue
            ok_msg, _, err = _verify_msg_in_chat(mid, is_group, gid, uid, bot_qq, call_api)
            if not ok_msg:
                failed.append({"action": "emoji_react", "msg_id": mid, "reason": err})
                continue
            post_text_actions.append({"action": "react", "msg_id": mid, "emoji_id": eid})
            planned_faces += 1
            planned_side += 1

        elif action == "image":
            if planned_images >= max_images:
                blocked.append({"action": "image", "reason": f"超过单轮发图上限 ({max_images} 张)"})
                notes.append("blocked:max_images")
                continue
            img_url = str(args.get("url") or "").strip()
            img_file = str(args.get("file") or args.get("path") or "").strip()
            if img_url:
                if block_external_url_and_join:
                    reason = "当前受污染管理员会话已拦截外链发图"
                    blocked.append({"action": "send_image_url", "reason": reason})
                    notes.append("blocked:tainted_send_image_url")
                    _log(f"BLOCKED send_image_url ({actor_role}@{chat_key}): tainted admin DM")
                    continue
                res = _perm("send_image_url")
                if not res["allowed"]:
                    blocked.append({"action": "send_image_url", "reason": res["reason"]})
                    notes.append("blocked:send_image_url")
                    _log(f"BLOCKED send_image_url ({actor_role}@{chat_key}): {res['reason']}")
                    continue
                post_text_actions.append({"action": "image_url", "url": img_url})
                planned_images += 1
                planned_side += 1
            elif img_file:
                res = _perm("send_image_local")
                if not res["allowed"]:
                    blocked.append({"action": "send_image_local", "reason": res["reason"]})
                    notes.append("blocked:send_image_local")
                    _log(f"BLOCKED send_image_local ({actor_role}@{chat_key}): {res['reason']}")
                    continue
                post_text_actions.append({"action": "image_local", "file": img_file, "allowed_dirs": list(allowed_dirs)})
                planned_images += 1
                planned_side += 1
            else:
                failed.append({"action": "image", "reason": "缺少 url 或 file 参数"})

        elif action == "sticker":
            if planned_images >= max_images:
                blocked.append({"action": "send_sticker_reply", "reason": f"超过单轮发图上限 ({max_images} 张)"})
                notes.append("blocked:max_images")
                continue
            res = _perm("send_sticker_reply")
            if not res["allowed"]:
                blocked.append({"action": "send_sticker_reply", "reason": res["reason"]})
                notes.append("blocked:send_sticker_reply")
                _log(f"BLOCKED send_sticker_reply ({actor_role}@{chat_key}): {res['reason']}")
                continue
            mid = _clean_msg_id(args.get("msg_id") or args.get("id") or "")
            ok_msg, mobj, err = _verify_msg_in_chat(mid, is_group, gid, uid, bot_qq, call_api)
            if not ok_msg:
                failed.append({"action": "send_sticker_reply", "msg_id": mid, "reason": err})
                continue
            s_url = _extract_first_image_url(mobj)
            if not s_url:
                failed.append({"action": "send_sticker_reply", "msg_id": mid, "reason": "目标消息不含图片或表情包"})
                continue
            post_text_actions.append({"action": "sticker", "msg_id": mid, "url": s_url})
            planned_images += 1
            planned_side += 1

        elif action in ("meme", "sticker_lib"):
            if sticker_library is None or not _plugin_enabled("sticker_library", default=False):
                failed.append({"action": "send_sticker_library", "blocked": True, "reason": "表情包库插件未启用"})
                _log(f"BLOCKED send_sticker_library ({actor_role}@{chat_key}): plugin disabled or unavailable")
                continue
            if planned_images >= max_images:
                failed.append({"action": "send_sticker_library", "blocked": True, "reason": f"超过单轮发图上限 ({max_images} 张)"})
                continue
            res = _perm("send_sticker_library")
            if not res["allowed"]:
                failed.append({"action": "send_sticker_library", "blocked": True, "reason": res["reason"]})
                _log(f"BLOCKED send_sticker_library ({actor_role}@{chat_key}): {res['reason']}")
                continue
            raw_mpt = _plugin_setting("sticker_library", "max_per_turn", 1)
            try:
                max_per_turn = max(1, min(3, int(raw_mpt)))
            except (TypeError, ValueError):
                max_per_turn = 1
            if planned_memes >= max_per_turn:
                failed.append({"action": "send_sticker_library", "reason": "超过单轮表情包上限"})
                _log(f"FAILED send_sticker_library ({chat_key}): exceeded max_per_turn={max_per_turn}")
                continue
            raw_cd = _plugin_setting("sticker_library", "send_cooldown_secs", 30)
            try:
                meme_cd = max(0, int(raw_cd))
            except (TypeError, ValueError):
                meme_cd = 30
            # Read-only cooldown peek (NEVER mutate _last_meme_ts during Plan)
            now_mono = time.monotonic()
            with _meme_lock:
                prev_meme_ts = _last_meme_ts.get(chat_key)
            last_ts = prev_meme_ts if prev_meme_ts is not None else -1e9
            if meme_cd > 0 and (now_mono - last_ts) < meme_cd:
                failed.append({"action": "send_sticker_library", "reason": "表情包冷却中"})
                _log(f"FAILED send_sticker_library ({chat_key}): cooldown {meme_cd}s")
                continue

            sid_raw = str(args.get("id") or args.get("sid") or "").strip().lstrip("#")
            entry = None
            if _ASCII_INT_RE.match(sid_raw):
                cand = sticker_library.get_sticker(int(sid_raw))
                if (
                    isinstance(cand, dict)
                    and cand.get("status") == "ready"
                    and cand.get("enabled", True)
                    and not cand.get("unsafe", False)
                    and str(cand.get("review_status") or "").strip().lower() != "pending"
                ):
                    entry = cand
            if entry is None:
                q_str = str(args.get("q") or args.get("query") or args.get("keyword") or "").strip()
                if q_str:
                    cand_q = sticker_library.find_sticker(q_str)
                    if (
                        isinstance(cand_q, dict)
                        and str(cand_q.get("review_status") or "").strip().lower() != "pending"
                    ):
                        entry = cand_q
            if not isinstance(entry, dict):
                failed.append({"action": "send_sticker_library", "reason": "表情包库里没有这个表情"})
                _log(f"FAILED send_sticker_library ({chat_key}): not found id={sid_raw!r}")
                continue
            raw_img, _mime = sticker_library.read_sticker_image(entry["id"])
            if not raw_img:
                failed.append({"action": "send_sticker_library", "sticker_id": entry["id"], "reason": "读取表情包图片失败"})
                _log(f"FAILED send_sticker_library id={entry['id']}: missing image bytes")
                continue
            send_after = bool(_plugin_setting("sticker_library", "send_after_text", True))
            post_text_actions.append({
                "action": "meme",
                "sticker_id": entry["id"],
                "meme_cd": meme_cd,
                "send_after_text": send_after,
                "meme_order": planned_memes,
            })
            planned_images += 1
            planned_memes += 1
            planned_side += 1

        elif action in ("meme_save", "save_meme", "collect_meme"):
            if sticker_library is None or not _plugin_enabled("sticker_library", default=False):
                failed.append({"action": "collect_sticker", "blocked": True, "reason": "表情包库插件未启用"})
                _log(f"BLOCKED collect_sticker ({actor_role}@{chat_key}): plugin disabled or unavailable")
                continue
            res = _perm("collect_sticker")
            if not res["allowed"]:
                failed.append({"action": "collect_sticker", "blocked": True, "reason": res["reason"]})
                _log(f"BLOCKED collect_sticker ({actor_role}@{chat_key}): {res['reason']}")
                continue
            if not bool(_plugin_setting("sticker_library", "auto_collect", True)):
                failed.append({"action": "collect_sticker", "blocked": True, "reason": "已关闭聊天中收藏表情包"})
                _log(f"BLOCKED collect_sticker ({actor_role}@{chat_key}): auto_collect=False")
                continue
            raw_daily = _plugin_setting("sticker_library", "collect_daily_limit", 20)
            try:
                daily_limit = max(0, int(raw_daily))
            except (TypeError, ValueError):
                daily_limit = 20
            try:
                today_cnt = sticker_library.count_collected_today()
            except Exception:
                today_cnt = 0
            if today_cnt >= daily_limit:
                failed.append({"action": "collect_sticker", "reason": "今日收藏表情包已达上限"})
                _log(f"FAILED collect_sticker ({chat_key}): daily limit {today_cnt}/{daily_limit}")
                continue
            img_arg = str(args.get("img") or args.get("image") or args.get("index") or "").strip().lstrip("图").strip()
            mid_arg = _clean_msg_id(args.get("msg_id") or args.get("id") or "")
            img_idx = None
            s_url = ""
            if _ASCII_INT_RE.match(img_arg):
                idx_v = int(img_arg)
                if 1 <= idx_v <= len(turn_img_list):
                    img_idx = idx_v
                else:
                    failed.append({"action": "collect_sticker", "reason": f"图片序号超出范围: {img_arg}"})
                    _log(f"FAILED collect_sticker ({chat_key}): img index out of range {img_arg}/{len(turn_img_list)}")
                    continue
            elif mid_arg:
                ok_msg, mobj, err = _verify_msg_in_chat(mid_arg, is_group, gid, uid, bot_qq, call_api)
                if not ok_msg:
                    failed.append({"action": "collect_sticker", "msg_id": mid_arg, "reason": err})
                    _log(f"FAILED collect_sticker msg_id={mid_arg}: {err}")
                    continue
                s_url = _extract_first_image_url(mobj)
                if not s_url:
                    failed.append({"action": "collect_sticker", "msg_id": mid_arg, "reason": "目标消息不含图片或表情包"})
                    continue
            else:
                failed.append({"action": "collect_sticker", "reason": "缺少 img 序号或 msg_id"})
                continue
            raw_max_lib = _plugin_setting("sticker_library", "max_library_size", 500)
            try:
                max_lib = max(20, int(raw_max_lib))
            except (TypeError, ValueError):
                max_lib = 500
            hint_val = str(args.get("note") or args.get("name") or "")
            post_text_actions.append({
                "action": "meme_save",
                "img_idx": img_idx,
                "msg_id": mid_arg,
                "url": s_url,
                "hint": hint_val,
                "max_lib": max_lib,
            })
            planned_side += 1

        elif action == "ban":
            res = _perm("group_ban")
            if not res["allowed"]:
                blocked.append({"action": "group_ban", "reason": res["reason"]})
                notes.append("blocked:group_ban")
                _log(f"BLOCKED group_ban ({actor_role}@{chat_key}): {res['reason']}")
                continue
            target_qq = _clean_qq(args.get("qq") or args.get("user_id") or "")
            if not _QQ_NUM_RE.match(target_qq):
                failed.append({"action": "group_ban", "reason": f"无效的目标 QQ: {target_qq}"})
                continue
            if target_qq == bot_qq or target_qq in admins:
                blocked.append({"action": "group_ban", "target": target_qq, "reason": "禁止对管理员或机器人自身执行禁言"})
                notes.append("blocked:group_ban_protected")
                _log(f"BLOCKED group_ban target={target_qq}: protected user")
                continue
            dur = _safe_primitives.safe_int(args.get("duration", "600"), 600, min_val=0, max_val=max_ban_secs)
            post_text_actions.append({"action": "ban", "target": target_qq, "duration": dur})
            planned_side += 1

        elif action == "kick":
            res = _perm("group_kick")
            if not res["allowed"]:
                blocked.append({"action": "group_kick", "reason": res["reason"]})
                notes.append("blocked:group_kick")
                _log(f"BLOCKED group_kick ({actor_role}@{chat_key}): {res['reason']}")
                continue
            target_qq = _clean_qq(args.get("qq") or args.get("user_id") or "")
            if not _QQ_NUM_RE.match(target_qq):
                failed.append({"action": "group_kick", "reason": f"无效的目标 QQ: {target_qq}"})
                continue
            if target_qq == bot_qq or target_qq in admins:
                blocked.append({"action": "group_kick", "target": target_qq, "reason": "禁止踢出管理员或机器人自身"})
                notes.append("blocked:group_kick_protected")
                _log(f"BLOCKED group_kick target={target_qq}: protected user")
                continue
            reject_add = str(args.get("reject", "0")).strip().lower() in ("1", "true", "yes")
            post_text_actions.append({"action": "kick", "target": target_qq, "reject_add": reject_add})
            planned_side += 1

        elif action == "card":
            res = _perm("group_card")
            if not res["allowed"]:
                blocked.append({"action": "group_card", "reason": res["reason"]})
                notes.append("blocked:group_card")
                _log(f"BLOCKED group_card ({actor_role}@{chat_key}): {res['reason']}")
                continue
            target_qq = _clean_qq(args.get("qq") or args.get("user_id") or "")
            card_name = str(args.get("name") or args.get("card") or "").strip()[:60]
            if not _QQ_NUM_RE.match(target_qq):
                failed.append({"action": "group_card", "reason": f"无效的目标 QQ: {target_qq}"})
                continue
            if target_qq == bot_qq or target_qq in admins:
                blocked.append({"action": "group_card", "target": target_qq, "reason": "禁止修改管理员或机器人自身的群名片"})
                notes.append("blocked:group_card_protected")
                _log(f"BLOCKED group_card target={target_qq}: protected user")
                continue
            post_text_actions.append({"action": "card", "target": target_qq, "card": card_name})
            planned_side += 1

        elif action in ("essence", "unessence"):
            res = _perm("group_essence")
            if not res["allowed"]:
                blocked.append({"action": "group_essence", "reason": res["reason"]})
                notes.append("blocked:group_essence")
                _log(f"BLOCKED group_essence ({actor_role}@{chat_key}): {res['reason']}")
                continue
            mid = _clean_msg_id(args.get("msg_id") or args.get("id") or "")
            ok_msg, _, err = _verify_msg_in_chat(mid, is_group, gid, uid, bot_qq, call_api)
            if not ok_msg:
                failed.append({"action": "group_essence", "msg_id": mid, "reason": err})
                continue
            post_text_actions.append({"action": action, "msg_id": mid})
            planned_side += 1

        elif action in ("approve_join", "reject_join"):
            if block_external_url_and_join:
                reason = "当前受污染管理员会话已拦截入群审批动作"
                blocked.append({"action": action, "reason": reason})
                notes.append(f"blocked:tainted_{action}")
                _log(f"BLOCKED {action} ({actor_role}@{chat_key}): tainted admin DM")
                continue
            res = _perm("group_join_approve")
            if not res["allowed"]:
                blocked.append({"action": action, "reason": res["reason"]})
                notes.append(f"blocked:{action}")
                _log(f"BLOCKED {action} ({actor_role}@{chat_key}): {res['reason']}")
                continue
            if is_dm and actor_role != "admin":
                reason = "私聊仅允许管理员审批入群申请"
                blocked.append({"action": action, "reason": reason})
                notes.append(f"blocked:{action}_dm_non_admin")
                _log(f"BLOCKED {action} ({actor_role}@{chat_key}): {reason}")
                continue
            if group_requests is None:
                failed.append({"action": action, "reason": "入群申请模块未加载"})
                _log(f"FAILED {action}: group_requests module unavailable")
                continue

            req_ref = str(args.get("id") or args.get("request_id") or args.get("flag") or "").strip()
            if req_ref.startswith("#") and _is_ascii_digits(req_ref[1:]):
                req_ref = req_ref[1:]
            target_qq = _clean_qq(args.get("qq") or args.get("user_id") or "")
            target_gid = str(args.get("group_id") or args.get("group") or "").strip()
            req = None

            eff_rt_db = runtime_db_path
            if req_ref:
                try:
                    req = group_requests.get_request(req_ref, db_path=eff_rt_db)
                except Exception as exc:
                    failed.append({"action": action, "target": req_ref, "reason": f"查询入群申请失败: {exc}"})
                    _log(f"FAILED {action} ref={req_ref}: {exc}")
                    continue
                if not isinstance(req, dict):
                    failed.append({"action": action, "target": req_ref, "reason": f"未找到对应的入群申请: {req_ref}"})
                    _log(f"FAILED {action} ref={req_ref}: not found")
                    continue
            elif target_qq:
                if not _QQ_NUM_RE.match(target_qq):
                    failed.append({"action": action, "reason": f"无效的申请人 QQ: {target_qq}"})
                    continue
                search_gid = gid if is_group else target_gid
                try:
                    listing = group_requests.list_requests(
                        status="pending",
                        group_id=search_gid,
                        limit=50,
                        db_path=eff_rt_db,
                    )
                except Exception as exc:
                    failed.append({"action": action, "target": target_qq, "reason": f"查询待审入群申请失败: {exc}"})
                    _log(f"FAILED {action} qq={target_qq}: {exc}")
                    continue
                items = (listing.get("items") or []) if isinstance(listing, dict) else []
                matches = [
                    it
                    for it in items
                    if isinstance(it, dict) and str(it.get("user_id") or "").strip() == target_qq
                ]
                if not matches:
                    failed.append({"action": action, "target": target_qq, "reason": f"未找到 QQ {target_qq} 的待审入群申请"})
                    _log(f"FAILED {action} qq={target_qq}: no pending request")
                    continue

                def _req_recency_key(item):
                    seq_v = item.get("seq")
                    seq_i = int(seq_v) if isinstance(seq_v, int) and not isinstance(seq_v, bool) else (
                        int(seq_v) if _is_ascii_digits(seq_v) else 0
                    )
                    ts_v = item.get("created_at") or item.get("updated_at") or item.get("ts") or item.get("time") or ""
                    ts_s = f"{ts_v:020.3f}" if isinstance(ts_v, (int, float)) else str(ts_v)
                    rid_v = item.get("id")
                    rid_i = int(rid_v) if isinstance(rid_v, int) and not isinstance(rid_v, bool) else (
                        int(rid_v) if _is_ascii_digits(rid_v) else 0
                    )
                    return (ts_s, seq_i, rid_i)

                req = max(matches, key=_req_recency_key)
            else:
                failed.append({"action": action, "reason": "缺少申请 id 或申请人 qq 参数"})
                continue

            req_gid = str(req.get("group_id") or "").strip()
            if is_group and (not gid or req_gid != gid):
                reason = "目标入群申请不属于当前群聊，已拒绝跨群审批"
                blocked.append({"action": action, "request_id": str(req.get("id") or req_ref), "reason": reason})
                notes.append(f"blocked:{action}_cross_group")
                _log(f"BLOCKED {action} id={req.get('id') or req_ref}: cross-group ({req_gid} != {gid})")
                continue

            if not req_gid:
                reason = "入群申请缺少有效目标群号，已拒绝审批"
                blocked.append({"action": action, "request_id": str(req.get("id") or req_ref), "reason": reason})
                continue

            if not bot_permissions.is_group_enabled(req_gid, policy=pol):
                reason = f"目标群 {req_gid} 已关闭本群响应总开关，已拒绝审批"
                blocked.append({"action": action, "request_id": str(req.get("id") or req_ref), "reason": reason})
                _log(f"BLOCKED {action} id={req.get('id') or req_ref}: target group {req_gid} disabled")
                continue

            if not _whitelist_allows_group(req_gid):
                reason = f"目标群 {req_gid} 不在群白名单内，已拒绝审批"
                blocked.append({"action": action, "request_id": str(req.get("id") or req_ref), "reason": reason})
                _log(f"BLOCKED {action} id={req.get('id') or req_ref}: target group {req_gid} not whitelisted")
                continue

            if is_dm:
                target_perm = bot_permissions.check_permission(
                    "group_join_approve",
                    actor_role=actor_role,
                    group_id=req_gid,
                    is_dm=False,
                    policy=pol,
                    is_global_admin=eff_is_global_admin,
                )
                if not target_perm["allowed"]:
                    blocked.append(
                        {
                            "action": action,
                            "request_id": str(req.get("id") or req_ref),
                            "reason": target_perm["reason"],
                        }
                    )
                    _log(f"BLOCKED {action} id={req.get('id') or req_ref} (dm->g:{req_gid}): {target_perm['reason']}")
                    continue

            try:
                gr_eff = group_requests.resolve_group_policy(req_gid)
            except Exception as exc:
                reason = f"校验入群审批策略失败，已按默认拒绝拦截: {exc}"
                blocked.append({"action": action, "request_id": str(req.get("id") or req_ref), "reason": reason})
                _log(f"BLOCKED {action} id={req.get('id') or req_ref}: policy error {exc}")
                continue
            if isinstance(gr_eff, dict) and gr_eff.get("master_enabled") is False:
                reason = "入群审批总开关已关闭，已拒绝审批"
                blocked.append({"action": action, "request_id": str(req.get("id") or req_ref), "reason": reason})
                _log(f"BLOCKED {action} id={req.get('id') or req_ref}: group_requests master disabled")
                continue

            req_status = str(req.get("status") or "").strip().lower()
            if req_status in ("approved", "rejected"):
                failed.append(
                    {
                        "action": action,
                        "request_id": str(req.get("id") or req_ref),
                        "reason": f"该入群申请当前状态为 {req_status}，已处理完毕",
                    }
                )
                _log(f"FAILED {action} id={req.get('id') or req_ref}: status={req_status}")
                continue

            req_id = req.get("id") if req.get("id") is not None else (req.get("flag") or req_ref)
            reason_arg = str(args.get("reason") or "").strip()[:120]
            post_text_actions.append({
                "action": action,
                "req_id": req_id,
                "req_gid": req_gid,
                "req_user_id": str(req.get("user_id") or ""),
                "reason": reason_arg,
            })
            planned_side += 1

        else:
            blocked.append({"action": action, "reason": f"不支持的 QQ 动作: {action}"})
            notes.append(f"blocked:unsupported:{action}")

    if budget is not None:
        budget["actions"] = planned_side
        budget["images"] = planned_images
        budget["memes"] = planned_memes
        budget["faces"] = planned_faces
        budget["ats"] = at_total
        budget["at_all"] = at_all_used

    return {
        "prose": prose,
        "inline_cq_map": inline_cq_map,
        "cq_placeholders": cq_placeholders,
        "reply_cq": reply_cq,
        "turn_nonce": turn_nonce,
        "pre_text_actions": pre_text_actions,
        "post_text_actions": post_text_actions,
        "had_prose": had_prose,
        "has_directives": has_directives,
        "inline_executed": inline_executed,
        "blocked": blocked,
        "failed": failed,
        "notes": notes,
        "context": plan_ctx,
    }


def execute_planned_actions(
    actions,
    *,
    context=None,
    is_group=None,
    group_id="",
    dm_user_id="",
    actor_role="",
    project_dir="",
    napcat_call=None,
    turn_images=None,
    runtime_db_path=None,
    allow_deferred_timer=False,
    has_prose_sent=False,
):
    """Phase-3 executor: commits planned actions, deducts cooldowns, and returns sent media message IDs."""
    ctx = dict(context or {})
    eff_is_group = bool(ctx.get("is_group")) if is_group is None else bool(is_group)
    gid = str(group_id or ctx.get("group_id") or "").strip() if eff_is_group else ""
    uid = str(dm_user_id or ctx.get("dm_user_id") or "").strip()
    eff_role = str(actor_role or ctx.get("actor_role") or "member")
    eff_proj = str(project_dir or ctx.get("project_dir") or _SCRIPT_DIR)
    chat_key = str(ctx.get("chat_key") or (f"g:{gid}" if eff_is_group else f"dm:{uid}"))
    turn_img_list = list(turn_images) if turn_images is not None else list(ctx.get("turn_images") or [])
    eff_rt_db = runtime_db_path if runtime_db_path is not None else ctx.get("runtime_db_path")
    call_api = napcat_call or _default_napcat_post

    executed = []
    blocked = []
    failed = []
    sent_message_ids = []
    notes = []

    for act in (actions or ()):
        if not isinstance(act, dict):
            continue
        kind = str(act.get("action") or "").strip().lower()

        if kind == "recall":
            mid = str(act.get("msg_id") or "").strip()
            cap_id = str(act.get("cap_id") or "recall_self")
            ok, _, err = call_api("delete_msg", {"message_id": int(mid)}, timeout=4.0)
            if ok:
                executed.append({"action": cap_id, "msg_id": mid})
                _log(f"EXECUTED {cap_id} msg_id={mid} ({eff_role}@{chat_key})")
            else:
                failed.append({"action": cap_id, "msg_id": mid, "reason": err})
                _log(f"FAILED {cap_id} msg_id={mid}: {err}")

        elif kind == "poke":
            target_qq = str(act.get("target") or "").strip()
            poke_cd = int(act.get("poke_cd", 15))
            now_mono = time.monotonic()
            with _poke_lock:
                prev_poke_ts = _last_poke_ts.get(chat_key)
                last_ts = prev_poke_ts if prev_poke_ts is not None else -1e9
                if poke_cd > 0 and (now_mono - last_ts) < poke_cd:
                    blocked.append({"action": "poke", "reason": f"戳一戳冷却中（{poke_cd}秒）"})
                    notes.append("blocked:poke_cooldown")
                    _log(f"BLOCKED poke ({chat_key}): cooldown {poke_cd}s")
                    continue
                _last_poke_ts[chat_key] = now_mono
            if eff_is_group:
                ok, _, err = call_api("group_poke", {"group_id": int(gid), "user_id": int(target_qq)}, timeout=4.0)
                if not ok:
                    ok, _, err = call_api("send_poke", {"group_id": int(gid), "user_id": int(target_qq)}, timeout=4.0)
            else:
                ok, _, err = call_api("friend_poke", {"user_id": int(target_qq)}, timeout=4.0)
                if not ok:
                    ok, _, err = call_api("send_poke", {"user_id": int(target_qq)}, timeout=4.0)
            if ok:
                executed.append({"action": "poke", "target": target_qq})
                _log(f"EXECUTED poke target={target_qq} ({eff_role}@{chat_key})")
            else:
                failed.append({"action": "poke", "target": target_qq, "reason": err})
                _log(f"FAILED poke target={target_qq}: {err}")

        elif kind == "react":
            mid = str(act.get("msg_id") or "").strip()
            eid = str(act.get("emoji_id") or "").strip()
            ok, _, err = call_api(
                "set_msg_emoji_like",
                {"message_id": int(mid), "emoji_id": eid, "set": True},
                timeout=4.0,
            )
            if ok:
                executed.append({"action": "emoji_react", "msg_id": mid, "emoji_id": eid})
                _log(f"EXECUTED emoji_react msg_id={mid} emoji={eid} ({eff_role}@{chat_key})")
            else:
                failed.append({"action": "emoji_react", "msg_id": mid, "reason": err})
                _log(f"FAILED emoji_react msg_id={mid}: {err}")

        elif kind == "image_url":
            img_url = str(act.get("url") or "").strip()
            img_bytes, err = download_public_image(img_url)
            if not img_bytes:
                failed.append({"action": "send_image_url", "reason": err})
                _log(f"FAILED send_image_url: {err}")
                continue
            ok, data, err = _send_image_bytes(img_bytes, eff_is_group, gid, uid, call_api)
            if ok:
                mid = _extract_sent_msg_id(data)
                executed.append({"action": "send_image_url", "url": img_url, "message_id": mid})
                if mid:
                    sent_message_ids.append({"message_id": mid, "action": "send_image_url", "label": "[图片]"})
                _log(f"EXECUTED send_image_url ({eff_role}@{chat_key})")
            else:
                failed.append({"action": "send_image_url", "reason": err})
                _log(f"FAILED send_image_url send: {err}")

        elif kind == "image_local":
            img_file = str(act.get("file") or "").strip()
            allowed_dirs = act.get("allowed_dirs") or ["workspace"]
            img_bytes, err = resolve_allowed_local_image(img_file, eff_proj, allowed_dirs)
            if not img_bytes:
                failed.append({"action": "send_image_local", "reason": err})
                _log(f"FAILED send_image_local ({img_file}): {err}")
                continue
            ok, data, err = _send_image_bytes(img_bytes, eff_is_group, gid, uid, call_api)
            if ok:
                mid = _extract_sent_msg_id(data)
                executed.append({"action": "send_image_local", "file": img_file, "message_id": mid})
                if mid:
                    sent_message_ids.append({"message_id": mid, "action": "send_image_local", "label": "[图片]"})
                _log(f"EXECUTED send_image_local file={img_file} ({eff_role}@{chat_key})")
            else:
                failed.append({"action": "send_image_local", "reason": err})
                _log(f"FAILED send_image_local send: {err}")

        elif kind == "sticker":
            mid_src = str(act.get("msg_id") or "").strip()
            s_url = str(act.get("url") or "").strip()
            img_bytes, err = download_public_image(s_url)
            if not img_bytes:
                failed.append({"action": "send_sticker_reply", "msg_id": mid_src, "reason": err})
                continue
            ok, data, err = _send_image_bytes(img_bytes, eff_is_group, gid, uid, call_api)
            if ok:
                sent_mid = _extract_sent_msg_id(data)
                executed.append({"action": "send_sticker_reply", "msg_id": mid_src, "message_id": sent_mid})
                if sent_mid:
                    sent_message_ids.append({"message_id": sent_mid, "action": "send_sticker_reply", "label": "[表情包]"})
                _log(f"EXECUTED send_sticker_reply msg_id={mid_src} ({eff_role}@{chat_key})")
            else:
                failed.append({"action": "send_sticker_reply", "msg_id": mid_src, "reason": err})

        elif kind == "meme":
            if sticker_library is None:
                failed.append({"action": "send_sticker_library", "reason": "表情包库未加载"})
                continue
            sid = act.get("sticker_id")
            meme_cd = int(act.get("meme_cd", 30))
            send_after = bool(act.get("send_after_text", True))
            meme_order = int(act.get("meme_order", 0))
            now_mono = time.monotonic()
            with _meme_lock:
                prev_meme_ts = _last_meme_ts.get(chat_key)
                last_ts = prev_meme_ts if prev_meme_ts is not None else -1e9
                if meme_cd > 0 and (now_mono - last_ts) < meme_cd:
                    failed.append({"action": "send_sticker_library", "reason": "表情包冷却中"})
                    _log(f"FAILED send_sticker_library ({chat_key}): cooldown {meme_cd}s")
                    continue
                _last_meme_ts[chat_key] = now_mono

            def _rollback_meme_slot(_prev=prev_meme_ts, _reserved=now_mono):
                with _meme_lock:
                    if _last_meme_ts.get(chat_key) == _reserved:
                        if _prev is None:
                            _last_meme_ts.pop(chat_key, None)
                        else:
                            _last_meme_ts[chat_key] = _prev

            raw_img, _mime = sticker_library.read_sticker_image(sid)
            if not raw_img:
                _rollback_meme_slot()
                failed.append({"action": "send_sticker_library", "sticker_id": sid, "reason": "读取表情包图片失败"})
                continue
            if allow_deferred_timer and send_after and has_prose_sent:
                delay_secs = 1.2 + (0.6 * meme_order)

                def _deferred_send(_img=raw_img, _sid=sid):
                    try:
                        ok_d, _, err_d = _send_image_bytes(_img, eff_is_group, gid, uid, call_api)
                        if not ok_d:
                            _log(f"FAILED deferred send_sticker_library id={_sid}: {err_d}")
                    except Exception as exc:
                        _log(f"FAILED deferred send_sticker_library id={_sid}: {exc}")

                timer = threading.Timer(delay_secs, _deferred_send)
                timer.daemon = True
                timer.start()
                executed.append({"action": "send_sticker_library", "sticker_id": sid, "deferred": True})
                try:
                    sticker_library.record_use(sid, chat_key)
                except Exception:
                    pass
                _log(f"EXECUTED send_sticker_library id={sid} deferred=True ({eff_role}@{chat_key})")
            else:
                ok, data, err = _send_image_bytes(raw_img, eff_is_group, gid, uid, call_api)
                if ok:
                    sent_mid = _extract_sent_msg_id(data)
                    executed.append({"action": "send_sticker_library", "sticker_id": sid, "message_id": sent_mid})
                    if sent_mid:
                        sent_message_ids.append({"message_id": sent_mid, "action": "send_sticker_library", "label": "[表情包]"})
                    try:
                        sticker_library.record_use(sid, chat_key)
                    except Exception:
                        pass
                    _log(f"EXECUTED send_sticker_library id={sid} ({eff_role}@{chat_key})")
                else:
                    _rollback_meme_slot()
                    failed.append({"action": "send_sticker_library", "sticker_id": sid, "reason": err})
                    _log(f"FAILED send_sticker_library id={sid}: {err}")

        elif kind == "meme_save":
            if sticker_library is None:
                failed.append({"action": "collect_sticker", "reason": "表情包库未加载"})
                continue
            img_idx = act.get("img_idx")
            mid_arg = str(act.get("msg_id") or "").strip()
            s_url = str(act.get("url") or "").strip()
            raw_save = None
            if img_idx is not None and 1 <= int(img_idx) <= len(turn_img_list):
                raw_save = turn_img_list[int(img_idx) - 1]
            elif s_url:
                raw_save, err = download_public_image(s_url)
                if not raw_save:
                    failed.append({"action": "collect_sticker", "msg_id": mid_arg, "reason": err})
                    continue
            else:
                failed.append({"action": "collect_sticker", "reason": "图片数据不可用"})
                continue
            src_chat = ("group:" + gid if gid else "") if eff_is_group else ("dm:" + uid if uid else "")
            hint_val = str(act.get("hint") or "")
            max_lib = int(act.get("max_lib", 500))
            add_res = sticker_library.add_sticker_bytes(
                raw_save,
                source="chat",
                source_chat=src_chat,
                source_user=uid,
                hint=hint_val,
                max_library_size=max_lib,
                actor_role=eff_role,
            )
            if isinstance(add_res, dict) and add_res.get("ok"):
                st_entry = add_res.get("sticker") or {}
                executed.append(
                    {
                        "action": "collect_sticker",
                        "sticker_id": st_entry.get("id"),
                        "duplicate": bool(add_res.get("duplicate")),
                    }
                )
                _log(
                    f"EXECUTED collect_sticker id={st_entry.get('id')} dup={bool(add_res.get('duplicate'))} "
                    f"({eff_role}@{chat_key})"
                )
                if add_res.get("created") and bool(_plugin_setting("sticker_library", "auto_annotate", True)):
                    _enqueue_or_start_sticker_annotation(st_entry.get("id"), runtime_db_path=eff_rt_db)
            else:
                err_msg = (add_res.get("error") if isinstance(add_res, dict) else "") or "收藏表情包失败"
                failed.append({"action": "collect_sticker", "reason": str(err_msg)})
                _log(f"FAILED collect_sticker ({chat_key}): {err_msg}")

        elif kind == "ban":
            target_qq = str(act.get("target") or "").strip()
            dur = int(act.get("duration", 600))
            ok, _, err = call_api(
                "set_group_ban",
                {"group_id": int(gid), "user_id": int(target_qq), "duration": dur},
                timeout=4.0,
            )
            if ok:
                executed.append({"action": "group_ban", "target": target_qq, "duration": dur})
                _log(f"EXECUTED group_ban target={target_qq} dur={dur}s ({eff_role}@{chat_key})")
            else:
                failed.append({"action": "group_ban", "target": target_qq, "reason": err})
                _log(f"FAILED group_ban target={target_qq}: {err}")

        elif kind == "kick":
            target_qq = str(act.get("target") or "").strip()
            reject_add = bool(act.get("reject_add", False))
            ok, _, err = call_api(
                "set_group_kick",
                {"group_id": int(gid), "user_id": int(target_qq), "reject_add_request": reject_add},
                timeout=4.0,
            )
            if ok:
                executed.append({"action": "group_kick", "target": target_qq})
                _log(f"EXECUTED group_kick target={target_qq} ({eff_role}@{chat_key})")
            else:
                failed.append({"action": "group_kick", "target": target_qq, "reason": err})
                _log(f"FAILED group_kick target={target_qq}: {err}")

        elif kind == "card":
            target_qq = str(act.get("target") or "").strip()
            card_name = str(act.get("card") or "")
            ok, _, err = call_api(
                "set_group_card",
                {"group_id": int(gid), "user_id": int(target_qq), "card": card_name},
                timeout=4.0,
            )
            if ok:
                executed.append({"action": "group_card", "target": target_qq, "card": card_name})
                _log(f"EXECUTED group_card target={target_qq} card={card_name!r} ({eff_role}@{chat_key})")
            else:
                failed.append({"action": "group_card", "target": target_qq, "reason": err})

        elif kind in ("essence", "unessence"):
            mid = str(act.get("msg_id") or "").strip()
            ep = "set_essence_msg" if kind == "essence" else "delete_essence_msg"
            ok, _, err = call_api(ep, {"message_id": int(mid)}, timeout=4.0)
            if ok:
                executed.append({"action": kind, "msg_id": mid})
                _log(f"EXECUTED {ep} msg_id={mid} ({eff_role}@{chat_key})")
            else:
                failed.append({"action": kind, "msg_id": mid, "reason": err})

        elif kind in ("approve_join", "reject_join"):
            if group_requests is None:
                failed.append({"action": kind, "reason": "入群申请模块未加载"})
                continue
            req_id = act.get("req_id")
            req_gid = str(act.get("req_gid") or "")
            req_uid = str(act.get("req_user_id") or "")
            reason_arg = str(act.get("reason") or "")
            op_id = f"{eff_role}:{uid or gid}"
            try:
                dec = group_requests.execute_decision(
                    req_id,
                    approve=(kind == "approve_join"),
                    reason=reason_arg,
                    decision_source="bot_chat",
                    operator_id=op_id,
                    napcat_call=call_api,
                    db_path=eff_rt_db,
                )
            except Exception as exc:
                dec = {"ok": False, "error": str(exc)}
            if isinstance(dec, dict) and dec.get("ok"):
                executed.append(
                    {
                        "action": kind,
                        "request_id": str(req_id),
                        "group_id": req_gid,
                        "user_id": req_uid,
                    }
                )
                _log(f"EXECUTED {kind} id={req_id} g:{req_gid} u:{req_uid} ({eff_role}@{chat_key})")
            else:
                err_msg = (dec.get("error") if isinstance(dec, dict) else "") or "执行入群审批失败"
                failed.append({"action": kind, "request_id": str(req_id), "reason": str(err_msg)})
                _log(f"FAILED {kind} id={req_id}: {err_msg}")

    return {
        "executed": executed,
        "blocked": blocked,
        "failed": failed,
        "sent_message_ids": sent_message_ids,
        "notes": notes,
    }


def process_model_output(
    text,
    actor_role,
    is_group,
    group_id="",
    dm_user_id="",
    bot_qq_id="",
    admin_qq_ids=None,
    project_dir=_SCRIPT_DIR,
    policy=None,
    napcat_call=None,
    text_postprocessor=None,
    turn_images=None,
    is_global_admin=None,
    runtime_db_path=None,
):
    """Backward-compatible wrapper combining ``plan_model_output`` + ``execute_planned_actions``."""
    plan = plan_model_output(
        text,
        actor_role=actor_role,
        is_group=is_group,
        group_id=group_id,
        dm_user_id=dm_user_id,
        bot_qq_id=bot_qq_id,
        admin_qq_ids=admin_qq_ids,
        project_dir=project_dir,
        policy=policy,
        napcat_call=napcat_call,
        turn_images=turn_images,
        is_global_admin=is_global_admin,
        runtime_db_path=runtime_db_path,
    )
    prose = str(plan.get("prose") or "")
    if prose and text_postprocessor:
        prose = text_postprocessor(prose)
    prose = _strip_raw_cq_codes(prose)

    inline_cq_map = plan.get("inline_cq_map") or {}
    turn_nonce = str(plan.get("turn_nonce") or "")
    if inline_cq_map and turn_nonce:
        cq_restore_re = re.compile(rf"\x00QQCQ_{turn_nonce}_([0-9]+)\x00")
        used_idxs = set()

        def _restore_cq_once(m):
            idx = int(m.group(1))
            if idx in inline_cq_map and idx not in used_idxs:
                used_idxs.add(idx)
                return inline_cq_map[idx]
            return ""

        prose = cq_restore_re.sub(_restore_cq_once, prose)

    prose_stripped = prose.strip()
    reply_cq = str(plan.get("reply_cq") or "")
    if reply_cq:
        final_text = f"{reply_cq}{prose_stripped}" if prose_stripped else ""
    else:
        final_text = prose_stripped

    all_actions = list(plan.get("pre_text_actions") or ()) + list(plan.get("post_text_actions") or ())
    exec_res = execute_planned_actions(
        all_actions,
        context=plan.get("context"),
        napcat_call=napcat_call,
        allow_deferred_timer=True,
        has_prose_sent=bool(final_text),
    )

    executed = list(plan.get("inline_executed") or ()) + list(exec_res.get("executed") or ())
    blocked = list(plan.get("blocked") or ()) + list(exec_res.get("blocked") or ())
    failed = list(plan.get("failed") or ()) + list(exec_res.get("failed") or ())
    return {
        "final_text": final_text,
        "executed": executed,
        "blocked": blocked,
        "failed": failed,
        "any_action_executed": bool(executed),
    }


# ---------------------------------------------------------------------------
# Hard Gateway Enforcement Filter (runs in onebot-ws-guard.py)
# ---------------------------------------------------------------------------

def _parse_cq_params(param_str):
    return onebot_common.parse_cq_params(param_str)


def _is_qq_cdn_url(url):
    try:
        host = (urllib.parse.urlparse(str(url or "").strip()).hostname or "").strip().lower().rstrip(".")
    except Exception:
        return False
    return bool(host and any(host == suf.lstrip(".") or host.endswith(suf) for suf in _QQ_CDN_HOST_SUFFIXES))


def _parse_local_image_ref(raw_val):
    """Detect file:// URIs or local filesystem paths. Returns (is_local, fs_path)."""
    s = str(raw_val or "").strip()
    if not s:
        return False, ""
    low = s.lower()
    if low.startswith("file:"):
        try:
            parsed = urllib.parse.urlparse(s)
        except Exception:
            return True, ""
        # Reject remote/UNC file:// hosts (only empty or localhost allowed)
        if parsed.netloc and parsed.netloc.lower() not in ("", "localhost"):
            return True, ""
        fs_path = urllib.parse.unquote(parsed.path or "")
        if re.match(r"^/[A-Za-z]:[\\/]", fs_path):
            fs_path = fs_path[1:]
        return True, fs_path
    if low.startswith(("http://", "https://", "base64://")):
        return False, ""
    if s.startswith(("/", "\\", "~/", "~\\")) or s == "~" or _WIN_DRIVE_RE.match(s):
        return True, (os.path.expanduser(s) if s.startswith("~") else s)
    if "://" not in s and ("/" in s or "\\" in s or ".." in s):
        return True, s
    return False, ""


def _is_confined_local_image_path(fs_path, allowed_dirs=None, project_dir=_SCRIPT_DIR):
    """Strictly verify a local filesystem path stays inside allowed local image dirs with an image extension."""
    if not fs_path or "\x00" in fs_path:
        return False
    if os.name != "nt" and (_WIN_DRIVE_RE.match(fs_path) or fs_path.startswith("\\")):
        return False
    proj_real = os.path.realpath(project_dir or _SCRIPT_DIR)
    env_work_dir = str(bot_env._live_env().get("AGY_WORK_DIR") or "").strip()
    work_dir = os.path.realpath(env_work_dir or os.path.join(proj_real, "workspace"))
    if allowed_dirs is None:
        allowed_roots = [work_dir]
    else:
        allowed_roots = []
        for raw_d in allowed_dirs:
            ds_raw = str(raw_d or "").strip().replace("\\", "/")
            if not ds_raw or ds_raw.startswith("/"):
                continue
            ds = ds_raw.rstrip("/")
            if not ds or ".." in ds.split("/"):
                continue
            if not bot_permissions.is_safe_local_dir(ds, project_dir=proj_real):
                continue
            root_cand = os.path.realpath(os.path.join(proj_real, ds))
            try:
                if os.path.commonpath([os.path.normcase(proj_real), os.path.normcase(root_cand)]) != os.path.normcase(proj_real):
                    continue
            except ValueError:
                continue
            if os.path.normcase(root_cand) != os.path.normcase(proj_real) and root_cand not in allowed_roots:
                allowed_roots.append(root_cand)
            if ds == "workspace" and env_work_dir and work_dir not in allowed_roots:
                allowed_roots.append(work_dir)
    if not allowed_roots:
        return False

    if os.path.isabs(fs_path):
        candidates = [fs_path]
    else:
        candidates = [os.path.join(root, fs_path) for root in allowed_roots]
        proj_cand = os.path.join(proj_real, fs_path)
        if proj_cand not in candidates:
            candidates.append(proj_cand)
    for cand in candidates:
        try:
            real_p = os.path.realpath(cand)
        except OSError:
            continue
        ext = os.path.splitext(real_p)[1].lower()
        if ext not in ALLOWED_IMAGE_EXTS:
            continue
        for root in allowed_roots:
            try:
                if (
                    os.path.commonpath([os.path.normcase(root), os.path.normcase(real_p)])
                    == os.path.normcase(root)
                    and os.path.normcase(real_p) != os.path.normcase(root)
                ):
                    return True
            except ValueError:
                continue
    return False


def _proxy_safe_image_url_to_b64(url, timeout=6.0):
    """Download public/QQ-CDN image via IP-pinned redirect-safe client and return ``base64://...`` or None."""
    raw, _err = download_public_image(url, timeout=timeout, allow_fake_ip_qq_media=True)
    if not raw:
        return None
    return "base64://" + base64.b64encode(raw).decode("ascii")


def filter_outbound_onebot_send(
    obj,
    actor_role="member",
    group_id="",
    is_dm=False,
    is_repeat_follow=False,
    policy=None,
    is_global_admin=None,
    allow_control_tokens=False,
    _mention_budget=None,
):
    """Enforce bot_permissions on EVERY outbound OneBot send_*_msg request.

    - Converts authorized ``[CQ:reply,...]`` and ``[CQ:at,...]`` in string messages
      into canonical OneBot v11 segment arrays (so NapCat executes ONLY validated
      segments and treats all other text literally without CQ injection).
    - Blocks unauthorized ``at_all``, ``at_member``, ``reply_quote``, and ``image``
      segments/CQ codes.
    - Never permits raw ``file://`` local file CQ injection, unauthorized bare filenames,
      or out-of-workspace local image segments.

    Returns ``(new_obj, drop_entirely, audit_notes)``.
    """
    pol = policy if isinstance(policy, Mapping) else bot_permissions.load_policy()
    gid = "" if is_dm else str(group_id or "").strip()
    limits = bot_permissions.get_limits(pol, group_id=gid or None)
    max_at = int(limits.get("max_at_per_msg", 3))
    budget = _mention_budget if isinstance(_mention_budget, dict) else {"at_used": 0, "at_all_used": 0}
    notes = []

    def _ok(cap):
        return bot_permissions.is_allowed(
            cap,
            actor_role=actor_role,
            group_id=gid or None,
            is_dm=is_dm,
            policy=pol,
            is_global_admin=is_global_admin,
        )

    if not isinstance(obj, dict) or not isinstance(obj.get("params"), dict):
        return obj, True, ["blocked:invalid_params"]

    action = str(obj.get("action") or "").strip().lower()
    params = obj["params"]
    msg = params.get("message")

    # Hard gateway barrier: never allow NO_REPLY / FOLLOW_REPEAT / <|thought|> / quota notices out to QQ.
    is_priv_dm = bool(
        is_dm
        and (
            bool(is_global_admin)
            if is_global_admin is not None
            else (str(actor_role or "").strip().lower() == "admin")
        )
    )

    # Case 0: Merged-forward sends (send_group_forward_msg / send_private_forward_msg / send_forward_msg)
    if action in ("send_group_forward_msg", "send_private_forward_msg", "send_forward_msg"):
        nodes = params.get("messages")
        if not isinstance(nodes, (list, dict)):
            return obj, True, ["blocked:invalid_forward_nodes"]
        if (not allow_control_tokens) and _text_sanitize.is_blocked_outbound_control_message(
            nodes,
            privileged=is_priv_dm,
            allow_follow_repeat=False,
        ):
            return obj, True, ["blocked:silent_control_token"]

        inner_action = "send_private_msg" if is_dm else "send_group_msg"
        fwd_changed = isinstance(nodes, dict)

        def _filter_forward_nodes(raw_nodes, depth=0):
            nonlocal fwd_changed
            if depth > 4:
                notes.append("blocked:forward_depth")
                fwd_changed = True
                return [], False
            nlist = [raw_nodes] if isinstance(raw_nodes, dict) else (raw_nodes if isinstance(raw_nodes, list) else [])
            kept = []
            for nd in nlist:
                if not isinstance(nd, dict):
                    fwd_changed = True
                    notes.append("blocked:forward_non_node")
                    continue
                if str(nd.get("type") or "").strip().lower() != "node" or not isinstance(nd.get("data"), dict):
                    fwd_changed = True
                    notes.append("blocked:forward_non_node")
                    continue
                ndt = dict(nd["data"])
                payload_keys = [k for k in ("content", "message") if ndt.get(k) is not None]
                if not payload_keys:
                    fwd_changed = True
                    notes.append("blocked:forward_node_ref")
                    continue
                node_valid = True
                for pk in payload_keys:
                    sub_val = ndt[pk]
                    is_nested_node = (
                        isinstance(sub_val, dict)
                        and str(sub_val.get("type") or "").strip().lower() == "node"
                    ) or (
                        isinstance(sub_val, list)
                        and any(
                            isinstance(x, dict) and str(x.get("type") or "").strip().lower() == "node"
                            for x in sub_val
                        )
                    )
                    if is_nested_node:
                        sub_items = [sub_val] if isinstance(sub_val, dict) else sub_val
                        only_nodes = [
                            x for x in sub_items
                            if isinstance(x, dict) and str(x.get("type") or "").strip().lower() == "node"
                        ]
                        non_nodes = [
                            x for x in sub_items
                            if not (isinstance(x, dict) and str(x.get("type") or "").strip().lower() == "node")
                        ]
                        nested_kept, nested_abort = _filter_forward_nodes(only_nodes, depth + 1)
                        if nested_abort:
                            return [], True
                        if non_nodes:
                            f_obj, f_drop, f_notes = filter_outbound_onebot_send(
                                {"action": inner_action, "params": {"message": non_nodes}},
                                actor_role=actor_role,
                                group_id=gid,
                                is_dm=is_dm,
                                is_repeat_follow=is_repeat_follow,
                                policy=pol,
                                is_global_admin=is_global_admin,
                                allow_control_tokens=allow_control_tokens,
                                _mention_budget=budget,
                            )
                            notes.extend(f_notes)
                            if "blocked:silent_control_token" in f_notes:
                                return [], True
                            if not f_drop:
                                non_filtered = (f_obj.get("params") or {}).get("message")
                                if isinstance(non_filtered, list):
                                    nested_kept = nested_kept + non_filtered
                            fwd_changed = True
                        if not nested_kept:
                            node_valid = False
                            fwd_changed = True
                            break
                        if nested_kept != sub_val:
                            ndt[pk] = nested_kept
                            fwd_changed = True
                    else:
                        f_obj, f_drop, f_notes = filter_outbound_onebot_send(
                            {"action": inner_action, "params": {"message": sub_val}},
                            actor_role=actor_role,
                            group_id=gid,
                            is_dm=is_dm,
                            is_repeat_follow=is_repeat_follow,
                            policy=pol,
                            is_global_admin=is_global_admin,
                            allow_control_tokens=allow_control_tokens,
                            _mention_budget=budget,
                        )
                        notes.extend(f_notes)
                        if "blocked:silent_control_token" in f_notes:
                            return [], True
                        if f_drop:
                            node_valid = False
                            fwd_changed = True
                            break
                        new_sub = (f_obj.get("params") or {}).get("message")
                        if new_sub != sub_val:
                            ndt[pk] = new_sub
                            fwd_changed = True
                if node_valid:
                    kept.append({"type": "node", "data": ndt})
            return kept, False

        kept_nodes, abort_silent = _filter_forward_nodes(nodes, depth=0)
        if abort_silent:
            return obj, True, ["blocked:silent_control_token"]
        if not kept_nodes:
            return obj, True, notes or ["blocked:empty_forward_nodes"]
        if not fwd_changed:
            return obj, False, notes
        new_obj = dict(obj)
        new_params = dict(params)
        new_params["messages"] = kept_nodes
        new_obj["params"] = new_params
        return new_obj, False, notes

    if (not allow_control_tokens) and msg is not None and _text_sanitize.is_blocked_outbound_control_message(
        msg,
        privileged=is_priv_dm,
        allow_follow_repeat=False,
    ):
        return obj, True, ["blocked:silent_control_token"]

    # Case 1: String message (e.g. normal reply from cc-connect)
    if isinstance(msg, str):
        if "[CQ:" not in msg:
            return obj, False, notes

        segments = []
        reply_seg = None
        pos = 0
        for m in CQ_CODE_RE.finditer(msg):
            if m.start() > pos:
                chunk = msg[pos : m.start()]
                if chunk:
                    segments.append({"type": "text", "data": {"text": chunk}})
            pos = m.end()

            ctype = m.group(1).strip().lower()
            cdata = _parse_cq_params(m.group(2) or "")

            if ctype == "at":
                qq = str(cdata.get("qq") or "").strip().lower()
                if qq == "all":
                    if _ok("at_all") and budget["at_all_used"] < 1:
                        budget["at_all_used"] += 1
                        segments.append({"type": "at", "data": {"qq": "all"}})
                    else:
                        notes.append("blocked:at_all")
                elif _QQ_NUM_RE.match(qq):
                    if _ok("at_member") and budget["at_used"] < max_at:
                        budget["at_used"] += 1
                        segments.append({"type": "at", "data": {"qq": qq}})
                    else:
                        notes.append(f"blocked:at_member:{qq}")
                else:
                    notes.append("blocked:at_invalid")

            elif ctype == "reply":
                rid = str(cdata.get("id") or "").strip()
                if _MSG_ID_RE.match(rid) and _ok("reply_quote"):
                    if reply_seg is None:
                        reply_seg = {"type": "reply", "data": {"id": rid}}
                else:
                    notes.append("blocked:reply_quote")

            elif ctype == "image":
                fval = str(cdata.get("file") or cdata.get("url") or "").strip()
                # Never allow local file:// injection via raw CQ strings
                is_loc, _ = _parse_local_image_ref(fval)
                if is_loc:
                    notes.append("blocked:cq_local_file_image")
                elif fval.lower().startswith(("http://", "https://")):
                    url_allowed = _ok("send_image_url") or (
                        _is_qq_cdn_url(fval) and _ok("send_sticker_reply")
                    )
                    b64_uri = _proxy_safe_image_url_to_b64(fval) if url_allowed else None
                    if b64_uri:
                        segments.append({"type": "image", "data": {"file": b64_uri}})
                    else:
                        notes.append("blocked:send_image_url")
                elif fval.lower().startswith("base64://"):
                    if _ok("send_image_local") or _ok("send_image_url") or _ok("send_sticker_reply"):
                        segments.append({"type": "image", "data": {"file": fval}})
                    else:
                        notes.append("blocked:send_image_b64")
                else:
                    notes.append("blocked:cq_image_unknown")
            else:
                # Any other raw CQ code is stripped for security
                notes.append(f"blocked:cq_{ctype}")

        if pos < len(msg):
            tail = msg[pos:]
            if tail:
                segments.append({"type": "text", "data": {"text": tail}})

        if reply_seg is not None:
            segments.insert(0, reply_seg)

        # Ensure non-empty meaningful content remains
        has_content = any(
            (s.get("type") != "text" and s.get("type") != "reply")
            or (
                s.get("type") == "text"
                and str((s.get("data") if isinstance(s.get("data"), dict) else {}).get("text", "")).strip()
            )
            for s in segments
        )
        if not has_content:
            return obj, True, notes

        # Re-check post-strip reconstructed segments so unknown CQ tag-splitting
        # (e.g. "NO_[CQ:foo]REPLY" -> ["NO_", "REPLY"]) can NEVER smuggle control tokens or <thought>!
        if (not allow_control_tokens) and _text_sanitize.is_blocked_outbound_control_message(
            segments,
            privileged=is_priv_dm,
            allow_follow_repeat=False,
        ):
            return obj, True, ["blocked:silent_control_token"]

        new_obj = dict(obj)
        new_params = {k: v for k, v in params.items() if k != "auto_escape"}
        new_params["message"] = segments
        new_obj["params"] = new_params
        return new_obj, False, notes

    # Case 2: Segment array OR single-segment dict (normalize dict -> [dict], fail-closed)
    if isinstance(msg, (list, dict)):
        was_single_dict = isinstance(msg, dict)
        msg_list = [msg] if was_single_dict else msg
        filtered = []
        changed = was_single_dict
        for seg in msg_list:
            if not isinstance(seg, dict):
                changed = True
                notes.append("blocked:seg_non_dict")
                continue
            st = str(seg.get("type") or "").strip().lower()
            dt = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if st == "at":
                qq = str(dt.get("qq") or "").strip().lower()
                if qq == "all":
                    if _ok("at_all") and budget["at_all_used"] < 1:
                        budget["at_all_used"] += 1
                        filtered.append(seg)
                    else:
                        changed = True
                        notes.append("blocked:at_all")
                elif _QQ_NUM_RE.match(qq):
                    if _ok("at_member") and budget["at_used"] < max_at:
                        budget["at_used"] += 1
                        filtered.append(seg)
                    else:
                        changed = True
                        notes.append(f"blocked:at_member:{qq}")
                else:
                    changed = True
                    notes.append("blocked:at_invalid")
            elif st == "reply":
                if _ok("reply_quote"):
                    filtered.append(seg)
                else:
                    changed = True
                    notes.append("blocked:reply_quote")
            elif st == "image":
                fval = str(dt.get("file") or "").strip()
                uval = str(dt.get("url") or "").strip()
                vals = [v for v in (fval, uval) if v]
                target_val = fval or uval
                is_local_any = any(_parse_local_image_ref(v)[0] for v in vals)

                if is_local_any:
                    if is_repeat_follow or not _ok("send_image_local"):
                        changed = True
                        notes.append("blocked:send_image_local")
                    else:
                        allowed_local_dirs = limits.get("allowed_local_image_dirs")
                        all_ok = True
                        for v in vals:
                            is_loc, fs_p = _parse_local_image_ref(v)
                            if is_loc:
                                if not _is_confined_local_image_path(fs_p, allowed_dirs=allowed_local_dirs):
                                    all_ok = False
                                    break
                            elif "://" in v:
                                # Reject mixed local-file + remote/non-local URI segments so NapCat never fetches raw URLs
                                all_ok = False
                                break
                        if all_ok:
                            filtered.append(seg)
                        else:
                            changed = True
                            notes.append("blocked:local_file_image")
                elif is_repeat_follow:
                    http_vals = [v for v in vals if v.lower().startswith(("http://", "https://"))]
                    non_http_ok = all(
                        v.lower().startswith("base64://")
                        or ("://" not in v and bool(_SAFE_MEDIA_FILENAME_RE.match(v)) and ".." not in v)
                        for v in vals
                        if not v.lower().startswith(("http://", "https://"))
                    )
                    if _ok("send_sticker_reply") and non_http_ok and vals:
                        if http_vals:
                            # Proxy-download via IP-pinned redirect-safe client so NapCat never fetches raw URLs
                            b64_uri = _proxy_safe_image_url_to_b64(http_vals[0])
                            if b64_uri:
                                new_dt = {k: v for k, v in dt.items() if k not in ("file", "url")}
                                new_dt["file"] = b64_uri
                                filtered.append({"type": "image", "data": new_dt})
                                changed = True
                            else:
                                changed = True
                                notes.append("blocked:send_sticker_reply")
                        else:
                            filtered.append(seg)
                    else:
                        changed = True
                        notes.append("blocked:send_sticker_reply")
                elif any(v.lower().startswith(("http://", "https://")) for v in vals):
                    http_vals = [v for v in vals if v.lower().startswith(("http://", "https://"))]
                    all_allowed = all(
                        _ok("send_image_url") or (_is_qq_cdn_url(v) and _ok("send_sticker_reply"))
                        for v in http_vals
                    )
                    b64_uri = _proxy_safe_image_url_to_b64(http_vals[0]) if (all_allowed and http_vals) else None
                    if all_allowed and b64_uri:
                        new_dt = {k: v for k, v in dt.items() if k not in ("file", "url")}
                        new_dt["file"] = b64_uri
                        filtered.append({"type": "image", "data": new_dt})
                        changed = True
                    else:
                        changed = True
                        notes.append("blocked:send_image_url")
                elif target_val.lower().startswith("base64://"):
                    if (
                        _ok("send_image_local")
                        or _ok("send_image_url")
                        or _ok("send_sticker_reply")
                        or _ok("send_sticker_library")
                    ):
                        if "url" in dt or not fval.lower().startswith("base64://"):
                            new_dt = {k: v for k, v in dt.items() if k not in ("file", "url")}
                            new_dt["file"] = target_val
                            filtered.append({"type": "image", "data": new_dt})
                            changed = True
                        else:
                            filtered.append(seg)
                    else:
                        changed = True
                        notes.append("blocked:send_image_b64")
                else:
                    # Block unauthorized bare-filename or unknown-scheme image segments (Fail-Closed)
                    changed = True
                    notes.append("blocked:send_image_bare_filename")
            elif st in ("text", "face"):
                filtered.append(seg)
            elif st == "mface":
                murl = str(dt.get("url") or "").strip()
                if not _ok("send_sticker_reply"):
                    changed = True
                    notes.append("blocked:seg_mface")
                elif murl:
                    # SYS-M2: proxy mface url via IP-pinned download_safe_public_bytes -> base64:// image,
                    # or strip url on download failure so NapCat never fetches raw untrusted URLs.
                    b64_uri = _proxy_safe_image_url_to_b64(murl)
                    if b64_uri:
                        new_dt = {"file": b64_uri, "sub_type": 1}
                        if dt.get("summary"):
                            new_dt["summary"] = dt["summary"]
                        filtered.append({"type": "image", "data": new_dt})
                        changed = True
                    else:
                        stripped_dt = {k: v for k, v in dt.items() if k != "url"}
                        changed = True
                        if stripped_dt.get("emoji_id") and stripped_dt.get("key"):
                            filtered.append({"type": "mface", "data": stripped_dt})
                            notes.append("stripped:mface_url")
                        else:
                            notes.append("blocked:seg_mface")
                else:
                    filtered.append(seg)
            else:
                # Fail-closed: strip any unknown/dangerous segment type (file, record, video, json, forward, etc.)
                changed = True
                notes.append(f"blocked:seg_{st or 'unknown'}")

        has_content_2 = any(
            (s.get("type") != "text" and s.get("type") != "reply")
            or (
                s.get("type") == "text"
                and str((s.get("data") if isinstance(s.get("data"), dict) else {}).get("text", "")).strip()
            )
            for s in filtered
        )
        if not filtered or not has_content_2:
            return obj, True, notes
        if changed and (not allow_control_tokens) and _text_sanitize.is_blocked_outbound_control_message(
            filtered,
            privileged=is_priv_dm,
            allow_follow_repeat=False,
        ):
            return obj, True, ["blocked:silent_control_token"]
        if not changed:
            return obj, False, notes
        new_obj = dict(obj)
        new_params = dict(params)
        new_params["message"] = filtered
        new_obj["params"] = new_params
        return new_obj, False, notes

    # Fail-closed on unexpected message payload types (neither str, list, nor dict)
    if msg is not None:
        return obj, True, ["blocked:invalid_message_type"]
    return obj, False, notes

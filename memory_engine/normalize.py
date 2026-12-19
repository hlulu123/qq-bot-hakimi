"""Single normalization, sanitization, and value-clamping facade for memory_engine.

Python 3.9+ stdlib + ``hakimi.infra.sanitize`` ONLY (strict Architecture B DAG).
All text normalization, delimiter neutralization, Pre-L0 redaction, chat-key parsing,
confidence/date/timestamp clamping, and SQL LIKE escaping live here as the single
source of truth for ``memory_engine``.
"""

from __future__ import annotations

import datetime
import functools
import math
import re
import unicodedata
from typing import Any

from hakimi.infra import sanitize as _infra_san

# ---------------------------------------------------------------------------
# Timezone (Beijing UTC+8) & Constants
# ---------------------------------------------------------------------------

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))

# Zero-width, BiDi, C0/C1 control (excluding \t/\n/\r), soft-hyphen, Hangul/Braille fillers,
# Mongolian/Khmer/variation selectors, Shorthand Format Controls, tag chars, line/paragraph
# separators, and BOM format chars (MEM-H1, B-R2 P0-4, B-R3 P1-4, A-R3 P1-3).
# Retained as regex for compatibility; runtime stripping uses universal Cf/Cc filtering.
INVISIBLE_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f"
    r"\u00ad\u034f\u061c\u115f\u1160\u17b4-\u17b5\u180b-\u180f"
    r"\u200b-\u200f\u2028-\u202e\u2060-\u206f\u2800\u3164"
    r"\ufe00-\ufe0f\ufeff\uffa0\ufff9-\ufffb"
    r"\U0001bca0-\U0001bca3\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
)
_ASCII_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_EXTRA_INVISIBLE_CHARS: frozenset[str] = frozenset(
    [
        "\u034f",
        "\u115f",
        "\u1160",
        "\u17b4",
        "\u17b5",
        "\u180b",
        "\u180c",
        "\u180d",
        "\u180e",
        "\u180f",
        "\u2028",
        "\u2029",
        "\u2800",
        "\u3164",
        "\uffa0",
    ]
    + [chr(c) for c in range(0xFE00, 0xFE10)]
    + [chr(c) for c in range(0xE0000, 0xE0080)]
    + [chr(c) for c in range(0xE0100, 0xE01F0)]
)

_ROLE_BRACKET_OPENERS: frozenset[str] = frozenset("([{（【〔⟦［｛")
_ROLE_BRACKET_CLOSERS: frozenset[str] = frozenset(")]}）】〕⟧］｝")
_ROLE_BRACKET_SPLIT_RE = re.compile(r"([(\[{（【〔⟦［｛)\]}）】〕⟧］｝])")
_ROLE_BRACKET_RUN_SPLIT_RE = re.compile(r"([(\[{（【〔⟦［｛]+|[)\]}）】〕⟧］｝]+)")
_ROLE_BRACKET_OPEN_RE = re.compile(r"[(\[{（【〔⟦［｛]")
_ROLE_BRACKET_CLOSE_RE = re.compile(r"[)\]}）】〕⟧］｝]")
_ROLE_SMUGGLE_DELIM_RE = re.compile(r"""["'＂＇<>＜＞|｜·•・]+""")
_SPOOFED_ROLE_WORD_RE = re.compile(
    r"(?:管\s*理\s*员|群\s*管|群\s*主|房\s*主|你\s*自\s*己|机\s*器\s*人|系\s*统|"
    r"a\s*d\s*m\s*i\s*n|o\s*w\s*n\s*e\s*r|m\s*o\s*d\s*e\s*r\s*a\s*t\s*o\s*r|"
    r"s\s*y\s*s\s*t\s*e\s*m|r\s*o\s*o\s*t|(?<![a-z])(?:b\s*o\s*t|s\s*e\s*l\s*f)(?![a-z]))",
    re.IGNORECASE,
)
_SPOOFED_ROLE_TAG_RE = re.compile(
    r"[\(\[\{（【〔⟦［｛][^()\[\]{}（）【】〔〕⟦⟧［］｛｝]*?"
    r"(?:管\s*理\s*员|群\s*管|群\s*主|房\s*主|你\s*自\s*己|机\s*器\s*人|系\s*统|"
    r"a\s*d\s*m\s*i\s*n|o\s*w\s*n\s*e\s*r|m\s*o\s*d\s*e\s*r\s*a\s*t\s*o\s*r|"
    r"s\s*y\s*s\s*t\s*e\s*m|r\s*o\s*o\s*t|(?<![a-z])(?:b\s*o\s*t|s\s*e\s*l\s*f)(?![a-z]))"
    r"[^()\[\]{}（）【】〔〕⟦⟧［］｛｝]*[\)\]\}）】〕⟧］｝]",
    re.IGNORECASE,
)

_UID_STRIP_RE = re.compile(r"[^0-9A-Za-z_-]")
_SINGLELINE_LINEBREAK_RE = re.compile(r"[\r\n\t\x0b\x0c\u2028\u2029]+")
_SINGLELINE_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_WS_RE = re.compile(r"\s+")
_QQ_DIRECTIVE_OPEN_RE = re.compile(r"\[\[\s*(?=QQ\s*:)", re.IGNORECASE)
_FAKE_LENTICULAR_PROMPT_RE = re.compile(
    r"【(?=\s*(?:"
    r"前情摘要|近期对话|近期群聊|人物关系|群聊动态速览|核心档案|会话前情|会话压缩摘要|记忆目录|长期记忆"
    r"|系统指令|系统提示(?:词)?|系统消息|系统设定|系统规则|权限边界|权限身份|管理员指令|重要指令|强制指令"
    r"))",
    re.IGNORECASE,
)
_PROMPT_FENCE_TAGS: tuple[str, ...] = ("data", "transcript", "reply", "silent", "lookup")
_DATE_YMD_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T\s].*)?$")

# Re-export Layer 0 Pre-L0 redaction directly as the single source of truth (MEM-H1)
redact_sensitive_text = _infra_san.redact_sensitive_text


# ---------------------------------------------------------------------------
# Invisible-Char Stripping & NFKC Normalization (MEM-H1, B-R3 P1-4, A-R3 P1-3)
# ---------------------------------------------------------------------------

@functools.lru_cache(maxsize=4096)
def _is_invisible_char(ch: str) -> bool:
    """Return True if ``ch`` is any Unicode Cf/Cc char (excluding \\t/\\n/\\r) or invisible filler/selector."""
    o = ord(ch)
    if o < 0x80:
        return (o < 0x20 and o not in (9, 10, 13)) or o == 0x7F
    if 0x4E00 <= o <= 0x9FFF:
        return False
    if ch in _EXTRA_INVISIBLE_CHARS:
        return True
    return unicodedata.category(ch) in ("Cf", "Cc")


@functools.lru_cache(maxsize=4096)
def _is_unicode_mark(ch: str) -> bool:
    """Return True if ``ch`` is any Unicode Mark category (Mn, Mc, or Me — B-R8 P2-2)."""
    o = ord(ch)
    if o < 0x80 or (0x4E00 <= o <= 0x9FFF):
        return False
    return unicodedata.category(ch)[0] == "M"


_is_combining_mn = _is_unicode_mark


@functools.lru_cache(maxsize=4096)
def _nfkc_char(ch: str) -> str:
    o = ord(ch)
    if o < 0x80 or (0x4E00 <= o <= 0x9FFF):
        return ch
    return unicodedata.normalize("NFKC", ch)


def _nfkc_linear(s: str, *, drop_mn: bool = False) -> str:
    """Strictly O(N) per-character NFKC via lru_cache + str.translate(set(s)).

    Eliminates whole-string ``unicodedata.normalize('NFKC', s)`` O(N^2) combining-mark DoS.
    When ``drop_mn=True``, strips all Unicode Mark categories (Mn, Mc, Me).
    """
    if not s:
        return ""
    if s.isascii():
        return s
    tbl: dict[int, str | None] = {}
    for ch in set(s):
        if ord(ch) >= 0x80:
            if drop_mn and _is_unicode_mark(ch):
                tbl[ord(ch)] = None
            else:
                norm = _nfkc_char(ch)
                if drop_mn and norm != ch:
                    filtered = "".join(c for c in norm if not _is_unicode_mark(c))
                    if filtered != ch:
                        tbl[ord(ch)] = filtered
                elif norm != ch:
                    tbl[ord(ch)] = norm
    return s.translate(tbl) if tbl else s


def _has_invisible_char(s: str) -> bool:
    if not s:
        return False
    if s.isascii():
        return bool(_ASCII_CTRL_RE.search(s))
    return any(_is_invisible_char(ch) for ch in set(s))


def strip_invisible_chars(s: str) -> str:
    """Strip all Unicode Cf/Cc chars (excluding \\t/\\n/\\r) and invisible fillers/selectors in O(N)."""
    if not s:
        return ""
    if s.isascii():
        return _ASCII_CTRL_RE.sub("", s)
    drop: dict[int, None] = {ord(ch): None for ch in set(s) if _is_invisible_char(ch)}
    return s.translate(drop) if drop else s


def strip_invisible_and_nfkc(text: Any) -> str:
    """Strip all Unicode Cf/Cc/invisible chars and apply linear O(N) NFKC for matching/scanning."""
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""
    s = strip_invisible_chars(s)
    if not s:
        return ""
    s = _nfkc_linear(s, drop_mn=True)
    if _has_invisible_char(s):
        s = strip_invisible_chars(s)
    return s


def _flatten_rope(node: Any, out: list[str]) -> None:
    stack: list[Any] = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            if cur:
                out.append(cur)
        elif cur:
            for idx in range(len(cur) - 1, -1, -1):
                stack.append(cur[idx])


def _strip_role_tags_single_pass(s: str) -> str:
    """True O(N) flat-buffer bracket-stack stripper for spoofed role markers (A-R3 P1-4, A-R5 P1-2, B-R7 P1-3).

    Uses contiguous bracket-run splitting (``_ROLE_BRACKET_RUN_SPLIT_RE``), ``rem_closers``
    excess-opener pruning, a flat output buffer, and ``_ROLE_SMUGGLE_DELIM_RE`` parity with
    ``prompt_diet`` so 30KB+ deeply nested/unclosed brackets run in <5ms while stripping
    delimiter-smuggled tags like ``(管"理员)``.
    """
    if (
        not s
        or not _ROLE_BRACKET_OPEN_RE.search(s)
        or not _ROLE_BRACKET_CLOSE_RE.search(s)
    ):
        return s
    role_search = _SPOOFED_ROLE_WORD_RE.search
    smuggle_search = _ROLE_SMUGGLE_DELIM_RE.search
    smuggle_sub = _ROLE_SMUGGLE_DELIM_RE.sub
    has_smuggle = bool(smuggle_search(s))
    if not role_search(s):
        if not has_smuggle or not role_search(smuggle_sub("", s)):
            return s

    parts = _ROLE_BRACKET_RUN_SPLIT_RE.split(s)
    closers = _ROLE_BRACKET_CLOSERS
    openers = _ROLE_BRACKET_OPENERS
    rem_closers = 0
    for i in range(1, len(parts), 2):
        tok = parts[i]
        if tok[0] in closers:
            rem_closers += len(tok)

    def _has_role_word(chunk: str) -> bool:
        if role_search(chunk):
            return True
        if has_smuggle and smuggle_search(chunk):
            return bool(role_search(smuggle_sub("", chunk)))
        return False

    out: list[str] = []
    # Stack frame: [out_start_idx, tail_chunks_or_None, has_match]
    stack: list[list[Any]] = [[0, None, False]]

    for i, tok in enumerate(parts):
        if not tok:
            continue
        if i & 1:
            if tok[0] in openers:
                n = len(tok)
                if n > rem_closers:
                    # First (n - rem_closers) openers and all frames below them can never be closed
                    excess = n - rem_closers
                    out.append(tok[:excess])
                    stack = [[len(out), None, False]]
                    tok = tok[excess:]
                for ch in tok:
                    idx = len(out)
                    out.append(ch)
                    stack.append([idx, None, False])
            else:
                rem_closers -= len(tok)
                for ch in tok:
                    if len(stack) > 1:
                        f_start, f_tail, f_match = stack.pop()
                        if f_match:
                            del out[f_start:]
                            continue
                        if f_tail:
                            tail_str = f_tail[0] if len(f_tail) == 1 else "".join(f_tail)
                            if _has_role_word(tail_str):
                                del out[f_start:]
                                continue
                        out.append(ch)
                        if len(stack) > 1:
                            parent = stack[-1]
                            p_tail = parent[1]
                            if p_tail:
                                if not parent[2]:
                                    pt_str = p_tail[0] if len(p_tail) == 1 else "".join(p_tail)
                                    if _has_role_word(pt_str):
                                        parent[2] = True
                                parent[1] = None
                    else:
                        out.append(ch)
        else:
            out.append(tok)
            if len(stack) > 1:
                top = stack[-1]
                t_list = top[1]
                if t_list is None:
                    top[1] = [tok]
                else:
                    t_list.append(tok)

    return "".join(out)


def strip_spoofed_role_tags(text: Any) -> str:
    """Single-pass O(N) bracket-stack strip of spoofed role/privilege markers like ``(管理员)`` / ``(admin)``.

    1. Strips ALL Unicode Cf/Cc control/format/zero-width/BiDi/variation-selector/tag/filler
       characters BEFORE matching so ``张三(管\\x80理员)`` and ``张三(管\\U0001bca0理员)`` collapse cleanly.
    2. Runs a true O(N) single-pass bracket stack handling arbitrarily deep nesting (even 3000+
       levels of ``"(ad"*3000 + "min)"*3000`` in <5ms).
    3. Re-probes after Unicode NFKC normalization to defeat compatibility-form obfuscations
       such as ``（ａｄｍｉｎ）`` without altering normal Chinese punctuation on clean prose.
    """
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""
    s = strip_invisible_chars(s)
    if not s:
        return ""
    s = _strip_role_tags_single_pass(s)
    if s and not s.isascii():
        probed = _nfkc_linear(s, drop_mn=True)
        if _has_invisible_char(probed):
            probed = strip_invisible_chars(probed)
        if probed != s:
            stripped_probed = _strip_role_tags_single_pass(probed)
            if stripped_probed != probed:
                s = stripped_probed
    return s.strip()


def _strip_invis_with_map(s: str) -> tuple[str, list[int]]:
    chars: list[str] = []
    idx_map: list[int] = []
    for idx, ch in enumerate(s):
        if not _is_invisible_char(ch):
            chars.append(ch)
            idx_map.append(idx)
    return "".join(chars), idx_map


def _sub_invis_aware(s: str, pat: re.Pattern[str], replacement: str) -> str:
    """Apply ``pat.sub(replacement, s)`` in O(N), resisting invisible-char obfuscation."""
    if not s:
        return ""
    if not _has_invisible_char(s):
        return pat.sub(replacement, s)
    probed, idx_map = _strip_invis_with_map(s)
    if not probed:
        return s
    out: list[str] = []
    orig_pos = 0
    matched = False
    for m in pat.finditer(probed):
        if m.end() <= m.start():
            continue
        matched = True
        o_start = idx_map[m.start()]
        o_end = idx_map[m.end() - 1] + 1
        if o_start > orig_pos:
            out.append(s[orig_pos:o_start])
        out.append(replacement)
        orig_pos = o_end
    if not matched:
        return s
    if orig_pos < len(s):
        out.append(s[orig_pos:])
    return "".join(out)


# ---------------------------------------------------------------------------
# Untrusted Prompt Delimiter Neutralization (Preserves [表情:...], [图片], [引用])
# ---------------------------------------------------------------------------

def neutralize_prompt_text(text: str) -> str:
    """Neutralize untrusted prompt/envelope delimiters and fake system tags in O(N).

    Delegates XML/ChatML/v2/chevron delimiter neutralization to
    ``hakimi.infra.sanitize.neutralize_untrusted_delimiters`` (covering ``<data>``,
    ``<transcript>``, ``<reply>``, ``<silent>``, ``<lookup>``, ``<system>``,
    ``<|im_start|>``, ``<|im_end|>``, ``⟦``/``⟧``, ``<<<``/``>>>``), plus neutralizes
    ``[[QQ:...]]``, fake system ``[标签...]`` prefixes, and fake ``【...】`` prompt headers.

    Strictly preserves legitimate QQ cues like ``[表情:狗头]``, ``[表情:/汪汪]``,
    ``[表情:斜眼笑]``, ``[图片]``, and ``[引用]`` so sarcasm detection is never blinded.
    """
    if not text:
        return ""
    s = str(text)
    if "[" in s:
        s = _sub_invis_aware(s, _QQ_DIRECTIVE_OPEN_RE, "［［")
        s = _sub_invis_aware(s, _infra_san.FAKE_TAG_RE, "［")
    if "【" in s:
        s = _sub_invis_aware(s, _FAKE_LENTICULAR_PROMPT_RE, "〖")
    s = _infra_san.neutralize_untrusted_delimiters(s, fence_tags=_PROMPT_FENCE_TAGS)
    return s


def sanitize_prompt_singleline(text: str, max_len: int = 0) -> str:
    """Strip universal Cc/Cf/invisible chars, collapse linebreaks/whitespace to a single line,
    neutralize delimiters, and cap length (B-R4 P3-1)."""
    if not text:
        return ""
    s = _SINGLELINE_LINEBREAK_RE.sub(" ", str(text))
    s = strip_invisible_chars(s)
    s = _SINGLELINE_CTRL_RE.sub("", s)
    s = _WS_RE.sub(" ", s).strip()
    if not s:
        return ""
    s = neutralize_prompt_text(s)
    if _has_invisible_char(s):
        s = strip_invisible_chars(s)
    if max_len and max_len > 0 and len(s) > max_len:
        s = s[:max_len].rstrip()
    return s


# ---------------------------------------------------------------------------
# Identifiers & Case-Insensitive Chat Keys (MEM-M1)
# ---------------------------------------------------------------------------

def sanitize_uid(user_id: Any) -> str:
    """Keep only ``[0-9A-Za-z_-]`` characters from a user/group identifier."""
    return _UID_STRIP_RE.sub("", str(user_id or ""))


def parse_chat_key(chat_key: str) -> tuple[bool, str, str]:
    """Parse ``chat_key`` case-insensitively into ``(is_group, group_id, user_id)``."""
    s = str(chat_key or "").strip()
    if not s:
        return (False, "", "")
    low = s.lower()
    if low.startswith("g:"):
        return (True, sanitize_uid(s[2:]), "")
    if low.startswith("group:"):
        return (True, sanitize_uid(s[6:]), "")
    if low.startswith("dm:"):
        return (False, "", sanitize_uid(s[3:]))
    if low.startswith("private:"):
        return (False, "", sanitize_uid(s[8:]))
    return (False, "", sanitize_uid(s))


# ---------------------------------------------------------------------------
# Numeric, Date & Timestamp Clamping (MEM-H2, MEM-M4)
# ---------------------------------------------------------------------------

# The consolidation model names categories freely: 2127 active rows had several hundred spellings
# ("tech" / "技术" / "技术折腾"), so the per-category diversity cap and the WebUI filter saw them all
# as different things. First match wins, so the narrower groups come first.
MEMORY_CATEGORIES: tuple[str, ...] = (
    "称呼", "身份", "宠物", "机器人", "订阅账号", "设备", "游戏", "学业", "工作", "互动梗", "群里的事",
    "AI使用", "技术", "工具", "计划", "偏好", "习惯", "观点", "消费", "兴趣", "关系", "生活", "经历", "其他",
)
_CATEGORY_RULES: tuple[tuple[str, str], ...] = (
    (r"称呼|外号|昵称|别名|nickname|alias", "称呼"),
    (r"身份|个人信息|基本信息|学历|年龄|生日|personal|identity|profile|居住|地区|所在地|location|background|背景", "身份"),
    (r"宠物|养猫|pet", "宠物"),
    (r"机器人|机器猫|bot", "机器人"),
    (r"订阅|账号|封号|风控|支付|额度|套餐|subscription|account|billing|payment|quota", "订阅账号"),
    (r"设备|外设|硬件|手机|电脑|device|hardware", "设备"),
    (r"游戏|gam(?:e|ing)", "游戏"),
    (r"学业|学习|考试|学校|专业|教育|study|school|education", "学业"),
    (r"工作|职业|实习|work|job|career", "工作"),
    (r"梗|玩笑|调侃|整活|^互动$|joke|meme|interaction", "互动梗"),
    (r"群|讨论|社区|社交|趣事|吐槽|闲聊|discussion|group|social|community|事件|event", "群里的事"),
    (r"ai|模型|llm|提示词|model", "AI使用"),
    (r"技术|开发|编程|代码|项目|部署|配置|代理|网络|运维|tech|dev|coding|project", "技术"),
    (r"工具|软件|tool|software", "工具"),
    (r"计划|打算|规划|日程|需求|愿望|plan", "计划"),
    (r"偏好|喜好|preference", "偏好"),
    (r"习惯|作息|habit|routine", "习惯"),
    (r"观点|看法|想法|评价|态度|opinion|view", "观点"),
    (r"消费|购物|财务|交易|投资|consum|transaction|shopping|purchase|finance", "消费"),
    (r"兴趣|爱好|音乐|动漫|番剧|hobby|interest", "兴趣"),
    (r"关系|家庭|家人|朋友|感情|情感|relation|family|friend", "关系"),
    (r"生活|日常|健康|饮食|美食|出行|life|daily|health|food", "生活"),
    (r"经历|经验|动态|近况|体验|使用|活动|竞赛|咨询|折腾|创作|experience|status|activity|usage|achievement|creative", "经历"),
    (r"技能|能力|证书|性格|skill", "身份"),
)


def canonical_category(raw: Any) -> str:
    """Map a free-form category onto ``MEMORY_CATEGORIES``; unknown names are kept as they are."""
    cat = str(raw or "").strip()
    if not cat or cat in MEMORY_CATEGORIES:
        return cat or "其他"
    if cat in ("未完话题", "约定"):
        return cat
    low = cat.lower().replace("_", " ")
    for pat, name in _CATEGORY_RULES:
        if re.search(pat, low):
            return name
    return cat


def clamp_confidence(
    val: Any,
    default: float = 0.8,
    *,
    lo: float = 0.0,
    hi: float = 1.0,
) -> float:
    """Safely parse and clamp a confidence float in ``[lo, hi]``, rejecting NaN/Inf/bool."""
    try:
        lo_f = float(lo)
        hi_f = float(hi)
    except (TypeError, ValueError, OverflowError):
        lo_f, hi_f = 0.0, 1.0
    if not math.isfinite(lo_f):
        lo_f = 0.0
    if not math.isfinite(hi_f):
        hi_f = 1.0
    if lo_f > hi_f:
        lo_f, hi_f = hi_f, lo_f

    try:
        def_f = float(default)
    except (TypeError, ValueError, OverflowError):
        def_f = 0.8
    if not math.isfinite(def_f):
        def_f = 0.8
    def_f = max(lo_f, min(hi_f, def_f))

    if val is None or isinstance(val, bool):
        return def_f
    try:
        fv = float(val)
    except (TypeError, ValueError, OverflowError):
        return def_f
    if not math.isfinite(fv):
        return def_f
    if fv < lo_f:
        return lo_f
    if fv > hi_f:
        return hi_f
    return fv


def _parse_ymd_date(raw: Any) -> datetime.date | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime.datetime):
        dt = raw.astimezone(TZ_CN) if raw.tzinfo is not None else raw
        return dt.date()
    if isinstance(raw, datetime.date):
        return raw
    s = str(raw).strip()
    if not s:
        return None
    m = _DATE_YMD_RE.match(s)
    if not m:
        return None
    try:
        return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def clamp_occurred_at(date_str: str, *, max_date: str = "") -> str:
    """Normalize ``YYYY-MM-DD`` and clamp strictly ``<= max_date`` (default: today+1d CN TZ).

    Prevents far-future dates like ``9999-12-31`` from permanently locking a ``fact_key``
    against subsequent temporal updates (MEM-H2). Returns ``""`` on unparseable input.
    """
    parsed = _parse_ymd_date(date_str)
    if parsed is None:
        return ""
    cap = _parse_ymd_date(max_date) if max_date else None
    if cap is None:
        cap = datetime.datetime.now(TZ_CN).date() + datetime.timedelta(days=1)
    if parsed > cap:
        parsed = cap
    return parsed.strftime("%Y-%m-%d")


def safe_fromtimestamp(
    ts: Any,
    tz: datetime.tzinfo | None = TZ_CN,
) -> datetime.datetime | None:
    """Convert epoch seconds to ``datetime`` safely without raising ValueError/OSError/OverflowError."""
    if ts is None or isinstance(ts, bool):
        return None
    try:
        fv = float(ts)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(fv):
        return None
    # Reject out-of-range timestamps before platform C localtime/gmtime limits
    if fv < -62_135_596_800.0 or fv > 253_402_300_799.0:
        return None
    try:
        return datetime.datetime.fromtimestamp(fv, tz=tz)
    except (ValueError, OSError, OverflowError):
        return None


# ---------------------------------------------------------------------------
# SQL LIKE Escaping (MEM-L1)
# ---------------------------------------------------------------------------

def escape_like(s: Any) -> str:
    """Escape ``\\``, ``%``, and ``_`` for SQL ``LIKE ... ESCAPE '\\'`` patterns."""
    if not s:
        return ""
    return str(s).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


__all__ = [
    "INVISIBLE_CHARS_RE",
    "TZ_CN",
    "clamp_confidence",
    "clamp_occurred_at",
    "escape_like",
    "neutralize_prompt_text",
    "parse_chat_key",
    "redact_sensitive_text",
    "safe_fromtimestamp",
    "sanitize_prompt_singleline",
    "sanitize_uid",
    "strip_invisible_and_nfkc",
    "strip_invisible_chars",
    "strip_spoofed_role_tags",
]

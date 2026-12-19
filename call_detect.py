"""Who is being called, and who is another bot (ported from the GPT v3 handoff, round 3b).

Before this module any message that merely *contained* a bot alias woke the bot
("我家小猫今天吐了" matched the soft cue 小猫, "以及其他" matched 及其).  Now:

* @ or reply to the bot is a call; @ someone else is not;
* names of other bots are masked first, so "哈基米Pro" / "小紫助手" never call us;
* an alias counts as a call only in calling position: the whole message, followed
  by 你/在吗/帮我/快/punctuation…, or preceded by 问问/叫/喂/@…;
* an alias followed by 酱/号/digits/letters names someone else ("哈基米2号");
* a full name at the start followed by other text, or a soft cue (猫猫/小猫…) in
  calling position, is a soft call (the model may stay silent); anything else is
  only a mention and goes to the ambient batch;
* messages from other bots (``PEER_BOT_QQ_IDS``) are archived and labelled
  〔机器人〕 but never wake the bot.

People are recognised only by QQ number: a member who calls themselves 哈基米 is
shown with their QQ and a 〔名字像你，不是你〕 label.
"""
from __future__ import annotations

import os
import re
import unicodedata
from typing import Any, Iterable, Mapping, Optional, Sequence, Set, Tuple

DEFAULT_ALIASES = ("哈基米", "hajimi")
DEFAULT_SOFT_CUES = ("猫猫", "小猫", "小紫", "紫毛", "紫发", "那只猫", "某猫", "咪咪", "哈基", "及其", "猫娘")

# what may follow an alias when someone talks *to* the bot
_ADDR_AFTER = re.compile(
    r"^\s*(?:"
    r"$|[，,。.！!？?~～：:、…\s]"
    r"|[啊呀哇呢嘛吖哦噢喔欸诶]+(?:$|[，,。.！!？?~～：:、…\s])"
    r"|你|您|在(?:吗|嘛|么|不|没|干|做|忙|哪|家|线)|帮|快|出来|来|过来|醒醒|看看|说说|讲讲|给我|请"
    r"|觉得|怎么|咋|为什么|为啥|是不是|能不能|可不可以|会不会|要不要|有没有|知道|还记得|记得|听说"
    r")"
)
# what may precede an alias when someone calls the bot
_ADDR_BEFORE = re.compile(r"(?:@|问问|问下|问一下|叫|喊|让|请|喂|嘿|嗨|hi|hello|hey|求|召唤|找)\s*$", re.I)
# alias immediately followed by these names someone/something else: 哈基米酱 / 哈基米2号 / 哈基米Pro
_OTHER_SUFFIX = re.compile(r"^[0-9A-Za-z０-９酱号二贰]")


def _norm(text: Any) -> str:
    return unicodedata.normalize("NFKC", str(text or ""))


def _csv(raw: Any) -> Tuple[str, ...]:
    out = []
    for part in re.split(r"[,，;；\s]+", str(raw or "")):
        p = part.strip()
        if p and p not in out:
            out.append(p)
    return tuple(out)


def _src(env: Optional[Mapping[str, Any]]) -> Mapping[str, Any]:
    return env if env is not None else os.environ


def peer_bot_ids(env: Optional[Mapping[str, Any]] = None) -> Set[str]:
    """Other bots in the groups: kept in the record, labelled, never a call or a memory source."""
    return {x for x in _csv(_src(env).get("PEER_BOT_QQ_IDS", "")) if x.isdigit()}


def peer_bot_names(env: Optional[Mapping[str, Any]] = None) -> Tuple[str, ...]:
    return _csv(_src(env).get("PEER_BOT_NAMES", ""))


def bot_aliases(env: Optional[Mapping[str, Any]] = None) -> Tuple[str, ...]:
    e = _src(env)
    names = _csv(e.get("BOT_CALL_NAMES") or e.get("BOT_NAMES") or "")
    return names or DEFAULT_ALIASES


def soft_cues(env: Optional[Mapping[str, Any]] = None) -> Tuple[str, ...]:
    raw = _src(env).get("BOT_SOFT_CALL_CUES")
    return _csv(raw) if raw is not None and str(raw).strip() else DEFAULT_SOFT_CUES


def strict_enabled(env: Optional[Mapping[str, Any]] = None) -> bool:
    v = str(_src(env).get("BOT_CALL_POSITION_ONLY", "1") or "").strip().lower()
    return v not in ("0", "false", "no", "off")


def _mask(text: str, names: Iterable[str]) -> str:
    out = text
    for n in sorted({_norm(x) for x in names if x}, key=len, reverse=True):
        out = re.sub(re.escape(n), lambda m: "＊" * len(m.group(0)), out, flags=re.I)
    return out


def _alias_hits(text: str, alias: str, taken: Sequence[Tuple[int, int]] = ()) -> Iterable[Tuple[int, int]]:
    for m in re.finditer(re.escape(alias), text, flags=re.I):
        if any(m.start() < e and s < m.end() for s, e in taken):
            continue  # a soft cue inside an alias ("哈基" in "哈基米酱") is judged with the alias
        yield m.start(), m.end()


def _is_whole(before: str, after: str) -> bool:
    return not re.sub(r"[\s，,。.！!？?~～…]+", "", before + after)


def name_call_level(
    text: Any,
    *,
    aliases: Sequence[str] = DEFAULT_ALIASES,
    cues: Sequence[str] = (),
    mask_names: Sequence[str] = (),
) -> Tuple[str, str]:
    """Return ``(level, reason)``; level is ``call`` / ``soft`` / ``mention`` / ``none``."""
    t = _mask(_norm(text).strip(), mask_names)
    if not t:
        return "none", "empty"
    best = ("none", "no_alias")
    taken: list = []
    for words, strong in ((aliases, True), (cues, False)):
        for a in sorted({_norm(x).strip() for x in words if str(x or "").strip()}, key=len, reverse=True):
            for start, end in _alias_hits(t, a, taken if not strong else ()):
                if strong:
                    taken.append((start, end))
                before, after = t[:start], t[end:]
                if _OTHER_SUFFIX.match(after) and not _ADDR_AFTER.match(after):
                    continue
                at_start = not re.sub(r"[\s，,。.！!？?~～…]+", "", before)
                if _is_whole(before, after) or _ADDR_BEFORE.search(before) or _ADDR_AFTER.match(after):
                    if strong:
                        return "call", "name_address"
                    best = ("soft", "cue_address")
                    continue
                if at_start and strong and best[0] in ("none", "mention"):
                    best = ("soft", "name_at_start")
                elif best[0] == "none":
                    best = ("mention", "name_mentioned" if strong else "cue_mentioned")
    return best


def sender_label(uid: Any, name: Any, *, bot_qq: Any = "", peers: Optional[Set[str]] = None,
                 aliases: Sequence[str] = DEFAULT_ALIASES) -> str:
    """Label for a chat line: 〔机器人〕 for other bots, 〔名字像你，不是你〕 for lookalikes."""
    u = str(uid or "").strip()
    if not u or u == str(bot_qq or "").strip():
        return ""
    if peers and u in peers:
        return "〔机器人〕"
    n = _norm(name).casefold()
    if n and any(_norm(a).casefold() in n for a in aliases if a):
        return "〔名字像你，不是你〕"
    return ""


def describe_peers(env: Optional[Mapping[str, Any]] = None, *, limit: int = 6) -> str:
    """One line for the read-only identity block; '' when no other bot is configured."""
    ids = sorted(peer_bot_ids(env))[:limit]
    names = peer_bot_names(env)[:limit]
    if not ids and not names:
        return ""
    bits = []
    if ids:
        bits.append("QQ " + "、".join(ids))
    if names:
        bits.append("名字 " + "、".join(names))
    return ("群里别的机器人（" + "；".join(bits) + "）不是你：它们的话标〔机器人〕，"
            "名字里带你的名字也不是在叫你，它们说的话也不算群友的事实。")


__all__ = [
    "DEFAULT_ALIASES", "DEFAULT_SOFT_CUES", "bot_aliases", "describe_peers", "name_call_level",
    "peer_bot_ids", "peer_bot_names", "sender_label", "soft_cues", "strict_enabled",
]


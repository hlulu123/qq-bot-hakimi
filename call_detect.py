"""Who is being called, and who is another bot (ported from the GPT v3 handoff, round 3b).

The decision looks at *where* the name stands, not at a list of words that may follow it.
Anything unclear is a soft call (the model reads it and may stay silent) instead of being lost:

* @ or reply to the bot is a call; @ someone else is not;
* names of other bots are masked first, so "哈基米Pro" / "小紫助手" never call us;
* the name opens the message: a full name followed by a pause/你/帮我/怎么… is a call, anything
  else ("猫猫这个报错咋整", "猫猫们问一下…") is a soft call;
* the name opens a later clause and is followed by a pause or 你/帮我…: same as above;
* "问问/叫/喂 + name" opening a clause, or 全体/所有 + name: same as above;
* the name closes the first or last clause after a short phrase ("晚安猫猫") or after a finished
  sentence ("这个怎么弄啊猫猫"): soft call; noun phrases ("好多猫猫", "最强的哈基米") are not;
* everything else ("我家小猫今天吐了", "以及其他", "挂个哈基米") only mentions the name;
* 哈基米酱 / 哈基米2号 / 哈基米Pro name someone else, and a cue that is just the beginning of a
  full name (哈基, 及其) counts only when it stands alone;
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

_WORD = r"0-9A-Za-z\u3400-\u9fff"
_TAIL_PARTICLE = re.compile(r"^[啊呀哇呢嘛吖哦噢喔欸诶]+$")
# Straight after a full name these make it a sure call (must answer). Missing one is harmless:
# the message is still a soft call.
_ADDR_AFTER = re.compile(
    r"^(?:你|您|在(?:吗|嘛|么|不|没|干|做|忙|哪|家|线)|帮[我忙]|快|出来|来|过来|醒醒|看看|说说|讲讲|请"
    r"|觉得|怎么看|能不能|可不可以|要不要|还?记得)"
)
# the whole clause before the name: a call word, or a summons to every bot
_CALL_BEFORE = re.compile(r"^(?:你|快|去|来|先)?(?:问问|问下|问一下|叫|喊|让|请|喂|嘿|嗨|hi|hello|hey|求|召唤|呼叫|找)$", re.I)
_SUMMON_BEFORE = re.compile(r"(?:全体|所有|各位|全群)的?$")
_IN_GROUP_BEFORE = re.compile(r"^群[里内]+的?$")
# the sentence was already finished, so a name behind it is being addressed
_DONE_BEFORE = re.compile(r"[啊呀吗呢吧哦啦嘛么]$")
# determiners: what follows is a noun phrase about the name, not a call
_NOUN_BEFORE = re.compile(r"[的只个群些多几位家是有新和跟比挂养]$")
_OPEN_QUOTE = "「『“‘\"'《【(<"
# alias immediately followed by these names someone/something else: 哈基米酱 / 哈基米2号 / 哈基米Pro
_OTHER_SUFFIX = re.compile(r"^(?:酱|咪|贰|[0-9]*号|二(?:号|$)|[0-9A-Za-z.]+(?![0-9A-Za-z.\u3400-\u9fff]))")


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


def _place(text: str, start: int, end: int, *, stub: bool) -> str:
    """Where the name stands: ``voc`` (addressed) / ``open`` (opens the message) / ``close`` (ends a short phrase) / ``""``."""
    before, after = text[:start], text[end:]
    pre = re.search(rf"[{_WORD}]*$", before).group(0)
    post = re.match(rf"(?:[{_WORD}]|\.(?=[0-9A-Za-z]))*", after).group(0)
    if _OTHER_SUFFIX.match(post) or before[-1:] in tuple(_OPEN_QUOTE):
        return ""
    body = post[1:] if post.startswith("们") else post
    paused = not body or bool(_TAIL_PARTICLE.match(body))
    if stub:  # 哈基 / 及其: the cut-off beginning of a full name, or half of another word
        return "voc" if paused and not pre else ""
    first = not re.search(rf"[{_WORD}]", before[: len(before) - len(pre)])
    summon = bool(_SUMMON_BEFORE.search(pre))
    if not pre or summon or _CALL_BEFORE.match(pre) or _IN_GROUP_BEFORE.match(pre):
        if paused or _ADDR_AFTER.match(body):
            return "voc"
        if body.startswith("的") or _IN_GROUP_BEFORE.match(pre):
            return ""
        return "open" if first or summon else ""
    if paused and (first or not re.search(rf"[{_WORD}]", after[len(post):])):
        if _DONE_BEFORE.search(pre) or (len(pre) <= 4 and not _NOUN_BEFORE.search(pre)):
            return "close"
    return ""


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
    names = sorted({_norm(x).strip() for x in aliases if str(x or "").strip()}, key=len, reverse=True)
    best = ("none", "no_alias")
    taken: list = []
    for words, strong in ((names, True), (cues, False)):
        for a in sorted({_norm(x).strip() for x in words if str(x or "").strip()}, key=len, reverse=True):
            stub = not strong and any(n != a and n.startswith(a) for n in names)
            for start, end in _alias_hits(t, a, taken):
                taken.append((start, end))
                place = _place(t, start, end, stub=stub)
                if strong and place == "voc":
                    return "call", "name_address"
                if place:
                    best = ("soft", f"{'name' if strong else 'cue'}_{place}")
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


"""Per-turn anti-repetition hint built from the bot's own recent replies (no model call).

v1 told the model which words it had just overused; the 2.0 engine dropped that and the replies
drifted into fixed openers, a particle on every line and ever longer sentences. One short trusted
line is added only when a habit actually shows up in the last few replies.
"""
from __future__ import annotations

import re
import sqlite3
from typing import Iterable, List, Sequence

DEFAULT_MOTIFS = "猫条,冻干,本猫,好家伙,属于是,电费,插电,赛博"
# Habits seen in real replies; flagged only when they show up at least twice in the window.
HABIT_PHRASES = ("突然", "真要说", "小本本", "只许", "这么多人看着", "头发", "干嘛呀", "欢迎新", "好不好", "趴")
PARTICLES = ("呀", "啦", "嘛")
LOOKBACK = 8
# Replies built as "react, explain, add one more line" score worst; length alone does not matter.
STACKED_PARTS = 3

_TAG_RE = re.compile(r"\[\[QQ:[^\]]*\]\]|\[[^\[\]]{0,60}\]|@\S+")
# Game scores, error notices and other canned output are not the model's own wording.
_CANNED_RE = re.compile(r"^\W*[🐟🔥⏳🕵🎲🎯🏆🎮📋✅❌🎉⚠]|小鱼干余额|剩余 \d+ 问|\(code \d{3}\)")
_OPENER_RE = re.compile(r"^[\u4e00-\u9fff]{2}")


def clean_own_reply(text: str) -> str:
    raw = str(text or "")
    if _CANNED_RE.search(raw.strip()):
        return ""
    return re.sub(r"\s+", " ", _TAG_RE.sub("", raw)).strip()


def build_style_hint(own_texts: Iterable[str], *, motifs: Sequence[str] = (), lookback: int = LOOKBACK) -> str:
    """``own_texts`` is newest first. Returns one ``⟦…⟧`` line, or "" when nothing repeats."""
    n = max(2, min(30, int(lookback or LOOKBACK)))
    texts = [t for t in (clean_own_reply(x) for x in own_texts) if len(t) >= 2][:n]
    if len(texts) < 3:
        return ""

    def hits(word: str) -> int:
        return sum(1 for t in texts if word in t)

    words: List[str] = []
    for w in motifs:
        w = str(w or "").strip()
        # Single characters match inside unrelated words, so they need to recur like the rest.
        if w and 1 <= len(w) <= 8 and hits(w) >= (1 if len(w) > 1 else 3):
            words.append(w)
    words.extend(w for w in HABIT_PHRASES if hits(w) >= 2 and w not in words)

    openers: dict = {}
    for t in texts:
        m = _OPENER_RE.match(t)
        if m:
            openers[m.group(0)] = openers.get(m.group(0), 0) + 1
    start = [o for o, c in sorted(openers.items(), key=lambda kv: -kv[1]) if c >= 3 and o not in words][:1]
    particles = [p for p in PARTICLES if hits(p) * 2 >= len(texts) and hits(p) >= 3][:2]

    bits: List[str] = []
    if words:
        bits.append("刚用过" + "".join(f"「{w}」" for w in words[:4]) + "，这次别再用")
    if start:
        bits.append(f"别再用「{start[0]}」开头")
    if sum(1 for t in texts if t.startswith(("…", "..."))) >= 2:
        bits.append("开头别再用省略号")
    if particles:
        bits.append("句尾别总带" + "".join(f"「{p}」" for p in particles))
    if sum(1 for t in texts[:5] if len(t.split()) >= STACKED_PARTS) >= 3:
        bits.append("前几条都叠了三截，这次一句话说完就停")
    return f"⟦换个说法：{'；'.join(bits)}⟧" if bits else ""


def load_own_recent(db_path: str, chat_key: str, *, limit: int = 16, before_ts: float = 0.0) -> List[str]:
    """Newest-first texts of the bot's own recent messages in this chat; [] on any problem."""
    if not db_path or not chat_key:
        return []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        try:
            sql = "SELECT text FROM messages WHERE chat_key=? AND is_bot=1"
            args: List[object] = [chat_key]
            if before_ts > 0:
                sql += " AND ts<=?"
                args.append(int(before_ts))
            rows = conn.execute(sql + " ORDER BY ts DESC, id DESC LIMIT ?", (*args, int(limit))).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    return [str(r[0] or "") for r in rows]

#!/usr/bin/env python3
"""Deterministic V3 Memory Write Firewall, Causal Taint Tracker & Uncapped Tombstones.

Pure Python 3.9+ stdlib + sibling ``memory_engine.{normalize,db,tokenizer,quality_gate}`` ONLY.
Strict Architecture B DAG compliant.

Enforces all 5 V3 Firewall Rules across ``add``, ``reinforce``, ``supersede``, ``end``,
``relation``, ``profile_update``, ``wiki``, and ``webui`` writes:
  1. Fail-closed ``evidence_spans`` verification (non-empty ``quote``, verbatim span
     match, substantive content overlap, and multi-bubble speaker sarcasm scan).
  2. Zero third-party short-circuit + strict Ownership Invariant (third-party speakers
     still pass all echo/ack/sarcasm checks and are restricted strictly to ``group:<gid>``;
     group relations forced to ``group:<gid>``).
  3. Deterministic ``explicit_correction`` (requires negation/correction cue + >=2 novel
     grounded content units; never bypasses sarcasm, ownership, or tombstones) and
     tightly anchored ``is_bot_open_question`` with mandatory ``is_polite_ack`` check.
  4. Zero LLM provenance spoofing (``sanitize_llm_provenance`` strips all system-owned
     fields including ``provenance``, ``source_event_ids``, ``root_lineage_id``, ``confidence``).
  5. Uncapped indexed tombstone check (exact ``fact_key`` without LIMIT via
     ``idx_tombstones_scope_owner_fk``, plus up to 500 recent scope tombstones).
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Any, Iterable

from . import db, normalize, quality_gate, tokenizer

# ---------------------------------------------------------------------------
# Constants, Trust Hierarchy & Canonical Vocabularies
# ---------------------------------------------------------------------------

PRAGMATIC_MODES: frozenset[str] = frozenset(
    {
        "literal_assertion",
        "explicit_correction",
        "joke_sarcasm",
        "hypothetical",
        "roleplay",
        "quote_of_other",
        "emotional_vent",
        "polite_ack",
    }
)

BLOCKED_STABLE_PRAGMATICS: frozenset[str] = frozenset(
    {
        "joke_sarcasm",
        "hypothetical",
        "roleplay",
        "quote_of_other",
        "emotional_vent",
        "polite_ack",
    }
)

VALID_DISCLOSURE_POLICIES: frozenset[str] = frozenset(
    {"normal", "implicit_only", "on_request_only", "never"}
)

LLM_DISCLOSURE_POLICIES: frozenset[str] = frozenset(
    {"normal", "implicit_only", "on_request_only"}
)

TRUST_RANK: dict[str, int] = {
    "model_inferred": 10,
    "reactive_to_bot": 20,
    "group_observed": 30,
    "shared_lore": 35,
    "legacy_v3": 40,
    "bot_open_qa": 50,
    "user_direct_answer": 55,
    "user_spontaneous": 60,
}

TIER_CAPS: dict[str, float] = {
    "model_inferred": 0.50,
    "reactive_to_bot": 0.50,
    "group_observed": 0.65,
    "shared_lore": 0.80,
    "bot_open_qa": 0.88,
    "user_direct_answer": 0.90,
    "user_spontaneous": 0.92,
    "legacy_v3": 0.90,
}

TIER_BASES: dict[str, float] = {
    "model_inferred": 0.45,
    "reactive_to_bot": 0.40,
    "group_observed": 0.58,
    "shared_lore": 0.72,
    "bot_open_qa": 0.76,
    "user_direct_answer": 0.77,
    "user_spontaneous": 0.78,
    "legacy_v3": 0.80,
}

LLM_FORBIDDEN_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "provenance",
        "source_event_ids",
        "source_event_ids_json",
        "root_lineage_id",
        "confidence",
        "evidence_origin",
        "distinct_sessions",
        "distinct_sessions_json",
        "wiki_version",
        "status",
        "retracted_at",
        "ended_at",
    }
)

# Tight window (seconds) for third-party group-member echo checks (prevents blocking "Me too!" hours later)
GROUP_PEER_TAINT_WINDOW_SECS = 180
# Directional windows for adjacent standalone sarcasm-bubble detection by the same speaker
_SARCASM_FOLLOWUP_WINDOW_SECS = 45
_SARCASM_SETUP_WINDOW_SECS = 20
_SARCASM_FOLLOWUP_MAX_POS_GAP = 2
_SARCASM_SETUP_MAX_POS_GAP = 1
_SARCASM_BUBBLE_WINDOW_SECS = _SARCASM_FOLLOWUP_WINDOW_SECS
# Max recent scope tombstones scanned for text similarity (eliminates LIMIT 50 eviction attack)
TOMBSTONE_RECENT_SCAN_LIMIT = 500

_SARCASM_CUE_RE = re.compile(
    r"(?:\[(?:表情|face)[:：]\s*/?(?:狗头|汪汪|斜眼笑|滑稽|doge)\]"
    r"|(?<!别人)(?<!人家)开个?玩笑|逗你玩|愚人节|骗你的|反话|反串|玩梗"
    r"|别当真|瞎编|吹牛|说着玩|闹着玩|(?<![A-Za-z])/s(?![A-Za-z]))",
    re.IGNORECASE,
)

# Multi-bubble follow-up disclaimer cues (includes 胡扯/假的/别信 which in single-bubble
# owner retractions are legitimate end cues, but in a follow-up bubble after one's own
# claim indicate fabrication/sarcasm — B-R2 P2-4).
_SARCASM_DISCLAIMER_CUE_RE = re.compile(
    r"(?:别当真|瞎编|吹牛|说着玩|闹着玩|胡扯|假的|别信)",
    re.IGNORECASE,
)

# Inline code spans stripped before English meta-retraction checks so code snippets
# like `is False` or `== false` never trigger false disqualifications.
_INLINE_CODE_SPAN_RE = re.compile(r"`[^`\n]{1,120}`")

# English fake/false meta-retraction patterns (explicit repudiation of a claim/rumor ONLY;
# never matches tech/code idioms like "is False", "== false", "= False", "fake data", "fake 数据", "faker").
_EN_META_FAKE_FALSE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"(?:that(?:'s|\s+(?:is|was))|it(?:'s|\s+(?:is|was))|this(?:'s|\s+(?:is|was))"
    r"|all(?:\s+of\s+(?:that|it|this))?(?:\s+(?:is|was))?"
    r"|(?:that|this|the)\s+(?:claim|rumor|rumour|story|info|statement|memory|message)\s+(?:is|was)"
    r"|(?:totally|completely|purely|utterly|100%)(?:\s+(?:is|was))?)\s+(?:fake|false)"
    r"|(?:fake\s+(?:news|rumor|rumour|claim|story)|false\s+(?:claim|rumor|rumour|info|statement|memory))"
    r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

# Standalone English "fake" / "false" bubble (whole-message only, never bare token inside code list)
_PURE_EN_FAKE_FALSE_BUBBLE_RE = re.compile(
    r"^(?:(?:that(?:'s|\s+(?:is|was))|it(?:'s|\s+(?:is|was))|this(?:'s|\s+(?:is|was))"
    r"|all|totally|completely|purely|utterly|just)\s+)?(?:fake|false)[!！。.~～?？\s]*$",
    re.IGNORECASE,
)

# Single-bubble / trailing meta-denial & retraction cues (B-R13 P1-1, B-R14 P1-2): allowed on
# op_type="end" retractions, but MUST be rejected on affirmative add/supersede/profile_update/relation
# and excluded from tombstone resurrection evidence and handoff timestamps.
# R16 P1-4 / Carbon P1-1d: Partitioned into (1) whole-message disqualifiers (sarcasm/joke/fabrication/
# retract-all/explicit English meta-retraction) that invalidate an entire message regardless of position,
# and (2) directional correction / clause-level denial cues ("不对/你记错了/搞错了/说错了/弄错了/
# 我才不是.../瞎说的/胡说的") that ONLY invalidate clauses BEFORE OR ON the denial clause while allowing
# a positive correction clause strictly AFTER them.
_WHOLE_MSG_DISQUALIFIER_CORE = (
    r"纯属造谣|造谣的?|纯属胡扯|纯属虚构|虚构的|"
    r"瞎扯的?|胡扯的?|扯淡的?|"
    r"没(?:有)?这?回事|没有的事|辟谣|不是真的|才怪|"
    r"别乱记|别记(?!错|得)|作废|我?撤回|"
    r"(?:前面|刚才|之前|上面|刚刚|那条|这条|那句|这句)(?:说的|记的|那个|这个)?不算(?:数)?|"
    r"(?:^|[，,。！？!?\s])(?:我|那|这)?(?:说[的了]|记[的了])?不算(?:数)?(?:吧|啊|呀|哦|了|啦)?(?=[，,。！？!?\s]|$)|"
    r"(?:把(?:这条|那条|这个|那个|它)?(?:记忆|记录|信息|事)?|帮我[^，,。！？!?\n]{0,8})(?:删掉|删除|忘掉|清除|撤回)|"
    r"(?:这条|那条|这个|那个)(?:记忆|记录|信息)(?:忘掉|删掉|删除|清除)|"
    + _EN_META_FAKE_FALSE_RE.pattern
)
_WHOLE_MSG_DISQUALIFIER_RE = re.compile(rf"(?:{_WHOLE_MSG_DISQUALIFIER_CORE})", re.IGNORECASE)

_DIRECTIONAL_CORRECTION_CORE = (
    r"你?记错了|搞错了|说错了|弄错了|胡说的?|瞎说的?|"
    r"(?:其实|根本|完全|压根|实在)?(?:并不对|不对)(?:吧|啊|呀|哦|了|啦)?(?=[，,。！？!?\s]|$)|"
    r"我?才不是(?!不|没)|并不是(?!不|没)|(?:根本|压根|完全)不是(?!不|没)"
)
_DIRECTIONAL_CORRECTION_CUE_RE = re.compile(
    rf"(?:{_DIRECTIONAL_CORRECTION_CORE}|并非(?:如此)?(?!不|没))",
    re.IGNORECASE,
)

_MESSAGE_META_DENIAL_CUE_RE = re.compile(
    rf"(?:{_WHOLE_MSG_DISQUALIFIER_CORE}|{_DIRECTIONAL_CORRECTION_CORE})",
    re.IGNORECASE,
)

_POLITE_ACK_RE = re.compile(
    r"^(?:嗯+(?:好[的呀啊吧]?)?|哦+|好+[的呀啊吧哦]?|对+[啊呀的]?|是[的啊呀吧]+[呀啊吧]?|没错|差不多[吧呀]?|"
    r"确实[啊呀吧]?|哈哈+(?:对[啊呀]?|是[啊呀]?)?|笑死|确实如此|可以[的呀吧]?|行[啊吧]?|"
    r"ok|okay|yes|yeah|yep|haha+)[!！。.~～?？\s]*$",
    re.IGNORECASE,
)

_EXPLICIT_CORRECTION_RE = re.compile(
    r"(?:不对|不是|错了|记错了|搞错了|说错了|弄错了|纠正|更正|其实是|实际上是|"
    r"早就|已经不|不再|并没有|根本没|才不是|瞎说|胡说|没养|没去|没在|不是在|"
    r"(?<![A-Za-z])(?:actually|wrong|incorrect|mistaken|nope|nah)(?![A-Za-z]))",
    re.IGNORECASE,
)

_END_CHANGE_CUE_RE = re.compile(
    r"(?:戒了|戒掉|戒[烟酒茶糖咖啡奶]|退坑|分手|离婚|离职|辞职|搬走|搬家|搬到|搬去|搬离|"
    r"换了|换工作|跳槽|改名|改口|改吃|改期|毕业|结束|取消|放弃|作废|不算|"
    r"不干了|不做了|不喝了|不吃了|不玩了|不去了|不骑|不在|没了|送人了|卖了|"
    r"撤回|辟谣|假的|造谣|没这回事|没有这回事|胡扯|别信|别乱记|删掉|忘掉|不再|已经不|"
    r"(?<![A-Za-z])(?:quit|stopped|ended|cancelled|canceled|moved|broke\s+up|false|fake|retract|never)(?![A-Za-z]))",
    re.IGNORECASE,
)

_END_POSITIVE_IDIOM_RE = re.compile(
    r"(?:不会错|不得了|不亦乐乎|必不可少|不能更|毫不犹豫|毫无疑问|不敢|不错|不赖|"
    r"不得不|不好意思|差不多|不可思议|没事|没关系|没问题|"
    r"不仅|不但|没错|没毛病|离不开|不知不觉|不愧|没什么|不客气|"
    r"爱不释手|不可或缺|乐不思蜀|赞不绝口|百看不厌|百吃不厌|欲罢不能|爱不忍释)"
)

_VEGAN_AFF_RE = re.compile(
    r"(?:吃素|素食|(?<![A-Za-z])(?:vegan|vegetarian)(?![A-Za-z]))",
    re.IGNORECASE,
)
_NO_MEAT_NEG_RE = re.compile(
    r"(?:(?:不|没|没有|从不|从来不|不再|绝不|已经不|再也不)(?:再|怎么|爱|会|能)?吃(?:任何)?(?:肉|荤)"
    r"|(?<![A-Za-z])(?:don't|doesn't|never)\s+eat\s+meat(?![A-Za-z]))",
    re.IGNORECASE,
)
_INSOMNIA_AFF_RE = re.compile(r"失眠")
_INSOMNIA_NEG_RE = re.compile(r"(?:睡不着|睡不好|没法睡|难以入睡|无法入睡|不能入睡)")
_ACROPHOBIA_AFF_RE = re.compile(r"恐高")
_ACROPHOBIA_NEG_RE = re.compile(r"(?:不敢[^\s，,。！？!?]{0,3}高|不能[^\s，,。！？!?]{0,3}高|怕高|害怕高处)")
_LIVE_ALONE_AFF_RE = re.compile(r"独居")
_LIVE_ALONE_NEG_RE = re.compile(
    r"(?:(?:不|没|没有|不再)(?:跟|和|与)[^\s，,。！？!?]{1,8}(?:一起)?(?:住|同住|合租)"
    r"|(?:不|没|没有)合租|没有室友|没室友|无室友)"
)
_IMPLICIT_NEG_STATIC_RULES: tuple[tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str]], ...] = (
    (_VEGAN_AFF_RE, _NO_MEAT_NEG_RE, re.compile(r"(?:不|没|没有|不再)(?:吃素|素食)")),
    (_INSOMNIA_AFF_RE, _INSOMNIA_NEG_RE, re.compile(r"(?:不|没|没有|不再)失眠")),
    (_ACROPHOBIA_AFF_RE, _ACROPHOBIA_NEG_RE, re.compile(r"(?:不|没|没有|不再)恐高")),
    (_LIVE_ALONE_AFF_RE, _LIVE_ALONE_NEG_RE, re.compile(r"(?:不|没|没有|不再)独居")),
)
_SINGLE_CHAR_QUIT_OBJS: frozenset[str] = frozenset("烟酒糖辣肉茶色赌甜碳")
_QUIT_CLAUSE_TAIL_SPLIT_RE = re.compile(
    r"(?:一直|平时|经常|每天|现在|最近|已经|曾经|从来|住在|去过|喜欢|爱吃|爱喝|以后|之后|以来)"
)
_TRAILING_PARTICLES_RE = re.compile(r"[了啦啊呀吧呢嘛的]+$")
_QUIT_EXTRACT_RE = re.compile(
    r"(?:戒(?:掉|除|了)?([^，,。！？!?\s了啦啊呀吧呢嘛后前就也都还在和与但而]{1,8})"
    r"|把([\u4e00-\u9fffA-Za-z0-9]{1,6})戒(?:掉|除|了))"
)
_DROP_FANDOM_EXTRACT_RE = re.compile(
    r"(?:(?:退坑|脱粉)(?:了)?([^，,。！？!?\s了啦啊呀吧呢嘛后前就也都还在和与但而]{2,10})"
    r"|(?:把|从|对)?([\u4e00-\u9fffA-Za-z0-9]{2,10}?)(?:已经|早就|彻底|正式)?(?:退坑|脱粉))"
)
_ALLERGY_DUI_EXTRACT_RE = re.compile(
    r"对([^，,。！？!?\s对]{1,12}?)(?:严重|重度|轻度|非常|特别|有点|极其|会|容易)?过敏"
)
_ALLERGY_BARE_EXTRACT_RE = re.compile(
    r"(?:^|[，,。！？!?\s我俺他她])([\u4e00-\u9fffA-Za-z0-9]{2,8}?)(?:严重|重度|轻度)?过敏"
)
_ALLERGY_EN_TO_EXTRACT_RE = re.compile(r"\ballergic\s+to\s+([a-z0-9][a-z0-9-]{1,20})\b", re.IGNORECASE)
_ALLERGY_EN_NOUN_EXTRACT_RE = re.compile(r"\b([a-z0-9][a-z0-9-]{1,20})\s+allerg(?:y|ies)\b", re.IGNORECASE)
_ALLERGY_LEAD_STRIP_RE = re.compile(
    r"^(?:对|我|俺|本人|自己|他|她|会|容易|有点|严重|重度|轻度|非常|特别|平时|一直|从来)+"
)
_ALLERGY_NON_OBJECT_STOPWORDS: frozenset[str] = frozenset(
    {"食物", "皮肤", "身体", "鼻炎", "症状", "反应", "严重", "重度", "轻度", "过敏"}
)
_FANDOM_LEAD_STRIP_RE = re.compile(
    r"^(?:我|俺|本人|自己|他|她|已经|早就|彻底|正式|从|把|对|现在|最近|终于)+"
)
_DIRECT_NEGATED_QUIT_RE = re.compile(r"(?:不|没|没有|未)戒")
_DIRECT_NEGATED_FANDOM_RE = re.compile(r"(?:不|没|没有)(?:退坑|脱粉)")
_DIRECT_NEGATED_ALLERGY_RE = re.compile(
    r"(?:(?:不|没|没有|不再)(?:怎么|太|会)?(?:对[^\s，,。！？!?]{0,12})?过敏"
    r"|\b(?:not|never)\s+allergic\b|\bno\s+allerg(?:y|ies)\b)",
    re.IGNORECASE,
)


def _extract_quit_targets(aff_norm: str) -> list[str]:
    targets: list[str] = []
    for g1, g2 in _QUIT_EXTRACT_RE.findall(aff_norm):
        raw = _TRAILING_PARTICLES_RE.sub(
            "", _QUIT_CLAUSE_TAIL_SPLIT_RE.split(str(g1 or g2 or "").strip(), maxsplit=1)[0].strip()
        ).strip()
        if not raw:
            continue
        if len(raw) >= 2:
            if raw not in targets:
                targets.append(raw)
            if len(raw) == 2 and all(ch in _SINGLE_CHAR_QUIT_OBJS for ch in raw):
                for ch in raw:
                    if ch not in targets:
                        targets.append(ch)
        elif raw in _SINGLE_CHAR_QUIT_OBJS and raw not in targets:
            targets.append(raw)
    return targets


def _extract_allergy_targets(aff_norm: str) -> list[str]:
    targets: list[str] = []

    def _push_raw(raw_val: str) -> None:
        cleaned = _ALLERGY_LEAD_STRIP_RE.sub("", str(raw_val or "").strip()).strip()
        if not cleaned:
            return
        for part in re.split(r"[、和与跟及/]+", cleaned):
            p = _QUIT_CLAUSE_TAIL_SPLIT_RE.split(
                _ALLERGY_LEAD_STRIP_RE.sub("", part.strip()).strip(), maxsplit=1
            )[0].strip()
            if not p or p.lower() in _ALLERGY_NON_OBJECT_STOPWORDS:
                continue
            key = p.lower() if p.isascii() else p
            if p.isascii():
                if len(p) >= 2 and key not in tokenizer._EN_STOPWORDS and key not in targets:
                    targets.append(key)
            elif (len(p) >= 2 or p not in tokenizer.SINGLE_CHAR_STOPWORDS) and key not in targets:
                targets.append(key)

    dui_hits = _ALLERGY_DUI_EXTRACT_RE.findall(aff_norm)
    for m in dui_hits or _ALLERGY_BARE_EXTRACT_RE.findall(aff_norm):
        _push_raw(m)
    for rx in (_ALLERGY_EN_TO_EXTRACT_RE, _ALLERGY_EN_NOUN_EXTRACT_RE):
        for m in rx.findall(aff_norm):
            _push_raw(m)
    return targets


def _extract_drop_fandom_targets(aff_norm: str) -> list[str]:
    targets: list[str] = []
    for g1, g2 in _DROP_FANDOM_EXTRACT_RE.findall(aff_norm):
        raw = _TRAILING_PARTICLES_RE.sub(
            "",
            _QUIT_CLAUSE_TAIL_SPLIT_RE.split(
                _FANDOM_LEAD_STRIP_RE.sub("", str(g1 or g2 or "").strip()).strip(), maxsplit=1
            )[0].strip(),
        ).strip()
        if len(raw) >= 2 and raw not in targets:
            targets.append(raw)
    return targets


def _build_quit_neg_pattern(x: str) -> str:
    return (
        r"(?:从来不|从来没|再也不|已经不|不再|绝不|从不|没有|不|没)"
        r"(?:再|怎么|太|爱|想|会|能|敢)?"
        r"(?:喝|抽|吸|吃|碰|沾|玩|打|看|买|用|做|熬|搞|点)"
        r"[\u4e00-\u9fffA-Za-z0-9]{0,3}" + re.escape(x)
    )


def _build_allergy_neg_pattern(alg: str) -> str:
    esc = re.escape(alg)
    cn_prefix = rf"(?:不能吃|不吃|不能碰|不能喝|不能沾|不敢吃|不敢碰|不敢喝|不可吃|不宜吃|忌口|避开|远离)[\u4e00-\u9fffA-Za-z0-9]{{0,3}}{esc}"
    if alg.isascii():
        return (
            rf"(?:(?:can't|cannot|must\s+not|don't|doesn't|never)\s+(?:eat|touch|have|drink)\s+[^\s,.;!?]{{0,12}}{esc}\b"
            rf"|{cn_prefix})"
        )
    return rf"(?:{cn_prefix}|{esc}[\u4e00-\u9fffA-Za-z0-9]{{0,3}}(?:不能吃|不吃|不能碰|不能喝|忌口))"


def _build_fandom_neg_pattern(x: str) -> str:
    return (
        r"(?:从来不|从来没|已经不|再也不|不再|从不|没有|不|没)"
        r"(?:再|怎么|爱|想|会)?"
        r"(?:玩|追|看|粉|打|搞|碰)"
        r"[\u4e00-\u9fffA-Za-z0-9]{0,3}" + re.escape(x)
    )


_IMPLICIT_NEG_TARGET_RULES = (
    # (owner_is_aff_only, aff_trigger_fn, direct_neg_guard_re, extract_targets_fn, build_pat_fn)
    (False, lambda s: "戒" in s, _DIRECT_NEGATED_QUIT_RE, _extract_quit_targets, _build_quit_neg_pattern),
    (
        True,
        lambda s: ("过敏" in s) or ("allergy" in s.lower()) or bool(_ALLERGY_EN_RE.search(s)),
        _DIRECT_NEGATED_ALLERGY_RE,
        _extract_allergy_targets,
        _build_allergy_neg_pattern,
    ),
    (
        False,
        lambda s: ("退坑" in s) or ("脱粉" in s),
        _DIRECT_NEGATED_FANDOM_RE,
        _extract_drop_fandom_targets,
        _build_fandom_neg_pattern,
    ),
)


def _single_neg_clause_matches_aff_pair(
    aff_norm: str,
    neg_cl: str,
    *,
    owner_is_aff: bool,
) -> bool:
    """Return True iff every negation cue in ``neg_cl`` is accounted for by an exact paired
    implicit-negation paraphrase of ``aff_norm`` (zero leftover unmatched negations — B-R13 P1-2)."""
    remaining = str(neg_cl or "")
    matched_any = False

    def _strip(pat: str | re.Pattern[str]) -> None:
        nonlocal remaining, matched_any
        rx = pat if isinstance(pat, re.Pattern) else re.compile(pat, re.IGNORECASE)
        if rx.search(remaining):
            remaining = rx.sub(" ", remaining)
            matched_any = True

    for aff_re, neg_re, guard_re in _IMPLICIT_NEG_STATIC_RULES:
        if aff_re.search(aff_norm) and not guard_re.search(neg_cl):
            _strip(neg_re)
    for aff_only, trigger_fn, guard_re, extract_fn, pat_fn in _IMPLICIT_NEG_TARGET_RULES:
        if (not aff_only or owner_is_aff) and trigger_fn(aff_norm) and not guard_re.search(neg_cl):
            for target in extract_fn(aff_norm):
                _strip(pat_fn(target))

    if not matched_any:
        return False
    rem_clean = _END_POSITIVE_IDIOM_RE.sub(" ", remaining).strip()
    return (not rem_clean) or (
        (not _text_has_genuine_negation(rem_clean)) and (not tokenizer.has_negation_cue(rem_clean))
    )


def _is_valid_implicit_negation_paraphrase(
    aff_text: str,
    neg_text: str,
    *,
    owner_is_aff: bool,
) -> bool:
    """Return True iff ``aff_text`` and ``neg_text`` form an exact scoped implicit-negation
    paraphrase pair where every negated clause in ``neg_text`` negates the SAME paired concept
    expressed affirmatively in ``aff_text`` (B-R12 P1-2)."""
    aff_norm = normalize.strip_invisible_and_nfkc(aff_text).strip()
    neg_norm = normalize.strip_invisible_and_nfkc(neg_text).strip()
    if not aff_norm or not neg_norm:
        return False
    if _text_has_genuine_negation(aff_norm):
        return False
    neg_clauses = [
        cl.strip()
        for cl in _CLAUSE_SPLIT_RE.split(neg_norm)
        if cl.strip() and _text_has_genuine_negation(cl.strip())
    ]
    if not neg_clauses:
        if not _text_has_genuine_negation(neg_norm):
            return False
        neg_clauses = [neg_norm]
    return all(
        _single_neg_clause_matches_aff_pair(aff_norm, ncl, owner_is_aff=owner_is_aff)
        for ncl in neg_clauses
    )

_PURE_OWNER_SELF_RETRACT_RE = re.compile(
    r"(?:刚才说错了|我撤回|那条不对|前面说错了|我说错了|上次说错了|之前说错了|刚说错了|刚才胡说的|"
    r"(?:前面|刚才|之前|上面|刚刚|那条|这条)(?:说的|记的)?不算(?:数)?|"
    r"把(?:这条|那条|这个|那个)?(?:记忆|记录|信息)(?:删掉|删除|忘掉|清除)|"
    r"(?:这条|那条|这个|那个)(?:记忆|记录|信息)(?:忘掉|删掉|删除|清除))",
    re.IGNORECASE,
)

_SELF_INTRO_NAME_RE = re.compile(
    r"(?:我是|我叫|叫我|喊我|称呼我|称我|名字叫|名字是|外号叫|外号是|昵称叫|昵称是|绰号叫|绰号是|"
    r"本名叫|本名是|大名叫|大名是|小名叫|小名是|真名叫|真名是|网名叫|网名是)(?:为|做)?"
    r"([^\s，,。！!？?、；;：:()（）\[\]【】]{2,8}?)"
    r"(?:就好|就行|好了|可以了|得了|就行啦|就好了|吧|啊|呀|哦|啦|哈|呢|的|$|[\s，,。！!？?、；;：:()（）\[\]【】])"
)

_PURE_DENIAL_PREFIX = (
    r"^(?:(?:算了|帮我|请|麻烦|快|赶紧|直接|全都|都|还是|"
    r"把(?:它|这[条个句段]?|那[条个句段]?)|"
    r"我|你|刚才|刚刚|前面|上句|那条|这条|那是|这是|其实|真的|纯属|完全是?|根本(?:就是|是)?|完全)\s*)*"
)
_PURE_DENIAL_SUFFIX = r"(?:吧|啊|呀|呢|啦|了|的|哦|哈|嘛|吗|噢|呗|[!！。.~～?？\s])*$"
_PURE_HARD_DENIAL_CORE = (
    r"假的|胡扯|造谣|虚构|辟谣|没这回事|没有这回事|没有的事|不是真的|才怪|别信|"
    r"别乱记|别记|不算(?:数)?|作废|撤回|忘掉|忘了|删掉|删了|" + _EN_META_FAKE_FALSE_RE.pattern
)
_PURE_META_DENIAL_RE = re.compile(
    _PURE_DENIAL_PREFIX
    + r"(?:"
    + _PURE_HARD_DENIAL_CORE
    + r"|瞎说|胡说|你?记错了|搞错了|弄错了|说错了|不对|才不是|并不是|并非(?:如此)?)"
    + _PURE_DENIAL_SUFFIX,
    re.IGNORECASE,
)
_PURE_HARD_DISQUALIFIER_RE = re.compile(
    _PURE_DENIAL_PREFIX + r"(?:" + _PURE_HARD_DENIAL_CORE + r"|瞎扯|扯淡)" + _PURE_DENIAL_SUFFIX,
    re.IGNORECASE,
)
_PURE_DIRECTIONAL_CORRECTION_RE = re.compile(
    r"^(?:(?:我|你|刚才|刚刚|前面|上句|那条|这条|那是|这是|其实|真的|完全是?|根本(?:就是|是)?|压根|实在)\s*)*"
    r"(?:你?记错了|搞错了|弄错了|说错了|胡说的?|瞎说的?|并不对|不对|才不是|并不是|并非(?:如此)?)"
    + _PURE_DENIAL_SUFFIX,
    re.IGNORECASE,
)
_META_DENIAL_CLAUSE_SPLIT_RE = re.compile(
    r"[,，。！？!?;；\n\r]+|(?<=[\u4e00-\u9fff])\s+|\s+(?=[\u4e00-\u9fff])|\s{2,}"
)

_GENERIC_TARGET_STOP_RE = re.compile(
    r"(?:其实|确实|真的|本来|原来|反正|顺便|另外|关于|对于|非常|比较|特别|"
    r"今天|昨天|明天|前天|刚才|刚刚|上次|之前|以前|现在|目前|最近|平时|一直|总是|"
    r"大家|各位|自己|别人|人家|我们|你们|他们|她们|这个|那个|这些|那些|这里|那里|"
    r"已经|正在|曾经|居然|竟然|可能|应该|可以|需要|觉得|感觉|知道|认为|以为|好像|似乎|"
    r"但是|不过|可是|因为|所以|如果|要是|虽然|尽管|而且|并且|或者|否则|于是|然后|"
    r"没有|不是|就是|只是|还是|都是|也是|真是|一个|一下|一些|一样|一起|一点|有点|"
    r"什么|怎么|为什么|为啥|哪里|哪儿|哪个|我家|我的|你的|他的|她的)"
)

_PEER_SELF_DISCLOSURE_RE = re.compile(r"^\s*(?:我|俺|本人)")
_PEER_HEARSAY_RE = re.compile(r"(?:听说|觉得|好像|估计|以为|据说)")
_OWNER_ME_TOO_RE = re.compile(r"(?:我也|俺也|本人也)")

_OPEN_WH_RE = re.compile(
    r"(?:什么|啥|哪[里儿个边位]|怎么[样办]?|为[什啥]么|多久|多长|多少|几[岁个次点年天]|"
    r"谁|干[嘛啥]|做[什啥]么|有何|有什么)"
)

_OPEN_QUESTION_RE = re.compile(
    r"(?:"
    r"(?:什么|啥|哪[里儿个边位]|怎么[样办]?|为[什啥]么|多久|多长|多少|几[岁个次点年天]|谁|干[嘛啥]|做[什啥]么|有何|有什么)"
    r"[^。！!\n]{0,24}(?:[?？]|[吗呢呀啊嘛]\s*$|\s*$)"
    r"|"
    r"[?？]\s*$"
    r")",
    re.IGNORECASE,
)

_LEADING_YES_NO_RE = re.compile(
    r"(?:"
    r"(?:是不是|难道不是)[^。！!？?\n]{0,36}(?:[。！!？?]|$)"
    r"|"
    r"(?:对不对|对吧|是吧|肯定[^。！!？?\n]{0,16}吧|应该[^。！!？?\n]{0,16}吧)(?:[。！!？?\s]|$)"
    r"|"
    r"你(?:平时|家里|现在|目前|以前|之前|最近|好像|似乎)?(?:"
    r"(?:养了?|住在|住过|喜欢|爱吃|爱喝|讨厌|害怕|去过|学过|做过|买过|当过|干过|玩过|来自)"
    r"(?:(?!(?:什么|啥|哪|怎么|多久|多长|多少|几|谁))[^，,。！？!?\n]){1,24}"
    r"|"
    r"(?:是|有|在)"
    r"(?:(?!(?:什么|啥|哪|怎么|多久|多长|多少|几|谁))[^，,。！？!?\n]){2,24}"
    r"|"
    r"对(?:(?!(?:什么|啥|哪|怎么|多久|多长|多少|几|谁))[^，,。！？!?\n]){1,12}过敏"
    r")(?:吗[?？!！]|吧[?？])"
    r")"
)
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?\n]+")
_CLAUSE_SPLIT_HEAD = (
    r"[，,。！？!?\n\r\t；;、~～/|／｜—…：]+|(?<!\d):(?!\d)|\.{2,}|"
    r"(?<=[\u4e00-\u9fff])\s+|\s+(?=[\u4e00-\u9fff])|\s{2,}"
)
_CLAUSE_CONJ_COMMON = (
    r"而且|并且|(?:但是|(?<!不)但(?!凡|愿|书|求|丁|马|凭|得|见|闻|使))|"
    r"不过(?!敏|期|分|关|瘾|来|去|问|如此|头|意|多|度)|可是|然而|"
    r"而是|(?<![退忘冷推难])却(?!步)|"
    r"(?<![不没别未无莫勿归偿退返])还(?!原|款|钱|债|手|击|价|愿)|"
    r"(?<![不没别未无莫勿])又"
)
_CLAUSE_SPLIT_RE = re.compile(
    rf"{_CLAUSE_SPLIT_HEAD}|(?<=[\u4e00-\u9fff0-9a-zA-Z])(?:{_CLAUSE_CONJ_COMMON})|(?<![A-Za-z])(?:but|however)(?![A-Za-z])",
    re.IGNORECASE,
)
_TOMBSTONE_CLAUSE_SPLIT_RE = re.compile(
    rf"{_CLAUSE_SPLIT_HEAD}|(?<=[\u4e00-\u9fff0-9a-zA-Z])(?:{_CLAUSE_CONJ_COMMON}|以及|同时|还有|(?<![而并尚暂姑])且)|(?<![A-Za-z])(?:and|but|however)(?![A-Za-z])",
    re.IGNORECASE,
)
_POLARITY_CLAUSE_SPLIT_RE = re.compile(
    _TOMBSTONE_CLAUSE_SPLIT_RE.pattern
    + r"|(?<=[\u4e00-\u9fff0-9A-Za-z])(?=也(?!许|就是|罢|好|行))"
    + r"|(?<=[\u4e00-\u9fff0-9A-Za-z])(?<![不仅])(?=(?:只是|就是)(?![说嘛吗呢啦的]|了(?:$|[\s，,。！？!?])))"
    + r"|(?<=[\u4e00-\u9fff0-9A-Za-z])(?=并(?!非|不|未|列|排|发|购|存|行|重|驾|蒂|肩|联|网|入|给|为|称))"
    + r"|\s+\b(?:while|whereas|although|though|but|yet)\b\s+",
    re.IGNORECASE,
)
_ECHO_DISBELIEF_RE = re.compile(
    r"(?:怎么可能|咋可能|哪有|哪里有|哪儿有|不可能|才没有|才没|根本没有|根本没|压根没有|压根没|才怪|怎么会|咋会|绝不可能|"
    r"胡说的?|瞎扯的?|扯淡的?|才不是(?!不|没)|(?:根本|压根|完全)不是(?!不|没)|没(?:有)?这?回事|没有的事)",
    re.IGNORECASE,
)
_RHETORICAL_INVERT_PREFIX_RE = re.compile(
    r"(?:谁说|谁讲|哪有说|哪儿说|哪里说|哪里有|哪儿有|哪有|怎么可能|咋可能|怎么会|怎会|咋会"
    r"|(?<!问)(?<!知道)(?<!记得)(?<!告诉)(?<!忘了)(?<!猜)(?<!查)"
    r"(?:我|俺|本人|自己)(?:哪里|哪儿|什么时候|啥时候)(?!都|可以|行|能|好|去哪|在哪|有哪|买到|买得到|卖)"
    r"|(?<!问)(?<!问我)(?<!问你)(?<!问他)(?<!问她)(?<!知道)(?<!记得)(?<!告诉)"
    r"(?:哪里|哪儿|什么时候|啥时候)(?:有|住|去过|吃过|爱|喜欢|养|是|说过|讲过|做过|买过|学过|干过|玩过|在))"
)
_RHETORICAL_DOUBLE_NEG_PREFIX_RE = re.compile(
    r"(?:谁说|哪有说|哪儿说|哪里说|谁讲|怎么可能|咋可能|难道)"
)
_RHETORICAL_DOUBLE_NEG_RE = re.compile(
    r"(?:难道不|才不是[不没]|并不是[不没]|并非[不没])"
)
_TRAILING_PROHIBITION_RE = re.compile(
    r"(?:(?:千万|绝对|麻烦|请|你|你们|大家)?(?:别|不要|休要|莫要|勿|少)(?:再|去|给|乱|瞎|胡|不)?(?:"
    r"造谣|乱说|乱记|瞎说|胡说|乱写|瞎写|乱编|瞎编|误会|误解|扯|胡扯|瞎扯|乱讲|瞎讲|"
    r"信|听|传|提|问|说|讲|记|写|编|黑|抹黑|泼脏水|带节奏|瞎猜|乱猜|胡猜|乱传|瞎传|当真"
    r").*$)"
)
_IMPERATIVE_PROHIBITION_RE = re.compile(
    r"(?:(?<!特|区|分|识|类|级|性|个|甄|辨|离|道|临|惜|送|告|有)别(?!人|的|说|致|处|样|离|墅)"
    r"|不要|休要|莫要|勿)"
)
_CLAUSE_PUNCT_SPLIT_RE = re.compile(r"[，,。！？!?\n\r；;]+")
_TRAILING_REINFORCED_DENIAL_RE = re.compile(
    r"(?:根本没有|根本没|没这回事|没有的事|才不是|不是真的|不可能|压根没|压根不|"
    r"完全没有|完全不是|我才不|才不).*$"
)
_RHETORICAL_PRONOUN_ONLY_RE = re.compile(
    r"^(?:我|俺|本人|自己|你|他|她|它|我们|你们|他们|她们|人家|大家)$"
)
_STANDALONE_DENIAL_TAIL_RE = re.compile(
    r"^(?:(?:根本|压根|完全|才|绝对|实在|真|真的)?(?:没有(?:的事|这回事)?|没这回事|没这事|没有过|"
    r"不是(?:真的|事实)?|不可能(?:的)?|不会(?:的)?|并非如此|不存在(?:的)?))"
    r"[啊呀吧呢啦了的吗嘛哦哈!！。.~～?？\s]*$"
)
_RHETORICAL_HEAD_SUBJ_RE = re.compile(
    r"^(?:(?:我|俺|本人|自己|你|他|她|它|咱|咱们|我们|你们|他们|她们|大家|别人|人家|这|那|这里|那里)"
    r"(?:从来|一直|平时|根本|压根|其实|也|都|就|才)?)?$"
)
_NEG_AUX_STRIP_RE = re.compile(
    r"^(?:根本没有|根本没|根本不|压根没|压根不|完全没有|完全不是|才不是|才不|并不是|并非|没有|不是|不会|不能|不可|不|没|无|未|非|莫|勿|讨厌|厌恶|"
    r"(?:don't|doesn't|didn't|won't|can't|cannot|never|not|no|hate|dislike)\b)\s*",
    re.IGNORECASE,
)
_PARTICLE_ONLY_STRIP_RE = re.compile(r"[啊呀吧呢啦了的吗嘛哦哈哇哟地得\s\W_]+", re.UNICODE)
_ALLERGY_EN_RE = re.compile(r"\ballerg(?:ic|ies)\b", re.IGNORECASE)

_FIRST_PERSON_SELF_RE = re.compile(r"(?:我|俺|本人|自己)")
_REPEAT_FOLD_SUFFIX_RE = re.compile(r"（群内连续复读×\d+）")
_SPAN_STRIP_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_MEDIA_TAG_RE = re.compile(r"\[[^\]]{1,24}\]")

_FILLER_STRIP_RE = re.compile(
    r"(?:哈哈+|嘻嘻+|嘿嘿+|对啊|对呀|对对对|是的|确实如此|确实|真的|差不多|嗯+|哦+|"
    r"好吧|好的|笑死|没毛病|妥妥的|太对了|说得对|也是|就是|那可不|可不是|啊|呀|吧|呢|嘛|啦|咯)"
)
_ASCII_WORD_RE = re.compile(r"[a-z0-9_+#.-]{2,}", re.IGNORECASE)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


# ---------------------------------------------------------------------------
# Trust Hierarchy & LLM Provenance Sanitization (Rule 4)
# ---------------------------------------------------------------------------

def trust_rank(origin: Any) -> int:
    """Return numeric trust rank for an ``evidence_origin`` string."""
    key = str(origin or "").strip().lower()
    return TRUST_RANK.get(key, 0)


def can_overwrite_trust(new_origin: Any, existing_origin: Any) -> bool:
    """Return True iff ``new_origin`` is allowed to overwrite ``existing_origin``."""
    if not str(existing_origin or "").strip():
        return True
    return trust_rank(new_origin) >= trust_rank(existing_origin)


def highest_trust_origin(origin_a: Any, origin_b: Any) -> str:
    """Return the higher-trust origin between two ``evidence_origin`` labels."""
    oa = str(origin_a or "legacy_v3").strip().lower() or "legacy_v3"
    ob = str(origin_b or "legacy_v3").strip().lower() or "legacy_v3"
    return oa if trust_rank(oa) >= trust_rank(ob) else ob


def sanitize_llm_provenance(op_dict: Any) -> dict[str, Any]:
    """Strip all system-owned provenance/lineage/confidence override keys from an LLM JSON dict (MEM-C2)."""
    if not isinstance(op_dict, dict):
        return {}
    return {k: v for k, v in op_dict.items() if str(k) not in LLM_FORBIDDEN_OVERRIDE_KEYS}


# ---------------------------------------------------------------------------
# 1. Pragmatic Gate, Cue Detection & Text Normalization
# ---------------------------------------------------------------------------

def normalize_pragmatic_mode(val: Any) -> str:
    s = normalize.strip_invisible_and_nfkc(val).strip().lower()
    return s if s in PRAGMATIC_MODES else ""


def normalize_disclosure_policy(val: Any, text: str = "", *, allow_never: bool = False) -> str:
    s = normalize.strip_invisible_and_nfkc(val).strip().lower()
    allowed = VALID_DISCLOSURE_POLICIES if allow_never else LLM_DISCLOSURE_POLICIES
    norm_text = normalize.strip_invisible_and_nfkc(text)
    span_text = normalize_for_span(norm_text) if norm_text else ""
    is_allergy = (
        ("过敏" in norm_text)
        or ("过敏" in span_text)
        or ("allergy" in norm_text.lower())
        or ("allergy" in span_text)
        or bool(_ALLERGY_EN_RE.search(norm_text))
        or ("allergic" in span_text)
        or ("allergies" in span_text)
    )
    if s in allowed:
        if s == "normal" and is_allergy:
            return "implicit_only"
        return s
    if is_allergy:
        return "implicit_only"
    return "normal"


def normalize_memory_disclosure_policy(
    val: Any,
    *,
    text: str = "",
    category: str = "",
    keywords: Any = None,
    allow_never: bool = False,
) -> str:
    """Normalize disclosure_policy across text, category, keywords, and cross-field joins (R15 P2-4)."""
    t = str(text or "").strip()
    c = str(category or "").strip()
    kw_items: list[str] = []
    if isinstance(keywords, (list, tuple, set)):
        kw_items = [str(k).strip() for k in keywords if str(k).strip()]
    elif isinstance(keywords, str) and keywords.strip():
        s = keywords.strip()
        if s.startswith("[") and s.endswith("]"):
            parsed = db.json_loads_safe(s, None)
            if isinstance(parsed, list):
                kw_items = [str(k).strip() for k in parsed if str(k).strip()]
            else:
                kw_items = [s]
        else:
            kw_items = [s]
    kw_str = " ".join(kw_items)
    eff = normalize_disclosure_policy(val, text=f"{t} {c} {kw_str}".strip(), allow_never=allow_never)
    if eff == "normal":
        for comb in (
            f"{t} {c}".strip(),
            f"{c} {t}".strip(),
            f"{t} {kw_str}".strip(),
            f"{kw_str} {t}".strip(),
            f"{c} {kw_str}".strip(),
            f"{kw_str} {c}".strip(),
        ):
            if comb and normalize_disclosure_policy("normal", text=comb, allow_never=allow_never) != "normal":
                eff = "implicit_only"
                break
        if eff == "normal" and len(kw_items) >= 2:
            rev_kw = " ".join(reversed(kw_items))
            if normalize_disclosure_policy("normal", text=rev_kw, allow_never=allow_never) != "normal":
                eff = "implicit_only"
    return eff


def detect_sarcasm_cue(text: str) -> bool:
    """Detect sarcasm/joking cues after invisible-char stripping & NFKC normalization."""
    if not text:
        return False
    norm = normalize.strip_invisible_and_nfkc(text)
    return bool(norm and _SARCASM_CUE_RE.search(norm))


def has_whole_message_disqualifier(text: str) -> bool:
    """Return True if ``text`` carries a sarcasm, joke, fabrication, or whole-message retraction
    disqualifier (invalidating the entire message regardless of clause position — R16 P1-4, P1-1d)."""
    if not text:
        return False
    norm = normalize.strip_invisible_and_nfkc(text).strip()
    if not norm:
        return False
    norm_no_code = _INLINE_CODE_SPAN_RE.sub(" ", norm).strip()
    if not norm_no_code:
        return False
    if (
        _SARCASM_CUE_RE.search(norm_no_code)
        or _SARCASM_DISCLAIMER_CUE_RE.search(norm_no_code)
        or _WHOLE_MSG_DISQUALIFIER_RE.search(norm_no_code)
    ):
        return True
    if _PURE_HARD_DISQUALIFIER_RE.match(norm_no_code) or _PURE_EN_FAKE_FALSE_BUBBLE_RE.match(norm_no_code):
        return True
    for cl in _META_DENIAL_CLAUSE_SPLIT_RE.split(norm_no_code):
        cls = cl.strip()
        if cls and _PURE_HARD_DISQUALIFIER_RE.match(cls):
            return True
    return False


def _is_directional_denial_clause(clause: str) -> bool:
    """Return True if a single clause carries a directional correction/error cue
    (e.g. '不对', '你记错了', '搞错了', '说错了', '弄错了', '瞎说的', '胡说的', '我才不是...', '并不是...')."""
    s = normalize.strip_invisible_and_nfkc(clause).strip()
    if not s:
        return False
    s_no_code = _INLINE_CODE_SPAN_RE.sub(" ", s).strip()
    if not s_no_code:
        return False
    return bool(
        _DIRECTIONAL_CORRECTION_CUE_RE.search(s_no_code)
        or _PURE_DIRECTIONAL_CORRECTION_RE.match(s_no_code)
    )


def has_message_disclaimer_or_meta_denial(
    text: str,
    *,
    allow_standalone_en_token: bool = True,
) -> bool:
    """Return True if ``text`` carries a disclaimer or meta-denial cue (B-R13 P1-1, B-R14 P1-2, P1-1d).

    Checks inline disclaimer/meta-denial cues AND clause-level standalone/trailing retractions
    (``搞错了|说错了|弄错了|记错了|别乱记|别记|不算|作废|删掉|删了|忘掉|忘了|虚构的|才不是|并不是|并非|不对|撤回|瞎说的|胡说的|that's fake|it's false|...``).
    When ``allow_standalone_en_token=False`` (used on sub-clauses split out of a larger mixed CJK/ASCII
    sentence), a bare English token ``fake`` or ``false`` does NOT match — preventing CJK whitespace
    splitting of ``"我平时用 fake 数据测接口"`` from falsely treating the middle word ``fake`` as a retraction.
    """
    if not text:
        return False
    norm = normalize.strip_invisible_and_nfkc(text).strip()
    if not norm:
        return False
    norm_no_code = _INLINE_CODE_SPAN_RE.sub(" ", norm).strip()
    if not norm_no_code:
        return False
    if _SARCASM_DISCLAIMER_CUE_RE.search(norm_no_code) or _MESSAGE_META_DENIAL_CUE_RE.search(norm_no_code):
        return True
    if _PURE_META_DENIAL_RE.match(norm_no_code):
        return True
    if allow_standalone_en_token and _PURE_EN_FAKE_FALSE_BUBBLE_RE.match(norm_no_code):
        return True
    for cl in _META_DENIAL_CLAUSE_SPLIT_RE.split(norm_no_code):
        cls = cl.strip()
        if cls and _PURE_META_DENIAL_RE.match(cls):
            return True
    return False


def is_polite_ack(text: str) -> bool:
    s = normalize.strip_invisible_and_nfkc(text).strip()
    return (not s) or (len(s) <= 18 and bool(_POLITE_ACK_RE.match(s)))


# A person fixing a fact ("记错了，是欠你两百万" / "不是小红的，是小明的"). These look like
# "echo then deny" to the anti-poisoning rules, so they are recognised up front and let through.
_HUMAN_CORRECTION_RE = re.compile(
    r"(?:你?(?:又|还|也)?记错了?|搞错了|弄错了|说错了|写错了|记反了?|搞反了|认错人|张冠李戴|"
    r"纠正一下|更正一下|其实是|实际上是|明明是|"
    r"不是[^，,。！？!?\s]{1,12}[，,、\s]*(?:而|那)?是(?!不是))"
)


def is_human_correction_message(text: str) -> bool:
    """True if a message plainly corrects an earlier claim (memory or bot statement)."""
    norm = normalize.strip_invisible_and_nfkc(str(text or ""))
    return bool(norm) and bool(_HUMAN_CORRECTION_RE.search(norm))


def has_correction_cue(text: str) -> bool:
    """Return True if text contains a deterministic negation or explicit-correction cue (MEM-C2)."""
    if not text:
        return False
    norm = normalize.strip_invisible_and_nfkc(text)
    if not norm:
        return False
    return bool(
        tokenizer.has_negation_cue(norm)
        or _EXPLICIT_CORRECTION_RE.search(norm)
        or _HUMAN_CORRECTION_RE.search(norm)
    )


def normalize_for_span(text: str) -> str:
    if not text:
        return ""
    stripped = _REPEAT_FOLD_SUFFIX_RE.sub("", str(text))
    norm = normalize.strip_invisible_and_nfkc(stripped).lower()
    return _SPAN_STRIP_RE.sub("", norm)


def is_pragmatic_blocked(pragmatic_mode: str, kind: str) -> bool:
    """Block non-literal pragmatic modes from creating/reinforcing factual memories."""
    pm = normalize_pragmatic_mode(pragmatic_mode)
    if not pm:
        return False
    if str(kind or "stable").strip().lower() == "joke" and pm in ("joke_sarcasm", "roleplay"):
        return False
    return pm in BLOCKED_STABLE_PRAGMATICS


# ---------------------------------------------------------------------------
# 2. Content Terms & Substantive Overlap Helpers
# ---------------------------------------------------------------------------

def _content_terms(text: str) -> set[str]:
    norm = normalize.strip_invisible_and_nfkc(text)
    info = tokenizer.extract_content_terms(norm)
    out = set(info.get("ascii_terms") or ())
    out.update(info.get("proper_terms") or ())
    out.update(info.get("cjk_bigrams") or ())
    return {t.lower() for t in out if t and len(t.strip()) >= 2}


def _substantive_units(text: str) -> tuple[set[str], set[str]]:
    """Return ``(substantive_cjk_chars, substantive_ascii_words)`` excluding stopwords & fillers."""
    norm = normalize.strip_invisible_and_nfkc(text).lower()
    cleaned = _FILLER_STRIP_RE.sub("", norm)
    cjk = {
        ch for ch in _CJK_CHAR_RE.findall(cleaned)
        if ch not in tokenizer.SINGLE_CHAR_STOPWORDS
    }
    asc = {
        tok for tok in _ASCII_WORD_RE.findall(cleaned)
        if tok not in tokenizer._EN_STOPWORDS
    }
    return cjk, asc


def _has_substantive_overlap(text_a: str, text_b: str) -> bool:
    """Return True if ``text_a`` and ``text_b`` share non-trivial substantive factual overlap."""
    if not text_a or not text_b:
        return False
    norm_a = normalize.strip_invisible_and_nfkc(text_a)
    norm_b = normalize.strip_invisible_and_nfkc(text_b)
    if norm_a and norm_b and any(
        (aff_re.search(norm_a) and neg_re.search(norm_b))
        or (aff_re.search(norm_b) and neg_re.search(norm_a))
        for aff_re, neg_re, _ in _IMPLICIT_NEG_STATIC_RULES
    ):
        return True
    terms_a = _content_terms(text_a)
    terms_b = _content_terms(text_b)
    if terms_a and terms_b and (terms_a & terms_b):
        return True
    cjk_a, asc_a = _substantive_units(text_a)
    cjk_b, asc_b = _substantive_units(text_b)
    if asc_a and asc_b and (asc_a & asc_b):
        return True
    shared_cjk = cjk_a & cjk_b
    if len(shared_cjk) >= 2:
        return True
    if len(shared_cjk) == 1 and len(cjk_a) == 1 and len(cjk_b) <= 3:
        return True
    return False


def _strip_owner_names_only(text: str, owner_names: set[str] | None = None) -> str:
    """Strip ONLY known owner display names / nicknames (preserving substantive predicates)."""
    s = normalize.strip_invisible_and_nfkc(text)
    if not s or not owner_names:
        return s
    variants_by_lower: dict[str, str] = {}
    flex_patterns: list[tuple[int, str]] = []
    seen_flex: set[str] = set()
    for name in owner_names:
        n_clean = normalize.strip_invisible_and_nfkc(name).strip()
        if len(n_clean) >= 2:
            variants_by_lower.setdefault(n_clean.lower(), n_clean)
            n_span = normalize_for_span(n_clean)
            if len(n_span) >= 2:
                variants_by_lower.setdefault(n_span.lower(), n_span)
            parts = [p for p in re.split(r"[\s._\-·•]+", n_clean) if p]
            if len(parts) >= 2 and sum(len(p) for p in parts) >= 2:
                lead = r"(?<![A-Za-z0-9])" if (parts[0][0].isascii() and parts[0][0].isalnum()) else ""
                trail = r"(?![A-Za-z0-9])" if (parts[-1][-1].isascii() and parts[-1][-1].isalnum()) else ""
                flex_pat = r"(?i)" + lead + r"[\s._\-·•]+".join(re.escape(p) for p in parts) + trail
                if flex_pat not in seen_flex:
                    seen_flex.add(flex_pat)
                    flex_patterns.append((len(n_clean), flex_pat))
    for _plen, flex_pat in sorted(flex_patterns, key=lambda x: x[0], reverse=True):
        s = re.sub(flex_pat, " ", s)
    for pat_txt in sorted(variants_by_lower.values(), key=len, reverse=True):
        s = re.sub(re.escape(pat_txt), " ", s, flags=re.IGNORECASE)
    return s


def _strip_owner_names_and_generics(text: str, owner_names: set[str] | None = None) -> str:
    """Strip known owner display names and generic discourse/time words for target overlap checks."""
    s = _strip_owner_names_only(text, owner_names)
    if not s:
        return ""
    s = _GENERIC_TARGET_STOP_RE.sub(" ", s)
    return s


def _collect_owner_names(
    owner_uid: str,
    msgs: list[dict[str, Any]] | None = None,
    *,
    extra_texts: list[str] | tuple[str, ...] = (),
    conn: sqlite3.Connection | None = None,
) -> set[str]:
    """Collect known display names / nicknames / self-intro names for ``owner_uid``."""
    names: set[str] = set()
    norm_owner = db.sanitize_uid(owner_uid)
    if norm_owner and msgs:
        for m in msgs:
            if not isinstance(m, dict) or db.sanitize_uid(m.get("sender_uid")) != norm_owner:
                continue
            sn = normalize.strip_spoofed_role_tags(m.get("sender_name") or "").strip()
            if len(sn) >= 2:
                names.add(sn)
            mtxt = normalize.strip_invisible_and_nfkc(m.get("text") or "")
            if mtxt:
                for m_intro in _SELF_INTRO_NAME_RE.findall(mtxt):
                    mi = str(m_intro or "").strip()
                    if len(mi) >= 2:
                        names.add(mi)
    for txt in extra_texts or ():
        nt = normalize.strip_invisible_and_nfkc(txt)
        if nt:
            for m_intro in _SELF_INTRO_NAME_RE.findall(nt):
                mi = str(m_intro or "").strip()
                if len(mi) >= 2:
                    names.add(mi)
    if conn is not None and norm_owner:
        try:
            rows = conn.execute(
                "SELECT nicknames_json FROM profiles WHERE profile_key IN (?, ?)",
                (f"user_public:{norm_owner}", f"dm:{norm_owner}"),
            ).fetchall()
            for r in rows:
                nicks = db.json_loads_safe(r[0], [])
                if isinstance(nicks, list):
                    for nk in nicks:
                        sn = normalize.strip_spoofed_role_tags(str(nk or "")).strip()
                        if len(sn) >= 2:
                            names.add(sn)
        except sqlite3.Error:
            pass
    return names


def _has_target_substantive_overlap(
    quote_text: str,
    target_text: str,
    owner_names: set[str] | None = None,
) -> bool:
    """Return True iff owner quote shares substantive predicate overlap with ``target_text``
    excluding generic stop/discourse words and owner-name-only overlap (B-R2 P0-2)."""
    if not quote_text or not target_text:
        return False
    q_clean = _strip_owner_names_and_generics(quote_text, owner_names)
    t_clean = _strip_owner_names_and_generics(target_text, owner_names)
    if not q_clean.strip() or not t_clean.strip():
        return False
    return _has_substantive_overlap(q_clean, t_clean)


def _clean_rhetorical_tail(tail: str) -> str:
    after_clause = _CLAUSE_PUNCT_SPLIT_RE.split(tail, maxsplit=1)[0]
    after = _IMPERATIVE_PROHIBITION_RE.sub(" ", _TRAILING_PROHIBITION_RE.sub("", after_clause)).strip()
    m_rd = _TRAILING_REINFORCED_DENIAL_RE.search(after)
    if m_rd and m_rd.start() >= 2 and not _RHETORICAL_PRONOUN_ONLY_RE.match(after[: m_rd.start()].strip()):
        after = after[: m_rd.start()].strip()
    return after


def _is_rhetorical_double_negation(text: str) -> bool:
    """Return True if ``text`` is a rhetorical double-negation expressing an affirmative stance."""
    if not text:
        return False
    norm = normalize.strip_invisible_and_nfkc(text)
    if not norm:
        return False
    cleaned = _END_POSITIVE_IDIOM_RE.sub(" ", norm)
    m_dn = _RHETORICAL_DOUBLE_NEG_RE.search(cleaned)
    if m_dn:
        before = cleaned[: m_dn.start()]
        after = _clean_rhetorical_tail(cleaned[m_dn.end() :])
        if (
            after
            and not _STANDALONE_DENIAL_TAIL_RE.match(after)
            and len(_PARTICLE_ONLY_STRIP_RE.sub("", after)) >= 2
            and not tokenizer.has_negation_cue(before)
            and not _RHETORICAL_INVERT_PREFIX_RE.search(before)
            and not tokenizer.has_negation_cue(after)
        ):
            return True
    m_inv = _RHETORICAL_DOUBLE_NEG_PREFIX_RE.search(cleaned)
    if m_inv and not tokenizer.has_negation_cue(cleaned[: m_inv.start()]):
        after = _clean_rhetorical_tail(cleaned[m_inv.end() :])
        if not after or _STANDALONE_DENIAL_TAIL_RE.match(after):
            return False
        m_neg = tokenizer.NEGATION_RE.search(after)
        if m_neg:
            head_before_neg = after[: m_neg.start()].strip()
            if head_before_neg and not _RHETORICAL_HEAD_SUBJ_RE.match(head_before_neg):
                return False
            neg_and_rest = after[m_neg.start() :].strip()
            if _STANDALONE_DENIAL_TAIL_RE.match(neg_and_rest):
                return False
            pred_rest = _NEG_AUX_STRIP_RE.sub("", neg_and_rest, count=1).strip()
            if len(_PARTICLE_ONLY_STRIP_RE.sub("", pred_rest)) >= 2:
                return True
    return False


def _strip_fold_and_norm(text: str) -> str:
    return normalize.strip_invisible_and_nfkc(_REPEAT_FOLD_SUFFIX_RE.sub("", str(text or ""))).strip()


def _split_clauses_with_spans(norm_raw: str) -> tuple[list[tuple[str, str]], list[tuple[int, int]]]:
    """Split pre-normalized ``norm_raw`` into ``([(clause, delim), ...], [(start, end), ...])``."""
    if not norm_raw:
        return [], []
    clauses: list[tuple[str, str]] = []
    spans: list[tuple[int, int]] = []
    pos = 0
    for m in _CLAUSE_SPLIT_RE.finditer(norm_raw):
        seg = norm_raw[pos : m.start()].strip()
        delim = norm_raw[m.start() : m.end()]
        if seg:
            clauses.append((seg, delim))
            spans.append((pos, m.start()))
        elif clauses:
            prev_seg, prev_d = clauses[-1]
            clauses[-1] = (prev_seg, prev_d + delim)
        pos = m.end()
    if pos < len(norm_raw):
        seg = norm_raw[pos:].strip()
        if seg:
            clauses.append((seg, ""))
            spans.append((pos, len(norm_raw)))
    return clauses, spans


def _split_clauses_with_delims(text: str) -> list[tuple[str, str]]:
    """Split ``text`` into ``[(clause_text, trailing_delim), ...]`` preserving punctuation like ``?``/``？``."""
    return _split_clauses_with_spans(_strip_fold_and_norm(text))[0]


def _locate_quote_clause_indices(norm_raw: str, quote: str) -> tuple[list[tuple[str, str]], list[int]]:
    """Return ``(clauses_with_delims, matched_clause_indices)`` for verbatim ``quote`` in ``norm_raw``."""
    clauses, clause_spans = _split_clauses_with_spans(norm_raw)
    if not clauses or not quote:
        return clauses, []
    q_norm = normalize_for_span(quote)
    if not q_norm:
        return clauses, []
    m_norm_chars: list[str] = []
    m_norm_to_raw: list[int] = []
    for idx_ch, ch in enumerate(norm_raw):
        for lch in ch.lower():
            if not _SPAN_STRIP_RE.match(lch):
                m_norm_chars.append(lch)
                m_norm_to_raw.append(idx_ch)
    m_norm = "".join(m_norm_chars)
    if not m_norm:
        return clauses, []
    matched_idxs: set[int] = set()
    search_from = 0
    q_len = len(q_norm)
    while True:
        hit = m_norm.find(q_norm, search_from)
        if hit < 0:
            break
        r_start = m_norm_to_raw[hit]
        r_end = m_norm_to_raw[hit + q_len - 1] + 1
        for cl_i, (c_s, c_e) in enumerate(clause_spans):
            if r_start < c_e and c_s < r_end:
                matched_idxs.add(cl_i)
        search_from = hit + 1
    return clauses, sorted(matched_idxs)


def _expand_quote_to_enclosing_clauses(raw_msg_text: str, quote: str) -> str:
    """Expand a verified sub-quote to its enclosing clause(s) in ``raw_msg_text`` (B-R8 P1-1)."""
    norm_raw = _strip_fold_and_norm(raw_msg_text)
    q_str = str(quote or "").strip()
    if not norm_raw:
        return q_str
    clauses, matched_idxs = _locate_quote_clause_indices(norm_raw, q_str)
    if not matched_idxs:
        return norm_raw
    return "，".join(clauses[i][0] for i in matched_idxs)


def _collect_same_speaker_follow_ups(
    msg: dict[str, Any],
    window_messages: list[dict[str, Any]] | None,
    *,
    bot_qq: str = "",
    max_follow_ups: int = 2,
) -> list[str]:
    """Return text of the immediate next 1-2 messages by the same speaker after ``msg`` in ``window_messages``."""
    if not isinstance(msg, dict) or not window_messages:
        return []
    eff_bot = db.sanitize_uid(bot_qq)
    su = db.sanitize_uid(msg.get("sender_uid"))
    if not su:
        return []
    seq = [
        wm
        for wm in window_messages
        if _is_non_bot_user_msg(wm, eff_bot) and db.sanitize_uid(wm.get("sender_uid")) == su
    ]
    if len(seq) < 2:
        return []
    target_id = int(msg.get("id") or 0)
    target_ts = db.parse_ts(msg.get("ts"), 0)
    target_txt = str(msg.get("text") or "")
    pos = -1
    if target_id > 0:
        pos = next((idx for idx, wm in enumerate(seq) if int(wm.get("id") or 0) == target_id), -1)
    if pos < 0:
        pos = next(
            (
                idx
                for idx, wm in enumerate(seq)
                if str(wm.get("text") or "") == target_txt and db.parse_ts(wm.get("ts"), 0) == target_ts
            ),
            -1,
        )
    if pos < 0:
        return []
    return [
        ft
        for wm in seq[pos + 1 : pos + 1 + max_follow_ups]
        for ft in (str(wm.get("text") or "").strip(),)
        if ft
    ]


def _has_claim_overlap(
    text: str,
    target: str,
    owner_names: set[str] | None,
    target_stripped: str,
) -> bool:
    return (
        _has_target_substantive_overlap(text, target, owner_names)
        if target_stripped
        else _has_substantive_overlap(text, target)
    )


def _extract_post_correction_clauses(text: str) -> list[str]:
    """Return substantive positive correction clauses strictly AFTER directional error/correction
    openers (e.g. '你记错了，我住在北京' -> ['我住在北京']), or [] if disqualified (R16 P1-4)."""
    norm_raw = _strip_fold_and_norm(text)
    if not norm_raw or has_whole_message_disqualifier(norm_raw):
        return []
    clauses = _split_clauses_with_delims(norm_raw)
    if not clauses:
        return []
    denial_idxs = [idx for idx, (cl, _d) in enumerate(clauses) if _is_directional_denial_clause(cl)]
    if not denial_idxs:
        if has_message_disclaimer_or_meta_denial(norm_raw):
            return []
        return [cl for cl, _d in clauses if len(normalize_for_span(cl)) >= 2]
    last_denial_idx = max(denial_idxs)
    return [
        cl
        for idx, (cl, _d) in enumerate(clauses)
        if idx > last_denial_idx
        and len(normalize_for_span(cl)) >= 2
        and not _is_directional_denial_clause(cl)
        and not (_ECHO_DISBELIEF_RE.search(cl) and not _is_rhetorical_double_negation(cl))
    ]


def _message_has_disqualifying_meta_denial_for_claim(
    raw_msg_text: str,
    *,
    quotes: list[str] | tuple[str, ...] = (),
    cand_str: str = "",
    owner_names: set[str] | None = None,
) -> bool:
    """Positional meta-denial check for affirmative claims (R16 P1-4)."""
    norm_raw = _strip_fold_and_norm(raw_msg_text)
    if not norm_raw:
        return False
    if has_whole_message_disqualifier(norm_raw):
        return True
    if not has_message_disclaimer_or_meta_denial(norm_raw):
        return False
    clauses = _split_clauses_with_delims(norm_raw)
    if not clauses:
        return True
    denial_idxs = [idx for idx, (cl, _d) in enumerate(clauses) if _is_directional_denial_clause(cl)]
    if not denial_idxs:
        return True
    denial_set = set(denial_idxs)
    last_denial_idx = max(denial_idxs)
    cand_clean = str(cand_str or "").strip()
    cand_stripped = _strip_owner_names_and_generics(cand_clean, owner_names).strip() if cand_clean else ""
    clean_quotes = [str(q or "").strip() for q in (quotes or ()) if str(q or "").strip()]
    if clean_quotes:
        for q in clean_quotes:
            if has_whole_message_disqualifier(q):
                return True
            _cls, q_idxs = _locate_quote_clause_indices(norm_raw, q)
            post_idxs = [i for i in q_idxs if i > last_denial_idx]
            if not post_idxs or any(i not in denial_set for i in q_idxs if i <= last_denial_idx):
                return True
            if cand_clean and not _has_claim_overlap(
                "，".join(clauses[i][0] for i in post_idxs), cand_clean, owner_names, cand_stripped
            ):
                return True
        return False
    surviving = _extract_post_correction_clauses(norm_raw)
    if not surviving:
        return True
    if cand_clean:
        cand_neg = _text_has_genuine_negation(cand_clean)
        return not any(
            _text_has_genuine_negation(scl) == cand_neg
            and _has_claim_overlap(scl, cand_clean, owner_names, cand_stripped)
            for scl in surviving
        )
    return False


def _has_echo_and_deny(
    cand_str: str,
    raw_msg_text: str,
    owner_names: set[str] | None = None,
    follow_up_texts: list[str] | tuple[str, ...] | None = None,
    *,
    quote: str = "",
) -> bool:
    """Return True if an echoed claim in ``raw_msg_text`` is denied by a subsequent clause in the same
    message or by an immediate same-speaker follow-up bubble (R15 P1-2, R16 P1-3)."""
    norm_raw = _strip_fold_and_norm(raw_msg_text)
    if not norm_raw:
        return False
    cand_s = str(cand_str or "").strip()
    follow_ups = [str(ft or "").strip() for ft in (follow_up_texts or ()) if str(ft or "").strip()][:2]
    clauses = _split_clauses_with_delims(norm_raw)
    if not clauses or (len(clauses) <= 1 and not follow_ups):
        return False

    cand_neg = _text_has_genuine_negation(cand_s) if cand_s else False
    anchor_idx = -1
    if quote:
        _cls_q, matched_idxs = _locate_quote_clause_indices(norm_raw, quote)
        if matched_idxs:
            same_pol = [i for i in matched_idxs if _text_has_genuine_negation(clauses[i][0]) == cand_neg]
            anchor_idx = min(same_pol or matched_idxs)

    if anchor_idx < 0 and cand_s:
        cand_stripped = _strip_owner_names_and_generics(cand_s, owner_names).strip()
        best_sc = 0
        best_idxs: list[int] = []
        for idx_cl, (cl_txt, _delim) in enumerate(clauses):
            if _text_has_genuine_negation(cl_txt) != cand_neg or not _has_claim_overlap(
                cl_txt, cand_s, owner_names, cand_stripped
            ):
                continue
            sc = _clause_overlap_score(
                _strip_owner_names_and_generics(cl_txt, owner_names).strip() if cand_stripped else cl_txt,
                cand_stripped or cand_s,
            )
            if sc > best_sc:
                best_sc, best_idxs = sc, [idx_cl]
            elif sc == best_sc and sc > 0:
                best_idxs.append(idx_cl)
        if not best_idxs:
            return False
        anchor_idx = min(best_idxs)

    if anchor_idx < 0:
        anchor_idx = 0

    target_ref = cand_s or clauses[anchor_idx][0]
    target_stripped = _strip_owner_names_and_generics(target_ref, owner_names).strip()

    def _clause_denies_target(scl: str, *, is_subclause: bool = True) -> bool:
        s_clean = str(scl or "").strip()
        if not s_clean:
            return False
        if has_message_disclaimer_or_meta_denial(s_clean, allow_standalone_en_token=(not is_subclause)):
            return True
        if _ECHO_DISBELIEF_RE.search(s_clean) and not _is_rhetorical_double_negation(s_clean):
            return True
        if (
            (not cand_neg)
            and _text_has_genuine_negation(s_clean)
            and _has_claim_overlap(s_clean, target_ref, owner_names, target_stripped)
            and not _is_valid_implicit_negation_paraphrase(target_ref, s_clean, owner_is_aff=True)
        ):
            return True
        return False

    if any(_clause_denies_target(scl) for scl, _d in clauses[anchor_idx + 1 :]):
        return True
    for ft in follow_ups:
        if has_message_disclaimer_or_meta_denial(ft) or any(
            _clause_denies_target(fcl) for fcl, _d in (_split_clauses_with_delims(ft) or [(ft, "")])
        ):
            return True
    return False


def _is_echo_and_deny_message(
    raw_msg_text: str,
    owner_names: set[str] | None = None,
    follow_up_texts: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """Return True iff every substantive affirmative clause in ``raw_msg_text`` is echo-and-denied
    by a subsequent clause or immediate same-speaker follow-up bubble (R15 P1-2)."""
    clauses = _split_clauses_with_delims(raw_msg_text)
    if not clauses:
        return False
    aff_clauses = [
        cl
        for cl, _d in clauses
        if cl and (not _text_has_genuine_negation(cl)) and len(normalize_for_span(cl)) >= 2
    ]
    if not aff_clauses:
        return False
    return all(
        _has_echo_and_deny(cl, raw_msg_text, owner_names, follow_up_texts, quote=cl)
        for cl in aff_clauses
    )


def _text_has_genuine_negation(text: str) -> bool:
    """Return True if ``text`` carries a genuine negation cue after stripping positive idioms
    and resolving rhetorical double-negation (B-R8 P1-1)."""
    if not text:
        return False
    norm = normalize.strip_invisible_and_nfkc(text)
    if not norm:
        return False
    cleaned = _END_POSITIVE_IDIOM_RE.sub(" ", norm)
    if _is_rhetorical_double_negation(cleaned):
        return False
    if tokenizer.has_negation_cue(cleaned):
        return True
    if _RHETORICAL_INVERT_PREFIX_RE.search(cleaned):
        return True
    return False


def _clause_overlap_score(clause: str, candidate_text: str) -> int:
    if not clause or not candidate_text or not _has_substantive_overlap(clause, candidate_text):
        return 0
    cl_cjk, cl_asc = _substantive_units(clause)
    cand_cjk, cand_asc = _substantive_units(candidate_text)
    return max(1, len(cl_cjk & cand_cjk) + len(cl_asc & cand_asc) * 2)


def _owner_clause_polarity(
    owner_quotes: list[str] | str,
    candidate_text: str,
) -> tuple[bool, bool, bool]:
    """Inspect clause-level polarity of owner quotes overlapping ``candidate_text``.

    Returns ``(has_match, any_best_negated, any_best_affirmative)`` where best clauses are
    the owner clause(s) with maximum substantive overlap against ``candidate_text``, after
    stripping positive idioms (``_END_POSITIVE_IDIOM_RE``).
    """
    if not owner_quotes or not candidate_text:
        return False, False, False
    quotes = [owner_quotes] if isinstance(owner_quotes, str) else list(owner_quotes)
    scored: list[tuple[int, bool]] = []
    for q in quotes:
        norm_q = normalize.strip_invisible_and_nfkc(q)
        if not norm_q:
            continue
        for cl in _POLARITY_CLAUSE_SPLIT_RE.split(norm_q):
            cl_s = cl.strip()
            if not cl_s:
                continue
            sc = _clause_overlap_score(cl_s, candidate_text)
            if sc > 0:
                scored.append((sc, _text_has_genuine_negation(cl_s)))
    if not scored:
        return False, False, False
    best_sc = max(sc for sc, _ in scored)
    top_flags = [is_neg for sc, is_neg in scored if sc == best_sc]
    return True, any(top_flags), any(not f for f in top_flags)


def _merge_bare_subject_clauses(
    clauses: list[str],
    owner_names: set[str] | None,
    counterpart_clauses: list[str] | None = None,
) -> list[str]:
    """Merge a bare subject prefix before '也'/'并' (e.g. '我' + '也不住在上海' or '张三' + '也不吃辣')
    so a bare subject never splits off as an independent affirmative clause."""
    if len(clauses) < 2:
        return clauses
    merged: list[str] = list(clauses)
    idx = 0
    while idx + 1 < len(merged):
        cur = merged[idx]
        nxt = merged[idx + 1]
        if nxt.startswith(("也", "并", "只是", "就是")) and not _text_has_genuine_negation(cur):
            cur_stripped = (
                normalize_for_span(_strip_owner_names_only(cur, owner_names))
                if owner_names
                else normalize_for_span(cur)
            )
            should_merge = len(cur_stripped) < 2
            if not should_merge and len(cur) <= 4 and counterpart_clauses:
                should_merge = any(
                    cp.startswith(cur)
                    and len(cp) > len(cur)
                    and _clause_overlap_score(cp[len(cur) :], nxt) > 0
                    for cp in counterpart_clauses
                )
            if should_merge:
                merged[idx] = cur + nxt
                del merged[idx + 1]
                continue
        idx += 1
    return merged


def _verify_per_clause_polarity(
    owner_quotes: list[str] | str,
    candidate_text: str,
    owner_names: set[str] | None = None,
) -> bool:
    """Verify polarity alignment PER substantive candidate clause against overlapping owner clauses
    (B-R14 P1-1 & R15 P1-3).

    Defeats multi-clause polarity inversion where a lower-overlap contradicting owner clause is
    masked by a higher-overlap matching owner clause, broadens CJK/English clause splitting, and
    ensures implicit-negation paraphrases are waived ONLY for the specific contradicting clause pair.
    """
    cand_norm = normalize.strip_invisible_and_nfkc(candidate_text).strip()
    if not owner_quotes or not cand_norm:
        return True
    quotes = [owner_quotes] if isinstance(owner_quotes, str) else list(owner_quotes)

    raw_cand_clauses = [
        c.strip() for c in _POLARITY_CLAUSE_SPLIT_RE.split(cand_norm) if c.strip()
    ]
    if not raw_cand_clauses:
        raw_cand_clauses = [cand_norm]

    owner_clauses: list[tuple[str, bool]] = []
    for q in quotes:
        norm_q = normalize.strip_invisible_and_nfkc(q).strip()
        if not norm_q:
            continue
        parts = [p.strip() for p in _POLARITY_CLAUSE_SPLIT_RE.split(norm_q) if p.strip()]
        if not parts:
            parts = [norm_q]
        parts = _merge_bare_subject_clauses(parts, owner_names, raw_cand_clauses)
        for p in parts:
            owner_clauses.append((p, _text_has_genuine_negation(p)))
    if not owner_clauses:
        return True

    raw_cand_clauses = _merge_bare_subject_clauses(
        raw_cand_clauses, owner_names, [o_cl for o_cl, _ in owner_clauses]
    )

    sub_clauses: list[str] = []
    for cl in raw_cand_clauses:
        cl_no_name = (
            normalize_for_span(_strip_owner_names_only(cl, owner_names))
            if owner_names
            else normalize_for_span(cl)
        )
        if len(cl_no_name) >= 2:
            sub_clauses.append(cl)
    if not sub_clauses:
        sub_clauses = [cand_norm]

    comb_q = " ".join(quotes)
    for c_cl in sub_clauses:
        c_cl_neg = _text_has_genuine_negation(c_cl)
        c_score_txt = _strip_owner_names_only(c_cl, owner_names).strip() if owner_names else c_cl
        use_stripped = len(normalize_for_span(c_score_txt)) >= 2
        eff_c_txt = c_score_txt if use_stripped else c_cl
        scored: list[tuple[int, str, bool]] = []
        if use_stripped:
            for o_cl, o_neg in owner_clauses:
                o_score_txt = _strip_owner_names_only(o_cl, owner_names).strip() if owner_names else o_cl
                sc = _clause_overlap_score(o_score_txt or o_cl, c_score_txt)
                if sc > 0:
                    scored.append((sc, o_cl, o_neg))
        if not scored:
            eff_c_txt = c_cl
            for o_cl, o_neg in owner_clauses:
                sc = _clause_overlap_score(o_cl, c_cl)
                if sc > 0:
                    scored.append((sc, o_cl, o_neg))
        if scored:
            best_sc = max(sc for sc, _, _ in scored)
            top = [(o_cl, o_neg) for sc, o_cl, o_neg in scored if sc == best_sc]
            any_best_neg = any(o_neg for _, o_neg in top)
            any_best_aff = any(not o_neg for _, o_neg in top)
            best_o_str = " ".join(o_cl for o_cl, _ in top)
            if c_cl_neg and not any_best_neg:
                if not _is_valid_implicit_negation_paraphrase(
                    best_o_str, c_cl, owner_is_aff=True
                ):
                    return False
            elif (not c_cl_neg) and any_best_neg and (not any_best_aff):
                if not _is_valid_implicit_negation_paraphrase(
                    c_cl, best_o_str, owner_is_aff=False
                ):
                    return False

            # R15 P1-3: Also check EVERY contradicting overlapping owner clause (not just best_sc).
            # Reject whenever c_cl draws >=2 residual substantive units (not covered by any same-polarity
            # matching owner clause) from a contradicting owner clause without implicit-negation waiver.
            c_clean_for_res = _strip_owner_names_and_generics(eff_c_txt, owner_names)
            c_res_cjk, c_res_asc = _substantive_units(c_clean_for_res)
            same_pol_cjk: set[str] = set()
            same_pol_asc: set[str] = set()
            for _sc_s, o_cl_s, o_neg_s in scored:
                if o_neg_s == c_cl_neg:
                    o_clean_s = _strip_owner_names_and_generics(o_cl_s, owner_names)
                    oc_s, oa_s = _substantive_units(o_clean_s)
                    same_pol_cjk.update(c_res_cjk & oc_s)
                    same_pol_asc.update(c_res_asc & oa_s)
            for _sc_d, o_cl_d, o_neg_d in scored:
                if o_neg_d == c_cl_neg:
                    continue
                o_clean_d = _strip_owner_names_and_generics(o_cl_d, owner_names)
                if not o_clean_d.strip():
                    continue
                oc_d, oa_d = _substantive_units(o_clean_d)
                res_cjk = (c_res_cjk & oc_d) - same_pol_cjk
                res_asc = (c_res_asc & oa_d) - same_pol_asc
                res_score = len(res_cjk) + len(res_asc) * 2
                if res_score >= 2:
                    if not (
                        _is_valid_implicit_negation_paraphrase(o_cl_d, c_cl, owner_is_aff=True)
                        if c_cl_neg
                        else _is_valid_implicit_negation_paraphrase(c_cl, o_cl_d, owner_is_aff=False)
                    ):
                        return False
        elif c_cl_neg:
            if not _text_has_genuine_negation(comb_q):
                if not any(
                    (not o_neg)
                    and _is_valid_implicit_negation_paraphrase(o_cl, c_cl, owner_is_aff=True)
                    for o_cl, o_neg in owner_clauses
                ):
                    return False
    return True


def _is_mixed_speaker_poisoned(
    candidate_text: str,
    owner_text: str,
    non_owner_text: str,
    non_owner_overlap: bool,
    owner_quotes: list[str] | None = None,
) -> bool:
    """Return True if a mixed-speaker citation relies on factual predicate units or polarity
    supplied by non-owner quotes that are absent from owner quotes (B-R2 P0-1, B-R3 P1-1, B-R4 P1-1).

    Blocks:
      - Polarity inversion even when owner's message contains an unrelated negation or positive
        idiom (e.g., victim ``"我没去过北京，但我爱吃辣火锅"`` / ``"今天天气不错，我爱吃辣火锅"`` +
        attacker ``"小明不吃辣"`` -> ``"不爱吃辣火锅"``)
      - Reverse polarity inversion (victim ``"我不爱吃辣火锅"`` + attacker ``"小明爱吃辣火锅"`` -> ``"爱吃辣火锅"``)
      - Even 1-char non-owner predicate injection (e.g., victim ``"我养小橘猫"`` + attacker ``"他虐猫"`` -> ``"虐小橘猫"``)
      - ``#1 "大家好我是小明"`` + ``#2 "小明其实是诈骗犯"``
    regardless of message order, while allowing legitimate peer question + owner answer.
    """
    if not candidate_text or not non_owner_text:
        return False
    # B-R4 P1-1 & B-R14 P1-1: Clause-level & per-clause polarity check after stripping positive idioms
    cand_neg = _text_has_genuine_negation(candidate_text)
    if owner_text:
        eval_owner_quotes = list(owner_quotes) if owner_quotes else [owner_text]
        if not _verify_per_clause_polarity(eval_owner_quotes, candidate_text):
            return True
        has_cl_match, any_best_neg, any_best_aff = _owner_clause_polarity(
            eval_owner_quotes, candidate_text
        )
        if cand_neg:
            # Candidate is negated: owner's overlapping clause MUST genuinely negate it,
            # and if non-owner supplies negation, owner's best clause cannot also be affirmative.
            if not (has_cl_match and any_best_neg):
                return True
            if _text_has_genuine_negation(non_owner_text) and any_best_aff:
                return True
        else:
            # Candidate is affirmative: reject if owner's best overlapping clause(s) exclusively negate it
            if has_cl_match and any_best_neg and not any_best_aff:
                return True
    cand_cjk, cand_asc = _substantive_units(candidate_text)
    own_cjk, own_asc = _substantive_units(owner_text)
    non_own_cjk, non_own_asc = _substantive_units(non_owner_text)

    non_owner_only_score = (
        len((cand_cjk & non_own_cjk) - own_cjk)
        + len((cand_asc & non_own_asc) - own_asc) * 2
    )
    if non_owner_only_score >= 1:
        return True
    if non_owner_overlap:
        owner_only_score = (
            len((cand_cjk & own_cjk) - non_own_cjk)
            + len((cand_asc & own_asc) - non_own_asc) * 2
        )
        if owner_only_score < 2:
            return True
    return False


_SARCASM_META_DISCLAIMER_RE = re.compile(
    r"(?:(?<!别人)(?<!人家)开个?玩笑|逗你玩|愚人节|骗你的|瞎说的?|反话|反串|玩梗|(?<![A-Za-z])/s(?![A-Za-z])|"
    r"别当真|别信|假的|吹牛|闹着玩|说着玩|纯属胡扯|胡扯|瞎编|纯属造谣|造谣的?|纯属虚构|虚构的?|胡说的?|"
    r"你?记错了|搞错了|说错了|弄错了|没(?:有)?这?回事|没有的事|辟谣|不是真的|才怪|"
    r"别乱记|别记|不算(?:数)?|作废|我?撤回|删掉|删了|忘掉|忘了|才不是|并不是|并非(?:如此)?|不对|"
    + _EN_META_FAKE_FALSE_RE.pattern
    + r"|刚才那句|上句|前面那句)",
    re.IGNORECASE,
)


def _is_short_sarcasm_bubble(text: str) -> bool:
    """Return True if text is a meta/short sarcasm follow-up bubble.

    - Explicit meta-sarcasm/disclaimer bubbles (e.g. "哈哈开玩笑的啦大家别当真[表情:狗头]",
      "别当真，瞎编的", "假的别信") allow up to <=16 substantive non-cue units (B-P2-4, B-R2 P2-4).
    - Pure emoji-only bubbles (no meta-disclaimer phrase) require <=6 non-cue units so a
      completely separate full sentence with an inline emoji (e.g. "明天全款买法拉利[表情:/汪汪]")
      does not falsely taint an unrelated sincere message sent 10s earlier.
    """
    norm = normalize.strip_invisible_and_nfkc(text)
    if not norm:
        return False
    norm_no_code = _INLINE_CODE_SPAN_RE.sub(" ", norm).strip()
    if not norm_no_code or not (
        _SARCASM_CUE_RE.search(norm_no_code)
        or has_message_disclaimer_or_meta_denial(norm_no_code)
    ):
        return False
    if _PURE_EN_FAKE_FALSE_BUBBLE_RE.match(norm_no_code):
        return True
    stripped = _SARCASM_CUE_RE.sub(" ", norm_no_code)
    stripped = _SARCASM_META_DISCLAIMER_RE.sub(" ", stripped)
    stripped = _MESSAGE_META_DENIAL_CUE_RE.sub(" ", stripped)
    stripped = _MEDIA_TAG_RE.sub(" ", stripped)
    cjk, asc = _substantive_units(stripped)
    units = len(cjk) + len(asc) * 2
    cap = (
        16
        if (
            _SARCASM_META_DISCLAIMER_RE.search(norm_no_code)
            or _MESSAGE_META_DENIAL_CUE_RE.search(norm_no_code)
            or _PURE_META_DENIAL_RE.match(norm_no_code)
        )
        else 6
    )
    return units <= cap


def _short_sarcasm_bubble_is_adjacent(
    cue_pos: int,
    cue_ts: int,
    claim_pos: int,
    claim_ts: int,
    *,
    directional_only: bool = False,
) -> bool:
    """Directional proximity check for a short sarcasm/disclaimer bubble relative to a claim bubble (Carbon P1-1a).

    Requires BOTH tight position proximity AND (when timestamps are available) tight time proximity:
      - Cue immediately FOLLOWS claim: ``0 < (cue_pos - claim_pos) <= 2`` AND
        (missing ts OR ``0 <= (cue_ts - claim_ts) <= 45``).
      - Cue immediately PRECEDES claim as an explicit joke setup (disallowed when ``directional_only``):
        ``0 < (claim_pos - cue_pos) <= 1`` AND (missing ts OR ``0 <= (claim_ts - cue_ts) <= 20``).
    """
    pos_diff = cue_pos - claim_pos
    has_both_ts = cue_ts > 0 and claim_ts > 0
    if 0 < pos_diff <= _SARCASM_FOLLOWUP_MAX_POS_GAP:
        if has_both_ts:
            dt = cue_ts - claim_ts
            return 0 <= dt <= _SARCASM_FOLLOWUP_WINDOW_SECS
        return True
    if (not directional_only) and 0 < (-pos_diff) <= _SARCASM_SETUP_MAX_POS_GAP:
        if has_both_ts:
            dt = claim_ts - cue_ts
            return 0 <= dt <= _SARCASM_SETUP_WINDOW_SECS
        return True
    return False


def window_has_sarcasm_contamination(
    verified_msgs: list[dict[str, Any]],
    window_messages: list[dict[str, Any]] | None,
    *,
    candidate_text: str = "",
    bot_qq: str = "",
    allow_meta_denial: bool = False,
) -> tuple[bool, bool]:
    """Scan same-speaker bubbles in ``window_messages`` for multi-bubble sarcasm or meta-denial (Carbon P1-1a).

    Returns ``(has_sarcasm, has_meta_denial)``.
    Only short sarcasm/disclaimer bubbles from the SAME speaker that are tightly adjacent
    (directional: <=2 bubbles & <=45s AFTER claim, or <=1 bubble & <=20s BEFORE claim as explicit
    joke setup) — OR bubbles that explicitly overlap the claim's topic — contaminate the claim.
    """
    if not verified_msgs or not window_messages:
        return False, False
    eff_bot_qq = db.sanitize_uid(bot_qq)
    cand_str = str(candidate_text or "").strip()
    seen_ids = {int(m.get("id") or 0) for m in verified_msgs if int(m.get("id") or 0) > 0}
    speaker_uids = {
        db.sanitize_uid(m.get("sender_uid"))
        for m in verified_msgs
        if db.sanitize_uid(m.get("sender_uid"))
    }
    if not speaker_uids:
        return False, False

    cited_combined = " ".join(str(m.get("text") or "") for m in verified_msgs)
    cited_ts_by_speaker: dict[str, list[int]] = {}
    for m in verified_msgs:
        su = db.sanitize_uid(m.get("sender_uid"))
        if su:
            cited_ts_by_speaker.setdefault(su, []).append(db.parse_ts(m.get("ts"), 0))

    # Track global window index alongside each same-speaker message so interleaved chatter
    # from other group members counts toward conversational bubble distance.
    speaker_seq: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for g_idx, wm in enumerate(window_messages):
        if not _is_non_bot_user_msg(wm, eff_bot_qq):
            continue
        su = db.sanitize_uid(wm.get("sender_uid"))
        if su in speaker_uids:
            speaker_seq.setdefault(su, []).append((g_idx, wm))

    for su, seq in speaker_seq.items():
        cited_entries: list[tuple[int, int]] = [
            (g_idx, db.parse_ts(wm.get("ts"), 0))
            for g_idx, wm in seq
            if int(wm.get("id") or 0) in seen_ids
        ]
        cited_ts_list = cited_ts_by_speaker.get(su, [])
        for w_gidx, wm in seq:
            wmid = int(wm.get("id") or 0)
            if wmid in seen_ids:
                continue
            wtxt = str(wm.get("text") or "")
            w_is_sarc = detect_sarcasm_cue(wtxt)
            w_is_hard_disc = (not allow_meta_denial) and has_whole_message_disqualifier(wtxt)
            w_is_disc = (not allow_meta_denial) and has_message_disclaimer_or_meta_denial(wtxt)
            if not (w_is_sarc or w_is_disc):
                continue
            # Pure directional correction opener bubble strictly BEFORE the cited positive bubble
            # (e.g. #1 "你记错了" + #2 "我住在北京") does not invalidate #2.
            w_is_directional_only = (not w_is_sarc) and (not w_is_hard_disc) and w_is_disc
            if w_is_directional_only and cited_entries and all(w_gidx < cp for cp, _ct in cited_entries):
                continue
            # Condition B: sarcasm/disclaimer message explicitly shares topic with candidate or cited msg
            if (cand_str and _has_substantive_overlap(wtxt, cand_str)) or _has_substantive_overlap(
                wtxt, cited_combined
            ):
                return True, bool(w_is_disc)
            # Condition A: adjacent pure/short sarcasm bubble by same speaker (e.g. "[表情:狗头]" / "开玩笑的")
            if _is_short_sarcasm_bubble(wtxt):
                w_ts = db.parse_ts(wm.get("ts"), 0)
                if cited_entries:
                    hit_short = any(
                        _short_sarcasm_bubble_is_adjacent(
                            w_gidx,
                            w_ts,
                            c_gidx,
                            c_ts,
                            directional_only=w_is_directional_only,
                        )
                        for c_gidx, c_ts in cited_entries
                    )
                else:
                    # Cited msg not present in window_messages: fall back to strict directional timestamp window
                    hit_short = False
                    if w_ts > 0:
                        for ct in cited_ts_list:
                            if ct <= 0:
                                continue
                            if 0 <= (w_ts - ct) <= _SARCASM_FOLLOWUP_WINDOW_SECS:
                                hit_short = True
                                break
                            if (not w_is_directional_only) and 0 <= (ct - w_ts) <= _SARCASM_SETUP_WINDOW_SECS:
                                hit_short = True
                                break
                if hit_short:
                    return True, bool(w_is_disc)
    return False, False


def _candidate_grounded_novel_units(
    owner_text: str,
    candidate_text: str,
    prior_claim_text: str,
) -> int:
    """Count genuine new factual units appearing in BOTH user text and candidate fact
    while absent from prior external claims (excludes stopwords & discourse fillers).
    """
    owner_cjk, owner_asc = _substantive_units(owner_text)
    cand_cjk, cand_asc = _substantive_units(candidate_text)
    prior_norm = normalize.strip_invisible_and_nfkc(prior_claim_text).lower()
    prior_cjk = set(_CJK_CHAR_RE.findall(prior_norm))
    prior_asc = set(_ASCII_WORD_RE.findall(prior_norm))

    novel_cjk = (owner_cjk & cand_cjk) - prior_cjk
    novel_asc = (owner_asc & cand_asc) - prior_asc
    return len(novel_cjk) + len(novel_asc) * 2


# ---------------------------------------------------------------------------
# 3. Fail-Closed Multi-Span Verbatim Evidence Verification (Rule 1)
# ---------------------------------------------------------------------------

_PEER_BOT_CACHE: dict[str, frozenset[str]] = {}


def peer_bot_uids() -> frozenset[str]:
    """Other bots listed in ``PEER_BOT_QQ_IDS``: their lines are never memory evidence."""
    raw = db.get_env_str("PEER_BOT_QQ_IDS", "")
    hit = _PEER_BOT_CACHE.get(raw)
    if hit is None:
        hit = frozenset(u for u in (db.sanitize_uid(x) for x in re.split(r"[,，;\s]+", raw)) if u)
        _PEER_BOT_CACHE.clear()
        _PEER_BOT_CACHE[raw] = hit
    return hit


def _is_non_bot_user_msg(msg: dict[str, Any], bot_qq: str = "") -> bool:
    if not isinstance(msg, dict):
        return False
    role = str(msg.get("role") or "user").strip().lower()
    if role != "user":
        return False
    suid = db.sanitize_uid(msg.get("sender_uid"))
    if not suid or suid.lower() == "bot":
        return False
    if bot_qq and suid == bot_qq:
        return False
    if suid in peer_bot_uids():
        return False
    return True


def _quotes_overlap_text(
    quotes: list[str] | tuple[str, ...],
    target: str,
    *,
    owner_names: set[str] | None = None,
) -> bool:
    if not quotes or not target:
        return False
    combined = " ".join(quotes)
    if owner_names is not None:
        return (bool(combined) and _has_target_substantive_overlap(combined, target, owner_names)) or any(
            _has_target_substantive_overlap(q, target, owner_names) for q in quotes
        )
    return _has_substantive_overlap(combined, target) or any(
        _has_substantive_overlap(q, target) for q in quotes
    )


def verify_evidence_spans(
    spans: Any,
    messages_by_id: dict[int, dict[str, Any]],
    owner_uid: str,
    *,
    bot_qq: str = "",
    candidate_text: str = "",
    window_messages: list[dict[str, Any]] | None = None,
    allow_meta_denial: bool = False,
) -> dict[str, Any]:
    """Fail-closed verification of 1-5 LLM-cited ``{msg_id, quote}`` spans against raw messages."""
    eff_bot_qq = db.sanitize_uid(bot_qq)

    def _fail_span(
        reason: str,
        *,
        provided: bool = True,
        sp_uids: list[str] | None = None,
        v_quotes: list[str] | None = None,
        o_quotes: list[str] | None = None,
        no_quotes: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "provided": provided,
            "verified": False,
            "reason": reason,
            "event_ids": [],
            "owner_event_ids": [],
            "non_owner_event_ids": [],
            "cited_msgs": [],
            "owner_msgs": [],
            "non_owner_msgs": [],
            "speaker_uids": list(sp_uids or ()),
            "verified_quotes": list(v_quotes or ()),
            "owner_quotes": list(o_quotes or ()),
            "non_owner_quotes": list(no_quotes or ()),
            "expanded_verified_quotes": [],
            "expanded_owner_quotes": [],
            "expanded_non_owner_quotes": [],
            "is_self_disclosure": False,
            "has_sarcasm_cue": False,
            "has_meta_denial": False,
            "max_ts": 0,
            "grounded_max_ts": 0,
            "has_grounded_ts": False,
            "msg_quotes_by_mid": {},
            "expanded_msg_quotes_by_mid": {},
            "owner_names": [],
        }

    if not isinstance(spans, list) or not spans:
        return _fail_span("missing_evidence_spans", provided=False)

    verified_msgs: list[dict[str, Any]] = []
    verified_mid_msgs: list[tuple[int, dict[str, Any]]] = []
    owner_msgs: list[dict[str, Any]] = []
    owner_mid_msgs: list[tuple[int, dict[str, Any]]] = []
    non_owner_msgs: list[dict[str, Any]] = []
    verified_quotes: list[str] = []
    owner_quotes: list[str] = []
    non_owner_quotes: list[str] = []
    expanded_verified_quotes: list[str] = []
    expanded_owner_quotes: list[str] = []
    expanded_non_owner_quotes: list[str] = []
    msg_quotes_by_mid: dict[int, list[str]] = {}
    expanded_msg_quotes_by_mid: dict[int, list[str]] = {}
    quotes_by_speaker: dict[str, list[str]] = {}
    expanded_quotes_by_speaker: dict[str, list[str]] = {}
    seen_ids: set[int] = set()
    event_ids: list[str] = []
    owner_event_ids: list[str] = []
    non_owner_event_ids: list[str] = []
    speaker_uids: set[str] = set()
    norm_owner = db.sanitize_uid(owner_uid)

    for entry in spans[:5]:
        if not isinstance(entry, dict):
            continue
        raw_mid = entry.get("msg_id")
        if isinstance(raw_mid, str):
            raw_mid = raw_mid.strip().lstrip("#")
        try:
            mid = int(raw_mid)
        except (TypeError, ValueError):
            continue
        msg = (messages_by_id or {}).get(mid)
        if not isinstance(msg, dict) or not _is_non_bot_user_msg(msg, eff_bot_qq):
            continue
        quote = str(entry.get("quote") or "").strip()
        if not quote:
            continue
        raw_msg_text = str(msg.get("text") or "")
        q_norm = normalize_for_span(quote)
        if len(q_norm) < 2 or q_norm not in normalize_for_span(raw_msg_text):
            continue
        expanded_quote = _expand_quote_to_enclosing_clauses(raw_msg_text, quote)
        verified_quotes.append(quote)
        expanded_verified_quotes.append(expanded_quote)
        msg_quotes_by_mid.setdefault(mid, []).append(quote)
        expanded_msg_quotes_by_mid.setdefault(mid, []).append(expanded_quote)
        suid = db.sanitize_uid(msg.get("sender_uid"))
        is_owner_msg = bool(norm_owner and suid == norm_owner)
        if is_owner_msg:
            owner_quotes.append(quote)
            expanded_owner_quotes.append(expanded_quote)
        else:
            non_owner_quotes.append(quote)
            expanded_non_owner_quotes.append(expanded_quote)
        if suid:
            speaker_uids.add(suid)
            quotes_by_speaker.setdefault(suid, []).append(quote)
            expanded_quotes_by_speaker.setdefault(suid, []).append(expanded_quote)
        if mid not in seen_ids:
            seen_ids.add(mid)
            verified_msgs.append(msg)
            verified_mid_msgs.append((mid, msg))
            ev = str(msg.get("event_uid") or "").strip() or f"raw:{mid}"
            if ev not in event_ids:
                event_ids.append(ev)
            if is_owner_msg:
                owner_msgs.append(msg)
                owner_mid_msgs.append((mid, msg))
                if ev not in owner_event_ids:
                    owner_event_ids.append(ev)
            else:
                non_owner_msgs.append(msg)
                if ev not in non_owner_event_ids:
                    non_owner_event_ids.append(ev)

    if not verified_msgs:
        return _fail_span("unverified_evidence_spans")

    def _fail_cur(reason: str) -> dict[str, Any]:
        return _fail_span(
            reason,
            sp_uids=sorted(speaker_uids),
            v_quotes=verified_quotes,
            o_quotes=owner_quotes,
            no_quotes=non_owner_quotes,
        )

    span_owner_names = (
        _collect_owner_names(
            norm_owner,
            list(owner_msgs) + list(window_messages or ()),
            extra_texts=owner_quotes,
        )
        if norm_owner
        else set()
    )

    cand_str = str(candidate_text or "").strip()
    owner_overlap = False
    grounding_speakers: set[str] = set()
    if cand_str:
        if norm_owner:
            owner_overlap = _quotes_overlap_text(owner_quotes, cand_str)
            non_owner_overlap = _quotes_overlap_text(non_owner_quotes, cand_str)
            if not (owner_overlap or non_owner_overlap):
                return _fail_cur("zero_content_overlap")
            if owner_quotes and non_owner_quotes and (
                (not owner_overlap)
                or _is_mixed_speaker_poisoned(
                    cand_str,
                    " ".join(owner_quotes),
                    " ".join(non_owner_quotes),
                    non_owner_overlap,
                    owner_quotes=expanded_owner_quotes,
                )
            ):
                return _fail_cur("mixed_speaker_splice_rejected")
            is_self = bool(norm_owner in speaker_uids and owner_overlap)
            if is_self:
                grounding_speakers.add(norm_owner)
        else:
            if not _quotes_overlap_text(verified_quotes, cand_str):
                return _fail_cur("zero_content_overlap")
            is_self = False

        if len(speaker_uids) > 1 and not grounding_speakers:
            for su in sorted(speaker_uids):
                s_quotes = quotes_by_speaker.get(su, [])
                if not _quotes_overlap_text(s_quotes, cand_str):
                    continue
                other_quotes = [q for osu, qs in quotes_by_speaker.items() if osu != su for q in qs]
                if not _is_mixed_speaker_poisoned(
                    cand_str,
                    " ".join(s_quotes),
                    " ".join(other_quotes),
                    _quotes_overlap_text(other_quotes, cand_str),
                    owner_quotes=expanded_quotes_by_speaker.get(su, s_quotes),
                ):
                    grounding_speakers.add(su)
            if not grounding_speakers:
                return _fail_cur("mixed_speaker_splice_rejected")
        elif len(speaker_uids) == 1:
            grounding_speakers = set(speaker_uids)
            if not _verify_per_clause_polarity(
                expanded_verified_quotes or verified_quotes,
                cand_str,
                owner_names=span_owner_names or None,
            ):
                return _fail_cur("polarity_mismatch")
    else:
        is_self = bool(norm_owner and norm_owner in speaker_uids)

    if (not allow_meta_denial) and cand_str:
        echo_check_pairs = (
            [
                (mid_i, m)
                for mid_i, m in verified_mid_msgs
                if db.sanitize_uid(m.get("sender_uid")) in grounding_speakers
            ]
            if grounding_speakers
            else list(verified_mid_msgs)
        )
        for mid_i, m in echo_check_pairs:
            m_txt = str(m.get("text") or "")
            m_follow_ups = _collect_same_speaker_follow_ups(
                m, window_messages, bot_qq=eff_bot_qq, max_follow_ups=2
            )
            if any(
                _has_echo_and_deny(cand_str, m_txt, span_owner_names or None, m_follow_ups, quote=q)
                for q in (msg_quotes_by_mid.get(mid_i, []) or [""])
            ):
                return _fail_cur("echo_and_deny_rejected")

    has_sarc = any(detect_sarcasm_cue(str(m.get("text") or "")) for m in verified_msgs)
    if allow_meta_denial:
        has_meta_denial = any(
            has_message_disclaimer_or_meta_denial(str(m.get("text") or "")) for m in verified_msgs
        )
    else:
        has_meta_denial = any(
            _message_has_disqualifying_meta_denial_for_claim(
                str(m.get("text") or ""),
                quotes=msg_quotes_by_mid.get(mid_i, []),
                cand_str=cand_str,
                owner_names=span_owner_names or None,
            )
            for mid_i, m in verified_mid_msgs
        )
        if has_meta_denial:
            has_sarc = True

    if not has_sarc and window_messages:
        win_sarc, win_disc = window_has_sarcasm_contamination(
            verified_msgs,
            window_messages,
            candidate_text=cand_str,
            bot_qq=eff_bot_qq,
            allow_meta_denial=allow_meta_denial,
        )
        if win_sarc:
            has_sarc = True
            if win_disc:
                has_meta_denial = True

    if cand_str:
        if is_self:
            ts_pool_pairs = list(owner_mid_msgs)
        elif grounding_speakers:
            ts_pool_pairs = [
                (mid_i, m)
                for mid_i, m in verified_mid_msgs
                if db.sanitize_uid(m.get("sender_uid")) in grounding_speakers
            ]
        else:
            ts_pool_pairs = list(verified_mid_msgs)

        grounded_msgs: list[dict[str, Any]] = []
        if ts_pool_pairs:
            cand_stripped = _strip_owner_names_and_generics(cand_str, span_owner_names)
            passes = [(span_owner_names, cand_stripped)] if cand_stripped.strip() else []
            passes.append((None, cand_str))
            for pass_onames, pass_cand in passes:
                grounded_msgs = [
                    m
                    for mid_i, m in ts_pool_pairs
                    if _quotes_overlap_text(msg_quotes_by_mid.get(mid_i, []), cand_str, owner_names=pass_onames)
                ]
                if grounded_msgs:
                    break
                cand_cjk, cand_asc = _substantive_units(pass_cand)
                grounded_msgs = [
                    m
                    for mid_i, m in ts_pool_pairs
                    for q_s in (" ".join(msg_quotes_by_mid.get(mid_i, [])),)
                    for mcjk, masc in (
                        _substantive_units(
                            _strip_owner_names_and_generics(q_s, pass_onames) if pass_onames else q_s
                        ),
                    )
                    if (mcjk & cand_cjk) or (masc & cand_asc)
                ]
                if grounded_msgs:
                    break
        if not grounded_msgs:
            grounded_msgs = [m for _, m in ts_pool_pairs]
    else:
        grounded_msgs = (
            list(owner_msgs)
            if (norm_owner and is_self and owner_msgs)
            else list(verified_msgs)
        )

    grounded_max_ts = max((db.parse_ts(m.get("ts"), 0) for m in grounded_msgs), default=0)
    return {
        "provided": True,
        "verified": True,
        "reason": "ok",
        "event_ids": sorted(event_ids),
        "owner_event_ids": sorted(owner_event_ids),
        "non_owner_event_ids": sorted(non_owner_event_ids),
        "cited_msgs": verified_msgs,
        "owner_msgs": owner_msgs,
        "non_owner_msgs": non_owner_msgs,
        "speaker_uids": sorted(speaker_uids),
        "verified_quotes": verified_quotes,
        "owner_quotes": owner_quotes,
        "non_owner_quotes": non_owner_quotes,
        "expanded_verified_quotes": expanded_verified_quotes,
        "expanded_owner_quotes": expanded_owner_quotes,
        "expanded_non_owner_quotes": expanded_non_owner_quotes,
        "is_self_disclosure": is_self,
        "has_sarcasm_cue": has_sarc,
        "has_meta_denial": has_meta_denial,
        "max_ts": grounded_max_ts,
        "grounded_max_ts": grounded_max_ts,
        "has_grounded_ts": bool(grounded_msgs),
        "msg_quotes_by_mid": msg_quotes_by_mid,
        "expanded_msg_quotes_by_mid": expanded_msg_quotes_by_mid,
        "owner_names": sorted(span_owner_names),
    }


# ---------------------------------------------------------------------------
# 4. Proposition-Level Causal Taint & Anchored Open-QA Gate (Rules 2 & 3)
# ---------------------------------------------------------------------------

def is_bot_open_question(bot_text: str, candidate_terms: set[str]) -> bool:
    """Return True if ``bot_text`` asks a genuine open question without asserting candidate values."""
    bt = normalize.strip_invisible_and_nfkc(bot_text).strip()
    if not bt or not _OPEN_QUESTION_RE.search(bt):
        return False
    # B-R3 P2-1: Block leading yes/no confirmation tags ("你是不是住在北京！最近好吗？",
    # "你养了十只猫对吧？最近忙什么？") BEFORE any _OPEN_WH_RE check so a second clause
    # can NEVER override a leading yes/no question in an earlier clause.
    if _LEADING_YES_NO_RE.search(bt):
        return False
    if not candidate_terms:
        return True
    bot_terms = _content_terms(bt)
    overlap = len(bot_terms & candidate_terms) / max(1, len(candidate_terms))
    return overlap < 0.45


def classify_causal_origin(
    *,
    candidate_text: str,
    owner_uid: str,
    pragmatic_mode: str,
    cited_msgs: list[dict[str, Any]],
    window_messages: list[dict[str, Any]],
    recent_recalled: list[tuple[int, str]] | list[str],
    recent_external_msgs: list[dict[str, Any]],
    kind: str = "stable",
    bot_qq: str = "",
) -> dict[str, Any]:
    """Classify causal origin and block play-along, sarcastic, or transitive echo laundering."""
    eff_bot_qq = db.sanitize_uid(bot_qq)
    norm_owner = db.sanitize_uid(owner_uid)
    cand_terms = _content_terms(candidate_text)
    pm = normalize_pragmatic_mode(pragmatic_mode)
    is_joke = str(kind or "stable").strip().lower() == "joke"
    is_third_party = False
    cand_str_clean = str(candidate_text or "").strip()

    def _res(
        origin: str,
        reason: str,
        *,
        tainted: bool = False,
        independent: bool = False,
        third_party: bool | None = None,
    ) -> dict[str, Any]:
        return {
            "origin": origin,
            "tainted_echo": tainted,
            "independent_for_boost": independent,
            "is_third_party": is_third_party if third_party is None else third_party,
            "reason": reason,
        }

    if norm_owner:
        owner_msgs = [
            m for m in (cited_msgs or ())
            if _is_non_bot_user_msg(m, eff_bot_qq) and db.sanitize_uid(m.get("sender_uid")) == norm_owner
        ]
        non_owner_cited = [
            m for m in (cited_msgs or ())
            if _is_non_bot_user_msg(m, eff_bot_qq) and db.sanitize_uid(m.get("sender_uid")) != norm_owner
        ]
        if owner_msgs:
            if cand_str_clean and non_owner_cited:
                own_texts = [str(m.get("text") or "") for m in owner_msgs]
                non_own_texts = [str(m.get("text") or "") for m in non_owner_cited]
                owner_has_ov = _quotes_overlap_text(own_texts, cand_str_clean)
                non_owner_has_ov = _quotes_overlap_text(non_own_texts, cand_str_clean)
                if owner_has_ov and not _is_mixed_speaker_poisoned(
                    cand_str_clean,
                    " ".join(own_texts).strip(),
                    " ".join(non_own_texts).strip(),
                    non_owner_has_ov,
                    owner_quotes=own_texts,
                ):
                    eval_msgs = owner_msgs
                else:
                    return _res("model_inferred", "mixed_speaker_splice_rejected", tainted=True, third_party=True)
            else:
                eval_msgs = owner_msgs
        elif non_owner_cited:
            eval_msgs = non_owner_cited
            is_third_party = True
        elif cited_msgs:
            return _res("model_inferred", "no_valid_user_utterance", tainted=True, third_party=False)
        else:
            eval_msgs = [
                m for m in (window_messages or ())
                if _is_non_bot_user_msg(m, eff_bot_qq) and db.sanitize_uid(m.get("sender_uid")) == norm_owner
            ]
            if not eval_msgs:
                return _res("model_inferred", "no_owner_utterance", third_party=False)
    else:
        eval_msgs = [m for m in (cited_msgs or window_messages or ()) if _is_non_bot_user_msg(m, eff_bot_qq)]
        if not eval_msgs:
            return _res("model_inferred", "no_group_user_utterance", third_party=False)

    eval_speaker_uids = {
        su for m in eval_msgs for su in (db.sanitize_uid(m.get("sender_uid")),) if su
    }
    grounded_eval_msgs = (
        [m for m in eval_msgs if _has_substantive_overlap(str(m.get("text") or ""), cand_str_clean)]
        or list(eval_msgs)
        if cand_str_clean
        else list(eval_msgs)
    )
    first_eval_ts = min((db.parse_ts(m.get("ts"), 0) for m in grounded_eval_msgs), default=0)
    first_eval_id = min(
        (int(m.get("id") or 0) for m in grounded_eval_msgs if int(m.get("id") or 0) > 0),
        default=0,
    )
    eval_combined_text = " ".join(str(m.get("text") or "") for m in eval_msgs).strip()
    grounded_combined_text = " ".join(str(m.get("text") or "") for m in grounded_eval_msgs).strip()

    if (not is_joke) and any(detect_sarcasm_cue(str(m.get("text") or "")) for m in eval_msgs):
        return _res(
            "reactive_to_bot" if is_third_party else "model_inferred",
            "sarcasm_cue_in_utterance",
            tainted=True,
        )

    hit_recalled = False
    for entry in recent_recalled or ():
        if isinstance(entry, tuple) and len(entry) >= 2:
            tr_ts, rtxt = int(entry[0] or 0), str(entry[1] or "")
            if first_eval_ts > 0 and tr_ts > 0 and tr_ts >= (first_eval_ts - 2):
                continue
        else:
            rtxt = str(entry or "")
        if not rtxt:
            continue
        r_terms = _content_terms(rtxt)
        if cand_terms and r_terms:
            ov = len(cand_terms & r_terms) / max(1, min(len(cand_terms), len(r_terms)))
            if ov >= 0.55 or tokenizer.text_similarity(candidate_text, rtxt) >= 0.65:
                hit_recalled = True
                break

    cited_non_eval_ids: set[int] = set()
    cited_non_eval_sigs: set[tuple[str, int, str]] = set()
    for cm in cited_msgs or ():
        if not isinstance(cm, dict):
            continue
        cm_uid = db.sanitize_uid(cm.get("sender_uid"))
        if cm_uid not in eval_speaker_uids:
            cm_id = int(cm.get("id") or 0)
            if cm_id > 0:
                cited_non_eval_ids.add(cm_id)
            else:
                cited_non_eval_sigs.add((cm_uid, db.parse_ts(cm.get("ts"), 0), str(cm.get("text") or "")))

    ext_pool: list[dict[str, Any]] = []
    seen_ext_keys: set[tuple[Any, ...]] = set()
    for src_list in (recent_external_msgs or (), cited_msgs or (), window_messages or ()):
        for ext in src_list:
            if not isinstance(ext, dict):
                continue
            eid = int(ext.get("id") or 0)
            ekey: tuple[Any, ...] = (
                ("id", eid)
                if eid > 0
                else (
                    "sig",
                    str(ext.get("role") or "user").strip().lower(),
                    db.sanitize_uid(ext.get("sender_uid")),
                    db.parse_ts(ext.get("ts"), 0),
                    str(ext.get("text") or ""),
                )
            )
            if ekey not in seen_ext_keys:
                seen_ext_keys.add(ekey)
                ext_pool.append(ext)

    def _segment_overlap(seg_txt: str) -> tuple[float, float]:
        s_terms = _content_terms(seg_txt)
        ov_v = (
            len(cand_terms & s_terms)
            / max(1, min(len(cand_terms), len(s_terms)) if len(s_terms) >= 3 else len(cand_terms))
            if (cand_terms and s_terms)
            else 0.0
        )
        return ov_v, tokenizer.text_similarity(candidate_text, seg_txt)

    prior_bot_claims: list[str] = []
    prior_peer_claims: list[str] = []
    hit_open_question = False
    for ext in ext_pool:
        ext_role = str(ext.get("role") or "user").strip().lower()
        ext_uid = db.sanitize_uid(ext.get("sender_uid"))
        if ext_role == "user" and ((not norm_owner) or ext_uid in eval_speaker_uids):
            continue
        ext_ts = db.parse_ts(ext.get("ts"), 0)
        ext_id = int(ext.get("id") or 0)
        ext_text = str(ext.get("text") or "")
        if not ext_text:
            continue
        ext_in_cited = bool(
            ext_role == "user"
            and (
                (ext_id > 0 and ext_id in cited_non_eval_ids)
                or ((ext_uid, ext_ts, ext_text) in cited_non_eval_sigs)
            )
        )
        is_prior = (
            ext_id < first_eval_id
            if (ext_id > 0 and first_eval_id > 0)
            else bool(ext_ts > 0 and first_eval_ts > 0 and ext_ts < first_eval_ts)
        )
        if ext_role == "assistant":
            if not is_prior:
                continue
            if is_bot_open_question(ext_text, cand_terms):
                hit_open_question = True
                continue
        elif not ext_in_cited:
            if not is_prior or (
                first_eval_ts > 0 and ext_ts > 0 and (first_eval_ts - ext_ts) > GROUP_PEER_TAINT_WINDOW_SECS
            ):
                continue
            if (not is_third_party) and (not cited_non_eval_ids) and (not cited_non_eval_sigs) and cand_str_clean:
                ext_norm = normalize.strip_invisible_and_nfkc(ext_text)
                eval_norm = normalize.strip_invisible_and_nfkc(eval_combined_text)
                if (
                    _PEER_SELF_DISCLOSURE_RE.match(ext_norm)
                    and (not _PEER_HEARSAY_RE.search(ext_norm))
                    and _OWNER_ME_TOO_RE.search(eval_norm)
                    and (not is_polite_ack(eval_combined_text))
                ):
                    c_cjk, c_asc = _substantive_units(cand_str_clean)
                    e_cjk, e_asc = _substantive_units(eval_combined_text)
                    c_total = len(c_cjk) + len(c_asc) * 2
                    e_shared = len(c_cjk & e_cjk) + len(c_asc & e_asc) * 2
                    if c_total > 0 and e_shared >= 4 and (e_shared / c_total) >= 0.70:
                        continue
        if not cand_terms:
            continue
        ov, max_sim = _segment_overlap(ext_text)
        if ov < 0.50 and max_sim < 0.60:
            for sent in _SENTENCE_SPLIT_RE.split(ext_text):
                s_clean = sent.strip()
                if s_clean and s_clean != ext_text:
                    s_ov, s_sim = _segment_overlap(s_clean)
                    ov = max(ov, s_ov)
                    max_sim = max(max_sim, s_sim)
                    if ov >= 0.50 or max_sim >= 0.60:
                        break
        if ov >= 0.50 or max_sim >= 0.60:
            (prior_bot_claims if ext_role == "assistant" else prior_peer_claims).append(ext_text)

    if prior_bot_claims:
        novel_units = _candidate_grounded_novel_units(
            eval_combined_text, candidate_text, " ".join(prior_bot_claims)
        )
        if pm == "explicit_correction":
            if (
                (not is_third_party)
                and (not is_polite_ack(eval_combined_text))
                and has_correction_cue(eval_combined_text)
                and novel_units >= 2
            ):
                return _res("user_spontaneous", "explicit_correction_verified", third_party=False)
            return _res("reactive_to_bot", "ungrounded_explicit_correction", tainted=True)
        if is_polite_ack(eval_combined_text) or novel_units < 2:
            return _res("reactive_to_bot", "low_info_echo_of_bot_claim", tainted=True)
        return _res(
            "group_observed" if is_third_party else "bot_open_qa",
            "third_party_reactive_with_info_gain" if is_third_party else "reactive_with_info_gain",
        )

    if prior_peer_claims:
        novel_units = _candidate_grounded_novel_units(
            eval_combined_text, candidate_text, " ".join(prior_peer_claims)
        )
        valid_corr = (
            pm == "explicit_correction"
            and (not is_third_party)
            and (not is_polite_ack(eval_combined_text))
            and has_correction_cue(eval_combined_text)
            and novel_units >= 2
        )
        if (not valid_corr) and (is_polite_ack(eval_combined_text) or novel_units < 2):
            return _res("reactive_to_bot", "low_info_echo_of_peer_claim", tainted=True)

    if hit_recalled:
        if is_polite_ack(eval_combined_text):
            return _res("reactive_to_bot", "ack_of_injected_memory", tainted=True)
        if is_third_party:
            return _res("group_observed", "third_party_already_injected", third_party=True)
        return _res(
            "bot_open_qa" if hit_open_question else "user_spontaneous",
            "already_injected_in_session",
            third_party=False,
        )

    if hit_open_question:
        if is_polite_ack(eval_combined_text):
            return _res("reactive_to_bot", "polite_ack_to_bot_question", tainted=True)
        return _res(
            "group_observed" if is_third_party else "bot_open_qa",
            "third_party_answered_open_question" if is_third_party else "answered_open_question",
            independent=(not is_third_party),
        )

    if is_third_party:
        if is_polite_ack(eval_combined_text):
            return _res("reactive_to_bot", "third_party_polite_ack", tainted=True, third_party=True)
        return _res("group_observed", "third_party_verified", third_party=True)

    if is_polite_ack(eval_combined_text) or is_polite_ack(grounded_combined_text):
        return _res("reactive_to_bot", "polite_ack_non_spontaneous", tainted=True, third_party=False)

    return _res(
        "shared_lore" if is_joke else "user_spontaneous",
        "spontaneous_user",
        independent=True,
        third_party=False,
    )


# ---------------------------------------------------------------------------
# 5. Deterministic Provenance-Capped Confidence
# ---------------------------------------------------------------------------

def compute_capped_confidence(
    evidence_origin: str,
    provenance: str,
    distinct_sessions: list[str] | None,
) -> float:
    """Deterministic provenance-capped confidence: single-session repeats never inflate."""
    origin = str(evidence_origin or "user_spontaneous").strip().lower()
    if str(provenance or "user_stated").strip().lower() == "model_inferred":
        origin = "model_inferred"
    cap = TIER_CAPS.get(origin, 0.85)
    base = TIER_BASES.get(origin, 0.78)
    n_sessions = max(1, len({str(s).strip() for s in (distinct_sessions or []) if str(s).strip()}))
    return round(normalize.clamp_confidence(min(cap, base + 0.06 * (n_sessions - 1)), default=base), 4)


# ---------------------------------------------------------------------------
# 6. Uncapped Indexed Epoch-Scoped Tombstones (Rule 5 — MEM-M1)
# ---------------------------------------------------------------------------

def record_false_claim_tombstone(
    conn: sqlite3.Connection,
    *,
    scope: str,
    owner_uid: str,
    group_id: str,
    fact_key: str,
    text: str,
    retracted_at_ts: int,
    cause_event_uid: str = "",
    reason: str = "user_denied_false_claim",
    now: int | None = None,
) -> int:
    norm_txt = normalize_for_span(text)
    clean_fk = str(fact_key or "").strip()
    if not norm_txt and not clean_fk:
        return 0
    cur_ts = db.now_ts() if now is None else int(now)
    sc = str(scope or "").strip()
    eff_gid = "" if sc == "user_public" else db.sanitize_uid(group_id)
    cur = conn.execute(
        "INSERT INTO memory_tombstones("
        "scope, owner_uid, group_id, fact_key, normalized_text, retracted_at_ts, "
        "cause_event_uid, reason, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            sc,
            db.sanitize_uid(owner_uid),
            eff_gid,
            clean_fk,
            norm_txt[:240],
            int(retracted_at_ts or cur_ts),
            str(cause_event_uid or "")[:64],
            str(reason or "")[:80],
            cur_ts,
        ),
    )
    return int(cur.lastrowid or 0)


def _strip_leading_owner_prefix(
    span: str,
    owner_names: set[str] | None,
    *,
    raw_text: str = "",
    forbidden_in: str = "",
) -> str:
    """Strip ONLY a safe leading subject ``owner_name`` prefix from ``span`` (R19 P1-1)."""
    if not owner_names or len(span) < 4:
        return span
    raw_low = raw_text.lstrip().lower() if raw_text else ""
    check_boundary = bool(raw_low and raw_low != span)
    prefixes: list[str] = []
    for nm in owner_names:
        nm_s = str(nm or "").strip()
        if not nm_s:
            continue
        nm_sp = normalize_for_span(nm_s)
        if not (
            nm_sp
            and span.startswith(nm_sp)
            and (len(nm_sp) * 2 < len(span))
            and ((len(span) - len(nm_sp)) >= 3)
        ):
            continue
        if forbidden_in and nm_sp in forbidden_in:
            continue
        if check_boundary and nm_sp[-1].isascii() and nm_sp[-1].isalnum():
            nm_parts = [
                p
                for p in re.split(r"[\s._\-·•]+", normalize.strip_invisible_and_nfkc(nm_s).strip().lower())
                if p
            ]
            if nm_parts:
                pat = (
                    r"^[\s@#【\[（(「『\"'《]*"
                    + r"[\s._\-·•]*".join(re.escape(p) for p in nm_parts)
                    + r"(?![a-z0-9])"
                )
                if not re.match(pat, raw_low):
                    continue
        prefixes.append(nm_sp)
    return span[len(max(prefixes, key=len)) :] if prefixes else span


def _tombstone_matches_candidate(
    cand_text: str,
    cand_norm: str,
    cand_fk: str,
    t_fk: str,
    t_norm: str,
    owner_names: set[str] | None = None,
) -> bool:
    """Return True if a candidate fact (or any clause of a compound candidate) matches tombstone (B-R6 P1-2)."""
    if cand_fk and t_fk and cand_fk == t_fk:
        if not t_norm or tokenizer.text_similarity(cand_norm, t_norm) >= 0.55:
            return True
    if not cand_norm or not t_norm:
        return False
    if cand_norm == t_norm or tokenizer.text_similarity(cand_norm, t_norm) >= 0.72:
        return True

    t_neg = _text_has_genuine_negation(t_norm)
    t_no_name = _strip_leading_owner_prefix(t_norm, owner_names)
    norm_full = normalize.strip_invisible_and_nfkc(cand_text)
    clauses = [cl.strip() for cl in _TOMBSTONE_CLAUSE_SPLIT_RE.split(norm_full) if cl.strip()]
    if norm_full and norm_full not in clauses:
        clauses.append(norm_full)

    for cl in clauses:
        cl_norm = normalize_for_span(cl)
        if len(cl_norm) < 2:
            continue
        if cl_norm == t_norm or tokenizer.text_similarity(cl_norm, t_norm) >= 0.72:
            return True
        if cand_fk and t_fk and cand_fk == t_fk and tokenizer.text_similarity(cl_norm, t_norm) >= 0.55:
            return True
        if _text_has_genuine_negation(cl) != t_neg:
            continue
        if len(t_norm) >= 4 and t_norm in cl_norm:
            return True
        cl_no_name = _strip_leading_owner_prefix(
            cl_norm, owner_names, raw_text=cl, forbidden_in=t_no_name
        )
        if len(t_no_name) >= 3 and len(cl_no_name) >= 3:
            if cl_no_name == t_no_name or tokenizer.text_similarity(cl_no_name, t_no_name) >= 0.72:
                return True
            if len(t_no_name) >= 4 and t_no_name in cl_no_name:
                return True
    return False


def _msg_substantively_supports_tombstone(
    msg: dict[str, Any],
    tomb_norm_text: str,
    owner_names: set[str] | None = None,
    msg_quotes: list[str] | None = None,
    follow_up_texts: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """Return True iff ``msg`` contains a same-polarity clause substantively supporting ``tomb_norm_text``
    without being echoed-and-denied (excluding owner-name-only / generic-word overlap and expanding
    sub-quotes to enclosing clauses — B-R6 P1-2, B-R8 P1-1, R15 P1-2)."""
    if not tomb_norm_text:
        return True
    if not isinstance(msg, dict):
        return False
    mtxt = str(msg.get("text") or "").strip()
    raw_quotes = [str(q or "").strip() for q in (msg_quotes or ()) if str(q or "").strip()]
    if mtxt and (
        detect_sarcasm_cue(mtxt)
        or _message_has_disqualifying_meta_denial_for_claim(
            mtxt, quotes=raw_quotes, cand_str=tomb_norm_text, owner_names=owner_names
        )
    ):
        return False
    if any(
        detect_sarcasm_cue(q)
        or has_whole_message_disqualifier(q)
        or (not mtxt and has_message_disclaimer_or_meta_denial(q))
        for q in raw_quotes
    ):
        return False
    if mtxt:
        if raw_quotes:
            if all(
                _has_echo_and_deny(tomb_norm_text, mtxt, owner_names, follow_up_texts, quote=q)
                for q in raw_quotes
            ):
                return False
        elif _has_echo_and_deny(tomb_norm_text, mtxt, owner_names, follow_up_texts):
            return False
    if raw_quotes:
        if mtxt and has_message_disclaimer_or_meta_denial(mtxt):
            # Only inspect post-correction clauses so pre-denial echoed text never supports a tombstone
            post_cls = _extract_post_correction_clauses(mtxt)
            texts = post_cls if post_cls else []
        else:
            texts = (
                [_expand_quote_to_enclosing_clauses(mtxt, q) for q in raw_quotes]
                if mtxt
                else raw_quotes
            )
    elif mtxt:
        if has_message_disclaimer_or_meta_denial(mtxt):
            texts = _extract_post_correction_clauses(mtxt)
        else:
            texts = [mtxt]
    else:
        return False
    if not texts:
        return False

    t_neg = _text_has_genuine_negation(tomb_norm_text)
    t_stripped = _strip_owner_names_and_generics(tomb_norm_text, owner_names).strip()

    for raw_q in texts:
        norm_q = normalize.strip_invisible_and_nfkc(raw_q)
        if not norm_q:
            continue
        clauses = [cl.strip() for cl in _TOMBSTONE_CLAUSE_SPLIT_RE.split(norm_q) if cl.strip()]
        if not clauses:
            clauses = [norm_q]
        for cl in clauses:
            if _text_has_genuine_negation(cl) != t_neg:
                continue
            if t_stripped:
                if _has_target_substantive_overlap(cl, tomb_norm_text, owner_names):
                    return True
            else:
                if _has_substantive_overlap(cl, tomb_norm_text):
                    return True
    return False


def check_tombstone_block(
    conn: sqlite3.Connection,
    *,
    scope: str,
    owner_uid: str,
    group_id: str,
    fact_key: str,
    text: str,
    event_ts: int,
    evidence_origin: str,
    pragmatic_mode: str = "",
    evidence_msgs: list[dict[str, Any]] | None = None,
    owner_names: set[str] | None = None,
    msg_quotes_by_mid: dict[int, list[str]] | None = None,
    window_messages: list[dict[str, Any]] | None = None,
    include_all_owner_scopes: bool = True,
) -> dict[str, Any] | None:
    """Return block info if an epoch-scoped tombstone blocks this write, else None.

    Unified Owner-Global Tombstone Invariant (R19 P1-2/P1-3):
      - When ``owner_uid`` is non-empty and ``include_all_owner_scopes=True`` (default),
        active tombstones for ``owner_uid`` across ALL scopes (``user_public``, ``dm:<uid>``,
        ``group:*``) PLUS scope-shared (``owner_uid=''``) tombstones in ``scope`` apply.
      - When ``owner_uid`` is empty and ``include_all_owner_scopes=True``, scope-shared
        tombstones PLUS owner-specific tombstones mentioning/matching the owner apply safely.
      - Pass 1: exact ``fact_key`` match with NO LIMIT (eviction-proof).
      - Pass 2: up to 500 recent tombstones for text-similarity / compound-clause matching.

    When ``evidence_msgs`` is provided, computes a per-tombstone evidence timestamp strictly
    from cited messages that substantively support that tombstone (same polarity, excluding
    owner-name-only overlap — B-R6 P1-2).
    """
    sc = str(scope or "").strip()
    ouid = db.sanitize_uid(owner_uid)
    eff_gid = "" if sc == "user_public" else db.sanitize_uid(group_id)
    cand_norm = normalize_for_span(text)
    cand_fk = str(fact_key or "").strip()
    origin = str(evidence_origin or "").strip().lower()
    pm = normalize_pragmatic_mode(pragmatic_mode)

    rows: list[Any] = []
    seen_ids: set[int] = set()
    tomb_select = "SELECT id, scope, owner_uid, fact_key, normalized_text, retracted_at_ts, reason FROM memory_tombstones"
    if ouid and include_all_owner_scopes:
        if sc == "user_public":
            scope_where = "owner_uid = ? OR (scope = 'user_public' AND owner_uid = '')"
            scope_params: tuple[Any, ...] = (ouid,)
        else:
            scope_where = (
                "owner_uid = ? OR (scope = ? AND owner_uid = '' AND group_id = ?) "
                "OR (scope = 'user_public' AND owner_uid = '')"
            )
            scope_params = (ouid, sc, eff_gid)
    elif (not ouid) and include_all_owner_scopes:
        if sc == "user_public":
            scope_where = "owner_uid != '' OR scope = 'user_public'"
            scope_params = ()
        else:
            scope_where = (
                "owner_uid != '' OR (scope = ? AND owner_uid = '' AND group_id = ?) "
                "OR (scope = 'user_public' AND owner_uid = '')"
            )
            scope_params = (sc, eff_gid)
    elif sc == "user_public":
        scope_where = "scope = ? AND owner_uid = ?"
        scope_params = (sc, ouid)
    else:
        scope_where = "scope = ? AND owner_uid = ? AND group_id = ?"
        scope_params = (sc, ouid, eff_gid)

    def _collect_tomb(sql: str, params: tuple[Any, ...]) -> None:
        for r in conn.execute(sql, params).fetchall():
            tid = int(r["id"])
            if tid not in seen_ids:
                seen_ids.add(tid)
                rows.append(r)

    # Pass 1: Uncapped exact fact_key lookup
    if cand_fk:
        _collect_tomb(
            f"{tomb_select} WHERE fact_key = ? AND ({scope_where}) ORDER BY retracted_at_ts DESC",
            (cand_fk, *scope_params),
        )
    # Pass 2: Recent tombstones up to TOMBSTONE_RECENT_SCAN_LIMIT (500)
    _collect_tomb(
        f"{tomb_select} WHERE {scope_where} ORDER BY retracted_at_ts DESC LIMIT ?",
        (*scope_params, TOMBSTONE_RECENT_SCAN_LIMIT),
    )

    if not rows:
        return None

    # B-R9 P1-2: Auto-load owner display names/nicknames when caller omitted owner_names
    eff_owner_names = owner_names
    if eff_owner_names is None and ouid:
        eff_owner_names = _collect_owner_names(ouid, conn=conn) or None
    row_onames_cache: dict[str, set[str]] = {}

    for row in rows:
        r_ouid = db.sanitize_uid(row["owner_uid"])
        t_fk = str(row["fact_key"] or "").strip()
        t_norm = str(row["normalized_text"] or "").strip()
        t_ts = int(row["retracted_at_ts"] or 0)

        if (not ouid) and r_ouid:
            if r_ouid not in row_onames_cache:
                row_onames_cache[r_ouid] = _collect_owner_names(r_ouid, conn=conn)
            r_onames = row_onames_cache[r_ouid]
            has_hint = bool(
                (cand_norm and r_ouid in cand_norm)
                or any(
                    len(nsp) >= 2 and nsp in cand_norm
                    for nm in r_onames
                    for nsp in (normalize_for_span(nm),)
                )
            )
            if has_hint:
                row_eff_onames = r_onames or None
                matched = _tombstone_matches_candidate(
                    str(text or ""), cand_norm, cand_fk, t_fk, t_norm, owner_names=row_eff_onames
                )
            else:
                row_eff_onames = None
                if not t_norm or not cand_norm:
                    matched = False
                elif cand_norm == t_norm or tokenizer.text_similarity(cand_norm, t_norm) >= 0.72:
                    matched = True
                elif len(t_norm) >= 5:
                    matched = _tombstone_matches_candidate(
                        str(text or ""), cand_norm, "", "", t_norm, owner_names=None
                    )
                else:
                    matched = False
        else:
            row_eff_onames = eff_owner_names
            matched = _tombstone_matches_candidate(
                str(text or ""), cand_norm, cand_fk, t_fk, t_norm, owner_names=row_eff_onames
            )

        if not matched:
            continue

        base_ev_ts = int(event_ts or 0)
        # Fast exact short-circuit: eff_ev_ts <= base_ev_ts always, so if base_ev_ts <= t_ts
        # we can block immediately without running _msg_substantively_supports_tombstone!
        if base_ev_ts <= t_ts:
            return {
                "tombstone_id": int(row["id"]),
                "retracted_at_ts": t_ts,
                "reason": "tombstone_historical_block",
            }
        if evidence_msgs is not None:
            fu_pool = window_messages if window_messages is not None else evidence_msgs
            eval_msgs = (
                [
                    m
                    for m in evidence_msgs
                    if db.sanitize_uid(m.get("sender_uid")) == r_ouid and db.parse_ts(m.get("ts"), 0) > t_ts
                ]
                if ((not ouid) and r_ouid)
                else [m for m in evidence_msgs if db.parse_ts(m.get("ts"), 0) > t_ts]
            )
            tomb_ev_ts = max(
                (
                    db.parse_ts(m.get("ts"), 0)
                    for m in eval_msgs
                    if _msg_substantively_supports_tombstone(
                        m,
                        t_norm,
                        owner_names=row_eff_onames,
                        msg_quotes=(
                            msg_quotes_by_mid.get(int(m.get("id") or 0))
                            if msg_quotes_by_mid
                            else None
                        ),
                        follow_up_texts=_collect_same_speaker_follow_ups(m, fu_pool),
                    )
                ),
                default=0,
            )
            eff_ev_ts = min(base_ev_ts, tomb_ev_ts) if base_ev_ts > 0 else 0
        else:
            eff_ev_ts = base_ev_ts

        if eff_ev_ts <= t_ts:
            return {
                "tombstone_id": int(row["id"]),
                "retracted_at_ts": t_ts,
                "reason": "tombstone_historical_block",
            }
        if origin in ("model_inferred", "reactive_to_bot", "group_observed"):
            return {
                "tombstone_id": int(row["id"]),
                "retracted_at_ts": t_ts,
                "reason": "tombstone_low_trust_block",
            }
        if pm and pm not in ("literal_assertion", "explicit_correction"):
            return {
                "tombstone_id": int(row["id"]),
                "retracted_at_ts": t_ts,
                "reason": "tombstone_non_literal_block",
            }
    return None


# ---------------------------------------------------------------------------
# 7. Unified Write Firewall Entrypoint (All 8 Write Types)
# ---------------------------------------------------------------------------

def evaluate_write_firewall(
    conn: sqlite3.Connection | None,
    *,
    op_type: str,
    op: dict[str, Any] | None = None,
    target_scope: str = "",
    owner_uid: str = "",
    group_id: str = "",
    is_group: bool = False,
    kind: str = "stable",
    fact_key: str = "",
    text: str = "",
    messages_by_id: dict[int, dict[str, Any]] | None = None,
    window_messages: list[dict[str, Any]] | None = None,
    recent_recalled: list[tuple[int, str]] | list[str] | None = None,
    recent_external_msgs: list[dict[str, Any]] | None = None,
    window_latest_ts: int = 0,
    bot_qq: str = "",
    existing_origin: str = "",
    retract_false_claim: bool = False,
    target_text: str = "",
) -> dict[str, Any]:
    """Unified deterministic write firewall for ``add``, ``reinforce``, ``supersede``,
    ``end``, ``relation``, ``profile_update``, ``wiki``, and ``webui`` writes.

    Always strips LLM provenance override keys via ``sanitize_llm_provenance(op)``.
    """
    clean_op = sanitize_llm_provenance(op or {})
    op_t = str(op_type or clean_op.get("op") or "add").strip().lower()
    eff_bot_qq = db.sanitize_uid(bot_qq or db.get_env_str("BOT_QQ_ID", ""))
    norm_owner = db.sanitize_uid(owner_uid)
    norm_gid = db.sanitize_uid(group_id)
    eff_scope = str(target_scope or "").strip()
    cand_text = str(text or "").strip()
    eff_kind = str(kind or "stable").strip().lower() or "stable"

    def _reject(reason: str, *, tombstone_id: int = 0, suggested_scope: str = "") -> dict[str, Any]:
        return {
            "allowed": False,
            "blocked": True,
            "reason": reason,
            "origin": "",
            "effective_scope": eff_scope,
            "suggested_scope": suggested_scope,
            "is_self_disclosure": False,
            "independent_for_boost": False,
            "span_event_ids": [],
            "event_ts": 0,
            "tombstone_id": tombstone_id,
            "sanitized_op": clean_op,
        }

    def _allow(
        origin: str,
        reason: str,
        *,
        is_self: bool,
        independent: bool,
        span_event_ids: list[str] | None = None,
        ev_ts: int = 0,
    ) -> dict[str, Any]:
        return {
            "allowed": True,
            "blocked": False,
            "reason": reason,
            "origin": origin,
            "effective_scope": eff_scope,
            "suggested_scope": "",
            "is_self_disclosure": is_self,
            "independent_for_boost": independent,
            "span_event_ids": list(span_event_ids or ()),
            "event_ts": ev_ts,
            "tombstone_id": 0,
            "sanitized_op": clean_op,
        }

    def _has_restricted_pair(a: str, b: str, *, extra: str = "") -> bool:
        ab_cat = f"{a}{b}".strip()
        ba_cat = f"{b}{a}".strip()
        cands = (
            extra,
            a,
            b,
            f"{a} {b}".strip(),
            ab_cat,
            f"{b} {a}".strip(),
            ba_cat,
            normalize_for_span(extra),
            normalize_for_span(a),
            normalize_for_span(b),
            normalize_for_span(ab_cat),
            normalize_for_span(ba_cat),
        )
        return any(t and normalize_disclosure_policy("normal", text=t) != "normal" for t in cands)

    def _is_denial_or_disbelief_clause(clause: str) -> bool:
        return bool(
            _PURE_META_DENIAL_RE.match(clause)
            or has_message_disclaimer_or_meta_denial(clause)
            or (_ECHO_DISBELIEF_RE.search(clause) and not _is_rhetorical_double_negation(clause))
        )

    # Never allow bot as owner_uid
    if norm_owner and (norm_owner.lower() == "bot" or (eff_bot_qq and norm_owner == eff_bot_qq)):
        return _reject("bot_owner_forbidden")

    # WebUI explicit operator actions
    if op_t == "webui":
        if cand_text:
            if quality_gate.is_sensitive(cand_text):
                return _reject("sensitive_content")
            if quality_gate.is_polluted_memory_field(cand_text):
                return _reject("polluted_control_or_error")
        return _allow(
            "user_spontaneous",
            "webui_operator",
            is_self=True,
            independent=True,
            ev_ts=int(window_latest_ts or db.now_ts()),
        )

    # Wiki staging/promotion validation
    if op_t == "wiki":
        if not eff_scope or not (
            eff_scope == "user_public"
            or (eff_scope.startswith("group:") and len(eff_scope) > 6)
            or (eff_scope.startswith("dm:") and len(eff_scope) > 3)
        ):
            return _reject("invalid_scope")
        if not cand_text:
            return _reject("empty_text")
        if quality_gate.is_sensitive(cand_text):
            return _reject("sensitive_content")
        if quality_gate.is_polluted_memory_field(cand_text):
            return _reject("polluted_control_or_error")
        raw_wiki_orig = str((op or {}).get("evidence_origin") or "legacy_v3").strip().lower() or "legacy_v3"
        raw_wiki_prov = str((op or {}).get("provenance") or "").strip().lower()
        ev_origin = "model_inferred" if (raw_wiki_prov == "model_inferred" or raw_wiki_orig not in TRUST_RANK) else raw_wiki_orig
        ev_ts = max(0, int(window_latest_ts or 0))
        if conn is not None:
            tomb = check_tombstone_block(
                conn,
                scope=eff_scope,
                owner_uid=norm_owner,
                group_id=norm_gid,
                fact_key=fact_key,
                text=cand_text,
                event_ts=ev_ts,
                evidence_origin=ev_origin,
                pragmatic_mode="literal_assertion",
            )
            if tomb is not None:
                return _reject(str(tomb["reason"]), tombstone_id=int(tomb["tombstone_id"]))
        return _allow(ev_origin, "wiki_verified", is_self=bool(norm_owner), independent=False, ev_ts=ev_ts)

    # Pragmatic mode check for all LLM-derived writes
    pm = normalize_pragmatic_mode(clean_op.get("pragmatic_mode"))
    if is_pragmatic_blocked(pm, eff_kind):
        return _reject(f"pragmatic_{pm}")

    def _resolve_span_ev_ts(s_info: dict[str, Any]) -> int:
        if s_info.get("has_grounded_ts") or s_info.get("cited_msgs"):
            return int(s_info.get("grounded_max_ts", s_info.get("max_ts", 0)) or 0)
        return int(window_latest_ts or 0)

    def _run_verify(cand_v: str, *, allow_meta_denial: bool = False) -> dict[str, Any]:
        return verify_evidence_spans(
            clean_op.get("evidence_spans"),
            messages_by_id or {},
            norm_owner,
            bot_qq=eff_bot_qq,
            candidate_text=cand_v,
            window_messages=window_messages,
            allow_meta_denial=allow_meta_denial,
        )

    def _run_causal(cand_v: str, cited_v: list[dict[str, Any]], kind_v: str) -> dict[str, Any]:
        return classify_causal_origin(
            candidate_text=cand_v,
            owner_uid=norm_owner,
            pragmatic_mode=pm,
            cited_msgs=cited_v,
            window_messages=window_messages or [],
            recent_recalled=recent_recalled or [],
            recent_external_msgs=recent_external_msgs or [],
            kind=kind_v,
            bot_qq=eff_bot_qq,
        )

    def _check_tombstone_texts(
        ouid_v: str,
        texts_v: Iterable[str],
        ev_msgs: list[dict[str, Any]],
        extra_quotes: Iterable[str],
        ev_ts_v: int,
        orig_v: str,
        msg_quotes_by_mid: dict[int, list[str]],
    ) -> dict[str, Any] | None:
        if conn is None:
            return None
        o_names = _collect_owner_names(
            ouid_v,
            list(ev_msgs) + list(window_messages or ()),
            extra_texts=extra_quotes,
            conn=conn,
        )
        for txt_v in texts_v:
            if not txt_v and not fact_key:
                continue
            tomb = check_tombstone_block(
                conn,
                scope=eff_scope,
                owner_uid=ouid_v,
                group_id=norm_gid,
                fact_key=fact_key,
                text=txt_v,
                event_ts=ev_ts_v,
                evidence_origin=orig_v,
                pragmatic_mode=pm,
                evidence_msgs=ev_msgs,
                owner_names=o_names,
                msg_quotes_by_mid=msg_quotes_by_mid,
                window_messages=window_messages,
            )
            if tomb is not None:
                return _reject(str(tomb["reason"]), tombstone_id=int(tomb["tombstone_id"]))
        return None

    # Group-extracted relations MUST be forced to scope=group:<gid> (NEVER user_public)
    if op_t == "relation":
        rel_raw_type = str(clean_op.get("rel_type") or "").strip()
        rel_raw_note = str(clean_op.get("note") or "").strip()
        if _has_restricted_pair(rel_raw_type, rel_raw_note, extra=cand_text):
            return _reject("restricted_disclosure_relation_forbidden")
        if bool(is_group or norm_gid or eff_scope.startswith("group:")):
            rel_gid = norm_gid or (db.sanitize_uid(eff_scope[6:]) if eff_scope.startswith("group:") else "")
            if not rel_gid:
                return _reject("group_relation_missing_group_id")
            eff_scope = f"group:{rel_gid}"
            norm_gid = rel_gid
        span_info = _run_verify(cand_text)
        if not span_info["verified"]:
            return _reject(str(span_info.get("reason") or "unverified_evidence_spans"))
        if span_info["has_sarcasm_cue"]:
            return _reject("sarcasm_cue_detected")
        causal = _run_causal(cand_text or " ".join(span_info["verified_quotes"]), span_info["cited_msgs"], "stable")
        if causal["tainted_echo"]:
            return _reject(f"causal_taint_{causal['reason']}")
        if existing_origin and not can_overwrite_trust(causal["origin"], existing_origin):
            return _reject("trust_tier_downgrade_forbidden")
        ev_ts = _resolve_span_ev_ts(span_info)
        if conn is not None:
            rel_owners = list(
                dict.fromkeys(
                    u
                    for u in (norm_owner, db.sanitize_uid(clean_op.get("src_uid")), db.sanitize_uid(clean_op.get("dst_uid")))
                    if u
                )
            ) or [""]
            rel_texts = list(
                dict.fromkeys(
                    t
                    for t in (
                        cand_text,
                        rel_raw_note,
                        rel_raw_type,
                        f"{rel_raw_type}{rel_raw_note}".strip(),
                        f"{rel_raw_note} {rel_raw_type}".strip(),
                        f"{rel_raw_note}{rel_raw_type}".strip(),
                    )
                    if t
                )
            )
            rel_mq = span_info.get("msg_quotes_by_mid") or {}
            for _ru in rel_owners:
                rel_ev_msgs = (
                    [m for m in span_info["cited_msgs"] if db.sanitize_uid(m.get("sender_uid")) == _ru]
                    if _ru
                    else list(span_info["cited_msgs"])
                ) or list(span_info["cited_msgs"])
                tomb_rej = _check_tombstone_texts(
                    _ru, rel_texts, rel_ev_msgs, span_info.get("verified_quotes") or (), ev_ts, causal["origin"], rel_mq
                )
                if tomb_rej is not None:
                    return tomb_rej
        return _allow(
            causal["origin"],
            causal["reason"],
            is_self=bool(span_info["is_self_disclosure"]),
            independent=bool(causal["independent_for_boost"]),
            span_event_ids=span_info["event_ids"],
            ev_ts=ev_ts,
        )

    # Profile updates: user_public / dm require self-authorship + verified evidence_spans
    if op_t == "profile_update":
        pu_raw_summary = str(clean_op.get("summary") or "").strip()
        pu_raw_rel = str(clean_op.get("relationship") or "").strip()
        if _has_restricted_pair(pu_raw_rel, pu_raw_summary, extra=cand_text):
            return _reject("restricted_disclosure_profile_forbidden")
        span_info = _run_verify(cand_text)
        if not span_info["verified"]:
            return _reject(str(span_info.get("reason") or "unverified_evidence_spans"))
        if span_info["has_sarcasm_cue"]:
            return _reject("sarcasm_cue_detected")
        if (eff_scope == "user_public" or eff_scope.startswith("dm:") or norm_owner) and (
            not span_info["is_self_disclosure"]
        ):
            return _reject("ownership_self_authorship_required")
        causal = _run_causal(cand_text, span_info["cited_msgs"], "stable")
        if causal["tainted_echo"]:
            return _reject(f"causal_taint_{causal['reason']}")
        ev_ts = _resolve_span_ev_ts(span_info)
        if conn is not None:
            pu_ev_msgs = (
                list(span_info["owner_msgs"])
                if (norm_owner and span_info.get("owner_msgs"))
                else list(span_info["cited_msgs"])
            )
            pu_seed = [cand_text, pu_raw_summary, pu_raw_rel]
            if pu_raw_rel and pu_raw_summary:
                pu_seed.extend((
                    f"{pu_raw_rel} {pu_raw_summary}",
                    f"{pu_raw_rel}{pu_raw_summary}",
                    f"{pu_raw_summary} {pu_raw_rel}",
                    f"{pu_raw_summary}{pu_raw_rel}",
                ))
            pu_texts: list[str] = []
            for _pt in pu_seed:
                if not _pt:
                    continue
                if _pt not in pu_texts:
                    pu_texts.append(_pt)
                for _cl in _TOMBSTONE_CLAUSE_SPLIT_RE.split(normalize.strip_invisible_and_nfkc(_pt)):
                    _cls = _cl.strip()
                    if len(_cls) >= 2 and _cls not in pu_texts:
                        pu_texts.append(_cls)
            tomb_rej = _check_tombstone_texts(
                norm_owner, pu_texts, pu_ev_msgs, span_info.get("owner_quotes") or (), ev_ts, causal["origin"],
                span_info.get("msg_quotes_by_mid") or {},
            )
            if tomb_rej is not None:
                return tomb_rej
        return _allow(
            causal["origin"],
            causal["reason"],
            is_self=bool(span_info["is_self_disclosure"]),
            independent=bool(causal["independent_for_boost"]),
            span_event_ids=span_info["event_ids"],
            ev_ts=ev_ts,
        )

    # Core memory ops: add, reinforce, supersede, end
    is_end_or_retract = op_t == "end" or retract_false_claim or bool(clean_op.get("retract_false_claim"))
    # A correction necessarily says "X is wrong"; don't read that as echo-and-deny / meta-denial.
    # Causal classification below still requires a real correction cue + new information.
    is_correction_op = pm == "explicit_correction" and op_t in ("add", "supersede", "reinforce")
    span_info = _run_verify(
        "" if op_t == "end" else cand_text, allow_meta_denial=(op_t == "end" or is_correction_op)
    )
    if not span_info["verified"]:
        return _reject(str(span_info.get("reason") or "unverified_evidence_spans"))
    if (span_info["has_sarcasm_cue"] and eff_kind != "joke") or (
        op_t != "end" and not is_correction_op and span_info.get("has_meta_denial")
    ):
        return _reject("sarcasm_cue_detected")

    is_self = bool(span_info["is_self_disclosure"])
    if is_end_or_retract:
        if norm_owner and (not is_self or not span_info.get("owner_quotes")):
            return _reject("ownership_self_authorship_required")
        eval_end_quotes = (
            list(span_info.get("expanded_owner_quotes") or span_info.get("owner_quotes") or ())
            if norm_owner
            else list(span_info.get("expanded_verified_quotes") or span_info.get("verified_quotes") or ())
        )
        eval_end_msgs = list(span_info.get("owner_msgs" if norm_owner else "cited_msgs") or ())
        end_quote_str = " ".join(eval_end_quotes).strip()
        end_msg_str = " ".join(str(m.get("text") or "") for m in eval_end_msgs).strip()
        if is_polite_ack(end_quote_str) or is_polite_ack(end_msg_str):
            return _reject("end_polite_ack")
        eff_target_text = str(target_text or cand_text or "").strip()
        norm_end_quote = normalize.strip_invisible_and_nfkc(end_quote_str)
        owner_names = _collect_owner_names(
            norm_owner,
            list(eval_end_msgs) + list(window_messages or ()),
            extra_texts=eval_end_quotes,
            conn=conn,
        )
        scoped_end_ok = False
        any_overlapping_clause = False
        has_non_owner_quotes = bool(span_info.get("non_owner_quotes"))
        for raw_q in eval_end_quotes:
            norm_q = normalize.strip_invisible_and_nfkc(raw_q)
            if not norm_q:
                continue
            clauses = [cl.strip() for cl in _CLAUSE_SPLIT_RE.split(norm_q) if cl.strip()] or [norm_q]
            for idx_cl, cl in enumerate(clauses):
                if not (eff_target_text and _has_target_substantive_overlap(cl, eff_target_text, owner_names)):
                    continue
                any_overlapping_clause = True
                if _is_rhetorical_double_negation(cl):
                    if eff_target_text and _text_has_genuine_negation(eff_target_text):
                        scoped_end_ok = True
                        break
                    continue
                if (
                    eff_target_text
                    and not _text_has_genuine_negation(eff_target_text)
                    and _text_has_genuine_negation(cl)
                    and _is_valid_implicit_negation_paraphrase(eff_target_text, cl, owner_is_aff=True)
                ):
                    continue
                if (
                    _text_has_genuine_negation(cl)
                    or has_correction_cue(_END_POSITIVE_IDIOM_RE.sub(" ", cl))
                    or bool(_END_CHANGE_CUE_RE.search(cl))
                ):
                    scoped_end_ok = True
                    break
                if (
                    (not has_non_owner_quotes)
                    and idx_cl + 1 < len(clauses)
                    and _is_denial_or_disbelief_clause(clauses[idx_cl + 1])
                ):
                    scoped_end_ok = True
                    break
                if (not has_non_owner_quotes) and window_messages:
                    for em in eval_end_msgs:
                        for fu_txt in _collect_same_speaker_follow_ups(
                            em, window_messages, bot_qq=eff_bot_qq, max_follow_ups=2
                        ):
                            fu_clauses = [
                                fc.strip()
                                for fc in _CLAUSE_SPLIT_RE.split(normalize.strip_invisible_and_nfkc(fu_txt))
                                if fc.strip()
                            ] or [fu_txt.strip()]
                            if any(_is_denial_or_disbelief_clause(fc) for fc in fu_clauses):
                                scoped_end_ok = True
                                break
                        if scoped_end_ok:
                            break
                    if scoped_end_ok:
                        break
            if scoped_end_ok:
                break

        has_pure_owner_self_retract = (
            (not has_non_owner_quotes)
            and (not any_overlapping_clause)
            and bool(_PURE_OWNER_SELF_RETRACT_RE.search(norm_end_quote))
        )
        if not (scoped_end_ok or has_pure_owner_self_retract):
            return _reject("end_ungrounded_owner_evidence")
    elif norm_owner and not is_self:
        if eff_scope == "user_public":
            return _reject("third_party_user_public_forbidden", suggested_scope=f"group:{norm_gid}" if norm_gid else "")
        if eff_scope.startswith("dm:"):
            return _reject("ownership_self_authorship_required")
        if not norm_gid or eff_scope != f"group:{norm_gid}":
            return _reject("third_party_scope_violation")

    if is_end_or_retract and norm_owner:
        causal_cited = list(span_info.get("owner_msgs") or ())
        causal_cand = "" if op_t == "end" else cand_text
        eff_span_event_ids = list(span_info.get("owner_event_ids") or ())
    elif norm_owner and not is_self:
        causal_cited = list(span_info.get("non_owner_msgs") or span_info["cited_msgs"])
        causal_cand = cand_text
        eff_span_event_ids = list(span_info.get("non_owner_event_ids") or span_info["event_ids"])
    else:
        causal_cited = list(span_info["cited_msgs"])
        causal_cand = "" if op_t == "end" else cand_text
        eff_span_event_ids = (
            list(span_info.get("owner_event_ids") or span_info["event_ids"])
            if (norm_owner and is_self)
            else list(span_info["event_ids"])
        )

    causal = _run_causal(causal_cand, causal_cited, eff_kind)
    if causal["tainted_echo"]:
        return _reject(f"causal_taint_{causal['reason']}")
    if existing_origin and op_t in ("supersede", "reinforce") and not can_overwrite_trust(causal["origin"], existing_origin):
        return _reject("trust_tier_downgrade_forbidden")

    ev_ts = _resolve_span_ev_ts(span_info)
    if conn is not None and op_t != "end":
        core_ev_msgs = (
            list(span_info["owner_msgs"])
            if (norm_owner and is_self and span_info.get("owner_msgs"))
            else list(span_info["cited_msgs"])
        )
        tomb_rej = _check_tombstone_texts(
            norm_owner, (cand_text,), core_ev_msgs, span_info.get("owner_quotes") or (), ev_ts, causal["origin"],
            span_info.get("msg_quotes_by_mid") or {},
        )
        if tomb_rej is not None:
            return tomb_rej

    return _allow(
        causal["origin"],
        causal["reason"],
        is_self=is_self,
        independent=bool(causal["independent_for_boost"]),
        span_event_ids=eff_span_event_ids,
        ev_ts=ev_ts,
    )


# ---------------------------------------------------------------------------
# 8. Group Repeat-Chain Pre-Folding (Anti-Spam Flood)
# ---------------------------------------------------------------------------

def collapse_repeat_chain_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse runs of >=3 consecutive identical normalized user messages in a prompt batch."""
    if not messages or len(messages) < 3:
        return list(messages or ())
    out: list[dict[str, Any]] = []
    idx, n = 0, len(messages)
    while idx < n:
        cur = messages[idx]
        if not isinstance(cur, dict) or str(cur.get("role") or "user").lower() != "user":
            out.append(cur)
            idx += 1
            continue
        cur_norm = normalize_for_span(str(cur.get("text") or ""))
        if not cur_norm or len(cur_norm) > 60:
            out.append(cur)
            idx += 1
            continue
        run_end = idx + 1
        while run_end < n:
            nxt = messages[run_end]
            if not isinstance(nxt, dict) or str(nxt.get("role") or "user").lower() != "user":
                break
            if normalize_for_span(str(nxt.get("text") or "")) != cur_norm:
                break
            run_end += 1
        run_len = run_end - idx
        if run_len >= 3:
            folded = dict(cur)
            folded["text"] = f"{str(cur.get('text') or '').strip()}（群内连续复读×{run_len}）"
            out.append(folded)
        else:
            out.extend(messages[idx:run_end])
        idx = run_end
    return out


__all__ = [
    "BLOCKED_STABLE_PRAGMATICS",
    "GROUP_PEER_TAINT_WINDOW_SECS",
    "LLM_DISCLOSURE_POLICIES",
    "LLM_FORBIDDEN_OVERRIDE_KEYS",
    "PRAGMATIC_MODES",
    "TIER_BASES",
    "TIER_CAPS",
    "TOMBSTONE_RECENT_SCAN_LIMIT",
    "TRUST_RANK",
    "VALID_DISCLOSURE_POLICIES",
    "can_overwrite_trust",
    "check_tombstone_block",
    "classify_causal_origin",
    "collapse_repeat_chain_messages",
    "compute_capped_confidence",
    "detect_sarcasm_cue",
    "evaluate_write_firewall",
    "has_correction_cue",
    "has_message_disclaimer_or_meta_denial",
    "highest_trust_origin",
    "is_bot_open_question",
    "is_polite_ack",
    "is_pragmatic_blocked",
    "normalize_disclosure_policy",
    "normalize_for_span",
    "normalize_memory_disclosure_policy",
    "normalize_pragmatic_mode",
    "record_false_claim_tombstone",
    "sanitize_llm_provenance",
    "trust_rank",
    "verify_evidence_spans",
    "window_has_sarcasm_contamination",
]

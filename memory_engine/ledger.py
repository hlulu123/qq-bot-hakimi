#!/usr/bin/env python3
"""Single Write Gate (`ledger.py`) for Memory Engine V3.

Pure Python 3.9+ stdlib + sibling ``memory_engine.{normalize,db,tokenizer,quality_gate,firewall}`` ONLY.
Strict Architecture B DAG compliant.

All persistent mutations to ``memories``, ``memories_fts``, ``profiles``, ``relations``,
``group_members``, ``memory_tombstones``, and user deletion route through this module so
every write enforces:
  - Scope/owner/group consistency (never ``BOT_QQ_ID`` or ``'bot'``)
  - ``clamp_occurred_at`` (MEM-H2) & ``clamp_confidence`` (MEM-M4)
  - Pre-L0 ``redact_sensitive_text`` + ``quality_gate`` (MEM-H1)
  - Uncapped indexed ``check_tombstone_block`` (MEM-M1)
  - ``TRUST_RANK`` supremacy on ``fact_key`` and ``relations.note``
  - Strict 3-state non-active lifecycle: ``archived`` (aged episodic only, keeps FTS5),
    ``deleted`` (WebUI soft delete, purges FTS5, no tombstone, restorable), and
    ``retracted`` (false-claim retraction, purges FTS5, writes tombstone, requires
    ``clear_tombstone=True`` to restore).
  - Full right-to-be-forgotten ``delete_user`` including group ``session_handoffs`` cleanup.
"""

from __future__ import annotations

import hashlib
import itertools
import os
import re
import sqlite3
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, TypeVar

from . import db, firewall, normalize, quality_gate, tokenizer
from .firewall import (
    TRUST_RANK,
    can_overwrite_trust,
    highest_trust_origin,
    trust_rank,
)

T = TypeVar("T")

DISCLOSURE_STRICTNESS: dict[str, int] = {
    "normal": 0,
    "on_request_only": 1,
    "implicit_only": 2,
    "never": 3,
}

_ALLOWED_MEMORY_KINDS: frozenset[str] = frozenset({"stable", "episodic", "joke", "group_event"})


# ---------------------------------------------------------------------------
# Transaction & Helper Utilities
# ---------------------------------------------------------------------------

def _run_with_conn(
    conn: sqlite3.Connection | None,
    db_path: str | None,
    fn: Callable[[sqlite3.Connection], T],
) -> T:
    if conn is not None:
        return fn(conn)
    with db.write_tx(db_path) as tx_conn:
        return fn(tx_conn)


def strictest_disclosure_policy(a: Any, b: Any) -> str:
    pa = firewall.normalize_disclosure_policy(a, allow_never=True)
    pb = firewall.normalize_disclosure_policy(b, allow_never=True)
    return pa if DISCLOSURE_STRICTNESS.get(pa, 0) >= DISCLOSURE_STRICTNESS.get(pb, 0) else pb


def _effective_bot_qq(bot_qq_id: str = "") -> str:
    return normalize.sanitize_uid(bot_qq_id or db.get_env_str("BOT_QQ_ID", ""))


def _is_bot_id(uid: str, bot_qq: str = "") -> bool:
    clean = normalize.sanitize_uid(uid)
    if not clean:
        return False
    if clean.lower() == "bot":
        return True
    eff_bot = _effective_bot_qq(bot_qq)
    return bool(eff_bot and clean == eff_bot)


def validate_scope_consistency(
    scope: str,
    owner_uid: str,
    group_id: str,
    *,
    bot_qq_id: str = "",
) -> tuple[bool, str]:
    """Enforce strict scope/owner/group invariants (never allows bot UIDs).

    - ``user_public``: requires ``owner_uid != ''`` and ``group_id == ''``.
    - ``group:<g>``: requires ``group_id == g`` (``owner_uid`` may be empty for shared
      ``group_event`` or a non-bot user ID for group-scoped observations).
    - ``dm:<u>``: requires ``owner_uid == u`` and ``group_id == ''``.
    """
    sc = str(scope or "").strip()
    ouid = normalize.sanitize_uid(owner_uid)
    gid = normalize.sanitize_uid(group_id)
    eff_bot = _effective_bot_qq(bot_qq_id)

    if not sc:
        return False, "empty_scope"
    if ouid and _is_bot_id(ouid, eff_bot):
        return False, "bot_owner_forbidden"

    if sc == "user_public":
        if not ouid:
            return False, "user_public_requires_owner_uid"
        if gid:
            return False, "user_public_forbids_group_id"
        return True, "ok"

    if sc.startswith("group:"):
        scope_gid = normalize.sanitize_uid(sc[6:])
        if not scope_gid or sc != f"group:{scope_gid}":
            return False, "invalid_group_scope"
        if gid != scope_gid:
            return False, "group_id_scope_mismatch"
        return True, "ok"

    if sc.startswith("dm:"):
        scope_uid = normalize.sanitize_uid(sc[3:])
        if not scope_uid or sc != f"dm:{scope_uid}":
            return False, "invalid_dm_scope"
        if _is_bot_id(scope_uid, eff_bot):
            return False, "bot_owner_forbidden"
        if ouid != scope_uid:
            return False, "dm_owner_scope_mismatch"
        if gid:
            return False, "dm_forbids_group_id"
        return True, "ok"

    return False, "invalid_scope"


def _normalize_keywords(keywords: Any, fallback_text: str = "", limit: int = 12) -> list[str]:
    raw_items: list[str] = []
    if isinstance(keywords, (list, tuple, set)):
        raw_items = [str(x).strip() for x in keywords if str(x).strip()]
    elif isinstance(keywords, str):
        s = keywords.strip()
        if s.startswith("[") and s.endswith("]"):
            parsed = db.json_loads_safe(s, [])
            raw_items = [str(x).strip() for x in parsed if str(x).strip()]
        elif s:
            raw_items = [p.strip() for p in s.split() if p.strip()]
    out: list[str] = []
    seen: set[str] = set()
    for kw in raw_items:
        clean = normalize.sanitize_prompt_singleline(normalize.redact_sensitive_text(kw), max_len=24)
        if not clean:
            continue
        low = clean.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(clean)
        if len(out) >= limit:
            break
    if not out and fallback_text:
        for kw in tokenizer.auto_keywords(fallback_text, max_keywords=8):
            clean = str(kw).strip()[:24]
            if not clean:
                continue
            low = clean.lower()
            if low not in seen:
                seen.add(low)
                out.append(clean)
                if len(out) >= limit:
                    break
    return out


def _normalize_sessions(distinct_sessions: Any, session_token: str = "", fallback_window: str = "") -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    if isinstance(distinct_sessions, (list, tuple, set)):
        for x in distinct_sessions:
            s = str(x or "").strip()
            if s and s not in seen:
                seen.add(s)
                items.append(s)
    elif isinstance(distinct_sessions, str):
        for x in db.json_loads_safe(distinct_sessions, []):
            s = str(x or "").strip()
            if s and s not in seen:
                seen.add(s)
                items.append(s)
    tok = str(session_token or "").strip()
    if tok and tok not in seen:
        seen.add(tok)
        items.append(tok)
    if not items and fallback_window:
        items.append(str(fallback_window).strip())
    return items[-20:]


def _resolve_confidence(
    confidence: Any,
    *,
    evidence_origin: str,
    provenance: str,
    sessions: list[str],
) -> float:
    prov = str(provenance or "user_stated").strip().lower()
    if prov not in db.VALID_PROVENANCES:
        prov = "user_stated"
    ev_origin = str(evidence_origin or "user_spontaneous").strip().lower() or "user_spontaneous"
    if confidence is None:
        if prov == "tool_verified":
            return 0.85
        if prov == "model_inferred":
            return firewall.compute_capped_confidence("model_inferred", prov, sessions)
        return firewall.compute_capped_confidence(ev_origin, prov, sessions)
    clamped = normalize.clamp_confidence(confidence, default=0.8, lo=0.0, hi=1.0)
    if prov != "tool_verified":
        cap = firewall.TIER_CAPS.get(
            "model_inferred" if prov == "model_inferred" else ev_origin,
            1.0,
        )
        clamped = min(clamped, cap)
    return round(clamped, 4)


def _effective_trust_origin(row: Any) -> str:
    """Return effective trust-tier origin accounting for ``provenance == 'model_inferred'``."""
    if isinstance(row, dict):
        prov = str(row.get("provenance") or "user_stated").strip().lower()
        if prov == "model_inferred":
            return "model_inferred"
        return str(row.get("evidence_origin") or "legacy_v3").strip().lower() or "legacy_v3"
    prov = str(row["provenance"] or "user_stated").strip().lower()
    if prov == "model_inferred":
        return "model_inferred"
    return str(row["evidence_origin"] or "legacy_v3").strip().lower() or "legacy_v3"


def _field_violation(val: str) -> str:
    """Return ``'sensitive'``, ``'polluted'``, ``'meta'``, or ``''`` for a memory metadata field."""
    stripped = normalize.strip_invisible_and_nfkc(val)
    if (
        quality_gate.is_sensitive(val)
        or normalize.redact_sensitive_text(val) != val
        or (stripped and normalize.redact_sensitive_text(stripped) != stripped)
    ):
        return "sensitive"
    if quality_gate.is_polluted_memory_field(val):
        return "polluted"
    if quality_gate.META_MEMORY_RE.search(stripped):
        return "meta"
    return ""


def _check_keywords_violation(keywords: Any) -> str:
    """Validate raw ``keywords`` input via ``_field_violation`` BEFORE redaction/truncation."""
    if keywords is None:
        return ""
    raw_items: list[str] = []
    if isinstance(keywords, (list, tuple, set)):
        raw_items = [str(x).strip() for x in keywords if str(x).strip()]
    elif isinstance(keywords, str):
        s = keywords.strip()
        if s:
            if s.startswith("[") and s.endswith("]"):
                parsed = db.json_loads_safe(s, None)
                if isinstance(parsed, list):
                    raw_items = [str(x).strip() for x in parsed if str(x).strip()]
                else:
                    raw_items = [s]
            else:
                raw_items = [s]
    for item in raw_items:
        v = _field_violation(item)
        if v:
            return v
    return ""


def validate_memory_row_metadata(row: Any) -> tuple[bool, str, str]:
    """Validate ``text``, ``category``, ``fact_key``, and ``keywords_json`` before activating a memory row.

    Shared single-source-of-truth activation metadata validator used by ``restore_memory``,
    ``resolve_conflict``, and ``wiki`` candidate/rollback checks (D-R3 P2-1, B-R3 P1-2).
    Returns ``(ok, error_code, detail)``.
    """
    def _get(field: str, default: Any = "") -> Any:
        if isinstance(row, dict):
            return row.get(field, default)
        try:
            return row[field]
        except (KeyError, IndexError):
            return default

    mid = str(_get("id", "") or "")
    c_txt = str(_get("text", "") or "")
    if not c_txt.strip():
        return False, "empty_text", f"记忆 {mid} 内容为空，无法激活"
    v_txt = _field_violation(c_txt)
    if v_txt == "sensitive":
        return False, "sensitive_content", f"记忆 {mid} 包含敏感凭据，拒绝激活"
    if v_txt in ("polluted", "meta"):
        return False, "polluted_content", f"记忆 {mid} 包含污染或系统元规则，拒绝激活"

    c_cat = str(_get("category", "") or "").strip()
    if c_cat:
        v_cat = _field_violation(c_cat)
        if v_cat == "sensitive":
            return False, "sensitive_content", f"记忆 {mid} 分类包含敏感凭据，拒绝激活"
        if v_cat in ("polluted", "meta"):
            return False, "polluted_content", f"记忆 {mid} 分类包含污染或系统元规则，拒绝激活"

    c_fk = str(_get("fact_key", "") or "").strip()
    if c_fk:
        v_fk = _field_violation(c_fk)
        if v_fk == "sensitive":
            return False, "sensitive_content", f"记忆 {mid} fact_key 包含敏感凭据，拒绝激活"
        if v_fk in ("polluted", "meta"):
            return False, "polluted_content", f"记忆 {mid} fact_key 包含污染或系统元规则，拒绝激活"

    raw_kws = _get("keywords_json", "[]")
    parsed_kws: list[Any]
    if isinstance(raw_kws, str) and raw_kws.strip():
        decoded = db.json_loads_safe(raw_kws, None)
        if not isinstance(decoded, list):
            v_raw = _field_violation(raw_kws)
            if v_raw == "sensitive":
                return False, "sensitive_content", f"记忆 {mid} 关键词包含敏感凭据，拒绝激活"
            if v_raw in ("polluted", "meta"):
                return False, "polluted_content", f"记忆 {mid} 关键词包含污染或系统元规则，拒绝激活"
            parsed_kws = []
        else:
            parsed_kws = decoded
    elif isinstance(raw_kws, list):
        parsed_kws = raw_kws
    else:
        parsed_kws = []

    for kw in parsed_kws:
        kw_s = str(kw or "").strip()
        if not kw_s:
            continue
        v_kw = _field_violation(kw_s)
        if v_kw == "sensitive":
            return False, "sensitive_content", f"记忆 {mid} 关键词包含敏感凭据，拒绝激活"
        if v_kw in ("polluted", "meta"):
            return False, "polluted_content", f"记忆 {mid} 关键词包含污染或系统元规则，拒绝激活"

    return True, "", ""


def _conflict_pair_sig(id_a: str, text_a: str, id_b: str, text_b: str) -> str:
    """Compute the same deterministic 16-hex pair signature used by ``sleep.py``."""
    items = sorted(
        [
            (str(id_a or ""), str(text_a or "").strip()),
            (str(id_b or ""), str(text_b or "").strip()),
        ]
    )
    payload = f"{items[0][0]}|{items[0][1]}||{items[1][0]}|{items[1][1]}"
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _extract_conflict_partner_id(history_json: Any) -> str:
    hist = db.json_loads_safe(history_json, [])
    if not isinstance(hist, list):
        return ""
    for entry in reversed(hist):
        if isinstance(entry, dict) and entry.get("action") == "conflict_flagged":
            pid = str(entry.get("partner_id") or "").strip()
            if pid:
                return pid
    return ""


def _check_tombstone_with_public_fallback(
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
) -> dict[str, Any] | None:
    """Check tombstones under the unified owner-global scope invariant (B-R2 P2-1, R19 P1-2)."""
    return firewall.check_tombstone_block(
        conn,
        scope=scope,
        owner_uid=owner_uid,
        group_id=group_id,
        fact_key=fact_key,
        text=text,
        event_ts=event_ts,
        evidence_origin=evidence_origin,
        pragmatic_mode=pragmatic_mode,
        include_all_owner_scopes=True,
    )


def _check_fact_key_trust_supremacy(
    conn: sqlite3.Connection,
    *,
    scope: str,
    owner_uid: str,
    group_id: str,
    fact_key: str,
    new_origin: str,
    exclude_id: str = "",
) -> dict[str, Any] | None:
    """Return blocking existing row info if a higher-trust active memory already owns ``fact_key``."""
    if not fact_key:
        return None
    rows = conn.execute(
        "SELECT id, evidence_origin, provenance, text FROM memories "
        "WHERE scope = ? AND owner_uid = ? AND group_id = ? AND fact_key = ? AND status = 'active'",
        (scope, owner_uid, group_id, fact_key),
    ).fetchall()
    for r in rows:
        rid = str(r["id"] or "")
        if exclude_id and rid == exclude_id:
            continue
        ex_origin = _effective_trust_origin(r)
        if not can_overwrite_trust(new_origin, ex_origin):
            return {"blocking_id": rid, "existing_origin": ex_origin}
    return None


_SENSITIVE_POLICY_TOPIC_BUCKETS: tuple[re.Pattern[str], ...] = (
    # Mental health / psychology / psychiatry
    re.compile(
        r"(?:心理|精神科|抑郁|焦虑|躁郁|双相|强迫症|社恐|失眠|自残|自杀|心理咨询|心理医生|"
        r"心理评估|精神评估|抗抑郁|情绪障碍|精神疾病|"
        r"医院.{0,8}(?:心理|精神|评估|检查|诊断|治疗|看病)|(?:压力大|崩溃).{0,10}(?:医院|医生|看病|就诊|心理|精神))",
        re.IGNORECASE,
    ),
    # Medical / allergy / illness
    re.compile(
        r"(?:过敏|哮喘|糖尿病|高血压|心脏病|肿瘤|癌症|手术|住院|病历|处方|慢性病|遗传病|"
        r"\ballerg(?:y|ic|ies)\b)",
        re.IGNORECASE,
    ),
    # Trauma / bullying / abuse / serious personal hardship
    re.compile(
        r"(?:霸凌|家暴|虐待|创伤|被欺负|被孤立|被排挤|离婚|出轨|破产|被辞退|被开除|退学|坐牢|案底)",
        re.IGNORECASE,
    ),
    # Financial / debt / income
    re.compile(
        r"(?:工资|月薪|年薪|收入|存款|负债|欠债|欠款|贷款|房贷|车贷|债务|财务危机)",
        re.IGNORECASE,
    ),
    # Intimate / private relationships / orientation
    re.compile(
        r"(?:前任|前女友|前男友|性取向|出柜|隐私|秘密)",
        re.IGNORECASE,
    ),
)


_GENERIC_POLICY_CATEGORIES: frozenset[str] = frozenset(
    {
        "其他", "other", "general", "偏好", "习惯", "偏好习惯", "兴趣", "爱好", "兴趣爱好",
        "工作", "职业", "工作经历", "生活", "日常", "生活日常", "个人", "基本", "基本信息",
        "个人信息", "信息", "资料", "人际", "关系", "人际关系", "社交", "学习", "学业",
        "教育", "家庭", "家人", "朋友", "娱乐", "美食", "饮食", "健康", "医疗", "情感",
        "性格", "事件", "群事件", "梗", "约定", "未完话题", "运动", "游戏", "音乐", "电影",
        "旅游", "宠物", "计划", "经历", "背景", "技能", "作息", "财务", "地点", "身份",
        "喜好", "群聊", "话题",
    }
)

_BIGRAM_STOP_CHARS: frozenset[str] = frozenset(
    "的了着过在是有和与就都也很我你他她它这那得地把被给让向往从到比跟对为以之"
    "啊吧呢吗嘛哦嗯哈呀哇啦咯还又再才只或及而但却"
)
_BIGRAM_STOP_WORDS: frozenset[str] = frozenset(
    {
        "平时", "一直", "经常", "时候", "自己", "这个", "那个", "因为", "所以", "但是",
        "然后", "其实", "确实", "真的", "本来", "原来", "已经", "正在", "曾经", "可以",
        "可能", "应该", "觉得", "感觉", "知道", "认为", "以为", "好像", "似乎", "大概",
        "估计", "大家", "别人", "人家", "我们", "你们", "他们", "她们", "它们", "咱们",
        "一个", "一下", "一些", "一样", "一起", "一点", "有点", "什么", "怎么", "哪里",
        "哪儿", "没有", "不是", "就是", "只是", "还是", "还有", "都是", "也是", "虽然",
        "尽管", "而且", "并且", "或者", "如果", "要是", "不过", "可是", "关于", "对于",
        "非常", "比较", "特别", "今天", "昨天", "明天", "最近", "现在", "以前", "之前",
        "以后", "之后", "喜欢", "习惯", "事情", "东西", "地方", "朋友", "群友", "群里",
        "听说",
    }
)
_BIGRAM_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_BIGRAM_ASCII_WORD_RE = re.compile(r"[a-z0-9]{3,}")
_EN_POLICY_WORD_RE = re.compile(r"[a-z]{3,}")

# Common non-entity category wrapper words excluded from padded-category 'never' stem matching (B-R13 P1-5).
_CATEGORY_WRAPPER_WORDS: frozenset[str] = frozenset(
    {
        "关于", "相关", "记录", "事件", "经历", "历史", "故事", "话题", "情况",
        "问题", "信息", "资料", "档案", "列表", "清单", "合集", "汇总", "日常",
        "笔记", "备忘", "事情", "之事", "的事", "偏好", "习惯", "爱好", "兴趣",
        "平时", "生活", "个人", "其他", "一般", "通用", "分类", "主题", "内容",
    }
)

# English stopwords excluded from English 'never' word-level recall (B-R13 P1-6).
_EN_POLICY_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "has", "have", "had",
        "was", "were", "are", "her", "his", "she", "him", "its", "our", "their",
        "you", "your", "about", "into", "onto", "over", "under", "been", "very",
        "just", "like", "really", "also", "still", "always", "never", "often",
        "some", "more", "most", "much", "many", "here", "there", "when", "where",
        "what", "which", "who", "whom", "whose", "does", "did", "will", "would",
        "could", "should", "can", "may", "might", "not", "but", "out", "off",
        "all", "any", "one", "two", "they", "them", "too", "own", "same", "than",
        "then", "now", "only", "even", "ever",
    }
) | frozenset(tokenizer._EN_STOPWORDS)


def _extract_english_content_words(
    raw_text: str,
    owner_names: set[str] | frozenset[str] | None = None,
) -> set[str]:
    """Extract lowercase ASCII content words ``[a-z]{3,}`` BEFORE ``normalize_for_span`` strips spaces.

    Only strips ``owner_names`` that appear at the leading prefix of ``raw_text`` with word boundary
    so mid-sentence words like ``"secretly"`` are never stripped by poisoned nicknames (B-R13 P1-6, R19 P1-1).
    """
    if not raw_text:
        return set()
    raw_clean = normalize.strip_invisible_and_nfkc(str(raw_text))
    if not raw_clean:
        return set()
    cleaned = raw_clean
    if owner_names:
        lead_clean = raw_clean.lstrip()
        raw_low = lead_clean.lower()
        prefix_matches: list[tuple[int, int]] = []
        for nm in owner_names:
            nm_clean = normalize.strip_invisible_and_nfkc(str(nm or "")).strip()
            if len(nm_clean) < 2:
                continue
            parts = [p for p in re.split(r"[\s._\-·•]+", nm_clean.lower()) if p]
            if not parts:
                continue
            trail = r"(?![a-z0-9])" if (parts[-1][-1].isascii() and parts[-1][-1].isalnum()) else ""
            pat = r"^[\s@#【\[（(「『\"'《]*" + r"[\s._\-·•]*".join(re.escape(p) for p in parts) + trail
            m = re.match(pat, raw_low)
            if m and m.end() < len(lead_clean):
                prefix_matches.append((len(nm_clean), m.end()))
        if prefix_matches:
            prefix_matches.sort(key=lambda x: (x[1], x[0]), reverse=True)
            rem_cand = lead_clean[prefix_matches[0][1] :].lstrip()
            if rem_cand:
                cleaned = rem_cand
    low = cleaned.lower()
    return {w for w in _EN_POLICY_WORD_RE.findall(low) if w not in _EN_POLICY_STOPWORDS}


def _english_word_recall_match(
    raw_haystack: str,
    other_en_words: set[str] | frozenset[str] | None,
) -> bool:
    """Return True when ``raw_haystack`` recalls enough English content words from an active ``'never'`` row.

    Requires word-boundary for 3-letter words and allows substring matching for ``len(w) >= 4`` so
    padded tokens like ``["coffee_secret", "latte_crush", "tea_emma", "cake_watson"]`` and
    morphological paraphrases like ``"secretly"`` are caught (B-R13 P1-6).
    """
    if not raw_haystack or not other_en_words or len(other_en_words) < 2:
        return False
    hay_low = normalize.strip_invisible_and_nfkc(str(raw_haystack)).lower()
    if not hay_low:
        return False
    matched_en = 0
    for w in other_en_words:
        if len(w) >= 4:
            if w in hay_low:
                matched_en += 1
        elif len(w) == 3:
            if re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", hay_low):
                matched_en += 1
    if matched_en >= 3:
        return True
    if matched_en >= 2 and (matched_en / len(other_en_words)) >= 0.50:
        return True
    return False


def _non_stopword_cjk_bigrams(s: str) -> set[str]:
    """Extract non-stopword 2-char CJK bigrams and >=3-char ASCII words from normalized span ``s`` (B-R12 P2-2/P2-4)."""
    if not s:
        return set()
    low = str(s).lower()
    out: set[str] = set()
    for run in _BIGRAM_CJK_RUN_RE.findall(low):
        n = len(run)
        for i in range(n - 1):
            bg = run[i : i + 2]
            if bg in _BIGRAM_STOP_WORDS:
                continue
            if bg[0] in _BIGRAM_STOP_CHARS or bg[1] in _BIGRAM_STOP_CHARS:
                continue
            out.add(bg)
    for tok in _BIGRAM_ASCII_WORD_RE.findall(low):
        if tok not in _EN_POLICY_STOPWORDS:
            out.add(tok)
    return out


def _bigram_recall_match(
    haystack: str,
    other_stripped: str,
    other_bigrams: set[str] | frozenset[str] | None = None,
) -> bool:
    """Return True if ``haystack`` covers enough character positions of ``other_stripped`` via
    distinct non-stopword bigrams/chunks to catch 2-chunk CJK padding, middle-chunk paraphrase
    omission, and long-``'never'`` split keywords (B-R12 P2-2/P2-4, B-R13 P1-6)."""
    if not haystack or not other_stripped:
        return False
    obgs = (
        other_bigrams
        if other_bigrams is not None
        else _non_stopword_cjk_bigrams(other_stripped)
    )
    if len(obgs) < 2:
        return False
    hay_low = str(haystack).lower()
    other_low = str(other_stripped).lower()
    if not other_low:
        return False
    matched_bgs: list[str] = []
    for bg in obgs:
        if bg.isascii() and len(bg) == 3:
            if re.search(rf"(?<![a-z0-9]){re.escape(bg)}(?![a-z0-9])", hay_low):
                matched_bgs.append(bg)
        elif bg in hay_low:
            matched_bgs.append(bg)
    if len(matched_bgs) < 2:
        return False

    positioned: list[tuple[int, int, str]] = []
    for bg in matched_bgs:
        pos0 = other_low.find(bg)
        if pos0 >= 0:
            positioned.append((-len(bg), pos0, bg))
    if len(positioned) < 2:
        return False
    positioned.sort()

    union_pos: set[int] = set()
    non_ov_pos: set[int] = set()
    non_ov_chunks = 0
    for _neg_len, first_p, bg in positioned:
        bg_len = len(bg)
        p = first_p
        best_non_ov = -1
        while p >= 0:
            rng = range(p, p + bg_len)
            union_pos.update(rng)
            if best_non_ov < 0 and not any(idx in non_ov_pos for idx in rng):
                best_non_ov = p
            p = other_low.find(bg, p + 1)
        if best_non_ov >= 0:
            non_ov_chunks += 1
            non_ov_pos.update(range(best_non_ov, best_non_ov + bg_len))

    # Character-position coverage: e.g. "暗恋"+"李雪" covers 4/6 = 66.7% >= 55% of "暗恋班花李雪"
    # (and 4/8 = 50.0% >= 50% when 2 completely disjoint non-stopword bigrams cover >=4 positions).
    if len(matched_bgs) >= 2 and len(union_pos) >= 4 and (len(union_pos) / len(other_low)) >= 0.55:
        return True
    if non_ov_chunks >= 2 and len(non_ov_pos) >= 4 and (len(union_pos) / len(other_low)) >= 0.50:
        return True
    if len(other_low) >= 10 and non_ov_chunks >= 3 and len(non_ov_pos) >= 6:
        return True
    return False


def _sensitive_bucket_mask(text: str) -> int:
    """Return bitmask of ``_SENSITIVE_POLICY_TOPIC_BUCKETS`` matched by ``text``."""
    nt = normalize.strip_invisible_and_nfkc(text)
    if not nt:
        return 0
    mask = 0
    for idx, pat in enumerate(_SENSITIVE_POLICY_TOPIC_BUCKETS):
        if pat.search(nt):
            mask |= 1 << idx
    return mask


def _matches_bucket_mask(text: str, required_mask: int) -> bool:
    """Fast targeted bucket check: runs 0 regexes when ``required_mask == 0``,
    or ONLY the specific bucket regex bit(s) set in ``required_mask``."""
    if not required_mask or not text:
        return False
    nt = normalize.strip_invisible_and_nfkc(text)
    if not nt:
        return False
    m = required_mask
    idx = 0
    while m:
        if (m & 1) and idx < len(_SENSITIVE_POLICY_TOPIC_BUCKETS):
            if _SENSITIVE_POLICY_TOPIC_BUCKETS[idx].search(nt):
                return True
        m >>= 1
        idx += 1
    return False


def _shares_sensitive_policy_topic(text_a: str, text_b: str) -> bool:
    """Return True if two texts fall into the same sensitive-topic bucket (B-R6 P1-5, B-R8 P1-4)."""
    na = normalize.strip_invisible_and_nfkc(text_a)
    nb = normalize.strip_invisible_and_nfkc(text_b)
    if not na or not nb:
        return False
    for pat in _SENSITIVE_POLICY_TOPIC_BUCKETS:
        if pat.search(na) and pat.search(nb):
            return True
    return False


def _split_policy_clauses(text: str) -> list[str]:
    """Return ``[text]`` plus deduplicated clauses split by punctuation and conjunctions (B-R10 P2-2)."""
    s = str(text or "").strip()
    if not s:
        return []
    out: list[str] = [s]
    norm_s = normalize.strip_invisible_and_nfkc(s)
    if norm_s and norm_s != s:
        out.append(norm_s)
    for part in firewall._TOMBSTONE_CLAUSE_SPLIT_RE.split(norm_s or s):
        ps = part.strip()
        if len(ps) >= 2 and ps not in out:
            out.append(ps)
    return out


def _extract_keyword_pieces(keywords: Any) -> list[str]:
    """Extract joined and individual keyword strings for active-'never' protection (B-R10 P3-1)."""
    if not keywords:
        return []
    items: list[str] = []
    if isinstance(keywords, (list, tuple, set)):
        items = [str(x).strip() for x in keywords if str(x).strip()]
    elif isinstance(keywords, str):
        s = keywords.strip()
        if s.startswith("[") and s.endswith("]"):
            parsed = db.json_loads_safe(s, None)
            if isinstance(parsed, list):
                items = [str(x).strip() for x in parsed if str(x).strip()]
            else:
                items = [s]
        elif s:
            items = [p.strip() for p in s.split() if p.strip()]
    if not items:
        return []
    pieces: list[str] = []
    joined = " ".join(items).strip()
    if joined:
        pieces.append(joined)
    for kw in items:
        if kw and firewall.normalize_for_span(kw) and kw not in pieces:
            pieces.append(kw)
        for cl in _split_policy_clauses(kw):
            if len(cl) >= 2 and cl not in pieces:
                pieces.append(cl)
    return pieces


def _entity_rows_match_for_policy(
    cand_fk: str,
    cand_text: str,
    other_fk: str,
    other_text: str,
    *,
    cand_norm_fk: str | None = None,
    other_norm_fk: str | None = None,
    cand_lineage: str = "",
    other_lineage: str = "",
    other_is_never: bool = False,
    cand_clauses: list[str] | tuple[str, ...] | None = None,
    cand_keywords: Any = None,
    cand_kw_pieces: list[str] | tuple[str, ...] | None = None,
    other_owner_names: set[str] | frozenset[str] | None = None,
    cand_category: str = "",
    allow_bucket_only: bool = False,
    allow_fact_key_only: bool = True,
    other_bigrams: set[str] | frozenset[str] | None = None,
    other_en_words: set[str] | frozenset[str] | None = None,
) -> bool:
    """Return True if two rows should propagate ``strictest_disclosure_policy`` / active ``'never'`` protection.

    Matches when:
      1. Both rows share the same non-empty ``root_lineage_id``; OR
      2. ``allow_fact_key_only`` and both rows share the same non-empty normalized ``fact_key``; OR
      3. Both rows have different non-empty ``fact_key``s but text similarity >= 0.70
         (>= 0.45 when comparing against an active ``'never'`` row); OR
      4. Either/both rows have empty ``fact_key`` and text matches or similarity >= 0.45
         (>= 0.35 when comparing against an active ``'never'`` row); OR
      5. ``other_is_never=True`` and full text, owner-name-stripped text/clauses, any
         ``_TOMBSTONE_CLAUSE_SPLIT_RE`` clause, verbatim normalized containment (len >= 4),
         character-position bigram recall, English word-level recall, sensitive-topic bucket
         (when ``allow_bucket_only``), non-generic ``category`` / category stems, or
         ``keywords`` matches the active ``'never'`` row (B-R10..B-R13).
    """
    c_lin = str(cand_lineage or "").strip()
    o_lin = str(other_lineage or "").strip()
    if c_lin and o_lin and c_lin == o_lin:
        return True
    n_cfk = (
        cand_norm_fk
        if cand_norm_fk is not None
        else (quality_gate.normalize_fact_key(cand_fk) if cand_fk else "")
    )
    n_ofk = (
        other_norm_fk
        if other_norm_fk is not None
        else (quality_gate.normalize_fact_key(other_fk) if other_fk else "")
    )
    if allow_fact_key_only and n_cfk and n_ofk and n_cfk == n_ofk:
        return True

    raw_onames: set[str] | None = set(other_owner_names) if other_owner_names else None
    other_span = firewall.normalize_for_span(other_text) if (other_is_never and other_text) else ""
    if other_is_never and raw_onames and other_span:
        other_bmask = _sensitive_bucket_mask(other_text)
        onames_set: set[str] | None = _filter_safe_owner_names(
            other_text, other_span, raw_onames, bucket_mask=other_bmask
        ) or None
    else:
        onames_set = raw_onames
    other_stripped = (
        firewall.normalize_for_span(firewall._strip_owner_names_only(other_text, onames_set))
        if (other_span and onames_set)
        else other_span
    )
    if other_span and onames_set and len(other_stripped) < 3 and len(other_span) >= 3:
        onames_set = None
        other_stripped = other_span
    eff_other_bigrams: set[str] | frozenset[str] | None = other_bigrams
    if other_is_never and other_stripped and eff_other_bigrams is None:
        eff_other_bigrams = _non_stopword_cjk_bigrams(other_stripped)
    eff_other_en_words: set[str] | frozenset[str] | None = other_en_words
    if other_is_never and other_text and eff_other_en_words is None:
        eff_other_en_words = _extract_english_content_words(other_text, onames_set)

    if cand_text and other_text:
        if allow_fact_key_only and n_cfk and n_ofk:
            sim_thresh = 0.45 if other_is_never else 0.70
        else:
            sim_thresh = 0.35 if other_is_never else 0.45
        if cand_text == other_text:
            return True
        if not (other_is_never and onames_set and other_stripped):
            if tokenizer.text_similarity(cand_text, other_text) >= sim_thresh:
                return True
        if other_is_never:
            pieces = cand_clauses if cand_clauses is not None else _split_policy_clauses(cand_text)
            segs = [cand_text] + [p for p in pieces if p and p != cand_text]
            for seg in segs:
                if seg == other_text or (
                    allow_bucket_only and _shares_sensitive_policy_topic(seg, other_text)
                ):
                    return True
                if seg is not cand_text and not (onames_set and other_stripped):
                    if tokenizer.text_similarity(seg, other_text) >= sim_thresh:
                        return True
                seg_span = firewall.normalize_for_span(seg)
                if seg is cand_text and len(other_span) >= 4 and other_span in seg_span:
                    return True
                seg_en_raw = firewall._strip_owner_names_only(seg, onames_set) if onames_set else seg
                seg_stripped = firewall.normalize_for_span(seg_en_raw) if onames_set else seg_span
                if seg_stripped and len(other_stripped) >= 2:
                    if tokenizer.text_similarity(seg_stripped, other_stripped) >= sim_thresh:
                        return True
                if len(other_stripped) >= 4 and seg_stripped and (
                    other_stripped in seg_stripped
                    or _bigram_recall_match(seg_stripped, other_stripped, eff_other_bigrams)
                ):
                    return True
                if eff_other_en_words and seg_en_raw and _english_word_recall_match(seg_en_raw, eff_other_en_words):
                    return True

    if other_is_never and other_text and cand_category:
        # B-R11 P1-5, B-R12 P1-6 & B-R13 P1-5: Guard against smuggling protected 'never' concepts
        # (including padded 2-char entity/topic stems like "关于李雪" / "暗恋史") through category.
        cat_s = str(cand_category or "").strip()
        if cat_s and cat_s.lower() not in _GENERIC_POLICY_CATEGORIES:
            other_stripped_low = other_stripped.lower()
            for cp in _split_policy_clauses(cat_s):
                if not cp or cp.lower() in _GENERIC_POLICY_CATEGORIES:
                    continue
                if cp == other_text or (
                    allow_bucket_only and _shares_sensitive_policy_topic(cp, other_text)
                ):
                    return True
                if not (onames_set and other_stripped):
                    if tokenizer.text_similarity(cp, other_text) >= 0.35:
                        return True
                cp_span = firewall.normalize_for_span(cp)
                if len(other_span) >= 4 and other_span in cp_span:
                    return True
                cp_en_raw = (
                    firewall._strip_owner_names_only(cp, onames_set)
                    if onames_set
                    else cp
                )
                cp_stripped = firewall.normalize_for_span(cp_en_raw) if onames_set else cp_span
                cp_low = cp_stripped.lower()
                if (
                    cp_stripped
                    and len(other_stripped) >= 2
                    and cp_low not in _GENERIC_POLICY_CATEGORIES
                    and cp_low not in _CATEGORY_WRAPPER_WORDS
                    and cp_low not in tokenizer.STOPWORDS
                ):
                    if len(other_stripped) >= 4 and (
                        other_stripped in cp_stripped
                        or tokenizer.text_similarity(cp_stripped, other_stripped) >= 0.35
                        or _bigram_recall_match(cp_stripped, other_stripped, eff_other_bigrams)
                    ):
                        return True
                    if len(cp_stripped) >= 2 and cp_stripped in other_stripped:
                        return True
                    # B-R13 P1-5: Check non-generic 2-char CJK bigrams & >=3-char ASCII words inside padded categories
                    for cbg in _non_stopword_cjk_bigrams(cp_stripped):
                        if (
                            cbg in _GENERIC_POLICY_CATEGORIES
                            or cbg in _CATEGORY_WRAPPER_WORDS
                            or cbg in _BIGRAM_STOP_WORDS
                            or cbg in tokenizer.STOPWORDS
                        ):
                            continue
                        if cbg.isascii():
                            if (eff_other_en_words and cbg in eff_other_en_words) or (
                                eff_other_bigrams and cbg in eff_other_bigrams
                            ):
                                return True
                        elif (eff_other_bigrams and cbg in eff_other_bigrams) or (
                            cbg in other_stripped_low
                        ):
                            return True
                if eff_other_en_words and cp_en_raw:
                    cat_en_low = normalize.strip_invisible_and_nfkc(cp_en_raw).lower()
                    for cw in _extract_english_content_words(cp_en_raw):
                        if cw in _GENERIC_POLICY_CATEGORIES or cw in _CATEGORY_WRAPPER_WORDS:
                            continue
                        if cw in eff_other_en_words:
                            return True
                    # B-R14 P2-2: Catch delimiterless padded English categories (e.g. aboutemma,
                    # emmahistory, crushnotes, secretnotes) via >=4-char substring matching.
                    for w in eff_other_en_words:
                        if (
                            len(w) >= 4
                            and w not in _GENERIC_POLICY_CATEGORIES
                            and w not in _CATEGORY_WRAPPER_WORDS
                            and (w in cat_en_low or w in cp_low)
                        ):
                            return True

    if other_is_never and other_text:
        kw_pieces = (
            list(cand_kw_pieces)
            if cand_kw_pieces is not None
            else (_extract_keyword_pieces(cand_keywords) if cand_keywords else [])
        )
        if kw_pieces:
            kp_stripped_items: list[str] = []
            kp_raw_clean_items: list[str] = []
            for kw_piece in kw_pieces:
                kp_clean = (
                    firewall._strip_owner_names_only(kw_piece, onames_set).strip()
                    if onames_set
                    else str(kw_piece or "").strip()
                )
                if not kp_clean:
                    continue
                kp_raw_clean_items.append(kp_clean)
                if kp_clean == other_text or (
                    allow_bucket_only and _shares_sensitive_policy_topic(kp_clean, other_text)
                ):
                    return True
                kp_span = firewall.normalize_for_span(kw_piece)
                if len(other_span) >= 4 and other_span in kp_span:
                    return True
                kp_stripped = firewall.normalize_for_span(kp_clean)
                if kp_stripped:
                    kp_stripped_items.append(kp_stripped)
                if len(other_stripped) >= 4 and kp_stripped:
                    if other_stripped in kp_stripped:
                        return True
                    if len(kp_stripped) >= 3 and tokenizer.text_similarity(kp_stripped, other_stripped) >= 0.35:
                        return True
                elif len(other_stripped) >= 2 and kp_stripped and kp_stripped == other_stripped:
                    return True
            # B-R12 P2-2 & B-R13 P1-6: Character-position bigram recall across joined keyword pieces
            if kp_stripped_items and len(other_stripped) >= 4:
                kw_haystack = "\x00".join(kp_stripped_items)
                if _bigram_recall_match(kw_haystack, other_stripped, eff_other_bigrams):
                    return True
            # B-R13 P1-6: English word-level recall across joined raw keyword pieces (before space stripping!)
            if kp_raw_clean_items and eff_other_en_words:
                if _english_word_recall_match(" ".join(kp_raw_clean_items), eff_other_en_words):
                    return True
            # B-R14 P1-4: Cross-field split exfiltration across cand_text + keywords (both CJK bigrams and English words)
            if cand_text:
                comb_en_raw_base = (
                    firewall._strip_owner_names_only(cand_text, onames_set)
                    if onames_set
                    else cand_text
                )
                comb_stripped_base = firewall.normalize_for_span(comb_en_raw_base)
                if comb_stripped_base and kp_stripped_items and len(other_stripped) >= 4:
                    comb_kw_hay = f"{comb_stripped_base}\x00" + "\x00".join(kp_stripped_items)
                    if _bigram_recall_match(comb_kw_hay, other_stripped, eff_other_bigrams):
                        return True
                    # R15 P2-3: Also test direct boundary concatenation (no \x00) to catch
                    # bigram-boundary CJK splits across text + keywords (e.g. '小明平时觉得暗' + ['恋着李雪'])
                    comb_direct_all = comb_stripped_base + "".join(kp_stripped_items)
                    if other_stripped in comb_direct_all or _bigram_recall_match(
                        comb_direct_all, other_stripped, eff_other_bigrams
                    ):
                        return True
                    comb_rev_all = "".join(kp_stripped_items) + comb_stripped_base
                    if other_stripped in comb_rev_all or _bigram_recall_match(
                        comb_rev_all, other_stripped, eff_other_bigrams
                    ):
                        return True
                    for kp_s in kp_stripped_items:
                        for pair_hay in (comb_stripped_base + kp_s, kp_s + comb_stripped_base):
                            if other_stripped in pair_hay or _bigram_recall_match(
                                pair_hay, other_stripped, eff_other_bigrams
                            ):
                                return True
                    # R16 P2-4: Also check clause-boundary joins with keywords (e.g. '小明同学平时觉得暗，提到李雪' + ['恋'])
                    cl_pieces = cand_clauses if cand_clauses is not None else _split_policy_clauses(cand_text)
                    if len(cl_pieces) > 1:
                        cl_stripped_list: list[str] = []
                        for _cp in cl_pieces:
                            if not _cp or _cp == cand_text:
                                continue
                            _cs = firewall.normalize_for_span(
                                firewall._strip_owner_names_only(_cp, onames_set) if onames_set else _cp
                            )
                            if _cs and _cs != comb_stripped_base and _cs not in cl_stripped_list:
                                cl_stripped_list.append(_cs)
                        if cl_stripped_list:
                            cl_kw_parts = [comb_stripped_base]
                            for _cs in cl_stripped_list:
                                for kp_s in kp_stripped_items:
                                    cl_kw_parts.append(_cs + kp_s)
                                    cl_kw_parts.append(kp_s + _cs)
                            cl_kw_hay = "\x00".join(cl_kw_parts)
                            if _bigram_recall_match(cl_kw_hay, other_stripped, eff_other_bigrams):
                                return True
                if comb_en_raw_base and kp_raw_clean_items and eff_other_en_words:
                    comb_en_hay = f"{comb_en_raw_base} " + " ".join(kp_raw_clean_items)
                    if _english_word_recall_match(comb_en_hay, eff_other_en_words):
                        return True
            # B-R11 P2-3: Padded split-keywords coverage check against other_stripped
            if len(other_stripped) >= 2:
                indiv_toks: set[str] = set()
                for kw_piece in kw_pieces:
                    for raw_tok in str(kw_piece or "").split():
                        t_span = firewall.normalize_for_span(raw_tok)
                        t_clean = (
                            firewall.normalize_for_span(
                                firewall._strip_owner_names_only(raw_tok, onames_set)
                            )
                            if onames_set
                            else t_span
                        )
                        if len(t_clean) >= 2 and t_clean in other_stripped:
                            indiv_toks.add(t_clean)
                if len(indiv_toks) >= 2:
                    covered_positions: set[int] = set()
                    distinct_contrib_toks = 0
                    for tok in sorted(indiv_toks, key=len, reverse=True):
                        pos = other_stripped.find(tok)
                        best_span_pos = -1
                        while pos >= 0:
                            span_range = range(pos, pos + len(tok))
                            if any(idx not in covered_positions for idx in span_range):
                                best_span_pos = pos
                                break
                            pos = other_stripped.find(tok, pos + 1)
                        if best_span_pos >= 0:
                            distinct_contrib_toks += 1
                            covered_positions.update(range(best_span_pos, best_span_pos + len(tok)))
                    if (
                        distinct_contrib_toks >= 2
                        and len(covered_positions) >= min(4, len(other_stripped))
                        and len(covered_positions) * 2 >= len(other_stripped)
                    ):
                        return True
    return False


_NEVER_CLAUSE_SPLIT_RE = firewall._TOMBSTONE_CLAUSE_SPLIT_RE
_SCRUB_CLAUSE_DELIM_RE = re.compile(r"([，,。！？!?\n\r；;]+)")


def _eff_bucket(allow_bucket_only: bool, norm_ouid: str, spec_ouid: str) -> bool:
    return bool(allow_bucket_only and ((not norm_ouid) or (not spec_ouid) or (spec_ouid == norm_ouid)))


def _batch_owner_names(
    conn: sqlite3.Connection,
    uids: Iterable[str],
) -> dict[str, frozenset[str]]:
    """Batch-load sanitized profile nicknames (len >= 2) for ``uids`` in chunked IN queries."""
    clean_uids = sorted({u for raw_u in uids for u in (normalize.sanitize_uid(raw_u),) if u})
    if not clean_uids:
        return {}
    pkeys: list[str] = []
    pk_to_uid: dict[str, str] = {}
    for u in clean_uids:
        for pk in (f"user_public:{u}", f"dm:{u}"):
            pkeys.append(pk)
            pk_to_uid[pk] = u
    acc: dict[str, set[str]] = {u: set() for u in clean_uids}
    try:
        for i in range(0, len(pkeys), 400):
            chunk = pkeys[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            for pr in conn.execute(
                f"SELECT profile_key, nicknames_json FROM profiles WHERE profile_key IN ({ph})",
                tuple(chunk),
            ).fetchall():
                u_pk = pk_to_uid.get(str(pr[0] or ""), "")
                if not u_pk:
                    continue
                nicks = db.json_loads_safe(pr[1], [])
                if isinstance(nicks, list):
                    for nk in nicks:
                        sn = normalize.strip_spoofed_role_tags(str(nk or "")).strip()
                        if len(sn) >= 2:
                            acc[u_pk].add(sn)
    except sqlite3.Error:
        pass
    return {u: frozenset(ns) for u, ns in acc.items() if ns}


def _build_relation_endpoint_labeler(
    conn: sqlite3.Connection,
    r_rows: Sequence[sqlite3.Row],
    preloaded_names: dict[str, frozenset[str]] | None = None,
) -> Callable[[str, str], str]:
    """Batch-preload user endpoint names for ``r_rows`` and return an ``(ep_type, ep_id) -> label`` fn."""
    base_names = dict(preloaded_names or {})
    rel_uids: set[str] = set()
    for rr in r_rows:
        for t_col, id_col in (("src_type", "src_id"), ("dst_type", "dst_id")):
            if str(rr[t_col] or "user").strip().lower() == "user":
                u = normalize.sanitize_uid(rr[id_col])
                if u and u not in base_names:
                    rel_uids.add(u)
    if rel_uids:
        base_names.update(_batch_owner_names(conn, rel_uids))

    def _ep_lbl(ep_type: str, ep_id: str) -> str:
        if str(ep_type or "user").strip().lower() != "user":
            return str(ep_id or "").strip()
        uid_c = normalize.sanitize_uid(ep_id)
        nset = base_names.get(uid_c) if uid_c else None
        return " ".join(sorted(nset, key=len, reverse=True)[:4]) if nset else ""

    return _ep_lbl


def _build_text_prefilter_tokens(
    bases: Iterable[str],
    extra_tokens: Iterable[str] = (),
) -> frozenset[str]:
    """Build a sound C-speed substring prefilter token set from normalized base spans."""
    toks: set[str] = set()
    for base in bases:
        if not base:
            continue
        b_low = str(base).lower()
        if len(b_low) >= 2:
            for i in range(len(b_low) - 1):
                toks.add(b_low[i : i + 2])
        else:
            toks.add(b_low)
        for st in tokenizer._similarity_token_set(b_low):
            if st:
                toks.add(st.lower())
    for tok in extra_tokens:
        if tok:
            toks.add(str(tok).lower())
    return frozenset(toks)


def _build_prefilter_tokens(
    span: str,
    stripped: str,
    en_words: frozenset[str],
    has_owner_names: bool,
) -> frozenset[str]:
    """Build a sound C-speed substring prefilter token set for a ``'never'`` spec (R16 P1-2)."""
    base = stripped if (has_owner_names and stripped) else span
    return _build_text_prefilter_tokens((base,) if base else (), en_words)


def _filter_safe_owner_names(
    text: str,
    span: str,
    owner_names: Iterable[str] | None,
    *,
    bucket_mask: int = 0,
) -> set[str]:
    """Filter ``owner_names`` to ONLY safe leading-prefix subject names for ``text``/``span`` (R16 P1-1, R17 P1-4, R19 P1-1).

    Requires prefix position (``r_span.startswith(nm_span)``, plus ASCII word boundary when raw ``text``
    differs from ``span``), ``len(nm_span) * 2 < len(r_span)``, ``len(r_span) - len(nm_span) >= 3``,
    non-sensitive bucket match, and cumulative stripped remainder ``>= 3`` chars.
    """
    if not owner_names:
        return set()
    r_span = str(span or "").strip()
    if not r_span or len(r_span) < 4:
        return set()
    raw_clean = normalize.strip_invisible_and_nfkc(str(text or "")).lstrip()
    raw_low = raw_clean.lower()
    check_raw_boundary = bool(raw_clean and raw_low != r_span.lower())
    safe_onames: set[str] = set()
    for nm in owner_names:
        nm_s = str(nm or "").strip()
        if not nm_s:
            continue
        nm_span = firewall.normalize_for_span(nm_s)
        if not nm_span or not r_span.startswith(nm_span):
            continue
        if (
            (len(nm_span) * 2 >= len(r_span))
            or ((len(r_span) - len(nm_span)) < 3)
            or (bucket_mask and _matches_bucket_mask(nm_s, bucket_mask))
        ):
            continue
        if check_raw_boundary and nm_span[-1].isascii() and nm_span[-1].isalnum():
            nm_clean = normalize.strip_invisible_and_nfkc(nm_s).strip().lower()
            parts = [p for p in re.split(r"[\s._\-·•]+", nm_clean) if p]
            if parts:
                pat = (
                    r"^[\s@#【\[（(「『\"'《]*"
                    + r"[\s._\-·•]*".join(re.escape(p) for p in parts)
                    + r"(?![a-z0-9])"
                )
                if not re.match(pat, raw_low):
                    continue
        safe_onames.add(nm_s)
    if safe_onames:
        rem = firewall.normalize_for_span(firewall._strip_owner_names_only(text, safe_onames))
        if len(rem) < 3:
            for nm in sorted(safe_onames, key=lambda x: len(firewall.normalize_for_span(x)), reverse=True):
                rem_one = firewall.normalize_for_span(firewall._strip_owner_names_only(text, {nm}))
                if len(rem_one) >= 3:
                    return {nm}
            return set()
    return safe_onames


def _build_never_spec_row(
    *,
    mem_id: str,
    owner_uid: str,
    fact_key: str,
    text: str,
    root_lineage_id: str = "",
    owner_names: frozenset[str] | set[str] | None = None,
) -> dict[str, Any] | None:
    r_txt = str(text or "").strip()
    if not r_txt:
        return None
    r_ouid = normalize.sanitize_uid(owner_uid)
    r_nfk = quality_gate.normalize_fact_key(str(fact_key or "").strip()) if fact_key else ""
    r_span = firewall.normalize_for_span(r_txt)
    bmask = _sensitive_bucket_mask(r_txt)
    # Safeguard: never let a secret-carrying nickname stored in profiles.nicknames_json strip the
    # secret payload itself out of r_stripped (R16 P1-1, R17 P1-4).
    safe_onames = _filter_safe_owner_names(r_txt, r_span, owner_names, bucket_mask=bmask)
    onames = frozenset(safe_onames) if safe_onames else None
    r_stripped = (
        firewall.normalize_for_span(firewall._strip_owner_names_only(r_txt, set(onames)))
        if onames
        else r_span
    )
    bgs = frozenset(_non_stopword_cjk_bigrams(r_stripped))
    enw = frozenset(_extract_english_content_words(r_txt, onames))
    oname_spans = (
        frozenset(
            sp for nm in onames for sp in (firewall.normalize_for_span(nm),) if len(sp) >= 2
        )
        if onames
        else frozenset()
    )
    return {
        "id": str(mem_id or ""),
        "owner_uid": r_ouid,
        "fact_key": r_nfk,
        "text": r_txt,
        "root_lineage_id": str(root_lineage_id or "").strip(),
        "span": r_span,
        "stripped": r_stripped,
        "bigrams": bgs,
        "en_words": enw,
        "owner_names": onames,
        "owner_name_spans": oname_spans,
        "prefilter_tokens": _build_prefilter_tokens(r_span, r_stripped, enw, bool(onames)),
        "bucket_mask": bmask,
    }


def _text_passes_never_spec_prefilter(
    raw_text: str,
    span_text: str,
    spec: dict[str, Any],
    *,
    allow_bucket: bool = False,
) -> bool:
    """Fast sound prefilter returning False only when ``raw_text`` CANNOT match ``spec`` (R16 P1-2)."""
    s_mask = int(spec.get("bucket_mask") or 0)
    if allow_bucket and s_mask and _matches_bucket_mask(raw_text, s_mask):
        return True
    pf_toks = spec.get("prefilter_tokens")
    if not pf_toks:
        return True
    if not span_text:
        return False
    for tok in pf_toks:
        if tok in span_text:
            return True
    # Edge case: owner name embedded inside a secret bigram (e.g. "暗小明恋" with owner_name="小明")
    oname_spans = spec.get("owner_name_spans")
    if oname_spans and any(on in span_text for on in oname_spans):
        onames = spec.get("owner_names")
        if onames:
            stripped_span = firewall.normalize_for_span(
                firewall._strip_owner_names_only(raw_text, set(onames))
            )
            if stripped_span and stripped_span != span_text:
                for tok in pf_toks:
                    if tok in stripped_span:
                        return True
    return False


def load_active_never_match_specs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Load all active ``disclosure_policy='never'`` rows with pre-stripped owner names ONCE per query (B-R11 P1-6)."""
    try:
        rows = conn.execute(
            "SELECT id, owner_uid, fact_key, text, root_lineage_id "
            "FROM memories "
            "WHERE status = 'active' AND COALESCE(disclosure_policy, 'normal') = 'never'"
        ).fetchall()
    except sqlite3.Error:
        try:
            rows = conn.execute(
                "SELECT id, owner_uid, fact_key, text, '' AS root_lineage_id "
                "FROM memories "
                "WHERE status = 'active' AND COALESCE(disclosure_policy, 'normal') = 'never'"
            ).fetchall()
        except sqlite3.Error:
            return []
    if not rows:
        return []

    owner_names_by_uid = _batch_owner_names(conn, (r["owner_uid"] for r in rows))
    specs: list[dict[str, Any]] = []
    for r in rows:
        r_ouid = normalize.sanitize_uid(r["owner_uid"])
        spec = _build_never_spec_row(
            mem_id=str(r["id"] or ""),
            owner_uid=r_ouid,
            fact_key=str(r["fact_key"] or ""),
            text=str(r["text"] or ""),
            root_lineage_id=str(r["root_lineage_id"] or ""),
            owner_names=owner_names_by_uid.get(r_ouid),
        )
        if spec is not None:
            specs.append(spec)
    return specs


def text_matches_active_never_specs(
    text: str,
    specs: Sequence[dict[str, Any]] | None,
    *,
    is_category: bool = False,
    allow_bucket_only: bool = False,
    owner_uid: str | None = None,
) -> bool:
    """Return True if ``text`` matches any preloaded active ``'never'`` spec (O(K), zero DB queries — B-R11..B-R13)."""
    if not text or not specs:
        return False
    cand_str = str(text or "").strip()
    if not cand_str:
        return False
    if is_category and cand_str.lower() in _GENERIC_POLICY_CATEGORIES:
        return False

    norm_ouid = normalize.sanitize_uid(owner_uid) if owner_uid else ""
    cand_span = firewall.normalize_for_span(cand_str)
    cand_clauses: list[str] | None = None

    for spec in specs:
        eff_bucket = _eff_bucket(allow_bucket_only, norm_ouid, str(spec.get("owner_uid") or ""))
        s_mask = int(spec.get("bucket_mask") or 0)
        if eff_bucket and s_mask and _matches_bucket_mask(cand_str, s_mask):
            return True
        s_span = str(spec.get("span") or "")
        if len(s_span) >= 4 and s_span in cand_span:
            return True
        if (not is_category) and (
            not _text_passes_never_spec_prefilter(cand_str, cand_span, spec, allow_bucket=eff_bucket)
        ):
            continue
        if (not is_category) and cand_clauses is None:
            cand_clauses = _split_policy_clauses(cand_str)
        if _entity_rows_match_for_policy(
            "",
            "" if is_category else cand_str,
            str(spec.get("fact_key") or ""),
            str(spec.get("text") or ""),
            cand_norm_fk="",
            other_norm_fk=str(spec.get("fact_key") or ""),
            other_is_never=True,
            cand_clauses=None if is_category else cand_clauses,
            other_owner_names=spec.get("owner_names"),
            cand_category=cand_str if is_category else "",
            allow_bucket_only=eff_bucket,
            allow_fact_key_only=eff_bucket,
            other_bigrams=spec.get("bigrams"),
            other_en_words=spec.get("en_words"),
        ):
            return True
    return False


def memory_row_matches_active_never_specs(
    *,
    mem_id: str = "",
    owner_uid: str = "",
    fact_key: str = "",
    text: str = "",
    category: str = "",
    keywords: Any = None,
    root_lineage_id: str = "",
    specs: Sequence[dict[str, Any]] | None = None,
) -> bool:
    """Return True if a retrieved ``memories`` row matches any preloaded active ``'never'`` spec (B-R13 P1-3)."""
    if not specs:
        return False
    mid = str(mem_id or "").strip()
    norm_ouid = normalize.sanitize_uid(owner_uid)
    c_nfk = quality_gate.normalize_fact_key(str(fact_key or "").strip()) if fact_key else ""
    c_txt = str(text or "").strip()
    c_cat = str(category or "").strip()
    c_lin = str(root_lineage_id or "").strip()
    if not (c_txt or c_cat or c_nfk or keywords or c_lin):
        return False
    if isinstance(keywords, str):
        if "\\u" in keywords or "\\U" in keywords:
            parsed_kw = db.json_loads_safe(keywords, None)
            kw_pf = (
                " ".join(str(x or "") for x in parsed_kw if x)
                if isinstance(parsed_kw, list)
                else keywords
            )
        else:
            kw_pf = keywords
    elif isinstance(keywords, (list, tuple, set)):
        kw_pf = " ".join(str(x or "") for x in keywords if x)
    else:
        kw_pf = ""
    pf_raw = f"{c_txt} {c_cat} {kw_pf}".strip()
    pf_span = firewall.normalize_for_span(pf_raw) if pf_raw else ""
    c_clauses: list[str] | None = None
    c_kw_pieces: list[str] | None = None
    for spec in specs:
        spec_id = str(spec.get("id") or "")
        if mid and spec_id and mid == spec_id:
            return True
        spec_ouid = str(spec.get("owner_uid") or "")
        same_or_shared = (not norm_ouid) or (not spec_ouid) or (spec_ouid == norm_ouid)
        spec_fk = str(spec.get("fact_key") or "")
        spec_lin = str(spec.get("root_lineage_id") or "")
        if c_lin and spec_lin and c_lin == spec_lin:
            return True
        if same_or_shared and c_nfk and spec_fk and c_nfk == spec_fk:
            return True
        if not _text_passes_never_spec_prefilter(pf_raw, pf_span, spec, allow_bucket=False):
            continue
        if c_clauses is None:
            c_clauses = _split_policy_clauses(c_txt) if c_txt else []
        if c_kw_pieces is None:
            c_kw_pieces = _extract_keyword_pieces(keywords) if keywords else []
        if _entity_rows_match_for_policy(
            c_nfk,
            c_txt,
            spec_fk,
            str(spec.get("text") or ""),
            cand_norm_fk=c_nfk,
            other_norm_fk=spec_fk,
            cand_lineage=c_lin,
            other_lineage=spec_lin,
            other_is_never=True,
            cand_clauses=c_clauses,
            cand_kw_pieces=c_kw_pieces or None,
            other_owner_names=spec.get("owner_names"),
            cand_category=c_cat,
            allow_bucket_only=False,
            allow_fact_key_only=same_or_shared,
            other_bigrams=spec.get("bigrams"),
            other_en_words=spec.get("en_words"),
        ):
            return True
    return False


def _scrub_clauses_by_matcher(
    text: str,
    matches_fn: Callable[[str], bool],
) -> tuple[str, bool]:
    """Scrub delimiter-separated clauses matching ``matches_fn`` while preserving clean clauses."""
    raw = str(text or "").strip()
    if not raw or not matches_fn(raw):
        return raw, False
    parts = _SCRUB_CLAUSE_DELIM_RE.split(raw)
    kept_pairs: list[tuple[str, str]] = []
    for idx in range(0, len(parts), 2):
        seg = parts[idx].strip()
        sep = parts[idx + 1] if idx + 1 < len(parts) else ""
        if seg and not matches_fn(seg):
            kept_pairs.append((seg, sep))
    if not kept_pairs:
        return "", True
    rebuilt_parts: list[str] = []
    for i, (seg, sep) in enumerate(kept_pairs):
        rebuilt_parts.append(seg)
        if i + 1 < len(kept_pairs):
            rebuilt_parts.append(sep if sep else "，")
    rebuilt = "".join(rebuilt_parts).strip()
    if rebuilt and matches_fn(rebuilt):
        return "", True
    return rebuilt, True


def scrub_text_for_never_specs(
    text: str,
    specs: Sequence[dict[str, Any]] | None,
    *,
    owner_uid: str | None = None,
    allow_bucket_only: bool = False,
) -> tuple[str, bool]:
    """Scrub clauses matching preloaded active ``'never'`` specs while preserving clean clauses (B-R12 P1-4)."""
    raw = str(text or "").strip()
    if not raw or not specs:
        return raw, False
    return _scrub_clauses_by_matcher(
        raw,
        lambda s: text_matches_active_never_specs(
            s, specs, owner_uid=owner_uid, allow_bucket_only=allow_bucket_only
        ),
    )


def _spec_without_owner_name(
    spec: dict[str, Any],
    exclude_owner_name: str,
) -> dict[str, Any]:
    """Return ``spec`` unchanged unless ``exclude_owner_name`` is in ``spec['owner_names']``,
    in which case return a shallow copy with that name removed and stripped/bigrams recomputed."""
    onames = spec.get("owner_names")
    if not onames:
        return spec
    remaining = _owner_names_without(onames, exclude_owner_name)
    if remaining is not None and len(remaining) == len(onames):
        return spec
    rebuilt = _build_never_spec_row(
        mem_id=str(spec.get("id") or ""),
        owner_uid=str(spec.get("owner_uid") or ""),
        fact_key=str(spec.get("fact_key") or ""),
        text=str(spec.get("text") or ""),
        root_lineage_id=str(spec.get("root_lineage_id") or ""),
        owner_names=remaining or None,
    )
    return rebuilt if rebuilt is not None else spec


def _field_participates_common(
    f_txt: str,
    target_span: str,
    *,
    target_bigrams: set[str] | frozenset[str],
    target_en_words: set[str] | frozenset[str],
    owner_names: set[str] | frozenset[str] | None = None,
    partner_text: str = "",
    require_target_bigrams_for_span: bool = False,
) -> bool:
    """Shared participation check: non-stopword CJK bigrams, span containment, EN words, or boundary bigram."""
    onames_set = set(owner_names) if owner_names else None
    f_clean = firewall._strip_owner_names_only(f_txt, onames_set) if onames_set else f_txt
    f_span = firewall.normalize_for_span(f_clean)
    if not f_span:
        return False
    if target_bigrams or not require_target_bigrams_for_span:
        if target_bigrams and (_non_stopword_cjk_bigrams(f_span) & target_bigrams):
            return True
        if (
            len(f_span) >= 2
            and f_span not in _BIGRAM_STOP_WORDS
            and f_span not in tokenizer.STOPWORDS
            and target_span
            and f_span in target_span
        ):
            return True
    if target_en_words and f_clean:
        if _extract_english_content_words(f_clean, owner_names) & target_en_words:
            return True
    if partner_text and (target_bigrams or target_span):
        p_clean = firewall._strip_owner_names_only(partner_text, onames_set) if onames_set else partner_text
        p_span = firewall.normalize_for_span(p_clean)
        if p_span:
            for b_pair in (f"{p_span[-1]}{f_span[0]}", f"{f_span[-1]}{p_span[0]}"):
                if (target_bigrams and b_pair in target_bigrams) or (
                    len(b_pair) >= 2
                    and target_span
                    and b_pair in target_span
                    and any(ch not in tokenizer.SINGLE_CHAR_STOPWORDS for ch in b_pair)
                ):
                    return True
    return False


def _field_participates_in_never_spec(
    field_text: str,
    spec: dict[str, Any],
    *,
    owner_uid: str | None = None,
    allow_bucket_only: bool = False,
    partner_text: str = "",
) -> bool:
    """Return True iff ``field_text`` concretely participates in ``spec``."""
    f_txt = str(field_text or "").strip()
    if not f_txt:
        return False
    if text_matches_active_never_specs(
        f_txt, (spec,), owner_uid=owner_uid, allow_bucket_only=allow_bucket_only
    ):
        return True
    norm_ouid = normalize.sanitize_uid(owner_uid) if owner_uid else ""
    eff_bucket = _eff_bucket(allow_bucket_only, norm_ouid, str(spec.get("owner_uid") or ""))
    s_mask = int(spec.get("bucket_mask") or 0)
    if eff_bucket and s_mask and (_sensitive_bucket_mask(f_txt) & s_mask):
        return True
    return _field_participates_common(
        f_txt,
        str(spec.get("stripped") or ""),
        target_bigrams=spec.get("bigrams") or frozenset(),
        target_en_words=spec.get("en_words") or frozenset(),
        owner_names=spec.get("owner_names"),
        partner_text=partner_text,
        require_target_bigrams_for_span=True,
    )


def _owner_names_without(
    owner_names: set[str] | frozenset[str] | None,
    exclude_name: str,
) -> set[str] | None:
    """Return a copy of ``owner_names`` excluding ``exclude_name`` (exact lower or normalized span)."""
    if not owner_names:
        return None
    excl = normalize.strip_invisible_and_nfkc(exclude_name).strip()
    if not excl:
        return set(owner_names)
    excl_low = excl.lower()
    excl_span = firewall.normalize_for_span(excl)
    rem = {
        n
        for n in owner_names
        if normalize.strip_invisible_and_nfkc(n).strip().lower() != excl_low
        and firewall.normalize_for_span(n) != excl_span
    }
    return rem or None


def _single_nick_violates_never_spec(
    nick: str,
    raw_spec: dict[str, Any],
    *,
    owner_uid: str | None = None,
    allow_bucket_only: bool = False,
) -> bool:
    """Return True if a single nickname ``nick`` carries content matching ``raw_spec`` (R16 P1-1)."""
    nk = str(nick or "").strip()
    if not nk or not raw_spec:
        return False
    if text_matches_active_never_specs(
        nk, (raw_spec,), owner_uid=owner_uid, allow_bucket_only=allow_bucket_only
    ):
        return True
    spec = _spec_without_owner_name(raw_spec, nk)
    if spec is raw_spec:
        return False
    norm_ouid = normalize.sanitize_uid(owner_uid) if owner_uid else ""
    spec_ouid = str(spec.get("owner_uid") or "")
    same_owner = bool(norm_ouid and spec_ouid and norm_ouid == spec_ouid)
    s_mask = int(spec.get("bucket_mask") or 0)
    hits_bucket = bool(allow_bucket_only and s_mask and _matches_bucket_mask(nk, s_mask))
    s_span = str(spec.get("span") or "")
    nk_span = firewall.normalize_for_span(nk)
    if (
        same_owner
        and (not hits_bucket)
        and nk_span
        and s_span.startswith(nk_span)
        and (len(s_span) - len(nk_span)) >= 2
        and (len(nk_span) * 2) <= len(s_span)
    ):
        return False
    return text_matches_active_never_specs(
        nk, (spec,), owner_uid=owner_uid, allow_bucket_only=allow_bucket_only
    )


def _pair_variants(f1: str, f2: str, sep: str = "\n") -> list[str]:
    out: list[str] = []
    for cv in (f"{f1}{sep}{f2}", f"{f1} {f2}", f"{f1}{f2}", f"{f2}{sep}{f1}", f"{f2} {f1}", f"{f2}{f1}"):
        if cv and cv not in out:
            out.append(cv)
    return out


def _two_fields_both_participate_common(
    f1: str,
    f2: str,
    *,
    sep: str,
    matches_fn: Callable[[str], bool],
    participates_fn: Callable[[str, str], bool],
    comb_variants: Sequence[str] | None = None,
) -> bool:
    variants = comb_variants if comb_variants is not None else _pair_variants(f1, f2, sep)
    if not any(matches_fn(cv) for cv in variants):
        return False
    m1 = matches_fn(f1)
    m2 = matches_fn(f2)
    if m1 == m2:
        return True
    return participates_fn(f2, f1) if m1 else participates_fn(f1, f2)


def two_fields_both_participate_in_never_specs(
    raw_f1: str,
    raw_f2: str,
    specs: Sequence[dict[str, Any]] | None,
    *,
    owner_uid: str | None = None,
    allow_bucket_only: bool = False,
    sep: str = "\n",
    exclude_owner_name: str = "",
) -> bool:
    """Check the ORIGINAL un-blanked pair ``(raw_f1, raw_f2)`` FIRST against every active ``'never'``
    spec and return True if BOTH fields participate in a combined match (R15 P1-1)."""
    f1 = str(raw_f1 or "").strip()
    f2 = str(raw_f2 or "").strip()
    if not f1 or not f2 or not specs:
        return False
    norm_ouid = normalize.sanitize_uid(owner_uid) if owner_uid else ""
    pf_raw = f"{f1}{f2} {f2}{f1}"
    pf_span = firewall.normalize_for_span(pf_raw)
    comb_variants: list[str] | None = None

    for raw_spec in specs:
        spec = _spec_without_owner_name(raw_spec, exclude_owner_name) if exclude_owner_name else raw_spec
        eff_bucket = _eff_bucket(allow_bucket_only, norm_ouid, str(spec.get("owner_uid") or ""))
        if not _text_passes_never_spec_prefilter(pf_raw, pf_span, spec, allow_bucket=eff_bucket):
            continue
        if comb_variants is None:
            comb_variants = _pair_variants(f1, f2, sep)
        one = (spec,)
        if _two_fields_both_participate_common(
            f1,
            f2,
            sep=sep,
            comb_variants=comb_variants,
            matches_fn=lambda s, _one=one: text_matches_active_never_specs(
                s, _one, owner_uid=owner_uid, allow_bucket_only=allow_bucket_only
            ),
            participates_fn=lambda fld, ptn, _sp=spec: _field_participates_in_never_spec(
                fld, _sp, owner_uid=owner_uid, allow_bucket_only=allow_bucket_only, partner_text=ptn
            ),
        ):
            return True
    return False


def _scrub_two_fields_common(
    f1: str,
    f2: str,
    *,
    both_fn: Callable[[str, str], bool],
    scrub_one_fn: Callable[[str], tuple[str, bool]],
) -> tuple[str, str, bool, bool]:
    if f1 and f2 and both_fn(f1, f2):
        return "", "", True, True
    new_f1, chg1 = scrub_one_fn(f1)
    new_f2, chg2 = scrub_one_fn(f2)
    if new_f1 and new_f2 and both_fn(new_f1, new_f2):
        return "", "", True, True
    return new_f1, new_f2, chg1, chg2


def scrub_two_fields_for_never_specs(
    raw_f1: str,
    raw_f2: str,
    specs: Sequence[dict[str, Any]] | None,
    *,
    owner_uid: str | None = None,
    allow_bucket_only: bool = False,
    sep: str = "\n",
) -> tuple[str, str, bool, bool]:
    """Combined-FIRST two-field ``'never'`` scrubber (R15 P1-1, R16 P1-2 fast prefilter)."""
    f1 = str(raw_f1 or "").strip()
    f2 = str(raw_f2 or "").strip()
    if not specs or (not f1 and not f2):
        return f1, f2, False, False
    norm_ouid = normalize.sanitize_uid(owner_uid) if owner_uid else ""
    pf_raw = f"{f1}{f2} {f2}{f1}" if (f1 and f2) else (f1 or f2)
    pf_span = firewall.normalize_for_span(pf_raw)
    cand_specs = [
        sp
        for sp in specs
        if _text_passes_never_spec_prefilter(
            pf_raw, pf_span, sp, allow_bucket=_eff_bucket(allow_bucket_only, norm_ouid, str(sp.get("owner_uid") or ""))
        )
    ]
    if not cand_specs:
        return f1, f2, False, False
    return _scrub_two_fields_common(
        f1,
        f2,
        both_fn=lambda a, b: two_fields_both_participate_in_never_specs(
            a, b, cand_specs, owner_uid=owner_uid, allow_bucket_only=allow_bucket_only, sep=sep
        ),
        scrub_one_fn=lambda s: scrub_text_for_never_specs(
            s, cand_specs, owner_uid=owner_uid, allow_bucket_only=allow_bucket_only
        ),
    )


def nick_and_field_violates_never_specs(
    nick: str,
    field_text: str,
    specs: Sequence[dict[str, Any]] | None,
    *,
    owner_uid: str | None = None,
    allow_bucket_only: bool = False,
) -> bool:
    """Return True if ``nick + field_text`` forms a split active-``'never'`` match without
    stripping ``nick`` as an owner name (R15 P2-4)."""
    nk = str(nick or "").strip()
    fld = str(field_text or "").strip()
    if not nk or not fld or not specs:
        return False
    norm_ouid = normalize.sanitize_uid(owner_uid) if owner_uid else ""
    pf_raw = f"{nk}{fld} {fld}{nk}"
    pf_span = firewall.normalize_for_span(pf_raw)
    comb_variants = (f"{nk} {fld}", f"{nk}{fld}", f"{fld} {nk}", f"{fld}{nk}")
    for raw_spec in specs:
        spec = _spec_without_owner_name(raw_spec, nk)
        eff_bucket = _eff_bucket(allow_bucket_only, norm_ouid, str(spec.get("owner_uid") or ""))
        if not _text_passes_never_spec_prefilter(pf_raw, pf_span, spec, allow_bucket=eff_bucket):
            continue
        one = (spec,)
        if text_matches_active_never_specs(
            fld, one, owner_uid=owner_uid, allow_bucket_only=allow_bucket_only
        ):
            continue
        if _single_nick_violates_never_spec(
            nk, raw_spec, owner_uid=owner_uid, allow_bucket_only=allow_bucket_only
        ):
            if _field_participates_in_never_spec(
                fld, spec, owner_uid=owner_uid, allow_bucket_only=allow_bucket_only, partner_text=nk
            ):
                return True
            continue
        if any(
            text_matches_active_never_specs(
                cv, one, owner_uid=owner_uid, allow_bucket_only=allow_bucket_only
            )
            for cv in comb_variants
        ):
            return True
    return False


_RESTRICTED_ALLERGY_EN_WORDS: tuple[str, ...] = ("allergy", "allergic", "allergies")
_RESTRICTED_ALLERGY_EN_BIGRAMS: frozenset[str] = frozenset(
    w[i : i + 2] for w in _RESTRICTED_ALLERGY_EN_WORDS for i in range(len(w) - 1)
)
_RESTRICTED_ALLERGY_EN_CHARS: frozenset[str] = frozenset("".join(_RESTRICTED_ALLERGY_EN_WORDS))
_MULTI_NICK_SUBSET_MAX: int = 16


def _nick_can_participate_in_restricted_disclosure(nick: str) -> bool:
    """Sound O(len(nick)) prefilter returning False only when ``nick`` CANNOT participate in
    forming ``过敏``, ``allergy``, ``allergic``, or ``allergies`` in any 1/2/3-way split (R19 P1-4)."""
    sp = firewall.normalize_for_span(nick)
    if not sp:
        return False
    if ("过" in sp) or ("敏" in sp):
        return True
    low = sp.lower()
    if len(low) == 1:
        return low in _RESTRICTED_ALLERGY_EN_CHARS
    if low[-1] == "a" or low[0] in ("y", "c", "s"):
        return True
    for i in range(len(low) - 1):
        if low[i : i + 2] in _RESTRICTED_ALLERGY_EN_BIGRAMS:
            return True
    return False


def find_restricted_disclosure_tainted_nicks(
    nicks: Sequence[str],
    *,
    max_subset: int = _MULTI_NICK_SUBSET_MAX,
) -> set[str]:
    """Identify all nicknames in ``nicks`` violating restricted disclosure alone, in any 2-nick
    or 3-nick subset (participant-prefiltered, cap ``<= max_subset``), or in the full join (R19 P1-4)."""
    clean: list[str] = [str(x or "").strip() for x in (nicks or ()) if str(x or "").strip()]
    if not clean:
        return set()
    tainted: set[str] = set()
    surv: list[str] = []
    for nk in clean:
        nk_span = firewall.normalize_for_span(nk)
        if (
            firewall.normalize_disclosure_policy("normal", text=nk, allow_never=True) == "never"
            or (
                nk_span
                and firewall.normalize_disclosure_policy("normal", text=nk_span, allow_never=True) == "never"
            )
        ):
            tainted.add(nk)
        elif (
            firewall.normalize_disclosure_policy("normal", text=nk) == "normal"
            and (
                not nk_span
                or firewall.normalize_disclosure_policy("normal", text=nk_span) == "normal"
            )
        ):
            surv.append(nk)
    if len(surv) < 2:
        return tainted
    rel = [nk for nk in surv if _nick_can_participate_in_restricted_disclosure(nk)]
    if 2 <= len(rel) <= max_subset:
        for na, nb in itertools.combinations(rel, 2):
            if na in tainted and nb in tainted:
                continue
            ra, rb = scrub_two_fields_for_restricted_disclosure(na, nb)
            if (not ra) and (not rb):
                tainted.add(na)
                tainted.add(nb)
        rem_rel = [nk for nk in rel if nk not in tainted]
        if 3 <= len(rem_rel) <= max_subset:
            for tri in itertools.combinations(rem_rel, 3):
                if any(nk in tainted for nk in tri):
                    continue
                if any(
                    firewall.normalize_disclosure_policy("normal", text="".join(perm)) != "normal"
                    for perm in itertools.permutations(tri)
                ):
                    tainted.update(tri)
    rem_all = [nk for nk in surv if nk not in tainted]
    if len(rem_all) >= 2:
        if any(
            firewall.normalize_disclosure_policy("normal", text=jv) != "normal"
            for jv in ("".join(rem_all), "".join(reversed(rem_all)))
        ):
            hit_any = False
            for pos_k, nk_k in enumerate(rem_all):
                wo = [rem_all[p] for p in range(len(rem_all)) if p != pos_k]
                if not any(
                    firewall.normalize_disclosure_policy("normal", text=wv) != "normal"
                    for wv in ("".join(wo), "".join(reversed(wo)))
                ):
                    tainted.add(nk_k)
                    hit_any = True
            if not hit_any:
                tainted.update(rem_all)
    return tainted


def _filter_relevant_nick_idxs(
    orig_nicks: Sequence[str],
    idxs: Sequence[int],
    target_spans: Sequence[str],
    *,
    target_en_words: Iterable[str] = (),
    bucket_mask: int = 0,
    allow_bucket: bool = False,
) -> list[int]:
    """Return subset of ``idxs`` sharing at least 1 CJK char, >=2-char ASCII substring
    (or 1-char / word-edge ASCII char), or sensitive bucket with target spans (R19 P1-4)."""
    t_cjk_chars: set[str] = set()
    t_ascii_bigrams: set[str] = set()
    t_ascii_chars: set[str] = set()
    t_en_edge_chars: set[str] = set()
    for ts in target_spans:
        if not ts:
            continue
        low = str(ts).lower()
        for ch in low:
            if "\u4e00" <= ch <= "\u9fff":
                t_cjk_chars.add(ch)
            elif ch.isascii() and ch.isalnum():
                t_ascii_chars.add(ch)
        for i in range(len(low) - 1):
            a, b = low[i], low[i + 1]
            if (a.isascii() and a.isalnum()) and (b.isascii() and b.isalnum()):
                t_ascii_bigrams.add(low[i : i + 2])
    for ew in target_en_words or ():
        ews = str(ew or "").strip().lower()
        if not ews:
            continue
        t_en_edge_chars.add(ews[0])
        t_en_edge_chars.add(ews[-1])
        t_ascii_chars.update(ews)
        for i in range(len(ews) - 1):
            t_ascii_bigrams.add(ews[i : i + 2])

    rel: list[int] = []
    for idx in idxs:
        nk = orig_nicks[idx]
        if allow_bucket and bucket_mask and _matches_bucket_mask(nk, bucket_mask):
            rel.append(idx)
            continue
        sp = firewall.normalize_for_span(nk)
        if not sp:
            continue
        matched = False
        if t_cjk_chars:
            for ch in sp:
                if ch in t_cjk_chars:
                    matched = True
                    break
        if (not matched) and (t_ascii_bigrams or t_ascii_chars):
            low = sp.lower()
            if len(low) == 1:
                if low in t_ascii_chars:
                    matched = True
            else:
                if t_en_edge_chars and (low[0] in t_en_edge_chars or low[-1] in t_en_edge_chars):
                    matched = True
                if (not matched) and t_ascii_bigrams:
                    for i in range(len(low) - 1):
                        if low[i : i + 2] in t_ascii_bigrams:
                            matched = True
                            break
        if matched:
            rel.append(idx)
    return rel


def _scrub_profile_row_common(
    orig_nicks: list[str],
    orig_r: str,
    orig_s: str,
    *,
    scrub_two_fields_fn: Callable[[str, str], tuple[str, str, bool, bool]],
    items: Sequence[Any],
    is_benign_prefix_fn: Callable[[str, Any], bool],
    make_ctx_fn: Callable[[Any, Sequence[str]], Any],
    single_nick_ctx_fn: Callable[[Any, str], Any],
    base_ctx_fn: Callable[[Any], Any],
    single_nick_violates_fn: Callable[[str, Any], bool],
    hit_fn: Callable[[str, Any], bool],
    participates_fn: Callable[[str, Any, str], bool],
    prefilter_fn: Callable[[str, Any, Any], bool],
    rel_idxs_fn: Callable[[Sequence[str], Sequence[int], Any], list[int]],
    check_nick_field_pair_fn: Callable[[str, str, Any, bool, bool, bool], tuple[bool, bool]],
    prefilter_step1: bool = False,
    step3b_requires_field_rel: bool = False,
) -> tuple[list[str], str, str, bool, bool, bool]:
    """Unified combined-FIRST 1-way, multi-nick, 2-way, and 3-way profile scrubber engine."""
    # 0. Combined-FIRST (relationship, summary)
    new_r, new_s, chg_r, chg_s = scrub_two_fields_fn(orig_r, orig_s)
    tainted_nick_idxs: set[int] = set()
    all_nick_idxs = list(range(len(orig_nicks)))

    # 1. Individual nicknames FIRST -> surviving_nicks
    for item in items:
        step1_idxs = rel_idxs_fn(orig_nicks, all_nick_idxs, item) if prefilter_step1 else all_nick_idxs
        for idx in step1_idxs:
            nk = orig_nicks[idx]
            if not single_nick_violates_fn(nk, item):
                continue
            tainted_nick_idxs.add(idx)
            ctx_nk = single_nick_ctx_fn(item, nk)
            if orig_r and new_r and (
                participates_fn(orig_r, ctx_nk, nk)
                or (orig_s and participates_fn(orig_r, ctx_nk, orig_s))
            ):
                new_r = ""
                chg_r = True
            if orig_s and new_s and (
                participates_fn(orig_s, ctx_nk, nk)
                or (orig_r and participates_fn(orig_s, ctx_nk, orig_r))
            ):
                new_s = ""
                chg_s = True

    surv_idxs = [i for i in all_nick_idxs if i not in tainted_nick_idxs]

    # 2. Multi-nickname combinations on surviving_nicks ONLY
    if len(surv_idxs) >= 2:
        cand_multi = [
            (item, rel_idxs)
            for item in items
            for rel_idxs in (rel_idxs_fn(orig_nicks, surv_idxs, item),)
            if len(rel_idxs) >= 2
        ]
        # 2a. 2-nick subsets
        for item, rel_idxs in cand_multi:
            cur_rel = [i for i in rel_idxs if i not in tainted_nick_idxs]
            if not (2 <= len(cur_rel) <= _MULTI_NICK_SUBSET_MAX):
                continue
            for i_a, i_b in itertools.combinations(cur_rel, 2):
                if i_a in tainted_nick_idxs and i_b in tainted_nick_idxs:
                    continue
                na, nb = orig_nicks[i_a], orig_nicks[i_b]
                ctx_sub = make_ctx_fn(item, (na, nb))
                if not prefilter_fn(f"{na}{nb} {nb}{na}", ctx_sub, item):
                    continue
                if any(hit_fn(pv, ctx_sub) for pv in (f"{na}{nb}", f"{na} {nb}", f"{nb}{na}", f"{nb} {na}")):
                    if not is_benign_prefix_fn(na, item):
                        tainted_nick_idxs.add(i_a)
                    if not is_benign_prefix_fn(nb, item):
                        tainted_nick_idxs.add(i_b)

        # 2b. 3-nick subsets on remaining surviving nicks
        for item, rel_idxs in cand_multi:
            rem_rel = [i for i in rel_idxs if i not in tainted_nick_idxs]
            if not (3 <= len(rem_rel) <= _MULTI_NICK_SUBSET_MAX):
                continue
            for triple in itertools.combinations(rem_rel, 3):
                if any(i in tainted_nick_idxs for i in triple):
                    continue
                nvals = tuple(orig_nicks[i] for i in triple)
                ctx_sub = make_ctx_fn(item, nvals)
                perms = tuple(itertools.permutations(nvals))
                if not prefilter_fn(" ".join("".join(p) for p in perms), ctx_sub, item):
                    continue
                tri_vars = list(dict.fromkeys(v for p in perms for v in ("".join(p), " ".join(p))))
                if any(hit_fn(tv, ctx_sub) for tv in tri_vars):
                    for idx_m, nv_m in zip(triple, nvals):
                        if not is_benign_prefix_fn(nv_m, item):
                            tainted_nick_idxs.add(idx_m)

        # 2c. Full remaining group ONLY for 4+ way splits
        for item, rel_idxs in cand_multi:
            rem_rel_4 = [i for i in rel_idxs if i not in tainted_nick_idxs]
            rem_idxs_grp = [i for i in surv_idxs if i not in tainted_nick_idxs]
            if len(rem_rel_4) < 4 or len(rem_idxs_grp) < 4:
                continue
            rem_vals = [orig_nicks[i] for i in rem_idxs_grp]
            ctx_grp = make_ctx_fn(item, rem_vals)
            grp_vars = (
                "".join(rem_vals),
                "".join(reversed(rem_vals)),
                " ".join(rem_vals),
                " ".join(reversed(rem_vals)),
            )
            if not any(hit_fn(gv, ctx_grp) for gv in grp_vars):
                continue
            hit_any = False
            for pos_k, idx_k in enumerate(rem_idxs_grp):
                nv_k = orig_nicks[idx_k]
                if is_benign_prefix_fn(nv_k, item):
                    continue
                without_k = [orig_nicks[j] for p, j in enumerate(rem_idxs_grp) if p != pos_k]
                wo_vars = (
                    "".join(without_k),
                    "".join(reversed(without_k)),
                    " ".join(without_k),
                    " ".join(reversed(without_k)),
                )
                still_hit = bool(without_k) and any(hit_fn(wv, ctx_grp) for wv in wo_vars)
                if (not still_hit) or participates_fn(nv_k, ctx_grp, "".join(without_k)):
                    tainted_nick_idxs.add(idx_k)
                    hit_any = True
            if not hit_any:
                for idx_k in rem_idxs_grp:
                    if not is_benign_prefix_fn(orig_nicks[idx_k], item):
                        tainted_nick_idxs.add(idx_k)

    # 3. 2-way (nick + summary, nick + rel) and 3-way (nick + rel + summary)
    rem_idxs = [i for i in surv_idxs if i not in tainted_nick_idxs]
    rs_alone_cache: dict[int, bool] = {}
    field_rel_cache: dict[int, tuple[bool, bool]] = {}
    if rem_idxs and (orig_r or orig_s):
        rs_base_vars = tuple(
            v
            for v in (orig_r, orig_s, f"{orig_r} {orig_s}", f"{orig_r}{orig_s}", f"{orig_s}{orig_r}")
            if v
        )
        for item_pos, item in enumerate(items):
            s_rel = bool(orig_s and rel_idxs_fn((orig_s,), (0,), item))
            r_rel = bool(orig_r and rel_idxs_fn((orig_r,), (0,), item))
            field_rel_cache[item_pos] = (r_rel, s_rel)
            nk_rel = set(rel_idxs_fn(orig_nicks, rem_idxs, item))
            has_non_benign_nk = any(not is_benign_prefix_fn(orig_nicks[i], item) for i in nk_rel)
            if not (s_rel or r_rel or has_non_benign_nk):
                continue
            bctx = base_ctx_fn(item)
            s_alone_base = bool(s_rel and hit_fn(orig_s, bctx))
            r_alone_base = bool(r_rel and hit_fn(orig_r, bctx))
            rs_alone_base: bool | None = None
            for idx in rem_idxs:
                nk = orig_nicks[idx]
                is_benign = is_benign_prefix_fn(nk, item)
                nk_is_rel = idx in nk_rel
                if (not s_rel) and (not r_rel) and (is_benign or not nk_is_rel):
                    continue
                if orig_s and (s_rel or (nk_is_rel and not is_benign)):
                    taint_nk, blank_s = check_nick_field_pair_fn(nk, orig_s, item, is_benign, s_rel, s_alone_base)
                    if taint_nk:
                        tainted_nick_idxs.add(idx)
                    if blank_s and new_s:
                        new_s = ""
                        chg_s = True
                if orig_r and (r_rel or (nk_is_rel and not is_benign)):
                    taint_nk, blank_r = check_nick_field_pair_fn(nk, orig_r, item, is_benign, r_rel, r_alone_base)
                    if taint_nk:
                        tainted_nick_idxs.add(idx)
                    if blank_r and new_r:
                        new_r = ""
                        chg_r = True
                if orig_r and orig_s and (r_rel or s_rel or (nk_is_rel and not is_benign)):
                    if rs_alone_base is None:
                        rs_alone_base = bool(
                            (r_rel or s_rel) and any(hit_fn(rv, bctx) for rv in rs_base_vars)
                        )
                        rs_alone_cache[item_pos] = rs_alone_base
                    if rs_alone_base:
                        if (not is_benign) and (
                            participates_fn(nk, bctx, orig_r) or participates_fn(nk, bctx, orig_s)
                        ):
                            tainted_nick_idxs.add(idx)
                        continue
                    ctx_tri = make_ctx_fn(item, (nk,))
                    tri_pf_raw = (
                        f"{nk}{orig_r}{orig_s} {nk}{orig_s}{orig_r} "
                        f"{orig_r}{nk}{orig_s} {orig_r}{orig_s}{nk} "
                        f"{orig_s}{orig_r}{nk} {orig_s}{nk}{orig_r}"
                    )
                    if not prefilter_fn(tri_pf_raw, ctx_tri, item):
                        continue
                    tri_variants = (
                        f"{nk}{orig_r}{orig_s}",
                        f"{nk} {orig_r} {orig_s}",
                        f"{nk}{orig_s}{orig_r}",
                        f"{orig_r}{nk}{orig_s}",
                        f"{orig_r}{orig_s}{nk}",
                        f"{orig_s}{orig_r}{nk}",
                        f"{orig_s}{nk}{orig_r}",
                    )
                    if any(hit_fn(tv, ctx_tri) for tv in tri_variants):
                        if not is_benign:
                            tainted_nick_idxs.add(idx)
                        ns_alone = any(
                            hit_fn(pv, ctx_tri)
                            for pv in (f"{nk} {orig_s}", f"{nk}{orig_s}", f"{orig_s} {nk}", f"{orig_s}{nk}")
                        )
                        if (
                            (not ns_alone)
                            or participates_fn(orig_r, ctx_tri, nk)
                            or participates_fn(orig_r, ctx_tri, orig_s)
                        ):
                            if new_r:
                                new_r = ""
                                chg_r = True
                        nr_alone = any(
                            hit_fn(pv, ctx_tri)
                            for pv in (f"{nk} {orig_r}", f"{nk}{orig_r}", f"{orig_r} {nk}", f"{orig_r}{nk}")
                        )
                        if (
                            (not nr_alone)
                            or participates_fn(orig_s, ctx_tri, nk)
                            or participates_fn(orig_s, ctx_tri, orig_r)
                        ):
                            if new_s:
                                new_s = ""
                                chg_s = True

    # 3b. Multi-nick + (orig_r / orig_s) split
    rem_idxs = [i for i in surv_idxs if i not in tainted_nick_idxs]
    if len(rem_idxs) >= 2 and (orig_r or orig_s):
        rem_vals = [orig_nicks[i] for i in rem_idxs]
        nk_fwd = "".join(rem_vals)
        nk_rev = "".join(reversed(rem_vals))
        fld_comb = f"{orig_r}{orig_s}" if (orig_r and orig_s) else (orig_s or orig_r)
        rs_base_vars = tuple(
            v
            for v in (orig_r, orig_s, f"{orig_r} {orig_s}", f"{orig_r}{orig_s}", f"{orig_s}{orig_r}")
            if v
        )
        mf_vars = (
            f"{nk_fwd}{fld_comb}",
            f"{fld_comb}{nk_fwd}",
            f"{nk_rev}{fld_comb}",
            f"{fld_comb}{nk_rev}",
            f"{nk_fwd} {fld_comb}",
            f"{nk_rev} {fld_comb}",
        )
        pf_mf = f"{nk_fwd}{fld_comb} {fld_comb}{nk_fwd} {nk_rev}{fld_comb} {fld_comb}{nk_rev}"
        for item_pos, item in enumerate(items):
            if step3b_requires_field_rel:
                r_rel_i, s_rel_i = field_rel_cache.get(
                    item_pos,
                    (
                        bool(orig_r and rel_idxs_fn((orig_r,), (0,), item)),
                        bool(orig_s and rel_idxs_fn((orig_s,), (0,), item)),
                    ),
                )
                if not (r_rel_i or s_rel_i):
                    continue
            ctx_grp = make_ctx_fn(item, rem_vals)
            if not prefilter_fn(pf_mf, ctx_grp, item):
                continue
            rs_alone = rs_alone_cache.get(item_pos)
            if rs_alone is None:
                bctx = base_ctx_fn(item)
                rs_alone = any(hit_fn(rv, bctx) for rv in rs_base_vars)
            if rs_alone or not any(hit_fn(mv, ctx_grp) for mv in mf_vars):
                continue
            hit_nk = False
            for pos_k, idx_k in enumerate(rem_idxs):
                nv_k = orig_nicks[idx_k]
                if is_benign_prefix_fn(nv_k, item):
                    continue
                wo_vals = [orig_nicks[j] for p, j in enumerate(rem_idxs) if p != pos_k]
                wo_f = "".join(wo_vals)
                wo_r = "".join(reversed(wo_vals))
                if not any(
                    hit_fn(wv, ctx_grp)
                    for wv in (f"{wo_f}{fld_comb}", f"{fld_comb}{wo_f}", f"{wo_r}{fld_comb}", f"{fld_comb}{wo_r}")
                ):
                    tainted_nick_idxs.add(idx_k)
                    hit_nk = True
            if not hit_nk:
                for idx_k in rem_idxs:
                    if not is_benign_prefix_fn(orig_nicks[idx_k], item):
                        tainted_nick_idxs.add(idx_k)
            if orig_r and new_r and (
                (not orig_s)
                or participates_fn(orig_r, ctx_grp, nk_fwd)
                or participates_fn(orig_r, ctx_grp, orig_s)
            ):
                new_r = ""
                chg_r = True
            if orig_s and new_s and (
                (not orig_r)
                or participates_fn(orig_s, ctx_grp, nk_fwd)
                or participates_fn(orig_s, ctx_grp, orig_r)
            ):
                new_s = ""
                chg_s = True

    new_nicks = [nk for idx, nk in enumerate(orig_nicks) if idx not in tainted_nick_idxs]
    return new_nicks, new_r, new_s, len(new_nicks) != len(orig_nicks), chg_r, chg_s


def _normalize_profile_scrub_inputs(
    raw_nicks: Sequence[Any] | None,
    raw_rel: str,
    raw_sum: str,
) -> tuple[list[str], str, str]:
    orig_nicks = (
        [nk_s for nk_raw in raw_nicks for nk_s in (str(nk_raw or "").strip(),) if nk_s]
        if isinstance(raw_nicks, (list, tuple))
        else []
    )
    return orig_nicks, str(raw_rel or "").strip(), str(raw_sum or "").strip()


def scrub_profile_row_for_never_specs(
    raw_nicks: Sequence[Any] | None,
    raw_rel: str,
    raw_sum: str,
    specs: Sequence[dict[str, Any]] | None,
    *,
    owner_uid: str | None = None,
    allow_bucket_only: bool = False,
) -> tuple[list[str], str, str, bool, bool, bool]:
    """Combined-FIRST 1-way, multi-nick, 2-way, and 3-way ``(nicknames, relationship, summary)``
    ``'never'`` scrubber for profile rows (R16 P1-1/P2-1, R17 P1-5/P3-1)."""
    orig_nicks, orig_r, orig_s = _normalize_profile_scrub_inputs(raw_nicks, raw_rel, raw_sum)
    if not specs or (not orig_nicks and not orig_r and not orig_s):
        return orig_nicks, orig_r, orig_s, False, False, False

    norm_ouid = normalize.sanitize_uid(owner_uid) if owner_uid else ""

    def _is_benign_never_prefix(nk: str, raw_spec: dict[str, Any]) -> bool:
        spec_ouid = str(raw_spec.get("owner_uid") or "")
        if not (norm_ouid and spec_ouid and norm_ouid == spec_ouid):
            return False
        s_mask = int(raw_spec.get("bucket_mask") or 0)
        if allow_bucket_only and s_mask and _matches_bucket_mask(nk, s_mask):
            return False
        s_span = str(raw_spec.get("span") or "")
        nk_span = firewall.normalize_for_span(nk)
        return bool(
            nk_span
            and s_span
            and s_span.startswith(nk_span)
            and (len(nk_span) * 2) < len(s_span)
            and (len(s_span) - len(nk_span)) >= 3
        )

    def _spec_for_nick_group(raw_spec: dict[str, Any], nicks_grp: Sequence[str]) -> dict[str, Any]:
        cur = raw_spec
        add_benign: set[str] = set()
        for nv in nicks_grp:
            if _is_benign_never_prefix(nv, raw_spec):
                add_benign.add(nv)
            else:
                cur = _spec_without_owner_name(cur, nv)
        if add_benign:
            cur_on = set(cur.get("owner_names") or ())
            if not add_benign.issubset(cur_on):
                rebuilt = _build_never_spec_row(
                    mem_id=str(cur.get("id") or ""),
                    owner_uid=str(cur.get("owner_uid") or ""),
                    fact_key=str(cur.get("fact_key") or ""),
                    text=str(cur.get("text") or ""),
                    root_lineage_id=str(cur.get("root_lineage_id") or ""),
                    owner_names=cur_on | add_benign,
                )
                if rebuilt is not None:
                    cur = rebuilt
        return cur

    def _check_pair(
        nk: str, fld: str, raw_spec: dict[str, Any], _is_benign: bool, _fld_rel: bool, _fld_alone: bool
    ) -> tuple[bool, bool]:
        hit = nick_and_field_violates_never_specs(
            nk, fld, (raw_spec,), owner_uid=owner_uid, allow_bucket_only=allow_bucket_only
        )
        return (True, True) if hit else (False, False)

    return _scrub_profile_row_common(
        orig_nicks,
        orig_r,
        orig_s,
        scrub_two_fields_fn=lambda r, s: scrub_two_fields_for_never_specs(
            r, s, specs, owner_uid=owner_uid, allow_bucket_only=allow_bucket_only, sep=" "
        ),
        items=specs,
        is_benign_prefix_fn=_is_benign_never_prefix,
        make_ctx_fn=_spec_for_nick_group,
        single_nick_ctx_fn=_spec_without_owner_name,
        base_ctx_fn=lambda raw_spec: raw_spec,
        single_nick_violates_fn=lambda nk, sp: _single_nick_violates_never_spec(
            nk, sp, owner_uid=owner_uid, allow_bucket_only=allow_bucket_only
        ),
        hit_fn=lambda txt, sp: text_matches_active_never_specs(
            txt, (sp,), owner_uid=owner_uid, allow_bucket_only=allow_bucket_only
        ),
        participates_fn=lambda fld, sp, ptn: _field_participates_in_never_spec(
            fld, sp, owner_uid=owner_uid, allow_bucket_only=allow_bucket_only, partner_text=ptn
        ),
        prefilter_fn=lambda raw_t, sp, _item: _text_passes_never_spec_prefilter(
            raw_t,
            firewall.normalize_for_span(raw_t),
            sp,
            allow_bucket=_eff_bucket(allow_bucket_only, norm_ouid, str(sp.get("owner_uid") or "")),
        ),
        rel_idxs_fn=lambda texts, idxs, sp: _filter_relevant_nick_idxs(
            texts,
            idxs,
            (str(sp.get("span") or ""), str(sp.get("stripped") or "")),
            target_en_words=sp.get("en_words") or (),
            bucket_mask=int(sp.get("bucket_mask") or 0),
            allow_bucket=_eff_bucket(allow_bucket_only, norm_ouid, str(sp.get("owner_uid") or "")),
        ),
        check_nick_field_pair_fn=_check_pair,
    )


def scrub_profile_row_for_tombstone(
    raw_nicks: Sequence[Any] | None,
    raw_rel: str,
    raw_sum: str,
    *,
    t_fk: str,
    t_norm: str,
    owner_names: set[str] | frozenset[str] | None = None,
) -> tuple[list[str], str, str, bool, bool, bool]:
    """Combined-FIRST 1-way, multi-nick, 2-way, and 3-way ``(nicknames, relationship, summary)``
    tombstone scrubber for profile rows (R16 P1-1/P2-1, R17 P1-1/P1-3/P1-5/P3-1)."""
    orig_nicks, orig_r, orig_s = _normalize_profile_scrub_inputs(raw_nicks, raw_rel, raw_sum)
    if (not t_norm and not t_fk) or (not orig_nicks and not orig_r and not orig_s):
        return orig_nicks, orig_r, orig_s, False, False, False

    raw_onames = set(owner_names) if owner_names else None
    onames_opt: set[str] | None = (
        _filter_safe_owner_names(t_norm, t_norm, raw_onames) or None
        if (raw_onames and t_norm)
        else raw_onames
    )
    t_rel_all_idxs: list[int] = (
        _filter_relevant_nick_idxs(orig_nicks, list(range(len(orig_nicks))), (t_norm,))
        if (t_norm and orig_nicks)
        else list(range(len(orig_nicks)))
    )
    if t_norm:
        pf_parts = [p for p in (*orig_nicks, orig_r, orig_s) if p]
        pf_chunks = ["".join(pf_parts), "".join(reversed(pf_parts))]
        if 2 <= len(t_rel_all_idxs) <= _MULTI_NICK_SUBSET_MAX:
            pf_chunks.extend(
                f"{orig_nicks[a_i]}{orig_nicks[b_i]}"
                for a_i in t_rel_all_idxs
                for b_i in t_rel_all_idxs
                if a_i != b_i
            )
        if orig_nicks and orig_r and orig_s:
            pf_chunks.extend(
                f"{nk}{orig_r}{orig_s} {nk}{orig_s}{orig_r} {orig_r}{nk}{orig_s} {orig_s}{nk}{orig_r}"
                for nk in orig_nicks
            )
        elif orig_nicks and (orig_r or orig_s):
            fld_one = orig_r or orig_s
            pf_chunks.extend(f"{nk}{fld_one} {fld_one}{nk}" for nk in orig_nicks)
        if not _text_passes_tombstone_prefilter(" ".join(pf_chunks), t_norm, onames_opt):
            return orig_nicks, orig_r, orig_s, False, False, False

    def _hit_tomb(txt: str, on_opt: set[str] | None) -> bool:
        s_t = str(txt or "").strip()
        return bool(
            s_t
            and firewall._tombstone_matches_candidate(
                s_t, firewall.normalize_for_span(s_t), "", t_fk, t_norm, owner_names=on_opt
            )
        )

    def _is_benign_tomb_prefix(nk: str, _item: Any = None) -> bool:
        nk_span = firewall.normalize_for_span(nk)
        if not (
            nk_span
            and t_norm
            and t_norm.startswith(nk_span)
            and (len(nk_span) * 2) < len(t_norm)
            and (len(t_norm) - len(nk_span)) >= 3
        ):
            return False
        return bool(onames_opt and _owner_names_without(onames_opt, nk) != onames_opt)

    def _onames_for_nick_group(_item: Any, nicks_grp: Sequence[str]) -> set[str] | None:
        cur = set(onames_opt) if onames_opt else None
        for nv in nicks_grp:
            if not _is_benign_tomb_prefix(nv):
                cur = _owner_names_without(cur, nv)
        return cur

    def _check_tomb_pair(
        nk: str, fld: str, _item: Any, is_benign: bool, fld_rel: bool, fld_alone_base: bool
    ) -> tuple[bool, bool]:
        on_no_nk = _onames_for_nick_group(None, (nk,))
        fld_alone = fld_alone_base or (fld_rel and _hit_tomb(fld, on_no_nk))
        if (not fld_alone) and (
            (not t_norm) or _text_passes_tombstone_prefilter(f"{nk}{fld} {fld}{nk}", t_norm, on_no_nk)
        ) and any(_hit_tomb(cv, on_no_nk) for cv in (f"{nk} {fld}", f"{nk}{fld}", f"{fld} {nk}", f"{fld}{nk}")):
            return (not is_benign, True)
        if fld_alone and (not is_benign) and _two_fields_both_participate_in_tombstone(
            nk, fld, t_fk=t_fk, t_norm=t_norm, owner_names=on_no_nk, sep=" "
        ):
            return (True, True)
        return (False, False)

    return _scrub_profile_row_common(
        orig_nicks,
        orig_r,
        orig_s,
        scrub_two_fields_fn=lambda r, s: _scrub_two_fields_for_tombstone(
            r, s, t_fk=t_fk, t_norm=t_norm, owner_names=onames_opt, sep=" "
        ),
        items=(None,),
        is_benign_prefix_fn=_is_benign_tomb_prefix,
        make_ctx_fn=_onames_for_nick_group,
        single_nick_ctx_fn=lambda _it, nk: _onames_for_nick_group(None, (nk,)),
        base_ctx_fn=lambda _it: onames_opt,
        single_nick_violates_fn=lambda nk, _it: (
            (not _is_benign_tomb_prefix(nk)) and _hit_tomb(nk, _onames_for_nick_group(None, (nk,)))
        ),
        hit_fn=_hit_tomb,
        participates_fn=lambda fld, on_opt, ptn: _field_participates_in_tombstone(
            fld, t_norm, owner_names=on_opt, partner_text=ptn
        ),
        prefilter_fn=lambda raw_t, on_opt, _it: (
            (not t_norm) or _text_passes_tombstone_prefilter(raw_t, t_norm, on_opt)
        ),
        rel_idxs_fn=lambda texts, idxs, _it: (
            _filter_relevant_nick_idxs(texts, idxs, (t_norm,)) if t_norm else list(idxs)
        ),
        check_nick_field_pair_fn=_check_tomb_pair,
        prefilter_step1=True,
        step3b_requires_field_rel=True,
    )


def scrub_two_fields_for_restricted_disclosure(raw_f1: str, raw_f2: str) -> tuple[str, str]:
    """Combined-FIRST two-field restricted-disclosure (allergy) scrubber (R15 P1-1, P2-4)."""
    f1 = str(raw_f1 or "").strip()
    f2 = str(raw_f2 or "").strip()
    if not f1 and not f2:
        return "", ""
    m1 = bool(f1 and firewall.normalize_disclosure_policy("normal", text=f1) != "normal")
    m2 = bool(f2 and firewall.normalize_disclosure_policy("normal", text=f2) != "normal")
    if f1 and f2:
        comb_hit = any(
            firewall.normalize_disclosure_policy("normal", text=cv) != "normal"
            for cv in (f"{f1} {f2}", f"{f1}{f2}", f"{f2} {f1}", f"{f2}{f1}")
        )
        if comb_hit:
            if (not m1) and (not m2):
                return "", ""
            if m1 and m2:
                return "", ""
            # One matched individually; check whether the other participates across the join boundary
            s1 = firewall.normalize_for_span(f1)
            s2 = firewall.normalize_for_span(f2)
            if s1 and s2:
                # Check short boundary windows around the seam
                seam_fwd = f"{s1[-8:]}{s2[:8]}"
                seam_rev = f"{s2[-8:]}{s1[:8]}"
                only_in_seam_fwd = (
                    firewall.normalize_disclosure_policy("normal", text=seam_fwd) != "normal"
                    and firewall.normalize_disclosure_policy("normal", text=s1[-8:]) == "normal"
                    and firewall.normalize_disclosure_policy("normal", text=s2[:8]) == "normal"
                )
                only_in_seam_rev = (
                    firewall.normalize_disclosure_policy("normal", text=seam_rev) != "normal"
                    and firewall.normalize_disclosure_policy("normal", text=s2[-8:]) == "normal"
                    and firewall.normalize_disclosure_policy("normal", text=s1[:8]) == "normal"
                )
                if only_in_seam_fwd or only_in_seam_rev:
                    return "", ""
    return ("" if m1 else f1), ("" if m2 else f2)


def _relation_candidate_texts(
    rel_type: str,
    note: str,
    src_name: str = "",
    dst_name: str = "",
    *,
    include_endpoint_joins: bool = False,
    include_note_first: bool = False,
) -> list[str]:
    rt = str(rel_type or "").strip()
    nt = str(note or "").strip()
    s_lbl = str(src_name or "").strip()
    d_lbl = str(dst_name or "").strip()
    raw_cands: list[str] = [f"{s_lbl} {rt} {d_lbl} {nt}".strip()]
    if include_endpoint_joins:
        raw_cands.extend(
            (
                f"{s_lbl}{rt}{d_lbl}".strip(),
                f"{rt} {d_lbl}".strip(),
                f"{rt}{d_lbl}".strip(),
            )
        )
    raw_cands.extend((f"{rt} {nt}".strip(), f"{rt}{nt}".strip()))
    if include_note_first:
        raw_cands.extend((f"{nt} {rt}".strip(), f"{nt}{rt}".strip()))
    raw_cands.extend((rt, nt))
    out: list[str] = []
    for raw_c in raw_cands:
        norm_c = " ".join(raw_c.split())
        if norm_c and norm_c not in out:
            out.append(norm_c)
    return out


def relation_matches_active_never_specs(
    rel_type: str,
    note: str,
    specs: Sequence[dict[str, Any]] | None,
    *,
    src_type: str = "user",
    src_id: str = "",
    src_name: str = "",
    dst_type: str = "user",
    dst_id: str = "",
    dst_name: str = "",
) -> bool:
    """Return True if a relation row conflicts with any preloaded active ``'never'`` spec (B-R12 P1-4)."""
    _ = (src_type, src_id, dst_type, dst_id)
    if not specs:
        return False
    cand_texts = _relation_candidate_texts(rel_type, note, src_name=src_name, dst_name=dst_name)
    if not cand_texts:
        return False
    return any(
        text_matches_active_never_specs(ct, (spec,), allow_bucket_only=False)
        for spec in specs
        for ct in cand_texts
    )


def _build_handoff_op_from_row(
    hr: sqlite3.Row,
    scrub_fn: Callable[[str, str], tuple[str, str, bool, bool]],
    *,
    eff_cutoff_ts: int = 0,
) -> tuple[Any, ...] | None:
    wid = str(hr["window_id"] or "")
    if not wid:
        return None
    h_cts = int(hr["created_at"] or 0)
    if eff_cutoff_ts > 0 and h_cts > eff_cutoff_ts:
        return None
    h_sum = str(hr["summary"] or "")
    h_thr = str(hr["open_threads"] or "")
    new_sum, new_thr, chg_sum, chg_thr = scrub_fn(h_sum, h_thr)
    if not (chg_sum or chg_thr):
        return None
    return (wid, new_sum, new_thr, (not new_sum and not new_thr), h_cts, h_sum, h_thr)


def _build_profile_op_from_row(
    pr: sqlite3.Row,
    scrub_fn: Callable[[list[Any], str, str, str], tuple[list[str], str, str, bool, bool, bool]],
) -> tuple[Any, ...] | None:
    pkey = str(pr["profile_key"] or "")
    if not pkey:
        return None
    p_sc = str(pr["scope"] or "")
    p_eid = normalize.sanitize_uid(pr["entity_id"]) if "entity_id" in pr.keys() else ""
    eff_prof_ouid = p_eid if (p_sc == "user_public" or p_sc.startswith("dm:")) else ""
    old_r = str(pr["relationship"] or "")
    old_s = str(pr["summary"] or "")
    orig_nicks_json = str(pr["nicknames_json"] or "")
    orig_upd = int(pr["updated_at"] or 0)
    p_nicks = db.json_loads_safe(orig_nicks_json, [])
    new_nicks, new_r, new_s, chg_n, chg_r, chg_s = scrub_fn(
        p_nicks if isinstance(p_nicks, list) else [], old_r, old_s, eff_prof_ouid
    )
    if not (chg_n or chg_r or chg_s):
        return None
    return (
        pkey,
        new_r,
        new_s,
        db.json_dumps_compact(new_nicks) if chg_n else None,
        orig_upd,
        old_r,
        old_s,
        orig_nicks_json,
    )


def _plan_relation_ops_common(
    read_conn: sqlite3.Connection,
    r_rows: Sequence[sqlite3.Row],
    preloaded_names: dict[str, frozenset[str]],
    *,
    matches_fn: Callable[[str, str, str, str, str, str, str, str], bool],
    both_participate_fn: Callable[[str, str], bool],
    scrub_note_fn: Callable[[str], str],
    row_filter_fn: Callable[[sqlite3.Row, str, str], bool] | None = None,
) -> list[tuple[int, str, bool]]:
    if not r_rows:
        return []
    ep_lbl = _build_relation_endpoint_labeler(read_conn, r_rows, preloaded_names)
    relation_ops: list[tuple[int, str, bool]] = []
    for rr in r_rows:
        rid = int(rr["id"] or 0)
        if rid <= 0:
            continue
        s_type = str(rr["src_type"] or "user")
        s_id = str(rr["src_id"] or "")
        d_type = str(rr["dst_type"] or "user")
        d_id = str(rr["dst_id"] or "")
        if row_filter_fn is not None:
            s_uid = normalize.sanitize_uid(s_id) if s_type.strip().lower() == "user" else ""
            d_uid = normalize.sanitize_uid(d_id) if d_type.strip().lower() == "user" else ""
            if not row_filter_fn(rr, s_uid, d_uid):
                continue
        r_type = str(rr["rel_type"] or "")
        r_note = str(rr["note"] or "")
        s_lbl = ep_lbl(s_type, s_id)
        d_lbl = ep_lbl(d_type, d_id)
        if not matches_fn(r_type, r_note, s_type, s_id, s_lbl, d_type, d_id, d_lbl):
            continue
        if both_participate_fn(r_type, r_note) or matches_fn(
            r_type, "", s_type, s_id, s_lbl, d_type, d_id, d_lbl
        ):
            relation_ops.append((rid, "", True))
        else:
            new_note = scrub_note_fn(r_note)
            still_matches = matches_fn(r_type, new_note, s_type, s_id, s_lbl, d_type, d_id, d_lbl)
            relation_ops.append((rid, "" if still_matches else new_note, still_matches))
    return relation_ops


def plan_never_scrub_actions(
    read_conn: sqlite3.Connection,
    never_items: Sequence[Any],
) -> dict[str, list[Any]]:
    """Compute retroactive ``'never'`` cascade/scrub targets 100% OUTSIDE ``write_tx`` (R15 P1-4)."""
    empty_plan: dict[str, list[Any]] = {
        "mem_ids": [],
        "handoff_ops": [],
        "profile_ops": [],
        "relation_ops": [],
    }
    if not never_items:
        return empty_plan

    norm_items: list[tuple[str, str, str, str, str, str, str]] = []
    distinct_uids: set[str] = set()
    source_ids: set[str] = set()
    for item in never_items:
        if isinstance(item, dict):
            mid = str(item.get("mem_id") or item.get("id") or "").strip()
            ouid = normalize.sanitize_uid(item.get("owner_uid"))
            sc = str(item.get("scope") or "").strip()
            txt = str(item.get("text") or "").strip()
            fk = quality_gate.normalize_fact_key(str(item.get("fact_key") or "").strip()) if item.get("fact_key") else ""
            cat = str(item.get("category") or "").strip()
            lin = str(item.get("root_lineage_id") or "").strip()
        else:
            tup = tuple(item)
            mid = str(tup[0] or "").strip() if len(tup) > 0 else ""
            ouid = normalize.sanitize_uid(tup[1]) if len(tup) > 1 else ""
            sc = str(tup[2] or "").strip() if len(tup) > 2 else ""
            txt = str(tup[3] or "").strip() if len(tup) > 3 else ""
            fk_raw = str(tup[4] or "").strip() if len(tup) > 4 else ""
            fk = quality_gate.normalize_fact_key(fk_raw) if fk_raw else ""
            cat = str(tup[5] or "").strip() if len(tup) > 5 else ""
            lin = str(tup[6] or "").strip() if len(tup) > 6 else ""
        if not txt and not fk:
            continue
        norm_items.append((mid, ouid, sc, txt, fk, cat, lin))
        if ouid:
            distinct_uids.add(ouid)
        if mid:
            source_ids.add(mid)
    if not norm_items:
        return empty_plan

    owner_names_map = _batch_owner_names(read_conn, distinct_uids)
    specs: list[dict[str, Any]] = []
    for mid, ouid, _sc, txt, fk, _cat, lin in norm_items:
        spec = _build_never_spec_row(
            mem_id=mid,
            owner_uid=ouid,
            fact_key=fk,
            text=txt,
            root_lineage_id=lin,
            owner_names=owner_names_map.get(ouid),
        )
        if spec is not None:
            specs.append(spec)
    if not specs:
        return empty_plan

    # 1. Plan memories upgrades to 'never'
    mem_ids: list[tuple[str, str, str]] = []
    seen_mids: set[str] = set(source_ids)
    try:
        cand_rows = read_conn.execute(
            "SELECT id, scope, owner_uid, category, fact_key, text, keywords_json, root_lineage_id "
            "FROM memories "
            "WHERE status IN ('active', 'archived', 'ended') "
            "  AND COALESCE(disclosure_policy, 'normal') != 'never'"
        ).fetchall()
    except sqlite3.Error:
        cand_rows = []
    for r in cand_rows:
        rid = str(r["id"] or "").strip()
        if not rid or rid in seen_mids:
            continue
        r_sc = str(r["scope"] or "").strip()
        r_ouid = normalize.sanitize_uid(r["owner_uid"])
        r_nfk = quality_gate.normalize_fact_key(str(r["fact_key"] or "").strip()) if r["fact_key"] else ""
        r_txt = str(r["text"] or "").strip()
        r_cat = str(r["category"] or "").strip()
        r_lin = str(r["root_lineage_id"] or "").strip()
        r_kw_raw = str(r["keywords_json"] or "")
        pf_raw = f"{r_txt} {r_cat} {r_kw_raw}"
        pf_span = firewall.normalize_for_span(pf_raw)
        r_kws: list[str] | None = None
        r_clauses: list[str] | None = None
        for spec in specs:
            spec_ouid = str(spec.get("owner_uid") or "")
            same_or_shared = (not spec_ouid) or (not r_ouid) or (r_ouid == spec_ouid)
            spec_fk = str(spec.get("fact_key") or "")
            spec_lin = str(spec.get("root_lineage_id") or "")
            if not (
                (r_lin and spec_lin and r_lin == spec_lin)
                or (same_or_shared and r_nfk and spec_fk and r_nfk == spec_fk)
                or _text_passes_never_spec_prefilter(pf_raw, pf_span, spec, allow_bucket=False)
            ):
                continue
            if r_kws is None:
                r_kws = _extract_keyword_pieces(db.json_loads_safe(r_kw_raw, []))
            if r_clauses is None:
                r_clauses = _split_policy_clauses(r_txt) if r_txt else []
            if _entity_rows_match_for_policy(
                r_nfk,
                r_txt,
                spec_fk,
                str(spec.get("text") or ""),
                cand_norm_fk=r_nfk,
                other_norm_fk=spec_fk,
                cand_lineage=r_lin,
                other_lineage=spec_lin,
                other_is_never=True,
                cand_clauses=r_clauses,
                cand_kw_pieces=r_kws or None,
                other_owner_names=spec.get("owner_names"),
                cand_category=r_cat,
                allow_bucket_only=False,
                allow_fact_key_only=same_or_shared,
                other_bigrams=spec.get("bigrams"),
                other_en_words=spec.get("en_words"),
            ):
                seen_mids.add(rid)
                mem_ids.append((rid, r_sc, r_ouid))
                break

    # 2. Plan session_handoffs scrubs/deletes
    try:
        h_rows = read_conn.execute(
            "SELECT window_id, summary, open_threads, created_at FROM session_handoffs"
        ).fetchall()
    except sqlite3.Error:
        h_rows = []
    handoff_ops = [
        op
        for hr in h_rows
        for op in (
            _build_handoff_op_from_row(
                hr,
                lambda s, t: scrub_two_fields_for_never_specs(s, t, specs, allow_bucket_only=False, sep="\n"),
            ),
        )
        if op is not None
    ]

    # 3. Plan profiles scrubs
    try:
        p_rows = read_conn.execute(
            "SELECT profile_key, scope, entity_id, nicknames_json, relationship, summary, updated_at "
            "FROM profiles "
            "WHERE summary != '' OR relationship != '' OR COALESCE(nicknames_json, '') NOT IN ('', '[]')"
        ).fetchall()
    except sqlite3.Error:
        p_rows = []
    profile_ops = [
        op
        for pr in p_rows
        for op in (
            _build_profile_op_from_row(
                pr,
                lambda nks, r, s, ouid_p: scrub_profile_row_for_never_specs(
                    nks, r, s, specs, owner_uid=ouid_p, allow_bucket_only=False
                ),
            ),
        )
        if op is not None
    ]

    # 4. Plan relations scrubs/deletes
    try:
        r_rows = read_conn.execute(
            "SELECT id, src_type, src_id, rel_type, dst_type, dst_id, note FROM relations"
        ).fetchall()
    except sqlite3.Error:
        r_rows = []

    def _scrub_never_note(note_txt: str) -> str:
        cur = note_txt
        for sp in specs:
            cur, _ = scrub_text_for_never_specs(cur, (sp,), allow_bucket_only=False)
            if not cur:
                break
        return cur

    relation_ops = _plan_relation_ops_common(
        read_conn,
        r_rows,
        owner_names_map,
        matches_fn=lambda rt, nt, st, sid, sl, dt, did, dl: relation_matches_active_never_specs(
            rt, nt, specs, src_type=st, src_id=sid, src_name=sl, dst_type=dt, dst_id=did, dst_name=dl
        ),
        both_participate_fn=lambda rt, nt: any(
            two_fields_both_participate_in_never_specs(rt, nt, (sp,), allow_bucket_only=False, sep=" ")
            for sp in specs
        ),
        scrub_note_fn=_scrub_never_note,
    )

    return {
        "mem_ids": mem_ids,
        "handoff_ops": handoff_ops,
        "profile_ops": profile_ops,
        "relation_ops": relation_ops,
        "_never_specs": specs,
    }


def _cas_apply_handoff_op(
    conn: sqlite3.Connection,
    payload: Sequence[Any],
) -> tuple[bool, str]:
    """Execute one handoff scrub op with optimistic CAS when expected snapshot is included."""
    wid = str(payload[0] or "")
    new_sum = str(payload[1] or "")
    new_thr = str(payload[2] or "")
    should_del = bool(payload[3])
    if len(payload) >= 7:
        where_sql = "window_id = ? AND created_at = ? AND summary = ? AND open_threads = ?"
        where_params: tuple[Any, ...] = (wid, int(payload[4] or 0), str(payload[5] or ""), str(payload[6] or ""))
        check_cas = True
    elif len(payload) >= 5:
        where_sql = "window_id = ? AND created_at = ?"
        where_params = (wid, int(payload[4] or 0))
        check_cas = True
    else:
        where_sql = "window_id = ?"
        where_params = (wid,)
        check_cas = False
    if should_del:
        cur = conn.execute(f"DELETE FROM session_handoffs WHERE {where_sql}", where_params)
    else:
        cur = conn.execute(
            f"UPDATE session_handoffs SET summary = ?, open_threads = ? WHERE {where_sql}",
            (new_sum, new_thr, *where_params),
        )
    if check_cas and int(cur.rowcount or 0) == 0:
        return False, wid
    return True, ""


def _cas_apply_profile_op(
    conn: sqlite3.Connection,
    payload: Sequence[Any],
    cur_ts: int,
) -> tuple[bool, str]:
    """Execute one profile scrub op with optimistic CAS ``WHERE profile_key = ? AND updated_at = ? ...``."""
    pkey = str(payload[0] or "")
    new_rel = str(payload[1] or "")
    new_sum = str(payload[2] or "")
    new_nicks_json = payload[3] if len(payload) >= 4 else None
    if len(payload) >= 8:
        exp_upd = int(payload[4] or 0)
        eff_ts = max(int(cur_ts), exp_upd)
        where_sql = (
            "profile_key = ? AND updated_at = ? AND relationship = ? AND summary = ? AND nicknames_json = ?"
        )
        where_params: tuple[Any, ...] = (
            pkey,
            exp_upd,
            str(payload[5] or ""),
            str(payload[6] or ""),
            str(payload[7] or ""),
        )
        check_cas = True
    elif len(payload) >= 5:
        exp_upd = int(payload[4] or 0)
        eff_ts = max(int(cur_ts), exp_upd)
        where_sql = "profile_key = ? AND updated_at = ?"
        where_params = (pkey, exp_upd)
        check_cas = True
    else:
        eff_ts = cur_ts
        where_sql = "profile_key = ?"
        where_params = (pkey,)
        check_cas = False
    if new_nicks_json is not None:
        set_sql = "nicknames_json = ?, relationship = ?, summary = ?, updated_at = ?, profile_updated_at = ?"
        set_params: tuple[Any, ...] = (new_nicks_json, new_rel, new_sum, eff_ts, eff_ts)
    else:
        set_sql = "relationship = ?, summary = ?, updated_at = ?, profile_updated_at = ?"
        set_params = (new_rel, new_sum, eff_ts, eff_ts)
    cur = conn.execute(f"UPDATE profiles SET {set_sql} WHERE {where_sql}", (*set_params, *where_params))
    if check_cas and int(cur.rowcount or 0) == 0:
        return False, pkey
    return True, ""


def _apply_never_mem_op(conn: sqlite3.Connection, payload: Any, cur_ts: int) -> bool:
    mid = str(payload[0] if isinstance(payload, (tuple, list)) else payload)
    if not mid:
        return False
    conn.execute(
        "UPDATE memories SET disclosure_policy = 'never', embedding = NULL, updated_at = ? WHERE id = ?",
        (cur_ts, mid),
    )
    conn.execute("DELETE FROM memories_fts WHERE mem_id = ?", (mid,))
    return True


def _apply_retract_mem_op(conn: sqlite3.Connection, payload: Any, cur_ts: int) -> bool:
    sid, eff_ret, s_hist = payload
    if not sid:
        return False
    conn.execute(
        "UPDATE memories SET status = 'retracted', retracted_at = ?, "
        "history_json = ?, updated_at = ? "
        "WHERE id = ? AND status IN ('active', 'archived', 'ended')",
        (eff_ret, s_hist, cur_ts, sid),
    )
    db.delete_memory_fts(conn, sid)
    return True


def _apply_scrub_chunk_on_conn(
    conn: sqlite3.Connection,
    chunk: Sequence[tuple[str, Any]],
    cur_ts: int,
    apply_mem_op: Callable[[sqlite3.Connection, Any, int], bool],
    counts: dict[str, int],
    retry_handoffs: list[str],
    retry_profiles: list[str],
) -> None:
    for kind, payload in chunk:
        if kind == "mem":
            if apply_mem_op(conn, payload, cur_ts):
                counts["memories"] += 1
        elif kind == "handoff":
            applied, conflict_wid = _cas_apply_handoff_op(conn, payload)
            if applied:
                counts["handoffs"] += 1
            elif conflict_wid and conflict_wid not in retry_handoffs:
                retry_handoffs.append(conflict_wid)
        elif kind == "profile":
            applied, conflict_pk = _cas_apply_profile_op(conn, payload, cur_ts)
            if applied:
                counts["profiles"] += 1
            elif conflict_pk and conflict_pk not in retry_profiles:
                retry_profiles.append(conflict_pk)
        elif kind == "relation":
            rid, new_note, should_del = payload
            if should_del:
                conn.execute("DELETE FROM relations WHERE id = ?", (rid,))
            else:
                conn.execute("UPDATE relations SET note = ?, updated_at = ? WHERE id = ?", (new_note, cur_ts, rid))
            counts["relations"] += 1


def _build_tagged_scrub_ops(plan: dict[str, Any], mem_key: str) -> list[tuple[str, Any]]:
    tagged: list[tuple[str, Any]] = []
    for kind, key in (("mem", mem_key), ("handoff", "handoff_ops"), ("profile", "profile_ops"), ("relation", "relation_ops")):
        for item in plan.get(key) or ():
            tagged.append((kind, item))
    return tagged


def _apply_scrub_actions_common(
    db_path: str | None,
    plan: dict[str, Any] | None,
    now_ts: int | None,
    *,
    mem_key: str,
    apply_mem_op: Callable[[sqlite3.Connection, Any, int], bool],
    rescrub_handoff_fn: Callable[[sqlite3.Row], tuple[Any, ...] | None] | None,
    rescrub_profile_fn: Callable[[sqlite3.Row], tuple[Any, ...] | None] | None,
    batch_size: int = 20,
    max_cas_retries: int = 2,
) -> dict[str, int]:
    """Commit precomputed scrub plans in chunked ``write_tx`` batches with optimistic CAS retries."""
    counts = {"memories": 0, "handoffs": 0, "profiles": 0, "relations": 0, "batches": 0, "cas_retries": 0}
    if not isinstance(plan, dict):
        return counts
    tagged_ops = _build_tagged_scrub_ops(plan, mem_key)
    if not tagged_ops:
        return counts

    cur_ts = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
    eff_batch = max(1, int(batch_size or 20))
    retry_handoffs: list[str] = []
    retry_profiles: list[str] = []

    for i in range(0, len(tagged_ops), eff_batch):
        chunk = tagged_ops[i : i + eff_batch]
        with db.write_tx(db_path) as conn:
            _apply_scrub_chunk_on_conn(
                conn, chunk, cur_ts, apply_mem_op, counts, retry_handoffs, retry_profiles
            )
        counts["batches"] += 1

    eff_retries = max(0, int(max_cas_retries))
    if rescrub_handoff_fn is not None and rescrub_profile_fn is not None and eff_retries > 0:
        for _attempt in range(eff_retries):
            if not (retry_handoffs or retry_profiles):
                break
            recomputed_handoffs: list[tuple[Any, ...]] = []
            recomputed_profiles: list[tuple[Any, ...]] = []
            with db.read_conn(db_path) as rconn:
                for wid in retry_handoffs:
                    hr = rconn.execute(
                        "SELECT window_id, summary, open_threads, created_at "
                        "FROM session_handoffs WHERE window_id = ?",
                        (wid,),
                    ).fetchone()
                    op = rescrub_handoff_fn(hr) if hr is not None else None
                    if op is not None:
                        recomputed_handoffs.append(op)
                for pkey in retry_profiles:
                    pr = rconn.execute(
                        "SELECT profile_key, scope, entity_id, nicknames_json, relationship, summary, updated_at "
                        "FROM profiles WHERE profile_key = ?",
                        (pkey,),
                    ).fetchone()
                    op = rescrub_profile_fn(pr) if pr is not None else None
                    if op is not None:
                        recomputed_profiles.append(op)
            if not (recomputed_handoffs or recomputed_profiles):
                break
            counts["cas_retries"] += 1
            next_handoffs: list[str] = []
            next_profiles: list[str] = []
            retry_chunk = [
                *(("handoff", op) for op in recomputed_handoffs),
                *(("profile", op) for op in recomputed_profiles),
            ]
            with db.write_tx(db_path) as conn:
                _apply_scrub_chunk_on_conn(
                    conn, retry_chunk, cur_ts, apply_mem_op, counts, next_handoffs, next_profiles
                )
            counts["batches"] += 1
            retry_handoffs = next_handoffs
            retry_profiles = next_profiles

    return counts


def apply_never_scrub_actions(
    db_path: str | None,
    plan: dict[str, Any] | None,
    now_ts: int | None = None,
    *,
    batch_size: int = 20,
    max_cas_retries: int = 2,
) -> dict[str, int]:
    """Commit precomputed ``plan_never_scrub_actions`` targets in chunked ``write_tx`` batches with CAS."""
    never_specs = plan.get("_never_specs") if isinstance(plan, dict) else None
    return _apply_scrub_actions_common(
        db_path,
        plan,
        now_ts,
        mem_key="mem_ids",
        apply_mem_op=_apply_never_mem_op,
        rescrub_handoff_fn=(
            (
                lambda hr: _build_handoff_op_from_row(
                    hr,
                    lambda s, t: scrub_two_fields_for_never_specs(s, t, never_specs, allow_bucket_only=False, sep="\n"),
                )
            )
            if never_specs
            else None
        ),
        rescrub_profile_fn=(
            (
                lambda pr: _build_profile_op_from_row(
                    pr,
                    lambda nks, r, s, ouid_p: scrub_profile_row_for_never_specs(
                        nks, r, s, never_specs, owner_uid=ouid_p, allow_bucket_only=False
                    ),
                )
            )
            if never_specs
            else None
        ),
        batch_size=batch_size,
        max_cas_retries=max_cas_retries,
    )


def plan_retract_scrub_actions(
    read_conn: sqlite3.Connection,
    retract_spec: dict[str, Any] | None,
) -> dict[str, list[Any]]:
    """Compute retroactive false-claim retraction cascade/scrub targets 100% OUTSIDE ``write_tx`` (R16 P1-2)."""
    empty_plan: dict[str, list[Any]] = {
        "mem_ops": [],
        "handoff_ops": [],
        "profile_ops": [],
        "relation_ops": [],
    }
    if not isinstance(retract_spec, dict):
        return empty_plan

    mid = str(retract_spec.get("mem_id") or "").strip()
    sc = str(retract_spec.get("scope") or "").strip()
    ouid = normalize.sanitize_uid(retract_spec.get("owner_uid"))
    t_fk = str(retract_spec.get("fact_key") or "").strip()
    eff_text = str(retract_spec.get("text") or "").strip()
    t_norm = firewall.normalize_for_span(eff_text)
    if not t_norm and not t_fk:
        return empty_plan

    cur_ts = db.parse_ts(retract_spec.get("now_ts"), db.now_ts())
    eff_retracted = db.parse_ts(retract_spec.get("retracted_at_ts"), cur_ts)
    eff_cutoff_ts = max(int(eff_retracted or 0), int(cur_ts or 0))
    tomb_id = int(retract_spec.get("tombstone_id") or 0)
    actor = str(retract_spec.get("actor") or "ledger")
    reason = str(retract_spec.get("reason") or "user_denied_false_claim")

    owner_names_map = _batch_owner_names(read_conn, (ouid,) if ouid else ())
    onames = set(owner_names_map.get(ouid, ())) if ouid else set()
    onames_opt = onames or None

    # 1. Plan sibling-scope cascade retractions in memories
    mem_ops: list[tuple[str, int, str]] = []
    try:
        if ouid:
            sib_rows = read_conn.execute(
                "SELECT id, scope, owner_uid, group_id, fact_key, text, status, history_json, created_at "
                "FROM memories "
                "WHERE status IN ('active', 'archived', 'ended') "
                "  AND id != ? "
                "  AND (created_at <= ? OR created_at = 0) "
                "  AND ( "
                "        (scope IN ('user_public', ?) AND (owner_uid = ? OR owner_uid = '')) "
                "     OR (scope LIKE 'group:%' AND (owner_uid = ? OR owner_uid = '')) "
                "  )",
                (mid, eff_cutoff_ts, f"dm:{ouid}", ouid, ouid),
            ).fetchall()
        elif sc:
            sib_rows = read_conn.execute(
                "SELECT id, scope, owner_uid, group_id, fact_key, text, status, history_json, created_at "
                "FROM memories "
                "WHERE status IN ('active', 'archived', 'ended') "
                "  AND id != ? "
                "  AND (created_at <= ? OR created_at = 0) "
                "  AND scope = ? AND owner_uid = ''",
                (mid, eff_cutoff_ts, sc),
            ).fetchall()
        else:
            sib_rows = []
    except sqlite3.Error:
        sib_rows = []

    for sr in sib_rows:
        sid = str(sr["id"] or "").strip()
        if not sid or sid == mid:
            continue
        s_ouid = normalize.sanitize_uid(sr["owner_uid"])
        s_fk = str(sr["fact_key"] or "").strip()
        s_txt = str(sr["text"] or "").strip()
        s_norm = firewall.normalize_for_span(s_txt)
        if ouid and not s_ouid:
            s_onames = onames if (onames and _text_mentions_owner_hint(s_txt, ouid, onames)) else None
        else:
            s_onames = onames_opt
        if not firewall._tombstone_matches_candidate(s_txt, s_norm, s_fk, t_fk, t_norm, owner_names=s_onames):
            continue
        s_hist = db.append_history(
            sr["history_json"],
            {
                "action": "cascade_retract",
                "from_id": mid,
                "tombstone_id": tomb_id,
                "prev_status": str(sr["status"] or ""),
                "actor": actor,
                "reason": reason,
                "ts": cur_ts,
            },
        )
        mem_ops.append((sid, eff_retracted, s_hist))

    # 2. Plan session_handoffs scrubs/deletes
    try:
        if ouid:
            h_rows = read_conn.execute(
                "SELECT window_id, scope, summary, open_threads, created_at "
                "FROM session_handoffs WHERE scope IN ('user_public', ?) OR scope LIKE 'group:%'",
                (f"dm:{ouid}",),
            ).fetchall()
        elif sc.startswith("group:") or sc.startswith("dm:"):
            h_rows = read_conn.execute(
                "SELECT window_id, scope, summary, open_threads, created_at "
                "FROM session_handoffs WHERE scope = ?",
                (sc,),
            ).fetchall()
        else:
            h_rows = read_conn.execute(
                "SELECT window_id, scope, summary, open_threads, created_at FROM session_handoffs"
            ).fetchall()
    except sqlite3.Error:
        h_rows = []
    handoff_ops = [
        op
        for hr in h_rows
        for op in (
            _build_handoff_op_from_row(
                hr,
                lambda s, t: _scrub_two_fields_for_tombstone(
                    s, t, t_fk=t_fk, t_norm=t_norm, owner_names=onames_opt, sep="\n"
                ),
                eff_cutoff_ts=eff_cutoff_ts,
            ),
        )
        if op is not None
    ]

    # 3. Plan profiles scrubs
    try:
        prof_select = (
            "SELECT profile_key, scope, entity_id, nicknames_json, relationship, summary, updated_at "
            "FROM profiles "
            "WHERE (summary != '' OR relationship != '' OR COALESCE(nicknames_json, '') NOT IN ('', '[]'))"
        )
        if ouid:
            p_rows = read_conn.execute(
                f"{prof_select} AND (scope LIKE 'group:%' OR (scope IN ('user_public', ?) AND entity_id = ?))",
                (f"dm:{ouid}", ouid),
            ).fetchall()
        elif sc.startswith("group:"):
            p_rows = read_conn.execute(f"{prof_select} AND scope = ?", (sc,)).fetchall()
        else:
            p_rows = read_conn.execute(prof_select).fetchall()
    except sqlite3.Error:
        p_rows = []
    profile_ops = [
        op
        for pr in p_rows
        for op in (
            _build_profile_op_from_row(
                pr,
                lambda nks, r, s, _ouid_p: scrub_profile_row_for_tombstone(
                    nks, r, s, t_fk=t_fk, t_norm=t_norm, owner_names=onames_opt
                ),
            ),
        )
        if op is not None
    ]

    # 4. Plan relations scrubs/deletes
    try:
        rel_select = "SELECT id, scope, src_type, src_id, rel_type, dst_type, dst_id, note FROM relations"
        if ouid:
            r_rows = read_conn.execute(
                f"{rel_select} WHERE scope IN ('user_public', ?) OR scope LIKE 'group:%'",
                (f"dm:{ouid}",),
            ).fetchall()
        elif sc.startswith("group:") or sc.startswith("dm:"):
            r_rows = read_conn.execute(f"{rel_select} WHERE scope IN (?, 'user_public')", (sc,)).fetchall()
        else:
            r_rows = read_conn.execute(rel_select).fetchall()
    except sqlite3.Error:
        r_rows = []

    def _retract_rel_filter(rr: sqlite3.Row, s_uid: str, d_uid: str) -> bool:
        if not ouid:
            return True
        if s_uid or d_uid:
            return s_uid == ouid or d_uid == ouid
        return sc == str(rr["scope"] or "").strip()

    relation_ops = _plan_relation_ops_common(
        read_conn,
        r_rows,
        owner_names_map,
        matches_fn=lambda rt, nt, _st, _sid, sl, _dt, _did, dl: _relation_matches_tombstone_fields(
            rt, nt, src_name=sl, dst_name=dl, t_fk=t_fk, t_norm=t_norm, owner_names=onames_opt
        ),
        both_participate_fn=lambda rt, nt: _two_fields_both_participate_in_tombstone(
            rt, nt, t_fk=t_fk, t_norm=t_norm, owner_names=onames_opt, sep=" "
        ),
        scrub_note_fn=lambda nt: _scrub_text_clauses_for_tombstone(
            nt, t_fk=t_fk, t_norm=t_norm, owner_names=onames_opt
        )[0],
        row_filter_fn=_retract_rel_filter,
    )

    return {
        "mem_ops": mem_ops,
        "handoff_ops": handoff_ops,
        "profile_ops": profile_ops,
        "relation_ops": relation_ops,
        "_retract_ctx": {
            "t_fk": t_fk,
            "t_norm": t_norm,
            "owner_names": tuple(sorted(onames)),
            "eff_cutoff_ts": eff_cutoff_ts,
        },
    }


def apply_retract_scrub_actions(
    db_path: str | None,
    plan: dict[str, Any] | None,
    now_ts: int | None = None,
    *,
    batch_size: int = 20,
    max_cas_retries: int = 2,
) -> dict[str, int]:
    """Commit precomputed ``plan_retract_scrub_actions`` targets in chunked ``write_tx`` batches with CAS."""
    retract_ctx = plan.get("_retract_ctx") if isinstance(plan, dict) else None
    if isinstance(retract_ctx, dict):
        t_fk = str(retract_ctx.get("t_fk") or "")
        t_norm = str(retract_ctx.get("t_norm") or "")
        onames_set = set(retract_ctx.get("owner_names") or ()) or None
        eff_cutoff_ts = int(retract_ctx.get("eff_cutoff_ts") or 0)
        rescrub_h: Callable[[sqlite3.Row], tuple[Any, ...] | None] | None = (
            lambda hr: _build_handoff_op_from_row(
                hr,
                lambda s, t: _scrub_two_fields_for_tombstone(
                    s, t, t_fk=t_fk, t_norm=t_norm, owner_names=onames_set, sep="\n"
                ),
                eff_cutoff_ts=eff_cutoff_ts,
            )
        )
        rescrub_p: Callable[[sqlite3.Row], tuple[Any, ...] | None] | None = (
            lambda pr: _build_profile_op_from_row(
                pr,
                lambda nks, r, s, _ouid_p: scrub_profile_row_for_tombstone(
                    nks, r, s, t_fk=t_fk, t_norm=t_norm, owner_names=onames_set
                ),
            )
        )
    else:
        rescrub_h = None
        rescrub_p = None
    return _apply_scrub_actions_common(
        db_path,
        plan,
        now_ts,
        mem_key="mem_ops",
        apply_mem_op=_apply_retract_mem_op,
        rescrub_handoff_fn=rescrub_h,
        rescrub_profile_fn=rescrub_p,
        batch_size=batch_size,
        max_cas_retries=max_cas_retries,
    )


def _run_inline_never_scrub(
    conn: sqlite3.Connection,
    never_items: Sequence[Any],
    now_ts: int | None = None,
) -> dict[str, int]:
    """Execute plan+apply ``'never'`` scrub directly on an open caller transaction ``conn``."""
    counts = {"memories": 0, "handoffs": 0, "profiles": 0, "relations": 0}
    if not never_items:
        return counts
    plan = plan_never_scrub_actions(conn, never_items)
    tagged = _build_tagged_scrub_ops(plan, "mem_ids")
    if not tagged:
        return counts
    cur_ts = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
    _apply_scrub_chunk_on_conn(conn, tagged, cur_ts, _apply_never_mem_op, counts, [], [])
    return counts


def _run_inline_retract_scrub(
    conn: sqlite3.Connection,
    retract_spec: dict[str, Any] | None,
    now_ts: int | None = None,
) -> dict[str, int]:
    """Execute plan+apply retraction scrub directly on an open caller transaction ``conn``."""
    counts = {"memories": 0, "handoffs": 0, "profiles": 0, "relations": 0}
    if not retract_spec:
        return counts
    plan = plan_retract_scrub_actions(conn, retract_spec)
    tagged = _build_tagged_scrub_ops(plan, "mem_ops")
    if not tagged:
        return counts
    eff_now = retract_spec.get("now_ts") if now_ts is None else now_ts
    cur_ts = db.now_ts() if eff_now is None else db.parse_ts(eff_now, db.now_ts())
    _apply_scrub_chunk_on_conn(conn, tagged, cur_ts, _apply_retract_mem_op, counts, [], [])
    return counts


def _emit_never_scrub(
    conn: sqlite3.Connection,
    *,
    defer_scrub: bool,
    pending_never: list[tuple[str, str, str, str, str, str, str]],
    scrub_ts: list[int],
    item: tuple[str, str, str, str, str, str, str],
    now: int,
) -> None:
    if defer_scrub:
        pending_never.append(item)
        scrub_ts.append(now)
    else:
        _run_inline_never_scrub(conn, (item,), now_ts=now)


def _run_deferred_never_scrub(
    db_path: str | None,
    never_items: Sequence[Any],
    now_ts: int | None = None,
    *,
    batch_size: int = 20,
) -> dict[str, int]:
    """Execute Read-Plan-Apply ``'never'`` scrubbing strictly OUTSIDE the primary ``write_tx`` (R16 P1-2)."""
    if not never_items:
        return {"memories": 0, "handoffs": 0, "profiles": 0, "relations": 0, "batches": 0}
    with db.read_conn(db_path) as rconn:
        plan = plan_never_scrub_actions(rconn, never_items)
    return apply_never_scrub_actions(db_path, plan, now_ts=now_ts, batch_size=batch_size)


def _run_deferred_retract_scrub(
    db_path: str | None,
    retract_spec: dict[str, Any] | None,
    now_ts: int | None = None,
    *,
    batch_size: int = 20,
) -> dict[str, int]:
    """Execute Read-Plan-Apply false-claim retraction scrubbing strictly OUTSIDE the primary ``write_tx`` (R16 P1-2, R17 P2-1)."""
    if not retract_spec:
        return {"memories": 0, "handoffs": 0, "profiles": 0, "relations": 0, "batches": 0}
    with db.read_conn(db_path) as rconn:
        plan = plan_retract_scrub_actions(rconn, retract_spec)
    eff_now = retract_spec.get("now_ts") if now_ts is None else now_ts
    return apply_retract_scrub_actions(db_path, plan, now_ts=eff_now, batch_size=batch_size)


def _scrub_text_clauses_for_tombstone(
    text: str,
    *,
    t_fk: str,
    t_norm: str,
    owner_names: set[str] | frozenset[str] | None = None,
) -> tuple[str, bool]:
    """Scrub clauses matching a false-claim tombstone while preserving unrelated clauses (B-R12 P1-5)."""
    raw = str(text or "").strip()
    if not raw or (not t_norm and not t_fk):
        return raw, False
    onames_opt = set(owner_names) if owner_names else None
    return _scrub_clauses_by_matcher(
        raw,
        lambda s: firewall._tombstone_matches_candidate(
            s, firewall.normalize_for_span(s), "", t_fk, t_norm, owner_names=onames_opt
        ),
    )


def _field_participates_in_tombstone(
    field_text: str,
    t_norm: str,
    *,
    owner_names: set[str] | frozenset[str] | None = None,
    partner_text: str = "",
) -> bool:
    """Return True iff ``field_text`` shares concrete non-stopword tokens/bigrams (or a boundary
    bigram with ``partner_text``) with tombstone ``t_norm`` after stripping owner names (R15 P1-1)."""
    f_txt = str(field_text or "").strip()
    tn = str(t_norm or "").strip()
    if not f_txt or not tn:
        return False
    raw_onames = set(owner_names) if owner_names else None
    onames_set: set[str] | None = (
        _filter_safe_owner_names(tn, tn, raw_onames) or None if raw_onames else None
    )
    t_clean = firewall._strip_owner_names_only(tn, onames_set) if onames_set else tn
    t_span = firewall.normalize_for_span(t_clean) or firewall.normalize_for_span(tn)
    if not t_span:
        return False
    return _field_participates_common(
        f_txt,
        t_span,
        target_bigrams=_non_stopword_cjk_bigrams(t_span),
        target_en_words=_extract_english_content_words(t_clean or tn, onames_set),
        owner_names=onames_set,
        partner_text=partner_text,
    )


def _two_fields_both_participate_in_tombstone(
    raw_f1: str,
    raw_f2: str,
    *,
    t_fk: str,
    t_norm: str,
    owner_names: set[str] | frozenset[str] | None = None,
    sep: str = "\n",
) -> bool:
    """Check the ORIGINAL un-blanked pair ``(raw_f1, raw_f2)`` FIRST against tombstone ``(t_fk, t_norm)``
    and return True iff combined text matches AND BOTH fields participate (R15 P1-1)."""
    f1 = str(raw_f1 or "").strip()
    f2 = str(raw_f2 or "").strip()
    if not f1 or not f2 or (not t_norm and not t_fk):
        return False
    onames_opt = set(owner_names) if owner_names else None
    return _two_fields_both_participate_common(
        f1,
        f2,
        sep=sep,
        matches_fn=lambda s: firewall._tombstone_matches_candidate(
            s, firewall.normalize_for_span(s), "", t_fk, t_norm, owner_names=onames_opt
        ),
        participates_fn=lambda fld, ptn: _field_participates_in_tombstone(
            fld, t_norm, owner_names=onames_opt, partner_text=ptn
        ),
    )


def _build_tombstone_prefilter_tokens(
    t_norm: str,
    owner_names: set[str] | frozenset[str] | None = None,
) -> frozenset[str]:
    """Build a sound C-speed substring prefilter token set for tombstone matching (cand_fk == '')."""
    tn = str(t_norm or "").strip()
    if not tn:
        return frozenset()
    raw_onames = set(owner_names) if owner_names else None
    onames_set = _filter_safe_owner_names(tn, tn, raw_onames) or None if raw_onames else None
    t_no_name = (
        firewall.normalize_for_span(firewall._strip_owner_names_only(tn, onames_set))
        if onames_set
        else tn
    )
    return _build_text_prefilter_tokens((tn, t_no_name))


def _text_passes_tombstone_prefilter(
    raw_text: str,
    t_norm: str,
    owner_names: set[str] | frozenset[str] | None = None,
) -> bool:
    """Fast sound prefilter returning False only when ``raw_text`` (with cand_fk == '') CANNOT match ``t_norm``."""
    pf_toks = _build_tombstone_prefilter_tokens(t_norm, owner_names)
    if not pf_toks:
        return False
    span = firewall.normalize_for_span(raw_text)
    if not span:
        return False
    if any(tok in span for tok in pf_toks):
        return True
    if owner_names:
        safe_on = _filter_safe_owner_names(t_norm, t_norm, owner_names)
        if safe_on:
            stripped = firewall.normalize_for_span(firewall._strip_owner_names_only(raw_text, safe_on))
            if stripped and stripped != span and any(tok in stripped for tok in pf_toks):
                return True
    return False


def _scrub_two_fields_for_tombstone(
    raw_f1: str,
    raw_f2: str,
    *,
    t_fk: str,
    t_norm: str,
    owner_names: set[str] | frozenset[str] | None = None,
    sep: str = "\n",
) -> tuple[str, str, bool, bool]:
    """Combined-FIRST two-field single-tombstone scrubber (R15 P1-1, R16 P1-2 fast prefilter)."""
    f1 = str(raw_f1 or "").strip()
    f2 = str(raw_f2 or "").strip()
    if (not f1 and not f2) or (not t_norm and not t_fk):
        return f1, f2, False, False
    pf_raw = f"{f1}{f2} {f2}{f1}" if (f1 and f2) else (f1 or f2)
    if not _text_passes_tombstone_prefilter(pf_raw, t_norm, owner_names):
        return f1, f2, False, False
    return _scrub_two_fields_common(
        f1,
        f2,
        both_fn=lambda a, b: _two_fields_both_participate_in_tombstone(
            a, b, t_fk=t_fk, t_norm=t_norm, owner_names=owner_names, sep=sep
        ),
        scrub_one_fn=lambda s: _scrub_text_clauses_for_tombstone(
            s, t_fk=t_fk, t_norm=t_norm, owner_names=owner_names
        ),
    )


def _relation_matches_tombstone_fields(
    rel_type: str,
    note: str,
    *,
    src_name: str = "",
    dst_name: str = "",
    t_fk: str = "",
    t_norm: str = "",
    owner_names: set[str] | frozenset[str] | None = None,
) -> bool:
    """Return True if a relation's fields/endpoints match a false-claim tombstone (B-R13 P1-4)."""
    if not t_norm and not t_fk:
        return False
    cand_texts = _relation_candidate_texts(
        rel_type, note, src_name=src_name, dst_name=dst_name, include_endpoint_joins=True
    )
    onames_opt = set(owner_names) if owner_names else None
    return any(
        firewall._tombstone_matches_candidate(
            ct, firewall.normalize_for_span(ct), "", t_fk, t_norm, owner_names=onames_opt
        )
        for ct in cand_texts
    )


def _tombstone_effective_ts(t: dict[str, Any]) -> int:
    return max(
        int(t.get("effective_ts") or 0),
        int(t.get("retracted_at_ts") or 0),
        int(t.get("created_at") or 0),
    )


def load_active_tombstones_for_handoff(
    conn: sqlite3.Connection,
    scopes: Sequence[str],
    *,
    owner_uid: str = "",
    include_owner_all_scopes: bool = False,
) -> list[dict[str, Any]]:
    """Load active tombstones (with batch-resolved owner_names and ``effective_ts = max(retracted_at_ts, created_at)``)
    ONCE for read-time filtering of handoffs, profiles, and relations (B-R12 P1-5, B-R13 P1-4)."""
    clean_scopes = sorted({str(s).strip() for s in (scopes or ()) if str(s).strip()})
    if not clean_scopes:
        return []
    ouid = normalize.sanitize_uid(owner_uid)
    rows: list[sqlite3.Row] = []
    seen_ids: set[int] = set()
    tomb_cols = "SELECT id, scope, owner_uid, group_id, fact_key, normalized_text, retracted_at_ts, created_at FROM memory_tombstones"
    tomb_order = "ORDER BY MAX(COALESCE(retracted_at_ts, 0), COALESCE(created_at, 0)) DESC LIMIT ?"
    tomb_lim = firewall.TOMBSTONE_RECENT_SCAN_LIMIT

    def _collect(where_sql: str, params: tuple[Any, ...]) -> None:
        for r in conn.execute(f"{tomb_cols} WHERE {where_sql} {tomb_order}", (*params, tomb_lim)).fetchall():
            tid = int(r["id"] or 0)
            if tid and tid not in seen_ids:
                seen_ids.add(tid)
                rows.append(r)

    try:
        if include_owner_all_scopes and len(clean_scopes) <= 400:
            ph = ",".join("?" for _ in clean_scopes)
            if ouid:
                _collect(f"owner_uid = ? OR (owner_uid = '' AND scope IN ({ph}))", (ouid, *clean_scopes))
            else:
                _collect(f"owner_uid != '' OR scope IN ({ph})", tuple(clean_scopes))
        else:
            non_pub = [s for s in clean_scopes if s != "user_public"]
            for i in range(0, len(non_pub), 400):
                chunk = non_pub[i : i + 400]
                ph = ",".join("?" for _ in chunk)
                _collect(f"scope IN ({ph})", tuple(chunk))
            if "user_public" in clean_scopes:
                if ouid:
                    _collect("scope = 'user_public' AND (owner_uid = ? OR owner_uid = '')", (ouid,))
                else:
                    _collect("scope = 'user_public'", ())
            if include_owner_all_scopes:
                if ouid:
                    _collect("owner_uid = ?", (ouid,))
                else:
                    _collect("owner_uid != ''", ())
    except sqlite3.Error:
        return []

    if not rows:
        return []

    owner_names_by_uid = _batch_owner_names(conn, (r["owner_uid"] for r in rows))
    out: list[dict[str, Any]] = []
    for r in rows:
        t_ouid = normalize.sanitize_uid(r["owner_uid"])
        t_norm = str(r["normalized_text"] or "").strip()
        t_fk = str(r["fact_key"] or "").strip()
        if not t_norm and not t_fk:
            continue
        r_ret = int(r["retracted_at_ts"] or 0)
        r_cre = int(r["created_at"] or 0)
        out.append(
            {
                "id": int(r["id"] or 0),
                "scope": str(r["scope"] or "").strip(),
                "owner_uid": t_ouid,
                "group_id": normalize.sanitize_uid(r["group_id"]),
                "fact_key": t_fk,
                "normalized_text": t_norm,
                "retracted_at_ts": r_ret,
                "created_at": r_cre,
                "effective_ts": max(r_ret, r_cre),
                "owner_names": owner_names_by_uid.get(t_ouid),
            }
        )
    return out


def _scrub_text_with_eligible_tombstones(text: str, elig: Sequence[dict[str, Any]]) -> str:
    cur = str(text or "").strip()
    for t in elig:
        if not cur:
            break
        cur, _ = _scrub_text_clauses_for_tombstone(
            cur,
            t_fk=str(t.get("fact_key") or ""),
            t_norm=str(t.get("normalized_text") or ""),
            owner_names=t.get("owner_names"),
        )
    return cur


def _scrub_two_fields_with_eligible_tombstones(
    raw_f1: str,
    raw_f2: str,
    elig: Sequence[dict[str, Any]],
    *,
    sep: str,
) -> tuple[str, str]:
    orig_1 = str(raw_f1 or "").strip()
    orig_2 = str(raw_f2 or "").strip()
    if (not orig_1 and not orig_2) or not elig:
        return orig_1, orig_2
    if orig_1 and orig_2:
        for t in elig:
            if _two_fields_both_participate_in_tombstone(
                orig_1,
                orig_2,
                t_fk=str(t.get("fact_key") or ""),
                t_norm=str(t.get("normalized_text") or ""),
                owner_names=t.get("owner_names"),
                sep=sep,
            ):
                return "", ""
    cur_1, cur_2 = orig_1, orig_2
    for t in elig:
        if not cur_1 and not cur_2:
            break
        cur_1, cur_2, _, _ = _scrub_two_fields_for_tombstone(
            cur_1,
            cur_2,
            t_fk=str(t.get("fact_key") or ""),
            t_norm=str(t.get("normalized_text") or ""),
            owner_names=t.get("owner_names"),
            sep=sep,
        )
    return cur_1, cur_2


def scrub_handoff_text_for_tombstones(
    text: str,
    *,
    handoff_scope: str,
    handoff_ts: int,
    tombstones: Sequence[dict[str, Any]] | None,
) -> str:
    """Filter out clauses in a ``session_handoffs`` field matching any active tombstone."""
    cur = str(text or "").strip()
    if not cur or not tombstones:
        return cur
    return _scrub_text_with_eligible_tombstones(
        cur,
        _eligible_handoff_tombstones(
            handoff_scope=handoff_scope, handoff_ts=handoff_ts, tombstones=tombstones
        ),
    )


def _eligible_handoff_tombstones(
    *,
    handoff_scope: str,
    handoff_ts: int,
    tombstones: Sequence[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not tombstones:
        return []
    h_sc = str(handoff_scope or "").strip()
    h_ts = int(handoff_ts or 0)
    out: list[dict[str, Any]] = []
    for t in tombstones:
        eff_t_ts = _tombstone_effective_ts(t)
        if eff_t_ts <= 0 or (h_ts > 0 and eff_t_ts < h_ts):
            continue
        t_sc = str(t.get("scope") or "").strip()
        t_ouid = str(t.get("owner_uid") or "").strip()
        if t_sc == "user_public":
            if h_sc.startswith("dm:") and t_ouid and h_sc != f"dm:{t_ouid}":
                continue
        elif t_sc != h_sc:
            if (not t_ouid) or (h_sc.startswith("dm:") and h_sc != f"dm:{t_ouid}"):
                continue
        out.append(t)
    return out


def scrub_two_handoff_fields_for_tombstones(
    raw_summary: str,
    raw_threads: str,
    *,
    handoff_scope: str,
    handoff_ts: int,
    tombstones: Sequence[dict[str, Any]] | None,
) -> tuple[str, str]:
    """Combined-FIRST two-field read-time tombstone scrubber for ``(summary, open_threads)`` (R15 P1-1)."""
    if not tombstones:
        return str(raw_summary or "").strip(), str(raw_threads or "").strip()
    return _scrub_two_fields_with_eligible_tombstones(
        raw_summary,
        raw_threads,
        _eligible_handoff_tombstones(
            handoff_scope=handoff_scope, handoff_ts=handoff_ts, tombstones=tombstones
        ),
        sep="\n",
    )


def _eligible_profile_tombstones(
    *,
    profile_scope: str,
    profile_entity_id: str,
    profile_updated_at: int,
    tombstones: Sequence[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not tombstones:
        return []
    p_sc = str(profile_scope or "").strip()
    p_eid = normalize.sanitize_uid(profile_entity_id)
    p_ts = int(profile_updated_at or 0)
    out: list[dict[str, Any]] = []
    for t in tombstones:
        eff_t_ts = _tombstone_effective_ts(t)
        if eff_t_ts <= 0 or (p_ts > 0 and eff_t_ts < p_ts):
            continue
        t_sc = str(t.get("scope") or "").strip()
        t_ouid = str(t.get("owner_uid") or "").strip()
        if p_sc == "user_public":
            if t_ouid and p_eid and t_ouid != p_eid:
                continue
        elif p_sc.startswith("dm:"):
            if (t_ouid and p_eid and t_ouid != p_eid) or (
                (not t_ouid) and t_sc != p_sc and t_sc != "user_public"
            ):
                continue
        elif p_sc.startswith("group:"):
            if not (t_sc == p_sc or t_sc == "user_public" or t_sc.startswith("dm:") or t_sc.startswith("group:")):
                continue
        else:
            continue
        out.append(t)
    return out


def scrub_two_profile_fields_for_tombstones(
    raw_rel: str,
    raw_summary: str,
    *,
    profile_scope: str,
    profile_entity_id: str,
    profile_updated_at: int,
    tombstones: Sequence[dict[str, Any]] | None,
) -> tuple[str, str]:
    """Combined-FIRST two-field read-time tombstone scrubber for ``(relationship, summary)`` (R15 P1-1)."""
    if not tombstones:
        return str(raw_rel or "").strip(), str(raw_summary or "").strip()
    return _scrub_two_fields_with_eligible_tombstones(
        raw_rel,
        raw_summary,
        _eligible_profile_tombstones(
            profile_scope=profile_scope,
            profile_entity_id=profile_entity_id,
            profile_updated_at=profile_updated_at,
            tombstones=tombstones,
        ),
        sep=" ",
    )


def scrub_profile_text_for_tombstones(
    text: str,
    *,
    profile_scope: str,
    profile_entity_id: str,
    profile_updated_at: int,
    tombstones: Sequence[dict[str, Any]] | None,
) -> str:
    """Read-time tombstone clause filter for ``profiles.summary`` / ``relationship`` (B-R13 P1-4)."""
    cur = str(text or "").strip()
    if not cur or not tombstones:
        return cur
    return _scrub_text_with_eligible_tombstones(
        cur,
        _eligible_profile_tombstones(
            profile_scope=profile_scope,
            profile_entity_id=profile_entity_id,
            profile_updated_at=profile_updated_at,
            tombstones=tombstones,
        ),
    )


def relation_matches_active_tombstones(
    rel_type: str,
    note: str,
    *,
    rel_scope: str,
    rel_updated_at: int,
    src_type: str = "user",
    src_id: str = "",
    src_name: str = "",
    dst_type: str = "user",
    dst_id: str = "",
    dst_name: str = "",
    tombstones: Sequence[dict[str, Any]] | None = None,
) -> bool:
    """Return True if a relation row matches any preloaded active tombstone (B-R13 P1-4)."""
    if not tombstones:
        return False
    r_sc = str(rel_scope or "").strip()
    r_ts = int(rel_updated_at or 0)
    s_uid = normalize.sanitize_uid(src_id) if str(src_type or "user").strip().lower() == "user" else ""
    d_uid = normalize.sanitize_uid(dst_id) if str(dst_type or "user").strip().lower() == "user" else ""
    for t in tombstones:
        eff_t_ts = _tombstone_effective_ts(t)
        if eff_t_ts <= 0 or (r_ts > 0 and eff_t_ts < r_ts):
            continue
        t_sc = str(t.get("scope") or "").strip()
        t_ouid = str(t.get("owner_uid") or "").strip()
        if t_sc == "user_public":
            if r_sc.startswith("dm:") and t_ouid and r_sc != f"dm:{t_ouid}":
                continue
        elif t_sc != r_sc:
            if not (r_sc == "user_public" and t_ouid and (s_uid == t_ouid or d_uid == t_ouid)):
                continue
        if t_ouid:
            if s_uid or d_uid:
                if s_uid != t_ouid and d_uid != t_ouid:
                    continue
            elif t_sc != r_sc:
                continue
        if _relation_matches_tombstone_fields(
            rel_type,
            note,
            src_name=src_name,
            dst_name=dst_name,
            t_fk=str(t.get("fact_key") or ""),
            t_norm=str(t.get("normalized_text") or ""),
            owner_names=t.get("owner_names"),
        ):
            return True
    return False


def _text_mentions_owner_hint(
    text: str,
    owner_uid: str,
    owner_names: set[str] | frozenset[str] | None,
    *,
    text_span: str | None = None,
) -> bool:
    if not text and not text_span:
        return False
    span = text_span if text_span is not None else firewall.normalize_for_span(text)
    if not span:
        return False
    ouid = normalize.sanitize_uid(owner_uid)
    if ouid and ouid in span:
        return True
    for nm in owner_names or ():
        ns = firewall.normalize_for_span(str(nm or ""))
        if len(ns) >= 2 and ns in span:
            return True
    return False


def memory_row_matches_active_tombstones(
    *,
    scope: str,
    owner_uid: str = "",
    fact_key: str = "",
    text: str = "",
    created_at: int = 0,
    tombstones: Sequence[dict[str, Any]] | None = None,
) -> bool:
    """Return True if a ``memories`` row created at or before an active tombstone's cutoff matches it (B-R14 P1-3).

    Provides read-time defense-in-depth across L2 recall, profile preview, wiki pages, and Admin
    briefings while preserving genuine post-tombstone writes (``created_at > tomb_eff_ts``).
    """
    if not tombstones:
        return False
    r_sc = str(scope or "").strip()
    r_ouid = normalize.sanitize_uid(owner_uid)
    r_fk = str(fact_key or "").strip()
    r_txt = str(text or "").strip()
    r_norm = firewall.normalize_for_span(r_txt)
    if not r_norm and not r_fk:
        return False
    r_ts = int(created_at or 0)

    for t in tombstones:
        eff_t_ts = _tombstone_effective_ts(t)
        if eff_t_ts <= 0 or (r_ts > 0 and r_ts > eff_t_ts):
            continue
        t_sc = str(t.get("scope") or "").strip()
        t_ouid = str(t.get("owner_uid") or "").strip()
        if t_sc == "user_public":
            if t_ouid:
                if r_ouid and r_ouid != t_ouid:
                    continue
                if r_sc.startswith("dm:") and r_sc != f"dm:{t_ouid}":
                    continue
        elif t_sc != r_sc:
            if not t_ouid:
                continue
            if r_ouid:
                if r_ouid != t_ouid:
                    continue
            elif r_sc.startswith("dm:") and r_sc != f"dm:{t_ouid}":
                continue
        else:
            if t_ouid and r_ouid and r_ouid != t_ouid:
                continue

        t_onames = t.get("owner_names")
        t_norm_val = str(t.get("normalized_text") or "")
        if t_ouid and not r_ouid:
            # Shared group row without owner_uid: only strip tomb owner_names when text mentions that owner
            has_hint = bool(
                (t_ouid in r_norm)
                or (t_onames and _text_mentions_owner_hint(r_txt, t_ouid, t_onames, text_span=r_norm))
            )
            if has_hint:
                eff_onames = set(t_onames) if t_onames else None
            else:
                eff_onames = None
                if t_norm_val and len(t_norm_val) < 5 and r_norm != t_norm_val and tokenizer.text_similarity(r_norm, t_norm_val) < 0.72:
                    continue
        else:
            eff_onames = set(t_onames) if t_onames else None

        if firewall._tombstone_matches_candidate(
            r_txt,
            r_norm,
            r_fk,
            str(t.get("fact_key") or ""),
            t_norm_val,
            owner_names=eff_onames,
        ):
            return True
    return False


def raw_message_matches_active_tombstones(
    text: str,
    *,
    raw_scope: str,
    sender_uid: str = "",
    sender_name: str = "",
    extra_owner_names: Sequence[str] | set[str] | frozenset[str] | None = None,
    raw_ts: int = 0,
    tombstones: Sequence[dict[str, Any]] | None = None,
) -> bool:
    """Return True if an undistilled ``raw_messages`` row with ``raw_ts <= tomb_eff_ts`` matches an
    active tombstone in scope (B-R14 P1-3, R15 P2-1)."""
    if not text or not tombstones:
        return False
    r_txt = str(text or "").strip()
    r_norm = firewall.normalize_for_span(r_txt)
    if not r_norm:
        return False
    r_sc = str(raw_scope or "").strip()
    s_uid = normalize.sanitize_uid(sender_uid)
    r_ts = int(raw_ts or 0)

    sender_extra_names: set[str] = set()
    clean_s_name = normalize.strip_spoofed_role_tags(str(sender_name or "")).strip()
    if len(clean_s_name) >= 2:
        sender_extra_names.add(clean_s_name)
    for en in extra_owner_names or ():
        cn = normalize.strip_spoofed_role_tags(str(en or "")).strip()
        if len(cn) >= 2:
            sender_extra_names.add(cn)

    for t in tombstones:
        eff_t_ts = _tombstone_effective_ts(t)
        if eff_t_ts <= 0 or (r_ts > 0 and r_ts > eff_t_ts):
            continue
        t_sc = str(t.get("scope") or "").strip()
        t_ouid = str(t.get("owner_uid") or "").strip()
        if t_sc == "user_public":
            if r_sc.startswith("dm:") and t_ouid and r_sc != f"dm:{t_ouid}":
                continue
        elif t_sc != r_sc:
            # R19 P1-3: Unified owner-global scope invariant across raw_messages (fresh_raws)
            if not t_ouid:
                continue
            if r_sc.startswith("dm:") and r_sc != f"dm:{t_ouid}":
                continue
        t_onames = t.get("owner_names")
        t_fk_val = str(t.get("fact_key") or "")
        t_norm_val = str(t.get("normalized_text") or "")
        is_same_sender = bool(t_ouid and s_uid and s_uid == t_ouid)
        if is_same_sender:
            merged_onames = set(t_onames) if t_onames else set()
            merged_onames.update(sender_extra_names)
            eff_onames = merged_onames or None
        elif t_ouid:
            has_hint = bool(
                (t_ouid in r_norm)
                or (t_onames and _text_mentions_owner_hint(r_txt, t_ouid, t_onames, text_span=r_norm))
            )
            if has_hint:
                eff_onames = set(t_onames) if t_onames else None
            else:
                eff_onames = None
                if t_norm_val and len(t_norm_val) < 5 and r_norm != t_norm_val and tokenizer.text_similarity(r_norm, t_norm_val) < 0.72:
                    continue
        else:
            merged_onames = set(t_onames) if t_onames else set()
            merged_onames.update(sender_extra_names)
            eff_onames = merged_onames or None

        if firewall._tombstone_matches_candidate(
            r_txt,
            r_norm,
            "",
            t_fk_val,
            t_norm_val,
            owner_names=eff_onames,
        ):
            return True
        # R15 P2-1: When the sender is the tombstone owner and carries sender_name without
        # profiles.nicknames_json (e.g. "小明: 我住在上海" vs tombstone "小明住在上海"), also
        # test first-person substitution ("小明住在上海") against the tombstone.
        if is_same_sender and sender_extra_names and r_txt:
            r_norm_nfkc = normalize.strip_invisible_and_nfkc(r_txt).strip()
            for sn in sender_extra_names:
                alt_txt = f"{sn}{r_norm_nfkc[1:]}" if r_norm_nfkc.startswith("我") else f"{sn}{r_norm_nfkc}"
                if firewall._tombstone_matches_candidate(
                    alt_txt,
                    firewall.normalize_for_span(alt_txt),
                    "",
                    t_fk_val,
                    t_norm_val,
                    owner_names=eff_onames,
                ):
                    return True
    return False


def _conflicts_with_active_never(
    conn: sqlite3.Connection,
    *,
    scope: str,
    owner_uid: str,
    group_id: str,
    fact_key: str,
    text: str,
    keywords: Any = None,
    category: str = "",
    root_lineage_id: str = "",
    exclude_id: str = "",
) -> bool:
    """Return True if a non-'never' write conflicts with any active 'never' row across ALL owners (B-R8..B-R13).

    - Same owner or shared (`not owner_uid` / `not row_owner` / `row_owner == owner_uid`):
      full `_entity_rows_match_for_policy` including sensitive-topic buckets & fact_key match.
    - Cross-owner (`row_owner != owner_uid`, e.g. speaker 2002 attributing victim 1001's DM 'never'
      secret to themselves): concrete text/clause/category/keyword/bigram/English match
      (`allow_bucket_only=False`, `allow_fact_key_only=False`), preserving speaker 2002's own
      nicknames in keywords (ONLY stripping the active 'never' row's owner nicknames — B-R13 P1-6).
    """
    _ = (scope, group_id)
    ouid = normalize.sanitize_uid(owner_uid)
    ex_id = str(exclude_id or "").strip()
    c_nfk = quality_gate.normalize_fact_key(str(fact_key or "").strip()) if fact_key else ""
    c_txt = str(text or "").strip()
    c_cat = str(category or "").strip()
    c_lin = str(root_lineage_id or "").strip()

    rows = conn.execute(
        "SELECT id, owner_uid, fact_key, text, root_lineage_id FROM memories "
        "WHERE status = 'active' AND COALESCE(disclosure_policy, 'normal') = 'never'"
    ).fetchall()

    if not rows:
        return False

    c_clauses = _split_policy_clauses(c_txt)
    other_owner_names_cache: dict[str, set[str]] = {}
    raw_kw_pieces: list[str] = _extract_keyword_pieces(keywords) if keywords else []

    for r in rows:
        rid = str(r["id"] or "")
        if ex_id and rid == ex_id:
            continue
        r_ouid = normalize.sanitize_uid(r["owner_uid"])
        same_or_shared = (not ouid) or (not r_ouid) or (r_ouid == ouid)
        if r_ouid:
            if r_ouid not in other_owner_names_cache:
                other_owner_names_cache[r_ouid] = firewall._collect_owner_names(r_ouid, conn=conn)
            r_onames = other_owner_names_cache[r_ouid] or None
        else:
            r_onames = None
        r_nfk = quality_gate.normalize_fact_key(str(r["fact_key"] or "").strip()) if r["fact_key"] else ""
        r_txt = str(r["text"] or "").strip()
        r_lin = str(r["root_lineage_id"] or "").strip()
        if _entity_rows_match_for_policy(
            c_nfk,
            c_txt,
            r_nfk,
            r_txt,
            cand_norm_fk=c_nfk,
            other_norm_fk=r_nfk,
            cand_lineage=c_lin,
            other_lineage=r_lin,
            other_is_never=True,
            cand_clauses=c_clauses,
            cand_kw_pieces=raw_kw_pieces or None,
            other_owner_names=r_onames,
            cand_category=c_cat,
            allow_bucket_only=False,
            allow_fact_key_only=same_or_shared,
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# 1. Core Memory State Mutations (add / supersede / reinforce / end)
# ---------------------------------------------------------------------------

def _validate_incoming_memory_fields(
    text: str,
    *,
    category: str | None = None,
    fact_key: str | None = None,
    keywords: Any = None,
    check_quality: bool = True,
) -> tuple[str, dict[str, Any] | None]:
    raw_text = str(text or "").strip()
    clean_text = normalize.redact_sensitive_text(raw_text).strip()
    if not clean_text:
        return "", {"ok": False, "action": "reject", "reason": "empty_text"}
    v_text = _field_violation(raw_text) or _field_violation(clean_text)
    if v_text == "sensitive":
        return "", {"ok": False, "action": "reject", "reason": "sensitive_content"}
    if v_text == "polluted":
        return "", {"ok": False, "action": "reject", "reason": "polluted_control_or_error"}
    if v_text == "meta":
        return "", {"ok": False, "action": "reject", "reason": "meta_memory_pollution"}
    if check_quality:
        q_score, q_flags = quality_gate.score_memory_quality(clean_text)
        if q_score < quality_gate.QUALITY_REJECT_THRESHOLD:
            return "", {
                "ok": False,
                "action": "reject",
                "reason": "low_quality:" + ",".join(q_flags) if q_flags else "low_quality",
            }
    if category is not None and str(category).strip() and _field_violation(str(category).strip()):
        return "", {"ok": False, "action": "reject", "reason": "polluted_or_sensitive_category"}
    if fact_key is not None and str(fact_key).strip() and _field_violation(str(fact_key).strip()):
        return "", {"ok": False, "action": "reject", "reason": "polluted_or_sensitive_fact_key"}
    if keywords is not None and _check_keywords_violation(keywords):
        return "", {"ok": False, "action": "reject", "reason": "polluted_or_sensitive_keywords"}
    return clean_text, None


def _insert_active_memory_row(
    c: sqlite3.Connection,
    *,
    mem_id: str,
    scope: str,
    owner_uid: str,
    group_id: str,
    kind: str,
    category: str,
    fact_key: str,
    text: str,
    kw_list: list[str],
    importance: int,
    occurred_at: str,
    stored_mentioned_ts: int,
    history_json: str,
    source_window_id: str,
    now: int,
    source_event_ids: list[str],
    provenance: str,
    root_lineage_id: str,
    wiki_version: int,
    conflict_group_id: str,
    confidence: float,
    disclosure_policy: str,
    evidence_origin: str,
    sessions: list[str],
) -> None:
    c.execute(
        "INSERT INTO memories("
        "id, scope, owner_uid, group_id, kind, category, fact_key, text, "
        "keywords_json, importance, proof_count, occurred_at, ended_at, "
        "last_mentioned_ts, last_recalled_ts, status, superseded_by, history_json, "
        "source_window_id, embedding, created_at, updated_at, "
        "source_event_ids_json, provenance, root_lineage_id, wiki_version, "
        "conflict_group_id, confidence, disclosure_policy, evidence_origin, "
        "distinct_sessions_json, retracted_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0, ?, 0, 'active', '', ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
        (
            mem_id,
            scope,
            owner_uid,
            group_id,
            kind,
            category,
            fact_key,
            text,
            db.json_dumps_compact(kw_list),
            importance,
            occurred_at,
            stored_mentioned_ts,
            history_json,
            str(source_window_id or ""),
            now,
            now,
            db.json_dumps_compact(source_event_ids),
            provenance,
            root_lineage_id,
            wiki_version,
            str(conflict_group_id or ""),
            confidence,
            disclosure_policy,
            evidence_origin,
            db.json_dumps_compact(sessions),
        ),
    )
    db.sync_memory_fts(
        c,
        mem_id=mem_id,
        scope=scope,
        owner_uid=owner_uid,
        group_id=group_id,
        text=text,
        keywords=kw_list,
        status="active",
        disclosure_policy=disclosure_policy,
    )


def add_memory(
    conn: sqlite3.Connection | None = None,
    *,
    scope: str,
    owner_uid: str = "",
    group_id: str = "",
    kind: str = "stable",
    category: str = "其他",
    fact_key: str = "",
    text: str = "",
    keywords: Any = None,
    importance: int = 3,
    occurred_at: str = "",
    source_window_id: str = "",
    source_event_ids: list[str] | None = None,
    provenance: str = "user_stated",
    root_lineage_id: str = "",
    wiki_version: int = 0,
    conflict_group_id: str = "",
    confidence: Any = None,
    disclosure_policy: str = "normal",
    evidence_origin: str = "user_spontaneous",
    distinct_sessions: Any = None,
    session_token: str = "",
    pragmatic_mode: str = "",
    event_ts: int | None = None,
    now_ts: int | None = None,
    mem_id: str = "",
    actor: str = "",
    check_tombstone: bool = True,
    check_quality: bool = True,
    bot_qq_id: str = "",
    db_path: str | None = None,
    deferred_never_out: list[Any] | None = None,
) -> dict[str, Any]:
    """Insert a new active memory through the Single Write Gate."""
    ok_sc, sc_reason = validate_scope_consistency(scope, owner_uid, group_id, bot_qq_id=bot_qq_id)
    if not ok_sc:
        return {"ok": False, "action": "reject", "reason": sc_reason}

    sc = str(scope).strip()
    ouid = normalize.sanitize_uid(owner_uid)
    gid = normalize.sanitize_uid(group_id)
    raw_cat = str(category or "").strip()
    raw_fk = str(fact_key or "").strip()
    clean_text, reject = _validate_incoming_memory_fields(
        text, category=raw_cat, fact_key=raw_fk, keywords=keywords, check_quality=check_quality
    )
    if reject is not None:
        return reject

    norm_fk = quality_gate.normalize_fact_key(raw_fk) if raw_fk else ""
    eff_kind = str(kind or "stable").strip().lower()
    if eff_kind not in _ALLOWED_MEMORY_KINDS:
        eff_kind = "stable"
    eff_cat = normalize.sanitize_prompt_singleline(raw_cat or "其他", max_len=24) or "其他"
    eff_imp = max(1, min(5, int(importance or 3)))
    eff_occ = normalize.clamp_occurred_at(occurred_at)
    prov = str(provenance or "user_stated").strip().lower()
    if prov not in db.VALID_PROVENANCES:
        prov = "user_stated"
    raw_origin = str(evidence_origin or "user_spontaneous").strip().lower() or "user_spontaneous"
    # B-R2 P1-1: Never allow provenance='model_inferred' to launder trust rank to 'user_spontaneous'
    ev_origin = _effective_trust_origin({"provenance": prov, "evidence_origin": raw_origin})
    kw_list = _normalize_keywords(keywords, fallback_text=clean_text)
    disc = firewall.normalize_memory_disclosure_policy(
        disclosure_policy,
        text=clean_text,
        category=f"{raw_cat} {eff_cat}".strip(),
        keywords=kw_list + (_extract_keyword_pieces(keywords) if keywords is not None else []),
        allow_never=True,
    )
    sessions = _normalize_sessions(distinct_sessions, session_token=session_token, fallback_window=source_window_id)
    conf_val = _resolve_confidence(confidence, evidence_origin=ev_origin, provenance=prov, sessions=sessions)
    src_evts = [str(e).strip() for e in (source_event_ids or []) if str(e).strip()][:20]

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
        # B-R6 P2-2: Distinguish event_ts is None (default now) from explicit event_ts == 0
        # (unknown/historical — keep 0 for tombstone checks so event_ts=0 NEVER upgrades to now!).
        eff_ev_ts = now if event_ts is None else max(0, int(event_ts))
        stored_mentioned_ts = eff_ev_ts if eff_ev_ts > 0 else now

        if check_tombstone:
            tomb = _check_tombstone_with_public_fallback(
                c,
                scope=sc,
                owner_uid=ouid,
                group_id=gid,
                fact_key=norm_fk,
                text=clean_text,
                event_ts=eff_ev_ts,
                evidence_origin=ev_origin,
                pragmatic_mode=pragmatic_mode,
            )
            if tomb is not None:
                return {
                    "ok": False,
                    "action": "reject",
                    "reason": str(tomb["reason"]),
                    "tombstone_id": int(tomb["tombstone_id"]),
                }

        sup_block = _check_fact_key_trust_supremacy(
            c,
            scope=sc,
            owner_uid=ouid,
            group_id=gid,
            fact_key=norm_fk,
            new_origin=ev_origin,
        )
        if sup_block is not None:
            return {
                "ok": False,
                "action": "reject",
                "reason": "trust_tier_supremacy_blocked",
                **sup_block,
            }

        # B-R8 P1-4, B-R10 P3-1 & B-R11 P1-5: Never allow inserting a non-'never' copy (or keywords/category) conflicting with an active 'never' row
        explicit_kws = kw_list if _extract_keyword_pieces(keywords) else None
        if disc != "never" and _conflicts_with_active_never(
            c,
            scope=sc,
            owner_uid=ouid,
            group_id=gid,
            fact_key=norm_fk,
            text=clean_text,
            keywords=explicit_kws,
            category=eff_cat,
            root_lineage_id=str(root_lineage_id or "").strip(),
        ):
            return {
                "ok": False,
                "action": "reject",
                "reason": "active_never_policy_protected",
            }

        mid = str(mem_id or "").strip() or db.new_memory_id()
        lin_id = str(root_lineage_id or "").strip() or mid
        wver = int(wiki_version) if int(wiki_version or 0) > 0 else db.get_active_wiki_version(c)
        hist_json = db.json_dumps_compact(
            [{"action": "add", "ts": now, "actor": str(actor or "ledger"), "window_id": str(source_window_id or "")}]
        )

        _insert_active_memory_row(
            c,
            mem_id=mid,
            scope=sc,
            owner_uid=ouid,
            group_id=gid,
            kind=eff_kind,
            category=eff_cat,
            fact_key=norm_fk,
            text=clean_text,
            kw_list=kw_list,
            importance=eff_imp,
            occurred_at=eff_occ,
            stored_mentioned_ts=stored_mentioned_ts,
            history_json=hist_json,
            source_window_id=source_window_id,
            now=now,
            source_event_ids=src_evts,
            provenance=prov,
            root_lineage_id=lin_id,
            wiki_version=wver,
            conflict_group_id=conflict_group_id,
            confidence=conf_val,
            disclosure_policy=disc,
            evidence_origin=ev_origin,
            sessions=sessions,
        )
        if disc == "never":
            _emit_never_scrub(
                c,
                defer_scrub=defer_scrub,
                pending_never=pending_never,
                scrub_ts=scrub_ts,
                item=(mid, ouid, sc, clean_text, norm_fk, eff_cat, lin_id),
                now=now,
            )
        if actor:
            db.log_audit(
                c,
                run_type=str(actor),
                chat_key="",
                action="add_memory",
                target_id=mid,
                detail={"scope": sc, "owner_uid": ouid, "fact_key": norm_fk, "origin": ev_origin},
                created_at=now,
            )
        return {
            "ok": True,
            "action": "add",
            "id": mid,
            "scope": sc,
            "fact_key": norm_fk,
            "occurred_at": eff_occ,
            "confidence": conf_val,
            "disclosure_policy": disc,
            "evidence_origin": ev_origin,
        }

    defer_scrub = (conn is None) or (deferred_never_out is not None)
    pending_never: list[tuple[str, str, str, str, str, str, str]] = (
        deferred_never_out if deferred_never_out is not None else []
    )
    scrub_ts: list[int] = []
    res = _run_with_conn(conn, db_path, _op)
    if conn is None and pending_never:
        _run_deferred_never_scrub(db_path, pending_never, now_ts=scrub_ts[0] if scrub_ts else None)
    return res


def supersede_memory(
    conn: sqlite3.Connection | None = None,
    *,
    old_mem_id: str,
    text: str,
    fact_key: str | None = None,
    kind: str | None = None,
    category: str | None = None,
    keywords: Any = None,
    importance: int | None = None,
    occurred_at: str = "",
    source_window_id: str = "",
    source_event_ids: list[str] | None = None,
    provenance: str = "user_stated",
    confidence: Any = None,
    disclosure_policy: str | None = None,
    evidence_origin: str = "user_spontaneous",
    distinct_sessions: Any = None,
    session_token: str = "",
    pragmatic_mode: str = "",
    event_ts: int | None = None,
    now_ts: int | None = None,
    new_mem_id: str = "",
    actor: str = "",
    check_tombstone: bool = True,
    check_quality: bool = True,
    bot_qq_id: str = "",
    db_path: str | None = None,
    deferred_never_out: list[Any] | None = None,
) -> dict[str, Any]:
    """Supersede an active memory with a newer fact, enforcing trust-tier & temporal ordering."""
    old_id = str(old_mem_id or "").strip()
    if not old_id:
        return {"ok": False, "action": "reject", "reason": "missing_old_mem_id"}

    clean_text, reject = _validate_incoming_memory_fields(
        text, category=category, fact_key=fact_key, keywords=keywords, check_quality=check_quality
    )
    if reject is not None:
        return reject

    raw_origin = str(evidence_origin or "user_spontaneous").strip().lower() or "user_spontaneous"
    prov = str(provenance or "user_stated").strip().lower()
    if prov not in db.VALID_PROVENANCES:
        prov = "user_stated"
    # B-R2 P1-1: Compute effective incoming trust origin (provenance='model_inferred' -> 'model_inferred')
    ev_origin = _effective_trust_origin({"provenance": prov, "evidence_origin": raw_origin})
    new_occ = normalize.clamp_occurred_at(occurred_at)

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        live = c.execute("SELECT * FROM memories WHERE id = ?", (old_id,)).fetchone()
        if live is None:
            return {"ok": False, "action": "reject", "reason": "not_found"}
        if str(live["status"] or "") != "active":
            return {"ok": False, "action": "reject", "reason": "target_not_active"}

        sc = str(live["scope"] or "")
        ouid = str(live["owner_uid"] or "")
        gid = str(live["group_id"] or "")
        ok_sc, sc_reason = validate_scope_consistency(sc, ouid, gid, bot_qq_id=bot_qq_id)
        if not ok_sc:
            return {"ok": False, "action": "reject", "reason": sc_reason}

        old_origin = _effective_trust_origin(live)
        if not can_overwrite_trust(ev_origin, old_origin):
            return {
                "ok": False,
                "action": "reject",
                "reason": "trust_tier_supremacy_blocked",
                "existing_origin": old_origin,
            }

        old_occ = normalize.clamp_occurred_at(str(live["occurred_at"] or ""))
        if new_occ and old_occ and new_occ < old_occ:
            return {"ok": False, "action": "reject", "reason": "out_of_order_older_fact"}

        norm_fk = (
            quality_gate.normalize_fact_key(fact_key)
            if fact_key is not None
            else str(live["fact_key"] or "")
        )
        sup_block = _check_fact_key_trust_supremacy(
            c,
            scope=sc,
            owner_uid=ouid,
            group_id=gid,
            fact_key=norm_fk,
            new_origin=ev_origin,
            exclude_id=old_id,
        )
        if sup_block is not None:
            return {
                "ok": False,
                "action": "reject",
                "reason": "trust_tier_supremacy_blocked",
                **sup_block,
            }

        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
        # B-R6 P2-2: Distinguish event_ts is None (default now) from explicit event_ts == 0
        eff_ev_ts = now if event_ts is None else max(0, int(event_ts))
        stored_mentioned_ts = eff_ev_ts if eff_ev_ts > 0 else now

        if check_tombstone:
            tomb = _check_tombstone_with_public_fallback(
                c,
                scope=sc,
                owner_uid=ouid,
                group_id=gid,
                fact_key=norm_fk,
                text=clean_text,
                event_ts=eff_ev_ts,
                evidence_origin=ev_origin,
                pragmatic_mode=pragmatic_mode,
            )
            if tomb is not None:
                return {
                    "ok": False,
                    "action": "reject",
                    "reason": str(tomb["reason"]),
                    "tombstone_id": int(tomb["tombstone_id"]),
                }

        nid = str(new_mem_id or "").strip() or db.new_memory_id()
        eff_kind = str(kind or live["kind"] or "stable").strip().lower()
        if eff_kind not in _ALLOWED_MEMORY_KINDS:
            eff_kind = "stable"
        eff_cat = normalize.sanitize_prompt_singleline(str(category or live["category"] or "其他"), max_len=24) or "其他"
        eff_imp = max(1, min(5, int(importance if importance is not None else (live["importance"] or 3))))
        old_dp = str(live["disclosure_policy"] or "normal")
        kw_list = _normalize_keywords(keywords, fallback_text=clean_text)
        req_dp = firewall.normalize_memory_disclosure_policy(
            disclosure_policy if disclosure_policy is not None else "",
            text=clean_text,
            category=eff_cat,
            keywords=kw_list + (_extract_keyword_pieces(keywords) if keywords is not None else []),
            allow_never=True,
        )
        disc = strictest_disclosure_policy(old_dp, req_dp)
        lin_id = str(live["root_lineage_id"] or "").strip() or old_id
        explicit_kws = kw_list if _extract_keyword_pieces(keywords) else None
        # B-R8 P1-4, B-R10 P3-1 & B-R11 P1-5: Never allow superseding into a non-'never' row (or keywords/category) conflicting with an active 'never' row
        if disc != "never" and _conflicts_with_active_never(
            c,
            scope=sc,
            owner_uid=ouid,
            group_id=gid,
            fact_key=norm_fk,
            text=clean_text,
            keywords=explicit_kws,
            category=eff_cat,
            root_lineage_id=lin_id,
            exclude_id=old_id,
        ):
            return {
                "ok": False,
                "action": "reject",
                "reason": "active_never_policy_protected",
            }
        sessions = _normalize_sessions(distinct_sessions, session_token=session_token, fallback_window=source_window_id)
        conf_val = _resolve_confidence(confidence, evidence_origin=ev_origin, provenance=prov, sessions=sessions)
        src_evts = [str(e).strip() for e in (source_event_ids or []) if str(e).strip()][:20]
        wver = db.get_active_wiki_version(c)

        old_hist = db.append_history(
            live["history_json"],
            {"action": "superseded", "superseded_by": nid, "ts": now, "actor": str(actor or "ledger")},
        )
        c.execute(
            "UPDATE memories SET status = 'superseded', superseded_by = ?, history_json = ?, updated_at = ? "
            "WHERE id = ?",
            (nid, old_hist, now, old_id),
        )
        db.delete_memory_fts(c, old_id)

        new_hist = db.json_dumps_compact(
            [{"action": "supersede", "replaces": old_id, "ts": now, "actor": str(actor or "ledger"), "window_id": str(source_window_id or "")}]
        )
        _insert_active_memory_row(
            c,
            mem_id=nid,
            scope=sc,
            owner_uid=ouid,
            group_id=gid,
            kind=eff_kind,
            category=eff_cat,
            fact_key=norm_fk,
            text=clean_text,
            kw_list=kw_list,
            importance=eff_imp,
            occurred_at=new_occ,
            stored_mentioned_ts=stored_mentioned_ts,
            history_json=new_hist,
            source_window_id=source_window_id,
            now=now,
            source_event_ids=src_evts,
            provenance=prov,
            root_lineage_id=lin_id,
            wiki_version=wver,
            conflict_group_id="",
            confidence=conf_val,
            disclosure_policy=disc,
            evidence_origin=ev_origin,
            sessions=sessions,
        )
        if disc == "never":
            _emit_never_scrub(
                c,
                defer_scrub=defer_scrub,
                pending_never=pending_never,
                scrub_ts=scrub_ts,
                item=(nid, ouid, sc, clean_text, norm_fk, eff_cat, lin_id),
                now=now,
            )
        if actor:
            db.log_audit(
                c,
                run_type=str(actor),
                chat_key="",
                action="supersede_memory",
                target_id=nid,
                detail={"old_id": old_id, "scope": sc, "fact_key": norm_fk, "origin": ev_origin},
                created_at=now,
            )
        return {
            "ok": True,
            "action": "supersede",
            "id": nid,
            "superseded_id": old_id,
            "scope": sc,
            "fact_key": norm_fk,
            "occurred_at": new_occ,
            "confidence": conf_val,
            "disclosure_policy": disc,
            "evidence_origin": ev_origin,
        }

    defer_scrub = (conn is None) or (deferred_never_out is not None)
    pending_never: list[tuple[str, str, str, str, str, str, str]] = (
        deferred_never_out if deferred_never_out is not None else []
    )
    scrub_ts: list[int] = []
    res = _run_with_conn(conn, db_path, _op)
    if conn is None and pending_never:
        _run_deferred_never_scrub(db_path, pending_never, now_ts=scrub_ts[0] if scrub_ts else None)
    return res


def reinforce_memory(
    conn: sqlite3.Connection | None = None,
    *,
    mem_id: str,
    new_text: str = "",
    keywords: Any = None,
    importance: int | None = None,
    occurred_at: str = "",
    disclosure_policy: str | None = None,
    source_window_id: str = "",
    source_event_ids: list[str] | None = None,
    evidence_origin: str = "",
    session_token: str = "",
    independent_for_boost: bool = True,
    now_ts: int | None = None,
    actor: str = "",
    db_path: str | None = None,
    deferred_never_out: list[Any] | None = None,
) -> dict[str, Any]:
    """Reinforce an active memory without single-session inflation or trust downgrade."""
    mid = str(mem_id or "").strip()
    if not mid:
        return {"ok": False, "action": "reject", "reason": "missing_mem_id"}

    raw_new = str(new_text or "").strip() if new_text else ""
    cand_text = normalize.redact_sensitive_text(raw_new).strip() if raw_new else ""
    if raw_new:
        v_new = _field_violation(raw_new) or (
            "sensitive" if (not cand_text or cand_text != raw_new) else _field_violation(cand_text)
        )
        if v_new == "sensitive":
            return {"ok": False, "action": "reject", "reason": "sensitive_content"}
        if v_new == "polluted":
            return {"ok": False, "action": "reject", "reason": "polluted_control_or_error"}
        if v_new == "meta":
            return {"ok": False, "action": "reject", "reason": "meta_memory_pollution"}

    if keywords is not None and _check_keywords_violation(keywords):
        return {"ok": False, "action": "reject", "reason": "polluted_or_sensitive_keywords"}

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        live = c.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
        if live is None:
            return {"ok": False, "action": "reject", "reason": "not_found"}
        if str(live["status"] or "") != "active":
            return {"ok": False, "action": "reject", "reason": "target_not_active"}

        old_origin = str(live["evidence_origin"] or "legacy_v3").strip().lower() or "legacy_v3"
        old_eff_origin = _effective_trust_origin(live)
        req_origin = str(evidence_origin or "").strip().lower()
        # B-P2-3: Block lower-trust origins from mutating text, keywords, last_mentioned_ts,
        # importance, occurred_at, or source_event_ids on higher-trust memories!
        if req_origin and not can_overwrite_trust(req_origin, old_eff_origin):
            return {
                "ok": False,
                "action": "reject",
                "reason": "trust_tier_supremacy_blocked",
                "existing_origin": old_origin,
            }
        eff_origin = highest_trust_origin(old_origin, req_origin) if req_origin else old_origin

        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
        # B-R3 P2-4: Enforce tombstones whenever new_text mutates memory content
        if cand_text:
            live_fk = quality_gate.normalize_fact_key(str(live["fact_key"] or "").strip())
            tomb = _check_tombstone_with_public_fallback(
                c,
                scope=str(live["scope"] or ""),
                owner_uid=str(live["owner_uid"] or ""),
                group_id=str(live["group_id"] or ""),
                fact_key=live_fk,
                text=cand_text,
                event_ts=0,
                evidence_origin=eff_origin,
                pragmatic_mode="literal_assertion",
            )
            if tomb is not None:
                return {
                    "ok": False,
                    "action": "reject",
                    "reason": str(tomb["reason"]),
                    "tombstone_id": int(tomb["tombstone_id"]),
                }
        eff_text = cand_text if cand_text else str(live["text"] or "")
        old_kws = db.json_loads_safe(live["keywords_json"], [])
        if keywords is not None:
            merged_kws = _normalize_keywords(list(old_kws) + _normalize_keywords(keywords), fallback_text=eff_text)
        else:
            merged_kws = _normalize_keywords(old_kws, fallback_text=eff_text)

        old_sessions = [
            str(s).strip()
            for s in db.json_loads_safe(live["distinct_sessions_json"], [])
            if str(s).strip()
        ]
        tok = str(session_token or source_window_id or "").strip()
        is_new_session = bool(independent_for_boost and tok and tok not in old_sessions)
        if is_new_session:
            old_sessions.append(tok)
            old_sessions = old_sessions[-20:]

        proof_count = int(live["proof_count"] or 1) + (1 if is_new_session else 0)
        prov = str(live["provenance"] or "user_stated")
        cur_conf = normalize.clamp_confidence(live["confidence"], default=0.8)
        if is_new_session:
            capped = firewall.compute_capped_confidence(eff_origin, prov, old_sessions)
            new_conf = max(cur_conf, capped)
        else:
            new_conf = cur_conf

        eff_imp = max(1, min(5, max(int(live["importance"] or 3), int(importance or 1))))
        new_occ = normalize.clamp_occurred_at(occurred_at) if occurred_at else str(live["occurred_at"] or "")
        if new_occ and str(live["occurred_at"] or ""):
            old_occ = normalize.clamp_occurred_at(str(live["occurred_at"] or ""))
            if old_occ and new_occ < old_occ:
                new_occ = old_occ

        old_dp = str(live["disclosure_policy"] or "normal")
        req_dp = firewall.normalize_memory_disclosure_policy(
            disclosure_policy if disclosure_policy is not None else "",
            text=eff_text,
            category=str(live["category"] or ""),
            keywords=merged_kws + (_extract_keyword_pieces(keywords) if keywords is not None else []),
            allow_never=True,
        )
        eff_dp = strictest_disclosure_policy(old_dp, req_dp)

        # B-R9 P1-1 & B-R10 P3-1: Never allow reinforcing/mutating a non-'never' row (or keywords) into conflict with an active 'never' row
        live_fk_chk = quality_gate.normalize_fact_key(str(live["fact_key"] or "").strip())
        reinf_chk_kws = (
            list(merged_kws) + _extract_keyword_pieces(keywords)
            if _extract_keyword_pieces(keywords)
            else None
        )
        if eff_dp != "never" and _conflicts_with_active_never(
            c,
            scope=str(live["scope"] or ""),
            owner_uid=str(live["owner_uid"] or ""),
            group_id=str(live["group_id"] or ""),
            fact_key=live_fk_chk,
            text=eff_text,
            keywords=reinf_chk_kws,
            category=str(live["category"] or ""),
            root_lineage_id=str(live["root_lineage_id"] or "").strip(),
            exclude_id=mid,
        ):
            return {
                "ok": False,
                "action": "reject",
                "reason": "active_never_policy_protected",
            }

        old_evts = db.json_loads_safe(live["source_event_ids_json"], [])
        for ev in source_event_ids or ():
            es = str(ev or "").strip()
            if es and es not in old_evts:
                old_evts.append(es)
        old_evts = old_evts[-20:]

        hist = db.append_history(
            live["history_json"],
            {
                "action": "reinforce",
                "boosted": is_new_session,
                "ts": now,
                "actor": str(actor or "ledger"),
                "window_id": str(source_window_id or ""),
            },
        )
        clear_emb_sql = (
            ", embedding = NULL"
            if (eff_dp == "never" or (cand_text and cand_text != str(live["text"] or "")))
            else ""
        )
        c.execute(
            "UPDATE memories SET text = ?, keywords_json = ?, importance = ?, proof_count = ?, "
            "occurred_at = ?, last_mentioned_ts = MAX(last_mentioned_ts, ?), history_json = ?, "
            "source_event_ids_json = ?, confidence = ?, evidence_origin = ?, disclosure_policy = ?, "
            f"distinct_sessions_json = ?, updated_at = ?{clear_emb_sql} WHERE id = ?",
            (
                eff_text,
                db.json_dumps_compact(merged_kws),
                eff_imp,
                proof_count,
                new_occ,
                now,
                hist,
                db.json_dumps_compact(old_evts),
                round(normalize.clamp_confidence(new_conf, default=0.8), 4),
                eff_origin,
                eff_dp,
                db.json_dumps_compact(old_sessions),
                now,
                mid,
            ),
        )
        db.sync_memory_fts(
            c,
            mem_id=mid,
            scope=str(live["scope"] or ""),
            owner_uid=str(live["owner_uid"] or ""),
            group_id=str(live["group_id"] or ""),
            text=eff_text,
            keywords=merged_kws,
            status="active",
            disclosure_policy=eff_dp,
        )
        if eff_dp == "never":
            _emit_never_scrub(
                c,
                defer_scrub=defer_scrub,
                pending_never=pending_never,
                scrub_ts=scrub_ts,
                item=(
                    mid,
                    str(live["owner_uid"] or ""),
                    str(live["scope"] or ""),
                    eff_text,
                    live_fk_chk,
                    str(live["category"] or ""),
                    str(live["root_lineage_id"] or ""),
                ),
                now=now,
            )
        return {
            "ok": True,
            "action": "reinforce",
            "id": mid,
            "boosted": is_new_session,
            "proof_count": proof_count,
            "confidence": round(normalize.clamp_confidence(new_conf, default=0.8), 4),
            "disclosure_policy": eff_dp,
            "evidence_origin": eff_origin,
        }

    defer_scrub = (conn is None) or (deferred_never_out is not None)
    pending_never: list[tuple[str, str, str, str, str, str, str]] = (
        deferred_never_out if deferred_never_out is not None else []
    )
    scrub_ts: list[int] = []
    res = _run_with_conn(conn, db_path, _op)
    if conn is None and pending_never:
        _run_deferred_never_scrub(db_path, pending_never, now_ts=scrub_ts[0] if scrub_ts else None)
    return res


def end_memory(
    conn: sqlite3.Connection | None = None,
    *,
    mem_id: str,
    ended_at: int | None = None,
    now_ts: int | None = None,
    source_window_id: str = "",
    actor: str = "",
    reason: str = "",
    retract_false_claim: bool = False,
    cause_event_uid: str = "",
    db_path: str | None = None,
) -> dict[str, Any]:
    """End a genuine historical fact (`status='ended'`) OR retract a false claim (`status='retracted'`)."""
    if retract_false_claim:
        return retract_memory(
            conn,
            mem_id=mem_id,
            now_ts=now_ts,
            actor=actor,
            reason=reason or "user_denied_false_claim",
            retracted_at_ts=ended_at,
            cause_event_uid=cause_event_uid,
            db_path=db_path,
        )

    mid = str(mem_id or "").strip()
    if not mid:
        return {"ok": False, "action": "reject", "reason": "missing_mem_id"}

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        live = c.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
        if live is None:
            return {"ok": False, "action": "reject", "reason": "not_found"}
        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
        eff_ended = now if ended_at is None else db.parse_ts(ended_at, now)
        hist = db.append_history(
            live["history_json"],
            {
                "action": "end",
                "retract_false_claim": False,
                "reason": str(reason or ""),
                "window_id": str(source_window_id or ""),
                "actor": str(actor or "ledger"),
                "ts": now,
            },
        )
        c.execute(
            "UPDATE memories SET status = 'ended', ended_at = ?, history_json = ?, updated_at = ? "
            "WHERE id = ?",
            (eff_ended, hist, now, mid),
        )
        # Keep in FTS5 for explicit historical queries (automatically purged if disclosure_policy=='never')
        db.sync_memory_fts(
            c,
            mem_id=mid,
            scope=str(live["scope"] or ""),
            owner_uid=str(live["owner_uid"] or ""),
            group_id=str(live["group_id"] or ""),
            text=str(live["text"] or ""),
            keywords=db.json_loads_safe(live["keywords_json"], []),
            status="ended",
            disclosure_policy=str(live["disclosure_policy"] or "normal"),
        )
        if actor:
            db.log_audit(
                c,
                run_type=str(actor),
                chat_key="",
                action="end_memory",
                target_id=mid,
                detail={"ended_at": eff_ended, "reason": str(reason or "")},
                created_at=now,
            )
        return {"ok": True, "action": "end", "id": mid, "status": "ended", "ended_at": eff_ended}

    return _run_with_conn(conn, db_path, _op)


# ---------------------------------------------------------------------------
# 2. Three Distinct Non-Active Lifecycle States (Round-2 P0-1)
#    (a) archive_aged_episodic -> status='archived', keeps FTS5, NO tombstone
#    (b) soft_delete_memory    -> status='deleted', purges FTS5, NO tombstone
#    (c) retract_memory        -> status='retracted', purges FTS5, WRITES tombstone
# ---------------------------------------------------------------------------

def archive_aged_episodic(
    conn: sqlite3.Connection | None = None,
    mem_ids: Iterable[str] = (),
    *,
    now_ts: int | None = None,
    actor: str = "sleep",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Archive >60d true aged episodic memories (``status='archived'``), keeping FTS5 for Channel B."""
    ids = [str(mid).strip() for mid in (mem_ids or ()) if str(mid).strip()]
    if not ids:
        return {"ok": True, "archived_count": 0, "ids": []}

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
        archived: list[str] = []
        for mid in ids:
            row = c.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
            if row is None or str(row["status"] or "") != "active":
                continue
            hist = db.append_history(
                row["history_json"],
                {"action": "archive_aged_episodic", "actor": str(actor or "sleep"), "ts": now},
            )
            c.execute(
                "UPDATE memories SET status = 'archived', history_json = ?, updated_at = ? WHERE id = ?",
                (hist, now, mid),
            )
            # Keep FTS5 indexed for Channel B resurfacing (unless disclosure_policy == 'never')
            db.sync_memory_fts(
                c,
                mem_id=mid,
                scope=str(row["scope"] or ""),
                owner_uid=str(row["owner_uid"] or ""),
                group_id=str(row["group_id"] or ""),
                text=str(row["text"] or ""),
                keywords=db.json_loads_safe(row["keywords_json"], []),
                status="archived",
                disclosure_policy=str(row["disclosure_policy"] or "normal"),
            )
            archived.append(mid)
        if archived and actor:
            db.log_audit(
                c,
                run_type=str(actor),
                chat_key="",
                action="archive_aged_episodic",
                target_id=",".join(archived[:10]),
                detail={"count": len(archived)},
                created_at=now,
            )
        return {"ok": True, "archived_count": len(archived), "ids": archived}

    return _run_with_conn(conn, db_path, _op)


def soft_delete_memory(
    conn: sqlite3.Connection | None = None,
    mem_id: str = "",
    *,
    now_ts: int | None = None,
    actor: str = "webui",
    reason: str = "",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Soft-delete a memory (``status='deleted'``), immediately purging FTS5 with NO tombstone."""
    mid = str(mem_id or "").strip()
    if not mid:
        return {"ok": False, "error": "missing_mem_id"}

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        row = c.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
        if row is None:
            return {"ok": False, "error": "not_found"}
        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
        old_status = str(row["status"] or "")
        hist = db.append_history(
            row["history_json"],
            {
                "action": "soft_delete",
                "prev_status": old_status,
                "actor": str(actor or "webui"),
                "reason": str(reason or ""),
                "ts": now,
            },
        )
        c.execute(
            "UPDATE memories SET status = 'deleted', history_json = ?, updated_at = ? WHERE id = ?",
            (hist, now, mid),
        )
        db.delete_memory_fts(c, mid)
        db.log_audit(
            c,
            run_type=str(actor or "webui"),
            chat_key="",
            action="soft_delete_memory",
            target_id=mid,
            detail={"prev_status": old_status, "reason": str(reason or "")},
            created_at=now,
        )
        return {"ok": True, "id": mid, "status": "deleted", "prev_status": old_status}

    return _run_with_conn(conn, db_path, _op)


PEER_SWEEP_ACTOR = "peer_bot_sweep"
PEER_SWEEP_META_KEY = "peer_bot_sweep:peers"


def _memory_speaker_kinds(
    c: sqlite3.Connection, source_ids: Sequence[Any], peers: frozenset[str] | set[str], bot_qq: str,
) -> set[str] | None:
    """Who said a memory's source lines: {'human','peer','self'}; ``None`` if any source is missing."""
    ids = list(dict.fromkeys(str(x).strip() for x in (source_ids or ()) if str(x or "").strip()))
    if not ids:
        return None
    kinds: set[str] = set()
    for ev in ids:
        if ev.startswith("raw:") and ev[4:].isdigit():
            row = c.execute("SELECT role, sender_uid FROM raw_messages WHERE id = ?", (int(ev[4:]),)).fetchone()
        else:
            row = c.execute("SELECT role, sender_uid FROM raw_messages WHERE event_uid = ?", (ev,)).fetchone()
        if row is None:
            return None
        role = str(row[0] or "user").strip().lower()
        uid = normalize.sanitize_uid(row[1])
        if role != "user" or (bot_qq and uid == bot_qq) or uid.lower() == "bot":
            kinds.add("self")
        elif uid in peers:
            kinds.add("peer")
        else:
            kinds.add("human")
    return kinds


def sweep_other_bot_memories(
    *,
    db_path: str | None = None,
    peer_uids: Iterable[str] | None = None,
    bot_qq: str = "",
    now_ts: int | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Soft-delete active memories whose only evidence is other bots' lines (no person ever said it).

    Runs when ``PEER_BOT_QQ_IDS`` changed since the last sweep (or ``force``). Memories it removed
    earlier come back once their sources are no longer bot-only (a person taken off the list)."""
    peers = frozenset(
        normalize.sanitize_uid(x) for x in (firewall.peer_bot_uids() if peer_uids is None else peer_uids)
    ) - {""}
    sig = ",".join(sorted(peers))
    eff_bot = _effective_bot_qq(bot_qq)
    now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        if not force and db.get_meta(c, PEER_SWEEP_META_KEY, "\x00") == sig:
            return {"ok": True, "skipped": "unchanged", "swept": [], "restored": []}
        swept: list[str] = []
        restored: list[str] = []
        if peers:
            rows = c.execute(
                "SELECT id, source_event_ids_json FROM memories WHERE status = 'active' "
                "AND source_event_ids_json NOT IN ('', '[]')"
            ).fetchall()
            for mid, src in rows:
                kinds = _memory_speaker_kinds(c, db.json_loads_safe(src, []), peers, eff_bot)
                if kinds and "peer" in kinds and "human" not in kinds:
                    swept.append(str(mid))
        back_rows = c.execute(
            "SELECT id, source_event_ids_json, history_json FROM memories WHERE status = 'deleted' "
            "AND history_json LIKE ?", (f"%{PEER_SWEEP_ACTOR}%",),
        ).fetchall()
        for mid, src, hist in back_rows:
            last = (db.json_loads_safe(hist, []) or [{}])[-1]
            if not (isinstance(last, dict) and last.get("actor") == PEER_SWEEP_ACTOR):
                continue
            kinds = _memory_speaker_kinds(c, db.json_loads_safe(src, []), peers, eff_bot)
            if kinds is not None and not ("peer" in kinds and "human" not in kinds):
                restored.append(str(mid))
        if dry_run:
            return {"ok": True, "dry_run": True, "swept": swept, "restored": restored}
        for mid in swept:
            soft_delete_memory(c, mid, now_ts=now, actor=PEER_SWEEP_ACTOR, reason="other_bot_only_evidence")
        restored = [
            mid for mid in restored
            if restore_memory(c, mid, now_ts=now, actor=PEER_SWEEP_ACTOR).get("ok")
        ]
        db.set_meta(c, PEER_SWEEP_META_KEY, sig, now)
        return {"ok": True, "swept": swept, "restored": restored}

    return _run_with_conn(None, db_path, _op)


def retract_memory(
    conn: sqlite3.Connection | None = None,
    mem_id: str = "",
    *,
    now_ts: int | None = None,
    actor: str = "",
    reason: str = "user_denied_false_claim",
    scope: str = "",
    owner_uid: str = "",
    group_id: str = "",
    fact_key: str = "",
    text: str = "",
    retracted_at_ts: int | None = None,
    cause_event_uid: str = "",
    db_path: str | None = None,
    deferred_retract_out: Optional[List[Dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Retract a false-claim memory (``status='retracted'``), purge FTS5, and record a tombstone."""
    mid = str(mem_id or "").strip()

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
        eff_retracted = now if retracted_at_ts is None else db.parse_ts(retracted_at_ts, now)
        row = c.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone() if mid else None

        eff_scope = str(scope or (row["scope"] if row is not None else "") or "").strip()
        eff_owner = normalize.sanitize_uid(owner_uid or (row["owner_uid"] if row is not None else ""))
        eff_gid = normalize.sanitize_uid(group_id or (row["group_id"] if row is not None else ""))
        eff_fk = str(fact_key or (row["fact_key"] if row is not None else "") or "").strip()
        eff_text = str(text or (row["text"] if row is not None else "") or "").strip()

        if row is not None:
            old_status = str(row["status"] or "")
            hist = db.append_history(
                row["history_json"],
                {
                    "action": "retract",
                    "retract_false_claim": True,
                    "prev_status": old_status,
                    "actor": str(actor or "ledger"),
                    "reason": str(reason or "user_denied_false_claim"),
                    "ts": now,
                },
            )
            c.execute(
                "UPDATE memories SET status = 'retracted', retracted_at = ?, "
                "history_json = ?, updated_at = ? WHERE id = ?",
                (eff_retracted, hist, now, mid),
            )
            db.delete_memory_fts(c, mid)
        elif not eff_text and not eff_fk:
            return {"ok": False, "error": "not_found"}

        tomb_id = firewall.record_false_claim_tombstone(
            c,
            scope=eff_scope,
            owner_uid=eff_owner,
            group_id=eff_gid,
            fact_key=eff_fk,
            text=eff_text,
            retracted_at_ts=eff_retracted,
            cause_event_uid=cause_event_uid,
            reason=reason or "user_denied_false_claim",
            now=now,
        )
        # B-R14 P1-3 & R16 P1-2: Cascade-retract pre-existing sibling-scope duplicates and scrub
        # handoffs/profiles/relations. When invoked via db_path (conn is None), run Read-Plan-Apply
        # strictly OUTSIDE write_tx so every WAL write lock stays <5ms.
        retract_spec = {
            "mem_id": mid,
            "scope": eff_scope,
            "owner_uid": eff_owner,
            "group_id": eff_gid,
            "fact_key": eff_fk,
            "text": eff_text,
            "retracted_at_ts": eff_retracted,
            "tombstone_id": tomb_id,
            "actor": str(actor or "ledger"),
            "reason": str(reason or "user_denied_false_claim"),
            "now_ts": now,
        }
        if defer_scrub:
            pending_retract.append(retract_spec)
        else:
            _run_inline_retract_scrub(c, retract_spec, now_ts=now)
        db.log_audit(
            c,
            run_type=str(actor or "ledger"),
            chat_key="",
            action="retract_memory",
            target_id=mid,
            detail={
                "scope": eff_scope,
                "owner_uid": eff_owner,
                "fact_key": eff_fk,
                "retracted_at": eff_retracted,
                "tombstone_id": tomb_id,
                "reason": str(reason or "user_denied_false_claim"),
            },
            created_at=now,
        )
        return {
            "ok": True,
            "id": mid,
            "status": "retracted",
            "retracted_at": eff_retracted,
            "tombstone_id": tomb_id,
        }

    defer_scrub = (conn is None) or (deferred_retract_out is not None)
    pending_retract: list[dict[str, Any]] = (
        deferred_retract_out if deferred_retract_out is not None else []
    )
    res = _run_with_conn(conn, db_path, _op)
    if conn is None and pending_retract:
        _run_deferred_retract_scrub(db_path, pending_retract[0])
    return res


# ---------------------------------------------------------------------------
# 3. Guarded Restore Operation
# ---------------------------------------------------------------------------

def _delete_matching_tombstones(
    conn: sqlite3.Connection,
    *,
    scope: str,
    owner_uid: str,
    group_id: str,
    fact_key: str,
    text: str,
) -> list[int]:
    sc = str(scope or "").strip()
    ouid = normalize.sanitize_uid(owner_uid)
    eff_gid = "" if sc == "user_public" else normalize.sanitize_uid(group_id)
    cand_fk = str(fact_key or "").strip()
    cand_norm = firewall.normalize_for_span(text)

    if sc == "user_public":
        rows = conn.execute(
            "SELECT id, fact_key, normalized_text FROM memory_tombstones "
            "WHERE scope = ? AND owner_uid = ?",
            (sc, ouid),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, fact_key, normalized_text FROM memory_tombstones "
            "WHERE scope = ? AND owner_uid = ? AND group_id = ?",
            (sc, ouid, eff_gid),
        ).fetchall()

    eff_owner_names = firewall._collect_owner_names(ouid, conn=conn) if ouid else None
    to_delete: list[int] = []
    for r in rows:
        t_fk = str(r["fact_key"] or "").strip()
        t_norm = str(r["normalized_text"] or "").strip()
        if firewall._tombstone_matches_candidate(
            str(text or ""),
            cand_norm,
            cand_fk,
            t_fk,
            t_norm,
            owner_names=eff_owner_names or None,
        ):
            to_delete.append(int(r["id"]))

    if to_delete:
        for i in range(0, len(to_delete), 500):
            batch = to_delete[i : i + 500]
            ph = ",".join("?" for _ in batch)
            conn.execute(f"DELETE FROM memory_tombstones WHERE id IN ({ph})", tuple(batch))
    return to_delete


def restore_memory(
    conn: sqlite3.Connection | None = None,
    mem_id: str = "",
    *,
    now_ts: int | None = None,
    clear_tombstone: bool = False,
    actor: str = "webui",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Restore a non-active memory to ``active`` with strict safety guards.

    Rejects:
      - ``conflict_pending`` -> error ``"conflict_pending_use_resolve"``
      - ``wiki_candidate`` / ``wiki_archived`` -> error ``"wiki_status_not_restorable"``
      - invalid scope/owner/group -> error ``"invalid_scope"``
      - polluted, meta-rule, or sensitive text -> error ``"polluted_or_sensitive_not_restorable"``
      - higher-trust active memory owning same ``fact_key`` -> error ``"trust_tier_supremacy_blocked"``
      - ANY non-active status hitting a tombstone when ``clear_tombstone=False`` -> 409 conflict
        (``"retracted_requires_clear_tombstone"`` for ``retracted``, ``"tombstone_blocked"`` otherwise).

    When ``clear_tombstone=True``, atomically deletes matching tombstones and writes an audit
    record before re-activating and re-syncing FTS5 (still respecting ``disclosure_policy != 'never'``).
    """
    mid = str(mem_id or "").strip()
    if not mid:
        return {"ok": False, "error": "missing_mem_id", "status_code": 400}

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        row = c.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
        if row is None:
            return {"ok": False, "error": "not_found", "status_code": 404}

        old_status = str(row["status"] or "").strip().lower()
        if old_status == "conflict_pending":
            return {"ok": False, "error": "conflict_pending_use_resolve", "status_code": 409}
        if old_status in ("wiki_candidate", "wiki_archived"):
            return {"ok": False, "error": "wiki_status_not_restorable", "status_code": 409}

        sc = str(row["scope"] or "").strip()
        ouid = normalize.sanitize_uid(row["owner_uid"])
        gid = normalize.sanitize_uid(row["group_id"])
        ok_scope, scope_err = validate_scope_consistency(sc, ouid, gid)
        if not ok_scope:
            return {"ok": False, "error": scope_err, "status_code": 400}

        raw_text = str(row["text"] or "")
        ok_meta, _meta_err, meta_detail = validate_memory_row_metadata(row)
        if not ok_meta:
            return {
                "ok": False,
                "error": "polluted_or_sensitive_not_restorable",
                "detail": meta_detail,
                "status_code": 400,
            }

        fk = quality_gate.normalize_fact_key(str(row["fact_key"] or "").strip())
        eff_origin = _effective_trust_origin(row)
        sup_block = _check_fact_key_trust_supremacy(
            c,
            scope=sc,
            owner_uid=ouid,
            group_id=gid,
            fact_key=fk,
            new_origin=eff_origin,
            exclude_id=mid,
        )
        if sup_block is not None:
            return {
                "ok": False,
                "error": "trust_tier_supremacy_blocked",
                "detail": "存在更高可信度的同类活跃记忆，禁止恢复低可信条目覆盖",
                "status_code": 409,
                **sup_block,
            }

        # B-R5 P3-1, B-R8 P1-4 & B-R13 P2-1: Compute effective disclosure_policy (including category
        # allergy upgrade) BEFORE clearing tombstones or activating, and fail closed if restoring a
        # non-'never' row over an active 'never' row!
        raw_cat = str(row["category"] or "").strip()
        row_kws = db.json_loads_safe(row["keywords_json"], [])
        disc = firewall.normalize_memory_disclosure_policy(
            row["disclosure_policy"],
            text=raw_text,
            category=raw_cat,
            keywords=row_kws,
            allow_never=True,
        )
        if disc != "never" and _conflicts_with_active_never(
            c,
            scope=sc,
            owner_uid=ouid,
            group_id=gid,
            fact_key=fk,
            text=raw_text,
            keywords=db.json_loads_safe(row["keywords_json"], []),
            category=str(row["category"] or ""),
            root_lineage_id=str(row["root_lineage_id"] or "").strip(),
            exclude_id=mid,
        ):
            return {
                "ok": False,
                "error": "active_never_policy_protected",
                "reason": "active_never_policy_protected",
                "detail": "存在同主题/同谱系的严格保密(never)活跃记忆，禁止恢复为非保密状态",
                "status_code": 409,
            }

        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
        cleared_ids: list[int] = []
        # B-P1-3 & B-R2 P2-1: Check tombstones on ALL non-active statuses (+ user_public fallback for group:*)
        tomb = _check_tombstone_with_public_fallback(
            c,
            scope=sc,
            owner_uid=ouid,
            group_id=gid,
            fact_key=fk,
            text=raw_text,
            event_ts=0,
            evidence_origin=eff_origin,
            pragmatic_mode="literal_assertion",
        )
        if old_status == "retracted" or tomb is not None:
            if not clear_tombstone:
                if old_status == "retracted":
                    return {
                        "ok": False,
                        "error": "retracted_requires_clear_tombstone",
                        "detail": "该记忆为已撤回虚假记忆，必须确认清理墓碑后才能恢复",
                        "status_code": 409,
                        **({"tombstone_id": int(tomb["tombstone_id"])} if tomb is not None else {}),
                    }
                return {
                    "ok": False,
                    "error": "tombstone_blocked",
                    "detail": f"该记忆命中已撤回墓碑（#{tomb['tombstone_id']}），必须确认清理墓碑后才能恢复",
                    "status_code": 409,
                    "tombstone_id": int(tomb["tombstone_id"]),
                }
            cleared_ids = _delete_matching_tombstones(
                c,
                scope=sc,
                owner_uid=ouid,
                group_id=gid,
                fact_key=fk,
                text=raw_text,
            )
            if sc.startswith("group:") and ouid:
                cleared_ids.extend(
                    _delete_matching_tombstones(
                        c,
                        scope="user_public",
                        owner_uid=ouid,
                        group_id="",
                        fact_key=fk,
                        text=raw_text,
                    )
                )
            db.log_audit(
                c,
                run_type=str(actor or "webui"),
                chat_key="",
                action="clear_tombstone_on_restore",
                target_id=mid,
                detail={"cleared_tombstone_ids": cleared_ids, "prev_status": old_status},
                created_at=now,
            )

        hist = db.append_history(
            row["history_json"],
            {
                "action": "restore",
                "prev_status": old_status,
                "cleared_tombstones": len(cleared_ids),
                "actor": str(actor or "webui"),
                "ts": now,
            },
        )
        clear_emb_sql = ", embedding = NULL" if disc == "never" else ""
        c.execute(
            "UPDATE memories SET status = 'active', superseded_by = '', ended_at = 0, "
            f"retracted_at = 0, disclosure_policy = ?, history_json = ?, updated_at = ?{clear_emb_sql} WHERE id = ?",
            (disc, hist, now, mid),
        )
        db.sync_memory_fts(
            c,
            mem_id=mid,
            scope=sc,
            owner_uid=ouid,
            group_id=gid,
            text=raw_text,
            keywords=db.json_loads_safe(row["keywords_json"], []),
            status="active",
            disclosure_policy=disc,
        )
        if disc == "never":
            _emit_never_scrub(
                c,
                defer_scrub=defer_scrub,
                pending_never=pending_never,
                scrub_ts=scrub_ts,
                item=(mid, ouid, sc, raw_text, fk, raw_cat, str(row["root_lineage_id"] or "")),
                now=now,
            )
        db.log_audit(
            c,
            run_type=str(actor or "webui"),
            chat_key="",
            action="restore_memory",
            target_id=mid,
            detail={
                "prev_status": old_status,
                "cleared_tombstones": len(cleared_ids),
                "disclosure_policy": disc,
            },
            created_at=now,
        )
        return {
            "ok": True,
            "id": mid,
            "prev_status": old_status,
            "status": "active",
            "disclosure_policy": disc,
            "cleared_tombstones": len(cleared_ids),
            "cleared_tombstone_ids": cleared_ids,
        }

    defer_scrub = conn is None
    pending_never: list[tuple[str, str, str, str, str, str, str]] = []
    scrub_ts: list[int] = []
    res = _run_with_conn(conn, db_path, _op)
    if pending_never:
        _run_deferred_never_scrub(db_path, pending_never, now_ts=scrub_ts[0] if scrub_ts else None)
    return res


# ---------------------------------------------------------------------------
# 3b. Single Write Gate: In-Place Edit, Conflict Resolution, Supersede & Sleep Arbitration
# ---------------------------------------------------------------------------

def update_memory_in_place(
    conn: sqlite3.Connection | None,
    mem_id: str,
    *,
    text: Optional[str] = None,
    category: Optional[str] = None,
    importance: Optional[int] = None,
    fact_key: Optional[str] = None,
    occurred_at: Optional[str] = None,
    disclosure_policy: Optional[str] = None,
    keywords: Optional[List[str]] = None,
    kind: Optional[str] = None,
    actor: str = "webui",
    reason: str = "webui_edit",
    now: Optional[int] = None,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Single Write Gate for in-place memory updates (e.g. WebUI active edits).

    Enforces scope consistency, Pre-L0 redaction, sensitivity & pollution gates,
    ``occurred_at`` clamping, ``disclosure_policy`` normalization, tombstone checks,
    ``history_json`` audit trail, FTS5 sync/purge, and ``audit_logs``.
    """
    mid = str(mem_id or "").strip()
    if not mid:
        return {"ok": False, "error": "not_found", "detail": "记忆不存在", "status_code": 404}

    def _op(c: sqlite3.Connection) -> Dict[str, Any]:
        row = c.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
        if row is None:
            return {"ok": False, "error": "not_found", "detail": "记忆不存在", "status_code": 404}

        sc = str(row["scope"] or "").strip()
        ouid = normalize.sanitize_uid(row["owner_uid"])
        gid = normalize.sanitize_uid(row["group_id"])
        ok_scope, scope_err = validate_scope_consistency(sc, ouid, gid)
        if not ok_scope:
            return {
                "ok": False,
                "error": scope_err,
                "detail": f"记忆作用域不合法：{scope_err}",
                "status_code": 400,
            }

        old_text = str(row["text"] or "")
        if text is not None:
            raw_in = str(text).strip()
            redacted = normalize.redact_sensitive_text(raw_in).strip()
            if not redacted:
                return {"ok": False, "error": "empty_text", "detail": "记忆内容不能为空", "status_code": 400}
            v_in = _field_violation(raw_in) or (
                "sensitive" if redacted != raw_in else _field_violation(redacted)
            )
            if v_in == "sensitive":
                return {
                    "ok": False,
                    "error": "sensitive_content",
                    "detail": "记忆内容包含敏感凭据，已拒绝写入",
                    "status_code": 400,
                }
            if v_in in ("polluted", "meta"):
                return {
                    "ok": False,
                    "error": "polluted_content",
                    "detail": "记忆内容包含污染或系统元规则，已拒绝写入",
                    "status_code": 400,
                }
            new_text = redacted[:300]
        else:
            new_text = old_text

        old_cat = str(row["category"] or "其他")
        if category is not None:
            raw_cat = str(category).strip()
            if raw_cat and _field_violation(raw_cat):
                return {
                    "ok": False,
                    "error": "polluted_or_sensitive_category",
                    "detail": "记忆分类包含敏感或污染内容，已拒绝写入",
                    "status_code": 400,
                }
            new_cat = normalize.sanitize_prompt_singleline(raw_cat, max_len=24) or "其他"
        else:
            new_cat = old_cat

        old_kind = str(row["kind"] or "stable").strip().lower() or "stable"
        if kind is not None:
            req_kind = str(kind).strip().lower()
            if req_kind not in _ALLOWED_MEMORY_KINDS:
                return {"ok": False, "error": "invalid_kind", "detail": "不合法的记忆类型", "status_code": 400}
            new_kind = req_kind
        else:
            new_kind = old_kind

        old_imp = int(row["importance"] or 3)
        if importance is not None:
            try:
                new_imp = max(1, min(5, int(importance)))
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid_importance", "detail": "重要度必须为 1-5 的整数", "status_code": 400}
        else:
            new_imp = old_imp

        old_fk = str(row["fact_key"] or "")
        if fact_key is not None:
            raw_fk = str(fact_key).strip()
            if raw_fk and _field_violation(raw_fk):
                return {
                    "ok": False,
                    "error": "polluted_or_sensitive_fact_key",
                    "detail": "fact_key 包含敏感或污染内容，已拒绝写入",
                    "status_code": 400,
                }
            new_fk = quality_gate.normalize_fact_key(raw_fk) if raw_fk else ""
        else:
            new_fk = old_fk

        old_occ = str(row["occurred_at"] or "")
        if occurred_at is not None:
            raw_occ = str(occurred_at).strip()
            new_occ = normalize.clamp_occurred_at(raw_occ) if raw_occ else ""
        else:
            new_occ = old_occ

        old_kws = db.json_loads_safe(row["keywords_json"], [])
        if keywords is not None:
            if _check_keywords_violation(keywords):
                return {
                    "ok": False,
                    "error": "polluted_or_sensitive_keywords",
                    "detail": "关键词包含敏感或污染内容，已拒绝写入",
                    "status_code": 400,
                }
            new_kws = _normalize_keywords(keywords, fallback_text=new_text)
        else:
            new_kws = (
                _normalize_keywords(old_kws, fallback_text=new_text)
                if new_text != old_text
                else [str(k) for k in old_kws if str(k).strip()]
            )

        old_dp = str(row["disclosure_policy"] or "normal").strip().lower() or "normal"
        dp_kw_pool = list(new_kws) + (_extract_keyword_pieces(keywords) if keywords is not None else [])
        if disclosure_policy is not None:
            raw_dp = normalize.strip_invisible_and_nfkc(disclosure_policy).strip().lower()
            if raw_dp and raw_dp not in firewall.VALID_DISCLOSURE_POLICIES:
                return {
                    "ok": False,
                    "error": "invalid_disclosure_policy",
                    "detail": "不合法的披露策略",
                    "status_code": 400,
                }
            new_dp = firewall.normalize_memory_disclosure_policy(
                raw_dp, text=new_text, category=new_cat, keywords=dp_kw_pool, allow_never=True
            )
        else:
            new_dp = firewall.normalize_memory_disclosure_policy(
                old_dp, text=new_text, category=new_cat, keywords=dp_kw_pool, allow_never=True
            )

        text_changed = new_text != old_text
        fk_changed = new_fk != old_fk
        cur_status = str(row["status"] or "active").strip().lower() or "active"
        if text_changed or fk_changed or cur_status == "active":
            tomb = _check_tombstone_with_public_fallback(
                c,
                scope=sc,
                owner_uid=ouid,
                group_id=gid,
                fact_key=new_fk,
                text=new_text,
                event_ts=0,
                evidence_origin=_effective_trust_origin(row),
                pragmatic_mode="literal_assertion",
            )
            if tomb is not None:
                return {
                    "ok": False,
                    "error": "tombstone_blocked",
                    "detail": f"该记忆命中已撤回墓碑（#{tomb['tombstone_id']}），请先清理墓碑后再修改",
                    "status_code": 409,
                    "tombstone_id": int(tomb["tombstone_id"]),
                }

        # B-R9 P1-1, B-R10 P3-1 & B-R11 P1-5: Never allow editing a row to non-'never' text/fact_key/keywords/category/policy conflicting with an active 'never' row
        kws_changed = new_kws != [str(k) for k in old_kws if str(k).strip()]
        cat_changed = new_cat != old_cat
        chk_kws = (
            new_kws
            if (kws_changed or _extract_keyword_pieces(keywords) or new_dp != old_dp)
            else None
        )
        if new_dp != "never" and (text_changed or fk_changed or kws_changed or cat_changed or new_dp != old_dp or cur_status == "active"):
            if _conflicts_with_active_never(
                c,
                scope=sc,
                owner_uid=ouid,
                group_id=gid,
                fact_key=new_fk,
                text=new_text,
                keywords=chk_kws,
                category=new_cat,
                root_lineage_id=str(row["root_lineage_id"] or "").strip(),
                exclude_id=mid,
            ):
                return {
                    "ok": False,
                    "error": "active_never_policy_protected",
                    "reason": "active_never_policy_protected",
                    "detail": "存在同主题/同谱系的严格保密(never)活跃记忆，禁止以非保密状态保存",
                    "status_code": 409,
                }

        cur_ts = db.now_ts() if now is None else db.parse_ts(now, db.now_ts())
        hist = db.append_history(
            row["history_json"],
            {
                "action": str(reason or "webui_edit"),
                "actor": str(actor or "webui"),
                "text_changed": text_changed,
                "disclosure_policy": new_dp,
                "ts": cur_ts,
            },
        )
        clear_emb_sql = ", embedding = NULL" if (text_changed or new_dp == "never") else ""
        c.execute(
            "UPDATE memories SET kind = ?, text = ?, category = ?, importance = ?, fact_key = ?, "
            "occurred_at = ?, disclosure_policy = ?, keywords_json = ?, history_json = ?, "
            f"updated_at = ?{clear_emb_sql} WHERE id = ?",
            (
                new_kind,
                new_text,
                new_cat,
                new_imp,
                new_fk,
                new_occ,
                new_dp,
                db.json_dumps_compact(new_kws),
                hist,
                cur_ts,
                mid,
            ),
        )
        db.sync_memory_fts(
            c,
            mem_id=mid,
            scope=sc,
            owner_uid=ouid,
            group_id=gid,
            text=new_text,
            keywords=new_kws,
            status=cur_status,
            disclosure_policy=new_dp,
        )
        if new_dp == "never" and cur_status == "active":
            _emit_never_scrub(
                c,
                defer_scrub=defer_scrub,
                pending_never=pending_never,
                scrub_ts=scrub_ts,
                item=(mid, ouid, sc, new_text, new_fk, new_cat, str(row["root_lineage_id"] or "")),
                now=cur_ts,
            )
        db.log_audit(
            c,
            run_type=str(actor or "webui"),
            chat_key="",
            action=str(reason or "webui_edit"),
            target_id=mid,
            detail={
                "scope": sc,
                "text_changed": text_changed,
                "fact_key": new_fk,
                "disclosure_policy": new_dp,
            },
            created_at=cur_ts,
        )
        return {
            "ok": True,
            "id": mid,
            "updated": True,
            "text": new_text,
            "category": new_cat,
            "importance": new_imp,
            "fact_key": new_fk,
            "occurred_at": new_occ,
            "disclosure_policy": new_dp,
            "keywords": new_kws,
            "kind": new_kind,
        }

    defer_scrub = conn is None
    pending_never: list[tuple[str, str, str, str, str, str, str]] = []
    scrub_ts: list[int] = []
    res = _run_with_conn(conn, db_path, _op)
    if pending_never:
        _run_deferred_never_scrub(db_path, pending_never, now_ts=scrub_ts[0] if scrub_ts else None)
    return res


def resolve_conflict(
    conn: sqlite3.Connection | None,
    mem_id: str,
    *,
    action: str,
    actor: str = "webui",
    now: Optional[int] = None,
    partner_id: str = "",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Single Write Gate for resolving ``conflict_pending`` memories.

    Supports ``action`` in ``("keep_this", "keep_partner", "keep_both", "delete_both", "archive_both")``.
    Validates scope, sensitivity, pollution, meta-rules, and tombstones BEFORE activating any row.
    Atomically updates statuses, clears ``conflict_group_id``, syncs/purges FTS5, and logs audit records.
    """
    mid = str(mem_id or "").strip()
    if not mid:
        return {"ok": False, "error": "missing_mem_id", "detail": "无效的记忆 ID", "status_code": 400}

    act = str(action or "").strip().lower()
    if act not in ("keep_this", "keep_partner", "keep_both", "delete_both", "archive_both"):
        return {
            "ok": False,
            "error": "invalid_action",
            "detail": "无效的冲突处理动作",
            "status_code": 400,
        }

    def _op(c: sqlite3.Connection) -> Dict[str, Any]:
        row_a = c.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
        if row_a is None:
            return {"ok": False, "error": "not_found", "detail": "记忆不存在", "status_code": 404}
        if str(row_a["status"] or "").strip().lower() != "conflict_pending":
            return {
                "ok": False,
                "error": "not_conflict_pending",
                "detail": "该记忆当前不处于待处理冲突状态",
                "status_code": 409,
            }

        cg_id = str(row_a["conflict_group_id"] or "").strip()
        recorded_pid = _extract_conflict_partner_id(row_a["history_json"])
        if recorded_pid == mid:
            recorded_pid = ""
        req_pid = str(partner_id or "").strip()
        if req_pid == mid:
            return {
                "ok": False,
                "error": "invalid_partner_id",
                "detail": "partner_id 不能与当前记忆 ID 相同",
                "status_code": 400,
            }
        if recorded_pid and req_pid and req_pid != recorded_pid:
            return {
                "ok": False,
                "error": "partner_mismatch",
                "detail": "partner_id 与该记忆记录的冲突配对不匹配",
                "status_code": 400,
            }
        pid = recorded_pid or req_pid

        # Fallback: locate partner via conflict_group_id if history_json had no partner_id
        extra_peers: list[sqlite3.Row] = []
        if cg_id:
            group_rows = c.execute(
                "SELECT * FROM memories WHERE conflict_group_id = ? AND id != ?",
                (cg_id, mid),
            ).fetchall()
            for gr in group_rows:
                gid_row = str(gr["id"] or "")
                if not pid and str(gr["status"] or "").strip().lower() == "conflict_pending":
                    pid = gid_row
                extra_peers.append(gr)

        row_b = c.execute("SELECT * FROM memories WHERE id = ?", (pid,)).fetchone() if pid else None
        if pid and row_b is None:
            if req_pid or act == "keep_partner":
                return {
                    "ok": False,
                    "error": "partner_not_found",
                    "detail": "找不到对应的冲突配对记忆",
                    "status_code": 404,
                }
        elif act == "keep_partner" and row_b is None:
            return {
                "ok": False,
                "error": "partner_not_found",
                "detail": "找不到对应的冲突配对记忆，无法执行 keep_partner",
                "status_code": 404,
            }

        if row_b is not None:
            if str(row_b["status"] or "").strip().lower() != "conflict_pending":
                return {
                    "ok": False,
                    "error": "partner_not_conflict_pending",
                    "detail": "冲突配对记忆当前不处于待处理冲突状态",
                    "status_code": 409,
                }
            if (
                str(row_b["scope"] or "") != str(row_a["scope"] or "")
                or str(row_b["owner_uid"] or "") != str(row_a["owner_uid"] or "")
                or str(row_b["group_id"] or "") != str(row_a["group_id"] or "")
            ):
                return {
                    "ok": False,
                    "error": "scope_mismatch",
                    "detail": "冲突配对记忆归属不一致，拒绝跨用户或跨范围操作",
                    "status_code": 400,
                }
            partner_rec_pid = _extract_conflict_partner_id(row_b["history_json"])
            if partner_rec_pid and partner_rec_pid != mid:
                return {
                    "ok": False,
                    "error": "partner_conflict_mismatch",
                    "detail": "冲突配对记忆已关联其他冲突条目",
                    "status_code": 400,
                }

        # Collect all other conflict_pending siblings sharing conflict_group_id + same scope
        other_group_rows: list[sqlite3.Row] = []
        seen_ids = {mid}
        if row_b is not None:
            seen_ids.add(str(row_b["id"]))
        for gr in extra_peers:
            gr_id = str(gr["id"] or "")
            if gr_id in seen_ids:
                continue
            if (
                str(gr["status"] or "").strip().lower() == "conflict_pending"
                and str(gr["scope"] or "") == str(row_a["scope"] or "")
                and str(gr["owner_uid"] or "") == str(row_a["owner_uid"] or "")
                and str(gr["group_id"] or "") == str(row_a["group_id"] or "")
            ):
                seen_ids.add(gr_id)
                other_group_rows.append(gr)

        to_activate: list[sqlite3.Row] = []
        to_supersede: list[tuple[sqlite3.Row, str]] = []
        to_delete: list[sqlite3.Row] = []
        to_archive: list[sqlite3.Row] = []

        if act == "keep_this":
            to_activate.append(row_a)
            if row_b is not None:
                to_supersede.append((row_b, mid))
            for gr in other_group_rows:
                to_supersede.append((gr, mid))
        elif act == "keep_partner":
            assert row_b is not None
            to_activate.append(row_b)
            to_supersede.append((row_a, str(row_b["id"])))
            for gr in other_group_rows:
                to_supersede.append((gr, str(row_b["id"])))
        elif act == "keep_both":
            to_activate.append(row_a)
            if row_b is not None:
                to_activate.append(row_b)
            to_activate.extend(other_group_rows)
        elif act == "delete_both":
            to_delete.append(row_a)
            if row_b is not None:
                to_delete.append(row_b)
            to_delete.extend(other_group_rows)
        elif act == "archive_both":
            # Keep semantic distinction: archive_both soft-deletes/purges FTS5 (not aged episodic)
            to_delete.append(row_a)
            if row_b is not None:
                to_delete.append(row_b)
            to_delete.extend(other_group_rows)

        # Propagate strictest_disclosure_policy from superseded partner(s) onto winner on keep_this / keep_partner
        winner_dp_override: dict[str, str] = {}
        if act in ("keep_this", "keep_partner") and to_activate and to_supersede:
            win_row = to_activate[0]
            eff_dp_win = str(win_row["disclosure_policy"] or "normal")
            for sup_row, _ in to_supersede:
                eff_dp_win = strictest_disclosure_policy(eff_dp_win, sup_row["disclosure_policy"])
            winner_dp_override[str(win_row["id"])] = eff_dp_win

        # B-R9 P1-1 & B-R13 P2-1: On keep_both, NEVER activate a non-'never' sibling alongside a 'never' row in the conflict group
        if act == "keep_both" and len(to_activate) > 1:
            cand_eff_dps = [
                firewall.normalize_memory_disclosure_policy(
                    str(cand["disclosure_policy"] or "normal"),
                    text=str(cand["text"] or ""),
                    category=str(cand["category"] or ""),
                    keywords=db.json_loads_safe(cand["keywords_json"], []),
                    allow_never=True,
                )
                for cand in to_activate
            ]
            if any(dp == "never" for dp in cand_eff_dps) and any(dp != "never" for dp in cand_eff_dps):
                return {
                    "ok": False,
                    "error": "active_never_policy_protected",
                    "reason": "active_never_policy_protected",
                    "detail": "冲突组内包含严格保密(never)记忆，禁止以 keep_both 将非保密记忆同时激活",
                    "status_code": 409,
                }

        # Gate EVERY row before activating (sensitive, redaction, polluted, meta-rule, scope, active 'never', tombstone)
        for cand in to_activate:
            c_sc = str(cand["scope"] or "").strip()
            c_ouid = normalize.sanitize_uid(cand["owner_uid"])
            c_gid = normalize.sanitize_uid(cand["group_id"])
            ok_sc, sc_err = validate_scope_consistency(c_sc, c_ouid, c_gid)
            if not ok_sc:
                return {
                    "ok": False,
                    "error": sc_err,
                    "detail": f"记忆 {cand['id']} 作用域不合法：{sc_err}",
                    "status_code": 400,
                }
            ok_meta, meta_err, meta_detail = validate_memory_row_metadata(cand)
            if not ok_meta:
                return {
                    "ok": False,
                    "error": meta_err,
                    "detail": meta_detail,
                    "status_code": 400,
                }
            c_id = str(cand["id"])
            c_txt = str(cand["text"] or "")
            c_cat = str(cand["category"] or "").strip()
            c_fk = quality_gate.normalize_fact_key(str(cand["fact_key"] or "").strip())
            c_base_dp = winner_dp_override.get(c_id, str(cand["disclosure_policy"] or "normal"))
            c_eff_dp = firewall.normalize_memory_disclosure_policy(
                c_base_dp,
                text=c_txt,
                category=c_cat,
                keywords=db.json_loads_safe(cand["keywords_json"], []),
                allow_never=True,
            )
            if c_eff_dp != "never" and _conflicts_with_active_never(
                c,
                scope=c_sc,
                owner_uid=c_ouid,
                group_id=c_gid,
                fact_key=c_fk,
                text=c_txt,
                keywords=db.json_loads_safe(cand["keywords_json"], []),
                category=str(cand["category"] or ""),
                root_lineage_id=str(cand["root_lineage_id"] or "").strip(),
                exclude_id=c_id,
            ):
                return {
                    "ok": False,
                    "error": "active_never_policy_protected",
                    "reason": "active_never_policy_protected",
                    "detail": f"记忆 {c_id} 与活跃的严格保密(never)记忆冲突，禁止以非保密状态激活",
                    "status_code": 409,
                    "blocked_id": c_id,
                }
            tomb = _check_tombstone_with_public_fallback(
                c,
                scope=c_sc,
                owner_uid=c_ouid,
                group_id=c_gid,
                fact_key=c_fk,
                text=c_txt,
                event_ts=0,
                evidence_origin=_effective_trust_origin(cand),
                pragmatic_mode="literal_assertion",
            )
            if tomb is not None:
                return {
                    "ok": False,
                    "error": "tombstone_blocked",
                    "detail": f"记忆 {cand['id']} 命中已撤回墓碑（#{tomb['tombstone_id']}），无法激活",
                    "status_code": 409,
                    "tombstone_id": int(tomb["tombstone_id"]),
                    "blocked_id": str(cand["id"]),
                }

        cur_ts = db.now_ts() if now is None else db.parse_ts(now, db.now_ts())
        pair_sig = (
            _conflict_pair_sig(mid, str(row_a["text"] or ""), str(row_b["id"]), str(row_b["text"] or ""))
            if (act == "keep_both" and row_b is not None)
            else ""
        )

        activated_ids: list[str] = []
        archived_ids: list[str] = []
        deleted_ids: list[str] = []

        for cand in to_activate:
            cid = str(cand["id"])
            other_pid = (str(row_b["id"]) if (cid == mid and row_b is not None) else (mid if cid != mid else ""))
            ev: dict[str, Any] = {
                "action": "webui_conflict_resolved",
                "decision": act,
                "actor": str(actor or "webui"),
                "partner_id": other_pid,
                "ts": cur_ts,
            }
            if pair_sig:
                ev["sig"] = pair_sig
            new_hist = db.append_history(cand["history_json"], ev)
            base_dp = winner_dp_override.get(cid, str(cand["disclosure_policy"] or "normal"))
            cand_cat = str(cand["category"] or "").strip()
            # B-R5 P3-1, B-R13 P2-1 & R15 P2-4: Re-apply normalize_memory_disclosure_policy on activation
            eff_dp = firewall.normalize_memory_disclosure_policy(
                base_dp,
                text=str(cand["text"] or ""),
                category=cand_cat,
                keywords=db.json_loads_safe(cand["keywords_json"], []),
                allow_never=True,
            )
            clear_emb_sql = ", embedding = NULL" if eff_dp == "never" else ""
            c.execute(
                "UPDATE memories SET status = 'active', superseded_by = '', conflict_group_id = '', "
                f"disclosure_policy = ?, history_json = ?, updated_at = ?{clear_emb_sql} WHERE id = ?",
                (eff_dp, new_hist, cur_ts, cid),
            )
            db.sync_memory_fts(
                c,
                mem_id=cid,
                scope=str(cand["scope"] or ""),
                owner_uid=str(cand["owner_uid"] or ""),
                group_id=str(cand["group_id"] or ""),
                text=str(cand["text"] or ""),
                keywords=db.json_loads_safe(cand["keywords_json"], []),
                status="active",
                disclosure_policy=eff_dp,
            )
            if eff_dp == "never":
                _emit_never_scrub(
                    c,
                    defer_scrub=defer_scrub,
                    pending_never=pending_never,
                    scrub_ts=scrub_ts,
                    item=(
                        cid,
                        normalize.sanitize_uid(cand["owner_uid"]),
                        str(cand["scope"] or ""),
                        str(cand["text"] or ""),
                        quality_gate.normalize_fact_key(str(cand["fact_key"] or "").strip()),
                        cand_cat,
                        str(cand["root_lineage_id"] or ""),
                    ),
                    now=cur_ts,
                )
            activated_ids.append(cid)

        for sup_row, win_id in to_supersede:
            sid = str(sup_row["id"])
            new_hist = db.append_history(
                sup_row["history_json"],
                {
                    "action": "webui_conflict_resolved",
                    "decision": act,
                    "actor": str(actor or "webui"),
                    "superseded_by": win_id,
                    "partner_id": win_id,
                    "ts": cur_ts,
                },
            )
            c.execute(
                "UPDATE memories SET status = 'superseded', superseded_by = ?, conflict_group_id = '', "
                "history_json = ?, updated_at = ? WHERE id = ?",
                (win_id, new_hist, cur_ts, sid),
            )
            db.delete_memory_fts(c, sid)
            archived_ids.append(sid)

        for del_row in to_delete:
            did = str(del_row["id"])
            other_pid = (str(row_b["id"]) if (did == mid and row_b is not None) else (mid if did != mid else ""))
            new_hist = db.append_history(
                del_row["history_json"],
                {
                    "action": "webui_conflict_resolved",
                    "decision": act,
                    "actor": str(actor or "webui"),
                    "partner_id": other_pid,
                    "ts": cur_ts,
                },
            )
            c.execute(
                "UPDATE memories SET status = 'deleted', conflict_group_id = '', "
                "history_json = ?, updated_at = ? WHERE id = ?",
                (new_hist, cur_ts, did),
            )
            db.delete_memory_fts(c, did)
            deleted_ids.append(did)

        db.log_audit(
            c,
            run_type=str(actor or "webui"),
            chat_key="",
            action="resolve_conflict",
            target_id=mid,
            detail={
                "action": act,
                "partner_id": pid,
                "conflict_group_id": cg_id,
                "activated": activated_ids,
                "archived": archived_ids,
                "deleted": deleted_ids,
            },
            created_at=cur_ts,
        )
        return {
            "ok": True,
            "action": act,
            "activated": activated_ids,
            "archived": archived_ids,
            "deleted": deleted_ids,
            "conflict_group_id": cg_id,
            "mem_id": mid,
            "partner_id": pid,
        }

    defer_scrub = conn is None
    pending_never: list[tuple[str, str, str, str, str, str, str]] = []
    scrub_ts: list[int] = []
    res = _run_with_conn(conn, db_path, _op)
    if pending_never:
        _run_deferred_never_scrub(db_path, pending_never, now_ts=scrub_ts[0] if scrub_ts else None)
    return res


def mark_memory_superseded(
    conn: sqlite3.Connection | None = None,
    *,
    mem_id: str,
    superseded_by: str,
    window_id: str = "",
    now_ts: int | None = None,
    actor: str = "consolidate",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Mark a memory row as ``superseded``, purge its FTS5, and propagate strictest ``disclosure_policy``."""
    mid = str(mem_id or "").strip()
    target_id = str(superseded_by or "").strip()
    if not mid or not target_id:
        return {"ok": False, "error": "missing_ids"}

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        live = c.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
        if live is None:
            return {"ok": False, "error": "not_found"}
        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
        hist = db.append_history(
            live["history_json"],
            {
                "action": "superseded",
                "superseded_by": target_id,
                "window_id": str(window_id or ""),
                "actor": str(actor or "consolidate"),
                "ts": now,
            },
        )
        c.execute(
            "UPDATE memories SET status = 'superseded', superseded_by = ?, history_json = ?, updated_at = ? "
            "WHERE id = ?",
            (target_id, hist, now, mid),
        )
        db.delete_memory_fts(c, mid)

        # B-P0-3: Propagate strictest disclosure_policy onto target_id so superseded 'never'/'implicit_only'
        # policies can NEVER be downgraded!
        propagated_dp = ""
        target = c.execute("SELECT * FROM memories WHERE id = ?", (target_id,)).fetchone()
        if target is not None:
            t_old_dp = str(target["disclosure_policy"] or "normal")
            strict_dp = strictest_disclosure_policy(t_old_dp, live["disclosure_policy"])
            propagated_dp = strict_dp
            if strict_dp != t_old_dp:
                t_hist = db.append_history(
                    target["history_json"],
                    {
                        "action": "disclosure_policy_propagated",
                        "from_id": mid,
                        "old_policy": t_old_dp,
                        "new_policy": strict_dp,
                        "actor": str(actor or "consolidate"),
                        "ts": now,
                    },
                )
                clear_emb_sql = ", embedding = NULL" if strict_dp == "never" else ""
                c.execute(
                    f"UPDATE memories SET disclosure_policy = ?, history_json = ?, updated_at = ?{clear_emb_sql} "
                    "WHERE id = ?",
                    (strict_dp, t_hist, now, target_id),
                )
                db.sync_memory_fts(
                    c,
                    mem_id=target_id,
                    scope=str(target["scope"] or ""),
                    owner_uid=str(target["owner_uid"] or ""),
                    group_id=str(target["group_id"] or ""),
                    text=str(target["text"] or ""),
                    keywords=db.json_loads_safe(target["keywords_json"], []),
                    status=str(target["status"] or "active"),
                    disclosure_policy=strict_dp,
                )
                if strict_dp == "never":
                    _emit_never_scrub(
                        c,
                        defer_scrub=defer_scrub,
                        pending_never=pending_never,
                        scrub_ts=scrub_ts,
                        item=(
                            target_id,
                            normalize.sanitize_uid(target["owner_uid"]),
                            str(target["scope"] or ""),
                            str(target["text"] or ""),
                            str(target["fact_key"] or ""),
                            str(target["category"] or ""),
                            str(target["root_lineage_id"] or ""),
                        ),
                        now=now,
                    )

        return {
            "ok": True,
            "id": mid,
            "superseded_by": target_id,
            "propagated_disclosure_policy": propagated_dp,
        }

    defer_scrub = conn is None
    pending_never: list[tuple[str, str, str, str, str, str, str]] = []
    scrub_ts: list[int] = []
    res = _run_with_conn(conn, db_path, _op)
    if pending_never:
        _run_deferred_never_scrub(db_path, pending_never, now_ts=scrub_ts[0] if scrub_ts else None)
    return res


def merge_duplicate_memories(
    conn: sqlite3.Connection | None = None,
    *,
    winner_id: str,
    loser_id: str,
    sim: float = 0.0,
    now_ts: int | None = None,
    winner_updated_at: int | None = None,
    loser_updated_at: int | None = None,
    actor: str = "sleep",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Single Write Gate for Sleep Phase 2a near-duplicate merge with strict trust-tier supremacy.

    - Winner MUST have ``trust_rank >= loser`` (low-trust row NEVER beats high-trust row).
    - Winner's ``evidence_origin`` and ``provenance`` are NEVER laundered upward from loser.
    - When loser is strictly lower trust than winner, loser CANNOT mutate winner's ``kind``,
      ``proof_count``, ``importance``, ``keywords``, ``source_event_ids``, ``distinct_sessions``,
      ``last_mentioned_ts``, or ``confidence`` — loser is simply superseded and its strictest
      ``disclosure_policy`` is propagated.
    """
    wid = str(winner_id or "").strip()
    lid = str(loser_id or "").strip()
    if not wid or not lid or wid == lid:
        return {"ok": False, "merged": False, "reason": "invalid_ids"}

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        live_w = c.execute("SELECT * FROM memories WHERE id = ?", (wid,)).fetchone()
        live_l = c.execute("SELECT * FROM memories WHERE id = ?", (lid,)).fetchone()
        if live_w is None or live_l is None:
            return {"ok": False, "merged": False, "reason": "not_found"}
        if str(live_w["status"] or "") != "active" or str(live_l["status"] or "") != "active":
            return {"ok": False, "merged": False, "reason": "not_active"}
        if int(live_w["retracted_at"] or 0) > 0 or int(live_l["retracted_at"] or 0) > 0:
            return {"ok": False, "merged": False, "reason": "retracted"}
        if (
            str(live_w["scope"] or "") != str(live_l["scope"] or "")
            or str(live_w["owner_uid"] or "") != str(live_l["owner_uid"] or "")
            or str(live_w["group_id"] or "") != str(live_l["group_id"] or "")
        ):
            return {"ok": False, "merged": False, "reason": "scope_mismatch"}

        w_upd = int(live_w["updated_at"] or 0)
        l_upd = int(live_l["updated_at"] or 0)
        if winner_updated_at is not None and w_upd != int(winner_updated_at):
            return {"ok": False, "merged": False, "reason": "stale_occ"}
        if loser_updated_at is not None and l_upd != int(loser_updated_at):
            return {"ok": False, "merged": False, "reason": "stale_occ"}

        w_eff_origin = _effective_trust_origin(live_w)
        l_eff_origin = _effective_trust_origin(live_l)
        if not can_overwrite_trust(w_eff_origin, l_eff_origin):
            return {
                "ok": False,
                "merged": False,
                "reason": "trust_tier_supremacy_blocked",
                "winner_origin": w_eff_origin,
                "loser_origin": l_eff_origin,
            }

        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
        live_w_text = str(live_w["text"] or "")
        # Never launder winner origin/provenance upward from loser
        merged_origin = str(live_w["evidence_origin"] or "legacy_v3").strip().lower() or "legacy_v3"
        merged_prov = str(live_w["provenance"] or "user_stated").strip().lower() or "user_stated"
        merged_disc = strictest_disclosure_policy(live_w["disclosure_policy"], live_l["disclosure_policy"])

        # Only allow metadata merge from equal-or-higher trust loser; strictly lower-trust losers
        # are purely superseded (while still propagating strictest_disclosure_policy).
        equal_trust_merge = can_overwrite_trust(l_eff_origin, w_eff_origin)
        w_kws = db.json_loads_safe(live_w["keywords_json"], [])
        w_evts = [str(e).strip() for e in db.json_loads_safe(live_w["source_event_ids_json"], []) if str(e).strip()]
        w_sessions = [str(s).strip() for s in db.json_loads_safe(live_w["distinct_sessions_json"], []) if str(s).strip()]

        if equal_trust_merge:
            w_kind = str(live_w["kind"] or "stable")
            l_kind = str(live_l["kind"] or "stable")
            merged_kind = "stable" if (w_kind == "stable" or l_kind == "stable") else w_kind

            l_evts = [str(e).strip() for e in db.json_loads_safe(live_l["source_event_ids_json"], []) if str(e).strip()]
            w_set, l_set = set(w_evts), set(l_evts)
            w_lin = str(live_w["root_lineage_id"] or "").strip()
            l_lin = str(live_l["root_lineage_id"] or "").strip()
            same_lineage = bool(w_lin and l_lin and w_lin == l_lin)
            same_event = bool(w_set and l_set and (w_set & l_set))

            low_trust_origins = frozenset({"group_observed", "model_inferred", "reactive_to_bot"})
            both_high = (w_eff_origin not in low_trust_origins) and (l_eff_origin not in low_trust_origins)

            l_sessions = [str(s).strip() for s in db.json_loads_safe(live_l["distinct_sessions_json"], []) if str(s).strip()]
            w_sess_set, l_sess_set = set(w_sessions), set(l_sessions)
            merged_sessions = list(dict.fromkeys(w_sessions + l_sessions))[-20:]

            base_proof = max(int(live_w["proof_count"] or 1), int(live_l["proof_count"] or 1))
            if same_lineage or same_event or (not both_high):
                # Low-trust origins & overlapping lineage/events NEVER inflate proof_count
                merged_proof = base_proof
            elif w_sess_set or l_sess_set:
                new_independent_sessions = l_sess_set - w_sess_set
                merged_proof = (
                    base_proof + len(new_independent_sessions)
                    if new_independent_sessions
                    else base_proof
                )
            else:
                merged_proof = int(live_w["proof_count"] or 1) + int(live_l["proof_count"] or 1)

            conf_w = normalize.clamp_confidence(live_w["confidence"], default=0.8)
            conf_l = normalize.clamp_confidence(live_l["confidence"], default=0.8)
            recomputed_cap = firewall.compute_capped_confidence(merged_origin, merged_prov, merged_sessions)
            if not both_high:
                tier_cap = firewall.TIER_CAPS.get(w_eff_origin, 0.65)
                merged_conf = round(
                    normalize.clamp_confidence(min(tier_cap, max(conf_w, conf_l, recomputed_cap)), default=0.58),
                    4,
                )
            else:
                merged_conf = round(
                    normalize.clamp_confidence(max(conf_w, conf_l, recomputed_cap), default=0.8),
                    4,
                )
            merged_evts = sorted(w_set | l_set)[-20:]
            merged_lineage = w_lin or l_lin or wid
            merged_imp = max(int(live_w["importance"] or 3), int(live_l["importance"] or 3))
            merged_last_mentioned = max(int(live_w["last_mentioned_ts"] or 0), int(live_l["last_mentioned_ts"] or 0))
            merged_last_recalled = max(int(live_w["last_recalled_ts"] or 0), int(live_l["last_recalled_ts"] or 0))
            merged_fk = str(live_w["fact_key"] or "") or str(live_l["fact_key"] or "")
            l_kws = db.json_loads_safe(live_l["keywords_json"], [])
            merged_kws = _normalize_keywords(list(w_kws) + list(l_kws), fallback_text=live_w_text)
        else:
            merged_kind = str(live_w["kind"] or "stable")
            merged_proof = int(live_w["proof_count"] or 1)
            merged_conf = round(normalize.clamp_confidence(live_w["confidence"], default=0.8), 4)
            merged_sessions = w_sessions
            merged_evts = w_evts
            merged_lineage = str(live_w["root_lineage_id"] or "").strip() or wid
            merged_imp = int(live_w["importance"] or 3)
            merged_last_mentioned = int(live_w["last_mentioned_ts"] or 0)
            merged_last_recalled = int(live_w["last_recalled_ts"] or 0)
            merged_fk = str(live_w["fact_key"] or "")
            merged_kws = [str(k) for k in w_kws if str(k).strip()]

        merged_kws_json = db.json_dumps_compact(merged_kws)
        merged_evts_json = db.json_dumps_compact(merged_evts)
        merged_sessions_json = db.json_dumps_compact(merged_sessions)
        winner_hist = db.append_history(
            live_w["history_json"],
            {
                "action": "sleep_merge",
                "merged_from": lid,
                "sim": round(float(sim or 0.0), 4),
                "equal_trust_merge": equal_trust_merge,
                "ts": now,
            },
        )
        loser_hist = db.append_history(
            live_l["history_json"],
            {
                "action": "sleep_superseded",
                "superseded_by": wid,
                "sim": round(float(sim or 0.0), 4),
                "ts": now,
            },
        )
        clear_emb_sql = ", embedding = NULL" if merged_disc == "never" else ""
        cur_w = c.execute(
            "UPDATE memories SET kind = ?, proof_count = ?, importance = ?, fact_key = ?, "
            "keywords_json = ?, last_mentioned_ts = ?, last_recalled_ts = ?, "
            "source_event_ids_json = ?, root_lineage_id = ?, provenance = ?, confidence = ?, "
            "disclosure_policy = ?, evidence_origin = ?, distinct_sessions_json = ?, "
            f"history_json = ?, updated_at = ?{clear_emb_sql} "
            "WHERE id = ? AND status = 'active' AND updated_at = ?",
            (
                merged_kind,
                merged_proof,
                merged_imp,
                merged_fk,
                merged_kws_json,
                merged_last_mentioned,
                merged_last_recalled,
                merged_evts_json,
                merged_lineage,
                merged_prov,
                merged_conf,
                merged_disc,
                merged_origin,
                merged_sessions_json,
                winner_hist,
                now,
                wid,
                w_upd,
            ),
        )
        if cur_w.rowcount != 1:
            return {"ok": False, "merged": False, "reason": "stale_occ"}

        cur_l = c.execute(
            "UPDATE memories SET status = 'superseded', superseded_by = ?, "
            "history_json = ?, updated_at = ? "
            "WHERE id = ? AND status = 'active' AND updated_at = ?",
            (wid, loser_hist, now, lid, l_upd),
        )
        if cur_l.rowcount != 1:
            return {"ok": False, "merged": False, "reason": "stale_occ"}

        db.sync_memory_fts(
            c,
            mem_id=wid,
            scope=str(live_w["scope"] or ""),
            owner_uid=str(live_w["owner_uid"] or ""),
            group_id=str(live_w["group_id"] or ""),
            text=live_w_text,
            keywords=merged_kws,
            status="active",
            disclosure_policy=merged_disc,
        )
        db.delete_memory_fts(c, lid)
        if merged_disc == "never":
            _w_ouid = normalize.sanitize_uid(live_w["owner_uid"])
            _w_sc = str(live_w["scope"] or "")
            _w_cat = str(live_w["category"] or "")
            _emit_never_scrub(
                c,
                defer_scrub=defer_scrub,
                pending_never=pending_never,
                scrub_ts=scrub_ts,
                item=(wid, _w_ouid, _w_sc, live_w_text, merged_fk, _w_cat, merged_lineage),
                now=now,
            )
        return {
            "ok": True,
            "merged": True,
            "winner_id": wid,
            "loser_id": lid,
            "winner_fields": {
                "kind": merged_kind,
                "proof_count": merged_proof,
                "importance": merged_imp,
                "fact_key": merged_fk,
                "keywords_json": merged_kws_json,
                "last_mentioned_ts": merged_last_mentioned,
                "last_recalled_ts": merged_last_recalled,
                "source_event_ids_json": merged_evts_json,
                "root_lineage_id": merged_lineage,
                "provenance": merged_prov,
                "confidence": merged_conf,
                "disclosure_policy": merged_disc,
                "evidence_origin": merged_origin,
                "distinct_sessions_json": merged_sessions_json,
                "history_json": winner_hist,
                "updated_at": now,
            },
        }

    defer_scrub = conn is None
    pending_never: list[tuple[str, str, str, str, str, str, str]] = []
    scrub_ts: list[int] = []
    res = _run_with_conn(conn, db_path, _op)
    if pending_never:
        _run_deferred_never_scrub(db_path, pending_never, now_ts=scrub_ts[0] if scrub_ts else None)
    return res


def arbitrate_conflict(
    conn: sqlite3.Connection | None = None,
    *,
    older_id: str,
    newer_id: str,
    decision: str,
    reason: str = "",
    now_ts: int | None = None,
    older_updated_at: int | None = None,
    newer_updated_at: int | None = None,
    actor: str = "sleep",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Single Write Gate for Sleep Phase 2b conflict arbitration with strict trust-tier supremacy.

    - Low-trust row NEVER supersedes or knocks a higher-trust row (e.g. ``user_spontaneous``)
      into ``conflict_pending``; instead the low-trust row is superseded while the higher-trust
      row stays active.
    - ALWAYS propagates ``strictest_disclosure_policy`` onto the surviving row on any supersede.
    """
    oid = str(older_id or "").strip()
    nid = str(newer_id or "").strip()
    req_dec = str(decision or "").strip().lower()
    if not oid or not nid or oid == nid:
        return {"ok": False, "applied": False, "reason": "invalid_ids"}
    if req_dec not in ("supersede_old", "supersede_new", "conflict_pending", "keep_both"):
        return {"ok": False, "applied": False, "reason": "invalid_decision"}

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        live_o = c.execute("SELECT * FROM memories WHERE id = ?", (oid,)).fetchone()
        live_n = c.execute("SELECT * FROM memories WHERE id = ?", (nid,)).fetchone()
        if live_o is None or live_n is None:
            return {"ok": False, "applied": False, "reason": "not_found"}
        if str(live_o["status"] or "") != "active" or str(live_n["status"] or "") != "active":
            return {"ok": False, "applied": False, "reason": "not_active"}
        if int(live_o["retracted_at"] or 0) > 0 or int(live_n["retracted_at"] or 0) > 0:
            return {"ok": False, "applied": False, "reason": "retracted"}
        if (
            str(live_o["scope"] or "") != str(live_n["scope"] or "")
            or str(live_o["owner_uid"] or "") != str(live_n["owner_uid"] or "")
            or str(live_o["group_id"] or "") != str(live_n["group_id"] or "")
        ):
            return {"ok": False, "applied": False, "reason": "scope_mismatch"}

        o_upd = int(live_o["updated_at"] or 0)
        n_upd = int(live_n["updated_at"] or 0)
        if older_updated_at is not None and o_upd != int(older_updated_at):
            return {"ok": False, "applied": False, "reason": "stale_occ"}
        if newer_updated_at is not None and n_upd != int(newer_updated_at):
            return {"ok": False, "applied": False, "reason": "stale_occ"}

        o_origin = _effective_trust_origin(live_o)
        n_origin = _effective_trust_origin(live_n)
        o_rank = trust_rank(o_origin)
        n_rank = trust_rank(n_origin)

        eff_dec = req_dec
        eff_reason = str(reason or "")[:120]
        if eff_dec == "supersede_old" and not can_overwrite_trust(n_origin, o_origin):
            eff_dec = "supersede_new"
            eff_reason = "trust_tier_supremacy_protected_older"
        elif eff_dec == "supersede_new" and not can_overwrite_trust(o_origin, n_origin):
            eff_dec = "supersede_old"
            eff_reason = "trust_tier_supremacy_protected_newer"
        elif eff_dec == "conflict_pending":
            if o_rank > n_rank:
                eff_dec = "supersede_new"
                eff_reason = "trust_tier_supremacy_protected_older"
            elif n_rank > o_rank:
                eff_dec = "supersede_old"
                eff_reason = "trust_tier_supremacy_protected_newer"

        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())

        if eff_dec in ("supersede_old", "supersede_new"):
            loser_row = live_o if eff_dec == "supersede_old" else live_n
            winner_row = live_n if eff_dec == "supersede_old" else live_o
            loser_upd = o_upd if eff_dec == "supersede_old" else n_upd
            winner_upd = n_upd if eff_dec == "supersede_old" else o_upd
            l_id = str(loser_row["id"])
            w_id = str(winner_row["id"])

            l_hist = db.append_history(
                loser_row["history_json"],
                {
                    "action": "sleep_conflict_superseded",
                    "superseded_by": w_id,
                    "reason": eff_reason,
                    "ts": now,
                },
            )
            cur_l = c.execute(
                "UPDATE memories SET status = 'superseded', superseded_by = ?, "
                "history_json = ?, updated_at = ? "
                "WHERE id = ? AND status = 'active' AND updated_at = ?",
                (w_id, l_hist, now, l_id, loser_upd),
            )
            if cur_l.rowcount != 1:
                return {"ok": False, "applied": False, "reason": "stale_occ"}
            db.delete_memory_fts(c, l_id)

            w_old_dp = str(winner_row["disclosure_policy"] or "normal")
            strict_dp = strictest_disclosure_policy(w_old_dp, loser_row["disclosure_policy"])
            if strict_dp != w_old_dp:
                w_hist = db.append_history(
                    winner_row["history_json"],
                    {
                        "action": "disclosure_policy_propagated",
                        "from_id": l_id,
                        "old_policy": w_old_dp,
                        "new_policy": strict_dp,
                        "actor": str(actor or "sleep"),
                        "ts": now,
                    },
                )
                clear_emb_sql = ", embedding = NULL" if strict_dp == "never" else ""
                cur_w = c.execute(
                    f"UPDATE memories SET disclosure_policy = ?, history_json = ?, updated_at = ?{clear_emb_sql} "
                    "WHERE id = ? AND status = 'active' AND updated_at = ?",
                    (strict_dp, w_hist, now, w_id, winner_upd),
                )
                if cur_w.rowcount != 1:
                    return {"ok": False, "applied": False, "reason": "stale_occ"}
                db.sync_memory_fts(
                    c,
                    mem_id=w_id,
                    scope=str(winner_row["scope"] or ""),
                    owner_uid=str(winner_row["owner_uid"] or ""),
                    group_id=str(winner_row["group_id"] or ""),
                    text=str(winner_row["text"] or ""),
                    keywords=db.json_loads_safe(winner_row["keywords_json"], []),
                    status="active",
                    disclosure_policy=strict_dp,
                )
                if strict_dp == "never":
                    _emit_never_scrub(
                        c,
                        defer_scrub=defer_scrub,
                        pending_never=pending_never,
                        scrub_ts=scrub_ts,
                        item=(
                            w_id,
                            normalize.sanitize_uid(winner_row["owner_uid"]),
                            str(winner_row["scope"] or ""),
                            str(winner_row["text"] or ""),
                            str(winner_row["fact_key"] or ""),
                            str(winner_row["category"] or ""),
                            str(winner_row["root_lineage_id"] or ""),
                        ),
                        now=now,
                    )

            return {
                "ok": True,
                "applied": True,
                "decision": req_dec,
                "effective_decision": eff_dec,
                "winner_id": w_id,
                "superseded_id": l_id,
                "propagated_disclosure_policy": strict_dp,
                "reason": eff_reason,
            }

        if eff_dec == "conflict_pending":
            cg_id = f"cg_{_conflict_pair_sig(oid, str(live_o['text'] or ''), nid, str(live_n['text'] or ''))}"
            o_hist = db.append_history(
                live_o["history_json"],
                {"action": "conflict_flagged", "partner_id": nid, "reason": eff_reason, "ts": now},
            )
            n_hist = db.append_history(
                live_n["history_json"],
                {"action": "conflict_flagged", "partner_id": oid, "reason": eff_reason, "ts": now},
            )
            cur_o = c.execute(
                "UPDATE memories SET status = 'conflict_pending', conflict_group_id = ?, "
                "history_json = ?, updated_at = ? WHERE id = ? AND status = 'active' AND updated_at = ?",
                (cg_id, o_hist, now, oid, o_upd),
            )
            if cur_o.rowcount != 1:
                return {"ok": False, "applied": False, "reason": "stale_occ"}
            cur_n = c.execute(
                "UPDATE memories SET status = 'conflict_pending', conflict_group_id = ?, "
                "history_json = ?, updated_at = ? WHERE id = ? AND status = 'active' AND updated_at = ?",
                (cg_id, n_hist, now, nid, n_upd),
            )
            if cur_n.rowcount != 1:
                return {"ok": False, "applied": False, "reason": "stale_occ"}
            db.delete_memory_fts(c, oid)
            db.delete_memory_fts(c, nid)
            return {
                "ok": True,
                "applied": True,
                "decision": req_dec,
                "effective_decision": eff_dec,
                "conflict_group_id": cg_id,
                "flagged_ids": [oid, nid],
                "reason": eff_reason,
            }

        # eff_dec == "keep_both"
        pair_sig = _conflict_pair_sig(oid, str(live_o["text"] or ""), nid, str(live_n["text"] or ""))
        o_hist = db.append_history(
            live_o["history_json"],
            {"action": "sleep_keep_both", "partner_id": nid, "sig": pair_sig, "reason": eff_reason, "ts": now},
        )
        n_hist = db.append_history(
            live_n["history_json"],
            {"action": "sleep_keep_both", "partner_id": oid, "sig": pair_sig, "reason": eff_reason, "ts": now},
        )
        cur_o = c.execute(
            "UPDATE memories SET history_json = ?, updated_at = ? "
            "WHERE id = ? AND status = 'active' AND updated_at = ?",
            (o_hist, now, oid, o_upd),
        )
        if cur_o.rowcount != 1:
            return {"ok": False, "applied": False, "reason": "stale_occ"}
        cur_n = c.execute(
            "UPDATE memories SET history_json = ?, updated_at = ? "
            "WHERE id = ? AND status = 'active' AND updated_at = ?",
            (n_hist, now, nid, n_upd),
        )
        if cur_n.rowcount != 1:
            return {"ok": False, "applied": False, "reason": "stale_occ"}
        return {
            "ok": True,
            "applied": True,
            "decision": req_dec,
            "effective_decision": eff_dec,
            "pair_sig": pair_sig,
            "older_history_json": o_hist,
            "newer_history_json": n_hist,
            "updated_at": now,
            "reason": eff_reason,
        }

    defer_scrub = conn is None
    pending_never: list[tuple[str, str, str, str, str, str, str]] = []
    scrub_ts: list[int] = []
    res = _run_with_conn(conn, db_path, _op)
    if pending_never:
        _run_deferred_never_scrub(db_path, pending_never, now_ts=scrub_ts[0] if scrub_ts else None)
    return res


# ---------------------------------------------------------------------------
# 4. Profiles & Relations Write Gates
# ---------------------------------------------------------------------------

def upsert_profile(
    conn: sqlite3.Connection | None = None,
    *,
    profile_key: str,
    scope: str,
    entity_id: str,
    summary: str | None = None,
    relationship: str | None = None,
    nicknames: list[str] | None = None,
    group_id: str = "",
    event_ts: int = 0,
    evidence_origin: str = "user_spontaneous",
    now_ts: int | None = None,
    actor: str = "",
    bot_qq_id: str = "",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Create or update a profile enforcing redaction, pollution/sensitivity gates, and non-bot guard."""
    pkey = str(profile_key or "").strip()
    sc = str(scope or "").strip()
    eid = normalize.sanitize_uid(entity_id)
    gid = normalize.sanitize_uid(group_id)
    if not pkey or not sc or not eid:
        return {"ok": False, "reason": "invalid_profile_identifiers"}
    if sc != f"group:{eid}" and _is_bot_id(eid, bot_qq_id):
        return {"ok": False, "reason": "bot_owner_forbidden"}

    # B-R5 P2-1 & B-R6 P2-3: Validate raw summary, relationship, and every nickname via _field_violation()
    # BEFORE redaction/truncation, block restricted-disclosure content from unconditional L0 profiles,
    # and strip spoofed role tags from nicknames/fields.
    def _has_restricted_l0_disclosure(val: str) -> bool:
        if not val:
            return False
        if firewall.normalize_disclosure_policy("normal", text=val) != "normal":
            return True
        return any(
            cls and firewall.normalize_disclosure_policy("normal", text=cls) != "normal"
            for cl in firewall._TOMBSTONE_CLAUSE_SPLIT_RE.split(val)
            for cls in (cl.strip(),)
        )

    def _is_standalone_nick_never(val: str) -> bool:
        if not val:
            return False
        if firewall.normalize_disclosure_policy("normal", text=val, allow_never=True) == "never":
            return True
        sp = firewall.normalize_for_span(val)
        if sp and firewall.normalize_disclosure_policy("normal", text=sp, allow_never=True) == "never":
            return True
        return any(
            cls and firewall.normalize_disclosure_policy("normal", text=cls, allow_never=True) == "never"
            for cl in firewall._TOMBSTONE_CLAUSE_SPLIT_RE.split(val)
            for cls in (cl.strip(),)
        )

    def _is_nick_self_normal(val: str) -> bool:
        if not val:
            return False
        if _has_restricted_l0_disclosure(val):
            return False
        sp = firewall.normalize_for_span(val)
        return (not sp) or (firewall.normalize_disclosure_policy("normal", text=sp) == "normal")

    def _pair_has_restricted(a: str, b: str) -> bool:
        if not a or not b:
            return False
        return any(
            j and _has_restricted_l0_disclosure(j)
            for j in (
                f"{a} {b}",
                f"{a}{b}",
                f"{b}{a}",
                f"{b} {a}",
                firewall.normalize_for_span(f"{a}{b}"),
                firewall.normalize_for_span(f"{b}{a}"),
            )
        )

    def _validate_and_clean_profile_field(
        raw_val: str | None, *, max_len: int, violation_reason: str
    ) -> tuple[str | None, dict[str, Any] | None]:
        if raw_val is None:
            return None, None
        raw_s = str(raw_val).strip()
        if raw_s and _field_violation(raw_s):
            return None, {"ok": False, "reason": violation_reason}
        if raw_s and (
            _has_restricted_l0_disclosure(raw_s)
            or _has_restricted_l0_disclosure(firewall.normalize_for_span(raw_s))
        ):
            return None, {"ok": False, "reason": "restricted_disclosure_l0_blocked"}
        cleaned = normalize.sanitize_prompt_singleline(
            normalize.strip_spoofed_role_tags(normalize.redact_sensitive_text(raw_s)),
            max_len=max_len,
        )
        if cleaned and _field_violation(cleaned):
            return None, {"ok": False, "reason": violation_reason}
        if cleaned and (
            _has_restricted_l0_disclosure(cleaned)
            or _has_restricted_l0_disclosure(firewall.normalize_for_span(cleaned))
        ):
            return None, {"ok": False, "reason": "restricted_disclosure_l0_blocked"}
        return cleaned, None

    clean_summary, err = _validate_and_clean_profile_field(
        summary, max_len=300, violation_reason="polluted_or_sensitive_summary"
    )
    if err is not None:
        return err
    clean_rel, err = _validate_and_clean_profile_field(
        relationship, max_len=80, violation_reason="polluted_or_sensitive_relationship"
    )
    if err is not None:
        return err

    raw_s_pair = str(summary or "").strip() if summary is not None else ""
    raw_r_pair = str(relationship or "").strip() if relationship is not None else ""
    if _pair_has_restricted(raw_r_pair, raw_s_pair) or _pair_has_restricted(clean_rel or "", clean_summary or ""):
        return {"ok": False, "reason": "restricted_disclosure_l0_blocked"}

    clean_nicks: list[str] | None = None
    if nicknames is not None:
        n_list: list[str] = []
        seen: set[str] = set()
        for raw_n in nicknames:
            rn = str(raw_n or "").strip()
            if not rn:
                continue
            if _field_violation(rn):
                return {"ok": False, "reason": "polluted_or_sensitive_nickname"}
            # Align with ingest.py: only block standalone nicknames on explicit 'never' (NOT benign
            # standalone funny 'implicit_only' cards like "芒果过敏患者" or "对上班过敏").
            if _is_standalone_nick_never(rn):
                return {"ok": False, "reason": "restricted_disclosure_l0_blocked"}
            cn = normalize.sanitize_prompt_singleline(
                normalize.strip_spoofed_role_tags(normalize.redact_sensitive_text(rn)),
                max_len=48,
            )
            if cn and _is_standalone_nick_never(cn):
                return {"ok": False, "reason": "restricted_disclosure_l0_blocked"}
            if cn and cn not in seen and not _field_violation(cn):
                seen.add(cn)
                n_list.append(cn)
        if len(n_list) >= 2:
            normal_nicks = [_nk for _nk in n_list if _is_nick_self_normal(_nk)]
            if (
                len(normal_nicks) >= 2
                and any(
                    _nj and _has_restricted_l0_disclosure(_nj)
                    for _nj in (
                        " ".join(normal_nicks),
                        "".join(normal_nicks),
                        " ".join(reversed(normal_nicks)),
                        "".join(reversed(normal_nicks)),
                        firewall.normalize_for_span("".join(normal_nicks)),
                        firewall.normalize_for_span("".join(reversed(normal_nicks))),
                    )
                )
            ) or find_restricted_disclosure_tainted_nicks(n_list):
                return {"ok": False, "reason": "restricted_disclosure_l0_blocked"}
        clean_nicks = n_list[-10:]

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())
        row = c.execute("SELECT * FROM profiles WHERE profile_key = ?", (pkey,)).fetchone()

        merged_s = (str(row["summary"] or "") if row is not None else "") if clean_summary is None else clean_summary
        merged_r = (str(row["relationship"] or "") if row is not None else "") if clean_rel is None else clean_rel
        merged_nicks: list[str] = (
            list(clean_nicks)
            if clean_nicks is not None
            else [
                str(nk or "").strip()
                for nk in (db.json_loads_safe(row["nicknames_json"], []) if row is not None else [])
                if str(nk or "").strip()
            ]
        )
        if _pair_has_restricted(merged_r, merged_s):
            return {"ok": False, "reason": "restricted_disclosure_l0_blocked"}
        # Cross-field 2-way / 3-way restricted-disclosure split checks run ONLY on nicknames that
        # are themselves "normal" (preventing standalone funny "过敏" cards from bricking clean
        # summary/relationship updates, while still catching split attacks across fields).
        normal_merged_nicks = [_nk for _nk in merged_nicks if _is_nick_self_normal(_nk)]
        if normal_merged_nicks and (merged_s or merged_r):
            if any(
                _pair_has_restricted(_nk, _fld)
                for _nk in normal_merged_nicks
                for _fld in (merged_s, merged_r)
                if _fld
            ):
                return {"ok": False, "reason": "restricted_disclosure_l0_blocked"}
        if normal_merged_nicks and merged_r and merged_s:
            for _nk in normal_merged_nicks:
                if any(
                    _tj and _has_restricted_l0_disclosure(_tj)
                    for _tj in (
                        f"{_nk}{merged_r}{merged_s}",
                        f"{_nk} {merged_r} {merged_s}",
                        f"{_nk}{merged_s}{merged_r}",
                        f"{merged_r}{_nk}{merged_s}",
                        f"{merged_r}{merged_s}{_nk}",
                        f"{merged_s}{merged_r}{_nk}",
                        f"{merged_s}{_nk}{merged_r}",
                        firewall.normalize_for_span(f"{_nk}{merged_r}{merged_s}"),
                        firewall.normalize_for_span(f"{merged_s}{merged_r}{_nk}"),
                    )
                ):
                    return {"ok": False, "reason": "restricted_disclosure_l0_blocked"}

        # B-R8 P1-4: Enforce tombstone guard on profile nicknames, summary, and relationship (fail-closed
        # when event_ts == 0; callers with verified post-tombstone event_ts may pass it).
        prof_owner_uid = "" if sc == f"group:{eid}" else eid
        prof_gid = normalize.sanitize_uid(sc[6:]) if sc.startswith("group:") else gid
        never_owner_uid = eid if (sc == "user_public" or sc.startswith("dm:")) else ""

        # B-R9 P1-1, B-R13 P2-2, R15 P2-4, R16 P1-1/P2-1 & R19 P1-4: Single-pass active 'never'
        # guard across nicknames (1-way/2-nick/3-nick/full), relationship, summary, and 2-way/3-way joins.
        prof_never_specs = (
            load_active_never_match_specs(c)
            if (merged_nicks or merged_r or merged_s)
            else []
        )
        if prof_never_specs:
            _chk_nicks, _chk_r, _chk_s, _chg_n, _chg_r, _chg_s = scrub_profile_row_for_never_specs(
                merged_nicks,
                merged_r,
                merged_s,
                prof_never_specs,
                owner_uid=never_owner_uid,
            )
            if _chg_n or _chg_r or _chg_s:
                return {
                    "ok": False,
                    "reason": "active_never_policy_protected",
                }
            # Also check explicit clause splits of incoming fields against preloaded prof_never_specs
            extra_never_fields: list[str] = []
            for fv in (clean_summary, clean_rel):
                if fv:
                    extra_never_fields.append(fv)
            if clean_nicks:
                extra_never_fields.extend(clean_nicks)
            for fv in extra_never_fields:
                for cl in _NEVER_CLAUSE_SPLIT_RE.split(fv):
                    cls = cl.strip()
                    if len(cls) >= 2 and cls != fv and text_matches_active_never_specs(
                        cls, prof_never_specs, owner_uid=never_owner_uid
                    ):
                        return {
                            "ok": False,
                            "reason": "active_never_policy_protected",
                        }

        # B-R8 P1-4, R16 P1-1/P2-1, R17 P1-5 & R19 P1-2/P1-4: Single-query participant-prefiltered
        # tombstone guard across nicknames, relationship, summary, and 2-way/3-way joins (< 5ms WAL).
        if (
            (clean_summary is not None or clean_rel is not None or clean_nicks is not None)
            and (merged_nicks or merged_r or merged_s)
        ):
            try:
                has_any_tomb = c.execute("SELECT 1 FROM memory_tombstones LIMIT 1").fetchone() is not None
            except sqlite3.Error:
                has_any_tomb = False
            if has_any_tomb:
                prof_owner_names: set[str] = set()
                if clean_nicks:
                    for nk in clean_nicks:
                        sn = normalize.strip_invisible_and_nfkc(nk).strip()
                        if len(sn) >= 2:
                            prof_owner_names.add(sn)
                if row is not None:
                    for nk in db.json_loads_safe(row["nicknames_json"], []):
                        sn = normalize.strip_invisible_and_nfkc(str(nk or "")).strip()
                        if len(sn) >= 2:
                            prof_owner_names.add(sn)
                if prof_owner_uid:
                    prof_owner_names.update(firewall._collect_owner_names(prof_owner_uid, conn=c))
                eff_ev_ts = max(0, int(event_ts or 0))
                eff_origin = str(evidence_origin or "user_spontaneous").strip().lower() or "user_spontaneous"
                prof_tombs = load_active_tombstones_for_handoff(
                    c,
                    [sc, "user_public"],
                    owner_uid=prof_owner_uid,
                    include_owner_all_scopes=True,
                )
                prof_all_span = firewall.normalize_for_span(
                    " ".join(merged_nicks) + f" {merged_r} {merged_s}"
                )
                for t in prof_tombs:
                    t_sc = str(t.get("scope") or "").strip()
                    t_ouid = str(t.get("owner_uid") or "").strip()
                    if prof_owner_uid:
                        if t_ouid and t_ouid != prof_owner_uid:
                            continue
                        if (not t_ouid) and t_sc != sc and t_sc != "user_public":
                            continue
                    else:
                        if (not t_ouid) and t_sc != sc and t_sc != "user_public":
                            continue
                    t_ts = int(t.get("retracted_at_ts") or 0)
                    if eff_ev_ts <= t_ts:
                        blk_reason = "tombstone_historical_block"
                    elif eff_origin in ("model_inferred", "reactive_to_bot", "group_observed"):
                        blk_reason = "tombstone_low_trust_block"
                    else:
                        continue
                    t_norm_v = str(t.get("normalized_text") or "")
                    t_on_raw = t.get("owner_names")
                    if prof_owner_uid:
                        t_onames = set(prof_owner_names) | (set(t_on_raw) if t_on_raw else set())
                    elif t_ouid:
                        has_hint = bool(
                            (t_ouid in prof_all_span)
                            or (
                                t_on_raw
                                and any(
                                    len(nsp) >= 2 and nsp in prof_all_span
                                    for nm in t_on_raw
                                    for nsp in (firewall.normalize_for_span(nm),)
                                )
                            )
                        )
                        if has_hint:
                            t_onames = set(t_on_raw) if t_on_raw else set()
                        else:
                            t_onames = set()
                            if t_norm_v and len(t_norm_v) < 5 and t_norm_v != prof_all_span:
                                continue
                    else:
                        t_onames = set(t_on_raw) if t_on_raw else set()
                    _, _, _, chg_tn, chg_tr, chg_ts = scrub_profile_row_for_tombstone(
                        merged_nicks,
                        merged_r,
                        merged_s,
                        t_fk=str(t.get("fact_key") or ""),
                        t_norm=t_norm_v,
                        owner_names=t_onames or None,
                    )
                    if chg_tn or chg_tr or chg_ts:
                        return {
                            "ok": False,
                            "reason": blk_reason,
                            "tombstone_id": int(t.get("id") or 0),
                        }

        if row is None:
            s_val = clean_summary or ""
            r_val = clean_rel or ""
            n_val = clean_nicks if clean_nicks is not None else []
            sg_val = [gid] if gid else []
            prof_upd = now if (s_val or r_val) else 0
            c.execute(
                "INSERT INTO profiles("
                "profile_key, scope, entity_id, nicknames_json, seen_groups_json, "
                "relationship, summary, msg_count, first_seen_ts, last_seen_ts, updated_at, profile_updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
                (
                    pkey,
                    sc,
                    eid,
                    db.json_dumps_compact(n_val),
                    db.json_dumps_compact(sg_val),
                    r_val,
                    s_val,
                    now,
                    now,
                    now,
                    prof_upd,
                ),
            )
            if gid and sc == "user_public" and not _is_bot_id(eid, bot_qq_id):
                c.execute(
                    "INSERT INTO group_members(group_id, user_id, last_seen_ts) VALUES (?, ?, ?) "
                    "ON CONFLICT(group_id, user_id) DO UPDATE SET last_seen_ts = MAX(last_seen_ts, excluded.last_seen_ts)",
                    (gid, eid, now),
                )
            return {"ok": True, "action": "insert", "profile_key": pkey}

        old_s = str(row["summary"] or "")
        old_r = str(row["relationship"] or "")
        new_s = old_s if clean_summary is None else clean_summary
        new_r = old_r if clean_rel is None else clean_rel
        new_n = (
            db.json_dumps_compact(clean_nicks)
            if clean_nicks is not None
            else str(row["nicknames_json"] or "[]")
        )
        seen_groups = [
            normalize.sanitize_uid(g)
            for g in db.json_loads_safe(row["seen_groups_json"], [])
            if normalize.sanitize_uid(g)
        ]
        if gid:
            if gid in seen_groups:
                seen_groups.remove(gid)
            seen_groups.append(gid)
            seen_groups = seen_groups[-30:]

        semantic_changed = (new_s != old_s) or (new_r != old_r)
        prof_upd = now if semantic_changed else int(row["profile_updated_at"] or 0)
        c.execute(
            "UPDATE profiles SET nicknames_json = ?, seen_groups_json = ?, relationship = ?, "
            "summary = ?, updated_at = ?, profile_updated_at = ? WHERE profile_key = ?",
            (new_n, db.json_dumps_compact(seen_groups), new_r, new_s, now, prof_upd, pkey),
        )
        if gid and sc == "user_public" and not _is_bot_id(eid, bot_qq_id):
            c.execute(
                "INSERT INTO group_members(group_id, user_id, last_seen_ts) VALUES (?, ?, ?) "
                "ON CONFLICT(group_id, user_id) DO UPDATE SET last_seen_ts = MAX(last_seen_ts, excluded.last_seen_ts)",
                (gid, eid, now),
            )
        if actor and semantic_changed:
            db.log_audit(
                c,
                run_type=str(actor),
                chat_key="",
                action="upsert_profile",
                target_id=pkey,
                detail={"scope": sc, "entity_id": eid},
                created_at=now,
            )
        return {"ok": True, "action": "update", "profile_key": pkey, "changed": semantic_changed}

    return _run_with_conn(conn, db_path, _op)


def upsert_relation(
    conn: sqlite3.Connection | None = None,
    *,
    scope: str,
    group_id: str = "",
    src_type: str = "user",
    src_id: str,
    rel_type: str,
    dst_type: str = "user",
    dst_id: str,
    note: str = "",
    evidence_origin: str = "legacy_v3",
    source_window_id: str = "",
    event_ts: int = 0,
    now_ts: int | None = None,
    is_group: bool = False,
    bot_qq_id: str = "",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Upsert a relation enforcing group scope isolation, redaction/pollution gates,
    and ``relations.evidence_origin`` trust-tier supremacy on ``note``.
    """
    sc_in = str(scope or "").strip()
    gid_in = normalize.sanitize_uid(group_id)

    # Group-extracted relations MUST be forced to scope=group:<gid> (NEVER user_public!)
    if is_group or gid_in or sc_in.startswith("group:"):
        eff_gid = gid_in or (normalize.sanitize_uid(sc_in[6:]) if sc_in.startswith("group:") else "")
        if not eff_gid:
            return {"ok": False, "action": "reject", "reason": "group_relation_missing_group_id"}
        eff_scope = f"group:{eff_gid}"
    else:
        eff_gid = ""
        eff_scope = sc_in
        if not eff_scope or not (eff_scope == "user_public" or eff_scope.startswith("dm:")):
            return {"ok": False, "action": "reject", "reason": "invalid_scope"}

    s_type = str(src_type or "user").strip().lower() or "user"
    d_type = str(dst_type or "user").strip().lower() or "user"
    s_id = normalize.sanitize_uid(src_id)
    d_id = normalize.sanitize_uid(dst_id)
    if not s_id or not d_id or (s_type == d_type and s_id == d_id):
        return {"ok": False, "action": "reject", "reason": "invalid_relation_endpoints"}
    # B-R3 P3-1: Reject bot or BOT_QQ_ID as relation endpoint
    if _is_bot_id(s_id, bot_qq_id) or _is_bot_id(d_id, bot_qq_id):
        return {"ok": False, "action": "reject", "reason": "bot_relation_forbidden"}

    raw_rel = str(rel_type or "").strip()
    raw_note = str(note or "").strip()
    if not raw_rel:
        return {"ok": False, "action": "reject", "reason": "empty_rel_type"}
    # B-R4 P2-2 & D-R4 P2-3: Check sensitivity, pollution, and META_MEMORY_RE BEFORE redaction
    # so sensitive secrets and prompt injections are rejected instead of stored as "[REDACTED:SECRET]".
    if _field_violation(raw_rel) or (raw_note and _field_violation(raw_note)):
        return {"ok": False, "action": "reject", "reason": "polluted_or_sensitive_relation"}

    clean_rel = normalize.sanitize_prompt_singleline(
        normalize.strip_spoofed_role_tags(normalize.redact_sensitive_text(raw_rel)),
        max_len=32,
    )
    clean_note = normalize.sanitize_prompt_singleline(
        normalize.strip_spoofed_role_tags(normalize.redact_sensitive_text(raw_note)),
        max_len=120,
    )
    if not clean_rel:
        return {"ok": False, "action": "reject", "reason": "empty_rel_type"}
    if _field_violation(clean_rel) or (clean_note and _field_violation(clean_note)):
        return {"ok": False, "action": "reject", "reason": "polluted_or_sensitive_relation"}

    # B-R11 P2-1, B-R12 P2-5, B-R14 P2-3 & R15 P2-2: Block restricted-disclosure facts (e.g. allergies,
    # including reversed/punctuation-separated splits across rel_type + note and merged notes).
    def _has_restricted_rel_disclosure(r_txt: str, n_txt: str) -> bool:
        cands: list[str] = [
            r_txt,
            n_txt,
            f"{r_txt} {n_txt}".strip(),
            f"{r_txt}{n_txt}".strip(),
            f"{n_txt} {r_txt}".strip(),
            f"{n_txt}{r_txt}".strip(),
            firewall.normalize_for_span(f"{r_txt}{n_txt}"),
            firewall.normalize_for_span(f"{n_txt}{r_txt}"),
            firewall.normalize_for_span(n_txt),
            firewall.normalize_for_span(r_txt),
        ]
        if n_txt:
            n_segs = [seg.strip() for seg in re.split(r"[；;，,\n\r]+", n_txt) if seg.strip()]
            if len(n_segs) >= 2:
                cands.append("".join(reversed(n_segs)))
                cands.append(firewall.normalize_for_span("".join(reversed(n_segs))))
                for idx_a, seg_a in enumerate(n_segs[:8]):
                    for idx_b, seg_b in enumerate(n_segs[:8]):
                        if idx_a != idx_b:
                            cands.append(firewall.normalize_for_span(f"{seg_a}{seg_b}"))
        return any(
            c_txt and firewall.normalize_disclosure_policy("normal", text=c_txt) != "normal"
            for c_txt in cands
        )

    if _has_restricted_rel_disclosure(raw_rel, raw_note) or _has_restricted_rel_disclosure(
        clean_rel, clean_note
    ):
        return {"ok": False, "action": "reject", "reason": "restricted_disclosure_relation_blocked"}

    new_origin = str(evidence_origin or "legacy_v3").strip().lower() or "legacy_v3"
    eff_ev_ts = max(0, int(event_ts or 0))

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())

        # B-R9 P1-1 & B-R14 P2-3: Block relation writes conflicting with any active 'never' memory or tombstone
        src_names = (
            sorted(firewall._collect_owner_names(s_id, conn=c), key=len, reverse=True)
            if (s_type == "user" and s_id)
            else []
        )
        dst_names = (
            sorted(firewall._collect_owner_names(d_id, conn=c), key=len, reverse=True)
            if (d_type == "user" and d_id)
            else []
        )
        src_label = src_names[0] if src_names else ""
        dst_label = dst_names[0] if dst_names else ""
        rel_check_owners: list[str] = []
        if s_type == "user" and s_id:
            rel_check_owners.append(s_id)
        if d_type == "user" and d_id and d_id not in rel_check_owners:
            rel_check_owners.append(d_id)
        if eff_gid or not rel_check_owners:
            if "" not in rel_check_owners:
                rel_check_owners.append("")

        rel_never_specs = load_active_never_match_specs(c)

        def _rel_check_candidates(rel_txt: str, note_txt: str) -> list[str]:
            return _relation_candidate_texts(
                rel_txt,
                note_txt,
                src_name=src_label,
                dst_name=dst_label,
                include_endpoint_joins=True,
                include_note_first=True,
            )

        def _rel_hits_active_never(rel_txt: str, note_txt: str) -> bool:
            if not rel_never_specs:
                return False
            return any(
                text_matches_active_never_specs(chk_txt, rel_never_specs, allow_bucket_only=False)
                for chk_txt in _rel_check_candidates(rel_txt, note_txt)
            )

        def _rel_hits_tombstone(rel_txt: str, note_txt: str) -> dict[str, Any] | None:
            check_texts = _rel_check_candidates(rel_txt, note_txt)
            for chk_ouid in rel_check_owners:
                if chk_ouid and chk_ouid == s_id:
                    chk_onames = set(src_names) or None
                elif chk_ouid and chk_ouid == d_id:
                    chk_onames = set(dst_names) or None
                else:
                    chk_onames = None
                for chk_txt in check_texts:
                    tomb = firewall.check_tombstone_block(
                        c,
                        scope=eff_scope,
                        owner_uid=chk_ouid,
                        group_id=eff_gid if eff_scope.startswith("group:") else "",
                        fact_key="",
                        text=chk_txt,
                        event_ts=eff_ev_ts,
                        evidence_origin=new_origin,
                        pragmatic_mode="literal_assertion",
                        owner_names=chk_onames,
                    )
                    if tomb is not None:
                        return tomb
            return None

        if _rel_hits_active_never(clean_rel, clean_note):
            return {
                "ok": False,
                "action": "reject",
                "reason": "active_never_policy_protected",
            }
        rel_tomb = _rel_hits_tombstone(clean_rel, clean_note)
        if rel_tomb is not None:
            return {
                "ok": False,
                "action": "reject",
                "reason": str(rel_tomb["reason"]),
                "tombstone_id": int(rel_tomb["tombstone_id"]),
            }

        existing_rows = [
            dict(r)
            for r in c.execute(
                "SELECT id, rel_type, note, proof_count, evidence_origin "
                "FROM relations "
                "WHERE scope = ? AND group_id = ? AND src_type = ? AND src_id = ? "
                "  AND dst_type = ? AND dst_id = ?",
                (eff_scope, eff_gid, s_type, s_id, d_type, d_id),
            ).fetchall()
        ]
        merge = quality_gate.classify_relation_merge(clean_rel, clean_note, existing_rows)
        act = str(merge.get("action") or "add")

        if act in ("update", "noop") and merge.get("matched_id") is not None:
            matched_id = int(merge["matched_id"])
            matched_row = next((r for r in existing_rows if int(r["id"]) == matched_id), None)
            ex_origin = (
                str((matched_row or {}).get("evidence_origin") or "legacy_v3").strip().lower()
                or "legacy_v3"
            )
            ex_note = str((matched_row or {}).get("note") or "")
            merged_note = str(merge.get("merged_note") or ex_note)
            merged_note_variants: list[str] = []
            for _mn in (
                merged_note,
                f"{clean_note} {ex_note}".strip() if (clean_note and ex_note) else "",
                f"{clean_note}{ex_note}".strip() if (clean_note and ex_note) else "",
                firewall.normalize_for_span(f"{clean_note}{ex_note}") if (clean_note and ex_note) else "",
            ):
                if _mn and _mn not in merged_note_variants:
                    merged_note_variants.append(_mn)
            if any(_has_restricted_rel_disclosure(clean_rel, _mn) for _mn in merged_note_variants):
                return {
                    "ok": False,
                    "action": "reject",
                    "reason": "restricted_disclosure_relation_blocked",
                }
            if any(
                _mn != clean_note and _rel_hits_active_never(clean_rel, _mn)
                for _mn in merged_note_variants
            ):
                return {
                    "ok": False,
                    "action": "reject",
                    "reason": "active_never_policy_protected",
                }
            for _mn in merged_note_variants:
                if _mn != clean_note:
                    merged_tomb = _rel_hits_tombstone(clean_rel, _mn)
                    if merged_tomb is not None:
                        return {
                            "ok": False,
                            "action": "reject",
                            "reason": str(merged_tomb["reason"]),
                            "tombstone_id": int(merged_tomb["tombstone_id"]),
                        }

            # Trust-tier supremacy: lower-trust origin NEVER overwrites higher-trust relations.note
            # and NEVER inflates proof_count on noop (B-R2 P2-2)!
            if not can_overwrite_trust(new_origin, ex_origin):
                if act == "update" and merged_note != ex_note:
                    return {
                        "ok": False,
                        "action": "reject",
                        "reason": "trust_tier_supremacy_blocked",
                        "id": matched_id,
                        "existing_origin": ex_origin,
                    }
                return {
                    "ok": True,
                    "action": "noop",
                    "id": matched_id,
                    "scope": eff_scope,
                    "evidence_origin": ex_origin,
                }

            eff_origin = highest_trust_origin(ex_origin, new_origin)
            c.execute(
                "UPDATE relations SET note = ?, proof_count = proof_count + 1, "
                "source_window_id = CASE WHEN ? != '' THEN ? ELSE source_window_id END, "
                "evidence_origin = ?, updated_at = ? WHERE id = ?",
                (
                    merged_note,
                    str(source_window_id or ""),
                    str(source_window_id or ""),
                    eff_origin,
                    now,
                    matched_id,
                ),
            )
            return {
                "ok": True,
                "action": act,
                "id": matched_id,
                "scope": eff_scope,
                "note": merged_note,
                "evidence_origin": eff_origin,
            }

        cur = c.execute(
            "INSERT INTO relations("
            "scope, group_id, src_type, src_id, rel_type, dst_type, dst_id, "
            "note, proof_count, source_window_id, updated_at, evidence_origin"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
            (
                eff_scope,
                eff_gid,
                s_type,
                s_id,
                clean_rel,
                d_type,
                d_id,
                clean_note,
                str(source_window_id or ""),
                now,
                new_origin,
            ),
        )
        return {
            "ok": True,
            "action": "add",
            "id": int(cur.lastrowid or 0),
            "scope": eff_scope,
            "rel_type": clean_rel,
            "note": clean_note,
            "evidence_origin": new_origin,
        }

    return _run_with_conn(conn, db_path, _op)


# ---------------------------------------------------------------------------
# 5. Complete User Deletion (Right-to-be-Forgotten + Group Handoff Cleanup)
# ---------------------------------------------------------------------------

def _collect_user_cleanup_targets(
    c: sqlite3.Connection,
    clean_uid: str,
    dm_scope: str,
    private_key: str,
    now: int,
) -> tuple[set[str], list[str], set[str], set[str]]:
    """Collect ``(participated_groups, mem_ids, group_handoff_wids, dm_handoff_wids)`` for ``clean_uid``."""
    participated_groups: set[str] = set()
    for r in c.execute(
        "SELECT DISTINCT group_id FROM group_members WHERE user_id = ?",
        (clean_uid,),
    ).fetchall():
        g = normalize.sanitize_uid(r[0])
        if g:
            participated_groups.add(g)
    for r in c.execute(
        "SELECT seen_groups_json FROM profiles "
        "WHERE profile_key IN (?, ?) OR (entity_id = ? AND scope IN ('user_public', ?))",
        (f"user_public:{clean_uid}", dm_scope, clean_uid, dm_scope),
    ).fetchall():
        for raw_g in db.json_loads_safe(r[0], []):
            g = normalize.sanitize_uid(raw_g)
            if g:
                participated_groups.add(g)
    for r in c.execute(
        "SELECT DISTINCT group_id, scope FROM memories WHERE owner_uid = ? OR scope = ?",
        (clean_uid, dm_scope),
    ).fetchall():
        g = normalize.sanitize_uid(r[0])
        if g:
            participated_groups.add(g)
        sc_v = str(r[1] or "")
        if sc_v.startswith("group:"):
            g2 = normalize.sanitize_uid(sc_v[6:])
            if g2:
                participated_groups.add(g2)
    for r in c.execute(
        "SELECT DISTINCT group_id, chat_key FROM raw_messages WHERE sender_uid = ?",
        (clean_uid,),
    ).fetchall():
        g = normalize.sanitize_uid(r[0])
        if g:
            participated_groups.add(g)
        is_g, ck_g, _ = normalize.parse_chat_key(str(r[1] or ""))
        if is_g and ck_g:
            participated_groups.add(ck_g)
    for r in c.execute(
        "SELECT DISTINCT group_id FROM relations WHERE src_id = ? OR dst_id = ?",
        (clean_uid, clean_uid),
    ).fetchall():
        g = normalize.sanitize_uid(r[0])
        if g:
            participated_groups.add(g)

    mem_rows = c.execute(
        "SELECT id FROM memories WHERE owner_uid = ? OR scope = ?",
        (clean_uid, dm_scope),
    ).fetchall()
    mem_ids = [str(r[0]) for r in mem_rows if r[0]]

    group_handoffs_to_clean: set[str] = set()
    uid_token = f'"{clean_uid}"'
    for hrow in c.execute(
        "SELECT window_id, participant_uids_json FROM session_handoffs "
        "WHERE (chat_key GLOB 'g:*' OR chat_key GLOB 'group:*' OR chat_key GLOB 'G:*' OR chat_key GLOB 'GROUP:*') "
        "  AND instr(participant_uids_json, ?) > 0",
        (uid_token,),
    ).fetchall():
        wid = str(hrow[0] or "")
        p_list = [normalize.sanitize_uid(x) for x in db.json_loads_safe(hrow[1], [])]
        if wid and clean_uid in p_list:
            group_handoffs_to_clean.add(wid)

    for hrow in c.execute(
        "SELECT h.window_id FROM session_handoffs AS h "
        "WHERE (h.chat_key GLOB 'g:*' OR h.chat_key GLOB 'group:*' OR h.chat_key GLOB 'G:*' OR h.chat_key GLOB 'GROUP:*') "
        "  AND h.participant_uids_json = '[]' "
        "  AND h.created_at <= ? "
        "  AND h.msg_start_id > 0 "
        "  AND h.msg_end_id >= h.msg_start_id "
        "  AND EXISTS ("
        "      SELECT 1 FROM raw_messages AS rm "
        "      WHERE rm.chat_key = h.chat_key "
        "        AND rm.id BETWEEN h.msg_start_id AND h.msg_end_id "
        "        AND rm.sender_uid = ? "
        "        AND rm.role = 'user'"
        "  )",
        (now, clean_uid),
    ).fetchall():
        wid = str(hrow[0] or "")
        if wid:
            group_handoffs_to_clean.add(wid)

    if participated_groups:
        group_chat_keys: list[str] = []
        for gid in sorted(participated_groups):
            group_chat_keys.append(f"g:{gid}")
            group_chat_keys.append(f"group:{gid}")
            group_chat_keys.append(f"G:{gid}")
            group_chat_keys.append(f"GROUP:{gid}")
        for i in range(0, len(group_chat_keys), 400):
            batch = group_chat_keys[i : i + 400]
            ph = ",".join("?" for _ in batch)
            for hrow in c.execute(
                f"SELECT window_id FROM session_handoffs "
                f"WHERE chat_key IN ({ph}) "
                "  AND participant_uids_json = '[]' "
                "  AND created_at <= ?",
                (*batch, now),
            ).fetchall():
                wid = str(hrow[0] or "")
                if wid:
                    group_handoffs_to_clean.add(wid)

    dm_chat_keys = (dm_scope, private_key, f"DM:{clean_uid}", f"PRIVATE:{clean_uid}")
    dm_handoff_wids: set[str] = set()
    for hrow in c.execute(
        "SELECT window_id FROM session_handoffs WHERE chat_key IN (?, ?, ?, ?) "
        "UNION "
        "SELECT window_id FROM session_handoffs WHERE scope = ?",
        (*dm_chat_keys, dm_scope),
    ).fetchall():
        wid = str(hrow[0] or "")
        if wid:
            dm_handoff_wids.add(wid)

    return participated_groups, mem_ids, group_handoffs_to_clean, dm_handoff_wids


def _plan_recall_trace_cleanup(
    c: sqlite3.Connection,
    clean_uid: str,
    dm_scope: str,
    private_key: str,
    deleted_item_ids: set[str],
    *,
    min_id_exclusive: int = 0,
    max_id_inclusive: int = 0,
    include_direct: bool = True,
) -> tuple[list[int], list[tuple[int, str, str]]]:
    """Single-pass scan over ``recall_traces`` returning ``(delete_ids, update_rows)`` (C-R2 P1-1 & B-R2 P1-3)."""
    dm_low = dm_scope.lower()
    priv_low = private_key.lower()
    needles = sorted(
        {n for n in ({f'"{clean_uid}"', dm_scope, private_key} | deleted_item_ids) if n}
    )
    needle_res: list[re.Pattern[str]] = [
        re.compile("|".join(re.escape(n) for n in needles[i : i + 250]), re.IGNORECASE)
        for i in range(0, len(needles), 250)
    ]

    if min_id_exclusive > 0 and max_id_inclusive > 0:
        cur = c.execute(
            "SELECT id, sender_uid, chat_key, selected_json, omitted_json "
            "FROM recall_traces WHERE id > ? AND id <= ?",
            (min_id_exclusive, max_id_inclusive),
        )
    elif min_id_exclusive > 0:
        cur = c.execute(
            "SELECT id, sender_uid, chat_key, selected_json, omitted_json "
            "FROM recall_traces WHERE id > ?",
            (min_id_exclusive,),
        )
    elif max_id_inclusive > 0:
        cur = c.execute(
            "SELECT id, sender_uid, chat_key, selected_json, omitted_json "
            "FROM recall_traces WHERE id <= ?",
            (max_id_inclusive,),
        )
    else:
        cur = c.execute(
            "SELECT id, sender_uid, chat_key, selected_json, omitted_json FROM recall_traces"
        )

    def _item_belongs_to_deleted(item: Any) -> bool:
        if isinstance(item, dict):
            iid = str(item.get("id") or "").strip()
            if iid and iid in deleted_item_ids:
                return True
            if normalize.sanitize_uid(item.get("owner_uid")) == clean_uid:
                return True
            if str(item.get("scope") or "").strip().lower() == dm_low:
                return True
            return False
        if isinstance(item, str):
            s = item.strip()
            return s in deleted_item_ids or s == clean_uid
        return False

    delete_ids: list[int] = []
    update_rows: list[tuple[int, str, str]] = []
    for tr in cur:
        tid = int(tr[0])
        if include_direct:
            suid = normalize.sanitize_uid(tr[1])
            ck_low = str(tr[2] or "").strip().lower()
            if suid == clean_uid or ck_low in (dm_low, priv_low):
                delete_ids.append(tid)
                continue
        raw_sel = str(tr[3] or "[]")
        raw_omi = str(tr[4] or "[]")
        hit = False
        for pat in needle_res:
            if pat.search(raw_sel) or pat.search(raw_omi):
                hit = True
                break
        if not hit:
            continue
        sel_list = db.json_loads_safe(raw_sel, None)
        omi_list = db.json_loads_safe(raw_omi, None)
        if not isinstance(sel_list, list) or not isinstance(omi_list, list):
            delete_ids.append(tid)
            continue
        new_sel = [it for it in sel_list if not _item_belongs_to_deleted(it)]
        new_omi = [it for it in omi_list if not _item_belongs_to_deleted(it)]
        if len(new_sel) == len(sel_list) and len(new_omi) == len(omi_list):
            # Substring hit (e.g. inside text/note); fail-closed by deleting the trace row
            delete_ids.append(tid)
        elif not new_sel and not new_omi:
            delete_ids.append(tid)
        else:
            update_rows.append((tid, db.json_dumps_compact(new_sel), db.json_dumps_compact(new_omi)))

    return delete_ids, update_rows


def delete_user(
    conn: sqlite3.Connection | None = None,
    uid: str = "",
    *,
    now_ts: int | None = None,
    actor: str = "webui",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Atomically erase all data for ``uid`` and record deletion watermarks.

    - Records ``deleted_user_ts:<uid>`` watermark + bumps ``USER_MEMORY_DELETE_GENERATION``
    - Deletes user memories + purges FTS5
    - Deletes profiles, relations, tombstones, ``group_members``
    - Deletes DM ``raw_messages`` and pending/DLQ ``raw_messages`` by ``uid``
    - Deletes DM ``session_handoffs`` and group ``session_handoffs`` (including legacy ``'[]'``)
    - Scrubs/deletes ``recall_traces`` referencing ``uid``, ``dm:<uid>``, deleted ``mem_ids``,
      AND deleted ``handoff:<window_id>`` tokens in a single pre-scanned pass (<5ms WAL lock)!
    """
    clean_uid = normalize.sanitize_uid(uid)
    if not clean_uid:
        return {"ok": False, "deleted": False, "error": "invalid_uid"}

    dm_scope = f"dm:{clean_uid}"
    private_key = f"private:{clean_uid}"
    eff_now = db.now_ts() if now_ts is None else db.parse_ts(now_ts, db.now_ts())

    # C-R2 P1-1: When managing our own transaction (conn is None), pre-scan recall_traces
    # in ONE fast read_conn pass strictly OUTSIDE write_tx so 5,000 traces x 100 memories
    # holds the SQLite write lock for <5ms!
    pre_scanned = False
    pre_max_trace_id = 0
    pre_item_ids: set[str] = set()
    pre_delete_trace_ids: list[int] = []
    pre_update_traces: list[tuple[int, str, str]] = []
    if conn is None:
        with db.read_conn(db_path) as rconn:
            _pg, pre_mems, pre_gh, pre_dh = _collect_user_cleanup_targets(
                rconn, clean_uid, dm_scope, private_key, eff_now
            )
            pre_handoff_tokens = {f"handoff:{wid}" for wid in (pre_gh | pre_dh) if wid}
            pre_item_ids = set(pre_mems) | pre_handoff_tokens
            mx_row = rconn.execute("SELECT COALESCE(MAX(id), 0) FROM recall_traces").fetchone()
            pre_max_trace_id = int(mx_row[0] or 0) if mx_row else 0
            if pre_max_trace_id > 0:
                pre_delete_trace_ids, pre_update_traces = _plan_recall_trace_cleanup(
                    rconn,
                    clean_uid,
                    dm_scope,
                    private_key,
                    pre_item_ids,
                    max_id_inclusive=pre_max_trace_id,
                    include_direct=True,
                )
            pre_scanned = True

    def _op(c: sqlite3.Connection) -> dict[str, Any]:
        now = eff_now

        # 0. Collect ALL targets BEFORE deleting profiles / group_members / raw_messages / handoffs
        _pg, mem_ids, group_handoffs_to_clean, dm_handoff_wids = _collect_user_cleanup_targets(
            c, clean_uid, dm_scope, private_key, now
        )

        # 1. Memories + FTS5
        for mid in mem_ids:
            db.delete_memory_fts(c, mid)
        c.execute(
            "DELETE FROM memories WHERE owner_uid = ? OR scope = ?",
            (clean_uid, dm_scope),
        )

        # 2. Group session_handoffs cleanup
        deleted_group_handoffs = 0
        if group_handoffs_to_clean:
            wid_list = sorted(group_handoffs_to_clean)
            for i in range(0, len(wid_list), 500):
                batch = wid_list[i : i + 500]
                ph = ",".join("?" for _ in batch)
                cur_gh = c.execute(
                    f"DELETE FROM session_handoffs WHERE window_id IN ({ph})",
                    tuple(batch),
                )
                deleted_group_handoffs += max(0, int(cur_gh.rowcount or 0))

        # 3. DM session_handoffs (both dm:<uid> and private:<uid>; C-R3 P2-3: indexed without LOWER())
        dm_chat_keys = (dm_scope, private_key, f"DM:{clean_uid}", f"PRIVATE:{clean_uid}")
        cur_dm_h = c.execute(
            "DELETE FROM session_handoffs WHERE chat_key IN (?, ?, ?, ?)",
            dm_chat_keys,
        )
        cur_dm_h_sc = c.execute(
            "DELETE FROM session_handoffs WHERE scope = ?",
            (dm_scope,),
        )
        deleted_dm_handoffs = max(0, int(cur_dm_h.rowcount or 0)) + max(
            0, int(cur_dm_h_sc.rowcount or 0)
        )

        # 4. Profiles, relations, tombstones, group_members
        cur_prof = c.execute(
            "DELETE FROM profiles WHERE profile_key IN (?, ?) OR (entity_id = ? AND scope IN ('user_public', ?))",
            (f"user_public:{clean_uid}", dm_scope, clean_uid, dm_scope),
        )
        cur_rel = c.execute(
            "DELETE FROM relations WHERE src_id = ? OR dst_id = ? OR scope = ?",
            (clean_uid, clean_uid, dm_scope),
        )
        cur_tomb = c.execute(
            "DELETE FROM memory_tombstones WHERE owner_uid = ? OR scope = ?",
            (clean_uid, dm_scope),
        )
        cur_gm = c.execute(
            "DELETE FROM group_members WHERE user_id = ?",
            (clean_uid,),
        )

        # 5. ALL raw_messages for uid across ALL distilled states (0, 1, 2, 3) + DM/private chat_keys
        # C-R3 P2-3: Exact canonical keys so SQLite uses idx_raw_messages_chat_id & idx_raw_messages_sender_ts
        cur_raw_dm = c.execute(
            "DELETE FROM raw_messages WHERE chat_key IN (?, ?, ?, ?)",
            dm_chat_keys,
        )
        cur_raw_sender = c.execute(
            "DELETE FROM raw_messages WHERE sender_uid = ?",
            (clean_uid,),
        )

        # 6. Recall traces cleanup (B-R2 P1-3: includes handoff:<wid>; C-R2 P1-1: O(1) pre-scanned + chunked 200)
        deleted_handoff_tokens = {
            f"handoff:{wid}" for wid in (group_handoffs_to_clean | dm_handoff_wids) if wid
        }
        all_deleted_item_ids = set(mem_ids) | deleted_handoff_tokens

        delete_trace_ids: set[int] = set()
        update_traces_map: dict[int, tuple[str, str]] = {}
        if pre_scanned:
            delete_trace_ids.update(pre_delete_trace_ids)
            for tid, nsel, nomi in pre_update_traces:
                if tid not in delete_trace_ids:
                    update_traces_map[tid] = (nsel, nomi)
            # Catch any concurrent trace rows inserted after read_conn snapshot (indexed PK > pre_max_trace_id)
            tail_del, tail_upd = _plan_recall_trace_cleanup(
                c,
                clean_uid,
                dm_scope,
                private_key,
                all_deleted_item_ids,
                min_id_exclusive=pre_max_trace_id,
                include_direct=True,
            )
            delete_trace_ids.update(tail_del)
            for tid, nsel, nomi in tail_upd:
                if tid not in delete_trace_ids:
                    update_traces_map[tid] = (nsel, nomi)
            # If any brand-new mem_id or handoff:<wid> appeared between read_conn and write_tx, scan for those only
            extra_items = all_deleted_item_ids - pre_item_ids
            if extra_items and pre_max_trace_id > 0:
                ex_del, ex_upd = _plan_recall_trace_cleanup(
                    c,
                    clean_uid,
                    dm_scope,
                    private_key,
                    all_deleted_item_ids,
                    max_id_inclusive=pre_max_trace_id,
                    include_direct=False,
                )
                delete_trace_ids.update(ex_del)
                for tid in ex_del:
                    update_traces_map.pop(tid, None)
                for tid, nsel, nomi in ex_upd:
                    if tid not in delete_trace_ids:
                        update_traces_map[tid] = (nsel, nomi)
        else:
            tx_del, tx_upd = _plan_recall_trace_cleanup(
                c,
                clean_uid,
                dm_scope,
                private_key,
                all_deleted_item_ids,
                include_direct=True,
            )
            delete_trace_ids.update(tx_del)
            for tid, nsel, nomi in tx_upd:
                if tid not in delete_trace_ids:
                    update_traces_map[tid] = (nsel, nomi)

        deleted_recall_traces = 0
        if delete_trace_ids:
            tid_list = sorted(delete_trace_ids)
            for i in range(0, len(tid_list), 200):
                batch = tid_list[i : i + 200]
                ph = ",".join("?" for _ in batch)
                cur_dt = c.execute(
                    f"DELETE FROM recall_traces WHERE id IN ({ph})",
                    tuple(batch),
                )
                deleted_recall_traces += max(0, int(cur_dt.rowcount or 0))
        for tid, (nsel, nomi) in update_traces_map.items():
            if tid in delete_trace_ids:
                continue
            c.execute(
                "UPDATE recall_traces SET selected_json = ?, omitted_json = ? WHERE id = ?",
                (nsel, nomi, tid),
            )

        c.execute(
            "DELETE FROM meta_kv WHERE key IN (?, ?)",
            (f"consolidate_fail:{dm_scope}", f"consolidate_fail:{private_key}"),
        )

        # 6b. Group state (gs_items / gs_ops): this person's cards, promises, claims and memes are erased;
        # the op log keeps only that something was erased, not what.
        deleted_gs_items = 0
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gs_items'").fetchone():
            gs_ids = [int(r[0]) for r in c.execute("SELECT id FROM gs_items WHERE member_uid = ?", (clean_uid,))]
            for i in range(0, len(gs_ids), 400):
                chunk = gs_ids[i : i + 400]
                ph = ",".join("?" for _ in chunk)
                c.execute(f"UPDATE gs_ops SET before_json='', after_json='' WHERE item_id IN ({ph})", chunk)
                c.execute(f"DELETE FROM gs_items WHERE id IN ({ph})", chunk)
            c.execute(
                "UPDATE gs_ops SET after_json='' WHERE (op='reject' OR op LIKE 'bot\\_%' ESCAPE '\\') "
                "AND after_json LIKE ?",
                (f'%"{clean_uid}"%',),
            )
            deleted_gs_items = len(gs_ids)
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='peer_bot_candidates'").fetchone():
            # Other-bot nominations quote someone's words: drop the person's own row, blank quotes they said.
            c.execute("DELETE FROM peer_bot_candidates WHERE uid = ?", (clean_uid,))
            c.execute("UPDATE peer_bot_candidates SET quote='', msg_id='', said_by='' WHERE said_by = ?", (clean_uid,))

        # 7. Watermark + deletion generation bump + audit
        db.record_user_deleted_watermark(c, clean_uid, now)
        gen = int(db.parse_ts(db.get_meta(c, db.USER_MEMORY_DELETE_GENERATION, "0"), 0))
        db.set_meta(c, db.USER_MEMORY_DELETE_GENERATION, str(gen + 1), updated_at=now)
        deleted_raw_total = max(0, int(cur_raw_dm.rowcount or 0)) + max(0, int(cur_raw_sender.rowcount or 0))
        db.log_audit(
            c,
            run_type=str(actor or "webui"),
            chat_key=dm_scope,
            action="delete_user_memory",
            target_id=clean_uid,
            detail={
                "deleted_memories": len(mem_ids),
                "deleted_profiles": max(0, int(cur_prof.rowcount or 0)),
                "deleted_relations": max(0, int(cur_rel.rowcount or 0)),
                "deleted_tombstones": max(0, int(cur_tomb.rowcount or 0)),
                "deleted_group_members": max(0, int(cur_gm.rowcount or 0)),
                "deleted_group_state_items": deleted_gs_items,
                "deleted_dm_handoffs": deleted_dm_handoffs,
                "deleted_group_handoffs": deleted_group_handoffs,
                "deleted_raw_messages": deleted_raw_total,
                "deleted_recall_traces": deleted_recall_traces,
            },
            created_at=now,
        )
        return {
            "ok": True,
            "deleted": True,
            "user_id": clean_uid,
            "deleted_memories": len(mem_ids),
            "deleted_profiles": max(0, int(cur_prof.rowcount or 0)),
            "deleted_relations": max(0, int(cur_rel.rowcount or 0)),
            "deleted_tombstones": max(0, int(cur_tomb.rowcount or 0)),
            "deleted_group_members": max(0, int(cur_gm.rowcount or 0)),
            "deleted_dm_handoffs": deleted_dm_handoffs,
            "deleted_group_handoffs": deleted_group_handoffs,
            "deleted_raw_messages": deleted_raw_total,
            "deleted_recall_traces": deleted_recall_traces,
            "delete_generation": gen + 1,
        }

    return _run_with_conn(conn, db_path, _op)


__all__ = [
    "DISCLOSURE_STRICTNESS",
    "TRUST_RANK",
    "add_memory",
    "apply_never_scrub_actions",
    "arbitrate_conflict",
    "archive_aged_episodic",
    "can_overwrite_trust",
    "delete_user",
    "end_memory",
    "highest_trust_origin",
    "load_active_never_match_specs",
    "load_active_tombstones_for_handoff",
    "mark_memory_superseded",
    "memory_row_matches_active_never_specs",
    "memory_row_matches_active_tombstones",
    "merge_duplicate_memories",
    "nick_and_field_violates_never_specs",
    "plan_never_scrub_actions",
    "raw_message_matches_active_tombstones",
    "reinforce_memory",
    "relation_matches_active_never_specs",
    "relation_matches_active_tombstones",
    "resolve_conflict",
    "restore_memory",
    "retract_memory",
    "scrub_handoff_text_for_tombstones",
    "scrub_profile_text_for_tombstones",
    "scrub_text_for_never_specs",
    "scrub_two_fields_for_never_specs",
    "scrub_two_fields_for_restricted_disclosure",
    "scrub_two_handoff_fields_for_tombstones",
    "scrub_two_profile_fields_for_tombstones",
    "soft_delete_memory",
    "strictest_disclosure_policy",
    "supersede_memory",
    "text_matches_active_never_specs",
    "trust_rank",
    "two_fields_both_participate_in_never_specs",
    "update_memory_in_place",
    "upsert_profile",
    "upsert_relation",
    "validate_memory_row_metadata",
    "validate_scope_consistency",
]

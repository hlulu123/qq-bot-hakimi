#!/usr/bin/env python3
"""Replay real group turns through memory recall under different settings, offline.

For every sampled turn it rebuilds what recall saw at the time — the message, the message it
quoted, the 20 lines before it — and runs build_recall_blocks against a copy of memory.db with
the memories written on or after that day removed. Each variant is a set of env overrides.

Relevance is judged on what the group said in the 10 minutes *after* the turn (the bot's own
lines left out): a recalled memory counts as relevant when it would pass the literal matcher's
own evidence gate against that text, with names and "机器人/回复/消息"-type words removed.
Nothing the variants search with comes from that window.

Never writes to the live databases.

  python3 tools/recall_replay_eval.py --group <group id> --start 2026-12-15 --end 2026-12-18 --sample 400 \
      --work /tmp/replay --out docs/x
"""
from __future__ import annotations

import argparse
import bisect
import collections
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import bot_env  # noqa: E402
from hakimi.qq import prompt as _prompt  # noqa: E402
from memory_engine import retrieve as R  # noqa: E402

BJ = 8 * 3600
GENERIC = {"机器人", "回复", "消息", "回复消息", "你自己", "机器", "猫猫", "哈基米", "基米", "哈基", "群里", "小猫", "机器猫"}
REPLY_PREFIX_RE = re.compile(r"^\[回复消息#\d+\]\s*")

# name -> (env overrides, quote policy: "" none / "others" / "all")
VARIANTS: Dict[str, Tuple[Dict[str, str], str]] = {
    "现状": ({}, ""),
    "1 搜索带引用+近期": ({"MEMORY_RECALL_QUERY_CONTEXT": "1"}, "others"),
    "1b 引用含机器人自己": ({"MEMORY_RECALL_QUERY_CONTEXT": "1"}, "all"),
    "2a 去泛词": ({"MEMORY_RECALL_STRICT": "1"}, ""),
    "2 去泛词+最多3条": ({"MEMORY_RECALL_STRICT": "1", "MEMORY_RECALL_MAX_ITEMS": "3"}, ""),
    "1+2": ({"MEMORY_RECALL_QUERY_CONTEXT": "1", "MEMORY_RECALL_STRICT": "1", "MEMORY_RECALL_MAX_ITEMS": "3"}, "others"),
    "1b+2": ({"MEMORY_RECALL_QUERY_CONTEXT": "1", "MEMORY_RECALL_STRICT": "1", "MEMORY_RECALL_MAX_ITEMS": "3"}, "all"),
    # What bot.env runs now (max items from bot.env), with and without semantic recall (--embed-url).
    "上线配置": ({"MEMORY_RECALL_QUERY_CONTEXT": "1", "MEMORY_RECALL_STRICT": "1"}, "others"),
    "上线配置+语义": ({"MEMORY_RECALL_QUERY_CONTEXT": "1", "MEMORY_RECALL_STRICT": "1"}, "others"),
}
for _t in ("0.45", "0.50", "0.55", "0.60"):
    VARIANTS[f"上线配置+语义≥{_t}"] = (
        {"MEMORY_RECALL_QUERY_CONTEXT": "1", "MEMORY_RECALL_STRICT": "1", "MEMORY_SEMANTIC_MIN_SIM": _t}, "others")
for _t in ("0.35", "0.50", "0.60"):
    VARIANTS[f"上线配置+语义(本句)≥{_t}"] = (
        {"MEMORY_RECALL_QUERY_CONTEXT": "1", "MEMORY_RECALL_STRICT": "1", "MEMORY_SEMANTIC_MIN_SIM": _t,
         "MEMORY_SEMANTIC_QUERY": "message"}, "others")
SEMANTIC_VARIANTS = {v for v in VARIANTS if "语义" in v}
FLAG_KEYS = ("MEMORY_RECALL_QUERY_CONTEXT", "MEMORY_RECALL_STRICT", "MEMORY_RECALL_QUOTE_SELF")
EMBED_KEYS = ("MEMORY_EMBED_URL", "MEMORY_EMBED_MODEL", "MEMORY_EMBED_API_KEY")
ENV_KEYS = sorted({k for env, _ in VARIANTS.values() for k in env} | set(EMBED_KEYS) | {"MEMORY_SEMANTIC_MIN_SIM", "MEMORY_SEMANTIC_QUERY", "MEMORY_RECALL_SEMANTIC"})


def bj_day_start(date_s: str) -> int:
    return int(time.mktime(time.strptime(date_s, "%Y-%m-%d")) - time.timezone) - BJ


def bj_date(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(float(ts) + BJ))


def load_messages(runtime_db: str, chat_key: str) -> List[Dict[str, Any]]:
    con = sqlite3.connect(f"file:{runtime_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(
        "SELECT id, message_id, ts, user_id, sender_name, is_bot, reply_to_id, text FROM messages "
        "WHERE chat_key = ? ORDER BY ts, id", (chat_key,))]
    con.close()
    return rows


def load_turns(memory_db: str, chat_key: str, t0: int, t1: int) -> List[Dict[str, Any]]:
    con = sqlite3.connect(f"file:{memory_db}?mode=ro", uri=True)
    out, seen = [], set()
    for ct, uid, q in con.execute(
        "SELECT created_at, sender_uid, query_text FROM recall_traces "
        "WHERE chat_key = ? AND created_at >= ? AND created_at < ? ORDER BY id", (chat_key, t0, t1)):
        key = (uid, q, int(ct) // 5)
        if not q or key in seen:
            continue
        seen.add(key)
        out.append({"ts": float(ct), "uid": str(uid or ""), "query": str(q)})
    con.close()
    return out


def snapshot(memory_db: str, work: str, date_s: str) -> str:
    """memory.db as of the start of that day (later memories removed)."""
    dst = os.path.join(work, f"memory_{date_s}.db")
    if os.path.exists(dst):
        return dst
    src = sqlite3.connect(f"file:{memory_db}?mode=ro", uri=True)
    out = sqlite3.connect(dst)
    src.backup(out)
    src.close()
    cut = bj_day_start(date_s)
    ids = [r[0] for r in out.execute("SELECT id FROM memories WHERE created_at >= ?", (cut,))]
    out.executemany("DELETE FROM memories_fts WHERE mem_id = ?", [(i,) for i in ids])
    out.execute("DELETE FROM memories WHERE created_at >= ?", (cut,))
    out.execute("DELETE FROM recall_traces")
    out.commit()
    out.close()
    return dst


def build_case(turn: Dict[str, Any], msgs: List[Dict[str, Any]], mts: List[float],
               by_mid: Dict[str, Dict[str, Any]], bot_uid: str, names: List[str]) -> Optional[Dict[str, Any]]:
    i = bisect.bisect_right(mts, turn["ts"] + 1.0) - 1
    trig_i = None
    while i >= 0 and msgs[i]["ts"] >= turn["ts"] - 180:
        if str(msgs[i]["user_id"]) == turn["uid"] and not msgs[i]["is_bot"]:
            trig_i = i
            break
        i -= 1
    if trig_i is None:
        return None
    trig = msgs[trig_i]
    quote_text, quote_is_bot = "", False
    rid = str(trig.get("reply_to_id") or "").strip()
    if not rid:
        m = re.match(r"^\[回复消息#(\d+)\]", str(trig.get("text") or ""))
        rid = m.group(1) if m else ""
    if rid and rid in by_mid:
        q = by_mid[rid]
        quote_text = REPLY_PREFIX_RE.sub("", str(q.get("text") or "")).strip()
        quote_is_bot = bool(q.get("is_bot")) or str(q.get("user_id")) == bot_uid
    prev = msgs[max(0, trig_i - 20):trig_i]
    recent = _prompt._format_history_lines(
        [{**r, "is_bot": bool(r["is_bot"])} for r in prev], include_msg_ids=False, max_items=20)
    peers, seen = [], {turn["uid"], bot_uid}
    for r in reversed(prev[-12:]):
        u = str(r["user_id"])
        if u not in seen:
            seen.add(u)
            peers.append({"uid": u, "name": str(r.get("sender_name") or u)})
    fut = [r for r in msgs[trig_i + 1:trig_i + 200]
           if r["ts"] <= trig["ts"] + 600 and not r["is_bot"] and str(r["user_id"]) != bot_uid]
    fut_text = " ".join(REPLY_PREFIX_RE.sub("", str(r.get("text") or "")) for r in fut)
    fut_text = R._strip_generic_terms(R._strip_bot_names(R._strip_chat_markup(fut_text)))
    for n in names:
        fut_text = fut_text.replace(n, " ")
    return {
        "ts": turn["ts"], "uid": turn["uid"], "name": str(trig.get("sender_name") or ""),
        "query": turn["query"], "quote": quote_text, "quote_is_bot": quote_is_bot,
        "recent": recent, "peers": peers, "future": fut_text,
    }


def relevance_fn(fut_text: str) -> Callable[[Dict[str, Any]], bool]:
    if not fut_text.strip():
        return lambda mem: False
    q_ascii, q_segs, q_bi, q_prop, q_all = R._extract_terms_cached(fut_text)
    low = fut_text.lower()

    def judge(mem: Dict[str, Any]) -> bool:
        info = R._score_channel_a(low, q_ascii, q_segs, q_bi, q_prop, q_all, mem)
        terms = [t for t in info["matched_terms"] if t not in GENERIC]
        return bool(info["passed"] and terms)
    return judge


def run_variant(case: Dict[str, Any], snap: str, env: Dict[str, str], quote_mode: str,
                gid: str, embed_fn=None) -> List[Dict[str, Any]]:
    for k in ENV_KEYS:
        os.environ.pop(k, None)
    # bot.env may switch these on: pin them off unless the variant sets them (os.environ wins over bot.env).
    for k in FLAG_KEYS:
        os.environ[k] = "0"
    for k in EMBED_KEYS:
        os.environ[k] = ""
    os.environ.update(env)
    quote = ""
    if quote_mode == "all" or (quote_mode == "others" and not case["quote_is_bot"]):
        quote = case["quote"]
    kw = dict(
        sender_id=case["uid"], sender_name=case["name"], query=case["query"], is_group=True,
        group_id=gid, peer_users=case["peers"], db_path=snap, record_trace=False,
        apply_session_dedup=False, now_ts=int(case["ts"]), recent_context=case["recent"],
        quoted_text=quote,
    )
    if embed_fn is not None:
        kw["embed_fn"] = embed_fn
    res = R.build_recall_blocks(**kw)
    return list(res.get("selected") or [])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--group", required=True, help="group id to replay")
    ap.add_argument("--start", default="2026-12-15")
    ap.add_argument("--end", default="2026-12-18", help="inclusive, Beijing date")
    ap.add_argument("--sample", type=int, default=400)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--work", required=True)
    ap.add_argument("--out", default="")
    ap.add_argument("--examples", type=int, default=12)
    ap.add_argument("--variants", default="", help="comma list of variant names; default all")
    ap.add_argument("--memory-db", default=os.path.join(ROOT, "data", "memory.db"))
    ap.add_argument("--runtime-db", default=os.path.join(ROOT, "data", "runtime.db"))
    ap.add_argument("--bot-uid", default=bot_env.parse_file(os.path.join(ROOT, "bot.env")).get("BOT_QQ_ID", ""))
    ap.add_argument("--embed-url", default="", help="e.g. http://127.0.0.1:11434/api/embed (semantic variants)")
    ap.add_argument("--embed-model", default="bge-m3")
    args = ap.parse_args()

    os.makedirs(args.work, exist_ok=True)
    chat_key = f"g:{args.group}"
    t0 = bj_day_start(args.start)
    t1 = bj_day_start(args.end) + 86400
    msgs = load_messages(args.runtime_db, chat_key)
    mts = [float(r["ts"]) for r in msgs]
    by_mid = {str(r["message_id"]): r for r in msgs if r.get("message_id")}
    names = sorted({str(r["sender_name"]) for r in msgs if r.get("sender_name") and len(str(r["sender_name"])) >= 2},
                   key=len, reverse=True)
    turns = load_turns(args.memory_db, chat_key, t0, t1)
    random.Random(args.seed).shuffle(turns)
    cases = []
    for t in turns:
        c = build_case(t, msgs, mts, by_mid, args.bot_uid, names)
        if c:
            cases.append(c)
        if len(cases) >= args.sample:
            break
    cases.sort(key=lambda c: c["ts"])
    print(f"turns {len(turns)}  cases {len(cases)}  with quote {sum(1 for c in cases if c['quote'])}"
          f" (quote is bot {sum(1 for c in cases if c['quote'] and c['quote_is_bot'])})", flush=True)

    names_wanted = [v.strip() for v in args.variants.split(",") if v.strip()] or list(VARIANTS)
    mem_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def mem_row(snap: str, mid: str) -> Optional[Dict[str, Any]]:
        key = (snap, mid)
        if key not in mem_cache:
            con = sqlite3.connect(f"file:{snap}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            r = con.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
            con.close()
            mem_cache[key] = dict(r) if r else None
        return mem_cache[key]

    embed_cache: Dict[str, Optional[List[float]]] = {}

    def embed_fn(text: str) -> Optional[List[float]]:
        if text not in embed_cache:
            from memory_engine import embedder as _emb
            embed_cache[text] = _emb.embed_text(text, url=args.embed_url, model=args.embed_model, timeout=30)
        return embed_cache[text]

    if any(v in SEMANTIC_VARIANTS for v in names_wanted) and not args.embed_url:
        raise SystemExit("semantic variants need --embed-url")

    results: Dict[str, Dict[str, Any]] = {}
    per_case: Dict[str, List[List[Dict[str, Any]]]] = {}
    for vname in names_wanted:
        env, qmode = VARIANTS[vname]
        st = collections.Counter()
        rows_out: List[List[Dict[str, Any]]] = []
        t_start = time.time()
        for c in cases:
            snap = snapshot(args.memory_db, args.work, bj_date(c["ts"]))
            judge = relevance_fn(c["future"])
            sel = run_variant(c, snap, env, qmode, args.group,
                              embed_fn=(embed_fn if vname in SEMANTIC_VARIANTS else None))
            st["turns"] += 1
            st["has_future"] += bool(c["future"].strip())
            if sel:
                st["recall_turns"] += 1
            any_rel = False
            items = []
            for m in sel:
                mt = set(m.get("matched_terms") or [])
                row = mem_row(snap, str(m.get("id")))
                rel = bool(row and judge(row))
                any_rel |= rel
                st["items"] += 1
                st["rel"] += rel
                st["generic_only"] += bool(mt and mt <= GENERIC)
                st["speaker"] += str(m.get("owner_uid")) == c["uid"]
                chans = set(m.get("channels") or [])
                if "C" in chans and not (chans & {"A", "B"}):
                    st["sem_only"] += 1
                    st["sem_only_rel"] += rel
                items.append({"text": str(m.get("text") or "")[:70], "owner": str(m.get("owner_name") or "")[:12],
                              "terms": sorted(mt)[:5], "rel": rel})
            st["turns_any_rel"] += any_rel
            rows_out.append(items)
        n, k = st["turns"] or 1, st["items"] or 1
        results[vname] = {
            "有召回的轮": round(100 * st["recall_turns"] / n, 1),
            "每轮条数": round(st["items"] / n, 2),
            "只靠泛词%": round(100 * st["generic_only"] / k, 1),
            "写发言人本人%": round(100 * st["speaker"] / k, 1),
            "相关条目占比%": round(100 * st["rel"] / k, 1),
            "每轮相关条数": round(st["rel"] / n, 3),
            "每轮无关条数": round((st["items"] - st["rel"]) / n, 2),
            "至少一条相关的轮%": round(100 * st["turns_any_rel"] / n, 1),
            "只靠向量的条数/轮": round(st["sem_only"] / n, 2),
            "只靠向量里相关%": round(100 * st["sem_only_rel"] / (st["sem_only"] or 1), 1),
            "耗时s": round(time.time() - t_start, 1),
        }
        per_case[vname] = rows_out
        print(vname, json.dumps(results[vname], ensure_ascii=False), flush=True)

    if args.out:
        os.makedirs(args.out, exist_ok=True)
        with open(os.path.join(args.out, "replay_results.json"), "w") as f:
            json.dump({"cases": len(cases), "results": results}, f, ensure_ascii=False, indent=1)
        rnd = random.Random(args.seed + 1)
        picks = [i for i, c in enumerate(cases) if c["quote"] or len(c["query"]) <= 10]
        picks = sorted(rnd.sample(picks, min(args.examples, len(picks))))
        lines = ["# 召回重放样例", ""]
        for i in picks:
            c = cases[i]
            lines.append(f"## {time.strftime('%m-%d %H:%M', time.gmtime(c['ts'] + BJ))} {c['name']}：{c['query'][:80]}")
            if c["quote"]:
                lines.append(f"- 引用{'（机器人自己）' if c['quote_is_bot'] else ''}：{c['quote'][:80]}")
            lines.append(f"- 之后 10 分钟群友在聊：{c['future'][:100]}")
            for vname in names_wanted:
                items = per_case[vname][i]
                lines.append(f"- **{vname}**：" + ("（无）" if not items else ""))
                for it in items:
                    lines.append(f"  - {'✓' if it['rel'] else '·'} {it['owner']}｜{it['text']}｜命中 {','.join(it['terms'])}")
            lines.append("")
        with open(os.path.join(args.out, "replay_examples.md"), "w") as f:
            f.write("\n".join(lines))


if __name__ == "__main__":
    main()

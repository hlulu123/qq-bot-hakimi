#!/usr/bin/env python3
"""Unit and regression tests for v2.1 memory hardening (Pre-L0 redaction, Schema v4,
anti-feedback firewall, causal taint, epoch tombstones, anti-echo V4 recall, DLQ, and
daily budget breaker — including full regression coverage for C1-C4 & M1-M6).
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

import chat_history
import prompt_diet
import token_usage
from memory_engine import (
    anti_feedback,
    consolidate,
    db,
    ingest,
    quality_gate,
    retrieve,
)


class MemoryV2HardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "memory.db")
        self.hist_db = os.path.join(self._tmp.name, "chat_history.db")
        self.usage_db = os.path.join(self._tmp.name, "token_usage.db")
        db.init_db(self.db_path)

    def tearDown(self) -> None:
        db.close_connections()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. Pre-L0 Secret Redaction (M1: URL exemption, Luhn card, non-prose)
    # ------------------------------------------------------------------
    def test_pre_l0_redaction_precision_and_no_false_positives(self) -> None:
        # Must preserve URLs with 19-digit IDs, non-Luhn IDs, and ordinary English prose
        safe = (
            "推文 https://x.com/user/status/1845678901234567890 "
            "抖音 https://www.douyin.com/video/7345678901234567890 "
            "非卡号ID 76561198012345678 "
            "token consumption and password strength and secret question"
        )
        self.assertEqual(quality_gate.redact_sensitive_text(safe), safe)

        # Must scrub real API keys, explicit credentials, CN ID, CN phone, and Luhn-valid card
        # 4111111111111111 is a standard Luhn-valid Visa test number
        raw = (
            "看视频 https://www.bilibili.com/video/BV1xx411c7mD "
            "key是 sk-proj1234567890abcdef 密码：myPass9988 "
            "token abcd1234ef 手机 13812345678 身份证 11010519900307123X "
            "卡号 4111111111111111"
        )
        red = quality_gate.redact_sensitive_text(raw)
        self.assertIn("https://www.bilibili.com/video/BV1xx411c7mD", red)
        self.assertNotIn("sk-proj1234567890abcdef", red)
        self.assertNotIn("myPass9988", red)
        self.assertNotIn("abcd1234ef", red)
        self.assertNotIn("13812345678", red)
        self.assertNotIn("11010519900307123X", red)
        self.assertNotIn("4111111111111111", red)
        self.assertIn("[REDACTED:SECRET]", red)
        self.assertIn("[REDACTED:PHONE]", red)
        self.assertIn("[REDACTED:ID]", red)
        self.assertIn("[REDACTED:CARD]", red)

    def test_ingest_and_chat_history_redact_before_persistence(self) -> None:
        now = int(time.time())
        ingest.record_message(
            chat_key="dm:10001",
            role="user",
            text="这是我的token: sk-abcdef1234567890 和手机号 13912345678 链接 https://example.com/a",
            sender_uid="10001",
            sender_name="Alice",
            is_group=False,
            ts=now,
            db_path=self.db_path,
        )
        with db.read_conn(self.db_path) as conn:
            row = conn.execute("SELECT text FROM raw_messages LIMIT 1").fetchone()
            self.assertIsNotNone(row)
            self.assertNotIn("sk-abcdef1234567890", row["text"])
            self.assertNotIn("13912345678", row["text"])
            self.assertIn("https://example.com/a", row["text"])

        chat_history.upsert_records(
            [
                {
                    "chat_key": "dm:10001",
                    "message_id": "out:1:1",
                    "ts": now,
                    "user_id": "999",
                    "sender_name": "Bot",
                    "is_bot": 1,
                    "text": "请勿泄露 sk-abcdef1234567890",
                    "source": "live",
                },
                {
                    "chat_key": "dm:10001",
                    "message_id": "12345678",
                    "ts": now + 1,
                    "user_id": "999",
                    "sender_name": "Bot",
                    "is_bot": 1,
                    "text": "请勿泄露 sk-abcdef1234567890",
                    "source": "live",
                },
            ],
            db_path=self.hist_db,
        )
        hconn = sqlite3.connect(self.hist_db)
        try:
            hrows = hconn.execute("SELECT message_id, text FROM messages").fetchall()
            self.assertEqual(len(hrows), 1)
            self.assertEqual(hrows[0][0], "12345678")
            self.assertNotIn("sk-abcdef1234567890", hrows[0][1])
            self.assertIn("[REDACTED:SECRET]", hrows[0][1])
        finally:
            hconn.close()

    # ------------------------------------------------------------------
    # 2. Schema v4 Lean Columns & secure_delete
    # ------------------------------------------------------------------
    def test_schema_v4_lean_columns_and_secure_delete(self) -> None:
        with db.read_conn(self.db_path) as conn:
            self.assertEqual(db.get_meta(conn, "schema_version"), "5")
            self.assertEqual(int(conn.execute("PRAGMA secure_delete;").fetchone()[0]), 1)
            mcols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
            for col in ("disclosure_policy", "evidence_origin", "distinct_sessions_json"):
                self.assertIn(col, mcols)
            # Dead/write-only columns must NOT exist
            for dead_col in ("polarity", "valid_from", "valid_until"):
                self.assertNotIn(dead_col, mcols)
            rcols = {str(r[1]) for r in conn.execute("PRAGMA table_info(raw_messages)").fetchall()}
            self.assertNotIn("meta_json", rcols)
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_tombstones'"
                ).fetchone()
            )

    # ------------------------------------------------------------------
    # 3. Anti-Feedback Firewall (C2, M2, M3, M4, M6)
    # ------------------------------------------------------------------
    def test_firewall_blocks_play_along_and_sarcasm_allows_open_qa(self) -> None:
        base_ts = int(time.time()) - 300
        r_bot = ingest.record_message(
            chat_key="dm:20001",
            role="assistant",
            text="你平时养十只猫每天铲屎肯定累死了吧",
            sender_uid="bot",
            is_group=False,
            ts=base_ts,
            db_path=self.db_path,
        )
        r_user = ingest.record_message(
            chat_key="dm:20001",
            role="user",
            text="哈哈对啊要是真养十只猫我工资都不够买猫粮的",
            sender_uid="20001",
            sender_name="Alice",
            is_group=False,
            ts=base_ts + 5,
            db_path=self.db_path,
        )
        r_open_q = ingest.record_message(
            chat_key="dm:20001",
            role="assistant",
            text="对了你平时喜欢吃什么菜呀？",
            sender_uid="bot",
            is_group=False,
            ts=base_ts + 20,
            db_path=self.db_path,
        )
        r_open_a = ingest.record_message(
            chat_key="dm:20001",
            role="user",
            text="我超级喜欢吃重庆麻辣火锅，每周必去一次",
            sender_uid="20001",
            sender_name="Alice",
            is_group=False,
            ts=base_ts + 25,
            db_path=self.db_path,
        )
        r_sarc = ingest.record_message(
            chat_key="dm:20001",
            role="user",
            text="明天我就全款买法拉利去上班 [表情:/汪汪]",
            sender_uid="20001",
            sender_name="Alice",
            is_group=False,
            ts=base_ts + 35,
            db_path=self.db_path,
        )
        self.assertTrue(all(x["recorded"] for x in (r_bot, r_user, r_open_q, r_open_a, r_sarc)))

        def _fake_llm(_prompt: str):
            return {
                "window_handoff": {"summary": "聊了宠物和火锅", "open_threads": ""},
                "ops": [
                    {
                        "op": "add",
                        "owner_uid": "20001",
                        "scope_type": "dm",
                        "kind": "stable",
                        "category": "生活",
                        "text": "平时家里养了十只猫每天铲屎",
                        "keywords": ["十只猫", "铲屎"],
                        "importance": 3,
                        "pragmatic_mode": "literal_assertion",
                        "evidence_spans": [{"msg_id": r_user["msg_id"], "quote": "养十只猫"}],
                    },
                    {
                        "op": "add",
                        "owner_uid": "20001",
                        "scope_type": "dm",
                        "kind": "stable",
                        "category": "饮食",
                        "text": "非常喜欢吃重庆麻辣火锅，每周去一次",
                        "keywords": ["重庆麻辣火锅", "火锅"],
                        "importance": 3,
                        "pragmatic_mode": "literal_assertion",
                        "evidence_spans": [{"msg_id": r_open_a["msg_id"], "quote": "重庆麻辣火锅"}],
                    },
                    {
                        "op": "add",
                        "owner_uid": "20001",
                        "scope_type": "dm",
                        "kind": "stable",
                        "category": "消费",
                        "text": "明天要全款买法拉利去上班",
                        "keywords": ["法拉利"],
                        "importance": 3,
                        "pragmatic_mode": "literal_assertion",
                        "evidence_spans": [{"msg_id": r_sarc["msg_id"], "quote": "全款买法拉利"}],
                    },
                    {
                        "op": "add",
                        "owner_uid": "20001",
                        "scope_type": "dm",
                        "kind": "stable",
                        "category": "职业",
                        "text": "在火星宇航局担任首席火箭工程师",
                        "keywords": ["火星宇航局"],
                        "importance": 4,
                        "pragmatic_mode": "literal_assertion",
                        "evidence_spans": [{"msg_id": r_open_a["msg_id"], "quote": "火星宇航局"}],
                    },
                ],
                "relations": [],
                "profile_updates": [],
            }

        res = consolidate.consolidate_window(
            "dm:20001",
            db_path=self.db_path,
            llm_fn=_fake_llm,
            now_ts=base_ts + 60,
        )
        self.assertTrue(res["consolidated"])
        self.assertEqual(res["added"], 1)
        self.assertEqual(res["rejected"], 3)

    def test_c2_causal_taint_clock_skew_recall_order_me_too_and_group_event(self) -> None:
        t0 = 1760000000
        # C2.1: Same-turn recall_trace (ts == owner_ts or owner_ts + 1) MUST NOT block boost!
        u_msg = {"id": 100, "role": "user", "sender_uid": "77777", "text": "我还是很喜欢重庆麻辣火锅", "ts": t0}
        res_same_turn = anti_feedback.classify_causal_origin(
            candidate_text="非常喜欢重庆麻辣火锅",
            owner_uid="77777",
            pragmatic_mode="literal_assertion",
            cited_msgs=[u_msg],
            window_messages=[u_msg],
            recent_recalled=[(t0, "非常喜欢重庆麻辣火锅"), (t0 + 1, "非常喜欢重庆麻辣火锅")],
            recent_external_msgs=[],
        )
        self.assertFalse(res_same_turn["tainted_echo"])
        self.assertTrue(res_same_turn["independent_for_boost"])

        # C2.2: Later bot reply (id=101 > id=100) with 1s clock skew (ts=t0-1 < t0) MUST NOT taint user!
        bot_later_skewed = {
            "id": 101,
            "role": "assistant",
            "sender_uid": "bot",
            "text": "重庆麻辣火锅确实太香了",
            "ts": t0 - 1,
        }
        res_skew = anti_feedback.classify_causal_origin(
            candidate_text="非常喜欢重庆麻辣火锅",
            owner_uid="77777",
            pragmatic_mode="literal_assertion",
            cited_msgs=[u_msg],
            window_messages=[u_msg, bot_later_skewed],
            recent_recalled=[],
            recent_external_msgs=[bot_later_skewed],
        )
        self.assertFalse(res_skew["tainted_echo"])
        self.assertTrue(res_skew["independent_for_boost"])

        # C2.3: Group "Me too!" — Alice talked about 原神; Bob says "我也喜欢玩原神" -> ALLOWED!
        alice_msg = {"id": 200, "role": "user", "sender_uid": "88888", "text": "我平时超喜欢玩原神", "ts": t0}
        bob_me_too = {"id": 201, "role": "user", "sender_uid": "77777", "text": "巧了我也超喜欢玩原神", "ts": t0 + 10}
        res_me_too = anti_feedback.classify_causal_origin(
            candidate_text="平时超喜欢玩原神",
            owner_uid="77777",
            pragmatic_mode="literal_assertion",
            cited_msgs=[bob_me_too],
            window_messages=[alice_msg, bob_me_too],
            recent_recalled=[],
            recent_external_msgs=[alice_msg],
        )
        self.assertFalse(res_me_too["tainted_echo"])

        # Transitive group laundering (Member B claims about A -> A replies "对对对") -> STILL BLOCKED!
        b_joke = {"id": 210, "role": "user", "sender_uid": "88888", "text": "小明平时养了十只猫", "ts": t0}
        a_ack = {"id": 211, "role": "user", "sender_uid": "77777", "text": "对对对哈哈", "ts": t0 + 5}
        res_launder = anti_feedback.classify_causal_origin(
            candidate_text="小明平时养了十只猫",
            owner_uid="77777",
            pragmatic_mode="literal_assertion",
            cited_msgs=[a_ack],
            window_messages=[b_joke, a_ack],
            recent_recalled=[],
            recent_external_msgs=[b_joke],
        )
        self.assertTrue(res_launder["tainted_echo"])

        # C2.4: group_event (owner_uid == "") initiated by users -> user_spontaneous + boostable!
        g_msg = {"id": 300, "role": "user", "sender_uid": "88888", "text": "大家周六晚八点一起联机黑神话", "ts": t0}
        res_ge = anti_feedback.classify_causal_origin(
            candidate_text="群里约定周六晚八点联机黑神话",
            owner_uid="",
            pragmatic_mode="literal_assertion",
            cited_msgs=[g_msg],
            window_messages=[g_msg],
            recent_recalled=[],
            recent_external_msgs=[],
            kind="group_event",
        )
        self.assertEqual(res_ge["origin"], "user_spontaneous")
        self.assertTrue(res_ge["independent_for_boost"])

    def test_m4_repeat_folded_quote_span_verifies_and_m6_tombstone_user_public(self) -> None:
        # M4: LLM quotes repeat-folded suffix from prompt -> still verifies cleanly!
        msgs_by_id = {
            42: {"id": 42, "role": "user", "sender_uid": "10001", "text": "周末去爬西湖宝石山", "ts": 1000, "event_uid": "e42"}
        }
        v = anti_feedback.verify_evidence_spans(
            [{"msg_id": 42, "quote": "周末去爬西湖宝石山（群内连续复读×4）"}],
            msgs_by_id,
            "10001",
        )
        self.assertTrue(v["verified"])
        self.assertEqual(v["event_ids"], ["e42"])

        # M6: user_public tombstone matches even if old row had non-empty group_id
        t0 = 1760000000
        with db.write_tx(self.db_path) as conn:
            anti_feedback.record_false_claim_tombstone(
                conn,
                scope="user_public",
                owner_uid="30001",
                group_id="99999",
                fact_key="",
                text="家里养了十只橘猫",
                retracted_at_ts=t0,
                now=t0,
            )
            # Checked with group_id="" (standard for user_public add) -> MUST match!
            blk_old = anti_feedback.check_tombstone_block(
                conn,
                scope="user_public",
                owner_uid="30001",
                group_id="",
                fact_key="",
                text="家里养了十只橘猫",
                event_ts=t0 - 10,
                evidence_origin="user_spontaneous",
                pragmatic_mode="literal_assertion",
            )
            self.assertIsNotNone(blk_old)
            self.assertEqual(blk_old["reason"], "tombstone_historical_block")

            # Newer explicit spontaneous update -> ALLOWED (no permanent lock-in)
            blk_new = anti_feedback.check_tombstone_block(
                conn,
                scope="user_public",
                owner_uid="30001",
                group_id="",
                fact_key="",
                text="家里养了十只橘猫",
                event_ts=t0 + 86400 * 60,
                evidence_origin="user_spontaneous",
                pragmatic_mode="literal_assertion",
            )
            self.assertIsNone(blk_new)

    # ------------------------------------------------------------------
    # 4. C3 & C4 & M5: V4 Delta Rendering, Anaphora Guard, Category Wiki & Clean Lurk L0
    # ------------------------------------------------------------------
    def test_c3_c4_m5_v4_rendering_disclosure_anaphora_and_wiki_category_recall(self) -> None:
        now = int(time.time())
        with db.write_tx(self.db_path) as conn:
            conn.execute(
                "INSERT INTO memories(id, scope, owner_uid, group_id, kind, category, fact_key, text, "
                "keywords_json, importance, proof_count, occurred_at, last_mentioned_ts, last_recalled_ts, "
                "status, created_at, updated_at, disclosure_policy, evidence_origin) "
                "VALUES ('m_allergy', 'dm:40001', '40001', '', 'stable', '饮食', '', '对花生和海鲜严重过敏不能碰', "
                "'[\"花生\",\"海鲜\",\"过敏\"]', 5, 2, '2026-11-01', ?, 0, 'active', ?, ?, 'implicit_only', 'user_spontaneous')",
                (now - 3600, now - 3600, now - 3600),
            )
            # Category-only match ("游戏" is in category, NOT in text/keywords) -> tests C4!
            conn.execute(
                "INSERT INTO memories(id, scope, owner_uid, group_id, kind, category, fact_key, text, "
                "keywords_json, importance, proof_count, occurred_at, last_mentioned_ts, last_recalled_ts, "
                "status, created_at, updated_at) "
                "VALUES ('m_game_cat', 'dm:40001', '40001', '', 'stable', '游戏', '', '常在周末打塞尔达王国之泪', "
                "'[\"塞尔达\"]', 3, 1, '2026-11-02', ?, 0, 'active', ?, ?)",
                (now - 3600, now - 3600, now - 3600),
            )
            conn.execute(
                "INSERT INTO memories(id, scope, owner_uid, group_id, kind, category, fact_key, text, "
                "keywords_json, importance, proof_count, occurred_at, last_mentioned_ts, last_recalled_ts, "
                "status, created_at, updated_at) "
                "VALUES ('m_game_txt', 'dm:40001', '40001', '', 'stable', '游戏', '', '平时爱玩各种主机游戏', "
                "'[\"游戏\"]', 3, 1, '2026-11-03', ?, 0, 'active', ?, ?)",
                (now - 3600, now - 3600, now - 3600),
            )
            conn.execute(
                "INSERT INTO session_handoffs(window_id, chat_key, scope, msg_start_id, msg_end_id, summary, open_threads, created_at) "
                "VALUES ('w_anaph', 'dm:40001', 'dm:40001', 1, 5, '聊了周末聚餐', '推荐了西湖边一家叫山外山的杭帮菜馆', ?)",
                (now - 600,),
            )
            db.rebuild_fts_index(conn)

        # C3.1: implicit_only must survive into V4 prompt_diet.render_v2_memory_delta!
        rec_allergy = retrieve.build_recall_blocks(
            sender_id="40001",
            query="今晚聚餐吃花生海鲜怎么样",
            is_group=False,
            db_path=self.db_path,
            now_ts=now,
        )
        v4_block, _ = prompt_diet.render_v2_memory_delta(
            l0_block=rec_allergy["l0_block"],
            selected=rec_allergy["selected"],
            relations=rec_allergy["relations"],
            is_group=False,
            sender_id="40001",
        )
        self.assertIn("隐式遵守·勿主动提及", v4_block)

        # C3.2: anaphora open_threads must appear in `selected` AND render in V4 delta!
        rec_anaph = retrieve.build_recall_blocks(
            sender_id="40001",
            query="上次说的那个地方叫啥来着",
            is_group=False,
            db_path=self.db_path,
            now_ts=now,
        )
        self.assertTrue(rec_anaph["gate_info"].get("anaphora_open_threads"))
        self.assertTrue(any(it.get("id") == "handoff:w_anaph" for it in rec_anaph["selected"]))
        v4_anaph, _ = prompt_diet.render_v2_memory_delta(
            l0_block="",
            selected=rec_anaph["selected"],
            relations=[],
            is_group=False,
            sender_id="40001",
        )
        self.assertIn("山外山", v4_anaph)

        # C3.3: In V4 lurk mode, anaphora_open_threads MUST be suppressed
        rec_lurk = retrieve.build_recall_blocks(
            sender_id="40001",
            query="上次说的那个地方叫啥来着",
            is_group=True,
            group_id="90001",
            is_lurking=True,
            prompt_mode="v4",
            db_path=self.db_path,
            now_ts=now,
        )
        self.assertFalse(rec_lurk["gate_info"].get("anaphora_open_threads"))

        # C4: query_wiki_page("游戏") MUST return BOTH category-only match and text match (no 60% loss!)
        wk = retrieve.query_wiki_page(
            "游戏",
            is_group=False,
            user_id="40001",
            db_path=self.db_path,
        )
        wk_ids = {it["id"] for it in wk["items"]}
        self.assertEqual(wk_ids, {"m_game_cat", "m_game_txt"})

    # ------------------------------------------------------------------
    # 5. C1: DLQ Content-Error Gate vs. Transient Outage Protection + Budget Breaker
    # ------------------------------------------------------------------
    def test_c1_transient_outage_never_quarantines_while_content_poison_pill_does(self) -> None:
        now = int(time.time())
        r1 = ingest.record_message(
            chat_key="dm:60001",
            role="user",
            text="这是一条正常的私聊消息，临时API超时绝对不能扔进死信队列",
            sender_uid="60001",
            is_group=False,
            ts=now - 20,
            db_path=self.db_path,
        )
        # Transient timeout failures 6 times in a row -> MUST NEVER quarantine into DLQ!
        def _timeout_llm(_p: str):
            consolidate._set_last_agy_error({"error": "timeout", "detail": "request timeout"})
            return None

        for step in range(6):
            res = consolidate.consolidate_window(
                "dm:60001",
                db_path=self.db_path,
                llm_fn=_timeout_llm,
                now_ts=now + step * 1000,
                respect_backoff=False,
            )
            self.assertEqual(res.get("reason"), "llm_failed")
        with db.read_conn(self.db_path) as conn:
            d1 = conn.execute("SELECT distilled FROM raw_messages WHERE id = ?", (r1["msg_id"],)).fetchone()[0]
            self.assertEqual(d1, db.RAW_DISTILLED_PENDING)

        # Deterministic parse_failed / invalid_payload on 2-msg chat -> bisects 2 -> 1 -> fails twice at 1 -> DLQ!
        r2 = ingest.record_message(
            chat_key="dm:60002",
            role="user",
            text="这是一条导致模型恒定输出非法JSON的毒丸消息内容",
            sender_uid="60002",
            is_group=False,
            ts=now - 20,
            db_path=self.db_path,
        )
        r3 = ingest.record_message(
            chat_key="dm:60002",
            role="user",
            text="我每天早上都喜欢喝冰美式咖啡提神",
            sender_uid="60002",
            is_group=False,
            ts=now - 10,
            db_path=self.db_path,
        )
        dlq_res = {}
        for step in range(8):
            dlq_res = consolidate.consolidate_window(
                "dm:60002",
                db_path=self.db_path,
                llm_fn=lambda _p: None,  # produces invalid_payload (deterministic content error)
                now_ts=now + step * 1000,
                respect_backoff=False,
            )
            if dlq_res.get("reason") == "dlq_quarantined":
                break
        self.assertEqual(dlq_res.get("reason"), "dlq_quarantined")
        self.assertEqual(dlq_res.get("quarantined_msg_id"), r2["msg_id"])

        # Healthy message r3 now consolidates cleanly
        ok_res = consolidate.consolidate_window(
            "dm:60002",
            db_path=self.db_path,
            llm_fn=lambda _p: {
                "window_handoff": {"summary": "喜欢喝冰美式", "open_threads": ""},
                "ops": [
                    {
                        "op": "add",
                        "owner_uid": "60002",
                        "scope_type": "dm",
                        "kind": "stable",
                        "category": "饮食",
                        "text": "每天早上喜欢喝冰美式咖啡",
                        "keywords": ["冰美式", "咖啡"],
                        "importance": 3,
                        "evidence_spans": [{"msg_id": r3["msg_id"], "quote": "每天早上都喜欢喝冰美式咖啡"}],
                    }
                ],
                "relations": [],
                "profile_updates": [],
            },
            now_ts=now + 9000,
        )
        self.assertTrue(ok_res["consolidated"])
        self.assertEqual(ok_res["added"], 1)
        with db.read_conn(self.db_path) as conn:
            self.assertEqual(
                conn.execute("SELECT distilled FROM raw_messages WHERE id = ?", (r2["msg_id"],)).fetchone()[0],
                db.RAW_DISTILLED_DLQ,
            )
            self.assertEqual(
                conn.execute("SELECT distilled FROM raw_messages WHERE id = ?", (r3["msg_id"],)).fetchone()[0],
                db.RAW_DISTILLED_DONE,
            )

    def test_quota_outage_text_never_quarantines_messages(self) -> None:
        now = int(time.time())
        rec = ingest.record_message(
            chat_key="dm:60011",
            role="user",
            text="我下个月要搬去海边住了",
            sender_uid="60011",
            is_group=False,
            ts=now - 10,
            db_path=self.db_path,
        )
        calls = []

        def _runner(_blocks, **_kw):
            calls.append(1)
            return (
                "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 53h55m15s.",
                {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                "",
            )

        prev = consolidate.set_acp_oneshot_runner(_runner)
        self.addCleanup(consolidate.set_acp_oneshot_runner, prev)
        with mock.patch.dict(os.environ, {"MEMORY_AGY_TRANSPORT": "acp"}), \
                mock.patch.object(consolidate, "AGY_BIN", "/usr/bin/fake-agy"):
            for step in range(20):
                res = consolidate.consolidate_window(
                    "dm:60011", db_path=self.db_path, now_ts=now + step * 1000, respect_backoff=False
                )
                self.assertEqual(res.get("reason"), "llm_failed")
                self.assertEqual(consolidate._get_last_agy_error()["error"], "upstream_quota")
        self.assertEqual(len(calls), 20)  # 每次只问一遍，不做格式重试
        with db.read_conn(self.db_path) as conn:
            self.assertEqual(
                conn.execute("SELECT distilled FROM raw_messages WHERE id = ?", (rec["msg_id"],)).fetchone()[0],
                db.RAW_DISTILLED_PENDING,
            )

    def test_triple_bound_flush_repeat_folding_and_daily_budget(self) -> None:
        now = int(time.time())
        for i in range(21):
            ingest.record_message(
                chat_key="g:50001",
                role="user",
                text=f"今天群里讨论第{i}个方案，大家都很认真在推进",
                sender_uid=str(50010 + (i % 3)),
                sender_name="群友",
                is_group=True,
                group_id="50001",
                ts=now - 10 + (i % 5),
                db_path=self.db_path,
                dedup_window_secs=0,
            )
        self.assertIn(
            "g:50001",
            ingest.find_idle_windows(db_path=self.db_path, idle_mins=10.0, now_ts=now, max_pending_msgs=20),
        )

        spam = [{"id": i, "role": "user", "sender_uid": str(i), "text": "确实+1"} for i in range(1, 6)]
        folded = anti_feedback.collapse_repeat_chain_messages(spam)
        self.assertEqual(len(folded), 1)
        self.assertIn("×5", folded[0]["text"])

        token_usage.record_usage(
            source="memory_extract",
            usage={"input_tokens": 10000, "output_tokens": 2000, "total_tokens": 12000},
            ts=now,
            db_path=self.usage_db,
        )
        self.assertEqual(
            token_usage.get_daily_source_tokens(("memory_extract", "memory_sleep"), db_path=self.usage_db),
            12000,
        )
        ingest.record_message(
            chat_key="dm:70001",
            role="user",
            text="我最近在准备软件工程毕业设计，计划明年五月答辩",
            sender_uid="70001",
            is_group=False,
            ts=now,
            db_path=self.db_path,
        )
        with mock.patch.dict(os.environ, {"MEMORY_DAILY_TOKEN_BUDGET": "10000", "TOKEN_USAGE_DB": self.usage_db}):
            res = consolidate.consolidate_window("dm:70001", db_path=self.db_path, now_ts=now + 5)
            self.assertFalse(res["consolidated"])
            self.assertEqual(res["reason"], "daily_budget_exceeded")


if __name__ == "__main__":
    unittest.main()

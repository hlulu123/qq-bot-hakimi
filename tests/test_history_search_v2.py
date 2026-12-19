#!/usr/bin/env python3
"""Unit tests for history search v2 (Stages 0 & 1) and unified bot display name.

All tests run inside `IsolatedProjectMixin` with temporary SQLite databases so live
`data/` and `bot.env` are never touched.
"""
from __future__ import annotations

import asyncio
import datetime
import http.client
import json
import os
import re
import sys
import threading
import time
import unittest
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import bot_env  # noqa: E402
import chat_history  # noqa: E402
from hakimi.acp import pool as acp_pool  # noqa: E402
from hakimi.daemons import core as hakimi_core  # noqa: E402
from hakimi.infra import env as h_env  # noqa: E402
from hakimi.qq import actions as qq_actions_eng  # noqa: E402
from hakimi.qq import lookup as qq_lookup  # noqa: E402
from hakimi.store import messages as store_msgs  # noqa: E402
from hakimi.store import runtime_db as rdb  # noqa: E402
from memory_engine import db as mem_db  # noqa: E402
from tests._isolation import IsolatedProjectMixin  # noqa: E402

_NOOP_NAPCAT = lambda ep, payload, timeout=3.0: None
_MID_LINE_RE = re.compile(r"\[#([^\]]+)\]")
_OFFSET_RE = re.compile(r"offset=(\d+)")


class _DummyNapCat:
    def call_api(self, endpoint, payload=None, timeout=4.0):
        return {"status": "ok", "retcode": 0, "data": {"message_id": 1}}


class TestStage0BotNameUnification(IsolatedProjectMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.iso_paths = self.start_project_isolation()
        self.rt_db = os.path.join(self.iso_paths["data_dir"], "runtime.db")
        rdb.init_db(self.rt_db)
        self.hist_db = self.iso_paths["chat_history_db"]

    def tearDown(self) -> None:
        try:
            chat_history.flush_writer(timeout=2.0)
        except Exception:
            pass
        rdb.reset_init_cache()
        self.stop_project_isolation()

    def test_resolve_bot_name_fallback_and_config_override(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BOT_NAME", None)
            self.assertEqual(h_env.resolve_bot_name(env={}), "及其猫")
            self.assertEqual(chat_history._get_configured_bot_name(), "及其猫")
        with mock.patch.dict(os.environ, {"BOT_NAME": "测试猫"}, clear=False):
            self.assertEqual(h_env.resolve_bot_name(env={"BOT_NAME": "测试猫"}), "测试猫")
            self.assertEqual(chat_history._get_configured_bot_name(), "测试猫")

    def test_actions_record_and_forward_nodes_use_configured_bot_name(self) -> None:
        eng = qq_actions_eng.OutboundActionEngine(
            _DummyNapCat(),  # type: ignore[arg-type]
            bot_qq_id="3000000001",
            runtime_db_path=self.rt_db,
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BOT_NAME", None)
            eng._record_bot_msg("g:1001", "7001", "默认署名测试消息")
            nodes_default = eng._build_merged_forward_nodes("长消息正文")
        self.assertEqual(nodes_default[0]["data"]["name"], "及其猫")

        row = chat_history.lookup_message_local("g:1001", "7001", db_path=self.rt_db)
        self.assertIsNotNone(row)
        self.assertEqual(row["sender_name"], "及其猫")

        with mock.patch.dict(os.environ, {"BOT_NAME": "紫毛猫"}, clear=False):
            eng._record_bot_msg("g:1001", "7002", "自定义署名测试消息")
            nodes_cfg = eng._build_merged_forward_nodes("长消息正文")
        self.assertEqual(nodes_cfg[0]["data"]["name"], "紫毛猫")
        row2 = chat_history.lookup_message_local("g:1001", "7002", db_path=self.rt_db)
        self.assertIsNotNone(row2)
        self.assertEqual(row2["sender_name"], "紫毛猫")

    def test_record_outbound_and_format_row_line_unifies_legacy_name(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BOT_NAME", None)
            chat_history.record_outbound_bot_message_async(
                "g:1001",
                "异步出站消息",
                message_id="8001",
                bot_qq_id="3000000001",
                db_path=self.hist_db,
            )
            chat_history.flush_writer(timeout=2.0)
            deadline = time.monotonic() + 2.0
            stored = None
            while time.monotonic() < deadline:
                stored = chat_history.lookup_message_local("g:1001", "8001", db_path=self.hist_db)
                if stored is not None:
                    break
                time.sleep(0.02)
            self.assertIsNotNone(stored)
            self.assertEqual(stored["sender_name"], "及其猫")

            # Legacy DB row with sender_name="哈基米" & is_bot=1 & matching bot_qq_id displays unified name
            legacy_line = chat_history._format_row_line(
                {
                    "message_id": "8002",
                    "ts": int(time.time()),
                    "user_id": "3000000001",
                    "sender_name": "哈基米",
                    "is_bot": 1,
                    "text": "旧数据消息",
                },
                bot_qq_id="3000000001",
            )
            self.assertIn("及其猫[身份:你自己]", legacy_line)
            self.assertNotIn("哈基米", legacy_line)

            # Non-bot user or different QQ ID is NOT overwritten
            user_line = chat_history._format_row_line(
                {
                    "message_id": "8003",
                    "ts": int(time.time()),
                    "user_id": "12345",
                    "sender_name": "哈基米粉丝",
                    "is_bot": 0,
                    "text": "普通群友消息",
                },
                bot_qq_id="3000000001",
            )
            self.assertIn("哈基米粉丝(12345)", user_line)


class TestHistorySearchV2(IsolatedProjectMixin, unittest.TestCase):
    def setUp(self) -> None:
        # keep the few-hit auto context out (these suites test ranking / paging / budgets of the hits);
        # started before the isolation so both unwind in LIFO order
        self._auto_ctx_env = mock.patch.dict(os.environ, {"CHAT_HISTORY_SEARCH_AUTO_CONTEXT": "0"}, clear=False)
        self._auto_ctx_env.start()
        self.addCleanup(self._auto_ctx_env.stop)
        self.iso_paths = self.start_project_isolation()
        self.db_path = self.iso_paths["chat_history_db"]
        self.sessions_dir = self.iso_paths["sessions_dir"]
        with chat_history._last_napcat_sync_lock:
            chat_history._last_napcat_sync.clear()
        with chat_history._session_json_cache_lock:
            chat_history._session_json_cache.clear()
            chat_history._session_parsed_cache.clear()

    def tearDown(self) -> None:
        try:
            chat_history.flush_writer(timeout=2.0)
        except Exception:
            pass
        self.stop_project_isolation()

    def _seed(self, rows: list[dict]) -> None:
        chat_history.upsert_records(rows, db_path=self.db_path)

    def test_idf_ranking_rare_beats_common_and_single_char_floor(self) -> None:
        base_ts = 1795600000
        rows = []
        # 100 background messages, 30 of which contain the common word "面试" (30% > 5% -> floor)
        # and 40 of which contain single char "题" (1-char -> floor).
        for i in range(100):
            txt = f"日常闲聊编号{i}"
            if i >= 70:
                txt = f"大家又在聊面试的事情{i}"
            elif i < 40:
                txt = f"这里有个题字{i}"
            rows.append(
                {
                    "chat_key": "g:2001",
                    "message_id": f"m{i}",
                    "ts": base_ts + i * 10,
                    "user_id": "1001",
                    "sender_name": "群友甲",
                    "is_bot": 0,
                    "text": txt,
                }
            )
        # Old rare message containing "第一题" (df=1 out of 101)
        rows.append(
            {
                "chat_key": "g:2001",
                "message_id": "rare_11515",
                "ts": base_ts + 5,
                "user_id": "3000000001",
                "sender_name": "及其猫",
                "is_bot": 1,
                "text": "行 第一题 9.11 和 9.9 哪个大",
            }
        )
        self._seed(rows)

        # Query mixes rare term "第一题", >5% common term "面试", and 1-char term "题"
        res = chat_history.run_query(
            chat_history.normalize_history_query({"query": "第一题 面试 题", "limit": 5}),
            is_group=True,
            group_id="2001",
            bot_qq_id="3000000001",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
            max_chars=1100,
        )
        self.assertTrue(res["ok"])
        self.assertIn("[#rare_11515]", res["summary"])
        self.assertIn("其中 0 条命中全部关键词", res["summary"])

    def test_sender_nickname_downweight(self) -> None:
        base_ts = 1795600000
        rows = [
            {
                "chat_key": "g:2002",
                "message_id": "text_hit",
                "ts": base_ts + 10,
                "user_id": "2002",
                "sender_name": "路人乙",
                "is_bot": 0,
                "text": "刚才有人提到星辰计划的具体细节",
            },
            # Newer message that ONLY matches "星辰" in sender_name
            {
                "chat_key": "g:2002",
                "message_id": "nick_hit",
                "ts": base_ts + 500,
                "user_id": "2001",
                "sender_name": "星辰",
                "is_bot": 0,
                "text": "今晚吃什么好呢",
            },
        ]
        # Add background rows so N is realistic
        for i in range(30):
            rows.append(
                {
                    "chat_key": "g:2002",
                    "message_id": f"bg{i}",
                    "ts": base_ts + 100 + i,
                    "user_id": "2003",
                    "sender_name": "旁观者",
                    "is_bot": 0,
                    "text": f"无关背景消息{i}",
                }
            )
        self._seed(rows)

        # With limit=1, text_hit MUST win over newer nick_hit because nickname weight is 0.3x
        res = chat_history.run_query(
            chat_history.normalize_history_query({"query": "星辰", "limit": 1}),
            is_group=True,
            group_id="2002",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertEqual(res["count"], 1)
        self.assertIn("[#text_hit]", res["summary"])
        self.assertNotIn("[#nick_hit]", res["summary"])

    def test_sql_like_escaping_percent_underscore_backslash(self) -> None:
        base_ts = 1795600000
        self._seed(
            [
                {
                    "chat_key": "g:2003",
                    "message_id": "lit_pct",
                    "ts": base_ts + 10,
                    "user_id": "1",
                    "sender_name": "A",
                    "is_bot": 0,
                    "text": "完成度达到 100% 了",
                },
                {
                    "chat_key": "g:2003",
                    "message_id": "no_pct",
                    "ts": base_ts + 20,
                    "user_id": "1",
                    "sender_name": "A",
                    "is_bot": 0,
                    "text": "完成度达到 1000 了",
                },
                {
                    "chat_key": "g:2003",
                    "message_id": "lit_under",
                    "ts": base_ts + 30,
                    "user_id": "1",
                    "sender_name": "A",
                    "is_bot": 0,
                    "text": "变量名叫 foo_bar 没错",
                },
                {
                    "chat_key": "g:2003",
                    "message_id": "no_under",
                    "ts": base_ts + 40,
                    "user_id": "1",
                    "sender_name": "A",
                    "is_bot": 0,
                    "text": "变量名叫 fooXbar 没错",
                },
                {
                    "chat_key": "g:2003",
                    "message_id": "lit_bs",
                    "ts": base_ts + 50,
                    "user_id": "1",
                    "sender_name": "A",
                    "is_bot": 0,
                    "text": r"路径是 C:\temp\data",
                },
            ]
        )

        r_pct = chat_history.run_query(
            chat_history.normalize_history_query({"query": "100%"}),
            is_group=True,
            group_id="2003",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertEqual(r_pct["count"], 1)
        self.assertIn("[#lit_pct]", r_pct["summary"])
        self.assertNotIn("[#no_pct]", r_pct["summary"])

        r_under = chat_history.run_query(
            chat_history.normalize_history_query({"query": "foo_bar"}),
            is_group=True,
            group_id="2003",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertEqual(r_under["count"], 1)
        self.assertIn("[#lit_under]", r_under["summary"])
        self.assertNotIn("[#no_under]", r_under["summary"])

        r_bs = chat_history.run_query(
            chat_history.normalize_history_query({"query": r"C:\temp"}),
            is_group=True,
            group_id="2003",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertEqual(r_bs["count"], 1)
        self.assertIn("[#lit_bs]", r_bs["summary"])

    def test_cjk_phrase_zero_hit_bigram_fallback_takes_max_not_sum(self) -> None:
        base_ts = 1795600000
        rows = []
        # Background rows so N=50
        for i in range(45):
            rows.append(
                {
                    "chat_key": "g:2004",
                    "message_id": f"bg{i}",
                    "ts": base_ts + i,
                    "user_id": "10",
                    "sender_name": "路人",
                    "is_bot": 0,
                    "text": f"今天天气很好{i}",
                }
            )
        # Several rows with common bigram "问题" (df=4) and "三个" (df=3), none with exact "三个问题"
        for i in range(3):
            rows.append(
                {
                    "chat_key": "g:2004",
                    "message_id": f"common_bg_{i}",
                    "ts": base_ts + 200 + i,
                    "user_id": "11",
                    "sender_name": "乙",
                    "is_bot": 0,
                    "text": f"我买了三个苹果还有问题{i}",  # contains BOTH "三个" and "问题"
                }
            )
        # One row with rare bigram "个问" (df=1) ONLY -> if bigrams were summed, common_bg (三个+问题)
        # would outscore rare_bg (个问); with MAX (no summing), rare "个问" MUST beat common "三个"+"问题"!
        rows.append(
            {
                "chat_key": "g:2004",
                "message_id": "rare_bg",
                "ts": base_ts + 50,
                "user_id": "12",
                "sender_name": "丙",
                "is_bot": 0,
                "text": "这属于一个问句结构",  # contains "个问" (df=1), NOT "三个" or "问题"
            }
        )
        self._seed(rows)

        # Query "三个问题" (exact df=0) -> bigrams: 三个(df=3), 个问(df=1), 问题(df=3)
        res = chat_history.run_query(
            chat_history.normalize_history_query({"query": "三个问题", "limit": 1}),
            is_group=True,
            group_id="2004",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertEqual(res["count"], 1)
        self.assertIn("[#rare_bg]", res["summary"])
        self.assertNotIn("[#common_bg_", res["summary"])

    def test_order_modes_aliases_and_fingerprint(self) -> None:
        base_ts = 1795600000
        rows = [
            {
                "chat_key": "g:2005",
                "message_id": "old_1",
                "ts": base_ts + 10,
                "user_id": "1",
                "sender_name": "甲",
                "is_bot": 0,
                "text": "讨论普通关键词",
            },
            {
                "chat_key": "g:2005",
                "message_id": "mid_rare",
                "ts": base_ts + 100,
                "user_id": "1",
                "sender_name": "甲",
                "is_bot": 0,
                "text": "讨论普通关键词 和 超级稀有词",
            },
            {
                "chat_key": "g:2005",
                "message_id": "new_3",
                "ts": base_ts + 500,
                "user_id": "1",
                "sender_name": "甲",
                "is_bot": 0,
                "text": "最新讨论普通关键词",
            },
        ]
        self._seed(rows)

        # Check aliases & fingerprint distinction
        q_rel = chat_history.normalize_history_query({"query": "普通关键词 超级稀有词"})
        q_old = chat_history.normalize_history_query({"query": "普通关键词 超级稀有词", "order": "最早", "limit": 1})
        q_asc = chat_history.normalize_history_query({"query": "普通关键词 超级稀有词", "order": "asc", "limit": 1})
        q_new = chat_history.normalize_history_query({"query": "普通关键词 超级稀有词", "order": "最新", "limit": 1})
        q_desc = chat_history.normalize_history_query({"query": "普通关键词 超级稀有词", "order": "desc", "limit": 1})
        self.assertEqual(q_rel["order"], "relevance")
        self.assertEqual(q_old["order"], "oldest")
        self.assertEqual(q_asc["order"], "oldest")
        self.assertEqual(q_new["order"], "newest")
        self.assertEqual(q_desc["order"], "newest")
        self.assertNotEqual(chat_history.query_fingerprint(q_old), chat_history.query_fingerprint(q_new))
        self.assertEqual(chat_history.query_fingerprint(q_old), chat_history.query_fingerprint(q_asc))

        # relevance limit=1 -> mid_rare (hits both terms -> highest score)
        r_rel = chat_history.run_query(
            chat_history.normalize_history_query({"query": "普通关键词 超级稀有词", "order": "relevance", "limit": 1}),
            is_group=True,
            group_id="2005",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertIn("[#mid_rare]", r_rel["summary"])
        self.assertIn("更多匹配可用 offset=1", r_rel["summary"])

        # oldest limit=1 -> old_1
        r_old = chat_history.run_query(
            q_old,
            is_group=True,
            group_id="2005",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertIn("[#old_1]", r_old["summary"])
        self.assertIn("更晚的匹配可用 offset=1", r_old["summary"])

        # newest limit=1 -> new_3
        r_new = chat_history.run_query(
            q_new,
            is_group=True,
            group_id="2005",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertIn("[#new_3]", r_new["summary"])
        self.assertIn("更早的匹配可用 offset=1", r_new["summary"])

    def test_pagination_under_budget_truncation_no_skips_no_dups_and_complete_footer(self) -> None:
        base_ts = 1795600000
        total = 18
        rows = [
            {
                "chat_key": "g:2006",
                "message_id": f"pg_{i:02d}",
                "ts": base_ts + i * 60,
                "user_id": "3001",
                "sender_name": "分页测试员",
                "is_bot": 0,
                "text": f"这是第{i:02d}条包含暗号火锅的长一点的测试正文" + ("填充文字" * 20),
            }
            for i in range(total)
        ]
        self._seed(rows)

        for order in ("relevance", "oldest", "newest"):
            seen_mids: list[str] = []
            offset = 0
            pages = 0
            while pages < 30:
                pages += 1
                res = chat_history.run_query(
                    chat_history.normalize_history_query(
                        {"query": "暗号火锅", "order": order, "limit": 15, "offset": offset}
                    ),
                    is_group=True,
                    group_id="2006",
                    napcat_fn=_NOOP_NAPCAT,
                    db_path=self.db_path,
                    sessions_dir=self.sessions_dir,
                    max_chars=550,
                )
                summary = res["summary"]
                # Budget invariant: total summary <= max_chars AND footer always ends cleanly with ）
                # (followed only by the fixed boundary line that closes every lookup result)
                self.assertLessEqual(len(summary), 550, f"order={order} page={pages} exceeded budget")
                body = summary.rstrip().rsplit("\n", 1)[0]
                self.assertTrue(summary.rstrip().endswith("】"), f"order={order} boundary missing: {summary}")
                self.assertTrue(body.rstrip().endswith("）"), f"order={order} footer truncated: {summary}")
                mids = _MID_LINE_RE.findall(summary)
                self.assertEqual(len(mids), res["count"])
                seen_mids.extend(mids)
                m_off = _OFFSET_RE.search(summary)
                if not m_off:
                    break
                next_off = int(m_off.group(1))
                self.assertEqual(next_off, offset + res["count"])
                offset = next_off

            self.assertEqual(len(seen_mids), total, f"order={order}: skipped or duplicated rows")
            self.assertEqual(len(set(seen_mids)), total, f"order={order}: duplicate rows found")

    def test_control_word_filter_dm_privacy_and_session_archive_search(self) -> None:
        base_ts = 1795600000
        with mock.patch.dict(os.environ, {"ADMIN_QQ_IDS": "88888"}, clear=False):
            # Insert polluted bot control row & clean row into group g:2007, regular DM dm:77777, admin DM dm:88888
            chat_history.upsert_records(
                [
                    {
                        "chat_key": "g:2007",
                        "message_id": "g_ctrl",
                        "ts": base_ts + 10,
                        "user_id": "3000000001",
                        "sender_name": "及其猫",
                        "is_bot": 1,
                        "text": "NO_REPLY 泄露测试暗号",
                    },
                    {
                        "chat_key": "g:2007",
                        "message_id": "g_ok",
                        "ts": base_ts + 20,
                        "user_id": "1001",
                        "sender_name": "群友",
                        "is_bot": 0,
                        "text": "正常聊泄露测试暗号",
                    },
                    {
                        "chat_key": "dm:77777",
                        "message_id": "dm_secret",
                        "ts": base_ts + 30,
                        "user_id": "77777",
                        "sender_name": "普通私聊",
                        "is_bot": 0,
                        "text": "普通私聊秘密泄露测试暗号",
                    },
                    {
                        "chat_key": "dm:88888",
                        "message_id": "adm_ctrl_talk",
                        "ts": base_ts + 40,
                        "user_id": "3000000001",
                        "sender_name": "及其猫",
                        "is_bot": 1,
                        "text": "系统里的静默标记是 NO_REPLY 暗号讨论",
                    },
                ],
                db_path=self.db_path,
                allow_control_bot=True,
            )

            # Also seed an older cc-connect session message for g:2007 + one for g:9999 (must not leak)
            sess_payload = {
                "user_sessions": {"qq:g:2007": ["s1"], "qq:g:9999": ["s2"]},
                "sessions": {
                    "s1": {
                        "history": [
                            {
                                "role": "user",
                                "timestamp": "2026-11-26T01:00:00Z",
                                "content": (
                                    '[cc-connect sender_id=1001 sender_name="老群友" platform=qq chat_id=g:2007]\n'
                                    "会话归档里的泄露测试暗号"
                                ),
                            }
                        ]
                    },
                    "s2": {
                        "history": [
                            {
                                "role": "user",
                                "timestamp": "2026-11-26T01:05:00Z",
                                "content": (
                                    '[cc-connect sender_id=2002 sender_name="外群" platform=qq chat_id=g:9999]\n'
                                    "外群会话归档泄露测试暗号"
                                ),
                            }
                        ]
                    },
                },
            }
            with open(os.path.join(self.sessions_dir, "s.json"), "w", encoding="utf-8") as fh:
                json.dump(sess_payload, fh, ensure_ascii=False)

            # Group search: filters out bot control row, includes clean DB row & same-group session row,
            # NEVER leaks DM or other group session
            r_grp = chat_history.run_query(
                chat_history.normalize_history_query({"query": "泄露测试暗号"}),
                is_group=True,
                group_id="2007",
                bot_qq_id="3000000001",
                napcat_fn=_NOOP_NAPCAT,
                db_path=self.db_path,
                sessions_dir=self.sessions_dir,
            )
            self.assertNotIn("[#g_ctrl]", r_grp["summary"])
            self.assertIn("[#g_ok]", r_grp["summary"])
            self.assertIn("会话归档里的泄露测试暗号", r_grp["summary"])
            self.assertNotIn("普通私聊秘密", r_grp["summary"])
            self.assertNotIn("外群会话归档", r_grp["summary"])

            # Admin DM preserves privileged discussion of NO_REPLY and never leaks dm:77777
            r_adm = chat_history.run_query(
                chat_history.normalize_history_query({"query": "暗号讨论"}),
                is_group=False,
                dm_user_id="88888",
                bot_qq_id="3000000001",
                napcat_fn=_NOOP_NAPCAT,
                db_path=self.db_path,
                sessions_dir=self.sessions_dir,
            )
            self.assertIn("[#adm_ctrl_talk]", r_adm["summary"])
            self.assertNotIn("普通私聊秘密", r_adm["summary"])

    def test_who_self_matches_bot_and_unifies_name(self) -> None:
        base_ts = 1795600000
        self._seed(
            [
                {
                    "chat_key": "g:2008",
                    "message_id": "b1",
                    "ts": base_ts + 10,
                    "user_id": "3000000001",
                    "sender_name": "及其猫",
                    "is_bot": 1,
                    "text": "第一题 9.11 和 9.9",
                },
                {
                    "chat_key": "g:2008",
                    "message_id": "b2",
                    "ts": base_ts + 20,
                    "user_id": "3000000001",
                    "sender_name": "哈基米",
                    "is_bot": 1,
                    "text": "另一个 第一题 三文鱼",
                },
                {
                    "chat_key": "g:2008",
                    "message_id": "u1",
                    "ts": base_ts + 15,
                    "user_id": "55555",
                    "sender_name": "路人",
                    "is_bot": 0,
                    "text": "我也说 第一题",
                },
            ]
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BOT_NAME", None)
            res = chat_history.run_query(
                chat_history.normalize_history_query({"who": "self", "query": "第一题", "order": "oldest"}),
                is_group=True,
                group_id="2008",
                bot_qq_id="3000000001",
                napcat_fn=_NOOP_NAPCAT,
                db_path=self.db_path,
                sessions_dir=self.sessions_dir,
            )
        self.assertEqual(res["count"], 2)
        self.assertIn("[#b1]", res["summary"])
        self.assertIn("[#b2]", res["summary"])
        self.assertNotIn("[#u1]", res["summary"])
        self.assertNotIn("哈基米", res["summary"])

    def test_snippet_around_hit_positions(self) -> None:
        # Short text unchanged
        self.assertEqual(chat_history._snippet_around_hit("短文本命中", ["命中"], width=40), "短文本命中")
        # Hit in the middle -> both sides get …
        mid_txt = ("前" * 100) + "第一题" + ("后" * 100)
        snip = chat_history._snippet_around_hit(mid_txt, ["不存在", "第一题"], width=40)
        self.assertTrue(snip.startswith("…") and snip.endswith("…"))
        self.assertIn("第一题", snip)
        self.assertLessEqual(len(snip), 42)
        # Hit at start -> no leading …
        start_txt = "第一题" + ("后" * 200)
        snip_s = chat_history._snippet_around_hit(start_txt, ["第一题"], width=40)
        self.assertFalse(snip_s.startswith("…"))
        self.assertTrue(snip_s.endswith("…"))
        # Hit at end -> no trailing …
        end_txt = ("前" * 200) + "第一题"
        snip_e = chat_history._snippet_around_hit(end_txt, ["第一题"], width=40)
        self.assertTrue(snip_e.startswith("…"))
        self.assertFalse(snip_e.endswith("…"))
        self.assertIn("第一题", snip_e)

    def test_time_action_starts_ascending_past_3000_rows(self) -> None:
        tz_cn = datetime.timezone(datetime.timedelta(hours=8))
        t_start = int(datetime.datetime(2026, 11, 25, 0, 1, 0, tzinfo=tz_cn).timestamp())
        # Insert 3500 rows starting on 2026-11-25 (> old 3000-row tail cap!)
        rows = [
            {
                "chat_key": "g:2009",
                "message_id": f"t_{i:04d}",
                "ts": t_start + i * 60,
                "user_id": "1001",
                "sender_name": "甲",
                "is_bot": 0,
                "text": f"时间序列消息_{i:04d}",
            }
            for i in range(3500)
        ]
        self._seed(rows)

        res = chat_history.run_query(
            chat_history.normalize_history_query({"since": "2026-11-25", "limit": 5}),
            is_group=True,
            group_id="2009",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
            max_chars=1100,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 5)
        # MUST return the earliest messages starting at 0000, NOT truncated to latest 3000 (0500..3499)!
        self.assertIn("时间序列消息_0000", res["summary"])
        self.assertIn("时间序列消息_0004", res["summary"])
        self.assertIn("offset=5", res["summary"])
        self.assertLessEqual(len(res["summary"]), 1100)

    def test_around_expands_outward_from_anchor_under_tight_budget(self) -> None:
        base_ts = 1795600000
        rows = []
        for i in range(10):
            rows.append(
                {
                    "chat_key": "g:2010",
                    "message_id": f"pre_{i}",
                    "ts": base_ts + i * 10,
                    "user_id": "1",
                    "sender_name": "前文甲",
                    "is_bot": 0,
                    "text": f"很长的无关前文{i}_" + ("前" * 80),
                }
            )
        rows.append(
            {
                "chat_key": "g:2010",
                "message_id": "anchor_1",
                "ts": base_ts + 200,
                "user_id": "2",
                "sender_name": "Mika",
                "is_bot": 0,
                "text": "请把我当成你的子代理出三道题",
            }
        )
        for j, qtxt in enumerate(("第一题 9.11", "第二题 洗车店", "最后一题 三位数"), start=1):
            rows.append(
                {
                    "chat_key": "g:2010",
                    "message_id": f"post_{j}",
                    "ts": base_ts + 200 + j * 10,
                    "user_id": "3000000001",
                    "sender_name": "及其猫",
                    "is_bot": 1,
                    "text": qtxt,
                }
            )
        self._seed(rows)

        res = chat_history.run_query(
            chat_history.normalize_history_query({"around": "anchor_1", "window": 10}),
            is_group=True,
            group_id="2010",
            bot_qq_id="3000000001",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
            max_chars=900,
        )
        self.assertTrue(res["ok"])
        self.assertIn("★ ", res["summary"])
        self.assertIn("第一题 9.11", res["summary"])
        self.assertIn("第二题 洗车店", res["summary"])
        self.assertIn("最后一题 三位数", res["summary"])

    def test_zero_hit_summary_contains_rewrite_suggestions(self) -> None:
        self._seed(
            [
                {
                    "chat_key": "g:2011",
                    "message_id": "z1",
                    "ts": 1795600000,
                    "user_id": "1",
                    "sender_name": "甲",
                    "is_bot": 0,
                    "text": "普通聊天记录",
                }
            ]
        )
        res = chat_history.run_query(
            chat_history.normalize_history_query({"query": "完全不存在的词组"}),
            is_group=True,
            group_id="2011",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 0)
        self.assertIn("who=self", res["summary"])
        self.assertIn("order=oldest", res["summary"])

    def test_napcat_backfill_trigger_threshold(self) -> None:
        base_ts = 1795600000
        # 5 strong hits -> should NOT trigger deep backfill (only 1 latest-page check)
        rows = [
            {
                "chat_key": "g:2012",
                "message_id": f"k{i}",
                "ts": base_ts + i * 10,
                "user_id": "1",
                "sender_name": "甲",
                "is_bot": 0,
                "text": f"稀有暗号目标_{i}",
            }
            for i in range(5)
        ] + [
            {
                "chat_key": "g:2012",
                "message_id": f"bg{i}",
                "ts": base_ts + 1000 + i,
                "user_id": "2",
                "sender_name": "乙",
                "is_bot": 0,
                "text": f"无关背景_{i}",
            }
            for i in range(100)
        ]
        self._seed(rows)

        with mock.patch.object(chat_history, "backfill_from_napcat", return_value={"fetched": 0, "pages": 0, "exhausted": True}) as m_bf:
            chat_history.run_query(
                chat_history.normalize_history_query({"query": "稀有暗号目标"}),
                is_group=True,
                group_id="2012",
                napcat_fn=_NOOP_NAPCAT,
                db_path=self.db_path,
                sessions_dir=self.sessions_dir,
            )
            # Only the initial include_latest=True call, NO deep backfill!
            self.assertEqual(m_bf.call_count, 1)

        # Only 1 hit (< 3) -> SHOULD trigger deep backfill
        with mock.patch.object(chat_history, "backfill_from_napcat", return_value={"fetched": 0, "pages": 0, "exhausted": True}) as m_bf2:
            chat_history.run_query(
                chat_history.normalize_history_query({"query": "稀有暗号目标_0"}),
                is_group=True,
                group_id="2012",
                napcat_fn=_NOOP_NAPCAT,
                db_path=self.db_path,
                sessions_dir=self.sessions_dir,
            )
            self.assertEqual(m_bf2.call_count, 2)


class _StubACPClient:
    def __init__(self, slot_id: str, privileged: bool = False) -> None:
        self.slot_id = slot_id
        self.privileged = privileged
        self.owned_sids: set[str] = set()

    def is_alive(self) -> bool:
        return True

    async def stop(self) -> None:
        return None


class TestStage2McpOrderAndCallBudget(IsolatedProjectMixin, unittest.TestCase):
    def setUp(self) -> None:
        # keep the few-hit auto context out (these suites test ranking / paging / budgets of the hits);
        # started before the isolation so both unwind in LIFO order
        self._auto_ctx_env = mock.patch.dict(os.environ, {"CHAT_HISTORY_SEARCH_AUTO_CONTEXT": "0"}, clear=False)
        self._auto_ctx_env.start()
        self.addCleanup(self._auto_ctx_env.stop)
        self.iso_paths = self.start_project_isolation()
        self.rt_db = os.path.join(self.iso_paths["data_dir"], "runtime.db")
        self.mem_db = os.path.join(self.iso_paths["data_dir"], "memory.db")
        rdb.init_db(self.rt_db)
        mem_db.init_db(self.mem_db)

    def tearDown(self) -> None:
        mem_db.close_connections(self.mem_db)
        rdb.reset_init_cache()
        self.stop_project_isolation()

    def test_mcp_tool_spec_schema_and_descriptions(self) -> None:
        props = hakimi_core._MCP_QQ_LOOKUP_TOOL_SPEC["inputSchema"]["properties"]
        self.assertIn("order", props)
        self.assertIn("offset", props)
        self.assertIn("window", props)
        self.assertEqual(props["order"]["enum"], ["relevance", "oldest", "newest"])
        self.assertIn("self", props["who"]["description"])
        self.assertIn("第一题", props["query"]["description"])
        self.assertIn("oldest", props["order"]["description"])
        self.assertIn("around", props["around"]["description"])

    def test_lookup_order_passthrough_matched_count_and_duplicate_detection(self) -> None:
        base_ts = 1795600000
        store_msgs.upsert_messages(
            [
                {
                    "chat_key": "g:3001",
                    "message_id": "1001",
                    "ts": base_ts + 10,
                    "user_id": "3000000001",
                    "sender_name": "及其猫",
                    "is_bot": 1,
                    "text": "第一题 9.11 和 9.9",
                },
                {
                    "chat_key": "g:3001",
                    "message_id": "1002",
                    "ts": base_ts + 500,
                    "user_id": "3000000001",
                    "sender_name": "及其猫",
                    "is_bot": 1,
                    "text": "第一题 三文鱼",
                },
            ],
            db_path=self.rt_db,
        )
        seen: set[str] = set()
        base_kw = dict(
            chat_key="g:3001",
            is_group=True,
            group_id="3001",
            user_id="2001",
            actor_role="member",
            is_global_admin=False,
            is_admin_dm=False,
            bot_qq_id="3000000001",
            allowed_caps={"chat_history_lookup", "send_sticker_library"},
            enabled_plugins={"memory_recall": True, "chat_history_lookup": True, "sticker_library": True},
            plugin_settings={},
            runtime_db_path=self.rt_db,
            mem_db_path=self.mem_db,
            seen_queries=seen,
        )

        # 1) order=oldest limit=1 returns #1001 and matched_count=1
        r1 = qq_lookup.execute_mcp_qq_lookup(
            {"kind": "history", "who": "self", "query": "第一题", "order": "oldest", "limit": 1},
            **base_kw,
        )
        self.assertFalse(r1["is_error"])
        self.assertFalse(r1["duplicate"])
        self.assertEqual(r1["matched_count"], 1)
        self.assertIn("[#1001]", r1["text"])
        self.assertNotIn("[#1002]", r1["text"])

        # 2) Same args again -> duplicate=True!
        r1_dup = qq_lookup.execute_mcp_qq_lookup(
            {"kind": "history", "who": "self", "query": "第一题", "order": "oldest", "limit": 1},
            **base_kw,
        )
        self.assertTrue(r1_dup["duplicate"])
        self.assertIn("重复查询", r1_dup["text"])

        # 3) Changing order to newest -> NOT duplicate, returns #1002!
        r2 = qq_lookup.execute_mcp_qq_lookup(
            {"kind": "history", "who": "self", "query": "第一题", "order": "newest", "limit": 1},
            **base_kw,
        )
        self.assertFalse(r2["duplicate"])
        self.assertEqual(r2["matched_count"], 1)
        self.assertIn("[#1002]", r2["text"])

        # 4) Zero-hit query returns matched_count=0 and rewrite suggestions
        r0 = qq_lookup.execute_mcp_qq_lookup(
            {"kind": "history", "query": "完全不存在的关键词"},
            **base_kw,
        )
        self.assertFalse(r0["is_error"])
        self.assertFalse(r0["duplicate"])
        self.assertEqual(r0["matched_count"], 0)
        self.assertIn("who=self", r0["text"])

    def test_mcp_http_zero_hit_refund_cap_duplicate_free_and_dynamic_limit_msg(self) -> None:
        base_ts = 1795600000
        store_msgs.upsert_messages(
            [
                {
                    "chat_key": "g:3002",
                    "message_id": "2001",
                    "ts": base_ts + 10,
                    "user_id": "3000000001",
                    "sender_name": "及其猫",
                    "is_bot": 1,
                    "text": "第一题 9.11 和 9.9",
                },
                {
                    "chat_key": "g:3002",
                    "message_id": "2002",
                    "ts": base_ts + 20,
                    "user_id": "3000000001",
                    "sender_name": "及其猫",
                    "is_bot": 1,
                    "text": "第二题 洗车店",
                },
                {
                    "chat_key": "g:3002",
                    "message_id": "2003",
                    "ts": base_ts + 30,
                    "user_id": "3000000001",
                    "sender_name": "及其猫",
                    "is_bot": 1,
                    "text": "最后一题 三位数",
                },
            ],
            db_path=self.rt_db,
        )

        with mock.patch.dict(os.environ, {"BOT_PROMPT_MODE": "v4", "BOT_MCP_PULL_ENABLED": "1"}, clear=False):
            daemon = hakimi_core.HakimiCoreDaemon(
                project_dir=self.iso_paths["tmp_dir"],
                runtime_db_path=self.rt_db,
                mem_db_path=self.mem_db,
                api_host="127.0.0.1",
                api_port=0,
                enable_ws=False,
                enable_control_api=True,
            )
            port = daemon.start_control_api()
            try:
                slot_id, slot_spec = daemon._mint_slot_mcp_spec(False)
                auth = slot_spec[0]["headers"][0]["value"]
                fake_cli = _StubACPClient(slot_id, privileged=False)
                sid = "30023002-3002-4002-8002-300230023002"
                fake_cli.owned_sids.add(sid)
                daemon.acp_pool._chat_slots.append(
                    acp_pool._PooledSlot(fake_cli, privileged=False, slot_id=slot_id)  # type: ignore[arg-type]
                )
                with daemon._mcp_lock:
                    daemon._active_mcp_turns[sid] = {
                        "slot_id": slot_id,
                        "allow_mcp_lookup": True,
                        "calls": 0,
                        "chat_key": "g:3002",
                        "is_group": True,
                        "group_id": "3002",
                        "user_id": "2001",
                        "actor_role": "member",
                        "is_global_admin": False,
                        "is_admin_dm": False,
                        "bot_qq_id": "3000000001",
                        "peer_uids": [],
                        "allowed_caps": {"chat_history_lookup", "send_sticker_library"},
                        "enabled_plugins": {"memory_recall": True, "chat_history_lookup": True, "sticker_library": True},
                        "plugin_settings": {},
                    }

                req_id = [0]

                def _call(args: dict) -> dict:
                    req_id[0] += 1
                    body = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id[0],
                            "method": "tools/call",
                            "params": {
                                "name": "qq_lookup",
                                "arguments": args,
                                "_meta": {"antigravity.google/conversation_id": sid},
                            },
                        }
                    ).encode("utf-8")
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        c.request("POST", "/api/core/mcp", body=body, headers={"Authorization": auth})
                        r = c.getresponse()
                        self.assertEqual(r.status, 200)
                        return json.loads(r.read())["result"]
                    finally:
                        c.close()

                # 1) Zero-hit #1 -> refunded (calls back to 0, refunds=1)
                res_z1 = _call({"kind": "history", "query": "不存在词一"})
                self.assertFalse(res_z1["isError"])
                self.assertEqual(daemon._active_mcp_turns[sid]["calls"], 0)
                self.assertEqual(daemon._active_mcp_turns[sid]["refunds"], 1)

                # 2) Repeat exact same zero-hit #1 -> duplicate, uncharged, does NOT burn 2nd refund!
                res_z1_dup = _call({"kind": "history", "query": "不存在词一"})
                self.assertFalse(res_z1_dup["isError"])
                self.assertIn("重复查询", res_z1_dup["content"][0]["text"])
                self.assertEqual(daemon._active_mcp_turns[sid]["calls"], 0)
                self.assertEqual(daemon._active_mcp_turns[sid]["refunds"], 1)

                # 3) Zero-hit #2 -> refunded (calls=0, refunds=2 == MAX_MCP_ZERO_HIT_REFUNDS)
                res_z2 = _call({"kind": "history", "query": "不存在词二"})
                self.assertFalse(res_z2["isError"])
                self.assertEqual(daemon._active_mcp_turns[sid]["calls"], 0)
                self.assertEqual(daemon._active_mcp_turns[sid]["refunds"], 2)

                # 4) Zero-hit #3 -> refund cap reached, so calls increments 0 -> 1!
                res_z3 = _call({"kind": "history", "query": "不存在词三"})
                self.assertFalse(res_z3["isError"])
                self.assertEqual(daemon._active_mcp_turns[sid]["calls"], 1)
                self.assertEqual(daemon._active_mcp_turns[sid]["refunds"], 2)

                # 5) Real hit #1 (calls 1 -> 2), then duplicate of it stays at calls=2!
                res_h1 = _call({"kind": "history", "query": "第一题", "order": "oldest"})
                self.assertFalse(res_h1["isError"])
                self.assertIn("[#2001]", res_h1["content"][0]["text"])
                self.assertEqual(daemon._active_mcp_turns[sid]["calls"], 2)

                res_h1_dup = _call({"kind": "history", "query": "第一题", "order": "oldest"})
                self.assertIn("重复查询", res_h1_dup["content"][0]["text"])
                self.assertEqual(daemon._active_mcp_turns[sid]["calls"], 2)

                # 6) Real hit #2 (calls 2 -> 3)
                res_h2 = _call({"kind": "history", "query": "洗车店"})
                self.assertFalse(res_h2["isError"])
                self.assertIn("[#2002]", res_h2["content"][0]["text"])
                self.assertEqual(daemon._active_mcp_turns[sid]["calls"], 3)

                # 7) Next call hits MAX_MCP_CALLS_PER_TURN cap with dynamic message
                with mock.patch.object(hakimi_core, "MAX_MCP_CALLS_PER_TURN", 3):
                    res_cap = _call({"kind": "history", "query": "三位数"})
                self.assertTrue(res_cap["isError"])
                self.assertIn("3次", res_cap["content"][0]["text"])

                # Verify message dynamically reflects MAX_MCP_CALLS_PER_TURN (not hardcoded)
                with mock.patch.object(hakimi_core, "MAX_MCP_CALLS_PER_TURN", 2):
                    res_cap2 = _call({"kind": "history", "query": "三位数"})
                self.assertTrue(res_cap2["isError"])
                self.assertIn("2次", res_cap2["content"][0]["text"])
            finally:
                daemon.stop_control_api()
                asyncio.run(daemon.stop())


class TestBlindReviewFixes(IsolatedProjectMixin, unittest.TestCase):
    """Regression tests covering every P1/P2 finding from the independent blind review."""

    def setUp(self) -> None:
        # keep the few-hit auto context out (these suites test ranking / paging / budgets of the hits);
        # started before the isolation so both unwind in LIFO order
        self._auto_ctx_env = mock.patch.dict(os.environ, {"CHAT_HISTORY_SEARCH_AUTO_CONTEXT": "0"}, clear=False)
        self._auto_ctx_env.start()
        self.addCleanup(self._auto_ctx_env.stop)
        self.iso_paths = self.start_project_isolation()
        self.db_path = self.iso_paths["chat_history_db"]
        self.rt_db = os.path.join(self.iso_paths["data_dir"], "runtime.db")
        self.mem_db = os.path.join(self.iso_paths["data_dir"], "memory.db")
        self.sessions_dir = self.iso_paths["sessions_dir"]
        rdb.init_db(self.rt_db)
        mem_db.init_db(self.mem_db)
        with chat_history._last_napcat_sync_lock:
            chat_history._last_napcat_sync.clear()
        with chat_history._session_json_cache_lock:
            chat_history._session_json_cache.clear()
            chat_history._session_parsed_cache.clear()

    def tearDown(self) -> None:
        try:
            chat_history.flush_writer(timeout=2.0)
        except Exception:
            pass
        mem_db.close_connections(self.mem_db)
        rdb.reset_init_cache()
        self.stop_project_isolation()

    def test_p1_1_active_sender_name_no_idf_inflation(self) -> None:
        base_ts = 1795600000
        rows = []
        # 101 filler msgs sent BY "小猫" (50% of chat!), 20 msgs mentioning "吃饭", 1 msg mentioning both
        for i in range(101):
            rows.append(
                {
                    "chat_key": "g:4001",
                    "message_id": f"cat_filler_{i}",
                    "ts": base_ts + 1000 + i,
                    "user_id": "5001",
                    "sender_name": "小猫",
                    "is_bot": 0,
                    "text": f"日常水群 {i}",
                }
            )
        for i in range(20):
            rows.append(
                {
                    "chat_key": "g:4001",
                    "message_id": f"eat_{i}",
                    "ts": base_ts + 100 + i,
                    "user_id": "5002",
                    "sender_name": "群友乙",
                    "is_bot": 0,
                    "text": f"中午去吃饭吧 {i}",
                }
            )
        rows.append(
            {
                "chat_key": "g:4001",
                "message_id": "both_hit",
                "ts": base_ts + 50,
                "user_id": "5003",
                "sender_name": "群友丙",
                "is_bot": 0,
                "text": "刚才看到小猫去吃饭了",
            }
        )
        for i in range(80):
            rows.append(
                {
                    "chat_key": "g:4001",
                    "message_id": f"bg_{i}",
                    "ts": base_ts + 200 + i,
                    "user_id": "5004",
                    "sender_name": "路人",
                    "is_bot": 0,
                    "text": f"普通背景 {i}",
                }
            )
        chat_history.upsert_records(rows, db_path=self.db_path)

        res = chat_history.run_query(
            chat_history.normalize_history_query({"query": "小猫 吃饭", "limit": 5}),
            is_group=True,
            group_id="4001",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertIn("[#both_hit]", res["summary"])
        self.assertNotIn("cat_filler_", res["summary"])
        self.assertIn("[#eat_", res["summary"])

        # P2 #5: order="newest" also prioritizes text hits over sender-only filler
        res_newest = chat_history.run_query(
            chat_history.normalize_history_query({"query": "小猫", "order": "newest", "limit": 1}),
            is_group=True,
            group_id="4001",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertIn("[#both_hit]", res_newest["summary"])
        self.assertNotIn("cat_filler_", res_newest["summary"])

    def test_p1_3_non_ascii_cased_unicode_like_search_and_who(self) -> None:
        base_ts = 1795600000
        chat_history.upsert_records(
            [
                {
                    "chat_key": "g:4002",
                    "message_id": "u_upper",
                    "ts": base_ts + 10,
                    "user_id": "6001",
                    "sender_name": "CAFÉ_User",
                    "is_bot": 0,
                    "text": "Visit CAFÉ and ПРИВЕТ today",
                },
                {
                    "chat_key": "g:4002",
                    "message_id": "u_lower",
                    "ts": base_ts + 20,
                    "user_id": "6002",
                    "sender_name": "café_user",
                    "is_bot": 0,
                    "text": "visit café and привет today",
                },
            ],
            db_path=self.db_path,
        )
        for q_str in ("CAFÉ", "café", "ПРИВЕТ", "привет"):
            res = chat_history.run_query(
                chat_history.normalize_history_query({"query": q_str}),
                is_group=True,
                group_id="4002",
                napcat_fn=_NOOP_NAPCAT,
                db_path=self.db_path,
                sessions_dir=self.sessions_dir,
            )
            self.assertEqual(res["count"], 2, q_str)
            self.assertIn("[#u_upper]", res["summary"])
            self.assertIn("[#u_lower]", res["summary"])

        for w_str in ("CAFÉ", "café"):
            res_w = chat_history.run_query(
                chat_history.normalize_history_query({"who": w_str}),
                is_group=True,
                group_id="4002",
                napcat_fn=_NOOP_NAPCAT,
                db_path=self.db_path,
                sessions_dir=self.sessions_dir,
            )
            self.assertEqual(res_w["count"], 2, w_str)

    def test_p2_4_time_action_srows_total_and_500_boundary(self) -> None:
        base_ts = 1795600000
        # 500 DB rows (exact batch_sz boundary!) + 20 later session rows + 10 earlier session rows
        db_recs = [
            {
                "chat_key": "g:4003",
                "message_id": f"db_{i:03d}",
                "ts": base_ts + 1000 + i * 10,
                "user_id": "1001",
                "sender_name": "甲",
                "is_bot": 0,
                "text": f"db_msg_{i:03d}",
            }
            for i in range(500)
        ]
        chat_history.upsert_records(db_recs, db_path=self.db_path)

        tz_utc = datetime.timezone.utc
        hist_entries = []
        # 10 earlier session rows
        for i in range(10):
            ts_iso = datetime.datetime.fromtimestamp(base_ts + i * 10, tz=tz_utc).isoformat()
            hist_entries.append(
                {
                    "role": "user",
                    "timestamp": ts_iso,
                    "content": f'[cc-connect sender_id=1001 sender_name="甲" platform=qq chat_id=g:4003]\nearlier_sess_{i:02d}',
                }
            )
        # 20 later session rows (after DB max ts = base_ts + 1000 + 4990 = base_ts + 5990)
        for i in range(20):
            ts_iso = datetime.datetime.fromtimestamp(base_ts + 7000 + i * 10, tz=tz_utc).isoformat()
            hist_entries.append(
                {
                    "role": "user",
                    "timestamp": ts_iso,
                    "content": f'[cc-connect sender_id=1001 sender_name="甲" platform=qq chat_id=g:4003]\nlater_sess_{i:02d}',
                }
            )
        with open(os.path.join(self.sessions_dir, "s_time.json"), "w", encoding="utf-8") as fh:
            json.dump(
                {"user_sessions": {"qq:g:4003": ["st1"]}, "sessions": {"st1": {"history": hist_entries}}},
                fh,
                ensure_ascii=False,
            )

        # Page 1 at offset=0: includes earlier 10 session rows -> total >= 510 (not 500!)
        r_p1 = chat_history.run_query(
            chat_history.normalize_history_query({"action": "time", "start": str(base_ts), "limit": 5, "offset": 0}),
            is_group=True,
            group_id="4003",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertIn("earlier_sess_00", r_p1["summary"])
        self.assertIn("共匹配 510 条", r_p1["summary"])

        # Boundary page at offset=500, limit=10 (last 10 DB rows): MUST detect db_exhausted=True,
        # merge trailing 20 session rows, report 530 total, and emit offset=510!
        r_bnd = chat_history.run_query(
            chat_history.normalize_history_query({"action": "time", "start": str(base_ts), "limit": 10, "offset": 500}),
            is_group=True,
            group_id="4003",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertIn("db_msg_499", r_bnd["summary"])
        self.assertIn("共匹配 530 条", r_bnd["summary"])
        self.assertIn("offset=510", r_bnd["summary"])

        # Trailing session page at offset=510: actually reaches later_sess_00!
        r_tail = chat_history.run_query(
            chat_history.normalize_history_query({"action": "time", "start": str(base_ts), "limit": 10, "offset": 510}),
            is_group=True,
            group_id="4003",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertIn("later_sess_00", r_tail["summary"])

    def test_p2_7_8_9_quote_unification_numeric_who_and_unicode_snippet(self) -> None:
        base_ts = 1795600000
        chat_history.upsert_records(
            [
                {
                    "chat_key": "g:4004",
                    "message_id": "8",
                    "ts": base_ts + 10,
                    "user_id": "3000000001",
                    "sender_name": "哈基米",
                    "is_bot": 1,
                    "text": "legacy bot row",
                },
                {
                    "chat_key": "g:4004",
                    "message_id": "9",
                    "ts": base_ts + 20,
                    "user_id": "123456789",
                    "sender_name": "user12345",
                    "is_bot": 0,
                    "reply_to_id": "8",
                    "text": "[回复消息#8] 收到暗号",
                },
                {
                    "chat_key": "g:4004",
                    "message_id": "10",
                    "ts": base_ts + 30,
                    "user_id": "bot",
                    "sender_name": "哈基米",
                    "is_bot": 1,
                    "text": "bot_uid_fallback 暗号",
                },
            ],
            db_path=self.db_path,
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BOT_NAME", None)
            res = chat_history.run_query(
                chat_history.normalize_history_query({"query": "暗号"}),
                is_group=True,
                group_id="4004",
                bot_qq_id="3000000001",
                napcat_fn=_NOOP_NAPCAT,
                db_path=self.db_path,
                sessions_dir=self.sessions_dir,
            )
        # P2 #7: Neither reply quote label nor user_id="bot" row leaks "哈基米"
        self.assertIn('[回复 及其猫: "legacy bot row" (#8)]', res["summary"])
        self.assertIn("及其猫[身份:你自己]", res["summary"])
        self.assertNotIn("哈基米", res["summary"])

        # P2 #8: who="12345" matches sender_name="user12345"; who="123456" does NOT partial-match uid "123456789"
        r_nick = chat_history.run_query(
            chat_history.normalize_history_query({"who": "12345"}),
            is_group=True,
            group_id="4004",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertEqual(r_nick["count"], 1)
        self.assertIn("[#9]", r_nick["summary"])

        r_partial = chat_history.run_query(
            chat_history.normalize_history_query({"who": "123456"}),
            is_group=True,
            group_id="4004",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
        )
        self.assertEqual(r_partial["count"], 0)

        # P2 #9: U+0130 `İ` does not cause index drift, and higher-priority term wins centering
        snip_uni = chat_history._snippet_around_hit("İ" * 80 + "TARGET_WORD" + "x" * 20, ["target_word"], width=30)
        self.assertIn("TARGET_WORD", snip_uni)
        snip_prio = chat_history._snippet_around_hit("哈哈" + ("充" * 180) + "第一题详情", ["第一题", "哈哈"], width=40)
        self.assertIn("第一题详情", snip_prio)

    def test_p1_2_and_p2_6_parallel_mcp_dedup_exception_rollback_and_no_refund(self) -> None:
        with mock.patch.dict(os.environ, {"BOT_PROMPT_MODE": "v4", "BOT_MCP_PULL_ENABLED": "1"}, clear=False):
            daemon = hakimi_core.HakimiCoreDaemon(
                project_dir=self.iso_paths["tmp_dir"],
                runtime_db_path=self.rt_db,
                mem_db_path=self.mem_db,
                api_host="127.0.0.1",
                api_port=0,
                enable_ws=False,
                enable_control_api=True,
            )
            port = daemon.start_control_api()
            try:
                slot_id, slot_spec = daemon._mint_slot_mcp_spec(False)
                auth = slot_spec[0]["headers"][0]["value"]
                fake_cli = _StubACPClient(slot_id, privileged=False)
                sid = "40054005-4005-4005-8005-400540054005"
                fake_cli.owned_sids.add(sid)
                daemon.acp_pool._chat_slots.append(
                    acp_pool._PooledSlot(fake_cli, privileged=False, slot_id=slot_id)  # type: ignore[arg-type]
                )
                with daemon._mcp_lock:
                    daemon._active_mcp_turns[sid] = {
                        "slot_id": slot_id,
                        "allow_mcp_lookup": True,
                        "calls": 0,
                        "chat_key": "g:4005",
                        "is_group": True,
                        "group_id": "4005",
                        "user_id": "2001",
                        "actor_role": "member",
                        "is_global_admin": False,
                        "is_admin_dm": False,
                        "bot_qq_id": "3000000001",
                        "peer_uids": [],
                        "allowed_caps": {"chat_history_lookup", "send_sticker_library"},
                        "enabled_plugins": {"memory_recall": True, "chat_history_lookup": True, "sticker_library": True},
                        "plugin_settings": {},
                    }

                def _post(args: dict, rid: int = 1) -> tuple[int, dict]:
                    body = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": rid,
                            "method": "tools/call",
                            "params": {
                                "name": "qq_lookup",
                                "arguments": args,
                                "_meta": {"antigravity.google/conversation_id": sid},
                            },
                        }
                    ).encode("utf-8")
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        c.request("POST", "/api/core/mcp", body=body, headers={"Authorization": auth})
                        r = c.getresponse()
                        return r.status, json.loads(r.read())
                    finally:
                        c.close()

                # 1) Two parallel identical 0-hit calls: in-flight dedup prevents double execution & double refund!
                real_exec = qq_lookup.execute_mcp_qq_lookup
                entered = threading.Event()
                release = threading.Event()
                exec_calls = [0]

                def _slow_exec(*a, **kw):
                    exec_calls[0] += 1
                    entered.set()
                    release.wait(timeout=2.0)
                    return real_exec(*a, **kw)

                results: list[tuple[int, dict]] = []
                with mock.patch.object(qq_lookup, "execute_mcp_qq_lookup", side_effect=_slow_exec):
                    t1 = threading.Thread(
                        target=lambda: results.append(_post({"kind": "history", "query": "并行零命中"}, rid=1))
                    )
                    t1.start()
                    self.assertTrue(entered.wait(timeout=2.0))
                    # Second thread fires while Thread 1 is still in-flight!
                    st2, resp2 = _post({"kind": "history", "query": "并行零命中"}, rid=2)
                    release.set()
                    t1.join(timeout=3.0)

                self.assertEqual(exec_calls[0], 1)
                self.assertEqual(st2, 200)
                self.assertIn("重复查询", resp2["result"]["content"][0]["text"])
                self.assertEqual(daemon._active_mcp_turns[sid]["calls"], 0)
                self.assertEqual(daemon._active_mcp_turns[sid]["refunds"], 1)
                self.assertEqual(daemon._active_mcp_turns[sid]["dup_skips"], 1)

                # 2) Unhandled exception inside execute_mcp_qq_lookup rolls back `calls` (no slot leak!)
                with mock.patch.object(qq_lookup, "execute_mcp_qq_lookup", side_effect=RuntimeError("boom")):
                    st_err, _ = _post({"kind": "history", "query": "抛错测试"}, rid=3)
                self.assertEqual(st_err, 500)
                self.assertEqual(daemon._active_mcp_turns[sid]["calls"], 0)
                self.assertEqual(daemon._active_mcp_turns[sid]["inflight_queries"], set())

                # 3) P2 #6a: nonexistent msg_id (run_query ok=False) MUST NOT consume zero-hit refund!
                st_nf, _ = _post({"kind": "history", "msg_id": "999999999"}, rid=4)
                self.assertEqual(st_nf, 200)
                self.assertEqual(daemon._active_mcp_turns[sid]["calls"], 1)
                self.assertEqual(daemon._active_mcp_turns[sid]["refunds"], 1)

                # 4) P2 #6b: kind="skill" deduplicates repeated card_id without burning extra slot!
                st_sk1, _ = _post({"kind": "skill", "card_id": "meme"}, rid=5)
                self.assertEqual(st_sk1, 200)
                self.assertEqual(daemon._active_mcp_turns[sid]["calls"], 2)
                st_sk2, resp_sk2 = _post({"kind": "skill", "card_id": "meme"}, rid=6)
                self.assertEqual(st_sk2, 200)
                self.assertIn("重复查询", resp_sk2["result"]["content"][0]["text"])
                self.assertEqual(daemon._active_mcp_turns[sid]["calls"], 2)

                # 5) P2 #6c: omitted kind with offset/window infers history!
                kind_inf, _ = qq_lookup.compute_mcp_lookup_fingerprint({"query": "alpha", "offset": 5})
                self.assertEqual(kind_inf, "history")
                kind_inf2, _ = qq_lookup.compute_mcp_lookup_fingerprint({"query": "alpha", "window": 6})
                self.assertEqual(kind_inf2, "history")
            finally:
                daemon.stop_control_api()
                asyncio.run(daemon.stop())

    def test_mcp_sandbox_allowlist_sync_footer_and_directory_hints(self) -> None:
        from hakimi.acp import sandbox as acp_sandbox
        import skill_cards

        # 1) Every property in _MCP_QQ_LOOKUP_TOOL_SPEC must be allowed in sandbox!
        spec_props = set(hakimi_core._MCP_QQ_LOOKUP_TOOL_SPEC["inputSchema"]["properties"].keys())
        missing = spec_props - set(acp_sandbox._MCP_RO_ALLOWED_ARG_KEYS)
        self.assertEqual(missing, set(), f"Sandbox missing MCP schema keys: {missing}")

        def _frame(inner_args: dict) -> dict:
            return {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc_sync",
                "name": "call_mcp_tool",
                "kind": "execute",
                "title": "MCP Tool qq_lookup",
                "rawInput": {
                    "ServerName": "hakimi_ro",
                    "ToolName": "qq_lookup",
                    "Arguments": inner_args,
                },
            }

        # Valid new params + integer message IDs + float hours/days + bool images pass
        self.assertTrue(acp_sandbox.is_scoped_readonly_mcp_call(_frame({
            "kind": "history", "query": "子代理", "who": "self", "order": "oldest", "offset": 250, "limit": 15,
        })))
        self.assertTrue(acp_sandbox.is_scoped_readonly_mcp_call(_frame({
            "kind": "history", "around": 1500000001, "window": 12,
        })))
        self.assertTrue(acp_sandbox.is_scoped_readonly_mcp_call(_frame({
            "kind": "history", "around": "1500000001", "before_id": 1500000001, "hours": 2.5, "images": True,
        })))

        # Fail-closed checks: bool on non-images, out-of-range int/float, unknown keys
        self.assertFalse(acp_sandbox.is_scoped_readonly_mcp_call(_frame({"kind": "history", "limit": True})))
        self.assertFalse(acp_sandbox.is_scoped_readonly_mcp_call(_frame({"kind": "history", "offset": 501})))
        self.assertFalse(acp_sandbox.is_scoped_readonly_mcp_call(_frame({"kind": "history", "window": 101})))
        self.assertFalse(acp_sandbox.is_scoped_readonly_mcp_call(_frame({"kind": "history", "hours": float("nan")})))
        self.assertFalse(acp_sandbox.is_scoped_readonly_mcp_call(_frame({"kind": "history", "hours": 9000})))
        self.assertFalse(acp_sandbox.is_scoped_readonly_mcp_call(_frame({"kind": "history", "action": "around"})))
        self.assertFalse(acp_sandbox.is_scoped_readonly_mcp_call(_frame({"kind": "history", "path": "/etc/passwd"})))

        # 2) Directory inline hints expose key parameters without needing schema read_file
        dir_txt = skill_cards.render_directory()
        self.assertIn('order="oldest"', dir_txt)
        self.assertIn('who="self"', dir_txt)
        self.assertIn('around="消息ID"', dir_txt)
        self.assertIn("勿读schema", dir_txt)

        # 3) Search footer uses MCP-compatible around="消息ID" and guides order="oldest" on paginated relevance
        rows = [
            {
                "chat_key": "g:4099",
                "message_id": str(1000 + i),
                "ts": 1700000000 + i * 60,
                "user_id": "2001",
                "sender_name": "小明",
                "is_bot": 0,
                "text": f"第{i}条包含子代理的普通聊天消息",
            }
            for i in range(1, 30)
        ]
        chat_history.upsert_records(rows, db_path=self.db_path)
        r_no_who = chat_history.run_query(
            chat_history.normalize_history_query({"query": "子代理", "limit": 5}),
            is_group=True,
            group_id="4099",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
            max_chars=500,
        )
        self.assertTrue(r_no_who["ok"])
        self.assertLessEqual(len(r_no_who["summary"]), 500)
        self.assertIn('around="消息ID"', r_no_who["summary"])
        self.assertNotIn("action=around", r_no_who["summary"])
        self.assertIn('查最早记录请加 order="oldest" 或 who="self"/发言人', r_no_who["summary"])

        r_with_who = chat_history.run_query(
            chat_history.normalize_history_query({"query": "子代理", "sender": "小明", "limit": 5}),
            is_group=True,
            group_id="4099",
            napcat_fn=_NOOP_NAPCAT,
            db_path=self.db_path,
            sessions_dir=self.sessions_dir,
            max_chars=500,
        )
        self.assertTrue(r_with_who["ok"])
        self.assertLessEqual(len(r_with_who["summary"]), 500)
        self.assertIn('查最早记录请加 order="oldest"；', r_with_who["summary"])
        self.assertNotIn('who="self"/发言人', r_with_who["summary"])

    def test_followup_survives_ambient_silent_recall_ranking_and_admin_dm_wiki_cross_group(self) -> None:
        from hakimi.qq import scheduler as h_sched
        from memory_engine import db as mdb
        from memory_engine import retrieve as mret

        # 1) Unrelated ambient <silent/> MUST NOT wipe an active 60s follow-up window
        coord = h_sched.ChatTurnCoordinator()
        coord.record_turn_outcome("500000001", is_ambient=False, is_silent=False, replied_user_ids=["1000000002"], now=1000.0)
        coord.record_turn_outcome("500000001", is_ambient=True, is_silent=True, now=1007.0)
        act, rsn = coord.decide_group_dispatch(
            group_id="500000001",
            user_id="1000000002",
            texts={"plain_text": "那mika是多大的模型", "is_meaningful": True},
            now=1020.0,
        )
        self.assertEqual((act, rsn), ("defer_followup", "active_conv_defer"))
        # Explicit followup <silent/> still closes the window
        coord.record_turn_outcome("500000001", is_followup=True, is_silent=True, now=1025.0)
        act2, _ = coord.decide_group_dispatch(
            group_id="500000001",
            user_id="1000000002",
            texts={"plain_text": "还在吗", "is_meaningful": True},
            now=1030.0,
        )
        self.assertEqual(act2, "defer_ambient")

        # 2) Memory recall: strong direct hit (c_score >= 0.55) exempt from 24h anti-echo cooldown
        #    and self-contained >=2-term query not hijacked by bystander recent_context
        mem_db = os.path.join(self.iso_paths["data_dir"], "memory_repro.db")
        mdb.init_db(mem_db)
        now_ts = int(time.time())
        m_100t = "mem_test_100t"
        with mdb.write_tx(mem_db) as conn:
            conn.execute(
                "INSERT INTO profiles("
                "scope, entity_id, nicknames_json, summary, relationship, seen_groups_json, "
                "first_seen_ts, last_seen_ts, updated_at"
                ") VALUES "
                "('user_public', '1000000001', '[\"Mika\"]', '', '', '[\"500000001\"]', ?, ?, ?), "
                "('user_public', '1000000003', '[\"000\"]', '', '', '[\"500000001\"]', ?, ?, ?), "
                "('user_public', '1000000002', '[\"咕咚咚\"]', '', '', '[\"500000001\"]', ?, ?, ?)",
                (now_ts,) * 9,
            )
            seed_rows = [
                (
                    m_100t, "user_public", "1000000001", "500000001", "joke", "玩梗",
                    "Mika考问哈基米自己是多大参数的模型，被调侃为碳水供电的100T MoE模型。",
                    '["Mika","子代理","100T","MoE模型"]', 2, now_ts - 600, "normal",
                ),
                (
                    "mem_test_ultra", "user_public", "1000000001", "500000001", "stable", "AI工具",
                    "Mika表示目前用不到Ultra，认为现有Max套餐的额度已经很充足。",
                    '["Mika","Ultra","Max","额度"]', 3, 0, "normal",
                ),
                (
                    "mem_test_000", "user_public", "1000000003", "500000001", "joke", "玩梗",
                    "小满原认领哈基米0号子代理，被Mika否决后又相继自封3号与200号子代理。",
                    '["000","子代理"]', 2, 0, "normal",
                ),
                (
                    "mem_test_oldgrp", "group:500000002", "", "500000002", "group_event", "群聊",
                    "群内交流开子代理的玩法与消耗情况。",
                    '["子代理"]', 2, 0, "normal",
                ),
                (
                    "mem_test_dm_secret", "dm:1000000001", "1000000001", "", "stable", "私密",
                    "Mika私聊机密暗号子代理绝不可外泄。",
                    '["子代理","机密"]', 5, 0, "normal",
                ),
                (
                    "mem_test_never", "user_public", "1000000001", "500000001", "stable", "敏感",
                    "Mika明确要求忘掉的子代理never记录。",
                    '["子代理"]', 5, 0, "never",
                ),
            ]
            for mid, sc, ouid, gid, kind, cat, txt, kw_j, imp, last_rec, dp in seed_rows:
                conn.execute(
                    "INSERT INTO memories("
                    "id, scope, owner_uid, group_id, kind, category, fact_key, text, "
                    "keywords_json, importance, proof_count, occurred_at, ended_at, "
                    "last_mentioned_ts, last_recalled_ts, status, superseded_by, history_json, "
                    "source_window_id, created_at, updated_at, disclosure_policy"
                    ") VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, 1, '', 0, ?, ?, 'active', '', '[]', 'w1', ?, ?, ?)",
                    (mid, sc, ouid, gid, kind, cat, txt, kw_j, imp, now_ts, last_rec, now_ts, now_ts, dp),
                )
            mdb.rebuild_fts_index(conn)

        rec = mret.build_recall_blocks(
            sender_id="1000000002",
            sender_name="咕咚咚",
            query="那mika是多大的模型",
            recent_context="路人: Ultra Max 额度不够用了 Gemini",
            is_group=True,
            group_id="500000001",
            admin_ids={"1000000002"},
            db_path=mem_db,
            record_trace=False,
            apply_session_dedup=False,
            prompt_mode="v4",
        )
        sel_ids = [s["id"] for s in (rec.get("selected") or [])]
        self.assertTrue(sel_ids, "Expected at least one recalled memory")
        self.assertEqual(sel_ids[0], m_100t)

        # 3) Admin DM qq_lookup(kind="memory") searches cross-group user_public + group:* + keywords_json,
        #    tags taint, AND strictly blocks other users' dm:* and disclosure_policy='never'!
        adm_res = qq_lookup.execute_mcp_qq_lookup(
            {"kind": "memory", "query": "子代理", "limit": 8},
            chat_key="dm:1000000002",
            is_group=False,
            group_id="",
            user_id="1000000002",
            actor_role="admin",
            is_global_admin=True,
            is_admin_dm=True,
            bot_qq_id="3000000001",
            allowed_caps={"chat_history_lookup"},
            enabled_plugins={"memory_recall": True, "chat_history_lookup": True},
            plugin_settings={},
            runtime_db_path=self.db_path,
            mem_db_path=mem_db,
        )
        self.assertTrue(adm_res["has_taint"])
        self.assertIn("admin_cross_group_memory", adm_res["taint_reasons"])
        self.assertIn("小满原认领哈基米0号子代理", adm_res["text"])
        self.assertIn("100T MoE模型", adm_res["text"])  # matched via keywords_json="子代理"!
        self.assertIn("[群:500000002]", adm_res["text"])
        self.assertNotIn("私聊机密暗号", adm_res["text"])
        self.assertNotIn("never记录", adm_res["text"])

        # Regular non-admin DM STILL strictly isolated from other users' user_public and group:*!
        reg_res = qq_lookup.execute_mcp_qq_lookup(
            {"kind": "memory", "query": "子代理", "limit": 8},
            chat_key="dm:999999999",
            is_group=False,
            group_id="",
            user_id="999999999",
            actor_role="member",
            is_global_admin=False,
            is_admin_dm=False,
            bot_qq_id="3000000001",
            allowed_caps={"chat_history_lookup"},
            enabled_plugins={"memory_recall": True, "chat_history_lookup": True},
            plugin_settings={},
            runtime_db_path=self.db_path,
            mem_db_path=mem_db,
        )
        self.assertEqual(reg_res["matched_count"], 0)
        self.assertNotIn("小满原认领", reg_res["text"])
        self.assertNotIn("500000002", reg_res["text"])
        self.assertNotIn("私聊机密暗号", reg_res["text"])

    def test_acp_usage_update_preserves_single_step_context_used_across_multi_tool_turn(self) -> None:
        from hakimi.acp import client as acp_client
        from hakimi.infra import proc as h_proc

        # 1) normalize_usage parses ACP usage_update's used/size without altering standard payloads
        u_upd = h_proc.normalize_usage({"sessionUpdate": "usage_update", "used": 34500, "size": 1048576})
        self.assertIsNotNone(u_upd)
        self.assertEqual(u_upd["context_used"], 34500)
        self.assertEqual(u_upd["context_size"], 1048576)

        u_std = h_proc.normalize_usage({"inputTokens": 100, "outputTokens": 20})
        self.assertIsNotNone(u_std)
        self.assertNotIn("context_used", u_std)

        # 2) ACPClient merges usage_update.used/size with result.usage billing totals
        cli = acp_client.ACPClient(cwd=self.iso_paths["tmp_dir"], privileged=False)
        sid = "51a2e794-5dcb-4f55-92b4-2e5862c4c8fa"

        async def _run_turn():
            async def _fake_rpc(method, params, timeout=None, _rid_out=None):
                # Simulate ACP emitting usage_update during multi-step tool turn, then returning summed billing usage
                await cli._dispatch_incoming({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "usage_update", "used": 34500, "size": 1048576},
                    },
                })
                await cli._dispatch_incoming({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "<reply>好</reply>"}},
                    },
                })
                return {
                    "result": {
                        "usage": {
                            "inputTokens": 6946,
                            "cachedReadTokens": 95175,
                            "outputTokens": 1377,
                            "totalTokens": 103498,
                        }
                    }
                }

            cli.rpc = _fake_rpc  # type: ignore[assignment]
            cli._reader_alive = True
            return await cli.prompt(sid, [{"type": "text", "text": "test"}], timeout=10.0)

        res = asyncio.run(_run_turn())
        reply_txt, usage_out, err_out = res
        self.assertEqual(err_out, "")
        self.assertEqual(reply_txt, "<reply>好</reply>")
        self.assertEqual(usage_out["total_tokens"], 103498)
        self.assertEqual(usage_out["context_used"], 34500)
        self.assertEqual(usage_out["context_size"], 1048576)


if __name__ == "__main__":
    unittest.main()

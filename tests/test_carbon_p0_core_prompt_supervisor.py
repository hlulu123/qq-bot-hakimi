#!/usr/bin/env python3
"""Carbon P0/P1/P2 Regression Suite for Worker 2:
- Incremental history feeding, future-message cutoff & [成员] map (hakimi/qq/prompt.py & core.py)
- soft_call max_rounds=2, ambient max_rounds=1, allow_lookup status header propagation,
  missing_envelope_ambient streak self-healing, and non-privileged reset_session downgrade
- bot.env (st_mtime_ns, st_size) hot-path cache, Admin DM approval fast-lane (_admin_event_sem),
  isolated archival ThreadPoolExecutor, and Control API :9820 concurrency guard
- OneBot WS priority queue eviction, reconnect jitter, and RFC 6455 RSV1-3 validation
- Native crash-restart supervisor (per-child backoff restart + SIGTERM graceful stop) & lifecycle_lock

Runs strictly in temporary directories; never touches live data/*.db or live daemons.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import bot_runner
import file_lock
from hakimi.daemons import core as hakimi_core
from hakimi.daemons import runner as hakimi_runner
from hakimi.qq import onebot as qq_onebot
from hakimi.qq import prompt as qq_prompt
from hakimi.store import messages as store_msgs
from hakimi.store import runtime_db as rdb
from memory_engine import db as mem_db


class _DummyNapCatHTTP:
    """In-memory NapCat HTTP stub counting get_group_msg_history calls."""

    def __init__(self, history_msgs=None) -> None:
        self.history_msgs = list(history_msgs or [])
        self.history_calls = 0
        self.sent = []

    def get_group_msg_history(self, group_id: str, count: int = 20, message_seq: int = 0):
        self.history_calls += 1
        return list(self.history_msgs)

    def get_friend_msg_history(self, user_id: str, count: int = 15, message_seq: int = 0):
        self.history_calls += 1
        return list(self.history_msgs)

    def get_forward_msg(self, forward_id: str):
        return []

    def send_group_msg(self, group_id: str, message):
        self.sent.append(("send_group_msg", str(group_id), message))
        return {"status": "ok", "retcode": 0, "data": {"message_id": 5000 + len(self.sent)}}

    def send_private_msg(self, user_id: str, message):
        self.sent.append(("send_private_msg", str(user_id), message))
        return {"status": "ok", "retcode": 0, "data": {"message_id": 6000 + len(self.sent)}}

    def call_api(self, action: str, params=None, *, timeout=None):
        self.sent.append((action, params or {}))
        return {"status": "ok", "retcode": 0, "data": {"message_id": 7000 + len(self.sent)}}

    def close(self) -> None:
        pass


class _PromptResultWithTaint(tuple):
    """Tuple subclass emulating Worker 1 PromptResult with ``.process_tainted`` attribute."""

    def __new__(cls, text, usage, err, *, process_tainted: bool = False):
        obj = super().__new__(cls, (text, usage, err))
        obj.process_tainted = bool(process_tainted)
        return obj


class TestFix1IncrementalHistoryAndCutoff(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.td = self._tmp.name
        self.rt_db = os.path.join(self.td, "runtime.db")
        self.mem_db = os.path.join(self.td, "memory.db")
        rdb.init_db(self.rt_db)
        mem_db.init_db(self.mem_db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_turn0_full_vs_turn1_delta_no_http_cutoff_and_member_map(self) -> None:
        base_ts = int(time.time()) - 100
        # NapCat returns historical messages + current trigger + FUTURE queued message!
        napcat_msgs = [
            {
                "message_id": "1001",
                "time": base_ts + 10,
                "user_id": 20001,
                "sender": {"nickname": "阿花"},
                "message": [{"type": "text", "data": {"text": "早安各位"}}],
            },
            {
                "message_id": "1002",
                "time": base_ts + 20,
                "user_id": 20002,
                "sender": {"nickname": "老王"},
                "message": [{"type": "text", "data": {"text": "今天吃啥"}}],
            },
            {
                "message_id": "1003",  # Current trigger for Turn 0
                "time": base_ts + 30,
                "user_id": 20003,
                "sender": {"nickname": "小李"},
                "message": [{"type": "text", "data": {"text": "哈基米 问题1是什么"}}],
            },
            {
                "message_id": "1004",  # Future queued message arriving during Turn 0!
                "time": base_ts + 40,
                "user_id": 20004,
                "sender": {"nickname": "未来人"},
                "message": [{"type": "text", "data": {"text": "哈基米 未来问题2不要提前回答"}}],
            },
        ]
        napcat = _DummyNapCatHTTP(napcat_msgs)

        ev0 = {
            "post_type": "message",
            "message_type": "group",
            "group_id": 50001,
            "user_id": 20003,
            "message_id": "1003",
            "time": base_ts + 30,
            "sender": {"nickname": "小李"},
            "message": "哈基米 问题1是什么",
        }
        tx0 = qq_onebot.extract_message_texts(ev0, bot_qq_id="990001")

        fake_mem = {
            "continuity_block": "上次聊到去海边露营",
            "memory_block": "小李喜欢喝拿铁",
        }
        with mock.patch("hakimi.qq.prompt._user_memory.build_prompt_memory_blocks", return_value=fake_mem), \
             mock.patch("hakimi.qq.prompt._user_memory.build_wiki_index_block", return_value=""):
            # Turn 0: fresh session -> calls NapCat HTTP once, injects full history up to cutoff,
            # excludes current msg 1003 & future queued msg 1004, injects continuity, renders [成员]
            prep0 = asyncio.run(
                qq_prompt.build_turn_prompt(
                    event=ev0,
                    texts=tx0,
                    chat_key="g:50001",
                    is_group=True,
                    group_id="50001",
                    user_id="20003",
                    bot_qq_id="990001",
                    napcat=napcat,
                    is_first_turn=True,
                    session_is_fresh=True,
                    cutoff_ts=float(base_ts + 30),
                    exclude_msg_ids={"1003", "1004"},
                    env={"BOT_QQ_ID": "990001", "USER_MEMORY_ENABLED": "1"},
                    runtime_db_path=self.rt_db,
                    mem_db_path=self.mem_db,
                )
            )

        p0 = prep0.blocks[0]["text"]
        self.assertEqual(napcat.history_calls, 1)
        self.assertIn("<data src=continuity>", p0)
        self.assertIn("上次聊到去海边露营", p0)
        self.assertIn("<data src=history>\n", p0)
        self.assertIn("早安各位", p0)
        self.assertIn("今天吃啥", p0)
        # Future queued message & self trigger MUST NOT bleed into <data src=history>
        self.assertNotIn("未来问题2不要提前回答", p0)
        hist0_block = p0.split("<data src=history>")[1].split("</data>")[0]
        self.assertNotIn("问题1是什么", hist0_block)
        # [成员] map rendered for speakers in injected history + current trigger
        self.assertIn("[成员]", p0)
        self.assertIn("阿花(20001)", p0)
        self.assertIn("老王(20002)", p0)
        self.assertIn("小李(20003)", p0)
        self.assertNotIn("未来人(20004)", p0)
        self.assertEqual(prep0.history_watermark, (float(base_ts + 30), "1003"))

        # Insert 1 new delta chatter message (1003b) between Turn 0 (ts+30) and Turn 1 (ts+40)
        store_msgs.upsert_messages(
            [{
                "chat_key": "g:50001",
                "message_id": "10035",
                "ts": base_ts + 35,
                "user_id": "20005",
                "sender_name": "插话君",
                "is_bot": 0,
                "text": "顺便说一句外面下雨了",
                "source": "live",
            }],
            db_path=self.rt_db,
        )

        # Turn 1: non-fresh session -> MUST NOT call NapCat HTTP, MUST omit <data src=continuity>,
        # MUST inject ONLY delta message 10035 inside <data src=history mode="delta">
        ev1 = {
            "post_type": "message",
            "message_type": "group",
            "group_id": 50001,
            "user_id": 20004,
            "message_id": "1004",
            "time": base_ts + 40,
            "sender": {"nickname": "未来人"},
            "message": "哈基米 未来问题2不要提前回答",
        }
        tx1 = qq_onebot.extract_message_texts(ev1, bot_qq_id="990001")
        with mock.patch("hakimi.qq.prompt._user_memory.build_prompt_memory_blocks", return_value=fake_mem):
            prep1 = asyncio.run(
                qq_prompt.build_turn_prompt(
                    event=ev1,
                    texts=tx1,
                    chat_key="g:50001",
                    is_group=True,
                    group_id="50001",
                    user_id="20004",
                    bot_qq_id="990001",
                    napcat=napcat,
                    is_first_turn=False,
                    session_is_fresh=False,
                    since_ts=prep0.history_watermark_ts,
                    since_msg_id=prep0.history_watermark_msg_id,
                    cutoff_ts=float(base_ts + 40),
                    exclude_msg_ids={"1004"},
                    env={"BOT_QQ_ID": "990001", "USER_MEMORY_ENABLED": "1"},
                    runtime_db_path=self.rt_db,
                    mem_db_path=self.mem_db,
                )
            )

        p1 = prep1.blocks[0]["text"]
        # ZERO additional NapCat HTTP calls on Turn 1!
        self.assertEqual(napcat.history_calls, 1)
        self.assertNotIn("<data src=continuity>", p1)
        self.assertIn('<data src=history mode="delta">', p1)
        self.assertIn("顺便说一句外面下雨了", p1)
        self.assertNotIn("早安各位", p1)
        self.assertNotIn("今天吃啥", p1)
        self.assertIn("插话君(20005)", p1)
        self.assertIn("未来人(20004)", p1)
        self.assertEqual(prep1.history_watermark, (float(base_ts + 40), "1004"))

        # Turn 2: non-fresh session with 0 new delta messages -> omit <data src=history> entirely!
        ev2 = {
            "post_type": "message",
            "message_type": "group",
            "group_id": 50001,
            "user_id": 20003,
            "message_id": "1005",
            "time": base_ts + 45,
            "sender": {"nickname": "小李"},
            "message": "哈基米 好的知道了",
        }
        tx2 = qq_onebot.extract_message_texts(ev2, bot_qq_id="990001")
        with mock.patch("hakimi.qq.prompt._user_memory.build_prompt_memory_blocks", return_value=fake_mem):
            prep2 = asyncio.run(
                qq_prompt.build_turn_prompt(
                    event=ev2,
                    texts=tx2,
                    chat_key="g:50001",
                    is_group=True,
                    group_id="50001",
                    user_id="20003",
                    bot_qq_id="990001",
                    napcat=napcat,
                    is_first_turn=False,
                    session_is_fresh=False,
                    since_ts=prep1.history_watermark_ts,
                    since_msg_id=prep1.history_watermark_msg_id,
                    cutoff_ts=float(base_ts + 45),
                    exclude_msg_ids={"1005"},
                    env={"BOT_QQ_ID": "990001", "USER_MEMORY_ENABLED": "1"},
                    runtime_db_path=self.rt_db,
                    mem_db_path=self.mem_db,
                )
            )
        p2 = prep2.blocks[0]["text"]
        self.assertEqual(napcat.history_calls, 1)
        self.assertNotIn("<data src=history", p2)
        self.assertNotIn("<data src=continuity>", p2)
        # Section 4.4: under UNSEEN_WINDOW_ENABLED=1, member map comes from recent_pool and always includes current speaker
        self.assertIn("<data src=members>", p2)
        self.assertIn("小李(20003)", p2)

    def test_core_daemon_watermark_future_queue_cutoff_and_reset(self) -> None:
        proj_dir = os.path.join(self.td, "core_proj")
        os.makedirs(os.path.join(proj_dir, "data", "run"), exist_ok=True)
        with open(os.path.join(proj_dir, "bot.env"), "w", encoding="utf-8") as f:
            f.write("CORE_ENGINE=native\nBOT_QQ_ID=990001\nADMIN_QQ_IDS=880001\nUSER_MEMORY_ENABLED=0\n")

        base_ts = int(time.time()) - 50
        store_msgs.upsert_messages(
            [
                {"chat_key": "g:50009", "message_id": "3001", "ts": base_ts + 1, "user_id": "10001", "sender_name": "甲", "text": "背景消息A"},
                {"chat_key": "g:50009", "message_id": "3002", "ts": base_ts + 5, "user_id": "10002", "sender_name": "乙", "text": "问题1请问怎么配环境"},
                {"chat_key": "g:50009", "message_id": "3003", "ts": base_ts + 8, "user_id": "10003", "sender_name": "丙", "text": "问题2顺便问下部署"},
            ],
            db_path=self.rt_db,
        )

        daemon = hakimi_core.HakimiCoreDaemon(
            project_dir=proj_dir,
            runtime_db_path=self.rt_db,
            mem_db_path=self.mem_db,
            enable_ws=False,
            enable_control_api=False,
        )
        dummy_napcat = _DummyNapCatHTTP([
            {"message_id": "3001", "time": base_ts + 1, "user_id": 10001, "sender": {"nickname": "甲"}, "message": "背景消息A"},
            {"message_id": "3002", "time": base_ts + 5, "user_id": 10002, "sender": {"nickname": "乙"}, "message": "问题1请问怎么配环境"},
            {"message_id": "3003", "time": base_ts + 8, "user_id": 10003, "sender": {"nickname": "丙"}, "message": "问题2顺便问下部署"},
        ])
        daemon.napcat_http = dummy_napcat  # type: ignore[assignment]
        daemon.actions.napcat = dummy_napcat  # type: ignore[assignment]

        async def _run() -> None:
            try:
                prompts = []
                fake_cli = mock.MagicMock()

                async def _fake_prompt(sid, blocks, **kw):
                    prompts.append(blocks[0]["text"])
                    return "<reply>好的收到</reply>", {"total_tokens": 15}, ""

                fake_cli.prompt = _fake_prompt
                acquire_flags = [True, False]

                async def _fake_acquire(ck, **kw):
                    return fake_cli, "sid-wm-1", acquire_flags.pop(0)

                ev_q1 = {
                    "post_type": "message", "message_type": "group", "group_id": 50009,
                    "user_id": 10002, "message_id": "3002", "time": base_ts + 5,
                    "sender": {"nickname": "乙"}, "message": "问题1请问怎么配环境",
                }
                ev_q2 = {
                    "post_type": "message", "message_type": "group", "group_id": 50009,
                    "user_id": 10003, "message_id": "3003", "time": base_ts + 8,
                    "sender": {"nickname": "丙"}, "message": "问题2顺便问下部署",
                }
                # Queue ev_q2 while ev_q1 executes
                daemon.coordinator.enqueue_while_busy("g:50009", ev_q2, priority=1, meta={"trigger_kind": "direct"})

                with mock.patch.object(daemon.acp_pool, "acquire_session", side_effect=_fake_acquire):
                    await daemon._execute_single_turn(
                        "g:50009", ev_q1, qq_onebot.extract_message_texts(ev_q1, bot_qq_id="990001")
                    )
                    # Pop ev_q2 and execute Turn 2 on same session
                    popped = daemon.coordinator.pop_coalesced_pending("g:50009", bot_qq_id="990001")
                    self.assertIsNotNone(popped)
                    popped_ev, _ = popped
                    await daemon._execute_single_turn(
                        "g:50009", popped_ev, qq_onebot.extract_message_texts(popped_ev, bot_qq_id="990001")
                    )

                self.assertEqual(len(prompts), 2)
                # Turn 1 must see 背景消息A, MUST NOT see queued future 问题2!
                self.assertIn("背景消息A", prompts[0])
                self.assertNotIn("问题2顺便问下部署", prompts[0])
                # Turn 2 runs in delta mode -> NO NapCat HTTP re-fetch (count stays 1) and NO repeat of 背景消息A!
                self.assertEqual(dummy_napcat.history_calls, 1)
                self.assertNotIn("背景消息A", prompts[1])
                self.assertIn("问题2顺便问下部署", prompts[1])
                self.assertIn("g:50009", daemon._session_history_watermarks)

                # Resetting chat session clears watermark automatically
                with mock.patch.object(daemon.acp_pool, "reset_session", new=mock.AsyncMock(return_value="sid-wm-1")):
                    await daemon.reset_chat_session("g:50009")
                self.assertNotIn("g:50009", daemon._session_history_watermarks)
            finally:
                await daemon.stop()

        asyncio.run(_run())

    def test_core_log_timestamp_and_upstream_error_preserves_history_watermark(self) -> None:
        import io
        import re

        buf = io.StringIO()
        with mock.patch.object(sys, "stderr", buf):
            hakimi_core._log("smoke timestamp check")
        logged = buf.getvalue()
        self.assertRegex(
            logged,
            r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] \[hakimi-core\] smoke timestamp check\n$",
        )

        proj_dir = os.path.join(self.td, "core_upstream_err")
        os.makedirs(os.path.join(proj_dir, "data", "run"), exist_ok=True)
        with open(os.path.join(proj_dir, "bot.env"), "w", encoding="utf-8") as f:
            f.write("CORE_ENGINE=native\nBOT_QQ_ID=990001\nADMIN_QQ_IDS=880001\nUSER_MEMORY_ENABLED=0\n")

        base_ts = int(time.time()) - 50
        store_msgs.upsert_messages(
            [
                {"chat_key": "g:50011", "message_id": "4001", "ts": base_ts + 5, "user_id": "10001", "sender_name": "甲", "text": "第一问"},
                {"chat_key": "g:50011", "message_id": "4002", "ts": base_ts + 10, "user_id": "10002", "sender_name": "乙", "text": "第二问遇到429"},
                {"chat_key": "g:50011", "message_id": "4003", "ts": base_ts + 15, "user_id": "10003", "sender_name": "丙", "text": "第三问重试"},
            ],
            db_path=self.rt_db,
        )

        daemon = hakimi_core.HakimiCoreDaemon(
            project_dir=proj_dir,
            runtime_db_path=self.rt_db,
            mem_db_path=self.mem_db,
            enable_ws=False,
            enable_control_api=False,
        )
        dummy_napcat = _DummyNapCatHTTP([])
        daemon.napcat_http = dummy_napcat  # type: ignore[assignment]
        daemon.actions.napcat = dummy_napcat  # type: ignore[assignment]

        async def _run() -> None:
            try:
                fake_cli = mock.MagicMock()
                replies = [
                    ("Error: 429 Too Many Requests: RESOURCE_EXHAUSTED", {"total_tokens": 5}, ""),
                    ("<reply>第一问收到</reply>", {"total_tokens": 12}, ""),
                    ("HTTP 502 Bad Gateway upstream error", {"total_tokens": 5}, ""),
                    ("<reply>第三问看到了第二问</reply>", {"total_tokens": 18}, ""),
                ]
                prompts_seen = []

                async def _fake_prompt(sid, blocks, **kw):
                    prompts_seen.append(blocks[0]["text"])
                    return replies.pop(0)

                fake_cli.prompt = _fake_prompt
                fresh_flags = [True, True, False, False]

                async def _fake_acquire(ck, **kw):
                    return fake_cli, "sid-err-1", fresh_flags.pop(0)

                ev1 = {
                    "post_type": "message", "message_type": "group", "group_id": 50011,
                    "user_id": 10001, "message_id": "4001", "time": base_ts + 5,
                    "sender": {"nickname": "甲"}, "message": "第一问",
                }
                ev2 = {
                    "post_type": "message", "message_type": "group", "group_id": 50011,
                    "user_id": 10002, "message_id": "4002", "time": base_ts + 10,
                    "sender": {"nickname": "乙"}, "message": "第二问遇到429",
                }
                ev3 = {
                    "post_type": "message", "message_type": "group", "group_id": 50011,
                    "user_id": 10003, "message_id": "4003", "time": base_ts + 15,
                    "sender": {"nickname": "丙"}, "message": "第三问重试",
                }

                with mock.patch.object(daemon.acp_pool, "acquire_session", side_effect=_fake_acquire):
                    # Turn 0 upstream_error -> watermark MUST remain absent
                    await daemon._execute_single_turn(
                        "g:50011", ev1, qq_onebot.extract_message_texts(ev1, bot_qq_id="990001")
                    )
                    self.assertNotIn("g:50011", daemon._session_history_watermarks)

                    # Turn 1 succeeds -> watermark advances to (sid-err-1, base_ts + 5, "4001")
                    await daemon._execute_single_turn(
                        "g:50011", ev1, qq_onebot.extract_message_texts(ev1, bot_qq_id="990001")
                    )
                    wm_after_ok = daemon._session_history_watermarks.get("g:50011")
                    self.assertEqual(wm_after_ok, ("sid-err-1", float(base_ts + 5), "4001"))

                    # Turn 2 hits upstream_error -> watermark MUST NOT advance past 4001
                    await daemon._execute_single_turn(
                        "g:50011", ev2, qq_onebot.extract_message_texts(ev2, bot_qq_id="990001")
                    )
                    self.assertEqual(daemon._session_history_watermarks.get("g:50011"), wm_after_ok)

                    # Turn 3 retry -> delta history MUST include 4002 from the failed turn!
                    await daemon._execute_single_turn(
                        "g:50011", ev3, qq_onebot.extract_message_texts(ev3, bot_qq_id="990001")
                    )
                    self.assertIn("第二问遇到429", prompts_seen[-1])
                    self.assertEqual(
                        daemon._session_history_watermarks.get("g:50011"),
                        ("sid-err-1", float(base_ts + 15), "4003"),
                    )
            finally:
                await daemon.stop()

        asyncio.run(_run())


class TestFix2AndFix3CoreDaemon(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.proj_dir = os.path.join(self._tmp.name, "proj")
        os.makedirs(os.path.join(self.proj_dir, "data", "run"), exist_ok=True)
        os.makedirs(os.path.join(self.proj_dir, "workspace"), exist_ok=True)
        os.makedirs(os.path.join(self.proj_dir, "chat-sandbox"), exist_ok=True)
        self.rt_db = os.path.join(self.proj_dir, "data", "runtime.db")
        self.mem_db = os.path.join(self.proj_dir, "data", "memory.db")
        rdb.init_db(self.rt_db)
        mem_db.init_db(self.mem_db)
        self.env_file = os.path.join(self.proj_dir, "bot.env")
        with open(self.env_file, "w", encoding="utf-8") as f:
            f.write(
                "CORE_ENGINE=native\n"
                "BOT_QQ_ID=990001\n"
                "ADMIN_QQ_IDS=880001\n"
                "USER_MEMORY_ENABLED=0\n"
                "GROUP_WHITELIST_ENABLED=0\n"
            )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_daemon(self, *, enable_control_api: bool = False) -> hakimi_core.HakimiCoreDaemon:
        d = hakimi_core.HakimiCoreDaemon(
            project_dir=self.proj_dir,
            runtime_db_path=self.rt_db,
            mem_db_path=self.mem_db,
            api_port=0,
            enable_ws=False,
            enable_control_api=enable_control_api,
        )
        d.napcat_http = _DummyNapCatHTTP()  # type: ignore[assignment]
        d.actions.napcat = d.napcat_http  # type: ignore[assignment]
        return d

    def test_soft_call_lookup_rounds_ambient_allow_lookup_and_envelope_streaks(self) -> None:
        daemon = self._make_daemon()

        async def _run() -> None:
            try:
                fake_cli = mock.MagicMock()
                fake_cli.process_tainted = False

                # Capture allow_lookup values passed to render_v4_status_header
                header_calls = []

                def _spy_header(**kwargs):
                    header_calls.append(dict(kwargs))
                    flag = "·禁查" if kwargs.get("allow_lookup") is False else ""
                    return f"⟦群·{kwargs.get('mode_label', '')}｜测试({kwargs.get('sender_id', '')}){flag}⟧"

                # 1) soft_call gets max_rounds=2: Round 1 lookup (allow_lookup=True) -> Round 2 reply (allow_lookup=False)
                round_outputs = [
                    ("<lookup>[[QQ:history q=\"测试\"]]</lookup>", {"total_tokens": 20}, ""),
                    ("<reply>查到啦，确实在喊我</reply>", {"total_tokens": 30}, ""),
                ]
                prompts_seen = []

                async def _fake_prompt(sid, blocks, **kw):
                    prompts_seen.append(blocks[0]["text"])
                    return round_outputs.pop(0)

                fake_cli.prompt = _fake_prompt

                async def _fake_acquire(ck, **kw):
                    return fake_cli, "sid-soft-1", True

                ev_soft = {
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 50001,
                    "user_id": 70001,
                    "message_id": "2001",
                    "time": int(time.time()),
                    "sender": {"nickname": "小王"},
                    "message": "小猫刚才说什么了",
                }
                tx_soft = qq_onebot.extract_message_texts(ev_soft, bot_qq_id="990001")

                with mock.patch.object(daemon.acp_pool, "acquire_session", side_effect=_fake_acquire), \
                     mock.patch("prompt_spec.render_v4_status_header", side_effect=_spy_header), \
                     mock.patch(
                         "hakimi.daemons.core._qq_lookup.execute_lookup_bundle",
                         new=mock.AsyncMock(return_value={"text": "<data src=history>刚才聊了咖啡</data>", "images": [], "executed": 1}),
                     ):
                    await daemon._execute_single_turn("g:50001", ev_soft, tx_soft, is_soft_call=True)

                self.assertEqual(len(prompts_seen), 2, "soft_call must allow 1 lookup round + 1 final reply round")
                self.assertEqual([c["allow_lookup"] for c in header_calls], [True, False])
                self.assertIn("·禁查", prompts_seen[1])
                self.assertTrue(
                    any("查到啦" in str(item[2]) for item in daemon.napcat_http.sent if item[0] == "send_group_msg"),
                    daemon.napcat_http.sent,
                )

                # 2) ambient gets max_rounds=1 (allow_lookup=False on Round 1) AND missing_envelope_ambient increments streak!
                header_calls.clear()
                prompts_seen.clear()
                bare_outputs = [
                    ("哈哈我也觉得", {"total_tokens": 10}, ""),
                    ("真的假的啊", {"total_tokens": 10}, ""),
                    ("<reply>这次我带标签了</reply>", {"total_tokens": 12}, ""),
                ]

                async def _fake_prompt_amb(sid, blocks, **kw):
                    prompts_seen.append(blocks[0]["text"])
                    return bare_outputs.pop(0)

                fake_cli.prompt = _fake_prompt_amb

                async def _fake_acquire_same(ck, **kw):
                    return fake_cli, "sid-soft-1", False

                ev_amb = {
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 50001,
                    "user_id": 70002,
                    "message_id": "2002",
                    "time": int(time.time()) + 5,
                    "sender": {"nickname": "路人"},
                    "message": "今天天气真好啊大家觉得呢",
                }
                tx_amb = qq_onebot.extract_message_texts(ev_amb, bot_qq_id="990001")

                with mock.patch.object(daemon.acp_pool, "acquire_session", side_effect=_fake_acquire_same), \
                     mock.patch("prompt_spec.render_v4_status_header", side_effect=_spy_header):
                    # Ambient miss #1 -> streak becomes 1
                    await daemon._execute_single_turn("g:50001", ev_amb, tx_amb, is_ambient=True)
                    self.assertEqual(daemon._envelope_miss_streaks.get("g:50001"), 1)
                    # 12-14: ambient turns may look things up too (AMBIENT_LOOKUP_ENABLED, default on, no hourly cap)
                    self.assertEqual(header_calls[-1]["allow_lookup"], True)

                    # Ambient miss #2 -> streak becomes 2
                    ev_amb["message_id"] = "2003"
                    ev_amb["time"] += 5
                    await daemon._execute_single_turn("g:50001", ev_amb, tx_amb, is_ambient=True)
                    self.assertEqual(daemon._envelope_miss_streaks.get("g:50001"), 2)

                    # Turn #3 with streak >= 2 -> reminder injected! Model uses <reply> -> streak resets to 0!
                    ev_amb["message_id"] = "2004"
                    ev_amb["time"] += 5
                    await daemon._execute_single_turn("g:50001", ev_amb, tx_amb, is_ambient=True)
                    self.assertIn("[格式提醒：", prompts_seen[-1])
                    self.assertEqual(daemon._envelope_miss_streaks.get("g:50001"), 0)

                # 3) Downgrade tool_call_aborted for non-privileged chat: reset_session vs mark_tainted_and_recycle
                reset_mock = mock.AsyncMock(return_value="sid-soft-1")
                recycle_mock = mock.AsyncMock()
                fake_cli.prompt = mock.AsyncMock(
                    return_value=_PromptResultWithTaint("", None, "tool_call_aborted", process_tainted=False)
                )
                with mock.patch.object(daemon.acp_pool, "acquire_session", side_effect=_fake_acquire_same), \
                     mock.patch.object(daemon.acp_pool, "reset_session", new=reset_mock), \
                     mock.patch.object(daemon.acp_pool, "mark_tainted_and_recycle", new=recycle_mock):
                    await daemon._execute_single_turn("g:50001", ev_amb, tx_amb, is_ambient=False)
                reset_mock.assert_awaited_once_with("g:50001")
                recycle_mock.assert_not_awaited()
                self.assertNotIn("g:50001", daemon._session_history_watermarks)

                # When process_tainted=True -> MUST call mark_tainted_and_recycle!
                reset_mock.reset_mock()
                recycle_mock.reset_mock()
                fake_cli.prompt = mock.AsyncMock(
                    return_value=_PromptResultWithTaint("", None, "tool_call_aborted", process_tainted=True)
                )
                with mock.patch.object(daemon.acp_pool, "acquire_session", side_effect=_fake_acquire_same), \
                     mock.patch.object(daemon.acp_pool, "reset_session", new=reset_mock), \
                     mock.patch.object(daemon.acp_pool, "mark_tainted_and_recycle", new=recycle_mock):
                    await daemon._execute_single_turn("g:50001", ev_amb, tx_amb, is_ambient=False)
                recycle_mock.assert_awaited_once_with("g:50001")
                reset_mock.assert_not_awaited()
            finally:
                await daemon.stop()

        asyncio.run(_run())

    def test_bot_env_mtime_cache_avoids_repeated_disk_reads(self) -> None:
        daemon = self._make_daemon()
        try:
            real_parse = hakimi_core._env.parse_file
            with mock.patch("hakimi.daemons.core._env.parse_file", wraps=real_parse) as spy_parse:
                # 1st call populates cache under this mock ref
                e1 = daemon._get_env()
                self.assertEqual(e1.get("BOT_QQ_ID"), "990001")
                self.assertEqual(spy_parse.call_count, 1)

                # 20 hot-path calls with unchanged bot.env mtime/size -> 0 extra parses!
                for _ in range(20):
                    e_hit = daemon._get_env()
                    self.assertEqual(e_hit.get("ADMIN_QQ_IDS"), "880001")
                self.assertEqual(spy_parse.call_count, 1)

                # Modify bot.env (size + mtime change) -> cache invalidates and re-reads once
                with open(self.env_file, "a", encoding="utf-8") as f:
                    f.write("EXTRA_FLAG=42\n")
                st = os.stat(self.env_file)
                os.utime(self.env_file, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
                e2 = daemon._get_env()
                self.assertEqual(e2.get("EXTRA_FLAG"), "42")
                self.assertEqual(spy_parse.call_count, 2)

                # Subsequent call hits new cache
                e3 = daemon._get_env()
                self.assertEqual(e3.get("EXTRA_FLAG"), "42")
                self.assertEqual(spy_parse.call_count, 2)
        finally:
            asyncio.run(daemon.stop())

    def test_admin_dm_approval_bypasses_saturated_general_event_sem(self) -> None:
        async def _run() -> None:
            release_groups = asyncio.Event()
            groups_entered = 0
            all_32_saturated = asyncio.Event()
            approval_resolved = asyncio.Event()
            perm_fut = asyncio.get_running_loop().create_future()

            async def _on_event(ev):
                nonlocal groups_entered
                ck, is_group, _gid, uid = qq_onebot.chat_key_from_event(ev)
                if is_group:
                    groups_entered += 1
                    if groups_entered >= 32:
                        all_32_saturated.set()
                    await release_groups.wait()
                else:
                    # Admin DM approval arrives while all 32 general slots are held!
                    if not perm_fut.done():
                        perm_fut.set_result("allow")
                    approval_resolved.set()

            ws = qq_onebot.NapCatWSClient(
                on_event=_on_event,
                bot_qq_id="990001",
                is_admin_sender=lambda u: u == "880001",
                max_concurrent_events=32,
                max_admin_concurrent_events=8,
            )
            try:
                # Saturate all 32 general semaphore slots with 32 distinct busy group lanes
                for i in range(32):
                    ws._dispatch_event({
                        "post_type": "message",
                        "message_type": "group",
                        "group_id": 60000 + i,
                        "user_id": 70000 + i,
                        "message_id": f"sat_{i}",
                        "message": "群里刷屏消息",
                    })
                await asyncio.wait_for(all_32_saturated.wait(), timeout=2.0)
                self.assertTrue(ws._get_event_sem().locked())

                # Dispatch Admin DM approval -> MUST bypass saturated _event_sem(32) via _admin_event_sem(8)!
                ws._dispatch_event({
                    "post_type": "message",
                    "message_type": "private",
                    "user_id": 880001,
                    "message_id": "adm_allow_1",
                    "message": "allow",
                })
                await asyncio.wait_for(approval_resolved.wait(), timeout=1.0)
                self.assertEqual(perm_fut.result(), "allow")
            finally:
                release_groups.set()
                await ws.stop()

        asyncio.run(_run())

    def test_isolated_archive_executor_and_control_api_concurrency_guard(self) -> None:
        daemon = self._make_daemon(enable_control_api=True)

        async def _run() -> None:
            # 1) Non-dispatched ignored chatter archives on isolated hakimi-archive thread pool
            used_threads = []
            orig_upsert = store_msgs.upsert_messages

            def _spy_upsert(*args, **kwargs):
                used_threads.append(threading.current_thread().name)
                return orig_upsert(*args, **kwargs)

            with mock.patch("hakimi.daemons.core._store_msgs.upsert_messages", side_effect=_spy_upsert):
                await daemon.handle_onebot_event({
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 50001,
                    "user_id": 70099,
                    "message_id": "chatter_1",
                    "time": int(time.time()),
                    "sender": {"nickname": "水友"},
                    "message": "hi",  # ignored/dropped chatter
                })
                await daemon._flush_chat_archives("g:50001", timeout=2.0)

            self.assertTrue(any(t.startswith("hakimi-archive") for t in used_threads), used_threads)

            # 2) Control API :9820 concurrency semaphore returns 503 when all slots occupied
            port = daemon.start_control_api()
            try:
                # Hold all 16 semaphore slots directly to simulate 16 concurrent in-flight API calls
                acquired = []
                for _ in range(hakimi_core.MAX_CONTROL_API_CONCURRENT):
                    self.assertTrue(daemon._api_sem.acquire(blocking=False))
                    acquired.append(True)

                def _req_status():
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/core/status",
                        headers={"Authorization": f"Bearer {daemon.api_token}"},
                    )
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    try:
                        with opener.open(req, timeout=3.0) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as exc:
                        return exc.code, json.loads(exc.read().decode("utf-8"))

                code503, body503 = await asyncio.to_thread(_req_status)
                self.assertEqual(code503, 503)
                self.assertEqual(body503.get("error"), "too_many_concurrent_requests")

                # Release slots -> requests succeed with 200 again
                for _ in acquired:
                    daemon._api_sem.release()
                code200, body200 = await asyncio.to_thread(_req_status)
                self.assertEqual(code200, 200)
                self.assertTrue(body200.get("ok"))
            finally:
                daemon.stop_control_api()
                await daemon.stop()

        asyncio.run(_run())


class TestFix4OneBotWSPriorityAndRSV(unittest.TestCase):
    def test_ws_priority_queue_evicts_low_chatter_before_high_priority(self) -> None:
        async def _run() -> None:
            ws = qq_onebot.NapCatWSClient(
                on_event=mock.AsyncMock(),
                bot_qq_id="990001",
                is_admin_sender=lambda u: u == "880001",
                max_lane_queue=4,
            )
            q: asyncio.Queue = asyncio.Queue(maxsize=4)
            ev_at = {
                "post_type": "message",
                "message_type": "group",
                "group_id": 50001,
                "user_id": 70001,
                "message_id": "hi_at",
                "message": [{"type": "at", "data": {"qq": "990001"}}, {"type": "text", "data": {"text": " 帮我看看"}}],
            }
            ev_low1 = {
                "post_type": "message",
                "message_type": "group",
                "group_id": 50001,
                "user_id": 70002,
                "message_id": "low_1",
                "message": "哈哈哈哈哈",
            }
            ev_stop = {
                "post_type": "message",
                "message_type": "group",
                "group_id": 50001,
                "user_id": 880001,
                "message_id": "hi_stop",
                "message": "/stop",
            }
            ev_low2 = {
                "post_type": "message",
                "message_type": "group",
                "group_id": 50001,
                "user_id": 70003,
                "message_id": "low_2",
                "message": "灌水中",
            }
            for ev in (ev_at, ev_low1, ev_stop, ev_low2):
                q.put_nowait(ev)

            # Queue is full with [hi_at, low_1, hi_stop, low_2]. New @bot arrives -> MUST evict low_1 (NOT hi_at)!
            ev_new_at = {
                "post_type": "message",
                "message_type": "group",
                "group_id": 50001,
                "user_id": 70004,
                "message_id": "hi_at_2",
                "message": [{"type": "at", "data": {"qq": "990001"}}, {"type": "text", "data": {"text": " 紧急"}}],
            }
            ws._enqueue_with_priority_eviction(q, ev_new_at)
            ids_after_1 = []
            while not q.empty():
                ids_after_1.append(q.get_nowait()["message_id"])
            self.assertEqual(ids_after_1, ["hi_at", "hi_stop", "low_2", "hi_at_2"])

            # Fill queue with ONLY high-priority items (DM / @bot / /stop) -> new high-priority evicts oldest
            ev_dm1 = {"post_type": "message", "message_type": "private", "user_id": 880001, "message_id": "dm_1", "message": "allow"}
            ev_dm2 = {"post_type": "message", "message_type": "private", "user_id": 880001, "message_id": "dm_2", "message": "hi"}
            for ev in (ev_dm1, ev_at, ev_stop, ev_new_at):
                q.put_nowait(ev)
            ws._enqueue_with_priority_eviction(q, ev_dm2)
            ids_after_2 = []
            while not q.empty():
                ids_after_2.append(q.get_nowait()["message_id"])
            self.assertEqual(ids_after_2, ["hi_at", "hi_stop", "hi_at_2", "dm_2"])

        asyncio.run(_run())

    def test_read_ws_frame_rejects_nonzero_rsv_bits(self) -> None:
        async def _run() -> None:
            for rsv_mask in (0x40, 0x20, 0x10, 0x70):
                reader = asyncio.StreamReader()
                # FIN=1 | RSV!=0 | opcode=0x1 (text), unmasked len=2, payload=b"hi"
                frame = bytes([0x80 | rsv_mask | 0x01, 0x02]) + b"hi"
                reader.feed_data(frame)
                reader.feed_eof()
                with self.assertRaises(ValueError) as ctx:
                    await qq_onebot._read_ws_frame(reader, timeout=1.0)
                self.assertIn("ws_protocol_error:nonzero_rsv", str(ctx.exception))

            # Valid RSV=0 frame succeeds cleanly
            reader_ok = asyncio.StreamReader()
            reader_ok.feed_data(qq_onebot._encode_ws_frame(0x1, b"hello", mask=False))
            reader_ok.feed_eof()
            fin, op, data = await qq_onebot._read_ws_frame(reader_ok, timeout=1.0)
            self.assertTrue(fin)
            self.assertEqual(op, 0x1)
            self.assertEqual(data, b"hello")

        asyncio.run(_run())

    def test_ws_reconnect_backoff_uses_jitter(self) -> None:
        async def _run() -> None:
            ws = qq_onebot.NapCatWSClient(on_event=mock.AsyncMock())
            seen_timeouts = []

            async def _fail_connect():
                raise ConnectionError("refused")

            real_wait_for = asyncio.wait_for

            async def _spy_wait_for(awaitable, timeout=None):
                seen_timeouts.append(timeout)
                if len(seen_timeouts) >= 2:
                    ws._get_stop_ev().set()
                try:
                    return await real_wait_for(awaitable, timeout=0.01)
                except asyncio.TimeoutError:
                    raise

            with mock.patch.object(ws, "_connect_once", side_effect=_fail_connect), \
                 mock.patch("hakimi.qq.onebot.random.uniform", side_effect=[0.85, 1.15]), \
                 mock.patch("hakimi.qq.onebot.asyncio.wait_for", side_effect=_spy_wait_for):
                await ws.run_forever()

            self.assertGreaterEqual(len(seen_timeouts), 2)
            self.assertAlmostEqual(seen_timeouts[0], 0.85, places=3)
            self.assertAlmostEqual(seen_timeouts[1], 2.30, places=3)

        asyncio.run(_run())


class TestFix5NativeSupervisorAndLifecycleLock(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.proj_dir = os.path.join(self._tmp.name, "proj")
        os.makedirs(os.path.join(self.proj_dir, "data", "run"), exist_ok=True)
        with open(os.path.join(self.proj_dir, "bot.env"), "w", encoding="utf-8") as f:
            f.write("CORE_ENGINE=native\nBOT_QQ_ID=990001\nNAPCAT_TOKEN=test_tok\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_supervisor_restarts_crashed_child_only_and_stops_cleanly(self) -> None:
        marker_file = os.path.join(self.proj_dir, "data", "crash_count.txt")
        # Simulated worker: crashes once on boot #1 (exit code 7), stays alive on boot #2 until SIGTERM
        crash_once_script = os.path.join(self.proj_dir, "sim_worker.py")
        with open(crash_once_script, "w", encoding="utf-8") as f:
            f.write(
                textwrap.dedent(
                    f"""\
                    import os, signal, sys, time
                    marker = {marker_file!r}
                    cnt = 0
                    if os.path.exists(marker):
                        cnt = int(open(marker).read().strip() or "0")
                    cnt += 1
                    with open(marker, "w") as fh:
                        fh.write(str(cnt))
                    if cnt == 1:
                        sys.exit(7)
                    stop = False
                    def _sig(s, _f):
                        global stop
                        stop = True
                    signal.signal(signal.SIGTERM, _sig)
                    signal.signal(signal.SIGINT, _sig)
                    while not stop:
                        time.sleep(0.05)
                    sys.exit(0)
                    """
                )
            )

        # Simulated core: stays alive cleanly until SIGTERM
        steady_script = os.path.join(self.proj_dir, "sim_core.py")
        with open(steady_script, "w", encoding="utf-8") as f:
            f.write(
                textwrap.dedent(
                    """\
                    import signal, sys, time
                    stop = False
                    def _sig(s, _f):
                        global stop
                        stop = True
                    signal.signal(signal.SIGTERM, _sig)
                    signal.signal(signal.SIGINT, _sig)
                    while not stop:
                        time.sleep(0.05)
                    sys.exit(0)
                    """
                )
            )

        p = hakimi_runner.native_paths(self.proj_dir)
        stop_ev = threading.Event()
        rc_box = []

        def _run_sup():
            rc_box.append(
                hakimi_runner.supervise_native_bot(
                    self.proj_dir,
                    foreground=False,
                    poll_interval=0.05,
                    grace_timeout=3.0,
                    backoff_schedule=(0.1, 0.2, 0.4),
                    worker_cmd=[sys.executable, crash_once_script],
                    core_cmd=[sys.executable, steady_script],
                    stop_event=stop_ev,
                )
            )

        t = threading.Thread(target=_run_sup, daemon=True)
        t.start()
        try:
            # Wait for initial core PID & supervisor PID
            initial_core_pid = 0
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                sup_pid, _ = hakimi_runner._read_pid_file(p["pid_supervisor"])
                core_pid, _ = hakimi_runner._read_pid_file(p["pid_core"])
                if sup_pid > 0 and core_pid > 0:
                    initial_core_pid = core_pid
                    break
                time.sleep(0.05)
            self.assertGreater(initial_core_pid, 0)

            # Wait for crashed worker to restart (boot #2) while core keeps the EXACT same PID!
            restarted_worker_pid = 0
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if os.path.exists(marker_file):
                    with open(marker_file, "r", encoding="utf-8") as mf:
                        mval = int(mf.read().strip() or "0")
                    if mval >= 2:
                        wpid, _ = hakimi_runner._read_pid_file(p["pid_worker"])
                        if wpid > 0:
                            restarted_worker_pid = wpid
                            break
                time.sleep(0.05)
            self.assertGreater(restarted_worker_pid, 0)

            core_pid_after, _ = hakimi_runner._read_pid_file(p["pid_core"])
            self.assertEqual(core_pid_after, initial_core_pid, "Healthy core sibling must NOT be restarted when worker crashes")
            self.assertTrue(os.path.isfile(p["supervisor_log"]))
            with open(p["supervisor_log"], "r", encoding="utf-8") as lf:
                sup_log = lf.read()
            self.assertIn("code=7", sup_log)
            self.assertIn("restarted", sup_log)

            # Trigger clean shutdown
            stop_ev.set()
            t.join(timeout=6.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(rc_box, [0])

            # All PID files cleaned up and children stopped
            self.assertFalse(os.path.exists(p["pid_supervisor"]))
            self.assertFalse(os.path.exists(p["pid_core"]))
            self.assertFalse(os.path.exists(p["pid_worker"]))
        finally:
            stop_ev.set()
            t.join(timeout=5.0)

    def test_supervisor_subprocess_sigterm_graceful_stop(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX SIGTERM test")
        # Run actual `python3 -m hakimi.daemons.runner` supervisor in a subprocess using tiny dummy children
        helper_runner = os.path.join(self.proj_dir, "run_sup_subproc.py")
        steady = os.path.join(self.proj_dir, "steady_child.py")
        with open(steady, "w", encoding="utf-8") as f:
            f.write(
                "import signal, sys, time\n"
                "stop = False\n"
                "signal.signal(signal.SIGTERM, lambda *a: globals().__setitem__('stop', True))\n"
                "while not stop: time.sleep(0.05)\n"
                "sys.exit(0)\n"
            )
        with open(helper_runner, "w", encoding="utf-8") as f:
            f.write(
                f"import sys\n"
                f"sys.path.insert(0, {_ROOT!r})\n"
                f"from hakimi.daemons import runner\n"
                f"raise SystemExit(runner.supervise_native_bot(\n"
                f"    {self.proj_dir!r}, poll_interval=0.05, grace_timeout=3.0,\n"
                f"    worker_cmd=[sys.executable, {steady!r}],\n"
                f"    core_cmd=[sys.executable, {steady!r}],\n"
                f"))\n"
            )
        p = hakimi_runner.native_paths(self.proj_dir)
        sup_proc = subprocess.Popen([sys.executable, helper_runner], cwd=_ROOT)
        try:
            # Wait for all 3 PID files
            deadline = time.monotonic() + 5.0
            child_pids = []
            while time.monotonic() < deadline:
                sp, _ = hakimi_runner._read_pid_file(p["pid_supervisor"])
                cp, _ = hakimi_runner._read_pid_file(p["pid_core"])
                wp, _ = hakimi_runner._read_pid_file(p["pid_worker"])
                if sp == sup_proc.pid and cp > 0 and wp > 0:
                    child_pids = [cp, wp]
                    break
                time.sleep(0.05)
            self.assertEqual(len(child_pids), 2)

            # Send real SIGTERM to supervisor -> graceful stop + PID file cleanup
            sup_proc.send_signal(signal.SIGTERM)
            rc = sup_proc.wait(timeout=6.0)
            self.assertEqual(rc, 0)
            self.assertFalse(os.path.exists(p["pid_supervisor"]))
            self.assertFalse(os.path.exists(p["pid_core"]))
            self.assertFalse(os.path.exists(p["pid_worker"]))
        finally:
            if sup_proc.poll() is None:
                sup_proc.kill()
                sup_proc.wait(timeout=3.0)

    def test_bot_runner_cmd_start_and_start_bg_acquire_lifecycle_lock_in_native_mode(self) -> None:
        p = bot_runner._paths(self.proj_dir)
        os.makedirs(p["run_dir"], exist_ok=True)
        real_file_lock = file_lock.file_lock
        # Hold lifecycle_lock externally -> BOTH cmd_start and cmd_start_bg in native mode must time out!
        with real_file_lock(p["lifecycle_lock"], exclusive=True, timeout=2.0):
            # Shorten timeout inside patch so test runs in <0.2s without recursing
            def _fast_lock(path, *, exclusive=True, timeout=15.0):
                return real_file_lock(path, exclusive=exclusive, timeout=0.05)

            with mock.patch("bot_runner.file_lock.file_lock", side_effect=_fast_lock) as lock_calls:
                rc_fg = bot_runner.cmd_start(self.proj_dir)
                rc_bg = bot_runner.cmd_start_bg(self.proj_dir)
            self.assertEqual(rc_fg, 1)
            self.assertEqual(rc_bg, 1)
            locked_paths = [c.args[0] for c in lock_calls.call_args_list]
            self.assertEqual(locked_paths, [p["lifecycle_lock"], p["lifecycle_lock"]])

    def test_pid_matches_role_sequence_markers_and_start_background_delegation(self) -> None:
        # 1. _pid_matches_role accepts both str and Sequence[str], enforces bot_runner start-only & project-dir safety
        other_dir = os.path.join(self._tmp.name, "other_proj")
        if os.name != "nt":
            with mock.patch("hakimi.daemons.runner._locks.is_pid_alive", return_value=True):
                with mock.patch(
                    "hakimi.daemons.runner.subprocess.check_output",
                    return_value=f"python3 -m hakimi.daemons.runner supervise --project-dir {self.proj_dir} --foreground\n".encode(),
                ):
                    self.assertTrue(
                        hakimi_runner._pid_matches_role(
                            12345, hakimi_runner._SUPERVISOR_ROLE_MARKERS, project_dir=self.proj_dir
                        )
                    )
                    self.assertFalse(
                        hakimi_runner._pid_matches_role(
                            12345, hakimi_runner._SUPERVISOR_ROLE_MARKERS, project_dir=other_dir
                        )
                    )

                with mock.patch(
                    "hakimi.daemons.runner.subprocess.check_output",
                    return_value=b"python3 bot_runner.py start\n",
                ):
                    self.assertTrue(
                        hakimi_runner._pid_matches_role(
                            12345, hakimi_runner._SUPERVISOR_ROLE_MARKERS, project_dir=self.proj_dir
                        )
                    )

                for non_start_cmd in (
                    b"python3 bot_runner.py stop\n",
                    b"python3 bot_runner.py status\n",
                    b"python3 bot_runner.py webui start\n",
                    b"/usr/bin/sleep 60\n",
                ):
                    with mock.patch(
                        "hakimi.daemons.runner.subprocess.check_output", return_value=non_start_cmd
                    ):
                        self.assertFalse(
                            hakimi_runner._pid_matches_role(
                                12345, hakimi_runner._SUPERVISOR_ROLE_MARKERS, project_dir=self.proj_dir
                            ),
                            f"unexpected match for {non_start_cmd!r}",
                        )

        # 2. cmd_start with --background / -b / --bg and CLI `start --background` delegate to cmd_start_bg
        with mock.patch.object(bot_runner, "cmd_start_bg", return_value=0) as m_bg, \
             mock.patch.dict(os.environ, {}, clear=False):
            self.assertEqual(bot_runner.cmd_start(self.proj_dir, extra_args=["--background"]), 0)
            self.assertEqual(bot_runner.cmd_start(self.proj_dir, extra_args=["-b"]), 0)
            self.assertEqual(bot_runner.cmd_start(self.proj_dir, extra_args=["--bg"]), 0)
            self.assertEqual(bot_runner.main(["--project-dir", self.proj_dir, "start", "--background"]), 0)
            self.assertEqual(m_bg.call_count, 4)

    def test_foreground_cmd_start_spawns_runner_supervise_and_stop_native_bot_stops_it(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX process cmdline and signal stop test")
        with open(os.path.join(self.proj_dir, "bot.env"), "w", encoding="utf-8") as f:
            f.write(
                "CORE_ENGINE=native\n"
                "BOT_QQ_ID=990001\n"
                "ADMIN_QQ_IDS=880001\n"
                "NAPCAT_TOKEN=test_tok\n"
            )

        p = hakimi_runner.native_paths(self.proj_dir)
        captured_cmd = []

        # Intercept Popen in bot_runner so it spawns a lightweight process whose cmdline STILL has
        # `-m hakimi.daemons.runner supervise --project-dir <proj> --foreground` via a tiny sitecustomize or
        # python -c wait? Even better: launch a real Python subprocess with fake argv[0] or intercept runner.supervise_native_bot!
        # Let's verify the EXACT command passed to subprocess.Popen AND test a real subprocess with hakimi.daemons.runner in cmdline!
        real_popen = subprocess.Popen
        stub_sleep_code = (
            "import os, signal, sys, time\n"
            "stop = False\n"
            "signal.signal(signal.SIGTERM, lambda *a: globals().__setitem__('stop', True))\n"
            "signal.signal(signal.SIGINT, lambda *a: globals().__setitem__('stop', True))\n"
            "sf = sys.argv[1]\n"
            "while not stop and not os.path.isfile(sf):\n"
            "    time.sleep(0.05)\n"
            "sys.exit(0)\n"
        )

        def _fake_popen(cmd, **kwargs):
            cmd_list = list(cmd) if isinstance(cmd, (list, tuple)) else [cmd]
            if "hakimi.daemons.runner" not in " ".join(str(x) for x in cmd_list):
                return real_popen(cmd, **kwargs)
            captured_cmd.append(cmd_list)
            # Embed the supervisor cmd markers in trailing args so `ps` sees hakimi.daemons.runner & --project-dir
            return real_popen(
                [sys.executable, "-c", stub_sleep_code, p["stop_supervisor"]] + list(cmd_list[1:]),
                cwd=kwargs.get("cwd"),
                env=kwargs.get("env"),
            )

        rc_box = []

        def _run_fg():
            with mock.patch("bot_runner.subprocess.Popen", side_effect=_fake_popen):
                rc_box.append(bot_runner.cmd_start(self.proj_dir))

        t = threading.Thread(target=_run_fg, daemon=True)
        t.start()
        try:
            # Wait until supervisor PID file exists and native_status reports running=True
            deadline = time.monotonic() + 5.0
            sup_pid = 0
            while time.monotonic() < deadline:
                st = hakimi_runner.native_status(self.proj_dir)
                if st["supervisor"]["running"] and st["supervisor"]["pid"]:
                    sup_pid = int(st["supervisor"]["pid"])
                    break
                time.sleep(0.05)

            self.assertGreater(sup_pid, 0, "native_status must detect foreground supervisor")
            self.assertEqual(len(captured_cmd), 1)
            self.assertIn("hakimi.daemons.runner", captured_cmd[0])
            self.assertIn("supervise", captured_cmd[0])
            self.assertIn("--foreground", captured_cmd[0])
            self.assertIn(os.path.abspath(self.proj_dir), captured_cmd[0])

            # lifecycle_lock MUST already be released while cmd_start blocks, so cmd_stop / stop_native_bot works!
            stop_rc = bot_runner.cmd_stop(self.proj_dir)
            self.assertEqual(stop_rc, 0)

            t.join(timeout=6.0)
            self.assertFalse(t.is_alive(), "foreground cmd_start should exit cleanly after cmd_stop")
            self.assertEqual(rc_box, [0])
            self.assertFalse(hakimi_runner.native_status(self.proj_dir)["supervisor"]["running"])
            self.assertFalse(os.path.exists(p["pid_supervisor"]))
        finally:
            if t.is_alive():
                hakimi_runner.stop_native_bot(self.proj_dir, timeout=3.0)
                t.join(timeout=5.0)


class TestNativeVisionAndQueueAntiLoss(unittest.TestCase):
    """End-to-end regression suite for quoted/split/forward vision, 3-tier fallback & same-sender busy merge."""

    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.rt_db = os.path.join(self.td.name, "runtime.db")
        self.mem_db = os.path.join(self.td.name, "memory.db")
        rdb.init_db(self.rt_db)
        mem_db.init_db(self.mem_db)

    def tearDown(self) -> None:
        self.td.cleanup()

    @staticmethod
    async def _stub_norm(raw: bytes):
        import base64 as _b64
        return {"ok": True, "mime": "image/jpeg", "b64": _b64.b64encode(raw).decode("ascii")}

    def test_quoted_image_and_bare_at_quote_never_lost_or_mislabeled(self) -> None:
        base_ts = int(time.time()) - 30
        img_url = "https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=q1"
        store_msgs.upsert_messages(
            [{
                "chat_key": "g:83001",
                "message_id": "193411",
                "ts": base_ts,
                "user_id": "30001",
                "sender_name": "V",
                "is_bot": 0,
                "text": "[图片]",
                "has_image": 1,
                "image_urls": [img_url],
                "source": "live",
            }],
            db_path=self.rt_db,
        )

        # Bare-@ reply quoting an image message: MUST NOT become is_bare_at/[只@了你]
        ev = {
            "post_type": "message",
            "message_type": "group",
            "group_id": 83001,
            "user_id": 26901,
            "message_id": "40109",
            "time": base_ts + 7,
            "sender": {"nickname": "呼噜噜"},
            "message": [
                {"type": "reply", "data": {"id": "193411"}},
                {"type": "at", "data": {"qq": "990001"}},
            ],
        }
        tx = qq_onebot.extract_message_texts(ev, bot_qq_id="990001")
        self.assertFalse(tx["is_bare_at"])

        napcat = _DummyNapCatHTTP()
        with mock.patch("hakimi.infra.http.download_public_bytes", return_value=(b"PNG_Q1", "image/png", "")):
            prep = asyncio.run(
                qq_prompt.build_turn_prompt(
                    event=ev,
                    texts=tx,
                    chat_key="g:83001",
                    is_group=True,
                    group_id="83001",
                    user_id="26901",
                    bot_qq_id="990001",
                    napcat=napcat,
                    is_first_turn=False,
                    session_is_fresh=False,
                    since_ts=float(base_ts),
                    since_msg_id="193411",
                    cutoff_ts=float(base_ts + 7),
                    env={"BOT_QQ_ID": "990001", "USER_MEMORY_ENABLED": "0"},
                    runtime_db_path=self.rt_db,
                    mem_db_path=self.mem_db,
                    normalize_image_fn=self._stub_norm,
                )
            )
        # 0 NapCat history calls on delta turn + quoted image attached + quote header present
        self.assertEqual(napcat.history_calls, 0)
        self.assertEqual(len(prep.blocks), 2)
        self.assertEqual(prep.blocks[1]["type"], "image")
        chat_txt = prep.blocks[0]["text"]
        self.assertNotIn("[只@了你]", chat_txt)
        self.assertIn("引用 V(#193411)", chat_txt)
        self.assertIn("[引用了上述消息并@了你]", chat_txt)
        self.assertIn("⟦图1⟧=", chat_txt)
        self.assertIn("193411", prep.attached_image_mids)

    def test_expired_rkey_refreshes_via_get_msg_and_get_image_while_blocking_cross_group(self) -> None:
        base_ts = int(time.time()) - 3600
        old_url = "https://multimedia.nt.qq.com.cn/download?rkey=expired"
        store_msgs.upsert_messages(
            [{
                "chat_key": "g:83002",
                "message_id": "55001",
                "ts": base_ts,
                "user_id": "30002",
                "sender_name": "老群友",
                "is_bot": 0,
                "text": "[图片]",
                "has_image": 1,
                "image_urls": [old_url],
                "source": "live",
            }],
            db_path=self.rt_db,
        )

        napcat = _DummyNapCatHTTP()
        import base64 as _b64

        # Cross-group forged get_msg MUST be rejected
        napcat.get_msg = lambda mid: {  # type: ignore[attr-defined]
            "group_id": 99999 if str(mid) == "77777" else 83002,
            "user_id": 30002,
            "sender": {"nickname": "老群友"},
            "message": [{"type": "image", "data": {"url": old_url, "file": "SAFE_FILE_TOK.jpg"}}],
        }
        napcat.call_api = lambda action, params, timeout=6.0: (  # type: ignore[attr-defined]
            {"status": "ok", "retcode": 0, "data": {"base64": _b64.b64encode(b"RECOVERED_IMG").decode("ascii")}}
            if action == "get_image" and params.get("file") == "SAFE_FILE_TOK.jpg"
            else {"status": "failed", "retcode": -1}
        )

        ev_ok = {
            "post_type": "message", "message_type": "group", "group_id": 83002,
            "user_id": 26901, "message_id": "55009", "time": base_ts + 3600,
            "message": [
                {"type": "reply", "data": {"id": "55001"}},
                {"type": "at", "data": {"qq": "990001"}},
                {"type": "text", "data": {"text": " 这是啥"}},
            ],
        }
        ev_cross = dict(ev_ok, message=[
            {"type": "reply", "data": {"id": "77777"}},
            {"type": "at", "data": {"qq": "990001"}},
            {"type": "text", "data": {"text": " 偷看别群"}},
        ])
        with mock.patch("hakimi.infra.http.download_public_bytes", return_value=(None, "", "http_403")):
            prep_ok = asyncio.run(
                qq_prompt.build_turn_prompt(
                    event=ev_ok,
                    texts=qq_onebot.extract_message_texts(ev_ok, bot_qq_id="990001"),
                    chat_key="g:83002",
                    is_group=True,
                    group_id="83002",
                    user_id="26901",
                    bot_qq_id="990001",
                    napcat=napcat,
                    is_first_turn=False,
                    session_is_fresh=False,
                    since_ts=float(base_ts),
                    cutoff_ts=float(base_ts + 3600),
                    env={"BOT_QQ_ID": "990001", "USER_MEMORY_ENABLED": "0"},
                    runtime_db_path=self.rt_db,
                    mem_db_path=self.mem_db,
                    normalize_image_fn=self._stub_norm,
                )
            )
            prep_cross = asyncio.run(
                qq_prompt.build_turn_prompt(
                    event=ev_cross,
                    texts=qq_onebot.extract_message_texts(ev_cross, bot_qq_id="990001"),
                    chat_key="g:83002",
                    is_group=True,
                    group_id="83002",
                    user_id="26901",
                    bot_qq_id="990001",
                    napcat=napcat,
                    is_first_turn=False,
                    session_is_fresh=False,
                    since_ts=float(base_ts),
                    cutoff_ts=float(base_ts + 3600),
                    env={"BOT_QQ_ID": "990001", "USER_MEMORY_ENABLED": "0"},
                    runtime_db_path=self.rt_db,
                    mem_db_path=self.mem_db,
                    normalize_image_fn=self._stub_norm,
                )
            )
        self.assertEqual(len(prep_ok.blocks), 2)
        self.assertEqual(prep_ok.downloaded_images, [b"RECOVERED_IMG"])
        self.assertEqual(len(prep_cross.blocks), 1)

    def test_split_context_image_survives_long_queue_wait_and_mface_non_starvation(self) -> None:
        # Simulate turn waiting 95s in queue (wall clock = now, event["time"] = now - 95, image at now - 98 -> 3s gap!)
        ev_ts = int(time.time()) - 95
        shot_url = "https://multimedia.nt.qq.com.cn/download?fileid=screenshot1"
        mface_url = "https://multimedia.nt.qq.com.cn/download?fileid=mface_cry"
        store_msgs.upsert_messages(
            [{
                "chat_key": "g:83003",
                "message_id": "66001",
                "ts": ev_ts - 3,
                "user_id": "40001",
                "sender_name": "小浪",
                "is_bot": 0,
                "text": "[图片]",
                "has_image": 1,
                "image_urls": [shot_url],
                "source": "live",
            }],
            db_path=self.rt_db,
        )
        ev = {
            "post_type": "message",
            "message_type": "group",
            "group_id": 83003,
            "user_id": 40001,
            "message_id": "66002",
            "time": ev_ts,
            "sender": {"nickname": "小浪"},
            "message": [
                {"type": "at", "data": {"qq": "990001"}},
                {"type": "mface", "data": {"url": mface_url, "summary": "[哭哭]"}},
                {"type": "text", "data": {"text": " 救命翻译一下"}},
            ],
        }
        tx = qq_onebot.extract_message_texts(ev, bot_qq_id="990001")

        def _fake_dl(u, **kw):
            return (b"REAL_SHOT" if u == shot_url else b"MFACE_STICKER"), "image/png", ""

        # Even with max_images_per_turn=1, primary screenshot MUST beat reaction mface!
        with mock.patch("hakimi.infra.http.download_public_bytes", side_effect=_fake_dl), \
             mock.patch("hakimi.infra.plugins.builtin_settings_snapshot", return_value={"multimodal_vision": {"max_images_per_turn": 1}}):
            prep = asyncio.run(
                qq_prompt.build_turn_prompt(
                    event=ev,
                    texts=tx,
                    chat_key="g:83003",
                    is_group=True,
                    group_id="83003",
                    user_id="40001",
                    bot_qq_id="990001",
                    napcat=_DummyNapCatHTTP(),
                    is_first_turn=False,
                    session_is_fresh=False,
                    since_ts=float(ev_ts - 10),
                    cutoff_ts=float(ev_ts),
                    env={"BOT_QQ_ID": "990001", "USER_MEMORY_ENABLED": "0"},
                    runtime_db_path=self.rt_db,
                    mem_db_path=self.mem_db,
                    normalize_image_fn=self._stub_norm,
                )
            )
            # Once "66001" is in seen_image_mids, implicit context_images skips re-uploading it
            prep_seen = asyncio.run(
                qq_prompt.build_turn_prompt(
                    event=dict(ev, message=[{"type": "at", "data": {"qq": "990001"}}, {"type": "text", "data": {"text": " 谢谢"}}]),
                    texts=qq_onebot.extract_message_texts(
                        {"message": [{"type": "at", "data": {"qq": "990001"}}, {"type": "text", "data": {"text": " 谢谢"}}]},
                        bot_qq_id="990001",
                    ),
                    chat_key="g:83003",
                    is_group=True,
                    group_id="83003",
                    user_id="40001",
                    bot_qq_id="990001",
                    napcat=_DummyNapCatHTTP(),
                    is_first_turn=False,
                    session_is_fresh=False,
                    since_ts=float(ev_ts),
                    cutoff_ts=float(ev_ts + 5),
                    seen_image_mids={"66001"},
                    env={"BOT_QQ_ID": "990001", "USER_MEMORY_ENABLED": "0"},
                    runtime_db_path=self.rt_db,
                    mem_db_path=self.mem_db,
                    normalize_image_fn=self._stub_norm,
                )
            )
        self.assertEqual(prep.downloaded_images, [b"REAL_SHOT"])
        self.assertIn("66001", prep.attached_image_mids)
        self.assertEqual(prep_seen.downloaded_images, [])

    def test_busy_queue_merges_same_sender_ambient_image_with_direct_question(self) -> None:
        from hakimi.qq import scheduler as qq_sched

        coord = qq_sched.ChatTurnCoordinator()
        t0 = int(time.time()) - 10
        # 1) User A sends [图片] (queued as low-priority ambient)
        coord.enqueue_while_busy(
            "g:83004",
            {
                "post_type": "message", "message_type": "group", "group_id": 83004,
                "user_id": 50001, "message_id": "701", "time": t0,
                "sender": {"nickname": "甲"},
                "message": [{"type": "image", "data": {"url": "https://gchat.qpic.cn/gchatpic_new/1"}}],
            },
            priority=2,
            meta={"is_ambient": True, "role_bucket": "member", "trigger_kind": "ambient"},
        )
        # 2) User B sends unrelated ambient chatter
        coord.enqueue_while_busy(
            "g:83004",
            {
                "post_type": "message", "message_type": "group", "group_id": 83004,
                "user_id": 50002, "message_id": "702", "time": t0 + 1,
                "sender": {"nickname": "乙"},
                "message": [{"type": "text", "data": {"text": "路过水群"}}],
            },
            priority=2,
            meta={"is_ambient": True, "role_bucket": "member", "trigger_kind": "ambient"},
        )
        # 3) User A sends @bot 看看这张图 (high-priority direct)
        coord.enqueue_while_busy(
            "g:83004",
            {
                "post_type": "message", "message_type": "group", "group_id": 83004,
                "user_id": 50001, "message_id": "703", "time": t0 + 2,
                "sender": {"nickname": "甲"},
                "message": [
                    {"type": "at", "data": {"qq": "990001"}},
                    {"type": "text", "data": {"text": " 看看这张图"}},
                ],
            },
            priority=1,
            meta={"is_ambient": False, "role_bucket": "member", "trigger_kind": "direct"},
        )

        # With BATCH_MERGE_ENABLED=0 (rollback switch): same-sender ambient image merges with direct question
        pop1 = coord.pop_coalesced_pending("g:83004", bot_qq_id="990001", batch_merge_enabled=False)
        self.assertIsNotNone(pop1)
        assert pop1 is not None
        merged_ev, merged_meta = pop1
        self.assertEqual(merged_meta["coalesced_count"], 2)
        self.assertEqual(merged_meta["coalesced_sender_ids"], ["50001"])
        self.assertEqual(merged_meta["coalesced_msg_ids"], ["701", "703"])
        self.assertFalse(merged_meta["is_ambient"])
        merged_tx = qq_onebot.extract_message_texts(merged_ev, bot_qq_id="990001")
        self.assertEqual(merged_tx["image_urls"], ["https://gchat.qpic.cn/gchatpic_new/1"])
        self.assertIn("看看这张图", merged_tx["plain_text"])

        # User B remains untouched in queue
        pop2 = coord.pop_coalesced_pending("g:83004", bot_qq_id="990001", batch_merge_enabled=False)
        self.assertIsNotNone(pop2)
        assert pop2 is not None
        self.assertEqual(pop2[1]["coalesced_sender_ids"], ["50002"])
        self.assertIsNone(coord.pop_coalesced_pending("g:83004", bot_qq_id="990001", batch_merge_enabled=False))

    def test_transparent_rgba_png_composites_onto_white_background(self) -> None:
        from hakimi.acp import media_helper as mh
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        import base64 as _b64
        import io as _io

        # Black alpha=0 transparent image: must become white ~255 JPEG, NOT black ~0!
        im = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
        buf = _io.BytesIO()
        im.save(buf, format="PNG")
        res = mh._process_image_bytes(buf.getvalue())
        self.assertTrue(res.get("ok"))
        out = Image.open(_io.BytesIO(_b64.b64decode(res["b64"])))
        r, g, b = out.getpixel((16, 16))
        self.assertGreater(min(r, g, b), 240)


if __name__ == "__main__":
    unittest.main()

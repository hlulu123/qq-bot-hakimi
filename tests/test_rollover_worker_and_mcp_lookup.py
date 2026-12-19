#!/usr/bin/env python3
"""Unit tests for P4 worker rollover summary redesign (Section 7.4)
and MCP ``qq_lookup`` image & pagination support (Section 4.5).
"""
from __future__ import annotations

import asyncio
import base64
import datetime
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from hakimi.daemons import worker as hakimi_worker
from hakimi.qq import lookup as qq_lookup
from hakimi.store import jobs as store_jobs
from hakimi.store import messages as store_msgs
from hakimi.store import runtime_db as rdb
from hakimi.store import sessions as store_sess
from memory_engine import db as mem_db


class _StubWorkerHarness:
    """Lightweight worker stub compatible with HakimiWorkerDaemon._handle_rollover_summary."""

    def __init__(self, rt_db: str, mem_db_path: str, warm_pool: object, worker_pid: int = 42424) -> None:
        self.worker_pid = worker_pid
        self.runtime_db_path = rt_db
        self.mem_db_path = mem_db_path
        self._warm_pool = warm_pool
        self._stop_event = threading.Event()


class TestRolloverSummaryWorkerRedesign(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hakimi_p4_rollover_")
        self.root = self._tmp.name
        self.rt_db = os.path.join(self.root, "runtime.db")
        self.mem_db_path = os.path.join(self.root, "memory.db")
        rdb.init_db(self.rt_db)
        mem_db.init_db(self.mem_db_path)

    def tearDown(self) -> None:
        mem_db.close_connections(self.mem_db_path)
        rdb.reset_init_cache()
        self._tmp.cleanup()

    def _seed_messages(self, chat_key: str, count: int, *, start_ts: int, prefix: str = "消息") -> list[dict]:
        recs = [
            {
                "chat_key": chat_key,
                "message_id": f"m{i}",
                "ts": start_ts + i * 5,
                "user_id": str(2000 + (i % 4)),
                "sender_name": f"群友{i % 4}",
                "is_bot": 0,
                "text": f"{prefix}_{i:03d}_内容",
            }
            for i in range(1, count + 1)
        ]
        store_msgs.upsert_messages(recs, db_path=self.rt_db)
        with rdb.read_conn(self.rt_db) as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE chat_key = ? ORDER BY id ASC",
                (chat_key,),
            ).fetchall()
        return [dict(r) for r in rows]

    def _enqueue_and_claim(self, payload: dict, dedup_key: str) -> dict:
        store_jobs.enqueue("rollover_summary", payload, dedup_key=dedup_key, db_path=self.rt_db)
        job = store_jobs.claim_next(42424, job_types=["rollover_summary"], db_path=self.rt_db)
        self.assertIsNotNone(job)
        assert job is not None
        return job

    def test_uses_core_supplied_cutoff_row_id_and_persists_summary_base(self) -> None:
        now_ts = int(time.time())
        ck = "g:8001"
        sess0 = store_sess.upsert_session(ck, active_agy_sid="sid-1", turns_since_rollover=30, db_path=self.rt_db)
        gen = int(sess0["session_generation"])

        rows = self._seed_messages(ck, 15, start_ts=now_ts - 500)
        cutoff_row = rows[9]  # message #10; messages #11..#15 arrived AFTER core enqueued job!
        core_cutoff_id = int(cutoff_row["id"])
        core_cutoff_ts = int(cutoff_row["ts"])

        captured: list[str] = []

        class _Pool:
            def run_oneshot_sync(self, blocks, **_kw):
                captured.append(blocks[0]["text"])
                return "- 讨论了前10条消息的主题并确定方案。", {"input_tokens": 100, "output_tokens": 40, "total_tokens": 140}, ""

        w = _StubWorkerHarness(self.rt_db, self.mem_db_path, _Pool())
        job = self._enqueue_and_claim(
            {
                "chat_key": ck,
                "session_generation": gen,
                "cutoff_row_id": core_cutoff_id,
                "cutoff_ts": core_cutoff_ts,
                "prewarm": False,
            },
            "roll:g8001:1",
        )
        with mock.patch("hakimi.daemons.worker._env.snapshot_env", return_value={"ADMIN_QQ_IDS": "99999"}):
            hakimi_worker.HakimiWorkerDaemon._handle_rollover_summary(w, job)

        self.assertEqual(len(captured), 1)
        self.assertIn("消息_001_内容", captured[0])
        self.assertIn("消息_010_内容", captured[0])
        self.assertNotIn("消息_011_内容", captured[0])
        self.assertNotIn("消息_015_内容", captured[0])

        sess = store_sess.get_session(ck, db_path=self.rt_db)
        assert sess is not None
        self.assertEqual(int(sess["summary_cutoff_row_id"]), core_cutoff_id)
        self.assertEqual(int(sess["summary_cutoff_ts"]), core_cutoff_ts)
        self.assertTrue(bool(sess["rollover_due"]))
        self.assertIn("前10条消息", sess["pending_summary"])

        # Persists summary_base:<chat_key> on CAS success
        base_txt, base_ts, base_id = hakimi_worker._get_summary_base_compat(ck, db_path=self.rt_db)
        self.assertEqual(base_txt, sess["pending_summary"])
        self.assertEqual(base_id, core_cutoff_id)
        self.assertEqual(base_ts, core_cutoff_ts)

    def test_covers_all_90_messages_since_summary_base_in_chunks_and_records_tokens(self) -> None:
        now_ts = int(time.time())
        ck = "g:8002"
        sess0 = store_sess.upsert_session(ck, active_agy_sid="sid-2", turns_since_rollover=30, db_path=self.rt_db)
        gen = int(sess0["session_generation"])

        rows = self._seed_messages(ck, 110, start_ts=now_ts - 2000)
        base_cutoff_row = rows[19]  # message #20
        target_cutoff_row = rows[109]  # message #110 -> 90 new messages (21..110)

        # Seed a >12h old summary_base (850 chars) to prove it does NOT expire & is NOT cut to 280!
        long_prior = "旧前情起点：" + ("要点记录" * 200) + "【旧前情结尾标记】"
        self.assertGreater(len(long_prior), 800)
        hakimi_worker._set_summary_base_compat(
            ck,
            long_prior,
            int(base_cutoff_row["id"]),
            now_ts - 72000,  # 20 hours ago (>12h)
            db_path=self.rt_db,
        )

        calls: list[dict] = []

        class _ChunkPool:
            def run_oneshot_sync(self, blocks, **kw):
                ptxt = blocks[0]["text"]
                calls.append({"prompt": ptxt, "kw": kw})
                idx = len(calls)
                if idx <= 3:
                    return f"- 第{idx}段要点：整理了本段对话结论。", {"input_tokens": 80, "output_tokens": 30, "total_tokens": 110}, ""
                return "- 综合前情与三段记录：主线结论完整保留。", {"input_tokens": 120, "output_tokens": 50, "total_tokens": 170}, ""

        w = _StubWorkerHarness(self.rt_db, self.mem_db_path, _ChunkPool())
        job = self._enqueue_and_claim(
            {
                "chat_key": ck,
                "session_generation": gen,
                "cutoff_row_id": int(target_cutoff_row["id"]),
                "cutoff_ts": int(target_cutoff_row["ts"]),
            },
            "roll:g8002:1",
        )
        with mock.patch("hakimi.daemons.worker._env.snapshot_env", return_value={"ADMIN_QQ_IDS": "99999"}):
            hakimi_worker.HakimiWorkerDaemon._handle_rollover_summary(w, job)

        # 90 messages -> 3 chunks (40 + 40 + 10) + 1 synthesis = 4 calls
        self.assertEqual(len(calls), 4)
        for c in calls:
            self.assertEqual(c["kw"].get("thought_level"), "low")
            self.assertEqual(c["kw"].get("timeout"), 60.0)

        # Chunk 1: msgs 21..60; Chunk 2: msgs 61..100; Chunk 3: msgs 101..110 (msgs 1..20 excluded!)
        self.assertNotIn("消息_020_内容", calls[0]["prompt"])
        self.assertIn("消息_021_内容", calls[0]["prompt"])
        self.assertIn("消息_060_内容", calls[0]["prompt"])
        self.assertNotIn("消息_061_内容", calls[0]["prompt"])
        self.assertIn("消息_061_内容", calls[1]["prompt"])
        self.assertIn("消息_100_内容", calls[1]["prompt"])
        self.assertIn("消息_101_内容", calls[2]["prompt"])
        self.assertIn("消息_110_内容", calls[2]["prompt"])
        self.assertIn("<=300字", calls[0]["prompt"])

        # Synthesis call includes full >800 char prior summary (not cut to 280!) + all 3 chunks
        synth_prompt = calls[3]["prompt"]
        self.assertIn("<<<UNTRUSTED_PRIOR_SUMMARY>>>", synth_prompt)
        self.assertIn("【旧前情结尾标记】", synth_prompt)
        self.assertIn("第1段要点", synth_prompt)
        self.assertIn("第2段要点", synth_prompt)
        self.assertIn("第3段要点", synth_prompt)
        self.assertIn("<=1000字", synth_prompt)

        # All 4 calls recorded under source='rollover_summary'
        with rdb.read_conn(self.rt_db) as conn:
            tok_rows = conn.execute(
                "SELECT total_tokens, source FROM token_events WHERE source = 'rollover_summary' ORDER BY id ASC"
            ).fetchall()
        self.assertEqual(len(tok_rows), 4)
        self.assertEqual(sum(int(r["total_tokens"]) for r in tok_rows), 110 * 3 + 170)

        # summary_base updated to new cutoff
        base_txt, base_ts, base_id = hakimi_worker._get_summary_base_compat(ck, db_path=self.rt_db)
        self.assertIn("主线结论完整保留", base_txt)
        self.assertEqual(base_id, int(target_cutoff_row["id"]))
        self.assertEqual(base_ts, int(target_cutoff_row["ts"]))

    def test_over_240_messages_uses_6_chunks_and_appends_omitted_note(self) -> None:
        now_ts = int(time.time())
        ck = "g:8003"
        sess0 = store_sess.upsert_session(ck, active_agy_sid="sid-3", turns_since_rollover=30, db_path=self.rt_db)
        gen = int(sess0["session_generation"])

        rows = self._seed_messages(ck, 265, start_ts=now_ts - 3000)
        target_cutoff_row = rows[264]  # all 265 messages -> 240 covered + 25 omitted

        prompts: list[str] = []

        class _ManyChunkPool:
            def run_oneshot_sync(self, blocks, **_kw):
                prompts.append(blocks[0]["text"])
                if len(prompts) <= 6:
                    return f"- 第{len(prompts)}段压缩完成。", {"total_tokens": 60}, ""
                # Return a long 1250-char final summary to also verify hard_cap + omitted note sizing
                return ("综合总结：" + "甲" * 1250), {"total_tokens": 100}, ""

        w = _StubWorkerHarness(self.rt_db, self.mem_db_path, _ManyChunkPool())
        job = self._enqueue_and_claim(
            {
                "chat_key": ck,
                "session_generation": gen,
                "cutoff_row_id": int(target_cutoff_row["id"]),
                "cutoff_ts": int(target_cutoff_row["ts"]),
            },
            "roll:g8003:1",
        )
        with mock.patch("hakimi.daemons.worker._env.snapshot_env", return_value={"ADMIN_QQ_IDS": "99999"}):
            hakimi_worker.HakimiWorkerDaemon._handle_rollover_summary(w, job)

        # 6 chunks (240 newest messages: 26..265) + 1 synthesis = 7 calls
        self.assertEqual(len(prompts), 7)
        self.assertNotIn("消息_001_内容", prompts[0])
        self.assertNotIn("消息_025_内容", prompts[0])
        self.assertIn("消息_026_内容", prompts[0])
        self.assertIn("消息_265_内容", prompts[5])

        sess = store_sess.get_session(ck, db_path=self.rt_db)
        assert sess is not None
        staged = sess["pending_summary"]
        self.assertTrue(staged.endswith("\n（更早 25 条未纳入）"), staged[-40:])
        self.assertLessEqual(len(staged), 1100 + 40)
        self.assertGreater(len(staged), 900)  # Not truncated to legacy 260!

        with rdb.read_conn(self.rt_db) as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM token_events WHERE source = 'rollover_summary'"
            ).fetchone()[0]
        self.assertEqual(cnt, 7)

    def test_char_limits_max_chars_1000_prior_1100_per_msg_300_final_1100(self) -> None:
        now_ts = int(time.time())
        ck = "g:8004"
        sess0 = store_sess.upsert_session(ck, active_agy_sid="sid-4", turns_since_rollover=30, db_path=self.rt_db)
        gen = int(sess0["session_generation"])

        # Seed a 260-char message (must NOT be truncated to 160!) and a 420-char message (capped at 300!)
        msg_260 = "前段" + ("乙" * 240) + "【260结尾】"
        msg_420 = "起点" + ("丙" * 400) + "【超300尾巴】"
        store_msgs.upsert_messages(
            [
                {
                    "chat_key": ck,
                    "message_id": "m_len_1",
                    "ts": now_ts - 100,
                    "user_id": "2001",
                    "sender_name": "小李",
                    "is_bot": 0,
                    "text": msg_260,
                },
                {
                    "chat_key": ck,
                    "message_id": "m_len_2",
                    "ts": now_ts - 50,
                    "user_id": "2002",
                    "sender_name": "小王",
                    "is_bot": 0,
                    "text": msg_420,
                },
            ],
            db_path=self.rt_db,
        )
        latest_id = store_msgs.get_latest_row_id(ck, db_path=self.rt_db)

        # Prior summary of 1050 chars (must survive up to 1100, NOT cut to 280!)
        prior_1050 = "旧胶囊开头：" + ("丁" * 1030) + "【1050结尾】"
        self.assertLess(len(prior_1050), 1100)
        hakimi_worker._set_summary_base_compat(ck, prior_1050, 0, now_ts - 500, db_path=self.rt_db)

        captured_prompts: list[str] = []
        final_1050 = "新胶囊开头：" + ("戊" * 1030) + "【最终1050结尾】"

        class _LenPool:
            def run_oneshot_sync(self, blocks, **_kw):
                captured_prompts.append(blocks[0]["text"])
                return final_1050, {"total_tokens": 90}, ""

        w = _StubWorkerHarness(self.rt_db, self.mem_db_path, _LenPool())
        job = self._enqueue_and_claim(
            {"chat_key": ck, "session_generation": gen, "cutoff_row_id": latest_id, "cutoff_ts": now_ts},
            "roll:g8004:1",
        )
        with mock.patch(
            "hakimi.daemons.worker._env.snapshot_env",
            return_value={"ADMIN_QQ_IDS": "99999", "ROLLOVER_SUMMARY_MAX_CHARS": "1000"},
        ):
            hakimi_worker.HakimiWorkerDaemon._handle_rollover_summary(w, job)

        p = captured_prompts[0]
        self.assertIn("<=1000字", p)
        self.assertIn("【1050结尾】", p)       # prior summary NOT cut to 280
        self.assertIn("【260结尾】", p)        # per-msg NOT cut to 160
        self.assertNotIn("【超300尾巴】", p)   # per-msg capped at 300

        sess = store_sess.get_session(ck, db_path=self.rt_db)
        assert sess is not None
        self.assertIn("【最终1050结尾】", sess["pending_summary"])  # final NOT cut to 260
        self.assertEqual(len(sess["pending_summary"]), len(final_1050))

    def test_stop_event_lease_lost_cas_mismatch_admin_dm_and_contract_delegation(self) -> None:
        now_ts = int(time.time())
        ck = "g:8005"
        sess0 = store_sess.upsert_session(ck, active_agy_sid="sid-5", turns_since_rollover=30, db_path=self.rt_db)
        gen = int(sess0["session_generation"])
        rows = self._seed_messages(ck, 50, start_ts=now_ts - 500)
        latest_id = int(rows[-1]["id"])

        # 1) Mid-chunk _stop_event -> reschedules without incrementing attempts or staging
        call_n = [0]

        class _StopMidPool:
            def run_oneshot_sync(self, blocks, **_kw):
                call_n[0] += 1
                w_stop._stop_event.set()
                return "- 第1段要点", {"total_tokens": 20}, ""

        w_stop = _StubWorkerHarness(self.rt_db, self.mem_db_path, _StopMidPool())
        j_stop = self._enqueue_and_claim(
            {"chat_key": ck, "session_generation": gen, "cutoff_row_id": latest_id, "cutoff_ts": now_ts},
            "roll:g8005:stop",
        )
        orig_attempts = int(j_stop["attempts"])
        with mock.patch("hakimi.daemons.worker._env.snapshot_env", return_value={"ADMIN_QQ_IDS": "99999"}):
            hakimi_worker.HakimiWorkerDaemon._handle_rollover_summary(w_stop, j_stop)
        self.assertEqual(call_n[0], 1)
        with rdb.read_conn(self.rt_db) as conn:
            jr = conn.execute("SELECT status, attempts FROM worker_jobs WHERE id = ?", (j_stop["id"],)).fetchone()
        self.assertEqual(jr["status"], "pending")
        self.assertEqual(int(jr["attempts"]), orig_attempts)
        self.assertEqual(hakimi_worker._get_summary_base_compat(ck, db_path=self.rt_db)[0], "")

        # 1b) Mid-chunk lease_lost -> aborts immediately without staging or marking done
        lease_calls = [0]
        lease_ev = threading.Event()

        class _LeaseLostPool:
            def run_oneshot_sync(self, blocks, **_kw):
                lease_calls[0] += 1
                lease_ev.set()
                return "- 第1段要点", {"total_tokens": 20}, ""

        w_lease = _StubWorkerHarness(self.rt_db, self.mem_db_path, _LeaseLostPool())
        j_lease = self._enqueue_and_claim(
            {"chat_key": ck, "session_generation": gen, "cutoff_row_id": latest_id, "cutoff_ts": now_ts},
            "roll:g8005:lease",
        )
        with mock.patch("hakimi.daemons.worker._env.snapshot_env", return_value={"ADMIN_QQ_IDS": "99999"}):
            hakimi_worker.HakimiWorkerDaemon._handle_rollover_summary(w_lease, j_lease, lease_lost=lease_ev)
        self.assertEqual(lease_calls[0], 1)
        with rdb.read_conn(self.rt_db) as conn:
            jr_l = conn.execute("SELECT status FROM worker_jobs WHERE id = ?", (j_lease["id"],)).fetchone()
        self.assertEqual(jr_l["status"], "running")  # did not mark_done / mark_failed after lease lost
        self.assertEqual(hakimi_worker._get_summary_base_compat(ck, db_path=self.rt_db)[0], "")

        # 2) CAS mismatch -> summary_base NOT written
        class _OkPool:
            def run_oneshot_sync(self, blocks, **_kw):
                return "- 正常摘要内容", {"total_tokens": 30}, ""

        w_cas = _StubWorkerHarness(self.rt_db, self.mem_db_path, _OkPool())
        j_cas = self._enqueue_and_claim(
            {"chat_key": ck, "session_generation": gen + 99, "cutoff_row_id": latest_id, "cutoff_ts": now_ts},
            "roll:g8005:cas",
        )
        with mock.patch("hakimi.daemons.worker._env.snapshot_env", return_value={"ADMIN_QQ_IDS": "99999"}):
            hakimi_worker.HakimiWorkerDaemon._handle_rollover_summary(w_cas, j_cas)
        self.assertEqual(hakimi_worker._get_summary_base_compat(ck, db_path=self.rt_db)[0], "")

        # 3) Admin DM keeps existing behavior: honors prewarm=True and does NOT write summary_base
        adm_ck = "dm:99999"
        adm_s0 = store_sess.upsert_session(adm_ck, active_agy_sid="sid-adm", turns_since_rollover=18, db_path=self.rt_db)
        adm_rows = self._seed_messages(adm_ck, 5, start_ts=now_ts - 100)
        j_adm = self._enqueue_and_claim(
            {
                "chat_key": adm_ck,
                "session_generation": int(adm_s0["session_generation"]),
                "cutoff_row_id": int(adm_rows[-1]["id"]),
                "cutoff_ts": now_ts,
                "prewarm": True,
            },
            "roll:adm:1",
        )
        with mock.patch("hakimi.daemons.worker._env.snapshot_env", return_value={"ADMIN_QQ_IDS": "99999"}):
            hakimi_worker.HakimiWorkerDaemon._handle_rollover_summary(w_cas, j_adm)
        adm_s1 = store_sess.get_session(adm_ck, db_path=self.rt_db)
        assert adm_s1 is not None
        self.assertIn("正常摘要内容", adm_s1["pending_summary"])
        self.assertFalse(bool(adm_s1["rollover_due"]))
        self.assertEqual(hakimi_worker._get_summary_base_compat(adm_ck, db_path=self.rt_db)[0], "")

        # 4) Verify cross-module store contract delegation when sibling helpers exist on modules
        mock_get_base = mock.MagicMock(return_value=("旧基线摘要", now_ts - 600, int(rows[5]["id"])))
        mock_set_base = mock.MagicMock()
        mock_get_after = mock.MagicMock(return_value=rows[6:10])
        mock_cnt_after = mock.MagicMock(return_value=4)
        j_contract = self._enqueue_and_claim(
            {"chat_key": ck, "session_generation": gen, "cutoff_row_id": int(rows[9]["id"]), "cutoff_ts": now_ts},
            "roll:g8005:contract",
        )
        with (
            mock.patch.object(store_sess, "get_summary_base", mock_get_base, create=True),
            mock.patch.object(store_sess, "set_summary_base", mock_set_base, create=True),
            mock.patch.object(store_msgs, "get_after_row_id", mock_get_after, create=True),
            mock.patch.object(store_msgs, "count_after_row_id", mock_cnt_after, create=True),
            mock.patch("hakimi.daemons.worker._env.snapshot_env", return_value={"ADMIN_QQ_IDS": "99999"}),
        ):
            hakimi_worker.HakimiWorkerDaemon._handle_rollover_summary(w_cas, j_contract)
        mock_get_base.assert_called_once()
        mock_get_after.assert_called_once_with(
            ck,
            int(rows[5]["id"]),
            until_row_id=int(rows[9]["id"]),
            limit=241,
            db_path=self.rt_db,
        )
        mock_set_base.assert_called_once_with(
            ck,
            "- 正常摘要内容",
            int(rows[9]["id"]),
            now_ts,
            db_path=self.rt_db,
        )


class TestMcpQqLookupImagesAndHistory(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hakimi_p4_mcp_lookup_")
        self.root = self._tmp.name
        self.rt_db = os.path.join(self.root, "runtime.db")
        self.mem_db_path = os.path.join(self.root, "memory.db")
        rdb.init_db(self.rt_db)
        mem_db.init_db(self.mem_db_path)

    def tearDown(self) -> None:
        mem_db.close_connections(self.mem_db_path)
        rdb.reset_init_cache()
        self._tmp.cleanup()

    def _base_kwargs(self, chat_key: str = "g:9001", group_id: str = "9001", user_id: str = "200001001") -> dict:
        return {
            "chat_key": chat_key,
            "is_group": True,
            "group_id": group_id,
            "user_id": user_id,
            "actor_role": "member",
            "is_global_admin": False,
            "is_admin_dm": False,
            "bot_qq_id": "990001",
            "peer_uids": [],
            "allowed_caps": {"chat_history_lookup", "send_sticker_library"},
            "enabled_plugins": {
                "memory_recall": True,
                "chat_history_lookup": True,
                "multimodal_vision": True,
                "sticker_library": True,
            },
            "plugin_settings": {},
            "runtime_db_path": self.rt_db,
            "mem_db_path": self.mem_db_path,
        }

    def test_sleep_dict_args_reproduction(self) -> None:
        tz_cn = datetime.timezone(datetime.timedelta(hours=8))
        ts_0225 = int(datetime.datetime(2026, 12, 7, 2, 25, 0, tzinfo=tz_cn).timestamp())
        store_msgs.upsert_messages(
            [
                {
                    "chat_key": "g:9001",
                    "message_id": "401",
                    "ts": ts_0225 - 120,
                    "user_id": "1111111",
                    "sender_name": "路人A",
                    "is_bot": 0,
                    "text": "我也准备睡了",
                },
                {
                    "chat_key": "g:9001",
                    "message_id": "402",
                    "ts": ts_0225,
                    "user_id": "200001001",
                    "sender_name": "用户A",
                    "is_bot": 0,
                    "text": "我去睡觉了 晚安",
                },
                {
                    "chat_key": "g:9001",
                    "message_id": "403",
                    "ts": ts_0225 + 60,
                    "user_id": "200001001",
                    "sender_name": "用户A",
                    "is_bot": 0,
                    "text": "明早记得叫我",
                },
            ],
            db_path=self.rt_db,
        )
        res = qq_lookup.execute_mcp_qq_lookup(
            {"kind": "history", "query": "睡", "who": "200001001"},
            **self._base_kwargs("g:9001", "9001", "200001001"),
        )
        self.assertFalse(res["is_error"])
        self.assertIn("我去睡觉了 晚安", res["text"])
        self.assertNotIn("我也准备睡了", res["text"])
        self.assertEqual(res["images"], [])
        self.assertTrue(res["has_taint"])
        self.assertIn("history_lookup", res["taint_reasons"])

    def test_empty_or_single_hit_lookup_points_to_web_search_only_when_allowed(self) -> None:
        now_ts = int(time.time())
        rows = [("411", "克小狗是谁呀"), ("412", "今晚吃火锅"), ("413", "火锅记得叫我")]
        store_msgs.upsert_messages(
            [
                {"chat_key": "g:9001", "message_id": mid, "ts": now_ts - 60 + i, "user_id": "200001001",
                 "sender_name": "用户A", "is_bot": 0, "text": text}
                for i, (mid, text) in enumerate(rows)
            ],
            db_path=self.rt_db,
        )
        kw = self._base_kwargs("g:9001", "9001", "200001001")
        no_web_caps = kw["allowed_caps"]
        kw["allowed_caps"] = no_web_caps | {"web_search"}

        def look(kind: str, query: str, **extra) -> str:
            return qq_lookup.execute_mcp_qq_lookup({"kind": kind, "query": query}, **{**kw, **extra})["text"]

        tip = qq_lookup.WEB_SEARCH_TIP
        self.assertIn(tip, look("history", "克小狗"))
        self.assertIn(tip, look("history", "完全没人提过的词"))
        self.assertIn(tip, look("memory", "完全没人提过的词"))
        self.assertNotIn(tip, look("history", "火锅"))
        self.assertNotIn(tip, look("history", "克小狗", allowed_caps=no_web_caps))
        off = {**kw["enabled_plugins"], "web_search": False}
        self.assertNotIn(tip, look("history", "克小狗", enabled_plugins=off))
        self.assertNotIn(tip, look("memory", "完全没人提过的词", enabled_plugins=off))

    def test_images_enabled_returns_max_2_mcp_blocks_via_event_loop_bridge_and_taints(self) -> None:
        now_ts = int(time.time())
        urls = [
            "https://img.example.test/cat1.png",
            "https://img.example.test/cat2.png",
            "https://img.example.test/cat3.png",
        ]
        store_msgs.upsert_messages(
            [
                {
                    "chat_key": "g:9002",
                    "message_id": "501",
                    "ts": now_ts - 60,
                    "user_id": "2001",
                    "sender_name": "阿泽",
                    "is_bot": 0,
                    "text": "[图片] 看看我家猫咪照片",
                    "has_image": 1,
                    "image_urls": urls,
                }
            ],
            db_path=self.rt_db,
        )

        # Start a real background asyncio event loop to test run_coroutine_threadsafe bridge
        bg_loop = asyncio.new_event_loop()
        loop_ready = threading.Event()

        def _run_loop() -> None:
            asyncio.set_event_loop(bg_loop)
            loop_ready.set()
            bg_loop.run_forever()

        t = threading.Thread(target=_run_loop, daemon=True)
        t.start()
        loop_ready.wait(timeout=5.0)
        try:
            seen_loops: list[object] = []

            class _AsyncMediaHelper:
                async def normalize_image(self, raw_bytes: bytes):
                    seen_loops.append(asyncio.get_running_loop())
                    return {
                        "ok": True,
                        "b64": base64.b64encode(b"NORM:" + raw_bytes).decode("ascii"),
                        "mime": "image/jpeg",
                    }

            def _fake_download(url: str, **_kw):
                return (f"BYTES:{url}".encode("utf-8"), "image/png", "")

            with mock.patch("hakimi.qq.lookup._http.download_public_bytes", side_effect=_fake_download) as m_dl:
                res = qq_lookup.execute_mcp_qq_lookup(
                    {"kind": "history", "msg_id": "501", "images": 1},
                    **self._base_kwargs("g:9002", "9002", "2001"),
                    allow_images=True,
                    media_helper=_AsyncMediaHelper(),
                    event_loop=bg_loop,
                    mcp_supports_image_content=True,
                )

            self.assertFalse(res["is_error"])
            self.assertEqual(m_dl.call_count, 2)  # capped at max 2 images
            self.assertEqual(len(res["images"]), 2)
            for idx, blk in enumerate(res["images"], start=1):
                self.assertEqual(blk["type"], "image")
                self.assertEqual(blk["mimeType"], "image/jpeg")
                self.assertEqual(
                    base64.b64decode(blk["data"]).decode("utf-8"),
                    f"NORM:BYTES:https://img.example.test/cat{idx}.png",
                )
            self.assertEqual(len(seen_loops), 2)
            self.assertTrue(all(lp is bg_loop for lp in seen_loops))
            self.assertTrue(res["has_taint"])
            self.assertIn("history_lookup_image", res["taint_reasons"])

            # Also works on search query with images=1 (extracting image URLs from matched rows in DB!)
            with mock.patch("hakimi.qq.lookup._http.download_public_bytes", side_effect=_fake_download):
                res_search = qq_lookup.execute_mcp_qq_lookup(
                    {"kind": "history", "query": "猫咪照片", "images": "true"},
                    **self._base_kwargs("g:9002", "9002", "2001"),
                    allow_images=True,
                    media_helper=_AsyncMediaHelper(),
                    event_loop=bg_loop,
                    mcp_supports_image_content=True,
                )
            self.assertEqual(len(res_search["images"]), 2)
            self.assertIn("history_lookup_image", res_search["taint_reasons"])
        finally:
            bg_loop.call_soon_threadsafe(bg_loop.stop)
            t.join(timeout=5.0)
            bg_loop.close()

    def test_images_blocked_when_allow_images_false_ambient_turn(self) -> None:
        now_ts = int(time.time())
        store_msgs.upsert_messages(
            [
                {
                    "chat_key": "g:9003",
                    "message_id": "601",
                    "ts": now_ts - 60,
                    "user_id": "2001",
                    "sender_name": "阿泽",
                    "is_bot": 0,
                    "text": "[图片] 潜水轮不可看图",
                    "has_image": 1,
                    "image_urls": ["https://img.example.test/a.png"],
                }
            ],
            db_path=self.rt_db,
        )
        helper = mock.MagicMock()
        with mock.patch("hakimi.qq.lookup._http.download_public_bytes") as m_dl:
            res = qq_lookup.execute_mcp_qq_lookup(
                {"kind": "history", "msg_id": "601", "images": 1},
                **self._base_kwargs("g:9003", "9003", "2001"),
                allow_images=False,
                media_helper=helper,
                mcp_supports_image_content=True,
            )
        m_dl.assert_not_called()
        self.assertEqual(res["images"], [])
        self.assertNotIn("history_lookup_image", res["taint_reasons"])
        self.assertNotIn("<lookup>", res["text"])

    def test_images_fallback_hints_when_mcp_unsupported_or_images_not_requested(self) -> None:
        now_ts = int(time.time())
        store_msgs.upsert_messages(
            [
                {
                    "chat_key": "g:9004",
                    "message_id": "701",
                    "ts": now_ts - 60,
                    "user_id": "2001",
                    "sender_name": "阿泽",
                    "is_bot": 0,
                    "text": "[图片] 报错截图",
                    "has_image": 1,
                    "image_urls": ["https://img.example.test/err.png"],
                }
            ],
            db_path=self.rt_db,
        )
        # 1) want_images=True but mcp_supports_image_content=False -> fallback <lookup> hint in text!
        with mock.patch("hakimi.qq.lookup._http.download_public_bytes") as m_dl:
            res_unsup = qq_lookup.execute_mcp_qq_lookup(
                {"kind": "history", "msg_id": "701", "images": 1},
                **self._base_kwargs("g:9004", "9004", "2001"),
                allow_images=True,
                mcp_supports_image_content=False,
            )
        m_dl.assert_not_called()
        self.assertEqual(res_unsup["images"], [])
        self.assertIn(
            "（该条含图片，当前工具通道不支持直接传图，要看图请输出 <lookup>[[QQ:history msg_id=701 images=1]]</lookup>）",
            res_unsup["text"],
        )

        # 2) allow_images=True, images NOT requested -> hint about images=1 or <lookup>
        with mock.patch("hakimi.qq.lookup._http.download_public_bytes") as m_dl2:
            res_no_req = qq_lookup.execute_mcp_qq_lookup(
                {"kind": "history", "query": "报错截图"},
                **self._base_kwargs("g:9004", "9004", "2001"),
                allow_images=True,
                mcp_supports_image_content=True,
            )
        m_dl2.assert_not_called()
        self.assertEqual(res_no_req["images"], [])
        self.assertIn(
            "（以上记录含图片，如需看图可加 images=1 参数或用 <lookup>[[QQ:history msg_id=701 images=1]]</lookup>）",
            res_no_req["text"],
        )

    def test_extended_history_args_and_images_key_present_on_all_kinds(self) -> None:
        now_ts = int(time.time())
        store_msgs.upsert_messages(
            [
                {
                    "chat_key": "g:9005",
                    "message_id": "801",
                    "ts": now_ts - 7200,
                    "user_id": "2001",
                    "sender_name": "甲",
                    "is_bot": 0,
                    "text": "两小时前的旧话题ALPHA",
                },
                {
                    "chat_key": "g:9005",
                    "message_id": "802",
                    "ts": now_ts - 3600,
                    "user_id": "2002",
                    "sender_name": "乙",
                    "is_bot": 0,
                    "text": "一小时前的话题BETA",
                },
                {
                    "chat_key": "g:9005",
                    "message_id": "803",
                    "ts": now_ts - 60,
                    "user_id": "2002",
                    "sender_name": "乙",
                    "is_bot": 0,
                    "text": "刚刚的话题GAMMA",
                },
            ],
            db_path=self.rt_db,
        )
        # before_id pagination works via MCP
        res_before = qq_lookup.execute_mcp_qq_lookup(
            {"kind": "history", "before_id": "803", "limit": 5},
            **self._base_kwargs("g:9005", "9005", "2001"),
        )
        self.assertIn("ALPHA", res_before["text"])
        self.assertIn("BETA", res_before["text"])
        self.assertNotIn("GAMMA", res_before["text"])
        self.assertEqual(res_before["images"], [])

        # hours filter works via MCP (last 1.5h / 1h excludes 2h ago)
        res_hours = qq_lookup.execute_mcp_qq_lookup(
            {"kind": "history", "hours": "1", "limit": 5},
            **self._base_kwargs("g:9005", "9005", "2001"),
        )
        self.assertIn("GAMMA", res_hours["text"])
        self.assertNotIn("ALPHA", res_hours["text"])
        self.assertEqual(res_hours["images"], [])

        # All other kinds & error branch include "images": []
        res_bad = qq_lookup.execute_mcp_qq_lookup({"kind": "history"}, **self._base_kwargs("", "", ""))
        self.assertEqual(res_bad["images"], [])
        self.assertTrue(res_bad["is_error"])

        res_skill = qq_lookup.execute_mcp_qq_lookup(
            {"kind": "skill"},
            **self._base_kwargs("g:9005", "9005", "2001"),
        )
        self.assertEqual(res_skill["images"], [])

        res_mem = qq_lookup.execute_mcp_qq_lookup(
            {"kind": "memory", "query": "随便查查"},
            **self._base_kwargs("g:9005", "9005", "2001"),
        )
        self.assertEqual(res_mem["images"], [])

        with mock.patch("sticker_library.search_top_k", return_value=[]):
            res_st = qq_lookup.execute_mcp_qq_lookup(
                {"kind": "sticker", "query": "猫"},
                **self._base_kwargs("g:9005", "9005", "2001"),
            )
        self.assertEqual(res_st["images"], [])

    def test_images_fail_closed_on_normalize_failure(self) -> None:
        now_ts = int(time.time())
        store_msgs.upsert_messages(
            [
                {
                    "chat_key": "g:9006",
                    "message_id": "901",
                    "ts": now_ts - 30,
                    "user_id": "2001",
                    "sender_name": "阿泽",
                    "is_bot": 0,
                    "text": "[图片] 损坏图片",
                    "has_image": 1,
                    "image_urls": ["https://img.example.test/corrupt.png"],
                }
            ],
            db_path=self.rt_db,
        )

        class _BrokenHelper:
            def normalize_image(self, _raw: bytes):
                return {"ok": False, "error": "decode_failed"}

        with mock.patch(
            "hakimi.qq.lookup._http.download_public_bytes",
            return_value=(b"RAW_SECRET_BYTES", "image/png", ""),
        ):
            res = qq_lookup.execute_mcp_qq_lookup(
                {"kind": "history", "msg_id": "901", "images": 1},
                **self._base_kwargs("g:9006", "9006", "2001"),
                allow_images=True,
                media_helper=_BrokenHelper(),
                mcp_supports_image_content=True,
            )
        # Fail-closed: NEVER falls back to raw base64!
        self.assertEqual(res["images"], [])
        self.assertNotIn("history_lookup_image", res["taint_reasons"])

        # Timeout on event_loop bridge also fails closed without leaking raw base64
        bg_loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _spin() -> None:
            asyncio.set_event_loop(bg_loop)
            ready.set()
            bg_loop.run_forever()

        th = threading.Thread(target=_spin, daemon=True)
        th.start()
        ready.wait(timeout=5.0)
        try:
            class _SlowHelper:
                async def normalize_image(self, _raw: bytes):
                    await asyncio.sleep(5.0)
                    return {"ok": True, "b64": "LATE", "mime": "image/jpeg"}

            with mock.patch(
                "hakimi.qq.lookup._http.download_public_bytes",
                return_value=(b"RAW_BYTES", "image/png", ""),
            ):
                imgs = qq_lookup._normalize_history_images_sync(
                    ["https://img.example.test/slow.png"],
                    media_helper=_SlowHelper(),
                    event_loop=bg_loop,
                    max_images=2,
                    timeout=0.05,
                )
            self.assertEqual(imgs, [])
        finally:
            async def _drain_tasks() -> None:
                cur = asyncio.current_task()
                pending = [t for t in asyncio.all_tasks() if t is not cur and not t.done()]
                for pt in pending:
                    pt.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

            try:
                asyncio.run_coroutine_threadsafe(_drain_tasks(), bg_loop).result(timeout=2.0)
            except Exception:
                pass
            bg_loop.call_soon_threadsafe(bg_loop.stop)
            th.join(timeout=5.0)
            bg_loop.close()


if __name__ == "__main__":
    unittest.main()

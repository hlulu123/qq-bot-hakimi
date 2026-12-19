#!/usr/bin/env python3
"""Unit tests for storage primitives, multi-bubble outbound engine (Req C), batch header & multi-sender recall."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import bot_permissions
import prompt_spec
import qq_actions
import user_memory
from hakimi.infra import outbound_protocol as _outbound
from hakimi.infra import reply_guard as _rg
from hakimi.qq import actions as _qq_act_eng
from hakimi.store import messages as _store_msgs
from hakimi.store import runtime_db as _rt_db
from hakimi.store import sessions as _store_sess
from memory_engine import db as _mem_db
from memory_engine import retrieve as _mem_retrieve


class _FakeNapCat:
    """Thread-safe fake NapCat client capturing calls and supporting per-call failure injection."""

    def __init__(self, *, fail_send_indices=None, valid_get_msg_chat=None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._send_seq = 0
        self._next_mid = 2000
        self._fail_send_indices = set(fail_send_indices or ())
        self._valid_get_msg_chat = valid_get_msg_chat or {}

    def _next_id(self) -> int:
        self._next_mid += 1
        return self._next_mid

    def send_group_msg(self, group_id, message):
        return self.call_api("send_group_msg", {"group_id": group_id, "message": message})

    def send_private_msg(self, user_id, message):
        return self.call_api("send_private_msg", {"user_id": user_id, "message": message})

    def call_api(self, endpoint: str, payload: dict, timeout: float = 4.0):
        self.calls.append((endpoint, dict(payload or {})))
        if endpoint in ("send_group_msg", "send_private_msg"):
            idx = self._send_seq
            self._send_seq += 1
            if idx in self._fail_send_indices:
                return {"status": "failed", "retcode": 1200, "message": "injected_send_failure"}
            return {"status": "ok", "retcode": 0, "data": {"message_id": self._next_id()}}
        if endpoint == "get_msg":
            mid = str((payload or {}).get("message_id") or "")
            chat_info = self._valid_get_msg_chat.get(mid)
            if chat_info is None:
                return {"status": "failed", "retcode": 100, "message": "msg_not_found"}
            return {"status": "ok", "retcode": 0, "data": dict(chat_info)}
        if endpoint in ("group_poke", "friend_poke", "send_poke", "delete_msg", "set_msg_emoji_like"):
            return {"status": "ok", "retcode": 0, "data": {}}
        return {"status": "ok", "retcode": 0, "data": {"message_id": self._next_id()}}


def _allow_all_policy() -> dict:
    pol = bot_permissions.default_policy()
    for cap in ("at_member", "reply_quote", "poke", "emoji_react", "recall_self", "send_image_url", "send_sticker_library"):
        pol["global"][cap] = {
            "enabled": True,
            "roles": {"admin": True, "member": True, "autonomous": True},
        }
    pol["global"]["at_all"] = {
        "enabled": True,
        "roles": {"admin": True, "member": False, "autonomous": False},
    }
    pol["global"]["forward_long_msg"] = {
        "enabled": False,
        "roles": {"admin": False, "member": False, "autonomous": False},
    }
    pol["limits"] = {
        "max_actions_per_turn": 2,
        "max_at_per_msg": 2,
        "max_images_per_turn": 1,
        "max_ban_secs": 86400,
        "poke_cooldown_secs": 0,
        "allowed_local_image_dirs": ["workspace"],
    }
    return pol


def _count_at_in_payload(msg) -> int:
    if isinstance(msg, list):
        return sum(1 for seg in msg if isinstance(seg, dict) and seg.get("type") == "at")
    return str(msg or "").count("[CQ:at,")


def _extract_reply_id_from_payload(msg) -> str:
    if isinstance(msg, list):
        for seg in msg:
            if isinstance(seg, dict) and seg.get("type") == "reply":
                return str((seg.get("data") or {}).get("id") or "")
    if isinstance(msg, str) and "[CQ:reply,id=" in msg:
        s = msg.split("[CQ:reply,id=", 1)[1]
        return s.split("]", 1)[0]
    return ""


def _extract_text_from_payload(msg) -> str:
    if isinstance(msg, list):
        return "".join(
            str((seg.get("data") or {}).get("text") or "")
            for seg in msg
            if isinstance(seg, dict) and seg.get("type") == "text"
        )
    return str(msg or "")


class TestMessageStorePrimitives(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.rt_db = _rt_db.init_db(os.path.join(self._tmp.name, "runtime.db"))

    def tearDown(self):
        self._tmp.cleanup()

    def test_get_after_desc_then_reverse_returns_newest_501_when_over_500(self):
        ck = "g:9001"
        base_ts = 1_700_000_000
        records = [
            {
                "chat_key": ck,
                "message_id": f"m{i}",
                "ts": base_ts + i,
                "user_id": "10001",
                "sender_name": "Alice",
                "is_bot": 0,
                "text": f"msg-{i}",
            }
            for i in range(1, 621)
        ]
        _store_msgs.upsert_messages(records, db_path=self.rt_db)

        rows = _store_msgs.get_after(ck, base_ts + 1, limit=501, db_path=self.rt_db)
        self.assertEqual(len(rows), 501)
        # Must be the NEWEST 501 (m120..m620) in chronological ASC order, NOT m1..m501!
        self.assertEqual(rows[0]["message_id"], "m120")
        self.assertEqual(rows[-1]["message_id"], "m620")
        self.assertEqual([r["ts"] for r in rows], sorted(r["ts"] for r in rows))

        # Check >= same-second inclusion and until_ts upper bound
        same_sec = [
            {
                "chat_key": ck,
                "message_id": "same_a",
                "ts": base_ts + 700,
                "user_id": "10001",
                "sender_name": "Alice",
                "is_bot": 0,
                "text": "same-a",
            },
            {
                "chat_key": ck,
                "message_id": "same_b",
                "ts": base_ts + 700,
                "user_id": "10002",
                "sender_name": "Bob",
                "is_bot": 0,
                "text": "same-b",
            },
            {
                "chat_key": ck,
                "message_id": "after_until",
                "ts": base_ts + 705,
                "user_id": "10002",
                "sender_name": "Bob",
                "is_bot": 0,
                "text": "too-late",
            },
        ]
        _store_msgs.upsert_messages(same_sec, db_path=self.rt_db)
        bounded = _store_msgs.get_after(
            ck,
            base_ts + 700.9,
            until_ts=base_ts + 700.9,
            limit=10,
            db_path=self.rt_db,
        )
        self.assertEqual([r["message_id"] for r in bounded], ["same_a", "same_b"])

    def test_get_after_row_id_and_count_after_row_id_skip_bot_control_rows(self):
        ck = "g:9002"
        base_ts = 1_700_001_000
        _store_msgs.upsert_messages(
            [
                {"chat_key": ck, "message_id": f"u{i}", "ts": base_ts + i, "user_id": "10001", "is_bot": 0, "text": f"hi {i}"}
                for i in range(1, 6)
            ],
            db_path=self.rt_db,
        )
        # Insert a polluted historical bot NO_REPLY row directly into SQLite (bypassing write gate)
        with _rt_db.write_tx(self.rt_db) as conn:
            conn.execute(
                "INSERT INTO messages(chat_key, message_id, message_seq, ts, user_id, sender_name, is_bot, reply_to_id, text, has_image, image_urls, source) "
                "VALUES (?, ?, 0, ?, 'bot', '哈基米', 1, '', 'NO_REPLY', 0, '', 'bot_out')",
                (ck, "polluted_bot", base_ts + 6),
            )
        _store_msgs.upsert_messages(
            [
                {"chat_key": ck, "message_id": "bot_ok", "ts": base_ts + 7, "user_id": "bot", "is_bot": 1, "text": "正常回复"},
                {"chat_key": ck, "message_id": "u8", "ts": base_ts + 8, "user_id": "10001", "is_bot": 0, "text": "tail"},
            ],
            db_path=self.rt_db,
        )

        all_clean = _store_msgs.get_after_row_id(ck, 0, limit=50, db_path=self.rt_db)
        mids = [r["message_id"] for r in all_clean]
        self.assertEqual(mids, ["u1", "u2", "u3", "u4", "u5", "bot_ok", "u8"])
        self.assertNotIn("polluted_bot", mids)
        self.assertEqual(_store_msgs.count_after_row_id(ck, 0, db_path=self.rt_db), 7)

        # Windowed by after_row_id and until_row_id, and DESC-then-reverse limit
        id_u2 = all_clean[1]["id"]
        id_bot_ok = all_clean[5]["id"]
        sliced = _store_msgs.get_after_row_id(ck, id_u2, until_row_id=id_bot_ok, limit=2, db_path=self.rt_db)
        self.assertEqual([r["message_id"] for r in sliced], ["u5", "bot_ok"])
        self.assertEqual(
            _store_msgs.count_after_row_id(ck, id_u2, until_row_id=id_bot_ok, db_path=self.rt_db),
            4,  # u3, u4, u5, bot_ok (polluted_bot excluded)
        )

    def test_withdrawn_or_hidden_messages_never_reach_turn_context(self):
        import chat_history as _ch
        ck = "g:9003"
        base_ts = 1_700_002_000
        _store_msgs.upsert_messages(
            [
                {"chat_key": ck, "message_id": f"m{i}", "ts": base_ts + i, "user_id": "10001", "is_bot": 0, "text": f"罐头 {i}"}
                for i in range(1, 5)
            ],
            db_path=self.rt_db,
        )
        _ch.mark_message_recalled(ck, "m2", base_ts + 10, db_path=self.rt_db)
        _ch.mark_message_recalled("g:other", "m3", base_ts + 10, db_path=self.rt_db)   # other chat: no effect here
        want = ["m1", "m3", "m4"]
        self.assertEqual([r["message_id"] for r in _store_msgs.get_after(ck, 0, db_path=self.rt_db)], want)
        self.assertEqual([r["message_id"] for r in _store_msgs.get_recent(ck, db_path=self.rt_db)], want)
        self.assertEqual([r["message_id"] for r in _store_msgs.get_after_row_id(ck, 0, db_path=self.rt_db)], want)
        self.assertNotIn("m2", [r["message_id"] for r in _store_msgs.search_fts(ck, "罐头", db_path=self.rt_db)])
        self.assertIsNone(_store_msgs.get_by_message_id(ck, "m2", db_path=self.rt_db))
        self.assertIsNotNone(_store_msgs.get_by_message_id(ck, "m3", db_path=self.rt_db))

    def test_get_recent_images_respects_reset_cutoff_and_until_ts(self):
        ck = "g:9003"
        t0 = 1_700_002_000
        _store_msgs.upsert_messages(
            [
                {"chat_key": ck, "message_id": "img_pre", "ts": t0 + 10, "user_id": "10001", "text": "[图片]", "has_image": 1, "image_urls": ["https://a/1.png"]},
                {"chat_key": ck, "message_id": "img_at_reset", "ts": t0 + 50, "user_id": "10001", "text": "[图片]", "has_image": 1, "image_urls": ["https://a/2.png"]},
                {"chat_key": ck, "message_id": "txt_only", "ts": t0 + 60, "user_id": "10001", "text": "plain text", "has_image": 0},
                {"chat_key": ck, "message_id": "img_ok1", "ts": t0 + 70, "user_id": "10001", "text": "[图片]", "has_image": 1, "image_urls": ["https://a/3.png"]},
                {"chat_key": ck, "message_id": "img_ok2", "ts": t0 + 80, "user_id": "10002", "text": "[图片]", "has_image": 1, "image_urls": ["https://a/4.png"]},
                {"chat_key": ck, "message_id": "img_future", "ts": t0 + 120, "user_id": "10002", "text": "[图片]", "has_image": 1, "image_urls": ["https://a/5.png"]},
            ],
            db_path=self.rt_db,
        )
        rows = _store_msgs.get_recent_images(
            ck,
            since_ts=t0,
            until_ts=t0 + 100,
            reset_cutoff_ts=float(t0 + 50),
            limit=20,
            db_path=self.rt_db,
        )
        self.assertEqual([r["message_id"] for r in rows], ["img_ok1", "img_ok2"])

    def test_get_recent_forwards_filters_users_reset_and_until(self):
        ck = "g:9004"
        t0 = 1_700_003_000
        _store_msgs.upsert_messages(
            [
                {"chat_key": ck, "message_id": "fwd_pre", "ts": t0 + 10, "user_id": "10001", "text": "[合并转发]"},
                {"chat_key": ck, "message_id": "fwd_other", "ts": t0 + 60, "user_id": "99999", "text": "[合并转发]"},
                {"chat_key": ck, "message_id": "not_fwd", "ts": t0 + 65, "user_id": "10001", "text": "普通聊天"},
                {"chat_key": ck, "message_id": "fwd_ok1", "ts": t0 + 70, "user_id": "10001", "text": "[合并转发]"},
                {"chat_key": ck, "message_id": "fwd_ok2", "ts": t0 + 80, "user_id": "10002", "text": "看看这个 [合并转发]"},
                {"chat_key": ck, "message_id": "fwd_late", "ts": t0 + 120, "user_id": "10002", "text": "[合并转发]"},
            ],
            db_path=self.rt_db,
        )
        rows = _store_msgs.get_recent_forwards(
            ck,
            user_ids=["10001", "10002"],
            since_ts=t0,
            until_ts=t0 + 100,
            reset_cutoff_ts=float(t0 + 50),
            limit=10,
            db_path=self.rt_db,
        )
        self.assertEqual([r["message_id"] for r in rows], ["fwd_ok1", "fwd_ok2"])


class TestSessionStoreSentAndSummaryBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.rt_db = _rt_db.init_db(os.path.join(self._tmp.name, "runtime.db"))

    def tearDown(self):
        self._tmp.cleanup()

    def test_sent_mids_persistence_max64_sid_match_and_clear_watermark(self):
        ck = "g:8001"
        raw = [f"mid_{i}" for i in range(1, 81)] + ["mid_5"]  # duplicate mid_5 moves to end
        _store_sess.save_sent_mids(ck, "sid_A", raw, max_items=64, db_path=self.rt_db)

        got = _store_sess.get_sent_mids(ck, expected_sid="sid_A", db_path=self.rt_db)
        self.assertEqual(len(got), 64)
        self.assertEqual(got[-1], "mid_5")
        self.assertEqual(got[-2], "mid_80")
        self.assertEqual(len(set(got)), 64)

        # Mismatched sid returns []
        self.assertEqual(_store_sess.get_sent_mids(ck, expected_sid="sid_B", db_path=self.rt_db), [])
        # Empty expected_sid returns stored mids
        self.assertEqual(len(_store_sess.get_sent_mids(ck, db_path=self.rt_db)), 64)

        # clear_watermark clears sent:<chat_key>
        _store_sess.clear_watermark(ck, db_path=self.rt_db)
        self.assertEqual(_store_sess.get_sent_mids(ck, expected_sid="sid_A", db_path=self.rt_db), [])

        # explicit clear_sent_mids works too
        _store_sess.save_sent_mids(ck, "sid_A", ["x1", "x2"], db_path=self.rt_db)
        _store_sess.clear_sent_mids(ck, db_path=self.rt_db)
        self.assertEqual(_store_sess.get_sent_mids(ck, expected_sid="sid_A", db_path=self.rt_db), [])

    def test_summary_base_never_expires_survives_clear_taint_and_clears_only_on_new_reset(self):
        ck = "g:8002"
        old_ts = int(time.time()) - 72 * 3600  # 72 hours old (> 12h prior_capsule TTL)
        _store_sess.set_summary_base(ck, "长期底稿摘要内容", cutoff_row_id=420, cutoff_ts=old_ts, db_path=self.rt_db)

        # Never expires by age
        txt, cts, cid = _store_sess.get_summary_base(ck, db_path=self.rt_db)
        self.assertEqual((txt, cts, cid), ("长期底稿摘要内容", old_ts, 420))

        # Respects min_after_ts
        self.assertEqual(_store_sess.get_summary_base(ck, min_after_ts=float(old_ts), db_path=self.rt_db), ("", 0, 0))
        self.assertEqual(
            _store_sess.get_summary_base(ck, min_after_ts=float(old_ts - 1), db_path=self.rt_db),
            ("长期底稿摘要内容", old_ts, 420),
        )

        # Survives clear_taint=True and normal rollover (bump_generation + clear_pending_summary)
        _store_sess.upsert_session(ck, active_agy_sid="s1", db_path=self.rt_db)
        _store_sess.stage_pending_summary_cas(
            ck, expected_generation=1, summary="临时交接", cutoff_row_id=430, cutoff_ts=old_ts + 100, db_path=self.rt_db
        )
        _store_sess.upsert_session(
            ck,
            active_agy_sid="s2",
            bump_generation=True,
            clear_pending_summary=True,
            clear_taint=True,
            db_path=self.rt_db,
        )
        self.assertEqual(
            _store_sess.get_summary_base(ck, db_path=self.rt_db),
            ("长期底稿摘要内容", old_ts, 420),
        )

        # Survives clear_watermark WITHOUT reset_cutoff_ts (normal rollover/compact)
        _store_sess.clear_watermark(ck, db_path=self.rt_db)
        self.assertEqual(
            _store_sess.get_summary_base(ck, db_path=self.rt_db),
            ("长期底稿摘要内容", old_ts, 420),
        )

        # Cleared ONLY on explicit /new reset (reset_cutoff_ts is not None)
        _store_sess.clear_watermark(ck, reset_cutoff_ts=float(time.time()), db_path=self.rt_db)
        self.assertEqual(_store_sess.get_summary_base(ck, db_path=self.rt_db), ("", 0, 0))


class TestSplitProtocolAndReplyGuard(unittest.TestCase):
    def test_split_passes_parse_model_output_with_newlines_intact(self):
        raw = "<reply>\n[[QQ:reply msg_id=101]]第一段\n[[QQ:split]]\n[[QQ:reply msg_id=102]]第二段\n</reply>"
        dec = _outbound.parse_model_output(raw, privileged=False, is_ambient=False, envelope_expected=True)
        self.assertEqual(dec.kind, "reply")
        self.assertEqual(dec.multi_reply_count, 0)
        self.assertEqual(dec.text, "[[QQ:reply msg_id=101]]第一段\n[[QQ:split]]\n[[QQ:reply msg_id=102]]第二段")

    def test_split_does_not_tighten_inspect_model_reply(self):
        # Thought leak before non-side-effect split reply must NOT be classified as thought_leak_directive_only
        raw_with_thought = "<thought>分析一下两个问题</thought>\n第一段\n[[QQ:split]]\n第二段"
        res = _rg.inspect_model_reply(raw_with_thought, privileged=False)
        self.assertFalse(res["silent"], f"split must not tighten inspect_model_reply: {res}")
        self.assertIn("[[QQ:split]]", res["text"])

        # Bare split or split + NO_REPLY is strictly silent
        self.assertTrue(_rg.inspect_model_reply("[[QQ:split]]", privileged=False)["silent"])
        self.assertTrue(_rg.inspect_model_reply("[[QQ:split]] NO_REPLY", privileged=False)["silent"])

        # split + side-effect + NO_REPLY strips split and preserves ONLY real side-effect directive
        res_mix = _rg.inspect_model_reply("[[QQ:split]]\n[[QQ:poke qq=12345]]\nNO_REPLY", privileged=False)
        self.assertFalse(res_mix["silent"])
        self.assertEqual(res_mix["text"], "[[QQ:poke qq=12345]]")

    def test_split_segmenter_fences_empty_segments_excess_merge_and_collapse(self):
        # Fenced [[QQ:split]] is ignored; outside fence splits
        fenced_body = "段1\n```text\n[[QQ:split]]\n```\n段1续\n[[QQ:split]]\n段2"
        segs = _qq_act_eng._split_reply_segments(fenced_body, max_bubbles=3)
        self.assertEqual(len(segs), 2)
        self.assertIn("```text\n[[QQ:split]]\n```", segs[0])
        self.assertEqual(segs[1], "段2")

        # Empty leading/trailing/consecutive segments stripped BEFORE counting
        messy = "[[QQ:split]]\n   \n[[QQ:split]]\n段A\n[[QQ:split]]\n\n[[QQ:split]]\n段B\n[[QQ:split]]\n"
        self.assertEqual(_qq_act_eng._split_reply_segments(messy, max_bubbles=2), ["段A", "段B"])

        # Excess tail segments merged into last bubble (zero content lost)
        five = "\n[[QQ:split]]\n".join(["S1", "S2", "S3", "S4", "S5"])
        self.assertEqual(
            _qq_act_eng._split_reply_segments(five, max_bubbles=3),
            ["S1", "S2", "S3\nS4\nS5"],
        )

        # max_bubbles <= 1 collapses standalone split into \n
        self.assertEqual(
            _qq_act_eng._split_reply_segments("S1\n[[QQ:split]]\nS2", max_bubbles=1),
            ["S1\nS2"],
        )

    def test_multi_reply_count_populated_without_changing_security_policy(self):
        raw_multi = "<reply>草稿1</reply>\n<reply>正式回复</reply>"
        dec_direct = _outbound.parse_model_output(raw_multi, privileged=False, is_ambient=False, is_soft_call=False)
        self.assertEqual(dec_direct.kind, "reply")
        self.assertEqual(dec_direct.text, "正式回复")
        self.assertEqual(dec_direct.multi_reply_count, 2)

        dec_soft = _outbound.parse_model_output(raw_multi, privileged=False, is_ambient=False, is_soft_call=True)
        self.assertEqual(dec_soft.kind, "silent")
        self.assertEqual(dec_soft.multi_reply_count, 2)


class TestMultiBubbleOutboundSyncAndAsync(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.rt_db = _rt_db.init_db(os.path.join(self._tmp.name, "runtime.db"))
        self.pol = _allow_all_policy()
        self.env = {
            "REPLY_MULTI_BUBBLE": "1",
            "REPLY_MAX_BUBBLES": "4",
            "REPLY_SINGLE_MAX_BUBBLES": "1",
            "REPLY_BUBBLE_GAP_MS": "800",
            "FORWARD_LONG_MSG_GROUP": "0",
            "FORWARD_LONG_MSG_DM": "0",
        }

    def tearDown(self):
        self._tmp.cleanup()

    def _make_engine(self, napcat: _FakeNapCat) -> _qq_act_eng.OutboundActionEngine:
        return _qq_act_eng.OutboundActionEngine(
            napcat,
            bot_qq_id="990001",
            runtime_db_path=self.rt_db,
        )

    def _run_both_modes(self, kwargs_factory):
        """Execute a scenario in BOTH sync and async modes and return (sync_out, async_out)."""
        outputs = []
        for mode in ("sync", "async"):
            napcat = _FakeNapCat(**kwargs_factory.get("napcat_kwargs", {}))
            eng = self._make_engine(napcat)
            sleeps: list[float] = []
            on_sent_events: list[tuple[str, str, str, int]] = []
            logs: list[str] = []

            def _on_sent(mid: str, txt: str, kind: str, _nc=napcat, _ev=on_sent_events):
                send_count_so_far = sum(1 for ep, _ in _nc.calls if ep in ("send_group_msg", "send_private_msg"))
                _ev.append((mid, txt, kind, send_count_so_far))

            def _sync_sleep(sec: float, _sl=sleeps):
                _sl.append(sec)

            async def _async_sleep(sec: float, _sl=sleeps):
                _sl.append(sec)

            call_kwargs = dict(kwargs_factory["call_kwargs"])
            call_kwargs["on_sent"] = _on_sent
            call_kwargs["log_fn"] = logs.append
            pol = kwargs_factory.get("policy", self.pol)
            env = kwargs_factory.get("env", self.env)

            with (
                mock.patch("hakimi.infra.permissions.load_policy_snapshot", return_value=pol),
                mock.patch("hakimi.infra.env.parse_file", return_value=env),
                mock.patch("qq_actions._plugin_enabled", return_value=True),
            ):
                if mode == "sync":
                    call_kwargs["sleep_fn"] = _sync_sleep
                    res = eng.process_model_reply_sync(**call_kwargs)
                else:
                    call_kwargs["async_sleep_fn"] = _async_sleep
                    res = asyncio.run(eng.process_model_reply(**call_kwargs))
            outputs.append((mode, res, napcat, eng, sleeps, on_sent_events, logs))
        return outputs

    def test_multi_bubble_order_quotes_gap_and_immediate_on_sent(self):
        raw = (
            "<reply>\n"
            "[[QQ:reply msg_id=101]]回A的话\n"
            "[[QQ:split]]\n"
            "[[QQ:reply msg_id=102]]回B的话\n"
            "[[QQ:split]]\n"
            "[[QQ:reply msg_id=103]]回C的话\n"
            "</reply>"
        )
        for mode, res, napcat, eng, sleeps, on_sent_ev, _logs in self._run_both_modes(
            {
                "call_kwargs": dict(
                    raw_reply=raw,
                    chat_key="g:50001",
                    is_group=True,
                    group_id="50001",
                    user_id="70003",
                    actor_role="member",
                    reply_to_id="103",
                    batch_msg_ids=["101", "102", "103"],
                    batch_distinct_senders=3,
                )
            }
        ):
            with self.subTest(mode=mode):
                self.assertTrue(res["sent"])
                self.assertFalse(res["silent"])
                self.assertEqual(res["clean_text"], "回A的话\n回B的话\n回C的话")
                self.assertEqual(len(res["message_ids"]), 3)
                self.assertEqual(res["message_id"], res["message_ids"][0])
                self.assertEqual(len(res["bubbles"]), 3)
                self.assertTrue(all(b["sent"] for b in res["bubbles"]))

                # Verify ZERO NapCat get_msg calls (all 3 msg_ids trusted from batch)
                self.assertEqual([ep for ep, _ in napcat.calls], ["send_group_msg"] * 3)
                sent_quotes = [_extract_reply_id_from_payload(p["message"]) for _, p in napcat.calls]
                sent_texts = [_extract_text_from_payload(p["message"]) for _, p in napcat.calls]
                self.assertEqual(sent_quotes, ["101", "102", "103"])
                self.assertEqual(sent_texts, ["回A的话", "回B的话", "回C的话"])

                # 2 sleeps between 3 bubbles (NOT after last), each in [0.5, 1.1]s
                self.assertEqual(len(sleeps), 2)
                for s in sleeps:
                    self.assertGreaterEqual(s, 0.5)
                    self.assertLessEqual(s, 1.1)

                # on_sent fired IMMEDIATELY after each bubble (send counts 1, 2, 3)
                self.assertEqual([(t, k, c) for _, t, k, c in on_sent_ev], [
                    ("回A的话", "text", 1),
                    ("回B的话", "text", 2),
                    ("回C的话", "text", 3),
                ])
                # Every bubble mid recorded in BotMsgIdRing
                for mid in res["message_ids"]:
                    self.assertIn(mid, eng.bot_msg_ids)

    def test_single_turn_ambient_and_disabled_collapse_split(self):
        raw = "<reply>\n段一\n[[QQ:split]]\n段二\n</reply>"
        # 1. Single-sender turn defaults to REPLY_SINGLE_MAX_BUBBLES=1 -> 1 bubble, falls back to reply_to_id
        for mode, res, napcat, _eng, sleeps, _ev, _logs in self._run_both_modes(
            {
                "call_kwargs": dict(
                    raw_reply=raw,
                    chat_key="g:50002",
                    is_group=True,
                    group_id="50002",
                    user_id="70001",
                    reply_to_id="555",
                    batch_distinct_senders=1,
                )
            }
        ):
            with self.subTest(case="single", mode=mode):
                self.assertEqual(len(napcat.calls), 1)
                self.assertEqual(_extract_reply_id_from_payload(napcat.calls[0][1]["message"]), "555")
                self.assertEqual(res["clean_text"], "段一\n段二")
                self.assertEqual(sleeps, [])

        # 2. Ambient turn collapses to 1 bubble even with max_bubbles=4
        for mode, res, napcat, _eng, sleeps, _ev, _logs in self._run_both_modes(
            {
                "call_kwargs": dict(
                    raw_reply=raw,
                    chat_key="g:50002",
                    is_group=True,
                    group_id="50002",
                    user_id="70001",
                    is_ambient=True,
                    max_bubbles=4,
                )
            }
        ):
            with self.subTest(case="ambient", mode=mode):
                self.assertEqual(len(napcat.calls), 1)
                self.assertEqual(res["clean_text"], "段一\n段二")

        # 3. REPLY_MULTI_BUBBLE=0 collapses to 1 bubble
        env_off = dict(self.env, REPLY_MULTI_BUBBLE="0")
        for mode, res, napcat, _eng, _sleeps, _ev, _logs in self._run_both_modes(
            {
                "env": env_off,
                "call_kwargs": dict(
                    raw_reply=raw,
                    chat_key="g:50002",
                    is_group=True,
                    group_id="50002",
                    user_id="70001",
                    batch_msg_ids=["101", "102"],
                    batch_distinct_senders=2,
                ),
            }
        ):
            with self.subTest(case="disabled", mode=mode):
                self.assertEqual(len(napcat.calls), 1)
                self.assertEqual(res["clean_text"], "段一\n段二")

        # 4. Single-sender turn WITH REPLY_SINGLE_MAX_BUBBLES=2 sends 2 bubbles; only bubble 1 auto-quotes reply_to_id
        env_s2 = dict(self.env, REPLY_SINGLE_MAX_BUBBLES="2")
        for mode, res, napcat, _eng, sleeps, _ev, _logs in self._run_both_modes(
            {
                "env": env_s2,
                "call_kwargs": dict(
                    raw_reply=raw,
                    chat_key="g:50002",
                    is_group=True,
                    group_id="50002",
                    user_id="70001",
                    reply_to_id="555",
                    batch_distinct_senders=1,
                ),
            }
        ):
            with self.subTest(case="single_max_2", mode=mode):
                self.assertEqual(len(napcat.calls), 2)
                self.assertEqual(_extract_reply_id_from_payload(napcat.calls[0][1]["message"]), "555")
                self.assertEqual(_extract_reply_id_from_payload(napcat.calls[1][1]["message"]), "")
                self.assertEqual(_extract_text_from_payload(napcat.calls[0][1]["message"]), "段一")
                self.assertEqual(_extract_text_from_payload(napcat.calls[1][1]["message"]), "段二")
                self.assertEqual(len(sleeps), 1)

    def test_batch_unquoted_no_auto_quote_and_reply_quote_permission_never_bypassed(self):
        # Multi-item batch without [[QQ:reply]] does NOT auto-quote reply_to_id
        raw_no_q = "<reply>\n直接回A\n[[QQ:split]]\n[[QQ:reply msg_id=999]]回历史\n</reply>"
        valid_msgs = {"999": {"group_id": 50003, "user_id": 70009, "message": "旧消息"}}
        for mode, res, napcat, _eng, _sleeps, _ev, _logs in self._run_both_modes(
            {
                "napcat_kwargs": {"valid_get_msg_chat": valid_msgs},
                "call_kwargs": dict(
                    raw_reply=raw_no_q,
                    chat_key="g:50003",
                    is_group=True,
                    group_id="50003",
                    user_id="70002",
                    reply_to_id="102",
                    batch_msg_ids=["101", "102"],
                    batch_distinct_senders=2,
                    bubble_gap_ms=0,
                ),
            }
        ):
            with self.subTest(case="no_auto_quote_and_external_verify", mode=mode):
                sends = [p["message"] for ep, p in napcat.calls if ep == "send_group_msg"]
                get_msgs = [p for ep, p in napcat.calls if ep == "get_msg"]
                self.assertEqual(len(sends), 2)
                self.assertEqual(_extract_reply_id_from_payload(sends[0]), "")
                self.assertEqual(_extract_reply_id_from_payload(sends[1]), "999")
                # Non-batch msg_id=999 MUST still be verified via NapCat get_msg
                self.assertEqual(len(get_msgs), 1)
                self.assertEqual(get_msgs[0]["message_id"], 999)

        # Trusted batch msg_id MUST NEVER bypass reply_quote permission when denied!
        deny_quote_pol = _allow_all_policy()
        deny_quote_pol["global"]["reply_quote"] = {
            "enabled": False,
            "roles": {"admin": False, "member": False, "autonomous": False},
        }
        raw_q = "<reply>\n[[QQ:reply msg_id=101]]回A\n[[QQ:split]]\n[[QQ:reply msg_id=102]]回B\n</reply>"
        for mode, res, napcat, _eng, _sleeps, _ev, _logs in self._run_both_modes(
            {
                "policy": deny_quote_pol,
                "call_kwargs": dict(
                    raw_reply=raw_q,
                    chat_key="g:50003",
                    is_group=True,
                    group_id="50003",
                    user_id="70002",
                    reply_to_id="102",
                    batch_msg_ids=["101", "102"],
                    batch_distinct_senders=2,
                    bubble_gap_ms=0,
                ),
            }
        ):
            with self.subTest(case="deny_reply_quote", mode=mode):
                sends = [p["message"] for ep, p in napcat.calls if ep == "send_group_msg"]
                self.assertEqual(len(sends), 2)
                self.assertEqual(_extract_reply_id_from_payload(sends[0]), "")
                self.assertEqual(_extract_reply_id_from_payload(sends[1]), "")
                self.assertIn("blocked:reply_quote", res["meta"]["notes"])

    def test_shared_budget_prevents_4_bubbles_from_exceeding_per_turn_caps(self):
        # Policy has max_actions_per_turn=2, max_at_per_msg=2, max_images_per_turn=1.
        # 4 bubbles => max_at_total = max(2, 4) = 4, but each bubble <= 2, actions <= 2!
        raw = (
            "<reply>\n"
            "[[QQ:at qq=70001]][[QQ:at qq=70002]][[QQ:at qq=70003]][[QQ:poke qq=70001]]段1\n"
            "[[QQ:split]]\n"
            "[[QQ:at qq=70004]][[QQ:at qq=70005]][[QQ:poke qq=70002]]段2\n"
            "[[QQ:split]]\n"
            "[[QQ:at qq=70006]][[QQ:poke qq=70003]]段3\n"
            "[[QQ:split]]\n"
            "[[QQ:poke qq=70004]]段4\n"
            "</reply>"
        )
        for mode, res, napcat, _eng, _sleeps, _ev, _logs in self._run_both_modes(
            {
                "call_kwargs": dict(
                    raw_reply=raw,
                    chat_key="g:50004",
                    is_group=True,
                    group_id="50004",
                    user_id="70004",
                    batch_msg_ids=["101", "102", "103", "104"],
                    batch_distinct_senders=4,
                    bubble_gap_ms=0,
                )
            }
        ):
            with self.subTest(mode=mode):
                self.assertTrue(res["sent"])
                pokes = [p for ep, p in napcat.calls if ep == "group_poke"]
                # Shared actions budget strictly caps total pokes at 2 across all 4 bubbles!
                self.assertEqual(len(pokes), 2)
                sends = [p["message"] for ep, p in napcat.calls if ep == "send_group_msg"]
                self.assertEqual(len(sends), 4)
                # Bubble 0 has at most 2 @s (per-msg cap), Bubble 1 has 2 @s (turn total hits 4), Bubble 2 @ blocked!
                self.assertEqual(_count_at_in_payload(sends[0]), 2)
                self.assertEqual(_count_at_in_payload(sends[1]), 2)
                self.assertEqual(_count_at_in_payload(sends[2]), 0)
                self.assertIn("blocked:max_at_total", res["meta"]["notes"])
                self.assertIn("blocked:max_actions:poke", res["meta"]["notes"])

        # Also verify shared image cap (max_images_per_turn=1) & at_all cap (max 1 per turn) across bubbles
        img_pol = _allow_all_policy()
        img_pol["limits"]["max_actions_per_turn"] = 5
        img_pol["limits"]["max_images_per_turn"] = 1
        budget: dict[str, int] = {}
        p1 = qq_actions.plan_model_output(
            "[[QQ:at qq=all]][[QQ:image url=https://example.com/1.png]]段1",
            actor_role="admin",
            is_group=True,
            group_id="50004",
            policy=img_pol,
            is_global_admin=True,
            shared_budget=budget,
            max_at_total=4,
        )
        p2 = qq_actions.plan_model_output(
            "[[QQ:at qq=all]][[QQ:image url=https://example.com/2.png]]段2",
            actor_role="admin",
            is_group=True,
            group_id="50004",
            policy=img_pol,
            is_global_admin=True,
            shared_budget=budget,
            max_at_total=4,
        )
        self.assertEqual(len(p1["post_text_actions"]), 1)
        self.assertEqual(len(p2["post_text_actions"]), 0)
        self.assertIn("blocked:max_images", p2["notes"])
        self.assertIn("blocked:duplicate_at_all", p2["notes"])

    def test_atomic_abort_on_blocked_bubble_or_plugin_discard_zero_side_effects(self):
        # 1. Bubble 0 has valid poke + text; Bubble 1 is turned into NO_REPLY by plugin -> ZERO side effects!
        raw = "<reply>\n[[QQ:poke qq=70001]]你好A\n[[QQ:split]]\n你好B\n</reply>"

        def _poison_second(txt: str):
            return txt.replace("你好B", "NO_REPLY"), False

        for mode, res, napcat, _eng, _sleeps, on_sent_ev, _logs in self._run_both_modes(
            {
                "call_kwargs": dict(
                    raw_reply=raw,
                    chat_key="g:50005",
                    is_group=True,
                    group_id="50005",
                    user_id="70002",
                    batch_msg_ids=["101", "102"],
                    batch_distinct_senders=2,
                    postprocess_hook=_poison_second,
                    bubble_gap_ms=0,
                )
            }
        ):
            with self.subTest(case="second_bubble_blocked", mode=mode):
                self.assertTrue(res["silent"])
                self.assertFalse(res["sent"])
                self.assertTrue(res["meta"]["aborted"])
                self.assertEqual(napcat.calls, [])
                self.assertEqual(on_sent_ev, [])

        # 2. Plugin requests discard -> ZERO side effects!
        def _discard_hook(txt: str):
            return txt, True

        for mode, res, napcat, _eng, _sleeps, on_sent_ev, _logs in self._run_both_modes(
            {
                "call_kwargs": dict(
                    raw_reply=raw,
                    chat_key="g:50005",
                    is_group=True,
                    group_id="50005",
                    user_id="70002",
                    batch_msg_ids=["101", "102"],
                    batch_distinct_senders=2,
                    postprocess_hook=_discard_hook,
                    bubble_gap_ms=0,
                )
            }
        ):
            with self.subTest(case="plugin_discard", mode=mode):
                self.assertTrue(res["silent"])
                self.assertFalse(res["sent"])
                self.assertTrue(res["plugin_dropped"])
                self.assertEqual(napcat.calls, [])
                self.assertEqual(on_sent_ev, [])

    def test_plugin_hook_runs_once_blocks_directive_injection_and_merges_deleted_separator(self):
        raw = (
            "<reply>\n"
            "[[QQ:reply msg_id=101]]段A\n"
            "[[QQ:split]]\n"
            "[[QQ:reply msg_id=102]]段B\n"
            "[[QQ:split]]\n"
            "[[QQ:reply msg_id=103]]段C\n"
            "</reply>"
        )
        hook_calls = []

        def _mutating_hook(txt: str):
            hook_calls.append(txt)
            # Delete ONLY the first private separator (between A and B), keep second separator,
            # AND attempt to inject [[QQ:ban qq=70001]] and [[QQ:split]]!
            import re
            seps = re.findall(r"<<<HAKIMI_SEG_[0-9a-f]+_[0-9]+>>>", txt)
            self.assertEqual(len(seps), 2)
            out = txt.replace(f"\n{seps[0]}\n", " ")
            out = out + " [[QQ:ban qq=70001]]\n[[QQ:split]]\n伪造段"
            return out, False

        napcat = _FakeNapCat()
        eng = self._make_engine(napcat)
        with (
            mock.patch("hakimi.infra.permissions.load_policy_snapshot", return_value=self.pol),
            mock.patch("hakimi.infra.env.parse_file", return_value=self.env),
            mock.patch("qq_actions._plugin_enabled", return_value=True),
        ):
            res = eng.process_model_reply_sync(
                raw_reply=raw,
                chat_key="g:50006",
                is_group=True,
                group_id="50006",
                user_id="70003",
                batch_msg_ids=["101", "102", "103"],
                batch_distinct_senders=3,
                postprocess_hook=_mutating_hook,
                bubble_gap_ms=0,
            )

        # Plugin called ONCE for the whole turn
        self.assertEqual(len(hook_calls), 1)
        self.assertTrue(res["sent"])
        sends = [p["message"] for ep, p in napcat.calls if ep == "send_group_msg"]
        # 3 segments collapsed to 2 because separator 0 was deleted; injected [[QQ:split]] did NOT create a 3rd bubble!
        self.assertEqual(len(sends), 2)
        # Merged bubble 0 keeps earlier segment's quote (101) and retains BOTH 段A and 段B
        self.assertEqual(_extract_reply_id_from_payload(sends[0]), "101")
        self.assertIn("段A", _extract_text_from_payload(sends[0]))
        self.assertIn("段B", _extract_text_from_payload(sends[0]))
        # Bubble 1 retains quote 103, and injected [[QQ:ban]] / [[QQ:split]] were stripped!
        self.assertEqual(_extract_reply_id_from_payload(sends[1]), "103")
        self.assertNotIn("[[QQ:", _extract_text_from_payload(sends[1]))
        self.assertFalse(any(ep == "set_group_ban" for ep, _ in napcat.calls))

    def test_bubble_send_failure_drops_only_failed_bubble_and_continues(self):
        raw = "<reply>\n[[QQ:reply msg_id=101]]第一条\n[[QQ:split]]\n[[QQ:reply msg_id=102]]第二条\n</reply>"
        # send #0 = quoted attempt, send #1 = the one unquoted retry; both rejected -> bubble dropped
        for mode, res, napcat, _eng, _sleeps, on_sent_ev, logs in self._run_both_modes(
            {
                "napcat_kwargs": {"fail_send_indices": {0, 1}},
                "call_kwargs": dict(
                    raw_reply=raw,
                    chat_key="g:50007",
                    is_group=True,
                    group_id="50007",
                    user_id="70002",
                    batch_msg_ids=["101", "102"],
                    batch_distinct_senders=2,
                    bubble_gap_ms=0,
                ),
            }
        ):
            with self.subTest(mode=mode):
                self.assertTrue(res["sent"])
                self.assertFalse(res["silent"])
                self.assertEqual(res["clean_text"], "第二条")
                self.assertEqual(len(res["message_ids"]), 1)
                self.assertEqual(res["message_id"], res["message_ids"][0])
                self.assertEqual(len(res["bubbles"]), 2)
                self.assertFalse(res["bubbles"][0]["sent"])
                self.assertEqual(res["bubbles"][0]["drop_reason"], "send_failed")
                self.assertTrue(res["bubbles"][1]["sent"])
                self.assertTrue(any("bubble_drop idx=0" in ln and "reason=send_failed" in ln for ln in logs))
                self.assertEqual([(t, k) for _, t, k, _ in on_sent_ev], [("第二条", "text")])

    def test_rejected_quoted_bubble_is_retried_once_without_quote(self):
        raw = "<reply>\n[[QQ:reply msg_id=101]]第一条\n[[QQ:split]]\n[[QQ:reply msg_id=102]]第二条\n</reply>"
        for mode, res, napcat, _eng, _sleeps, on_sent_ev, _logs in self._run_both_modes(
            {
                "napcat_kwargs": {"fail_send_indices": {0}},
                "call_kwargs": dict(
                    raw_reply=raw,
                    chat_key="g:50007",
                    is_group=True,
                    group_id="50007",
                    user_id="70002",
                    batch_msg_ids=["101", "102"],
                    batch_distinct_senders=2,
                    bubble_gap_ms=0,
                ),
            }
        ):
            with self.subTest(mode=mode):
                self.assertTrue(res["sent"])
                self.assertEqual(len(res["message_ids"]), 2)
                self.assertTrue(res["bubbles"][0]["sent"])
                self.assertTrue(res["bubbles"][1]["sent"])
                sends = [p for ep, p in napcat.calls if ep == "send_group_msg"]
                self.assertEqual(len(sends), 3)
                first, retry = sends[0]["message"], sends[1]["message"]
                has_reply = lambda m: any(isinstance(seg, dict) and seg.get("type") == "reply" for seg in (m if isinstance(m, list) else []))
                self.assertTrue(has_reply(first))
                self.assertFalse(has_reply(retry))
                self.assertEqual([t for _, t, _k, _ in on_sent_ev], ["第一条", "第二条"])

    def test_on_sent_records_media_ids_and_async_cancel_stops_remaining_bubbles(self):
        # 1. Media ID callback via _record_media_ids
        napcat = _FakeNapCat()
        eng = self._make_engine(napcat)
        media_ev = []
        mids = eng._record_media_ids(
            "g:50008",
            {"sent_message_ids": [{"message_id": "90011", "label": "[表情包]"}]},
            on_sent=lambda mid, txt, kind: media_ev.append((mid, txt, kind)),
        )
        self.assertEqual(mids, ["90011"])
        self.assertEqual(media_ev, [("90011", "", "media")])
        self.assertIn("90011", eng.bot_msg_ids)

        # 2. Async cancellation between bubble 0 and bubble 1 preserves bubble 0 on_sent & stops bubble 1
        raw = "<reply>\n[[QQ:reply msg_id=101]]先发出去\n[[QQ:split]]\n[[QQ:reply msg_id=102]]取消不发\n</reply>"
        napcat2 = _FakeNapCat()
        eng2 = self._make_engine(napcat2)
        sent_ev2 = []

        async def _cancel_between(sec: float):
            raise asyncio.CancelledError()

        async def _run_cancel():
            with (
                mock.patch("hakimi.infra.permissions.load_policy_snapshot", return_value=self.pol),
                mock.patch("hakimi.infra.env.parse_file", return_value=self.env),
                mock.patch("qq_actions._plugin_enabled", return_value=True),
            ):
                await eng2.process_model_reply(
                    raw_reply=raw,
                    chat_key="g:50008",
                    is_group=True,
                    group_id="50008",
                    user_id="70002",
                    batch_msg_ids=["101", "102"],
                    batch_distinct_senders=2,
                    bubble_gap_ms=800,
                    on_sent=lambda mid, txt, kind: sent_ev2.append((mid, txt, kind)),
                    async_sleep_fn=_cancel_between,
                )

        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(_run_cancel())
        self.assertEqual(len(napcat2.calls), 1)
        self.assertEqual(len(sent_ev2), 1)
        self.assertEqual(sent_ev2[0][1], "先发出去")
        self.assertEqual(sent_ev2[0][2], "text")
        self.assertIn(sent_ev2[0][0], eng2.bot_msg_ids)

    def test_multi_reply_blocks_logged_on_batch_turn(self):
        raw = "<reply>回第一个</reply>\n<reply>回第二个</reply>"
        for mode, res, _napcat, _eng, _sleeps, _ev, logs in self._run_both_modes(
            {
                "call_kwargs": dict(
                    raw_reply=raw,
                    chat_key="g:50009",
                    is_group=True,
                    group_id="50009",
                    user_id="70002",
                    batch_msg_ids=["101", "102"],
                    batch_distinct_senders=2,
                    bubble_gap_ms=0,
                )
            }
        ):
            with self.subTest(case="direct_batch", mode=mode):
                self.assertTrue(res["sent"])
                self.assertTrue(any("multi_reply_blocks n=2" in ln for ln in logs), f"logs={logs}")

        for mode, res, napcat, _eng, _sleeps, _ev, logs in self._run_both_modes(
            {
                "call_kwargs": dict(
                    raw_reply=raw,
                    chat_key="g:50009",
                    is_group=True,
                    group_id="50009",
                    user_id="70002",
                    is_soft_call=True,
                    batch_msg_ids=["101", "102"],
                    batch_distinct_senders=2,
                    bubble_gap_ms=0,
                )
            }
        ):
            with self.subTest(case="soft_call_batch", mode=mode):
                self.assertTrue(res["silent"])
                self.assertEqual(napcat.calls, [])
                self.assertTrue(any("multi_reply_blocks n=2" in ln for ln in logs), f"logs={logs}")


class TestBatchStatusHeaderAndMultiSenderRecall(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.mem_db = os.path.join(self._tmp.name, "memory.db")
        _mem_db.init_db(self.mem_db)
        _mem_retrieve.clear_session_state()

    def tearDown(self):
        _mem_retrieve.clear_session_state()
        self._tmp.cleanup()

    def test_render_v4_status_header_batch_distinct_senders(self):
        h3 = prompt_spec.render_v4_status_header(
            is_group=True,
            mode_label="点名",
            sender_name="Alice",
            sender_id="10001",
            is_admin=False,
            batch_size=3,
            batch_distinct_senders=3,
        )
        self.assertEqual(h3, "⟦群·点名｜3人·成员⟧")

        h_adm = prompt_spec.render_v4_status_header(
            is_group=True,
            mode_label="点名",
            sender_name="AdminA",
            sender_id="10001",
            is_admin=True,
            batch_size=2,
            batch_distinct_senders=2,
            allow_lookup=False,
        )
        self.assertTrue(h_adm.startswith("⟦群·点名｜2人·管理员⟧\n"))
        self.assertIn("禁止 <lookup>", h_adm)

        # Single sender with multiple messages stays single-sender format
        h_single_multi = prompt_spec.render_v4_status_header(
            is_group=True,
            mode_label="点名",
            sender_name="Alice",
            sender_id="10001",
            is_admin=False,
            batch_size=3,
            batch_distinct_senders=1,
        )
        self.assertEqual(h_single_multi, "⟦群·点名｜Alice(10001)·成员⟧")

        # DM stays single-sender format
        h_dm = prompt_spec.render_v4_status_header(
            is_group=False,
            mode_label="对话",
            sender_name="Alice",
            sender_id="10001",
            is_admin=False,
            batch_size=2,
            batch_distinct_senders=2,
        )
        self.assertEqual(h_dm, "⟦私·对话｜Alice(10001)·成员⟧")

    def test_build_recall_blocks_and_user_memory_multi_sender_quota(self):
        now = int(time.time())
        gid = "55555"
        senders = [
            ("10001", "甲同学", "甲同学平时很喜欢折腾Rust编译器和内核开发" * 8),
            ("10002", "乙同学", "乙同学平时热衷于摄影器材和胶片冲洗研究" * 8),
            ("10003", "丙同学", "丙同学每天都在研究咖啡豆烘焙曲线和手冲" * 8),
        ]
        with _mem_db.write_tx(self.mem_db) as conn:
            for uid, nick, long_summary in senders:
                conn.execute(
                    "INSERT INTO group_members(group_id, user_id, last_seen_ts) VALUES (?, ?, ?)",
                    (gid, uid, now),
                )
                conn.execute(
                    "INSERT INTO profiles(profile_key, scope, entity_id, nicknames_json, relationship, summary, updated_at, profile_updated_at) "
                    "VALUES (?, 'user_public', ?, ?, '熟人', ?, ?, ?)",
                    (f"user_public:{uid}", uid, f'["{nick}"]', long_summary, now, now),
                )
            # Insert multiple L2 memories sharing a high-confidence topic ("Rust编译器") so max_c >= 0.6 -> dynamic_cap = 4,
            # while 10001 has 3 high-importance facts that would otherwise crowd out 10002 & 10003 without fair allocation
            l2_rows = [
                ("m_a1", "10001", '["Rust编译器","性能优化"]', "甲同学在写Rust编译器性能优化", 5),
                ("m_a2", "10001", '["Rust编译器","后端"]', "甲同学昨晚调试Rust编译器后端模块", 5),
                ("m_a3", "10001", '["Rust编译器","过程宏"]', "甲同学喜欢用Rust编译器过程宏", 5),
                ("m_b1", "10002", '["Rust编译器","摄影"]', "乙同学也研究过Rust编译器图像处理", 4),
                ("m_c1", "10003", '["Rust编译器","咖啡"]', "丙同学一边喝咖啡一边看Rust编译器源码", 4),
            ]
            for mid, uid, kw_json, txt, imp in l2_rows:
                conn.execute(
                    "INSERT INTO memories("
                    "id, scope, owner_uid, group_id, kind, category, fact_key, text, keywords_json, "
                    "importance, proof_count, occurred_at, last_mentioned_ts, status, created_at, updated_at, disclosure_policy"
                    ") VALUES (?, 'user_public', ?, ?, 'stable', '兴趣', ?, ?, ?, ?, 2, '2026-12-01', ?, 'active', ?, ?, 'normal')",
                    (mid, uid, gid, f"fk_{mid}", txt, kw_json, imp, now, now, now),
                )

        # Direct call to retrieve.build_recall_blocks with 3 batch_senders
        rec = _mem_retrieve.build_recall_blocks(
            sender_id="10003",
            sender_name="丙同学",
            query="Rust编译器性能优化",
            is_group=True,
            group_id=gid,
            db_path=self.mem_db,
            apply_session_dedup=False,
            record_trace=False,
            now_ts=now,
            batch_senders=["10001", "10002", "10003"],
        )
        l0 = rec["l0_block"]
        # ALL 3 batch senders must be represented in L0 despite each having a 160+ char summary!
        for uid, nick, _ in senders:
            self.assertIn(uid, l0, f"sender {uid} starved out of L0: {l0!r}")
        # L0 body strictly respects default MEMORY_L0_MAX_CHARS (450)
        l0_body_lines = [ln for ln in l0.splitlines() if ln.startswith("- ")]
        self.assertEqual(len(l0_body_lines), 3)
        self.assertLessEqual(len("\n".join(l0_body_lines)), _mem_retrieve.DEFAULT_L0_MAX_CHARS)

        # L2 respects total caps (max 4 items, max 600 chars) AND covers all 3 senders
        selected = rec["selected"]
        self.assertLessEqual(len(selected), _mem_retrieve.DEFAULT_RECALL_MAX_ITEMS)
        selected_owners = {it["owner_uid"] for it in selected}
        self.assertEqual(selected_owners, {"10001", "10002", "10003"})
        l2_body_lines = [ln for ln in rec["l2_block"].splitlines() if ln.startswith("- ")]
        self.assertLessEqual(len("\n".join(l2_body_lines)), _mem_retrieve.DEFAULT_RECALL_MAX_CHARS)

        # Also verify user_memory.build_prompt_memory_blocks forwards batch_senders cleanly
        um_res = user_memory.build_prompt_memory_blocks(
            sender_id="10003",
            sender_name="丙同学",
            query="Rust编译器性能优化",
            is_group=True,
            group_id=gid,
            db_path=self.mem_db,
            apply_session_dedup=False,
            record_trace=False,
            batch_senders=["10001", "10002", "10003"],
            enabled_plugins={"memory_recall": True, "memory_continuity": False},
        )
        for uid, _, _ in senders:
            self.assertIn(uid, um_res["l0_block"])
        self.assertEqual({it["owner_uid"] for it in um_res["selected"]}, {"10001", "10002", "10003"})


if __name__ == "__main__":
    unittest.main()

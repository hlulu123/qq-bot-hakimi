"""群友纠正能写进记忆：明确更正不再被「先附和再否认」「元否认」规则拦掉（12-18）。"""

from __future__ import annotations

import os
import unittest

from memory_engine import db as mem_db
from memory_engine import firewall as fw
from tests.test_memory_engine import _MemoryTestBase

BOT_CLAIM = {"id": 2, "role": "assistant", "sender_uid": "bot", "text": "难怪之前你给我开那笔两千五百万旧账我没认", "ts": 4000}


def _verdict(text: str, quote: str, candidate: str, pm: str) -> dict:
    msg = {"id": 3, "role": "user", "sender_uid": "1001", "sender_name": "奈奈子", "text": text, "ts": 4015}
    return fw.evaluate_write_firewall(
        None,
        op_type="add",
        op={"pragmatic_mode": pm, "evidence_spans": [{"msg_id": 3, "quote": quote}]},
        target_scope="group:5001",
        owner_uid="",
        group_id="5001",
        text=candidate,
        messages_by_id={3: msg},
        window_messages=[BOT_CLAIM, msg],
    )


class TestHumanCorrectionCue(unittest.TestCase):
    def test_recognises_plain_corrections(self) -> None:
        for t in (
            "我还记错了，是欠你两千五百万",
            "是 Mika 的啊……你记错三次了",
            "不是奈奈子的，是Mika的",
            "其实是周六去",
            "你记反了",
        ):
            self.assertTrue(fw.is_human_correction_message(t), t)
            self.assertTrue(fw.has_correction_cue(t), t)

    def test_ignores_ordinary_chat(self) -> None:
        for t in ("你是不是傻", "这不是挺好吗", "今天天气不错", "哈哈哈笑死"):
            self.assertFalse(fw.is_human_correction_message(t), t)


class TestCorrectionPassesFirewall(unittest.TestCase):
    def test_claim_then_you_got_it_wrong(self) -> None:
        text, quote = "两千五百万旧账是Mika的，你又记错了", "两千五百万旧账是Mika的"
        # As a plain statement it still looks like echo-and-deny (unchanged behaviour) ...
        self.assertFalse(_verdict(text, quote, "两千五百万罐头旧账是Mika的", "literal_assertion")["allowed"])
        # ... but marked as an explicit correction it is written, as the person's own word.
        v = _verdict(text, quote, "两千五百万罐头旧账是Mika的", "explicit_correction")
        self.assertTrue(v["allowed"], v)
        self.assertEqual(v["origin"], "user_spontaneous")

    def test_wrong_n_times_counts_as_correction_cue(self) -> None:
        v = _verdict("是Mika的两千五百万旧账啊，你记错三次了", "是Mika的两千五百万旧账", "两千五百万罐头旧账是Mika的",
                     "explicit_correction")
        self.assertTrue(v["allowed"], v)

    def test_bare_correction_without_new_fact_still_rejected(self) -> None:
        # "你记错了" alone adds nothing: it must not launder the bot's own claim into memory.
        v = _verdict("你记错了", "你记错了", "奈奈子给哈基米开了两千五百万旧账", "explicit_correction")
        self.assertFalse(v["allowed"], v)

    def test_sarcasm_still_blocks_corrections(self) -> None:
        v = _verdict("两千五百万旧账是Mika的，你又记错了[表情:狗头]", "两千五百万旧账是Mika的", "两千五百万罐头旧账是Mika的",
                     "explicit_correction")
        self.assertFalse(v["allowed"], v)


class TestEditWindowSummary(_MemoryTestBase):
    """WebUI can fix or drop a wrong window summary (session_handoffs)."""

    def setUp(self) -> None:
        super().setUp()
        self._old = os.environ.get("MEMORY_DB_PATH")
        os.environ["MEMORY_DB_PATH"] = self.db_path
        with mem_db.write_tx(self.db_path) as conn:
            conn.execute(
                "INSERT INTO session_handoffs (window_id, chat_key, scope, summary, open_threads, created_at) "
                "VALUES ('win_x', 'g:5001', 'group:5001', '奈奈子翻出两千五百万旧账', '', 1)"
            )

    def tearDown(self) -> None:
        if self._old is None:
            os.environ.pop("MEMORY_DB_PATH", None)
        else:
            os.environ["MEMORY_DB_PATH"] = self._old
        super().tearDown()

    def _row(self):
        with mem_db.read_conn(self.db_path) as conn:
            return conn.execute("SELECT summary, open_threads FROM session_handoffs WHERE window_id='win_x'").fetchone()

    def test_edit_then_delete_with_audit(self) -> None:
        from webui import memory_store as ms
        from webui import stores

        ms.update_session_handoff("win_x", {"summary": "两千五百万旧账是Mika的（奈奈子纠正）", "open_threads": ""})
        self.assertEqual(self._row()["summary"], "两千五百万旧账是Mika的（奈奈子纠正）")
        with self.assertRaises(stores.StoreError):
            ms.update_session_handoff("win_x", {"summary": " ", "open_threads": ""})
        ms.delete_session_handoff("win_x")
        self.assertIsNone(self._row())
        with self.assertRaises(stores.StoreError) as cm:
            ms.delete_session_handoff("win_x")
        self.assertEqual(cm.exception.status_code, 404)
        with mem_db.read_conn(self.db_path) as conn:
            acts = [r[0] for r in conn.execute("SELECT action FROM audit_logs WHERE target_id='win_x' ORDER BY id")]
        self.assertEqual(acts, ["edit_session_handoff", "delete_session_handoff"])


if __name__ == "__main__":
    unittest.main()

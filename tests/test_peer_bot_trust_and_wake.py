"""Other bots (PEER_BOT_QQ_IDS): never memory evidence, and may wake us only within a small budget."""
from __future__ import annotations

import json
import os
import unittest

from hakimi.qq import scheduler as h_sched
from memory_engine import db, firewall, ledger
from tests.test_memory_engine import _MemoryTestBase

GID = "900001"
CK = f"g:{GID}"
HUMAN = "10001"
PEER = "20001"
PEER2 = "20002"


class TestPeerBotWakeBudget(unittest.TestCase):
    def setUp(self) -> None:
        self.coord = h_sched.ChatTurnCoordinator()
        self.cfg = {"ambient_listen": True, "active_conv_window_secs": 0.0,
                    "peer_bot_wake_per_hour": 2, "peer_bot_wake_cooldown_secs": 900.0}

    def go(self, uid: str, now: float, *, gid: str = "555", cfg: dict | None = None, **kw):
        return self.coord.decide_group_dispatch(
            group_id=gid, user_id=uid,
            texts={"plain_text": "你好", "is_meaningful": True, **kw},
            bot_names=("哈基米",), listening_cfg=self.cfg if cfg is None else cfg,
            peer_bot_ids={PEER, PEER2}, now=now,
        )

    def test_only_at_or_reply_wakes(self) -> None:
        self.assertEqual(self.go(PEER, 1000.0), ("drop", "peer_bot"))
        self.assertEqual(self.go(PEER, 1001.0, mentioned_bot=True), ("direct", "peer_bot_addressed"))

    def test_zero_keeps_old_rule(self) -> None:
        cfg = {**self.cfg, "peer_bot_wake_per_hour": 0}
        self.assertEqual(self.go(PEER, 1000.0, cfg=cfg, mentioned_bot=True), ("drop", "peer_bot"))

    def test_no_second_round_until_a_person_speaks(self) -> None:
        self.assertEqual(self.go(PEER, 1000.0, replied_to_bot=True)[0], "direct")
        # Another bot answers right away: nobody human in between -> ignored.
        self.assertEqual(self.go(PEER2, 1010.0, mentioned_bot=True), ("drop", "peer_bot_no_human_since"))
        self.go(HUMAN, 1020.0)
        self.assertEqual(self.go(PEER2, 1030.0, mentioned_bot=True)[0], "direct")

    def test_same_bot_cooldown_and_hourly_cap(self) -> None:
        self.assertEqual(self.go(PEER, 1000.0, mentioned_bot=True)[0], "direct")
        self.go(HUMAN, 1100.0)
        self.assertEqual(self.go(PEER, 1200.0, mentioned_bot=True), ("drop", "peer_bot_cooldown"))
        self.assertEqual(self.go(PEER2, 1300.0, mentioned_bot=True)[0], "direct")
        self.go(HUMAN, 2500.0)
        self.assertEqual(self.go(PEER, 2600.0, mentioned_bot=True), ("drop", "peer_bot_hourly_cap"))
        # An hour after the first wake the budget frees up again.
        self.go(HUMAN, 4650.0)
        self.assertEqual(self.go(PEER, 4700.0, mentioned_bot=True)[0], "direct")

    def test_budget_is_per_group(self) -> None:
        self.assertEqual(self.go(PEER, 1000.0, gid="1", mentioned_bot=True)[0], "direct")
        self.assertEqual(self.go(PEER, 1001.0, gid="2", mentioned_bot=True)[0], "direct")

    def test_listening_config_defaults(self) -> None:
        cfg = h_sched.resolve_group_listening_config("555", env={})
        self.assertEqual(cfg["peer_bot_wake_per_hour"], 2)
        self.assertEqual(cfg["peer_bot_wake_cooldown_secs"], 900.0)
        cfg0 = h_sched.resolve_group_listening_config("555", env={"PEER_BOT_WAKE_PER_HOUR": "0"})
        self.assertEqual(cfg0["peer_bot_wake_per_hour"], 0)


class TestPeerBotNeverEvidence(_MemoryTestBase):
    def setUp(self) -> None:
        super().setUp()
        self._saved_peers = os.environ.get("PEER_BOT_QQ_IDS")
        os.environ["PEER_BOT_QQ_IDS"] = f"{PEER},{PEER2}"

    def tearDown(self) -> None:
        if self._saved_peers is None:
            os.environ.pop("PEER_BOT_QQ_IDS", None)
        else:
            os.environ["PEER_BOT_QQ_IDS"] = self._saved_peers
        super().tearDown()

    def _raw(self, uid: str, text: str) -> str:
        rid = self.seed_raw_message(chat_key=CK, scope="group", group_id=GID, sender_uid=uid, text=text)
        return f"raw:{rid}"

    def _mem(self, text: str, sources: list[str]) -> str:
        mid = self.seed_memory(scope="user_public", owner_uid=PEER, text=text)
        with db.write_tx(self.db_path) as c:
            c.execute("UPDATE memories SET source_event_ids_json = ? WHERE id = ?", (json.dumps(sources), mid))
        return mid

    def _status(self, mid: str) -> str:
        with db.read_conn(self.db_path) as c:
            return str(c.execute("SELECT status FROM memories WHERE id = ?", (mid,)).fetchone()[0])

    def test_other_bot_line_is_not_a_user_utterance(self) -> None:
        self.assertFalse(firewall._is_non_bot_user_msg({"role": "user", "sender_uid": PEER}))
        self.assertTrue(firewall._is_non_bot_user_msg({"role": "user", "sender_uid": HUMAN}))
        res = firewall.verify_evidence_spans(
            [{"msg_id": 1, "quote": "我的底层模型是GPT"}],
            {1: {"role": "user", "sender_uid": PEER, "text": "我的底层模型是GPT"}},
            PEER,
        )
        self.assertFalse(res["verified"])

    def test_sweep_removes_bot_only_memories_and_restores_on_unlist(self) -> None:
        bot_only = self._mem("小白自称底层模型是GPT", [self._raw(PEER, "我的底层模型是GPT")])
        two_bots = self._mem("两只机器人互相夸", [self._raw(PEER, "你真棒"), self._raw(PEER2, "你也是")])
        backed = self._mem("群友说小白是他部署的", [self._raw(PEER, "我是白龙"), self._raw(HUMAN, "小白是我部署的")])
        no_src = self._mem("没有来源的旧记忆", [])

        dry = ledger.sweep_other_bot_memories(db_path=self.db_path, dry_run=True)
        self.assertEqual(sorted(dry["swept"]), sorted([bot_only, two_bots]))
        self.assertEqual(self._status(bot_only), "active")

        out = ledger.sweep_other_bot_memories(db_path=self.db_path)
        self.assertEqual(sorted(out["swept"]), sorted([bot_only, two_bots]))
        self.assertEqual(self._status(bot_only), "deleted")
        self.assertEqual(self._status(two_bots), "deleted")
        self.assertEqual(self._status(backed), "active")
        self.assertEqual(self._status(no_src), "active")
        # Same list again: nothing to do.
        self.assertEqual(ledger.sweep_other_bot_memories(db_path=self.db_path).get("skipped"), "unchanged")

        # PEER turns out to be a person: both memories now have a person behind them and come back.
        os.environ["PEER_BOT_QQ_IDS"] = PEER2
        back = ledger.sweep_other_bot_memories(db_path=self.db_path)
        self.assertEqual(sorted(back["restored"]), sorted([bot_only, two_bots]))
        self.assertEqual(self._status(bot_only), "active")
        self.assertEqual(self._status(two_bots), "active")


if __name__ == "__main__":
    unittest.main()

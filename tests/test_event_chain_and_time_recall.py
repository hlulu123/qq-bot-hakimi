"""Time recall (months, 第一次/上次, first meeting) and event chains (follows_id)."""
from __future__ import annotations

import datetime
import json
import os
import re
import sqlite3
import unittest
from typing import Any

from memory_engine import consolidate, db, ingest, retrieve
from tests.test_memory_engine import _MemoryTestBase

GID = "900002"
NOW = datetime.datetime(2026, 12, 18, 20, 0)


class TestTimeClues(unittest.TestCase):
    def test_month_phrases(self) -> None:
        cases = {
            "12月的事": ("2026-12-01", "2026-12-31"),
            "去年12月": ("2025-12-01", "2025-12-31"),
            "今年三月份发生了啥": ("2026-03-01", "2026-03-31"),
            "十一月": ("2026-11-01", "2026-11-30"),
        }
        for q, (start, end) in cases.items():
            tc = retrieve._extract_time_clue_extended(q, NOW)
            self.assertIsNotNone(tc, q)
            self.assertEqual((tc["start"], tc["end"]), (start, end), q)

    def test_month_without_year_after_today_means_last_year(self) -> None:
        tc = retrieve._extract_time_clue_extended("2月份", datetime.datetime(2026, 1, 10))
        self.assertEqual((tc["start"], tc["end"]), ("2025-02-01", "2025-02-28"))

    def test_day_phrases_left_to_tokenizer(self) -> None:
        tc = retrieve._extract_time_clue_extended("11月5号那天", NOW)
        self.assertEqual(tc["label"], "11月5号")
        self.assertIsNone(retrieve._extract_time_clue_extended("月底见", NOW))
        self.assertEqual(retrieve._extract_time_clue_extended("上个月", NOW)["label"], "上个月")

    def test_order_intent(self) -> None:
        self.assertEqual(retrieve._order_intent("我们第一次见面是啥时候"), "first")
        self.assertEqual(retrieve._order_intent("最早的时候"), "first")
        self.assertEqual(retrieve._order_intent("上次打赌谁赢了"), "last")
        self.assertEqual(retrieve._order_intent("最近一次吵架"), "last")
        self.assertEqual(retrieve._order_intent("今天吃啥"), "")


class _RecallBase(_MemoryTestBase):
    ENV_KEYS = ("MEMORY_EVENT_CHAIN",)

    def setUp(self) -> None:
        super().setUp()
        self._env_saved = {k: os.environ.get(k) for k in self.ENV_KEYS}
        for k in self.ENV_KEYS:
            os.environ.pop(k, None)

    def tearDown(self) -> None:
        for k, v in self._env_saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path)
        c.row_factory = sqlite3.Row
        return c

    def _link(self, later: str, earlier: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE memories SET follows_id = ? WHERE id = ?", (earlier, later))

    def _recall(self, query: str, sender: str = "10001", name: str = "阿梨") -> dict[str, Any]:
        return retrieve.build_recall_blocks(
            sender_id=sender,
            sender_name=name,
            query=query,
            is_group=True,
            group_id=GID,
            db_path=self.db_path,
            record_trace=False,
            apply_session_dedup=False,
        )


class TestEventChainWalk(_RecallBase):
    def setUp(self) -> None:
        super().setUp()
        kw = dict(scope=f"group:{GID}", owner_uid="", group_id=GID, kind="group_event", category="群活动")
        self.a = self.seed_memory(text="阿梨和阿竹打赌周末能不能跑完十公里", keywords=["打赌", "十公里"], occurred_at="2026-12-10", **kw)
        self.b = self.seed_memory(text="阿梨跑到第六公里放弃，打赌输了", keywords=["打赌", "放弃"], occurred_at="2026-12-12", **kw)
        self.c = self.seed_memory(text="阿梨请阿竹吃火锅兑现打赌", keywords=["打赌", "火锅"], occurred_at="2026-12-14", **kw)
        self._link(self.b, self.a)
        self._link(self.c, self.b)

    def test_walk_orders_causes_first(self) -> None:
        with self._conn() as c:
            nodes = retrieve.walk_event_chain(c, self.b, visible=lambda r: True)
        self.assertEqual([n["id"] for n in nodes], [self.a, self.b, self.c])

    def test_walk_survives_supersede(self) -> None:
        kw = dict(scope=f"group:{GID}", owner_uid="", group_id=GID, kind="group_event", category="群活动")
        b2 = self.seed_memory(text="阿梨跑到第六公里腿抽筋放弃，打赌输了", keywords=["打赌"], occurred_at="2026-12-12", **kw)
        with self._conn() as c:
            c.execute("UPDATE memories SET status = 'superseded', superseded_by = ? WHERE id = ?", (b2, self.b))
            nodes = retrieve.walk_event_chain(c, self.c, visible=lambda r: True)
            self.assertEqual([n["id"] for n in nodes], [self.a, b2, self.c])
            nodes = retrieve.walk_event_chain(c, b2, visible=lambda r: True)
            self.assertEqual([n["id"] for n in nodes], [self.a, b2, self.c])

    def test_walk_stops_at_hidden_node(self) -> None:
        with self._conn() as c:
            nodes = retrieve.walk_event_chain(c, self.c, visible=lambda r: r["id"] != self.b)
        self.assertEqual([n["id"] for n in nodes], [self.c])

    def test_recall_renders_chain_in_order(self) -> None:
        res = self._recall("阿梨那次打赌输了是怎么回事")
        chain = [ln for ln in res["l2_block"].splitlines() if "[前后经过]" in ln]
        self.assertEqual(len(chain), 1, res["l2_block"])
        line = chain[0]
        self.assertLess(line.index("十公里"), line.index("第六公里"))
        self.assertLess(line.index("第六公里"), line.index("火锅"))
        self.assertIn("12月10日", line)
        self.assertEqual(res["gate_info"].get("event_chains"), 1)
        via = {s["id"] for s in res["selected"] if s.get("via") == "event_chain"}
        self.assertTrue(via)

    def test_chain_replaces_single_lines_of_its_steps(self) -> None:
        res = self._recall("阿梨那次打赌输了是怎么回事")
        body = [ln for ln in res["l2_block"].splitlines() if ln.startswith("- ")]
        self.assertEqual(sum("第六公里" in ln for ln in body), 1, res["l2_block"])

    def test_switch_off(self) -> None:
        os.environ["MEMORY_EVENT_CHAIN"] = "0"
        res = self._recall("阿梨那次打赌输了是怎么回事")
        self.assertNotIn("[前后经过]", res["l2_block"])

    def test_chain_skips_other_group(self) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE memories SET scope = 'group:777777', group_id = '777777' WHERE id = ?", (self.a,)
            )
        res = self._recall("阿梨那次打赌输了是怎么回事")
        self.assertNotIn("十公里", res["l2_block"])

    def test_retro_question_drops_joke_steps(self) -> None:
        with self._conn() as c:
            c.execute("UPDATE memories SET kind = 'joke' WHERE id = ?", (self.c,))
        res = self._recall("阿梨打赌输了的前因后果")
        line = next((ln for ln in res["l2_block"].splitlines() if "[前后经过]" in ln), "")
        self.assertIn("十公里", line)
        self.assertNotIn("火锅", line)


class TestOrdinalRecall(_RecallBase):
    def setUp(self) -> None:
        super().setUp()
        kw = dict(scope="user_public", owner_uid="10001", group_id=GID, kind="episodic", category="经历")
        self.old = self.seed_memory(text="阿梨第一回去爬泰山，半路下雨", keywords=["爬山", "泰山"], occurred_at="2026-11-02", **kw)
        self.mid = self.seed_memory(text="阿梨去爬黄山看日出", keywords=["爬山", "黄山"], occurred_at="2026-11-20", **kw)
        self.new = self.seed_memory(text="阿梨周末爬了香山", keywords=["爬山", "香山"], occurred_at="2026-12-13", **kw)

    def _first_line(self, res: dict[str, Any]) -> str:
        return next(ln for ln in res["l2_block"].splitlines() if ln.startswith("- "))

    def test_first_time_leads_with_earliest(self) -> None:
        res = self._recall("我第一次爬山是去哪")
        self.assertEqual(res["gate_info"].get("ordinal_pick"), self.old)
        line = self._first_line(res)
        self.assertIn("泰山", line)
        self.assertIn("2026-11-02", line)
        self.assertIn("能查到的最早一条", line)

    def test_last_time_leads_with_latest(self) -> None:
        res = self._recall("我上次爬山是哪座")
        self.assertEqual(res["gate_info"].get("ordinal_pick"), self.new)
        self.assertIn("香山", self._first_line(res))

    def test_last_time_prefers_askers_own_memory(self) -> None:
        self.seed_memory(
            scope="user_public", owner_uid="10002", group_id=GID, kind="episodic", category="经历",
            text="阿竹昨天去爬了紫金山", keywords=["爬山", "紫金山"], occurred_at="2026-12-17",
        )
        res = self._recall("我上次爬山是哪座")
        self.assertEqual(res["gate_info"].get("ordinal_pick"), self.new)

    def test_first_person_period_question_returns_own_events(self) -> None:
        self.seed_memory(
            scope="user_public", owner_uid="10002", group_id=GID, kind="episodic", category="经历",
            text="阿竹十一月底换了新工作", keywords=["换工作"], occurred_at="2026-11-25",
        )
        self.seed_memory(
            scope="user_public", owner_uid="10001", group_id=GID, kind="stable", category="学历",
            text="阿梨本科学的是土木", keywords=["土木"], occurred_at="2026-11-21",
        )
        res = retrieve.build_recall_blocks(
            sender_id="10001", sender_name="阿梨", query="哈基米 11月的时候我在干嘛", is_group=True,
            group_id=GID, db_path=self.db_path, record_trace=False, apply_session_dedup=False,
            now_ts=int(datetime.datetime(2026, 12, 18, 20, 0, tzinfo=db.TZ_CN).timestamp()),
        )
        ids = [s["id"] for s in res["selected"]]
        self.assertIn(self.old, ids)
        self.assertIn(self.mid, ids)
        self.assertNotIn("阿竹", res["l2_block"])
        self.assertNotIn("土木", res["l2_block"])

    def test_first_meeting_from_profile(self) -> None:
        first_seen = int(datetime.datetime(2026, 11, 24, 10, 0, tzinfo=db.TZ_CN).timestamp())
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO profiles(profile_key, scope, entity_id, nicknames_json, first_seen_ts, "
                "last_seen_ts, updated_at) VALUES ('user_public:10001', 'user_public', '10001', '[]', ?, ?, ?)",
                (first_seen, first_seen, first_seen),
            )
        res = self._recall("我们第一次见面是什么时候")
        self.assertIn("2026-11-24", res["l2_block"])
        self.assertIn("最早见到", res["l2_block"])


class TestFirstMeetSubject(_RecallBase):
    """"青禾第一次和你聊天是什么时候" asks about 青禾, not about whoever asks."""

    DAYS = {"10001": ("阿梨", (2026, 11, 24)), "10002": ("青禾", (2026, 12, 3)), "10003": ("月见(原小灰猫)", (2026, 12, 8))}

    def setUp(self) -> None:
        super().setUp()
        with self._conn() as c:
            for uid, (nick, ymd) in self.DAYS.items():
                self._add_member(c, uid, nick, ymd, [GID])

    def _add_member(self, c: sqlite3.Connection, uid: str, nick: str, ymd: tuple, groups: list, member: bool = True) -> None:
        ts = int(datetime.datetime(*ymd, 10, 0, tzinfo=db.TZ_CN).timestamp())
        c.execute(
            "INSERT OR REPLACE INTO profiles(profile_key, scope, entity_id, nicknames_json, seen_groups_json, "
            "first_seen_ts, last_seen_ts, updated_at) VALUES (?, 'user_public', ?, ?, ?, ?, ?, ?)",
            (f"user_public:{uid}", uid, json.dumps([nick], ensure_ascii=False), json.dumps(groups), ts, ts, ts),
        )
        if member:
            c.execute("INSERT OR REPLACE INTO group_members VALUES (?, ?, ?)", (GID, uid, ts))

    def _met(self, query: str, **kw: Any) -> list[str]:
        return re.findall(r"\[(\S+?)·能查到的最早记录\] 我最早见到(\S+?)\(", self._recall(query, **kw)["l2_block"])

    def test_named_member_is_the_subject(self) -> None:
        for q in (
            "青禾第一次和你聊天是什么时候",
            "你和青禾第一次见面是什么时候",
            "你还记得你和青禾第一次同台的时候吗",
            "你还记得青禾第一次进群是哪天吗",
            "我想知道青禾第一次进群是什么时候",
            "哈基米和青禾第一次聊天是什么时候",
            "你最早是什么时候认识青禾的",
        ):
            self.assertEqual(self._met(q), [("2026-12-03", "青禾")], q)

    def test_nickname_without_its_bracket_suffix(self) -> None:
        self.assertEqual(self._met("月见第一次进群是什么时候"), [("2026-12-08", "月见")])

    def test_asker_is_the_subject(self) -> None:
        for q in (
            "我们第一次见面是什么时候", "我第一次进群是哪天", "哈基米 我第一次和你聊天是什么时候",
            "第一次见面是什么时候", "阿梨第一次进群是什么时候", "你第一次见到我是什么时候",
        ):
            self.assertEqual(self._met(q), [("2026-11-24", "阿梨")], q)

    def test_no_date_when_the_record_cannot_answer(self) -> None:
        for q in (
            "你还记得我和青禾第一次聊天的时候吗",   # between two members, the bot was not a party
            "青禾和月见第一次聊天是什么时候",
            "青禾和月见第一次同台是什么时候",
            "青禾第一次认识月见是什么时候",
            "小明第一次进群是什么时候",             # nobody here has that name
            "我和小明第一次见面是什么时候",
            "我第一次部署你的时候遇到了什么问题",   # not a question about meeting
            "我第一次见到下雪是什么时候",
        ):
            self.assertEqual(self._met(q), [], q)

    def test_member_of_another_group_stays_unknown(self) -> None:
        with self._conn() as c:
            self._add_member(c, "10009", "阿竹", (2026, 11, 1), ["777777"], member=False)
        self.assertEqual(self._met("阿竹第一次和你聊天是什么时候"), [])

    def test_date_from_another_group_is_not_told(self) -> None:
        with self._conn() as c:
            self._add_member(c, "10008", "阿松", (2026, 11, 1), ["777777", GID])
            ts = int(datetime.datetime(2026, 12, 9, 9, 0, tzinfo=db.TZ_CN).timestamp())
            c.execute(
                "INSERT INTO raw_messages(chat_key, scope, group_id, sender_uid, sender_name, text, ts) "
                "VALUES (?, ?, ?, '10008', '阿松', '大家好', ?)", (f"g:{GID}", f"group:{GID}", GID, ts),
            )
        self.assertEqual(self._met("阿松第一次进群是什么时候"), [("2026-12-09", "阿松")])

    def test_private_chat_does_not_tell_about_others(self) -> None:
        res = retrieve.build_recall_blocks(
            sender_id="10001", sender_name="阿梨", query="青禾第一次和你聊天是什么时候", is_group=False,
            db_path=self.db_path, record_trace=False, apply_session_dedup=False,
        )
        self.assertNotIn("最早见到", res["l2_block"])


class TestOrdinalTopic(_RecallBase):
    """"最近一条" must be about what was asked, not just about the same person."""

    def setUp(self) -> None:
        super().setUp()
        with self._conn() as c:
            for uid, nick in (("10001", "阿梨"), ("10002", "阿竹")):
                c.execute(
                    "INSERT OR REPLACE INTO profiles(profile_key, scope, entity_id, nicknames_json) "
                    "VALUES (?, 'user_public', ?, ?)", (f"user_public:{uid}", uid, json.dumps([nick], ensure_ascii=False)),
                )
                c.execute("INSERT OR REPLACE INTO group_members VALUES (?, ?, 1)", (GID, uid))
        self.kw = dict(scope="user_public", owner_uid="10002", group_id=GID, kind="episodic", category="经历")
        self.old = self.seed_memory(
            text="阿竹给哈基米做了版本更新，新增表情包", keywords=["阿竹", "哈基米", "更新"], occurred_at="2026-12-03", **self.kw)
        self.upd = self.seed_memory(
            text="阿竹在群里宣布哈基米更新完成", keywords=["阿竹", "哈基米", "更新"], occurred_at="2026-12-08", **self.kw)
        self.repo = self.seed_memory(
            text="阿竹账号被封，解封后忘了更新仓库", keywords=["阿竹", "解封"], occurred_at="2026-12-15", **self.kw)
        self.exam = self.seed_memory(
            text="阿竹早上参加考试", keywords=["阿竹", "考试"], occurred_at="2026-12-18", **self.kw)

    def test_latest_is_the_latest_on_topic(self) -> None:
        res = self._recall("阿竹上次更新哈基米是什么时候")
        self.assertEqual(res["gate_info"].get("ordinal_pick"), self.upd, res["l2_block"])
        line = next(ln for ln in res["l2_block"].splitlines() if "最近一条" in ln)
        self.assertIn("2026-12-08", line)

    def test_no_label_when_nothing_matches_the_topic(self) -> None:
        res = self._recall("阿竹上次爬山是什么时候")
        self.assertEqual(res["gate_info"].get("ordinal_pick"), "")
        self.assertNotIn("最近一条", res["l2_block"])

    def test_name_alone_still_picks_the_latest(self) -> None:
        self.assertEqual(self._recall("阿竹上次说了啥")["gate_info"].get("ordinal_pick"), self.exam)

    def test_own_question_never_labels_someone_elses_memory(self) -> None:
        res = self._recall("我上次更新仓库是什么时候")
        self.assertEqual(res["gate_info"].get("ordinal_pick"), "", res["l2_block"])


class TestOwnPastQuestion(_RecallBase):
    """"我之前额度的事后来怎么样了" is about the asker, and about what came next."""

    def setUp(self) -> None:
        super().setUp()
        other = dict(scope="user_public", owner_uid="10002", group_id=GID, kind="episodic", category="订阅")
        self.seed_memory(text="阿竹之前薅的账号额度两天就用完了", keywords=["阿竹", "额度"], occurred_at="2026-12-16", **other)
        self.seed_memory(text="阿竹觉得套餐额度很充足", keywords=["阿竹", "额度"], occurred_at="2026-12-17", **other)
        own = dict(scope="user_public", owner_uid="10001", group_id=GID, kind="episodic", category="技术")
        self.plain = self.seed_memory(text="阿梨想写个查额度的插件", keywords=["阿梨", "查额度"], occurred_at="2026-12-06", **own)
        self.a = self.seed_memory(text="阿梨一天用掉一成额度", keywords=["阿梨", "Pro周额度"], occurred_at="2026-12-04", **own)
        self.b = self.seed_memory(text="阿梨改完逻辑，额度还剩七成", keywords=["阿梨", "Pro额度"], occurred_at="2026-12-05", **own)
        self._link(self.b, self.a)

    def test_own_chain_comes_first(self) -> None:
        res = self._recall("我之前额度的事后来怎么样了")
        first = next(ln for ln in res["l2_block"].splitlines() if ln.startswith("- "))
        self.assertIn("[前后经过]", first, res["l2_block"])
        self.assertLess(first.index("一成额度"), first.index("还剩七成"))
        self.assertNotIn("阿竹", res["l2_block"])

    def test_own_first_without_chains(self) -> None:
        os.environ["MEMORY_EVENT_CHAIN"] = "0"
        res = self._recall("我之前额度的事后来怎么样了")
        self.assertEqual(res["selected"][0]["owner_uid"], "10001")

    def test_question_about_someone_else_is_left_alone(self) -> None:
        for q in ("我记得阿竹之前额度的事后来怎么样了", "额度的事后来怎么样了", "我之前也觉得额度很少"):
            self.assertNotIn("own_question", self._recall(q)["gate_info"], q)


class TestFollowsRefConsolidation(_MemoryTestBase):
    def _run(self, follows_target_text: str, target_kind: str) -> tuple[str, str]:
        now = db.now_ts()
        prev = self.seed_memory(
            scope="dm:10001",
            owner_uid="10001",
            kind=target_kind,
            category="经历",
            text=follows_target_text,
            keywords=["打赌", "十公里"],
            occurred_at="2026-12-10",
        )
        r = ingest.record_message(
            chat_key="dm:10001",
            role="user",
            text="打赌输了，十公里只跑了六公里，我请他吃了火锅",
            sender_uid="10001",
            sender_name="星辰",
            is_group=False,
            ts=now,
            db_path=self.db_path,
        )

        def llm(prompt: str) -> dict[str, Any]:
            m = re.search(r"\[(M\d+)\][^\n]*" + re.escape(follows_target_text[:6]), prompt)
            return {
                "window_handoff": {"summary": "星辰打赌输了请吃火锅", "open_threads": ""},
                "ops": [
                    {
                        "op": "add",
                        "scope_type": "dm",
                        "owner_uid": "10001",
                        "kind": "episodic",
                        "category": "经历",
                        "text": "星辰十公里只跑了六公里，打赌输了请对方吃火锅",
                        "keywords": ["打赌", "火锅"],
                        "occurred_at": "2026-12-12",
                        "pragmatic_mode": "literal_assertion",
                        "evidence_spans": [{"msg_id": r["msg_id"], "quote": "我请他吃了火锅"}],
                        "follows_ref": m.group(1) if m else "M99",
                    }
                ],
                "relations": [],
            }

        res = consolidate.consolidate_window("dm:10001", db_path=self.db_path, llm_fn=llm, now_ts=now + 5)
        self.assertEqual(res["added"], 1, res)
        with sqlite3.connect(self.db_path) as c:
            row = c.execute(
                "SELECT follows_id FROM memories WHERE text LIKE '%请对方吃火锅%' AND status = 'active'"
            ).fetchone()
        return prev, str(row[0])

    def test_follows_ref_links_new_memory(self) -> None:
        prev, follows = self._run("星辰和朋友打赌周末跑完十公里", "episodic")
        self.assertEqual(follows, prev)

    def test_follows_ref_to_stable_trait_is_refused(self) -> None:
        _, follows = self._run("星辰平时喜欢打赌，常说十公里小意思", "stable")
        self.assertEqual(follows, "")

    def test_link_problem_rules(self) -> None:
        g = {"id": "a", "status": "active", "kind": "group_event", "scope": f"group:{GID}", "group_id": GID, "owner_uid": ""}
        u_same_group = {"id": "b", "status": "active", "kind": "episodic", "scope": "user_public", "group_id": GID, "owner_uid": "1"}
        u_other = {"id": "c", "status": "active", "kind": "episodic", "scope": "user_public", "group_id": "", "owner_uid": "2"}
        dm = {"id": "d", "status": "active", "kind": "episodic", "scope": "dm:1", "group_id": "", "owner_uid": "1"}
        self.assertEqual(consolidate._event_link_problem(g, u_same_group), "")
        self.assertEqual(consolidate._event_link_problem(g, u_other), "scope_mismatch")
        self.assertEqual(consolidate._event_link_problem(dm, u_same_group), "scope_mismatch")
        self.assertEqual(consolidate._event_link_problem(g, g), "self")
        self.assertEqual(consolidate._event_link_problem({**g, "status": "archived"}, u_same_group), "target_not_live")


if __name__ == "__main__":
    unittest.main()

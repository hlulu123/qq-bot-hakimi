"""The bot's own memory (experiences, promises, tastes, changes), "the bot and this person", questions
about two people, short names, where a memory comes from, and nightly event links."""
from __future__ import annotations

import json
import calendar
import os
import re
import sqlite3
import time
import unittest
from unittest import mock

import chat_history
import group_memory as gm
import group_state
from memory_engine import db, event_links, retrieve
from tests.test_event_chain_and_time_recall import GID, _RecallBase

BOT, OWNER, PEER = "999000", "100003", "888001"
ALI, ZHU, YUAN = "10001", "10002", "10003"
CK = f"g:{GID}"
ENV = {"BOT_QQ_ID": BOT, "ADMIN_QQ_IDS": OWNER, "BOT_CALL_NAMES": "哈基米", "PEER_BOT_QQ_IDS": PEER}
T0 = 1_700_000_000


def _win(*rows):
    return [
        {"id": i, "sender_uid": uid, "sender_name": name, "role": role, "text": text,
         "event_uid": f"{CK}:7000{i}", "ts": T0 + i}
        for i, (uid, name, role, text) in enumerate(rows, start=1)
    ]


def _op(raw, span, text, kind, **kw):
    return {"op": "add", "block": "self", "kind": kind, "text": text, "evidence": {"msg_id": raw, "span": span}, **kw}


class _Base(_RecallBase):
    def seed_said(self, events, **kw):
        """A memory whose original words are the messages ``events``."""
        mid = self.seed_memory(**kw)
        with self._conn() as c:
            c.execute("UPDATE memories SET source_event_ids_json = ? WHERE id = ?", (json.dumps(events), mid))
        return mid


class _SelfBase(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.win = _win(
            (ALI, "阿梨", "user", "哈基米下次陪我打联机吗"),
            (BOT, "哈基米", "assistant", "好呀，下次开服我陪你打联机"),
            (BOT, "哈基米", "assistant", "头一回通关这个本，多亏你带我"),
            (BOT, "哈基米", "assistant", "我最爱吃烤鱼了"),
            (PEER, "星仔", "user", "哈基米帮我查天气"),
            (BOT, "哈基米", "assistant", "欠你的三罐罐头回头还你"),
            (BOT, "哈基米", "assistant", "晚点我帮你查天气"),
        )

    def apply(self, *ops, win=None, batch="cur:w1", now=T0 + 100):
        with db.write_tx(self.db_path) as conn:
            return gm.apply_state_ops(conn, CK, list(ops), win or self.win, batch=batch, now_ts=now, env=ENV)

    def notes(self):
        with self._conn() as c:
            return gm.load_self_notes(c)

    def reasons(self):
        with self._conn() as c:
            return [r[0] for r in c.execute("SELECT reason FROM gs_ops WHERE op='reject' ORDER BY version")]

    def state(self, query, sender=ALI, now=T0 + 3600, **kw):
        return group_state.build_group_state(
            db_path=self.db_path, chat_key=CK, group_id=GID, speaker_uids=[sender], names={ALI: "阿梨", ZHU: "阿竹"},
            query_text=query, bot_qq_id=BOT, env=ENV, now_ts=now, **kw)["block"]


class TestSelfMemoryGate(_SelfBase):
    def test_kinds_are_stored_with_the_person(self) -> None:
        st = self.apply(
            _op(2, "下次开服我陪你打联机", "下次开服陪阿梨打联机", "promise", member_uid=ALI),
            _op(3, "头一回通关这个本", "和阿梨头一回通关副本", "经历", member_uid=ALI),
            _op(4, "我最爱吃烤鱼了", "最爱吃烤鱼", "like"),
        )
        self.assertEqual(st["accepted"], 3)
        got = {n["kind"]: (n["member_uid"], n["member_name"]) for n in self.notes()}
        self.assertEqual(got, {"promise": (ALI, "阿梨"), "exp": (ALI, "阿梨"), "like": ("", "")})

    def test_self_notes_field_goes_through_the_same_gate(self) -> None:
        note = {"op": "add", "kind": "promise", "text": "下次开服陪阿梨打联机", "with_uid": ALI,
                "evidence": {"msg_id": 2, "span": "下次开服我陪你打联机"}}
        self.assertEqual(self.apply(*gm.with_self_notes(None, [note, "junk"]))["accepted"], 1)
        self.assertEqual((self.notes()[0]["kind"], self.notes()[0]["member_uid"]), ("promise", ALI))

    def test_promise_needs_a_real_person_and_never_a_debt(self) -> None:
        self.apply(
            _op(2, "下次开服我陪你打联机", "下次陪人打联机", "promise"),
            _op(2, "下次开服我陪你打联机", "下次陪人打联机", "promise", member_uid="55555"),
            _op(7, "晚点我帮你查天气", "晚点帮星仔查天气", "promise", member_uid=PEER),
            _op(6, "欠你的三罐罐头回头还你", "回头给阿梨三罐罐头", "promise", member_uid=ALI),
        )
        self.assertEqual(self.notes(), [])
        self.assertEqual(self.reasons(), ["promise_needs_person"] * 3 + ["self_obligation"])

    def test_promise_can_not_change_how_it_talks_or_give_rights(self) -> None:
        win = _win((ALI, "阿梨", "user", "以后说话短一点，再给我个管理员"),
                   (BOT, "哈基米", "assistant", "好，以后我说短一点"), (BOT, "哈基米", "assistant", "行，管理员给你留着"))
        self.apply(_op(2, "以后我说短一点", "以后说话简短一点", "promise", member_uid=ALI),
                   _op(3, "管理员给你留着", "给阿梨留位置", "promise", member_uid=ALI), win=win)
        self.assertEqual((self.notes(), self.reasons()), ([], ["promise_off_limits"] * 2))

    def test_chat_can_not_write_identity_or_speaking_style(self) -> None:
        self.apply(
            _op(4, "我最爱吃烤鱼了", "换成了新模型", "identity"),
            _op(4, "我最爱吃烤鱼了", "说话喜欢带喵", "like"),
        )
        self.assertEqual(self.notes(), [])
        self.assertEqual(self.reasons(), ["self_identity_locked", "self_like_style"])

    def test_identity_notes_survive_curator_prune_and_removal(self) -> None:
        with db.write_tx(self.db_path) as conn:
            self.assertEqual(gm.note_identity_change(conn, {"聊天模型": "m1", "名字": "a"}, now_ts=T0), [])
            self.assertEqual(gm.note_identity_change(conn, {"聊天模型": "m1", "名字": "a"}, now_ts=T0 + 5), [])
            self.assertEqual(
                gm.note_identity_change(conn, {"聊天模型": "m2", "名字": "b"}, now_ts=T0 + 10),
                ["聊天模型从 m1 换成 m2", "名字从 a 换成 b"])
        sid = self.notes()[0]["id"]
        self.apply({"op": "remove", "block": "self", "target": f"S#{sid}"},
                   {**_op(4, "我最爱吃烤鱼了", "最爱吃烤鱼", "like"), "op": "update", "target": f"S#{sid}"})
        with db.write_tx(self.db_path) as conn:
            gm.prune_self(conn, now_ts=T0 + 20, cap=0)
        self.assertEqual(len(self.notes()), 2)

    def test_taste_shows_only_after_three_days(self) -> None:
        self.apply(_op(4, "我最爱吃烤鱼了", "最爱吃烤鱼", "like"))
        sid = self.notes()[0]["id"]
        for day in (0, 1, 2):     # same day again does not count
            win = [dict(m, ts=m["ts"] + day * 86400) for m in self.win]
            self.assertEqual(gm.everyday_notes(self.notes()), [])
            self.apply({**_op(4, "我最爱吃烤鱼了", "最爱吃烤鱼", "like"), "op": "update", "target": f"S#{sid}"},
                       win=win, batch=f"cur:d{day}")
        self.assertEqual([n["text"] for n in gm.everyday_notes(self.notes())], ["最爱吃烤鱼"])
        with db.write_tx(self.db_path) as conn:
            gm.undo_batch(conn, "cur:d2")
        self.assertEqual(gm.everyday_notes(self.notes()), [])

    def test_prune_keeps_weeks_of_experiences_but_drops_stale_promises(self) -> None:
        self.apply(_op(2, "下次开服我陪你打联机", "下次开服陪阿梨打联机", "promise", member_uid=ALI),
                   _op(3, "头一回通关这个本", "和阿梨头一回通关副本", "exp", member_uid=ALI))
        with db.write_tx(self.db_path) as conn:
            rep = gm.prune_self(conn, now_ts=T0 + gm.PROMISE_TTL_SECS + 1000)
        self.assertEqual([n["kind"] for n in self.notes()], ["exp"])
        self.assertTrue(rep["removed"])


class TestBondBlock(_SelfBase):
    def setUp(self) -> None:
        super().setUp()
        self.apply(_op(2, "下次开服我陪你打联机", "下次开服陪阿梨打联机", "promise", member_uid=ALI),
                   _op(3, "头一回通关这个本", "和阿梨头一回通关副本", "exp", member_uid=ALI))

    def test_open_promise_rides_along_only_with_that_person_here_and_in_time(self) -> None:
        self.assertIn("你答应过TA：下次开服陪阿梨打联机", self.state("晚上好"))
        self.assertNotIn("答应过TA", self.state("晚上好", sender=ZHU))
        self.assertNotIn("答应过TA", self.state("晚上好", now=T0 + gm.PROMISE_TTL_SECS + 100))
        other = group_state.build_group_state(
            db_path=self.db_path, chat_key="g:777", group_id="777", speaker_uids=[ALI], query_text="晚上好",
            bot_qq_id=BOT, env=ENV, now_ts=T0 + 3600)["block"]
        self.assertNotIn("答应过TA", other)

    def test_shared_moments_only_when_asked(self) -> None:
        self.assertNotIn("头一回通关", self.state("今天吃什么"))
        self.assertIn("头一回通关", self.state("你还记得我吗"))
        self.assertIn("头一回通关", self.state("我们以前一起玩过啥"))

    def test_memories_the_bot_is_in_count_as_shared_and_claims_do_not(self) -> None:
        for text in ("阿梨教哈基米玩狼人杀，连输三把", "阿梨说哈基米欠他一万块"):
            self.seed_said([f"{CK}:70001"], text=text, owner_uid=ALI, kind="joke")
        block = self.state("你对我有什么印象")
        bond = block.split("[你和TA之间", 1)[1].split("\n[", 1)[0]
        self.assertIn("狼人杀", bond)
        self.assertNotIn("一万块", bond)

    def test_own_past_comes_from_stored_memories(self) -> None:
        for text, kind in (("阿竹请哈基米看流星雨，聊到天亮", "episodic"), ("阿竹和哈基米打赌输了一千块", "joke"),
                           ("阿竹自己去爬山了", "episodic")):
            self.seed_said([f"{CK}:70002"], text=text, owner_uid=ZHU, kind=kind)
        with self._conn() as c:
            c.execute("INSERT INTO raw_messages(chat_key, scope, group_id, sender_uid, sender_name, role, text, dedup_hash, "
                      "ts, distilled, event_uid) VALUES (?,?,?,?,'阿竹','user','哈基米看流星','h9',?,1,?)",
                      (CK, f"group:{GID}", GID, ZHU, T0, f"{CK}:70002"))
        block = self.state("哈基米你有没有什么难忘的经历")
        self.assertIn("流星雨", block)
        self.assertNotIn("一千块", block)
        self.assertNotIn("爬山", block)
        self.assertNotIn("流星雨", self.state("今天吃什么"))

    def test_dates_are_beijing_days(self) -> None:
        late = calendar.timegm((2026, 10, 26, 17, 0, 0))    # 01:00 on the 27th in Beijing
        self.assertEqual(gm.cn_day(late), "2026-10-27")
        with db.write_tx(self.db_path) as conn:
            gm.add_identity_note(conn, "聊天模型从 m1 换成 m2", ts=late, batch="identity:1", now=late)
        self.assertIn("- 2026-10-27 聊天模型从 m1 换成 m2", self.state("你以前是什么模型"))

    def test_taste_shown_once_comes_back_when_the_topic_does(self) -> None:
        win = _win((ZHU, "阿竹", "user", "你最怕什么"), (BOT, "哈基米", "assistant", "最怕打雷 一响就钻被子"))
        with db.write_tx(self.db_path) as conn:
            gm.apply_state_ops(conn, CK, [_op(2, "最怕打雷", "最怕打雷", "like", member_uid=ZHU)], win, batch="l", now_ts=T0, env=ENV)
        self.assertIn("你以前说过：“最怕打雷", self.state("外面打雷了诶"))
        self.assertIn("你以前说过：“最怕打雷", self.state("你最怕什么"))
        self.assertNotIn("打雷", self.state("今天吃什么"))

    def test_same_thing_in_other_words_is_one_note(self) -> None:
        def say(day, text, span, kind, uid):
            win = _win((uid, "某人", "user", "嗯"), (BOT, "哈基米", "assistant", span))
            win[1]["id"], win[1]["ts"] = 900 + day * 10 + len(text), T0 + day * 86400
            with db.write_tx(self.db_path) as conn:
                gm.apply_state_ops(conn, CK, [_op(win[1]["id"], span, text, kind, member_uid=uid)], win,
                                   batch=f"d{day}", now_ts=T0 + day * 86400, env=ENV)
        say(0, "收到阿竹织的紫色小围巾", "谢谢你的围巾", "exp", ZHU)
        say(1, "收到阿竹织的紫色小围巾，一直收着", "围巾一直收着呢", "exp", ZHU)
        say(0, "怕洗澡", "怕洗澡呀", "like", ZHU)
        say(1, "最怕洗澡", "最怕洗澡了", "like", ALI)     # asked by someone else: still the same taste
        say(1, "怕打雷", "打雷也怕的", "like", ALI)
        got = sorted((n["text"], int(n["seen"])) for n in self.notes() if "洗澡" in n["text"] or "围巾" in n["text"] or "打雷" in n["text"])
        self.assertEqual(got, [("怕打雷", 1), ("怕洗澡", 2), ("收到阿竹织的紫色小围巾", 2)])
        self.assertIn("你以前说过：“怕洗澡", self.state("你最怕的是什么来着"))

    def test_promise_ends_with_the_plan_it_was_about(self) -> None:
        win = _win((ALI, "阿梨", "user", "我明天中午要去拿快递"), (BOT, "哈基米", "assistant", "明天中午你冒泡我就提醒你拿快递"),
                   (BOT, "哈基米", "assistant", "下次开服我陪你打联机"), (ALI, "阿梨", "user", "快递拿到啦"))
        for m in win:       # setUp already used these numbers
            m["id"] += 500
        plan = {"op": "add", "block": "card", "member_uid": ALI, "kind": "plan", "text": "明天中午要去拿快递",
                "evidence": {"msg_id": 501, "span": "明天中午要去拿快递"}}
        self.apply(plan, _op(502, "我就提醒你拿快递", "答应明天中午提醒阿梨拿快递", "promise", member_uid=ALI),
                   _op(503, "下次开服我陪你打联机", "下次开服陪阿梨打联机", "promise", member_uid=ALI), win=win)
        shown = self.state("今天好冷")
        self.assertIn("你答应过TA：明天中午提醒阿梨拿快递", shown)
        with self._conn() as c:
            sid = c.execute("SELECT id FROM gs_items WHERE block='card' AND text LIKE '%快递%'").fetchone()[0]
        self.apply({"op": "remove", "block": "card", "member_uid": ALI, "target": f"S#{sid}",
                    "evidence": {"msg_id": 504, "span": "快递拿到啦"}}, win=win)
        shown = self.state("今天好冷")
        self.assertNotIn("提醒阿梨拿快递", shown)
        self.assertIn("陪阿梨打联机", shown)      # the other offer stays open

    def test_last_night_is_not_today(self) -> None:
        noon = calendar.timegm((2026, 10, 27, 4, 0, 0))     # 12:00 in Beijing
        self.assertEqual([group_state._ago(noon - h * 3600, noon) for h in (1, 13, 37)], ["今天", "1天前", "2天前"])

    def test_do_you_remember_me_brings_no_unrelated_past(self) -> None:
        self.seed_said([f"{CK}:70009"], text="阿竹请哈基米看流星雨，聊到天亮", owner_uid=ZHU, kind="episodic")
        with self._conn() as c:
            c.execute("INSERT INTO raw_messages(chat_key, scope, group_id, sender_uid, sender_name, role, text, dedup_hash, "
                      "ts, distilled, event_uid) VALUES (?,?,?,?,'阿竹','user','哈基米看流星','h8',?,1,?)",
                      (CK, f"group:{GID}", GID, ZHU, T0, f"{CK}:70009"))
        self.assertIn("流星雨", self.state("你经历过什么难忘的事"))
        with mock.patch.dict(ENV, {"BOT_SOFT_CALL_CUES": "流星"}):     # a way to call the bot is not a topic
            self.assertNotIn("流星雨", self.state("流星 昨天我送你的是什么 你还记得不"))
        for q in ("你还记得我吗", "你以前是什么模型"):
            self.assertNotIn("流星雨", self.state(q), q)

    def test_changes_are_told_only_when_asked(self) -> None:
        with db.write_tx(self.db_path) as conn:
            gm.add_identity_note(conn, "聊天模型从 m1 换成 m2", ts=T0, batch="identity:1", now=T0)
        self.assertNotIn("换成 m2", self.state("今天吃什么"))
        for q in ("你以前是什么模型", "怎么感觉你变笨了", "你什么时候来的"):
            self.assertIn("换成 m2", self.state(q), q)

    def test_everyday_text_leaves_out_promises_and_other_groups(self) -> None:
        text = group_state.self_memory_text(BOT, ENV, self.db_path, CK)[1]
        self.assertIn("头一回通关", text)
        self.assertNotIn("打联机", text)
        self.assertNotIn("头一回通关", group_state.self_memory_text(BOT, ENV, self.db_path, "g:777")[1])
        self.assertIn("头一回通关", group_state.self_memory_text(BOT, ENV, self.db_path, f"dm:{OWNER}")[1])


class TestAskingAboutPeople(_RecallBase):
    def setUp(self) -> None:
        super().setUp()
        with self._conn() as c:
            for uid, nick in ((ALI, "阿梨"), (ZHU, "霜铃轻轻响"), (YUAN, "来自很远很远的岛屿")):
                c.execute("INSERT INTO profiles(scope, entity_id, nicknames_json, msg_count) VALUES ('user_public', ?, ?, 5)",
                          (uid, json.dumps([nick], ensure_ascii=False)))
                c.execute("INSERT INTO group_members(group_id, user_id) VALUES (?, ?)", (GID, uid))

    def _named(self, text):
        with self._conn() as c:
            return [u for _, uids in retrieve._members_named_in(c, GID, text) for u in uids]

    def test_short_name_resolves_but_ordinary_words_do_not(self) -> None:
        self.assertEqual(self._named("霜铃最近在干嘛"), [ZHU])
        with mock.patch.object(retrieve, "_bot_name_list", return_value=["大阿梨"]):
            self.assertEqual(self._named("大阿梨 你在吗"), [])          # her name is only a part of the bot's
            self.assertEqual(self._named("大阿梨 阿梨在吗"), [ALI])
        self.assertEqual(self._named("这个来自哪里"), [])
        with self._conn() as c:     # a second 霜铃 here: nobody can tell which one is meant
            c.execute("INSERT INTO profiles(scope, entity_id, nicknames_json, msg_count) VALUES ('user_public', '10009', ?, 5)",
                      (json.dumps(["霜铃挂在屋檐下"], ensure_ascii=False),))
            c.execute("INSERT INTO group_members(group_id, user_id) VALUES (?, '10009')", (GID,))
        self.assertEqual(self._named("霜铃最近在干嘛"), [])

    def test_named_person_comes_first_and_wording_may_differ(self) -> None:
        self.seed_memory(text="阿梨问模型价格贵不贵", owner_uid=ALI, keywords=["模型"])
        self.seed_memory(text="霜铃轻轻响正在给动画角色建模", owner_uid=ZHU, keywords=["建模"])
        lines = self._recall("霜铃最近在建什么模型")["l2_block"].splitlines()[1:]
        self.assertIn("建模", lines[0])

    def test_two_people_gets_only_what_they_share(self) -> None:
        self.seed_memory(text="霜铃轻轻响养了一只猫", owner_uid=ZHU, keywords=["猫"])
        self.seed_memory(text="阿梨一起报名了马拉松", owner_uid=ALI, keywords=["一起", "马拉松"])
        with mock.patch.object(chat_history, "mutual_replies", return_value=[(T0, "888"), (T0 - 9, "777")]) as m:
            block = self._recall("阿梨和霜铃轻轻响一起干过什么", sender=YUAN, name="岛屿")["combined_block"]
        self.assertNotIn("马拉松", block)
        self.assertIn("互相回复过2次", block)
        self.assertIn("#888", block)
        self.assertEqual(m.call_args.args[0], CK)
        self.seed_memory(text="阿梨和霜铃轻轻响组队打了一晚上副本", owner_uid=ALI, keywords=["副本"])
        block = self._recall("阿梨和霜铃一起干过什么", sender=YUAN, name="岛屿")["combined_block"]
        self.assertIn("一晚上副本", block)
        self.assertNotIn("没记过", block)

    def test_me_and_someone(self) -> None:
        with mock.patch.object(chat_history, "mutual_replies", return_value=[]):
            block = self._recall("我和霜铃是什么关系")["combined_block"]
        self.assertIn("发言人和霜铃", block)
        self.assertIn("没看到两人互相回复", block)

    def test_group_lore(self) -> None:
        self.seed_memory(text="全群通宵看流星雨", scope=f"group:{GID}", owner_uid="", group_id=GID, kind="group_event")
        self.assertIn("流星雨", self._recall("群里以前发生过什么大事")["combined_block"])
        self.assertNotIn("流星雨", self._recall("大家晚上好呀")["combined_block"])


class TestWhereItComesFrom(_Base):
    def test_own_words_told_to_the_bot_and_hearsay(self) -> None:
        with self._conn() as c:
            for i, (uid, name, text) in enumerate(
                ((ALI, "阿梨", "我搬家了"), (ALI, "阿梨", "哈基米我搬家了"), (ZHU, "阿竹", "她搬家了")), start=1
            ):
                c.execute("INSERT INTO raw_messages(chat_key, scope, group_id, sender_uid, sender_name, role, text, "
                          "dedup_hash, ts, distilled, event_uid) VALUES (?,?,?,?,?,'user',?,?,?,1,?)",
                          (CK, f"group:{GID}", GID, uid, name, text, f"h{i}", T0 + i, f"{CK}:{i}"))
        ids = [self.seed_said([f"{CK}:{i}"], text=f"阿梨搬去了城市{i}", owner_uid=ALI) for i in (1, 2, 3)]
        with self._conn() as c, mock.patch.object(chat_history, "said_to_bot", return_value=set()):
            marks = retrieve._load_source_marks(c, ids, CK)
        self.assertEqual([marks[i] for i in ids], ["〔#1〕", "〔#2·跟你说的〕", "〔#3·听阿竹说的〕"])

    def test_chat_archive_lookups(self) -> None:
        path = os.path.join(os.path.dirname(self.db_path), "hist.db")
        rows = [("1", ALI, 0, "", "在吗"), ("2", ZHU, 0, "1", "在的"), ("3", BOT, 1, "", "喵"), ("4", ALI, 0, "3", "好"),
                ("5", ZHU, 0, "", "@机器人(你自己) 你好"), ("6", ALI, 0, "2", "走")]
        chat_history.upsert_records([
            {"chat_key": CK, "message_id": m, "message_seq": int(m), "ts": T0 + int(m), "user_id": u, "sender_name": u,
             "is_bot": b, "reply_to_id": r, "text": t, "source": "live"} for m, u, b, r, t in rows], db_path=path)
        self.assertEqual(chat_history.said_to_bot(CK, ["1", "2", "4", "5"], db_path=path), {"4", "5"})
        self.assertEqual([m for _, m in chat_history.mutual_replies(CK, [ALI], [ZHU], db_path=path)], ["6", "2"])
        chat_history.mark_message_recalled(CK, "6", db_path=path)
        self.assertEqual([m for _, m in chat_history.mutual_replies(CK, [ALI], [ZHU], db_path=path)], ["2"])


class TestNightlyEventLinks(_RecallBase):
    def setUp(self) -> None:
        super().setUp()
        now = int(time.time())
        today = db.ts_to_date(now)
        kw = dict(owner_uid=ALI, kind="episodic", occurred_at=today)
        self.a = self.seed_memory(text="阿梨的电动车在半路抛锚", keywords=["电动车", "抛锚"], **kw)
        self.b = self.seed_memory(text="阿梨把电动车送去修好了", keywords=["修车"], **kw)
        self.c = self.seed_memory(text="阿竹今天去爬山", owner_uid=ZHU, kind="episodic", occurred_at=today)
        self.d = self.seed_memory(text="阿竹今天吃了火锅", owner_uid=ZHU, kind="episodic", occurred_at=today)
        self.calls = []

    def _answer(self, *pairs):
        def call(prompt, schema):
            self.calls.append(prompt)
            no = {m[1]: int(m[0]) for m in re.findall(r"^\[(\d+)\]★? \S+ (.+)$", prompt, flags=re.M)}
            with self._conn() as c:
                text = dict(c.execute("SELECT id, text FROM memories").fetchall())
            return {"links": [{"later": no[text[b]], "earlier": no[text[a]]} for a, b in pairs]}
        return call

    def _links(self):
        with self._conn() as c:
            return dict(c.execute("SELECT id, follows_id FROM memories WHERE follows_id != ''").fetchall())

    def test_links_new_memories_once_and_can_be_undone(self) -> None:
        # also answers that can not be right: backwards, and two different people
        out = event_links.link_new_events(self.db_path, self._answer((self.a, self.b), (self.d, self.c), (self.b, self.c)))
        self.assertEqual((out["candidates"], out["linked"], len(self.calls)), (4, 1, 1))
        self.assertEqual(self._links(), {self.b: self.a})
        event_links.link_new_events(self.db_path, self._answer())
        self.assertEqual(len(self.calls), 1)
        with db.write_tx(self.db_path) as conn:
            self.assertEqual(event_links.undo_links(conn), 1)
        self.assertEqual(self._links(), {})

    def test_no_answer_links_nothing_and_tries_again(self) -> None:
        self.assertEqual(event_links.link_new_events(self.db_path, lambda p, s: None)["linked"], 0)
        self.assertEqual(event_links.link_new_events(self.db_path, self._answer((self.a, self.b)))["linked"], 1)

    def test_switch_off(self) -> None:
        os.environ["MEMORY_EVENT_CHAIN"] = "0"
        self.assertEqual(event_links.link_new_events(self.db_path, self._answer((self.a, self.b)))["linked"], 0)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()

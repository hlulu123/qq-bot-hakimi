"""interactions.py：按回复/@统计群友来往次数，跳过撤回消息和机器人自己。"""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import interactions  # noqa: E402


class TestInteractions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="inter_")
        self.db = os.path.join(self.tmp, "runtime.db")
        c = sqlite3.connect(self.db)
        c.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_key TEXT, message_id TEXT, ts INTEGER, "
                  "user_id TEXT, sender_name TEXT, is_bot INTEGER, reply_to_id TEXT, text TEXT)")
        c.execute("CREATE TABLE hk_recalled (chat_key TEXT, message_id TEXT, ts INTEGER)")
        rows = [
            ("1", "10001", "小林", 0, "", "大家好"),
            ("2", "10002", "阿泽", 0, "1", "你好呀"),          # B 回复 A
            ("3", "10001", "小林", 0, "2", "@10002 晚上开黑"),     # 回复+@ 同一人只算一次
            ("4", "10003", "老王", 0, "", "@10001 在吗"),          # @
            ("5", "BOT", "哈基米", 1, "4", "我在"),        # 机器人不算
            ("6", "10003", "老王", 0, "5", "哦"),              # 回复机器人不算
            ("7", "10002", "阿泽", 0, "3", "撤回的话"),        # 撤回不算
        ]
        for i, (mid, uid, name, bot, rep, text) in enumerate(rows, 1):
            c.execute("INSERT INTO messages(chat_key,message_id,ts,user_id,sender_name,is_bot,reply_to_id,text) "
                      "VALUES ('g:1',?,?,?,?,?,?,?)", (mid, 1_000_000 + i, uid, name, bot, rep, text))
        c.execute("INSERT INTO hk_recalled VALUES ('g:1','7',0)")
        c.commit()
        c.close()
        interactions.clear_cache()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_counts(self):
        d = interactions.pair_counts(self.db, "g:1", bot_qq="BOT", now_ts=1_000_100, use_cache=False)
        self.assertEqual({k: v["n"] for k, v in d["pairs"].items()}, {("10001", "10002"): 2, ("10001", "10003"): 1})
        p = interactions.partners_for(self.db, "g:1", ["10001", "10003"], bot_qq="BOT", min_count=1, now_ts=1_000_100)
        self.assertEqual([(x["uid"], x["name"], x["n"]) for x in p["10001"]], [("10002", "阿泽", 2), ("10003", "老王", 1)])
        self.assertEqual(interactions.partners_for(self.db, "g:1", ["10001"], bot_qq="BOT", now_ts=1_000_100), {})


if __name__ == "__main__":
    unittest.main()

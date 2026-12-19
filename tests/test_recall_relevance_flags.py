"""MEMORY_RECALL_QUERY_CONTEXT / MEMORY_RECALL_STRICT: what recall searches with.

Both flags default off; with them off recall must behave exactly as before.
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from memory_engine import retrieve
from tests.test_memory_engine import _MemoryTestBase

GID = "900001"
FLAG_KEYS = ("MEMORY_RECALL_QUERY_CONTEXT", "MEMORY_RECALL_STRICT", "MEMORY_RECALL_QUOTE_SELF")


class TestRecallMarkupHelpers(unittest.TestCase):
    def test_strip_chat_markup(self) -> None:
        out = retrieve._strip_chat_markup(
            "[回复消息#123] @机器人(你自己) 你看[图片]这个 @老吴(12345678) [表情:狗头] [动画表情] 哈哈"
        )
        self.assertEqual(out, "你看 这个 哈哈")

    def test_strip_generic_terms(self) -> None:
        self.assertEqual(retrieve._strip_generic_terms("机器人回复消息 群里的猫猫 老吴"), "的 老吴")

    def test_recent_context_terms_strip_markup_only_when_asked(self) -> None:
        ctx = "[13:00] 青禾(1000000004): @机器人(你自己) [回复消息#99] 晚了没珍珠了"
        self.assertIn("@机器人(你自己)", retrieve._recent_context_terms(ctx))
        self.assertEqual(retrieve._recent_context_terms(ctx, strip_markup=True), "晚了没珍珠了")


class TestRecallRelevanceFlags(_MemoryTestBase):
    def setUp(self) -> None:
        super().setUp()
        self._flag_saved = {k: os.environ.get(k) for k in FLAG_KEYS}
        for k in FLAG_KEYS:
            os.environ.pop(k, None)
        self.bot_mem = self.seed_memory(
            scope="user_public",
            owner_uid="30001",
            group_id=GID,
            text="小橙喵给机器人设定每条消息先用DeepSeek筛选",
            keywords=["机器人", "DeepSeek"],
        )
        self.game_mem = self.seed_memory(
            scope="user_public",
            owner_uid="30002",
            group_id=GID,
            text="KITE玩绝地潜兵，曾咨询单人带萌新通关N6光能防御关的打法",
            keywords=["绝地潜兵", "光能防御"],
        )

    def tearDown(self) -> None:
        for k, v in self._flag_saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()

    def _recall_ids(self, query: str, *, recent: str = "", quote: str = "") -> set[str]:
        res = retrieve.build_recall_blocks(
            sender_id="10001",
            sender_name="阿梨",
            query=query,
            is_group=True,
            group_id=GID,
            db_path=self.db_path,
            record_trace=False,
            apply_session_dedup=False,
            recent_context=recent,
            quoted_text=quote,
        )
        return {str(m.get("id")) for m in res["selected"]}

    def test_markup_in_recent_lines_pulls_bot_memories_only_with_flags_off(self) -> None:
        recent = "[13:00] 青禾(1000000004): @机器人(你自己) 晚了没珍珠了"
        self.assertIn(self.bot_mem, self._recall_ids("老吴", recent=recent))
        os.environ["MEMORY_RECALL_QUERY_CONTEXT"] = "1"
        self.assertNotIn(self.bot_mem, self._recall_ids("老吴", recent=recent))

    def test_strict_drops_generic_only_query(self) -> None:
        self.assertIn(self.bot_mem, self._recall_ids("机器人回复我"))
        os.environ["MEMORY_RECALL_STRICT"] = "1"
        self.assertNotIn(self.bot_mem, self._recall_ids("机器人回复我"))

    def test_strict_keywords_do_not_match_removed_words(self) -> None:
        # "老吴" survives, so recall still runs; the memory keyed 机器人 must not match on it.
        self.assertIn(self.bot_mem, self._recall_ids("老吴的机器人"))
        os.environ["MEMORY_RECALL_STRICT"] = "1"
        self.assertNotIn(self.bot_mem, self._recall_ids("老吴的机器人"))

    def test_quote_is_searched_only_with_context_flag(self) -> None:
        quote = "绝地潜兵光能防御关单人真难打"
        self.assertNotIn(self.game_mem, self._recall_ids("这关到底怎么过", quote=quote))
        os.environ["MEMORY_RECALL_QUERY_CONTEXT"] = "1"
        self.assertIn(self.game_mem, self._recall_ids("这关到底怎么过", quote=quote))

    def test_joke_memory_skipped_when_asking_what_happened(self) -> None:
        joke = self.seed_memory(
            scope="user_public", owner_uid="30003", group_id=GID, kind="joke",
            text="哈基米欠了一罐小鱼干，被群友天天催账", keywords=["小鱼干"],
        )
        self.assertIn(joke, self._recall_ids("小鱼干"))
        self.assertNotIn(joke, self._recall_ids("小鱼干那事到底是怎么回事"))


class TestJokeCap(_MemoryTestBase):
    def setUp(self) -> None:
        super().setUp()
        self._saved = os.environ.get("MEMORY_RECALL_MAX_JOKES")
        os.environ.pop("MEMORY_RECALL_MAX_JOKES", None)
        self.jokes = [
            self.seed_memory(scope="user_public", owner_uid="30005", group_id=GID, kind="joke",
                             text=f"阿乐拿火锅底料和哈基米打赌第{i}回", keywords=["火锅", "打赌"])
            for i in range(3)
        ]

    def tearDown(self) -> None:
        if self._saved is None:
            os.environ.pop("MEMORY_RECALL_MAX_JOKES", None)
        else:
            os.environ["MEMORY_RECALL_MAX_JOKES"] = self._saved
        super().tearDown()

    def _n_jokes(self) -> int:
        res = retrieve.build_recall_blocks(
            sender_id="10001", sender_name="阿梨", query="火锅打赌", is_group=True, group_id=GID,
            db_path=self.db_path, record_trace=False, apply_session_dedup=False,
        )
        return sum(1 for m in res["selected"] if str(m.get("id")) in self.jokes)

    def test_at_most_one_joke_by_default(self) -> None:
        self.assertEqual(self._n_jokes(), 1)
        os.environ["MEMORY_RECALL_MAX_JOKES"] = "3"
        self.assertGreaterEqual(self._n_jokes(), 2)
        os.environ["MEMORY_RECALL_MAX_JOKES"] = "0"
        self.assertEqual(self._n_jokes(), 0)


class TestSemanticSwitches(_MemoryTestBase):
    """MEMORY_RECALL_SEMANTIC / MEMORY_SEMANTIC_QUERY / MEMORY_SEMANTIC_MIN_SIM."""

    KEYS = ("MEMORY_RECALL_SEMANTIC", "MEMORY_SEMANTIC_QUERY", "MEMORY_SEMANTIC_MIN_SIM")

    def setUp(self) -> None:
        super().setUp()
        self._saved = {k: os.environ.get(k) for k in self.KEYS}
        for k in self.KEYS:
            os.environ.pop(k, None)
        from memory_engine import embedder
        self.mem = self.seed_memory(
            scope="user_public", owner_uid="30004", group_id=GID,
            text="阿泽下个月要考研，最近一直在背单词", keywords=["考研"],
            embedding=embedder.pack_embedding([1.0, 0.0, 0.0, 0.0]),
        )
        self.seen: list[str] = []

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()

    def _ids(self, query: str, vec: list[float], *, recent: str = "") -> set[str]:
        def embed(text: str) -> list[float]:
            self.seen.append(text)
            return vec
        res = retrieve.build_recall_blocks(
            sender_id="10001", sender_name="阿梨", query=query, is_group=True, group_id=GID,
            db_path=self.db_path, record_trace=False, apply_session_dedup=False,
            recent_context=recent, embed_fn=embed,
        )
        return {str(m.get("id")) for m in res["selected"]}

    def test_vector_only_hit_and_switch_off(self) -> None:
        self.assertIn(self.mem, self._ids("今天终于结束了", [1.0, 0.0, 0.0, 0.0]))
        # Switch off: the configured embedder is not consulted at all.
        from memory_engine import embedder
        os.environ["MEMORY_RECALL_SEMANTIC"] = "0"
        with mock.patch.object(embedder, "is_enabled", return_value=True), \
                mock.patch.object(embedder, "embed_text", return_value=[1.0, 0.0, 0.0, 0.0]) as m_embed:
            res = retrieve.build_recall_blocks(
                sender_id="10001", sender_name="阿梨", query="今天终于结束了", is_group=True, group_id=GID,
                db_path=self.db_path, record_trace=False, apply_session_dedup=False,
            )
        m_embed.assert_not_called()
        self.assertNotIn(self.mem, {str(m.get("id")) for m in res["selected"]})
        # An embed_fn passed by the caller is still honoured.
        self.assertIn(self.mem, self._ids("今天终于结束了", [1.0, 0.0, 0.0, 0.0]))

    def test_min_sim_floor(self) -> None:
        near = [0.5, 0.8660254, 0.0, 0.0]  # cosine 0.5 to the stored vector
        self.assertIn(self.mem, self._ids("今天终于结束了", near))
        os.environ["MEMORY_SEMANTIC_MIN_SIM"] = "0.6"
        self.assertNotIn(self.mem, self._ids("今天终于结束了", near))

    def test_message_only_query_text(self) -> None:
        os.environ["MEMORY_RECALL_QUERY_CONTEXT"] = "1"
        recent = "[13:00] 老吴(12345678): 晚上吃火锅"
        self._ids("今天终于结束了", [0.0, 1.0, 0.0, 0.0], recent=recent)
        self.assertIn("火锅", self.seen[-1])
        os.environ["MEMORY_SEMANTIC_QUERY"] = "message"
        self._ids("今天终于结束了", [0.0, 1.0, 0.0, 0.0], recent=recent)
        self.assertNotIn("火锅", self.seen[-1])
        os.environ.pop("MEMORY_RECALL_QUERY_CONTEXT", None)


class TestEmbedWaitAndKeepAlive(unittest.TestCase):
    """MEMORY_EMBED_KEEP_ALIVE / MEMORY_EMBED_QUERY_TIMEOUT."""

    OLLAMA = "http://127.0.0.1:11434/api/embed"
    ENV = {"MEMORY_EMBED_URL": OLLAMA, "MEMORY_EMBED_MODEL": "m", "MEMORY_EMBED_API_KEY": ""}

    def setUp(self) -> None:
        from memory_engine import embedder
        self.embedder = embedder
        for fn in (embedder.clear_cache, embedder.reset_circuit_breaker):
            fn()
            self.addCleanup(fn)

    def _payloads(self, env: dict, *, url: str = OLLAMA) -> list[dict]:
        """Bodies sent for one single and one batch request."""
        self.embedder.clear_cache()
        sent: list[dict] = []

        def post(_url, payload, _key, _timeout):
            sent.append(payload)
            inp = payload.get("input")
            n = len(inp) if isinstance(inp, list) else 1
            return {"embeddings": [[1.0, 0.0]] * n}, ""

        with mock.patch.dict(os.environ, {**self.ENV, "MEMORY_EMBED_URL": url, **env}), \
                mock.patch.object(self.embedder, "_post_json", side_effect=post):
            self.assertIsNotNone(self.embedder.embed_text("单条"))
            self.assertEqual(len(self.embedder.embed_texts(["甲", "乙"])), 2)
        return sent

    def test_keep_alive_sent_to_ollama(self) -> None:
        for raw, want in (("3h", "3h"), ("1h30m", "1h30m"), ("-1", -1), ("600", 600)):
            sent = self._payloads({"MEMORY_EMBED_KEEP_ALIVE": raw})
            self.assertEqual([p.get("keep_alive") for p in sent], [want, want], raw)

    def test_keep_alive_left_out_when_blank_or_malformed(self) -> None:
        for raw in ("", "forever", "3 hours", "-5m"):
            for p in self._payloads({"MEMORY_EMBED_KEEP_ALIVE": raw}):
                self.assertNotIn("keep_alive", p, raw)

    def test_keep_alive_never_sent_to_openai_style_endpoint(self) -> None:
        for p in self._payloads({"MEMORY_EMBED_KEEP_ALIVE": "3h"}, url="http://127.0.0.1:11434/v1/embeddings"):
            self.assertNotIn("keep_alive", p)

    def test_query_timeout_default_and_bounds(self) -> None:
        for raw, want in (("", 3.0), ("1.5", 1.5), ("0", 3.0), ("abc", 3.0), ("nan", 3.0), ("0.01", 0.2), ("99", 10.0)):
            with mock.patch.dict(os.environ, {"MEMORY_EMBED_QUERY_TIMEOUT": raw}):
                self.assertEqual(self.embedder.get_query_timeout(), want, raw)

    def test_sticker_search_waits_the_configured_time(self) -> None:
        import sticker_library
        item = {"id": 1, "name": "x", "tags": [], "use_count": 0}
        with mock.patch.dict(os.environ, {**self.ENV, "MEMORY_EMBED_QUERY_TIMEOUT": "4"}), \
                mock.patch.object(sticker_library, "_load_index", return_value={"items": [item]}), \
                mock.patch.object(sticker_library, "_is_sticker_eligible", return_value=True), \
                mock.patch.object(sticker_library, "_get_sticker_vectors", return_value={1: [1.0, 0.0]}), \
                mock.patch.object(self.embedder, "embed_text", return_value=[1.0, 0.0]) as m_embed:
            hits = sticker_library.search_top_k("好饿", k=1)
        self.assertEqual(m_embed.call_args.kwargs["timeout"], 4.0)
        self.assertEqual([h["id"] for h in hits], [1])


if __name__ == "__main__":
    unittest.main()

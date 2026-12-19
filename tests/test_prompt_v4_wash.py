"""CI guardrail tests for Prompt V4 clean-ledger architecture & hygiene wash.

Covers all 5 CI guardrails from execution_plan_v4.md:
1. TestGuardrail1CapabilitiesAndHygiene
2. TestGuardrail2V4ConstitutionSkillCardsAndSecurity
3. TestGuardrail3StickerSemanticRecallAndBilling
4. TestGuardrail4ImmutableLedgerAntiFeedbackAndWikiIsolation
5. TestGuardrail5V4RolloverWashEchoAndAudit

Python 3.9+ stdlib only (`python3 -m unittest tests/test_prompt_v4_wash.py -v`).
Fully isolated via temporary directories and `tests._isolation` — never touches live `data/` or `agy`.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import queue
import re
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import zlib

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import agy_session_alias  # noqa: E402
import bot_env  # noqa: E402
import bot_permissions  # noqa: E402
import bot_plugins  # noqa: E402
import chat_history  # noqa: E402
import onebot_common  # noqa: E402
import prompt_diet  # noqa: E402
import prompt_spec  # noqa: E402
import setup_wizard  # noqa: E402
import silence_judge  # noqa: E402
import skill_cards  # noqa: E402
import sticker_library  # noqa: E402
import token_usage  # noqa: E402
from memory_engine import consolidate as mem_consolidate  # noqa: E402
from memory_engine import db as mem_db  # noqa: E402
from memory_engine import ingest as mem_ingest  # noqa: E402
from memory_engine import retrieve as mem_retrieve  # noqa: E402
from memory_engine import sleep as mem_sleep  # noqa: E402
from plugins import sticker_library as sticker_plugin_mod  # noqa: E402
from tests._isolation import IsolatedProjectMixin, build_subprocess_isolated_env  # noqa: E402
from tools import prompt_audit  # noqa: E402
from webui import config_schema, stores as webui_stores  # noqa: E402


def _make_png(seed: int = 0, width: int = 16, height: int = 16) -> bytes:
    """Build a valid deterministic RGB PNG purely with Python stdlib."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + ctype
            + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)
        for x in range(width):
            digest = hashlib.sha256(f"v4:{seed}:{x // 2}:{y // 2}".encode("ascii")).digest()
            raw_rows.extend((digest[0], digest[1], digest[2]))
    idat = zlib.compress(bytes(raw_rows), 6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


# ---------------------------------------------------------------------------
# Guardrail 1: Capabilities & Hygiene
# ---------------------------------------------------------------------------


class TestGuardrail1CapabilitiesAndHygiene(IsolatedProjectMixin, unittest.TestCase):
    """Guardrail 1: Capability binding alignment, defaults, mask I, filler regex, single-image hint."""

    def setUp(self) -> None:
        self.paths = self.start_project_isolation()
        bot_plugins.discover_plugins(force=True)
        bot_plugins.invalidate_cache()
        bot_permissions.load_policy(force=True)

    def tearDown(self) -> None:
        bot_plugins.invalidate_cache()
        bot_permissions.invalidate_cache()
        self.stop_project_isolation()

    def test_capability_bindings_and_skill_card_bindings_pass(self) -> None:
        self.assertTrue(prompt_spec.validate_capability_bindings())
        self.assertTrue(skill_cards.validate_skill_card_bindings())

    def test_default_member_permissions_and_action_code_spec_alignment(self) -> None:
        policy = bot_permissions.load_policy(force=True)
        for cap_id in ("poke", "send_image_url", "send_sticker_library"):
            self.assertTrue(
                bot_permissions.is_allowed(
                    cap_id, actor_role="member", group_id="30000001", is_dm=False, policy=policy
                ),
                f"Expected default member permission for {cap_id}",
            )

        spec_by_code = {code: cap for code, _lbl, cap, _plug, _adm in prompt_spec.ACTION_CODE_SPEC}
        self.assertEqual(spec_by_code["P"], "poke")
        self.assertEqual(spec_by_code["I"], "send_image_url")
        self.assertEqual(spec_by_code["M"], "send_sticker_library")

        with mock.patch.object(bot_plugins, "is_enabled", return_value=True):
            mask = prompt_spec.compute_action_mask(
                actor_role="member", group_id="30000001", is_dm=False, policy=policy
            )
        for code in ("P", "I", "M"):
            self.assertIn(code, mask)

    def test_compute_action_mask_image_flag_responds_to_image_and_sticker_reply(self) -> None:
        base_policy = bot_permissions.load_policy(force=True)

        def _policy_with_img(url_ok: bool, local_ok: bool, sticker_reply_ok: bool):
            p = json.loads(json.dumps(base_policy))
            glob = p.setdefault("global", {})
            glob["send_image_url"] = {"enabled": url_ok, "roles": {"admin": url_ok, "member": url_ok, "autonomous": False}}
            glob["send_image_local"] = {"enabled": local_ok, "roles": {"admin": local_ok, "member": local_ok, "autonomous": False}}
            glob["send_sticker_reply"] = {"enabled": sticker_reply_ok, "roles": {"admin": sticker_reply_ok, "member": sticker_reply_ok, "autonomous": False}}
            return p

        with mock.patch.object(bot_plugins, "is_enabled", return_value=True):
            m_url_only = prompt_spec.compute_action_mask(
                actor_role="member",
                group_id="30000001",
                is_dm=False,
                policy=_policy_with_img(True, False, False),
            )
            m_sticker_only = prompt_spec.compute_action_mask(
                actor_role="member",
                group_id="30000001",
                is_dm=False,
                policy=_policy_with_img(False, False, True),
            )
            m_none = prompt_spec.compute_action_mask(
                actor_role="member",
                group_id="30000001",
                is_dm=False,
                policy=_policy_with_img(False, False, False),
            )

        self.assertIn("I", m_url_only)
        self.assertIn("I", m_sticker_only)
        self.assertNotIn("I", m_none)

    def test_sticker_plugin_single_image_hint_emits_tu1(self) -> None:
        plugin = sticker_plugin_mod.StickerLibraryPlugin()
        with sticker_library._cache_lock:
            sticker_library._cache_key = None
            sticker_library._cache_data = None
        settings = {
            "auto_collect": True,
            "collect_daily_limit": 20,
            "max_library_size": 500,
        }
        for mode in ("v4", "v2", "lean"):
            with self.subTest(prompt_mode=mode):
                ctx = {
                    "actor_role": "member",
                    "is_dm": False,
                    "is_admin": False,
                    "is_privileged": False,
                    "group_id": "30000001",
                    "image_count": 1,
                    "prompt_mode": mode,
                }
                sections = plugin.on_prompt_sections(ctx, settings)
                joined = "\n".join(sections)
                self.assertIn("图1", joined)
                self.assertNotIn("图1~图1", joined)

        ctx_two = {
            "actor_role": "member",
            "is_dm": False,
            "is_admin": False,
            "is_privileged": False,
            "group_id": "30000001",
            "image_count": 2,
            "prompt_mode": "v4",
        }
        joined_two = "\n".join(plugin.on_prompt_sections(ctx_two, settings))
        self.assertIn("图1~图2", joined_two)


# ---------------------------------------------------------------------------
# Guardrail 2: V4 Constitution, Skill Cards & Security
# ---------------------------------------------------------------------------


class TestGuardrail2V4ConstitutionSkillCardsAndSecurity(IsolatedProjectMixin, unittest.TestCase):
    """Guardrail 2: V4 constitution size/gating, skill cards, fake tags, router SSRF, silence_judge, wiki scope."""

    def setUp(self) -> None:
        self.paths = self.start_project_isolation()
        bot_plugins.discover_plugins(force=True)
        bot_plugins.invalidate_cache()
        bot_permissions.load_policy(force=True)

    def tearDown(self) -> None:
        mem_db.close_connections(self.paths["memory_db"])
        bot_plugins.invalidate_cache()
        bot_permissions.invalidate_cache()
        self.stop_project_isolation()

    def test_v4_constitution_budget_plugin_gating_and_skill_directory(self) -> None:
        all_enabled = {
            "soft_call_wakeup": True,
            "ambient_listen": True,
            "repeat_chain": True,
            "poke_wakeup": True,
            "group_join_welcome": True,
            "web_search": True,
            "multimodal_vision": True,
            "memory_recall": True,
            "chat_history_lookup": True,
            "persona_fewshot_examples": True,
            "qq_actions": True,
            "sticker_library": True,
        }
        rendered_full = prompt_spec.render_v4_constitution(
            workspace_text="## 二、你是谁\n- 我是哈基米。\n",
            enabled_plugins=all_enabled,
        )
        # No cap in production (PROMPT_V4_MAX_CHARS unset); 12-19 restored the v1 shape rules and
        # more examples, so the everything-on prompt may grow past the old 3500 but not without bound.
        self.assertLessEqual(len(rendered_full), 4800)
        self.assertEqual(prompt_spec.V4_GEMINI_MAX_CHARS, 3500)
        self.assertIn("可用技能目录", rendered_full)
        self.assertIn("`meme`", rendered_full)
        self.assertIn("`poke`", rendered_full)
        self.assertIn("`wiki`", rendered_full)
        self.assertIn("FOLLOW_REPEAT", rendered_full)

        # Disabled plugins drop their respective decision rows / sections / cards
        all_disabled = {k: False for k in all_enabled}
        rendered_min = prompt_spec.render_v4_constitution(
            workspace_text="## 二、你是谁\n- 我是哈基米。\n",
            enabled_plugins=all_disabled,
        )
        self.assertLessEqual(len(rendered_min), prompt_spec.V4_GEMINI_MAX_CHARS)
        self.assertNotIn("可用技能目录", rendered_min)
        self.assertNotIn("FOLLOW_REPEAT", rendered_min)
        self.assertNotIn("search_web", rendered_min)
        self.assertNotIn("⟦图N⟧", rendered_min)
        self.assertNotIn("[[QQ:wiki", rendered_min)
        self.assertNotIn("[[QQ:history", rendered_min)
        self.assertNotIn("语气与互动参考", rendered_min)
        self.assertNotIn("| 软呼 |", rendered_min)
        self.assertNotIn("| 潜水 |", rendered_min)
        self.assertNotIn("| 戳一戳 |", rendered_min)
        self.assertNotIn("| 进群 |", rendered_min)

    def test_skill_cards_role_filtering_and_directive_parsing(self) -> None:
        all_on = {
            "sticker_library": True,
            "qq_actions": True,
            "chat_history_lookup": True,
            "memory_recall": True,
        }
        member_caps = skill_cards.compute_allowed_caps(
            actor_role="member",
            group_id="30000001",
            is_dm=False,
            enabled_plugins=all_on,
        )
        loaded, denied = skill_cards.load_cards(
            ["admin_mod", "meme"],
            member_caps,
            enabled_plugins=all_on,
        )
        self.assertIn("admin_mod", denied)
        self.assertEqual([cid for cid, _ in loaded], ["meme"])

        # Composite card sub-line & example_cap filtering: reply_at with only reply_quote must not leak at_member example
        loaded_partial, denied_partial = skill_cards.load_cards(
            ["reply_at"],
            {"reply_quote"},
            enabled_plugins=all_on,
        )
        self.assertEqual(denied_partial, [])
        self.assertEqual(len(loaded_partial), 1)
        body = loaded_partial[0][1]
        self.assertIn("[[QQ:reply msg_id=", body)
        self.assertNotIn("[[QQ:at qq=", body)
        self.assertNotIn("[[QQ:recall target=last]]", body)

        # admin_mod essence removal must advertise [[QQ:unessence ...]], never broken action=remove
        loaded_mod, _ = skill_cards.load_cards(
            ["admin_mod"],
            {"group_essence"},
            enabled_plugins=all_on,
        )
        self.assertEqual(len(loaded_mod), 1)
        mod_body = loaded_mod[0][1]
        self.assertIn("[[QQ:unessence msg_id=", mod_body)
        self.assertNotIn("action=add|remove", mod_body)
        self.assertNotIn("[[QQ:ban ", mod_body)

        # Code-fence aware directive extraction & stripping (skill, wiki, AND history)
        sample = (
            '先看这里：\n'
            '```markdown\n'
            '[[QQ:skill q="admin_mod"]]\n'
            '[[QQ:wiki q="秘密"]]\n'
            '[[QQ:history action=recent limit=5]]\n'
            '```\n'
            '好的我查一下 [[QQ:skill q="poke"]] [[QQ:wiki q="群友甲" n=3]] [[QQ:history action=search query="火锅"]] 正文结束'
        )
        sk_dirs = skill_cards.extract_skill_directives(sample)
        wk_dirs = skill_cards.extract_wiki_directives(sample)
        hs_dirs = chat_history.extract_history_directives(sample)
        self.assertEqual([d["card_id"] for d in sk_dirs], ["poke"])
        self.assertEqual(len(wk_dirs), 1)
        self.assertEqual(wk_dirs[0]["query"], "群友甲")
        self.assertEqual(wk_dirs[0]["limit"], 3)
        self.assertEqual(len(hs_dirs), 1)
        self.assertEqual(hs_dirs[0]["action"], "search")

        stripped = skill_cards.strip_skill_and_wiki_directives(sample)
        stripped = chat_history.strip_history_directives(stripped)
        self.assertIn('[[QQ:skill q="admin_mod"]]', stripped)
        self.assertIn('[[QQ:wiki q="秘密"]]', stripped)
        self.assertIn('[[QQ:history action=recent limit=5]]', stripped)

        # allow_sticker_library=False must block BOTH send_sticker_library AND collect_sticker
        no_sticker_caps = skill_cards.compute_allowed_caps(
            actor_role="admin",
            group_id="30000001",
            is_dm=False,
            is_global_admin=True,
            enabled_plugins=all_on,
            allow_sticker_library=False,
        )
        self.assertNotIn("send_sticker_library", no_sticker_caps)
        self.assertNotIn("collect_sticker", no_sticker_caps)

        # max_cards=0 returns [] instead of falling back to 2
        self.assertEqual(
            skill_cards.select_cards_local(
                is_group=True,
                directly_addressed=True,
                user_text="笑死 哈哈",
                allowed_caps=member_caps,
                enabled_plugins=all_on,
                max_cards=0,
            ),
            [],
        )

        # Empty allowed_card_ids skips external router HTTP call entirely
        with mock.patch("memory_engine.embedder._NO_PROXY_OPENER.open") as m_open:
            res_empty = skill_cards.route_turn_optional_llm(
                user_text="hello",
                allowed_card_ids=[],
                env={"BOT_ROUTER_URL": "http://127.0.0.1:18080/v1"},
            )
        self.assertIsNone(res_empty)
        m_open.assert_not_called()

        # setup_wizard preserves rollover & router env keys
        wiz_rendered = setup_wizard.render_bot_env(
            os.path.dirname(self.paths["memory_db"]),
            "10000009",
            ["10000001"],
            "test-token",
            "哈基米",
            "/bin/agy",
            existing_env={
                "BOT_PROMPT_MODE": "v4",
                "ROLLOVER_TURNS": "25",
                "ROLLOVER_CTX": "32000",
                "ROLLOVER_SUMMARY_MAX_CHARS": "900",
                "BOT_ROUTER_URL": "http://127.0.0.1:8080/v1",
                "BOT_ROUTER_MODEL": "tiny-router",
                "BOT_ROUTER_API_KEY": "secret-router-key",
            },
        )
        self.assertIn("BOT_PROMPT_MODE=v4", wiz_rendered)
        self.assertIn("ROLLOVER_TURNS=25", wiz_rendered)
        self.assertIn("ROLLOVER_CTX=32000", wiz_rendered)
        self.assertIn("ROLLOVER_SUMMARY_MAX_CHARS=900", wiz_rendered)
        self.assertIn("BOT_ROUTER_URL=http://127.0.0.1:8080/v1", wiz_rendered)
        self.assertIn("BOT_ROUTER_MODEL=tiny-router", wiz_rendered)
        self.assertIn("BOT_ROUTER_API_KEY=secret-router-key", wiz_rendered)
        self.assertIn('[[QQ:history action=recent limit=5]]', stripped)
        self.assertNotIn('[[QQ:skill q="poke"]]', stripped)
        self.assertNotIn('[[QQ:wiki q="群友甲" n=3]]', stripped)
        self.assertNotIn('[[QQ:history action=search query="火锅"]]', stripped)
        self.assertIn("正文结束", stripped)

    def test_neutralize_fake_tags_covers_all_v4_tags(self) -> None:
        v4_tags = (
            "[技能卡]",
            "[知识页]",
            "[会话前情]",
            "[表情候选]",
            "[常用表情]",
            "[记忆目录]",
            "[记忆+]",
        )
        payload = "测试前缀 " + " ".join(v4_tags) + " 测试后缀"
        cleaned = onebot_common.neutralize_fake_tags(payload)
        for tag in v4_tags:
            self.assertNotIn(tag, cleaned, f"Tag {tag} was not neutralized")
            self.assertIn("［" + tag[1:], cleaned)

    def test_bot_router_url_ssrf_plaintext_and_origin_change(self) -> None:
        from memory_engine import embedder as _embedder

        called = []

        def _fake_open(*args, **kwargs):
            called.append(args)
            raise RuntimeError("unexpected network call")

        with mock.patch.object(_embedder._NO_PROXY_OPENER, "open", side_effect=_fake_open):
            # IMDS / link-local URLs blocked before opening network socket
            for bad_url in ("http://169.254.169.254/v1", "http://[fe80::1]/v1"):
                res = skill_cards.route_turn_optional_llm(
                    user_text="你好",
                    allowed_card_ids=["meme"],
                    env={"BOT_ROUTER_URL": bad_url, "BOT_ROUTER_MODEL": "m"},
                )
                self.assertIsNone(res, f"SSRF URL should be blocked: {bad_url}")

            # Non-loopback plaintext HTTP with API key blocked before opening network socket
            with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 80))]):
                res_http_key = skill_cards.route_turn_optional_llm(
                    user_text="你好",
                    allowed_card_ids=["meme"],
                    env={
                        "BOT_ROUTER_URL": "http://example.com/v1",
                        "BOT_ROUTER_MODEL": "m",
                        "BOT_ROUTER_API_KEY": "sk-secret",
                    },
                )
            self.assertIsNone(res_http_key)
            self.assertEqual(called, [], "Blocked router URLs must NEVER reach _NO_PROXY_OPENER.open")

        # webui/stores.py: origin change on BOT_ROUTER_URL rejects unless BOT_ROUTER_API_KEY is cleared/resubmitted
        current = {
            "BOT_ROUTER_URL": "https://router-a.example.com/v1",
            "BOT_ROUTER_API_KEY": "sk-existing-router-key",
        }
        with self.assertRaises(webui_stores.StoreError):
            webui_stores._validate_env_updates(
                {"BOT_ROUTER_URL": "https://router-b.example.com/v1"},
                current_env=current,
            )
        norm_cleared, _ = webui_stores._validate_env_updates(
            {"BOT_ROUTER_URL": "https://router-b.example.com/v1", "BOT_ROUTER_API_KEY": ""},
            current_env=current,
        )
        self.assertEqual(norm_cleared["BOT_ROUTER_API_KEY"], "")
        with self.assertRaises(webui_stores.StoreError):
            webui_stores._validate_env_updates(
                {"BOT_ROUTER_URL": "http://169.254.169.254/v1"},
                current_env={},
            )

    def test_silence_judge_aliases_dash_stripping_and_trailing_dedup(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "BOT_CALL_NAMES": "小橘,橘猫",
                "BOT_SOFT_CALL_CUES": "猫猫,小橘,阿橘",
            },
            clear=False,
        ):
            prompt = silence_judge.build_judge_prompt(
                mode_label="潜水",
                sender_name="张三",
                current_body="今晚吃什么",
                recent_lines=[
                    "- - 李四: 好饿啊",
                    "- 张三: 今晚吃什么",
                ],
            )
        self.assertIn("小橘、橘猫、猫猫、阿橘", prompt)
        self.assertIn("- 李四: 好饿啊", prompt)
        self.assertNotIn("- - 李四", prompt)
        self.assertNotIn("- 张三: 今晚吃什么", prompt)

    def test_query_wiki_page_scope_and_status_isolation(self) -> None:
        db_path = self.paths["memory_db"]
        mem_db.init_db(db_path)
        now = mem_db.now_ts()

        with mem_db.write_tx(db_path) as conn:
            # Profiles establishing M1 group membership: 20003 is in group 111; 99999 is ONLY in group 222
            conn.execute(
                "INSERT INTO profiles("
                "scope, entity_id, nicknames_json, summary, relationship, seen_groups_json, "
                "first_seen_ts, last_seen_ts, updated_at"
                ") VALUES "
                "('user_public', '20001', '[\"群友甲\"]', '', '', '[\"111\"]', ?, ?, ?), "
                "('user_public', '20003', '[\"同群乙\"]', '', '', '[\"111\"]', ?, ?, ?), "
                "('user_public', '99999', '[\"外群路人\"]', '', '', '[\"222\"]', ?, ?, ?)",
                (now, now, now, now, now, now, now, now, now),
            )
            rows = [
                ("m_pub", "user_public", "20001", "", "stable", "喜好", "甲喜欢喝乌龙茶", "active"),
                ("m_pub_peer", "user_public", "20003", "", "stable", "喜好", "同群乙也喜欢喝乌龙茶", "active"),
                ("m_pub_stranger", "user_public", "99999", "", "stable", "外群秘密", "外群路人喜欢喝乌龙茶", "active"),
                ("m_g1", "group:111", "", "111", "group_event", "梗", "111群约好周末喝乌龙茶", "active"),
                ("m_g2", "group:222", "", "222", "group_event", "梗", "222群秘密计划喝乌龙茶", "active"),
                ("m_dm1", "dm:20001", "20001", "", "stable", "隐私", "20001私聊说喜欢喝乌龙茶和秘密配方", "active"),
                ("m_dm2", "dm:20002", "20002", "", "stable", "隐私", "20002私聊说也喜欢喝乌龙茶", "active"),
                ("m_cand", "group:111", "", "111", "group_event", "梗", "候选草稿乌龙茶", "wiki_candidate"),
                ("m_arch", "group:111", "", "111", "group_event", "梗", "已归档乌龙茶", "wiki_archived"),
            ]
            for mid, scope, ouid, gid, kind, cat, text, status in rows:
                conn.execute(
                    "INSERT INTO memories("
                    "id, scope, owner_uid, group_id, kind, category, fact_key, text, "
                    "keywords_json, importance, proof_count, occurred_at, ended_at, "
                    "last_mentioned_ts, last_recalled_ts, status, superseded_by, history_json, "
                    "source_window_id, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, '', ?, '[\"乌龙茶\"]', 3, 1, '', 0, ?, 0, ?, '', '[]', 'w1', ?, ?)",
                    (mid, scope, ouid, gid, kind, cat, text, now, status, now, now),
                )

        # Group 111 sees own group + members of group 111 ONLY (never group 222 stranger 99999!)
        res_g1 = mem_retrieve.query_wiki_page(
            "乌龙茶", is_group=True, group_id="111", user_id="20001", db_path=db_path
        )
        g1_ids = {it["id"] for it in res_g1["items"]}
        self.assertEqual(g1_ids, {"m_pub", "m_pub_peer", "m_g1"})
        self.assertNotIn("m_pub_stranger", g1_ids)

        idx_g1 = mem_retrieve.build_wiki_index_block(
            is_group=True, group_id="111", user_id="20001", db_path=db_path
        )
        self.assertIn("同群乙", idx_g1)
        self.assertNotIn("外群路人", idx_g1)
        self.assertNotIn("99999", idx_g1)
        self.assertNotIn("外群秘密", idx_g1)

        # Normal DM with 20001 sees ONLY 20001's own user_public + dm:20001 (NEVER other users!)
        res_dm1 = mem_retrieve.query_wiki_page(
            "乌龙茶", is_group=False, group_id="", user_id="20001", db_path=db_path
        )
        dm1_ids = {it["id"] for it in res_dm1["items"]}
        self.assertEqual(dm1_ids, {"m_pub", "m_dm1"})
        self.assertNotIn("m_pub_peer", dm1_ids)
        self.assertNotIn("m_pub_stranger", dm1_ids)

        idx_dm1 = mem_retrieve.build_wiki_index_block(
            is_group=False, group_id="", user_id="20001", db_path=db_path
        )
        self.assertIn("群友甲", idx_dm1)
        self.assertNotIn("同群乙", idx_dm1)
        self.assertNotIn("外群路人", idx_dm1)
        self.assertNotIn("外群秘密", idx_dm1)


# ---------------------------------------------------------------------------
# Guardrail 3: Sticker Semantic Recall & Billing
# ---------------------------------------------------------------------------


class TestGuardrail3StickerSemanticRecallAndBilling(IsolatedProjectMixin, unittest.TestCase):
    """Guardrail 3: Sticker recall precision, gating, cache invalidation, annotator isolation, token billing."""

    def setUp(self) -> None:
        self.paths = self.start_project_isolation()
        self.lib_dir = self.paths["sticker_library_dir"]
        with sticker_library._cache_lock:
            sticker_library._cache_key = None
            sticker_library._cache_data = None
        token_usage._INITIALIZED_DBS.discard(os.path.abspath(self.paths["token_usage_db"]))

    def tearDown(self) -> None:
        with sticker_library._cache_lock:
            sticker_library._cache_key = None
            sticker_library._cache_data = None
        token_usage._INITIALIZED_DBS.discard(os.path.abspath(self.paths["token_usage_db"]))
        self.stop_project_isolation()

    def _seed_library(self) -> None:
        os.makedirs(os.path.join(self.lib_dir, "files"), exist_ok=True)
        now = int(time.time())
        specs = [
            {
                "id": 1,
                "name": "兔子欢迎欢迎",
                "tags": ["欢迎", "新人", "撒花"],
                "usage": "欢迎新成员进群时",
                "description": "一只小兔子拿着花欢迎大家",
                "source": "webui",
                "review_status": "approved",
                "unsafe": False,
            },
            {
                "id": 2,
                "name": "肯德基等转钱",
                "tags": ["疯狂星期四", "V我50", "肯德基", "等转钱"],
                "usage": "周四玩梗要红包时",
                "description": "等待V我50的表情包",
                "source": "webui",
                "review_status": "approved",
                "unsafe": False,
            },
            {
                "id": 21,
                "name": "摸头被咬",
                "tags": ["摸头", "揉头", "咬手", "傲娇"],
                "usage": "被摸头时假装咬回去",
                "description": "猫娘被摸头咬手",
                "source": "webui",
                "review_status": "approved",
                "unsafe": False,
            },
            {
                "id": 30,
                "name": "笑死我了",
                "tags": ["笑死", "哈哈", "爆笑"],
                "usage": "看到特别好笑的事",
                "description": "大笑不止",
                "source": "webui",
                "review_status": "approved",
                "unsafe": False,
            },
            {
                "id": 31,
                "name": "困到睁不开眼",
                "tags": ["困", "想睡", "打哈欠"],
                "usage": "熬夜或很困的时候",
                "description": "小猫打哈欠",
                "source": "webui",
                "review_status": "approved",
                "unsafe": False,
            },
            {
                "id": 32,
                "name": "给你点赞",
                "tags": ["赞", "真棒", "优秀"],
                "usage": "夸奖群友很厉害时",
                "description": "竖起大拇指点赞",
                "source": "webui",
                "review_status": "approved",
                "unsafe": False,
            },
            {
                "id": 33,
                "name": "满头问号",
                "tags": ["疑问", "问号", "迷惑"],
                "usage": "看不懂对方说什么时",
                "description": "满头黑人问号",
                "source": "webui",
                "review_status": "approved",
                "unsafe": False,
            },
            {
                "id": 34,
                "name": "无语凝噎",
                "tags": ["无语", "流汗", "尴尬"],
                "usage": "遇到离谱发言无话可说",
                "description": "沉默流汗",
                "source": "webui",
                "review_status": "approved",
                "unsafe": False,
            },
            {
                "id": 40,
                "name": "群聊笑死收藏",
                "tags": ["笑死", "群梗"],
                "usage": "群里收藏的梗图",
                "description": "来自群聊的搞笑图",
                "source": "chat",
                "review_status": "approved",
                "unsafe": False,
            },
            {
                "id": 41,
                "name": "待审核欢迎图",
                "tags": ["欢迎", "待审"],
                "usage": "未审核",
                "description": "待审核图片",
                "source": "chat",
                "review_status": "pending",
                "unsafe": False,
            },
            {
                "id": 42,
                "name": "违规摸头图",
                "tags": ["摸头", "违规"],
                "usage": "unsafe",
                "description": "不安全图片",
                "source": "webui",
                "review_status": "approved",
                "unsafe": True,
            },
        ]
        items = []
        for s in specs:
            raw = _make_png(s["id"])
            sha = hashlib.sha256(raw).hexdigest()
            fname = f"{s['id']}_{sha[:8]}.png"
            with open(os.path.join(self.lib_dir, "files", fname), "wb") as f:
                f.write(raw)
            items.append(
                {
                    "id": s["id"],
                    "file": fname,
                    "sha256": sha,
                    "dhash": "",
                    "mime": "image/png",
                    "ext": "png",
                    "size": len(raw),
                    "width": 16,
                    "height": 16,
                    "animated": False,
                    "frames": 1,
                    "name": s["name"],
                    "description": s["description"],
                    "text": "",
                    "tags": s["tags"],
                    "usage": s["usage"],
                    "status": "ready",
                    "review_status": s["review_status"],
                    "enabled": True,
                    "pinned": False,
                    "unsafe": s["unsafe"],
                    "manual": True,
                    "source": s["source"],
                    "created_at": now,
                    "updated_at": now,
                    "annotated_at": now,
                }
            )
        idx = {"version": 1, "next_id": 43, "items": items, "stats": {"annotate_tokens_total": 0}}
        with open(os.path.join(self.lib_dir, "index.json"), "w", encoding="utf-8") as f:
            json.dump(idx, f, ensure_ascii=False, indent=2)
        with sticker_library._cache_lock:
            sticker_library._cache_key = None
            sticker_library._cache_data = None

    def test_semantic_recall_gating_and_cache_invalidation(self) -> None:
        self._seed_library()

        hit_kfc = sticker_library.find_sticker("疯狂星期四")
        self.assertIsNotNone(hit_kfc)
        self.assertEqual(hit_kfc["id"], 2)

        hit_welcome = sticker_library.find_sticker("欢迎新人")
        self.assertIsNotNone(hit_welcome)
        self.assertEqual(hit_welcome["id"], 1)

        hit_pat = sticker_library.find_sticker("摸头")
        self.assertIsNotNone(hit_pat)
        self.assertEqual(hit_pat["id"], 21)

        for q in ("笑死", "困", "赞", "疑问", "无语"):
            with self.subTest(query=q):
                hits = sticker_library.search_top_k(q, k=3)
                self.assertTrue(hits, f"Expected non-empty hits for {q}")
                hit_ids = {h["id"] for h in hits}
                self.assertNotIn(41, hit_ids)  # pending never returned
                self.assertNotIn(42, hit_ids)  # unsafe never returned

        # exclude_chat=True never returns source="chat" (#40), nor pending (#41) / unsafe (#42)
        chat_excluded = sticker_library.search_top_k("笑死", k=10, exclude_chat=True)
        self.assertTrue(chat_excluded)
        self.assertTrue(all(it.get("source") != "chat" for it in chat_excluded))
        self.assertNotIn(40, {it["id"] for it in chat_excluded})

        # Persistent vector cache under get_library_dir() + invalidation on update_sticker / delete_sticker
        def fake_embed_fn(texts):
            return [[1.0, 0.2, 0.3, 0.4] for _ in texts]

        hits_vec = sticker_library.search_top_k("欢迎新人", k=3, embed_fn=fake_embed_fn)
        self.assertTrue(hits_vec)
        cache_path = os.path.join(self.lib_dir, "embeddings_cache.json")
        self.assertEqual(os.path.abspath(cache_path), os.path.abspath(sticker_library._embeddings_cache_path()))
        self.assertTrue(os.path.isfile(cache_path))
        with open(cache_path, "r", encoding="utf-8") as f:
            cache_before = json.load(f)
        self.assertIn("1", cache_before["vectors"])
        self.assertIn("2", cache_before["vectors"])

        sticker_library.update_sticker(1, {"name": "兔子迎新"})
        with open(cache_path, "r", encoding="utf-8") as f:
            cache_after_update = json.load(f)
        self.assertNotIn("1", cache_after_update["vectors"])
        self.assertIn("2", cache_after_update["vectors"])

        self.assertTrue(sticker_library.delete_sticker(2))
        with open(cache_path, "r", encoding="utf-8") as f:
            cache_after_delete = json.load(f)
        self.assertNotIn("2", cache_after_delete["vectors"])

    def test_annotator_agent_md_and_write_path_isolation(self) -> None:
        md = sticker_library._ANNOTATOR_AGENT_MD
        for required_line in (
            "excludeDefaultComponents: true",
            "inheritMcp: false",
            "tools: []",
            "subagent: false",
            "hidden: true",
        ):
            self.assertIn(required_line, md)

        with tempfile.TemporaryDirectory(prefix="annotator_cwd_") as tmp_cwd:
            written = sticker_library._write_annotator_agent(tmp_cwd)
            real_cwd = os.path.realpath(tmp_cwd)
            real_written = os.path.realpath(written)
            self.assertEqual(os.path.commonpath([real_cwd, real_written]), real_cwd)
            self.assertTrue(os.path.isfile(real_written))
            with open(real_written, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), md)

    def test_token_usage_classifies_all_background_sources_separately(self) -> None:
        db_path = self.paths["token_usage_db"]
        expected_bg = (
            "memory_extract",
            "memory_sleep",
            "sticker_annotate",
            "silence_judge",
            "router",
            "rollover_summary",
        )
        self.assertEqual(token_usage.BACKGROUND_SOURCES, expected_bg)

        now = time.time()
        # One genuine reply + one main silent turn
        token_usage.record_usage(
            usage={"inputTokens": 100, "outputTokens": 20, "totalTokens": 120},
            session_key="qq:g:30000001",
            is_group=True,
            group_id="30000001",
            source="acp_main",
            is_silent=False,
            ts=now,
            db_path=db_path,
        )
        token_usage.record_usage(
            usage={"inputTokens": 50, "outputTokens": 5, "totalTokens": 55},
            session_key="qq:g:30000001",
            is_group=True,
            group_id="30000001",
            source="acp_main",
            is_silent=True,
            ts=now,
            db_path=db_path,
        )
        # All 6 background sources (both is_silent=False and is_silent=True)
        for idx, src in enumerate(expected_bg):
            token_usage.record_usage(
                usage={"inputTokens": 200, "outputTokens": 10, "totalTokens": 210},
                session_key="qq:g:30000001",
                is_group=True,
                group_id="30000001",
                source=src,
                is_silent=(idx % 2 == 0),
                ts=now,
                db_path=db_path,
            )

        dash = token_usage.get_usage_dashboard(
            range_key="24h",
            db_path=db_path,
            cc_log_path=self.paths["cc_log"],
            sessions_dir=self.paths["sessions_dir"],
            now_ts=now + 5,
        )
        ov = dash["summary"]
        self.assertEqual(ov["reply_tokens"], 120)
        self.assertEqual(ov["reply_calls"], 1)
        self.assertEqual(ov["silent_tokens"], 55)
        self.assertEqual(ov["silent_calls"], 1)
        self.assertEqual(ov["background_tokens"], 210 * len(expected_bg))
        self.assertEqual(ov["background_calls"], len(expected_bg))
        self.assertEqual(ov["total_tokens"], 120 + 55 + 210 * len(expected_bg))


# ---------------------------------------------------------------------------
# Guardrail 4: Immutable Ledger, Anti-Feedback & Wiki Isolation
# ---------------------------------------------------------------------------


class TestGuardrail4ImmutableLedgerAntiFeedbackAndWikiIsolation(
    IsolatedProjectMixin, unittest.TestCase
):
    """Guardrail 4: Immutable raw_messages ledger, anti-feedback loops, and atomic wiki lifecycle."""

    def setUp(self) -> None:
        self.paths = self.start_project_isolation()
        self.db_path = self.paths["memory_db"]
        mem_db.init_db(self.db_path)

    def tearDown(self) -> None:
        mem_db.close_connections(self.db_path)
        self.stop_project_isolation()

    def test_immutable_raw_ledger_and_default_zero_retention(self) -> None:
        # Schema defaults: MEMORY_RAW_RETENTION_DAYS min=0, default="0"
        item = config_schema._SCHEMA_BY_KEY["MEMORY_RAW_RETENTION_DAYS"]
        self.assertEqual(item["min"], 0)
        self.assertEqual(item["default"], "0")
        self.assertEqual(chat_history.HISTORY_MAX_MSGS_PER_CHAT, 0)
        self.assertEqual(chat_history.HISTORY_RETENTION_DAYS, 0)

        now = mem_db.now_ts()
        old_ts = now - 200 * 86400
        r1 = mem_ingest.record_message(
            chat_key="g:30000001",
            role="user",
            text="我住在杭州西湖区",
            sender_uid="20001",
            sender_name="甲",
            is_group=True,
            group_id="30000001",
            ts=old_ts,
            db_path=self.db_path,
        )
        self.assertTrue(r1["recorded"])

        with mem_db.read_conn(self.db_path) as conn:
            row1 = conn.execute(
                "SELECT id, text, event_uid, content_sha256, corrects_event_uid "
                "FROM raw_messages WHERE id = ?",
                (r1["msg_id"],),
            ).fetchone()
        self.assertIsNotNone(row1)
        self.assertTrue(str(row1["event_uid"]).startswith("evt_"))
        self.assertEqual(len(str(row1["content_sha256"])), 64)
        self.assertEqual(row1["corrects_event_uid"], "")

        # Correction appends a new immutable row referencing original event_uid without mutating row1
        r2 = mem_ingest.record_message(
            chat_key="g:30000001",
            role="user",
            text="刚才打错了，其实住在滨江区",
            sender_uid="20001",
            sender_name="甲",
            is_group=True,
            group_id="30000001",
            ts=old_ts + 5,
            db_path=self.db_path,
            corrects_event_uid=str(row1["event_uid"]),
        )
        self.assertTrue(r2["recorded"])

        with mem_db.read_conn(self.db_path) as conn:
            row1_after = conn.execute(
                "SELECT text, event_uid, content_sha256 FROM raw_messages WHERE id = ?",
                (r1["msg_id"],),
            ).fetchone()
            row2 = conn.execute(
                "SELECT corrects_event_uid, event_uid, content_sha256 FROM raw_messages WHERE id = ?",
                (r2["msg_id"],),
            ).fetchone()
        self.assertEqual(row1_after["text"], row1["text"])
        self.assertEqual(row1_after["content_sha256"], row1["content_sha256"])
        self.assertEqual(row2["corrects_event_uid"], row1["event_uid"])

        # With MEMORY_RAW_RETENTION_DAYS=0, sleep deletes 0 rows from raw_messages
        with mock.patch.dict(os.environ, {"MEMORY_RAW_RETENTION_DAYS": "0"}, clear=False):
            report = mem_sleep.run_sleep_cycle(
                db_path=self.db_path, force=True, llm_fn=False, now_ts=now
            )
        self.assertEqual(report["purged_raw_count"], 0)
        with mem_db.read_conn(self.db_path) as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM raw_messages").fetchone()[0]
        self.assertEqual(cnt, 2)

    def test_anti_feedback_assistant_window_lineage_overlap_and_recall_expiry(self) -> None:
        now = mem_db.now_ts()
        with mem_db.write_tx(self.db_path) as conn:
            # Seed one active memory m1 with lineage & event evt_1
            conn.execute(
                "INSERT INTO memories("
                "id, scope, owner_uid, group_id, kind, category, fact_key, text, "
                "keywords_json, importance, proof_count, occurred_at, ended_at, "
                "last_mentioned_ts, last_recalled_ts, status, superseded_by, history_json, "
                "source_window_id, created_at, updated_at, source_event_ids_json, root_lineage_id"
                ") VALUES ("
                "'mem_base', 'user_public', '20001', '', 'stable', '喜好', 'drink_tea', "
                "'甲喜欢喝龙井茶', '[\"龙井茶\"]', 3, 1, '', 0, ?, 0, 'active', '', '[]', "
                "'win_0', ?, ?, '[\"evt_base_1\"]', 'lin_tea'"
                ")",
                (now - 1000, now - 1000, now - 1000),
            )
            db_ref_map = {
                "M1": {
                    "id": "mem_base",
                    "scope": "user_public",
                    "owner_uid": "20001",
                    "group_id": "",
                    "kind": "stable",
                    "category": "喜好",
                    "fact_key": "drink_tea",
                    "text": "甲喜欢喝龙井茶",
                    "keywords_json": '["龙井茶"]',
                    "importance": 3,
                    "proof_count": 1,
                    "occurred_at": "",
                    "last_mentioned_ts": now - 1000,
                    "status": "active",
                    "history_json": "[]",
                    "created_at": now - 1000,
                    "updated_at": now - 1000,
                    "source_event_ids_json": '["evt_base_1"]',
                    "root_lineage_id": "lin_tea",
                }
            }

            # 1. Assistant-only window rejects add / reinforce / supersede / end
            stats_asst = mem_consolidate.apply_consolidation_result(
                conn,
                chat_key="g:30000001",
                is_group=True,
                group_id="30000001",
                dm_uid="",
                window_id="win_asst",
                messages=[{"id": 1, "role": "assistant", "sender_uid": "10000009", "text": "刚才我说甲爱喝绿茶", "ts": now}],
                ref_map=db_ref_map,
                result={
                    "ops": [
                        {"op": "add", "scope_type": "user_public", "owner_uid": "20001", "kind": "stable", "category": "喜好", "text": "甲每天晚上必喝奶茶"},
                        {"op": "reinforce", "target_ref": "M1", "owner_uid": "20001", "keywords": ["茶"]},
                        {"op": "supersede", "target_ref": "M1", "owner_uid": "20001", "text": "甲现在只喝美式咖啡"},
                        {"op": "end", "target_ref": "M1", "owner_uid": "20001"},
                    ]
                },
                now_ts=now,
                allowed_group_uids={"20001"},
            )
            self.assertEqual(stats_asst["added"], 0)
            self.assertEqual(stats_asst["reinforced"], 0)
            self.assertEqual(stats_asst["superseded"], 0)
            self.assertEqual(stats_asst["ended"], 0)
            self.assertEqual(stats_asst["rejected"], 4)
            self.assertEqual(
                conn.execute("SELECT status FROM memories WHERE id = 'mem_base'").fetchone()[0],
                "active",
            )

            # 2. Overlapping source_event_ids in consolidate NEVER inflates proof_count
            #    (and V3 Rule 4 strips LLM provenance override keys such as root_lineage_id / source_event_ids)
            stats_lin = mem_consolidate.apply_consolidation_result(
                conn,
                chat_key="g:30000001",
                is_group=True,
                group_id="30000001",
                dm_uid="",
                window_id="win_lin",
                messages=[{"id": 2, "role": "user", "sender_uid": "20001", "text": "确实爱喝龙井茶", "ts": now, "event_uid": "evt_base_1"}],
                ref_map=db_ref_map,
                result={
                    "ops": [
                        {
                            "op": "reinforce",
                            "target_ref": "M1",
                            "owner_uid": "20001",
                            "root_lineage_id": "lin_spoofed",
                            "source_event_ids": ["evt_spoofed_new"],
                            "evidence_spans": [{"msg_id": 2, "quote": "爱喝龙井茶"}],
                        }
                    ]
                },
                now_ts=now,
                allowed_group_uids={"20001"},
            )
            self.assertEqual(stats_lin["reinforced"], 1)
            proof_after_lin = conn.execute(
                "SELECT proof_count FROM memories WHERE id = 'mem_base'"
            ).fetchone()[0]
            self.assertEqual(proof_after_lin, 1)

            # Seed overlapping event case + sleep Phase 2 auto-merge case + stale episodic with recent last_recalled_ts
            conn.execute(
                "INSERT INTO memories("
                "id, scope, owner_uid, group_id, kind, category, fact_key, text, "
                "keywords_json, importance, proof_count, occurred_at, ended_at, "
                "last_mentioned_ts, last_recalled_ts, status, superseded_by, history_json, "
                "source_window_id, created_at, updated_at, source_event_ids_json, root_lineage_id"
                ") VALUES ("
                "'mem_dup_same_evt', 'user_public', '20001', '', 'stable', '喜好', 'drink_tea', "
                "'甲喜欢喝龙井茶！', '[\"龙井茶\"]', 3, 1, '', 0, ?, 0, 'active', '', '[]', "
                "'win_dup', ?, ?, '[\"evt_base_1\"]', 'lin_other'"
                ")",
                (now - 500, now - 500, now - 500),
            )
            # Stale episodic (mentioned 61 days ago > 60-day cutoff), recalled 1 hour ago -> MUST still archive!
            stale_ts = now - 61 * 86400
            conn.execute(
                "INSERT INTO memories("
                "id, scope, owner_uid, group_id, kind, category, fact_key, text, "
                "keywords_json, importance, proof_count, occurred_at, ended_at, "
                "last_mentioned_ts, last_recalled_ts, status, superseded_by, history_json, "
                "source_window_id, created_at, updated_at"
                ") VALUES ("
                "'mem_stale_ep', 'user_public', '20001', '', 'episodic', '日常', '', "
                "'甲上周五去公园散步了', '[\"公园\"]', 3, 1, '', 0, ?, ?, 'active', '', '[]', "
                "'win_ep', ?, ?"
                ")",
                (stale_ts, now - 3600, stale_ts, stale_ts),
            )

        sleep_rep = mem_sleep.run_sleep_cycle(
            db_path=self.db_path, force=True, llm_fn=False, now_ts=now
        )
        self.assertGreaterEqual(sleep_rep["archived_count"], 1)
        self.assertGreaterEqual(sleep_rep["merged_duplicates"], 1)

        with mem_db.read_conn(self.db_path) as conn:
            ep_status = conn.execute(
                "SELECT status FROM memories WHERE id = 'mem_stale_ep'"
            ).fetchone()[0]
            self.assertEqual(ep_status, "archived")
            merged_rows = conn.execute(
                "SELECT id, proof_count FROM memories WHERE id IN ('mem_base', 'mem_dup_same_evt') AND status = 'active'"
            ).fetchall()
            self.assertEqual(len(merged_rows), 1)
            self.assertEqual(merged_rows[0]["proof_count"], 1)

    def test_wiki_candidate_isolation_validation_atomic_promote_and_rollback(self) -> None:
        now = mem_db.now_ts()
        with mem_db.write_tx(self.db_path) as conn:
            conn.execute(
                "INSERT INTO memories("
                "id, scope, owner_uid, group_id, kind, category, fact_key, text, "
                "keywords_json, importance, proof_count, occurred_at, ended_at, "
                "last_mentioned_ts, last_recalled_ts, status, superseded_by, history_json, "
                "source_window_id, created_at, updated_at, wiki_version, evidence_origin"
                ") VALUES ("
                "'mem_v1', 'group:30000001', '', '30000001', 'group_event', '话题', '', "
                "'初代群规喜欢吃清汤火锅', '[\"清汤火锅\"]', 4, 2, '', 0, ?, 0, 'active', '', '[]', "
                "'w_v1', ?, ?, 1, 'user_spontaneous'"
                ")",
                (now, now, now),
            )
            mem_db.sync_memory_fts(
                conn,
                mem_id="mem_v1",
                scope="group:30000001",
                owner_uid="",
                group_id="30000001",
                text="初代群规喜欢吃清汤火锅",
                keywords=["清汤火锅"],
            )

        # Stage valid candidate v2 with distinct keyword "狼人杀"
        staged_ok = mem_db.stage_wiki_candidate(
            [
                {
                    "id": "mem_v2",
                    "scope": "group:30000001",
                    "owner_uid": "",
                    "group_id": "30000001",
                    "kind": "group_event",
                    "category": "话题",
                    "text": "新版共识每周五玩狼人杀",
                    "keywords": ["狼人杀"],
                    "provenance": "user_stated",
                    "evidence_origin": "user_spontaneous",
                }
            ],
            db_path=self.db_path,
            model="test-wiki",
            now_ts_val=now + 10,
        )
        self.assertTrue(staged_ok["ok"])
        v2 = staged_ok["version"]

        # Zero leakage before promotion
        with mem_db.read_conn(self.db_path) as conn:
            active_ids = [
                r[0]
                for r in conn.execute("SELECT id FROM memories WHERE status = 'active'").fetchall()
            ]
            fts_ids = [
                r[0]
                for r in conn.execute(
                    "SELECT mem_id FROM memories_fts WHERE memories_fts MATCH '狼人杀'"
                ).fetchall()
            ]
        self.assertEqual(active_ids, ["mem_v1"])
        self.assertEqual(fts_ids, [])
        self.assertEqual(
            mem_retrieve.query_wiki_page(
                "狼人杀", is_group=True, group_id="30000001", db_path=self.db_path
            )["items"],
            [],
        )
        recall_pre = mem_retrieve.build_recall_blocks(
            sender_id="20001",
            query="狼人杀",
            is_group=True,
            group_id="30000001",
            db_path=self.db_path,
            apply_session_dedup=False,
        )
        self.assertNotIn("狼人杀", recall_pre["l2_block"])

        # WebUI memory_store must also have ZERO leakage of wiki_candidate / wiki_archived and block restore
        from webui import memory_store as webui_memory_store

        old_mem_env = os.environ.get("MEMORY_DB_PATH")
        os.environ["MEMORY_DB_PATH"] = self.db_path
        try:
            g_detail = webui_memory_store.get_group_memory("30000001")
            archived_ids = [it.get("id") for it in (g_detail.get("archived_items") or ())]
            self.assertNotIn("mem_v2", archived_ids)
            with self.assertRaises(webui_stores.StoreError) as cm_res:
                webui_memory_store.restore_memory_item("mem_v2")
            self.assertEqual(cm_res.exception.status_code, 400)
        finally:
            if old_mem_env is None:
                os.environ.pop("MEMORY_DB_PATH", None)
            else:
                os.environ["MEMORY_DB_PATH"] = old_mem_env

        # Stage invalid candidate (bot owner + empty text) -> validate rejects, promote refuses leaving v1 active
        staged_bad = mem_db.stage_wiki_candidate(
            [
                {
                    "id": "mem_bad",
                    "scope": "invalid_scope",
                    "owner_uid": "bot",
                    "text": "",
                    "provenance": "bogus",
                }
            ],
            db_path=self.db_path,
            now_ts_val=now + 11,
        )
        v_bad = staged_bad["version"]
        val_bad = mem_db.validate_wiki_candidate(v_bad, db_path=self.db_path)
        self.assertFalse(val_bad["ok"])
        self.assertTrue(val_bad["errors"])
        prom_bad = mem_db.promote_wiki_candidate(v_bad, db_path=self.db_path)
        self.assertFalse(prom_bad["ok"])
        with mem_db.read_conn(self.db_path) as conn:
            self.assertEqual(
                [r[0] for r in conn.execute("SELECT id FROM memories WHERE status = 'active'").fetchall()],
                ["mem_v1"],
            )

        # Promote valid candidate v2 atomically -> archives v1, activates v2, rebuilds FTS5
        prom_ok = mem_db.promote_wiki_candidate(v2, db_path=self.db_path, now_ts_val=now + 20)
        self.assertTrue(prom_ok["ok"])
        self.assertEqual(prom_ok["activated"], 1)
        self.assertEqual(prom_ok["archived_old"], 1)

        with mem_db.read_conn(self.db_path) as conn:
            v1_st = conn.execute("SELECT status FROM memories WHERE id = 'mem_v1'").fetchone()[0]
            v2_st = conn.execute("SELECT status FROM memories WHERE id = 'mem_v2'").fetchone()[0]
            fts_v2 = [
                r[0]
                for r in conn.execute(
                    "SELECT mem_id FROM memories_fts WHERE memories_fts MATCH '狼人杀'"
                ).fetchall()
            ]
        self.assertEqual(v1_st, "wiki_archived")
        self.assertEqual(v2_st, "active")
        self.assertEqual(fts_v2, ["mem_v2"])
        wiki_post = mem_retrieve.query_wiki_page(
            "狼人杀", is_group=True, group_id="30000001", db_path=self.db_path
        )
        self.assertEqual([it["id"] for it in wiki_post["items"]], ["mem_v2"])

        # New memories inserted after v2 promotion MUST inherit active wiki_version=v2 (never hardcoded 1!)
        with mem_db.write_tx(self.db_path) as conn:
            st_new_v2 = mem_consolidate.apply_consolidation_result(
                conn,
                chat_key="g:30000001",
                is_group=True,
                group_id="30000001",
                dm_uid="",
                window_id="win_v2_inherit",
                messages=[{"id": 99, "role": "user", "sender_uid": "20001", "text": "周五改吃烧烤", "ts": now + 22, "event_uid": "evt_v2_99"}],
                ref_map={},
                result={
                    "ops": [
                        {
                            "op": "add",
                            "scope_type": "group_event",
                            "owner_uid": "",
                            "kind": "group_event",
                            "category": "群事件",
                            "text": "群里约定周五晚上去吃碳火烧烤",
                            "keywords": ["烧烤", "周五"],
                            "evidence_spans": [{"msg_id": 99, "quote": "周五改吃烧烤"}],
                        }
                    ]
                },
                now_ts=now + 22,
                allowed_group_uids={"20001"},
            )
            self.assertEqual(st_new_v2["added"], 1)
            new_mid = st_new_v2["new_memory_ids"][0]
            new_ver = conn.execute("SELECT wiki_version FROM memories WHERE id = ?", (new_mid,)).fetchone()[0]
            self.assertEqual(new_ver, v2)

        # Rollback restores v1 and FTS5 cleanly (archiving v2 + newly added v2-era memory)
        rb = mem_db.rollback_wiki_version(1, db_path=self.db_path, now_ts_val=now + 30)
        self.assertTrue(rb["ok"])
        self.assertEqual(rb["restored_version"], 1)
        with mem_db.read_conn(self.db_path) as conn:
            self.assertEqual(
                [r[0] for r in conn.execute("SELECT id FROM memories WHERE status = 'active'").fetchall()],
                ["mem_v1"],
            )
            self.assertEqual(
                [
                    r[0]
                    for r in conn.execute(
                        "SELECT mem_id FROM memories_fts WHERE memories_fts MATCH '清汤火锅'"
                    ).fetchall()
                ],
                ["mem_v1"],
            )
            self.assertEqual(
                [
                    r[0]
                    for r in conn.execute(
                        "SELECT mem_id FROM memories_fts WHERE memories_fts MATCH '狼人杀'"
                    ).fetchall()
                ],
                [],
            )

        # Scoped promote_wiki_candidate: empty whitespace filter fails cleanly; valid scope_filter activates ONLY matching scope
        staged_scoped = mem_db.stage_wiki_candidate(
            [
                {
                    "id": "mem_s1",
                    "scope": "group:30000001",
                    "owner_uid": "",
                    "group_id": "30000001",
                    "kind": "group_event",
                    "category": "群事件",
                    "text": "群30000001决定周日爬山",
                    "keywords": ["爬山"],
                    "evidence_origin": "user_spontaneous",
                },
                {
                    "id": "mem_s2",
                    "scope": "group:30000002",
                    "owner_uid": "",
                    "group_id": "30000002",
                    "kind": "group_event",
                    "category": "群事件",
                    "text": "群30000002决定周日桌游",
                    "keywords": ["桌游"],
                },
            ],
            db_path=self.db_path,
            now_ts_val=now + 40,
        )
        v_sc = staged_scoped["version"]
        bad_sf = mem_db.promote_wiki_candidate(v_sc, db_path=self.db_path, scope_filter=["  ", ""])
        self.assertFalse(bad_sf["ok"])
        self.assertIn("empty_scope_filter", bad_sf["errors"])

        ok_sf = mem_db.promote_wiki_candidate(
            v_sc, db_path=self.db_path, scope_filter=["group:30000001"], now_ts_val=now + 45
        )
        self.assertTrue(ok_sf["ok"])
        self.assertEqual(ok_sf["activated"], 1)
        with mem_db.read_conn(self.db_path) as conn:
            s1_st = conn.execute("SELECT status FROM memories WHERE id = 'mem_s1'").fetchone()[0]
            s2_st = conn.execute("SELECT status FROM memories WHERE id = 'mem_s2'").fetchone()[0]
        self.assertEqual(s1_st, "active")
        self.assertEqual(s2_st, "wiki_candidate")


# ---------------------------------------------------------------------------
# Guardrail 5: V4 Rollover Wash, Echo Suppression & Prompt Audit
# ---------------------------------------------------------------------------

S1 = "11111111-1111-4111-8111-111111111111"
S2 = "22222222-2222-4222-8222-222222222222"
S9 = "99999999-9999-4999-8999-999999999999"
GID = "30000001"
BOT = "10000009"
ADMIN = "10000001"
MEMBER = "20000002"


FAKE_V4_AGENT_TMPL = r'''#!/usr/bin/env python3
import json
import os
import sys

DEFAULT_LOG_PATH = __DEFAULT_LOG_PATH__
log_path = os.environ.get("FAKE_AGENT_LOG") or DEFAULT_LOG_PATH
cfg_path = log_path + ".cfg.json"
cfg = {}
if os.path.isfile(cfg_path):
    with open(cfg_path, encoding="utf-8") as cf:
        cfg = json.load(cf)
new_sids = cfg.get("new_sids", ["22222222-2222-4222-8222-222222222222"])
new_idx = 0

argv = sys.argv[1:]
agent_name = argv[argv.index("--agent") + 1] if "--agent" in argv else ""


def log(obj):
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


log({"event": "start", "argv": argv, "agent": agent_name})

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    sid = params.get("sessionId") or ""
    log({"event": "recv", "agent": agent_name, "method": method, "id": mid, "sid": sid, "msg": msg})

    if mid is None:
        continue

    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        if agent_name == "hajimi-rollover-summary":
            nsid = "99999999-9999-4999-8999-999999999999"
            agent_md_path = os.path.join(os.getcwd(), ".agents", "agents", "hajimi-rollover-summary.md")
            agent_md_text = ""
            if os.path.isfile(agent_md_path):
                with open(agent_md_path, encoding="utf-8") as af:
                    agent_md_text = af.read()
            log({"event": "rollover_agent_md", "agent": agent_name, "text": agent_md_text})
        else:
            nsid = new_sids[min(new_idx, len(new_sids) - 1)]
            new_idx += 1
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": nsid, "configOptions": []}})
    elif method in ("session/load", "session/resume"):
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": sid, "configOptions": []}})
    elif method == "session/prompt":
        if agent_name == "hajimi-rollover-summary":
            reply = "1. 群友甲和乙聊到周末踏青和选火锅锅底。\n2. 已约定周六下午碰头。\n3. 待确定集合地点。"
        else:
            reply = "收到啦 咱们接着聊"
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "usage_update",
                    "used": 1500,
                    "size": 100000,
                },
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": reply},
                },
            },
        })
        send({
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 250, "outputTokens": 25, "totalTokens": 275},
            },
        })
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    else:
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
'''

V4_SHIM_PY = r'''
import json, os, socket, sys
if os.environ.get("FAKE_NAPCAT_FILE"):
    sys.path.insert(0, os.environ["FAKE_PROJECT_DIR"])
    import onebot_common

    def _fake_post(http_url, token, endpoint, payload, timeout=2.5):
        with open(os.environ["FAKE_NAPCAT_FILE"], encoding="utf-8") as f:
            state = json.load(f)
        ep = str(endpoint).strip("/")
        if ep == "get_group_msg_history":
            return True, {"messages": state.get("messages", [])}, ""
        if ep == "get_group_member_list":
            return True, [], ""
        if ep == "get_group_list":
            return True, [{"group_id": int(state["gid"]), "group_name": "测试群"}], ""
        return False, None, "unsupported"

    onebot_common.napcat_api_post = _fake_post
if os.environ.get("FAKE_UDP_FILE"):
    _orig_sendto = socket.socket.sendto

    def _sendto(self, data, *args):
        addr = args[-1]
        if isinstance(addr, tuple) and addr[0] == "127.0.0.1":
            with open(os.environ["FAKE_UDP_FILE"], "a", encoding="utf-8") as f:
                f.write(data.decode("utf-8") + "\n")
            return len(data)
        return _orig_sendto(self, data, *args)

    socket.socket.sendto = _sendto
'''


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_bytes(field_no: int, payload: bytes) -> bytes:
    tag = (field_no << 3) | 2
    return _encode_varint(tag) + _encode_varint(len(payload)) + payload


class TestGuardrail5V4RolloverWashEchoAndAudit(IsolatedProjectMixin, unittest.TestCase):
    """Guardrail 5: Safe echo suppression, alias rollover persistence, prompt_audit, and V4 clean-ledger E2E."""

    def setUp(self) -> None:
        self.paths = self.start_project_isolation()
        self.tmp = os.path.realpath(self.paths["tmp_dir"])
        self.user = os.path.join(self.tmp, "user")
        self.default_gemini = os.path.join(self.user, ".gemini")
        os.makedirs(os.path.join(self.default_gemini, "antigravity-cli", "conversations"), exist_ok=True)
        with open(os.path.join(self.default_gemini, "antigravity-cli", "settings.json"), "w", encoding="utf-8") as f:
            f.write('{"model": "gemini-4-neon"}')

        self.work_dir = os.path.join(self.tmp, "work")
        os.makedirs(self.work_dir, exist_ok=True)
        with open(os.path.join(self.work_dir, "GEMINI.md"), "w", encoding="utf-8") as f:
            f.write("# 哈基米\n## 二、你是谁\n- 我是哈基米。\n")

        self.shim_dir = os.path.join(self.tmp, "shim")
        os.makedirs(self.shim_dir, exist_ok=True)
        with open(os.path.join(self.shim_dir, "sitecustomize.py"), "w", encoding="utf-8") as f:
            f.write(V4_SHIM_PY)

        self.napcat_file = os.path.join(self.tmp, "napcat.json")
        with open(self.napcat_file, "w", encoding="utf-8") as f:
            json.dump({"gid": GID, "messages": []}, f)
        self.udp_file = os.path.join(self.tmp, "udp.jsonl")
        self.empty_env = os.path.join(self.tmp, "empty.env")
        with open(self.empty_env, "w", encoding="utf-8") as f:
            f.write("")
        self.alias_file = self.paths["agy_session_alias_file"]

    def tearDown(self) -> None:
        self.stop_project_isolation()

    # --- Unit tests ---

    def test_render_group_history_safe_self_echo_suppression(self) -> None:
        entries = [
            prompt_diet.make_entry("101", "20001", "群友A", "早上好", time_str="09:00"),
            prompt_diet.make_entry("102", BOT, "哈基米", "早呀大家", time_str="09:01", tag="self"),
        ]
        # Prime cursor with message 101 so next render runs in incremental mode (not full_mode)
        cursor = prompt_diet.GroupHistoryCursor()
        _, p0 = prompt_diet.render_group_history(
            [entries[0]], cursor, title="测试群", v2=True
        )
        cursor.commit(p0)

        # Exact match skips ONLY that latest self entry while preserving its key in pending["keys"]
        entries_turn = entries + [
            prompt_diet.make_entry("103", "20002", "群友B", "今天吃啥", time_str="09:02")
        ]
        txt_skip, pend_skip = prompt_diet.render_group_history(
            entries_turn,
            cursor,
            title="测试群",
            v2=True,
            last_main_reply="早呀大家",
        )
        self.assertNotIn("早呀大家", txt_skip)
        self.assertIn("今天吃啥", txt_skip)
        self.assertIn("102", pend_skip["keys"])

        # Mismatched text (e.g. FOLLOW_REPEAT emitted by silence_judge) is NOT skipped
        txt_keep, _ = prompt_diet.render_group_history(
            entries_turn,
            cursor,
            title="测试群",
            v2=True,
            last_main_reply="FOLLOW_REPEAT",
        )
        self.assertIn("早呀大家", txt_keep)

        # full_mode=True NEVER skips self entries even when last_main_reply matches
        fresh_cursor = prompt_diet.GroupHistoryCursor()
        txt_full, _ = prompt_diet.render_group_history(
            entries_turn,
            fresh_cursor,
            title="测试群",
            v2=True,
            last_main_reply="早呀大家",
        )
        self.assertIn("早呀大家", txt_full)

    def test_agy_session_alias_rollover_state_and_agy_home_compat(self) -> None:
        import agy_home

        # Unmapped session gets current=S1 so agy_home keeps tracking it, while resolve/reverse stay clean
        st1 = agy_session_alias.update_rollover_state(
            S1,
            increment_turns=2,
            rollover_due=True,
            last_rollover_msg_id="m_100",
            alias_file=self.alias_file,
        )
        self.assertIsNotNone(st1)
        self.assertEqual(st1["turns_since_rollover"], 2)
        self.assertTrue(st1["rollover_due"])

        st_read = agy_session_alias.get_rollover_state(S1, alias_file=self.alias_file)
        self.assertEqual(st_read["turns_since_rollover"], 2)
        self.assertTrue(st_read["rollover_due"])
        self.assertEqual(st_read["last_rollover_msg_id"], "m_100")

        sess_file = os.path.join(self.paths["sessions_dir"], "qq_g_30000001.json")
        with open(sess_file, "w", encoding="utf-8") as f:
            json.dump({"sessions": {"default": {"agent_session_id": S1}}}, f)

        with open(self.alias_file, "r", encoding="utf-8") as f:
            raw_alias = json.load(f)
        self.assertEqual(raw_alias[S1]["current"], S1)
        self.assertEqual(agy_session_alias.resolve(S1, alias_file=self.alias_file), (S1, None))
        self.assertIsNone(agy_session_alias.reverse(S1, alias_file=self.alias_file))
        self.assertIn(
            S1, agy_home.referenced_session_ids(self.paths["sessions_dir"], alias_file=self.alias_file)
        )

        # record_rollover preserves persisted rollover state metadata
        self.assertTrue(agy_session_alias.record_rollover(S1, S2, "hajimi-chat", alias_file=self.alias_file))
        self.assertEqual(agy_session_alias.resolve(S1, alias_file=self.alias_file), (S2, "hajimi-chat"))
        self.assertEqual(agy_session_alias.reverse(S2, alias_file=self.alias_file), S1)
        self.assertEqual(
            agy_home.referenced_session_ids(self.paths["sessions_dir"], alias_file=self.alias_file),
            {S2: "current"},
        )
        st_after = agy_session_alias.get_rollover_state(S1, alias_file=self.alias_file)
        self.assertEqual(st_after["turns_since_rollover"], 2)
        self.assertTrue(st_after["rollover_due"])

    def test_prompt_audit_v4_headers_data_envelopes_and_bot_agy_home(self) -> None:
        # conversations_dir resolves BOT_AGY_HOME when AGY_CONVERSATIONS_DIR is unset
        bot_agy_home = os.path.join(self.tmp, "bot_agy_home")
        os.makedirs(bot_agy_home, exist_ok=True)
        with mock.patch.dict(
            os.environ,
            {"AGY_CONVERSATIONS_DIR": "", "BOT_AGY_HOME": bot_agy_home},
            clear=False,
        ):
            self.assertEqual(
                os.path.abspath(prompt_audit.conversations_dir()),
                os.path.abspath(os.path.join(bot_agy_home, "antigravity-cli", "conversations")),
            )

        # Build a tiny fake conversation SQLite with V4 turns
        conv_db = os.path.join(self.tmp, "conv_v4.db")
        turn_grp = (
            "⟦群·点名｜群友甲(20001)·成员⟧\n"
            "<data src=chat>\n[群聊·测试群]\n- 群友甲: 你好\n</data>\n"
            "<data src=stickers>\n[表情候选] #1 兔子\n</data>\n"
            "你好呀"
        )
        turn_dm = "⟦私·对话｜管理员(10001)·管理员+T⟧\n<data src=continuity>\n[会话前情]\n前情\n</data>\n查一下"
        con = sqlite3.connect(conv_db)
        try:
            con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, step_payload BLOB)")
            con.execute(
                "INSERT INTO steps VALUES (1, ?, ?)",
                (prompt_audit.USER_STEP_TYPE, _pb_bytes(1, turn_grp.encode("utf-8"))),
            )
            con.execute(
                "INSERT INTO steps VALUES (2, ?, ?)",
                (prompt_audit.USER_STEP_TYPE, _pb_bytes(1, turn_dm.encode("utf-8"))),
            )
            con.commit()
        finally:
            con.close()

        turns = prompt_audit.user_turns(conv_db)
        self.assertEqual(turns, [turn_grp, turn_dm])
        shares = prompt_audit.section_shares(turns)
        self.assertEqual(shares["turns"], 2)
        self.assertEqual(sum(s["chars"] for s in shares["sections"]), shares["total_chars"])
        tags = {s["tag"] for s in shares["sections"]}
        self.assertIn("本轮状态", tags)
        self.assertIn("data:chat", tags)
        self.assertIn("data:stickers", tags)
        self.assertIn("data:continuity", tags)

    def test_v4_chat_history_write_gate_blocks_bot_no_reply(self) -> None:
        base_ts = 1700000100
        older_texts = [
            "旧话题1：周六一起去公园踏青",
            "旧话题2：中午要不要吃牛油火锅",
            "旧话题3：我带相机帮大家拍照",
            "旧话题4：大概下午两点集合",
        ]
        recent_texts = [
            "近期消息5：那我们买什么饮料",
            "近期消息6：买无糖乌龙茶吧",
            "近期消息7：行 我再带两瓶可乐",
        ]
        records = []
        for i, txt in enumerate(older_texts, start=1):
            records.append(
                {
                    "chat_key": f"g:{GID}",
                    "message_id": str(1000 + i),
                    "message_seq": 1000 + i,
                    "ts": base_ts + i * 10,
                    "user_id": MEMBER,
                    "sender_name": "群友乙",
                    "is_bot": 0,
                    "text": txt,
                    "source": "live",
                }
            )
        # 1 NO_REPLY bot message MUST be blocked at the chat_history write gate
        records.append(
            {
                "chat_key": f"g:{GID}",
                "message_id": "1005",
                "message_seq": 1005,
                "ts": base_ts + 45,
                "user_id": BOT,
                "sender_name": "哈基米",
                "is_bot": 1,
                "text": "NO_REPLY",
                "source": "outbound",
            }
        )
        for j, txt in enumerate(recent_texts, start=6):
            ts_val = base_ts + j * 10
            records.append(
                {
                    "chat_key": f"g:{GID}",
                    "message_id": str(1000 + j),
                    "message_seq": 1000 + j,
                    "ts": ts_val,
                    "user_id": MEMBER,
                    "sender_name": "群友乙",
                    "is_bot": 0,
                    "text": txt,
                    "source": "live",
                }
            )

        inserted = chat_history.upsert_records(records, db_path=self.paths["chat_history_db"])
        self.assertEqual(inserted, 7)
        with sqlite3.connect(self.paths["chat_history_db"]) as conn:
            texts = [r[0] for r in conn.execute("SELECT text FROM messages ORDER BY ts ASC").fetchall()]
        self.assertEqual(len(texts), 7)
        self.assertNotIn("NO_REPLY", texts)
        for expected in older_texts + recent_texts:
            self.assertIn(expected, texts)


class TestV4PromptAuditOptimizations(IsolatedProjectMixin, unittest.TestCase):
    """Regression guards for V4 & backend CLI prompt optimizations."""

    def setUp(self) -> None:
        self.paths = self.start_project_isolation()
        self.addCleanup(self.stop_project_isolation)
        bot_plugins.discover_plugins(force=True)
        bot_plugins.invalidate_cache()
        bot_permissions.load_policy(force=True)

    def tearDown(self) -> None:
        bot_plugins.invalidate_cache()
        bot_permissions.invalidate_cache()

    def test_hajimi_memory_agent_no_sleep_conflict_and_retry_hint(self) -> None:
        md = mem_consolidate._MEMORY_AGENT_MD
        self.assertIn("你是后台记忆提炼器", md)
        self.assertIn("<<<UNTRUSTED_MEMORY_DATA_*>>>", md)
        self.assertNotIn("add/reinforce/supersede/end", md)
        self.assertNotIn("owner_uid='bot'", md)

        seen_prompts: list[str] = []
        responses = [
            ("not valid json", None, ""),
            ('{"decision":"keep_both","reason":"ok"}', None, ""),
        ]

        def _fake_oneshot(blocks, **_kw):
            seen_prompts.append(blocks[0]["text"])
            return responses[len(seen_prompts) - 1]

        with tempfile.TemporaryDirectory(prefix="mem_retry_") as tmp_cwd, \
                mock.patch.object(mem_consolidate, "EXTRACTOR_CWD", tmp_cwd), \
                mock.patch.object(mem_consolidate, "AGY_BIN", "/usr/bin/fake-agy"), \
                mock.patch.object(mem_consolidate.agy_oneshot, "run_oneshot", side_effect=_fake_oneshot):
            res = mem_consolidate.call_agy_json(
                mem_sleep._build_conflict_prompt({"id": "1", "text": "A"}, {"id": "2", "text": "B"}, "neg"),
                mem_sleep.CONFLICT_SCHEMA,
                transport="acp",
            )
        self.assertEqual(res, {"decision": "keep_both", "reason": "ok"})
        self.assertEqual(len(seen_prompts), 2)
        self.assertNotIn("[格式纠偏]", seen_prompts[0])
        self.assertIn("[格式纠偏]", seen_prompts[1])
        self.assertNotIn("输出格式硬约束", seen_prompts[0])

    def test_hajimi_chat_dynamic_tools_and_bot_runner_sync_sandbox(self) -> None:
        import bot_runner

        md_on = bot_plugins.render_lean_chat_agent_md("# 人设\n", allow_web_search=True)
        md_off = bot_plugins.render_lean_chat_agent_md("# 人设\n", allow_web_search=False)
        self.assertIn("tools: [search_web]", md_on)
        self.assertIn("tools: []", md_off)
        self.assertNotIn("search_web", md_off)

        proj = os.path.join(self.paths["tmp_dir"], "sync_proj")
        ws_dir = os.path.join(proj, "workspace")
        os.makedirs(ws_dir, exist_ok=True)
        with open(os.path.join(ws_dir, "GEMINI.md"), "w", encoding="utf-8") as f:
            f.write("## 二、你是谁\n- 我是哈基米。\n")
        bot_plugins.update_plugin("web_search", enabled=False)
        with mock.patch.dict(os.environ, {"BOT_PROMPT_MODE": "v4"}, clear=False):
            ok = bot_runner.sync_sandbox(proj, quiet=True)
        self.assertTrue(ok)
        agent_path = os.path.join(proj, "chat-sandbox", ".agents", "agents", "hajimi-chat.md")
        self.assertTrue(os.path.isfile(agent_path))
        with open(agent_path, encoding="utf-8") as f:
            agent_body = f.read()
        self.assertIn("tools: []", agent_body)
        self.assertNotIn("search_web", agent_body)

    def test_v4_style_trust_no_web_header_and_custom_plugin_budget(self) -> None:
        all_off = {
            "soft_call_wakeup": False,
            "ambient_listen": False,
            "repeat_chain": False,
            "poke_wakeup": False,
            "group_join_welcome": False,
            "web_search": False,
            "multimodal_vision": False,
            "memory_recall": False,
            "chat_history_lookup": False,
            "persona_fewshot_examples": False,
            "qq_actions": False,
            "sticker_library": False,
        }
        c_off = prompt_spec.render_v4_constitution("## 二、你是谁\n- 我是哈基米。\n", enabled_plugins=all_off)
        self.assertNotIn("表情包", c_off)
        self.assertNotIn("回戳", c_off)
        self.assertNotIn("search_web", c_off)
        self.assertIn("+T", c_off)

        c_on = prompt_spec.render_v4_constitution("## 二、你是谁\n- 我是哈基米。\n", enabled_plugins={"web_search": True})
        self.assertIn("禁搜", c_on)

        hdr = prompt_spec.render_v4_status_header(
            is_group=True,
            mode_label="点名",
            sender_name="超级长名字测试群友甲乙丙丁",
            sender_id="20000001",
            is_admin=False,
            web_search_denied=True,
        )
        self.assertLessEqual(len(hdr), prompt_spec.V2_STATUS_HEADER_MAX_CHARS)
        self.assertIn("·禁搜⟧", hdr)

        # Custom plugin fragment: kept whole by default (no cap); obeys PROMPT_V4_MAX_CHARS when set
        class _BigFragPlugin(bot_plugins.BotPlugin):
            id = "_test_big_frag"
            name = "大插件"
            builtin = False
            default_enabled = True

            def get_system_prompt_fragment(self, settings):
                return "规则内容" * 400

        def _compile() -> str:
            with mock.patch.object(bot_plugins, "list_plugins", return_value=[_BigFragPlugin()]), \
                    mock.patch.object(bot_plugins, "is_enabled", return_value=True), \
                    mock.patch.object(bot_plugins, "get_settings", return_value={}):
                return bot_plugins.render_sandbox_gemini_md(
                    "## 二、你是谁\n- 我是哈基米。\n", prompt_mode="v4"
                )

        with mock.patch.dict(os.environ, {"PROMPT_V4_MAX_CHARS": "0"}):
            uncapped = _compile()
        self.assertIn("规则内容" * 400, uncapped)
        self.assertGreater(len(uncapped), prompt_spec.V4_GEMINI_MAX_CHARS)
        with mock.patch.dict(os.environ, {"PROMPT_V4_MAX_CHARS": str(prompt_spec.V4_GEMINI_MAX_CHARS)}):
            compiled = _compile()
        self.assertLessEqual(len(compiled), prompt_spec.V4_GEMINI_MAX_CHARS)

    def test_v4_sticker_on_demand_gating_and_annotator_dedup(self) -> None:
        plugin = sticker_plugin_mod.StickerLibraryPlugin()
        with sticker_library._cache_lock:
            sticker_library._cache_key = None
            sticker_library._cache_data = None
        os.makedirs(os.path.join(self.paths["sticker_library_dir"], "files"), exist_ok=True)
        raw = _make_png(99)
        sha = hashlib.sha256(raw).hexdigest()
        fname = f"1_{sha[:8]}.png"
        with open(os.path.join(self.paths["sticker_library_dir"], "files", fname), "wb") as f:
            f.write(raw)
        with open(os.path.join(self.paths["sticker_library_dir"], "index.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "version": 1,
                    "next_id": 2,
                    "items": [
                        {
                            "id": 1,
                            "file": fname,
                            "sha256": sha,
                            "name": "点赞猫猫",
                            "tags": ["赞"],
                            "usage": "夸人",
                            "description": "竖大拇指",
                            "status": "ready",
                            "review_status": "approved",
                            "enabled": True,
                            "unsafe": False,
                            "source": "webui",
                        }
                    ],
                },
                f,
                ensure_ascii=False,
            )
        base_ctx = {
            "actor_role": "member",
            "is_dm": False,
            "is_admin": False,
            "is_privileged": False,
            "group_id": "30000001",
            "user_text": "请问 Python GIL 怎么工作",
            "prompt_mode": "v4",
        }
        # When V4 router did NOT select `meme`, skip `<data src=stickers>`
        sec_skip = plugin.on_prompt_sections({**base_ctx, "v4_selected_cards": ["history"]}, {})
        self.assertEqual(sec_skip, [])
        # When V4 router selected `meme`, inject `<data src=stickers>`
        sec_hit = plugin.on_prompt_sections({**base_ctx, "v4_selected_cards": ["meme"]}, {})
        self.assertTrue(any("<data src=stickers>" in s for s in sec_hit))

        # Annotator agent holds rules in system layer; user prompt is concise without duplication
        self.assertIn("is_sticker", sticker_library._ANNOTATOR_AGENT_MD)
        self.assertIn("unsafe", sticker_library._ANNOTATOR_AGENT_MD)
        ann_p = sticker_library._build_annotation_prompt(4)
        self.assertLess(len(ann_p), 80)
        self.assertNotIn("unsafe", ann_p)

    def test_v4_defaults_aligned_across_templates_wizard_and_schema(self) -> None:
        with open(os.path.join(PROJECT_DIR, "bot.env.example"), encoding="utf-8") as f1, \
                open(os.path.join(PROJECT_DIR, "installer", "templates", "bot.env.example"), encoding="utf-8") as f2:
            t1, t2 = f1.read(), f2.read()
        self.assertEqual(t1, t2)
        self.assertIn("BOT_PROMPT_MODE=v4\n", t1)
        self.assertIn("ROLLOVER_TURNS=30\n", t1)
        self.assertIn("MEMORY_AGY_TRANSPORT=acp\n", t1)

        wiz = setup_wizard.render_bot_env(
            PROJECT_DIR,
            "10000009",
            ["10000001"],
            "tok",
            "哈基米",
            "/bin/agy",
            existing_env={},
        )
        self.assertIn("BOT_PROMPT_MODE=v4", wiz)
        self.assertIn("ROLLOVER_TURNS=30", wiz)
        self.assertIn("MEMORY_AGY_TRANSPORT=acp", wiz)

        self.assertEqual(config_schema._SCHEMA_BY_KEY["BOT_PROMPT_MODE"]["default"], "v4")
        self.assertEqual(config_schema._SCHEMA_BY_KEY["ROLLOVER_TURNS"]["default"], "30")
        self.assertEqual(config_schema._SCHEMA_BY_KEY["MEMORY_AGY_TRANSPORT"]["default"], "acp")


if __name__ == "__main__":
    unittest.main()

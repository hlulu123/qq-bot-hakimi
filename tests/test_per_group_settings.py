"""Tests for full per-group permission extensions, per-group listening/bubbling,
and WebUI backend/API synchronization.

Runs on Python 3.9+ stdlib only (`python3 -m unittest tests/test_per_group_settings.py -v`).
Fully isolated via temporary directories and env vars — never mutates live `data/` or `bot.env`.
"""
from __future__ import annotations

import asyncio
import contextlib
import http.client
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import bot_env  # noqa: E402
import bot_permissions  # noqa: E402
import bot_plugins  # noqa: E402
import build_packages  # noqa: E402
import chat_history  # noqa: E402
import group_requests  # noqa: E402
import onebot_common  # noqa: E402
import qq_actions  # noqa: E402
import token_usage  # noqa: E402
import user_memory  # noqa: E402
from webui import server as webui_server  # noqa: E402
from webui import services as webui_services  # noqa: E402
from webui import stores as webui_stores  # noqa: E402
from hakimi.infra import permissions as infra_permissions  # noqa: E402
from tests._isolation import IsolatedProjectMixin  # noqa: E402


class _IsolatedPolicyMixin(IsolatedProjectMixin):
    def _setup_isolated_files(self, stub_webui_services=False):
        paths = self.start_project_isolation(stub_services=False)
        self._iso_stack = contextlib.ExitStack()
        self._iso_stack.enter_context(mock.patch.object(bot_env, "ENV_FILE", paths["bot_env_file"]))
        if stub_webui_services:
            self._iso_stack.enter_context(
                mock.patch.object(
                    webui_services,
                    "inspect_processes",
                    return_value={
                        "start_loop_pid": None,
                        "ws_guard_supervisor": None,
                        "ws_guard_worker": None,
                        "cc_connect": None,
                        "acp_wrappers": [],
                        "acp_total_rss_mb": 0.0,
                    },
                )
            )
            self._iso_stack.enter_context(
                mock.patch.object(
                    webui_services,
                    "napcat_get_login_info",
                    return_value={"ok": False, "user_id": "", "nickname": "", "error": "stubbed"},
                )
            )
            self._iso_stack.enter_context(
                mock.patch.object(
                    webui_services,
                    "napcat_get_status",
                    return_value={"ok": False, "online": False, "good": False, "stat": {}, "error": "stubbed"},
                )
            )
            self._iso_stack.enter_context(
                mock.patch.object(
                    webui_services,
                    "napcat_get_group_list",
                    return_value={"ok": False, "groups": [], "group_map": {}, "cached": False, "error": "stubbed"},
                )
            )
            self._iso_stack.enter_context(
                mock.patch.object(webui_services, "napcat_get_friend_list", return_value=[])
            )
            self._iso_stack.enter_context(
                mock.patch.object(webui_services, "napcat_get_bot_group_roles", return_value={})
            )
            self._iso_stack.enter_context(
                mock.patch.object(
                    webui_services,
                    "get_napcat_docker_status",
                    return_value={
                        "container_name": "napcat",
                        "available": False,
                        "running": False,
                        "status": "stubbed",
                        "image": "",
                        "started_at": "",
                        "uptime_seconds": None,
                    },
                )
            )
            self._iso_stack.enter_context(
                mock.patch.object(webui_services, "_cc_call", return_value=(False, "stubbed", 0))
            )
            self._iso_stack.enter_context(
                mock.patch.object(webui_services, "_probe_http_reachable", return_value=False)
            )
            self._iso_stack.enter_context(
                mock.patch.object(
                    webui_services.napcat_api,
                    "get_versions",
                    return_value={"napcat": "", "qq": "", "platform": ""},
                )
            )
        self._tmp = paths["tmp_dir"]
        self._perm_path = paths["permissions_file"]
        self._plug_path = paths["plugins_file"]
        bot_plugins.discover_plugins(force=True)
        bot_permissions.invalidate_cache()
        bot_plugins.invalidate_cache()

    def _teardown_isolated_files(self):
        stack = getattr(self, "_iso_stack", None)
        if stack is not None:
            self._iso_stack = None
            stack.close()
        self.stop_project_isolation()
        bot_permissions.invalidate_cache()
        bot_plugins.invalidate_cache()


class TestBotPermissionsPerGroup(unittest.TestCase, _IsolatedPolicyMixin):
    def setUp(self):
        self._setup_isolated_files()

    def tearDown(self):
        self._teardown_isolated_files()

    def test_schema_normalization_persistence_and_sparse_cleanup(self):
        pol = bot_permissions.default_policy()
        pol["groups"]["100001"] = {
            "label": "测试群A",
            "enabled": False,
            "admins": ["200001", "bad", "200001", "300001"],
            "limits": {
                "max_at_per_msg": 99,  # clamped to 10
                "max_actions_per_turn": 0,  # clamped to 1
                "allowed_local_image_dirs": ["../etc"],  # must be stripped!
            },
            "listening": {
                "ambient_listen": False,
                "ambient_min_gap_secs": 9999,  # clamped to 3600
                "unknown_key": 123,
            },
            "overrides": {
                "admin_dm_local_tools": {"enabled": True, "roles": {"member": True}},
                "poke": {"enabled": False},
            },
        }
        saved = bot_permissions.save_policy(pol)
        g1 = saved["groups"]["100001"]
        self.assertIs(g1["enabled"], False)
        self.assertEqual(g1["admins"], ["200001", "300001"])
        self.assertEqual(g1["limits"], {"max_at_per_msg": 10, "max_actions_per_turn": 1})
        self.assertNotIn("allowed_local_image_dirs", g1["limits"])
        self.assertEqual(g1["listening"], {"ambient_listen": False, "ambient_min_gap_secs": 3600})
        self.assertNotIn("admin_dm_local_tools", g1["overrides"])
        self.assertEqual(g1["overrides"]["poke"], {"enabled": False})

        # Sparse cleanup: restoring all fields to default removes group entry cleanly
        saved["groups"]["100001"] = {
            "label": "",
            "enabled": True,
            "admins": [],
            "limits": {},
            "listening": {},
            "overrides": {},
        }
        cleaned = bot_permissions.save_policy(saved)
        self.assertNotIn("100001", cleaned["groups"])

    def test_helpers_limits_and_check_permission(self):
        pol = bot_permissions.default_policy()
        pol["groups"]["100001"] = {
            "label": "停用群",
            "enabled": False,
            "admins": ["200001"],
            "limits": {"max_at_per_msg": 1},
        }
        pol["groups"]["100002"] = {
            "label": "普通群",
            "enabled": True,
            "admins": ["200002"],
            "limits": {"max_actions_per_turn": 7},
        }
        saved = bot_permissions.save_policy(pol)

        self.assertFalse(bot_permissions.is_group_enabled("100001", policy=saved))
        self.assertTrue(bot_permissions.is_group_enabled("100002", policy=saved))
        self.assertTrue(bot_permissions.is_group_enabled("100005", policy=saved))

        self.assertEqual(bot_permissions.get_group_admins("100001", policy=saved), ["200001"])
        self.assertTrue(bot_permissions.is_group_admin_user("200001", group_id="100001", policy=saved))
        self.assertFalse(bot_permissions.is_group_admin_user("200001", group_id="100002", policy=saved))
        self.assertFalse(bot_permissions.is_group_admin_user("200001", group_id=None, policy=saved))
        self.assertTrue(bot_permissions.is_group_admin_user("1000000001", global_admins={"1000000001"}, policy=saved))

        # Positional get_limits(pol) backwards compatibility + per-group overlay
        lim_global = bot_permissions.get_limits(saved)
        self.assertEqual(lim_global["max_at_per_msg"], 3)
        lim_g1 = bot_permissions.get_limits(saved, group_id="100001")
        self.assertEqual(lim_g1["max_at_per_msg"], 1)
        lim_g2 = bot_permissions.get_limits(saved, group_id="100002")
        self.assertEqual(lim_g2["max_actions_per_turn"], 7)

        # check_permission denies when group enabled=False, even for admin!
        res_off = bot_permissions.check_permission(
            "poke", actor_role="admin", group_id="100001", is_dm=False, policy=saved
        )
        self.assertFalse(res_off["allowed"])
        self.assertEqual(res_off["source"], "group:100001")
        res_dm = bot_permissions.check_permission(
            "poke", actor_role="admin", group_id="100001", is_dm=True, policy=saved
        )
        self.assertTrue(res_dm["allowed"])

    def test_resolve_group_listening_global_vs_group_precedence(self):
        pol = bot_permissions.default_policy()
        pol["groups"]["100001"] = {
            "listening": {
                "ambient_listen": False,
                "ambient_min_gap_secs": 9999,
            }
        }
        pol["groups"]["100002"] = {
            "listening": {
                "ambient_listen": True,
                "soft_call_wakeup": True,
            }
        }
        saved = bot_permissions.save_policy(pol)

        # Case 1: global ON, group 100001 OFF
        r1 = bot_permissions.resolve_group_listening(
            "100001",
            policy=saved,
            env_overrides={"GUARD_AMBIENT_LISTEN": "1"},
            plugin_cfg={"plugins": {"ambient_listen": {"enabled": True}}},
        )
        self.assertTrue(r1["global_values"]["ambient_listen"])
        self.assertFalse(r1["values"]["ambient_listen"])
        self.assertEqual(r1["values"]["ambient_min_gap_secs"], 3600)
        self.assertEqual(r1["sources"]["ambient_listen"], "group:100001")

        # Case 2: global env OFF + plugin OFF, group 100002 explicitly ON
        r2 = bot_permissions.resolve_group_listening(
            "100002",
            policy=saved,
            env_overrides={"GUARD_AMBIENT_LISTEN": "0"},
            plugin_cfg={
                "plugins": {
                    "ambient_listen": {"enabled": False},
                    "soft_call_wakeup": {"enabled": False},
                }
            },
        )
        self.assertFalse(r2["global_values"]["ambient_listen"])
        self.assertFalse(r2["global_values"]["soft_call_wakeup"])
        self.assertTrue(r2["values"]["ambient_listen"])
        self.assertTrue(r2["values"]["soft_call_wakeup"])


class TestActionsAndWrapperPerGroup(unittest.TestCase, _IsolatedPolicyMixin):
    def setUp(self):
        self._setup_isolated_files()

    def tearDown(self):
        self._teardown_isolated_files()

    def test_per_group_limits_and_group_admin_target_protection(self):
        pol = bot_permissions.default_policy()
        pol["global"]["group_ban"] = {
            "enabled": True,
            "roles": {"admin": True, "member": False, "autonomous": False},
        }
        pol["groups"]["100001"] = {
            "admins": ["200001"],
            "limits": {
                "max_at_per_msg": 1,
                "max_actions_per_turn": 1,
            },
        }
        pol["groups"]["100002"] = {
            "limits": {
                "max_at_per_msg": 5,
            },
        }
        saved = bot_permissions.save_policy(pol)

        hint1 = qq_actions.build_action_prompt_block(
            actor_role="member", group_id="100001", is_dm=False, policy=saved
        )
        self.assertIn("单条最多 1 人", hint1)
        hint2 = qq_actions.build_action_prompt_block(
            actor_role="member", group_id="100002", is_dm=False, policy=saved
        )
        self.assertIn("单条最多 5 人", hint2)

        calls = []

        def fake_napcat(endpoint, payload, timeout=4.0):
            calls.append((endpoint, payload))
            if endpoint == "get_msg":
                return True, {"message_type": "group", "group_id": 100001, "user_id": 300001}, ""
            return True, {"ok": True}, ""

        # Group 100001: max_at_per_msg=1 strips 2nd @, and group admin 200001 is protected from ban
        res1 = qq_actions.process_model_output(
            text="[[QQ:at qq=300001]] [[QQ:at qq=300002]] [[QQ:ban qq=200001 secs=60]]",
            actor_role="admin",
            is_group=True,
            group_id="100001",
            bot_qq_id="1000000001",
            admin_qq_ids={"90000001", "200001"},
            policy=saved,
            napcat_call=fake_napcat,
        )
        self.assertIn("[CQ:at,qq=300001]", res1["final_text"])
        self.assertNotIn("[CQ:at,qq=300002]", res1["final_text"])
        self.assertTrue(any("ban" in str(b.get("action") or "") for b in res1["blocked"]))
        self.assertEqual(calls, [])

        # Group 100001: max_actions_per_turn=1 allows only 1 side-effect action
        res_act = qq_actions.process_model_output(
            text="[[QQ:react msg_id=101 emoji=128]] [[QQ:react msg_id=102 emoji=128]]",
            actor_role="admin",
            is_group=True,
            group_id="100001",
            bot_qq_id="1000000001",
            admin_qq_ids={"90000001", "200001"},
            policy=saved,
            napcat_call=fake_napcat,
        )
        self.assertEqual(len(res_act["executed"]), 1)
        self.assertEqual(len(res_act["blocked"]), 1)

        # filter_outbound_onebot_send enforces per-group max_at_per_msg (both < global 1 and > global 5)
        cq_5 = " ".join(f"[CQ:at,qq=30000{i}]" for i in range(1, 6))
        seg_5 = [{"type": "at", "data": {"qq": f"30000{i}"}} for i in range(1, 6)]

        # Group 100001 (max_at_per_msg=1): only 1st @ allowed in both string CQ and segment array
        f_g1_str, drop1s, _ = qq_actions.filter_outbound_onebot_send(
            {"action": "send_group_msg", "params": {"group_id": 100001, "message": cq_5}},
            actor_role="member",
            group_id="100001",
            is_dm=False,
            policy=saved,
        )
        self.assertFalse(drop1s)
        at_g1_str = [s["data"]["qq"] for s in f_g1_str["params"]["message"] if s.get("type") == "at"]
        self.assertEqual(at_g1_str, ["300001"])

        f_g1_seg, drop1a, _ = qq_actions.filter_outbound_onebot_send(
            {"action": "send_group_msg", "params": {"group_id": 100001, "message": list(seg_5)}},
            actor_role="member",
            group_id="100001",
            is_dm=False,
            policy=saved,
        )
        self.assertFalse(drop1a)
        at_g1_seg = [s["data"]["qq"] for s in f_g1_seg["params"]["message"] if s.get("type") == "at"]
        self.assertEqual(at_g1_seg, ["300001"])

        # Group 100002 (max_at_per_msg=5 > global default 3): all 5 @ allowed in both formats
        f_g2_str, drop2s, _ = qq_actions.filter_outbound_onebot_send(
            {"action": "send_group_msg", "params": {"group_id": 100002, "message": cq_5}},
            actor_role="member",
            group_id="100002",
            is_dm=False,
            policy=saved,
        )
        self.assertFalse(drop2s)
        at_g2_str = [s["data"]["qq"] for s in f_g2_str["params"]["message"] if s.get("type") == "at"]
        self.assertEqual(at_g2_str, [f"30000{i}" for i in range(1, 6)])

        f_g2_seg, drop2a, _ = qq_actions.filter_outbound_onebot_send(
            {"action": "send_group_msg", "params": {"group_id": 100002, "message": list(seg_5)}},
            actor_role="member",
            group_id="100002",
            is_dm=False,
            policy=saved,
        )
        self.assertFalse(drop2a)
        at_g2_seg = [s["data"]["qq"] for s in f_g2_seg["params"]["message"] if s.get("type") == "at"]
        self.assertEqual(at_g2_seg, [f"30000{i}" for i in range(1, 6)])

        # Verify native hakimi.infra.permissions NEVER treats a group-only admin as DM privileged
        global_admins = {"90000001"}
        self.assertFalse(
            bot_permissions.is_group_admin_user("200001", group_id=None, global_admins=global_admins, policy=saved)
        )
        self.assertTrue(
            bot_permissions.is_group_admin_user("90000001", group_id=None, global_admins=global_admins, policy=saved)
        )
        role_grp_adm_dm = infra_permissions.infer_actor_role(False, is_group=False)
        role_global_adm_dm = infra_permissions.infer_actor_role(True, is_group=False)
        self.assertEqual(role_grp_adm_dm, "member")
        self.assertEqual(role_global_adm_dm, "admin")
        self.assertFalse(
            infra_permissions.is_allowed(
                "admin_dm_local_tools",
                actor_role=role_grp_adm_dm,
                is_dm=True,
                policy=saved,
                is_global_admin=False,
            )
        )
        # Fail-closed: even actor_role="admin" is denied unless is_global_admin is explicitly True
        self.assertFalse(
            infra_permissions.is_allowed(
                "admin_dm_local_tools",
                actor_role=role_global_adm_dm,
                is_dm=True,
                policy=saved,
                is_global_admin=False,
            )
        )
        self.assertTrue(
            infra_permissions.is_allowed(
                "admin_dm_local_tools",
                actor_role=role_global_adm_dm,
                is_dm=True,
                policy=saved,
                is_global_admin=True,
            )
        )
        self.assertFalse(
            infra_permissions.is_allowed(
                "admin_dm_local_tools",
                actor_role="admin",
                group_id="100001",
                is_dm=False,
                policy=saved,
                is_global_admin=True,
            )
        )


class TestWebUIPerGroupAPIAndPackaging(unittest.TestCase, _IsolatedPolicyMixin):
    def setUp(self):
        self._setup_isolated_files(stub_webui_services=True)

    def tearDown(self):
        self._teardown_isolated_files()

    def test_webui_permissions_http_crud_and_partial_update(self):
        srv = webui_server.HajimiHTTPServer(
            ("127.0.0.1", 0), webui_server.HajimiRequestHandler, require_auth=True
        )
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def req(method, path, body=None, *, auth=True, csrf=True):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                headers = {}
                if auth:
                    headers["X-WebUI-Token"] = srv.auth_token
                if csrf and method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
                    headers["X-Requested-With"] = "XMLHttpRequest"
                raw = None
                if body is not None:
                    raw = json.dumps(body).encode("utf-8")
                    headers["Content-Type"] = "application/json"
                conn.request(method, path, body=raw, headers=headers)
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                conn.close()
                return resp.status, data

            # Auth & CSRF guards enforced
            st_unauth, _ = req("GET", "/api/permissions", auth=False)
            self.assertEqual(st_unauth, 401)
            st_nocsrf, _ = req("PUT", "/api/permissions/groups/100001", {"enabled": False}, csrf=False)
            self.assertEqual(st_nocsrf, 403)

            # GET /api/permissions
            st, res = req("GET", "/api/permissions")
            self.assertEqual(st, 200)
            payload = res["data"]
            self.assertIn("listening_specs", payload)
            self.assertIn("listening_presets", payload)
            self.assertIn("group_limit_specs", payload)
            self.assertIn("global_listening", payload)
            self.assertEqual(len(payload["listening_specs"]), 12)
            self.assertEqual(len(payload["group_limit_specs"]), 5)

            # PUT full per-group config
            st2, res2 = req(
                "PUT",
                "/api/permissions/groups/100001",
                {
                    "label": "独立测试群",
                    "enabled": False,
                    "admins": ["200001", "200002"],
                    "overrides": {"poke": {"enabled": False}},
                    "limits": {"max_at_per_msg": 2},
                    "listening": {"ambient_listen": False, "ambient_min_gap_secs": 45},
                },
            )
            self.assertEqual(st2, 200)
            grp = next(g for g in res2["data"]["groups"] if g["group_id"] == "100001")
            self.assertFalse(grp["enabled"])
            self.assertEqual(grp["admins"], ["200001", "200002"])
            self.assertEqual(grp["overrides"], {"poke": {"enabled": False}})
            self.assertEqual(grp["limits"], {"max_at_per_msg": 2})
            self.assertEqual(grp["listening"], {"ambient_listen": False, "ambient_min_gap_secs": 45})

            # Partial PUT (only overrides) preserves enabled, admins, limits, listening!
            st3, res3 = req(
                "PUT",
                "/api/permissions/groups/100001",
                {"overrides": {"at_member": {"enabled": False}}},
            )
            self.assertEqual(st3, 200)
            grp3 = next(g for g in res3["data"]["groups"] if g["group_id"] == "100001")
            self.assertFalse(grp3["enabled"])
            self.assertEqual(grp3["admins"], ["200001", "200002"])
            self.assertEqual(grp3["limits"], {"max_at_per_msg": 2})
            self.assertEqual(grp3["listening"], {"ambient_listen": False, "ambient_min_gap_secs": 45})
            self.assertEqual(grp3["overrides"], {"at_member": {"enabled": False}})

            # DELETE resets cleanly
            st4, res4 = req("DELETE", "/api/permissions/groups/100001")
            self.assertEqual(st4, 200)
            self.assertNotIn("100001", res4["data"]["policy"]["groups"])
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_packaging_forbidden_strings_audit(self):
        prod_targets = [
            os.path.join(PROJECT_DIR, "bot_permissions.py"),
            os.path.join(PROJECT_DIR, "hakimi", "infra", "permissions.py"),
            os.path.join(PROJECT_DIR, "hakimi", "qq", "scheduler.py"),
            os.path.join(PROJECT_DIR, "hakimi", "qq", "actions.py"),
            os.path.join(PROJECT_DIR, "qq_actions.py"),
            os.path.join(PROJECT_DIR, "webui", "stores.py"),
            os.path.join(PROJECT_DIR, "webui", "static", "views", "permissions.js"),
            os.path.join(PROJECT_DIR, "webui", "static", "views", "settings.js"),
            os.path.join(PROJECT_DIR, "webui", "static", "views", "napcat.js"),
            os.path.join(PROJECT_DIR, "webui", "static", "app.js"),
        ]
        for fp in prod_targets:
            with open(fp, "r", encoding="utf-8") as fh:
                content = fh.read()
            for needle in build_packages.FORBIDDEN_STRINGS:
                self.assertNotIn(needle, content, f"Forbidden string leaked in {fp}")
        # Also verify this test file itself leaks no real secrets/paths (excluding its own synthetic fixture IDs)
        synthetic_fixture_ids = frozenset({
            "100001", "100002", "100005", "200001", "200002", "300001", "300002", "90000001",
        })
        self_fp = os.path.join(PROJECT_DIR, "tests", "test_per_group_settings.py")
        with open(self_fp, "r", encoding="utf-8") as fh:
            self_content = fh.read()
        for needle in build_packages.FORBIDDEN_STRINGS:
            if needle in synthetic_fixture_ids:
                continue
            self.assertNotIn(needle, self_content, f"Forbidden string leaked in {self_fp}")


if __name__ == "__main__":
    unittest.main(verbosity=2)

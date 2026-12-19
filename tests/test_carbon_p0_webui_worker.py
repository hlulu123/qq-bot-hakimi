#!/usr/bin/env python3
"""Unit & integration tests for Carbon Worker 3 fixes (P0-4a/b/c, P1-3, P1-5):
1. worker_jobs priority migration + priority claiming + fast/slow dual-lane + unified max_attempts.
2. WebUI <-> hakimi-worker boundary (native sync/async enqueue) + unified memory_sleep:singleton dedup.
3. Selective _send_ok reload_core() route allowlist (config routes only, never memory/sticker/session).
4. WebUI native first-class support: /api/logs/stream, run_doctor_checks, get_session_detail, send routing.
5. list_memories() SQL pagination & filter pushdown + control_client 3xx redirect & 4 MiB response cap.
"""
from __future__ import annotations

import http.client
import http.server
import json
import os
import socketserver
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import memory_engine.db as mem_db
import memory_engine.sleep as mem_sleep
import user_memory
from hakimi.daemons import worker as hakimi_worker
from hakimi.store import jobs as store_jobs
from hakimi.store import messages as store_messages
from hakimi.store import runtime_db
from hakimi.store import sessions as store_sessions
from tests._isolation import IsolatedProjectMixin
from webui import control_client
from webui import memory_store as webui_mem
from webui import server as webui_server
from webui import services as webui_services
from webui import stores as webui_stores


class TestFix1WorkerJobsPriorityDualLaneAndMaxAttempts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.rt_db = os.path.join(self._tmp.name, "runtime.db")
        self.mem_db = os.path.join(self._tmp.name, "memory.db")
        runtime_db.reset_init_cache()

    def tearDown(self) -> None:
        runtime_db.reset_init_cache()
        self._tmp.cleanup()

    def test_idempotent_priority_migration_on_legacy_v2_runtime_db(self) -> None:
        # Create a legacy v2 runtime.db WITHOUT worker_jobs.priority or idx_worker_jobs_claim
        conn = sqlite3.connect(self.rt_db)
        try:
            conn.executescript(
                """
                CREATE TABLE worker_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_type TEXT NOT NULL,
                    dedup_key TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending',
                    worker_pid INTEGER NOT NULL DEFAULT 0,
                    lease_until INTEGER NOT NULL DEFAULT 0,
                    run_after INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL DEFAULT 0,
                    started_at INTEGER NOT NULL DEFAULT 0,
                    finished_at INTEGER NOT NULL DEFAULT 0,
                    result_json TEXT NOT NULL DEFAULT '{}'
                );
                INSERT INTO worker_jobs(job_type, status, run_after, created_at)
                VALUES ('sticker_annotate', 'pending', 0, 1700000000);
                PRAGMA user_version = 2;
                """
            )
            conn.commit()
        finally:
            conn.close()

        # First read_conn must detect missing priority/index and migrate automatically
        with runtime_db.read_conn(self.rt_db) as rconn:
            cols = {str(r[1]) for r in rconn.execute("PRAGMA table_info(worker_jobs)").fetchall()}
            self.assertIn("priority", cols)
            idx = rconn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_worker_jobs_claim'"
            ).fetchone()
            self.assertIsNotNone(idx)
            row = rconn.execute("SELECT job_type, priority FROM worker_jobs").fetchone()
            self.assertEqual(row["job_type"], "sticker_annotate")
            self.assertEqual(int(row["priority"]), 5)

        # Second init_db after cache reset must be strictly idempotent
        runtime_db.reset_init_cache()
        runtime_db.init_db(self.rt_db)
        with runtime_db.read_conn(self.rt_db) as rconn:
            cnt = rconn.execute("SELECT COUNT(*) FROM worker_jobs").fetchone()[0]
            self.assertEqual(cnt, 1)

    def test_priority_ordering_and_fast_slow_lane_separation(self) -> None:
        runtime_db.init_db(self.rt_db)
        now = int(time.time())

        # Enqueue lowest priority first, highest priority last
        e_sleep = store_jobs.enqueue_job("memory_sleep", {"force": True}, run_after=now - 10, db_path=self.rt_db)
        e_stick = store_jobs.enqueue_job("sticker_annotate", {"max_items": 4}, run_after=now - 10, db_path=self.rt_db)
        e_cons = store_jobs.enqueue_job("memory_consolidate", {"chat_key": "g:1"}, run_after=now - 10, db_path=self.rt_db)
        e_roll = store_jobs.enqueue_job("rollover_summary", {"chat_key": "g:1"}, run_after=now - 10, db_path=self.rt_db)

        self.assertEqual(e_roll["priority"], 1)
        self.assertEqual(e_cons["priority"], 3)
        self.assertEqual(e_stick["priority"], 5)
        self.assertEqual(e_sleep["priority"], 9)

        # Claiming without job_types MUST follow strict priority order: 1 -> 3 -> 5 -> 9
        order = []
        for _ in range(4):
            j = store_jobs.claim_next_job(os.getpid(), now_ts=now, db_path=self.rt_db)
            self.assertIsNotNone(j)
            order.append((j["job_type"], j["priority"]))
            store_jobs.mark_done(j["id"], {"ok": True}, worker_pid=os.getpid(), db_path=self.rt_db)
        self.assertEqual(
            order,
            [
                ("rollover_summary", 1),
                ("memory_consolidate", 3),
                ("sticker_annotate", 5),
                ("memory_sleep", 9),
            ],
        )

        # Now verify disjoint fast/slow lane claiming with worker_id suffixes
        store_jobs.enqueue_job("memory_sleep", {}, run_after=now - 5, db_path=self.rt_db)
        store_jobs.enqueue_job("sticker_annotate", {}, run_after=now - 5, db_path=self.rt_db)
        store_jobs.enqueue_job("custom_other_job", {}, run_after=now - 5, db_path=self.rt_db)
        store_jobs.enqueue_job("memory_consolidate", {"chat_key": "g:2"}, run_after=now - 5, db_path=self.rt_db)
        store_jobs.enqueue_job("rollover_summary", {"chat_key": "g:2"}, run_after=now - 5, db_path=self.rt_db)

        pid = os.getpid()
        fast_types = []
        while True:
            fj = store_jobs.claim_next_job(
                f"{pid}:fast",
                job_types=store_jobs.FAST_LANE_JOB_TYPES,
                now_ts=now,
                db_path=self.rt_db,
            )
            if fj is None:
                break
            self.assertEqual(fj["worker_pid"], pid)
            fast_types.append(fj["job_type"])
            store_jobs.mark_done(fj["id"], {"ok": True}, worker_pid=f"{pid}:fast", db_path=self.rt_db)
        self.assertEqual(fast_types, ["rollover_summary", "memory_consolidate"])

        slow_types = []
        while True:
            sj = store_jobs.claim_next_job(
                f"{pid}:slow",
                exclude_job_types=store_jobs.FAST_LANE_JOB_TYPES,
                now_ts=now,
                db_path=self.rt_db,
            )
            if sj is None:
                break
            self.assertEqual(sj["worker_pid"], pid)
            slow_types.append(sj["job_type"])
            store_jobs.mark_done(sj["id"], {"ok": True}, worker_pid=f"{pid}:slow", db_path=self.rt_db)
        self.assertEqual(slow_types, ["sticker_annotate", "custom_other_job", "memory_sleep"])

    def test_dual_lane_concurrency_rollover_not_starved_by_memory_sleep(self) -> None:
        runtime_db.init_db(self.rt_db)
        mem_db.init_db(self.mem_db)

        sess = store_sessions.upsert_session("g:555", active_agy_sid="sid-1", db_path=self.rt_db)
        store_messages.upsert_messages(
            [{"chat_key": "g:555", "message_id": "m1", "ts": int(time.time()), "user_id": "101", "sender_name": "A", "text": "hello"}],
            db_path=self.rt_db,
        )

        sleep_started = threading.Event()
        release_sleep = threading.Event()
        rollover_done_while_sleep_running = {"ok": False}

        def _blocking_sleep(**kwargs):
            sleep_started.set()
            release_sleep.wait(timeout=5.0)
            return {"ok": True, "archived": 0}

        fake_pool = mock.MagicMock()
        fake_pool.run_oneshot_sync.return_value = ("前情要点：聊了hello", {"total_tokens": 10}, "")

        daemon = hakimi_worker.HakimiWorkerDaemon(
            project_dir=self._tmp.name,
            runtime_db_path=self.rt_db,
            mem_db_path=self.mem_db,
            warm_pool=fake_pool,
            stop_file=os.path.join(self._tmp.name, "worker.stop"),
        )
        now_m = time.monotonic()
        daemon._last_idle_scan = now_m
        daemon._last_sleep_check = now_m
        daemon._last_sticker_scan = now_m
        daemon._last_group_req_sync = now_m
        daemon._last_maintenance = now_m

        # Enqueue blocking slow memory_sleep FIRST
        e_sleep = store_jobs.enqueue_job(
            "memory_sleep",
            {"force": True, "skip_llm": False},
            dedup_key=store_jobs.SLEEP_DEDUP_KEY,
            db_path=self.rt_db,
        )

        with mock.patch.object(mem_sleep, "run_sleep_cycle", side_effect=_blocking_sleep):
            srv_thread = threading.Thread(target=daemon.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            srv_thread.start()
            try:
                self.assertTrue(sleep_started.wait(timeout=3.0), "slow lane did not start memory_sleep")
                # Now enqueue urgent fast-lane rollover_summary while memory_sleep is blocked
                e_roll = store_jobs.enqueue_job(
                    "rollover_summary",
                    {"chat_key": "g:555", "session_generation": int(sess["session_generation"])},
                    db_path=self.rt_db,
                )
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    j_roll = store_jobs.get_job(e_roll["id"], db_path=self.rt_db)
                    j_sleep = store_jobs.get_job(e_sleep["id"], db_path=self.rt_db)
                    if j_roll and j_roll["status"] == "done" and j_sleep and j_sleep["status"] == "running":
                        rollover_done_while_sleep_running["ok"] = True
                        break
                    time.sleep(0.05)
                self.assertTrue(
                    rollover_done_while_sleep_running["ok"],
                    "rollover_summary was starved while memory_sleep was running",
                )
            finally:
                release_sleep.set()
                daemon.stop()
                srv_thread.join(timeout=5.0)

        j_sleep_final = store_jobs.get_job(e_sleep["id"], db_path=self.rt_db)
        self.assertEqual(j_sleep_final["status"], "done")

    def test_unified_max_attempts_across_reclaim_and_worker_exception(self) -> None:
        runtime_db.init_db(self.rt_db)
        mem_db.init_db(self.mem_db)
        self.assertEqual(store_jobs.DEFAULT_MAX_ATTEMPTS, 3)

        # 1. reclaim_stale_running fails terminally on attempt 3
        e1 = store_jobs.enqueue_job("sticker_annotate", {}, db_path=self.rt_db)
        jid1 = e1["id"]
        now = int(time.time())
        for attempt_idx in range(3):
            j = store_jobs.claim_next_job(os.getpid(), lease_secs=15, now_ts=now + attempt_idx * 100, db_path=self.rt_db)
            self.assertIsNotNone(j)
            failed_out = []
            reclaimed = store_jobs.reclaim_stale_running(
                now_ts=now + attempt_idx * 100 + 60,
                db_path=self.rt_db,
                failed_jobs_out=failed_out,
            )
            self.assertEqual(reclaimed, 1)
            row = store_jobs.get_job(jid1, db_path=self.rt_db)
            if attempt_idx < 2:
                self.assertEqual(row["status"], "pending")
                self.assertEqual(failed_out, [])
            else:
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row["attempts"], 3)
                self.assertEqual(len(failed_out), 1)

        # 2. HakimiWorkerDaemon.run_once exception branch for memory_consolidate ALSO fails on attempt 3 (not 5!)
        e2 = store_jobs.enqueue_job(
            "memory_consolidate",
            {"chat_key": "g:888"},
            dedup_key="mem_cons:g:888",
            db_path=self.rt_db,
        )
        jid2 = e2["id"]
        fake_pool = mock.MagicMock()
        daemon = hakimi_worker.HakimiWorkerDaemon(
            project_dir=self._tmp.name,
            runtime_db_path=self.rt_db,
            mem_db_path=self.mem_db,
            warm_pool=fake_pool,
        )
        with mock.patch.object(hakimi_worker, "handle_memory_consolidate_job", side_effect=RuntimeError("boom")):
            for attempt_idx in range(3):
                # Make job immediately runnable for next attempt
                with runtime_db.write_tx(self.rt_db) as conn:
                    conn.execute("UPDATE worker_jobs SET run_after = 0 WHERE id = ?", (jid2,))
                self.assertTrue(daemon.run_once(reclaim=False))
                row = store_jobs.get_job(jid2, db_path=self.rt_db)
                if attempt_idx < 2:
                    self.assertEqual(row["status"], "pending")
                    self.assertEqual(row["attempts"], attempt_idx + 1)
                else:
                    self.assertEqual(row["status"], "failed")
                    self.assertEqual(row["attempts"], 3)

        # Backoff persisted to memory.db consolidate_fail:g:888 on attempt 3
        with mem_db.read_conn(self.mem_db) as mconn:
            raw_bf = mem_db.get_meta(mconn, "consolidate_fail:g:888", "")
            self.assertTrue(raw_bf, "consolidate_fail backoff should be written on unified max_attempts=3")


class TestFix2WebUIMemoryWorkerBoundaryAndSleepDedup(IsolatedProjectMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.iso_paths = self.start_project_isolation(stub_services=True)
        self.rt_db = os.path.join(self.iso_paths["data_dir"], "runtime.db")
        self.mem_db = self.iso_paths["memory_db"]
        runtime_db.reset_init_cache()
        runtime_db.init_db(self.rt_db)
        mem_db.init_db(self.mem_db)
        with open(self.iso_paths["bot_env_file"], "w", encoding="utf-8") as f:
            f.write(
                "CORE_ENGINE=native\n"
                "USER_MEMORY_ENABLED=1\n"
                "BOT_QQ_ID=100001\n"
                "ADMIN_QQ_IDS=999999\n"
                f"RUNTIME_DB_PATH={self.rt_db}\n"
            )

    def tearDown(self) -> None:
        runtime_db.reset_init_cache()
        self.stop_project_isolation()

    def test_sleep_dedup_key_unified_between_worker_and_webui(self) -> None:
        self.assertEqual(store_jobs.SLEEP_DEDUP_KEY, "memory_sleep:singleton")
        self.assertEqual(hakimi_worker.SLEEP_DEDUP_KEY, "memory_sleep:singleton")
        self.assertEqual(webui_mem.SLEEP_DEDUP_KEY, "memory_sleep:singleton")

        # Worker nightly periodic scan enqueues memory_sleep:singleton
        fake_pool = mock.MagicMock()
        daemon = hakimi_worker.HakimiWorkerDaemon(
            project_dir=self.iso_paths["tmp_dir"],
            runtime_db_path=self.rt_db,
            mem_db_path=self.mem_db,
            warm_pool=fake_pool,
        )
        now_m = time.monotonic()
        daemon._last_idle_scan = now_m
        daemon._last_sticker_scan = now_m
        daemon._last_group_req_sync = now_m
        daemon._last_maintenance = now_m
        daemon._last_sleep_check = now_m - 1000.0

        with mock.patch.object(mem_sleep, "should_run_sleep", return_value=(True, "ready")):
            daemon._run_periodic_scans()

        jobs_before = store_jobs.list_jobs(job_type="memory_sleep", db_path=self.rt_db)
        self.assertEqual(len(jobs_before), 1)
        self.assertEqual(jobs_before[0]["dedup_key"], "memory_sleep:singleton")

        # WebUI manual sleep MUST deduplicate against worker's nightly job!
        res = webui_mem.run_memory_maintenance_sleep(async_run=True, force=True)
        self.assertTrue(res["deduplicated"])
        self.assertEqual(res["job_id"], jobs_before[0]["id"])
        jobs_after = store_jobs.list_jobs(job_type="memory_sleep", db_path=self.rt_db)
        self.assertEqual(len(jobs_after), 1)

    def test_native_sync_sleep_and_flush_enqueue_to_worker_jobs_without_spawning_agy(self) -> None:
        # 1. Sync Sleep in native mode: enqueues and polls boundedly without calling user_memory.run_sleep_cycle
        with mock.patch.object(user_memory, "run_sleep_cycle", side_effect=AssertionError("must not spawn agy in WebUI")):
            res_timeout = webui_mem.run_memory_maintenance_sleep(async_run=False, force=True, wait_timeout=0.05)
        self.assertTrue(res_timeout["ok"])
        self.assertTrue(res_timeout["queued"])
        self.assertGreater(res_timeout["job_id"], 0)
        self.assertEqual(res_timeout["status"], "pending")
        self.assertTrue(res_timeout["timed_out"])

        # Complete the job asynchronously while another sync trigger waits -> returns done + report
        jid = res_timeout["job_id"]
        def _complete_soon():
            time.sleep(0.05)
            claimed = store_jobs.claim_next_job(os.getpid(), job_types=("memory_sleep",), db_path=self.rt_db)
            if claimed:
                store_jobs.mark_done(claimed["id"], {"archived": 3, "ok": True}, worker_pid=os.getpid(), db_path=self.rt_db)

        t = threading.Thread(target=_complete_soon, daemon=True)
        t.start()
        with (
            mock.patch.object(webui_mem, "_NATIVE_SYNC_POLL_INTERVAL", 0.02),
            mock.patch.object(user_memory, "run_sleep_cycle", side_effect=AssertionError("must not spawn agy in WebUI")),
        ):
            res_done = webui_mem.run_memory_maintenance_sleep(async_run=False, force=True, wait_timeout=2.0)
        t.join(timeout=2.0)
        self.assertTrue(res_done["ok"])
        self.assertEqual(res_done["job_id"], jid)
        self.assertEqual(res_done["status"], "done")
        self.assertFalse(res_done["timed_out"])
        self.assertEqual(res_done["report"].get("archived"), 3)

        # 2. Sync Flush in native mode: enqueues memory_consolidate instead of calling _run_guarded_consolidation
        now = int(time.time())
        with mem_db.write_tx(self.mem_db) as conn:
            conn.execute(
                "INSERT INTO raw_messages(chat_key, scope, group_id, sender_uid, sender_name, role, text, ts, distilled) "
                "VALUES ('g:400', 'group:400', '400', '1001', 'Alice', 'user', '今天下午和朋友去市中心吃了超好吃的豚骨拉面', ?, 0)",
                (now - 120,),
            )

        with mock.patch.object(
            user_memory.consolidate,
            "_run_guarded_consolidation",
            side_effect=AssertionError("must not cold-spawn agy in WebUI"),
        ):
            flush_res = webui_mem.run_memory_maintenance_flush(async_run=False, idle_mins=0.0, wait_timeout=0.05)

        self.assertTrue(flush_res["ok"])
        self.assertTrue(flush_res["queued"])
        self.assertGreater(flush_res["job_id"], 0)
        self.assertEqual(flush_res["windows_queued"], 1)
        cons_jobs = store_jobs.list_jobs(job_type="memory_consolidate", db_path=self.rt_db)
        self.assertEqual(len(cons_jobs), 1)
        self.assertEqual(cons_jobs[0]["dedup_key"], "mem_cons:g:400")


class TestFix3SelectiveReloadCoreAllowlist(IsolatedProjectMixin, unittest.TestCase):
    AUTH_TOKEN = "test_carbon_reload_allowlist_token_123456"

    def setUp(self) -> None:
        self.iso_paths = self.start_project_isolation(
            stub_services=True,
            extra_env={"WEBUI_AUTH_TOKEN": self.AUTH_TOKEN, "WEBUI_NO_AUTH": "", "WEBUI_REQUIRE_AUTH": "1"},
        )
        self.rt_db = os.path.join(self.iso_paths["data_dir"], "runtime.db")
        runtime_db.init_db(self.rt_db)
        mem_db.init_db(self.iso_paths["memory_db"])
        with open(self.iso_paths["bot_env_file"], "w", encoding="utf-8") as f:
            f.write(
                "CORE_ENGINE=native\n"
                "BOT_QQ_ID=100001\n"
                "ADMIN_QQ_IDS=999999\n"
                "USER_MEMORY_ENABLED=1\n"
                f"RUNTIME_DB_PATH={self.rt_db}\n"
            )
        self.server = webui_server.HajimiHTTPServer(
            ("127.0.0.1", 0),
            webui_server.HajimiRequestHandler,
            auth_token=self.AUTH_TOKEN,
            require_auth=True,
        )
        self.port = self.server.server_address[1]
        self._srv_thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._srv_thread.start()

    def tearDown(self) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
            self._srv_thread.join(timeout=3)
        finally:
            self.stop_project_isolation()

    def _req(self, method: str, path: str, body=None):
        headers = {
            "X-WebUI-Token": self.AUTH_TOKEN,
            "X-Requested-With": "XMLHttpRequest",
        }
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(data) if data else {})
        finally:
            conn.close()

    def test_reload_core_only_on_config_routes_not_memory_or_sticker_writes(self) -> None:
        # Unit check of allowlist helper
        for allowed in (
            "/api/config/env",
            "/api/config/sync-toml",
            "/api/workbench",
            "/api/persona/gemini",
            "/api/permissions",
            "/api/permissions/groups/12345",
            "/api/plugins",
            "/api/plugins/memory_recall",
            "/api/napcat/whitelist",
            "/api/group-requests/policy",
        ):
            self.assertTrue(webui_server._should_reload_core_for_path(allowed), f"expected reload for {allowed}")

        for excluded in (
            "/api/memories/10001",
            "/api/memories/maintenance/flush",
            "/api/memories/maintenance/sleep",
            "/api/memories/groups/12345",
            "/api/memory/10001",
            "/api/stickers/upload",
            "/api/stickers/annotate",
            "/api/stickers/st1",
            "/api/sessions/send",
            "/api/sessions/g:123",
            "/api/logs/tail",
            "/api/control/restart-bot",
            "/api/workbench/presets",
            "/api/tokens/sync",
        ):
            self.assertFalse(webui_server._should_reload_core_for_path(excluded), f"unexpected reload for {excluded}")

        # Live HTTP checks against _send_ok
        with mock.patch.object(webui_services.control_client, "reload_core", return_value=(True, {"reloaded": True})) as m_reload:
            # 1. Memory write -> must NOT call reload_core
            st, resp = self._req(
                "PUT",
                "/api/memories/10001",
                {"public_profile": {"summary": "喜欢喝咖啡", "relationship": "朋友", "facts": [], "inside_jokes": []}},
            )
            self.assertEqual(st, 200, resp)
            self.assertEqual(m_reload.call_count, 0)

            # 2. Memory maintenance sleep -> must NOT call reload_core
            st, resp = self._req("POST", "/api/memories/maintenance/sleep", {"async": True, "force": True})
            self.assertEqual(st, 200, resp)
            self.assertEqual(m_reload.call_count, 0)

            # 3. Sticker route -> must NOT call reload_core
            with mock.patch.object(webui_stores, "annotate_stickers", return_value={"ok": True, "annotated": 0}):
                st, resp = self._req("POST", "/api/stickers/annotate", {})
                self.assertEqual(st, 200, resp)
                self.assertEqual(m_reload.call_count, 0)

            # 4. Config env write -> MUST call reload_core once
            st, resp = self._req("PUT", "/api/config/env", {"updates": {"AGY_CHAT_MODEL": "gemini-4-neon"}, "sync_toml": False})
            self.assertEqual(st, 200, resp)
            self.assertEqual(m_reload.call_count, 1)

            # 5. Plugin config write -> MUST call reload_core again
            st, resp = self._req("PUT", "/api/plugins/memory_recall", {"enabled": True})
            self.assertEqual(st, 200, resp)
            self.assertEqual(m_reload.call_count, 2)


class TestFix4WebUINativeFirstClassSupport(IsolatedProjectMixin, unittest.TestCase):
    AUTH_TOKEN = "test_carbon_native_support_token_789012"

    def setUp(self) -> None:
        self.iso_paths = self.start_project_isolation(
            stub_services=True,
            extra_env={"WEBUI_AUTH_TOKEN": self.AUTH_TOKEN, "WEBUI_NO_AUTH": "", "WEBUI_REQUIRE_AUTH": "1"},
        )
        self.rt_db = os.path.join(self.iso_paths["data_dir"], "runtime.db")
        self.mem_db = self.iso_paths["memory_db"]
        runtime_db.reset_init_cache()
        runtime_db.init_db(self.rt_db)
        mem_db.init_db(self.mem_db)
        with open(self.iso_paths["bot_env_file"], "w", encoding="utf-8") as f:
            f.write(
                "CORE_ENGINE=native\n"
                "BOT_QQ_ID=100001\n"
                "ADMIN_QQ_IDS=999999\n"
                "USER_MEMORY_ENABLED=1\n"
                f"RUNTIME_DB_PATH={self.rt_db}\n"
            )

    def tearDown(self) -> None:
        runtime_db.reset_init_cache()
        self.stop_project_isolation()

    def test_native_logs_stream_selects_native_logs_and_streams_sse(self) -> None:
        data_dir = self.iso_paths["data_dir"]
        with open(os.path.join(data_dir, "hakimi-core.log"), "w", encoding="utf-8") as f:
            f.write("[12:00:01] [hakimi-core] NapCat WS connected g:50001\n")
        with open(os.path.join(data_dir, "hakimi-worker.log"), "w", encoding="utf-8") as f:
            f.write("[2026-12-07 12:00:02] [hakimi-worker] started pid=123 lanes=fast,slow\n")
        with open(os.path.join(data_dir, "hakimi-supervisor.log"), "w", encoding="utf-8") as f:
            f.write("[2026-12-07 12:00:03] [supervisor] child alive\n")
        with open(self.iso_paths["cc_log"], "w", encoding="utf-8") as f:
            f.write('time=2026-12-07T12:00:00Z level=INFO msg="legacy cc line"\n')

        src, files = webui_services.resolve_log_stream_sources("all")
        self.assertEqual(src, "all")
        names = [name for name, _, _ in files]
        self.assertEqual(names, ["hakimi-core", "hakimi-worker", "supervisor"])

        # Explicit legacy source still accessible when requested
        src_cc, files_cc = webui_services.resolve_log_stream_sources("cc-connect")
        self.assertEqual(src_cc, "cc-connect")
        self.assertEqual([n for n, _, _ in files_cc], ["cc-connect"])

        # Non-native engine falls back to legacy logs for source=all
        with mock.patch.dict(os.environ, {"CORE_ENGINE": "cc_connect"}):
            _, leg_files = webui_services.resolve_log_stream_sources("all", env={"CORE_ENGINE": "cc_connect"})
            self.assertEqual([n for n, _, _ in leg_files], ["cc-connect", "ws-guard"])

        # Live SSE endpoint test: read initial events then trigger shutdown event to end stream cleanly
        srv = webui_server.HajimiHTTPServer(
            ("127.0.0.1", 0),
            webui_server.HajimiRequestHandler,
            auth_token=self.AUTH_TOKEN,
            require_auth=True,
        )
        port = srv.server_address[1]
        t_srv = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t_srv.start()
        webui_server._SHUTDOWN_EVENT.clear()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/logs/stream?source=all&initial=10", headers={"X-WebUI-Token": self.AUTH_TOKEN})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.getheader("Content-Type") or "")
            events = []
            for _ in range(10):
                line = resp.fp.readline().decode("utf-8", errors="replace").strip()
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))
                if len(events) >= 3:
                    break
            webui_server._SHUTDOWN_EVENT.set()
            conn.close()
            sources_seen = {e["source"] for e in events}
            self.assertEqual(sources_seen, {"hakimi-core", "hakimi-worker", "supervisor"})
            self.assertFalse(any("legacy cc line" in e.get("raw", "") for e in events))
        finally:
            webui_server._SHUTDOWN_EVENT.set()
            srv.shutdown()
            srv.server_close()
            t_srv.join(timeout=3)
            webui_server._SHUTDOWN_EVENT.clear()

    def test_native_run_doctor_checks_passes_without_cc_connect(self) -> None:
        fake_agy = os.path.join(self.iso_paths["tmp_dir"], "agy")
        with open(fake_agy, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho 'agy 1.0.0'\n")
        os.chmod(fake_agy, 0o755)
        with open(self.iso_paths["bot_env_file"], "a", encoding="utf-8") as f:
            f.write(f"AGY_BIN={fake_agy}\n")
        # Ensure config.toml and cc-connect do NOT exist!
        if os.path.exists(self.iso_paths["config_toml"]):
            os.unlink(self.iso_paths["config_toml"])

        with (
            mock.patch.object(webui_services.bot_env, "resolve_cc_connect_bin", return_value="/nonexistent/cc-connect"),
            mock.patch.object(
                webui_services.control_client,
                "get_status",
                return_value=(True, {"engine": "native", "napcat_ws_connected": True}),
            ),
            mock.patch.object(
                webui_services,
                "inspect_processes",
                return_value={
                    "hakimi_core": {"pid": 111},
                    "hakimi_worker": {"pid": 222},
                    "ws_guard_worker": None,
                    "cc_connect": None,
                    "acp_wrappers": [],
                },
            ),
        ):
            doc = webui_services.run_doctor_checks(force=True)

        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["engine"], "native")
        self.assertEqual(len(doc["checks"]), 9)
        by_id = {c["id"]: c for c in doc["checks"]}
        self.assertNotIn("cc_connect_bin", by_id)
        self.assertEqual(by_id["native_storage"]["status"], "ok")
        self.assertEqual(by_id["config"]["status"], "ok")
        self.assertEqual(by_id["services"]["status"], "ok")
        self.assertIn("hakimi-core:运行中", by_id["services"]["detail"])
        self.assertIn("hakimi-worker:运行中", by_id["services"]["detail"])

    def test_native_get_session_detail_reads_runtime_db(self) -> None:
        now = int(time.time())
        store_sessions.upsert_session(
            "g:50001",
            active_agy_sid="native-sid-50001",
            model="gemini-4-neon",
            thought_level="medium",
            turns_since_rollover=6,
            db_path=self.rt_db,
        )
        store_messages.upsert_messages(
            [
                {"chat_key": "g:50001", "message_id": "m1", "ts": now - 20, "user_id": "2001", "sender_name": "小明", "is_bot": 0, "text": "大家好"},
                {"chat_key": "g:50001", "message_id": "m2", "ts": now - 10, "user_id": "100001", "sender_name": "哈基米", "is_bot": 1, "text": "来啦！"},
            ],
            db_path=self.rt_db,
        )

        with mock.patch.object(webui_services.control_client, "get_status", return_value=(True, {"engine": "native"})):
            det = webui_services.get_session_detail("g:50001", limit=50)

        self.assertEqual(det["source"], "runtime-db")
        self.assertEqual(det["id"], "g:50001")
        self.assertEqual(det["chat_key"], "g:50001")
        self.assertEqual(det["agent_session_id"], "native-sid-50001")
        self.assertEqual(det["total_history"], 2)
        self.assertEqual(len(det["messages"]), 2)
        self.assertEqual(det["messages"][0]["sender_name"], "小明")
        self.assertEqual(det["messages"][0]["role"], "user")
        self.assertEqual(det["messages"][1]["role"], "assistant")
        self.assertEqual(det["session"]["model"], "gemini-4-neon")
        self.assertTrue(det["session"]["live"])

        # Lookup by qq:g:50001 and active_agy_sid also works
        with mock.patch.object(webui_services.control_client, "get_status", return_value=(False, {})):
            det_alias = webui_services.get_session_detail("qq:g:50001")
            self.assertEqual(det_alias["chat_key"], "g:50001")
            det_sid = webui_services.get_session_detail("native-sid-50001")
            self.assertEqual(det_sid["chat_key"], "g:50001")

            with self.assertRaises(webui_stores.NotFoundError):
                webui_services.get_session_detail("g:9999999")

    def test_native_proactive_send_routes_napcat_through_core_or_falls_back(self) -> None:
        # 1. Core online: channel="napcat" routes through control_client.send_message
        with (
            mock.patch.object(webui_services.control_client, "get_status", return_value=(True, {"engine": "native"})),
            mock.patch.object(
                webui_services.control_client,
                "send_message",
                return_value=(True, {"sent": True, "message_id": 777}),
            ) as m_core_send,
            mock.patch.object(
                webui_services,
                "napcat_send_group_msg",
                side_effect=AssertionError("must not bypass OutboundActionEngine when Core is online"),
            ),
        ):
            out = webui_services.send_session_message(
                {"channel": "napcat", "chat_type": "group", "target_id": "50001", "message": "hello"}
            )
        m_core_send.assert_called_once()
        self.assertEqual(out["channel"], "hakimi-core")
        self.assertEqual(out["path"], "hakimi-core")
        self.assertFalse(out["fallback_used"])

        # 2. Core offline: channel="napcat" falls back cleanly to direct NapCat with explicit metadata
        with (
            mock.patch.object(webui_services.control_client, "get_status", return_value=(False, {"error": "ConnectionRefusedError"})),
            mock.patch.object(
                webui_services,
                "napcat_send_group_msg",
                return_value={"message_id": 888},
            ) as m_nc_send,
        ):
            out_fb = webui_services.send_session_message(
                {"channel": "napcat", "chat_type": "group", "target_id": "50001", "message": "fallback msg"}
            )
        m_nc_send.assert_called_once_with("50001", "fallback msg")
        self.assertEqual(out_fb["channel"], "napcat")
        self.assertEqual(out_fb["path"], "napcat_direct_fallback")
        self.assertTrue(out_fb["fallback_used"])
        self.assertEqual(out_fb["fallback_reason"], "core_offline")

        # 3. Explicit direct_napcat=True uses direct NapCat even when Core is online
        with (
            mock.patch.object(webui_services.control_client, "get_status", return_value=(True, {"engine": "native"})),
            mock.patch.object(webui_services, "napcat_send_private_msg", return_value={"message_id": 999}) as m_dm,
        ):
            out_exp = webui_services.send_session_message(
                {"channel": "napcat", "direct_napcat": True, "chat_type": "private", "target_id": "2001", "message": "direct"}
            )
        m_dm.assert_called_once_with("2001", "direct")
        self.assertEqual(out_exp["path"], "napcat_direct_explicit")
        self.assertFalse(out_exp["fallback_used"])

    def test_tail_logs_all_interleaves_new_and_legacy_core_timestamps(self) -> None:
        import datetime

        data_dir = self.iso_paths["data_dir"]
        core_log = os.path.join(data_dir, "hakimi-core.log")
        worker_log = os.path.join(data_dir, "hakimi-worker.log")
        sup_log = os.path.join(data_dir, "hakimi-supervisor.log")
        if os.path.exists(sup_log):
            os.unlink(sup_log)

        # Case 1: START banner + legacy [HH:MM:SS] + new [YYYY-MM-DD HH:MM:SS] interleaved with worker
        with open(core_log, "w", encoding="utf-8") as f:
            f.write(
                "===== START 2026-12-07 11:59:00 (-m hakimi.daemons.core) =====\n"
                "[12:00:01] [hakimi-core] legacy_core_1\n"
                "[12:00:03] [hakimi-core] legacy_core_2\n"
                "[12:00:05] [hakimi-core] legacy_core_3\n"
                "[2026-12-07 12:00:07] [hakimi-core] new_core_4\n"
            )
        with open(worker_log, "w", encoding="utf-8") as f:
            f.write(
                "[2026-12-07 12:00:00] [hakimi-worker] worker_0\n"
                "[2026-12-07 12:00:02] [hakimi-worker] worker_1\n"
                "[2026-12-07 12:00:04] [hakimi-worker] worker_2\n"
                "[2026-12-07 12:00:06] [hakimi-worker] worker_3\n"
            )

        res = webui_services.tail_logs(source="all", lines=5)
        msgs = [(e["source"], e["time"], e["msg"]) for e in res["entries"]]
        self.assertEqual(
            msgs,
            [
                ("hakimi-core", "2026-12-07 12:00:03", "legacy_core_2"),
                ("hakimi-worker", "2026-12-07 12:00:04", "worker_2"),
                ("hakimi-core", "2026-12-07 12:00:05", "legacy_core_3"),
                ("hakimi-worker", "2026-12-07 12:00:06", "worker_3"),
                ("hakimi-core", "2026-12-07 12:00:07", "new_core_4"),
            ],
        )

        # Case 2: Pure legacy [HH:MM:SS] without START banner infers date from file mtime
        with open(core_log, "w", encoding="utf-8") as f:
            f.write(
                "[12:00:01] [hakimi-core] mtime_core_1\n"
                "[12:00:03] [hakimi-core] mtime_core_2\n"
            )
        ts_dec06 = datetime.datetime(2026, 12, 6, 12, 10, 0).timestamp()
        os.utime(core_log, (ts_dec06, ts_dec06))
        with open(worker_log, "w", encoding="utf-8") as f:
            f.write(
                "[2026-12-06 12:00:00] [hakimi-worker] mtime_worker_0\n"
                "[2026-12-06 12:00:02] [hakimi-worker] mtime_worker_1\n"
            )

        res2 = webui_services.tail_logs(source="all", lines=3)
        self.assertEqual(
            [(e["source"], e["time"], e["msg"]) for e in res2["entries"]],
            [
                ("hakimi-core", "2026-12-06 12:00:01", "mtime_core_1"),
                ("hakimi-worker", "2026-12-06 12:00:02", "mtime_worker_1"),
                ("hakimi-core", "2026-12-06 12:00:03", "mtime_core_2"),
            ],
        )

        # Case 3: START banner earlier than tail window (offset > 0) still anchors date accurately
        with open(core_log, "w", encoding="utf-8") as f:
            f.write("===== START 2026-12-05 11:50:00 (-m hakimi.daemons.core) =====\n")
            for sec in range(1, 21):
                f.write(f"[12:00:{sec:02d}] [hakimi-core] early_core_{sec}\n")
        ts_dec07 = datetime.datetime(2026, 12, 7, 9, 0, 0).timestamp()
        os.utime(core_log, (ts_dec07, ts_dec07))
        with open(worker_log, "w", encoding="utf-8") as f:
            f.write(
                "[2026-12-05 12:00:18] [hakimi-worker] early_worker_18\n"
                "[2026-12-05 12:00:21] [hakimi-worker] early_worker_21\n"
            )
        res3 = webui_services.tail_logs(source="all", lines=4)
        self.assertEqual(
            [(e["source"], e["time"], e["msg"]) for e in res3["entries"]],
            [
                ("hakimi-worker", "2026-12-05 12:00:18", "early_worker_18"),
                ("hakimi-core", "2026-12-05 12:00:19", "early_core_19"),
                ("hakimi-core", "2026-12-05 12:00:20", "early_core_20"),
                ("hakimi-worker", "2026-12-05 12:00:21", "early_worker_21"),
            ],
        )

    def test_overview_acp_pool_count_reads_active_chats_and_procs(self) -> None:
        insp = {
            "hakimi_supervisor": {"pid": 41001, "rss_mb": 18.5, "uptime_seconds": 120},
            "hakimi_core": {"pid": 41002, "rss_mb": 42.0, "uptime_seconds": 119},
            "hakimi_worker": {"pid": 41003, "rss_mb": 30.0, "uptime_seconds": 119},
            "acp_wrappers": [],
        }

        # get_overview reads ACPSessionPool.active_stats() shape (chat_procs + admin_proc + active_chats)
        fake_live_full = {
            "engine": "native",
            "pid": 41002,
            "uptime_secs": 119,
            "napcat_ws_connected": True,
            "acp_pool": {
                "chat_procs": [
                    {"pid": 51001, "sessions": ["g:100", "g:200"], "alive": True},
                    {"pid": 51002, "sessions": [], "alive": False},
                ],
                "admin_proc": {"pid": 51003, "sessions": ["dm:999"], "alive": True},
                "active_chats": 3,
            },
            "worker_jobs": {},
        }
        with (
            mock.patch.object(webui_services, "inspect_processes", return_value=insp),
            mock.patch.object(webui_services.control_client, "get_status", return_value=(True, fake_live_full)),
            mock.patch.object(webui_services, "get_napcat_docker_status", return_value={"available": False, "running": False}),
            mock.patch.object(webui_services, "napcat_get_login_info", return_value={"ok": True, "user_id": "100001", "nickname": "哈基米"}),
            mock.patch.object(webui_services, "napcat_get_status", return_value={"ok": True, "online": True}),
            mock.patch.object(webui_services, "napcat_get_group_list", return_value={"ok": True, "groups": []}),
            mock.patch.object(webui_services, "napcat_get_friend_list", return_value=[]),
        ):
            ov = webui_services.get_overview(force=True)

        acp_svc = ov["services"]["acp"]
        self.assertTrue(acp_svc["running"])
        self.assertEqual(acp_svc["count"], 2)
        self.assertEqual(acp_svc["process_count"], 2)
        self.assertEqual(acp_svc["active_count"], 3)
        self.assertEqual(acp_svc["active_chats"], 3)
        self.assertEqual(len(acp_svc["processes"]), 2)
        self.assertNotIn("cc_connect", ov["services"])

        # active_chats-only & legacy active_sessions fallback & empty/dead cases
        for pool_payload, exp_running, exp_count, exp_active in (
            ({"chat_procs": [], "admin_proc": None, "active_chats": 2}, True, 2, 2),
            ({"active_sessions": 4}, True, 4, 4),
            ({"chat_procs": [{"pid": 52001, "sessions": [], "alive": False}], "admin_proc": None, "active_chats": 0}, False, 0, 0),
        ):
            with (
                mock.patch.object(webui_services, "inspect_processes", return_value=insp),
                mock.patch.object(
                    webui_services.control_client,
                    "get_status",
                    return_value=(True, {"engine": "native", "napcat_ws_connected": True, "acp_pool": pool_payload}),
                ),
                mock.patch.object(webui_services, "get_napcat_docker_status", return_value={"available": False, "running": False}),
                mock.patch.object(webui_services, "napcat_get_login_info", return_value={"ok": True, "user_id": "100001"}),
                mock.patch.object(webui_services, "napcat_get_status", return_value={"ok": True, "online": True}),
                mock.patch.object(webui_services, "napcat_get_group_list", return_value={"ok": True, "groups": []}),
                mock.patch.object(webui_services, "napcat_get_friend_list", return_value=[]),
            ):
                ov_case = webui_services.get_overview(force=True)
            with self.subTest(pool_payload=pool_payload):
                self.assertEqual(ov_case["services"]["acp"]["running"], exp_running)
                self.assertEqual(ov_case["services"]["acp"]["count"], exp_count)
                self.assertEqual(ov_case["services"]["acp"]["active_count"], exp_active)


class TestInspectProcessesNativeSupervisorMarker(IsolatedProjectMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.iso_paths = self.start_project_isolation(stub_services=False)

    def tearDown(self) -> None:
        self.stop_project_isolation()

    def test_inspect_processes_uses_hakimi_daemons_runner_marker(self) -> None:
        fake_procs = {
            41001: {
                "pid": 41001,
                "ppid": 1,
                "cpu": 0.1,
                "rss_mb": 18.5,
                "started": "Mon Dec 07 12:00:00 2026",
                "uptime_seconds": 120,
                "command": "python3 -m hakimi.daemons.runner supervise --project-dir /tmp/proj",
            },
            41002: {
                "pid": 41002,
                "ppid": 41001,
                "cpu": 0.5,
                "rss_mb": 42.0,
                "started": "Mon Dec 07 12:00:01 2026",
                "uptime_seconds": 119,
                "command": "python3 -m hakimi.daemons.core",
            },
            41003: {
                "pid": 41003,
                "ppid": 41001,
                "cpu": 0.2,
                "rss_mb": 30.0,
                "started": "Mon Dec 07 12:00:01 2026",
                "uptime_seconds": 119,
                "command": "python3 -m hakimi.daemons.worker",
            },
        }
        query_fn = "_query_processes_windows" if os.name == "nt" else "_query_processes_posix"
        with mock.patch.object(webui_services, query_fn, return_value=fake_procs):
            insp = webui_services.inspect_processes(force=True)
        self.assertIsNotNone(insp["hakimi_supervisor"])
        self.assertEqual(insp["hakimi_supervisor"]["pid"], 41001)
        self.assertEqual(insp["hakimi_core"]["pid"], 41002)
        self.assertEqual(insp["hakimi_worker"]["pid"], 41003)


class TestFix5ListMemoriesSQLPaginationAndControlClientHardening(IsolatedProjectMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.iso_paths = self.start_project_isolation(stub_services=True)
        self.mem_db = self.iso_paths["memory_db"]
        mem_db.init_db(self.mem_db)
        with open(self.iso_paths["bot_env_file"], "w", encoding="utf-8") as f:
            f.write("CORE_ENGINE=native\nUSER_MEMORY_ENABLED=1\nADMIN_QQ_IDS=999999\n")

    def tearDown(self) -> None:
        self.stop_project_isolation()

    def test_list_memories_sql_pagination_and_filter_pushdown(self) -> None:
        now = int(time.time())
        with mem_db.write_tx(self.mem_db) as conn:
            for i in range(1, 26):
                uid = str(10000 + i)
                gid = "7001" if i <= 10 else "7002"
                conn.execute(
                    "INSERT INTO profiles(profile_key, scope, entity_id, nicknames_json, seen_groups_json, "
                    "relationship, summary, msg_count, first_seen_ts, last_seen_ts, updated_at) "
                    "VALUES (?, 'user_public', ?, ?, ?, '群友', ?, ?, ?, ?, ?)",
                    (
                        f"user_public:{uid}",
                        uid,
                        json.dumps([f"用户{i}"]),
                        json.dumps([gid]),
                        f"摘要_{i}",
                        i * 2,
                        now - 1000 + i,
                        now - 100 + i,
                        now - 100 + i,
                    ),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO group_members(group_id, user_id, last_seen_ts) VALUES (?, ?, ?)",
                    (gid, uid, now - 100 + i),
                )
                cat = "喜好" if (i % 2 == 0) else "日常"
                dp = "implicit_only" if (i % 5 == 0) else "normal"
                st = "archived" if i == 25 else "active"
                scope = f"dm:{uid}" if i in (2, 4) else "user_public"
                text = f"喜欢抹茶拿铁_{i}" if i == 7 else f"普通事实_{i}"
                conn.execute(
                    "INSERT INTO memories(id, scope, owner_uid, group_id, kind, category, fact_key, text, "
                    "keywords_json, status, disclosure_policy, created_at, updated_at) "
                    "VALUES (?, ?, ?, '', 'stable', ?, '', ?, '[]', ?, ?, ?, ?)",
                    (f"m_{i}", scope, uid, cat, text, st, dp, now - 500 + i, now - 100 + i),
                )

        # Verify SQL LIMIT/OFFSET pagination & total accuracy
        p1 = webui_mem.list_memories(limit=5, offset=0)
        p2 = webui_mem.list_memories(limit=5, offset=5)
        p5 = webui_mem.list_memories(limit=5, offset=20)
        self.assertEqual(p1["total_filtered"], 25)
        self.assertEqual(p1["total"], 25)
        self.assertEqual(len(p1["users"]), 5)
        self.assertTrue(p1["has_more"])
        self.assertEqual(len(p2["users"]), 5)
        self.assertTrue(p2["has_more"])
        self.assertEqual(len(p5["users"]), 5)
        self.assertFalse(p5["has_more"])
        self.assertEqual(
            len({u["user_id"] for u in p1["users"] + p2["users"]}),
            10,
        )

        # Verify SQL filter pushdown: category, disclosure_policy, status/lifecycle_state, scope, chat_key, search
        by_cat = webui_mem.list_memories(category="喜好", limit=50)
        self.assertEqual(by_cat["total_filtered"], 12)  # even numbers 2..24 (all active)

        by_dp = webui_mem.list_memories(disclosure_policy="implicit_only", limit=50)
        self.assertEqual(by_dp["total_filtered"], 4)  # 5, 10, 15, 20 (25 is archived)

        by_arch = webui_mem.list_memories(lifecycle_state="archived", limit=50)
        self.assertEqual([u["user_id"] for u in by_arch["users"]], ["10025"])

        by_dm_scope = webui_mem.list_memories(scope="dm", limit=50)
        self.assertEqual(sorted(u["user_id"] for u in by_dm_scope["users"]), ["10002", "10004"])

        by_chat_key = webui_mem.list_memories(chat_key="g:7001", limit=50)
        self.assertEqual(by_chat_key["total_filtered"], 10)

        by_search = webui_mem.list_memories(search="抹茶拿铁_7", limit=50)
        self.assertEqual([u["user_id"] for u in by_search["users"]], ["10007"])

        # Verify actual SQL trace uses LIMIT ? OFFSET ? and NEVER loads all rows with SELECT * FROM memories
        executed_sql = []
        orig_read_conn = mem_db.read_conn

        import contextlib

        @contextlib.contextmanager
        def _traced_read_conn(path=None):
            with orig_read_conn(path) as conn:
                conn.set_trace_callback(executed_sql.append)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        with mock.patch.object(mem_db, "read_conn", side_effect=_traced_read_conn):
            webui_mem.list_memories(limit=3, offset=6)

        self.assertTrue(
            any("LIMIT 3 OFFSET 6" in s or "LIMIT ? OFFSET ?" in s for s in executed_sql),
            f"expected SQL LIMIT/OFFSET in traced queries: {executed_sql}",
        )
        self.assertFalse(
            any("SELECT * FROM memories" in s for s in executed_sql),
            "list_memories must not issue SELECT * FROM memories",
        )

    def test_control_client_blocks_3xx_redirects_and_4mib_responses(self) -> None:
        secret_hits = {"count": 0}
        oversized = b"x" * (control_client.MAX_RESPONSE_BYTES + 1024)

        class _TestHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path == "/api/core/redirect":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/api/core/secret")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/api/core/secret":
                    secret_hits["count"] += 1
                    body = b'{"leaked":true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/api/core/huge-ok":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(oversized)))
                    self.end_headers()
                    self.wfile.write(oversized)
                elif self.path == "/api/core/huge-err":
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(oversized)))
                    self.end_headers()
                    self.wfile.write(oversized)
                else:
                    body = b'{"ok":true,"status":"healthy"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        srv = _Srv(("127.0.0.1", 0), _TestHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        env = {"CORE_API_PORT": str(port), "CORE_API_TOKEN": "super_secret_bearer_token"}
        try:
            # 1. 302 redirect MUST be blocked and /secret MUST NOT be contacted
            ok_r, data_r = control_client.request("GET", "/api/core/redirect", env=env)
            self.assertFalse(ok_r)
            self.assertEqual(data_r.get("error"), "redirect_blocked")
            self.assertEqual(secret_hits["count"], 0)

            # 2. >4 MiB 200 response MUST be rejected with response_too_large
            ok_h, data_h = control_client.request("GET", "/api/core/huge-ok", env=env)
            self.assertFalse(ok_h)
            self.assertEqual(data_h.get("error"), "response_too_large")

            # 3. >4 MiB 500 error response MUST ALSO be rejected with response_too_large
            ok_he, data_he = control_client.request("GET", "/api/core/huge-err", env=env)
            self.assertFalse(ok_he)
            self.assertEqual(data_he.get("error"), "response_too_large")

            # 4. Normal JSON response succeeds
            ok_g, data_g = control_client.request("GET", "/api/core/status", env=env)
            self.assertTrue(ok_g)
            self.assertEqual(data_g.get("status"), "healthy")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)


if __name__ == "__main__":
    unittest.main()

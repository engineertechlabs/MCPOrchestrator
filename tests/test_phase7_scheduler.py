from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import backend.app as app_module
from backend import scheduler as sched


def _two_module_plan(prefix: str) -> dict:
    return {
        "project_requirements": f"Build {prefix} with two dependent modules.",
        "functional_requirements": [
            {"id": "FR-1", "description": f"{prefix} core", "priority": "must"},
            {"id": "FR-2", "description": f"{prefix} ext", "priority": "must"},
        ],
        "overall_acceptance_criteria": [f"{prefix} tests pass"],
        "phases": [
            {
                "phase_number": 1,
                "name": "Phase 1",
                "objectives": [f"Implement {prefix}"],
                "modules": [
                    {
                        "module_number": 1,
                        "name": f"{prefix} Core",
                        "implementation_objectives": [f"Implement {prefix} core"],
                        "affected_components": [f"{prefix.lower()}_core.py"],
                        "acceptance_criteria": ["core passes"],
                        "testing_requirements": ["pytest"],
                        "requirement_ids": ["FR-1"],
                    },
                    {
                        "module_number": 2,
                        "name": f"{prefix} Ext",
                        "implementation_objectives": [f"Implement {prefix} ext"],
                        "affected_components": [f"{prefix.lower()}_ext.py"],
                        "dependencies": ["P1.M1"],
                        "acceptance_criteria": ["ext passes"],
                        "testing_requirements": ["pytest"],
                        "requirement_ids": ["FR-2"],
                    },
                ],
            }
        ],
    }


class Phase7SchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_phase7.sqlite3"
        self.orig_db_path = app_module.DB_PATH
        app_module.DB_PATH = self.db_path
        app_module.init_db()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        app_module.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    def _create_eligible_project(
        self,
        name: str,
        *,
        conv_id: str | None = None,
        authorize: bool = True,
        priority: int | None = None,
    ) -> str:
        pid = self.client.post("/projects", json={"name": name, "original_requirements": f"Build {name}"}).json()["id"]
        plan = self.client.post(f"/projects/{pid}/plans", json=_two_module_plan(name)).json()["plan"]
        self.client.post(f"/plans/{plan['plan_id']}/approve")
        if authorize:
            self.client.post(f"/projects/{pid}/authorize")
        if conv_id:
            self.client.post(f"/projects/{pid}/conversation", json={"conversation_id": conv_id})
        if priority is not None:
            self.client.patch(f"/projects/{pid}/scheduling", json={"priority": priority})
        return pid

    def test_fifo_round_robin_priority_aging_and_concurrency_limits(self) -> None:
        p1 = self._create_eligible_project("ProjA", conv_id="conv-a", priority=10)
        p2 = self._create_eligible_project("ProjB", conv_id="conv-b", priority=90)
        p3 = self._create_eligible_project("ProjC", conv_id="conv-c", priority=50)
        p_unauth = self._create_eligible_project("Unauth", conv_id="conv-u", authorize=False)

        # Configure priority policy, max 2 projects, max 2 bridge concurrency
        self.client.patch(
            "/scheduler/config",
            json={"policy": "priority", "max_concurrent_projects": 2, "max_concurrent_active_tasks": 2, "max_bridge_concurrency": 2},
        )
        self.client.post("/scheduler/start")

        # Unauthorized project is never eligible
        elig_ids = [e["project_id"] for e in self.client.get("/scheduler/eligible-projects").json()["eligible_projects"]]
        self.assertNotIn(p_unauth, elig_ids)
        self.assertEqual(len(elig_ids), 3)

        # Run cycle -> selects p2 (prio 90) and p3 (prio 50); p1 (prio 10) delayed due to max_concurrent_projects=2
        cyc = self.client.post("/scheduler/cycle").json()
        self.assertEqual(cyc["dispatched_count"], 2)
        dispatched_pids = [d["project_id"] for d in cyc["dispatched"]]
        self.assertEqual(dispatched_pids, [p2, p3])

        decs = self.client.get("/scheduler/decisions").json()["decisions"]
        p1_dec = [d for d in decs if d["project_id"] == p1][0]
        self.assertEqual(p1_dec["outcome"], "delayed")

        # Test aging prevents starvation: backdate p1 enqueued_at & set aging_seconds=1
        self.client.patch("/scheduler/config", json={"aging_seconds": 1.0})
        with app_module.db(write=True) as con:
            con.execute(
                "INSERT OR REPLACE INTO project_scheduling_config(project_id, priority, max_active_tasks, enqueued_at, last_scheduled_at, updated_at) VALUES(?,?,?,?,?,?)",
                (p1, 10, 1, time.time() - 500.0, None, time.time()),
            )
        elig_after_age = self.client.get("/scheduler/eligible-projects").json()["eligible_projects"]
        p1_eff = [e["effective_priority"] for e in elig_after_age if e["project_id"] == p1][0]
        self.assertGreater(p1_eff, 90)

    def test_conversation_exclusivity_and_bridge_concurrency(self) -> None:
        # Two projects bound to the SAME ChatGPT conversation must NOT dispatch simultaneously!
        p1 = self._create_eligible_project("SameConv1", conv_id="shared-conv")
        p2 = self._create_eligible_project("SameConv2", conv_id="shared-conv")

        self.client.patch("/scheduler/config", json={"policy": "fifo", "max_concurrent_projects": 2, "max_bridge_concurrency": 2})
        self.client.post("/scheduler/start")
        cyc = self.client.post("/scheduler/cycle").json()
        self.assertEqual(cyc["dispatched_count"], 1)
        self.assertEqual(cyc["dispatched"][0]["project_id"], p1)

        decs = self.client.get(f"/scheduler/decisions?project_id={p2}").json()["decisions"]
        self.assertEqual(decs[0]["outcome"], "delayed")
        self.assertIn("shared-conv", decs[0]["reason"])

    def test_resource_throttling_and_recovery_without_terminating_active_projects(self) -> None:
        p1 = self._create_eligible_project("ResA", conv_id="conv-r1")
        p2 = self._create_eligible_project("ResB", conv_id="conv-r2")
        self.client.post("/scheduler/start")

        # Start ResA first
        self.client.patch("/scheduler/config", json={"max_concurrent_projects": 1, "max_bridge_concurrency": 1})
        self.client.post("/scheduler/cycle")

        # Now simulate high CPU load -> scheduler throttles without terminating ResA
        self.client.patch("/scheduler/config", json={"max_concurrent_projects": 2, "max_bridge_concurrency": 2})
        with app_module.db(write=True) as con:
            throttled_res = sched.run_scheduler_cycle(
                con,
                system_metrics_override={"cpu_utilization_percent": 98.5, "memory_utilization_percent": 40.0, "memory_available_mb": 4096.0},
            )
            self.assertTrue(throttled_res["throttled"])
            self.assertEqual(throttled_res["dispatched_count"], 0)
        self.assertEqual(self.client.get("/scheduler/status").json()["scheduler"]["status"], "throttled")
        # ResA remains active (not terminated)
        self.assertEqual(self.client.get(f"/projects/{p1}/execution").json()["execution"]["status"], "waiting_for_prompt")

        # Resources recover -> scheduler transitions back to running and dispatches ResB
        with app_module.db(write=True) as con:
            recovered_res = sched.run_scheduler_cycle(
                con,
                system_metrics_override={"cpu_utilization_percent": 15.0, "memory_utilization_percent": 35.0, "memory_available_mb": 4096.0},
            )
            self.assertFalse(recovered_res["throttled"])
            self.assertEqual(recovered_res["dispatched_count"], 1)
            self.assertEqual(recovered_res["dispatched"][0]["project_id"], p2)
        self.assertEqual(self.client.get("/scheduler/status").json()["scheduler"]["status"], "running")

    def test_concurrent_scheduler_workers_and_fencing(self) -> None:
        self._create_eligible_project("ConcA", conv_id="conv-c1")
        self._create_eligible_project("ConcB", conv_id="conv-c2")
        self.client.patch("/scheduler/config", json={"max_concurrent_projects": 2, "max_bridge_concurrency": 2})
        self.client.post("/scheduler/start")

        # Simulate active lease held by worker-1 -> worker-2 is fenced (409)
        with app_module.db(write=True) as con:
            con.execute(
                "UPDATE scheduler_state SET worker_id='worker-1', lease_token='tok-1', lease_expires_at=? WHERE id=1",
                (time.time() + 60.0,),
            )
        w2 = self.client.post("/scheduler/cycle", json={"worker_id": "worker-2"})
        self.assertEqual(w2.status_code, 409)

        # Release lease and run 4 concurrent threads against SQLite BEGIN IMMEDIATE
        with app_module.db(write=True) as con:
            con.execute("UPDATE scheduler_state SET lease_token=NULL, lease_expires_at=NULL WHERE id=1")

        results: list[int] = []
        lock = threading.Lock()

        def _worker(idx: int) -> None:
            with app_module.db(write=True) as con:
                r = sched.run_scheduler_cycle(con, worker_id=f"thread-{idx}")
                with lock:
                    results.append(r["dispatched_count"])

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Total dispatches across all 4 concurrent workers must equal exactly 2 (never duplicated!)
        self.assertEqual(sum(results), 2)

    def test_scheduler_pause_resume_stop_recover_and_dashboard(self) -> None:
        p1 = self._create_eligible_project("CtrlA", conv_id="conv-ct1")
        self.client.post("/scheduler/start")
        self.client.post("/scheduler/pause", json={"reason": "Maintenance"})
        self.assertEqual(self.client.get("/scheduler/status").json()["scheduler"]["status"], "paused")

        # Paused scheduler dispatches nothing
        cyc = self.client.post("/scheduler/cycle").json()
        self.assertFalse(cyc["ran"])

        self.client.post("/scheduler/resume")
        self.assertEqual(self.client.get("/scheduler/status").json()["scheduler"]["status"], "running")

        # Restart & recover
        app_module.init_db()
        fresh = TestClient(app_module.app)
        rec = fresh.post("/scheduler/recover").json()
        self.assertEqual(rec["scheduler"]["status"], "running")
        self.assertGreaterEqual(rec["scheduler"]["recovery_attempts"], 1)

        fresh.post("/scheduler/stop")
        self.assertEqual(fresh.get("/scheduler/status").json()["scheduler"]["status"], "stopped")

        dash = fresh.get("/")
        self.assertEqual(dash.status_code, 200)
        self.assertIn("Global Multi-Project Scheduler", dash.text)
        self.assertIsNotNone(p1)

    def test_ten_queued_projects_performance_benchmark(self) -> None:
        pids = [self._create_eligible_project(f"Bench{i}", conv_id=f"conv-b{i}") for i in range(10)]
        self.client.patch(
            "/scheduler/config",
            json={"policy": "round_robin", "max_concurrent_projects": 4, "max_concurrent_active_tasks": 4, "max_bridge_concurrency": 4},
        )
        self.client.post("/scheduler/start")

        t0 = time.monotonic()
        cyc = self.client.post("/scheduler/cycle").json()
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertEqual(cyc["eligible_count"], 10)
        self.assertEqual(cyc["dispatched_count"], 4)
        self.assertLess(elapsed_ms, 2000.0)
        self.assertEqual(len(pids), 10)


if __name__ == "__main__":
    unittest.main()

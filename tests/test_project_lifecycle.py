from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import backend.app as app_module


class ProjectLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_lifecycle.sqlite3"
        self.orig_db_path = app_module.DB_PATH
        app_module.DB_PATH = self.db_path
        app_module.init_db()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        app_module.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    def _create_project(self, name: str = "Orch 2.0", reqs: str = "Build autonomous orchestrator") -> dict:
        res = self.client.post(
            "/projects",
            json={
                "name": name,
                "description": "Multi-phase orchestration platform",
                "original_requirements": reqs,
                "project_path": "/tmp/orch2",
            },
        )
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def _create_phase(self, project_id: str, number: int, name: str, deps: list[str] | None = None) -> dict:
        res = self.client.post(
            f"/projects/{project_id}/phases",
            json={
                "phase_number": number,
                "name": name,
                "description": f"Description for {name}",
                "objectives": [f"Objective {number}"],
                "dependencies": deps or [],
                "acceptance_criteria": [f"AC {number}"],
            },
        )
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def _create_module(
        self,
        project_id: str,
        phase_id: str,
        number: int,
        name: str,
        deps: list[str] | None = None,
    ) -> dict:
        res = self.client.post(
            f"/projects/{project_id}/phases/{phase_id}/modules",
            json={
                "module_number": number,
                "name": name,
                "description": f"Module {name}",
                "implementation_objectives": [f"Implement {name}"],
                "technical_requirements": ["Python 3.11+"],
                "dependencies": deps or [],
                "acceptance_criteria": [f"{name} works"],
                "expected_deliverables": [f"{name}.py"],
                "testing_requirements": ["Unit tests pass"],
            },
        )
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def _transition(self, module_id: str, to_state: str, **kwargs) -> dict:
        res = self.client.post(
            f"/modules/{module_id}/transition",
            json={"to_state": to_state, **kwargs},
        )
        return {"status_code": res.status_code, "body": res.json()}

    def test_1_project_creation_persistence_update_and_pause_resume(self) -> None:
        proj = self._create_project()
        pid = proj["id"]
        self.assertEqual(proj["status"], "draft")
        self.assertEqual(proj["original_requirements"], "Build autonomous orchestrator")

        # Update finalized requirements; original_requirements must remain intact
        upd = self.client.patch(
            f"/projects/{pid}",
            json={"finalized_requirements": "Finalized v1 spec", "status": "running"},
        )
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.json()["finalized_requirements"], "Finalized v1 spec")
        self.assertEqual(upd.json()["original_requirements"], "Build autonomous orchestrator")

        # Pause and resume
        paused = self.client.post(f"/projects/{pid}/pause", json={"reason": "Maintenance"})
        self.assertEqual(paused.status_code, 200)
        self.assertEqual(paused.json()["status"], "paused")

        resumed = self.client.post(f"/projects/{pid}/resume", json={"reason": "Ready"})
        self.assertEqual(resumed.status_code, 200)
        self.assertEqual(resumed.json()["status"], "running")

        listed = self.client.get("/projects").json()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], pid)

    def test_2_and_3_multiple_phases_and_modules_with_phase_dependency_guard(self) -> None:
        proj = self._create_project()
        pid = proj["id"]
        p1 = self._create_phase(pid, 1, "Foundation")
        p2 = self._create_phase(pid, 2, "Automation", deps=[p1["id"]])

        m1 = self._create_module(pid, p1["id"], 1, "State Machine")
        m2 = self._create_module(pid, p1["id"], 2, "Database Schema")
        self._create_module(pid, p2["id"], 1, "Auto Loop")

        fetched_proj = self.client.get(f"/projects/{pid}").json()
        self.assertEqual(fetched_proj["total_phases"], 2)
        self.assertEqual(fetched_proj["total_modules"], 3)

        # Dependent phase p2 cannot start while p1 is not completed
        bad_start = self.client.post(
            f"/phases/{p2['id']}/status",
            json={"status": "running", "reason": "Try premature start"},
        )
        self.assertEqual(bad_start.status_code, 409)

        # p1 cannot complete while m1 and m2 are not completed
        bad_complete = self.client.post(
            f"/phases/{p1['id']}/status",
            json={"status": "running"},
        )
        self.assertEqual(bad_complete.status_code, 200)
        premature_p1_done = self.client.post(
            f"/phases/{p1['id']}/status",
            json={"status": "completed"},
        )
        self.assertEqual(premature_p1_done.status_code, 409)
        self.assertEqual(m1["module_number"], 1)
        self.assertEqual(m2["module_number"], 2)

    def test_4_module_dependency_validation_and_cycle_rejection(self) -> None:
        proj = self._create_project()
        pid = proj["id"]
        p1 = self._create_phase(pid, 1, "Phase 1")
        m1 = self._create_module(pid, p1["id"], 1, "Module 1")
        m2 = self._create_module(pid, p1["id"], 2, "Module 2", deps=[m1["id"]])

        # m2 cannot start before m1 completes
        res = self._transition(m2["id"], "prompt_requested")
        self.assertEqual(res["status_code"], 409)

        # Cross-project dependency rejected
        proj2 = self._create_project("Other Project")
        p_other = self._create_phase(proj2["id"], 1, "Other Phase")
        cross_dep = self.client.post(
            f"/projects/{proj2['id']}/phases/{p_other['id']}/modules",
            json={"module_number": 1, "name": "Cross Mod", "dependencies": [m1["id"]]},
        )
        self.assertEqual(cross_dep.status_code, 422)

    def test_5_and_6_valid_and_invalid_state_transitions_with_audit(self) -> None:
        proj = self._create_project()
        pid = proj["id"]
        p1 = self._create_phase(pid, 1, "Phase 1")
        m1 = self._create_module(pid, p1["id"], 1, "Module 1")
        mid = m1["id"]

        # Invalid: planned -> completed
        r_inv1 = self._transition(mid, "completed", actor="antigravity")
        self.assertEqual(r_inv1["status_code"], 409)

        # Invalid: planned -> approved
        r_inv2 = self._transition(mid, "approved", actor="chatgpt")
        self.assertEqual(r_inv2["status_code"], 409)

        # Valid progression up to executing
        self.assertEqual(self._transition(mid, "prompt_requested")["status_code"], 200)
        self.assertEqual(self._transition(mid, "prompt_ready", prompt_text="Implement X")["status_code"], 200)
        exec_res = self._transition(mid, "executing", owner_id="antigravity-1")
        self.assertEqual(exec_res["status_code"], 200)
        lease_token = exec_res["body"]["lease_token"]

        # Invalid: executing -> completed without review & approval
        r_inv3 = self._transition(mid, "completed", lease_token=lease_token)
        self.assertEqual(r_inv3["status_code"], 409)

        # Invalid: executing -> approved directly
        r_inv4 = self._transition(mid, "approved", lease_token=lease_token)
        self.assertEqual(r_inv4["status_code"], 409)

        # Verify failed transitions were persisted in history
        history = self.client.get(f"/projects/{pid}/history", params={"module_id": mid}).json()
        invalid_transitions = [t for t in history["transitions"] if not t["valid"]]
        self.assertGreaterEqual(len(invalid_transitions), 4)
        rejected_events = [e for e in history["events"] if e["event_type"] == "transition_rejected"]
        self.assertGreaterEqual(len(rejected_events), 4)

    def test_7_8_9_10_submissions_reviews_repeated_corrections_and_approval(self) -> None:
        proj = self._create_project()
        pid = proj["id"]
        p1 = self._create_phase(pid, 1, "Phase 1")
        m1 = self._create_module(pid, p1["id"], 1, "Core Engine")
        mid = m1["id"]

        self.assertEqual(self._transition(mid, "prompt_requested")["status_code"], 200)
        self.assertEqual(self._transition(mid, "prompt_ready", prompt_text="Build core")["status_code"], 200)
        exec_res = self._transition(mid, "executing", owner_id="ag-worker")
        lease1 = exec_res["body"]["lease_token"]

        # Wrong lease token on submission -> 409 conflict
        bad_sub = self.client.post(
            f"/modules/{mid}/submit",
            json={"summary": "Done", "lease_token": "wrong-lease-token", "idempotency_key": "sub-1"},
        )
        self.assertEqual(bad_sub.status_code, 409)

        # Valid submission with idempotency_key -> enters review_needed
        sub1 = self.client.post(
            f"/modules/{mid}/submit",
            json={
                "summary": "Attempt 1 implementation",
                "tests_run": "pytest -> 5 passed",
                "exit_code": 0,
                "changed_files": ["core.py"],
                "lease_token": lease1,
                "idempotency_key": "sub-1",
            },
        )
        self.assertEqual(sub1.status_code, 200)
        self.assertFalse(sub1.json()["duplicate"])
        self.assertEqual(sub1.json()["module"]["status"], "review_needed")

        # Idempotent replay returns duplicate=True
        sub1_dup = self.client.post(
            f"/modules/{mid}/submit",
            json={
                "summary": "Attempt 1 implementation",
                "lease_token": lease1,
                "idempotency_key": "sub-1",
            },
        )
        self.assertEqual(sub1_dup.status_code, 200)
        self.assertTrue(sub1_dup.json()["duplicate"])

        # Review 1 -> changes_needed (requires correction instructions/issues)
        bad_rev = self.client.post(f"/modules/{mid}/reviews", json={"decision": "changes_needed"})
        self.assertEqual(bad_rev.status_code, 422)

        rev1 = self.client.post(
            f"/modules/{mid}/reviews",
            json={
                "decision": "changes_needed",
                "identified_issues": ["Missing edge case check"],
                "missing_requirements": ["Validation for empty input"],
                "failed_acceptance_criteria": ["Core Engine works"],
                "required_modifications": ["Add empty input guard"],
                "correction_instructions": "Validate empty input in core.py",
            },
        )
        self.assertEqual(rev1.status_code, 200)
        self.assertEqual(rev1.json()["module"]["status"], "changes_needed")

        # Cycle 1 correction: changes_needed -> fix_prompt_ready -> revising -> submit -> review_needed
        self.assertEqual(
            self._transition(mid, "fix_prompt_ready", fix_instructions="Fix empty guard")["status_code"], 200
        )
        rev_exec1 = self._transition(mid, "revising", owner_id="ag-worker")
        self.assertEqual(rev_exec1["status_code"], 200)
        lease2 = rev_exec1["body"]["lease_token"]

        # Cannot jump from revising directly to approved or completed
        self.assertEqual(self._transition(mid, "approved", lease_token=lease2)["status_code"], 409)
        self.assertEqual(self._transition(mid, "completed", lease_token=lease2)["status_code"], 409)

        sub2 = self.client.post(
            f"/modules/{mid}/submit",
            json={
                "summary": "Attempt 2: added empty guard",
                "tests_run": "pytest -> 7 passed",
                "exit_code": 0,
                "lease_token": lease2,
                "idempotency_key": "sub-2",
            },
        )
        self.assertEqual(sub2.status_code, 200)
        self.assertEqual(sub2.json()["module"]["status"], "review_needed")

        # Cycle 2: another changes_needed
        rev2 = self.client.post(
            f"/modules/{mid}/reviews",
            json={
                "decision": "changes_needed",
                "identified_issues": ["Missing docstring"],
                "correction_instructions": "Add docstring to public function",
            },
        )
        self.assertEqual(rev2.status_code, 200)
        self.assertEqual(rev2.json()["module"]["review_attempt_count"], 2)

        self.assertEqual(self._transition(mid, "fix_prompt_ready", fix_instructions="Add docstring")["status_code"], 200)
        rev_exec2 = self._transition(mid, "revising", owner_id="ag-worker")
        lease3 = rev_exec2["body"]["lease_token"]
        sub3 = self.client.post(
            f"/modules/{mid}/submit",
            json={"summary": "Attempt 3: added docstring", "lease_token": lease3, "idempotency_key": "sub-3"},
        )
        self.assertEqual(sub3.status_code, 200)

        # Final approval -> approved -> completed
        appr = self.client.post(
            f"/modules/{mid}/approve",
            json={"reviewer_notes": "LGTM", "complete_immediately": True},
        )
        self.assertEqual(appr.status_code, 200)
        self.assertEqual(appr.json()["module"]["status"], "completed")

        # Verify all 3 submissions and 3 reviews are preserved without overwriting
        rev_hist = self.client.get(f"/modules/{mid}/reviews").json()
        self.assertEqual(len(rev_hist["submissions"]), 3)
        self.assertEqual(len(rev_hist["reviews"]), 3)
        self.assertEqual([r["decision"] for r in rev_hist["reviews"]], ["changes_needed", "changes_needed", "approved"])

    def test_11_and_12_prevent_premature_advancement_and_query_history(self) -> None:
        proj = self._create_project()
        pid = proj["id"]
        p1 = self._create_phase(pid, 1, "Phase 1")
        m1 = self._create_module(pid, p1["id"], 1, "First")
        m2 = self._create_module(pid, p1["id"], 2, "Second")

        # Next eligible module is m1
        nxt = self.client.get(f"/projects/{pid}/next-module").json()["module"]
        self.assertEqual(nxt["id"], m1["id"])

        # Start m1
        self._transition(m1["id"], "prompt_requested")
        # While m1 is in-flight, next-module must be None and starting m2 must fail with 409
        self.assertIsNone(self.client.get(f"/projects/{pid}/next-module").json()["module"])
        self.assertEqual(self._transition(m2["id"], "prompt_requested")["status_code"], 409)

        # Move m1 to review_needed -> still blocks m2
        self._transition(m1["id"], "prompt_ready", prompt_text="Do 1")
        exec_res = self._transition(m1["id"], "executing")
        self.client.post(
            f"/modules/{m1['id']}/submit",
            json={"summary": "Sub 1", "lease_token": exec_res["body"]["lease_token"]},
        )
        self.assertIsNone(self.client.get(f"/projects/{pid}/next-module").json()["module"])

        # Approve & complete m1 -> now m2 becomes eligible
        self.client.post(f"/modules/{m1['id']}/approve", json={"complete_immediately": True})
        nxt2 = self.client.get(f"/projects/{pid}/next-module").json()["module"]
        self.assertEqual(nxt2["id"], m2["id"])

        # Execution state & pending work & history queries
        exec_state = self.client.get(f"/projects/{pid}/execution").json()
        self.assertEqual(exec_state["next_eligible_module"]["id"], m2["id"])
        pending = self.client.get(f"/projects/{pid}/pending-work").json()
        self.assertEqual(pending["next_eligible_module"]["id"], m2["id"])

        # Query history by phase_id and module_id
        m1_hist = self.client.get(f"/projects/{pid}/history", params={"module_id": m1["id"]}).json()
        self.assertGreaterEqual(len(m1_hist["events"]), 5)
        self.assertGreaterEqual(len(m1_hist["transitions"]), 6)

    def test_13_restart_and_state_recovery(self) -> None:
        proj = self._create_project("Restart Test")
        pid = proj["id"]
        p1 = self._create_phase(pid, 1, "Phase 1")
        m1 = self._create_module(pid, p1["id"], 1, "Module 1")
        self._transition(m1["id"], "prompt_requested")
        self._transition(m1["id"], "prompt_ready", prompt_text="Persist me")

        # Simulate application restart: re-run init_db() and create a fresh TestClient
        app_module.init_db()
        fresh_client = TestClient(app_module.app)
        restored_mod = fresh_client.get(f"/modules/{m1['id']}").json()
        self.assertEqual(restored_mod["status"], "prompt_ready")
        self.assertEqual(restored_mod["latest_prompt"], "Persist me")

    def test_15_database_migration_safety_preserves_legacy_data(self) -> None:
        legacy_db = Path(self.tmpdir.name) / "legacy.sqlite3"
        con = sqlite3.connect(legacy_db)
        con.executescript(
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, project_path TEXT NOT NULL,
                objective TEXT NOT NULL, acceptance_criteria TEXT NOT NULL,
                status TEXT NOT NULL, plan TEXT, execution_report TEXT, verification TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL
            );
            INSERT INTO tasks(id, title, project_path, objective, acceptance_criteria, status, created_at, updated_at)
            VALUES('legacy-1', 'Legacy Task', '/tmp/legacy', 'Keep me safe', '["C1"]', 'complete', 1.0, 1.0);
            """
        )
        con.commit()
        con.close()

        app_module.DB_PATH = legacy_db
        app_module.init_db()
        migrated_client = TestClient(app_module.app)

        # Legacy task still intact
        legacy_task = migrated_client.get("/tasks/legacy-1")
        self.assertEqual(legacy_task.status_code, 200)
        self.assertEqual(legacy_task.json()["title"], "Legacy Task")

        # New Phase 1 projects work on the migrated DB
        new_proj = migrated_client.post(
            "/projects",
            json={"name": "Post-Migration Project", "original_requirements": "Works after migration"},
        )
        self.assertEqual(new_proj.status_code, 200)


if __name__ == "__main__":
    unittest.main()

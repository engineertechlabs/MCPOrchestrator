from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import backend.app as app_module


def _multi_phase_plan() -> dict:
    return {
        "project_requirements": "Build a 2-phase, 2-module math library.",
        "functional_requirements": [
            {"id": "FR-1", "description": "Add function", "priority": "must"},
            {"id": "FR-2", "description": "Multiply function using Add", "priority": "must"},
        ],
        "overall_acceptance_criteria": ["Both modules implemented and tested"],
        "phases": [
            {
                "phase_number": 1,
                "name": "Phase 1: Addition",
                "objectives": ["Implement add()"],
                "modules": [
                    {
                        "module_number": 1,
                        "name": "Adder",
                        "description": "Implement add(a, b)",
                        "implementation_objectives": ["Implement add(a, b)"],
                        "affected_components": ["adder.py"],
                        "acceptance_criteria": ["add(2, 3) == 5"],
                        "testing_requirements": ["pytest test_adder.py"],
                        "requirement_ids": ["FR-1"],
                    }
                ],
            },
            {
                "phase_number": 2,
                "name": "Phase 2: Multiplication",
                "objectives": ["Implement mul()"],
                "dependencies": ["P1"],
                "modules": [
                    {
                        "module_number": 1,
                        "name": "Multiplier",
                        "description": "Implement mul(a, b)",
                        "implementation_objectives": ["Implement mul(a, b)"],
                        "affected_components": ["mul.py"],
                        "dependencies": ["P1.M1"],
                        "acceptance_criteria": ["mul(2, 3) == 6"],
                        "testing_requirements": ["pytest test_mul.py"],
                        "requirement_ids": ["FR-2"],
                    }
                ],
            },
        ],
    }


class Phase5OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_phase5.sqlite3"
        self.orig_db_path = app_module.DB_PATH
        app_module.DB_PATH = self.db_path
        app_module.init_db()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        app_module.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    def _create_ready_project(self) -> tuple[str, list[dict]]:
        proj = self.client.post(
            "/projects",
            json={"name": "Math Lib", "original_requirements": "Build a 2-phase math library."},
        ).json()
        pid = proj["id"]
        # Cannot start without approved plan
        self.assertEqual(self.client.post(f"/projects/{pid}/execution/start").status_code, 409)

        plan = self.client.post(f"/projects/{pid}/plans", json=_multi_phase_plan()).json()["plan"]
        self.client.post(f"/plans/{plan['plan_id']}/approve")
        # Cannot start without authorization
        self.assertEqual(self.client.post(f"/projects/{pid}/execution/start").status_code, 409)

        self.client.post(f"/projects/{pid}/authorize")
        self.client.post(f"/projects/{pid}/conversation", json={"conversation_id": "conv-p5"})
        mods = self.client.get(f"/projects/{pid}/modules").json()
        return pid, mods

    def _answer_next_bridge(self, builder_fn) -> dict:
        msg = self.client.get("/bridge/next?worker_id=ext-p5").json()["message"]
        self.assertIsNotNone(msg)
        payload = builder_fn(msg)
        res = self.client.post(
            "/bridge/response",
            json={
                "message_id": msg["message_id"],
                "task_id": msg["task_id"],
                "kind": msg["kind"],
                "lease_token": msg["lease_token"],
                "response": json.dumps(payload),
                "conversation_id": "conv-p5",
            },
        )
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def _get_review_id(self, request_id: str) -> str:
        with app_module.db() as con:
            row = con.execute("SELECT parsed_response_json FROM bridge_queue WHERE request_id=?", (request_id,)).fetchone()
            return json.loads(row[0])["review_id"]

    def test_full_autonomous_multi_phase_loop_with_correction_and_completion(self) -> None:
        pid, mods = self._create_ready_project()
        m1_id, m2_id = mods[0]["id"], mods[1]["id"]

        # Start autonomous execution -> automatically selects M1 & queues implementation_prompt
        start = self.client.post(f"/projects/{pid}/execution/start")
        self.assertEqual(start.status_code, 200, start.text)
        self.assertEqual(start.json()["execution"]["status"], "waiting_for_prompt")
        self.assertEqual(start.json()["execution"]["current_module_id"], m1_id)

        # Premature completion verification must fail
        premature = self.client.get(f"/projects/{pid}/completion-report").json()
        self.assertFalse(premature["verified"])
        self.assertGreater(len(premature["outstanding_conditions"]), 0)

        # 1. ChatGPT delivers M1 implementation prompt -> waiting_for_agent
        self._answer_next_bridge(
            lambda m: {
                "request_id": m["request_id"],
                "project_id": pid,
                "module_id": m1_id,
                "prompt_type": "implementation",
                "status": "ready",
                "implementation_prompt": "Implement add(a, b) in adder.py with pytest test_adder.py.",
                "context_fingerprint": m["context_fingerprint"],
                "notes": "ok",
            }
        )
        self.assertEqual(self.client.get(f"/projects/{pid}/execution").json()["execution"]["status"], "waiting_for_agent")

        # 2. Antigravity claims M1 via /execution/next -> waiting_for_submission
        task1 = self.client.get(f"/projects/{pid}/execution/next").json()["task"]
        self.assertEqual(task1["module_id"], m1_id)
        self.assertEqual(task1["mode"], "initial")

        # 3. Antigravity submits M1 -> automatically queues review_request -> waiting_for_review
        self.client.post(
            f"/modules/{m1_id}/submit",
            json={
                "summary": "Attempt 1",
                "tests_run": "1 failed",
                "exit_code": 1,
                "files_created": ["adder.py"],
                "lease_token": task1["lease_token"],
            },
        )
        self.assertEqual(self.client.get(f"/projects/{pid}/execution").json()["execution"]["status"], "waiting_for_review")

        # 4. ChatGPT returns CHANGES_NEEDED -> automatically queues correction_prompt
        self._answer_next_bridge(
            lambda m: {
                "request_id": m["request_id"],
                "project_id": pid,
                "module_id": m1_id,
                "submission_id": self.client.get(f"/modules/{m1_id}/review-status").json()["latest_submission"]["id"],
                "review_id": self._get_review_id(m["request_id"]),
                "context_fingerprint": m["context_fingerprint"],
                "decision": "CHANGES_NEEDED",
                "summary": "Fix add()",
                "criteria_results": [
                    {"criterion": "add(2, 3) == 5", "status": "failed", "evidence_references": ["exit 1"], "explanation": "wrong", "required_action": "fix"}
                ],
                "findings": ["Bug in add()"],
                "required_changes": ["Return a + b"],
                "verified_evidence": ["exit 1"],
                "unverified_claims": [],
                "risk_level": "medium",
                "notes": "fix",
            }
        )
        self.assertEqual(self.client.get(f"/projects/{pid}/execution").json()["execution"]["status"], "waiting_for_correction")

        # 5. ChatGPT delivers correction_prompt -> waiting_for_agent
        self._answer_next_bridge(
            lambda m: {
                "request_id": m["request_id"],
                "project_id": pid,
                "module_id": m1_id,
                "prompt_type": "correction",
                "status": "ready",
                "review_id": self.client.get(f"/modules/{m1_id}/review-status").json()["latest_review"]["id"],
                "correction_prompt": "Fix adder.py to return a + b and re-run pytest.",
                "required_changes": ["Return a + b"],
                "context_fingerprint": m["context_fingerprint"],
                "notes": "fix",
            }
        )

        # 6. Antigravity claims correction & resubmits -> automatically queues second review
        task1_fix = self.client.get(f"/projects/{pid}/execution/next").json()["task"]
        self.assertEqual(task1_fix["mode"], "revision")
        self.client.post(
            f"/modules/{m1_id}/submit",
            json={
                "summary": "Attempt 2: fixed",
                "tests_run": "pytest -> 1 passed",
                "exit_code": 0,
                "files_modified": ["adder.py"],
                "lease_token": task1_fix["lease_token"],
            },
        )

        # 7. ChatGPT APPROVES M1 -> M1 completes, Phase 1 completes, Phase 2 starts, M2 prompt queued!
        self._answer_next_bridge(
            lambda m: {
                "request_id": m["request_id"],
                "project_id": pid,
                "module_id": m1_id,
                "submission_id": self.client.get(f"/modules/{m1_id}/review-status").json()["latest_submission"]["id"],
                "review_id": self._get_review_id(m["request_id"]),
                "context_fingerprint": m["context_fingerprint"],
                "decision": "APPROVED",
                "summary": "M1 approved",
                "criteria_results": [
                    {"criterion": "add(2, 3) == 5", "status": "passed", "evidence_references": ["pytest -> 1 passed"], "explanation": "ok", "required_action": ""}
                ],
                "findings": [],
                "required_changes": [],
                "verified_evidence": ["pytest -> 1 passed (exit 0)"],
                "unverified_claims": [],
                "risk_level": "low",
                "notes": "LGTM",
            }
        )
        st_after_m1 = self.client.get(f"/projects/{pid}/execution").json()
        self.assertEqual(self.client.get(f"/modules/{m1_id}").json()["status"], "completed")
        self.assertEqual(st_after_m1["phases_summary"][0]["status"], "completed")
        self.assertEqual(st_after_m1["execution"]["current_module_id"], m2_id)
        self.assertEqual(st_after_m1["execution"]["status"], "waiting_for_prompt")

        # 8. Complete M2 -> project completion verification runs automatically!
        self._answer_next_bridge(
            lambda m: {
                "request_id": m["request_id"],
                "project_id": pid,
                "module_id": m2_id,
                "prompt_type": "implementation",
                "status": "ready",
                "implementation_prompt": "Implement mul(a, b) in mul.py using adder.py.",
                "context_fingerprint": m["context_fingerprint"],
                "notes": "ok",
            }
        )
        task2 = self.client.get(f"/projects/{pid}/execution/next").json()["task"]
        self.assertEqual(task2["module_id"], m2_id)
        self.client.post(
            f"/modules/{m2_id}/submit",
            json={
                "summary": "Implemented mul()",
                "tests_run": "pytest -> 2 passed",
                "exit_code": 0,
                "files_created": ["mul.py"],
                "lease_token": task2["lease_token"],
            },
        )
        self._answer_next_bridge(
            lambda m: {
                "request_id": m["request_id"],
                "project_id": pid,
                "module_id": m2_id,
                "submission_id": self.client.get(f"/modules/{m2_id}/review-status").json()["latest_submission"]["id"],
                "review_id": self._get_review_id(m["request_id"]),
                "context_fingerprint": m["context_fingerprint"],
                "decision": "APPROVED",
                "summary": "M2 approved",
                "criteria_results": [
                    {"criterion": "mul(2, 3) == 6", "status": "passed", "evidence_references": ["pytest -> 2 passed"], "explanation": "ok", "required_action": ""}
                ],
                "findings": [],
                "required_changes": [],
                "verified_evidence": ["pytest -> 2 passed (exit 0)"],
                "unverified_claims": [],
                "risk_level": "low",
                "notes": "LGTM",
            }
        )

        final_st = self.client.get(f"/projects/{pid}/execution").json()
        self.assertEqual(final_st["project"]["status"], "completed")
        self.assertEqual(final_st["execution"]["status"], "completed")
        self.assertEqual(final_st["module_counts"]["completed"], 2)
        self.assertIsNotNone(final_st["completion_report"])
        self.assertEqual(final_st["completion_report"]["correction_attempts"], 1)

    def test_pause_resume_stop_recover_and_dashboard(self) -> None:
        pid, mods = self._create_ready_project()
        self.client.post(f"/projects/{pid}/execution/start")

        # Pause preserves pending request & prevents advancement
        paused = self.client.post(f"/projects/{pid}/execution/pause", json={"reason": "Break"}).json()
        self.assertEqual(paused["execution"]["status"], "paused")
        self.assertEqual(paused["project"]["status"], "paused")

        # Resume restores waiting_for_prompt
        resumed = self.client.post(f"/projects/{pid}/execution/resume", json={"reason": "Back"}).json()
        self.assertEqual(resumed["execution"]["status"], "waiting_for_prompt")

        # Simulate backend restart & recover
        app_module.init_db()
        fresh = TestClient(app_module.app)
        rec = fresh.post(f"/projects/{pid}/execution/recover").json()
        self.assertEqual(rec["execution"]["status"], "waiting_for_prompt")

        # Stop cancels execution cleanly
        stopped = fresh.post(f"/projects/{pid}/execution/stop", json={"reason": "Done"}).json()
        self.assertEqual(stopped["execution"]["status"], "cancelled")

        dash = fresh.get("/")
        self.assertEqual(dash.status_code, 200)
        self.assertIn("Autonomous Project Execution Controller", dash.text)


if __name__ == "__main__":
    unittest.main()

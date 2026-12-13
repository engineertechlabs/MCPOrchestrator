from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import backend.app as app_module
from backend import review_engine as reng


def _phase4_plan() -> dict:
    return {
        "project_requirements": "Build a calculator module with add() and tests.",
        "functional_requirements": [
            {"id": "FR-1", "description": "Implement add(a, b)", "priority": "must"},
        ],
        "overall_acceptance_criteria": ["add(a, b) returns a + b and passes pytest"],
        "phases": [
            {
                "phase_number": 1,
                "name": "Phase 1",
                "objectives": ["Implement calculator"],
                "modules": [
                    {
                        "module_number": 1,
                        "name": "Calculator",
                        "description": "Implement add(a, b)",
                        "implementation_objectives": ["Implement add(a, b)"],
                        "affected_components": ["calc.py"],
                        "acceptance_criteria": ["add(2, 3) == 5", "Unit tests pass"],
                        "testing_requirements": ["pytest test_calc.py"],
                        "requirement_ids": ["FR-1"],
                    },
                    {
                        "module_number": 2,
                        "name": "CLI Wrapper",
                        "description": "Wrap calculator",
                        "implementation_objectives": ["Add CLI"],
                        "affected_components": ["cli.py"],
                        "dependencies": ["P1.M1"],
                        "acceptance_criteria": ["CLI prints sum"],
                        "testing_requirements": ["pytest test_cli.py"],
                        "requirement_ids": ["FR-1"],
                    },
                ],
            }
        ],
    }


class Phase4ReviewAndCorrectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_phase4.sqlite3"
        self.orig_db_path = app_module.DB_PATH
        app_module.DB_PATH = self.db_path
        app_module.init_db()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        app_module.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    def _setup_module_executing(self, max_retries: int = 3) -> tuple[str, str, str, str]:
        proj = self.client.post(
            "/projects",
            json={"name": "Calc Proj", "original_requirements": "Build calculator"},
        ).json()
        pid = proj["id"]
        plan = self.client.post(f"/projects/{pid}/plans", json=_phase4_plan()).json()["plan"]
        self.client.post(f"/plans/{plan['plan_id']}/approve")
        self.client.post(f"/projects/{pid}/authorize")
        self.client.post(f"/projects/{pid}/conversation", json={"conversation_id": "conv-p4"})
        self.client.patch(f"/projects/{pid}/retry-budget", json={"max_correction_retries": max_retries})
        mods = self.client.get(f"/projects/{pid}/modules").json()
        m1_id, m2_id = mods[0]["id"], mods[1]["id"]

        self.client.post(f"/modules/{m1_id}/transition", json={"to_state": "prompt_requested"})
        self.client.post(f"/modules/{m1_id}/transition", json={"to_state": "prompt_ready", "prompt_text": "Implement calc.py"})
        exec_res = self.client.post(f"/modules/{m1_id}/transition", json={"to_state": "executing", "owner_id": "ag-1"}).json()
        return pid, m1_id, m2_id, exec_res["lease_token"]

    def test_evidence_quality_does_not_trust_bare_textual_claim(self) -> None:
        eq = reng.assess_submission_evidence_quality(
            summary="Implemented everything",
            tests_run="all tests passed",
            exit_code=None,
            changed_files=[],
        )
        self.assertFalse(eq["test_execution_evidence"]["present"])
        self.assertFalse(eq["source_code_evidence"]["present"])
        self.assertGreaterEqual(len(eq["unverified_claims"]), 2)

    def test_approval_gate_rejects_failed_or_unverified_mandatory_criteria(self) -> None:
        pid, m1_id, _, lease = self._setup_module_executing()
        sub = self.client.post(
            f"/modules/{m1_id}/submit",
            json={
                "summary": "Implemented add()",
                "tests_run": "pytest -> 2 passed",
                "exit_code": 0,
                "files_created": ["calc.py"],
                "lease_token": lease,
            },
        ).json()["submission"]

        req = self.client.post(f"/modules/{m1_id}/request-review").json()
        msg = self.client.get("/bridge/next?worker_id=ext").json()["message"]

        # Attempt APPROVED with one criterion marked not_verified -> rejected (422)
        bad_approve = {
            "request_id": req["request"]["request_id"],
            "project_id": pid,
            "module_id": m1_id,
            "submission_id": sub["id"],
            "review_id": req["review_id"],
            "context_fingerprint": req["context_fingerprint"],
            "decision": "APPROVED",
            "summary": "Looks ok",
            "criteria_results": [
                {"criterion": "add(2, 3) == 5", "status": "passed", "evidence_references": ["calc.py"], "explanation": "ok", "required_action": ""},
                {"criterion": "Unit tests pass", "status": "not_verified", "evidence_references": [], "explanation": "missing", "required_action": "run pytest"},
            ],
            "findings": [],
            "required_changes": [],
            "verified_evidence": ["calc.py"],
            "unverified_claims": ["Unit tests"],
            "risk_level": "medium",
            "notes": "",
        }
        r_bad = self.client.post(
            "/bridge/response",
            json={
                "message_id": msg["message_id"],
                "task_id": msg["task_id"],
                "kind": msg["kind"],
                "lease_token": msg["lease_token"],
                "response": json.dumps(bad_approve),
            },
        )
        self.assertEqual(r_bad.status_code, 422)
        self.assertEqual(r_bad.json()["status"], "requeued")

        # Now submit valid APPROVED with all mandatory criteria passed -> accepted & approved
        msg2 = self.client.get("/bridge/next?worker_id=ext").json()["message"]
        good_approve = {
            **bad_approve,
            "criteria_results": [
                {"criterion": "add(2, 3) == 5", "status": "passed", "evidence_references": ["calc.py"], "explanation": "ok", "required_action": ""},
                {"criterion": "Unit tests pass", "status": "passed", "evidence_references": ["pytest -> 2 passed"], "explanation": "exit 0", "required_action": ""},
            ],
            "unverified_claims": [],
            "risk_level": "low",
        }
        r_ok = self.client.post(
            "/bridge/response",
            json={
                "message_id": msg2["message_id"],
                "task_id": msg2["task_id"],
                "kind": msg2["kind"],
                "lease_token": msg2["lease_token"],
                "response": json.dumps(good_approve),
                "conversation_id": "conv-p4",
            },
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertEqual(self.client.get(f"/modules/{m1_id}").json()["status"], "approved")

        # Complete via /reviews/{id}/process
        proc = self.client.post(f"/reviews/{req['review_id']}/process", json={"auto_complete_on_approval": True})
        self.assertEqual(proc.status_code, 200)
        self.assertEqual(proc.json()["module"]["status"], "completed")

    def test_changes_needed_correction_resubmission_and_re_review_cycle(self) -> None:
        pid, m1_id, _, lease1 = self._setup_module_executing(max_retries=2)
        sub1 = self.client.post(
            f"/modules/{m1_id}/submit",
            json={"summary": "Attempt 1", "tests_run": "1 failed", "exit_code": 1, "files_created": ["calc.py"], "lease_token": lease1},
        ).json()["submission"]

        rev_req1 = self.client.post(f"/modules/{m1_id}/request-review").json()
        msg_rev1 = self.client.get("/bridge/next?worker_id=ext").json()["message"]

        changes_payload = {
            "request_id": rev_req1["request"]["request_id"],
            "project_id": pid,
            "module_id": m1_id,
            "submission_id": sub1["id"],
            "review_id": rev_req1["review_id"],
            "context_fingerprint": rev_req1["context_fingerprint"],
            "decision": "CHANGES_NEEDED",
            "summary": "add() subtracts instead of adding",
            "criteria_results": [
                {"criterion": "add(2, 3) == 5", "status": "failed", "evidence_references": ["1 failed"], "explanation": "returned -1", "required_action": "fix operator"},
                {"criterion": "Unit tests pass", "status": "failed", "evidence_references": ["exit 1"], "explanation": "failed", "required_action": "fix"},
            ],
            "findings": ["Wrong operator in add()"],
            "required_changes": ["Use + instead of -"],
            "verified_evidence": ["pytest exit 1"],
            "unverified_claims": [],
            "risk_level": "high",
            "notes": "Fix calc.py",
        }
        r1 = self.client.post(
            "/bridge/response",
            json={
                "message_id": msg_rev1["message_id"],
                "task_id": msg_rev1["task_id"],
                "kind": msg_rev1["kind"],
                "lease_token": msg_rev1["lease_token"],
                "response": json.dumps(changes_payload),
            },
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        # CHANGES_NEEDED automatically queued a correction_prompt!
        self.assertEqual(self.client.get(f"/modules/{m1_id}").json()["status"], "changes_needed")
        pending_corr = self.client.get(f"/projects/{pid}/pending-corrections").json()["pending_corrections"]
        self.assertEqual(len(pending_corr), 1)

        # Deliver ChatGPT's correction prompt
        msg_corr = self.client.get("/bridge/next?worker_id=ext").json()["message"]
        self.assertEqual(msg_corr["kind"], "correction_prompt")
        corr_resp = {
            "request_id": msg_corr["request_id"],
            "project_id": pid,
            "module_id": m1_id,
            "prompt_type": "correction",
            "status": "ready",
            "review_id": rev_req1["review_id"],
            "correction_prompt": "Fix add() in calc.py to use + instead of - and re-run pytest.",
            "required_changes": ["Use + instead of -"],
            "context_fingerprint": msg_corr["context_fingerprint"],
            "notes": "Targeted fix",
        }
        self.assertEqual(
            self.client.post(
                "/bridge/response",
                json={
                    "message_id": msg_corr["message_id"],
                    "task_id": msg_corr["task_id"],
                    "kind": msg_corr["kind"],
                    "lease_token": msg_corr["lease_token"],
                    "response": json.dumps(corr_resp),
                },
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get(f"/modules/{m1_id}").json()["status"], "fix_prompt_ready")

        # Antigravity transitions to revising and resubmits
        rev_exec = self.client.post(f"/modules/{m1_id}/transition", json={"to_state": "revising", "owner_id": "ag-1"}).json()
        sub2 = self.client.post(
            f"/modules/{m1_id}/submit",
            json={
                "summary": "Attempt 2: fixed + operator",
                "tests_run": "pytest -> 2 passed",
                "exit_code": 0,
                "files_modified": ["calc.py"],
                "lease_token": rev_exec["lease_token"],
            },
        ).json()["submission"]

        # Fresh independent review approves Attempt 2
        rev_req2 = self.client.post(f"/modules/{m1_id}/request-review").json()
        msg_rev2 = self.client.get("/bridge/next?worker_id=ext").json()["message"]
        approve2 = {
            "request_id": rev_req2["request"]["request_id"],
            "project_id": pid,
            "module_id": m1_id,
            "submission_id": sub2["id"],
            "review_id": rev_req2["review_id"],
            "context_fingerprint": rev_req2["context_fingerprint"],
            "decision": "APPROVED",
            "summary": "All criteria passed",
            "criteria_results": [
                {"criterion": "add(2, 3) == 5", "status": "passed", "evidence_references": ["calc.py"], "explanation": "ok", "required_action": ""},
                {"criterion": "Unit tests pass", "status": "passed", "evidence_references": ["pytest -> 2 passed"], "explanation": "exit 0", "required_action": ""},
            ],
            "findings": [],
            "required_changes": [],
            "verified_evidence": ["pytest -> 2 passed (exit 0)"],
            "unverified_claims": [],
            "risk_level": "low",
            "notes": "Approved",
        }
        self.assertEqual(
            self.client.post(
                "/bridge/response",
                json={
                    "message_id": msg_rev2["message_id"],
                    "task_id": msg_rev2["task_id"],
                    "kind": msg_rev2["kind"],
                    "lease_token": msg_rev2["lease_token"],
                    "response": json.dumps(approve2),
                },
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get(f"/modules/{m1_id}").json()["status"], "approved")

        # Verify immutable history: 2 attempts, 2 submissions, 2 reviews, 1 correction prompt
        hist = self.client.get(f"/modules/{m1_id}/attempt-history").json()
        self.assertEqual(len(hist["attempts"]), 2)
        self.assertEqual(len(hist["submissions"]), 2)
        self.assertEqual(len(hist["reviews"]), 2)
        self.assertEqual(len(hist["prompts"]), 1)

    def test_blocked_decision_and_retry_budget_exhaustion(self) -> None:
        # max_correction_retries=0 means first CHANGES_NEEDED exhausts retry budget -> blocked
        pid, m1_id, m2_id, lease = self._setup_module_executing(max_retries=0)
        sub = self.client.post(
            f"/modules/{m1_id}/submit",
            json={"summary": "Attempt 1", "exit_code": 1, "lease_token": lease},
        ).json()["submission"]

        rev_req = self.client.post(f"/modules/{m1_id}/request-review").json()
        msg = self.client.get("/bridge/next?worker_id=ext").json()["message"]
        changes_payload = {
            "request_id": rev_req["request"]["request_id"],
            "project_id": pid,
            "module_id": m1_id,
            "submission_id": sub["id"],
            "review_id": rev_req["review_id"],
            "context_fingerprint": rev_req["context_fingerprint"],
            "decision": "CHANGES_NEEDED",
            "summary": "Still broken",
            "criteria_results": [],
            "findings": ["Broken"],
            "required_changes": ["Fix"],
            "verified_evidence": [],
            "unverified_claims": [],
            "risk_level": "high",
            "notes": "",
        }
        self.client.post(
            "/bridge/response",
            json={
                "message_id": msg["message_id"],
                "task_id": msg["task_id"],
                "kind": msg["kind"],
                "lease_token": msg["lease_token"],
                "response": json.dumps(changes_payload),
            },
        )
        self.assertEqual(self.client.get(f"/modules/{m1_id}").json()["status"], "blocked")
        blocked = self.client.get(f"/projects/{pid}/blocked-modules").json()["blocked_modules"]
        self.assertEqual(len(blocked), 1)
        self.assertIn("Retry budget exhausted", blocked[0]["blocked_reason"])
        # Dependent M2 cannot proceed
        self.assertIsNone(self.client.get(f"/projects/{pid}/next-module").json()["module"])

    def test_restart_recovery_with_pending_review_and_dashboard_html(self) -> None:
        pid, m1_id, _, lease = self._setup_module_executing()
        self.client.post(f"/modules/{m1_id}/submit", json={"summary": "Sub", "exit_code": 0, "lease_token": lease})
        rev_req = self.client.post(f"/modules/{m1_id}/request-review").json()

        # Simulate backend restart
        app_module.init_db()
        fresh = TestClient(app_module.app)
        st = fresh.get(f"/bridge/requests/{rev_req['request']['request_id']}").json()
        self.assertEqual(st["status"], "pending")

        dash = fresh.get("/")
        self.assertEqual(dash.status_code, 200)
        self.assertIn("Independent Review &amp; Correction Monitor", dash.text)


if __name__ == "__main__":
    unittest.main()

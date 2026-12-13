from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import backend.app as app_module
from backend import hardening as hard
from backend import orchestrator as orch


def _sample_plan() -> dict:
    return {
        "project_requirements": "Build a reliable 2-module service.",
        "functional_requirements": [
            {"id": "FR-1", "description": "Core module", "priority": "must"},
            {"id": "FR-2", "description": "API module", "priority": "must"},
        ],
        "overall_acceptance_criteria": ["Both modules pass unit tests"],
        "phases": [
            {
                "phase_number": 1,
                "name": "Phase 1",
                "objectives": ["Implement core and API"],
                "modules": [
                    {
                        "module_number": 1,
                        "name": "Core",
                        "implementation_objectives": ["Implement core.py"],
                        "affected_components": ["core.py"],
                        "acceptance_criteria": ["core() returns ok"],
                        "testing_requirements": ["pytest test_core.py"],
                        "requirement_ids": ["FR-1"],
                    },
                    {
                        "module_number": 2,
                        "name": "API",
                        "implementation_objectives": ["Implement api.py"],
                        "affected_components": ["api.py"],
                        "dependencies": ["P1.M1"],
                        "acceptance_criteria": ["api() returns ok"],
                        "testing_requirements": ["pytest test_api.py"],
                        "requirement_ids": ["FR-2"],
                    },
                ],
            }
        ],
    }


class Phase6ReliabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_phase6.sqlite3"
        self.orig_db_path = app_module.DB_PATH
        app_module.DB_PATH = self.db_path
        app_module.init_db()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        app_module.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    def _setup_ready_project(self, name: str = "Rel Proj") -> tuple[str, list[dict]]:
        pid = self.client.post("/projects", json={"name": name, "original_requirements": "Reliable service"}).json()["id"]
        plan = self.client.post(f"/projects/{pid}/plans", json=_sample_plan()).json()["plan"]
        self.client.post(f"/plans/{plan['plan_id']}/approve")
        self.client.post(f"/projects/{pid}/authorize")
        self.client.post(f"/projects/{pid}/conversation", json={"conversation_id": "conv-p6"})
        mods = self.client.get(f"/projects/{pid}/modules").json()
        return pid, mods

    def test_1_and_2_artifact_integrity_security_and_tamper_detection(self) -> None:
        pid, mods = self._setup_ready_project()
        m1_id = mods[0]["id"]
        self.client.post(f"/projects/{pid}/execution/start")

        msg = self.client.get("/bridge/next").json()["message"]
        self.client.post(
            "/bridge/response",
            json={
                "message_id": msg["message_id"],
                "task_id": msg["task_id"],
                "kind": msg["kind"],
                "lease_token": msg["lease_token"],
                "response": json.dumps({
                    "request_id": msg["request_id"],
                    "project_id": pid,
                    "module_id": m1_id,
                    "prompt_type": "implementation",
                    "status": "ready",
                    "implementation_prompt": "Implement core.py and test_core.py.",
                    "context_fingerprint": msg["context_fingerprint"],
                    "notes": "ok",
                }),
            },
        )
        task = self.client.get(f"/projects/{pid}/execution/next").json()["task"]

        # Reject path traversal and unsafe file extensions
        bad_path = self.client.post(
            f"/modules/{m1_id}/submit",
            json={"summary": "bad", "artifacts": [{"filename": "../etc/passwd", "content": "x"}], "lease_token": task["lease_token"]},
        )
        self.assertEqual(bad_path.status_code, 422)

        bad_ext = self.client.post(
            f"/modules/{m1_id}/submit",
            json={"summary": "bad", "artifacts": [{"filename": "malware.exe", "content": "x"}], "lease_token": task["lease_token"]},
        )
        self.assertEqual(bad_ext.status_code, 422)

        # Reject conflicting duplicate artifacts (same filename, different content)
        conflict_art = self.client.post(
            f"/modules/{m1_id}/submit",
            json={
                "summary": "conflict",
                "artifacts": ["core.py:\ndef a(): return 1", "core.py:\ndef a(): return 2"],
                "lease_token": task["lease_token"],
            },
        )
        self.assertEqual(conflict_art.status_code, 422)

        # Valid submission stores immutable artifacts with SHA-256 + snapshot hash
        sub = self.client.post(
            f"/modules/{m1_id}/submit",
            json={
                "summary": "Implemented core.py",
                "tests_run": "1 passed",
                "exit_code": 0,
                "artifacts": ["core.py:\ndef core(): return 'ok'\n", "test_core.py:\ndef test_c(): assert True\n"],
                "lease_token": task["lease_token"],
            },
        ).json()["submission"]

        integrity = self.client.get(f"/submissions/{sub['id']}/integrity").json()
        self.assertTrue(integrity["valid"])
        self.assertEqual(integrity["artifacts_count"], 2)

        # Tamper with artifact content directly in DB -> integrity check fails & approval is rejected!
        with app_module.db(write=True) as con:
            con.execute("UPDATE submission_artifacts SET content_text='TAMPERED' WHERE submission_id=?", (sub["id"],))
        tampered = self.client.get(f"/submissions/{sub['id']}/integrity").json()
        self.assertFalse(tampered["valid"])
        self.assertTrue(any("integrity mismatch" in e for e in tampered["errors"]))

        rev_msg = self.client.get("/bridge/next").json()["message"]
        with app_module.db() as con:
            rev_id = json.loads(con.execute("SELECT parsed_response_json FROM bridge_queue WHERE request_id=?", (rev_msg["request_id"],)).fetchone()[0])["review_id"]
        tamper_appr = self.client.post(
            "/bridge/response",
            json={
                "message_id": rev_msg["message_id"],
                "task_id": rev_msg["task_id"],
                "kind": rev_msg["kind"],
                "lease_token": rev_msg["lease_token"],
                "response": json.dumps({
                    "request_id": rev_msg["request_id"],
                    "project_id": pid,
                    "module_id": m1_id,
                    "submission_id": sub["id"],
                    "review_id": rev_id,
                    "context_fingerprint": rev_msg["context_fingerprint"],
                    "decision": "APPROVED",
                    "summary": "ok",
                    "criteria_results": [{"criterion": "core() returns ok", "status": "passed", "evidence_references": ["core.py"], "explanation": "ok", "required_action": ""}],
                    "findings": [],
                    "required_changes": [],
                    "verified_evidence": ["core.py"],
                    "unverified_claims": [],
                    "risk_level": "low",
                    "notes": "ok",
                }),
            },
        )
        self.assertEqual(tamper_appr.status_code, 409)

    def test_3_4_5_6_idempotency_duplicate_events_and_concurrent_claims(self) -> None:
        pid, mods = self._setup_ready_project("Idem Proj")
        m1_id = mods[0]["id"]
        self.client.post(f"/projects/{pid}/execution/start")

        # Duplicate orchestration event_uid is ignored safely
        with app_module.db(write=True) as con:
            ex = orch._get_exec_row(con, pid)
            e1 = orch._record_orch_event(con, project_id=pid, execution_id=ex["id"], event_type="test_ev", event_uid="unique-ev-1")
            e2 = orch._record_orch_event(con, project_id=pid, execution_id=ex["id"], event_type="test_ev", event_uid="unique-ev-1")
            self.assertIsNotNone(e1)
            self.assertIsNone(e2)

        # Deliver prompt -> claim once -> second concurrent claim is rejected (409)
        msg = self.client.get("/bridge/next").json()["message"]
        self.client.post(
            "/bridge/response",
            json={
                "message_id": msg["message_id"],
                "task_id": msg["task_id"],
                "kind": msg["kind"],
                "lease_token": msg["lease_token"],
                "response": json.dumps({
                    "request_id": msg["request_id"],
                    "project_id": pid,
                    "module_id": m1_id,
                    "prompt_type": "implementation",
                    "status": "ready",
                    "implementation_prompt": "Implement core.py and test_core.py with unit tests.",
                    "context_fingerprint": msg["context_fingerprint"],
                    "notes": "ok",
                }),
            },
        )
        c1 = self.client.get(f"/projects/{pid}/execution/next?owner_id=worker-1")
        self.assertEqual(c1.status_code, 200)
        c2 = self.client.get(f"/projects/{pid}/execution/next?owner_id=worker-2")
        self.assertEqual(c2.status_code, 409)

        # Duplicate submission with same idempotency_key does not create duplicate review
        lease = c1.json()["task"]["lease_token"]
        s1 = self.client.post(f"/modules/{m1_id}/submit", json={"summary": "Done", "exit_code": 0, "idempotency_key": "k1", "lease_token": lease})
        s2 = self.client.post(f"/modules/{m1_id}/submit", json={"summary": "Done", "exit_code": 0, "idempotency_key": "k1", "lease_token": lease})
        self.assertFalse(s1.json()["duplicate"])
        self.assertTrue(s2.json()["duplicate"])
        with app_module.db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM bridge_queue WHERE module_id=? AND kind='review_request'", (m1_id,)).fetchone()[0], 1)

    def test_7_8_9_11_recovery_expired_leases_and_retry_budget_isolation(self) -> None:
        pid, _ = self._setup_ready_project("Recovery Proj")
        self.client.post(f"/projects/{pid}/execution/start")

        # Lease bridge request and simulate expiry + restart recovery
        with mock.patch.object(app_module, "now", return_value=1000.0):
            m1 = self.client.get("/bridge/next").json()["message"]
            self.assertIsNotNone(m1)

        # Recover increments infra_retry_count without consuming module correction retries
        rec1 = self.client.post(f"/projects/{pid}/execution/recover")
        self.assertEqual(rec1.status_code, 200)
        self.assertEqual(rec1.json()["execution"]["infra_retry_count"], 1)
        self.assertEqual(rec1.json()["execution"]["recovery_attempts"], 1)

        # Exhaust infra retry budget (default 3) -> 409 FAILED
        self.client.post(f"/projects/{pid}/execution/recover")
        self.client.post(f"/projects/{pid}/execution/recover")
        rec_exhaust = self.client.post(f"/projects/{pid}/execution/recover")
        self.assertEqual(rec_exhaust.status_code, 409)
        self.assertEqual(self.client.get(f"/projects/{pid}/execution").json()["execution"]["status"], "failed")

    def test_10_12_13_invariants_diagnostics_backup_and_auth(self) -> None:
        pid, mods = self._setup_ready_project("Invariant Proj")
        m1_id = mods[0]["id"]

        # Healthy initially
        inv_ok = self.client.get(f"/projects/{pid}/invariants").json()
        self.assertTrue(inv_ok["healthy"])

        # Inject historical invariant violation (completed without approved review) -> detected without silent repair
        with app_module.db(write=True) as con:
            con.execute("UPDATE modules SET status='completed' WHERE id=?", (m1_id,))
        inv_bad = self.client.get(f"/projects/{pid}/invariants").json()
        self.assertFalse(inv_bad["healthy"])
        self.assertEqual(inv_bad["violations"][0]["code"], "COMPLETED_WITHOUT_APPROVAL")

        # Operational diagnostics & health schema_version
        health = self.client.get("/health").json()
        self.assertTrue(health["ok"])
        self.assertGreaterEqual(health["schema_version"], 6)
        diag = self.client.get("/diagnostics").json()
        self.assertGreaterEqual(diag["schema_version"], 6)

        # Online backup
        bkp = self.client.post("/admin/backup").json()
        self.assertTrue(bkp["ok"])
        self.assertTrue(Path(bkp["backup_path"]).exists())

        # Auth boundary on Phase 6 endpoints
        with mock.patch.object(app_module, "API_TOKEN", "p6-secret"):
            self.assertEqual(self.client.get("/diagnostics").status_code, 401)
            self.assertEqual(self.client.post("/admin/backup").status_code, 401)
            self.assertEqual(self.client.get("/diagnostics", headers={"X-MCPOrch-Token": "p6-secret"}).status_code, 200)


if __name__ == "__main__":
    unittest.main()

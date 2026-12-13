from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import backend.app as app_module


def _valid_plan_payload() -> dict:
    return {
        "project_requirements": "Build an API gateway with auth and rate limiting.",
        "functional_requirements": [
            {"id": "FR-1", "description": "JWT Authentication", "priority": "must"},
            {"id": "FR-2", "description": "Rate Limiting", "priority": "must"},
        ],
        "non_functional_requirements": [
            {"id": "NFR-1", "description": "Sub-50ms latency", "priority": "should", "mandatory": False},
        ],
        "technical_constraints": ["Python 3.11+", "FastAPI"],
        "architecture_decisions": ["Use SQLite for local state"],
        "assumptions": ["Single-node deployment"],
        "out_of_scope_requirements": ["GraphQL federation"],
        "overall_acceptance_criteria": ["All modules pass unit tests", "Zero critical defects"],
        "phases": [
            {
                "phase_number": 1,
                "name": "Core Auth",
                "description": "Authentication foundation",
                "objectives": ["Implement JWT token verification"],
                "scope": "Auth middleware",
                "dependencies": [],
                "expected_outcomes": ["Protected routes"],
                "acceptance_criteria": ["Auth tests pass"],
                "estimated_complexity": "medium",
                "modules": [
                    {
                        "module_number": 1,
                        "name": "JWT Verifier",
                        "description": "Verify and decode JWT tokens",
                        "implementation_objectives": ["Implement token verification"],
                        "technical_specifications": ["HS256/RS256 support"],
                        "technical_requirements": ["PyJWT"],
                        "affected_components": ["backend/auth.py"],
                        "prerequisites": [],
                        "dependencies": [],
                        "acceptance_criteria": ["Valid tokens accepted, invalid rejected"],
                        "testing_requirements": ["pytest tests/test_auth.py"],
                        "expected_deliverables": ["backend/auth.py"],
                        "completion_conditions": ["100% pass"],
                        "requirement_ids": ["FR-1"],
                    }
                ],
            },
            {
                "phase_number": 2,
                "name": "Traffic Control",
                "description": "Rate limiting layer",
                "objectives": ["Enforce per-IP rate limits"],
                "scope": "Rate limiter",
                "dependencies": ["P1"],
                "expected_outcomes": ["429 on abuse"],
                "acceptance_criteria": ["Rate limit tests pass"],
                "estimated_complexity": "medium",
                "modules": [
                    {
                        "module_number": 1,
                        "name": "Token Bucket Limiter",
                        "description": "Per-client token bucket",
                        "implementation_objectives": ["Implement token bucket middleware"],
                        "technical_specifications": ["Sliding window / token bucket"],
                        "technical_requirements": ["In-memory or Redis"],
                        "affected_components": ["backend/ratelimit.py"],
                        "prerequisites": ["Auth middleware"],
                        "dependencies": ["P1.M1"],
                        "acceptance_criteria": ["Requests above limit return 429"],
                        "testing_requirements": ["pytest tests/test_ratelimit.py"],
                        "expected_deliverables": ["backend/ratelimit.py"],
                        "completion_conditions": ["All tests pass"],
                        "requirement_ids": ["FR-2"],
                    }
                ],
            },
        ],
    }


class PlanningEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_planning.sqlite3"
        self.orig_db_path = app_module.DB_PATH
        app_module.DB_PATH = self.db_path
        app_module.init_db()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        app_module.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    def _create_project(self, name: str = "Gateway Project") -> dict:
        res = self.client.post(
            "/projects",
            json={
                "name": name,
                "description": "API Gateway",
                "original_requirements": "Build an API gateway with auth and rate limiting.",
            },
        )
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def test_plan_creation_idempotency_persistence_and_explicit_approval(self) -> None:
        proj = self._create_project()
        pid = proj["id"]

        payload = _valid_plan_payload()
        payload["idempotency_key"] = "plan-v1"
        created = self.client.post(f"/projects/{pid}/plans", json=payload)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertFalse(created.json()["duplicate"])
        plan = created.json()["plan"]
        plan_id = plan["plan_id"]
        self.assertEqual(plan["version"], 1)
        self.assertEqual(plan["status"], "draft")
        self.assertEqual(plan["total_phases"], 2)
        self.assertEqual(plan["total_modules"], 2)

        # Duplicate idempotency_key returns existing plan safely
        dup = self.client.post(f"/projects/{pid}/plans", json=payload)
        self.assertEqual(dup.status_code, 200)
        self.assertTrue(dup.json()["duplicate"])
        self.assertEqual(dup.json()["plan"]["plan_id"], plan_id)

        # Generating a plan must NOT automatically authorize execution
        proj_after_plan = self.client.get(f"/projects/{pid}").json()
        self.assertEqual(proj_after_plan["status"], "planning")
        self.assertEqual(proj_after_plan["total_phases"], 0)

        # Phase & module breakdown endpoints
        phases_resp = self.client.get(f"/plans/{plan_id}/phases").json()
        self.assertEqual(len(phases_resp["phases"]), 2)
        mods_resp = self.client.get(f"/plans/{plan_id}/modules").json()
        self.assertEqual(len(mods_resp["modules"]), 2)

        # Dependency graph & topological order
        dep_graph = self.client.get(f"/plans/{plan_id}/dependencies").json()["dependency_graph"]
        self.assertEqual(dep_graph["phases"]["topological_order"], ["P1", "P2"])
        self.assertEqual(dep_graph["modules"]["topological_order"], ["P1.M1", "P2.M1"])
        self.assertEqual(dep_graph["modules"]["execution_ready"], ["P1.M1"])

        # Validate & approve
        val = self.client.post(f"/plans/{plan_id}/validate").json()
        self.assertTrue(val["valid"])
        self.assertEqual(val["status"], "ready_for_approval")
        # NFR-1 is optional & uncovered, so a warning is recorded
        self.assertTrue(any("NFR-1" in w for w in val["warnings"]))

        appr = self.client.post(f"/plans/{plan_id}/approve", json={"approved_by": "karthik"})
        self.assertEqual(appr.status_code, 200)
        self.assertFalse(appr.json()["duplicate"])
        self.assertEqual(appr.json()["plan"]["status"], "approved")

        # Idempotent approval replay
        appr_dup = self.client.post(f"/plans/{plan_id}/approve", json={"approved_by": "karthik"})
        self.assertEqual(appr_dup.status_code, 200)
        self.assertTrue(appr_dup.json()["duplicate"])

        # Project is now ready and phases/modules are materialized
        proj_ready = self.client.get(f"/projects/{pid}").json()
        self.assertEqual(proj_ready["status"], "ready")
        self.assertEqual(proj_ready["total_phases"], 2)
        self.assertEqual(proj_ready["total_modules"], 2)

        # Simulated restart preserves plan and materialized entities
        app_module.init_db()
        fresh = TestClient(app_module.app)
        self.assertEqual(fresh.get(f"/plans/{plan_id}").json()["status"], "approved")

    def test_circular_and_cross_project_dependencies_detected(self) -> None:
        proj1 = self._create_project("Proj 1")
        proj2 = self._create_project("Proj 2")

        # Approve proj2 so it has a real module in DB
        p2_plan = self.client.post(f"/projects/{proj2['id']}/plans", json=_valid_plan_payload()).json()["plan"]
        self.client.post(f"/plans/{p2_plan['plan_id']}/approve")
        proj2_mod_id = self.client.get(f"/projects/{proj2['id']}/modules").json()[0]["id"]

        bad_payload = _valid_plan_payload()
        # Introduce module cycle P1.M1 <-> P2.M1 AND cross-project dependency
        bad_payload["phases"][0]["modules"][0]["dependencies"] = ["P2.M1", proj2_mod_id]
        # Introduce phase cycle P1 <-> P2
        bad_payload["phases"][0]["dependencies"] = ["P2"]

        plan = self.client.post(f"/projects/{proj1['id']}/plans", json=bad_payload).json()["plan"]
        val = self.client.post(f"/plans/{plan['plan_id']}/validate").json()
        self.assertFalse(val["valid"])
        err_text = " | ".join(val["errors"])
        self.assertIn("Circular phase dependency", err_text)
        self.assertIn("Circular module dependency", err_text)
        self.assertIn("cross-project dependency", err_text)

        # Invalid plan cannot be approved
        bad_appr = self.client.post(f"/plans/{plan['plan_id']}/approve")
        self.assertEqual(bad_appr.status_code, 409)

    def test_validation_catches_missing_criteria_uncovered_reqs_and_contradictions(self) -> None:
        proj = self._create_project("Validation Test")
        payload = _valid_plan_payload()
        payload["overall_acceptance_criteria"] = []
        payload["phases"][0]["modules"][0]["acceptance_criteria"] = []
        payload["phases"][0]["modules"][0]["testing_requirements"] = []
        # Unlink FR-2 so mandatory requirement is uncovered
        payload["phases"][1]["modules"][0]["requirement_ids"] = []
        # Reference out-of-scope item
        payload["phases"][1]["modules"][0]["description"] = "Add GraphQL federation support"

        plan = self.client.post(f"/projects/{proj['id']}/plans", json=payload).json()["plan"]
        val = self.client.post(f"/plans/{plan['plan_id']}/validate").json()
        self.assertFalse(val["valid"])
        err_text = " | ".join(val["errors"])
        self.assertIn("overall_acceptance_criteria", err_text)
        self.assertIn("acceptance_criteria", err_text)
        self.assertIn("testing_requirements", err_text)
        self.assertIn("FR-2", err_text)
        self.assertIn("out-of-scope", err_text)

        cov = self.client.get(f"/plans/{plan['plan_id']}/requirements").json()
        self.assertEqual(cov["summary"]["uncovered"], 2)  # FR-2 + NFR-1
        self.assertEqual(cov["summary"]["unlinked_modules_count"], 1)  # P2.M1

    def test_plan_versioning_preservation_rejection_and_executing_module_protection(self) -> None:
        proj = self._create_project("Versioning Test")
        pid = proj["id"]

        # Create & reject v1
        v1 = self.client.post(f"/projects/{pid}/plans", json=_valid_plan_payload()).json()["plan"]
        rej = self.client.post(f"/plans/{v1['plan_id']}/reject", json={"reason": "Needs more detail"})
        self.assertEqual(rej.status_code, 200)
        self.assertEqual(rej.json()["status"], "rejected")

        # Update rejected draft and approve v1
        upd_v1 = self.client.patch(
            f"/plans/{v1['plan_id']}",
            json={"assumptions": ["Updated assumption"]},
        )
        self.assertEqual(upd_v1.status_code, 200)
        self.assertEqual(upd_v1.json()["status"], "draft")
        self.assertEqual(self.client.post(f"/plans/{v1['plan_id']}/approve").status_code, 200)

        # Cannot silently overwrite approved v1
        overwrite = self.client.patch(
            f"/plans/{v1['plan_id']}",
            json={"assumptions": ["Silent overwrite"]},
        )
        self.assertEqual(overwrite.status_code, 409)

        # Start executing P1.M1 so we verify v2 approval does NOT overwrite executing module spec
        m1 = self.client.get(f"/projects/{pid}/next-module").json()["module"]
        self.client.post(f"/modules/{m1['id']}/transition", json={"to_state": "prompt_requested"})
        self.client.post(f"/modules/{m1['id']}/transition", json={"to_state": "prompt_ready", "prompt_text": "Go"})
        self.client.post(f"/modules/{m1['id']}/transition", json={"to_state": "executing", "owner_id": "ag-1"})

        # Create revised v2 changing P1.M1 name and P2.M1 description
        revised_phases = _valid_plan_payload()["phases"]
        revised_phases[0]["modules"][0]["name"] = "Renamed Executing Module"
        revised_phases[1]["modules"][0]["description"] = "Updated P2.M1 spec"
        v2 = self.client.post(f"/plans/{v1['plan_id']}/revise", json={"phases": revised_phases}).json()
        self.assertEqual(v2["version"], 2)
        self.assertEqual(v2["status"], "draft")

        # Approve v2 -> v1 becomes superseded, v2 becomes approved
        appr_v2 = self.client.post(f"/plans/{v2['plan_id']}/approve")
        self.assertEqual(appr_v2.status_code, 200)
        self.assertEqual(self.client.get(f"/plans/{v1['plan_id']}").json()["status"], "superseded")
        self.assertEqual(self.client.get(f"/plans/{v2['plan_id']}").json()["status"], "approved")

        # Executing P1.M1 kept its original name; planned P2.M1 was updated
        mods = self.client.get(f"/projects/{pid}/modules").json()
        self.assertEqual(mods[0]["name"], "JWT Verifier")
        self.assertEqual(mods[1]["description"], "Updated P2.M1 spec")

        # Version list & planning history
        versions = self.client.get(f"/projects/{pid}/plans").json()
        self.assertEqual([v["version"] for v in versions], [1, 2])
        hist = self.client.get(f"/projects/{pid}/planning-history").json()
        self.assertGreaterEqual(len(hist["events"]), 4)

    def test_planning_api_authentication(self) -> None:
        proj = self._create_project("Auth Test")
        with mock.patch.object(app_module, "API_TOKEN", "plan-secret-token"):
            self.assertEqual(self.client.get(f"/projects/{proj['id']}/plans").status_code, 401)
            self.assertEqual(
                self.client.get(
                    f"/projects/{proj['id']}/plans",
                    headers={"X-MCPOrch-Token": "plan-secret-token"},
                ).status_code,
                200,
            )


if __name__ == "__main__":
    unittest.main()

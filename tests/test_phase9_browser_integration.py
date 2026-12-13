from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import backend.app as app_module


def _plan(name: str) -> dict:
    return {
        "project_requirements": f"Build {name}",
        "functional_requirements": [{"id": "FR-1", "description": f"{name} mod", "priority": "must"}],
        "overall_acceptance_criteria": ["tests pass"],
        "phases": [
            {
                "phase_number": 1,
                "name": "Phase 1",
                "objectives": [f"Implement {name}"],
                "modules": [
                    {
                        "module_number": 1,
                        "name": f"{name} Mod",
                        "implementation_objectives": [f"Implement {name} mod"],
                        "affected_components": ["mod.py"],
                        "acceptance_criteria": ["mod passes"],
                        "testing_requirements": ["pytest"],
                        "requirement_ids": ["FR-1"],
                    }
                ],
            }
        ],
    }


class Phase9BrowserIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_phase9.sqlite3"
        self.orig_db_path = app_module.DB_PATH
        app_module.DB_PATH = self.db_path
        app_module.init_db()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        app_module.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    def _create_bound_project(self, name: str, conv_id: str) -> tuple[str, str]:
        pid = self.client.post("/projects", json={"name": name, "original_requirements": f"Build {name}"}).json()["id"]
        plan = self.client.post(f"/projects/{pid}/plans", json=_plan(name)).json()["plan"]
        self.client.post(f"/plans/{plan['plan_id']}/approve")
        self.client.post(f"/projects/{pid}/authorize")
        self.client.post(f"/projects/{pid}/conversation", json={"conversation_id": conv_id})
        mods = self.client.get(f"/projects/{pid}/modules").json()
        return pid, mods[0]["id"]

    def test_conversation_isolation_stale_duplicate_and_diagnostics(self) -> None:
        p1, m1 = self._create_bound_project("Alpha", "conv-alpha-111")
        p2, m2 = self._create_bound_project("Beta", "conv-beta-222")

        # Start Alpha execution -> queues implementation_prompt bound to conv-alpha-111
        r1 = self.client.post(f"/projects/{p1}/execution/start", json={"actor": "test"})
        self.assertEqual(r1.status_code, 200)

        # Diagnostics reflects pending bridge request & bound conversations without secrets
        diag = self.client.get("/browser/diagnostics").json()
        self.assertTrue(diag["ok"])
        self.assertEqual(diag["bridge"]["pending_bridge_requests"], 1)
        bound_ids = {b["conversation_id"] for b in diag["bridge"]["bound_conversations"]}
        self.assertEqual(bound_ids, {"conv-alpha-111", "conv-beta-222"})
        self.assertNotIn("cookie", json.dumps(diag).lower())

        # Poll /bridge/next -> leased for conv-alpha-111
        msg = self.client.get("/bridge/next?worker_id=ext-1&lease_seconds=120").json()["message"]
        self.assertEqual(msg["conversation_id"], "conv-alpha-111")

        # Unrelated conversation response must be rejected
        wrong_conv = self.client.post(
            "/bridge/response",
            json={
                "message_id": msg["message_id"],
                "task_id": msg["task_id"],
                "kind": msg["kind"],
                "lease_token": msg["lease_token"],
                "conversation_id": "conv-beta-222",
                "response": json.dumps(
                    {
                        "request_id": msg["task_id"],
                        "project_id": p1,
                        "module_id": m1,
                        "prompt_type": "implementation",
                        "status": "ready",
                        "implementation_prompt": "Implement Alpha",
                        "context_fingerprint": "fp",
                        "notes": "",
                    }
                ),
            },
        )
        self.assertIn(wrong_conv.status_code, (409, 422))

        # Answer with the matching conversation_id using the active lease
        import re
        fp_m = re.search(r'"context_fingerprint"\s*:\s*"([^"]+)"', msg.get("prompt") or "")
        fp = msg.get("context_fingerprint") or (fp_m.group(1) if fp_m else "fp")
        valid_payload = json.dumps(
            {
                "request_id": msg["task_id"],
                "project_id": p1,
                "module_id": m1,
                "prompt_type": "implementation",
                "status": "ready",
                "implementation_prompt": "Implement Alpha properly",
                "context_fingerprint": fp,
                "notes": "ok",
            }
        )
        ok_resp = self.client.post(
            "/bridge/response",
            json={
                "message_id": msg["message_id"],
                "task_id": msg["task_id"],
                "kind": msg["kind"],
                "lease_token": msg["lease_token"],
                "conversation_id": "conv-alpha-111",
                "response": valid_payload,
            },
        )
        self.assertEqual(ok_resp.status_code, 200)

        # Duplicate replay of exact response is idempotent
        dup_resp = self.client.post(
            "/bridge/response",
            json={
                "message_id": msg["message_id"],
                "task_id": msg["task_id"],
                "kind": msg["kind"],
                "lease_token": msg["lease_token"],
                "conversation_id": "conv-alpha-111",
                "response": valid_payload,
            },
        )
        self.assertEqual(dup_resp.status_code, 200)
        self.assertTrue(dup_resp.json().get("duplicate"))

        # Simulate backend restart: pending Beta execution survives init_db()
        self.client.post(f"/projects/{p2}/execution/start", json={"actor": "test"})
        app_module.init_db()
        diag_after = self.client.get("/browser/diagnostics").json()
        self.assertEqual(diag_after["bridge"]["pending_bridge_requests"], 1)

    def test_dashboard_contains_browser_diagnostics_panel(self) -> None:
        html = self.client.get("/").text
        self.assertIn("Browser Integration (Cross-Browser)", html)
        self.assertIn("browserDiagSummary", html)
        self.assertIn("/browser/diagnostics", html)

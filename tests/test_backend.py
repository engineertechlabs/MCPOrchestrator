from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import backend.app as app_module


class MCPOrchestratorBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_mcporchestrator.sqlite3"
        self.orig_db_path = app_module.DB_PATH
        app_module.DB_PATH = self.db_path
        app_module.init_db()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        app_module.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    def _create_sample_task(self) -> str:
        res = self.client.post(
            "/tasks",
            json={
                "title": "Sample Task",
                "project_path": "/tmp/example",
                "objective": "Verify the end-to-end backend task lifecycle.",
                "acceptance_criteria": ["Criterion 1", "Criterion 2"],
            },
        )
        self.assertEqual(res.status_code, 200)
        return res.json()["task_id"]

    def test_health_and_blank_validation(self) -> None:
        res = self.client.get("/health")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["ok"])

        blank = self.client.post(
            "/tasks",
            json={
                "title": "   ",
                "project_path": "/tmp/example",
                "objective": "Valid objective length here",
                "acceptance_criteria": ["Criterion 1"],
            },
        )
        self.assertEqual(blank.status_code, 422)

    def test_single_active_task_guard_and_bridge_lease_lifecycle(self) -> None:
        dash = self.client.get("/")
        self.assertEqual(dash.status_code, 200)
        self.assertIn("MCPOrchestrator", dash.text)
        self.assertIn("Task Queue", dash.text)

        task_id = self._create_sample_task()

        # Second active task on SAME project_path must be rejected with 409
        conflict = self.client.post(
            "/tasks",
            json={
                "title": "Second Task",
                "project_path": "/tmp/example",
                "objective": "Should be rejected while first task is active on same project.",
                "acceptance_criteria": ["Criterion 1"],
            },
        )
        self.assertEqual(conflict.status_code, 409)

        # Active task on a DIFFERENT project_path is allowed concurrently
        other = self.client.post(
            "/tasks",
            json={
                "title": "Other Project Task",
                "project_path": "/tmp/other-project",
                "objective": "Concurrent task on another workspace.",
                "acceptance_criteria": ["Criterion 1"],
            },
        )
        self.assertEqual(other.status_code, 200)
        other_id = other.json()["task_id"]
        self.assertNotEqual(other_id, task_id)
        # Cancel the extra task so the rest of this test works on task_id cleanly
        self.assertEqual(self.client.post(f"/tasks/{other_id}/cancel").status_code, 200)

        # Lease message
        msg = self.client.get("/bridge/next?worker_id=test-worker").json()["message"]
        self.assertIsNotNone(msg)
        self.assertEqual(msg["task_id"], task_id)
        lease = msg["lease_token"]

        # Wrong lease token on release returns 409
        bad_rel = self.client.post(
            "/bridge/release",
            json={"message_id": msg["message_id"], "lease_token": "wrong-token", "reason": "fail"},
        )
        self.assertEqual(bad_rel.status_code, 409)

        # Valid release returns item to pending
        ok_rel = self.client.post(
            "/bridge/release",
            json={"message_id": msg["message_id"], "lease_token": lease, "reason": "retry"},
        )
        self.assertEqual(ok_rel.status_code, 200)
        self.assertEqual(ok_rel.json()["status"], "pending")

        # Re-lease and submit plan
        msg2 = self.client.get("/bridge/next?worker_id=test-worker").json()["message"]
        self.assertIsNotNone(msg2)
        plan_payload = {
            "message_id": msg2["message_id"],
            "task_id": task_id,
            "kind": "plan",
            "lease_token": msg2["lease_token"],
            "response": "1. Inspect\n2. Verify",
        }
        resp = self.client.post("/bridge/response", json=plan_payload)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "accepted")

        # Idempotent replay
        replay = self.client.post("/bridge/response", json=plan_payload)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["duplicate"])

        # Task endpoint never leaks agent_lease_token
        task_detail = self.client.get(f"/tasks/{task_id}").json()
        self.assertEqual(task_detail["status"], "agent_pending")
        self.assertNotIn("agent_lease_token", task_detail)

    def test_agent_execution_heartbeat_and_verification_pass(self) -> None:
        task_id = self._create_sample_task()
        msg = self.client.get("/bridge/next").json()["message"]
        self.client.post(
            "/bridge/response",
            json={
                "message_id": msg["message_id"],
                "task_id": task_id,
                "kind": "plan",
                "lease_token": msg["lease_token"],
                "response": "Plan ready",
            },
        )

        leased = self.client.get("/agent/next").json()["task"]
        self.assertEqual(leased["task_id"], task_id)
        agent_lease = leased["lease_token"]

        hb = self.client.post(
            "/agent/heartbeat",
            json={"task_id": task_id, "lease_token": agent_lease},
        )
        self.assertEqual(hb.status_code, 200)

        rep = self.client.post(
            "/agent/report",
            json={
                "task_id": task_id,
                "lease_token": agent_lease,
                "summary": "Implemented and verified.",
                "tests": "17 passed",
                "changed_files": [],
                "unresolved": [],
            },
        )
        self.assertEqual(rep.status_code, 200)
        self.assertEqual(rep.json()["status"], "verifying")

        verify_msg = self.client.get("/bridge/next").json()["message"]
        self.assertEqual(verify_msg["kind"], "verify")
        verdict = {
            "verdict": "PASS",
            "criteria": [
                {"criterion": "Criterion 1", "status": "PASS", "evidence": "ok"},
                {"criterion": "Criterion 2", "status": "PASS", "evidence": "ok"},
            ],
            "defects": [],
            "risks": [],
            "corrective_actions": [],
            "next_test_commands": [],
        }
        v_resp = self.client.post(
            "/bridge/response",
            json={
                "message_id": verify_msg["message_id"],
                "task_id": task_id,
                "kind": "verify",
                "lease_token": verify_msg["lease_token"],
                "response": json.dumps(verdict),
            },
        )
        self.assertEqual(v_resp.status_code, 200)

        final_task = self.client.get(f"/tasks/{task_id}").json()
        self.assertEqual(final_task["status"], "complete")

    def test_expired_bridge_lease_reclaim(self) -> None:
        task_id = self._create_sample_task()
        with mock.patch.object(app_module, "now", return_value=1000.0):
            m1 = self.client.get("/bridge/next").json()["message"]
            self.assertIsNotNone(m1)

        with mock.patch.object(app_module, "now", return_value=2000.0):
            m2 = self.client.get("/bridge/next").json()["message"]
            self.assertIsNotNone(m2)
            self.assertEqual(m2["task_id"], task_id)
            self.assertNotEqual(m2["lease_token"], m1["lease_token"])

    def test_cancel_and_reset_bridge_lease(self) -> None:
        task_id = self._create_sample_task()
        msg = self.client.get("/bridge/next").json()["message"]
        self.assertIsNotNone(msg)

        # Reset delivered bridge lease back to pending
        reset_res = self.client.post(f"/tasks/{task_id}/reset-bridge-lease")
        self.assertEqual(reset_res.status_code, 200)
        self.assertEqual(reset_res.json()["reset_count"], 1)

        # Cancel active task -> moves to manual_review and frees queue for a new task
        cancel_res = self.client.post(
            f"/tasks/{task_id}/cancel",
            json={"reason": "No longer needed"},
        )
        self.assertEqual(cancel_res.status_code, 200)
        self.assertEqual(cancel_res.json()["status"], "manual_review")

        # Terminal task cannot be cancelled again
        again = self.client.post(f"/tasks/{task_id}/cancel")
        self.assertEqual(again.status_code, 409)

        # New task can now be created
        task2_id = self._create_sample_task()
        self.assertNotEqual(task2_id, task_id)

    def test_optional_api_token_auth(self) -> None:
        with mock.patch.object(app_module, "API_TOKEN", "secret-test-token"):
            # /health remains accessible and reports auth_required=True
            health = self.client.get("/health")
            self.assertEqual(health.status_code, 200)
            self.assertTrue(health.json()["auth_required"])

            # Protected routes reject missing/wrong token
            self.assertEqual(self.client.get("/tasks").status_code, 401)
            self.assertEqual(
                self.client.get("/tasks", headers={"X-MCPOrch-Token": "wrong"}).status_code,
                401,
            )

            # Accept X-MCPOrch-Token and Authorization: Bearer
            self.assertEqual(
                self.client.get("/tasks", headers={"X-MCPOrch-Token": "secret-test-token"}).status_code,
                200,
            )
            self.assertEqual(
                self.client.get(
                    "/tasks",
                    headers={"Authorization": "Bearer secret-test-token"},
                ).status_code,
                200,
            )

    def test_progress_followup_history_and_stalled_recovery(self) -> None:
        task_id = self._create_sample_task()

        # Lease planning prompt and report live progress
        msg = self.client.get("/bridge/next").json()["message"]
        self.assertEqual(msg["project_path"], "/tmp/example")
        prog = self.client.post(
            "/bridge/progress",
            json={
                "message_id": msg["message_id"],
                "task_id": task_id,
                "lease_token": msg["lease_token"],
                "stage": "generating",
                "chars": 420,
                "detail": "420 chars (8s elapsed)",
            },
        )
        self.assertEqual(prog.status_code, 200)

        snap = self.client.get(f"/tasks/{task_id}").json()
        self.assertEqual(snap["bridge_progress"]["progress_stage"], "generating")
        self.assertEqual(snap["bridge_progress"]["progress_chars"], 420)

        # Simulate stalled response -> first stall requeues immediately
        stalled = self.client.post(
            "/bridge/stalled",
            json={
                "message_id": msg["message_id"],
                "task_id": task_id,
                "lease_token": msg["lease_token"],
                "reason": "Web AI error banner detected",
            },
        )
        self.assertEqual(stalled.status_code, 200)
        self.assertEqual(stalled.json()["action"], "requeued")

        # Re-lease and submit plan
        msg2 = self.client.get("/bridge/next").json()["message"]
        self.assertEqual(msg2["message_id"], msg["message_id"])
        self.assertEqual(
            self.client.post(
                "/bridge/response",
                json={
                    "message_id": msg2["message_id"],
                    "task_id": task_id,
                    "kind": "plan",
                    "lease_token": msg2["lease_token"],
                    "response": "1. Plan ready.",
                },
            ).status_code,
            200,
        )

        # Queue a follow-up question and verify full followups history
        fu = self.client.post(
            f"/tasks/{task_id}/followup",
            json={"question": "Should we use JWT or sessions?", "context": "Auth module"},
        )
        self.assertEqual(fu.status_code, 200)
        fu_msg = self.client.get("/bridge/next").json()["message"]
        self.assertEqual(fu_msg["kind"], "followup")
        self.assertEqual(
            self.client.post(
                "/bridge/response",
                json={
                    "message_id": fu_msg["message_id"],
                    "task_id": task_id,
                    "kind": "followup",
                    "lease_token": fu_msg["lease_token"],
                    "response": "Use short-lived JWT access tokens.",
                },
            ).status_code,
            200,
        )
        snap2 = self.client.get(f"/tasks/{task_id}").json()
        self.assertEqual(snap2["followup_response"], "Use short-lived JWT access tokens.")
        self.assertEqual(len(snap2["followups"]), 1)
        self.assertEqual(snap2["followups"][0]["response"], "Use short-lived JWT access tokens.")

    def test_dependency_chaining_promotes_on_completion(self) -> None:
        parent_id = self._create_sample_task()

        child_res = self.client.post(
            "/tasks",
            json={
                "title": "Follow-up chained task",
                "project_path": "/tmp/example",
                "objective": "Run after parent task completes cleanly.",
                "acceptance_criteria": ["Chained work passes"],
                "depends_on_task_id": parent_id,
            },
        )
        self.assertEqual(child_res.status_code, 200)
        self.assertEqual(child_res.json()["status"], "waiting_dependency")
        child_id = child_res.json()["task_id"]

        # Complete parent task
        plan_msg = self.client.get("/bridge/next").json()["message"]
        self.client.post(
            "/bridge/response",
            json={
                "message_id": plan_msg["message_id"],
                "task_id": parent_id,
                "kind": "plan",
                "lease_token": plan_msg["lease_token"],
                "response": "1. Parent plan",
            },
        )
        leased = self.client.get("/agent/next").json()["task"]
        self.client.post(
            "/agent/report",
            json={
                "task_id": parent_id,
                "lease_token": leased["lease_token"],
                "summary": "Done",
                "tests": "pytest -> 0",
                "changed_files": ["a.py"],
                "unresolved": [],
            },
        )
        ver_msg = self.client.get("/bridge/next").json()["message"]
        self.client.post(
            "/bridge/response",
            json={
                "message_id": ver_msg["message_id"],
                "task_id": parent_id,
                "kind": "verify",
                "lease_token": ver_msg["lease_token"],
                "response": json.dumps(
                    {
                        "verdict": "PASS",
                        "criteria": [
                            {"criterion": "Criterion 1", "status": "PASS", "evidence": "pytest -> 0"},
                            {"criterion": "Criterion 2", "status": "PASS", "evidence": "updated"},
                        ],
                        "defects": [],
                        "risks": [],
                        "corrective_actions": [],
                        "next_test_commands": [],
                    }
                ),
            },
        )

        # Child task should now be promoted to planning with a queued plan prompt
        child_snap = self.client.get(f"/tasks/{child_id}").json()
        self.assertEqual(child_snap["status"], "planning")
        child_plan_msg = self.client.get("/bridge/next").json()["message"]
        self.assertIsNotNone(child_plan_msg)
        self.assertEqual(child_plan_msg["task_id"], child_id)

    def test_chat_read_roundtrip(self) -> None:
        req = self.client.post("/bridge/chat-read-request", json={"last_n": 5, "host": "chatgpt.com"})
        self.assertEqual(req.status_code, 200)
        req_id = req.json()["request_id"]

        nxt = self.client.get("/bridge/chat-read/next?host=chatgpt.com").json()["request"]
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt["request_id"], req_id)
        self.assertEqual(nxt["last_n"], 5)

        post = self.client.post(
            "/bridge/chat-read/response",
            json={
                "request_id": req_id,
                "page_url": "https://chatgpt.com/c/123",
                "page_title": "Project Discussion",
                "messages": [
                    {"role": "user", "text": "Let's design an auth API."},
                    {"role": "assistant", "text": "Sure, use FastAPI + JWT."},
                ],
            },
        )
        self.assertEqual(post.status_code, 200)

        done = self.client.get(f"/bridge/chat-read/{req_id}").json()
        self.assertEqual(done["status"], "complete")
        self.assertEqual(len(done["messages"]), 2)
        self.assertEqual(done["messages"][1]["role"], "assistant")


if __name__ == "__main__":
    unittest.main()

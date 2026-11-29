from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from unittest import mock

SERVER_PATH = Path(__file__).resolve().parent.parent / "mcp-server" / "server.py"
spec = importlib.util.spec_from_file_location("mcporch_mcp_server", SERVER_PATH)
server = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(server)


class McpServerToolTests(unittest.TestCase):
    def test_all_seven_tools_registered_and_route_correctly(self) -> None:
        with mock.patch.object(server, "request", return_value={"ok": True}) as req:
            server.mcporch_create_task("Title", "/tmp/proj", "Objective text here", ["C1"])
            req.assert_called_with(
                "POST",
                "/tasks",
                json={
                    "title": "Title",
                    "project_path": "/tmp/proj",
                    "objective": "Objective text here",
                    "acceptance_criteria": ["C1"],
                },
            )

            server.mcporch_task_status("task-1")
            req.assert_called_with("GET", "/tasks/task-1")

            server.mcporch_list_tasks(10)
            req.assert_called_with("GET", "/tasks", params={"limit": 10})

            server.mcporch_cancel_task("task-1", "Done")
            req.assert_called_with("POST", "/tasks/task-1/cancel", json={"reason": "Done"})

            server.mcporch_get_task()
            req.assert_called_with("GET", "/agent/next", params=None)

            server.mcporch_get_task("/tmp/proj")
            req.assert_called_with("GET", "/agent/next", params={"project_path": "/tmp/proj"})

            server.mcporch_heartbeat("task-1", "tok-1")
            req.assert_called_with("POST", "/agent/heartbeat", json={"task_id": "task-1", "lease_token": "tok-1"})

            server.mcporch_submit_result("task-1", "tok-1", "Summary", "Tests ok", ["a.py"], [])
            req.assert_called_with(
                "POST",
                "/agent/report",
                json={
                    "task_id": "task-1",
                    "lease_token": "tok-1",
                    "summary": "Summary",
                    "tests": "Tests ok",
                    "changed_files": ["a.py"],
                    "unresolved": [],
                },
            )

    def test_wait_for_task_returns_when_target_reached(self) -> None:
        responses = [
            {"id": "t-1", "status": "planning"},
            {"id": "t-1", "status": "agent_pending"},
        ]
        with mock.patch.object(server, "request", side_effect=responses), mock.patch.object(
            server.time, "sleep"
        ):
            res = server.mcporch_wait_for_task("t-1", timeout_seconds=30, poll_interval_seconds=1.0)
            self.assertFalse(res["timed_out"])
            self.assertEqual(res["task"]["status"], "agent_pending")

    def test_wait_slice_still_working_and_ask_followup(self) -> None:
        progress = {"progress_stage": "generating", "progress_chars": 310}
        with mock.patch.object(
            server,
            "request",
            return_value={"id": "t-1", "status": "planning", "bridge_progress": progress},
        ), mock.patch.object(server.time, "sleep"), mock.patch.object(
            server.time, "monotonic", side_effect=[0.0, 21.0]
        ):
            res = server.mcporch_wait_for_task("t-1", timeout_seconds=20, poll_interval_seconds=1.0)
            self.assertTrue(res["timed_out"])
            self.assertTrue(res["still_working"])
            self.assertEqual(res["bridge_progress"]["progress_chars"], 310)

        with mock.patch.object(
            server,
            "request",
            side_effect=[
                {"ok": True, "message_id": 5},
                {"id": "t-1", "followup_response": "Use async httpx."},
            ],
        ), mock.patch.object(server.time, "sleep"):
            ans = server.mcporch_ask_followup("t-1", "Async or sync?", wait_for_reply=True, timeout_seconds=10)
            self.assertTrue(ans["done"])
            self.assertEqual(ans["reply"], "Use async httpx.")

    def test_read_chat_returns_messages(self) -> None:
        with mock.patch.object(
            server,
            "request",
            side_effect=[
                {"request_id": "cr-1", "status": "pending"},
                {
                    "request_id": "cr-1",
                    "status": "complete",
                    "page_url": "https://chatgpt.com/c/abc",
                    "page_title": "Design Chat",
                    "messages": [{"role": "user", "text": "Build X"}],
                },
            ],
        ), mock.patch.object(server.time, "sleep"):
            res = server.mcporch_read_chat(last_n=5, host="chatgpt.com", timeout_seconds=5)
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["messages"]), 1)
            self.assertEqual(res["messages"][0]["text"], "Build X")


if __name__ == "__main__":
    unittest.main()

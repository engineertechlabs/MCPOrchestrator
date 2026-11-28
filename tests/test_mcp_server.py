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
            req.assert_called_with("GET", "/agent/next")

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


if __name__ == "__main__":
    unittest.main()

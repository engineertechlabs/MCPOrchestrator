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

    def test_phase1_lifecycle_tools_route_correctly(self) -> None:
        with mock.patch.object(server, "request", return_value={"ok": True}) as req:
            server.mcporch_create_project("Proj", "Orig reqs", "Desc")
            req.assert_called_with(
                "POST",
                "/projects",
                json={
                    "name": "Proj",
                    "description": "Desc",
                    "original_requirements": "Orig reqs",
                    "status": "draft",
                },
            )

            server.mcporch_get_project("p-1")
            req.assert_called_with("GET", "/projects/p-1", params={"include_history": True})

            server.mcporch_pause_project("p-1", "Hold")
            req.assert_called_with("POST", "/projects/p-1/pause", json={"reason": "Hold"})

            server.mcporch_resume_project("p-1", "Go")
            req.assert_called_with("POST", "/projects/p-1/resume", json={"reason": "Go"})

            server.mcporch_create_phase("p-1", 1, "Phase 1")
            req.assert_called_with(
                "POST",
                "/projects/p-1/phases",
                json={
                    "phase_number": 1,
                    "name": "Phase 1",
                    "description": "",
                    "objectives": [],
                    "dependencies": [],
                    "acceptance_criteria": [],
                },
            )

            server.mcporch_create_module("p-1", "ph-1", 1, "Mod 1")
            req.assert_called_with(
                "POST",
                "/projects/p-1/phases/ph-1/modules",
                json={
                    "module_number": 1,
                    "name": "Mod 1",
                    "description": "",
                    "implementation_objectives": [],
                    "technical_requirements": [],
                    "dependencies": [],
                    "acceptance_criteria": [],
                    "expected_deliverables": [],
                    "testing_requirements": [],
                },
            )

            server.mcporch_get_next_module("p-1")
            req.assert_called_with("GET", "/projects/p-1/next-module")

            server.mcporch_transition_module("m-1", "prompt_requested", actor="agent", reason="Start")
            req.assert_called_with(
                "POST",
                "/modules/m-1/transition",
                json={"to_state": "prompt_requested", "actor": "agent", "reason": "Start"},
            )

            server.mcporch_submit_review("m-1", "changes_needed", correction_instructions="Fix it")
            req.assert_called_with(
                "POST",
                "/modules/m-1/reviews",
                json={
                    "decision": "changes_needed",
                    "identified_issues": [],
                    "missing_requirements": [],
                    "failed_acceptance_criteria": [],
                    "required_modifications": [],
                    "correction_instructions": "Fix it",
                    "reviewer_notes": "",
                    "actor": "chatgpt",
                },
            )

            server.mcporch_approve_module("m-1", "LGTM", complete_immediately=True)
            req.assert_called_with(
                "POST",
                "/modules/m-1/approve",
                json={"reviewer_notes": "LGTM", "actor": "chatgpt", "complete_immediately": True},
            )

            server.mcporch_get_execution_history("p-1", module_id="m-1")
            req.assert_called_with("GET", "/projects/p-1/history", params={"limit": 200, "module_id": "m-1"})

    def test_phase2_planning_tools_route_correctly(self) -> None:
        with mock.patch.object(server, "request", return_value={"ok": True}) as req:
            server.mcporch_create_plan("p-1", project_requirements="Reqs", auto_validate=True)
            req.assert_called_with(
                "POST",
                "/projects/p-1/plans",
                json={
                    "functional_requirements": [],
                    "non_functional_requirements": [],
                    "technical_constraints": [],
                    "architecture_decisions": [],
                    "assumptions": [],
                    "out_of_scope_requirements": [],
                    "overall_acceptance_criteria": [],
                    "phases": [],
                    "auto_validate": True,
                    "project_requirements": "Reqs",
                },
            )

            server.mcporch_get_plan("pl-1")
            req.assert_called_with("GET", "/plans/pl-1")

            server.mcporch_update_plan("pl-1", assumptions=["A1"])
            req.assert_called_with("PATCH", "/plans/pl-1", json={"assumptions": ["A1"]})

            server.mcporch_validate_plan("pl-1")
            req.assert_called_with("POST", "/plans/pl-1/validate")

            server.mcporch_get_plan_validation("pl-1")
            req.assert_called_with("GET", "/plans/pl-1/validation")

            server.mcporch_get_plan_dependencies("pl-1")
            req.assert_called_with("GET", "/plans/pl-1/dependencies")

            server.mcporch_get_requirement_coverage("pl-1")
            req.assert_called_with("GET", "/plans/pl-1/requirements")

            server.mcporch_get_plan_versions("p-1")
            req.assert_called_with("GET", "/projects/p-1/plans")

            server.mcporch_approve_plan("pl-1", approved_by="karthik")
            req.assert_called_with("POST", "/plans/pl-1/approve", json={"approved_by": "karthik"})

            server.mcporch_reject_plan("pl-1", reason="Incomplete", actor="karthik")
            req.assert_called_with("POST", "/plans/pl-1/reject", json={"reason": "Incomplete", "actor": "karthik"})

    def test_phase3_context_and_prompt_tools_route_correctly(self) -> None:
        with mock.patch.object(server, "request", return_value={"ok": True}) as req:
            server.mcporch_authorize_execution("p-1", authorized_by="karthik")
            req.assert_called_with("POST", "/projects/p-1/authorize", json={"authorized_by": "karthik"})

            server.mcporch_set_project_conversation("p-1", "conv-1", "https://chatgpt.com/c/conv-1")
            req.assert_called_with(
                "POST",
                "/projects/p-1/conversation",
                json={"conversation_id": "conv-1", "conversation_url": "https://chatgpt.com/c/conv-1", "actor": "user"},
            )

            server.mcporch_build_module_context("p-1", "m-1", max_chars=12000)
            req.assert_called_with("GET", "/projects/p-1/context", params={"module_id": "m-1", "max_chars": 12000})

            server.mcporch_get_context_summary("p-1")
            req.assert_called_with("GET", "/projects/p-1/context", params={"max_chars": 24000})

            server.mcporch_generate_implementation_prompt("m-1")
            req.assert_called_with("POST", "/modules/m-1/generate-prompt", json={"actor": "system", "ttl_seconds": 1800})

            server.mcporch_get_implementation_prompt("m-1")
            req.assert_called_with("GET", "/modules/m-1/prompts")

            server.mcporch_generate_correction_prompt("m-1")
            req.assert_called_with("POST", "/modules/m-1/generate-correction", json={"actor": "system", "ttl_seconds": 1800})

            server.mcporch_get_correction_prompt("m-1")
            req.assert_called_with("GET", "/modules/m-1/prompts")

            server.mcporch_get_prompt_history("p-1")
            req.assert_called_with("GET", "/projects/p-1/prompt-history")

            server.mcporch_get_bridge_request_status("req-1")
            req.assert_called_with("GET", "/bridge/requests/req-1")

            server.mcporch_retry_prompt_generation("req-1")
            req.assert_called_with("POST", "/bridge/requests/req-1/retry")

            server.mcporch_cancel_prompt_generation("req-1")
            req.assert_called_with("POST", "/bridge/requests/req-1/cancel")

    def test_phase4_review_and_correction_tools_route_correctly(self) -> None:
        with mock.patch.object(server, "request", return_value={"ok": True}) as req:
            server.mcporch_request_module_review("m-1", submission_id="sub-1")
            req.assert_called_with(
                "POST",
                "/modules/m-1/request-review",
                json={"actor": "system", "ttl_seconds": 1800, "submission_id": "sub-1"},
            )

            server.mcporch_get_module_review("rev-1")
            req.assert_called_with("GET", "/reviews/rev-1")

            server.mcporch_get_module_review_history("m-1")
            req.assert_called_with("GET", "/modules/m-1/review-history")

            server.mcporch_get_review_status("m-1")
            req.assert_called_with("GET", "/modules/m-1/review-status")

            server.mcporch_get_pending_corrections("p-1")
            req.assert_called_with("GET", "/projects/p-1/pending-corrections")

            server.mcporch_get_attempt_history("m-1")
            req.assert_called_with("GET", "/modules/m-1/attempt-history")

            server.mcporch_get_acceptance_criteria_status("m-1")
            req.assert_called_with("GET", "/modules/m-1/acceptance-criteria")

            server.mcporch_get_blocked_modules("p-1")
            req.assert_called_with("GET", "/projects/p-1/blocked-modules")

            server.mcporch_retry_module_review("m-1")
            req.assert_called_with("POST", "/modules/m-1/retry-review")

    def test_phase5_orchestrator_tools_route_correctly(self) -> None:
        with mock.patch.object(server, "request", return_value={"ok": True}) as req:
            server.mcporch_start_project_execution("p-1", actor="karthik")
            req.assert_called_with("POST", "/projects/p-1/execution/start", json={"actor": "karthik"})

            server.mcporch_get_project_execution("p-1")
            req.assert_called_with("GET", "/projects/p-1/execution")

            server.mcporch_pause_project_execution("p-1", reason="Hold")
            req.assert_called_with("POST", "/projects/p-1/execution/pause", json={"reason": "Hold"})

            server.mcporch_resume_project_execution("p-1", reason="Go")
            req.assert_called_with("POST", "/projects/p-1/execution/resume", json={"reason": "Go"})

            server.mcporch_stop_project_execution("p-1", reason="Stop")
            req.assert_called_with("POST", "/projects/p-1/execution/stop", json={"reason": "Stop"})

            server.mcporch_get_next_execution_task("p-1", owner_id="ag-1")
            req.assert_called_with("GET", "/projects/p-1/execution/next", params={"owner_id": "ag-1"})

            server.mcporch_get_execution_queue("p-1")
            req.assert_called_with("GET", "/projects/p-1/execution/queue")

            server.mcporch_get_project_completion_report("p-1")
            req.assert_called_with("GET", "/projects/p-1/completion-report")

            server.mcporch_get_orchestration_events("p-1", limit=50)
            req.assert_called_with("GET", "/projects/p-1/execution/events", params={"limit": 50})

            server.mcporch_get_blocked_execution("p-1")
            req.assert_called_with("GET", "/projects/p-1/execution/blocked")

    def test_phase7_scheduler_tools_route_correctly(self) -> None:
        with mock.patch.object(server, "request", return_value={"ok": True}) as req:
            server.mcporch_start_scheduler("sched-1")
            req.assert_called_with("POST", "/scheduler/start", json={"worker_id": "sched-1"})

            server.mcporch_get_scheduler_status()
            req.assert_called_with("GET", "/scheduler/status")

            server.mcporch_pause_scheduler("Hold")
            req.assert_called_with("POST", "/scheduler/pause", json={"reason": "Hold"})

            server.mcporch_resume_scheduler()
            req.assert_called_with("POST", "/scheduler/resume")

            server.mcporch_stop_scheduler()
            req.assert_called_with("POST", "/scheduler/stop")

            server.mcporch_run_scheduler_cycle("sched-1")
            req.assert_called_with("POST", "/scheduler/cycle", json={"worker_id": "sched-1"})

            server.mcporch_update_scheduler_config(max_concurrent_projects=3, policy="priority")
            req.assert_called_with("PATCH", "/scheduler/config", json={"max_concurrent_projects": 3, "policy": "priority"})

            server.mcporch_get_eligible_projects()
            req.assert_called_with("GET", "/scheduler/eligible-projects")

            server.mcporch_get_scheduler_decisions(project_id="p-1", limit=20)
            req.assert_called_with("GET", "/scheduler/decisions", params={"limit": 20, "project_id": "p-1"})

            server.mcporch_get_resource_metrics()
            req.assert_called_with("GET", "/scheduler/resources")

            server.mcporch_update_project_scheduling("p-1", priority=90, max_active_tasks=1)
            req.assert_called_with("PATCH", "/projects/p-1/scheduling", json={"priority": 90, "max_active_tasks": 1})

    def test_phase8_browser_tools_route_correctly(self) -> None:
        with mock.patch.object(server, "request", return_value={"ok": True}) as req:
            server.mcporch_browser_get_status(auto_connect=True)
            req.assert_called_with("GET", "/browser/status", params={"auto_connect": True})

            server.mcporch_browser_list_tabs(url_contains="chatgpt")
            req.assert_called_with("GET", "/browser/tabs", params={"url_contains": "chatgpt"})

            server.mcporch_browser_get_active_tabs()
            req.assert_called_with("GET", "/browser/active-tabs")

            server.mcporch_browser_navigate("https://example.org", tab_index=1)
            req.assert_called_with("POST", "/browser/navigate", json={"url": "https://example.org", "wait_until": "domcontentloaded", "tab_index": 1})

            server.mcporch_browser_create_tab(url="https://example.com", context_index=0)
            req.assert_called_with("POST", "/browser/tabs", json={"context_index": 0, "url": "https://example.com"})

            server.mcporch_browser_get_page_content(url_match="chatgpt", max_length=5000)
            req.assert_called_with("POST", "/browser/page-content", json={"max_length": 5000, "url_match": "chatgpt"})

            server.mcporch_browser_inspect_dom("div.msg", tab_index=0, limit=10)
            req.assert_called_with("POST", "/browser/inspect-dom", json={"selector": "div.msg", "limit": 10, "tab_index": 0})

            server.mcporch_browser_discover(probe_version=False)
            req.assert_called_with("GET", "/browser/discover", params={"probe_version": False})

            server.mcporch_browser_select("firefox", connection_mode="dedicated_profile")
            req.assert_called_with("POST", "/browser/select", json={"browser": "firefox", "connection_mode": "dedicated_profile"})

            server.mcporch_browser_open_login("https://chatgpt.com")
            req.assert_called_with("POST", "/browser/open-login", json={"url": "https://chatgpt.com"})

            server.mcporch_browser_check_auth("chatgpt.com")
            req.assert_called_with("POST", "/browser/check-auth", json={"target": "chatgpt.com"})


if __name__ == "__main__":
    unittest.main()

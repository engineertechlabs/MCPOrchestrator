import os
import time
import httpx
from mcp.server.fastmcp import FastMCP

BASE = (os.environ.get("MCPORCH_URL") or os.environ.get("MCPORCH_URL") or "http://127.0.0.1:18421").rstrip("/")
API_TOKEN = (os.environ.get("MCPORCH_API_TOKEN") or os.environ.get("MCPORCH_API_TOKEN") or "").strip()
mcp = FastMCP(
    "mcporchestrator",
    instructions=(
        "MCPOrchestrator connects you with a Web AI (ChatGPT/Claude/Gemini) for planning, follow-up Q&A, "
        "and independent verification. Because Web AI replies can take longer than 20s on slow networks, "
        "mcporch_wait_for_task and mcporch_ask_followup return in <=20s slices with live bridge_progress. "
        "Whenever a tool returns still_working=True (timed_out=True), DO NOT abort or tell the user ChatGPT failed; "
        "immediately call mcporch_wait_for_task again until done=True. "
        "Use mcporch_ask_followup for multi-turn questions in the same task thread, and pass wait_for_verdict=True "
        "(with exit_code and diff_summary) to mcporch_submit_result for closed-loop verification."
    ),
)


def request(method: str, path: str, **kwargs):
    headers = dict(kwargs.pop("headers", {}) or {})
    if API_TOKEN:
        headers["X-MCPOrch-Token"] = API_TOKEN
    with httpx.Client(timeout=30) as client:
        response = client.request(method, f"{BASE}{path}", headers=headers, **kwargs)
        if response.is_error:
            detail = response.text[:500]
            raise RuntimeError(f"MCPOrchestrator backend {response.status_code} on {method} {path}: {detail}")
        return response.json()


@mcp.tool()
def mcporch_read_chat(
    last_n: int = 10,
    host: str = "any",
    timeout_seconds: int = 15,
) -> dict:
    """Read the last N messages directly from the currently open ChatGPT/Claude/Gemini browser tab without sending a prompt."""
    created = request(
        "POST",
        "/bridge/chat-read-request",
        json={"last_n": max(1, min(int(last_n), 50)), "host": host},
    )
    req_id = created["request_id"]
    deadline = time.monotonic() + max(3, min(int(timeout_seconds), 30))
    while True:
        res = request("GET", f"/bridge/chat-read/{req_id}")
        if res.get("status") == "complete":
            return {
                "ok": True,
                "page_url": res.get("page_url", ""),
                "page_title": res.get("page_title", ""),
                "messages": res.get("messages", []),
            }
        if time.monotonic() >= deadline:
            return {
                "ok": False,
                "timed_out": True,
                "hint": "Ensure a ChatGPT/Claude/Gemini tab is open with the MCPOrchestrator extension enabled.",
            }
        time.sleep(0.5)


@mcp.tool()
def mcporch_create_task(
    title: str,
    project_path: str,
    objective: str,
    acceptance_criteria: list[str],
) -> dict:
    """Create a new orchestrated task and queue its planning prompt for ChatGPT."""
    return request("POST", "/tasks", json={
        "title": title,
        "project_path": project_path,
        "objective": objective,
        "acceptance_criteria": acceptance_criteria,
    })


@mcp.tool()
def mcporch_task_status(task_id: str) -> dict:
    """Inspect a task's current status, ChatGPT plan, execution report, and verification verdict."""
    return request("GET", f"/tasks/{task_id}")


@mcp.tool()
def mcporch_list_tasks(limit: int = 20) -> list[dict]:
    """List recent MCPOrchestrator tasks."""
    return request("GET", "/tasks", params={"limit": limit})


@mcp.tool()
def mcporch_cancel_task(task_id: str, reason: str = "Cancelled by user") -> dict:
    """Cancel an active task (moves it to manual_review) and clear its pending/delivered queue items."""
    return request("POST", f"/tasks/{task_id}/cancel", json={"reason": reason})


@mcp.tool()
def mcporch_wait_for_task(
    task_id: str,
    target_statuses: list[str] | None = None,
    timeout_seconds: int = 20,
    poll_interval_seconds: float = 2.0,
) -> dict:
    """Wait in a safe short slice (max 45s) until a task reaches target_statuses, returning live ChatGPT progress if still working."""
    targets = set(target_statuses or ["agent_pending", "complete", "failed", "manual_review"])
    timeout = max(5, min(int(timeout_seconds), 45))
    interval = max(1.0, min(float(poll_interval_seconds), 10.0))
    deadline = time.monotonic() + timeout
    last_task: dict = {}
    while True:
        last_task = request("GET", f"/tasks/{task_id}")
        if last_task.get("status") in targets:
            return {"done": True, "timed_out": False, "task": last_task}
        if time.monotonic() >= deadline:
            progress = last_task.get("bridge_progress")
            return {
                "done": False,
                "timed_out": True,
                "still_working": True,
                "bridge_progress": progress,
                "hint": "Web AI is still processing. Call mcporch_wait_for_task again to continue waiting seamlessly.",
                "task": last_task,
            }
        time.sleep(interval)


@mcp.tool()
def mcporch_ask_followup(
    task_id: str,
    question: str,
    context: str = "",
    wait_for_reply: bool = True,
    timeout_seconds: int = 20,
) -> dict:
    """Ask a follow-up question in the active Web AI conversation for this task and optionally wait (up to 45s slice) for the reply."""
    queued = request(
        "POST",
        f"/tasks/{task_id}/followup",
        json={"question": question, "context": context},
    )
    if not wait_for_reply:
        return {"done": False, "queued": queued}

    timeout = max(5, min(int(timeout_seconds), 45))
    deadline = time.monotonic() + timeout
    last_task: dict = {}
    while True:
        last_task = request("GET", f"/tasks/{task_id}")
        reply = last_task.get("followup_response")
        if reply:
            return {"done": True, "timed_out": False, "reply": reply, "task": last_task}
        if time.monotonic() >= deadline:
            return {
                "done": False,
                "timed_out": True,
                "still_working": True,
                "bridge_progress": last_task.get("bridge_progress"),
                "hint": "Web AI is still replying to the follow-up. Poll mcporch_task_status(task_id) for followup_response.",
                "task": last_task,
            }
        time.sleep(2.0)


@mcp.tool()
def mcporch_get_task(project_path: str | None = None) -> dict:
    """Lease the next task planned by ChatGPT (optionally filtered by project_path)."""
    params = {"project_path": project_path} if project_path else None
    return request("GET", "/agent/next", params=params)


@mcp.tool()
def mcporch_heartbeat(task_id: str, lease_token: str) -> dict:
    """Extend the active task lease during long-running implementation or testing."""
    return request("POST", "/agent/heartbeat", json={
        "task_id": task_id, "lease_token": lease_token
    })


@mcp.tool()
def mcporch_submit_result(
    task_id: str,
    lease_token: str,
    summary: str,
    tests: str = "",
    changed_files: list[str] | None = None,
    unresolved: list[str] | None = None,
    exit_code: int | None = None,
    diff_summary: str = "",
    wait_for_verdict: bool = False,
    timeout_seconds: int = 20,
) -> dict:
    """Submit implementation summary and test evidence (with optional exit_code/diff_summary) for verification."""
    payload: dict = {
        "task_id": task_id,
        "lease_token": lease_token,
        "summary": summary,
        "tests": tests,
        "changed_files": changed_files or [],
        "unresolved": unresolved or [],
    }
    if exit_code is not None:
        payload["exit_code"] = exit_code
    if diff_summary:
        payload["diff_summary"] = diff_summary
    res = request("POST", "/agent/report", json=payload)
    if not wait_for_verdict:
        return res
    waited = mcporch_wait_for_task(
        task_id,
        target_statuses=["complete", "agent_pending", "failed", "manual_review"],
        timeout_seconds=timeout_seconds,
    )
    return {"report_accepted": res, **waited}


# ---------------------------------------------------------------------------
# Phase 1: Project, Phase, Module, Review & Execution Lifecycle Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def mcporch_create_project(
    name: str,
    original_requirements: str,
    description: str = "",
    finalized_requirements: str | None = None,
    project_path: str | None = None,
    status: str = "draft",
) -> dict:
    """Create a persistent multi-phase project."""
    payload: dict = {
        "name": name,
        "description": description,
        "original_requirements": original_requirements,
        "status": status,
    }
    if finalized_requirements is not None:
        payload["finalized_requirements"] = finalized_requirements
    if project_path is not None:
        payload["project_path"] = project_path
    return request("POST", "/projects", json=payload)


@mcp.tool()
def mcporch_get_project(project_id: str, include_history: bool = True) -> dict:
    """Retrieve a project by ID."""
    return request("GET", f"/projects/{project_id}", params={"include_history": include_history})


@mcp.tool()
def mcporch_update_project(
    project_id: str,
    name: str | None = None,
    description: str | None = None,
    finalized_requirements: str | None = None,
    status: str | None = None,
    project_path: str | None = None,
) -> dict:
    """Update a project's mutable fields while preserving original_requirements."""
    payload = {
        k: v
        for k, v in {
            "name": name,
            "description": description,
            "finalized_requirements": finalized_requirements,
            "status": status,
            "project_path": project_path,
        }.items()
        if v is not None
    }
    return request("PATCH", f"/projects/{project_id}", json=payload)


@mcp.tool()
def mcporch_list_projects(limit: int = 50, status: str | None = None) -> list[dict]:
    """List projects, optionally filtered by status."""
    params: dict = {"limit": limit}
    if status:
        params["status"] = status
    return request("GET", "/projects", params=params)


@mcp.tool()
def mcporch_pause_project(project_id: str, reason: str = "Paused by user") -> dict:
    """Pause an active project."""
    return request("POST", f"/projects/{project_id}/pause", json={"reason": reason})


@mcp.tool()
def mcporch_resume_project(project_id: str, reason: str = "Resumed by user") -> dict:
    """Resume a paused project."""
    return request("POST", f"/projects/{project_id}/resume", json={"reason": reason})


@mcp.tool()
def mcporch_create_phase(
    project_id: str,
    phase_number: int,
    name: str,
    description: str = "",
    objectives: list[str] | None = None,
    dependencies: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
) -> dict:
    """Create a development phase inside a project."""
    return request(
        "POST",
        f"/projects/{project_id}/phases",
        json={
            "phase_number": phase_number,
            "name": name,
            "description": description,
            "objectives": objectives or [],
            "dependencies": dependencies or [],
            "acceptance_criteria": acceptance_criteria or [],
        },
    )


@mcp.tool()
def mcporch_list_phases(project_id: str, include_modules: bool = True) -> list[dict]:
    """List all phases of a project."""
    return request("GET", f"/projects/{project_id}/phases", params={"include_modules": include_modules})


@mcp.tool()
def mcporch_get_phase(phase_id: str, include_modules: bool = True) -> dict:
    """Retrieve a phase by ID."""
    return request("GET", f"/phases/{phase_id}", params={"include_modules": include_modules})


@mcp.tool()
def mcporch_update_phase_status(
    phase_id: str,
    status: str,
    reason: str = "",
    actor: str = "system",
) -> dict:
    """Update a phase's execution status through validated transitions."""
    return request(
        "POST",
        f"/phases/{phase_id}/status",
        json={"status": status, "reason": reason, "actor": actor},
    )


@mcp.tool()
def mcporch_create_module(
    project_id: str,
    phase_id: str,
    module_number: int,
    name: str,
    description: str = "",
    implementation_objectives: list[str] | None = None,
    technical_requirements: list[str] | None = None,
    dependencies: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
    expected_deliverables: list[str] | None = None,
    testing_requirements: list[str] | None = None,
) -> dict:
    """Create an independently executable module inside a phase."""
    return request(
        "POST",
        f"/projects/{project_id}/phases/{phase_id}/modules",
        json={
            "module_number": module_number,
            "name": name,
            "description": description,
            "implementation_objectives": implementation_objectives or [],
            "technical_requirements": technical_requirements or [],
            "dependencies": dependencies or [],
            "acceptance_criteria": acceptance_criteria or [],
            "expected_deliverables": expected_deliverables or [],
            "testing_requirements": testing_requirements or [],
        },
    )


@mcp.tool()
def mcporch_list_modules(project_id: str | None = None, phase_id: str | None = None) -> list[dict]:
    """List modules by phase_id or project_id."""
    if phase_id:
        return request("GET", f"/phases/{phase_id}/modules")
    if project_id:
        return request("GET", f"/projects/{project_id}/modules")
    raise ValueError("Either project_id or phase_id must be provided.")


@mcp.tool()
def mcporch_get_module(module_id: str) -> dict:
    """Retrieve a module by ID."""
    return request("GET", f"/modules/{module_id}")


@mcp.tool()
def mcporch_get_next_module(project_id: str) -> dict:
    """Retrieve the next eligible module for execution in a project."""
    return request("GET", f"/projects/{project_id}/next-module")


@mcp.tool()
def mcporch_transition_module(
    module_id: str,
    to_state: str,
    actor: str = "system",
    reason: str = "",
    owner_id: str | None = None,
    lease_token: str | None = None,
    prompt_text: str | None = None,
    fix_instructions: str | None = None,
) -> dict:
    """Transition a module through the validated execution state machine."""
    payload: dict = {"to_state": to_state, "actor": actor, "reason": reason}
    if owner_id is not None:
        payload["owner_id"] = owner_id
    if lease_token is not None:
        payload["lease_token"] = lease_token
    if prompt_text is not None:
        payload["prompt_text"] = prompt_text
    if fix_instructions is not None:
        payload["fix_instructions"] = fix_instructions
    return request("POST", f"/modules/{module_id}/transition", json=payload)


@mcp.tool()
def mcporch_submit_module(
    module_id: str,
    summary: str,
    tests_run: str = "",
    exit_code: int | None = None,
    changed_files: list[str] | None = None,
    files_created: list[str] | None = None,
    files_modified: list[str] | None = None,
    actual_test_results: str = "",
    acceptance_criteria_status: list[dict] | None = None,
    known_limitations: list[str] | None = None,
    unimplemented_requirements: list[str] | None = None,
    evidence_references: list[str] | None = None,
    unresolved_items: list[str] | None = None,
    diff_summary: str = "",
    artifacts: list[str] | None = None,
    submitted_by: str = "antigravity",
    lease_token: str | None = None,
    idempotency_key: str | None = None,
    auto_enter_review: bool = True,
) -> dict:
    """Submit a module implementation (or revision) with evidence for independent review."""
    payload: dict = {
        "summary": summary,
        "tests_run": tests_run,
        "changed_files": changed_files or [],
        "unresolved_items": unresolved_items or [],
        "diff_summary": diff_summary,
        "artifacts": artifacts or [],
        "submitted_by": submitted_by,
        "auto_enter_review": auto_enter_review,
    }
    if files_created is not None:
        payload["files_created"] = files_created
    if files_modified is not None:
        payload["files_modified"] = files_modified
    if actual_test_results:
        payload["actual_test_results"] = actual_test_results
    if acceptance_criteria_status is not None:
        payload["acceptance_criteria_status"] = acceptance_criteria_status
    if known_limitations is not None:
        payload["known_limitations"] = known_limitations
    if unimplemented_requirements is not None:
        payload["unimplemented_requirements"] = unimplemented_requirements
    if evidence_references is not None:
        payload["evidence_references"] = evidence_references
    if exit_code is not None:
        payload["exit_code"] = exit_code
    if lease_token is not None:
        payload["lease_token"] = lease_token
    if idempotency_key is not None:
        payload["idempotency_key"] = idempotency_key
    return request("POST", f"/modules/{module_id}/submit", json=payload)


@mcp.tool()
def mcporch_submit_review(
    module_id: str,
    decision: str,
    submission_id: str | None = None,
    identified_issues: list[str] | None = None,
    missing_requirements: list[str] | None = None,
    failed_acceptance_criteria: list[str] | None = None,
    required_modifications: list[str] | None = None,
    correction_instructions: str = "",
    reviewer_notes: str = "",
    actor: str = "chatgpt",
) -> dict:
    """Submit a persistent review decision (approved, changes_needed, blocked) for a module."""
    payload: dict = {
        "decision": decision,
        "identified_issues": identified_issues or [],
        "missing_requirements": missing_requirements or [],
        "failed_acceptance_criteria": failed_acceptance_criteria or [],
        "required_modifications": required_modifications or [],
        "correction_instructions": correction_instructions,
        "reviewer_notes": reviewer_notes,
        "actor": actor,
    }
    if submission_id is not None:
        payload["submission_id"] = submission_id
    return request("POST", f"/modules/{module_id}/reviews", json=payload)


@mcp.tool()
def mcporch_get_review_history(module_id: str) -> dict:
    """Retrieve all submissions and review records for a module."""
    return request("GET", f"/modules/{module_id}/reviews")


@mcp.tool()
def mcporch_approve_module(
    module_id: str,
    reviewer_notes: str = "",
    actor: str = "chatgpt",
    complete_immediately: bool = False,
) -> dict:
    """Approve a module in review_needed state."""
    return request(
        "POST",
        f"/modules/{module_id}/approve",
        json={
            "reviewer_notes": reviewer_notes,
            "actor": actor,
            "complete_immediately": complete_immediately,
        },
    )


@mcp.tool()
def mcporch_get_execution_state(project_id: str) -> dict:
    """Retrieve current execution state for a project."""
    return request("GET", f"/projects/{project_id}/execution")


@mcp.tool()
def mcporch_get_pending_work(project_id: str) -> dict:
    """Retrieve pending review, correction, blocked, and next eligible work for a project."""
    return request("GET", f"/projects/{project_id}/pending-work")


@mcp.tool()
def mcporch_get_execution_history(
    project_id: str,
    phase_id: str | None = None,
    module_id: str | None = None,
    execution_attempt_id: str | None = None,
    limit: int = 200,
) -> dict:
    """Query persistent execution events and state transitions."""
    params: dict = {"limit": limit}
    if phase_id:
        params["phase_id"] = phase_id
    if module_id:
        params["module_id"] = module_id
    if execution_attempt_id:
        params["execution_attempt_id"] = execution_attempt_id
    return request("GET", f"/projects/{project_id}/history", params=params)


@mcp.tool()
def mcporch_record_execution_event(
    project_id: str,
    event_type: str,
    payload: dict | None = None,
    phase_id: str | None = None,
    module_id: str | None = None,
    execution_attempt_id: str | None = None,
    actor: str = "system",
) -> dict:
    """Record a persistent execution event for a project."""
    body: dict = {
        "event_type": event_type,
        "actor": actor,
        "payload": payload or {},
    }
    if phase_id is not None:
        body["phase_id"] = phase_id
    if module_id is not None:
        body["module_id"] = module_id
    if execution_attempt_id is not None:
        body["execution_attempt_id"] = execution_attempt_id
    return request("POST", f"/projects/{project_id}/events", json=body)


# ---------------------------------------------------------------------------
# Phase 2: Intelligent Project & Module Planning Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def mcporch_create_plan(
    project_id: str,
    project_requirements: str | None = None,
    functional_requirements: list | None = None,
    non_functional_requirements: list | None = None,
    technical_constraints: list[str] | None = None,
    architecture_decisions: list[str] | None = None,
    assumptions: list[str] | None = None,
    out_of_scope_requirements: list[str] | None = None,
    overall_acceptance_criteria: list[str] | None = None,
    phases: list[dict] | None = None,
    idempotency_key: str | None = None,
    auto_validate: bool = False,
) -> dict:
    """Create a structured, versioned development plan with phase and module decomposition."""
    payload: dict = {
        "functional_requirements": functional_requirements or [],
        "non_functional_requirements": non_functional_requirements or [],
        "technical_constraints": technical_constraints or [],
        "architecture_decisions": architecture_decisions or [],
        "assumptions": assumptions or [],
        "out_of_scope_requirements": out_of_scope_requirements or [],
        "overall_acceptance_criteria": overall_acceptance_criteria or [],
        "phases": phases or [],
        "auto_validate": auto_validate,
    }
    if project_requirements is not None:
        payload["project_requirements"] = project_requirements
    if idempotency_key is not None:
        payload["idempotency_key"] = idempotency_key
    return request("POST", f"/projects/{project_id}/plans", json=payload)


@mcp.tool()
def mcporch_get_plan(plan_id: str) -> dict:
    """Retrieve a structured project plan by plan ID."""
    return request("GET", f"/plans/{plan_id}")


@mcp.tool()
def mcporch_update_plan(
    plan_id: str,
    project_requirements: str | None = None,
    functional_requirements: list | None = None,
    non_functional_requirements: list | None = None,
    technical_constraints: list[str] | None = None,
    architecture_decisions: list[str] | None = None,
    assumptions: list[str] | None = None,
    out_of_scope_requirements: list[str] | None = None,
    overall_acceptance_criteria: list[str] | None = None,
    phases: list[dict] | None = None,
) -> dict:
    """Update a draft plan version (approved or superseded plans cannot be overwritten)."""
    payload = {
        k: v
        for k, v in {
            "project_requirements": project_requirements,
            "functional_requirements": functional_requirements,
            "non_functional_requirements": non_functional_requirements,
            "technical_constraints": technical_constraints,
            "architecture_decisions": architecture_decisions,
            "assumptions": assumptions,
            "out_of_scope_requirements": out_of_scope_requirements,
            "overall_acceptance_criteria": overall_acceptance_criteria,
            "phases": phases,
        }.items()
        if v is not None
    }
    return request("PATCH", f"/plans/{plan_id}", json=payload)


@mcp.tool()
def mcporch_validate_plan(plan_id: str) -> dict:
    """Run full structural, dependency, and requirement-coverage validation on a plan."""
    return request("POST", f"/plans/{plan_id}/validate")


@mcp.tool()
def mcporch_get_plan_validation(plan_id: str) -> dict:
    """Retrieve the latest validation results (valid, errors, warnings) for a plan."""
    return request("GET", f"/plans/{plan_id}/validation")


@mcp.tool()
def mcporch_get_plan_dependencies(plan_id: str) -> dict:
    """Retrieve the phase and module dependency graph and topological execution order for a plan."""
    return request("GET", f"/plans/{plan_id}/dependencies")


@mcp.tool()
def mcporch_get_requirement_coverage(plan_id: str) -> dict:
    """Retrieve requirements traceability matrix, uncovered requirements, and unlinked modules."""
    return request("GET", f"/plans/{plan_id}/requirements")


@mcp.tool()
def mcporch_get_plan_versions(project_id: str) -> list[dict]:
    """List all plan versions for a project in ascending version order."""
    return request("GET", f"/projects/{project_id}/plans")


@mcp.tool()
def mcporch_approve_plan(plan_id: str, approved_by: str = "user") -> dict:
    """Explicitly approve a validated plan, materialize its phases/modules, and mark the project ready."""
    return request("POST", f"/plans/{plan_id}/approve", json={"approved_by": approved_by})


@mcp.tool()
def mcporch_reject_plan(plan_id: str, reason: str = "Rejected by user", actor: str = "user") -> dict:
    """Reject a proposed plan with a reason."""
    return request("POST", f"/plans/{plan_id}/reject", json={"reason": reason, "actor": actor})


# ---------------------------------------------------------------------------
# Phase 3: ChatGPT Context Engine & Prompt Generation Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def mcporch_authorize_execution(project_id: str, authorized_by: str = "user") -> dict:
    """Explicitly authorize execution for a project that has an approved plan."""
    return request("POST", f"/projects/{project_id}/authorize", json={"authorized_by": authorized_by})


@mcp.tool()
def mcporch_set_project_conversation(
    project_id: str,
    conversation_id: str,
    conversation_url: str = "",
    actor: str = "user",
) -> dict:
    """Associate a specific ChatGPT conversation ID/URL with a project for same-conversation orchestration."""
    return request(
        "POST",
        f"/projects/{project_id}/conversation",
        json={"conversation_id": conversation_id, "conversation_url": conversation_url, "actor": actor},
    )


@mcp.tool()
def mcporch_build_module_context(project_id: str, module_id: str, max_chars: int = 24000) -> dict:
    """Build a complete, fingerprinted context package for a specific module from persisted project data."""
    return request(
        "GET",
        f"/projects/{project_id}/context",
        params={"module_id": module_id, "max_chars": max_chars},
    )


@mcp.tool()
def mcporch_get_context_summary(project_id: str, module_id: str | None = None, max_chars: int = 24000) -> dict:
    """Retrieve context summary (with fingerprint and omitted sections) for the next eligible or specified module."""
    params: dict = {"max_chars": max_chars}
    if module_id:
        params["module_id"] = module_id
    return request("GET", f"/projects/{project_id}/context", params=params)


@mcp.tool()
def mcporch_generate_implementation_prompt(
    module_id: str,
    actor: str = "system",
    ttl_seconds: int = 1800,
) -> dict:
    """Queue an implementation_prompt generation request for ChatGPT via the browser bridge."""
    return request(
        "POST",
        f"/modules/{module_id}/generate-prompt",
        json={"actor": actor, "ttl_seconds": ttl_seconds},
    )


@mcp.tool()
def mcporch_get_implementation_prompt(module_id: str) -> dict:
    """Retrieve generated implementation prompts for a module."""
    return request("GET", f"/modules/{module_id}/prompts")


@mcp.tool()
def mcporch_generate_correction_prompt(
    module_id: str,
    actor: str = "system",
    ttl_seconds: int = 1800,
) -> dict:
    """Queue a correction_prompt generation request for ChatGPT using review findings and submission evidence."""
    return request(
        "POST",
        f"/modules/{module_id}/generate-correction",
        json={"actor": actor, "ttl_seconds": ttl_seconds},
    )


@mcp.tool()
def mcporch_get_correction_prompt(module_id: str) -> dict:
    """Retrieve generated correction prompts (and implementation prompts) for a module."""
    return request("GET", f"/modules/{module_id}/prompts")


@mcp.tool()
def mcporch_get_prompt_history(project_id: str) -> dict:
    """Retrieve all generated prompts and bridge prompt-generation requests for a project."""
    return request("GET", f"/projects/{project_id}/prompt-history")


@mcp.tool()
def mcporch_get_bridge_request_status(request_id: str) -> dict:
    """Check the delivery/processing status of a prompt-generation bridge request."""
    return request("GET", f"/bridge/requests/{request_id}")


@mcp.tool()
def mcporch_retry_prompt_generation(request_id: str) -> dict:
    """Retry a failed or expired prompt-generation bridge request within bounded retry limits."""
    return request("POST", f"/bridge/requests/{request_id}/retry")


@mcp.tool()
def mcporch_cancel_prompt_generation(request_id: str) -> dict:
    """Cancel a pending or delivered prompt-generation bridge request."""
    return request("POST", f"/bridge/requests/{request_id}/cancel")


# ---------------------------------------------------------------------------
# Phase 4: Independent Review, Correction & Resubmission Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def mcporch_request_module_review(
    module_id: str,
    submission_id: str | None = None,
    actor: str = "system",
    ttl_seconds: int = 1800,
) -> dict:
    """Queue an independent ChatGPT review_request for a module in review_needed state."""
    payload: dict = {"actor": actor, "ttl_seconds": ttl_seconds}
    if submission_id is not None:
        payload["submission_id"] = submission_id
    return request("POST", f"/modules/{module_id}/request-review", json=payload)


@mcp.tool()
def mcporch_get_module_review(review_id: str) -> dict:
    """Retrieve a specific review record by review ID."""
    return request("GET", f"/reviews/{review_id}")


@mcp.tool()
def mcporch_get_module_review_history(module_id: str) -> dict:
    """Retrieve complete submission and extended review history for a module."""
    return request("GET", f"/modules/{module_id}/review-history")


@mcp.tool()
def mcporch_get_review_status(module_id: str) -> dict:
    """Retrieve current review status, retry budget, blocked reason, and latest correction status for a module."""
    return request("GET", f"/modules/{module_id}/review-status")


@mcp.tool()
def mcporch_get_pending_corrections(project_id: str) -> dict:
    """List modules in a project currently awaiting correction or fix execution."""
    return request("GET", f"/projects/{project_id}/pending-corrections")


@mcp.tool()
def mcporch_submit_correction(
    module_id: str,
    summary: str,
    tests_run: str = "",
    exit_code: int | None = None,
    changed_files: list[str] | None = None,
    evidence_references: list[str] | None = None,
    lease_token: str | None = None,
    idempotency_key: str | None = None,
) -> dict:
    """Submit a revised implementation after addressing review findings for re-review."""
    return mcporch_submit_module(
        module_id=module_id,
        summary=summary,
        tests_run=tests_run,
        exit_code=exit_code,
        changed_files=changed_files,
        evidence_references=evidence_references,
        lease_token=lease_token,
        idempotency_key=idempotency_key,
        auto_enter_review=True,
    )


@mcp.tool()
def mcporch_get_attempt_history(module_id: str) -> dict:
    """Retrieve all execution attempts, submissions, reviews, and prompts for a module."""
    return request("GET", f"/modules/{module_id}/attempt-history")


@mcp.tool()
def mcporch_get_acceptance_criteria_status(module_id: str) -> dict:
    """Retrieve per-criterion pass/fail/not_verified status for a module's latest review."""
    return request("GET", f"/modules/{module_id}/acceptance-criteria")


@mcp.tool()
def mcporch_get_blocked_modules(project_id: str) -> dict:
    """List all blocked modules in a project along with their blocking reasons."""
    return request("GET", f"/projects/{project_id}/blocked-modules")


@mcp.tool()
def mcporch_retry_module_review(module_id: str) -> dict:
    """Retry a failed or expired review request for a module in review_needed state."""
    return request("POST", f"/modules/{module_id}/retry-review")


# ---------------------------------------------------------------------------
# Phase 5: Autonomous Multi-Module Execution & Advancement Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def mcporch_start_project_execution(project_id: str, actor: str = "user") -> dict:
    """Start autonomous multi-module project execution (requires approved plan and explicit authorization)."""
    return request("POST", f"/projects/{project_id}/execution/start", json={"actor": actor})


@mcp.tool()
def mcporch_get_project_execution(project_id: str) -> dict:
    """Retrieve full autonomous execution status, module counts, active modules, and completion report."""
    return request("GET", f"/projects/{project_id}/execution")


@mcp.tool()
def mcporch_pause_project_execution(project_id: str, reason: str = "Paused by user") -> dict:
    """Pause autonomous project execution without discarding pending submissions or reviews."""
    return request("POST", f"/projects/{project_id}/execution/pause", json={"reason": reason})


@mcp.tool()
def mcporch_resume_project_execution(project_id: str, reason: str = "Resumed by user") -> dict:
    """Resume a paused autonomous project execution from its last persisted state."""
    return request("POST", f"/projects/{project_id}/execution/resume", json={"reason": reason})


@mcp.tool()
def mcporch_stop_project_execution(project_id: str, reason: str = "Stopped by user") -> dict:
    """Stop autonomous project execution, releasing active leases and preserving full history."""
    return request("POST", f"/projects/{project_id}/execution/stop", json={"reason": reason})


@mcp.tool()
def mcporch_get_next_execution_task(project_id: str, owner_id: str = "antigravity") -> dict:
    """Claim the next prompt_ready or fix_prompt_ready module for Antigravity execution."""
    return request("GET", f"/projects/{project_id}/execution/next", params={"owner_id": owner_id})


@mcp.tool()
def mcporch_get_execution_queue(project_id: str) -> dict:
    """Retrieve the bridge queue items associated with a project's autonomous execution."""
    return request("GET", f"/projects/{project_id}/execution/queue")


@mcp.tool()
def mcporch_get_project_completion_report(project_id: str) -> dict:
    """Verify final project completion conditions and retrieve the persisted completion report."""
    return request("GET", f"/projects/{project_id}/completion-report")


@mcp.tool()
def mcporch_get_orchestration_events(project_id: str, limit: int = 200) -> dict:
    """Retrieve idempotent orchestration events for a project."""
    return request("GET", f"/projects/{project_id}/execution/events", params={"limit": limit})


@mcp.tool()
def mcporch_get_blocked_execution(project_id: str) -> dict:
    """Retrieve blocked execution status, failure reason, and blocked modules for a project."""
    return request("GET", f"/projects/{project_id}/execution/blocked")


# ---------------------------------------------------------------------------
# Phase 7: Multi-Project Scheduler & Resource Management Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def mcporch_start_scheduler(worker_id: str = "scheduler-main") -> dict:
    """Start the global multi-project scheduler."""
    return request("POST", "/scheduler/start", json={"worker_id": worker_id})


@mcp.tool()
def mcporch_get_scheduler_status() -> dict:
    """Get global scheduler status, configuration, available concurrency slots, and resource metrics."""
    return request("GET", "/scheduler/status")


@mcp.tool()
def mcporch_pause_scheduler(reason: str = "Paused by operator") -> dict:
    """Pause the global scheduler so no new tasks are dispatched."""
    return request("POST", "/scheduler/pause", json={"reason": reason})


@mcp.tool()
def mcporch_resume_scheduler() -> dict:
    """Resume the paused global scheduler."""
    return request("POST", "/scheduler/resume")


@mcp.tool()
def mcporch_stop_scheduler() -> dict:
    """Stop the global scheduler cleanly while preserving persisted project executions."""
    return request("POST", "/scheduler/stop")


@mcp.tool()
def mcporch_run_scheduler_cycle(worker_id: str = "scheduler-main") -> dict:
    """Execute one atomic, resource-aware scheduling cycle across eligible projects."""
    return request("POST", "/scheduler/cycle", json={"worker_id": worker_id})


@mcp.tool()
def mcporch_get_scheduler_config() -> dict:
    """Retrieve persistent global scheduler configuration."""
    return request("GET", "/scheduler/config")


@mcp.tool()
def mcporch_update_scheduler_config(
    max_concurrent_projects: int | None = None,
    max_concurrent_active_tasks: int | None = None,
    max_active_tasks_per_project: int | None = None,
    max_bridge_concurrency: int | None = None,
    policy: str | None = None,
    default_priority: int | None = None,
) -> dict:
    """Update persistent global scheduler policy and concurrency limits."""
    payload = {
        k: v
        for k, v in {
            "max_concurrent_projects": max_concurrent_projects,
            "max_concurrent_active_tasks": max_concurrent_active_tasks,
            "max_active_tasks_per_project": max_active_tasks_per_project,
            "max_bridge_concurrency": max_bridge_concurrency,
            "policy": policy,
            "default_priority": default_priority,
        }.items()
        if v is not None
    }
    return request("PATCH", "/scheduler/config", json=payload)


@mcp.tool()
def mcporch_get_eligible_projects() -> dict:
    """List authorized projects eligible for scheduling."""
    return request("GET", "/scheduler/eligible-projects")


@mcp.tool()
def mcporch_get_scheduler_decisions(project_id: str | None = None, limit: int = 100) -> dict:
    """Retrieve auditable scheduling decisions (selected, delayed, skipped, throttled)."""
    params: dict = {"limit": limit}
    if project_id:
        params["project_id"] = project_id
    return request("GET", "/scheduler/decisions", params=params)


@mcp.tool()
def mcporch_get_scheduler_events(limit: int = 50) -> dict:
    """Retrieve scheduler runs and decision event history."""
    return request("GET", "/scheduler/events", params={"limit": limit})


@mcp.tool()
def mcporch_get_resource_metrics() -> dict:
    """Retrieve live CPU, memory, queue depth, and throttling evaluation."""
    return request("GET", "/scheduler/resources")


@mcp.tool()
def mcporch_get_queue_stats() -> dict:
    """Retrieve bridge queue statistics by status and kind."""
    return request("GET", "/scheduler/queue-stats")


@mcp.tool()
def mcporch_get_project_scheduling(project_id: str) -> dict:
    """Retrieve per-project scheduling priority and concurrency settings."""
    return request("GET", f"/projects/{project_id}/scheduling")


@mcp.tool()
def mcporch_update_project_scheduling(
    project_id: str,
    priority: int | None = None,
    max_active_tasks: int | None = None,
) -> dict:
    """Update a project's scheduling priority or per-project active task limit."""
    payload = {
        k: v
        for k, v in {"priority": priority, "max_active_tasks": max_active_tasks}.items()
        if v is not None
    }
    return request("PATCH", f"/projects/{project_id}/scheduling", json=payload)


# ---------------------------------------------------------------------------
# Phase 8: Native Brave CDP Browser Integration Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def mcporch_browser_discover(probe_version: bool = True) -> dict:
    """Discover installed browsers (Chrome, Edge, Brave, Firefox, Opera, Chromium), versions, and capabilities."""
    return request("GET", "/browser/discover", params={"probe_version": probe_version})


@mcp.tool()
def mcporch_browser_select(
    browser: str,
    connection_mode: str | None = None,
    executable_path: str | None = None,
) -> dict:
    """Select the active browser adapter (brave, chrome, edge, firefox, opera, chromium) and session mode."""
    payload: dict = {"browser": browser}
    if connection_mode is not None:
        payload["connection_mode"] = connection_mode
    if executable_path is not None:
        payload["executable_path"] = executable_path
    return request("POST", "/browser/select", json=payload)


@mcp.tool()
def mcporch_browser_get_status(auto_connect: bool = False) -> dict:
    """Get Brave CDP connection status, discovered profile, port, and tab counts."""
    return request("GET", "/browser/status", params={"auto_connect": auto_connect})


@mcp.tool()
def mcporch_browser_diagnostics() -> dict:
    """Retrieve cross-browser diagnostics, auth state, active bridge requests, and bound conversations."""
    return request("GET", "/browser/diagnostics")


@mcp.tool()
def mcporch_browser_open_login(url: str = "https://chatgpt.com") -> dict:
    """Open an interactive non-headless browser session at ChatGPT Web for manual user login."""
    return request("POST", "/browser/open-login", json={"url": url})


@mcp.tool()
def mcporch_browser_check_auth(target: str = "chatgpt.com") -> dict:
    """Check target ChatGPT Web authentication state (browser_not_running, target_not_found, login_required, challenge_required, authenticated, connection_error)."""
    return request("POST", "/browser/check-auth", json={"target": target})


@mcp.tool()
def mcporch_browser_list_tabs(
    url_contains: str | None = None,
    title_contains: str | None = None,
) -> dict:
    """List open tabs across all existing Brave browser contexts, optionally filtered by URL or title."""
    params: dict = {}
    if url_contains:
        params["url_contains"] = url_contains
    if title_contains:
        params["title_contains"] = title_contains
    return request("GET", "/browser/tabs", params=params)


@mcp.tool()
def mcporch_browser_get_active_tabs() -> dict:
    """List non-internal, active tabs in the connected Brave browser instance."""
    return request("GET", "/browser/active-tabs")


@mcp.tool()
def mcporch_browser_navigate(
    url: str,
    tab_index: int | None = None,
    url_match: str | None = None,
    wait_until: str = "domcontentloaded",
) -> dict:
    """Navigate an existing Brave tab (by tab_index or url_match) to an http(s):// URL."""
    payload: dict = {"url": url, "wait_until": wait_until}
    if tab_index is not None:
        payload["tab_index"] = tab_index
    if url_match is not None:
        payload["url_match"] = url_match
    return request("POST", "/browser/navigate", json=payload)


@mcp.tool()
def mcporch_browser_create_tab(url: str | None = None, context_index: int = 0) -> dict:
    """Create a new tab inside an existing Brave browser context without launching a new browser."""
    payload: dict = {"context_index": context_index}
    if url is not None:
        payload["url"] = url
    return request("POST", "/browser/tabs", json=payload)


@mcp.tool()
def mcporch_browser_get_page_content(
    tab_index: int | None = None,
    url_match: str | None = None,
    max_length: int = 20000,
) -> dict:
    """Read redacted text content from an existing Brave tab (treated as untrusted input)."""
    payload: dict = {"max_length": max_length}
    if tab_index is not None:
        payload["tab_index"] = tab_index
    if url_match is not None:
        payload["url_match"] = url_match
    return request("POST", "/browser/page-content", json=payload)


@mcp.tool()
def mcporch_browser_inspect_dom(
    selector: str,
    tab_index: int | None = None,
    url_match: str | None = None,
    limit: int = 25,
) -> dict:
    """Inspect matching DOM elements in an existing Brave tab with sensitive attribute redaction."""
    payload: dict = {"selector": selector, "limit": limit}
    if tab_index is not None:
        payload["tab_index"] = tab_index
    if url_match is not None:
        payload["url_match"] = url_match
    return request("POST", "/browser/inspect-dom", json=payload)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()

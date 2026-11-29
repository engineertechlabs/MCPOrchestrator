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


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()

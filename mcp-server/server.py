import os
import httpx
from mcp.server.fastmcp import FastMCP

BASE = (os.environ.get("MCPORCH_URL") or os.environ.get("DEVPILOT_URL") or "http://127.0.0.1:18421").rstrip("/")
API_TOKEN = (os.environ.get("MCPORCH_API_TOKEN") or os.environ.get("DEVPILOT_API_TOKEN") or "").strip()
mcp = FastMCP("mcporchestrator")


def request(method: str, path: str, **kwargs):
    headers = dict(kwargs.pop("headers", {}) or {})
    if API_TOKEN:
        headers["X-DevPilot-Token"] = API_TOKEN
    with httpx.Client(timeout=30) as client:
        response = client.request(method, f"{BASE}{path}", headers=headers, **kwargs)
        if response.is_error:
            detail = response.text[:500]
            raise RuntimeError(f"MCPOrchestrator backend {response.status_code} on {method} {path}: {detail}")
        return response.json()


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
def mcporch_get_task() -> dict:
    """Lease the next task planned by ChatGPT. Returns its plan, criteria, retry guidance and lease token."""
    return request("GET", "/agent/next")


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
) -> dict:
    """Submit implementation summary and test evidence for independent ChatGPT verification."""
    return request("POST", "/agent/report", json={
        "task_id": task_id,
        "lease_token": lease_token,
        "summary": summary,
        "tests": tests,
        "changed_files": changed_files or [],
        "unresolved": unresolved or [],
    })


if __name__ == "__main__":
    mcp.run()

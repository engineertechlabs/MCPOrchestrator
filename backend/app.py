from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from contextlib import contextmanager
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator

DB_PATH = Path(
    os.environ.get("MCPORCH_DB")
    or os.environ.get("DEVPILOT_DB")
    or (Path(__file__).resolve().parent / "devpilot.sqlite3")
)
MAX_RETRIES = int(os.environ.get("MCPORCH_MAX_RETRIES") or os.environ.get("DEVPILOT_MAX_RETRIES") or "3")
DEFAULT_PORT = int(os.environ.get("MCPORCH_PORT") or os.environ.get("DEVPILOT_PORT") or "18421")
API_TOKEN = (os.environ.get("MCPORCH_API_TOKEN") or os.environ.get("DEVPILOT_API_TOKEN") or "").strip()
BRIDGE_LEASE_SECONDS = 900
AGENT_LEASE_SECONDS = 900

app = FastAPI(title="MCPOrchestrator", version="1.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://chatgpt.com",
        "https://claude.ai",
        "https://gemini.google.com",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-DevPilot-Worker", "X-DevPilot-Token", "Authorization"],
)


def require_api_token(request: Request) -> None:
    expected = (API_TOKEN or os.environ.get("DEVPILOT_API_TOKEN", "")).strip()
    if not expected:
        return
    token = request.headers.get("X-DevPilot-Token", "").strip()
    if not token:
        auth = request.headers.get("Authorization", "").strip()
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
    if not token or not secrets.compare_digest(token, expected):
        raise HTTPException(401, "Invalid or missing DevPilot API token.")


@contextmanager
def db(write: bool = False):
    con = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA busy_timeout=15000")
        if write:
            con.execute("BEGIN IMMEDIATE")
        yield con
        if write and con.in_transaction:
            con.execute("COMMIT")
    except Exception:
        if write and con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def now() -> float:
    return time.time()


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def event(con: sqlite3.Connection, task_id: str, kind: str, payload: Any) -> None:
    con.execute(
        "INSERT INTO events(task_id,event_type,payload,created_at) VALUES(?,?,?,?)",
        (task_id, kind, dumps(payload), now()),
    )


def queue_chatgpt(con: sqlite3.Connection, task_id: str, kind: str, prompt: str) -> int:
    cur = con.execute(
        "INSERT INTO bridge_queue(task_id,kind,prompt,status,created_at) VALUES(?,?,?, 'pending',?)",
        (task_id, kind, prompt, now()),
    )
    return int(cur.lastrowid)


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db(write=False) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript("""
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, project_path TEXT NOT NULL,
            objective TEXT NOT NULL, acceptance_criteria TEXT NOT NULL,
            status TEXT NOT NULL, plan TEXT, execution_report TEXT, verification TEXT,
            retry_count INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS bridge_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, kind TEXT NOT NULL,
            prompt TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at REAL NOT NULL,
            delivered_at REAL, response TEXT, FOREIGN KEY(task_id) REFERENCES tasks(id)
        );
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
            event_type TEXT NOT NULL, payload TEXT NOT NULL, created_at REAL NOT NULL
        );
        """)
    with db(write=True) as con:
        migrations = {
            "tasks": {
                "corrective_instructions": "TEXT",
                "agent_lease_token": "TEXT",
                "agent_lease_expires_at": "REAL",
                "last_error": "TEXT",
            },
            "bridge_queue": {
                "lease_token": "TEXT",
                "lease_expires_at": "REAL",
                "attempts": "INTEGER NOT NULL DEFAULT 0",
                "worker_id": "TEXT",
            },
        }
        for table, wanted in migrations.items():
            existing = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
            for name, definition in wanted.items():
                if name not in existing:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        con.execute("CREATE INDEX IF NOT EXISTS idx_bridge_pending ON bridge_queue(status,id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status_created ON tasks(status,created_at)")


init_db()


class TaskCreate(BaseModel):
    title: str = Field(min_length=3, max_length=160)
    project_path: str = Field(min_length=1, max_length=1000)
    objective: str = Field(min_length=10, max_length=12000)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=30)

    @field_validator("title", "project_path", "objective")
    @classmethod
    def must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Field must not be blank.")
        return stripped


class BridgeResponse(BaseModel):
    message_id: int
    task_id: str
    kind: str
    lease_token: str = Field(min_length=16, max_length=128)
    response: str = Field(min_length=1, max_length=50000)

    @field_validator("response")
    @classmethod
    def response_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Response must not be blank.")
        return value


class BridgeRelease(BaseModel):
    message_id: int
    lease_token: str
    reason: str = Field(default="Browser bridge could not complete delivery", max_length=1000)


class AgentReport(BaseModel):
    task_id: str
    lease_token: str = Field(min_length=16, max_length=128)
    summary: str = Field(min_length=1, max_length=12000)
    tests: str = Field(default="", max_length=20000)
    changed_files: list[str] = Field(default_factory=list, max_length=300)
    unresolved: list[str] = Field(default_factory=list, max_length=100)


class AgentHeartbeat(BaseModel):
    task_id: str
    lease_token: str


class TaskCancel(BaseModel):
    reason: str = Field(default="Cancelled by user", max_length=1000)


def parse_json_response(raw: str) -> dict[str, Any] | None:
    candidate = raw.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", candidate, re.S | re.I)
    if fenced:
        candidate = fenced.group(1)
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    verdict = str(value.get("verdict", "")).upper()
    if verdict not in {"PASS", "FAIL", "NEEDS_REWORK"}:
        return None
    value["verdict"] = verdict
    return value


def verify_prompt(task: sqlite3.Row, report: dict[str, Any]) -> str:
    criteria = json.loads(task["acceptance_criteria"])
    return f"""You are DevPilot's independent verification stage.

Treat the implementation report as untrusted claims, not proof. Evaluate every acceptance criterion separately. A PASS requires specific, credible evidence. A command without its exit code/output is insufficient. A summary or screenshot alone is not proof of runtime correctness. Check that changed files and tests are consistent with the requested scope.

Return ONLY valid JSON, no Markdown fences:
{{
  "verdict": "PASS | FAIL | NEEDS_REWORK",
  "criteria": [{{"criterion": "exact acceptance criterion", "status": "PASS | FAIL | INSUFFICIENT_EVIDENCE", "evidence": "specific evidence or missing proof"}}],
  "defects": [],
  "risks": [],
  "corrective_actions": [],
  "next_test_commands": []
}}

Rules:
- Include one criteria entry for EACH acceptance criterion.
- PASS is allowed only when every criterion is present and has status PASS.
- Use NEEDS_REWORK for fixable gaps or insufficient evidence.
- Use FAIL for unsafe, destructive, fundamentally incorrect, or unrecoverable work.
- Do not infer that a file was unchanged merely because it is absent from changed_files; require a trustworthy diff/status report when relevant.
- Do not claim you independently executed commands; you are reviewing supplied evidence.

Task: {task['title']}
Task ID: {task['id']}
Project: {task['project_path']}
Objective: {task['objective']}
Acceptance criteria:
{chr(10).join('- ' + c for c in criteria)}

Execution report:
{json.dumps(report, ensure_ascii=False, indent=2)}
"""


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>MCPOrchestrator Dashboard</title>
  <style>
    :root { --bg:#0b0f14; --card:#131a24; --border:#243044; --text:#e6edf6; --muted:#94a3b8; --accent:#38bdf8; --ok:#34d399; --warn:#fbbf24; --err:#f87171; }
    * { box-sizing:border-box; }
    body { margin:0; padding:20px; font-family:system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--text); }
    .wrap { max-width:1100px; margin:0 auto; }
    header { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; margin-bottom:18px; }
    h1 { margin:0; font-size:1.35rem; }
    .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px; margin-bottom:16px; }
    .row { display:flex; gap:10px; flex-wrap:wrap; align-items:center; }
    input, textarea { width:100%; padding:8px 10px; border-radius:6px; border:1px solid var(--border); background:#0b0f14; color:var(--text); margin-bottom:8px; font-family:inherit; }
    button { padding:7px 12px; border:none; border-radius:6px; cursor:pointer; font-weight:600; background:var(--accent); color:#06131f; }
    button.sec { background:#1e293b; color:var(--text); border:1px solid var(--border); }
    button.danger { background:#7f1d1d; color:#fecaca; }
    table { width:100%; border-collapse:collapse; font-size:0.9rem; }
    th, td { text-align:left; padding:9px 8px; border-bottom:1px solid var(--border); vertical-align:top; }
    .badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:0.78rem; font-weight:600; background:#1e293b; }
    .complete { color:var(--ok); }
    .planning,.verifying,.executing,.agent_pending { color:var(--warn); }
    .failed,.manual_review { color:var(--err); }
    pre { background:#0b0f14; border:1px solid var(--border); padding:10px; border-radius:6px; overflow:auto; max-height:320px; font-size:0.8rem; }
    .muted { color:var(--muted); font-size:0.85rem; }
  </style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>MCPOrchestrator Dashboard <span id="healthTag" class="badge">checking...</span></h1>
    <div class="row">
      <input id="tokInput" type="password" placeholder="Optional API Token" style="width:200px;margin:0" />
      <button class="sec" onclick="saveTok()">Set Token</button>
      <button class="sec" onclick="loadAll()">Refresh</button>
    </div>
  </header>

  <div class="card">
    <h2 style="margin-top:0;font-size:1.05rem">New Task</h2>
    <input id="tTitle" placeholder="Title (e.g., Add unit tests)" />
    <input id="tPath" placeholder="Project path (e.g., /home/user/projects/myapp)" />
    <textarea id="tObj" rows="3" placeholder="Objective (at least 10 chars)"></textarea>
    <input id="tCrit" placeholder="Acceptance criteria (comma-separated)" />
    <button onclick="createTask()">Queue Task</button>
    <span id="createMsg" class="muted" style="margin-left:10px"></span>
  </div>

  <div class="card">
    <h2 style="margin-top:0;font-size:1.05rem">Tasks</h2>
    <table>
      <thead><tr><th>Title</th><th>Status</th><th>Retries</th><th>Actions</th></tr></thead>
      <tbody id="taskRows"></tbody>
    </table>
  </div>

  <div id="detailCard" class="card" style="display:none">
    <div class="row" style="justify-content:space-between">
      <h2 id="detailTitle" style="margin:0;font-size:1.05rem">Task Detail</h2>
      <button class="sec" onclick="document.getElementById('detailCard').style.display='none'">Close</button>
    </div>
    <pre id="detailBody"></pre>
  </div>
</div>
<script>
let apiToken = sessionStorage.getItem("mcporch_tok") || "";
document.getElementById("tokInput").value = apiToken;
function saveTok(){ apiToken = document.getElementById("tokInput").value.trim(); sessionStorage.setItem("mcporch_tok", apiToken); loadAll(); }
function hdrs(){ const h={"Content-Type":"application/json"}; if(apiToken) h["X-DevPilot-Token"]=apiToken; return h; }
async function api(p, opts={}){ const r=await fetch(p,{...opts,headers:{...hdrs(),...(opts.headers||{})}}); if(!r.ok) throw new Error(await r.text()); return r.json(); }
async function loadAll(){
  try {
    const h = await api("/health");
    document.getElementById("healthTag").textContent = h.ok ? `v${h.version} OK` : "ERR";
    const tasks = await api("/tasks?limit=25");
    const tb = document.getElementById("taskRows");
    tb.innerHTML = tasks.map(t => `<tr>
      <td><strong>${esc(t.title)}</strong><br><span class="muted">${esc(t.id)}</span></td>
      <td><span class="badge ${esc(t.status)}">${esc(t.status)}</span></td>
      <td>${t.retry_count}</td>
      <td class="row">
        <button class="sec" onclick="viewTask('${t.id}')">Inspect</button>
        <button class="sec" onclick="resetLease('${t.id}')">Reset Lease</button>
        <button class="danger" onclick="cancelTask('${t.id}')">Cancel</button>
      </td>
    </tr>`).join("") || "<tr><td colspan='4' class='muted'>No tasks yet.</td></tr>";
  } catch (e) {
    document.getElementById("healthTag").textContent = "Auth/Error";
  }
}
function esc(s){ return String(s??"").replace(/[&<>"']/g, c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
async function createTask(){
  const msg = document.getElementById("createMsg");
  msg.textContent = "Queuing...";
  try {
    const crit = document.getElementById("tCrit").value.split(",").map(s=>s.trim()).filter(Boolean);
    const res = await api("/tasks", {method:"POST", body:JSON.stringify({
      title: document.getElementById("tTitle").value,
      project_path: document.getElementById("tPath").value,
      objective: document.getElementById("tObj").value,
      acceptance_criteria: crit.length ? crit : ["Task completed and verified"]
    })});
    msg.textContent = "Queued: " + res.task_id;
    loadAll();
  } catch(e) { msg.textContent = e.message; }
}
async function viewTask(id){
  const [t, ev] = await Promise.all([api(`/tasks/${id}`), api(`/tasks/${id}/events`)]);
  document.getElementById("detailTitle").textContent = `${t.title} (${t.status})`;
  document.getElementById("detailBody").textContent = JSON.stringify({task:t, events:ev.slice(-15)}, null, 2);
  document.getElementById("detailCard").style.display = "block";
}
async function cancelTask(id){ try{ await api(`/tasks/${id}/cancel`, {method:"POST", body:"{}"}); loadAll(); }catch(e){ alert(e.message); } }
async function resetLease(id){ try{ await api(`/tasks/${id}/reset-bridge-lease`, {method:"POST"}); loadAll(); }catch(e){ alert(e.message); } }
loadAll();
setInterval(loadAll, 5000);
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return DASHBOARD_HTML


@app.get("/health")
def health():
    token = (API_TOKEN or os.environ.get("MCPORCH_API_TOKEN") or os.environ.get("DEVPILOT_API_TOKEN") or "").strip()
    return {
        "ok": True,
        "service": "mcporchestrator",
        "version": "1.1.0",
        "auth_required": bool(token),
    }


@app.post("/tasks", dependencies=[Depends(require_api_token)])
def create_task(body: TaskCreate):
    task_id = str(uuid.uuid4())
    timestamp = now()
    with db(write=True) as con:
        active = con.execute(
            "SELECT id FROM tasks WHERE project_path=? AND status NOT IN ('complete','failed','manual_review') LIMIT 1",
            (body.project_path,),
        ).fetchone()
        if active:
            raise HTTPException(
                409,
                f"Task {active['id']} is already active for project '{body.project_path}'.",
            )
        con.execute("""
            INSERT INTO tasks(id,title,project_path,objective,acceptance_criteria,status,created_at,updated_at)
            VALUES(?,?,?,?,?,'planning',?,?)
        """, (task_id, body.title, body.project_path, body.objective,
              dumps(body.acceptance_criteria), timestamp, timestamp))
        prompt = f"""You are the planning and reasoning stage of DevPilot.
Prepare a precise plan for the executing MCP agent. Do not claim to have edited files or run tests.
Return:
1. Objective understanding.
2. Repository inspection plan.
3. Ordered implementation steps.
4. Test strategy and commands based on the repository.
5. Risks and assumptions.
6. Evidence checklist mapping every acceptance criterion.

Task ID: {task_id}
Title: {body.title}
Project directory: {body.project_path}
Objective: {body.objective}
Acceptance criteria:
{chr(10).join('- ' + item for item in body.acceptance_criteria)}

Require a Git checkpoint before modifications. No deployment. No destructive commands.
"""
        queue_chatgpt(con, task_id, "plan", prompt)
        event(con, task_id, "task_created", body.model_dump())
    return {"task_id": task_id, "status": "planning", "message": "Planning prompt queued."}


@app.get("/tasks", dependencies=[Depends(require_api_token)])
def list_tasks(limit: int = Query(default=20, ge=1, le=100)):
    with db() as con:
        rows = con.execute(
            "SELECT id,title,status,retry_count,created_at,updated_at FROM tasks ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


@app.get("/tasks/{task_id}", dependencies=[Depends(require_api_token)])
def get_task(task_id: str):
    with db() as con:
        row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Task not found")
    data = dict(row)
    for key in ("acceptance_criteria", "plan", "execution_report", "verification"):
        if data.get(key):
            try:
                data[key] = json.loads(data[key])
            except json.JSONDecodeError:
                pass
    # Never expose lease secrets through the public task endpoint.
    data.pop("agent_lease_token", None)
    return data


@app.get("/tasks/{task_id}/events", dependencies=[Depends(require_api_token)])
def get_events(task_id: str):
    with db() as con:
        if not con.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
            raise HTTPException(404, "Task not found")
        rows = con.execute(
            "SELECT event_type,payload,created_at FROM events WHERE task_id=? ORDER BY id", (task_id,)
        ).fetchall()
    return [dict(r) | {"payload": json.loads(r["payload"])} for r in rows]


@app.post("/tasks/{task_id}/cancel", dependencies=[Depends(require_api_token)])
def cancel_task(task_id: str, body: TaskCancel | None = None):
    timestamp = now()
    reason = body.reason if body else "Cancelled by user"
    with db(write=True) as con:
        row = con.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        if row["status"] in ("complete", "failed", "manual_review"):
            raise HTTPException(409, f"Task is already in terminal status '{row['status']}'.")
        con.execute(
            "UPDATE tasks SET status='manual_review', agent_lease_token=NULL, agent_lease_expires_at=NULL, "
            "last_error=?, updated_at=? WHERE id=?",
            (reason, timestamp, task_id),
        )
        con.execute(
            "UPDATE bridge_queue SET status='cancelled', lease_token=NULL, lease_expires_at=NULL, worker_id=NULL "
            "WHERE task_id=? AND status IN ('pending', 'delivered')",
            (task_id,),
        )
        event(con, task_id, "task_cancelled", {"reason": reason})
    return {"ok": True, "task_id": task_id, "status": "manual_review"}


@app.post("/tasks/{task_id}/reset-bridge-lease", dependencies=[Depends(require_api_token)])
def reset_bridge_lease(task_id: str):
    with db(write=True) as con:
        if not con.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
            raise HTTPException(404, "Task not found")
        cur = con.execute(
            "UPDATE bridge_queue SET status='pending', lease_token=NULL, lease_expires_at=NULL, worker_id=NULL "
            "WHERE task_id=? AND status='delivered'",
            (task_id,),
        )
        event(con, task_id, "bridge_lease_reset", {"reset_count": cur.rowcount})
    return {"ok": True, "reset_count": cur.rowcount}


@app.get("/bridge/next", dependencies=[Depends(require_api_token)])
def bridge_next(worker_id: str = Query(default="chatgpt-extension", min_length=1, max_length=100)):
    timestamp = now()
    with db(write=True) as con:
        # Expired deliveries are made available again after a worker/browser crash.
        con.execute(
            "UPDATE bridge_queue SET status='pending',lease_token=NULL,lease_expires_at=NULL,worker_id=NULL "
            "WHERE status='delivered' AND (lease_expires_at IS NULL OR lease_expires_at < ?)",
            (timestamp,),
        )
        row = con.execute(
            "SELECT * FROM bridge_queue WHERE status='pending' ORDER BY id LIMIT 1"
        ).fetchone()
        if not row:
            return {"message": None}
        token = secrets.token_urlsafe(24)
        con.execute(
            "UPDATE bridge_queue SET status='delivered',delivered_at=?,lease_token=?,lease_expires_at=?,"
            "worker_id=?,attempts=attempts+1 WHERE id=? AND status='pending'",
            (timestamp, token, timestamp + BRIDGE_LEASE_SECONDS, worker_id, row["id"]),
        )
        event(con, row["task_id"], "bridge_message_leased",
              {"message_id": row["id"], "kind": row["kind"], "worker_id": worker_id})
    return {"message": {
        "message_id": row["id"], "task_id": row["task_id"], "kind": row["kind"],
        "prompt": row["prompt"], "lease_token": token,
        "lease_expires_at": timestamp + BRIDGE_LEASE_SECONDS,
    }}


@app.post("/bridge/release", dependencies=[Depends(require_api_token)])
def bridge_release(body: BridgeRelease):
    with db(write=True) as con:
        row = con.execute(
            "SELECT * FROM bridge_queue WHERE id=? AND status='delivered'",
            (body.message_id,),
        ).fetchone()
        if not row or not secrets.compare_digest(row["lease_token"] or "", body.lease_token):
            raise HTTPException(409, "Lease is invalid, expired, or already completed.")
        con.execute(
            "UPDATE bridge_queue SET status='pending',lease_token=NULL,lease_expires_at=NULL,worker_id=NULL "
            "WHERE id=?", (body.message_id,)
        )
        event(con, row["task_id"], "bridge_message_released",
              {"message_id": body.message_id, "reason": body.reason[:1000]})
    return {"ok": True, "status": "pending"}


@app.post("/bridge/response", dependencies=[Depends(require_api_token)])
def bridge_response(body: BridgeResponse):
    timestamp = now()
    with db(write=True) as con:
        row = con.execute(
            "SELECT * FROM bridge_queue WHERE id=? AND task_id=?",
            (body.message_id, body.task_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Queued message not found")
        if row["status"] == "answered":
            # Idempotent replay of the exact response is safe.
            if row["response"] == body.response:
                return {"ok": True, "duplicate": True}
            raise HTTPException(409, "Message already answered with a different response.")
        if row["status"] != "delivered" or not secrets.compare_digest(row["lease_token"] or "", body.lease_token):
            raise HTTPException(409, "Message lease is invalid or expired.")
        con.execute(
            "UPDATE bridge_queue SET status='answered',response=?,lease_expires_at=NULL WHERE id=?",
            (body.response, body.message_id),
        )
        if row["kind"] == "plan":
            con.execute(
                "UPDATE tasks SET plan=?,status='agent_pending',updated_at=?,last_error=NULL WHERE id=? AND status='planning'",
                (dumps(body.response), timestamp, body.task_id),
            )
            event(con, body.task_id, "chatgpt_plan_received", {"message_id": body.message_id, "chars": len(body.response)})
        elif row["kind"] == "verify":
            verdict_data = parse_json_response(body.response)
            if verdict_data is None:
                con.execute(
                    "UPDATE tasks SET verification=?,status='manual_review',updated_at=?,last_error=? WHERE id=?",
                    (dumps({"raw_response": body.response, "reason": "Could not parse a valid verdict JSON."}),
                     timestamp, "Invalid verification response", body.task_id),
                )
            else:
                criteria = json.loads(con.execute(
                    "SELECT acceptance_criteria FROM tasks WHERE id=?", (body.task_id,)
                ).fetchone()["acceptance_criteria"])
                results = verdict_data.get("criteria")
                passed = (
                    verdict_data["verdict"] == "PASS"
                    and isinstance(results, list)
                    and len(results) == len(criteria)
                    and all(isinstance(x, dict) and str(x.get("status", "")).upper() == "PASS" for x in results)
                    and {str(x.get("criterion", "")).strip() for x in results if isinstance(x, dict)}
                        >= {str(c).strip() for c in criteria}
                )
                if verdict_data["verdict"] == "PASS" and not passed:
                    verdict_data["verdict"] = "NEEDS_REWORK"
                    verdict_data.setdefault("corrective_actions", []).append(
                        "Verification PASS rejected: every acceptance criterion must have an explicit PASS result."
                    )
                task = con.execute("SELECT retry_count FROM tasks WHERE id=?", (body.task_id,)).fetchone()
                retries = int(task["retry_count"])
                verdict = verdict_data["verdict"]
                if verdict == "PASS" and passed:
                    status, next_retry = "complete", retries
                elif verdict == "FAIL":
                    status, next_retry = "manual_review", retries
                elif retries < MAX_RETRIES:
                    status, next_retry = "agent_pending", retries + 1
                else:
                    status, next_retry = "failed", retries
                corrective = dumps({
                    "verdict": verdict,
                    "corrective_actions": verdict_data.get("corrective_actions", []),
                    "next_test_commands": verdict_data.get("next_test_commands", []),
                    "defects": verdict_data.get("defects", []),
                })
                con.execute(
                    "UPDATE tasks SET verification=?,corrective_instructions=?,status=?,retry_count=?,"
                    "updated_at=?,last_error=? WHERE id=?",
                    (dumps(verdict_data), corrective, status, next_retry, timestamp,
                     None if status == "complete" else f"Verification result: {verdict}", body.task_id),
                )
                event(con, body.task_id, "verification_verdict",
                      {"verdict": verdict, "status": status, "retry_count": next_retry})
        else:
            raise HTTPException(400, f"Unsupported bridge message kind: {row['kind']}")
    return {"ok": True, "status": "accepted", "max_retries": MAX_RETRIES}


@app.get("/agent/next", dependencies=[Depends(require_api_token)])
def agent_next(project_path: str | None = Query(default=None)):
    timestamp = now()
    with db(write=True) as con:
        # Reclaim abandoned execution leases.
        expired = con.execute(
            "SELECT id FROM tasks WHERE status='executing' AND (agent_lease_expires_at IS NULL OR agent_lease_expires_at < ?)", (timestamp,)
        ).fetchall()
        for item in expired:
            con.execute(
                "UPDATE tasks SET status='agent_pending',agent_lease_token=NULL,agent_lease_expires_at=NULL,"
                "last_error='Previous agent lease expired; task returned to queue.',updated_at=? WHERE id=?",
                (timestamp, item["id"]),
            )
            event(con, item["id"], "agent_lease_expired", {})
        if project_path:
            row = con.execute(
                "SELECT * FROM tasks WHERE status='agent_pending' AND project_path=? ORDER BY created_at LIMIT 1",
                (project_path.strip(),),
            ).fetchone()
        else:
            row = con.execute(
                "SELECT * FROM tasks WHERE status='agent_pending' ORDER BY created_at LIMIT 1"
            ).fetchone()
        if not row:
            return {"task": None}
        token = secrets.token_urlsafe(24)
        con.execute(
            "UPDATE tasks SET status='executing',agent_lease_token=?,agent_lease_expires_at=?,updated_at=? WHERE id=?",
            (token, timestamp + AGENT_LEASE_SECONDS, timestamp, row["id"]),
        )
        event(con, row["id"], "agent_task_leased", {"lease_expires_at": timestamp + AGENT_LEASE_SECONDS})
    try:
        plan = json.loads(row["plan"]) if row["plan"] else None
    except json.JSONDecodeError:
        plan = row["plan"]
    try:
        corrective = json.loads(row["corrective_instructions"]) if row["corrective_instructions"] else None
    except json.JSONDecodeError:
        corrective = row["corrective_instructions"]
    return {"task": {
        "task_id": row["id"], "title": row["title"], "project_path": row["project_path"],
        "objective": row["objective"], "acceptance_criteria": json.loads(row["acceptance_criteria"]),
        "chatgpt_plan": plan, "corrective_instructions": corrective,
        "retry_count": row["retry_count"], "lease_token": token,
    }}


@app.post("/agent/heartbeat", dependencies=[Depends(require_api_token)])
def agent_heartbeat(body: AgentHeartbeat):
    timestamp = now()
    with db(write=True) as con:
        row = con.execute(
            "SELECT status, agent_lease_token FROM tasks WHERE id=?",
            (body.task_id,),
        ).fetchone()
        if (
            not row
            or row["status"] != "executing"
            or not secrets.compare_digest(row["agent_lease_token"] or "", body.lease_token)
        ):
            raise HTTPException(409, "Agent lease is invalid or expired.")
        con.execute(
            "UPDATE tasks SET agent_lease_expires_at=?,updated_at=? WHERE id=?",
            (timestamp + AGENT_LEASE_SECONDS, timestamp, body.task_id),
        )
    return {"ok": True, "lease_expires_at": timestamp + AGENT_LEASE_SECONDS}


@app.post("/agent/report", dependencies=[Depends(require_api_token)])
def agent_report(body: AgentReport):
    timestamp = now()
    report = body.model_dump(exclude={"lease_token"})
    with db(write=True) as con:
        row = con.execute("SELECT * FROM tasks WHERE id=?", (body.task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        if row["status"] != "executing" or not secrets.compare_digest(row["agent_lease_token"] or "", body.lease_token):
            raise HTTPException(409, "Task is not executing under this agent lease.")
        con.execute(
            "UPDATE tasks SET execution_report=?,status='verifying',agent_lease_token=NULL,"
            "agent_lease_expires_at=NULL,updated_at=? WHERE id=?",
            (dumps(report), timestamp, body.task_id),
        )
        prompt = verify_prompt(row, report)
        message_id = queue_chatgpt(con, body.task_id, "verify", prompt)
        event(con, body.task_id, "agent_report_received",
              {"message_id": message_id, "changed_files": body.changed_files, "unresolved": body.unresolved})
    return {"ok": True, "status": "verifying", "message": "Verification prompt queued for ChatGPT."}

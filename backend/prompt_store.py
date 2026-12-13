from __future__ import annotations

import json
import secrets
import sqlite3
import time
import uuid
from typing import Any

from backend import context_engine as ctx_eng
from backend import prompt_engine as peng
from backend import project_store as pstore
from backend.state_machine import (
    TERMINAL_PROJECT_STATUSES,
    ModuleState,
    ProjectStatus,
)

DEFAULT_BRIDGE_REQUEST_TTL_SECONDS = 1800
DEFAULT_MAX_GENERATION_RETRIES = 3


def _now() -> float:
    return time.time()


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def init_prompt_schema(con: sqlite3.Connection) -> None:
    """Non-destructively extend projects, bridge_queue, and create generated_prompts."""
    proj_cols = {r["name"] for r in con.execute("PRAGMA table_info(projects)")}
    proj_migrations = {
        "conversation_id": "TEXT",
        "conversation_url": "TEXT",
        "execution_authorized": "INTEGER NOT NULL DEFAULT 0",
        "authorized_by": "TEXT",
        "authorized_at": "REAL",
    }
    for col, definition in proj_migrations.items():
        if col not in proj_cols:
            con.execute(f"ALTER TABLE projects ADD COLUMN {col} {definition}")

    bq_cols = {r["name"] for r in con.execute("PRAGMA table_info(bridge_queue)")}
    if "request_id" not in bq_cols:
        # Preserve all existing rows while making task_id nullable for project/module orchestration messages.
        con.executescript(
            """
            CREATE TABLE bridge_queue_v3 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT,
                kind TEXT NOT NULL,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at REAL NOT NULL,
                delivered_at REAL,
                response TEXT,
                lease_token TEXT,
                lease_expires_at REAL,
                attempts INTEGER NOT NULL DEFAULT 0,
                worker_id TEXT,
                progress_stage TEXT,
                progress_chars INTEGER NOT NULL DEFAULT 0,
                progress_detail TEXT,
                progress_updated_at REAL,
                request_id TEXT,
                project_id TEXT,
                plan_id TEXT,
                plan_version INTEGER,
                phase_id TEXT,
                module_id TEXT,
                prompt_type TEXT,
                context_fingerprint TEXT,
                correlation_id TEXT,
                conversation_id TEXT,
                expires_at REAL,
                last_error TEXT,
                max_retries INTEGER NOT NULL DEFAULT 3,
                parsed_response_json TEXT,
                raw_response TEXT
            );
            INSERT INTO bridge_queue_v3(
                id, task_id, kind, prompt, status, created_at, delivered_at, response,
                lease_token, lease_expires_at, attempts, worker_id,
                progress_stage, progress_chars, progress_detail, progress_updated_at
            )
            SELECT
                id, task_id, kind, prompt, status, created_at, delivered_at, response,
                lease_token, lease_expires_at, attempts, worker_id,
                progress_stage, progress_chars, progress_detail, progress_updated_at
            FROM bridge_queue;
            DROP TABLE bridge_queue;
            ALTER TABLE bridge_queue_v3 RENAME TO bridge_queue;
            CREATE INDEX IF NOT EXISTS idx_bridge_pending ON bridge_queue(status, id);
            """
        )

    con.executescript(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_bridge_request_id ON bridge_queue(request_id) WHERE request_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_bridge_module ON bridge_queue(module_id, kind, status);

        CREATE TABLE IF NOT EXISTS generated_prompts (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            plan_id TEXT,
            plan_version INTEGER,
            phase_id TEXT NOT NULL REFERENCES phases(id) ON DELETE CASCADE,
            module_id TEXT NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
            prompt_type TEXT NOT NULL,
            prompt_text TEXT NOT NULL,
            context_fingerprint TEXT NOT NULL,
            context_snapshot_json TEXT NOT NULL,
            bridge_request_id TEXT,
            correlation_id TEXT,
            parent_prompt_id TEXT,
            review_id TEXT,
            required_changes_json TEXT NOT NULL DEFAULT '[]',
            raw_response TEXT,
            parsed_response_json TEXT,
            status TEXT NOT NULL DEFAULT 'ready',
            created_at REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_prompts_module ON generated_prompts(module_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_prompts_project ON generated_prompts(project_id, created_at);
        """
    )


def _serialize_generated_prompt(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "prompt_id": row["id"],
        "project_id": row["project_id"],
        "plan_id": row["plan_id"],
        "plan_version": row["plan_version"],
        "phase_id": row["phase_id"],
        "module_id": row["module_id"],
        "prompt_type": row["prompt_type"],
        "prompt_text": row["prompt_text"],
        "context_fingerprint": row["context_fingerprint"],
        "bridge_request_id": row["bridge_request_id"],
        "correlation_id": row["correlation_id"],
        "parent_prompt_id": row["parent_prompt_id"],
        "review_id": row["review_id"],
        "required_changes": _loads(row["required_changes_json"], []),
        "status": row["status"],
        "created_at": row["created_at"],
    }


def _serialize_bridge_request(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "message_id": row["id"],
        "request_id": row["request_id"],
        "project_id": row["project_id"],
        "plan_id": row["plan_id"],
        "plan_version": row["plan_version"],
        "phase_id": row["phase_id"],
        "module_id": row["module_id"],
        "kind": row["kind"],
        "prompt_type": row["prompt_type"],
        "context_fingerprint": row["context_fingerprint"],
        "correlation_id": row["correlation_id"],
        "conversation_id": row["conversation_id"],
        "status": row["status"],
        "attempts": row["attempts"],
        "max_retries": row["max_retries"],
        "last_error": row["last_error"],
        "created_at": row["created_at"],
        "delivered_at": row["delivered_at"],
        "expires_at": row["expires_at"],
    }


# ---------------------------------------------------------------------------
# Authorization & Conversation Management
# ---------------------------------------------------------------------------


def authorize_project_execution(
    con: sqlite3.Connection,
    project_id: str,
    *,
    authorized_by: str = "user",
) -> dict[str, Any]:
    proj = pstore.get_project(con, project_id)
    if proj["status"] in {s.value for s in TERMINAL_PROJECT_STATUSES}:
        raise pstore.ConflictError(f"Cannot authorize project in terminal status '{proj['status']}'.")
    if proj["status"] == ProjectStatus.PAUSED.value:
        raise pstore.ConflictError("Cannot authorize execution while project is paused.")

    approved_plan = con.execute(
        "SELECT id, version FROM project_plans WHERE project_id=? AND status='approved' ORDER BY version DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if not approved_plan:
        raise pstore.ConflictError("Project must have an approved plan before execution can be authorized.")

    ts = _now()
    con.execute(
        "UPDATE projects SET execution_authorized=1, authorized_by=?, authorized_at=?, updated_at=? WHERE id=?",
        (authorized_by, ts, ts, project_id),
    )
    pstore.record_project_event(
        con,
        project_id,
        "execution_authorized",
        {"plan_id": approved_plan["id"], "plan_version": approved_plan["version"], "authorized_by": authorized_by},
        actor=authorized_by,
        timestamp=ts,
    )
    return pstore.get_project(con, project_id)


def set_project_conversation(
    con: sqlite3.Connection,
    project_id: str,
    *,
    conversation_id: str,
    conversation_url: str = "",
    actor: str = "user",
) -> dict[str, Any]:
    pstore.get_project(con, project_id)
    cid = conversation_id.strip()
    if not cid:
        raise pstore.DomainValidationError("conversation_id must not be blank.")
    ts = _now()
    con.execute(
        "UPDATE projects SET conversation_id=?, conversation_url=?, updated_at=? WHERE id=?",
        (cid, conversation_url.strip(), ts, project_id),
    )
    pstore.record_project_event(
        con,
        project_id,
        "conversation_associated",
        {"conversation_id": cid, "conversation_url": conversation_url.strip()},
        actor=actor,
        timestamp=ts,
    )
    return pstore.get_project(con, project_id)


# ---------------------------------------------------------------------------
# Prompt Generation Workflows (Sections 7 & 8)
# ---------------------------------------------------------------------------


def _assert_execution_gates(con: sqlite3.Connection, project_id: str) -> tuple[dict[str, Any], sqlite3.Row]:
    proj = pstore.get_project(con, project_id)
    if proj["status"] == ProjectStatus.PAUSED.value:
        raise pstore.ConflictError(f"Project '{project_id}' is paused; cannot generate execution prompts.")
    if proj["status"] in {s.value for s in TERMINAL_PROJECT_STATUSES} or proj["status"] == ProjectStatus.BLOCKED.value:
        raise pstore.ConflictError(f"Project '{project_id}' is in status '{proj['status']}'.")

    approved_plan = con.execute(
        "SELECT id, version FROM project_plans WHERE project_id=? AND status='approved' ORDER BY version DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if not approved_plan:
        raise pstore.ConflictError("Project does not have an approved plan.")

    if not proj.get("execution_authorized"):
        raise pstore.ConflictError("Project execution has not been explicitly authorized.")

    return proj, approved_plan


def request_implementation_prompt(
    con: sqlite3.Connection,
    module_id: str,
    *,
    actor: str = "system",
    ttl_seconds: int = DEFAULT_BRIDGE_REQUEST_TTL_SECONDS,
) -> dict[str, Any]:
    mod = pstore.get_module(con, module_id)
    proj, approved_plan = _assert_execution_gates(con, mod["project_id"])

    if mod["status"] in (ModuleState.APPROVED.value, ModuleState.COMPLETED.value, ModuleState.EXECUTING.value):
        raise pstore.ConflictError(
            f"Module '{module_id}' in state '{mod['status']}' cannot receive a new implementation prompt."
        )

    # Idempotency: return active pending/delivered request if one already exists
    existing_req = con.execute(
        """
        SELECT * FROM bridge_queue
        WHERE module_id=? AND kind='implementation_prompt' AND status IN ('pending', 'delivered')
        ORDER BY id DESC LIMIT 1
        """,
        (module_id,),
    ).fetchone()
    if existing_req:
        return {"duplicate": True, "request": _serialize_bridge_request(existing_req), "module": mod}

    if mod["status"] == ModuleState.PLANNED.value:
        # Transition planned -> prompt_requested (enforces dependencies & single-active-module guard!)
        mod = pstore.transition_module(
            con,
            module_id,
            ModuleState.PROMPT_REQUESTED.value,
            actor=actor,
            reason="Implementation prompt requested",
        )
    elif mod["status"] != ModuleState.PROMPT_REQUESTED.value:
        raise pstore.ConflictError(
            f"Module '{module_id}' must be in 'planned' or 'prompt_requested' state, got '{mod['status']}'."
        )

    context = ctx_eng.build_module_context(con, module_id)
    request_id = str(uuid.uuid4())
    correlation_id = f"corr-{uuid.uuid4().hex[:12]}"
    try:
        bridge_prompt = peng.build_implementation_prompt_bridge_payload(
            context,
            request_id=request_id,
            correlation_id=correlation_id,
        )
    except peng.PromptValidationError as exc:
        raise pstore.DomainValidationError(str(exc)) from exc

    ts = _now()
    expires_at = ts + max(60, int(ttl_seconds))
    cur = con.execute(
        """
        INSERT INTO bridge_queue(
            task_id, kind, prompt, status, created_at,
            request_id, project_id, plan_id, plan_version, phase_id, module_id,
            prompt_type, context_fingerprint, correlation_id, conversation_id,
            expires_at, max_retries
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            None,
            "implementation_prompt",
            bridge_prompt,
            "pending",
            ts,
            request_id,
            proj["id"],
            approved_plan["id"],
            approved_plan["version"],
            mod["phase_id"],
            module_id,
            "implementation",
            context["context_fingerprint"],
            correlation_id,
            proj.get("conversation_id"),
            expires_at,
            DEFAULT_MAX_GENERATION_RETRIES,
        ),
    )
    ev_id = pstore.record_project_event(
        con,
        proj["id"],
        "prompt_generation_requested",
        {
            "request_id": request_id,
            "message_id": int(cur.lastrowid),
            "prompt_type": "implementation",
            "context_fingerprint": context["context_fingerprint"],
        },
        phase_id=mod["phase_id"],
        module_id=module_id,
        actor=actor,
        timestamp=ts,
    )
    from backend.hardening import record_outbox_dispatch

    record_outbox_dispatch(
        con,
        project_id=proj["id"],
        execution_id=None,
        module_id=module_id,
        event_id=ev_id,
        request_id=request_id,
        correlation_id=correlation_id,
        kind="implementation_prompt",
    )
    req_row = con.execute("SELECT * FROM bridge_queue WHERE id=?", (cur.lastrowid,)).fetchone()
    return {
        "duplicate": False,
        "request": _serialize_bridge_request(req_row),
        "context_fingerprint": context["context_fingerprint"],
        "module": mod,
    }


def request_correction_prompt(
    con: sqlite3.Connection,
    module_id: str,
    *,
    actor: str = "system",
    ttl_seconds: int = DEFAULT_BRIDGE_REQUEST_TTL_SECONDS,
) -> dict[str, Any]:
    mod = pstore.get_module(con, module_id)
    proj, approved_plan = _assert_execution_gates(con, mod["project_id"])

    if mod["status"] != ModuleState.CHANGES_NEEDED.value:
        raise pstore.ConflictError(
            f"Correction prompt requires module state 'changes_needed', got '{mod['status']}'."
        )

    existing_req = con.execute(
        """
        SELECT * FROM bridge_queue
        WHERE module_id=? AND kind='correction_prompt' AND status IN ('pending', 'delivered')
        ORDER BY id DESC LIMIT 1
        """,
        (module_id,),
    ).fetchone()
    if existing_req:
        return {"duplicate": True, "request": _serialize_bridge_request(existing_req), "module": mod}

    rev_hist = pstore.get_review_history(con, module_id)
    latest_sub = rev_hist["submissions"][-1] if rev_hist["submissions"] else None
    latest_rev = rev_hist["reviews"][-1] if rev_hist["reviews"] else None

    orig_prompt_row = con.execute(
        "SELECT id, prompt_text FROM generated_prompts WHERE module_id=? ORDER BY created_at ASC LIMIT 1",
        (module_id,),
    ).fetchone()
    orig_prompt_text = orig_prompt_row["prompt_text"] if orig_prompt_row else (mod.get("latest_prompt") or "")
    parent_prompt_id = orig_prompt_row["id"] if orig_prompt_row else None

    context = ctx_eng.build_module_context(con, module_id)
    request_id = str(uuid.uuid4())
    correlation_id = f"corr-{uuid.uuid4().hex[:12]}"
    try:
        bridge_prompt = peng.build_correction_prompt_bridge_payload(
            context,
            request_id=request_id,
            correlation_id=correlation_id,
            original_prompt_text=orig_prompt_text,
            submission=latest_sub,
            review=latest_rev,
        )
    except peng.PromptValidationError as exc:
        raise pstore.DomainValidationError(str(exc)) from exc

    ts = _now()
    expires_at = ts + max(60, int(ttl_seconds))
    cur = con.execute(
        """
        INSERT INTO bridge_queue(
            task_id, kind, prompt, status, created_at,
            request_id, project_id, plan_id, plan_version, phase_id, module_id,
            prompt_type, context_fingerprint, correlation_id, conversation_id,
            expires_at, max_retries, parsed_response_json
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            None,
            "correction_prompt",
            bridge_prompt,
            "pending",
            ts,
            request_id,
            proj["id"],
            approved_plan["id"],
            approved_plan["version"],
            mod["phase_id"],
            module_id,
            "correction",
            context["context_fingerprint"],
            correlation_id,
            proj.get("conversation_id"),
            expires_at,
            DEFAULT_MAX_GENERATION_RETRIES,
            _dumps({"parent_prompt_id": parent_prompt_id, "review_id": latest_rev["id"]}),
        ),
    )
    ev_id = pstore.record_project_event(
        con,
        proj["id"],
        "correction_generation_requested",
        {
            "request_id": request_id,
            "message_id": int(cur.lastrowid),
            "review_id": latest_rev["id"],
            "context_fingerprint": context["context_fingerprint"],
        },
        phase_id=mod["phase_id"],
        module_id=module_id,
        actor=actor,
        timestamp=ts,
    )
    from backend.hardening import record_outbox_dispatch

    record_outbox_dispatch(
        con,
        project_id=proj["id"],
        execution_id=None,
        module_id=module_id,
        event_id=ev_id,
        request_id=request_id,
        correlation_id=correlation_id,
        kind="correction_prompt",
    )
    req_row = con.execute("SELECT * FROM bridge_queue WHERE id=?", (cur.lastrowid,)).fetchone()
    return {
        "duplicate": False,
        "request": _serialize_bridge_request(req_row),
        "context_fingerprint": context["context_fingerprint"],
        "module": mod,
    }


def process_orchestration_bridge_response(
    con: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    raw_response: str,
    conversation_id: str | None = None,
    conversation_url: str | None = None,
) -> dict[str, Any]:
    """Validate and persist a ChatGPT response for an orchestration bridge_queue item."""
    ts = _now()
    if row["expires_at"] is not None and float(row["expires_at"]) < ts:
        con.execute(
            "UPDATE bridge_queue SET status='expired', lease_token=NULL, lease_expires_at=NULL, last_error=? WHERE id=?",
            ("Bridge request expired before response was accepted.", row["id"]),
        )
        raise pstore.ConflictError("Bridge request has expired.")

    if row["conversation_id"] and conversation_id and row["conversation_id"] != conversation_id:
        err = f"Conversation mismatch: expected '{row['conversation_id']}', got '{conversation_id}'."
        con.execute(
            "UPDATE bridge_queue SET status='failed', lease_token=NULL, lease_expires_at=NULL, last_error=?, raw_response=? WHERE id=?",
            (err, raw_response, row["id"]),
        )
        raise pstore.ConflictError(err)

    meta = _loads(row["parsed_response_json"], {})
    expected_review_id = meta.get("review_id")
    prompt_type = row["prompt_type"] or ("correction" if row["kind"] == "correction_prompt" else "implementation")

    try:
        parsed = peng.validate_chatgpt_prompt_response(
            raw_response,
            expected_request_id=row["request_id"],
            expected_project_id=row["project_id"],
            expected_module_id=row["module_id"],
            expected_prompt_type=prompt_type,
            expected_fingerprint=row["context_fingerprint"],
            expected_review_id=expected_review_id,
        )
    except peng.PromptResponseValidationError as exc:
        attempts = int(row["attempts"] or 0)
        max_retries = int(row["max_retries"] or DEFAULT_MAX_GENERATION_RETRIES)
        if attempts < max_retries:
            con.execute(
                """
                UPDATE bridge_queue
                SET status='pending', lease_token=NULL, lease_expires_at=NULL, worker_id=NULL,
                    last_error=?, raw_response=?
                WHERE id=?
                """,
                (str(exc)[:1000], raw_response, row["id"]),
            )
            pstore.record_project_event(
                con,
                row["project_id"],
                "prompt_response_malformed",
                {"request_id": row["request_id"], "attempts": attempts, "action": "requeued", "error": str(exc)},
                phase_id=row["phase_id"],
                module_id=row["module_id"],
                timestamp=ts,
            )
            return {"ok": False, "status": "requeued", "error": str(exc), "attempts": attempts}

        con.execute(
            """
            UPDATE bridge_queue
            SET status='failed', lease_token=NULL, lease_expires_at=NULL, worker_id=NULL,
                last_error=?, raw_response=?
            WHERE id=?
            """,
            (str(exc)[:1000], raw_response, row["id"]),
        )
        pstore.record_project_event(
            con,
            row["project_id"],
            "prompt_generation_failed",
            {"request_id": row["request_id"], "attempts": attempts, "error": str(exc)},
            phase_id=row["phase_id"],
            module_id=row["module_id"],
            timestamp=ts,
        )
        return {"ok": False, "status": "failed", "error": str(exc), "attempts": attempts}

    # Valid structured response -> persist append-only prompt record & transition module
    prompt_id = str(uuid.uuid4())
    if prompt_type == "implementation":
        prompt_text = str(parsed["implementation_prompt"]).strip()
        required_changes: list[str] = []
    else:
        prompt_text = str(parsed["correction_prompt"]).strip()
        required_changes = [str(x) for x in parsed.get("required_changes") or []]

    context_snapshot = ctx_eng.build_module_context(con, row["module_id"])
    con.execute(
        """
        INSERT INTO generated_prompts(
            id, project_id, plan_id, plan_version, phase_id, module_id,
            prompt_type, prompt_text, context_fingerprint, context_snapshot_json,
            bridge_request_id, correlation_id, parent_prompt_id, review_id,
            required_changes_json, raw_response, parsed_response_json, status, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            prompt_id,
            row["project_id"],
            row["plan_id"],
            row["plan_version"],
            row["phase_id"],
            row["module_id"],
            prompt_type,
            prompt_text,
            row["context_fingerprint"],
            _dumps(context_snapshot),
            row["request_id"],
            row["correlation_id"],
            meta.get("parent_prompt_id"),
            expected_review_id,
            _dumps(required_changes),
            raw_response,
            _dumps(parsed),
            "ready",
            ts,
        ),
    )

    con.execute(
        """
        UPDATE bridge_queue
        SET status='answered', response=?, raw_response=?, parsed_response_json=?,
            lease_expires_at=NULL, last_error=NULL
        WHERE id=?
        """,
        (raw_response, raw_response, _dumps(parsed), row["id"]),
    )
    from backend.hardening import mark_outbox_status

    mark_outbox_status(con, row["request_id"], "acknowledged")

    if conversation_id:
        proj_row = con.execute("SELECT conversation_id FROM projects WHERE id=?", (row["project_id"],)).fetchone()
        if proj_row and not proj_row["conversation_id"]:
            con.execute(
                "UPDATE projects SET conversation_id=?, conversation_url=?, updated_at=? WHERE id=?",
                (conversation_id, conversation_url or "", ts, row["project_id"]),
            )

    if prompt_type == "implementation":
        pstore.transition_module(
            con,
            row["module_id"],
            ModuleState.PROMPT_READY.value,
            actor="chatgpt",
            reason="Implementation prompt received from ChatGPT",
            prompt_text=prompt_text,
            metadata={"prompt_id": prompt_id, "context_fingerprint": row["context_fingerprint"]},
        )
        from backend import orchestrator as orch

        orch.on_prompt_ready(con, row["module_id"], prompt_id, is_correction=False)
    elif prompt_type == "correction":
        pstore.transition_module(
            con,
            row["module_id"],
            ModuleState.FIX_PROMPT_READY.value,
            actor="chatgpt",
            reason="Correction prompt received from ChatGPT",
            fix_instructions=prompt_text,
            metadata={"prompt_id": prompt_id, "review_id": expected_review_id},
        )
        from backend import orchestrator as orch

        orch.on_prompt_ready(con, row["module_id"], prompt_id, is_correction=True)

    return {"ok": True, "status": "accepted", "prompt_id": prompt_id}


# ---------------------------------------------------------------------------
# Queries, Retry & Cancel
# ---------------------------------------------------------------------------


def get_module_prompts(con: sqlite3.Connection, module_id: str) -> list[dict[str, Any]]:
    pstore.get_module(con, module_id)
    rows = con.execute(
        "SELECT * FROM generated_prompts WHERE module_id=? ORDER BY created_at ASC",
        (module_id,),
    ).fetchall()
    return [_serialize_generated_prompt(r) for r in rows]


def get_prompt_by_id(con: sqlite3.Connection, prompt_id: str) -> dict[str, Any]:
    row = con.execute("SELECT * FROM generated_prompts WHERE id=?", (prompt_id,)).fetchone()
    if not row:
        raise pstore.NotFoundError(f"Prompt '{prompt_id}' not found.")
    return _serialize_generated_prompt(row)


def get_project_prompt_history(con: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    pstore.get_project(con, project_id)
    prompts = [
        _serialize_generated_prompt(r)
        for r in con.execute(
            "SELECT * FROM generated_prompts WHERE project_id=? ORDER BY created_at ASC",
            (project_id,),
        ).fetchall()
    ]
    requests = [
        _serialize_bridge_request(r)
        for r in con.execute(
            "SELECT * FROM bridge_queue WHERE project_id=? ORDER BY id ASC",
            (project_id,),
        ).fetchall()
    ]
    return {"project_id": project_id, "prompts": prompts, "bridge_requests": requests}


def get_bridge_request_status(con: sqlite3.Connection, request_id: str) -> dict[str, Any]:
    row = con.execute("SELECT * FROM bridge_queue WHERE request_id=?", (request_id,)).fetchone()
    if not row:
        raise pstore.NotFoundError(f"Bridge request '{request_id}' not found.")
    return _serialize_bridge_request(row)


def retry_bridge_request(con: sqlite3.Connection, request_id: str, ttl_seconds: int = DEFAULT_BRIDGE_REQUEST_TTL_SECONDS) -> dict[str, Any]:
    row = con.execute("SELECT * FROM bridge_queue WHERE request_id=?", (request_id,)).fetchone()
    if not row:
        raise pstore.NotFoundError(f"Bridge request '{request_id}' not found.")
    if row["status"] == "answered":
        raise pstore.ConflictError("Cannot retry an already answered bridge request.")
    if int(row["attempts"] or 0) >= int(row["max_retries"] or DEFAULT_MAX_GENERATION_RETRIES):
        raise pstore.ConflictError("Maximum retry limit exhausted for this bridge request.")
    ts = _now()
    con.execute(
        """
        UPDATE bridge_queue
        SET status='pending', lease_token=NULL, lease_expires_at=NULL, worker_id=NULL,
            expires_at=?, last_error=NULL
        WHERE request_id=?
        """,
        (ts + max(60, int(ttl_seconds)), request_id),
    )
    return get_bridge_request_status(con, request_id)


def cancel_bridge_request(con: sqlite3.Connection, request_id: str) -> dict[str, Any]:
    row = con.execute("SELECT * FROM bridge_queue WHERE request_id=?", (request_id,)).fetchone()
    if not row:
        raise pstore.NotFoundError(f"Bridge request '{request_id}' not found.")
    if row["status"] in ("answered", "cancelled"):
        raise pstore.ConflictError(f"Bridge request is already in status '{row['status']}'.")
    con.execute(
        "UPDATE bridge_queue SET status='cancelled', lease_token=NULL, lease_expires_at=NULL, worker_id=NULL WHERE request_id=?",
        (request_id,),
    )
    return get_bridge_request_status(con, request_id)

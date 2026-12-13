from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any

from backend import planning_store as pplan
from backend import project_store as pstore
from backend import prompt_store as pr_store
from backend import review_engine as reng
from backend.state_machine import (
    ACTIVE_IN_FLIGHT_MODULE_STATES,
    TERMINAL_PROJECT_STATUSES,
    ExecutionStatus,
    ModuleState,
    PhaseStatus,
    ProjectStatus,
    validate_execution_transition,
)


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


def init_orchestrator_schema(con: sqlite3.Connection) -> None:
    """Create Phase 5 autonomous execution, event-outbox, and completion report tables."""
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS project_executions (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL UNIQUE REFERENCES projects(id) ON DELETE CASCADE,
            approved_plan_id TEXT,
            approved_plan_version INTEGER,
            status TEXT NOT NULL DEFAULT 'idle',
            pre_pause_status TEXT,
            current_phase_id TEXT,
            current_module_id TEXT,
            current_step TEXT NOT NULL DEFAULT '',
            last_processed_event_id INTEGER,
            active_request_id TEXT,
            active_correlation_id TEXT,
            last_successful_module_id TEXT,
            failure_reason TEXT NOT NULL DEFAULT '',
            failure_category TEXT NOT NULL DEFAULT '',
            started_at REAL,
            updated_at REAL NOT NULL,
            completed_at REAL
        );

        CREATE TABLE IF NOT EXISTS orchestration_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_uid TEXT UNIQUE,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            execution_id TEXT REFERENCES project_executions(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL,
            phase_id TEXT,
            module_id TEXT,
            request_id TEXT,
            correlation_id TEXT,
            payload_json TEXT NOT NULL DEFAULT '{}',
            processing_status TEXT NOT NULL DEFAULT 'processed',
            error_detail TEXT,
            created_at REAL NOT NULL,
            processed_at REAL
        );

        CREATE TABLE IF NOT EXISTS completion_reports (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            execution_id TEXT REFERENCES project_executions(id) ON DELETE SET NULL,
            approved_plan_id TEXT,
            approved_plan_version INTEGER,
            report_json TEXT NOT NULL,
            created_at REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_orch_events_proj ON orchestration_events(project_id, id);
        CREATE INDEX IF NOT EXISTS idx_completion_proj ON completion_reports(project_id, created_at);
        """
    )


def _get_exec_row(con: sqlite3.Connection, project_id: str) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM project_executions WHERE project_id=?", (project_id,)).fetchone()


def _record_orch_event(
    con: sqlite3.Connection,
    *,
    project_id: str,
    execution_id: str | None,
    event_type: str,
    phase_id: str | None = None,
    module_id: str | None = None,
    request_id: str | None = None,
    correlation_id: str | None = None,
    payload: dict[str, Any] | None = None,
    event_uid: str | None = None,
    processing_status: str = "processed",
    error_detail: str | None = None,
) -> int | None:
    ts = _now()
    uid = event_uid or str(uuid.uuid4())
    cur = con.execute(
        """
        INSERT OR IGNORE INTO orchestration_events(
            event_uid, project_id, execution_id, event_type,
            phase_id, module_id, request_id, correlation_id,
            payload_json, processing_status, error_detail, created_at, processed_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            uid,
            project_id,
            execution_id,
            event_type,
            phase_id,
            module_id,
            request_id,
            correlation_id,
            _dumps(payload or {}),
            processing_status,
            error_detail,
            ts,
            ts if processing_status == "processed" else None,
        ),
    )
    if cur.rowcount == 0:
        return None
    eid = int(cur.lastrowid)
    if execution_id:
        con.execute("UPDATE project_executions SET last_processed_event_id=?, updated_at=? WHERE id=?", (eid, ts, execution_id))
    return eid


def _transition_execution(
    con: sqlite3.Connection,
    exec_row: sqlite3.Row,
    to_status: ExecutionStatus,
    *,
    step: str | None = None,
    current_phase_id: str | None = None,
    current_module_id: str | None = None,
    active_request_id: str | None = None,
    active_correlation_id: str | None = None,
    last_successful_module_id: str | None = None,
    failure_reason: str | None = None,
    failure_category: str | None = None,
    clear_active_req: bool = False,
) -> sqlite3.Row:
    src, dst = validate_execution_transition(exec_row["status"], to_status.value)
    ts = _now()
    new_req = None if clear_active_req else (active_request_id if active_request_id is not None else exec_row["active_request_id"])
    new_corr = None if clear_active_req else (active_correlation_id if active_correlation_id is not None else exec_row["active_correlation_id"])
    completed_at = ts if dst == ExecutionStatus.COMPLETED else exec_row["completed_at"]

    con.execute(
        """
        UPDATE project_executions
        SET status=?, current_step=?, current_phase_id=?, current_module_id=?,
            active_request_id=?, active_correlation_id=?, last_successful_module_id=?,
            failure_reason=?, failure_category=?, completed_at=?, updated_at=?
        WHERE id=?
        """,
        (
            dst.value,
            step if step is not None else exec_row["current_step"],
            current_phase_id if current_phase_id is not None else exec_row["current_phase_id"],
            current_module_id if current_module_id is not None else exec_row["current_module_id"],
            new_req,
            new_corr,
            last_successful_module_id if last_successful_module_id is not None else exec_row["last_successful_module_id"],
            failure_reason if failure_reason is not None else exec_row["failure_reason"],
            failure_category if failure_category is not None else exec_row["failure_category"],
            completed_at,
            ts,
            exec_row["id"],
        ),
    )
    pstore.record_state_transition(
        con,
        project_id=exec_row["project_id"],
        phase_id=current_phase_id or exec_row["current_phase_id"],
        module_id=current_module_id or exec_row["current_module_id"],
        execution_attempt_id=None,
        from_state=f"exec:{src.value}",
        to_state=f"exec:{dst.value}",
        valid=True,
        reason=step or "",
        actor="orchestrator",
        timestamp=ts,
    )
    return con.execute("SELECT * FROM project_executions WHERE id=?", (exec_row["id"],)).fetchone()


# ---------------------------------------------------------------------------
# Core Controller Operations (Sections 3, 5, 6, 7, 8, 11, 12)
# ---------------------------------------------------------------------------


def start_project_execution(con: sqlite3.Connection, project_id: str, *, actor: str = "user") -> dict[str, Any]:
    proj = pstore.get_project(con, project_id)
    if proj["status"] == ProjectStatus.PAUSED.value:
        raise pstore.ConflictError("Cannot start execution while project is paused.")
    if proj["status"] in {s.value for s in TERMINAL_PROJECT_STATUSES}:
        raise pstore.ConflictError(f"Cannot start execution for project in terminal status '{proj['status']}'.")

    approved_plan = con.execute(
        "SELECT id, version FROM project_plans WHERE project_id=? AND status='approved' ORDER BY version DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if not approved_plan:
        raise pstore.ConflictError("Project must have an approved plan before starting autonomous execution.")
    if not proj.get("execution_authorized"):
        raise pstore.ConflictError("Project execution must be explicitly authorized before starting.")

    exec_row = _get_exec_row(con, project_id)
    ts = _now()
    if not exec_row:
        exec_id = str(uuid.uuid4())
        con.execute(
            """
            INSERT INTO project_executions(
                id, project_id, approved_plan_id, approved_plan_version,
                status, current_step, started_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?)
            """,
            (exec_id, project_id, approved_plan["id"], approved_plan["version"], ExecutionStatus.INITIALIZING.value, "Initializing execution", ts, ts),
        )
        exec_row = con.execute("SELECT * FROM project_executions WHERE id=?", (exec_id,)).fetchone()
        exec_row = _transition_execution(con, exec_row, ExecutionStatus.RUNNING, step="Execution started")
    elif exec_row["status"] in (
        ExecutionStatus.RUNNING.value,
        ExecutionStatus.WAITING_FOR_PROMPT.value,
        ExecutionStatus.WAITING_FOR_AGENT.value,
        ExecutionStatus.WAITING_FOR_SUBMISSION.value,
        ExecutionStatus.WAITING_FOR_REVIEW.value,
        ExecutionStatus.WAITING_FOR_CORRECTION.value,
    ):
        return get_execution_status(con, project_id)
    elif exec_row["status"] == ExecutionStatus.IDLE.value:
        exec_row = _transition_execution(con, exec_row, ExecutionStatus.INITIALIZING, step="Initializing execution")
        exec_row = _transition_execution(con, exec_row, ExecutionStatus.RUNNING, step="Execution started")
    elif exec_row["status"] in (ExecutionStatus.COMPLETED.value, ExecutionStatus.CANCELLED.value):
        raise pstore.ConflictError(f"Execution is already in terminal status '{exec_row['status']}'.")
    else:
        raise pstore.ConflictError(f"Execution is in status '{exec_row['status']}'; use resume or recover.")

    con.execute("UPDATE projects SET status=?, updated_at=? WHERE id=?", (ProjectStatus.RUNNING.value, ts, project_id))
    _record_orch_event(
        con,
        project_id=project_id,
        execution_id=exec_row["id"],
        event_type="execution_started",
        payload={"plan_id": approved_plan["id"], "plan_version": approved_plan["version"], "actor": actor},
    )
    return advance_project_execution(con, project_id, actor=actor)


def advance_project_execution(con: sqlite3.Connection, project_id: str, *, actor: str = "orchestrator") -> dict[str, Any]:
    proj = pstore.get_project(con, project_id)
    exec_row = _get_exec_row(con, project_id)
    if not exec_row:
        raise pstore.NotFoundError(f"No execution session found for project '{project_id}'.")

    if proj["status"] == ProjectStatus.PAUSED.value or exec_row["status"] == ExecutionStatus.PAUSED.value:
        return get_execution_status(con, project_id)
    if exec_row["status"] in (
        ExecutionStatus.BLOCKED.value,
        ExecutionStatus.CANCELLED.value,
        ExecutionStatus.COMPLETED.value,
        ExecutionStatus.FAILED.value,
    ):
        return get_execution_status(con, project_id)

    # Check if any module is currently in-flight (sequential execution enforcement)
    in_flight = pstore._get_active_in_flight_module(con, project_id)
    if in_flight:
        st = ModuleState(in_flight["status"])
        if st == ModuleState.APPROVED:
            return handle_module_approval(con, in_flight["id"], actor=actor)
        target_map = {
            ModuleState.PROMPT_REQUESTED: (ExecutionStatus.WAITING_FOR_PROMPT, "Waiting for ChatGPT implementation prompt"),
            ModuleState.PROMPT_READY: (ExecutionStatus.WAITING_FOR_AGENT, "Waiting for Antigravity to claim prompt"),
            ModuleState.EXECUTING: (ExecutionStatus.WAITING_FOR_SUBMISSION, "Waiting for Antigravity implementation submission"),
            ModuleState.SUBMISSION_RECEIVED: (ExecutionStatus.WAITING_FOR_REVIEW, "Submission received; awaiting review"),
            ModuleState.REVIEW_NEEDED: (ExecutionStatus.WAITING_FOR_REVIEW, "Waiting for independent ChatGPT review"),
            ModuleState.CHANGES_NEEDED: (ExecutionStatus.WAITING_FOR_CORRECTION, "Waiting for correction prompt"),
            ModuleState.FIX_PROMPT_READY: (ExecutionStatus.WAITING_FOR_AGENT, "Waiting for Antigravity to claim correction"),
            ModuleState.REVISING: (ExecutionStatus.WAITING_FOR_SUBMISSION, "Waiting for Antigravity resubmission"),
        }
        if st in target_map:
            dst_exec, step = target_map[st]
            if exec_row["status"] != dst_exec.value:
                _transition_execution(
                    con,
                    exec_row,
                    dst_exec,
                    step=step,
                    current_phase_id=in_flight["phase_id"],
                    current_module_id=in_flight["id"],
                )
        return get_execution_status(con, project_id)

    # Check if any module is blocked
    blocked = con.execute("SELECT id, name, blocked_reason FROM modules WHERE project_id=? AND status=?", (project_id, ModuleState.BLOCKED.value)).fetchone()
    if blocked:
        _transition_execution(
            con,
            exec_row,
            ExecutionStatus.BLOCKED,
            step=f"Blocked on module '{blocked['name']}'",
            current_module_id=blocked["id"],
            failure_reason=blocked["blocked_reason"] or "Module is blocked",
            failure_category="non_recoverable",
        )
        return get_execution_status(con, project_id)

    # Select next eligible module using Phase 1/2 dependency engine
    next_mod = pstore.get_next_eligible_module(con, project_id)
    if next_mod:
        phase = pstore.get_phase(con, next_mod["phase_id"], include_modules=False)
        if phase["status"] in (PhaseStatus.PLANNED.value, PhaseStatus.READY.value):
            pstore.update_phase_status(con, phase["id"], PhaseStatus.RUNNING.value, reason="Auto-started by orchestrator", actor=actor)
        gen = pr_store.request_implementation_prompt(con, next_mod["id"], actor=actor)
        req = gen["request"]
        if exec_row["status"] != ExecutionStatus.WAITING_FOR_PROMPT.value:
            _transition_execution(
                con,
                exec_row,
                ExecutionStatus.WAITING_FOR_PROMPT,
                step=f"Waiting for implementation prompt for {next_mod['name']}",
                current_phase_id=next_mod["phase_id"],
                current_module_id=next_mod["id"],
                active_request_id=req["request_id"],
                active_correlation_id=req["correlation_id"],
            )
        return get_execution_status(con, project_id)

    # No eligible module left -> verify phase & project completion
    phases = pstore.list_phases(con, project_id, include_modules=False)
    for ph in phases:
        if ph["status"] != PhaseStatus.COMPLETED.value:
            handle_phase_completion(con, ph["id"], actor=actor)

    verify_project_completion(con, project_id, actor=actor)
    return get_execution_status(con, project_id)


def claim_next_execution_task(
    con: sqlite3.Connection,
    project_id: str,
    *,
    owner_id: str = "antigravity",
) -> dict[str, Any]:
    """Claim the next module in prompt_ready or fix_prompt_ready for Antigravity execution."""
    proj = pstore.get_project(con, project_id)
    if proj["status"] == ProjectStatus.PAUSED.value:
        raise pstore.ConflictError("Project is paused; cannot claim execution task.")
    if not proj.get("execution_authorized"):
        raise pstore.ConflictError("Project execution is not authorized.")

    # Sequential execution guard: never allow claiming if another module is executing/revising
    active = con.execute(
        "SELECT id, name, status FROM modules WHERE project_id=? AND status IN (?, ?) LIMIT 1",
        (project_id, ModuleState.EXECUTING.value, ModuleState.REVISING.value),
    ).fetchone()
    if active:
        raise pstore.ConflictError(f"Module '{active['name']}' is already in '{active['status']}'.")

    ready_mod = con.execute(
        "SELECT * FROM modules WHERE project_id=? AND status IN (?, ?) ORDER BY updated_at ASC LIMIT 1",
        (project_id, ModuleState.PROMPT_READY.value, ModuleState.FIX_PROMPT_READY.value),
    ).fetchone()
    if not ready_mod:
        return {"task": None}

    target_state = ModuleState.EXECUTING.value if ready_mod["status"] == ModuleState.PROMPT_READY.value else ModuleState.REVISING.value
    updated_mod = pstore.transition_module(
        con,
        ready_mod["id"],
        target_state,
        actor=owner_id,
        reason="Claimed by Antigravity for execution",
        owner_id=owner_id,
    )

    latest_prompt = con.execute(
        "SELECT * FROM generated_prompts WHERE module_id=? ORDER BY created_at DESC LIMIT 1",
        (ready_mod["id"],),
    ).fetchone()

    exec_row = _get_exec_row(con, project_id)
    if exec_row and exec_row["status"] != ExecutionStatus.WAITING_FOR_SUBMISSION.value:
        _transition_execution(
            con,
            exec_row,
            ExecutionStatus.WAITING_FOR_SUBMISSION,
            step=f"Antigravity {target_state} {ready_mod['name']}",
            current_phase_id=ready_mod["phase_id"],
            current_module_id=ready_mod["id"],
            clear_active_req=True,
        )

    return {
        "task": {
            "project_id": project_id,
            "phase_id": ready_mod["phase_id"],
            "module_id": ready_mod["id"],
            "module_name": ready_mod["name"],
            "mode": "revision" if target_state == ModuleState.REVISING.value else "initial",
            "lease_token": updated_mod.get("lease_token"),
            "prompt_id": latest_prompt["id"] if latest_prompt else None,
            "prompt_text": latest_prompt["prompt_text"] if latest_prompt else (updated_mod.get("latest_fix_instructions") or updated_mod.get("latest_prompt")),
            "acceptance_criteria": updated_mod["acceptance_criteria"],
            "testing_requirements": updated_mod["testing_requirements"],
        }
    }


# ---------------------------------------------------------------------------
# Event Hooks (Section 9)
# ---------------------------------------------------------------------------


def on_prompt_ready(con: sqlite3.Connection, module_id: str, prompt_id: str, *, is_correction: bool = False) -> None:
    mod = pstore.get_module(con, module_id)
    exec_row = _get_exec_row(con, mod["project_id"])
    if not exec_row or exec_row["status"] in (ExecutionStatus.PAUSED.value, ExecutionStatus.CANCELLED.value, ExecutionStatus.COMPLETED.value):
        return
    if exec_row["status"] != ExecutionStatus.WAITING_FOR_AGENT.value:
        _transition_execution(
            con,
            exec_row,
            ExecutionStatus.WAITING_FOR_AGENT,
            step=f"{'Correction' if is_correction else 'Implementation'} prompt ready for Antigravity",
            current_phase_id=mod["phase_id"],
            current_module_id=module_id,
            clear_active_req=True,
        )
    _record_orch_event(
        con,
        project_id=mod["project_id"],
        execution_id=exec_row["id"],
        event_type="correction_prompt_ready" if is_correction else "implementation_prompt_ready",
        phase_id=mod["phase_id"],
        module_id=module_id,
        payload={"prompt_id": prompt_id},
        event_uid=f"prompt-ready:{prompt_id}",
    )


def on_implementation_submitted(con: sqlite3.Connection, module_id: str, submission_id: str) -> dict[str, Any] | None:
    mod = pstore.get_module(con, module_id)
    exec_row = _get_exec_row(con, mod["project_id"])
    if not exec_row or exec_row["status"] in (ExecutionStatus.PAUSED.value, ExecutionStatus.CANCELLED.value, ExecutionStatus.COMPLETED.value):
        return None
    if mod["status"] != ModuleState.REVIEW_NEEDED.value:
        return None

    rev_req = reng.request_module_review(con, module_id, submission_id=submission_id, actor="orchestrator")
    req = rev_req["request"]
    if exec_row["status"] != ExecutionStatus.WAITING_FOR_REVIEW.value:
        _transition_execution(
            con,
            exec_row,
            ExecutionStatus.WAITING_FOR_REVIEW,
            step=f"Waiting for independent review of {mod['name']}",
            current_phase_id=mod["phase_id"],
            current_module_id=module_id,
            active_request_id=req["request_id"],
            active_correlation_id=req["correlation_id"],
        )
    _record_orch_event(
        con,
        project_id=mod["project_id"],
        execution_id=exec_row["id"],
        event_type="implementation_submitted",
        phase_id=mod["phase_id"],
        module_id=module_id,
        request_id=req["request_id"],
        correlation_id=req["correlation_id"],
        payload={"submission_id": submission_id, "review_id": rev_req["review_id"]},
        event_uid=f"sub:{submission_id}",
    )
    return rev_req


def on_changes_needed(con: sqlite3.Connection, module_id: str, review_id: str, correction_request: dict[str, Any] | None = None) -> None:
    mod = pstore.get_module(con, module_id)
    exec_row = _get_exec_row(con, mod["project_id"])
    if not exec_row or exec_row["status"] in (ExecutionStatus.PAUSED.value, ExecutionStatus.CANCELLED.value, ExecutionStatus.COMPLETED.value):
        return
    req = (correction_request or {}).get("request") or {}
    if exec_row["status"] != ExecutionStatus.WAITING_FOR_CORRECTION.value:
        _transition_execution(
            con,
            exec_row,
            ExecutionStatus.WAITING_FOR_CORRECTION,
            step=f"Waiting for correction prompt for {mod['name']}",
            current_phase_id=mod["phase_id"],
            current_module_id=module_id,
            active_request_id=req.get("request_id"),
            active_correlation_id=req.get("correlation_id"),
        )
    _record_orch_event(
        con,
        project_id=mod["project_id"],
        execution_id=exec_row["id"],
        event_type="review_changes_needed",
        phase_id=mod["phase_id"],
        module_id=module_id,
        request_id=req.get("request_id"),
        correlation_id=req.get("correlation_id"),
        payload={"review_id": review_id},
        event_uid=f"changes:{review_id}",
    )


def handle_module_blocked(con: sqlite3.Connection, module_id: str, reason: str, *, review_id: str | None = None) -> None:
    mod = pstore.get_module(con, module_id)
    exec_row = _get_exec_row(con, mod["project_id"])
    if not exec_row or exec_row["status"] in (ExecutionStatus.CANCELLED.value, ExecutionStatus.COMPLETED.value):
        return
    if exec_row["status"] != ExecutionStatus.BLOCKED.value:
        _transition_execution(
            con,
            exec_row,
            ExecutionStatus.BLOCKED,
            step=f"Blocked on {mod['name']}",
            current_phase_id=mod["phase_id"],
            current_module_id=module_id,
            failure_reason=reason,
            failure_category="non_recoverable",
            clear_active_req=True,
        )
    _record_orch_event(
        con,
        project_id=mod["project_id"],
        execution_id=exec_row["id"],
        event_type="review_blocked",
        phase_id=mod["phase_id"],
        module_id=module_id,
        payload={"reason": reason, "review_id": review_id},
    )
    from backend.hardening import log_structured

    log_structured(
        "warning",
        "handle_module_blocked",
        "blocked",
        project_id=mod["project_id"],
        execution_id=exec_row["id"],
        phase_id=mod["phase_id"],
        module_id=module_id,
        error_category="non_recoverable",
        detail=reason,
    )


def handle_phase_completion(con: sqlite3.Connection, phase_id: str, *, actor: str = "orchestrator") -> dict[str, Any]:
    phase = pstore.get_phase(con, phase_id, include_modules=True)
    if phase["status"] == PhaseStatus.COMPLETED.value:
        return {"completed": True, "already_completed": True, "phase_id": phase_id}

    mods = phase.get("associated_modules") or []
    if not mods:
        return {"completed": False, "reason": "Phase has no modules."}
    if any(m["status"] != ModuleState.COMPLETED.value for m in mods):
        return {"completed": False, "reason": "Not all modules in phase are completed."}

    active_leases = con.execute(
        "SELECT COUNT(*) FROM modules WHERE phase_id=? AND lease_token IS NOT NULL",
        (phase_id,),
    ).fetchone()[0]
    if active_leases:
        return {"completed": False, "reason": "Active execution lease remains in phase."}

    unmet_deps = pstore._check_phase_dependencies_completed(con, phase_id)
    if unmet_deps:
        return {"completed": False, "reason": f"Unmet phase dependencies: {', '.join(unmet_deps)}"}

    if phase["status"] in (PhaseStatus.PLANNED.value, PhaseStatus.READY.value):
        pstore.update_phase_status(con, phase_id, PhaseStatus.RUNNING.value, reason="Transitioning before completion", actor=actor)
    updated = pstore.update_phase_status(con, phase_id, PhaseStatus.COMPLETED.value, reason="All phase modules approved and completed", actor=actor)

    exec_row = _get_exec_row(con, phase["project_id"])
    if exec_row:
        _record_orch_event(
            con,
            project_id=phase["project_id"],
            execution_id=exec_row["id"],
            event_type="phase_completed",
            phase_id=phase_id,
            payload={"phase_number": phase["phase_number"], "name": phase["name"]},
            event_uid=f"phase-done:{phase_id}",
        )
    return {"completed": True, "phase": updated}


def handle_module_approval(
    con: sqlite3.Connection,
    module_id: str,
    *,
    review_id: str | None = None,
    actor: str = "orchestrator",
) -> dict[str, Any]:
    mod = pstore.get_module(con, module_id)
    if mod["status"] == ModuleState.APPROVED.value:
        mod = pstore.transition_module(
            con,
            module_id,
            ModuleState.COMPLETED.value,
            actor=actor,
            reason="Completed after independent approval",
            metadata={"review_id": review_id} if review_id else None,
        )

    exec_row = _get_exec_row(con, mod["project_id"])
    if not exec_row:
        return {"module": mod}

    if exec_row["status"] not in (ExecutionStatus.RUNNING.value, ExecutionStatus.PAUSED.value, ExecutionStatus.CANCELLED.value, ExecutionStatus.COMPLETED.value):
        exec_row = _transition_execution(
            con,
            exec_row,
            ExecutionStatus.RUNNING,
            step=f"Completed {mod['name']}; advancing",
            last_successful_module_id=module_id,
            clear_active_req=True,
        )
    else:
        con.execute("UPDATE project_executions SET last_successful_module_id=?, updated_at=? WHERE id=?", (module_id, _now(), exec_row["id"]))

    _record_orch_event(
        con,
        project_id=mod["project_id"],
        execution_id=exec_row["id"],
        event_type="review_approved",
        phase_id=mod["phase_id"],
        module_id=module_id,
        payload={"review_id": review_id},
        event_uid=f"mod-approved:{module_id}:{review_id or 'latest'}",
    )

    handle_phase_completion(con, mod["phase_id"], actor=actor)
    return advance_project_execution(con, mod["project_id"], actor=actor)


# ---------------------------------------------------------------------------
# Project Completion Verification (Section 8)
# ---------------------------------------------------------------------------


def verify_project_completion(con: sqlite3.Connection, project_id: str, *, actor: str = "orchestrator") -> dict[str, Any]:
    proj = pstore.get_project(con, project_id)
    outstanding: list[str] = []

    approved_plan = con.execute(
        "SELECT id, version FROM project_plans WHERE project_id=? AND status='approved' ORDER BY version DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if not approved_plan:
        outstanding.append("No approved plan exists.")
    if not proj.get("execution_authorized"):
        outstanding.append("Project execution was not authorized.")

    phases = pstore.list_phases(con, project_id, include_modules=False)
    if not phases:
        outstanding.append("Project has no phases.")
    incomplete_phases = [p["name"] for p in phases if p["status"] != PhaseStatus.COMPLETED.value]
    if incomplete_phases:
        outstanding.append(f"Incomplete phases: {', '.join(incomplete_phases)}.")

    modules = pstore.list_modules(con, project_id=project_id)
    if not modules:
        outstanding.append("Project has no modules.")
    incomplete_mods = [f"{m['name']} ({m['status']})" for m in modules if m["status"] != ModuleState.COMPLETED.value]
    if incomplete_mods:
        outstanding.append(f"Incomplete modules: {', '.join(incomplete_mods)}.")

    blocked_mods = [m["name"] for m in modules if m["status"] == ModuleState.BLOCKED.value]
    if blocked_mods:
        outstanding.append(f"Blocked modules remain: {', '.join(blocked_mods)}.")

    active_leases = con.execute(
        "SELECT COUNT(*) FROM modules WHERE project_id=? AND lease_token IS NOT NULL",
        (project_id,),
    ).fetchone()[0]
    if active_leases:
        outstanding.append("Active module execution leases remain.")

    active_bridge = con.execute(
        "SELECT COUNT(*) FROM bridge_queue WHERE project_id=? AND status IN ('pending', 'delivered')",
        (project_id,),
    ).fetchone()[0]
    if active_bridge:
        outstanding.append("Active bridge queue requests remain.")

    active_attempts = con.execute(
        "SELECT COUNT(*) FROM execution_attempts WHERE project_id=? AND status='active'",
        (project_id,),
    ).fetchone()[0]
    if active_attempts:
        outstanding.append("Active execution attempts remain.")

    req_cov = None
    if approved_plan:
        req_cov = pplan.get_requirement_coverage(con, approved_plan["id"])
        uncov_mand = [r["req_key"] for r in req_cov["uncovered_requirements"] if r["mandatory"]]
        if uncov_mand:
            outstanding.append(f"Uncovered mandatory requirements: {', '.join(uncov_mand)}.")

    # Verify every module has an approved review
    approved_reviews = con.execute(
        "SELECT COUNT(*) FROM reviews WHERE project_id=? AND decision='approved'",
        (project_id,),
    ).fetchone()[0]
    if modules and approved_reviews < len(modules):
        outstanding.append("Not all modules have an approved independent review.")

    from backend.hardening import check_project_invariants, log_structured

    inv = check_project_invariants(con, project_id)
    if not inv["healthy"]:
        for v in inv["violations"]:
            outstanding.append(f"Invariant violation [{v['code']}]: {v['detail']}")

    if outstanding:
        return {"verified": False, "project_id": project_id, "outstanding_conditions": outstanding}

    ts = _now()
    exec_row = _get_exec_row(con, project_id)
    total_attempts = con.execute("SELECT COUNT(*) FROM execution_attempts WHERE project_id=?", (project_id,)).fetchone()[0]
    correction_attempts = con.execute("SELECT COUNT(*) FROM execution_attempts WHERE project_id=? AND attempt_type='revision'", (project_id,)).fetchone()[0]
    duration = (ts - float(exec_row["started_at"])) if exec_row and exec_row["started_at"] else 0.0

    report_id = str(uuid.uuid4())
    report = {
        "report_id": report_id,
        "project_id": project_id,
        "approved_plan_id": approved_plan["id"],
        "approved_plan_version": approved_plan["version"],
        "total_phases": len(phases),
        "total_modules": len(modules),
        "completed_modules": len(modules),
        "approved_reviews": approved_reviews,
        "total_attempts": total_attempts,
        "correction_attempts": correction_attempts,
        "blocked_modules": 0,
        "requirement_coverage": req_cov["summary"] if req_cov else {},
        "total_execution_duration_seconds": round(duration, 3),
        "completed_at": ts,
    }

    con.execute(
        """
        INSERT INTO completion_reports(id, project_id, execution_id, approved_plan_id, approved_plan_version, report_json, created_at)
        VALUES(?,?,?,?,?,?,?)
        """,
        (report_id, project_id, exec_row["id"] if exec_row else None, approved_plan["id"], approved_plan["version"], _dumps(report), ts),
    )
    con.execute("UPDATE projects SET status=?, updated_at=? WHERE id=?", (ProjectStatus.COMPLETED.value, ts, project_id))

    if exec_row and exec_row["status"] != ExecutionStatus.COMPLETED.value:
        if exec_row["status"] != ExecutionStatus.RUNNING.value:
            exec_row = _transition_execution(con, exec_row, ExecutionStatus.RUNNING, step="Finalizing completion")
        _transition_execution(
            con,
            exec_row,
            ExecutionStatus.COMPLETED,
            step="Project completed and verified",
            clear_active_req=True,
        )
        _record_orch_event(
            con,
            project_id=project_id,
            execution_id=exec_row["id"],
            event_type="project_completed",
            payload={"report_id": report_id},
            event_uid=f"project-done:{project_id}",
        )
    return {"verified": True, "project_id": project_id, "report": report}


# ---------------------------------------------------------------------------
# Pause, Resume, Stop, Recover & Queries (Sections 11, 12, 13, 14)
# ---------------------------------------------------------------------------


def pause_project_execution(con: sqlite3.Connection, project_id: str, *, reason: str = "Paused by user") -> dict[str, Any]:
    exec_row = _get_exec_row(con, project_id)
    if not exec_row:
        raise pstore.NotFoundError(f"No execution session found for project '{project_id}'.")
    if exec_row["status"] in (ExecutionStatus.COMPLETED.value, ExecutionStatus.CANCELLED.value):
        raise pstore.ConflictError(f"Cannot pause execution in terminal status '{exec_row['status']}'.")
    if exec_row["status"] != ExecutionStatus.PAUSED.value:
        con.execute("UPDATE project_executions SET pre_pause_status=? WHERE id=?", (exec_row["status"], exec_row["id"]))
        _transition_execution(con, exec_row, ExecutionStatus.PAUSED, step=f"Paused: {reason}")
    pstore.pause_project(con, project_id, reason=reason)
    return get_execution_status(con, project_id)


def resume_project_execution(con: sqlite3.Connection, project_id: str, *, reason: str = "Resumed by user") -> dict[str, Any]:
    exec_row = _get_exec_row(con, project_id)
    if not exec_row:
        raise pstore.NotFoundError(f"No execution session found for project '{project_id}'.")
    if exec_row["status"] != ExecutionStatus.PAUSED.value:
        raise pstore.ConflictError(f"Execution is not paused (current status: '{exec_row['status']}').")
    proj = pstore.resume_project(con, project_id, reason=reason)
    if not proj.get("execution_authorized"):
        raise pstore.ConflictError("Execution authorization is missing.")
    target = ExecutionStatus(exec_row["pre_pause_status"] or ExecutionStatus.RUNNING.value)
    if target == ExecutionStatus.PAUSED:
        target = ExecutionStatus.RUNNING
    con.execute("UPDATE project_executions SET pre_pause_status=NULL WHERE id=?", (exec_row["id"],))
    _transition_execution(con, exec_row, target, step=f"Resumed: {reason}")
    return advance_project_execution(con, project_id, actor="resume")


def stop_project_execution(con: sqlite3.Connection, project_id: str, *, reason: str = "Stopped by user") -> dict[str, Any]:
    exec_row = _get_exec_row(con, project_id)
    if not exec_row:
        raise pstore.NotFoundError(f"No execution session found for project '{project_id}'.")
    if exec_row["status"] in (ExecutionStatus.COMPLETED.value, ExecutionStatus.CANCELLED.value):
        return get_execution_status(con, project_id)
    ts = _now()
    # Release active module leases safely without marking unfinished modules completed
    con.execute("UPDATE modules SET lease_token=NULL, lease_expires_at=NULL, active_owner=NULL, updated_at=? WHERE project_id=?", (ts, project_id))
    _transition_execution(con, exec_row, ExecutionStatus.CANCELLED, step=f"Stopped: {reason}", clear_active_req=True)
    con.execute("UPDATE projects SET status=?, updated_at=? WHERE id=?", (ProjectStatus.CANCELLED.value, ts, project_id))
    return get_execution_status(con, project_id)


def recover_project_execution(con: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    """Recover pending execution state after restart or transient interruption with bounded infra retries."""
    exec_row = _get_exec_row(con, project_id)
    if not exec_row:
        raise pstore.NotFoundError(f"No execution session found for project '{project_id}'.")
    if exec_row["status"] in (ExecutionStatus.COMPLETED.value, ExecutionStatus.CANCELLED.value):
        raise pstore.ConflictError(f"Cannot recover execution in terminal status '{exec_row['status']}'.")

    keys = exec_row.keys()
    infra_retries = int(exec_row["infra_retry_count"]) if "infra_retry_count" in keys else 0
    max_infra = int(exec_row["max_infra_retries"]) if "max_infra_retries" in keys else 3
    if infra_retries >= max_infra:
        reason = f"Infrastructure recovery budget exhausted ({infra_retries}/{max_infra})."
        _transition_execution(
            con,
            exec_row,
            ExecutionStatus.FAILED,
            step="Recovery budget exhausted",
            failure_reason=reason,
            failure_category="infra_retry_exhausted",
        )
        return {"exhausted": True, "detail": reason, "status": ExecutionStatus.FAILED.value}

    ts = _now()
    # Mark expired Phase 3/4/5 bridge requests as expired before reclaiming delivered leases
    con.execute(
        "UPDATE bridge_queue SET status='expired', lease_token=NULL, lease_expires_at=NULL, worker_id=NULL "
        "WHERE project_id=? AND status IN ('pending', 'delivered') AND expires_at IS NOT NULL AND expires_at < ?",
        (project_id, ts),
    )
    # Reclaim expired bridge deliveries
    reclaimed_bridge = con.execute(
        "UPDATE bridge_queue SET status='pending', lease_token=NULL, lease_expires_at=NULL, worker_id=NULL "
        "WHERE project_id=? AND status='delivered' AND (lease_expires_at IS NULL OR lease_expires_at < ?)",
        (project_id, ts),
    ).rowcount
    # Reclaim expired module execution leases (never mark uncertain modules completed)
    reclaimed_leases = con.execute(
        "UPDATE modules SET lease_token=NULL, lease_expires_at=NULL, active_owner=NULL, updated_at=? "
        "WHERE project_id=? AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
        (ts, project_id, ts),
    ).rowcount

    if "infra_retry_count" in keys:
        con.execute(
            "UPDATE project_executions SET infra_retry_count=infra_retry_count+1, recovery_attempts=recovery_attempts+1, updated_at=? WHERE id=?",
            (ts, exec_row["id"]),
        )

    ev_id = _record_orch_event(
        con,
        project_id=project_id,
        execution_id=exec_row["id"],
        event_type="execution_recovered",
        payload={
            "status": exec_row["status"],
            "reclaimed_bridge": reclaimed_bridge,
            "reclaimed_leases": reclaimed_leases,
            "infra_retry_count": infra_retries + 1,
        },
    )
    from backend.hardening import log_structured

    log_structured(
        "info",
        "recover_project_execution",
        "recovered",
        project_id=project_id,
        execution_id=exec_row["id"],
        event_id=ev_id,
        detail=f"reclaimed_bridge={reclaimed_bridge} reclaimed_leases={reclaimed_leases}",
    )
    return advance_project_execution(con, project_id, actor="recovery")


def get_execution_status(con: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    proj = pstore.get_project(con, project_id)
    exec_row = _get_exec_row(con, project_id)
    modules = pstore.list_modules(con, project_id=project_id)
    phases = pstore.list_phases(con, project_id, include_modules=False)

    counts = {
        "total": len(modules),
        "completed": sum(1 for m in modules if m["status"] == ModuleState.COMPLETED.value),
        "pending": sum(1 for m in modules if m["status"] == ModuleState.PLANNED.value),
        "executing": sum(1 for m in modules if m["status"] in (ModuleState.EXECUTING.value, ModuleState.REVISING.value)),
        "awaiting_prompt": sum(1 for m in modules if m["status"] == ModuleState.PROMPT_REQUESTED.value),
        "awaiting_agent": sum(1 for m in modules if m["status"] in (ModuleState.PROMPT_READY.value, ModuleState.FIX_PROMPT_READY.value)),
        "awaiting_review": sum(1 for m in modules if m["status"] in (ModuleState.SUBMISSION_RECEIVED.value, ModuleState.REVIEW_NEEDED.value)),
        "awaiting_correction": sum(1 for m in modules if m["status"] == ModuleState.CHANGES_NEEDED.value),
        "blocked": sum(1 for m in modules if m["status"] == ModuleState.BLOCKED.value),
    }

    report_row = con.execute(
        "SELECT report_json FROM completion_reports WHERE project_id=? ORDER BY created_at DESC LIMIT 1",
        (project_id,),
    ).fetchone()

    return {
        "project": proj,
        "execution": dict(exec_row) if exec_row else None,
        "phases_summary": [{"id": p["id"], "phase_number": p["phase_number"], "name": p["name"], "status": p["status"]} for p in phases],
        "module_counts": counts,
        "active_modules": [m for m in modules if m["status"] in {s.value for s in ACTIVE_IN_FLIGHT_MODULE_STATES}],
        "next_eligible_module": pstore.get_next_eligible_module(con, project_id),
        "completion_report": _loads(report_row["report_json"], None) if report_row else None,
    }


def get_execution_queue(con: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    pstore.get_project(con, project_id)
    rows = con.execute(
        "SELECT * FROM bridge_queue WHERE project_id=? ORDER BY id DESC LIMIT 50",
        (project_id,),
    ).fetchall()
    return {"project_id": project_id, "queue": [pr_store._serialize_bridge_request(r) for r in rows]}


def get_orchestration_events(con: sqlite3.Connection, project_id: str, limit: int = 200) -> list[dict[str, Any]]:
    pstore.get_project(con, project_id)
    rows = con.execute(
        "SELECT * FROM orchestration_events WHERE project_id=? ORDER BY id ASC LIMIT ?",
        (project_id, limit),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "event_uid": r["event_uid"],
            "project_id": r["project_id"],
            "execution_id": r["execution_id"],
            "event_type": r["event_type"],
            "phase_id": r["phase_id"],
            "module_id": r["module_id"],
            "request_id": r["request_id"],
            "correlation_id": r["correlation_id"],
            "payload": _loads(r["payload_json"], {}),
            "processing_status": r["processing_status"],
            "error_detail": r["error_detail"],
            "created_at": r["created_at"],
            "processed_at": r["processed_at"],
        }
        for r in rows
    ]


def get_completion_report(con: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    pstore.get_project(con, project_id)
    row = con.execute(
        "SELECT report_json FROM completion_reports WHERE project_id=? ORDER BY created_at DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if not row:
        return verify_project_completion(con, project_id)
    return {"verified": True, "project_id": project_id, "report": _loads(row["report_json"], {})}

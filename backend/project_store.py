from __future__ import annotations

import json
import secrets
import sqlite3
import time
import uuid
from typing import Any

from backend.state_machine import (
    ACTIVE_IN_FLIGHT_MODULE_STATES,
    TERMINAL_PROJECT_STATUSES,
    ModuleState,
    PhaseStatus,
    ProjectStatus,
    ReviewDecision,
    StateTransitionError,
    validate_module_transition,
    validate_phase_transition,
)

MODULE_LEASE_SECONDS = 900


class NotFoundError(LookupError):
    pass


class ConflictError(RuntimeError):
    pass


class DomainValidationError(ValueError):
    pass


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


def init_lifecycle_schema(con: sqlite3.Connection) -> None:
    """Create and migrate Phase 1 project lifecycle tables non-destructively."""
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS projects (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            project_path TEXT,
            original_requirements TEXT NOT NULL,
            finalized_requirements TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'draft',
            pre_pause_status TEXT,
            total_phases INTEGER NOT NULL DEFAULT 0,
            total_modules INTEGER NOT NULL DEFAULT 0,
            current_phase_id TEXT,
            current_module_id TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS phases (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            phase_number INTEGER NOT NULL,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            objectives_json TEXT NOT NULL DEFAULT '[]',
            acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'planned',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            completed_at REAL,
            UNIQUE(project_id, phase_number)
        );

        CREATE TABLE IF NOT EXISTS phase_dependencies (
            phase_id TEXT NOT NULL REFERENCES phases(id) ON DELETE CASCADE,
            depends_on_phase_id TEXT NOT NULL REFERENCES phases(id) ON DELETE CASCADE,
            PRIMARY KEY (phase_id, depends_on_phase_id),
            CHECK (phase_id != depends_on_phase_id)
        );

        CREATE TABLE IF NOT EXISTS modules (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            phase_id TEXT NOT NULL REFERENCES phases(id) ON DELETE CASCADE,
            module_number INTEGER NOT NULL,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            implementation_objectives_json TEXT NOT NULL DEFAULT '[]',
            technical_requirements_json TEXT NOT NULL DEFAULT '[]',
            acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
            expected_deliverables_json TEXT NOT NULL DEFAULT '[]',
            testing_requirements_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'planned',
            execution_attempt_count INTEGER NOT NULL DEFAULT 0,
            review_attempt_count INTEGER NOT NULL DEFAULT 0,
            active_owner TEXT,
            lease_token TEXT,
            lease_expires_at REAL,
            latest_prompt TEXT,
            latest_fix_instructions TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            completed_at REAL,
            UNIQUE(phase_id, module_number)
        );

        CREATE TABLE IF NOT EXISTS module_dependencies (
            module_id TEXT NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
            depends_on_module_id TEXT NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
            PRIMARY KEY (module_id, depends_on_module_id),
            CHECK (module_id != depends_on_module_id)
        );

        CREATE TABLE IF NOT EXISTS execution_attempts (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            phase_id TEXT NOT NULL REFERENCES phases(id) ON DELETE CASCADE,
            module_id TEXT NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
            attempt_number INTEGER NOT NULL,
            attempt_type TEXT NOT NULL DEFAULT 'initial',
            owner_id TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            prompt_text TEXT,
            started_at REAL NOT NULL,
            completed_at REAL,
            created_at REAL NOT NULL,
            UNIQUE(module_id, attempt_number)
        );

        CREATE TABLE IF NOT EXISTS submissions (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            phase_id TEXT NOT NULL REFERENCES phases(id) ON DELETE CASCADE,
            module_id TEXT NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
            execution_attempt_id TEXT NOT NULL REFERENCES execution_attempts(id) ON DELETE CASCADE,
            idempotency_key TEXT,
            summary TEXT NOT NULL,
            tests_run TEXT NOT NULL DEFAULT '',
            exit_code INTEGER,
            changed_files_json TEXT NOT NULL DEFAULT '[]',
            unresolved_items_json TEXT NOT NULL DEFAULT '[]',
            diff_summary TEXT NOT NULL DEFAULT '',
            artifacts_json TEXT NOT NULL DEFAULT '[]',
            submitted_by TEXT NOT NULL DEFAULT 'antigravity',
            created_at REAL NOT NULL,
            UNIQUE(module_id, idempotency_key)
        );

        CREATE TABLE IF NOT EXISTS reviews (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            phase_id TEXT NOT NULL REFERENCES phases(id) ON DELETE CASCADE,
            module_id TEXT NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
            submission_id TEXT NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
            execution_attempt_id TEXT NOT NULL REFERENCES execution_attempts(id) ON DELETE CASCADE,
            review_attempt_number INTEGER NOT NULL,
            review_status TEXT NOT NULL DEFAULT 'completed',
            identified_issues_json TEXT NOT NULL DEFAULT '[]',
            missing_requirements_json TEXT NOT NULL DEFAULT '[]',
            failed_acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
            required_modifications_json TEXT NOT NULL DEFAULT '[]',
            decision TEXT NOT NULL,
            correction_instructions TEXT NOT NULL DEFAULT '',
            reviewer_notes TEXT NOT NULL DEFAULT '',
            reviewed_at REAL NOT NULL,
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS state_transitions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            phase_id TEXT REFERENCES phases(id) ON DELETE CASCADE,
            module_id TEXT REFERENCES modules(id) ON DELETE CASCADE,
            execution_attempt_id TEXT REFERENCES execution_attempts(id) ON DELETE SET NULL,
            from_state TEXT NOT NULL,
            to_state TEXT NOT NULL,
            valid INTEGER NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            actor TEXT NOT NULL DEFAULT 'system',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS project_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            phase_id TEXT REFERENCES phases(id) ON DELETE CASCADE,
            module_id TEXT REFERENCES modules(id) ON DELETE CASCADE,
            execution_attempt_id TEXT REFERENCES execution_attempts(id) ON DELETE SET NULL,
            event_type TEXT NOT NULL,
            actor TEXT NOT NULL DEFAULT 'system',
            payload_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_projects_status ON projects(status, created_at);
        CREATE INDEX IF NOT EXISTS idx_phases_project ON phases(project_id, phase_number);
        CREATE INDEX IF NOT EXISTS idx_modules_project_phase ON modules(project_id, phase_id, module_number);
        CREATE INDEX IF NOT EXISTS idx_modules_status ON modules(project_id, status);
        CREATE INDEX IF NOT EXISTS idx_attempts_module ON execution_attempts(module_id, attempt_number);
        CREATE INDEX IF NOT EXISTS idx_submissions_module ON submissions(module_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_reviews_module ON reviews(module_id, review_attempt_number);
        CREATE INDEX IF NOT EXISTS idx_reviews_submission ON reviews(submission_id);
        CREATE INDEX IF NOT EXISTS idx_transitions_module ON state_transitions(module_id, id);
        CREATE INDEX IF NOT EXISTS idx_transitions_project ON state_transitions(project_id, id);
        CREATE INDEX IF NOT EXISTS idx_project_events_query ON project_events(project_id, phase_id, module_id, execution_attempt_id, id);
        """
    )


def record_project_event(
    con: sqlite3.Connection,
    project_id: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    phase_id: str | None = None,
    module_id: str | None = None,
    execution_attempt_id: str | None = None,
    actor: str = "system",
    timestamp: float | None = None,
) -> int:
    ts = timestamp if timestamp is not None else _now()
    cur = con.execute(
        """
        INSERT INTO project_events(
            project_id, phase_id, module_id, execution_attempt_id,
            event_type, actor, payload_json, created_at
        ) VALUES(?,?,?,?,?,?,?,?)
        """,
        (project_id, phase_id, module_id, execution_attempt_id, event_type, actor, _dumps(payload or {}), ts),
    )
    return int(cur.lastrowid)


def record_state_transition(
    con: sqlite3.Connection,
    *,
    project_id: str,
    phase_id: str | None,
    module_id: str | None,
    execution_attempt_id: str | None,
    from_state: str,
    to_state: str,
    valid: bool,
    reason: str = "",
    actor: str = "system",
    metadata: dict[str, Any] | None = None,
    timestamp: float | None = None,
) -> int:
    ts = timestamp if timestamp is not None else _now()
    cur = con.execute(
        """
        INSERT INTO state_transitions(
            project_id, phase_id, module_id, execution_attempt_id,
            from_state, to_state, valid, reason, actor, metadata_json, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            project_id,
            phase_id,
            module_id,
            execution_attempt_id,
            from_state,
            to_state,
            1 if valid else 0,
            reason,
            actor,
            _dumps(metadata or {}),
            ts,
        ),
    )
    return int(cur.lastrowid)


def _refresh_project_counts(con: sqlite3.Connection, project_id: str, timestamp: float) -> None:
    phase_count = con.execute("SELECT COUNT(*) FROM phases WHERE project_id=?", (project_id,)).fetchone()[0]
    module_count = con.execute("SELECT COUNT(*) FROM modules WHERE project_id=?", (project_id,)).fetchone()[0]
    con.execute(
        "UPDATE projects SET total_phases=?, total_modules=?, updated_at=? WHERE id=?",
        (phase_count, module_count, timestamp, project_id),
    )


def _serialize_project(con: sqlite3.Connection, row: sqlite3.Row, include_history: bool = False) -> dict[str, Any]:
    data = dict(row)
    data.pop("pre_pause_status", None)
    if include_history:
        data["history"] = query_events(con, project_id=row["id"])
    return data


def _serialize_phase(con: sqlite3.Connection, row: sqlite3.Row, include_modules: bool = True) -> dict[str, Any]:
    deps = [
        r["depends_on_phase_id"]
        for r in con.execute(
            "SELECT depends_on_phase_id FROM phase_dependencies WHERE phase_id=? ORDER BY depends_on_phase_id",
            (row["id"],),
        ).fetchall()
    ]
    data = {
        "id": row["id"],
        "project_id": row["project_id"],
        "phase_number": row["phase_number"],
        "name": row["name"],
        "description": row["description"],
        "objectives": _loads(row["objectives_json"], []),
        "dependencies": deps,
        "acceptance_criteria": _loads(row["acceptance_criteria_json"], []),
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
    }
    if include_modules:
        mod_rows = con.execute(
            "SELECT * FROM modules WHERE phase_id=? ORDER BY module_number ASC",
            (row["id"],),
        ).fetchall()
        data["associated_modules"] = [_serialize_module(con, m) for m in mod_rows]
    return data


def _serialize_module(con: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    deps = [
        r["depends_on_module_id"]
        for r in con.execute(
            "SELECT depends_on_module_id FROM module_dependencies WHERE module_id=? ORDER BY depends_on_module_id",
            (row["id"],),
        ).fetchall()
    ]
    data = {
        "id": row["id"],
        "project_id": row["project_id"],
        "phase_id": row["phase_id"],
        "module_number": row["module_number"],
        "name": row["name"],
        "description": row["description"],
        "implementation_objectives": _loads(row["implementation_objectives_json"], []),
        "technical_requirements": _loads(row["technical_requirements_json"], []),
        "dependencies": deps,
        "acceptance_criteria": _loads(row["acceptance_criteria_json"], []),
        "expected_deliverables": _loads(row["expected_deliverables_json"], []),
        "testing_requirements": _loads(row["testing_requirements_json"], []),
        "status": row["status"],
        "execution_attempt_count": row["execution_attempt_count"],
        "review_attempt_count": row["review_attempt_count"],
        "active_owner": row["active_owner"],
        "latest_prompt": row["latest_prompt"],
        "latest_fix_instructions": row["latest_fix_instructions"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
    }
    return data


def _serialize_submission(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "phase_id": row["phase_id"],
        "module_id": row["module_id"],
        "execution_attempt_id": row["execution_attempt_id"],
        "idempotency_key": row["idempotency_key"],
        "summary": row["summary"],
        "tests_run": row["tests_run"],
        "exit_code": row["exit_code"],
        "changed_files": _loads(row["changed_files_json"], []),
        "unresolved_items": _loads(row["unresolved_items_json"], []),
        "diff_summary": row["diff_summary"],
        "artifacts": _loads(row["artifacts_json"], []),
        "submitted_by": row["submitted_by"],
        "created_at": row["created_at"],
    }


def _serialize_review(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "phase_id": row["phase_id"],
        "module_id": row["module_id"],
        "submission_id": row["submission_id"],
        "execution_attempt_id": row["execution_attempt_id"],
        "review_attempt_number": row["review_attempt_number"],
        "review_status": row["review_status"],
        "identified_issues": _loads(row["identified_issues_json"], []),
        "missing_requirements": _loads(row["missing_requirements_json"], []),
        "failed_acceptance_criteria": _loads(row["failed_acceptance_criteria_json"], []),
        "required_modifications": _loads(row["required_modifications_json"], []),
        "decision": row["decision"],
        "correction_instructions": row["correction_instructions"],
        "reviewer_notes": row["reviewer_notes"],
        "reviewed_at": row["reviewed_at"],
        "created_at": row["created_at"],
    }


# ---------------------------------------------------------------------------
# Project Operations (Module 1.1)
# ---------------------------------------------------------------------------


def create_project(
    con: sqlite3.Connection,
    *,
    name: str,
    description: str,
    original_requirements: str,
    finalized_requirements: str | None = None,
    project_path: str | None = None,
    status: str = ProjectStatus.DRAFT.value,
) -> dict[str, Any]:
    if status not in {s.value for s in ProjectStatus}:
        raise DomainValidationError(f"Invalid project status '{status}'.")
    project_id = str(uuid.uuid4())
    ts = _now()
    finalized = finalized_requirements if finalized_requirements is not None else original_requirements
    con.execute(
        """
        INSERT INTO projects(
            id, name, description, project_path, original_requirements,
            finalized_requirements, status, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?)
        """,
        (project_id, name, description, project_path, original_requirements, finalized, status, ts, ts),
    )
    record_project_event(
        con,
        project_id,
        "project_created",
        {"name": name, "status": status},
        timestamp=ts,
    )
    return get_project(con, project_id, include_history=True)


def get_project(con: sqlite3.Connection, project_id: str, include_history: bool = False) -> dict[str, Any]:
    row = con.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if not row:
        raise NotFoundError(f"Project '{project_id}' not found.")
    return _serialize_project(con, row, include_history=include_history)


def list_projects(con: sqlite3.Connection, limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
    if status:
        rows = con.execute(
            "SELECT * FROM projects WHERE status=? ORDER BY created_at DESC LIMIT ?",
            (status, limit),
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT * FROM projects ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_serialize_project(con, r) for r in rows]


def update_project(
    con: sqlite3.Connection,
    project_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    finalized_requirements: str | None = None,
    status: str | None = None,
    project_path: str | None = None,
) -> dict[str, Any]:
    row = con.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if not row:
        raise NotFoundError(f"Project '{project_id}' not found.")
    if status is not None and status not in {s.value for s in ProjectStatus}:
        raise DomainValidationError(f"Invalid project status '{status}'.")
    ts = _now()
    # original_requirements is intentionally never overwritten.
    con.execute(
        """
        UPDATE projects
        SET name=?, description=?, finalized_requirements=?, status=?, project_path=?, updated_at=?
        WHERE id=?
        """,
        (
            name if name is not None else row["name"],
            description if description is not None else row["description"],
            finalized_requirements if finalized_requirements is not None else row["finalized_requirements"],
            status if status is not None else row["status"],
            project_path if project_path is not None else row["project_path"],
            ts,
            project_id,
        ),
    )
    record_project_event(
        con,
        project_id,
        "project_updated",
        {"status": status or row["status"]},
        timestamp=ts,
    )
    return get_project(con, project_id)


def pause_project(con: sqlite3.Connection, project_id: str, reason: str = "Paused by user") -> dict[str, Any]:
    row = con.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if not row:
        raise NotFoundError(f"Project '{project_id}' not found.")
    current = ProjectStatus(row["status"])
    if current in TERMINAL_PROJECT_STATUSES:
        raise ConflictError(f"Cannot pause project in terminal status '{current.value}'.")
    if current == ProjectStatus.PAUSED:
        return _serialize_project(con, row)
    ts = _now()
    con.execute(
        "UPDATE projects SET status=?, pre_pause_status=?, updated_at=? WHERE id=?",
        (ProjectStatus.PAUSED.value, current.value, ts, project_id),
    )
    record_project_event(con, project_id, "project_paused", {"previous_status": current.value, "reason": reason}, timestamp=ts)
    return get_project(con, project_id)


def resume_project(con: sqlite3.Connection, project_id: str, reason: str = "Resumed by user") -> dict[str, Any]:
    row = con.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if not row:
        raise NotFoundError(f"Project '{project_id}' not found.")
    current = ProjectStatus(row["status"])
    if current != ProjectStatus.PAUSED:
        raise ConflictError(f"Project is not paused (current status: '{current.value}').")
    target = row["pre_pause_status"] or ProjectStatus.READY.value
    if target == ProjectStatus.PAUSED.value:
        target = ProjectStatus.READY.value
    ts = _now()
    con.execute(
        "UPDATE projects SET status=?, pre_pause_status=NULL, updated_at=? WHERE id=?",
        (target, ts, project_id),
    )
    record_project_event(con, project_id, "project_resumed", {"resumed_status": target, "reason": reason}, timestamp=ts)
    return get_project(con, project_id)


# ---------------------------------------------------------------------------
# Dependency Graph Helpers
# ---------------------------------------------------------------------------


def _would_create_cycle(
    con: sqlite3.Connection,
    table: str,
    child_col: str,
    parent_col: str,
    node_id: str,
    new_deps: list[str],
) -> bool:
    if node_id in new_deps:
        return True
    # Check if any dependency transitively depends on node_id.
    visited: set[str] = set()
    stack = list(new_deps)
    while stack:
        curr = stack.pop()
        if curr == node_id:
            return True
        if curr in visited:
            continue
        visited.add(curr)
        rows = con.execute(f"SELECT {parent_col} FROM {table} WHERE {child_col}=?", (curr,)).fetchall()
        for r in rows:
            stack.append(r[0])
    return False


# ---------------------------------------------------------------------------
# Phase Operations (Module 1.2)
# ---------------------------------------------------------------------------


def create_phase(
    con: sqlite3.Connection,
    project_id: str,
    *,
    phase_number: int,
    name: str,
    description: str = "",
    objectives: list[str] | None = None,
    dependencies: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
) -> dict[str, Any]:
    get_project(con, project_id)
    dup = con.execute(
        "SELECT id FROM phases WHERE project_id=? AND phase_number=?",
        (project_id, phase_number),
    ).fetchone()
    if dup:
        raise ConflictError(f"Phase number {phase_number} already exists in project '{project_id}'.")

    dep_ids = list(dict.fromkeys(d.strip() for d in (dependencies or []) if d and d.strip()))
    for dep_id in dep_ids:
        dep_row = con.execute("SELECT project_id FROM phases WHERE id=?", (dep_id,)).fetchone()
        if not dep_row:
            raise NotFoundError(f"Dependency phase '{dep_id}' not found.")
        if dep_row["project_id"] != project_id:
            raise DomainValidationError(f"Dependency phase '{dep_id}' belongs to a different project.")

    phase_id = str(uuid.uuid4())
    if _would_create_cycle(con, "phase_dependencies", "phase_id", "depends_on_phase_id", phase_id, dep_ids):
        raise DomainValidationError("Circular phase dependency detected.")

    ts = _now()
    con.execute(
        """
        INSERT INTO phases(
            id, project_id, phase_number, name, description,
            objectives_json, acceptance_criteria_json, status, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?)
        """,
        (
            phase_id,
            project_id,
            phase_number,
            name,
            description,
            _dumps(objectives or []),
            _dumps(acceptance_criteria or []),
            PhaseStatus.PLANNED.value,
            ts,
            ts,
        ),
    )
    for dep_id in dep_ids:
        con.execute(
            "INSERT INTO phase_dependencies(phase_id, depends_on_phase_id) VALUES(?,?)",
            (phase_id, dep_id),
        )
    _refresh_project_counts(con, project_id, ts)
    record_project_event(
        con,
        project_id,
        "phase_created",
        {"phase_number": phase_number, "name": name, "dependencies": dep_ids},
        phase_id=phase_id,
        timestamp=ts,
    )
    return get_phase(con, phase_id)


def get_phase(con: sqlite3.Connection, phase_id: str, include_modules: bool = True) -> dict[str, Any]:
    row = con.execute("SELECT * FROM phases WHERE id=?", (phase_id,)).fetchone()
    if not row:
        raise NotFoundError(f"Phase '{phase_id}' not found.")
    return _serialize_phase(con, row, include_modules=include_modules)


def list_phases(con: sqlite3.Connection, project_id: str, include_modules: bool = True) -> list[dict[str, Any]]:
    get_project(con, project_id)
    rows = con.execute(
        "SELECT * FROM phases WHERE project_id=? ORDER BY phase_number ASC",
        (project_id,),
    ).fetchall()
    return [_serialize_phase(con, r, include_modules=include_modules) for r in rows]


def _check_phase_dependencies_completed(con: sqlite3.Connection, phase_id: str) -> list[str]:
    incomplete = con.execute(
        """
        SELECT p.id, p.phase_number, p.status
        FROM phase_dependencies pd
        JOIN phases p ON p.id = pd.depends_on_phase_id
        WHERE pd.phase_id=? AND p.status != ?
        """,
        (phase_id, PhaseStatus.COMPLETED.value),
    ).fetchall()
    return [f"{r['id']} (phase {r['phase_number']}: {r['status']})" for r in incomplete]


def update_phase_status(
    con: sqlite3.Connection,
    phase_id: str,
    new_status: str,
    *,
    reason: str = "",
    actor: str = "system",
) -> dict[str, Any]:
    row = con.execute("SELECT * FROM phases WHERE id=?", (phase_id,)).fetchone()
    if not row:
        raise NotFoundError(f"Phase '{phase_id}' not found.")
    src, dst = validate_phase_transition(row["status"], new_status)

    if dst in (PhaseStatus.READY, PhaseStatus.RUNNING):
        unmet = _check_phase_dependencies_completed(con, phase_id)
        if unmet:
            raise ConflictError(
                f"Cannot move phase '{phase_id}' to '{dst.value}': unmet phase dependencies: {', '.join(unmet)}."
            )

    if dst == PhaseStatus.COMPLETED:
        uncompleted_modules = con.execute(
            "SELECT id, name, status FROM modules WHERE phase_id=? AND status != ?",
            (phase_id, ModuleState.COMPLETED.value),
        ).fetchall()
        if uncompleted_modules:
            names = ", ".join(f"{m['name']} ({m['status']})" for m in uncompleted_modules)
            raise ConflictError(
                f"Cannot complete phase '{phase_id}': modules not yet completed: {names}."
            )

    ts = _now()
    completed_at = ts if dst == PhaseStatus.COMPLETED else row["completed_at"]
    con.execute(
        "UPDATE phases SET status=?, completed_at=?, updated_at=? WHERE id=?",
        (dst.value, completed_at, ts, phase_id),
    )
    if dst == PhaseStatus.RUNNING:
        con.execute(
            "UPDATE projects SET current_phase_id=?, status=?, updated_at=? WHERE id=?",
            (phase_id, ProjectStatus.RUNNING.value, ts, row["project_id"]),
        )
    elif dst == PhaseStatus.COMPLETED:
        record_project_event(
            con,
            row["project_id"],
            "phase_completed",
            {"phase_number": row["phase_number"], "name": row["name"]},
            phase_id=phase_id,
            actor=actor,
            timestamp=ts,
        )
    record_state_transition(
        con,
        project_id=row["project_id"],
        phase_id=phase_id,
        module_id=None,
        execution_attempt_id=None,
        from_state=src.value,
        to_state=dst.value,
        valid=True,
        reason=reason,
        actor=actor,
        timestamp=ts,
    )
    return get_phase(con, phase_id)


# ---------------------------------------------------------------------------
# Module Operations (Module 1.3)
# ---------------------------------------------------------------------------


def create_module(
    con: sqlite3.Connection,
    project_id: str,
    phase_id: str,
    *,
    module_number: int,
    name: str,
    description: str = "",
    implementation_objectives: list[str] | None = None,
    technical_requirements: list[str] | None = None,
    dependencies: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
    expected_deliverables: list[str] | None = None,
    testing_requirements: list[str] | None = None,
) -> dict[str, Any]:
    get_project(con, project_id)
    phase_row = con.execute("SELECT project_id FROM phases WHERE id=?", (phase_id,)).fetchone()
    if not phase_row:
        raise NotFoundError(f"Phase '{phase_id}' not found.")
    if phase_row["project_id"] != project_id:
        raise DomainValidationError(f"Phase '{phase_id}' does not belong to project '{project_id}'.")

    dup = con.execute(
        "SELECT id FROM modules WHERE phase_id=? AND module_number=?",
        (phase_id, module_number),
    ).fetchone()
    if dup:
        raise ConflictError(f"Module number {module_number} already exists in phase '{phase_id}'.")

    dep_ids = list(dict.fromkeys(d.strip() for d in (dependencies or []) if d and d.strip()))
    for dep_id in dep_ids:
        dep_row = con.execute("SELECT project_id FROM modules WHERE id=?", (dep_id,)).fetchone()
        if not dep_row:
            raise NotFoundError(f"Dependency module '{dep_id}' not found.")
        if dep_row["project_id"] != project_id:
            raise DomainValidationError(f"Dependency module '{dep_id}' belongs to a different project.")

    module_id = str(uuid.uuid4())
    if _would_create_cycle(con, "module_dependencies", "module_id", "depends_on_module_id", module_id, dep_ids):
        raise DomainValidationError("Circular module dependency detected.")

    ts = _now()
    con.execute(
        """
        INSERT INTO modules(
            id, project_id, phase_id, module_number, name, description,
            implementation_objectives_json, technical_requirements_json,
            acceptance_criteria_json, expected_deliverables_json, testing_requirements_json,
            status, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            module_id,
            project_id,
            phase_id,
            module_number,
            name,
            description,
            _dumps(implementation_objectives or []),
            _dumps(technical_requirements or []),
            _dumps(acceptance_criteria or []),
            _dumps(expected_deliverables or []),
            _dumps(testing_requirements or []),
            ModuleState.PLANNED.value,
            ts,
            ts,
        ),
    )
    for dep_id in dep_ids:
        con.execute(
            "INSERT INTO module_dependencies(module_id, depends_on_module_id) VALUES(?,?)",
            (module_id, dep_id),
        )
    _refresh_project_counts(con, project_id, ts)
    record_project_event(
        con,
        project_id,
        "module_created",
        {"module_number": module_number, "name": name, "dependencies": dep_ids},
        phase_id=phase_id,
        module_id=module_id,
        timestamp=ts,
    )
    return get_module(con, module_id)


def get_module(con: sqlite3.Connection, module_id: str) -> dict[str, Any]:
    row = con.execute("SELECT * FROM modules WHERE id=?", (module_id,)).fetchone()
    if not row:
        raise NotFoundError(f"Module '{module_id}' not found.")
    return _serialize_module(con, row)


def list_modules(
    con: sqlite3.Connection,
    *,
    project_id: str | None = None,
    phase_id: str | None = None,
) -> list[dict[str, Any]]:
    if phase_id:
        get_phase(con, phase_id, include_modules=False)
        rows = con.execute(
            "SELECT * FROM modules WHERE phase_id=? ORDER BY module_number ASC",
            (phase_id,),
        ).fetchall()
    elif project_id:
        get_project(con, project_id)
        rows = con.execute(
            """
            SELECT m.* FROM modules m
            JOIN phases p ON p.id = m.phase_id
            WHERE m.project_id=?
            ORDER BY p.phase_number ASC, m.module_number ASC
            """,
            (project_id,),
        ).fetchall()
    else:
        rows = con.execute("SELECT * FROM modules ORDER BY created_at ASC").fetchall()
    return [_serialize_module(con, r) for r in rows]


def _check_module_dependencies_completed(con: sqlite3.Connection, module_id: str) -> list[str]:
    incomplete = con.execute(
        """
        SELECT m.id, m.name, m.status
        FROM module_dependencies md
        JOIN modules m ON m.id = md.depends_on_module_id
        WHERE md.module_id=? AND m.status != ?
        """,
        (module_id, ModuleState.COMPLETED.value),
    ).fetchall()
    return [f"{r['id']} ({r['name']}: {r['status']})" for r in incomplete]


def _get_active_in_flight_module(con: sqlite3.Connection, project_id: str, exclude_module_id: str | None = None) -> sqlite3.Row | None:
    placeholders = ",".join("?" for _ in ACTIVE_IN_FLIGHT_MODULE_STATES)
    params: list[Any] = [project_id, *[s.value for s in ACTIVE_IN_FLIGHT_MODULE_STATES]]
    sql = f"SELECT * FROM modules WHERE project_id=? AND status IN ({placeholders})"
    if exclude_module_id:
        sql += " AND id != ?"
        params.append(exclude_module_id)
    sql += " LIMIT 1"
    return con.execute(sql, params).fetchone()


def get_next_eligible_module(con: sqlite3.Connection, project_id: str) -> dict[str, Any] | None:
    proj = get_project(con, project_id)
    if proj["status"] in {
        ProjectStatus.PAUSED.value,
        ProjectStatus.BLOCKED.value,
        ProjectStatus.COMPLETED.value,
        ProjectStatus.FAILED.value,
        ProjectStatus.CANCELLED.value,
    }:
        return None

    # Rule 7: Next module cannot start while another module is in-flight (review/changes/executing/etc.).
    if _get_active_in_flight_module(con, project_id) is not None:
        return None

    candidates = con.execute(
        """
        SELECT m.*
        FROM modules m
        JOIN phases p ON p.id = m.phase_id
        WHERE m.project_id=? AND m.status=? AND p.status NOT IN (?, ?)
        ORDER BY p.phase_number ASC, m.module_number ASC
        """,
        (project_id, ModuleState.PLANNED.value, PhaseStatus.BLOCKED.value, PhaseStatus.FAILED.value),
    ).fetchall()

    for row in candidates:
        if _check_phase_dependencies_completed(con, row["phase_id"]):
            continue
        if _check_module_dependencies_completed(con, row["id"]):
            continue
        return _serialize_module(con, row)
    return None


# ---------------------------------------------------------------------------
# State Machine Transition Controller (Module 1.4)
# ---------------------------------------------------------------------------


def _get_latest_attempt(con: sqlite3.Connection, module_id: str) -> sqlite3.Row | None:
    return con.execute(
        "SELECT * FROM execution_attempts WHERE module_id=? ORDER BY attempt_number DESC LIMIT 1",
        (module_id,),
    ).fetchone()


def _get_latest_submission(con: sqlite3.Connection, module_id: str) -> sqlite3.Row | None:
    return con.execute(
        "SELECT * FROM submissions WHERE module_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (module_id,),
    ).fetchone()


def _get_latest_review_for_submission(con: sqlite3.Connection, submission_id: str) -> sqlite3.Row | None:
    return con.execute(
        "SELECT * FROM reviews WHERE submission_id=? ORDER BY review_attempt_number DESC, rowid DESC LIMIT 1",
        (submission_id,),
    ).fetchone()


def transition_module(
    con: sqlite3.Connection,
    module_id: str,
    to_state: str,
    *,
    actor: str = "system",
    reason: str = "",
    owner_id: str | None = None,
    lease_token: str | None = None,
    prompt_text: str | None = None,
    fix_instructions: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Centralized, validated module state transition controller."""
    mod = con.execute("SELECT * FROM modules WHERE id=?", (module_id,)).fetchone()
    if not mod:
        raise NotFoundError(f"Module '{module_id}' not found.")

    from_state = mod["status"]
    src, dst = validate_module_transition(from_state, to_state)

    proj = con.execute("SELECT * FROM projects WHERE id=?", (mod["project_id"],)).fetchone()
    if proj["status"] == ProjectStatus.PAUSED.value and dst != ModuleState.BLOCKED:
        raise ConflictError(f"Project '{proj['id']}' is paused; cannot transition module '{module_id}' to '{dst.value}'.")
    if proj["status"] in {s.value for s in TERMINAL_PROJECT_STATUSES}:
        raise ConflictError(f"Project '{proj['id']}' is in terminal status '{proj['status']}'.")

    # Ownership / lease verification when an active lease exists on executing/revising modules.
    if src in (ModuleState.EXECUTING, ModuleState.REVISING) and mod["lease_token"]:
        if not lease_token or not secrets.compare_digest(mod["lease_token"], lease_token):
            raise ConflictError("Concurrent ownership conflict: invalid or missing module lease_token.")

    latest_attempt = _get_latest_attempt(con, module_id)
    attempt_id = latest_attempt["id"] if latest_attempt else None
    ts = _now()

    # Precondition & domain rule checks:
    if dst == ModuleState.PROMPT_REQUESTED:
        unmet_phase = _check_phase_dependencies_completed(con, mod["phase_id"])
        if unmet_phase:
            raise ConflictError(f"Unmet phase dependencies: {', '.join(unmet_phase)}.")
        unmet_mod = _check_module_dependencies_completed(con, module_id)
        if unmet_mod:
            raise ConflictError(f"Unmet module dependencies: {', '.join(unmet_mod)}.")
        other = _get_active_in_flight_module(con, mod["project_id"], exclude_module_id=module_id)
        if other:
            raise ConflictError(
                f"Cannot start module '{module_id}': module '{other['id']}' ({other['name']}) is already in '{other['status']}'."
            )

    if dst == ModuleState.REVIEW_NEEDED:
        sub = _get_latest_submission(con, module_id)
        if not sub or (attempt_id and sub["execution_attempt_id"] != attempt_id):
            raise ConflictError("A submission must be recorded for the current attempt before entering 'review_needed'.")

    if dst == ModuleState.APPROVED:
        sub = _get_latest_submission(con, module_id)
        if not sub:
            raise ConflictError("Cannot approve module without a submission.")
        rev = _get_latest_review_for_submission(con, sub["id"])
        if not rev or rev["decision"] != ReviewDecision.APPROVED.value:
            raise ConflictError("Module can only transition to 'approved' via an 'approved' review record.")

    if dst == ModuleState.CHANGES_NEEDED:
        sub = _get_latest_submission(con, module_id)
        if not sub:
            raise ConflictError("Cannot move to 'changes_needed' without a submission.")
        rev = _get_latest_review_for_submission(con, sub["id"])
        if not rev or rev["decision"] != ReviewDecision.CHANGES_NEEDED.value:
            raise ConflictError("Module can only transition to 'changes_needed' via a 'changes_needed' review record.")

    if dst == ModuleState.COMPLETED:
        sub = _get_latest_submission(con, module_id)
        rev = _get_latest_review_for_submission(con, sub["id"]) if sub else None
        if not rev or rev["decision"] != ReviewDecision.APPROVED.value:
            raise ConflictError("Module cannot be completed without an approved review on the latest submission.")

    # Side effects for valid transitions:
    exec_count = int(mod["execution_attempt_count"])
    new_lease_token = mod["lease_token"]
    new_lease_exp = mod["lease_expires_at"]
    new_owner = mod["active_owner"]
    latest_prompt = prompt_text if prompt_text is not None else mod["latest_prompt"]
    latest_fix = fix_instructions if fix_instructions is not None else mod["latest_fix_instructions"]
    completed_at = mod["completed_at"]

    if dst == ModuleState.EXECUTING:
        exec_count += 1
        attempt_id = str(uuid.uuid4())
        new_owner = owner_id or actor
        new_lease_token = secrets.token_urlsafe(24)
        new_lease_exp = ts + MODULE_LEASE_SECONDS
        con.execute(
            """
            INSERT INTO execution_attempts(
                id, project_id, phase_id, module_id, attempt_number, attempt_type,
                owner_id, status, prompt_text, started_at, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                attempt_id,
                mod["project_id"],
                mod["phase_id"],
                module_id,
                exec_count,
                "initial",
                new_owner,
                "active",
                latest_prompt,
                ts,
                ts,
            ),
        )
        record_project_event(
            con,
            mod["project_id"],
            "execution_started",
            {"attempt_number": exec_count, "owner_id": new_owner},
            phase_id=mod["phase_id"],
            module_id=module_id,
            execution_attempt_id=attempt_id,
            actor=actor,
            timestamp=ts,
        )

    elif dst == ModuleState.REVISING:
        exec_count += 1
        attempt_id = str(uuid.uuid4())
        new_owner = owner_id or actor
        new_lease_token = secrets.token_urlsafe(24)
        new_lease_exp = ts + MODULE_LEASE_SECONDS
        con.execute(
            """
            INSERT INTO execution_attempts(
                id, project_id, phase_id, module_id, attempt_number, attempt_type,
                owner_id, status, prompt_text, started_at, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                attempt_id,
                mod["project_id"],
                mod["phase_id"],
                module_id,
                exec_count,
                "revision",
                new_owner,
                "active",
                latest_fix,
                ts,
                ts,
            ),
        )
        record_project_event(
            con,
            mod["project_id"],
            "execution_started",
            {"attempt_number": exec_count, "attempt_type": "revision", "owner_id": new_owner},
            phase_id=mod["phase_id"],
            module_id=module_id,
            execution_attempt_id=attempt_id,
            actor=actor,
            timestamp=ts,
        )

    elif dst == ModuleState.PROMPT_REQUESTED:
        con.execute(
            "UPDATE projects SET current_phase_id=?, current_module_id=?, status=?, updated_at=? WHERE id=?",
            (mod["phase_id"], module_id, ProjectStatus.RUNNING.value, ts, mod["project_id"]),
        )
        con.execute(
            "UPDATE phases SET status=?, updated_at=? WHERE id=? AND status IN (?, ?)",
            (PhaseStatus.RUNNING.value, ts, mod["phase_id"], PhaseStatus.PLANNED.value, PhaseStatus.READY.value),
        )

    elif dst == ModuleState.PROMPT_READY:
        record_project_event(
            con,
            mod["project_id"],
            "prompt_generated",
            {"chars": len(latest_prompt or "")},
            phase_id=mod["phase_id"],
            module_id=module_id,
            execution_attempt_id=attempt_id,
            actor=actor,
            timestamp=ts,
        )

    elif dst == ModuleState.FIX_PROMPT_READY:
        record_project_event(
            con,
            mod["project_id"],
            "prompt_generated",
            {"kind": "fix_prompt", "chars": len(latest_fix or "")},
            phase_id=mod["phase_id"],
            module_id=module_id,
            execution_attempt_id=attempt_id,
            actor=actor,
            timestamp=ts,
        )

    elif dst == ModuleState.SUBMISSION_RECEIVED:
        new_lease_token = None
        new_lease_exp = None
        new_owner = None
        if attempt_id:
            con.execute(
                "UPDATE execution_attempts SET status='submitted', completed_at=? WHERE id=?",
                (ts, attempt_id),
            )
            record_project_event(
                con,
                mod["project_id"],
                "execution_completed",
                {"attempt_id": attempt_id},
                phase_id=mod["phase_id"],
                module_id=module_id,
                execution_attempt_id=attempt_id,
                actor=actor,
                timestamp=ts,
            )

    elif dst == ModuleState.REVIEW_NEEDED:
        record_project_event(
            con,
            mod["project_id"],
            "review_started",
            {},
            phase_id=mod["phase_id"],
            module_id=module_id,
            execution_attempt_id=attempt_id,
            actor=actor,
            timestamp=ts,
        )

    elif dst == ModuleState.COMPLETED:
        completed_at = ts
        new_lease_token = None
        new_lease_exp = None
        new_owner = None
        record_project_event(
            con,
            mod["project_id"],
            "module_completed",
            {"module_number": mod["module_number"], "name": mod["name"]},
            phase_id=mod["phase_id"],
            module_id=module_id,
            execution_attempt_id=attempt_id,
            actor=actor,
            timestamp=ts,
        )

    elif dst == ModuleState.BLOCKED:
        new_lease_token = None
        new_lease_exp = None
        new_owner = None
        record_project_event(
            con,
            mod["project_id"],
            "error_occurred",
            {"reason": reason or "Module blocked"},
            phase_id=mod["phase_id"],
            module_id=module_id,
            execution_attempt_id=attempt_id,
            actor=actor,
            timestamp=ts,
        )

    elif src == ModuleState.BLOCKED:
        record_project_event(
            con,
            mod["project_id"],
            "recovery_performed",
            {"recovered_to": dst.value, "reason": reason},
            phase_id=mod["phase_id"],
            module_id=module_id,
            execution_attempt_id=attempt_id,
            actor=actor,
            timestamp=ts,
        )

    con.execute(
        """
        UPDATE modules
        SET status=?, execution_attempt_count=?, active_owner=?, lease_token=?,
            lease_expires_at=?, latest_prompt=?, latest_fix_instructions=?,
            completed_at=?, updated_at=?
        WHERE id=?
        """,
        (
            dst.value,
            exec_count,
            new_owner,
            new_lease_token,
            new_lease_exp,
            latest_prompt,
            latest_fix,
            completed_at,
            ts,
            module_id,
        ),
    )

    record_state_transition(
        con,
        project_id=mod["project_id"],
        phase_id=mod["phase_id"],
        module_id=module_id,
        execution_attempt_id=attempt_id,
        from_state=src.value,
        to_state=dst.value,
        valid=True,
        reason=reason,
        actor=actor,
        metadata=metadata,
        timestamp=ts,
    )

    result = get_module(con, module_id)
    if dst in (ModuleState.EXECUTING, ModuleState.REVISING) and new_lease_token:
        result["lease_token"] = new_lease_token
    return result


# ---------------------------------------------------------------------------
# Submission, Review, and Correction Operations (Module 1.5 & 1.6)
# ---------------------------------------------------------------------------


def submit_module_implementation(
    con: sqlite3.Connection,
    module_id: str,
    *,
    summary: str,
    tests_run: str = "",
    exit_code: int | None = None,
    changed_files: list[str] | None = None,
    files_created: list[str] | None = None,
    files_modified: list[str] | None = None,
    actual_test_results: str = "",
    acceptance_criteria_status: list[dict[str, Any]] | None = None,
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
) -> dict[str, Any]:
    mod = con.execute("SELECT * FROM modules WHERE id=?", (module_id,)).fetchone()
    if not mod:
        raise NotFoundError(f"Module '{module_id}' not found.")

    if idempotency_key:
        existing = con.execute(
            "SELECT * FROM submissions WHERE module_id=? AND idempotency_key=?",
            (module_id, idempotency_key),
        ).fetchone()
        if existing:
            return {
                "duplicate": True,
                "submission": _serialize_submission(existing),
                "module": get_module(con, module_id),
            }

    if mod["status"] not in (ModuleState.EXECUTING.value, ModuleState.REVISING.value):
        raise StateTransitionError(
            f"Cannot submit implementation while module is in state '{mod['status']}'.",
            mod["status"],
            ModuleState.SUBMISSION_RECEIVED.value,
        )

    if mod["lease_token"] and (not lease_token or not secrets.compare_digest(mod["lease_token"], lease_token)):
        raise ConflictError("Invalid or missing module lease_token for submission.")

    attempt = _get_latest_attempt(con, module_id)
    if not attempt:
        raise ConflictError(f"No active execution attempt found for module '{module_id}'.")

    is_revision = mod["status"] == ModuleState.REVISING.value
    sub_id = str(uuid.uuid4())
    ts = _now()
    all_changed = list(dict.fromkeys([*(changed_files or []), *(files_created or []), *(files_modified or [])]))
    from backend.review_engine import assess_submission_evidence_quality

    evidence_quality = assess_submission_evidence_quality(
        summary=summary,
        tests_run=tests_run,
        actual_test_results=actual_test_results,
        exit_code=exit_code,
        changed_files=all_changed,
        files_created=files_created,
        files_modified=files_modified,
        diff_summary=diff_summary,
        artifacts=artifacts,
        evidence_references=evidence_references,
    )
    orig_prompt = con.execute(
        "SELECT id, plan_id, plan_version FROM generated_prompts WHERE module_id=? ORDER BY created_at DESC LIMIT 1",
        (module_id,),
    ).fetchone()
    con.execute(
        """
        INSERT INTO submissions(
            id, project_id, phase_id, module_id, execution_attempt_id,
            idempotency_key, summary, tests_run, exit_code,
            changed_files_json, unresolved_items_json, diff_summary,
            artifacts_json, submitted_by, created_at,
            plan_id, plan_version, implementation_prompt_id,
            files_created_json, files_modified_json, actual_test_results,
            acceptance_criteria_status_json, known_limitations_json,
            unimplemented_requirements_json, evidence_references_json,
            evidence_quality_json
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            sub_id,
            mod["project_id"],
            mod["phase_id"],
            module_id,
            attempt["id"],
            idempotency_key,
            summary,
            tests_run,
            exit_code,
            _dumps(all_changed),
            _dumps(unresolved_items or []),
            diff_summary,
            _dumps(artifacts or []),
            submitted_by,
            ts,
            orig_prompt["plan_id"] if orig_prompt else None,
            orig_prompt["plan_version"] if orig_prompt else None,
            orig_prompt["id"] if orig_prompt else None,
            _dumps(files_created or []),
            _dumps(files_modified or []),
            actual_test_results or tests_run,
            _dumps(acceptance_criteria_status or []),
            _dumps(known_limitations or []),
            _dumps(unimplemented_requirements or []),
            _dumps(evidence_references or []),
            _dumps(evidence_quality),
        ),
    )

    event_type = "revision_submitted" if is_revision else "submission_received"
    record_project_event(
        con,
        mod["project_id"],
        event_type,
        {"submission_id": sub_id, "attempt_number": attempt["attempt_number"], "exit_code": exit_code},
        phase_id=mod["phase_id"],
        module_id=module_id,
        execution_attempt_id=attempt["id"],
        actor=submitted_by,
        timestamp=ts,
    )

    transition_module(
        con,
        module_id,
        ModuleState.SUBMISSION_RECEIVED.value,
        actor=submitted_by,
        reason="Implementation submitted",
        lease_token=lease_token,
        metadata={"submission_id": sub_id},
    )

    if auto_enter_review:
        transition_module(
            con,
            module_id,
            ModuleState.REVIEW_NEEDED.value,
            actor="system",
            reason="Queued for review",
            metadata={"submission_id": sub_id},
        )
        from backend import orchestrator as orch

        orch.on_implementation_submitted(con, module_id, sub_id)

    sub_row = con.execute("SELECT * FROM submissions WHERE id=?", (sub_id,)).fetchone()
    from backend.hardening import persist_submission_artifacts

    try:
        persist_submission_artifacts(
            con,
            project_id=mod["project_id"],
            module_id=module_id,
            execution_attempt_id=attempt["id"],
            submission_id=sub_id,
            artifacts=artifacts or [],
            summary=summary,
            tests_run=tests_run,
            exit_code=exit_code,
            diff_summary=diff_summary,
            timestamp=ts,
        )
    except ValueError as exc:
        raise DomainValidationError(str(exc)) from exc

    sub_row = con.execute("SELECT * FROM submissions WHERE id=?", (sub_id,)).fetchone()
    return {
        "duplicate": False,
        "submission": _serialize_submission(sub_row),
        "module": get_module(con, module_id),
    }


def submit_module_review(
    con: sqlite3.Connection,
    module_id: str,
    *,
    decision: str,
    submission_id: str | None = None,
    identified_issues: list[str] | None = None,
    missing_requirements: list[str] | None = None,
    failed_acceptance_criteria: list[str] | None = None,
    required_modifications: list[str] | None = None,
    correction_instructions: str = "",
    reviewer_notes: str = "",
    actor: str = "chatgpt",
) -> dict[str, Any]:
    mod = con.execute("SELECT * FROM modules WHERE id=?", (module_id,)).fetchone()
    if not mod:
        raise NotFoundError(f"Module '{module_id}' not found.")
    if mod["status"] != ModuleState.REVIEW_NEEDED.value:
        raise StateTransitionError(
            f"Cannot submit review while module is in state '{mod['status']}'. Expected 'review_needed'.",
            mod["status"],
            decision,
        )

    try:
        dec = ReviewDecision(decision)
    except ValueError as exc:
        raise DomainValidationError(f"Invalid review decision '{decision}'.") from exc

    if submission_id:
        sub = con.execute("SELECT * FROM submissions WHERE id=? AND module_id=?", (submission_id, module_id)).fetchone()
        if not sub:
            raise NotFoundError(f"Submission '{submission_id}' not found for module '{module_id}'.")
    else:
        sub = _get_latest_submission(con, module_id)
        if not sub:
            raise ConflictError(f"No submission found for module '{module_id}'.")

    if dec == ReviewDecision.CHANGES_NEEDED and not (
        correction_instructions.strip() or identified_issues or missing_requirements or required_modifications
    ):
        raise DomainValidationError(
            "Review decision 'changes_needed' requires correction_instructions or at least one issue/modification."
        )

    review_num = int(mod["review_attempt_count"]) + 1
    review_id = str(uuid.uuid4())
    ts = _now()

    con.execute(
        """
        INSERT INTO reviews(
            id, project_id, phase_id, module_id, submission_id, execution_attempt_id,
            review_attempt_number, review_status, identified_issues_json,
            missing_requirements_json, failed_acceptance_criteria_json,
            required_modifications_json, decision, correction_instructions,
            reviewer_notes, reviewed_at, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            review_id,
            mod["project_id"],
            mod["phase_id"],
            module_id,
            sub["id"],
            sub["execution_attempt_id"],
            review_num,
            "completed",
            _dumps(identified_issues or []),
            _dumps(missing_requirements or []),
            _dumps(failed_acceptance_criteria or []),
            _dumps(required_modifications or []),
            dec.value,
            correction_instructions,
            reviewer_notes,
            ts,
            ts,
        ),
    )

    con.execute(
        "UPDATE modules SET review_attempt_count=?, updated_at=? WHERE id=?",
        (review_num, ts, module_id),
    )

    record_project_event(
        con,
        mod["project_id"],
        "review_completed",
        {"review_id": review_id, "decision": dec.value, "review_attempt_number": review_num},
        phase_id=mod["phase_id"],
        module_id=module_id,
        execution_attempt_id=sub["execution_attempt_id"],
        actor=actor,
        timestamp=ts,
    )

    if dec == ReviewDecision.APPROVED:
        con.execute(
            "UPDATE execution_attempts SET status='approved' WHERE id=?",
            (sub["execution_attempt_id"],),
        )
        record_project_event(
            con,
            mod["project_id"],
            "approval_granted",
            {"review_id": review_id, "submission_id": sub["id"]},
            phase_id=mod["phase_id"],
            module_id=module_id,
            execution_attempt_id=sub["execution_attempt_id"],
            actor=actor,
            timestamp=ts,
        )
        target_state = ModuleState.APPROVED.value
    elif dec == ReviewDecision.CHANGES_NEEDED:
        con.execute(
            "UPDATE execution_attempts SET status='changes_needed' WHERE id=?",
            (sub["execution_attempt_id"],),
        )
        record_project_event(
            con,
            mod["project_id"],
            "corrections_requested",
            {"review_id": review_id, "issues_count": len(identified_issues or [])},
            phase_id=mod["phase_id"],
            module_id=module_id,
            execution_attempt_id=sub["execution_attempt_id"],
            actor=actor,
            timestamp=ts,
        )
        target_state = ModuleState.CHANGES_NEEDED.value
    else:
        con.execute(
            "UPDATE execution_attempts SET status='blocked' WHERE id=?",
            (sub["execution_attempt_id"],),
        )
        target_state = ModuleState.BLOCKED.value

    updated_module = transition_module(
        con,
        module_id,
        target_state,
        actor=actor,
        reason=f"Review decision: {dec.value}",
        fix_instructions=correction_instructions if dec == ReviewDecision.CHANGES_NEEDED else None,
        metadata={"review_id": review_id, "submission_id": sub["id"]},
    )
    rev_row = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    return {"review": _serialize_review(rev_row), "module": updated_module}


def approve_module(
    con: sqlite3.Connection,
    module_id: str,
    *,
    reviewer_notes: str = "",
    actor: str = "chatgpt",
    complete_immediately: bool = False,
) -> dict[str, Any]:
    res = submit_module_review(
        con,
        module_id,
        decision=ReviewDecision.APPROVED.value,
        reviewer_notes=reviewer_notes,
        actor=actor,
    )
    if complete_immediately:
        res["module"] = transition_module(
            con,
            module_id,
            ModuleState.COMPLETED.value,
            actor=actor,
            reason="Completed upon approval",
        )
    return res


def get_review_history(con: sqlite3.Connection, module_id: str) -> dict[str, Any]:
    mod = get_module(con, module_id)
    subs = con.execute(
        "SELECT * FROM submissions WHERE module_id=? ORDER BY created_at ASC, rowid ASC",
        (module_id,),
    ).fetchall()
    revs = con.execute(
        "SELECT * FROM reviews WHERE module_id=? ORDER BY review_attempt_number ASC, rowid ASC",
        (module_id,),
    ).fetchall()
    return {
        "module_id": mod["id"],
        "status": mod["status"],
        "review_attempt_count": mod["review_attempt_count"],
        "submissions": [_serialize_submission(s) for s in subs],
        "reviews": [_serialize_review(r) for r in revs],
    }


# ---------------------------------------------------------------------------
# Execution & History Queries
# ---------------------------------------------------------------------------


def get_execution_state(con: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    proj = get_project(con, project_id)
    phases = list_phases(con, project_id, include_modules=False)
    modules = list_modules(con, project_id=project_id)
    in_flight = [m for m in modules if m["status"] in {s.value for s in ACTIVE_IN_FLIGHT_MODULE_STATES}]
    next_mod = get_next_eligible_module(con, project_id)
    return {
        "project": proj,
        "phases_summary": [{"id": p["id"], "phase_number": p["phase_number"], "name": p["name"], "status": p["status"]} for p in phases],
        "active_modules": in_flight,
        "next_eligible_module": next_mod,
    }


def get_pending_work(con: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    get_project(con, project_id)
    modules = list_modules(con, project_id=project_id)
    needs_review = [m for m in modules if m["status"] == ModuleState.REVIEW_NEEDED.value]
    needs_fix = [m for m in modules if m["status"] in (ModuleState.CHANGES_NEEDED.value, ModuleState.FIX_PROMPT_READY.value)]
    blocked = [m for m in modules if m["status"] == ModuleState.BLOCKED.value]
    next_eligible = get_next_eligible_module(con, project_id)
    return {
        "project_id": project_id,
        "review_needed": needs_review,
        "changes_needed": needs_fix,
        "blocked": blocked,
        "next_eligible_module": next_eligible,
    }


def query_events(
    con: sqlite3.Connection,
    *,
    project_id: str | None = None,
    phase_id: str | None = None,
    module_id: str | None = None,
    execution_attempt_id: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if project_id:
        clauses.append("project_id=?")
        params.append(project_id)
    if phase_id:
        clauses.append("phase_id=?")
        params.append(phase_id)
    if module_id:
        clauses.append("module_id=?")
        params.append(module_id)
    if execution_attempt_id:
        clauses.append("execution_attempt_id=?")
        params.append(execution_attempt_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    rows = con.execute(
        f"SELECT * FROM project_events {where} ORDER BY id ASC LIMIT ?",
        params,
    ).fetchall()
    return [
        {
            "id": r["id"],
            "project_id": r["project_id"],
            "phase_id": r["phase_id"],
            "module_id": r["module_id"],
            "execution_attempt_id": r["execution_attempt_id"],
            "event_type": r["event_type"],
            "actor": r["actor"],
            "payload": _loads(r["payload_json"], {}),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def query_transitions(
    con: sqlite3.Connection,
    *,
    project_id: str | None = None,
    phase_id: str | None = None,
    module_id: str | None = None,
    execution_attempt_id: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if project_id:
        clauses.append("project_id=?")
        params.append(project_id)
    if phase_id:
        clauses.append("phase_id=?")
        params.append(phase_id)
    if module_id:
        clauses.append("module_id=?")
        params.append(module_id)
    if execution_attempt_id:
        clauses.append("execution_attempt_id=?")
        params.append(execution_attempt_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    rows = con.execute(
        f"SELECT * FROM state_transitions {where} ORDER BY id ASC LIMIT ?",
        params,
    ).fetchall()
    return [
        {
            "id": r["id"],
            "project_id": r["project_id"],
            "phase_id": r["phase_id"],
            "module_id": r["module_id"],
            "execution_attempt_id": r["execution_attempt_id"],
            "from_state": r["from_state"],
            "to_state": r["to_state"],
            "valid": bool(r["valid"]),
            "reason": r["reason"],
            "actor": r["actor"],
            "metadata": _loads(r["metadata_json"], {}),
            "created_at": r["created_at"],
        }
        for r in rows
    ]

from __future__ import annotations

import json
import secrets
import sqlite3
import time
import uuid
from typing import Any

from backend import hardening as hard
from backend import orchestrator as orch
from backend import project_store as pstore
from backend import resource_manager as res_mgr
from backend.state_machine import (
    ACTIVE_IN_FLIGHT_MODULE_STATES,
    ModuleState,
    ProjectStatus,
    SchedulerStatus,
    validate_scheduler_transition,
)

VALID_POLICIES = {"fifo", "round_robin", "priority"}


def _now() -> float:
    return time.time()


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def init_scheduler_schema(con: sqlite3.Connection) -> None:
    """Create Phase 7 multi-project scheduler tables and record schema version 7."""
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS scheduler_config (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            max_concurrent_projects INTEGER NOT NULL DEFAULT 2,
            max_concurrent_active_tasks INTEGER NOT NULL DEFAULT 2,
            max_active_tasks_per_project INTEGER NOT NULL DEFAULT 1,
            max_bridge_concurrency INTEGER NOT NULL DEFAULT 1,
            policy TEXT NOT NULL DEFAULT 'round_robin',
            default_priority INTEGER NOT NULL DEFAULT 50,
            aging_seconds REAL NOT NULL DEFAULT 60.0,
            poll_interval_seconds REAL NOT NULL DEFAULT 2.0,
            lease_duration_seconds INTEGER NOT NULL DEFAULT 900,
            max_dispatch_retries INTEGER NOT NULL DEFAULT 3,
            cpu_threshold_percent REAL NOT NULL DEFAULT 90.0,
            memory_threshold_percent REAL NOT NULL DEFAULT 90.0,
            min_available_memory_mb REAL NOT NULL DEFAULT 256.0,
            max_queue_depth INTEGER NOT NULL DEFAULT 20,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS scheduler_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            status TEXT NOT NULL DEFAULT 'stopped',
            pre_pause_status TEXT,
            worker_id TEXT,
            lease_token TEXT,
            lease_expires_at REAL,
            heartbeat_at REAL,
            last_processed_event_id INTEGER,
            last_round_robin_project_id TEXT,
            recovery_attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS scheduler_runs (
            id TEXT PRIMARY KEY,
            worker_id TEXT NOT NULL,
            policy TEXT NOT NULL,
            resource_throttled INTEGER NOT NULL DEFAULT 0,
            throttle_reason TEXT NOT NULL DEFAULT '',
            eligible_count INTEGER NOT NULL DEFAULT 0,
            dispatched_count INTEGER NOT NULL DEFAULT 0,
            duration_ms REAL NOT NULL DEFAULT 0.0,
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS scheduler_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL REFERENCES scheduler_runs(id) ON DELETE CASCADE,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            execution_id TEXT,
            module_id TEXT,
            policy TEXT NOT NULL,
            queue_position INTEGER NOT NULL DEFAULT 0,
            effective_priority INTEGER NOT NULL DEFAULT 50,
            resource_state TEXT NOT NULL DEFAULT 'normal',
            outcome TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS project_scheduling_config (
            project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
            priority INTEGER NOT NULL DEFAULT 50,
            max_active_tasks INTEGER NOT NULL DEFAULT 1,
            enqueued_at REAL NOT NULL,
            last_scheduled_at REAL,
            updated_at REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_sched_decisions_run ON scheduler_decisions(run_id, id);
        CREATE INDEX IF NOT EXISTS idx_sched_decisions_proj ON scheduler_decisions(project_id, id);
        """
    )
    ts = _now()
    con.execute("INSERT OR IGNORE INTO scheduler_config(id, updated_at) VALUES(1, ?)", (ts,))
    con.execute("INSERT OR IGNORE INTO scheduler_state(id, status, updated_at) VALUES(1, 'stopped', ?)", (ts,))
    con.execute(
        "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES(7, 'phase7_multi_project_scheduler', ?)",
        (ts,),
    )


# ---------------------------------------------------------------------------
# Configuration & State Helpers
# ---------------------------------------------------------------------------


def get_scheduler_config(con: sqlite3.Connection) -> dict[str, Any]:
    row = con.execute("SELECT * FROM scheduler_config WHERE id=1").fetchone()
    return dict(row)


def update_scheduler_config(con: sqlite3.Connection, **updates: Any) -> dict[str, Any]:
    cfg = get_scheduler_config(con)
    policy = updates.get("policy", cfg["policy"])
    if policy not in VALID_POLICIES:
        raise pstore.DomainValidationError(f"Invalid scheduling policy '{policy}'. Must be one of {sorted(VALID_POLICIES)}.")

    int_bounds = {
        "max_concurrent_projects": (1, 50),
        "max_concurrent_active_tasks": (1, 100),
        "max_active_tasks_per_project": (1, 10),
        "max_bridge_concurrency": (1, 10),
        "default_priority": (1, 1000),
        "lease_duration_seconds": (30, 86400),
        "max_dispatch_retries": (0, 20),
        "max_queue_depth": (1, 500),
    }
    for key, (lo, hi) in int_bounds.items():
        if key in updates and updates[key] is not None:
            val = int(updates[key])
            if val < lo or val > hi:
                raise pstore.DomainValidationError(f"{key} must be between {lo} and {hi}.")
            cfg[key] = val

    float_bounds = {
        "aging_seconds": (1.0, 86400.0),
        "poll_interval_seconds": (0.2, 300.0),
        "cpu_threshold_percent": (10.0, 100.0),
        "memory_threshold_percent": (10.0, 100.0),
        "min_available_memory_mb": (32.0, 65536.0),
    }
    for key, (lo, hi) in float_bounds.items():
        if key in updates and updates[key] is not None:
            val = float(updates[key])
            if val < lo or val > hi:
                raise pstore.DomainValidationError(f"{key} must be between {lo} and {hi}.")
            cfg[key] = val

    ts = _now()
    con.execute(
        """
        UPDATE scheduler_config
        SET max_concurrent_projects=?, max_concurrent_active_tasks=?, max_active_tasks_per_project=?,
            max_bridge_concurrency=?, policy=?, default_priority=?, aging_seconds=?,
            poll_interval_seconds=?, lease_duration_seconds=?, max_dispatch_retries=?,
            cpu_threshold_percent=?, memory_threshold_percent=?, min_available_memory_mb=?,
            max_queue_depth=?, updated_at=?
        WHERE id=1
        """,
        (
            cfg["max_concurrent_projects"],
            cfg["max_concurrent_active_tasks"],
            cfg["max_active_tasks_per_project"],
            cfg["max_bridge_concurrency"],
            policy,
            cfg["default_priority"],
            cfg["aging_seconds"],
            cfg["poll_interval_seconds"],
            cfg["lease_duration_seconds"],
            cfg["max_dispatch_retries"],
            cfg["cpu_threshold_percent"],
            cfg["memory_threshold_percent"],
            cfg["min_available_memory_mb"],
            cfg["max_queue_depth"],
            ts,
        ),
    )
    hard.log_structured("info", "update_scheduler_config", "updated", detail=f"policy={policy} max_proj={cfg['max_concurrent_projects']}")
    return get_scheduler_config(con)


def get_project_scheduling_config(con: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    proj = pstore.get_project(con, project_id)
    row = con.execute("SELECT * FROM project_scheduling_config WHERE project_id=?", (project_id,)).fetchone()
    if not row:
        cfg = get_scheduler_config(con)
        return {
            "project_id": project_id,
            "priority": cfg["default_priority"],
            "max_active_tasks": cfg["max_active_tasks_per_project"],
            "enqueued_at": proj["created_at"],
            "last_scheduled_at": None,
            "updated_at": proj["updated_at"],
        }
    return dict(row)


def update_project_scheduling_config(
    con: sqlite3.Connection,
    project_id: str,
    *,
    priority: int | None = None,
    max_active_tasks: int | None = None,
) -> dict[str, Any]:
    proj = pstore.get_project(con, project_id)
    current = get_project_scheduling_config(con, project_id)
    prio = int(priority) if priority is not None else int(current["priority"])
    max_t = int(max_active_tasks) if max_active_tasks is not None else int(current["max_active_tasks"])
    if prio < 1 or prio > 1000:
        raise pstore.DomainValidationError("priority must be between 1 and 1000.")
    if max_t < 1 or max_t > 10:
        raise pstore.DomainValidationError("max_active_tasks must be between 1 and 10.")
    ts = _now()
    con.execute(
        """
        INSERT INTO project_scheduling_config(project_id, priority, max_active_tasks, enqueued_at, last_scheduled_at, updated_at)
        VALUES(?,?,?,?,?,?)
        ON CONFLICT(project_id) DO UPDATE SET priority=excluded.priority, max_active_tasks=excluded.max_active_tasks, updated_at=excluded.updated_at
        """,
        (project_id, prio, max_t, current["enqueued_at"], current["last_scheduled_at"], ts),
    )
    pstore.record_project_event(con, project_id, "scheduling_config_updated", {"priority": prio, "max_active_tasks": max_t}, timestamp=ts)
    hard.log_structured("info", "update_project_scheduling_config", "updated", project_id=project_id, detail=f"priority={prio}")
    return get_project_scheduling_config(con, project_id)


def _get_state_row(con: sqlite3.Connection) -> sqlite3.Row:
    return con.execute("SELECT * FROM scheduler_state WHERE id=1").fetchone()


def _transition_scheduler(
    con: sqlite3.Connection,
    to_status: SchedulerStatus,
    *,
    worker_id: str | None = None,
    last_error: str | None = None,
) -> sqlite3.Row:
    row = _get_state_row(con)
    validate_scheduler_transition(row["status"], to_status.value)
    ts = _now()
    con.execute(
        """
        UPDATE scheduler_state
        SET status=?, worker_id=?, last_error=?, heartbeat_at=?, updated_at=?
        WHERE id=1
        """,
        (
            to_status.value,
            worker_id if worker_id is not None else row["worker_id"],
            last_error if last_error is not None else row["last_error"],
            ts,
            ts,
        ),
    )
    return _get_state_row(con)


# ---------------------------------------------------------------------------
# Scheduler Lifecycle (Section 8)
# ---------------------------------------------------------------------------


def start_scheduler(con: sqlite3.Connection, *, worker_id: str = "scheduler-main") -> dict[str, Any]:
    row = _get_state_row(con)
    if row["status"] in (SchedulerStatus.RUNNING.value, SchedulerStatus.THROTTLED.value):
        return get_scheduler_status(con)
    _transition_scheduler(con, SchedulerStatus.STARTING, worker_id=worker_id, last_error="")
    _transition_scheduler(con, SchedulerStatus.RUNNING, worker_id=worker_id)
    hard.log_structured("info", "start_scheduler", "running", detail=f"worker_id={worker_id}")
    return get_scheduler_status(con)


def pause_scheduler(con: sqlite3.Connection, *, reason: str = "Paused by operator") -> dict[str, Any]:
    row = _get_state_row(con)
    if row["status"] == SchedulerStatus.PAUSED.value:
        return get_scheduler_status(con)
    con.execute("UPDATE scheduler_state SET pre_pause_status=? WHERE id=1", (row["status"],))
    _transition_scheduler(con, SchedulerStatus.PAUSED, last_error=reason)
    hard.log_structured("info", "pause_scheduler", "paused", detail=reason)
    return get_scheduler_status(con)


def resume_scheduler(con: sqlite3.Connection) -> dict[str, Any]:
    row = _get_state_row(con)
    if row["status"] != SchedulerStatus.PAUSED.value:
        raise pstore.ConflictError(f"Scheduler is not paused (status: '{row['status']}').")
    target = SchedulerStatus(row["pre_pause_status"] or SchedulerStatus.RUNNING.value)
    if target == SchedulerStatus.PAUSED:
        target = SchedulerStatus.RUNNING
    con.execute("UPDATE scheduler_state SET pre_pause_status=NULL WHERE id=1")
    _transition_scheduler(con, target, last_error="")
    hard.log_structured("info", "resume_scheduler", target.value)
    return get_scheduler_status(con)


def stop_scheduler(con: sqlite3.Connection) -> dict[str, Any]:
    row = _get_state_row(con)
    if row["status"] == SchedulerStatus.STOPPED.value:
        return get_scheduler_status(con)
    con.execute("UPDATE scheduler_state SET lease_token=NULL, lease_expires_at=NULL WHERE id=1")
    _transition_scheduler(con, SchedulerStatus.STOPPED)
    hard.log_structured("info", "stop_scheduler", "stopped")
    return get_scheduler_status(con)


def recover_scheduler(con: sqlite3.Connection, *, worker_id: str = "scheduler-main") -> dict[str, Any]:
    row = _get_state_row(con)
    if row["status"] != SchedulerStatus.RECOVERING.value:
        _transition_scheduler(con, SchedulerStatus.RECOVERING, worker_id=worker_id)
    ts = _now()
    con.execute(
        "UPDATE scheduler_state SET lease_token=NULL, lease_expires_at=NULL, recovery_attempts=recovery_attempts+1, updated_at=? WHERE id=1",
        (ts,),
    )
    # Reclaim expired bridge/module leases across active projects without modifying completed/blocked projects
    active_projs = con.execute(
        "SELECT project_id FROM project_executions WHERE status NOT IN ('completed','cancelled','paused','blocked','failed')"
    ).fetchall()
    for ap in active_projs:
        try:
            orch.recover_project_execution(con, ap["project_id"])
        except Exception:
            pass
    _transition_scheduler(con, SchedulerStatus.RUNNING, worker_id=worker_id, last_error="")
    hard.log_structured("info", "recover_scheduler", "recovered", detail=f"projects_checked={len(active_projs)}")
    return get_scheduler_status(con)


# ---------------------------------------------------------------------------
# Eligibility, Fairness & Scheduling Cycle (Sections 3, 4, 5, 6, 9)
# ---------------------------------------------------------------------------


def get_eligible_projects(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return projects eligible to be scheduled (authorized, approved plan, not paused/blocked/terminal)."""
    cfg = get_scheduler_config(con)
    ts = _now()
    rows = con.execute(
        """
        SELECT p.*, pp.id AS approved_plan_id, pp.version AS approved_plan_version,
               pe.id AS execution_id, pe.status AS execution_status
        FROM projects p
        JOIN project_plans pp ON pp.project_id = p.id AND pp.status = 'approved'
        LEFT JOIN project_executions pe ON pe.project_id = p.id
        WHERE p.execution_authorized = 1
          AND p.status IN ('ready', 'running')
          AND (pe.status IS NULL OR pe.status IN ('idle', 'initializing', 'running', 'waiting_for_prompt', 'waiting_for_agent', 'waiting_for_submission', 'waiting_for_review', 'waiting_for_correction'))
        ORDER BY p.created_at ASC
        """
    ).fetchall()

    eligible: list[dict[str, Any]] = []
    for r in rows:
        pid = r["id"]
        # Skip if any module is blocked
        if con.execute("SELECT 1 FROM modules WHERE project_id=? AND status='blocked' LIMIT 1", (pid,)).fetchone():
            continue
        sched_cfg = get_project_scheduling_config(con, pid)
        base_prio = int(sched_cfg["priority"])
        ref_time = float(sched_cfg["last_scheduled_at"] or sched_cfg["enqueued_at"])
        age_bonus = int(max(0.0, ts - ref_time) / max(1.0, float(cfg["aging_seconds"])))
        effective_prio = base_prio + age_bonus
        eligible.append(
            {
                "project_id": pid,
                "name": r["name"],
                "project_status": r["status"],
                "execution_id": r["execution_id"],
                "execution_status": r["execution_status"] or "not_started",
                "conversation_id": r["conversation_id"],
                "approved_plan_id": r["approved_plan_id"],
                "approved_plan_version": r["approved_plan_version"],
                "base_priority": base_prio,
                "effective_priority": effective_prio,
                "enqueued_at": float(sched_cfg["enqueued_at"]),
                "last_scheduled_at": sched_cfg["last_scheduled_at"],
                "max_active_tasks": int(sched_cfg["max_active_tasks"]),
            }
        )
    return eligible


def _order_eligible(eligible: list[dict[str, Any]], policy: str, last_rr_pid: str | None) -> list[dict[str, Any]]:
    if not eligible:
        return []
    if policy == "fifo":
        return sorted(eligible, key=lambda x: (x["enqueued_at"], x["project_id"]))
    if policy == "priority":
        return sorted(eligible, key=lambda x: (-x["effective_priority"], x["enqueued_at"], x["project_id"]))
    # round_robin
    ordered = sorted(eligible, key=lambda x: (x["enqueued_at"], x["project_id"]))
    if last_rr_pid:
        pids = [x["project_id"] for x in ordered]
        if last_rr_pid in pids:
            idx = pids.index(last_rr_pid)
            ordered = ordered[idx + 1 :] + ordered[: idx + 1]
    return ordered


def _record_decision(
    con: sqlite3.Connection,
    *,
    run_id: str,
    project_id: str,
    execution_id: str | None,
    module_id: str | None,
    policy: str,
    queue_position: int,
    effective_priority: int,
    resource_state: str,
    outcome: str,
    reason: str,
) -> None:
    ts = _now()
    con.execute(
        """
        INSERT INTO scheduler_decisions(
            run_id, project_id, execution_id, module_id, policy,
            queue_position, effective_priority, resource_state, outcome, reason, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """,
        (run_id, project_id, execution_id, module_id, policy, queue_position, effective_priority, resource_state, outcome, reason, ts),
    )
    hard.log_structured(
        "info",
        "scheduler_decision",
        outcome,
        project_id=project_id,
        execution_id=execution_id,
        module_id=module_id,
        detail=f"run={run_id} policy={policy} pos={queue_position} prio={effective_priority} reason={reason}",
    )


def run_scheduler_cycle(
    con: sqlite3.Connection,
    *,
    worker_id: str = "scheduler-main",
    system_metrics_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute one atomic, resource-aware, fair scheduling cycle across eligible projects."""
    t0 = time.monotonic()
    ts = _now()
    state = _get_state_row(con)
    if state["status"] in (SchedulerStatus.STOPPED.value, SchedulerStatus.PAUSED.value, SchedulerStatus.FAILED.value):
        return {"ran": False, "reason": f"Scheduler is '{state['status']}'.", "dispatched": []}

    # Worker fencing: prevent two concurrent scheduler workers from dispatching the same cycle
    if (
        state["lease_token"]
        and state["lease_expires_at"]
        and float(state["lease_expires_at"]) > ts
        and state["worker_id"]
        and state["worker_id"] != worker_id
    ):
        raise pstore.ConflictError(f"Scheduler lease held by active worker '{state['worker_id']}'.")

    cfg = get_scheduler_config(con)
    lease_tok = secrets.token_urlsafe(16)
    con.execute(
        "UPDATE scheduler_state SET worker_id=?, lease_token=?, lease_expires_at=?, heartbeat_at=?, updated_at=? WHERE id=1",
        (worker_id, lease_tok, ts + 30.0, ts, ts),
    )

    res_eval = res_mgr.evaluate_resources(con, cfg, system_metrics_override=system_metrics_override)
    throttled = res_eval["throttled"]
    res_state_label = "throttled" if throttled else "normal"
    throttle_reason = "; ".join(res_eval["throttle_reasons"])

    if throttled and state["status"] == SchedulerStatus.RUNNING.value:
        _transition_scheduler(con, SchedulerStatus.THROTTLED, worker_id=worker_id, last_error=throttle_reason)
    elif not throttled and state["status"] == SchedulerStatus.THROTTLED.value:
        _transition_scheduler(con, SchedulerStatus.RUNNING, worker_id=worker_id, last_error="")

    eligible = get_eligible_projects(con)
    ordered = _order_eligible(eligible, cfg["policy"], state["last_round_robin_project_id"])
    run_id = str(uuid.uuid4())
    dispatched: list[dict[str, Any]] = []

    con.execute(
        """
        INSERT INTO scheduler_runs(
            id, worker_id, policy, resource_throttled, throttle_reason,
            eligible_count, dispatched_count, duration_ms, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?)
        """,
        (run_id, worker_id, cfg["policy"], 1 if throttled else 0, throttle_reason, len(ordered), 0, 0.0, ts),
    )

    if throttled:
        for pos, item in enumerate(ordered, start=1):
            _record_decision(
                con,
                run_id=run_id,
                project_id=item["project_id"],
                execution_id=item["execution_id"],
                module_id=None,
                policy=cfg["policy"],
                queue_position=pos,
                effective_priority=item["effective_priority"],
                resource_state="throttled",
                outcome="throttled",
                reason=throttle_reason,
            )
    else:
        max_projects = int(cfg["max_concurrent_projects"])
        max_tasks = int(cfg["max_concurrent_active_tasks"])
        max_bridge = int(cfg["max_bridge_concurrency"])

        active_projects_count = con.execute(
            "SELECT COUNT(*) FROM project_executions WHERE status IN ('initializing','running','waiting_for_prompt','waiting_for_agent','waiting_for_submission','waiting_for_review','waiting_for_correction')"
        ).fetchone()[0]
        active_tasks_count = con.execute(
            "SELECT COUNT(*) FROM modules WHERE status IN ('prompt_requested','prompt_ready','executing','submission_received','review_needed','changes_needed','fix_prompt_ready','revising')"
        ).fetchone()[0]
        active_bridge_count = con.execute(
            "SELECT COUNT(*) FROM bridge_queue WHERE status IN ('pending','delivered')"
        ).fetchone()[0]

        last_selected_pid: str | None = None
        for pos, item in enumerate(ordered, start=1):
            pid = item["project_id"]
            already_active = item["execution_id"] is not None and item["execution_status"] not in ("not_started", "idle")
            if already_active:
                _record_decision(
                    con,
                    run_id=run_id,
                    project_id=pid,
                    execution_id=item["execution_id"],
                    module_id=None,
                    policy=cfg["policy"],
                    queue_position=pos,
                    effective_priority=item["effective_priority"],
                    resource_state=res_state_label,
                    outcome="skipped",
                    reason=f"Execution already active ({item['execution_status']}).",
                )
                continue

            if active_projects_count >= max_projects:
                _record_decision(
                    con,
                    run_id=run_id,
                    project_id=pid,
                    execution_id=item["execution_id"],
                    module_id=None,
                    policy=cfg["policy"],
                    queue_position=pos,
                    effective_priority=item["effective_priority"],
                    resource_state=res_state_label,
                    outcome="delayed",
                    reason=f"Global max_concurrent_projects ({max_projects}) reached.",
                )
                continue

            if active_tasks_count >= max_tasks:
                _record_decision(
                    con,
                    run_id=run_id,
                    project_id=pid,
                    execution_id=item["execution_id"],
                    module_id=None,
                    policy=cfg["policy"],
                    queue_position=pos,
                    effective_priority=item["effective_priority"],
                    resource_state=res_state_label,
                    outcome="delayed",
                    reason=f"Global max_concurrent_active_tasks ({max_tasks}) reached.",
                )
                continue

            if active_bridge_count >= max_bridge:
                _record_decision(
                    con,
                    run_id=run_id,
                    project_id=pid,
                    execution_id=item["execution_id"],
                    module_id=None,
                    policy=cfg["policy"],
                    queue_position=pos,
                    effective_priority=item["effective_priority"],
                    resource_state=res_state_label,
                    outcome="delayed",
                    reason=f"Bridge concurrency limit ({max_bridge}) reached.",
                )
                continue

            # Conversation-level exclusivity: never dispatch into a conversation that already has an active bridge request
            conv_id = item.get("conversation_id")
            if conv_id:
                conv_busy = con.execute(
                    "SELECT 1 FROM bridge_queue WHERE conversation_id=? AND status IN ('pending','delivered') LIMIT 1",
                    (conv_id,),
                ).fetchone()
                if conv_busy:
                    _record_decision(
                        con,
                        run_id=run_id,
                        project_id=pid,
                        execution_id=item["execution_id"],
                        module_id=None,
                        policy=cfg["policy"],
                        queue_position=pos,
                        effective_priority=item["effective_priority"],
                        resource_state=res_state_label,
                        outcome="delayed",
                        reason=f"Conversation '{conv_id}' already has an active bridge request.",
                    )
                    continue

            # Dispatch project execution!
            exec_res = orch.start_project_execution(con, pid, actor=f"scheduler:{worker_id}")
            ex = exec_res["execution"]
            active_projects_count += 1
            active_tasks_count += 1
            active_bridge_count += 1
            last_selected_pid = pid

            con.execute(
                """
                INSERT INTO project_scheduling_config(project_id, priority, max_active_tasks, enqueued_at, last_scheduled_at, updated_at)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(project_id) DO UPDATE SET last_scheduled_at=excluded.last_scheduled_at, updated_at=excluded.updated_at
                """,
                (pid, item["base_priority"], item["max_active_tasks"], item["enqueued_at"], ts, ts),
            )

            _record_decision(
                con,
                run_id=run_id,
                project_id=pid,
                execution_id=ex["id"],
                module_id=ex.get("current_module_id"),
                policy=cfg["policy"],
                queue_position=pos,
                effective_priority=item["effective_priority"],
                resource_state=res_state_label,
                outcome="selected",
                reason="Eligible project started by scheduler.",
            )
            dispatched.append({"project_id": pid, "execution_id": ex["id"], "module_id": ex.get("current_module_id")})

        if last_selected_pid:
            con.execute("UPDATE scheduler_state SET last_round_robin_project_id=? WHERE id=1", (last_selected_pid,))

    dur_ms = round((time.monotonic() - t0) * 1000.0, 3)
    con.execute(
        "UPDATE scheduler_runs SET dispatched_count=?, duration_ms=? WHERE id=?",
        (len(dispatched), dur_ms, run_id),
    )
    con.execute("UPDATE scheduler_state SET lease_token=NULL, lease_expires_at=NULL, updated_at=? WHERE id=1", (_now(),))

    return {
        "ran": True,
        "run_id": run_id,
        "policy": cfg["policy"],
        "throttled": throttled,
        "throttle_reason": throttle_reason,
        "eligible_count": len(ordered),
        "dispatched_count": len(dispatched),
        "dispatched": dispatched,
        "duration_ms": dur_ms,
    }


# ---------------------------------------------------------------------------
# Status & Diagnostics Queries
# ---------------------------------------------------------------------------


def get_scheduler_status(con: sqlite3.Connection) -> dict[str, Any]:
    state = dict(_get_state_row(con))
    state.pop("lease_token", None)
    state.pop("pre_pause_status", None)
    cfg = get_scheduler_config(con)
    res_eval = res_mgr.evaluate_resources(con, cfg)
    eligible = get_eligible_projects(con)

    execs = con.execute("SELECT status, COUNT(*) AS cnt FROM project_executions GROUP BY status").fetchall()
    exec_counts = {r["status"]: r["cnt"] for r in execs}
    active_count = sum(
        exec_counts.get(s, 0)
        for s in ("initializing", "running", "waiting_for_prompt", "waiting_for_agent", "waiting_for_submission", "waiting_for_review", "waiting_for_correction")
    )

    return {
        "scheduler": state,
        "config": cfg,
        "resources": res_eval,
        "active_projects": active_count,
        "available_slots": max(0, int(cfg["max_concurrent_projects"]) - active_count),
        "eligible_count": len(eligible),
        "executions_by_status": exec_counts,
    }


def get_scheduler_decisions(con: sqlite3.Connection, *, project_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    if project_id:
        rows = con.execute(
            "SELECT * FROM scheduler_decisions WHERE project_id=? ORDER BY id DESC LIMIT ?",
            (project_id, limit),
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT * FROM scheduler_decisions ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_scheduler_runs(con: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    rows = con.execute("SELECT * FROM scheduler_runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def get_queue_stats(con: sqlite3.Connection) -> dict[str, Any]:
    by_status = {
        r["status"]: r["cnt"]
        for r in con.execute("SELECT status, COUNT(*) AS cnt FROM bridge_queue GROUP BY status").fetchall()
    }
    by_kind = {
        r["kind"]: r["cnt"]
        for r in con.execute("SELECT kind, COUNT(*) AS cnt FROM bridge_queue WHERE status IN ('pending','delivered') GROUP BY kind").fetchall()
    }
    return {"bridge_by_status": by_status, "active_by_kind": by_kind}

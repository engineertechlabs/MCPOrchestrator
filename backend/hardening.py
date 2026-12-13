from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from backend.state_machine import ModuleState, PhaseStatus, ProjectStatus

CURRENT_SCHEMA_VERSION = 6
MAX_ARTIFACT_BYTES = 200_000
FORBIDDEN_ARTIFACT_EXTENSIONS = frozenset({".exe", ".dll", ".so", ".dylib", ".bat", ".cmd", ".msi", ".bin"})

_LOGGER = logging.getLogger("mcporchestrator.structured")
if not _LOGGER.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(message)s"))
    _LOGGER.addHandler(_handler)
    _LOGGER.setLevel(logging.INFO)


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


def log_structured(
    level: str,
    operation: str,
    outcome: str,
    *,
    project_id: str | None = None,
    execution_id: str | None = None,
    phase_id: str | None = None,
    module_id: str | None = None,
    request_id: str | None = None,
    correlation_id: str | None = None,
    event_id: int | None = None,
    error_category: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    """Emit a structured JSON log record without exposing secrets, prompts, or artifact contents."""
    record = {
        "timestamp": _now(),
        "level": level.upper(),
        "project_id": project_id,
        "execution_id": execution_id,
        "phase_id": phase_id,
        "module_id": module_id,
        "request_id": request_id,
        "correlation_id": correlation_id,
        "event_id": event_id,
        "operation": operation,
        "outcome": outcome,
        "error_category": error_category,
    }
    if detail:
        record["detail"] = detail[:500]
    msg = json.dumps(record, ensure_ascii=False)
    lvl = getattr(logging, level.upper(), logging.INFO)
    _LOGGER.log(lvl, msg)
    return record


# ---------------------------------------------------------------------------
# Schema Versioning & Migrations (Section 10)
# ---------------------------------------------------------------------------


def init_hardening_schema(con: sqlite3.Connection) -> None:
    """Create Phase 6 hardening tables and record idempotent schema migration versions."""
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS submission_artifacts (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            module_id TEXT NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
            execution_attempt_id TEXT NOT NULL REFERENCES execution_attempts(id) ON DELETE CASCADE,
            submission_id TEXT NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL DEFAULT 'text/plain',
            size_bytes INTEGER NOT NULL,
            sha256_hash TEXT NOT NULL,
            content_text TEXT NOT NULL,
            created_at REAL NOT NULL,
            UNIQUE(submission_id, filename, sha256_hash)
        );

        CREATE TABLE IF NOT EXISTS outbox_dispatches (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            execution_id TEXT REFERENCES project_executions(id) ON DELETE CASCADE,
            module_id TEXT REFERENCES modules(id) ON DELETE CASCADE,
            event_id INTEGER,
            request_id TEXT NOT NULL UNIQUE,
            correlation_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            next_retry_at REAL,
            last_error TEXT,
            error_category TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_sub_artifacts_sub ON submission_artifacts(submission_id);
        CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox_dispatches(status, next_retry_at);
        """
    )

    sub_cols = {r["name"] for r in con.execute("PRAGMA table_info(submissions)")}
    if "evidence_snapshot_hash" not in sub_cols:
        con.execute("ALTER TABLE submissions ADD COLUMN evidence_snapshot_hash TEXT")
    if "artifacts_verified" not in sub_cols:
        con.execute("ALTER TABLE submissions ADD COLUMN artifacts_verified INTEGER NOT NULL DEFAULT 0")

    exec_cols = {r["name"] for r in con.execute("PRAGMA table_info(project_executions)")}
    if "infra_retry_count" not in exec_cols:
        con.execute("ALTER TABLE project_executions ADD COLUMN infra_retry_count INTEGER NOT NULL DEFAULT 0")
    if "max_infra_retries" not in exec_cols:
        con.execute("ALTER TABLE project_executions ADD COLUMN max_infra_retries INTEGER NOT NULL DEFAULT 3")
    if "recovery_attempts" not in exec_cols:
        con.execute("ALTER TABLE project_executions ADD COLUMN recovery_attempts INTEGER NOT NULL DEFAULT 0")

    ts = _now()
    migrations = [
        (1, "phase1_project_lifecycle"),
        (2, "phase2_planning_and_traceability"),
        (3, "phase3_context_and_prompt_bridge"),
        (4, "phase4_review_and_evidence"),
        (5, "phase5_autonomous_orchestrator"),
        (6, "phase6_hardening_artifacts_outbox_migrations"),
    ]
    for ver, name in migrations:
        con.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES(?,?,?)",
            (ver, name, ts),
        )


def get_schema_version(con: sqlite3.Connection) -> int:
    try:
        row = con.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


# ---------------------------------------------------------------------------
# Evidence Integrity & Artifact Security (Sections 2 & 9)
# ---------------------------------------------------------------------------


def validate_artifact_filename(filename: str) -> str:
    cleaned = (filename or "").strip()
    if not cleaned:
        raise ValueError("Artifact filename must not be blank.")
    if "\x00" in cleaned:
        raise ValueError("Artifact filename contains null byte.")
    if cleaned.startswith(("/", "\\")) or re.match(r"^[a-zA-Z]:", cleaned):
        raise ValueError(f"Artifact filename '{cleaned}' must be a relative path.")
    parts = [p for p in re.split(r"[\\/]+", cleaned) if p]
    if ".." in parts:
        raise ValueError(f"Artifact filename '{cleaned}' must not contain '..' path traversal.")
    ext = Path(cleaned).suffix.lower()
    if ext in FORBIDDEN_ARTIFACT_EXTENSIONS:
        raise ValueError(f"Unsafe artifact file type '{ext}' is not permitted.")
    return "/".join(parts)


def _parse_artifact_entry(raw_entry: Any, idx: int) -> tuple[str, str, str]:
    """Parse an artifact string or dict into (filename, content_type, content_text)."""
    if isinstance(raw_entry, dict):
        fname = validate_artifact_filename(str(raw_entry.get("filename") or f"artifact_{idx}.txt"))
        ctype = str(raw_entry.get("content_type") or "text/plain").strip()[:64]
        content = str(raw_entry.get("content") or raw_entry.get("content_text") or "")
        return fname, ctype, content

    text = str(raw_entry or "")
    # Support "filename:\n<content>" format used in Phase 5 submissions
    m = re.match(r"^([a-zA-Z0-9_./-]+\.[a-zA-Z0-9]+):\r?\n(.*)$", text, re.S)
    if m:
        fname = validate_artifact_filename(m.group(1))
        return fname, "text/plain", m.group(2)
    return f"artifact_{idx}.txt", "text/plain", text


def persist_submission_artifacts(
    con: sqlite3.Connection,
    *,
    project_id: str,
    module_id: str,
    execution_attempt_id: str,
    submission_id: str,
    artifacts: list[Any],
    summary: str,
    tests_run: str,
    exit_code: int | None,
    diff_summary: str,
    timestamp: float,
) -> dict[str, Any]:
    """Validate, hash, and immutably store submission artifacts + evidence_snapshot_hash."""
    stored: list[dict[str, Any]] = []
    seen_by_filename: dict[str, str] = {}

    for idx, entry in enumerate(artifacts or [], start=1):
        fname, ctype, content = _parse_artifact_entry(entry, idx)
        raw_bytes = content.encode("utf-8")
        if len(raw_bytes) > MAX_ARTIFACT_BYTES:
            raise ValueError(f"Artifact '{fname}' exceeds MAX_ARTIFACT_BYTES ({MAX_ARTIFACT_BYTES}).")
        digest = hashlib.sha256(raw_bytes).hexdigest()

        if fname in seen_by_filename:
            if seen_by_filename[fname] != digest:
                raise ValueError(f"Conflicting duplicate artifact '{fname}' with differing SHA-256 hashes.")
            # Exact duplicate reference -> skip storing a second copy
            continue
        seen_by_filename[fname] = digest

        art_id = str(uuid.uuid4())
        con.execute(
            """
            INSERT INTO submission_artifacts(
                id, project_id, module_id, execution_attempt_id, submission_id,
                filename, content_type, size_bytes, sha256_hash, content_text, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (art_id, project_id, module_id, execution_attempt_id, submission_id, fname, ctype, len(raw_bytes), digest, content, timestamp),
        )
        stored.append({"id": art_id, "filename": fname, "size_bytes": len(raw_bytes), "sha256_hash": digest})

    snapshot_payload = {
        "submission_id": submission_id,
        "module_id": module_id,
        "execution_attempt_id": execution_attempt_id,
        "summary": summary,
        "tests_run": tests_run,
        "exit_code": exit_code,
        "diff_summary": diff_summary,
        "artifacts": [{"filename": a["filename"], "sha256_hash": a["sha256_hash"]} for a in stored],
    }
    snapshot_hash = hashlib.sha256(
        json.dumps(snapshot_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    con.execute(
        "UPDATE submissions SET evidence_snapshot_hash=?, artifacts_verified=? WHERE id=?",
        (snapshot_hash, 1 if stored else 0, submission_id),
    )
    return {"evidence_snapshot_hash": snapshot_hash, "artifacts": stored}


def verify_submission_evidence_integrity(con: sqlite3.Connection, submission_id: str) -> dict[str, Any]:
    """Recompute SHA-256 hashes of stored artifacts and snapshot to detect tampering or missing evidence."""
    sub = con.execute("SELECT * FROM submissions WHERE id=?", (submission_id,)).fetchone()
    if not sub:
        return {"valid": False, "errors": [f"Submission '{submission_id}' not found."], "artifacts": []}

    errors: list[str] = []
    art_rows = con.execute(
        "SELECT * FROM submission_artifacts WHERE submission_id=? ORDER BY created_at ASC, filename ASC",
        (submission_id,),
    ).fetchall()

    verified_artifacts: list[dict[str, Any]] = []
    for ar in art_rows:
        if ar["module_id"] != sub["module_id"] or ar["project_id"] != sub["project_id"]:
            errors.append(f"Artifact '{ar['filename']}' belongs to a different project/module.")
        actual_hash = hashlib.sha256(ar["content_text"].encode("utf-8")).hexdigest()
        if actual_hash != ar["sha256_hash"]:
            errors.append(
                f"Artifact '{ar['filename']}' integrity mismatch: expected {ar['sha256_hash']}, computed {actual_hash}."
            )
        verified_artifacts.append(
            {"id": ar["id"], "filename": ar["filename"], "size_bytes": ar["size_bytes"], "sha256_hash": ar["sha256_hash"], "actual_hash": actual_hash}
        )

    expected_snapshot = sub["evidence_snapshot_hash"] if "evidence_snapshot_hash" in sub.keys() else None
    if expected_snapshot:
        snapshot_payload = {
            "submission_id": sub["id"],
            "module_id": sub["module_id"],
            "execution_attempt_id": sub["execution_attempt_id"],
            "summary": sub["summary"],
            "tests_run": sub["tests_run"],
            "exit_code": sub["exit_code"],
            "diff_summary": sub["diff_summary"],
            "artifacts": [{"filename": a["filename"], "sha256_hash": a["sha256_hash"]} for a in verified_artifacts],
        }
        computed_snapshot = hashlib.sha256(
            json.dumps(snapshot_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if computed_snapshot != expected_snapshot:
            errors.append("Submission evidence_snapshot_hash mismatch (submission record modified after creation).")

    return {
        "valid": len(errors) == 0,
        "submission_id": submission_id,
        "evidence_snapshot_hash": expected_snapshot,
        "artifacts_count": len(verified_artifacts),
        "artifacts": verified_artifacts,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Transactional Outbox Helpers (Section 5)
# ---------------------------------------------------------------------------


def record_outbox_dispatch(
    con: sqlite3.Connection,
    *,
    project_id: str,
    execution_id: str | None,
    module_id: str | None,
    event_id: int | None,
    request_id: str,
    correlation_id: str,
    kind: str,
    max_attempts: int = 3,
) -> str:
    ts = _now()
    existing = con.execute("SELECT id FROM outbox_dispatches WHERE request_id=?", (request_id,)).fetchone()
    if existing:
        return existing["id"]
    oid = str(uuid.uuid4())
    con.execute(
        """
        INSERT INTO outbox_dispatches(
            id, project_id, execution_id, module_id, event_id,
            request_id, correlation_id, kind, status, attempts, max_attempts,
            created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (oid, project_id, execution_id, module_id, event_id, request_id, correlation_id, kind, "pending", 0, max_attempts, ts, ts),
    )
    return oid


def mark_outbox_status(
    con: sqlite3.Connection,
    request_id: str,
    status: str,
    *,
    error: str | None = None,
    error_category: str | None = None,
    increment_attempts: bool = False,
) -> None:
    if not request_id:
        return
    ts = _now()
    if increment_attempts:
        con.execute(
            """
            UPDATE outbox_dispatches
            SET status=?, attempts=attempts+1, last_error=?, error_category=?, updated_at=?
            WHERE request_id=?
            """,
            (status, error, error_category, ts, request_id),
        )
    else:
        con.execute(
            "UPDATE outbox_dispatches SET status=?, last_error=?, error_category=?, updated_at=? WHERE request_id=?",
            (status, error, error_category, ts, request_id),
        )


# ---------------------------------------------------------------------------
# State Consistency & Invariant Validation (Section 6)
# ---------------------------------------------------------------------------


def check_project_invariants(con: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    """Detect state, dependency, lease, and evidence invariants without silently repairing them."""
    violations: list[dict[str, Any]] = []
    proj = con.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if not proj:
        return {"healthy": False, "project_id": project_id, "violations": [{"code": "PROJECT_NOT_FOUND", "detail": f"Project '{project_id}' not found."}], "checked_at": _now()}

    modules = con.execute("SELECT * FROM modules WHERE project_id=?", (project_id,)).fetchall()
    mod_by_id = {m["id"]: m for m in modules}

    # 1. Completed module must have an approved review
    for m in modules:
        if m["status"] == ModuleState.COMPLETED.value:
            appr = con.execute(
                "SELECT 1 FROM reviews WHERE module_id=? AND decision='approved' LIMIT 1",
                (m["id"],),
            ).fetchone()
            if not appr:
                violations.append({"code": "COMPLETED_WITHOUT_APPROVAL", "module_id": m["id"], "detail": f"Module '{m['name']}' is completed without an approved review."})

        # 2. Dependent module cannot execute or complete before dependencies are completed
        if m["status"] in (ModuleState.EXECUTING.value, ModuleState.REVISING.value, ModuleState.COMPLETED.value):
            deps = con.execute("SELECT depends_on_module_id FROM module_dependencies WHERE module_id=?", (m["id"],)).fetchall()
            for d in deps:
                dep_mod = mod_by_id.get(d["depends_on_module_id"])
                if dep_mod and dep_mod["status"] != ModuleState.COMPLETED.value:
                    violations.append({"code": "DEPENDENCY_VIOLATION", "module_id": m["id"], "detail": f"Module '{m['name']}' is '{m['status']}' while dependency '{dep_mod['name']}' is '{dep_mod['status']}'."})

        # 8. No module may have multiple active execution attempts
        active_att = con.execute(
            "SELECT COUNT(*) FROM execution_attempts WHERE module_id=? AND status='active'",
            (m["id"],),
        ).fetchone()[0]
        if active_att > 1:
            violations.append({"code": "MULTIPLE_ACTIVE_LEASES", "module_id": m["id"], "detail": f"Module '{m['name']}' has {active_att} active execution attempts."})

    # 3, 4, 5. Execution status vs project status & bridge queue
    exec_row = con.execute("SELECT * FROM project_executions WHERE project_id=?", (project_id,)).fetchone()
    if exec_row:
        if exec_row["status"] == "blocked":
            pending_impl = con.execute(
                "SELECT COUNT(*) FROM bridge_queue WHERE project_id=? AND kind='implementation_prompt' AND status IN ('pending', 'delivered')",
                (project_id,),
            ).fetchone()[0]
            if pending_impl:
                violations.append({"code": "BLOCKED_WITH_PENDING_PROMPT", "detail": "Blocked execution has active implementation_prompt bridge requests."})
        if proj["status"] in (ProjectStatus.CANCELLED.value, ProjectStatus.PAUSED.value) and exec_row["status"] == "running":
            violations.append({"code": "EXECUTION_PROJECT_STATUS_MISMATCH", "detail": f"Project is '{proj['status']}' while execution is 'running'."})

    # 6 & 7. Completed project checks
    if proj["status"] == ProjectStatus.COMPLETED.value:
        incomplete_mods = [m["name"] for m in modules if m["status"] != ModuleState.COMPLETED.value]
        if incomplete_mods:
            violations.append({"code": "COMPLETED_PROJECT_WITH_INCOMPLETE_MODULES", "detail": f"Completed project has incomplete modules: {', '.join(incomplete_mods)}."})

        rep = con.execute("SELECT approved_plan_id, approved_plan_version FROM completion_reports WHERE project_id=? ORDER BY created_at DESC LIMIT 1", (project_id,)).fetchone()
        appr_plan = con.execute("SELECT id, version FROM project_plans WHERE project_id=? AND status='approved' ORDER BY version DESC LIMIT 1", (project_id,)).fetchone()
        if rep and appr_plan and (rep["approved_plan_id"] != appr_plan["id"] or rep["approved_plan_version"] != appr_plan["version"]):
            violations.append({"code": "COMPLETION_REPORT_PLAN_MISMATCH", "detail": "Completion report does not match the approved plan version."})

    # 9. Review must reference a submission belonging to the same module
    revs = con.execute("SELECT id, module_id, submission_id FROM reviews WHERE project_id=?", (project_id,)).fetchall()
    for rv in revs:
        sub = con.execute("SELECT module_id FROM submissions WHERE id=?", (rv["submission_id"],)).fetchone()
        if not sub or sub["module_id"] != rv["module_id"]:
            violations.append({"code": "REVIEW_SUBMISSION_MISMATCH", "review_id": rv["id"], "detail": f"Review '{rv['id']}' references invalid or cross-module submission '{rv['submission_id']}'."})

    return {
        "healthy": len(violations) == 0,
        "project_id": project_id,
        "violations": violations,
        "checked_at": _now(),
    }


# ---------------------------------------------------------------------------
# Operational Diagnostics & Backup (Sections 7 & 10)
# ---------------------------------------------------------------------------


def get_operational_diagnostics(con: sqlite3.Connection) -> dict[str, Any]:
    ts = _now()
    exec_counts = {
        r["status"]: r["cnt"]
        for r in con.execute("SELECT status, COUNT(*) AS cnt FROM project_executions GROUP BY status").fetchall()
    }
    expired_module_leases = con.execute(
        "SELECT COUNT(*) FROM modules WHERE lease_expires_at IS NOT NULL AND lease_expires_at < ?",
        (ts,),
    ).fetchone()[0]
    pending_bridge = con.execute(
        "SELECT COUNT(*) FROM bridge_queue WHERE status IN ('pending', 'delivered')",
    ).fetchone()[0]
    failed_dispatches = con.execute(
        "SELECT COUNT(*) FROM outbox_dispatches WHERE status='failed'",
    ).fetchone()[0]
    recovery_attempts = con.execute(
        "SELECT COALESCE(SUM(recovery_attempts), 0) FROM project_executions",
    ).fetchone()[0]

    # Average module execution duration (completed attempts)
    dur_row = con.execute(
        "SELECT AVG(completed_at - started_at) FROM execution_attempts WHERE completed_at IS NOT NULL AND started_at IS NOT NULL",
    ).fetchone()
    avg_exec_seconds = round(float(dur_row[0]), 3) if dur_row and dur_row[0] is not None else 0.0

    # Average review latency (review.created_at - submission.created_at)
    rev_lat_row = con.execute(
        "SELECT AVG(r.created_at - s.created_at) FROM reviews r JOIN submissions s ON s.id = r.submission_id",
    ).fetchone()
    avg_review_latency = round(float(rev_lat_row[0]), 3) if rev_lat_row and rev_lat_row[0] is not None else 0.0

    return {
        "schema_version": get_schema_version(con),
        "timestamp": ts,
        "executions_by_status": exec_counts,
        "expired_module_leases": expired_module_leases,
        "pending_bridge_requests": pending_bridge,
        "failed_outbox_dispatches": failed_dispatches,
        "total_recovery_attempts": recovery_attempts,
        "avg_module_execution_seconds": avg_exec_seconds,
        "avg_review_latency_seconds": avg_review_latency,
        "local_first": {
            "offline_capable": True,
            "paid_cloud_required": False,
            "external_browser_dependencies": ["ChatGPT Web via Brave CDP or Browser Extension"],
        },
        "storage": collect_local_storage_metrics(
            Path(con.execute("PRAGMA database_list").fetchone()["file"] or ".")
        ),
    }


def collect_local_storage_metrics(
    db_path: Path,
    *,
    low_disk_mb_threshold: float = 512.0,
) -> dict[str, Any]:
    """Inspect local SQLite file size and host disk usage without external telemetry."""
    import shutil

    target = db_path if db_path.exists() else Path.cwd()
    usage = shutil.disk_usage(target.parent if target.is_file() else target)
    free_mb = round(usage.free / (1024 * 1024), 2)
    total_mb = round(usage.total / (1024 * 1024), 2)
    used_percent = round(((usage.total - usage.free) / usage.total) * 100.0, 2) if usage.total else 0.0
    db_size_bytes = db_path.stat().st_size if db_path.is_file() else 0
    return {
        "db_size_bytes": db_size_bytes,
        "disk_total_mb": total_mb,
        "disk_free_mb": free_mb,
        "disk_used_percent": used_percent,
        "low_disk_warning": free_mb < low_disk_mb_threshold,
    }


def backup_database(db_path: Path, backup_dir: Path | None = None) -> dict[str, Any]:
    """Perform a consistent online SQLite backup using sqlite3.Connection.backup()."""
    target_dir = backup_dir or (db_path.parent / "backups")
    target_dir.mkdir(parents=True, exist_ok=True)
    ts_label = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    dest = target_dir / f"{db_path.stem}_backup_{ts_label}.sqlite3"
    src_con = sqlite3.connect(db_path, timeout=15)
    dst_con = sqlite3.connect(dest, timeout=15)
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()
    return {"ok": True, "backup_path": str(dest), "size_bytes": dest.stat().st_size}


def restore_database(backup_path: Path, target_db_path: Path) -> dict[str, Any]:
    """Restore a SQLite backup into target_db_path and verify SQLite integrity_check."""
    if not backup_path.is_file():
        raise FileNotFoundError(f"Backup file not found: {backup_path}")
    target_db_path.parent.mkdir(parents=True, exist_ok=True)
    src_con = sqlite3.connect(backup_path, timeout=15)
    dst_con = sqlite3.connect(target_db_path, timeout=15)
    try:
        src_con.backup(dst_con)
        integrity = dst_con.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        dst_con.close()
        src_con.close()
    if str(integrity).lower() != "ok":
        raise ValueError(f"Restored database failed integrity_check: {integrity}")
    return {
        "ok": True,
        "restored_path": str(target_db_path),
        "size_bytes": target_db_path.stat().st_size,
        "integrity_check": integrity,
    }

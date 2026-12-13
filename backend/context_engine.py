from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from typing import Any

from backend import planning_store as pplan
from backend import project_store as pstore
from backend.state_machine import ModuleState

DEFAULT_MAX_CONTEXT_CHARS = 24000
DEFAULT_RETRY_BUDGET = 3


def compute_context_fingerprint(context_package: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 fingerprint for a context package."""
    # Exclude volatile metadata like generated_at from the fingerprint so identical state yields identical hash.
    stable = {
        "project_context": context_package.get("project_context", {}),
        "planning_context": context_package.get("planning_context", {}),
        "existing_implementation_context": context_package.get("existing_implementation_context", {}),
        "execution_context": context_package.get("execution_context", {}),
    }
    canonical = json.dumps(stable, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _get_approved_plan_for_project(con: sqlite3.Connection, project_id: str) -> dict[str, Any] | None:
    row = con.execute(
        "SELECT id FROM project_plans WHERE project_id=? AND status='approved' ORDER BY version DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if not row:
        return None
    return pplan.get_plan(con, row["id"])


def build_module_context(
    con: sqlite3.Connection,
    module_id: str,
    *,
    max_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
    retry_budget: int = DEFAULT_RETRY_BUDGET,
) -> dict[str, Any]:
    """Construct a structured, fingerprinted, size-bounded context package from persisted project data."""
    mod = pstore.get_module(con, module_id)
    project_id = mod["project_id"]
    phase_id = mod["phase_id"]

    proj = pstore.get_project(con, project_id)
    phase = pstore.get_phase(con, phase_id, include_modules=False)
    plan = _get_approved_plan_for_project(con, project_id)

    # Extract plan-level metadata if an approved plan exists
    plan_phase_meta: dict[str, Any] = {}
    plan_mod_meta: dict[str, Any] = {}
    if plan:
        for p in plan.get("phases") or []:
            if int(p["phase_number"]) == int(phase["phase_number"]):
                plan_phase_meta = p
                for m in p.get("modules") or []:
                    if int(m["module_number"]) == int(mod["module_number"]):
                        plan_mod_meta = m
                        break
                break

    # Fetch extended module columns from DB if present
    mod_row = con.execute("SELECT * FROM modules WHERE id=?", (module_id,)).fetchone()
    phase_row = con.execute("SELECT * FROM phases WHERE id=?", (phase_id,)).fetchone()

    def _loads(val: str | None, default: Any) -> Any:
        if not val:
            return default
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return default

    project_context = {
        "project_id": proj["id"],
        "name": proj["name"],
        "description": proj["description"],
        "original_requirements": proj["original_requirements"],
        "finalized_requirements": proj["finalized_requirements"],
        "functional_requirements": plan.get("functional_requirements", []) if plan else [],
        "non_functional_requirements": plan.get("non_functional_requirements", []) if plan else [],
        "technical_constraints": plan.get("technical_constraints", []) if plan else [],
        "architecture_decisions": plan.get("architecture_decisions", []) if plan else [],
        "assumptions": plan.get("assumptions", []) if plan else [],
        "out_of_scope_requirements": plan.get("out_of_scope_requirements", []) if plan else [],
        "overall_acceptance_criteria": plan.get("overall_acceptance_criteria", []) if plan else [],
    }

    planning_context = {
        "plan_id": plan["plan_id"] if plan else None,
        "plan_version": plan["version"] if plan else None,
        "phase_id": phase["id"],
        "phase_number": phase["phase_number"],
        "phase_name": phase["name"],
        "phase_description": phase["description"],
        "phase_objectives": phase["objectives"],
        "phase_scope": (phase_row["scope"] if phase_row and "scope" in phase_row.keys() else "") or plan_phase_meta.get("scope", ""),
        "phase_expected_outcomes": _loads(phase_row["expected_outcomes_json"], []) if phase_row and "expected_outcomes_json" in phase_row.keys() else plan_phase_meta.get("expected_outcomes", []),
        "module_id": mod["id"],
        "module_number": mod["module_number"],
        "module_name": mod["name"],
        "module_description": mod["description"],
        "implementation_objectives": mod["implementation_objectives"],
        "technical_specifications": _loads(mod_row["technical_specifications_json"], []) if mod_row and "technical_specifications_json" in mod_row.keys() else plan_mod_meta.get("technical_specifications", []),
        "technical_requirements": mod["technical_requirements"],
        "affected_components": _loads(mod_row["affected_components_json"], []) if mod_row and "affected_components_json" in mod_row.keys() else plan_mod_meta.get("affected_components", []),
        "prerequisites": _loads(mod_row["prerequisites_json"], []) if mod_row and "prerequisites_json" in mod_row.keys() else plan_mod_meta.get("prerequisites", []),
        "dependencies": mod["dependencies"],
        "completion_conditions": _loads(mod_row["completion_conditions_json"], []) if mod_row and "completion_conditions_json" in mod_row.keys() else plan_mod_meta.get("completion_conditions", []),
        "acceptance_criteria": mod["acceptance_criteria"],
        "testing_requirements": mod["testing_requirements"],
        "expected_deliverables": mod["expected_deliverables"],
    }

    # Existing implementation context: completed modules & their latest submissions
    completed_rows = con.execute(
        """
        SELECT m.id, m.module_number, m.name, p.phase_number, m.completed_at
        FROM modules m
        JOIN phases p ON p.id = m.phase_id
        WHERE m.project_id=? AND m.status=? AND m.id!=?
        ORDER BY p.phase_number ASC, m.module_number ASC
        """,
        (project_id, ModuleState.COMPLETED.value, module_id),
    ).fetchall()

    completed_modules: list[dict[str, Any]] = []
    modified_files: list[str] = []
    for cr in completed_rows:
        sub = con.execute(
            "SELECT summary, changed_files_json, tests_run FROM submissions WHERE module_id=? ORDER BY created_at DESC LIMIT 1",
            (cr["id"],),
        ).fetchone()
        c_files = _loads(sub["changed_files_json"], []) if sub else []
        for f in c_files:
            if f not in modified_files:
                modified_files.append(f)
        completed_modules.append(
            {
                "module_id": cr["id"],
                "module_key": f"P{cr['phase_number']}.M{cr['module_number']}",
                "name": cr["name"],
                "summary": sub["summary"] if sub else "",
                "changed_files": c_files,
            }
        )

    # Review history for current module
    rev_hist = pstore.get_review_history(con, module_id)
    submissions = rev_hist["submissions"]
    reviews = rev_hist["reviews"]
    latest_sub = submissions[-1] if submissions else None
    latest_rev = reviews[-1] if reviews else None

    attempts = [
        {
            "id": r["id"],
            "attempt_number": r["attempt_number"],
            "attempt_type": r["attempt_type"],
            "status": r["status"],
            "started_at": r["started_at"],
            "completed_at": r["completed_at"],
        }
        for r in con.execute(
            "SELECT * FROM execution_attempts WHERE module_id=? ORDER BY attempt_number ASC",
            (module_id,),
        ).fetchall()
    ]

    # Dependency status
    dep_status: list[dict[str, Any]] = []
    for dep_id in mod["dependencies"]:
        d_row = con.execute("SELECT id, name, status FROM modules WHERE id=?", (dep_id,)).fetchone()
        if d_row:
            dep_status.append({"module_id": d_row["id"], "name": d_row["name"], "status": d_row["status"]})

    known_issues: list[str] = []
    if latest_rev:
        known_issues.extend(latest_rev.get("identified_issues") or [])
    if latest_sub:
        known_issues.extend(latest_sub.get("unresolved_items") or [])

    existing_implementation_context = {
        "completed_modules": completed_modules,
        "modified_files_so_far": modified_files,
        "known_issues": known_issues,
        "previous_review_findings": [
            {
                "review_id": r["id"],
                "review_attempt_number": r["review_attempt_number"],
                "decision": r["decision"],
                "identified_issues": r["identified_issues"],
                "missing_requirements": r["missing_requirements"],
                "failed_acceptance_criteria": r["failed_acceptance_criteria"],
                "required_modifications": r["required_modifications"],
                "correction_instructions": r["correction_instructions"],
            }
            for r in reviews
        ],
    }

    execution_context = {
        "current_state": mod["status"],
        "execution_attempt_count": mod["execution_attempt_count"],
        "review_attempt_count": mod["review_attempt_count"],
        "available_retry_budget": max(0, retry_budget - int(mod["review_attempt_count"])),
        "dependency_status": dep_status,
        "previous_attempts": attempts,
        "previous_submission": latest_sub,
        "previous_review": latest_rev,
    }

    package: dict[str, Any] = {
        "context_version": "3.0",
        "generated_at": time.time(),
        "project_context": project_context,
        "planning_context": planning_context,
        "existing_implementation_context": existing_implementation_context,
        "execution_context": execution_context,
        "omitted_sections": [],
    }

    # Size management: never discard critical requirements, constraints, or module acceptance criteria.
    # Trim lower-priority historical fields first if serialized size exceeds max_chars.
    def _size() -> int:
        return len(json.dumps(package, ensure_ascii=False))

    if _size() > max_chars and len(existing_implementation_context["completed_modules"]) > 3:
        omitted_count = len(existing_implementation_context["completed_modules"]) - 3
        existing_implementation_context["completed_modules"] = existing_implementation_context["completed_modules"][-3:]
        package["omitted_sections"].append(
            {
                "section": "existing_implementation_context.completed_modules",
                "reason": f"Trimmed {omitted_count} older completed module summaries to stay within max_chars={max_chars}.",
            }
        )

    if _size() > max_chars and len(execution_context["previous_attempts"]) > 2:
        omitted_att = len(execution_context["previous_attempts"]) - 2
        execution_context["previous_attempts"] = execution_context["previous_attempts"][-2:]
        package["omitted_sections"].append(
            {
                "section": "execution_context.previous_attempts",
                "reason": f"Trimmed {omitted_att} older execution attempts to stay within max_chars={max_chars}.",
            }
        )

    if _size() > max_chars and execution_context["previous_submission"] and execution_context["previous_submission"].get("diff_summary"):
        execution_context["previous_submission"] = {
            **execution_context["previous_submission"],
            "diff_summary": execution_context["previous_submission"]["diff_summary"][:1000] + "...[truncated]",
        }
        package["omitted_sections"].append(
            {
                "section": "execution_context.previous_submission.diff_summary",
                "reason": f"Truncated verbose diff_summary to stay within max_chars={max_chars}.",
            }
        )

    package["context_fingerprint"] = compute_context_fingerprint(package)
    return package

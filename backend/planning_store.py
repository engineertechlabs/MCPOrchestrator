from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any

from backend import project_store as pstore
from backend.state_machine import (
    ACTIVE_IN_FLIGHT_MODULE_STATES,
    ModuleState,
    PhaseStatus,
    PlanStatus,
    ProjectStatus,
    validate_plan_transition,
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


def init_planning_schema(con: sqlite3.Connection) -> None:
    """Create and migrate Phase 2 planning tables non-destructively."""
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS project_plans (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            version INTEGER NOT NULL,
            idempotency_key TEXT,
            project_requirements TEXT NOT NULL,
            functional_requirements_json TEXT NOT NULL DEFAULT '[]',
            non_functional_requirements_json TEXT NOT NULL DEFAULT '[]',
            technical_constraints_json TEXT NOT NULL DEFAULT '[]',
            architecture_decisions_json TEXT NOT NULL DEFAULT '[]',
            assumptions_json TEXT NOT NULL DEFAULT '[]',
            out_of_scope_json TEXT NOT NULL DEFAULT '[]',
            overall_acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
            roadmap_json TEXT NOT NULL DEFAULT '[]',
            dependency_graph_json TEXT NOT NULL DEFAULT '{}',
            validation_result_json TEXT,
            total_phases INTEGER NOT NULL DEFAULT 0,
            total_modules INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'draft',
            rejection_reason TEXT,
            approved_by TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            approved_at REAL,
            UNIQUE(project_id, version),
            UNIQUE(project_id, idempotency_key)
        );

        CREATE TABLE IF NOT EXISTS project_requirements (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            plan_id TEXT NOT NULL REFERENCES project_plans(id) ON DELETE CASCADE,
            req_key TEXT NOT NULL,
            description TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'functional',
            priority TEXT NOT NULL DEFAULT 'must',
            mandatory INTEGER NOT NULL DEFAULT 1,
            associated_phases_json TEXT NOT NULL DEFAULT '[]',
            associated_modules_json TEXT NOT NULL DEFAULT '[]',
            verification_criteria_json TEXT NOT NULL DEFAULT '[]',
            coverage_status TEXT NOT NULL DEFAULT 'uncovered',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            UNIQUE(plan_id, req_key)
        );

        CREATE INDEX IF NOT EXISTS idx_plans_project_version ON project_plans(project_id, version);
        CREATE INDEX IF NOT EXISTS idx_plans_project_status ON project_plans(project_id, status);
        CREATE INDEX IF NOT EXISTS idx_reqs_plan ON project_requirements(plan_id, req_key);
        CREATE INDEX IF NOT EXISTS idx_reqs_project_cov ON project_requirements(project_id, coverage_status);
        """
    )

    migrations = {
        "phases": {
            "scope": "TEXT NOT NULL DEFAULT ''",
            "expected_outcomes_json": "TEXT NOT NULL DEFAULT '[]'",
            "estimated_complexity": "TEXT NOT NULL DEFAULT 'medium'",
            "plan_id": "TEXT",
        },
        "modules": {
            "technical_specifications_json": "TEXT NOT NULL DEFAULT '[]'",
            "affected_components_json": "TEXT NOT NULL DEFAULT '[]'",
            "prerequisites_json": "TEXT NOT NULL DEFAULT '[]'",
            "completion_conditions_json": "TEXT NOT NULL DEFAULT '[]'",
            "technical_justification": "TEXT NOT NULL DEFAULT ''",
            "plan_id": "TEXT",
        },
    }
    for table, cols in migrations.items():
        existing = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        for col, definition in cols.items():
            if col not in existing:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")


# ---------------------------------------------------------------------------
# Normalization Helpers
# ---------------------------------------------------------------------------


def _normalize_requirements(
    functional: list[Any] | None,
    non_functional: list[Any] | None,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def _add(items: list[Any] | None, default_cat: str, prefix: str) -> None:
        for idx, item in enumerate(items or [], start=1):
            if isinstance(item, str):
                desc = item.strip()
                if not desc:
                    continue
                req_key = f"{prefix}-{idx:03d}"
                while req_key in seen_keys:
                    req_key = f"{prefix}-{idx:03d}-{len(seen_keys)}"
                seen_keys.add(req_key)
                normalized.append(
                    {
                        "req_key": req_key,
                        "description": desc,
                        "category": default_cat,
                        "priority": "must",
                        "mandatory": True,
                        "verification_criteria": [],
                    }
                )
            elif isinstance(item, dict):
                desc = str(item.get("description") or item.get("text") or "").strip()
                if not desc:
                    continue
                req_key = str(item.get("req_key") or item.get("id") or f"{prefix}-{idx:03d}").strip()
                while req_key in seen_keys:
                    req_key = f"{req_key}-{len(seen_keys)}"
                seen_keys.add(req_key)
                priority = str(item.get("priority") or "must").strip().lower()
                mandatory = bool(item.get("mandatory", priority == "must"))
                vc = item.get("verification_criteria") or []
                if isinstance(vc, str):
                    vc = [vc]
                normalized.append(
                    {
                        "req_key": req_key,
                        "description": desc,
                        "category": str(item.get("category") or default_cat).strip().lower(),
                        "priority": priority,
                        "mandatory": mandatory,
                        "verification_criteria": [str(x).strip() for x in vc if str(x).strip()],
                    }
                )

    _add(functional, "functional", "FR")
    _add(non_functional, "non_functional", "NFR")
    return normalized


def _normalize_roadmap(phases_input: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    roadmap: list[dict[str, Any]] = []
    for p in phases_input or []:
        mods = []
        for m in p.get("modules") or []:
            mods.append(
                {
                    "module_number": int(m["module_number"]),
                    "name": str(m["name"]).strip(),
                    "description": str(m.get("description") or "").strip(),
                    "implementation_objectives": [
                        str(x).strip() for x in (m.get("implementation_objectives") or []) if str(x).strip()
                    ],
                    "technical_specifications": [
                        str(x).strip() for x in (m.get("technical_specifications") or []) if str(x).strip()
                    ],
                    "technical_requirements": [
                        str(x).strip() for x in (m.get("technical_requirements") or []) if str(x).strip()
                    ],
                    "affected_components": [
                        str(x).strip() for x in (m.get("affected_components") or []) if str(x).strip()
                    ],
                    "prerequisites": [str(x).strip() for x in (m.get("prerequisites") or []) if str(x).strip()],
                    "dependencies": [str(x).strip() for x in (m.get("dependencies") or []) if str(x).strip()],
                    "acceptance_criteria": [
                        str(x).strip() for x in (m.get("acceptance_criteria") or []) if str(x).strip()
                    ],
                    "testing_requirements": [
                        str(x).strip() for x in (m.get("testing_requirements") or []) if str(x).strip()
                    ],
                    "expected_deliverables": [
                        str(x).strip() for x in (m.get("expected_deliverables") or []) if str(x).strip()
                    ],
                    "completion_conditions": [
                        str(x).strip() for x in (m.get("completion_conditions") or []) if str(x).strip()
                    ],
                    "requirement_ids": [str(x).strip() for x in (m.get("requirement_ids") or []) if str(x).strip()],
                    "technical_justification": str(m.get("technical_justification") or "").strip(),
                }
            )
        roadmap.append(
            {
                "phase_number": int(p["phase_number"]),
                "name": str(p["name"]).strip(),
                "description": str(p.get("description") or "").strip(),
                "objectives": [str(x).strip() for x in (p.get("objectives") or []) if str(x).strip()],
                "scope": str(p.get("scope") or "").strip(),
                "dependencies": [str(x).strip() for x in (p.get("dependencies") or []) if str(x).strip()],
                "expected_outcomes": [str(x).strip() for x in (p.get("expected_outcomes") or []) if str(x).strip()],
                "acceptance_criteria": [
                    str(x).strip() for x in (p.get("acceptance_criteria") or []) if str(x).strip()
                ],
                "estimated_complexity": str(p.get("estimated_complexity") or "medium").strip().lower(),
                "modules": mods,
            }
        )
    return roadmap


# ---------------------------------------------------------------------------
# Module 2.3: Dependency Graph Engine
# ---------------------------------------------------------------------------


def _detect_cycle(nodes: list[str], edges: dict[str, list[str]]) -> list[str] | None:
    """3-color DFS cycle detection returning the cycle path if one exists."""
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {n: WHITE for n in nodes}
    stack: list[str] = []

    def dfs(u: str) -> list[str] | None:
        color[u] = GRAY
        stack.append(u)
        for v in edges.get(u, []):
            if v not in color:
                continue
            if color[v] == GRAY:
                idx = stack.index(v)
                return stack[idx:] + [v]
            if color[v] == WHITE:
                cyc = dfs(v)
                if cyc:
                    return cyc
        stack.pop()
        color[u] = BLACK
        return None

    for n in nodes:
        if color[n] == WHITE:
            cyc = dfs(n)
            if cyc:
                return cyc
    return None


def _topological_sort(nodes: list[str], edges: dict[str, list[str]]) -> list[str]:
    """Kahn's algorithm where edges[u] = list of dependencies that must complete before u."""
    in_degree: dict[str, int] = {n: 0 for n in nodes}
    dependents: dict[str, list[str]] = {n: [] for n in nodes}
    for u in nodes:
        for dep in edges.get(u, []):
            if dep in in_degree:
                in_degree[u] += 1
                dependents[dep].append(u)

    queue = [n for n in nodes if in_degree[n] == 0]
    order: list[str] = []
    while queue:
        curr = queue.pop(0)
        order.append(curr)
        for nxt in dependents[curr]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)
    return order


def build_and_validate_dependency_graph(
    con: sqlite3.Connection,
    project_id: str,
    roadmap: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    """Build phase & module dependency graph, validate references, cross-project refs, and cycles."""
    errors: list[str] = []

    # Index phases by key "P{num}"
    phase_nodes: list[str] = []
    phase_lookup: dict[str, str] = {}
    for p in roadmap:
        pnum = p["phase_number"]
        pkey = f"P{pnum}"
        if pkey not in phase_nodes:
            phase_nodes.append(pkey)
        phase_lookup[str(pnum)] = pkey
        phase_lookup[pkey] = pkey
        phase_lookup[f"phase:{pnum}"] = pkey
        phase_lookup[p["name"]] = pkey

    phase_edges: dict[str, list[str]] = {k: [] for k in phase_nodes}
    for p in roadmap:
        pkey = f"P{p['phase_number']}"
        for raw_dep in p.get("dependencies") or []:
            dep_str = str(raw_dep).strip()
            if dep_str in phase_lookup:
                target = phase_lookup[dep_str]
                if target == pkey:
                    errors.append(f"Phase {pkey} cannot depend on itself.")
                elif target not in phase_edges[pkey]:
                    phase_edges[pkey].append(target)
            else:
                # Check if it's an existing DB phase ID (possibly cross-project)
                row = con.execute("SELECT project_id, phase_number FROM phases WHERE id=?", (dep_str,)).fetchone()
                if row:
                    if row["project_id"] != project_id:
                        errors.append(f"Phase {pkey} has cross-project dependency '{dep_str}'.")
                    else:
                        target = f"P{row['phase_number']}"
                        if target not in phase_edges[pkey]:
                            phase_edges[pkey].append(target)
                else:
                    errors.append(f"Phase {pkey} references unknown dependency '{dep_str}'.")

    phase_cycle = _detect_cycle(phase_nodes, phase_edges)
    if phase_cycle:
        errors.append(f"Circular phase dependency detected: {' -> '.join(phase_cycle)}.")
    phase_order = _topological_sort(phase_nodes, phase_edges) if not phase_cycle else []

    # Index modules by key "P{pnum}.M{mnum}"
    module_nodes: list[str] = []
    module_lookup: dict[str, str] = {}
    module_phase_map: dict[str, int] = {}
    for p in roadmap:
        pnum = p["phase_number"]
        for m in p.get("modules") or []:
            mnum = m["module_number"]
            mkey = f"P{pnum}.M{mnum}"
            if mkey not in module_nodes:
                module_nodes.append(mkey)
            module_phase_map[mkey] = pnum
            module_lookup[mkey] = mkey
            module_lookup[f"{pnum}.{mnum}"] = mkey
            module_lookup[f"{pnum}:{mnum}"] = mkey
            module_lookup[m["name"]] = mkey

    module_edges: dict[str, list[str]] = {k: [] for k in module_nodes}
    for p in roadmap:
        pnum = p["phase_number"]
        for m in p.get("modules") or []:
            mkey = f"P{pnum}.M{m['module_number']}"
            for raw_dep in m.get("dependencies") or []:
                dep_str = str(raw_dep).strip()
                if dep_str in module_lookup:
                    target = module_lookup[dep_str]
                    if target == mkey:
                        errors.append(f"Module {mkey} cannot depend on itself.")
                    elif target not in module_edges[mkey]:
                        module_edges[mkey].append(target)
                else:
                    row = con.execute(
                        """
                        SELECT m.project_id, m.module_number, p.phase_number
                        FROM modules m JOIN phases p ON p.id = m.phase_id
                        WHERE m.id=?
                        """,
                        (dep_str,),
                    ).fetchone()
                    if row:
                        if row["project_id"] != project_id:
                            errors.append(f"Module {mkey} has cross-project dependency '{dep_str}'.")
                        else:
                            target = f"P{row['phase_number']}.M{row['module_number']}"
                            if target not in module_edges[mkey]:
                                module_edges[mkey].append(target)
                    else:
                        errors.append(f"Module {mkey} references unknown dependency '{dep_str}'.")

    module_cycle = _detect_cycle(module_nodes, module_edges)
    if module_cycle:
        errors.append(f"Circular module dependency detected: {' -> '.join(module_cycle)}.")
    module_order = _topological_sort(module_nodes, module_edges) if not module_cycle else []

    ready_modules = [m for m in module_nodes if not module_edges.get(m)]
    graph = {
        "phases": {
            "nodes": phase_nodes,
            "edges": phase_edges,
            "topological_order": phase_order,
        },
        "modules": {
            "nodes": module_nodes,
            "edges": module_edges,
            "topological_order": module_order,
            "execution_ready": ready_modules,
        },
    }
    return graph, errors


# ---------------------------------------------------------------------------
# Module 2.5: Requirements Traceability
# ---------------------------------------------------------------------------


def _sync_requirements(
    con: sqlite3.Connection,
    *,
    project_id: str,
    plan_id: str,
    requirements: list[dict[str, Any]],
    roadmap: list[dict[str, Any]],
    timestamp: float,
) -> None:
    con.execute("DELETE FROM project_requirements WHERE plan_id=?", (plan_id,))

    # Build map req_key -> (phases, modules)
    req_phases: dict[str, list[str]] = {r["req_key"]: [] for r in requirements}
    req_modules: dict[str, list[str]] = {r["req_key"]: [] for r in requirements}

    for p in roadmap:
        pkey = f"P{p['phase_number']}"
        for m in p.get("modules") or []:
            mkey = f"P{p['phase_number']}.M{m['module_number']}"
            for rkey in m.get("requirement_ids") or []:
                if rkey in req_modules:
                    if pkey not in req_phases[rkey]:
                        req_phases[rkey].append(pkey)
                    if mkey not in req_modules[rkey]:
                        req_modules[rkey].append(mkey)

    for req in requirements:
        rkey = req["req_key"]
        mods = req_modules[rkey]
        cov_status = "covered" if mods else "uncovered"
        con.execute(
            """
            INSERT INTO project_requirements(
                id, project_id, plan_id, req_key, description, category, priority,
                mandatory, associated_phases_json, associated_modules_json,
                verification_criteria_json, coverage_status, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                str(uuid.uuid4()),
                project_id,
                plan_id,
                rkey,
                req["description"],
                req["category"],
                req["priority"],
                1 if req["mandatory"] else 0,
                _dumps(req_phases[rkey]),
                _dumps(mods),
                _dumps(req.get("verification_criteria") or []),
                cov_status,
                timestamp,
                timestamp,
            ),
        )


def get_requirement_coverage(con: sqlite3.Connection, plan_id: str) -> dict[str, Any]:
    plan_row = con.execute("SELECT * FROM project_plans WHERE id=?", (plan_id,)).fetchone()
    if not plan_row:
        raise pstore.NotFoundError(f"Plan '{plan_id}' not found.")

    roadmap = _loads(plan_row["roadmap_json"], [])
    req_rows = con.execute(
        "SELECT * FROM project_requirements WHERE plan_id=? ORDER BY req_key ASC",
        (plan_id,),
    ).fetchall()

    # Check live module completion status for verified tracking
    completed_mkeys: set[str] = set()
    mat_rows = con.execute(
        """
        SELECT p.phase_number, m.module_number, m.status
        FROM modules m JOIN phases p ON p.id = m.phase_id
        WHERE m.project_id=?
        """,
        (plan_row["project_id"],),
    ).fetchall()
    for mr in mat_rows:
        if mr["status"] == ModuleState.COMPLETED.value:
            completed_mkeys.add(f"P{mr['phase_number']}.M{mr['module_number']}")

    reqs: list[dict[str, Any]] = []
    uncovered: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    valid_req_keys = {r["req_key"] for r in req_rows}

    for r in req_rows:
        assoc_mods = _loads(r["associated_modules_json"], [])
        if not assoc_mods:
            cov = "uncovered"
        elif all(mk in completed_mkeys for mk in assoc_mods):
            cov = "verified"
        else:
            cov = "covered"

        item = {
            "id": r["id"],
            "req_key": r["req_key"],
            "description": r["description"],
            "category": r["category"],
            "priority": r["priority"],
            "mandatory": bool(r["mandatory"]),
            "associated_phases": _loads(r["associated_phases_json"], []),
            "associated_modules": assoc_mods,
            "verification_criteria": _loads(r["verification_criteria_json"], []),
            "coverage_status": cov,
        }
        reqs.append(item)
        if cov == "uncovered":
            uncovered.append(item)
        if cov != "verified":
            unverified.append(item)

    unlinked_modules: list[dict[str, Any]] = []
    for p in roadmap:
        for m in p.get("modules") or []:
            mkey = f"P{p['phase_number']}.M{m['module_number']}"
            linked = [rk for rk in (m.get("requirement_ids") or []) if rk in valid_req_keys]
            if not linked and not str(m.get("technical_justification") or "").strip():
                unlinked_modules.append(
                    {
                        "module_key": mkey,
                        "name": m["name"],
                        "reason": "Module has no associated requirement ID and no technical_justification.",
                    }
                )

    return {
        "plan_id": plan_id,
        "project_id": plan_row["project_id"],
        "requirements": reqs,
        "uncovered_requirements": uncovered,
        "unlinked_modules": unlinked_modules,
        "unverified_requirements": unverified,
        "summary": {
            "total_requirements": len(reqs),
            "covered": sum(1 for r in reqs if r["coverage_status"] in ("covered", "verified")),
            "verified": sum(1 for r in reqs if r["coverage_status"] == "verified"),
            "uncovered": len(uncovered),
            "unlinked_modules_count": len(unlinked_modules),
        },
    }


# ---------------------------------------------------------------------------
# Module 2.4: Plan Validation Engine
# ---------------------------------------------------------------------------


def validate_plan(con: sqlite3.Connection, plan_id: str) -> dict[str, Any]:
    plan_row = con.execute("SELECT * FROM project_plans WHERE id=?", (plan_id,)).fetchone()
    if not plan_row:
        raise pstore.NotFoundError(f"Plan '{plan_id}' not found.")

    roadmap = _loads(plan_row["roadmap_json"], [])
    overall_ac = _loads(plan_row["overall_acceptance_criteria_json"], [])
    out_of_scope = [str(x).strip().lower() for x in _loads(plan_row["out_of_scope_json"], []) if str(x).strip()]

    errors: list[str] = []
    warnings: list[str] = []

    # 12. Overall completion criteria
    if not overall_ac:
        errors.append("Plan must define explicit overall_acceptance_criteria.")

    if not roadmap:
        errors.append("Plan must contain at least one phase.")

    seen_phase_nums: set[int] = set()
    for p in roadmap:
        pnum = p["phase_number"]
        pkey = f"P{pnum}"

        # 8. Duplicate phase numbers
        if pnum in seen_phase_nums:
            errors.append(f"Duplicate phase_number {pnum}.")
        seen_phase_nums.add(pnum)

        # 1. Meaningful objectives
        if not p.get("objectives"):
            errors.append(f"Phase {pkey} ({p['name']}) must have at least one objective.")

        # 2. At least one module per phase
        mods = p.get("modules") or []
        if not mods:
            errors.append(f"Phase {pkey} ({p['name']}) must contain at least one module.")

        seen_mod_nums: set[int] = set()
        seen_mod_names: set[str] = set()
        for m in mods:
            mnum = m["module_number"]
            mkey = f"{pkey}.M{mnum}"

            # 8. Duplicate module numbers
            if mnum in seen_mod_nums:
                errors.append(f"Duplicate module_number {mnum} in phase {pkey}.")
            seen_mod_nums.add(mnum)

            # 10. Contradictory duplicate module names
            mname_low = m["name"].strip().lower()
            if mname_low in seen_mod_names:
                errors.append(f"Duplicate module name '{m['name']}' in phase {pkey}.")
            seen_mod_names.add(mname_low)

            # 3. Implementation objectives
            if not m.get("implementation_objectives"):
                errors.append(f"Module {mkey} ({m['name']}) must have explicit implementation_objectives.")

            # 4. Acceptance criteria
            if not m.get("acceptance_criteria"):
                errors.append(f"Module {mkey} ({m['name']}) must have acceptance_criteria.")

            # 5. Testing requirements
            if not m.get("testing_requirements"):
                errors.append(f"Module {mkey} ({m['name']}) must have testing_requirements.")

            # 10. Out-of-scope contradiction check
            if out_of_scope:
                combined_text = " ".join(
                    [m["name"], m.get("description", ""), *m.get("expected_deliverables", [])]
                ).lower()
                for oos in out_of_scope:
                    if len(oos) >= 4 and oos in combined_text:
                        errors.append(
                            f"Module {mkey} references out-of-scope item '{oos}', creating contradictory instructions."
                        )

            # 11. Scope heuristics (warnings)
            obj_count = len(m.get("implementation_objectives") or [])
            comp_count = len(m.get("affected_components") or [])
            if obj_count > 10:
                warnings.append(
                    f"Module {mkey} ({m['name']}) has {obj_count} objectives; consider splitting into smaller cohesive modules."
                )
            if comp_count > 15:
                warnings.append(
                    f"Module {mkey} ({m['name']}) touches {comp_count} components; verify it is scoped for independent implementation."
                )
            if comp_count == 0:
                warnings.append(f"Module {mkey} ({m['name']}) does not list affected_components.")

    # 6 & 7. Dependency graph & cycle detection
    graph, graph_errors = build_and_validate_dependency_graph(con, plan_row["project_id"], roadmap)
    errors.extend(graph_errors)

    # 9. Mandatory requirements coverage
    cov = get_requirement_coverage(con, plan_id)
    for uncov in cov["uncovered_requirements"]:
        if uncov["mandatory"]:
            errors.append(f"Mandatory requirement '{uncov['req_key']}' has no implementing module.")
        else:
            warnings.append(f"Optional requirement '{uncov['req_key']}' has no implementing module.")
    for unlinked in cov["unlinked_modules"]:
        warnings.append(
            f"Module {unlinked['module_key']} ({unlinked['name']}) is not linked to any requirement or technical_justification."
        )

    is_valid = len(errors) == 0
    ts = _now()
    result = {
        "valid": is_valid,
        "errors": errors,
        "warnings": warnings,
        "checked_at": ts,
    }

    current_status = PlanStatus(plan_row["status"])
    new_status = current_status
    if current_status not in (PlanStatus.APPROVED, PlanStatus.SUPERSEDED):
        new_status = PlanStatus.READY_FOR_APPROVAL if is_valid else PlanStatus.VALIDATION_NEEDED

    con.execute(
        """
        UPDATE project_plans
        SET dependency_graph_json=?, validation_result_json=?, status=?, updated_at=?
        WHERE id=?
        """,
        (_dumps(graph), _dumps(result), new_status.value, ts, plan_id),
    )

    pstore.record_project_event(
        con,
        plan_row["project_id"],
        "plan_validated",
        {"plan_id": plan_id, "version": plan_row["version"], "valid": is_valid, "error_count": len(errors), "warning_count": len(warnings)},
        timestamp=ts,
    )
    return {**result, "plan_id": plan_id, "status": new_status.value, "dependency_graph": graph}


# ---------------------------------------------------------------------------
# Module 2.1, 2.6, 2.9: Plan CRUD, Versioning, Approval & Serialization
# ---------------------------------------------------------------------------


def _serialize_plan(con: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    return {
        "plan_id": row["id"],
        "project_id": row["project_id"],
        "version": row["version"],
        "project_requirements": row["project_requirements"],
        "functional_requirements": _loads(row["functional_requirements_json"], []),
        "non_functional_requirements": _loads(row["non_functional_requirements_json"], []),
        "technical_constraints": _loads(row["technical_constraints_json"], []),
        "architecture_decisions": _loads(row["architecture_decisions_json"], []),
        "assumptions": _loads(row["assumptions_json"], []),
        "out_of_scope_requirements": _loads(row["out_of_scope_json"], []),
        "overall_acceptance_criteria": _loads(row["overall_acceptance_criteria_json"], []),
        "phases": _loads(row["roadmap_json"], []),
        "total_phases": row["total_phases"],
        "total_modules": row["total_modules"],
        "dependency_graph": _loads(row["dependency_graph_json"], {}),
        "validation_result": _loads(row["validation_result_json"], None),
        "status": row["status"],
        "rejection_reason": row["rejection_reason"],
        "approved_by": row["approved_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "approved_at": row["approved_at"],
    }


def create_plan(
    con: sqlite3.Connection,
    project_id: str,
    *,
    project_requirements: str | None = None,
    functional_requirements: list[Any] | None = None,
    non_functional_requirements: list[Any] | None = None,
    technical_constraints: list[str] | None = None,
    architecture_decisions: list[str] | None = None,
    assumptions: list[str] | None = None,
    out_of_scope_requirements: list[str] | None = None,
    overall_acceptance_criteria: list[str] | None = None,
    phases: list[dict[str, Any]] | None = None,
    idempotency_key: str | None = None,
    auto_validate: bool = False,
) -> dict[str, Any]:
    proj = pstore.get_project(con, project_id)

    if idempotency_key:
        existing = con.execute(
            "SELECT * FROM project_plans WHERE project_id=? AND idempotency_key=?",
            (project_id, idempotency_key),
        ).fetchone()
        if existing:
            return {"duplicate": True, "plan": _serialize_plan(con, existing)}

    max_ver = con.execute(
        "SELECT COALESCE(MAX(version), 0) FROM project_plans WHERE project_id=?",
        (project_id,),
    ).fetchone()[0]
    next_ver = int(max_ver) + 1

    plan_id = str(uuid.uuid4())
    ts = _now()
    reqs_text = (project_requirements if project_requirements is not None else proj["finalized_requirements"] or proj["original_requirements"]).strip()
    norm_reqs = _normalize_requirements(functional_requirements, non_functional_requirements)
    roadmap = _normalize_roadmap(phases)
    total_phases = len(roadmap)
    total_modules = sum(len(p.get("modules") or []) for p in roadmap)
    graph, _ = build_and_validate_dependency_graph(con, project_id, roadmap)

    func_reqs = [r for r in norm_reqs if r["category"] != "non_functional"]
    nonfunc_reqs = [r for r in norm_reqs if r["category"] == "non_functional"]

    con.execute(
        """
        INSERT INTO project_plans(
            id, project_id, version, idempotency_key, project_requirements,
            functional_requirements_json, non_functional_requirements_json,
            technical_constraints_json, architecture_decisions_json,
            assumptions_json, out_of_scope_json, overall_acceptance_criteria_json,
            roadmap_json, dependency_graph_json, total_phases, total_modules,
            status, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            plan_id,
            project_id,
            next_ver,
            idempotency_key,
            reqs_text,
            _dumps(func_reqs),
            _dumps(nonfunc_reqs),
            _dumps(technical_constraints or []),
            _dumps(architecture_decisions or []),
            _dumps(assumptions or []),
            _dumps(out_of_scope_requirements or []),
            _dumps(overall_acceptance_criteria or []),
            _dumps(roadmap),
            _dumps(graph),
            total_phases,
            total_modules,
            PlanStatus.DRAFT.value,
            ts,
            ts,
        ),
    )

    _sync_requirements(
        con,
        project_id=project_id,
        plan_id=plan_id,
        requirements=norm_reqs,
        roadmap=roadmap,
        timestamp=ts,
    )

    # Generating/creating a plan moves project to planning (never ready/running without approval).
    if proj["status"] == ProjectStatus.DRAFT.value:
        con.execute(
            "UPDATE projects SET status=?, updated_at=? WHERE id=?",
            (ProjectStatus.PLANNING.value, ts, project_id),
        )

    pstore.record_project_event(
        con,
        project_id,
        "plan_created",
        {"plan_id": plan_id, "version": next_ver, "total_phases": total_phases, "total_modules": total_modules},
        timestamp=ts,
    )

    if auto_validate:
        validate_plan(con, plan_id)

    return {"duplicate": False, "plan": get_plan(con, plan_id)}


def get_plan(con: sqlite3.Connection, plan_id: str) -> dict[str, Any]:
    row = con.execute("SELECT * FROM project_plans WHERE id=?", (plan_id,)).fetchone()
    if not row:
        raise pstore.NotFoundError(f"Plan '{plan_id}' not found.")
    return _serialize_plan(con, row)


def get_latest_plan(con: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    pstore.get_project(con, project_id)
    row = con.execute(
        "SELECT * FROM project_plans WHERE project_id=? ORDER BY version DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if not row:
        raise pstore.NotFoundError(f"No plans found for project '{project_id}'.")
    return _serialize_plan(con, row)


def list_plan_versions(con: sqlite3.Connection, project_id: str) -> list[dict[str, Any]]:
    pstore.get_project(con, project_id)
    rows = con.execute(
        "SELECT * FROM project_plans WHERE project_id=? ORDER BY version ASC",
        (project_id,),
    ).fetchall()
    return [_serialize_plan(con, r) for r in rows]


def update_draft_plan(
    con: sqlite3.Connection,
    plan_id: str,
    *,
    project_requirements: str | None = None,
    functional_requirements: list[Any] | None = None,
    non_functional_requirements: list[Any] | None = None,
    technical_constraints: list[str] | None = None,
    architecture_decisions: list[str] | None = None,
    assumptions: list[str] | None = None,
    out_of_scope_requirements: list[str] | None = None,
    overall_acceptance_criteria: list[str] | None = None,
    phases: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    row = con.execute("SELECT * FROM project_plans WHERE id=?", (plan_id,)).fetchone()
    if not row:
        raise pstore.NotFoundError(f"Plan '{plan_id}' not found.")

    if row["status"] in (PlanStatus.APPROVED.value, PlanStatus.SUPERSEDED.value):
        raise pstore.ConflictError(
            f"Cannot modify plan '{plan_id}' in '{row['status']}' status. Create a revised plan version instead."
        )

    ts = _now()
    existing_func = _loads(row["functional_requirements_json"], [])
    existing_nonfunc = _loads(row["non_functional_requirements_json"], [])
    norm_reqs = _normalize_requirements(
        functional_requirements if functional_requirements is not None else existing_func,
        non_functional_requirements if non_functional_requirements is not None else existing_nonfunc,
    )
    func_reqs = [r for r in norm_reqs if r["category"] != "non_functional"]
    nonfunc_reqs = [r for r in norm_reqs if r["category"] == "non_functional"]

    roadmap = _normalize_roadmap(phases) if phases is not None else _loads(row["roadmap_json"], [])
    total_phases = len(roadmap)
    total_modules = sum(len(p.get("modules") or []) for p in roadmap)
    graph, _ = build_and_validate_dependency_graph(con, row["project_id"], roadmap)

    con.execute(
        """
        UPDATE project_plans
        SET project_requirements=?,
            functional_requirements_json=?,
            non_functional_requirements_json=?,
            technical_constraints_json=?,
            architecture_decisions_json=?,
            assumptions_json=?,
            out_of_scope_json=?,
            overall_acceptance_criteria_json=?,
            roadmap_json=?,
            dependency_graph_json=?,
            validation_result_json=NULL,
            total_phases=?,
            total_modules=?,
            status=?,
            updated_at=?
        WHERE id=?
        """,
        (
            project_requirements if project_requirements is not None else row["project_requirements"],
            _dumps(func_reqs),
            _dumps(nonfunc_reqs),
            _dumps(technical_constraints) if technical_constraints is not None else row["technical_constraints_json"],
            _dumps(architecture_decisions) if architecture_decisions is not None else row["architecture_decisions_json"],
            _dumps(assumptions) if assumptions is not None else row["assumptions_json"],
            _dumps(out_of_scope_requirements) if out_of_scope_requirements is not None else row["out_of_scope_json"],
            _dumps(overall_acceptance_criteria) if overall_acceptance_criteria is not None else row["overall_acceptance_criteria_json"],
            _dumps(roadmap),
            _dumps(graph),
            total_phases,
            total_modules,
            PlanStatus.DRAFT.value,
            ts,
            plan_id,
        ),
    )

    _sync_requirements(
        con,
        project_id=row["project_id"],
        plan_id=plan_id,
        requirements=norm_reqs,
        roadmap=roadmap,
        timestamp=ts,
    )

    pstore.record_project_event(
        con,
        row["project_id"],
        "plan_updated",
        {"plan_id": plan_id, "version": row["version"]},
        timestamp=ts,
    )
    return get_plan(con, plan_id)


def create_revised_plan(
    con: sqlite3.Connection,
    base_plan_id: str,
    *,
    project_requirements: str | None = None,
    functional_requirements: list[Any] | None = None,
    non_functional_requirements: list[Any] | None = None,
    technical_constraints: list[str] | None = None,
    architecture_decisions: list[str] | None = None,
    assumptions: list[str] | None = None,
    out_of_scope_requirements: list[str] | None = None,
    overall_acceptance_criteria: list[str] | None = None,
    phases: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    base = get_plan(con, base_plan_id)
    res = create_plan(
        con,
        base["project_id"],
        project_requirements=project_requirements if project_requirements is not None else base["project_requirements"],
        functional_requirements=functional_requirements if functional_requirements is not None else base["functional_requirements"],
        non_functional_requirements=non_functional_requirements if non_functional_requirements is not None else base["non_functional_requirements"],
        technical_constraints=technical_constraints if technical_constraints is not None else base["technical_constraints"],
        architecture_decisions=architecture_decisions if architecture_decisions is not None else base["architecture_decisions"],
        assumptions=assumptions if assumptions is not None else base["assumptions"],
        out_of_scope_requirements=out_of_scope_requirements if out_of_scope_requirements is not None else base["out_of_scope_requirements"],
        overall_acceptance_criteria=overall_acceptance_criteria if overall_acceptance_criteria is not None else base["overall_acceptance_criteria"],
        phases=phases if phases is not None else base["phases"],
    )
    return res["plan"]


def _materialize_plan_to_lifecycle(
    con: sqlite3.Connection,
    project_id: str,
    plan_id: str,
    roadmap: list[dict[str, Any]],
    timestamp: float,
) -> None:
    """Materialize an approved plan's phases, modules, and dependencies into Phase 1 lifecycle tables."""
    # Map phase_number -> phase_id, and "P{p}.M{m}" -> module_id
    phase_id_by_num: dict[int, str] = {}
    phase_id_by_name: dict[str, str] = {}

    for p in roadmap:
        pnum = p["phase_number"]
        existing_p = con.execute(
            "SELECT * FROM phases WHERE project_id=? AND phase_number=?",
            (project_id, pnum),
        ).fetchone()
        if existing_p:
            pid = existing_p["id"]
            if existing_p["status"] == PhaseStatus.PLANNED.value:
                con.execute(
                    """
                    UPDATE phases
                    SET name=?, description=?, objectives_json=?, acceptance_criteria_json=?,
                        scope=?, expected_outcomes_json=?, estimated_complexity=?, plan_id=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        p["name"],
                        p["description"],
                        _dumps(p["objectives"]),
                        _dumps(p["acceptance_criteria"]),
                        p["scope"],
                        _dumps(p["expected_outcomes"]),
                        p["estimated_complexity"],
                        plan_id,
                        timestamp,
                        pid,
                    ),
                )
        else:
            pid = str(uuid.uuid4())
            con.execute(
                """
                INSERT INTO phases(
                    id, project_id, phase_number, name, description, objectives_json,
                    acceptance_criteria_json, status, scope, expected_outcomes_json,
                    estimated_complexity, plan_id, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    pid,
                    project_id,
                    pnum,
                    p["name"],
                    p["description"],
                    _dumps(p["objectives"]),
                    _dumps(p["acceptance_criteria"]),
                    PhaseStatus.PLANNED.value,
                    p["scope"],
                    _dumps(p["expected_outcomes"]),
                    p["estimated_complexity"],
                    plan_id,
                    timestamp,
                    timestamp,
                ),
            )
        phase_id_by_num[pnum] = pid
        phase_id_by_name[p["name"]] = pid
        phase_id_by_name[f"P{pnum}"] = pid
        phase_id_by_name[str(pnum)] = pid
        phase_id_by_name[f"phase:{pnum}"] = pid

    # Wire phase dependencies
    for p in roadmap:
        pid = phase_id_by_num[p["phase_number"]]
        for raw_dep in p.get("dependencies") or []:
            dep_id = phase_id_by_name.get(str(raw_dep).strip(), str(raw_dep).strip())
            if dep_id != pid and con.execute("SELECT 1 FROM phases WHERE id=? AND project_id=?", (dep_id, project_id)).fetchone():
                con.execute(
                    "INSERT OR IGNORE INTO phase_dependencies(phase_id, depends_on_phase_id) VALUES(?,?)",
                    (pid, dep_id),
                )

    # Materialize modules (never silently overwrite an active/in-flight/completed module!)
    in_flight_or_done = {s.value for s in ACTIVE_IN_FLIGHT_MODULE_STATES} | {ModuleState.COMPLETED.value}
    mod_id_by_key: dict[str, str] = {}

    for p in roadmap:
        pnum = p["phase_number"]
        pid = phase_id_by_num[pnum]
        for m in p.get("modules") or []:
            mnum = m["module_number"]
            existing_m = con.execute(
                "SELECT * FROM modules WHERE phase_id=? AND module_number=?",
                (pid, mnum),
            ).fetchone()
            if existing_m:
                mid = existing_m["id"]
                if existing_m["status"] not in in_flight_or_done:
                    con.execute(
                        """
                        UPDATE modules
                        SET name=?, description=?, implementation_objectives_json=?,
                            technical_requirements_json=?, acceptance_criteria_json=?,
                            expected_deliverables_json=?, testing_requirements_json=?,
                            technical_specifications_json=?, affected_components_json=?,
                            prerequisites_json=?, completion_conditions_json=?,
                            technical_justification=?, plan_id=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            m["name"],
                            m["description"],
                            _dumps(m["implementation_objectives"]),
                            _dumps(m["technical_requirements"]),
                            _dumps(m["acceptance_criteria"]),
                            _dumps(m["expected_deliverables"]),
                            _dumps(m["testing_requirements"]),
                            _dumps(m["technical_specifications"]),
                            _dumps(m["affected_components"]),
                            _dumps(m["prerequisites"]),
                            _dumps(m["completion_conditions"]),
                            m["technical_justification"],
                            plan_id,
                            timestamp,
                            mid,
                        ),
                    )
            else:
                mid = str(uuid.uuid4())
                con.execute(
                    """
                    INSERT INTO modules(
                        id, project_id, phase_id, module_number, name, description,
                        implementation_objectives_json, technical_requirements_json,
                        acceptance_criteria_json, expected_deliverables_json,
                        testing_requirements_json, status,
                        technical_specifications_json, affected_components_json,
                        prerequisites_json, completion_conditions_json,
                        technical_justification, plan_id, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        mid,
                        project_id,
                        pid,
                        mnum,
                        m["name"],
                        m["description"],
                        _dumps(m["implementation_objectives"]),
                        _dumps(m["technical_requirements"]),
                        _dumps(m["acceptance_criteria"]),
                        _dumps(m["expected_deliverables"]),
                        _dumps(m["testing_requirements"]),
                        ModuleState.PLANNED.value,
                        _dumps(m["technical_specifications"]),
                        _dumps(m["affected_components"]),
                        _dumps(m["prerequisites"]),
                        _dumps(m["completion_conditions"]),
                        m["technical_justification"],
                        plan_id,
                        timestamp,
                        timestamp,
                    ),
                )
            mod_id_by_key[f"P{pnum}.M{mnum}"] = mid
            mod_id_by_key[f"{pnum}.{mnum}"] = mid
            mod_id_by_key[f"{pnum}:{mnum}"] = mid
            mod_id_by_key[m["name"]] = mid

    # Wire module dependencies
    for p in roadmap:
        pnum = p["phase_number"]
        for m in p.get("modules") or []:
            mid = mod_id_by_key[f"P{pnum}.M{m['module_number']}"]
            for raw_dep in m.get("dependencies") or []:
                dep_id = mod_id_by_key.get(str(raw_dep).strip(), str(raw_dep).strip())
                if dep_id != mid and con.execute("SELECT 1 FROM modules WHERE id=? AND project_id=?", (dep_id, project_id)).fetchone():
                    con.execute(
                        "INSERT OR IGNORE INTO module_dependencies(module_id, depends_on_module_id) VALUES(?,?)",
                        (mid, dep_id),
                    )

    phase_count = con.execute("SELECT COUNT(*) FROM phases WHERE project_id=?", (project_id,)).fetchone()[0]
    module_count = con.execute("SELECT COUNT(*) FROM modules WHERE project_id=?", (project_id,)).fetchone()[0]
    con.execute(
        "UPDATE projects SET total_phases=?, total_modules=?, updated_at=? WHERE id=?",
        (phase_count, module_count, timestamp, project_id),
    )


def approve_plan(
    con: sqlite3.Connection,
    plan_id: str,
    *,
    approved_by: str = "user",
) -> dict[str, Any]:
    row = con.execute("SELECT * FROM project_plans WHERE id=?", (plan_id,)).fetchone()
    if not row:
        raise pstore.NotFoundError(f"Plan '{plan_id}' not found.")

    # Idempotent replay if already approved
    if row["status"] == PlanStatus.APPROVED.value:
        return {"duplicate": True, "plan": _serialize_plan(con, row)}

    if row["status"] == PlanStatus.SUPERSEDED.value:
        raise pstore.ConflictError(f"Plan '{plan_id}' is superseded and cannot be approved.")

    # Validate before approval
    validation = validate_plan(con, plan_id)
    if not validation["valid"]:
        raise pstore.ConflictError(
            f"Plan '{plan_id}' failed validation and cannot be approved: {'; '.join(validation['errors'])}"
        )

    refreshed = con.execute("SELECT * FROM project_plans WHERE id=?", (plan_id,)).fetchone()
    validate_plan_transition(refreshed["status"], PlanStatus.APPROVED.value)

    ts = _now()
    # Supersede any prior approved plan for this project
    con.execute(
        "UPDATE project_plans SET status=?, updated_at=? WHERE project_id=? AND status=? AND id!=?",
        (PlanStatus.SUPERSEDED.value, ts, row["project_id"], PlanStatus.APPROVED.value, plan_id),
    )

    con.execute(
        "UPDATE project_plans SET status=?, approved_by=?, approved_at=?, updated_at=? WHERE id=?",
        (PlanStatus.APPROVED.value, approved_by, ts, ts, plan_id),
    )

    roadmap = _loads(refreshed["roadmap_json"], [])
    _materialize_plan_to_lifecycle(con, row["project_id"], plan_id, roadmap, ts)

    proj = con.execute("SELECT status FROM projects WHERE id=?", (row["project_id"],)).fetchone()
    if proj and proj["status"] in (ProjectStatus.DRAFT.value, ProjectStatus.PLANNING.value):
        con.execute(
            "UPDATE projects SET status=?, updated_at=? WHERE id=?",
            (ProjectStatus.READY.value, ts, row["project_id"]),
        )

    pstore.record_project_event(
        con,
        row["project_id"],
        "plan_approved",
        {"plan_id": plan_id, "version": row["version"], "approved_by": approved_by},
        actor=approved_by,
        timestamp=ts,
    )
    return {"duplicate": False, "plan": get_plan(con, plan_id)}


def reject_plan(
    con: sqlite3.Connection,
    plan_id: str,
    *,
    reason: str = "Rejected by user",
    actor: str = "user",
) -> dict[str, Any]:
    row = con.execute("SELECT * FROM project_plans WHERE id=?", (plan_id,)).fetchone()
    if not row:
        raise pstore.NotFoundError(f"Plan '{plan_id}' not found.")

    validate_plan_transition(row["status"], PlanStatus.REJECTED.value)
    ts = _now()
    con.execute(
        "UPDATE project_plans SET status=?, rejection_reason=?, updated_at=? WHERE id=?",
        (PlanStatus.REJECTED.value, reason, ts, plan_id),
    )
    pstore.record_project_event(
        con,
        row["project_id"],
        "plan_rejected",
        {"plan_id": plan_id, "version": row["version"], "reason": reason},
        actor=actor,
        timestamp=ts,
    )
    return get_plan(con, plan_id)

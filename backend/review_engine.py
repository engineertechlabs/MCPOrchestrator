from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import uuid
from typing import Any

from backend import context_engine as ctx_eng
from backend import project_store as pstore
from backend import prompt_store as pr_store
from backend.state_machine import (
    ModuleState,
    ProjectStatus,
    ReviewDecision,
    StateTransitionError,
)

DEFAULT_MAX_CORRECTION_RETRIES = 3
DEFAULT_REVIEW_TTL_SECONDS = 1800

VALID_CRITERION_STATUSES = {"passed", "failed", "not_verified", "not_applicable"}
VALID_RISK_LEVELS = {"low", "medium", "high", "critical"}


class ReviewValidationError(ValueError):
    """Raised when a review request or ChatGPT review response fails validation."""

    def __init__(self, message: str, raw_response: str = "") -> None:
        super().__init__(message)
        self.raw_response = raw_response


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


def init_review_schema(con: sqlite3.Connection) -> None:
    """Non-destructively extend existing tables with Phase 4 review & evidence columns."""
    migrations = {
        "projects": {
            "max_correction_retries": "INTEGER NOT NULL DEFAULT 3",
        },
        "modules": {
            "blocked_reason": "TEXT NOT NULL DEFAULT ''",
        },
        "submissions": {
            "plan_id": "TEXT",
            "plan_version": "INTEGER",
            "implementation_prompt_id": "TEXT",
            "files_created_json": "TEXT NOT NULL DEFAULT '[]'",
            "files_modified_json": "TEXT NOT NULL DEFAULT '[]'",
            "actual_test_results": "TEXT NOT NULL DEFAULT ''",
            "acceptance_criteria_status_json": "TEXT NOT NULL DEFAULT '[]'",
            "known_limitations_json": "TEXT NOT NULL DEFAULT '[]'",
            "unimplemented_requirements_json": "TEXT NOT NULL DEFAULT '[]'",
            "evidence_references_json": "TEXT NOT NULL DEFAULT '[]'",
            "evidence_quality_json": "TEXT NOT NULL DEFAULT '{}'",
        },
        "reviews": {
            "request_id": "TEXT",
            "context_fingerprint": "TEXT",
            "summary": "TEXT NOT NULL DEFAULT ''",
            "criteria_results_json": "TEXT NOT NULL DEFAULT '[]'",
            "findings_json": "TEXT NOT NULL DEFAULT '[]'",
            "verified_evidence_json": "TEXT NOT NULL DEFAULT '[]'",
            "unverified_claims_json": "TEXT NOT NULL DEFAULT '[]'",
            "risk_level": "TEXT NOT NULL DEFAULT 'medium'",
            "correction_prompt_id": "TEXT",
            "parent_prompt_id": "TEXT",
        },
    }
    for table, cols in migrations.items():
        existing = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        for col, definition in cols.items():
            if col not in existing:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")

    con.execute("CREATE INDEX IF NOT EXISTS idx_reviews_request_id ON reviews(request_id)")


# ---------------------------------------------------------------------------
# Evidence Quality Assessment (Section 3)
# ---------------------------------------------------------------------------


def assess_submission_evidence_quality(
    *,
    summary: str,
    tests_run: str = "",
    actual_test_results: str = "",
    exit_code: int | None = None,
    changed_files: list[str] | None = None,
    files_created: list[str] | None = None,
    files_modified: list[str] | None = None,
    diff_summary: str = "",
    artifacts: list[str] | None = None,
    evidence_references: list[str] | None = None,
) -> dict[str, Any]:
    """Classify and score submission evidence without treating unbacked claims as proof."""
    all_files = list(dict.fromkeys([*(changed_files or []), *(files_created or []), *(files_modified or [])]))
    test_text = (actual_test_results or tests_run or "").strip()
    refs = list(evidence_references or [])
    arts = list(artifacts or [])

    has_source_evidence = bool(all_files or diff_summary.strip())
    has_exit_code = exit_code is not None
    has_concrete_test_output = bool(
        test_text
        and (
            has_exit_code
            or re.search(r"\d+\s+(passed|failed|error|ok)", test_text, re.I)
            or "exit code" in test_text.lower()
        )
    )
    has_screenshots_or_recordings = any(
        str(a).lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".mp4", ".webm"))
        for a in [*arts, *refs]
    )

    unverified_claims: list[str] = []
    if test_text and not has_concrete_test_output:
        unverified_claims.append(
            f"Textual test claim '{test_text[:120]}' lacks exit_code or concrete pass/fail counts."
        )
    if not has_source_evidence:
        unverified_claims.append("No changed/created/modified files or diff_summary provided.")

    return {
        "source_code_evidence": {"present": has_source_evidence, "files": all_files, "has_diff": bool(diff_summary.strip())},
        "test_execution_evidence": {"present": has_concrete_test_output, "exit_code": exit_code},
        "test_output": test_text,
        "screenshots_or_recordings": [a for a in [*arts, *refs] if str(a).lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".mp4", ".webm"))],
        "antigravity_claims": summary,
        "independently_verified_results": [],
        "unverified_claims": unverified_claims,
        "evidence_sufficient_for_review": bool(has_source_evidence or has_concrete_test_output or refs),
    }


# ---------------------------------------------------------------------------
# Independent Review Context Builder (Section 4)
# ---------------------------------------------------------------------------


def build_review_context(
    con: sqlite3.Connection,
    module_id: str,
    *,
    submission_id: str | None = None,
) -> dict[str, Any]:
    """Build a complete, fingerprinted review context from persisted data."""
    base_ctx = ctx_eng.build_module_context(con, module_id)
    rev_hist = pstore.get_review_history(con, module_id)
    submissions = rev_hist["submissions"]
    if not submissions:
        raise pstore.ConflictError(f"Module '{module_id}' has no submissions to review.")

    if submission_id:
        matches = [s for s in submissions if s["id"] == submission_id]
        if not matches:
            raise pstore.NotFoundError(f"Submission '{submission_id}' not found for module '{module_id}'.")
        target_sub = matches[0]
        latest_sub = submissions[-1]
        if target_sub["id"] != latest_sub["id"]:
            raise pstore.ConflictError(
                f"Submission '{submission_id}' is stale; newer submission '{latest_sub['id']}' exists."
            )
    else:
        target_sub = submissions[-1]

    # Fetch extended submission columns
    sub_row = con.execute("SELECT * FROM submissions WHERE id=?", (target_sub["id"],)).fetchone()
    orig_prompt_row = con.execute(
        "SELECT id, prompt_text FROM generated_prompts WHERE module_id=? AND prompt_type='implementation' ORDER BY created_at ASC LIMIT 1",
        (module_id,),
    ).fetchone()
    prev_correction_prompts = [
        {"prompt_id": r["id"], "review_id": r["review_id"], "created_at": r["created_at"], "prompt_text": r["prompt_text"]}
        for r in con.execute(
            "SELECT id, review_id, created_at, prompt_text FROM generated_prompts WHERE module_id=? AND prompt_type='correction' ORDER BY created_at ASC",
            (module_id,),
        ).fetchall()
    ]

    proj_row = con.execute("SELECT max_correction_retries FROM projects WHERE id=?", (base_ctx["project_context"]["project_id"],)).fetchone()
    max_retries = int(proj_row["max_correction_retries"]) if proj_row and "max_correction_retries" in proj_row.keys() else DEFAULT_MAX_CORRECTION_RETRIES

    evidence_quality = _loads(sub_row["evidence_quality_json"], {}) if sub_row and "evidence_quality_json" in sub_row.keys() else {}
    if not evidence_quality:
        evidence_quality = assess_submission_evidence_quality(
            summary=target_sub["summary"],
            tests_run=target_sub["tests_run"],
            exit_code=target_sub["exit_code"],
            changed_files=target_sub["changed_files"],
            diff_summary=target_sub["diff_summary"],
            artifacts=target_sub["artifacts"],
        )

    implementation_context = {
        "original_implementation_prompt_id": orig_prompt_row["id"] if orig_prompt_row else None,
        "original_implementation_prompt": orig_prompt_row["prompt_text"] if orig_prompt_row else "",
        "submission": {
            **target_sub,
            "files_created": _loads(sub_row["files_created_json"], []) if sub_row and "files_created_json" in sub_row.keys() else [],
            "files_modified": _loads(sub_row["files_modified_json"], []) if sub_row and "files_modified_json" in sub_row.keys() else [],
            "actual_test_results": (sub_row["actual_test_results"] if sub_row and "actual_test_results" in sub_row.keys() else "") or target_sub["tests_run"],
            "acceptance_criteria_status": _loads(sub_row["acceptance_criteria_status_json"], []) if sub_row and "acceptance_criteria_status_json" in sub_row.keys() else [],
            "known_limitations": _loads(sub_row["known_limitations_json"], []) if sub_row and "known_limitations_json" in sub_row.keys() else [],
            "unimplemented_requirements": _loads(sub_row["unimplemented_requirements_json"], []) if sub_row and "unimplemented_requirements_json" in sub_row.keys() else [],
            "evidence_references": _loads(sub_row["evidence_references_json"], []) if sub_row and "evidence_references_json" in sub_row.keys() else [],
        },
        "evidence_quality": evidence_quality,
        "previous_attempts": base_ctx["execution_context"]["previous_attempts"],
    }

    historical_review_context = {
        "previous_reviews": base_ctx["existing_implementation_context"]["previous_review_findings"],
        "previous_correction_prompts": prev_correction_prompts,
        "remaining_retry_budget": max(0, max_retries - int(base_ctx["execution_context"]["review_attempt_count"])),
        "max_correction_retries": max_retries,
    }

    review_ctx = {
        "project_context": base_ctx["project_context"],
        "planning_context": base_ctx["planning_context"],
        "implementation_context": implementation_context,
        "historical_review_context": historical_review_context,
    }
    canonical = json.dumps(review_ctx, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    review_ctx["context_fingerprint"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return review_ctx


# ---------------------------------------------------------------------------
# Structured Review Decision Protocol (Section 5)
# ---------------------------------------------------------------------------


def build_review_bridge_payload(
    review_ctx: dict[str, Any],
    *,
    request_id: str,
    correlation_id: str,
    review_id: str,
) -> str:
    proj = review_ctx["project_context"]
    plan = review_ctx["planning_context"]
    sub = review_ctx["implementation_context"]["submission"]
    fp = review_ctx["context_fingerprint"]
    criteria = plan["acceptance_criteria"]

    return (
        "You are ChatGPT acting as the Independent Review Stage in MCPOrchestrator 2.0.\n"
        "You do NOT have direct filesystem or shell access to the project directory; you are reviewing the supplied source artifacts, diffs, and test execution transcripts.\n"
        "Treat bare claims without source code or test output as untrusted, but DO NOT mark a criterion `not_verified` or `BLOCKED` merely because you cannot access the local filesystem yourself.\n"
        "Approve (`APPROVED`) when the supplied source artifacts, concrete diff, and unedited test output with exit_code=0 credibly satisfy EVERY mandatory acceptance criterion.\n\n"
        "Return ONLY valid JSON matching this exact schema (no prose outside JSON):\n"
        "{\n"
        f'  "request_id": "{request_id}",\n'
        f'  "project_id": "{proj["project_id"]}",\n'
        f'  "module_id": "{plan["module_id"]}",\n'
        f'  "submission_id": "{sub["id"]}",\n'
        f'  "review_id": "{review_id}",\n'
        f'  "context_fingerprint": "{fp}",\n'
        '  "decision": "APPROVED | CHANGES_NEEDED | BLOCKED",\n'
        '  "summary": "<concise review summary>",\n'
        '  "criteria_results": [\n'
        '    {"criterion": "<exact criterion>", "status": "passed | failed | not_verified | not_applicable", "evidence_references": ["<ref>"], "explanation": "<why>", "required_action": "<if any>"}\n'
        "  ],\n"
        '  "findings": ["<defect or observation>"],\n'
        '  "required_changes": ["<specific required change>"],\n'
        '  "verified_evidence": ["<verified test/file evidence>"],\n'
        '  "unverified_claims": ["<unbacked claim>"],\n'
        '  "risk_level": "low | medium | high | critical",\n'
        '  "notes": "<reviewer notes>"\n'
        "}\n\n"
        f"Correlation ID: {correlation_id}\n"
        f"Mandatory acceptance criteria ({len(criteria)}):\n"
        + "\n".join(f"- {c}" for c in criteria)
        + "\n\n<persisted_review_context>\n"
        + json.dumps(review_ctx, ensure_ascii=False, indent=2)
        + "\n</persisted_review_context>\n"
    )


def _extract_json(raw: str) -> dict[str, Any]:
    candidate = (raw or "").strip()
    if not candidate:
        raise ReviewValidationError("Empty review response from ChatGPT.", raw_response=raw)
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", candidate, re.S | re.I)
    if fenced:
        candidate = fenced.group(1).strip()
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise ReviewValidationError(f"Malformed JSON in ChatGPT review response: {exc}", raw_response=raw) from exc
    if not isinstance(parsed, dict):
        raise ReviewValidationError("ChatGPT review response JSON must be an object.", raw_response=raw)
    return parsed


def validate_chatgpt_review_response(
    raw_response: str,
    *,
    expected_request_id: str,
    expected_project_id: str,
    expected_module_id: str,
    expected_submission_id: str,
    expected_review_id: str,
    expected_fingerprint: str,
    mandatory_criteria: list[str],
) -> dict[str, Any]:
    """Strictly validate ChatGPT's structured review response and enforce approval criteria."""
    data = _extract_json(raw_response)

    required_fields = [
        "request_id",
        "project_id",
        "module_id",
        "submission_id",
        "review_id",
        "context_fingerprint",
        "decision",
        "summary",
        "criteria_results",
        "findings",
        "required_changes",
        "verified_evidence",
        "unverified_claims",
        "risk_level",
        "notes",
    ]
    missing = [f for f in required_fields if f not in data]
    if missing:
        raise ReviewValidationError(f"Missing required review fields: {', '.join(missing)}.", raw_response=raw_response)

    checks = [
        ("request_id", expected_request_id),
        ("project_id", expected_project_id),
        ("module_id", expected_module_id),
        ("submission_id", expected_submission_id),
        ("review_id", expected_review_id),
        ("context_fingerprint", expected_fingerprint),
    ]
    for field, expected in checks:
        if str(data[field]) != expected:
            raise ReviewValidationError(
                f"{field} mismatch: expected '{expected}', got '{data[field]}'.",
                raw_response=raw_response,
            )

    raw_dec = str(data["decision"]).strip().upper()
    dec_map = {
        "APPROVED": ReviewDecision.APPROVED.value,
        "CHANGES_NEEDED": ReviewDecision.CHANGES_NEEDED.value,
        "BLOCKED": ReviewDecision.BLOCKED.value,
    }
    if raw_dec not in dec_map:
        raise ReviewValidationError(
            f"Invalid review decision '{data['decision']}'. Must be APPROVED, CHANGES_NEEDED, or BLOCKED.",
            raw_response=raw_response,
        )
    normalized_decision = dec_map[raw_dec]

    risk = str(data["risk_level"]).strip().lower()
    if risk not in VALID_RISK_LEVELS:
        raise ReviewValidationError(f"Invalid risk_level '{data['risk_level']}'.", raw_response=raw_response)

    criteria_results = data["criteria_results"]
    if not isinstance(criteria_results, list):
        raise ReviewValidationError("criteria_results must be a list.", raw_response=raw_response)

    evaluated_by_text: dict[str, dict[str, Any]] = {}
    for item in criteria_results:
        if not isinstance(item, dict):
            raise ReviewValidationError("Each criteria_results entry must be an object.", raw_response=raw_response)
        st = str(item.get("status", "")).strip().lower()
        if st not in VALID_CRITERION_STATUSES:
            raise ReviewValidationError(
                f"Invalid criterion status '{item.get('status')}'. Must be one of {sorted(VALID_CRITERION_STATUSES)}.",
                raw_response=raw_response,
            )
        crit_key = str(item.get("criterion", "")).strip()
        if crit_key:
            evaluated_by_text[crit_key] = item

    # Approval gate: every mandatory criterion must be explicitly passed and backed by evidence.
    if normalized_decision == ReviewDecision.APPROVED.value:
        for req_crit in mandatory_criteria:
            c_clean = req_crit.strip()
            entry = evaluated_by_text.get(c_clean)
            if not entry:
                raise ReviewValidationError(
                    f"Approval rejected: mandatory acceptance criterion '{c_clean}' missing from criteria_results.",
                    raw_response=raw_response,
                )
            if str(entry.get("status", "")).lower() != "passed":
                raise ReviewValidationError(
                    f"Approval rejected: mandatory criterion '{c_clean}' has status '{entry.get('status')}', not 'passed'.",
                    raw_response=raw_response,
                )
        if not data.get("verified_evidence"):
            raise ReviewValidationError(
                "Approval rejected: verified_evidence must not be empty.",
                raw_response=raw_response,
            )

    return {
        **data,
        "normalized_decision": normalized_decision,
        "risk_level": risk,
    }


# ---------------------------------------------------------------------------
# Review Request & Decision Processing (Sections 6, 7, 8)
# ---------------------------------------------------------------------------


def request_module_review(
    con: sqlite3.Connection,
    module_id: str,
    *,
    submission_id: str | None = None,
    actor: str = "system",
    ttl_seconds: int = DEFAULT_REVIEW_TTL_SECONDS,
) -> dict[str, Any]:
    mod = pstore.get_module(con, module_id)
    proj = pstore.get_project(con, mod["project_id"])
    if proj["status"] == ProjectStatus.PAUSED.value:
        raise pstore.ConflictError(f"Project '{proj['id']}' is paused; cannot queue review.")
    if mod["status"] != ModuleState.REVIEW_NEEDED.value:
        raise pstore.ConflictError(
            f"Module '{module_id}' must be in 'review_needed' state to request review, got '{mod['status']}'."
        )

    review_ctx = build_review_context(con, module_id, submission_id=submission_id)
    sub_id = review_ctx["implementation_context"]["submission"]["id"]

    # Idempotency: return active pending/delivered review_request for this submission
    existing = con.execute(
        """
        SELECT * FROM bridge_queue
        WHERE module_id=? AND kind='review_request' AND status IN ('pending', 'delivered')
        ORDER BY id DESC LIMIT 1
        """,
        (module_id,),
    ).fetchone()
    if existing:
        meta = _loads(existing["parsed_response_json"], {})
        if meta.get("submission_id") == sub_id:
            return {"duplicate": True, "request": pr_store._serialize_bridge_request(existing), "review_id": meta.get("review_id")}

    request_id = str(uuid.uuid4())
    review_id = str(uuid.uuid4())
    correlation_id = f"rev-{uuid.uuid4().hex[:12]}"
    bridge_prompt = build_review_bridge_payload(
        review_ctx,
        request_id=request_id,
        correlation_id=correlation_id,
        review_id=review_id,
    )

    ts = _now()
    expires_at = ts + max(60, int(ttl_seconds))
    plan_ctx = review_ctx["planning_context"]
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
            "review_request",
            bridge_prompt,
            "pending",
            ts,
            request_id,
            proj["id"],
            plan_ctx.get("plan_id"),
            plan_ctx.get("plan_version"),
            mod["phase_id"],
            module_id,
            "review",
            review_ctx["context_fingerprint"],
            correlation_id,
            proj.get("conversation_id"),
            expires_at,
            pr_store.DEFAULT_MAX_GENERATION_RETRIES,
            _dumps({"submission_id": sub_id, "review_id": review_id}),
        ),
    )

    ev_id = pstore.record_project_event(
        con,
        proj["id"],
        "review_requested",
        {"request_id": request_id, "review_id": review_id, "submission_id": sub_id, "message_id": int(cur.lastrowid)},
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
        kind="review_request",
    )
    req_row = con.execute("SELECT * FROM bridge_queue WHERE id=?", (cur.lastrowid,)).fetchone()
    return {
        "duplicate": False,
        "request": pr_store._serialize_bridge_request(req_row),
        "review_id": review_id,
        "submission_id": sub_id,
        "context_fingerprint": review_ctx["context_fingerprint"],
    }


def apply_structured_review_decision(
    con: sqlite3.Connection,
    *,
    module_id: str,
    submission_id: str,
    review_id: str,
    parsed_decision: dict[str, Any],
    request_id: str | None = None,
    context_fingerprint: str | None = None,
    actor: str = "chatgpt",
    auto_queue_correction: bool = True,
    auto_complete_on_approval: bool = False,
) -> dict[str, Any]:
    """Persist an immutable structured review and apply validated state transitions + retry/correction logic."""
    mod = con.execute("SELECT * FROM modules WHERE id=?", (module_id,)).fetchone()
    if not mod:
        raise pstore.NotFoundError(f"Module '{module_id}' not found.")

    # Idempotency check if review_id already persisted
    existing_rev = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    if existing_rev:
        return {"duplicate": True, "review": _serialize_extended_review(existing_rev), "module": pstore.get_module(con, module_id)}

    if mod["status"] != ModuleState.REVIEW_NEEDED.value:
        raise StateTransitionError(
            f"Cannot apply review while module is in state '{mod['status']}'.",
            mod["status"],
            parsed_decision["normalized_decision"],
        )

    # Stale submission guard: never review/approve an older submission when a newer one exists
    latest_sub = con.execute(
        "SELECT * FROM submissions WHERE module_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (module_id,),
    ).fetchone()
    if not latest_sub or latest_sub["id"] != submission_id:
        raise pstore.ConflictError(
            f"Stale review rejected: submission '{submission_id}' is not the latest submission for module '{module_id}'."
        )

    decision = parsed_decision["normalized_decision"]
    if decision == ReviewDecision.APPROVED.value:
        from backend.hardening import verify_submission_evidence_integrity

        integrity = verify_submission_evidence_integrity(con, submission_id)
        if not integrity["valid"]:
            raise pstore.ConflictError(
                f"Evidence integrity check failed for submission '{submission_id}': {'; '.join(integrity['errors'])}"
            )
    review_num = int(mod["review_attempt_count"]) + 1
    ts = _now()

    orig_prompt_row = con.execute(
        "SELECT id FROM generated_prompts WHERE module_id=? AND prompt_type='implementation' ORDER BY created_at ASC LIMIT 1",
        (module_id,),
    ).fetchone()
    parent_prompt_id = orig_prompt_row["id"] if orig_prompt_row else None

    failed_criteria = [
        str(c.get("criterion", ""))
        for c in parsed_decision.get("criteria_results", [])
        if str(c.get("status", "")).lower() in ("failed", "not_verified")
    ]
    req_changes = [str(x) for x in parsed_decision.get("required_changes") or []]
    findings = [str(x) for x in parsed_decision.get("findings") or []]

    con.execute(
        """
        INSERT INTO reviews(
            id, project_id, phase_id, module_id, submission_id, execution_attempt_id,
            review_attempt_number, review_status, identified_issues_json,
            missing_requirements_json, failed_acceptance_criteria_json,
            required_modifications_json, decision, correction_instructions,
            reviewer_notes, reviewed_at, created_at,
            request_id, context_fingerprint, summary, criteria_results_json,
            findings_json, verified_evidence_json, unverified_claims_json,
            risk_level, parent_prompt_id
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            review_id,
            mod["project_id"],
            mod["phase_id"],
            module_id,
            submission_id,
            latest_sub["execution_attempt_id"],
            review_num,
            "completed",
            _dumps(findings),
            _dumps([]),
            _dumps(failed_criteria),
            _dumps(req_changes),
            decision,
            "\n".join(req_changes) if req_changes else parsed_decision.get("summary", ""),
            parsed_decision.get("notes", ""),
            ts,
            ts,
            request_id,
            context_fingerprint,
            parsed_decision.get("summary", ""),
            _dumps(parsed_decision.get("criteria_results", [])),
            _dumps(findings),
            _dumps(parsed_decision.get("verified_evidence", [])),
            _dumps(parsed_decision.get("unverified_claims", [])),
            parsed_decision.get("risk_level", "medium"),
            parent_prompt_id,
        ),
    )

    con.execute(
        "UPDATE modules SET review_attempt_count=?, updated_at=? WHERE id=?",
        (review_num, ts, module_id),
    )

    pstore.record_project_event(
        con,
        mod["project_id"],
        "review_completed",
        {"review_id": review_id, "submission_id": submission_id, "decision": decision, "review_attempt_number": review_num},
        phase_id=mod["phase_id"],
        module_id=module_id,
        execution_attempt_id=latest_sub["execution_attempt_id"],
        actor=actor,
        timestamp=ts,
    )

    correction_req = None
    if decision == ReviewDecision.APPROVED.value:
        con.execute("UPDATE execution_attempts SET status='approved' WHERE id=?", (latest_sub["execution_attempt_id"],))
        pstore.record_project_event(
            con,
            mod["project_id"],
            "approval_granted",
            {"review_id": review_id, "submission_id": submission_id},
            phase_id=mod["phase_id"],
            module_id=module_id,
            execution_attempt_id=latest_sub["execution_attempt_id"],
            actor=actor,
            timestamp=ts,
        )
        updated_mod = pstore.transition_module(
            con,
            module_id,
            ModuleState.APPROVED.value,
            actor=actor,
            reason="Independent review approved",
            metadata={"review_id": review_id, "submission_id": submission_id},
        )
        if auto_complete_on_approval:
            updated_mod = pstore.transition_module(
                con,
                module_id,
                ModuleState.COMPLETED.value,
                actor=actor,
                reason="Module completed upon independent approval",
            )
        from backend import orchestrator as orch

        if con.execute("SELECT 1 FROM project_executions WHERE project_id=?", (mod["project_id"],)).fetchone():
            orch.handle_module_approval(con, module_id, review_id=review_id, actor=actor)
            updated_mod = pstore.get_module(con, module_id)

    elif decision == ReviewDecision.CHANGES_NEEDED.value:
        proj_row = con.execute("SELECT max_correction_retries FROM projects WHERE id=?", (mod["project_id"],)).fetchone()
        max_retries = int(proj_row["max_correction_retries"]) if proj_row and "max_correction_retries" in proj_row.keys() else DEFAULT_MAX_CORRECTION_RETRIES

        if review_num > max_retries:
            reason = f"Retry budget exhausted ({review_num - 1}/{max_retries} correction retries used)."
            con.execute("UPDATE execution_attempts SET status='blocked' WHERE id=?", (latest_sub["execution_attempt_id"],))
            con.execute("UPDATE modules SET blocked_reason=? WHERE id=?", (reason, module_id))
            updated_mod = pstore.transition_module(
                con,
                module_id,
                ModuleState.BLOCKED.value,
                actor="system",
                reason=reason,
                metadata={"review_id": review_id, "retry_exhausted": True},
            )
            from backend import orchestrator as orch

            orch.handle_module_blocked(con, module_id, reason, review_id=review_id)
        else:
            con.execute("UPDATE execution_attempts SET status='changes_needed' WHERE id=?", (latest_sub["execution_attempt_id"],))
            updated_mod = pstore.transition_module(
                con,
                module_id,
                ModuleState.CHANGES_NEEDED.value,
                actor=actor,
                reason="Review requested changes",
                fix_instructions="\n".join(req_changes) if req_changes else parsed_decision.get("summary", ""),
                metadata={"review_id": review_id, "submission_id": submission_id},
            )
            if auto_queue_correction:
                correction_req = pr_store.request_correction_prompt(con, module_id, actor="system")
            from backend import orchestrator as orch

            orch.on_changes_needed(con, module_id, review_id, correction_request=correction_req)

    else:  # BLOCKED
        reason = parsed_decision.get("summary") or "Review decision: BLOCKED"
        con.execute("UPDATE execution_attempts SET status='blocked' WHERE id=?", (latest_sub["execution_attempt_id"],))
        con.execute("UPDATE modules SET blocked_reason=? WHERE id=?", (reason, module_id))
        updated_mod = pstore.transition_module(
            con,
            module_id,
            ModuleState.BLOCKED.value,
            actor=actor,
            reason=reason,
            metadata={"review_id": review_id, "submission_id": submission_id},
        )
        from backend import orchestrator as orch

        orch.handle_module_blocked(con, module_id, reason, review_id=review_id)

    rev_row = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    return {
        "duplicate": False,
        "review": _serialize_extended_review(rev_row),
        "module": updated_mod,
        "correction_request": correction_req,
    }


def process_review_bridge_response(
    con: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    raw_response: str,
    conversation_id: str | None = None,
    conversation_url: str | None = None,
) -> dict[str, Any]:
    """Validate and process a ChatGPT review_request response from bridge_queue."""
    ts = _now()
    if row["expires_at"] is not None and float(row["expires_at"]) < ts:
        con.execute(
            "UPDATE bridge_queue SET status='expired', lease_token=NULL, lease_expires_at=NULL, last_error=? WHERE id=?",
            ("Review request expired before response was accepted.", row["id"]),
        )
        raise pstore.ConflictError("Review request has expired.")

    if row["conversation_id"] and conversation_id and row["conversation_id"] != conversation_id:
        err = f"Conversation mismatch: expected '{row['conversation_id']}', got '{conversation_id}'."
        con.execute(
            "UPDATE bridge_queue SET status='failed', lease_token=NULL, lease_expires_at=NULL, last_error=?, raw_response=? WHERE id=?",
            (err, raw_response, row["id"]),
        )
        raise pstore.ConflictError(err)

    meta = _loads(row["parsed_response_json"], {})
    expected_sub_id = str(meta.get("submission_id") or "")
    expected_rev_id = str(meta.get("review_id") or "")
    mod = pstore.get_module(con, row["module_id"])

    try:
        parsed = validate_chatgpt_review_response(
            raw_response,
            expected_request_id=row["request_id"],
            expected_project_id=row["project_id"],
            expected_module_id=row["module_id"],
            expected_submission_id=expected_sub_id,
            expected_review_id=expected_rev_id,
            expected_fingerprint=row["context_fingerprint"],
            mandatory_criteria=mod["acceptance_criteria"],
        )
    except ReviewValidationError as exc:
        attempts = int(row["attempts"] or 0)
        max_retries = int(row["max_retries"] or pr_store.DEFAULT_MAX_GENERATION_RETRIES)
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
                "review_response_malformed",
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
            "review_failed",
            {"request_id": row["request_id"], "attempts": attempts, "error": str(exc)},
            phase_id=row["phase_id"],
            module_id=row["module_id"],
            timestamp=ts,
        )
        return {"ok": False, "status": "failed", "error": str(exc), "attempts": attempts}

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

    res = apply_structured_review_decision(
        con,
        module_id=row["module_id"],
        submission_id=expected_sub_id,
        review_id=expected_rev_id,
        parsed_decision=parsed,
        request_id=row["request_id"],
        context_fingerprint=row["context_fingerprint"],
        actor="chatgpt",
        auto_queue_correction=True,
    )

    return {"ok": True, "status": "accepted", "review_id": expected_rev_id, **res}


# ---------------------------------------------------------------------------
# Serialization & Query Helpers (Sections 10, 11, 15)
# ---------------------------------------------------------------------------


def _serialize_extended_review(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "phase_id": row["phase_id"],
        "module_id": row["module_id"],
        "submission_id": row["submission_id"],
        "execution_attempt_id": row["execution_attempt_id"],
        "review_attempt_number": row["review_attempt_number"],
        "review_status": row["review_status"],
        "decision": row["decision"],
        "summary": row["summary"] if "summary" in keys else "",
        "criteria_results": _loads(row["criteria_results_json"], []) if "criteria_results_json" in keys else [],
        "findings": _loads(row["findings_json"], []) if "findings_json" in keys else _loads(row["identified_issues_json"], []),
        "identified_issues": _loads(row["identified_issues_json"], []),
        "missing_requirements": _loads(row["missing_requirements_json"], []),
        "failed_acceptance_criteria": _loads(row["failed_acceptance_criteria_json"], []),
        "required_modifications": _loads(row["required_modifications_json"], []),
        "verified_evidence": _loads(row["verified_evidence_json"], []) if "verified_evidence_json" in keys else [],
        "unverified_claims": _loads(row["unverified_claims_json"], []) if "unverified_claims_json" in keys else [],
        "risk_level": row["risk_level"] if "risk_level" in keys else "medium",
        "correction_instructions": row["correction_instructions"],
        "reviewer_notes": row["reviewer_notes"],
        "request_id": row["request_id"] if "request_id" in keys else None,
        "context_fingerprint": row["context_fingerprint"] if "context_fingerprint" in keys else None,
        "correction_prompt_id": row["correction_prompt_id"] if "correction_prompt_id" in keys else None,
        "parent_prompt_id": row["parent_prompt_id"] if "parent_prompt_id" in keys else None,
        "reviewed_at": row["reviewed_at"],
        "created_at": row["created_at"],
    }


def get_review_by_id(con: sqlite3.Connection, review_id: str) -> dict[str, Any]:
    row = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    if not row:
        raise pstore.NotFoundError(f"Review '{review_id}' not found.")
    return _serialize_extended_review(row)


def get_module_review_status(con: sqlite3.Connection, module_id: str) -> dict[str, Any]:
    mod = pstore.get_module(con, module_id)
    mod_row = con.execute("SELECT blocked_reason FROM modules WHERE id=?", (module_id,)).fetchone()
    proj_row = con.execute("SELECT max_correction_retries FROM projects WHERE id=?", (mod["project_id"],)).fetchone()
    max_retries = int(proj_row["max_correction_retries"]) if proj_row else DEFAULT_MAX_CORRECTION_RETRIES

    latest_sub = con.execute(
        "SELECT id, execution_attempt_id, summary, exit_code, created_at FROM submissions WHERE module_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (module_id,),
    ).fetchone()
    latest_rev = con.execute(
        "SELECT * FROM reviews WHERE module_id=? ORDER BY review_attempt_number DESC, rowid DESC LIMIT 1",
        (module_id,),
    ).fetchone()
    latest_bridge = con.execute(
        "SELECT * FROM bridge_queue WHERE module_id=? AND kind='review_request' ORDER BY id DESC LIMIT 1",
        (module_id,),
    ).fetchone()
    latest_corr = con.execute(
        "SELECT id, status, created_at FROM generated_prompts WHERE module_id=? AND prompt_type='correction' ORDER BY created_at DESC LIMIT 1",
        (module_id,),
    ).fetchone()

    return {
        "module_id": module_id,
        "module_name": mod["name"],
        "module_status": mod["status"],
        "execution_attempt_count": mod["execution_attempt_count"],
        "review_attempt_count": mod["review_attempt_count"],
        "max_correction_retries": max_retries,
        "remaining_retry_budget": max(0, max_retries - int(mod["review_attempt_count"])),
        "blocked_reason": mod_row["blocked_reason"] if mod_row and "blocked_reason" in mod_row.keys() else "",
        "latest_submission": dict(latest_sub) if latest_sub else None,
        "latest_review": _serialize_extended_review(latest_rev) if latest_rev else None,
        "latest_review_request": pr_store._serialize_bridge_request(latest_bridge) if latest_bridge else None,
        "latest_correction_prompt": dict(latest_corr) if latest_corr else None,
    }


def get_acceptance_criteria_status(con: sqlite3.Connection, module_id: str) -> dict[str, Any]:
    mod = pstore.get_module(con, module_id)
    latest_rev = con.execute(
        "SELECT * FROM reviews WHERE module_id=? ORDER BY review_attempt_number DESC, rowid DESC LIMIT 1",
        (module_id,),
    ).fetchone()
    criteria_results = _loads(latest_rev["criteria_results_json"], []) if latest_rev and "criteria_results_json" in latest_rev.keys() else []
    failed = [c for c in criteria_results if str(c.get("status", "")).lower() == "failed"]
    unverified = [c for c in criteria_results if str(c.get("status", "")).lower() == "not_verified"]
    passed = [c for c in criteria_results if str(c.get("status", "")).lower() == "passed"]
    return {
        "module_id": module_id,
        "acceptance_criteria": mod["acceptance_criteria"],
        "criteria_results": criteria_results,
        "passed": passed,
        "failed": failed,
        "unverified": unverified,
    }


def get_module_attempt_history(con: sqlite3.Connection, module_id: str) -> dict[str, Any]:
    pstore.get_module(con, module_id)
    attempts = [
        dict(r)
        for r in con.execute(
            "SELECT * FROM execution_attempts WHERE module_id=? ORDER BY attempt_number ASC",
            (module_id,),
        ).fetchall()
    ]
    rev_hist = pstore.get_review_history(con, module_id)
    prompts = pr_store.get_module_prompts(con, module_id)
    return {
        "module_id": module_id,
        "attempts": attempts,
        "submissions": rev_hist["submissions"],
        "reviews": rev_hist["reviews"],
        "prompts": prompts,
    }


def get_blocked_modules(con: sqlite3.Connection, project_id: str) -> list[dict[str, Any]]:
    pstore.get_project(con, project_id)
    rows = con.execute(
        "SELECT * FROM modules WHERE project_id=? AND status=? ORDER BY updated_at DESC",
        (project_id, ModuleState.BLOCKED.value),
    ).fetchall()
    return [
        {
            "module_id": r["id"],
            "name": r["name"],
            "phase_id": r["phase_id"],
            "blocked_reason": r["blocked_reason"] if "blocked_reason" in r.keys() else "",
            "review_attempt_count": r["review_attempt_count"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


def get_pending_corrections(con: sqlite3.Connection, project_id: str) -> list[dict[str, Any]]:
    pstore.get_project(con, project_id)
    rows = con.execute(
        "SELECT * FROM modules WHERE project_id=? AND status IN (?, ?) ORDER BY updated_at DESC",
        (project_id, ModuleState.CHANGES_NEEDED.value, ModuleState.FIX_PROMPT_READY.value),
    ).fetchall()
    return [get_module_review_status(con, r["id"]) for r in rows]


def retry_module_review(con: sqlite3.Connection, module_id: str) -> dict[str, Any]:
    mod = pstore.get_module(con, module_id)
    if mod["status"] != ModuleState.REVIEW_NEEDED.value:
        raise pstore.ConflictError(f"Module '{module_id}' must be in 'review_needed' to retry review.")
    latest_bridge = con.execute(
        "SELECT request_id, status FROM bridge_queue WHERE module_id=? AND kind='review_request' ORDER BY id DESC LIMIT 1",
        (module_id,),
    ).fetchone()
    if latest_bridge and latest_bridge["status"] in ("failed", "expired", "cancelled"):
        return pr_store.retry_bridge_request(con, latest_bridge["request_id"])
    return request_module_review(con, module_id, actor="retry")

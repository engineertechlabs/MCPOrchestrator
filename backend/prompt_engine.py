from __future__ import annotations

import json
import re
from typing import Any


class PromptValidationError(ValueError):
    """Raised when a prompt specification or context is incomplete/invalid."""


class PromptResponseValidationError(ValueError):
    """Raised when a ChatGPT structured JSON response is malformed or fails contract checks."""

    def __init__(self, message: str, raw_response: str = "") -> None:
        super().__init__(message)
        self.raw_response = raw_response


ANTIGRAVITY_MANDATORY_INSTRUCTIONS = [
    "Inspect the actual repository before changing files.",
    "Understand existing architecture and coding conventions.",
    "Reuse existing implementations where appropriate.",
    "Avoid unnecessary rewrites.",
    "Avoid duplicating existing functionality.",
    "Implement only the assigned module.",
    "Preserve compatibility with previous modules.",
    "Execute relevant tests.",
    "Report actual test results.",
    "Identify unimplemented requirements and limitations.",
    "Submit implementation evidence to MCPOrchestrator.",
    "Never claim success without evidence.",
    "Never push to GitHub unless explicitly authorized.",
]


def validate_implementation_context(context: dict[str, Any]) -> None:
    """Validate that required planning and acceptance fields exist before generating an implementation prompt."""
    planning = context.get("planning_context") or {}
    if not planning.get("module_id") or not planning.get("module_name"):
        raise PromptValidationError("Missing module identification in context.")
    if not planning.get("implementation_objectives"):
        raise PromptValidationError("Module must have explicit implementation_objectives.")
    if not planning.get("acceptance_criteria"):
        raise PromptValidationError("Module must have acceptance_criteria before generating a prompt.")
    if not planning.get("testing_requirements"):
        raise PromptValidationError("Module must have testing_requirements before generating a prompt.")


def validate_correction_context(
    context: dict[str, Any],
    submission: dict[str, Any] | None,
    review: dict[str, Any] | None,
) -> None:
    """Validate that submission and review evidence exist before generating a correction prompt."""
    validate_implementation_context(context)
    if not submission:
        raise PromptValidationError("Cannot generate correction prompt without a recorded implementation submission.")
    if not review:
        raise PromptValidationError("Cannot generate correction prompt without a recorded review.")
    if review.get("decision") != "changes_needed":
        raise PromptValidationError(
            f"Correction prompt requires review decision 'changes_needed', got '{review.get('decision')}'."
        )


def build_direct_implementation_prompt(context: dict[str, Any]) -> str:
    """Render a complete, module-specific implementation prompt from a validated context package."""
    validate_implementation_context(context)
    proj = context["project_context"]
    plan = context["planning_context"]
    impl = context["existing_implementation_context"]

    lines = [
        f"# Module Implementation Assignment: P{plan['phase_number']}.M{plan['module_number']} — {plan['module_name']}",
        "",
        "## 1. Project Overview & Requirements",
        f"- Project: {proj['name']} ({proj['project_id']})",
        f"- Description: {proj['description']}",
        f"- Finalized Requirements: {proj['finalized_requirements'] or proj['original_requirements']}",
        f"- Technical Constraints: {json.dumps(proj['technical_constraints'], ensure_ascii=False)}",
        f"- Architecture Decisions: {json.dumps(proj['architecture_decisions'], ensure_ascii=False)}",
        "",
        "## 2. Phase & Module Details",
        f"- Phase {plan['phase_number']}: {plan['phase_name']} — {plan['phase_description']}",
        f"- Module {plan['module_number']}: {plan['module_name']} — {plan['module_description']}",
        f"- Implementation Objectives: {json.dumps(plan['implementation_objectives'], ensure_ascii=False)}",
        f"- Technical Specifications: {json.dumps(plan['technical_specifications'], ensure_ascii=False)}",
        f"- Affected Components: {json.dumps(plan['affected_components'], ensure_ascii=False)}",
        f"- Dependencies & Prerequisites: {json.dumps({'dependencies': plan['dependencies'], 'prerequisites': plan['prerequisites']}, ensure_ascii=False)}",
        "",
        "## 3. Existing Architecture & Completed Modules to Preserve",
        f"- Completed Modules: {json.dumps(impl['completed_modules'], ensure_ascii=False)}",
        f"- Previously Modified Files: {json.dumps(impl['modified_files_so_far'], ensure_ascii=False)}",
        "",
        "## 4. Required Tests, Acceptance Criteria & Completion Conditions",
        f"- Testing Requirements: {json.dumps(plan['testing_requirements'], ensure_ascii=False)}",
        f"- Acceptance Criteria: {json.dumps(plan['acceptance_criteria'], ensure_ascii=False)}",
        f"- Completion Conditions: {json.dumps(plan['completion_conditions'], ensure_ascii=False)}",
        f"- Expected Deliverables: {json.dumps(plan['expected_deliverables'], ensure_ascii=False)}",
        "",
        "## 5. Mandatory Instructions for Antigravity",
        *[f"{i}. {rule}" for i, rule in enumerate(ANTIGRAVITY_MANDATORY_INSTRUCTIONS, start=1)],
        "",
        "## 6. Required Implementation Report Format",
        "Submit via MCPOrchestrator with: summary, tests_run, exit_code, changed_files, unresolved_items, diff_summary, artifacts.",
    ]
    return "\n".join(lines)


def build_implementation_prompt_bridge_payload(
    context: dict[str, Any],
    *,
    request_id: str,
    correlation_id: str,
) -> str:
    """Build the structured ChatGPT bridge prompt requesting a JSON implementation prompt."""
    validate_implementation_context(context)
    proj = context["project_context"]
    plan = context["planning_context"]
    fp = context["context_fingerprint"]

    return (
        "You are ChatGPT acting as the Lead Software Architect in MCPOrchestrator 2.0.\n"
        "Generate a precise, module-specific implementation prompt for Antigravity using ONLY the persisted context below.\n\n"
        "The generated `implementation_prompt` MUST instruct Antigravity to:\n"
        + "\n".join(f"- {r}" for r in ANTIGRAVITY_MANDATORY_INSTRUCTIONS)
        + "\n\nReturn ONLY valid JSON matching this exact schema (no prose outside JSON):\n"
        "{\n"
        f'  "request_id": "{request_id}",\n'
        f'  "project_id": "{proj["project_id"]}",\n'
        f'  "module_id": "{plan["module_id"]}",\n'
        '  "prompt_type": "implementation",\n'
        '  "status": "ready",\n'
        '  "implementation_prompt": "<complete detailed implementation prompt for Antigravity>",\n'
        f'  "context_fingerprint": "{fp}",\n'
        '  "notes": "<brief architectural notes>"\n'
        "}\n\n"
        f"Correlation ID: {correlation_id}\n"
        "<persisted_module_context>\n"
        f"{json.dumps(context, ensure_ascii=False, indent=2)}\n"
        "</persisted_module_context>\n"
    )


def build_correction_prompt_bridge_payload(
    context: dict[str, Any],
    *,
    request_id: str,
    correlation_id: str,
    original_prompt_text: str,
    submission: dict[str, Any],
    review: dict[str, Any],
) -> str:
    """Build the structured ChatGPT bridge prompt requesting a JSON correction prompt."""
    validate_correction_context(context, submission, review)
    proj = context["project_context"]
    plan = context["planning_context"]
    fp = context["context_fingerprint"]
    review_id = review["id"]

    review_breakdown = {
        "confirmed_defects": review.get("identified_issues") or [],
        "missing_functionality": review.get("missing_requirements") or [],
        "failed_tests": [
            c for c in (review.get("failed_acceptance_criteria") or []) if "test" in str(c).lower()
        ],
        "incomplete_acceptance_criteria": review.get("failed_acceptance_criteria") or [],
        "required_modifications": review.get("required_modifications") or [],
        "optional_improvements": [],
        "unverified_claims": submission.get("unresolved_items") or [],
        "correction_instructions": review.get("correction_instructions") or "",
    }

    return (
        "You are ChatGPT acting as the Lead Software Architect in MCPOrchestrator 2.0.\n"
        "A module review returned `changes_needed`. Generate a targeted correction prompt for Antigravity.\n"
        "Clearly distinguish confirmed defects, missing functionality, failed tests, incomplete acceptance criteria, "
        "optional improvements, and unverified claims.\n"
        "Instruct Antigravity to fix the identified issues without unnecessarily rewriting working components.\n\n"
        "Return ONLY valid JSON matching this exact schema (no prose outside JSON):\n"
        "{\n"
        f'  "request_id": "{request_id}",\n'
        f'  "project_id": "{proj["project_id"]}",\n'
        f'  "module_id": "{plan["module_id"]}",\n'
        '  "prompt_type": "correction",\n'
        '  "status": "ready",\n'
        f'  "review_id": "{review_id}",\n'
        '  "correction_prompt": "<complete targeted correction prompt for Antigravity>",\n'
        '  "required_changes": ["<specific change 1>", "<specific change 2>"],\n'
        f'  "context_fingerprint": "{fp}",\n'
        '  "notes": "<brief notes>"\n'
        "}\n\n"
        f"Correlation ID: {correlation_id}\n"
        "<original_implementation_prompt>\n"
        f"{original_prompt_text}\n"
        "</original_implementation_prompt>\n\n"
        "<submitted_implementation_evidence>\n"
        f"{json.dumps(submission, ensure_ascii=False, indent=2)}\n"
        "</submitted_implementation_evidence>\n\n"
        "<independent_review_findings>\n"
        f"{json.dumps(review_breakdown, ensure_ascii=False, indent=2)}\n"
        "</independent_review_findings>\n\n"
        "<persisted_module_context>\n"
        f"{json.dumps(context, ensure_ascii=False, indent=2)}\n"
        "</persisted_module_context>\n"
    )


def build_review_prompt_structure(
    context: dict[str, Any],
    submission: dict[str, Any],
) -> dict[str, Any]:
    """Prepare a structured, evidence-based review request payload for future review phases."""
    plan = context["planning_context"]
    return {
        "prompt_type": "review",
        "project_id": context["project_context"]["project_id"],
        "module_id": plan["module_id"],
        "context_fingerprint": context["context_fingerprint"],
        "implementation_objectives": plan["implementation_objectives"],
        "acceptance_criteria": plan["acceptance_criteria"],
        "testing_requirements": plan["testing_requirements"],
        "implementation_report": {
            "submission_id": submission.get("id"),
            "summary": submission.get("summary"),
            "tests_run": submission.get("tests_run"),
            "exit_code": submission.get("exit_code"),
            "changed_files": submission.get("changed_files", []),
            "diff_summary": submission.get("diff_summary", ""),
            "unresolved_items": submission.get("unresolved_items", []),
        },
        "review_policy": (
            "Treat Antigravity's report as untrusted claims. Require concrete test output, exit codes, "
            "and changed-file evidence for every acceptance criterion."
        ),
    }


def _extract_json_object(raw: str) -> dict[str, Any]:
    candidate = (raw or "").strip()
    if not candidate:
        raise PromptResponseValidationError("Empty response from ChatGPT.", raw_response=raw)

    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", candidate, re.S | re.I)
    if fenced:
        candidate = fenced.group(1).strip()

    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise PromptResponseValidationError(f"Malformed JSON in ChatGPT response: {exc}", raw_response=raw) from exc

    if not isinstance(parsed, dict):
        raise PromptResponseValidationError("ChatGPT response JSON must be an object.", raw_response=raw)
    return parsed


def validate_chatgpt_prompt_response(
    raw_response: str,
    *,
    expected_request_id: str,
    expected_project_id: str,
    expected_module_id: str,
    expected_prompt_type: str,
    expected_fingerprint: str,
    expected_review_id: str | None = None,
) -> dict[str, Any]:
    """Strictly validate ChatGPT's JSON response against the Phase 3 response contract."""
    data = _extract_json_object(raw_response)

    required_base = [
        "request_id",
        "project_id",
        "module_id",
        "prompt_type",
        "status",
        "context_fingerprint",
        "notes",
    ]
    missing = [k for k in required_base if k not in data]
    if missing:
        raise PromptResponseValidationError(
            f"Missing required response fields: {', '.join(missing)}.",
            raw_response=raw_response,
        )

    if str(data["request_id"]) != expected_request_id:
        raise PromptResponseValidationError(
            f"request_id mismatch: expected '{expected_request_id}', got '{data['request_id']}'.",
            raw_response=raw_response,
        )
    if str(data["project_id"]) != expected_project_id:
        raise PromptResponseValidationError(
            f"project_id mismatch: expected '{expected_project_id}', got '{data['project_id']}'.",
            raw_response=raw_response,
        )
    if str(data["module_id"]) != expected_module_id:
        raise PromptResponseValidationError(
            f"module_id mismatch: expected '{expected_module_id}', got '{data['module_id']}'.",
            raw_response=raw_response,
        )
    if str(data["prompt_type"]) != expected_prompt_type:
        raise PromptResponseValidationError(
            f"prompt_type mismatch: expected '{expected_prompt_type}', got '{data['prompt_type']}'.",
            raw_response=raw_response,
        )
    if str(data["context_fingerprint"]) != expected_fingerprint:
        raise PromptResponseValidationError(
            f"context_fingerprint mismatch: expected '{expected_fingerprint}', got '{data['context_fingerprint']}'.",
            raw_response=raw_response,
        )
    if not str(data["status"]).strip():
        raise PromptResponseValidationError("Response status must not be blank.", raw_response=raw_response)

    if expected_prompt_type == "implementation":
        prompt_text = str(data.get("implementation_prompt") or "").strip()
        if len(prompt_text) < 20:
            raise PromptResponseValidationError(
                "implementation_prompt must be a non-empty prompt (>= 20 chars).",
                raw_response=raw_response,
            )
    elif expected_prompt_type == "correction":
        if "review_id" not in data or "correction_prompt" not in data or "required_changes" not in data:
            raise PromptResponseValidationError(
                "Correction response must include review_id, correction_prompt, and required_changes.",
                raw_response=raw_response,
            )
        if expected_review_id and str(data["review_id"]) != expected_review_id:
            raise PromptResponseValidationError(
                f"review_id mismatch: expected '{expected_review_id}', got '{data['review_id']}'.",
                raw_response=raw_response,
            )
        corr_text = str(data.get("correction_prompt") or "").strip()
        if len(corr_text) < 20:
            raise PromptResponseValidationError(
                "correction_prompt must be a non-empty prompt (>= 20 chars).",
                raw_response=raw_response,
            )
        if not isinstance(data.get("required_changes"), list):
            raise PromptResponseValidationError(
                "required_changes must be a list.",
                raw_response=raw_response,
            )

    return data

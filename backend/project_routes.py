from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from backend import project_store as store
from backend.state_machine import StateTransitionError


class ProjectCreate(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    description: str = Field(default="", max_length=12000)
    original_requirements: str = Field(min_length=5, max_length=50000)
    finalized_requirements: str | None = Field(default=None, max_length=50000)
    project_path: str | None = Field(default=None, max_length=1000)
    status: str = Field(default="draft", max_length=32)

    @field_validator("name", "original_requirements")
    @classmethod
    def not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Field must not be blank.")
        return stripped


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    description: str | None = Field(default=None, max_length=12000)
    finalized_requirements: str | None = Field(default=None, max_length=50000)
    status: str | None = Field(default=None, max_length=32)
    project_path: str | None = Field(default=None, max_length=1000)


class ProjectActionReason(BaseModel):
    reason: str = Field(default="Requested by user", max_length=1000)


class PhaseCreate(BaseModel):
    phase_number: int = Field(ge=1, le=1000)
    name: str = Field(min_length=2, max_length=200)
    description: str = Field(default="", max_length=12000)
    objectives: list[str] = Field(default_factory=list, max_length=50)
    dependencies: list[str] = Field(default_factory=list, max_length=50)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Phase name must not be blank.")
        return stripped


class PhaseStatusUpdate(BaseModel):
    status: str = Field(min_length=2, max_length=32)
    reason: str = Field(default="", max_length=1000)
    actor: str = Field(default="system", max_length=64)


class ModuleCreate(BaseModel):
    module_number: int = Field(ge=1, le=1000)
    name: str = Field(min_length=2, max_length=200)
    description: str = Field(default="", max_length=12000)
    implementation_objectives: list[str] = Field(default_factory=list, max_length=50)
    technical_requirements: list[str] = Field(default_factory=list, max_length=50)
    dependencies: list[str] = Field(default_factory=list, max_length=50)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=50)
    expected_deliverables: list[str] = Field(default_factory=list, max_length=50)
    testing_requirements: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("name")
    @classmethod
    def mod_name_not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Module name must not be blank.")
        return stripped


class ModuleTransitionRequest(BaseModel):
    to_state: str = Field(min_length=2, max_length=64)
    actor: str = Field(default="system", max_length=64)
    reason: str = Field(default="", max_length=1000)
    owner_id: str | None = Field(default=None, max_length=128)
    lease_token: str | None = Field(default=None, max_length=128)
    prompt_text: str | None = Field(default=None, max_length=50000)
    fix_instructions: str | None = Field(default=None, max_length=50000)
    metadata: dict[str, Any] | None = None


class ModuleSubmissionCreate(BaseModel):
    summary: str = Field(min_length=1, max_length=12000)
    tests_run: str = Field(default="", max_length=20000)
    exit_code: int | None = None
    changed_files: list[str] = Field(default_factory=list, max_length=500)
    files_created: list[str] = Field(default_factory=list, max_length=500)
    files_modified: list[str] = Field(default_factory=list, max_length=500)
    actual_test_results: str = Field(default="", max_length=20000)
    acceptance_criteria_status: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    known_limitations: list[str] = Field(default_factory=list, max_length=100)
    unimplemented_requirements: list[str] = Field(default_factory=list, max_length=100)
    evidence_references: list[str] = Field(default_factory=list, max_length=200)
    unresolved_items: list[str] = Field(default_factory=list, max_length=100)
    diff_summary: str = Field(default="", max_length=20000)
    artifacts: list[str] = Field(default_factory=list, max_length=100)
    submitted_by: str = Field(default="antigravity", max_length=64)
    lease_token: str | None = Field(default=None, max_length=128)
    idempotency_key: str | None = Field(default=None, max_length=128)
    auto_enter_review: bool = True


class ReviewCreate(BaseModel):
    decision: str = Field(min_length=2, max_length=32)
    submission_id: str | None = Field(default=None, max_length=64)
    identified_issues: list[str] = Field(default_factory=list, max_length=100)
    missing_requirements: list[str] = Field(default_factory=list, max_length=100)
    failed_acceptance_criteria: list[str] = Field(default_factory=list, max_length=100)
    required_modifications: list[str] = Field(default_factory=list, max_length=100)
    correction_instructions: str = Field(default="", max_length=20000)
    reviewer_notes: str = Field(default="", max_length=10000)
    actor: str = Field(default="chatgpt", max_length=64)


class ModuleApproveRequest(BaseModel):
    reviewer_notes: str = Field(default="", max_length=10000)
    actor: str = Field(default="chatgpt", max_length=64)
    complete_immediately: bool = False


class ExecutionEventCreate(BaseModel):
    event_type: str = Field(min_length=2, max_length=64)
    phase_id: str | None = Field(default=None, max_length=64)
    module_id: str | None = Field(default=None, max_length=64)
    execution_attempt_id: str | None = Field(default=None, max_length=64)
    actor: str = Field(default="system", max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)


def _handle_domain_error(exc: Exception) -> HTTPException:
    if isinstance(exc, store.NotFoundError):
        return HTTPException(404, str(exc))
    if isinstance(exc, (store.ConflictError, StateTransitionError)):
        return HTTPException(409, str(exc))
    if isinstance(exc, store.DomainValidationError):
        return HTTPException(422, str(exc))
    raise exc


def create_project_router(db_fn: Callable[..., Any], require_token_dep: Callable[..., Any]) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_token_dep)])

    def _record_failed_transition(
        module_id: str,
        to_state: str,
        actor: str,
        reason: str,
    ) -> None:
        try:
            with db_fn(write=True) as con:
                mod = con.execute("SELECT project_id, phase_id, status FROM modules WHERE id=?", (module_id,)).fetchone()
                if mod:
                    store.record_state_transition(
                        con,
                        project_id=mod["project_id"],
                        phase_id=mod["phase_id"],
                        module_id=module_id,
                        execution_attempt_id=None,
                        from_state=mod["status"],
                        to_state=to_state,
                        valid=False,
                        reason=reason,
                        actor=actor,
                    )
                    store.record_project_event(
                        con,
                        mod["project_id"],
                        "transition_rejected",
                        {"from_state": mod["status"], "to_state": to_state, "reason": reason},
                        phase_id=mod["phase_id"],
                        module_id=module_id,
                        actor=actor,
                    )
        except Exception:
            pass

    # --- Project endpoints ---

    @router.post("/projects")
    def create_project_endpoint(body: ProjectCreate):
        try:
            with db_fn(write=True) as con:
                return store.create_project(
                    con,
                    name=body.name,
                    description=body.description,
                    original_requirements=body.original_requirements,
                    finalized_requirements=body.finalized_requirements,
                    project_path=body.project_path,
                    status=body.status,
                )
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.get("/projects")
    def list_projects_endpoint(
        limit: int = Query(default=50, ge=1, le=200),
        status: str | None = Query(default=None),
    ):
        with db_fn() as con:
            return store.list_projects(con, limit=limit, status=status)

    @router.get("/projects/{project_id}")
    def get_project_endpoint(project_id: str, include_history: bool = Query(default=True)):
        try:
            with db_fn() as con:
                return store.get_project(con, project_id, include_history=include_history)
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.patch("/projects/{project_id}")
    def update_project_endpoint(project_id: str, body: ProjectUpdate):
        try:
            with db_fn(write=True) as con:
                return store.update_project(
                    con,
                    project_id,
                    name=body.name,
                    description=body.description,
                    finalized_requirements=body.finalized_requirements,
                    status=body.status,
                    project_path=body.project_path,
                )
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.post("/projects/{project_id}/pause")
    def pause_project_endpoint(project_id: str, body: ProjectActionReason | None = None):
        try:
            with db_fn(write=True) as con:
                return store.pause_project(con, project_id, reason=body.reason if body else "Paused by user")
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.post("/projects/{project_id}/resume")
    def resume_project_endpoint(project_id: str, body: ProjectActionReason | None = None):
        try:
            with db_fn(write=True) as con:
                return store.resume_project(con, project_id, reason=body.reason if body else "Resumed by user")
        except Exception as exc:
            raise _handle_domain_error(exc)

    # --- Phase endpoints ---

    @router.post("/projects/{project_id}/phases")
    def create_phase_endpoint(project_id: str, body: PhaseCreate):
        try:
            with db_fn(write=True) as con:
                return store.create_phase(
                    con,
                    project_id,
                    phase_number=body.phase_number,
                    name=body.name,
                    description=body.description,
                    objectives=body.objectives,
                    dependencies=body.dependencies,
                    acceptance_criteria=body.acceptance_criteria,
                )
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.get("/projects/{project_id}/phases")
    def list_phases_endpoint(project_id: str, include_modules: bool = Query(default=True)):
        try:
            with db_fn() as con:
                return store.list_phases(con, project_id, include_modules=include_modules)
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.get("/phases/{phase_id}")
    def get_phase_endpoint(phase_id: str, include_modules: bool = Query(default=True)):
        try:
            with db_fn() as con:
                return store.get_phase(con, phase_id, include_modules=include_modules)
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.post("/phases/{phase_id}/status")
    def update_phase_status_endpoint(phase_id: str, body: PhaseStatusUpdate):
        try:
            with db_fn(write=True) as con:
                return store.update_phase_status(
                    con,
                    phase_id,
                    body.status,
                    reason=body.reason,
                    actor=body.actor,
                )
        except Exception as exc:
            raise _handle_domain_error(exc)

    # --- Module endpoints ---

    @router.post("/projects/{project_id}/phases/{phase_id}/modules")
    def create_module_endpoint(project_id: str, phase_id: str, body: ModuleCreate):
        try:
            with db_fn(write=True) as con:
                return store.create_module(
                    con,
                    project_id,
                    phase_id,
                    module_number=body.module_number,
                    name=body.name,
                    description=body.description,
                    implementation_objectives=body.implementation_objectives,
                    technical_requirements=body.technical_requirements,
                    dependencies=body.dependencies,
                    acceptance_criteria=body.acceptance_criteria,
                    expected_deliverables=body.expected_deliverables,
                    testing_requirements=body.testing_requirements,
                )
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.get("/projects/{project_id}/modules")
    def list_project_modules_endpoint(project_id: str):
        try:
            with db_fn() as con:
                return store.list_modules(con, project_id=project_id)
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.get("/phases/{phase_id}/modules")
    def list_phase_modules_endpoint(phase_id: str):
        try:
            with db_fn() as con:
                return store.list_modules(con, phase_id=phase_id)
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.get("/modules/{module_id}")
    def get_module_endpoint(module_id: str):
        try:
            with db_fn() as con:
                return store.get_module(con, module_id)
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.get("/projects/{project_id}/next-module")
    def next_module_endpoint(project_id: str):
        try:
            with db_fn() as con:
                return {"module": store.get_next_eligible_module(con, project_id)}
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.post("/modules/{module_id}/transition")
    def transition_module_endpoint(module_id: str, body: ModuleTransitionRequest):
        try:
            with db_fn(write=True) as con:
                return store.transition_module(
                    con,
                    module_id,
                    body.to_state,
                    actor=body.actor,
                    reason=body.reason,
                    owner_id=body.owner_id,
                    lease_token=body.lease_token,
                    prompt_text=body.prompt_text,
                    fix_instructions=body.fix_instructions,
                    metadata=body.metadata,
                )
        except (StateTransitionError, store.ConflictError) as exc:
            _record_failed_transition(module_id, body.to_state, body.actor, str(exc))
            raise _handle_domain_error(exc)
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.post("/modules/{module_id}/submit")
    def submit_module_endpoint(module_id: str, body: ModuleSubmissionCreate):
        try:
            with db_fn(write=True) as con:
                return store.submit_module_implementation(
                    con,
                    module_id,
                    summary=body.summary,
                    tests_run=body.tests_run,
                    exit_code=body.exit_code,
                    changed_files=body.changed_files,
                    files_created=body.files_created,
                    files_modified=body.files_modified,
                    actual_test_results=body.actual_test_results,
                    acceptance_criteria_status=body.acceptance_criteria_status,
                    known_limitations=body.known_limitations,
                    unimplemented_requirements=body.unimplemented_requirements,
                    evidence_references=body.evidence_references,
                    unresolved_items=body.unresolved_items,
                    diff_summary=body.diff_summary,
                    artifacts=body.artifacts,
                    submitted_by=body.submitted_by,
                    lease_token=body.lease_token,
                    idempotency_key=body.idempotency_key,
                    auto_enter_review=body.auto_enter_review,
                )
        except (StateTransitionError, store.ConflictError) as exc:
            _record_failed_transition(module_id, "submission_received", body.submitted_by, str(exc))
            raise _handle_domain_error(exc)
        except Exception as exc:
            raise _handle_domain_error(exc)

    # --- Review endpoints ---

    @router.post("/modules/{module_id}/reviews")
    def submit_review_endpoint(module_id: str, body: ReviewCreate):
        try:
            with db_fn(write=True) as con:
                return store.submit_module_review(
                    con,
                    module_id,
                    decision=body.decision,
                    submission_id=body.submission_id,
                    identified_issues=body.identified_issues,
                    missing_requirements=body.missing_requirements,
                    failed_acceptance_criteria=body.failed_acceptance_criteria,
                    required_modifications=body.required_modifications,
                    correction_instructions=body.correction_instructions,
                    reviewer_notes=body.reviewer_notes,
                    actor=body.actor,
                )
        except (StateTransitionError, store.ConflictError) as exc:
            _record_failed_transition(module_id, body.decision, body.actor, str(exc))
            raise _handle_domain_error(exc)
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.get("/modules/{module_id}/reviews")
    def get_reviews_endpoint(module_id: str):
        try:
            with db_fn() as con:
                return store.get_review_history(con, module_id)
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.post("/modules/{module_id}/approve")
    def approve_module_endpoint(module_id: str, body: ModuleApproveRequest | None = None):
        req = body or ModuleApproveRequest()
        try:
            with db_fn(write=True) as con:
                return store.approve_module(
                    con,
                    module_id,
                    reviewer_notes=req.reviewer_notes,
                    actor=req.actor,
                    complete_immediately=req.complete_immediately,
                )
        except (StateTransitionError, store.ConflictError) as exc:
            _record_failed_transition(module_id, "approved", req.actor, str(exc))
            raise _handle_domain_error(exc)
        except Exception as exc:
            raise _handle_domain_error(exc)

    # --- Execution & History endpoints ---

    @router.get("/projects/{project_id}/execution")
    def get_execution_state_endpoint(project_id: str):
        try:
            with db_fn() as con:
                return store.get_execution_state(con, project_id)
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.get("/projects/{project_id}/pending-work")
    def get_pending_work_endpoint(project_id: str):
        try:
            with db_fn() as con:
                return store.get_pending_work(con, project_id)
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.get("/projects/{project_id}/history")
    def get_execution_history_endpoint(
        project_id: str,
        phase_id: str | None = Query(default=None),
        module_id: str | None = Query(default=None),
        execution_attempt_id: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
    ):
        try:
            with db_fn() as con:
                store.get_project(con, project_id)
                events = store.query_events(
                    con,
                    project_id=project_id,
                    phase_id=phase_id,
                    module_id=module_id,
                    execution_attempt_id=execution_attempt_id,
                    limit=limit,
                )
                transitions = store.query_transitions(
                    con,
                    project_id=project_id,
                    phase_id=phase_id,
                    module_id=module_id,
                    execution_attempt_id=execution_attempt_id,
                    limit=limit,
                )
                return {
                    "project_id": project_id,
                    "events": events,
                    "transitions": transitions,
                }
        except Exception as exc:
            raise _handle_domain_error(exc)

    @router.post("/projects/{project_id}/events")
    def record_execution_event_endpoint(project_id: str, body: ExecutionEventCreate):
        try:
            with db_fn(write=True) as con:
                store.get_project(con, project_id)
                event_id = store.record_project_event(
                    con,
                    project_id,
                    body.event_type,
                    body.payload,
                    phase_id=body.phase_id,
                    module_id=body.module_id,
                    execution_attempt_id=body.execution_attempt_id,
                    actor=body.actor,
                )
                return {"ok": True, "event_id": event_id}
        except Exception as exc:
            raise _handle_domain_error(exc)

    return router

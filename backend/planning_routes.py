from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend import planning_store as pplan
from backend import project_store as pstore
from backend.state_machine import StateTransitionError


class ModulePlanSpec(BaseModel):
    module_number: int = Field(ge=1, le=1000)
    name: str = Field(min_length=2, max_length=200)
    description: str = Field(default="", max_length=12000)
    implementation_objectives: list[str] = Field(default_factory=list, max_length=50)
    technical_specifications: list[str] = Field(default_factory=list, max_length=50)
    technical_requirements: list[str] = Field(default_factory=list, max_length=50)
    affected_components: list[str] = Field(default_factory=list, max_length=100)
    prerequisites: list[str] = Field(default_factory=list, max_length=50)
    dependencies: list[str] = Field(default_factory=list, max_length=50)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=50)
    testing_requirements: list[str] = Field(default_factory=list, max_length=50)
    expected_deliverables: list[str] = Field(default_factory=list, max_length=50)
    completion_conditions: list[str] = Field(default_factory=list, max_length=50)
    requirement_ids: list[str] = Field(default_factory=list, max_length=50)
    technical_justification: str = Field(default="", max_length=2000)


class PhasePlanSpec(BaseModel):
    phase_number: int = Field(ge=1, le=1000)
    name: str = Field(min_length=2, max_length=200)
    description: str = Field(default="", max_length=12000)
    objectives: list[str] = Field(default_factory=list, max_length=50)
    scope: str = Field(default="", max_length=5000)
    dependencies: list[str] = Field(default_factory=list, max_length=50)
    expected_outcomes: list[str] = Field(default_factory=list, max_length=50)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=50)
    estimated_complexity: str = Field(default="medium", max_length=32)
    modules: list[ModulePlanSpec] = Field(default_factory=list, max_length=100)


class PlanCreateRequest(BaseModel):
    project_requirements: str | None = Field(default=None, max_length=50000)
    functional_requirements: list[Any] = Field(default_factory=list, max_length=200)
    non_functional_requirements: list[Any] = Field(default_factory=list, max_length=200)
    technical_constraints: list[str] = Field(default_factory=list, max_length=100)
    architecture_decisions: list[str] = Field(default_factory=list, max_length=100)
    assumptions: list[str] = Field(default_factory=list, max_length=100)
    out_of_scope_requirements: list[str] = Field(default_factory=list, max_length=100)
    overall_acceptance_criteria: list[str] = Field(default_factory=list, max_length=100)
    phases: list[PhasePlanSpec] = Field(default_factory=list, max_length=100)
    idempotency_key: str | None = Field(default=None, max_length=128)
    auto_validate: bool = False


class PlanUpdateRequest(BaseModel):
    project_requirements: str | None = Field(default=None, max_length=50000)
    functional_requirements: list[Any] | None = None
    non_functional_requirements: list[Any] | None = None
    technical_constraints: list[str] | None = None
    architecture_decisions: list[str] | None = None
    assumptions: list[str] | None = None
    out_of_scope_requirements: list[str] | None = None
    overall_acceptance_criteria: list[str] | None = None
    phases: list[PhasePlanSpec] | None = None


class PlanApproveRequest(BaseModel):
    approved_by: str = Field(default="user", max_length=64)


class PlanRejectRequest(BaseModel):
    reason: str = Field(default="Rejected by user", max_length=2000)
    actor: str = Field(default="user", max_length=64)


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(exc, pstore.NotFoundError):
        return HTTPException(404, str(exc))
    if isinstance(exc, (pstore.ConflictError, StateTransitionError)):
        return HTTPException(409, str(exc))
    if isinstance(exc, pstore.DomainValidationError):
        return HTTPException(422, str(exc))
    raise exc


def create_planning_router(db_fn: Callable[..., Any], require_token_dep: Callable[..., Any]) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_token_dep)])

    @router.post("/projects/{project_id}/plans")
    def create_plan_endpoint(project_id: str, body: PlanCreateRequest):
        try:
            with db_fn(write=True) as con:
                return pplan.create_plan(
                    con,
                    project_id,
                    project_requirements=body.project_requirements,
                    functional_requirements=body.functional_requirements,
                    non_functional_requirements=body.non_functional_requirements,
                    technical_constraints=body.technical_constraints,
                    architecture_decisions=body.architecture_decisions,
                    assumptions=body.assumptions,
                    out_of_scope_requirements=body.out_of_scope_requirements,
                    overall_acceptance_criteria=body.overall_acceptance_criteria,
                    phases=[p.model_dump() for p in body.phases],
                    idempotency_key=body.idempotency_key,
                    auto_validate=body.auto_validate,
                )
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/plans")
    def list_plan_versions_endpoint(project_id: str):
        try:
            with db_fn() as con:
                return pplan.list_plan_versions(con, project_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/plans/latest")
    def get_latest_plan_endpoint(project_id: str):
        try:
            with db_fn() as con:
                return pplan.get_latest_plan(con, project_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/plans/{plan_id}")
    def get_plan_endpoint(plan_id: str):
        try:
            with db_fn() as con:
                return pplan.get_plan(con, plan_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.patch("/plans/{plan_id}")
    def update_plan_endpoint(plan_id: str, body: PlanUpdateRequest):
        try:
            with db_fn(write=True) as con:
                return pplan.update_draft_plan(
                    con,
                    plan_id,
                    project_requirements=body.project_requirements,
                    functional_requirements=body.functional_requirements,
                    non_functional_requirements=body.non_functional_requirements,
                    technical_constraints=body.technical_constraints,
                    architecture_decisions=body.architecture_decisions,
                    assumptions=body.assumptions,
                    out_of_scope_requirements=body.out_of_scope_requirements,
                    overall_acceptance_criteria=body.overall_acceptance_criteria,
                    phases=[p.model_dump() for p in body.phases] if body.phases is not None else None,
                )
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/plans/{plan_id}/validate")
    def validate_plan_endpoint(plan_id: str):
        try:
            with db_fn(write=True) as con:
                return pplan.validate_plan(con, plan_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/plans/{plan_id}/validation")
    def get_plan_validation_endpoint(plan_id: str):
        try:
            with db_fn() as con:
                plan = pplan.get_plan(con, plan_id)
                return {
                    "plan_id": plan_id,
                    "status": plan["status"],
                    "validation_result": plan["validation_result"],
                }
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/plans/{plan_id}/phases")
    def get_plan_phases_endpoint(plan_id: str):
        try:
            with db_fn() as con:
                plan = pplan.get_plan(con, plan_id)
                return {"plan_id": plan_id, "phases": plan["phases"]}
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/plans/{plan_id}/modules")
    def get_plan_modules_endpoint(plan_id: str):
        try:
            with db_fn() as con:
                plan = pplan.get_plan(con, plan_id)
                modules = []
                for p in plan["phases"]:
                    for m in p.get("modules") or []:
                        modules.append({"phase_number": p["phase_number"], "phase_name": p["name"], **m})
                return {"plan_id": plan_id, "modules": modules}
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/plans/{plan_id}/dependencies")
    def get_plan_dependencies_endpoint(plan_id: str):
        try:
            with db_fn() as con:
                plan = pplan.get_plan(con, plan_id)
                return {"plan_id": plan_id, "dependency_graph": plan["dependency_graph"]}
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/plans/{plan_id}/requirements")
    def get_plan_requirements_endpoint(plan_id: str):
        try:
            with db_fn() as con:
                return pplan.get_requirement_coverage(con, plan_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/plans/{plan_id}/approve")
    def approve_plan_endpoint(plan_id: str, body: PlanApproveRequest | None = None):
        req = body or PlanApproveRequest()
        try:
            with db_fn(write=True) as con:
                return pplan.approve_plan(con, plan_id, approved_by=req.approved_by)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/plans/{plan_id}/reject")
    def reject_plan_endpoint(plan_id: str, body: PlanRejectRequest | None = None):
        req = body or PlanRejectRequest()
        try:
            with db_fn(write=True) as con:
                return pplan.reject_plan(con, plan_id, reason=req.reason, actor=req.actor)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/plans/{plan_id}/revise")
    def revise_plan_endpoint(plan_id: str, body: PlanUpdateRequest | None = None):
        req = body or PlanUpdateRequest()
        try:
            with db_fn(write=True) as con:
                return pplan.create_revised_plan(
                    con,
                    plan_id,
                    project_requirements=req.project_requirements,
                    functional_requirements=req.functional_requirements,
                    non_functional_requirements=req.non_functional_requirements,
                    technical_constraints=req.technical_constraints,
                    architecture_decisions=req.architecture_decisions,
                    assumptions=req.assumptions,
                    out_of_scope_requirements=req.out_of_scope_requirements,
                    overall_acceptance_criteria=req.overall_acceptance_criteria,
                    phases=[p.model_dump() for p in req.phases] if req.phases is not None else None,
                )
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/planning-history")
    def get_planning_history_endpoint(project_id: str):
        try:
            with db_fn() as con:
                versions = pplan.list_plan_versions(con, project_id)
                all_events = pstore.query_events(con, project_id=project_id, limit=500)
                plan_events = [
                    e
                    for e in all_events
                    if e["event_type"] in {"plan_created", "plan_updated", "plan_validated", "plan_approved", "plan_rejected"}
                ]
                return {
                    "project_id": project_id,
                    "versions": versions,
                    "events": plan_events,
                }
        except Exception as exc:
            raise _handle_error(exc)

    return router

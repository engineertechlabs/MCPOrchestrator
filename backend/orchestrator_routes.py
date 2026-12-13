from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend import hardening as hard
from backend import orchestrator as orch
from backend import project_store as pstore
from backend import review_engine as reng
from backend.state_machine import StateTransitionError


class ExecutionActionBody(BaseModel):
    actor: str = Field(default="user", max_length=64)
    reason: str = Field(default="Requested by user", max_length=1000)


class ClaimTaskBody(BaseModel):
    owner_id: str = Field(default="antigravity", max_length=64)


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(exc, pstore.NotFoundError):
        return HTTPException(404, str(exc))
    if isinstance(exc, (pstore.ConflictError, StateTransitionError)):
        return HTTPException(409, str(exc))
    if isinstance(exc, pstore.DomainValidationError):
        return HTTPException(422, str(exc))
    raise exc


def create_orchestrator_router(db_fn: Callable[..., Any], require_token_dep: Callable[..., Any]) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_token_dep)])

    @router.post("/projects/{project_id}/execution/start")
    def start_execution_endpoint(project_id: str, body: ExecutionActionBody | None = None):
        req = body or ExecutionActionBody()
        try:
            with db_fn(write=True) as con:
                return orch.start_project_execution(con, project_id, actor=req.actor)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/execution")
    def get_execution_endpoint(project_id: str):
        try:
            with db_fn() as con:
                return orch.get_execution_status(con, project_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/projects/{project_id}/execution/pause")
    def pause_execution_endpoint(project_id: str, body: ExecutionActionBody | None = None):
        req = body or ExecutionActionBody()
        try:
            with db_fn(write=True) as con:
                return orch.pause_project_execution(con, project_id, reason=req.reason)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/projects/{project_id}/execution/resume")
    def resume_execution_endpoint(project_id: str, body: ExecutionActionBody | None = None):
        req = body or ExecutionActionBody()
        try:
            with db_fn(write=True) as con:
                return orch.resume_project_execution(con, project_id, reason=req.reason)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/projects/{project_id}/execution/stop")
    def stop_execution_endpoint(project_id: str, body: ExecutionActionBody | None = None):
        req = body or ExecutionActionBody()
        try:
            with db_fn(write=True) as con:
                return orch.stop_project_execution(con, project_id, reason=req.reason)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/execution/next")
    def get_next_execution_task_endpoint(project_id: str, owner_id: str = Query(default="antigravity")):
        try:
            with db_fn(write=True) as con:
                return orch.claim_next_execution_task(con, project_id, owner_id=owner_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/execution/queue")
    def get_execution_queue_endpoint(project_id: str):
        try:
            with db_fn() as con:
                return orch.get_execution_queue(con, project_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/execution/events")
    def get_orchestration_events_endpoint(project_id: str, limit: int = Query(default=200, ge=1, le=1000)):
        try:
            with db_fn() as con:
                return {"project_id": project_id, "events": orch.get_orchestration_events(con, project_id, limit=limit)}
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/execution/blocked")
    def get_blocked_execution_endpoint(project_id: str):
        try:
            with db_fn() as con:
                st = orch.get_execution_status(con, project_id)
                return {
                    "project_id": project_id,
                    "execution_status": st["execution"]["status"] if st["execution"] else None,
                    "failure_reason": st["execution"]["failure_reason"] if st["execution"] else "",
                    "blocked_modules": reng.get_blocked_modules(con, project_id),
                }
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/completion-report")
    def get_completion_report_endpoint(project_id: str):
        try:
            with db_fn(write=True) as con:
                return orch.get_completion_report(con, project_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/projects/{project_id}/execution/recover")
    def recover_execution_endpoint(project_id: str):
        try:
            with db_fn(write=True) as con:
                res = orch.recover_project_execution(con, project_id)
                if res.get("exhausted"):
                    return JSONResponse(status_code=409, content=res)
                return res
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/diagnostics")
    def get_diagnostics_endpoint():
        with db_fn() as con:
            return hard.get_operational_diagnostics(con)

    @router.get("/projects/{project_id}/invariants")
    def get_project_invariants_endpoint(project_id: str):
        with db_fn() as con:
            return hard.check_project_invariants(con, project_id)

    @router.get("/submissions/{submission_id}/integrity")
    def get_submission_integrity_endpoint(submission_id: str):
        with db_fn() as con:
            return hard.verify_submission_evidence_integrity(con, submission_id)

    @router.post("/admin/backup")
    def backup_database_endpoint():
        from backend import app as app_module

        return hard.backup_database(app_module.DB_PATH)

    return router

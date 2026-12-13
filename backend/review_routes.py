from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend import project_store as pstore
from backend import review_engine as reng
from backend.state_machine import StateTransitionError


class RequestReviewBody(BaseModel):
    submission_id: str | None = Field(default=None, max_length=64)
    actor: str = Field(default="system", max_length=64)
    ttl_seconds: int = Field(default=1800, ge=60, le=86400)


class RetryBudgetUpdate(BaseModel):
    max_correction_retries: int = Field(ge=0, le=20)


class ProcessReviewBody(BaseModel):
    auto_complete_on_approval: bool = False


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(exc, pstore.NotFoundError):
        return HTTPException(404, str(exc))
    if isinstance(exc, (pstore.ConflictError, StateTransitionError)):
        return HTTPException(409, str(exc))
    if isinstance(exc, (pstore.DomainValidationError, reng.ReviewValidationError)):
        return HTTPException(422, str(exc))
    raise exc


def create_review_router(db_fn: Callable[..., Any], require_token_dep: Callable[..., Any]) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_token_dep)])

    @router.patch("/projects/{project_id}/retry-budget")
    def update_retry_budget_endpoint(project_id: str, body: RetryBudgetUpdate):
        try:
            with db_fn(write=True) as con:
                pstore.get_project(con, project_id)
                con.execute(
                    "UPDATE projects SET max_correction_retries=?, updated_at=? WHERE id=?",
                    (body.max_correction_retries, pstore._now(), project_id),
                )
                return {"ok": True, "project_id": project_id, "max_correction_retries": body.max_correction_retries}
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/modules/{module_id}/request-review")
    def request_module_review_endpoint(module_id: str, body: RequestReviewBody | None = None):
        req = body or RequestReviewBody()
        try:
            with db_fn(write=True) as con:
                return reng.request_module_review(
                    con,
                    module_id,
                    submission_id=req.submission_id,
                    actor=req.actor,
                    ttl_seconds=req.ttl_seconds,
                )
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/modules/{module_id}/review-status")
    def get_module_review_status_endpoint(module_id: str):
        try:
            with db_fn() as con:
                return reng.get_module_review_status(con, module_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/modules/{module_id}/review-history")
    def get_module_review_history_endpoint(module_id: str):
        try:
            with db_fn() as con:
                mod = pstore.get_module(con, module_id)
                revs = con.execute(
                    "SELECT * FROM reviews WHERE module_id=? ORDER BY review_attempt_number ASC, rowid ASC",
                    (module_id,),
                ).fetchall()
                subs = con.execute(
                    "SELECT * FROM submissions WHERE module_id=? ORDER BY created_at ASC, rowid ASC",
                    (module_id,),
                ).fetchall()
                return {
                    "module_id": mod["id"],
                    "status": mod["status"],
                    "review_attempt_count": mod["review_attempt_count"],
                    "submissions": [pstore._serialize_submission(s) for s in subs],
                    "reviews": [reng._serialize_extended_review(r) for r in revs],
                }
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/reviews/{review_id}")
    def get_review_endpoint(review_id: str):
        try:
            with db_fn() as con:
                return reng.get_review_by_id(con, review_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/reviews/{review_id}/process")
    def process_review_endpoint(review_id: str, body: ProcessReviewBody | None = None):
        req = body or ProcessReviewBody()
        try:
            with db_fn(write=True) as con:
                rev = reng.get_review_by_id(con, review_id)
                mod = pstore.get_module(con, rev["module_id"])
                if req.auto_complete_on_approval and mod["status"] == "approved":
                    mod = pstore.transition_module(
                        con,
                        mod["id"],
                        "completed",
                        actor="system",
                        reason="Completed after review processing",
                    )
                return {"review": rev, "module": mod}
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/modules/{module_id}/acceptance-criteria")
    def get_acceptance_criteria_endpoint(module_id: str):
        try:
            with db_fn() as con:
                return reng.get_acceptance_criteria_status(con, module_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/blocked-modules")
    def get_blocked_modules_endpoint(project_id: str):
        try:
            with db_fn() as con:
                return {"project_id": project_id, "blocked_modules": reng.get_blocked_modules(con, project_id)}
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/modules/{module_id}/attempt-history")
    def get_attempt_history_endpoint(module_id: str):
        try:
            with db_fn() as con:
                return reng.get_module_attempt_history(con, module_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/pending-corrections")
    def get_pending_corrections_endpoint(project_id: str):
        try:
            with db_fn() as con:
                return {"project_id": project_id, "pending_corrections": reng.get_pending_corrections(con, project_id)}
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/modules/{module_id}/retry-review")
    def retry_module_review_endpoint(module_id: str):
        try:
            with db_fn(write=True) as con:
                return reng.retry_module_review(con, module_id)
        except Exception as exc:
            raise _handle_error(exc)

    return router

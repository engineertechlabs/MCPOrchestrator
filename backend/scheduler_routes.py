from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend import project_store as pstore
from backend import resource_manager as res_mgr
from backend import scheduler as sched
from backend.state_machine import StateTransitionError


class SchedulerActionBody(BaseModel):
    worker_id: str = Field(default="scheduler-main", max_length=64)
    reason: str = Field(default="Requested by operator", max_length=500)


class SchedulerConfigUpdate(BaseModel):
    max_concurrent_projects: int | None = None
    max_concurrent_active_tasks: int | None = None
    max_active_tasks_per_project: int | None = None
    max_bridge_concurrency: int | None = None
    policy: str | None = None
    default_priority: int | None = None
    aging_seconds: float | None = None
    poll_interval_seconds: float | None = None
    lease_duration_seconds: int | None = None
    max_dispatch_retries: int | None = None
    cpu_threshold_percent: float | None = None
    memory_threshold_percent: float | None = None
    min_available_memory_mb: float | None = None
    max_queue_depth: int | None = None


class ProjectSchedulingUpdate(BaseModel):
    priority: int | None = None
    max_active_tasks: int | None = None


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(exc, pstore.NotFoundError):
        return HTTPException(404, str(exc))
    if isinstance(exc, (pstore.ConflictError, StateTransitionError)):
        return HTTPException(409, str(exc))
    if isinstance(exc, pstore.DomainValidationError):
        return HTTPException(422, str(exc))
    raise exc


def create_scheduler_router(db_fn: Callable[..., Any], require_token_dep: Callable[..., Any]) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_token_dep)])

    @router.post("/scheduler/start")
    def start_scheduler_endpoint(body: SchedulerActionBody | None = None):
        req = body or SchedulerActionBody()
        try:
            with db_fn(write=True) as con:
                return sched.start_scheduler(con, worker_id=req.worker_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/scheduler/status")
    def get_scheduler_status_endpoint():
        with db_fn() as con:
            return sched.get_scheduler_status(con)

    @router.post("/scheduler/pause")
    def pause_scheduler_endpoint(body: SchedulerActionBody | None = None):
        req = body or SchedulerActionBody()
        try:
            with db_fn(write=True) as con:
                return sched.pause_scheduler(con, reason=req.reason)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/scheduler/resume")
    def resume_scheduler_endpoint():
        try:
            with db_fn(write=True) as con:
                return sched.resume_scheduler(con)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/scheduler/stop")
    def stop_scheduler_endpoint():
        try:
            with db_fn(write=True) as con:
                return sched.stop_scheduler(con)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/scheduler/recover")
    def recover_scheduler_endpoint(body: SchedulerActionBody | None = None):
        req = body or SchedulerActionBody()
        try:
            with db_fn(write=True) as con:
                return sched.recover_scheduler(con, worker_id=req.worker_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/scheduler/cycle")
    def run_scheduler_cycle_endpoint(body: SchedulerActionBody | None = None):
        req = body or SchedulerActionBody()
        try:
            with db_fn(write=True) as con:
                return sched.run_scheduler_cycle(con, worker_id=req.worker_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/scheduler/config")
    def get_scheduler_config_endpoint():
        with db_fn() as con:
            return sched.get_scheduler_config(con)

    @router.patch("/scheduler/config")
    def update_scheduler_config_endpoint(body: SchedulerConfigUpdate):
        try:
            with db_fn(write=True) as con:
                return sched.update_scheduler_config(con, **body.model_dump(exclude_none=True))
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/scheduler/eligible-projects")
    def get_eligible_projects_endpoint():
        with db_fn() as con:
            return {"eligible_projects": sched.get_eligible_projects(con)}

    @router.get("/scheduler/decisions")
    def get_scheduler_decisions_endpoint(project_id: str | None = Query(default=None), limit: int = Query(default=100, ge=1, le=500)):
        with db_fn() as con:
            return {"decisions": sched.get_scheduler_decisions(con, project_id=project_id, limit=limit)}

    @router.get("/scheduler/events")
    def get_scheduler_events_endpoint(limit: int = Query(default=50, ge=1, le=200)):
        with db_fn() as con:
            return {
                "runs": sched.get_scheduler_runs(con, limit=limit),
                "decisions": sched.get_scheduler_decisions(con, limit=limit),
            }

    @router.get("/scheduler/resources")
    def get_resource_metrics_endpoint():
        with db_fn() as con:
            cfg = sched.get_scheduler_config(con)
            return res_mgr.evaluate_resources(con, cfg)

    @router.get("/scheduler/queue-stats")
    def get_queue_stats_endpoint():
        with db_fn() as con:
            return sched.get_queue_stats(con)

    @router.get("/projects/{project_id}/scheduling")
    def get_project_scheduling_endpoint(project_id: str):
        try:
            with db_fn() as con:
                return sched.get_project_scheduling_config(con, project_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.patch("/projects/{project_id}/scheduling")
    def update_project_scheduling_endpoint(project_id: str, body: ProjectSchedulingUpdate):
        try:
            with db_fn(write=True) as con:
                return sched.update_project_scheduling_config(
                    con,
                    project_id,
                    priority=body.priority,
                    max_active_tasks=body.max_active_tasks,
                )
        except Exception as exc:
            raise _handle_error(exc)

    return router

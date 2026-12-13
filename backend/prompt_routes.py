from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend import context_engine as ctx_eng
from backend import project_store as pstore
from backend import prompt_store as pr_store
from backend.state_machine import StateTransitionError


class AuthorizeExecutionRequest(BaseModel):
    authorized_by: str = Field(default="user", max_length=64)


class ConversationAssociateRequest(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=200)
    conversation_url: str = Field(default="", max_length=1000)
    actor: str = Field(default="user", max_length=64)


class PromptGenerateRequest(BaseModel):
    actor: str = Field(default="system", max_length=64)
    ttl_seconds: int = Field(default=1800, ge=60, le=86400)


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(exc, pstore.NotFoundError):
        return HTTPException(404, str(exc))
    if isinstance(exc, (pstore.ConflictError, StateTransitionError)):
        return HTTPException(409, str(exc))
    if isinstance(exc, pstore.DomainValidationError):
        return HTTPException(422, str(exc))
    raise exc


def create_prompt_router(db_fn: Callable[..., Any], require_token_dep: Callable[..., Any]) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_token_dep)])

    @router.post("/projects/{project_id}/authorize")
    def authorize_execution_endpoint(project_id: str, body: AuthorizeExecutionRequest | None = None):
        req = body or AuthorizeExecutionRequest()
        try:
            with db_fn(write=True) as con:
                return pr_store.authorize_project_execution(con, project_id, authorized_by=req.authorized_by)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/projects/{project_id}/conversation")
    def set_conversation_endpoint(project_id: str, body: ConversationAssociateRequest):
        try:
            with db_fn(write=True) as con:
                return pr_store.set_project_conversation(
                    con,
                    project_id,
                    conversation_id=body.conversation_id,
                    conversation_url=body.conversation_url,
                    actor=body.actor,
                )
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/context")
    def get_project_context_endpoint(
        project_id: str,
        module_id: str | None = Query(default=None),
        max_chars: int = Query(default=24000, ge=1000, le=100000),
    ):
        try:
            with db_fn() as con:
                if module_id:
                    return ctx_eng.build_module_context(con, module_id, max_chars=max_chars)
                nxt = pstore.get_next_eligible_module(con, project_id)
                if not nxt:
                    return {
                        "project": pstore.get_project(con, project_id),
                        "next_eligible_module": None,
                        "message": "No eligible module found; pass module_id to inspect a specific module context.",
                    }
                return ctx_eng.build_module_context(con, nxt["id"], max_chars=max_chars)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/modules/{module_id}/generate-prompt")
    def generate_implementation_prompt_endpoint(module_id: str, body: PromptGenerateRequest | None = None):
        req = body or PromptGenerateRequest()
        try:
            with db_fn(write=True) as con:
                return pr_store.request_implementation_prompt(
                    con,
                    module_id,
                    actor=req.actor,
                    ttl_seconds=req.ttl_seconds,
                )
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/modules/{module_id}/generate-correction")
    def generate_correction_prompt_endpoint(module_id: str, body: PromptGenerateRequest | None = None):
        req = body or PromptGenerateRequest()
        try:
            with db_fn(write=True) as con:
                return pr_store.request_correction_prompt(
                    con,
                    module_id,
                    actor=req.actor,
                    ttl_seconds=req.ttl_seconds,
                )
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/modules/{module_id}/prompts")
    def get_module_prompts_endpoint(module_id: str):
        try:
            with db_fn() as con:
                return {"module_id": module_id, "prompts": pr_store.get_module_prompts(con, module_id)}
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/prompts/{prompt_id}")
    def get_prompt_endpoint(prompt_id: str):
        try:
            with db_fn() as con:
                return pr_store.get_prompt_by_id(con, prompt_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/projects/{project_id}/prompt-history")
    def get_prompt_history_endpoint(project_id: str):
        try:
            with db_fn() as con:
                return pr_store.get_project_prompt_history(con, project_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.get("/bridge/requests/{request_id}")
    def get_bridge_request_endpoint(request_id: str):
        try:
            with db_fn() as con:
                return pr_store.get_bridge_request_status(con, request_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/bridge/requests/{request_id}/retry")
    def retry_bridge_request_endpoint(request_id: str):
        try:
            with db_fn(write=True) as con:
                return pr_store.retry_bridge_request(con, request_id)
        except Exception as exc:
            raise _handle_error(exc)

    @router.post("/bridge/requests/{request_id}/cancel")
    def cancel_bridge_request_endpoint(request_id: str):
        try:
            with db_fn(write=True) as con:
                return pr_store.cancel_bridge_request(con, request_id)
        except Exception as exc:
            raise _handle_error(exc)

    return router

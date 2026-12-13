from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.brave_cdp_connector import (
    BraveCDPError,
    BraveCDPConnector,
    BrowserSecurityError,
    ConnectionAuthorizationDeniedError,
    DevToolsActivePortMalformedError,
    PlaywrightInitializationError,
)
from backend.browser_adapters import UnsupportedBrowserOperationError
from backend.browser_config import BrowserConfig, load_browser_config
from backend.browser_manager import BrowserManager


class NavigateBody(BaseModel):
    url: str = Field(min_length=1, max_length=2000)
    tab_index: int | None = None
    url_match: str | None = Field(default=None, max_length=500)
    wait_until: str = Field(default="domcontentloaded", max_length=40)


class CreateTabBody(BaseModel):
    url: str | None = Field(default=None, max_length=2000)
    context_index: int = 0


class PageContentBody(BaseModel):
    tab_index: int | None = None
    url_match: str | None = Field(default=None, max_length=500)
    max_length: int = 20000


class InspectDomBody(BaseModel):
    selector: str = Field(min_length=1, max_length=500)
    tab_index: int | None = None
    url_match: str | None = Field(default=None, max_length=500)
    limit: int = 25


class OpenLoginBody(BaseModel):
    url: str = Field(default="https://chatgpt.com", min_length=1, max_length=500)


class CheckAuthBody(BaseModel):
    target: str = Field(default="chatgpt.com", min_length=1, max_length=200)


class SelectBrowserBody(BaseModel):
    browser: str = Field(min_length=1, max_length=40)
    connection_mode: str | None = Field(default=None, max_length=40)
    executable_path: str | None = Field(default=None, max_length=500)


class BrowserConfigUpdateBody(BaseModel):
    provider: str | None = None
    connection_mode: str | None = None
    auto_discover: bool | None = None
    user_data_dir: str | None = None
    devtools_active_port_file: str | None = None
    host: str | None = None
    executable_path: str | None = None


def _error_to_http(exc: BraveCDPError) -> HTTPException:
    if isinstance(exc, (BrowserSecurityError, ConnectionAuthorizationDeniedError)):
        status = 403
    elif isinstance(exc, (DevToolsActivePortMalformedError, UnsupportedBrowserOperationError)) or exc.code in (
        "INVALID_SELECTOR",
        "TAB_INDEX_OUT_OF_RANGE",
        "CONTEXT_INDEX_OUT_OF_RANGE",
    ):
        status = 422
    elif exc.code == "TAB_NOT_FOUND":
        status = 404
    elif isinstance(exc, PlaywrightInitializationError):
        status = 503
    else:
        status = 409
    return HTTPException(status_code=status, detail=exc.to_dict())


def create_browser_router(
    require_token_dep: Callable[..., Any],
    *,
    connector: BraveCDPConnector | None = None,
    config: BrowserConfig | None = None,
    db_fn: Callable[..., Any] | None = None,
    manager: BrowserManager | None = None,
) -> APIRouter:
    """Create FastAPI router for cross-browser integration (Chromium CDP + Firefox WebDriver)."""
    router = APIRouter(dependencies=[Depends(require_token_dep)])
    mgr = manager or BrowserManager(
        config=config or load_browser_config(),
        brave_connector=connector,
    )

    @router.get("/browser/discover")
    async def browser_discover_endpoint(probe_version: bool = Query(default=True)):
        browsers = mgr.discovery.discover_all(probe_version=probe_version)
        return {
            "ok": True,
            "selected_browser": mgr.config.provider,
            "browsers": browsers,
        }

    @router.post("/browser/select")
    async def browser_select_endpoint(body: SelectBrowserBody):
        try:
            return mgr.select_browser(
                body.browser,
                connection_mode=body.connection_mode,
                executable_path=body.executable_path,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except BraveCDPError as exc:
            raise _error_to_http(exc)

    @router.get("/browser/config")
    async def browser_get_config_endpoint():
        return {"ok": True, "config": mgr.config.to_dict()}

    @router.patch("/browser/config")
    async def browser_update_config_endpoint(body: BrowserConfigUpdateBody):
        try:
            return mgr.update_config(body.model_dump(exclude_none=True))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    @router.get("/browser/status")
    async def browser_status_endpoint(auto_connect: bool = Query(default=False)):
        adapter = mgr.get_adapter()
        try:
            if auto_connect and not adapter.is_connected():
                return await adapter.connect()
            return adapter.get_status()
        except BraveCDPError as exc:
            raise _error_to_http(exc)

    @router.get("/browser/diagnostics")
    async def browser_diagnostics_endpoint():
        diag = await mgr.get_diagnostics()
        bridge_info: dict[str, Any] = {
            "active_bridge_requests": 0,
            "pending_bridge_requests": 0,
            "last_response_at": None,
            "active_request": None,
            "bound_conversations": [],
        }
        if db_fn is not None:
            with db_fn() as con:
                active_row = con.execute(
                    "SELECT id, task_id, kind, status, project_id, module_id, conversation_id, created_at FROM bridge_queue WHERE status IN ('leased', 'in_progress', 'delivered') ORDER BY id DESC LIMIT 1"
                ).fetchone()
                pending_count = con.execute(
                    "SELECT COUNT(*) AS c FROM bridge_queue WHERE status = 'pending'"
                ).fetchone()["c"]
                active_count = con.execute(
                    "SELECT COUNT(*) AS c FROM bridge_queue WHERE status IN ('leased', 'in_progress', 'delivered')"
                ).fetchone()["c"]
                last_resp = con.execute(
                    "SELECT MAX(COALESCE(delivered_at, created_at)) AS ts FROM bridge_queue WHERE status = 'answered'"
                ).fetchone()["ts"]
                bound_rows = con.execute(
                    "SELECT id AS project_id, name, conversation_id, status FROM projects WHERE conversation_id IS NOT NULL AND conversation_id != '' ORDER BY updated_at DESC LIMIT 20"
                ).fetchall()
                bridge_info = {
                    "active_bridge_requests": active_count,
                    "pending_bridge_requests": pending_count,
                    "last_response_at": last_resp,
                    "active_request": dict(active_row) if active_row else None,
                    "bound_conversations": [dict(r) for r in bound_rows],
                }
        diag["bridge"] = bridge_info
        return diag

    @router.post("/browser/connect")
    async def browser_connect_endpoint():
        try:
            return await mgr.get_adapter().connect()
        except BraveCDPError as exc:
            raise _error_to_http(exc)

    @router.post("/browser/disconnect")
    async def browser_disconnect_endpoint():
        return await mgr.get_adapter().disconnect()

    @router.post("/browser/reconnect")
    async def browser_reconnect_endpoint():
        try:
            return await mgr.get_adapter().reconnect()
        except BraveCDPError as exc:
            raise _error_to_http(exc)

    @router.post("/browser/launch-dedicated")
    async def browser_launch_dedicated_endpoint(port: int | None = Query(default=None), headless: bool = Query(default=False)):
        try:
            return await mgr.get_adapter().launch_dedicated(port=port, headless=headless)
        except BraveCDPError as exc:
            raise _error_to_http(exc)

    @router.post("/browser/stop-dedicated")
    async def browser_stop_dedicated_endpoint():
        return await mgr.get_adapter().stop_managed_session()

    @router.post("/browser/open-login")
    async def browser_open_login_endpoint(body: OpenLoginBody | None = None):
        req = body or OpenLoginBody()
        try:
            return await mgr.get_adapter().open_login(url=req.url)
        except BraveCDPError as exc:
            raise _error_to_http(exc)

    @router.post("/browser/check-auth")
    async def browser_check_auth_endpoint(body: CheckAuthBody | None = None):
        req = body or CheckAuthBody()
        return await mgr.get_adapter().check_target_auth_state(url_contains=req.target)

    @router.post("/browser/run-e2e-test")
    async def browser_run_e2e_test_endpoint():
        adapter = mgr.get_adapter()
        auth = await adapter.check_target_auth_state(url_contains="chatgpt.com")
        if auth.get("auth_state") != "authenticated":
            raise HTTPException(
                status_code=409,
                detail={
                    "ok": False,
                    "error_code": "BROWSER_NOT_AUTHENTICATED",
                    "auth_state": auth.get("auth_state"),
                    "message": auth.get("reason") or "Complete interactive login in the browser before running E2E test.",
                },
            )
        return {
            "ok": True,
            "browser": adapter.browser_name,
            "auth_state": auth["auth_state"],
            "tabs_matched": auth["tabs_matched"],
            "message": "Browser is authenticated and ready for live bridge task execution.",
        }

    @router.get("/browser/tabs")
    async def browser_list_tabs_endpoint(
        url_contains: str | None = Query(default=None),
        title_contains: str | None = Query(default=None),
    ):
        adapter = mgr.get_adapter()
        try:
            if url_contains or title_contains:
                tabs = await adapter.find_tabs(url_contains=url_contains, title_contains=title_contains)
            else:
                tabs = await adapter.list_tabs()
            return {"ok": True, "browser": adapter.browser_name, "count": len(tabs), "tabs": tabs}
        except BraveCDPError as exc:
            raise _error_to_http(exc)

    @router.get("/browser/active-tabs")
    async def browser_active_tabs_endpoint():
        adapter = mgr.get_adapter()
        try:
            tabs = await adapter.get_active_tabs()
            return {"ok": True, "browser": adapter.browser_name, "count": len(tabs), "tabs": tabs}
        except BraveCDPError as exc:
            raise _error_to_http(exc)

    @router.post("/browser/navigate")
    async def browser_navigate_endpoint(body: NavigateBody):
        try:
            return await mgr.get_adapter().navigate(
                body.url,
                tab_index=body.tab_index,
                url_match=body.url_match,
                wait_until=body.wait_until,
            )
        except BraveCDPError as exc:
            raise _error_to_http(exc)

    @router.post("/browser/tabs")
    async def browser_create_tab_endpoint(body: CreateTabBody):
        try:
            return await mgr.get_adapter().create_tab(url=body.url, context_index=body.context_index)
        except BraveCDPError as exc:
            raise _error_to_http(exc)

    @router.post("/browser/page-content")
    async def browser_page_content_endpoint(body: PageContentBody):
        try:
            return await mgr.get_adapter().get_page_content(
                tab_index=body.tab_index,
                url_match=body.url_match,
                max_length=body.max_length,
            )
        except BraveCDPError as exc:
            raise _error_to_http(exc)

    @router.post("/browser/inspect-dom")
    async def browser_inspect_dom_endpoint(body: InspectDomBody):
        try:
            return await mgr.get_adapter().inspect_dom(
                body.selector,
                tab_index=body.tab_index,
                url_match=body.url_match,
                limit=body.limit,
            )
        except BraveCDPError as exc:
            raise _error_to_http(exc)

    return router

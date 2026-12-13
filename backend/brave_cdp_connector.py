from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx

from backend.browser_config import BrowserConfig, load_browser_config

logger = logging.getLogger("mcporchestrator.brave_cdp")

_SENSITIVE_PATTERNS = [
    re.compile(r"(?i)(authorization\s*[:=]\s*)(bearer\s+)?[^\s,;\"']+"),
    re.compile(r"(?i)(cookie\s*[:=]\s*)[^\n\r;]+"),
    re.compile(r"(?i)(set-cookie\s*[:=]\s*)[^\n\r;]+"),
    re.compile(r"(?i)(password|passwd|secret|session[_-]?token|access[_-]?token|api[_-]?key)(\s*[:=]\s*)[^\s,;\"']+"),
]

_SENSITIVE_ATTRS = frozenset({"value", "data-token", "data-secret", "authorization"})


def redact_sensitive_text(text: str, *, allow_sensitive: bool = False) -> str:
    """Redact credentials, cookies, and authorization tokens from logs and diagnostics."""
    if allow_sensitive or not text:
        return text
    out = text
    for pat in _SENSITIVE_PATTERNS:
        out = pat.sub(lambda m: f"{m.group(1)}[REDACTED]" if m.lastindex and m.lastindex >= 1 else "[REDACTED]", out)
    return out


class BraveCDPError(Exception):
    """Base exception for Brave CDP integration failures."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error_code": self.code,
            "message": redact_sensitive_text(self.message),
            "details": self.details,
        }


class BraveNotRunningError(BraveCDPError):
    """Raised when Brave is not running or refuses CDP connection."""


class RemoteDebuggingDisabledError(BraveCDPError):
    """Raised when Brave is running without remote debugging enabled."""


class DevToolsActivePortMissingError(BraveCDPError):
    """Raised when DevToolsActivePort does not exist."""


class DevToolsActivePortMalformedError(BraveCDPError):
    """Raised when DevToolsActivePort is empty, partially written, or invalid."""


class StaleEndpointError(BraveCDPError):
    """Raised when DevToolsActivePort points to a dead or stale WebSocket endpoint."""


class PlaywrightInitializationError(BraveCDPError):
    """Raised when Playwright's driver cannot be started or imported."""


class ConnectionAuthorizationDeniedError(BraveCDPError):
    """Raised when Brave denies CDP connection authorization."""


class BrowserDisconnectedError(BraveCDPError):
    """Raised when an operation is attempted on a disconnected browser."""


class BrowserSecurityError(BraveCDPError):
    """Raised when a configuration or operation violates security constraints."""


@dataclass(frozen=True)
class BraveEndpoint:
    host: str
    port: int
    ws_path: str
    ws_url: str
    port_file: str
    user_data_dir: str


def discover_brave_user_data_dir(
    *,
    system_name: str | None = None,
    explicit_dir: str | Path | None = None,
    home_dir: Path | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    """Discover the normal Brave user-data directory without falling back to a temporary profile."""
    if explicit_dir:
        return Path(explicit_dir).expanduser()

    sys_name = (system_name or platform.system()).lower()
    home = home_dir or Path.home()
    env_map = env if env is not None else dict(os.environ)

    if sys_name == "linux":
        return home / ".config" / "BraveSoftware" / "Brave-Browser"
    if sys_name == "darwin":
        return home / "Library" / "Application Support" / "BraveSoftware" / "Brave-Browser"
    if sys_name == "windows":
        local_app_data = env_map.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else (home / "AppData" / "Local")
        return base / "BraveSoftware" / "Brave-Browser" / "User Data"

    raise BraveCDPError(
        "UNSUPPORTED_OS",
        f"Unsupported operating system for Brave profile discovery: {sys_name}",
    )


def validate_loopback_host(host: str, *, expose_remote: bool = False) -> str:
    """Ensure CDP connections bind strictly to 127.0.0.1 unless explicitly overridden."""
    normalized = (host or "127.0.0.1").strip()
    if not expose_remote and normalized not in ("127.0.0.1", "localhost"):
        raise BrowserSecurityError(
            "NON_LOOPBACK_CDP_HOST",
            f"Refusing non-loopback CDP host '{normalized}' when expose_remote=false.",
            details={"host": normalized},
        )
    return normalized


def resolve_devtools_active_port(
    *,
    config: BrowserConfig | None = None,
    system_name: str | None = None,
    home_dir: Path | None = None,
    env: dict[str, str] | None = None,
) -> BraveEndpoint:
    """Read and validate DevToolsActivePort to construct the dynamic CDP WebSocket URL."""
    cfg = config or load_browser_config()
    host = validate_loopback_host(cfg.host, expose_remote=cfg.security.expose_remote)

    if cfg.user_data_dir:
        user_data_dir = Path(cfg.user_data_dir).expanduser()
    elif cfg.auto_discover:
        user_data_dir = discover_brave_user_data_dir(
            system_name=system_name,
            home_dir=home_dir,
            env=env,
        )
    else:
        raise BraveCDPError(
            "PROFILE_DISCOVERY_DISABLED",
            "auto_discover is disabled and no user_data_dir was configured.",
        )

    port_file = (
        Path(cfg.devtools_active_port_file).expanduser()
        if cfg.devtools_active_port_file
        else (user_data_dir / "DevToolsActivePort")
    )

    if not port_file.exists():
        raise DevToolsActivePortMissingError(
            "DEVTOOLS_ACTIVE_PORT_MISSING",
            f"DevToolsActivePort not found at {port_file}. Ensure Brave is running with remote debugging enabled.",
            details={"port_file": str(port_file), "user_data_dir": str(user_data_dir)},
        )

    try:
        raw = port_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise DevToolsActivePortMalformedError(
            "DEVTOOLS_ACTIVE_PORT_UNREADABLE",
            f"Unable to read DevToolsActivePort at {port_file}: {exc}",
            details={"port_file": str(port_file)},
        ) from exc

    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if len(lines) < 2:
        raise DevToolsActivePortMalformedError(
            "DEVTOOLS_ACTIVE_PORT_INCOMPLETE",
            f"DevToolsActivePort at {port_file} is empty or partially written (expected port and WebSocket path).",
            details={"port_file": str(port_file), "line_count": len(lines)},
        )

    port_str, ws_path = lines[0], lines[1]
    try:
        port = int(port_str)
    except ValueError as exc:
        raise DevToolsActivePortMalformedError(
            "DEVTOOLS_ACTIVE_PORT_INVALID_PORT",
            f"Invalid debugging port '{port_str}' in {port_file}.",
            details={"port_file": str(port_file)},
        ) from exc

    if not (1 <= port <= 65535):
        raise DevToolsActivePortMalformedError(
            "DEVTOOLS_ACTIVE_PORT_OUT_OF_RANGE",
            f"Debugging port {port} out of range (1..65535) in {port_file}.",
            details={"port_file": str(port_file), "port": port},
        )

    if not ws_path.startswith("/devtools/browser/"):
        raise DevToolsActivePortMalformedError(
            "DEVTOOLS_ACTIVE_PORT_INVALID_PATH",
            f"Invalid WebSocket path '{ws_path}' in {port_file}; expected '/devtools/browser/<id>'.",
            details={"port_file": str(port_file)},
        )

    ws_url = f"ws://{host}:{port}{ws_path}"
    return BraveEndpoint(
        host=host,
        port=port,
        ws_path=ws_path,
        ws_url=ws_url,
        port_file=str(port_file),
        user_data_dir=str(user_data_dir),
    )


def _classify_cdp_connect_error(exc: Exception, endpoint: BraveEndpoint) -> BraveCDPError:
    msg = redact_sensitive_text(str(exc))
    low = msg.lower()
    if "403" in low or "unauthorized" in low or "forbidden" in low or "denied" in low or "permission" in low:
        return ConnectionAuthorizationDeniedError(
            "CDP_AUTHORIZATION_DENIED",
            f"Brave denied CDP connection authorization on port {endpoint.port}: {msg}",
            details={"port": endpoint.port, "host": endpoint.host},
        )
    if "econnrefused" in low or "connection refused" in low or "connect call failed" in low:
        return StaleEndpointError(
            "STALE_CDP_ENDPOINT",
            f"Could not connect to Brave CDP endpoint on {endpoint.host}:{endpoint.port} (Brave may have restarted or debugging is disabled): {msg}",
            details={"port": endpoint.port, "host": endpoint.host, "port_file": endpoint.port_file},
        )
    if "timeout" in low or "timed out" in low:
        return BraveNotRunningError(
            "CDP_CONNECTION_TIMEOUT",
            f"Timed out connecting to Brave CDP endpoint on {endpoint.host}:{endpoint.port}: {msg}",
            details={"port": endpoint.port, "host": endpoint.host},
        )
    return BraveCDPError(
        "CDP_CONNECT_FAILED",
        f"Failed to connect to Brave over CDP: {msg}",
        details={"port": endpoint.port, "host": endpoint.host},
    )


class BraveCDPConnector:
    """Manages a Playwright CDP connection to the user's already-running Brave browser."""

    def __init__(
        self,
        config: BrowserConfig | None = None,
        *,
        playwright_factory: Callable[[], Any] | None = None,
        system_name: str | None = None,
        home_dir: Path | None = None,
        env: dict[str, str] | None = None,
        connect_timeout_ms: float | None = None,
    ) -> None:
        self.config = config or load_browser_config()
        self._playwright_factory = playwright_factory
        self._system_name = system_name
        self._home_dir = home_dir
        self._env = env
        self._connect_timeout_ms = connect_timeout_ms

        self._playwright_cm: Any = None
        self._playwright: Any = None
        self._browser: Any = None
        self._endpoint: BraveEndpoint | None = None
        self._connected_at: float | None = None
        self._last_success_at: float | None = None
        self._reconnect_attempts: int = 0
        self._session_id: str | None = None
        self._last_error: dict[str, Any] | None = None
        self._dedicated_process: subprocess.Popen[bytes] | None = None
        self._dedicated_pgid: int | None = None
        self._lock = asyncio.Lock()

    def is_dedicated_process_running(self) -> bool:
        return self._dedicated_process is not None and self._dedicated_process.poll() is None

    @staticmethod
    def discover_brave_executable(explicit_path: str | Path | None = None) -> Path:
        """Locate the installed Brave executable without launching any browser."""
        if explicit_path:
            p = Path(explicit_path).expanduser()
            if p.is_file():
                return p
            raise BraveCDPError("BRAVE_EXECUTABLE_NOT_FOUND", f"Configured Brave executable not found: {p}")
        for candidate in ("/opt/brave.com/brave/brave", "/usr/bin/brave-browser", "/usr/bin/brave"):
            p = Path(candidate)
            if p.is_file():
                return p
        for name in ("brave-browser", "brave"):
            found = shutil.which(name)
            if found:
                return Path(found)
        raise BraveCDPError("BRAVE_EXECUTABLE_NOT_FOUND", "Could not locate Brave executable on this system.")

    @staticmethod
    def default_dedicated_profile_dir(home_dir: Path | None = None) -> Path:
        """Return the dedicated MCPOrchestrator Brave CDP profile directory (isolated from normal Brave)."""
        return (home_dir or Path.home()) / ".config" / "mcporchestrator" / "brave-cdp-profile"

    @staticmethod
    def probe_cdp_http_endpoints(host: str, port: int, *, timeout_seconds: float = 2.0) -> dict[str, Any]:
        """Probe /json/version and /json/list on the CDP port without failing on 404 auth-mode."""
        validate_loopback_host(host, expose_remote=False)
        base = f"http://{host}:{port}"
        out: dict[str, Any] = {
            "host": host,
            "port": port,
            "json_version_ok": False,
            "json_list_ok": False,
            "auth_mode": "unreachable",
            "browser": None,
            "webSocketDebuggerUrl": None,
            "tabs_count": 0,
        }
        try:
            with httpx.Client(timeout=timeout_seconds) as client:
                rv = client.get(f"{base}/json/version")
                if rv.status_code == 200:
                    data = rv.json()
                    out["json_version_ok"] = True
                    out["auth_mode"] = "traditional"
                    out["browser"] = data.get("Browser")
                    out["webSocketDebuggerUrl"] = data.get("webSocketDebuggerUrl")
                elif rv.status_code == 404:
                    out["auth_mode"] = "authorization_based"
                elif rv.status_code in (401, 403):
                    out["auth_mode"] = "authorization_denied"

                rl = client.get(f"{base}/json/list")
                if rl.status_code == 200:
                    tabs = rl.json()
                    if isinstance(tabs, list):
                        out["json_list_ok"] = True
                        out["tabs_count"] = len(tabs)
        except Exception as exc:
            out["error"] = redact_sensitive_text(str(exc))
        return out

    async def launch_dedicated_brave(
        self,
        *,
        user_data_dir: str | Path | None = None,
        port: int | None = None,
        executable: str | Path | None = None,
        startup_timeout_seconds: float = 15.0,
        headless: bool = False,
    ) -> dict[str, Any]:
        """Launch an isolated Brave CDP instance with a dedicated profile without touching normal Brave."""
        exe = self.discover_brave_executable(executable or self.config.brave_executable)
        profile_dir = Path(user_data_dir).expanduser() if user_data_dir else self.default_dedicated_profile_dir(self._home_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)
        requested_port = 0 if port is None else int(port)
        host = validate_loopback_host(self.config.host, expose_remote=self.config.security.expose_remote)

        # Update config to point at the dedicated profile so DevToolsActivePort resolves dynamically.
        self.config = BrowserConfig(
            provider=self.config.provider,
            connection_mode="dedicated_profile",
            auto_discover=False,
            user_data_dir=str(profile_dir),
            devtools_active_port_file=str(profile_dir / "DevToolsActivePort"),
            host=host,
            brave_executable=str(exe),
            executable_path=str(exe),
            reconnect=self.config.reconnect,
            security=self.config.security,
        )

        if self.is_dedicated_process_running() and self._endpoint is not None:
            probe = self.probe_cdp_http_endpoints(host, self._endpoint.port)
            if probe["json_version_ok"]:
                return {"ok": True, "already_running": True, "pid": self._dedicated_process.pid, "port": self._endpoint.port, "user_data_dir": str(profile_dir), "probe": probe}

        # Clear any stale DevToolsActivePort inside our isolated dedicated profile before launching.
        port_file = profile_dir / "DevToolsActivePort"
        if port_file.exists():
            try:
                port_file.unlink()
            except OSError:
                pass

        args = [
            str(exe),
            f"--user-data-dir={profile_dir}",
            f"--remote-debugging-port={requested_port}",
            f"--remote-debugging-address={host}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu-sandbox",
        ]
        if headless:
            args.append("--headless=new")
        args.append("about:blank")

        self._dedicated_process = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            pgid = os.getpgid(self._dedicated_process.pid)
            self._dedicated_pgid = pgid if pgid != os.getpgid(0) else None
        except OSError:
            self._dedicated_pgid = None

        deadline = time.monotonic() + max(3.0, startup_timeout_seconds)
        last_probe: dict[str, Any] = {}
        while time.monotonic() < deadline:
            if self._dedicated_process.poll() is not None:
                raise BraveNotRunningError(
                    "DEDICATED_BRAVE_EXITED",
                    f"Dedicated Brave process exited early with code {self._dedicated_process.returncode}.",
                    details={"returncode": self._dedicated_process.returncode, "user_data_dir": str(profile_dir)},
                )
            if port_file.is_file():
                try:
                    ep = self.resolve_endpoint()
                    last_probe = self.probe_cdp_http_endpoints(host, ep.port, timeout_seconds=1.0)
                    if last_probe.get("json_version_ok") and last_probe.get("json_list_ok"):
                        self._endpoint = ep
                        return {
                            "ok": True,
                            "already_running": False,
                            "pid": self._dedicated_process.pid,
                            "port": ep.port,
                            "user_data_dir": str(profile_dir),
                            "probe": last_probe,
                        }
                except BraveCDPError:
                    pass
            await asyncio.sleep(0.25)

        self.stop_dedicated_brave()
        raise BraveNotRunningError(
            "DEDICATED_BRAVE_STARTUP_TIMEOUT",
            f"Dedicated browser did not write DevToolsActivePort and expose CDP on {host} within {startup_timeout_seconds}s.",
            details={"requested_port": requested_port, "probe": last_probe},
        )

    def stop_dedicated_brave(self, *, timeout_seconds: float = 5.0) -> dict[str, Any]:
        """Terminate ONLY the dedicated MCPOrchestrator browser process group (never touches normal Brave)."""
        proc = self._dedicated_process
        pgid = self._dedicated_pgid
        self._dedicated_process = None
        self._dedicated_pgid = None
        if proc is None and pgid is None:
            return {"ok": True, "stopped": False}

        own_pgid = os.getpgid(0)
        safe_pgid = pgid if (pgid is not None and pgid > 1 and pgid != own_pgid) else None

        def _group_alive(target_pgid: int) -> bool:
            try:
                os.killpg(target_pgid, 0)
                return True
            except ProcessLookupError:
                return False
            except PermissionError:
                return True

        if safe_pgid is not None and _group_alive(safe_pgid):
            try:
                os.killpg(safe_pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        elif proc is not None and proc.poll() is None:
            proc.terminate()

        deadline = time.monotonic() + max(0.2, timeout_seconds)
        while time.monotonic() < deadline:
            proc_done = proc is None or proc.poll() is not None
            grp_alive = safe_pgid is not None and _group_alive(safe_pgid)
            if proc_done and not grp_alive:
                return {"ok": True, "stopped": True, "pid": proc.pid if proc else None, "pgid": safe_pgid, "escalated": False}
            time.sleep(0.05)

        escalated = False
        if safe_pgid is not None and _group_alive(safe_pgid):
            try:
                os.killpg(safe_pgid, signal.SIGKILL)
                escalated = True
            except ProcessLookupError:
                pass
        elif proc is not None and proc.poll() is None:
            proc.kill()
            escalated = True

        if proc is not None:
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        return {"ok": True, "stopped": True, "pid": proc.pid if proc else None, "pgid": safe_pgid, "escalated": escalated}

    def is_connected(self) -> bool:
        if self._browser is None:
            return False
        try:
            return bool(self._browser.is_connected())
        except Exception:
            return False

    def resolve_endpoint(self) -> BraveEndpoint:
        return resolve_devtools_active_port(
            config=self.config,
            system_name=self._system_name,
            home_dir=self._home_dir,
            env=self._env,
        )

    async def _ensure_playwright(self) -> Any:
        if self._playwright is not None:
            return self._playwright
        try:
            if self._playwright_factory is not None:
                cm = self._playwright_factory()
            else:
                from playwright.async_api import async_playwright

                cm = async_playwright()
            self._playwright_cm = cm
            self._playwright = await cm.start()
            return self._playwright
        except Exception as exc:
            self._playwright_cm = None
            self._playwright = None
            raise PlaywrightInitializationError(
                "PLAYWRIGHT_INIT_FAILED",
                f"Failed to initialize Playwright driver: {redact_sensitive_text(str(exc))}",
            ) from exc

    async def connect(self) -> dict[str, Any]:
        """Connect to the already-running Brave instance over CDP using DevToolsActivePort."""
        async with self._lock:
            if self.is_connected():
                return self.get_connection_status()

            try:
                endpoint = self.resolve_endpoint()
                pw = await self._ensure_playwright()
                logger.info("Connecting to Brave CDP at %s:%s", endpoint.host, endpoint.port)
                if self._connect_timeout_ms is not None:
                    browser = await pw.chromium.connect_over_cdp(endpoint.ws_url, timeout=self._connect_timeout_ms)
                else:
                    browser = await pw.chromium.connect_over_cdp(endpoint.ws_url)
                self._browser = browser
                self._endpoint = endpoint
                self._connected_at = time.time()
                self._last_success_at = self._connected_at
                self._session_id = uuid.uuid4().hex
                self._last_error = None
                return self.get_connection_status()
            except BraveCDPError as exc:
                self._last_error = exc.to_dict()
                await self._cleanup_playwright_locked()
                raise
            except Exception as exc:
                err = _classify_cdp_connect_error(exc, endpoint)  # type: ignore[possibly-undefined]
                self._last_error = err.to_dict()
                await self._cleanup_playwright_locked()
                raise err from exc

    async def _cleanup_playwright_locked(self) -> None:
        self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
        self._playwright = None
        self._playwright_cm = None

    async def disconnect(self) -> dict[str, Any]:
        """Disconnect the Playwright CDP client without closing the user's Brave browser."""
        async with self._lock:
            if self._browser is not None:
                try:
                    # On connect_over_cdp() browsers, Browser.close() detaches CDP without closing Brave.
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._playwright is not None:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None
                self._playwright_cm = None
            self._connected_at = None
            self._session_id = None
            return self.get_connection_status()

    async def reconnect(self) -> dict[str, Any]:
        """Re-read DevToolsActivePort and reconnect with configured bounded backoff."""
        await self.disconnect()
        if not self.config.reconnect.enabled:
            return await self.connect()

        attempts = self.config.reconnect.max_attempts
        backoff = self.config.reconnect.backoff_seconds
        last_exc: BraveCDPError | None = None
        for attempt in range(1, attempts + 1):
            self._reconnect_attempts += 1
            try:
                return await self.connect()
            except BraveCDPError as exc:
                last_exc = exc
                if attempt < attempts and backoff > 0:
                    await asyncio.sleep(backoff)
        assert last_exc is not None
        raise last_exc

    def get_browser(self) -> Any:
        if not self.is_connected():
            raise BrowserDisconnectedError(
                "BROWSER_NOT_CONNECTED",
                "Brave CDP connector is not connected.",
            )
        return self._browser

    def get_contexts(self) -> list[Any]:
        browser = self.get_browser()
        return list(browser.contexts)

    def get_pages(self) -> list[Any]:
        pages: list[Any] = []
        for ctx in self.get_contexts():
            pages.extend(list(ctx.pages))
        return pages

    def get_connection_status(self) -> dict[str, Any]:
        connected = self.is_connected()
        contexts_count = 0
        pages_count = 0
        if connected:
            try:
                ctxs = self.get_contexts()
                contexts_count = len(ctxs)
                pages_count = sum(len(c.pages) for c in ctxs)
            except Exception:
                pass
        return {
            "connected": connected,
            "provider": self.config.provider,
            "connection_mode": self.config.connection_mode,
            "host": self._endpoint.host if self._endpoint else self.config.host,
            "port": self._endpoint.port if self._endpoint else None,
            "user_data_dir": self._endpoint.user_data_dir if self._endpoint else self.config.user_data_dir,
            "port_file": self._endpoint.port_file if self._endpoint else self.config.devtools_active_port_file,
            "contexts_count": contexts_count,
            "tabs_count": pages_count,
            "connected_at": self._connected_at,
            "last_success_at": self._last_success_at,
            "reconnect_attempts": self._reconnect_attempts,
            "session_id": self._session_id if connected else None,
            "dedicated_process_running": self.is_dedicated_process_running(),
            "last_error": self._last_error,
        }


class BraveBrowserOperations:
    """High-level safe wrappers for tab listing, navigation, content reading, and DOM inspection."""

    def __init__(self, connector: BraveCDPConnector) -> None:
        self.connector = connector

    async def _ensure_connected(self) -> None:
        if not self.connector.is_connected():
            await self.connector.connect()

    async def _page_metadata(self, page: Any, *, tab_index: int, context_index: int) -> dict[str, Any]:
        url = ""
        title = ""
        is_closed = False
        try:
            is_closed = bool(page.is_closed())
        except Exception:
            pass
        try:
            url = str(page.url or "")
        except Exception:
            pass
        if not is_closed:
            try:
                title = str(await page.title())
            except Exception:
                title = ""
        return {
            "tab_index": tab_index,
            "context_index": context_index,
            "title": title,
            "url": url,
            "is_closed": is_closed,
        }

    async def list_tabs(self) -> list[dict[str, Any]]:
        await self._ensure_connected()
        tabs: list[dict[str, Any]] = []
        idx = 0
        for ctx_idx, ctx in enumerate(self.connector.get_contexts()):
            for page in list(ctx.pages):
                tabs.append(await self._page_metadata(page, tab_index=idx, context_index=ctx_idx))
                idx += 1
        return tabs

    async def get_active_tabs(self) -> list[dict[str, Any]]:
        tabs = await self.list_tabs()
        return [
            t
            for t in tabs
            if not t["is_closed"] and t["url"] and not t["url"].startswith(("devtools://", "chrome-extension://"))
        ]

    async def find_tabs(self, *, url_contains: str | None = None, title_contains: str | None = None) -> list[dict[str, Any]]:
        tabs = await self.list_tabs()
        results: list[dict[str, Any]] = []
        for t in tabs:
            if url_contains and url_contains.lower() not in t["url"].lower():
                continue
            if title_contains and title_contains.lower() not in t["title"].lower():
                continue
            results.append(t)
        return results

    def _select_page(self, *, tab_index: int | None = None, url_match: str | None = None) -> Any:
        all_pages = self.connector.get_pages()
        pages = [p for p in all_pages if not getattr(p, "is_closed", lambda: False)()]
        if not pages:
            raise BraveCDPError("NO_OPEN_TABS", "No open browser tabs found.")
        if url_match:
            needle = url_match.lower()
            for page in pages:
                if needle in str(getattr(page, "url", "") or "").lower():
                    return page
            raise BraveCDPError("TAB_NOT_FOUND", f"No tab matched url_match='{url_match}'.")
        idx = 0 if tab_index is None else tab_index
        if idx < 0 or idx >= len(pages):
            raise BraveCDPError("TAB_INDEX_OUT_OF_RANGE", f"tab_index {idx} out of range (0..{len(pages) - 1}).")
        return pages[idx]

    async def navigate(
        self,
        url: str,
        *,
        tab_index: int | None = None,
        url_match: str | None = None,
        wait_until: str = "domcontentloaded",
    ) -> dict[str, Any]:
        if not url or not url.strip().startswith(("http://", "https://", "about:")):
            raise BrowserSecurityError(
                "UNSUPPORTED_NAVIGATION_URL",
                "Only http://, https://, or about: URLs are permitted for navigation.",
            )
        await self._ensure_connected()
        page = self._select_page(tab_index=tab_index, url_match=url_match)
        await page.goto(url.strip(), wait_until=wait_until)
        return {
            "ok": True,
            "url": str(page.url or ""),
            "title": str(await page.title()),
        }

    async def create_tab(self, *, url: str | None = None, context_index: int = 0) -> dict[str, Any]:
        if url and not url.strip().startswith(("http://", "https://", "about:")):
            raise BrowserSecurityError(
                "UNSUPPORTED_NAVIGATION_URL",
                "Only http://, https://, or about: URLs are permitted when creating a tab.",
            )
        await self._ensure_connected()
        contexts = self.connector.get_contexts()
        if not contexts:
            raise BraveCDPError("NO_BROWSER_CONTEXT", "No existing browser context is available.")
        if context_index < 0 or context_index >= len(contexts):
            raise BraveCDPError(
                "CONTEXT_INDEX_OUT_OF_RANGE",
                f"context_index {context_index} out of range (0..{len(contexts) - 1}).",
            )
        page = await contexts[context_index].new_page()
        if url:
            await page.goto(url.strip(), wait_until="domcontentloaded")
        return {
            "ok": True,
            "context_index": context_index,
            "url": str(page.url or ""),
            "title": str(await page.title()),
        }

    async def get_page_content(
        self,
        *,
        tab_index: int | None = None,
        url_match: str | None = None,
        max_length: int = 20000,
    ) -> dict[str, Any]:
        await self._ensure_connected()
        page = self._select_page(tab_index=tab_index, url_match=url_match)
        title = str(await page.title())
        url = str(page.url or "")
        text = await page.evaluate("() => (document.body ? document.body.innerText : '')")
        text_str = str(text or "")
        if not self.connector.config.security.log_sensitive_data:
            text_str = redact_sensitive_text(text_str)
        limit = max(100, min(int(max_length), 100000))
        truncated = len(text_str) > limit
        return {
            "ok": True,
            "untrusted_content": True,
            "title": title,
            "url": url,
            "text": text_str[:limit],
            "truncated": truncated,
            "total_length": len(text_str),
        }

    async def inspect_dom(
        self,
        selector: str,
        *,
        tab_index: int | None = None,
        url_match: str | None = None,
        limit: int = 25,
    ) -> dict[str, Any]:
        if not selector or not selector.strip():
            raise BraveCDPError("INVALID_SELECTOR", "CSS selector must not be empty.")
        await self._ensure_connected()
        page = self._select_page(tab_index=tab_index, url_match=url_match)
        cap = max(1, min(int(limit), 100))
        elements = await page.evaluate(
            """({sel, cap, sensitiveAttrs}) => {
                const nodes = Array.from(document.querySelectorAll(sel)).slice(0, cap);
                return nodes.map((el) => {
                    const attrs = {};
                    const isPwd = el.tagName === 'INPUT' && (el.getAttribute('type') || '').toLowerCase() === 'password';
                    for (const a of Array.from(el.attributes || [])) {
                        if (sensitiveAttrs.includes(a.name.toLowerCase()) || isPwd) {
                            attrs[a.name] = '[REDACTED]';
                        } else {
                            attrs[a.name] = String(a.value).slice(0, 200);
                        }
                    }
                    return {
                        tag: el.tagName.toLowerCase(),
                        id: el.id || '',
                        classes: Array.from(el.classList || []),
                        text: isPwd ? '[REDACTED]' : (el.innerText || el.textContent || '').trim().slice(0, 300),
                        attributes: attrs,
                    };
                });
            }""",
            {"sel": selector.strip(), "cap": cap, "sensitiveAttrs": sorted(_SENSITIVE_ATTRS)},
        )
        return {
            "ok": True,
            "untrusted_content": True,
            "selector": selector.strip(),
            "url": str(page.url or ""),
            "count": len(elements),
            "elements": elements,
        }

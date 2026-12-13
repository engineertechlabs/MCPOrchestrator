from __future__ import annotations

import asyncio
import os
import platform
import shutil
import subprocess
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from backend.brave_cdp_connector import (
    BraveBrowserOperations,
    BraveCDPError,
    BraveCDPConnector,
    BraveNotRunningError,
    BrowserDisconnectedError,
    BrowserSecurityError,
    redact_sensitive_text,
)
from backend.browser_config import BrowserConfig


class UnsupportedBrowserOperationError(BraveCDPError):
    """Raised when an operation or session mode is unsupported by the selected browser adapter."""


@dataclass(frozen=True)
class BrowserCapabilities:
    browser_name: str
    display_name: str
    family: str  # "chromium" | "firefox"
    protocol: str  # "cdp" | "webdriver"
    supports_dedicated_profile: bool
    supports_attach_existing: bool
    supports_tab_listing: bool
    supports_tab_creation: bool
    supports_navigation: bool
    supports_page_content: bool
    supports_dom_inspection: bool
    supports_extension_bridge: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BrowserSpec:
    name: str
    display_name: str
    family: str
    protocol: str
    linux_binaries: tuple[str, ...]
    linux_user_data_rel: str
    supports_attach_existing: bool
    extension_family: str


BROWSER_SPECS: dict[str, BrowserSpec] = {
    "brave": BrowserSpec(
        name="brave",
        display_name="Brave Browser",
        family="chromium",
        protocol="cdp",
        linux_binaries=("/opt/brave.com/brave/brave", "brave-browser", "brave"),
        linux_user_data_rel=".config/BraveSoftware/Brave-Browser",
        supports_attach_existing=True,
        extension_family="chromium-extension",
    ),
    "chrome": BrowserSpec(
        name="chrome",
        display_name="Google Chrome",
        family="chromium",
        protocol="cdp",
        linux_binaries=("/usr/bin/google-chrome", "google-chrome", "google-chrome-stable"),
        linux_user_data_rel=".config/google-chrome",
        supports_attach_existing=True,
        extension_family="chromium-extension",
    ),
    "edge": BrowserSpec(
        name="edge",
        display_name="Microsoft Edge",
        family="chromium",
        protocol="cdp",
        linux_binaries=("/usr/bin/microsoft-edge", "microsoft-edge", "microsoft-edge-stable"),
        linux_user_data_rel=".config/microsoft-edge",
        supports_attach_existing=True,
        extension_family="chromium-extension",
    ),
    "opera": BrowserSpec(
        name="opera",
        display_name="Opera",
        family="chromium",
        protocol="cdp",
        linux_binaries=("/usr/bin/opera", "opera"),
        linux_user_data_rel=".config/opera",
        supports_attach_existing=True,
        extension_family="chromium-extension",
    ),
    "chromium": BrowserSpec(
        name="chromium",
        display_name="Chromium",
        family="chromium",
        protocol="cdp",
        linux_binaries=("/usr/bin/chromium", "chromium", "chromium-browser"),
        linux_user_data_rel=".config/chromium",
        supports_attach_existing=True,
        extension_family="chromium-extension",
    ),
    "firefox": BrowserSpec(
        name="firefox",
        display_name="Mozilla Firefox",
        family="firefox",
        protocol="webdriver",
        linux_binaries=("/usr/bin/firefox", "firefox", "firefox-esr"),
        linux_user_data_rel=".mozilla/firefox",
        supports_attach_existing=False,
        extension_family="firefox-extension",
    ),
}


class BrowserProfileManager:
    """Manages isolated dedicated automation profiles without touching normal user profiles."""

    def __init__(self, home_dir: Path | None = None) -> None:
        self.home_dir = home_dir or Path.home()

    def get_dedicated_profile_dir(self, browser_name: str, explicit_dir: str | Path | None = None) -> Path:
        if explicit_dir:
            return Path(explicit_dir).expanduser()
        if browser_name == "brave":
            return self.home_dir / ".config" / "mcporchestrator" / "brave-cdp-profile"
        return self.home_dir / ".config" / "mcporchestrator" / "profiles" / browser_name

    def ensure_dedicated_profile(self, browser_name: str, explicit_dir: str | Path | None = None) -> Path:
        path = self.get_dedicated_profile_dir(browser_name, explicit_dir=explicit_dir)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def get_default_user_profile_dir(self, browser_name: str) -> Path:
        spec = BROWSER_SPECS[browser_name]
        return self.home_dir / spec.linux_user_data_rel


class BrowserDiscovery:
    """Discovers installed browsers, executables, versions, and capabilities."""

    def __init__(self, profile_manager: BrowserProfileManager | None = None) -> None:
        self.profile_manager = profile_manager or BrowserProfileManager()

    @staticmethod
    def _find_binary(candidates: tuple[str, ...], explicit_path: str | None = None) -> Path | None:
        if explicit_path:
            p = Path(explicit_path).expanduser()
            return p if p.is_file() else None
        for cand in candidates:
            p = Path(cand)
            if p.is_file():
                return p
            found = shutil.which(cand)
            if found:
                return Path(found)
        return None

    @staticmethod
    def _read_version(exe: Path) -> str | None:
        try:
            proc = subprocess.run(
                [str(exe), "--version"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            out = (proc.stdout or proc.stderr or "").strip()
            return out.splitlines()[0].strip() if out else None
        except Exception:
            return None

    @staticmethod
    def capabilities_for(spec: BrowserSpec) -> BrowserCapabilities:
        return BrowserCapabilities(
            browser_name=spec.name,
            display_name=spec.display_name,
            family=spec.family,
            protocol=spec.protocol,
            supports_dedicated_profile=True,
            supports_attach_existing=spec.supports_attach_existing,
            supports_tab_listing=True,
            supports_tab_creation=True,
            supports_navigation=True,
            supports_page_content=True,
            supports_dom_inspection=True,
            supports_extension_bridge=True,
        )

    def inspect_browser(
        self,
        browser_name: str,
        *,
        explicit_executable: str | None = None,
        probe_version: bool = True,
    ) -> dict[str, Any]:
        key = browser_name.lower()
        if key not in BROWSER_SPECS:
            raise UnsupportedBrowserOperationError(
                "UNSUPPORTED_BROWSER",
                f"Browser '{browser_name}' is not registered in BROWSER_SPECS.",
            )
        spec = BROWSER_SPECS[key]
        exe = self._find_binary(spec.linux_binaries, explicit_path=explicit_executable)
        version = self._read_version(exe) if (exe and probe_version) else None
        caps = self.capabilities_for(spec)

        # Check WebDriver runtime availability for Firefox
        driver_available = True
        driver_note = ""
        if spec.protocol == "webdriver":
            gecko = shutil.which("geckodriver")
            try:
                import selenium  # noqa: F401
                has_sel = True
            except ImportError:
                has_sel = False
            driver_available = bool(gecko) and has_sel
            if not driver_available:
                driver_note = "Requires geckodriver and selenium for Firefox WebDriver adapter."

        installed = exe is not None and driver_available
        return {
            "browser": spec.name,
            "display_name": spec.display_name,
            "family": spec.family,
            "protocol": spec.protocol,
            "installed": exe is not None,
            "compatible": installed,
            "status": "available" if installed else ("not_installed" if exe is None else "not_supported"),
            "executable_path": str(exe) if exe else None,
            "version": version,
            "default_profile_dir": str(self.profile_manager.get_default_user_profile_dir(spec.name)),
            "dedicated_profile_dir": str(self.profile_manager.get_dedicated_profile_dir(spec.name)),
            "extension_family": spec.extension_family,
            "capabilities": caps.to_dict(),
            "notes": driver_note,
        }

    def discover_all(self, *, probe_version: bool = True) -> list[dict[str, Any]]:
        return [self.inspect_browser(name, probe_version=probe_version) for name in BROWSER_SPECS]


class BrowserAdapter(ABC):
    """Common interface for Chromium CDP and Firefox WebDriver browser adapters."""

    browser_name: str

    @abstractmethod
    def get_capabilities(self) -> BrowserCapabilities: ...

    @abstractmethod
    def is_connected(self) -> bool: ...

    @abstractmethod
    def get_status(self) -> dict[str, Any]: ...

    @abstractmethod
    async def launch_dedicated(self, *, port: int | None = None, headless: bool = False) -> dict[str, Any]: ...

    @abstractmethod
    async def connect(self) -> dict[str, Any]: ...

    @abstractmethod
    async def disconnect(self) -> dict[str, Any]: ...

    @abstractmethod
    async def reconnect(self) -> dict[str, Any]: ...

    @abstractmethod
    async def stop_managed_session(self) -> dict[str, Any]: ...

    @abstractmethod
    async def list_tabs(self) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def get_active_tabs(self) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def find_tabs(self, *, url_contains: str | None = None, title_contains: str | None = None) -> list[dict[str, Any]]: ...

    @abstractmethod
    async def navigate(self, url: str, *, tab_index: int | None = None, url_match: str | None = None, wait_until: str = "domcontentloaded") -> dict[str, Any]: ...

    @abstractmethod
    async def create_tab(self, *, url: str | None = None, context_index: int = 0) -> dict[str, Any]: ...

    @abstractmethod
    async def get_page_content(self, *, tab_index: int | None = None, url_match: str | None = None, max_length: int = 20000) -> dict[str, Any]: ...

    @abstractmethod
    async def inspect_dom(self, selector: str, *, tab_index: int | None = None, url_match: str | None = None, limit: int = 25) -> dict[str, Any]: ...

    async def check_target_auth_state(self, *, url_contains: str = "chatgpt.com") -> dict[str, Any]:
        """Classify target authentication state using observable UI/DOM evidence without reading credentials."""
        if not self.is_connected():
            return {
                "target": url_contains,
                "auth_state": "browser_not_running",
                "tab_found": False,
                "tabs_matched": 0,
                "tabs": [],
                "reason": "Browser adapter is not connected.",
            }

        try:
            all_tabs = await self.list_tabs()
        except Exception as exc:
            return {
                "target": url_contains,
                "auth_state": "connection_error",
                "tab_found": False,
                "tabs_matched": 0,
                "tabs": [],
                "reason": redact_sensitive_text(str(exc)),
            }

        open_tabs = [t for t in all_tabs if not t.get("is_closed")]
        tabs = [t for t in open_tabs if url_contains.lower() in t.get("url", "").lower()]
        login_tabs = [
            t
            for t in open_tabs
            if any(k in t.get("url", "").lower() for k in ("auth.openai.com", "/auth/login", "accounts.google.com", "login.live.com"))
        ]

        if not tabs and not login_tabs:
            return {
                "target": url_contains,
                "auth_state": "target_not_found",
                "tab_found": False,
                "tabs_matched": 0,
                "tabs": [],
                "reason": f"No open tab matching '{url_contains}'.",
            }

        if not tabs and login_tabs:
            return {
                "target": url_contains,
                "auth_state": "login_required",
                "tab_found": False,
                "tabs_matched": 0,
                "tabs": [{"tab_index": t["tab_index"], "title": t["title"], "url": t["url"]} for t in login_tabs],
                "reason": "Browser is on an authentication/login page.",
            }

        # Inspect matched tabs for challenge, login redirect, or observable authenticated composer DOM
        for tab in tabs:
            t_url = tab.get("url", "").lower()
            t_title = tab.get("title", "").lower()
            if any(k in t_url for k in ("__cf_chl", "challenge", "captcha", "turnstile")) or any(
                k in t_title for k in ("just a moment", "verify you are human", "attention required")
            ):
                return {
                    "target": url_contains,
                    "auth_state": "challenge_required",
                    "tab_found": True,
                    "tabs_matched": len(tabs),
                    "tabs": [{"tab_index": t["tab_index"], "title": t["title"], "url": t["url"]} for t in tabs],
                    "reason": "Cloudflare or anti-bot challenge detected; manual user completion required.",
                }
            if any(k in t_url for k in ("/auth/", "login", "consent")):
                return {
                    "target": url_contains,
                    "auth_state": "login_required",
                    "tab_found": True,
                    "tabs_matched": len(tabs),
                    "tabs": [{"tab_index": t["tab_index"], "title": t["title"], "url": t["url"]} for t in tabs],
                    "reason": "Target tab redirected to login/consent.",
                }

        # Probe DOM & page text on the first matched tab (never trust URL alone)
        primary_idx = tabs[0]["tab_index"]
        try:
            content = await self.get_page_content(tab_index=primary_idx, max_length=2000)
            text_low = (content.get("text") or "").lower()
            if any(k in text_low for k in ("verify you are human", "checking your browser", "enable javascript and cookies to continue")):
                auth_state = "challenge_required"
                reason = "Challenge text detected on page; manual verification required."
            elif "log in" in text_low and "sign up" in text_low:
                auth_state = "login_required"
                reason = "Unauthenticated ChatGPT landing page detected (Log in / Sign up visible)."
            else:
                dom = await self.inspect_dom(
                    "#prompt-textarea, div.ProseMirror[contenteditable='true'], textarea[placeholder]",
                    tab_index=primary_idx,
                    limit=5,
                )
                if dom.get("count", 0) > 0:
                    auth_state = "authenticated"
                    reason = "Authenticated ChatGPT prompt composer detected."
                else:
                    auth_state = "login_required"
                    reason = "ChatGPT prompt composer not detected; interactive login may be required."
        except Exception as exc:
            return {
                "target": url_contains,
                "auth_state": "connection_error",
                "tab_found": True,
                "tabs_matched": len(tabs),
                "tabs": [{"tab_index": t["tab_index"], "title": t["title"], "url": t["url"]} for t in tabs],
                "reason": redact_sensitive_text(str(exc)),
            }

        return {
            "target": url_contains,
            "auth_state": auth_state,
            "tab_found": True,
            "tabs_matched": len(tabs),
            "tabs": [{"tab_index": t["tab_index"], "title": t["title"], "url": t["url"]} for t in tabs],
            "reason": reason,
        }

    async def open_login(self, *, url: str = "https://chatgpt.com") -> dict[str, Any]:
        """Ensure an interactive non-headless browser session is open on the target login page."""
        if not url.strip().startswith(("https://", "http://")):
            raise BrowserSecurityError("UNSUPPORTED_NAVIGATION_URL", "Login URL must use https:// or http://.")
        if not self.is_connected():
            await self.launch_dedicated(headless=False)
        existing = await self.find_tabs(url_contains="chatgpt.com")
        if existing:
            return {"ok": True, "already_open": True, "tab": existing[0], "auth": await self.check_target_auth_state()}
        created = await self.create_tab(url=url.strip())
        return {"ok": True, "already_open": False, "tab": created, "auth": await self.check_target_auth_state()}


class ChromiumCDPAdapter(BrowserAdapter):
    """Adapter for Chromium-family browsers (Brave, Chrome, Edge, Opera, Chromium) via CDP."""

    def __init__(
        self,
        browser_name: str,
        config: BrowserConfig,
        *,
        discovery: BrowserDiscovery | None = None,
        profile_manager: BrowserProfileManager | None = None,
        connector: BraveCDPConnector | None = None,
    ) -> None:
        self.browser_name = browser_name
        self.spec = BROWSER_SPECS[browser_name]
        self.discovery = discovery or BrowserDiscovery()
        self.profile_manager = profile_manager or BrowserProfileManager()
        self.config = config
        self.connector = connector or BraveCDPConnector(config=config)
        self.ops = BraveBrowserOperations(self.connector)

    def get_capabilities(self) -> BrowserCapabilities:
        return self.discovery.capabilities_for(self.spec)

    def is_connected(self) -> bool:
        return self.connector.is_connected()

    def get_status(self) -> dict[str, Any]:
        st = self.connector.get_connection_status()
        st["browser"] = self.browser_name
        st["protocol"] = "cdp"
        st["capabilities"] = self.get_capabilities().to_dict()
        return st

    async def launch_dedicated(self, *, port: int | None = None, headless: bool = False) -> dict[str, Any]:
        info = self.discovery.inspect_browser(
            self.browser_name,
            explicit_executable=self.config.executable_path,
            probe_version=False,
        )
        if not info["installed"] or not info["executable_path"]:
            raise BraveNotRunningError(
                "BROWSER_NOT_INSTALLED",
                f"{self.spec.display_name} executable was not found on this machine.",
                details={"browser": self.browser_name},
            )
        profile_dir = self.profile_manager.ensure_dedicated_profile(self.browser_name, explicit_dir=self.config.user_data_dir)
        launched = await self.connector.launch_dedicated_brave(
            user_data_dir=profile_dir,
            port=port,
            executable=info["executable_path"],
            headless=headless,
        )
        conn_status = await self.connector.connect()
        return {"ok": True, "browser": self.browser_name, "launch": launched, "connection": conn_status}

    async def connect(self) -> dict[str, Any]:
        st = await self.connector.connect()
        st["browser"] = self.browser_name
        st["protocol"] = "cdp"
        return st

    async def disconnect(self) -> dict[str, Any]:
        st = await self.connector.disconnect()
        st["browser"] = self.browser_name
        st["protocol"] = "cdp"
        return st

    async def reconnect(self) -> dict[str, Any]:
        st = await self.connector.reconnect()
        st["browser"] = self.browser_name
        st["protocol"] = "cdp"
        return st

    async def stop_managed_session(self) -> dict[str, Any]:
        await self.connector.disconnect()
        res = self.connector.stop_dedicated_brave()
        res["browser"] = self.browser_name
        return res

    async def list_tabs(self) -> list[dict[str, Any]]:
        return await self.ops.list_tabs()

    async def get_active_tabs(self) -> list[dict[str, Any]]:
        return await self.ops.get_active_tabs()

    async def find_tabs(self, *, url_contains: str | None = None, title_contains: str | None = None) -> list[dict[str, Any]]:
        return await self.ops.find_tabs(url_contains=url_contains, title_contains=title_contains)

    async def navigate(self, url: str, *, tab_index: int | None = None, url_match: str | None = None, wait_until: str = "domcontentloaded") -> dict[str, Any]:
        return await self.ops.navigate(url, tab_index=tab_index, url_match=url_match, wait_until=wait_until)

    async def create_tab(self, *, url: str | None = None, context_index: int = 0) -> dict[str, Any]:
        return await self.ops.create_tab(url=url, context_index=context_index)

    async def get_page_content(self, *, tab_index: int | None = None, url_match: str | None = None, max_length: int = 20000) -> dict[str, Any]:
        return await self.ops.get_page_content(tab_index=tab_index, url_match=url_match, max_length=max_length)

    async def inspect_dom(self, selector: str, *, tab_index: int | None = None, url_match: str | None = None, limit: int = 25) -> dict[str, Any]:
        return await self.ops.inspect_dom(selector, tab_index=tab_index, url_match=url_match, limit=limit)


class FirefoxWebDriverAdapter(BrowserAdapter):
    """Adapter for Mozilla Firefox via geckodriver/WebDriver using an isolated managed profile."""

    browser_name = "firefox"

    def __init__(
        self,
        config: BrowserConfig,
        *,
        discovery: BrowserDiscovery | None = None,
        profile_manager: BrowserProfileManager | None = None,
        driver_factory: Any = None,
    ) -> None:
        self.spec = BROWSER_SPECS["firefox"]
        self.config = config
        self.discovery = discovery or BrowserDiscovery()
        self.profile_manager = profile_manager or BrowserProfileManager()
        self._driver_factory = driver_factory
        self._driver: Any = None
        self._connected_at: float | None = None
        self._last_success_at: float | None = None
        self._reconnect_attempts: int = 0
        self._session_id: str | None = None
        self._last_error: dict[str, Any] | None = None
        self._profile_dir: Path | None = None
        self._headless: bool = False

    def get_capabilities(self) -> BrowserCapabilities:
        return self.discovery.capabilities_for(self.spec)

    def is_connected(self) -> bool:
        if self._driver is None:
            return False
        try:
            _ = self._driver.window_handles
            return True
        except Exception:
            self._driver = None
            return False

    def get_status(self) -> dict[str, Any]:
        connected = self.is_connected()
        tabs_count = 0
        if connected:
            try:
                tabs_count = len(self._driver.window_handles)
            except Exception:
                connected = False
        return {
            "connected": connected,
            "browser": "firefox",
            "provider": "firefox",
            "protocol": "webdriver",
            "connection_mode": "dedicated_profile",
            "host": "127.0.0.1",
            "port": None,
            "user_data_dir": str(self._profile_dir) if self._profile_dir else None,
            "contexts_count": 1 if connected else 0,
            "tabs_count": tabs_count,
            "connected_at": self._connected_at,
            "last_success_at": self._last_success_at,
            "reconnect_attempts": self._reconnect_attempts,
            "session_id": self._session_id if connected else None,
            "dedicated_process_running": connected,
            "last_error": self._last_error,
            "capabilities": self.get_capabilities().to_dict(),
        }

    def _start_webdriver_sync(self, *, headless: bool = False) -> dict[str, Any]:
        if self.is_connected():
            return self.get_status()
        profile_dir = self.profile_manager.ensure_dedicated_profile("firefox", explicit_dir=self.config.user_data_dir)
        self._profile_dir = profile_dir
        self._headless = headless
        if self._driver_factory is not None:
            self._driver = self._driver_factory(profile_dir=profile_dir, headless=headless)
        else:
            info = self.discovery.inspect_browser("firefox", explicit_executable=self.config.executable_path, probe_version=False)
            if not info["installed"] or not info["executable_path"]:
                raise BraveNotRunningError("BROWSER_NOT_INSTALLED", "Mozilla Firefox executable not found.")
            if not info["compatible"]:
                raise UnsupportedBrowserOperationError("WEBDRIVER_UNAVAILABLE", info["notes"] or "geckodriver/selenium unavailable.")
            from selenium import webdriver
            from selenium.webdriver.firefox.options import Options
            from selenium.webdriver.firefox.service import Service

            opts = Options()
            opts.binary_location = info["executable_path"]
            opts.add_argument("-profile")
            opts.add_argument(str(profile_dir))
            if headless:
                opts.add_argument("-headless")
            gecko = shutil.which("geckodriver") or "/usr/bin/geckodriver"
            self._driver = webdriver.Firefox(service=Service(executable_path=gecko), options=opts)
            ext_dir = Path(__file__).resolve().parent.parent / "firefox-extension"
            if (ext_dir / "manifest.json").is_file():
                try:
                    self._driver.install_addon(str(ext_dir), temporary=True)
                except Exception:
                    pass
            self._driver.get("about:blank")

        self._connected_at = time.time()
        self._last_success_at = self._connected_at
        self._session_id = uuid.uuid4().hex
        self._last_error = None
        return self.get_status()

    async def launch_dedicated(self, *, port: int | None = None, headless: bool = False) -> dict[str, Any]:
        status = await asyncio.to_thread(self._start_webdriver_sync, headless=headless)
        return {"ok": True, "browser": "firefox", "connection": status}

    async def connect(self) -> dict[str, Any]:
        if self.config.connection_mode == "existing_instance":
            raise UnsupportedBrowserOperationError(
                "FIREFOX_ATTACH_UNSUPPORTED",
                "Attaching to an existing normal Firefox session is unsupported; use 'dedicated_profile' mode via launch-dedicated.",
            )
        return await asyncio.to_thread(self._start_webdriver_sync, headless=self._headless)

    def _quit_sync(self) -> None:
        drv = self._driver
        self._driver = None
        self._connected_at = None
        self._session_id = None
        if drv is not None:
            try:
                drv.quit()
            except Exception:
                pass

    async def disconnect(self) -> dict[str, Any]:
        await asyncio.to_thread(self._quit_sync)
        return self.get_status()

    async def stop_managed_session(self) -> dict[str, Any]:
        await self.disconnect()
        return {"ok": True, "stopped": True, "browser": "firefox"}

    async def reconnect(self) -> dict[str, Any]:
        self._reconnect_attempts += 1
        await self.disconnect()
        status = await asyncio.to_thread(self._start_webdriver_sync, headless=self._headless)
        return status

    def _require_driver(self) -> Any:
        if not self.is_connected():
            raise BrowserDisconnectedError("BROWSER_NOT_CONNECTED", "Firefox WebDriver session is not connected.")
        return self._driver

    def _list_tabs_sync(self) -> list[dict[str, Any]]:
        drv = self._require_driver()
        handles = list(drv.window_handles)
        current = drv.current_window_handle
        tabs: list[dict[str, Any]] = []
        for idx, h in enumerate(handles):
            drv.switch_to.window(h)
            tabs.append(
                {
                    "tab_index": idx,
                    "context_index": 0,
                    "title": str(drv.title or ""),
                    "url": str(drv.current_url or ""),
                    "is_closed": False,
                }
            )
        if current in handles:
            drv.switch_to.window(current)
        return tabs

    async def list_tabs(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._list_tabs_sync)

    async def get_active_tabs(self) -> list[dict[str, Any]]:
        tabs = await self.list_tabs()
        return [t for t in tabs if t["url"] and not t["url"].startswith(("about:devtools", "moz-extension://"))]

    async def find_tabs(self, *, url_contains: str | None = None, title_contains: str | None = None) -> list[dict[str, Any]]:
        tabs = await self.list_tabs()
        return [
            t
            for t in tabs
            if (not url_contains or url_contains.lower() in t["url"].lower())
            and (not title_contains or title_contains.lower() in t["title"].lower())
        ]

    def _select_window_sync(self, *, tab_index: int | None = None, url_match: str | None = None) -> Any:
        drv = self._require_driver()
        handles = list(drv.window_handles)
        if not handles:
            raise BraveCDPError("NO_OPEN_TABS", "No open Firefox tabs found.")
        if url_match:
            needle = url_match.lower()
            for h in handles:
                drv.switch_to.window(h)
                if needle in str(drv.current_url or "").lower():
                    return drv
            raise BraveCDPError("TAB_NOT_FOUND", f"No Firefox tab matched url_match='{url_match}'.")
        idx = 0 if tab_index is None else tab_index
        if idx < 0 or idx >= len(handles):
            raise BraveCDPError("TAB_INDEX_OUT_OF_RANGE", f"tab_index {idx} out of range (0..{len(handles) - 1}).")
        drv.switch_to.window(handles[idx])
        return drv

    async def navigate(self, url: str, *, tab_index: int | None = None, url_match: str | None = None, wait_until: str = "domcontentloaded") -> dict[str, Any]:
        if not url or not url.strip().startswith(("http://", "https://", "about:")):
            raise BrowserSecurityError("UNSUPPORTED_NAVIGATION_URL", "Only http://, https://, or about: URLs are permitted.")

        def _nav() -> dict[str, Any]:
            drv = self._select_window_sync(tab_index=tab_index, url_match=url_match)
            drv.get(url.strip())
            return {"ok": True, "url": str(drv.current_url or ""), "title": str(drv.title or "")}

        return await asyncio.to_thread(_nav)

    async def create_tab(self, *, url: str | None = None, context_index: int = 0) -> dict[str, Any]:
        if url and not url.strip().startswith(("http://", "https://", "about:")):
            raise BrowserSecurityError("UNSUPPORTED_NAVIGATION_URL", "Only http://, https://, or about: URLs are permitted.")

        def _create() -> dict[str, Any]:
            drv = self._require_driver()
            drv.switch_to.new_window("tab")
            if url:
                drv.get(url.strip())
            return {"ok": True, "context_index": 0, "url": str(drv.current_url or ""), "title": str(drv.title or "")}

        return await asyncio.to_thread(_create)

    async def get_page_content(self, *, tab_index: int | None = None, url_match: str | None = None, max_length: int = 20000) -> dict[str, Any]:
        def _read() -> dict[str, Any]:
            drv = self._select_window_sync(tab_index=tab_index, url_match=url_match)
            text = str(drv.execute_script("return document.body ? document.body.innerText : '';") or "")
            if not self.config.security.log_sensitive_data:
                text = redact_sensitive_text(text)
            limit = max(100, min(int(max_length), 100000))
            return {
                "ok": True,
                "untrusted_content": True,
                "title": str(drv.title or ""),
                "url": str(drv.current_url or ""),
                "text": text[:limit],
                "truncated": len(text) > limit,
                "total_length": len(text),
            }

        return await asyncio.to_thread(_read)

    async def inspect_dom(self, selector: str, *, tab_index: int | None = None, url_match: str | None = None, limit: int = 25) -> dict[str, Any]:
        if not selector or not selector.strip():
            raise BraveCDPError("INVALID_SELECTOR", "CSS selector must not be empty.")

        def _inspect() -> dict[str, Any]:
            drv = self._select_window_sync(tab_index=tab_index, url_match=url_match)
            cap = max(1, min(int(limit), 100))
            elements = drv.execute_script(
                """
                const sel = arguments[0], cap = arguments[1];
                const sensitive = ['value', 'data-token', 'data-secret', 'authorization'];
                return Array.from(document.querySelectorAll(sel)).slice(0, cap).map((el) => {
                    const attrs = {};
                    const isPwd = el.tagName === 'INPUT' && (el.getAttribute('type') || '').toLowerCase() === 'password';
                    for (const a of Array.from(el.attributes || [])) {
                        attrs[a.name] = (sensitive.includes(a.name.toLowerCase()) || isPwd) ? '[REDACTED]' : String(a.value).slice(0, 200);
                    }
                    return {
                        tag: el.tagName.toLowerCase(),
                        id: el.id || '',
                        classes: Array.from(el.classList || []),
                        text: isPwd ? '[REDACTED]' : (el.innerText || el.textContent || '').trim().slice(0, 300),
                        attributes: attrs,
                    };
                });
                """,
                selector.strip(),
                cap,
            )
            return {
                "ok": True,
                "untrusted_content": True,
                "selector": selector.strip(),
                "url": str(drv.current_url or ""),
                "count": len(elements or []),
                "elements": elements or [],
            }

        return await asyncio.to_thread(_inspect)

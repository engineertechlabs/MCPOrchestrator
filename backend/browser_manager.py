from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any

from backend.brave_cdp_connector import BraveCDPConnector, redact_sensitive_text
from backend.browser_adapters import (
    BROWSER_SPECS,
    BrowserAdapter,
    BrowserDiscovery,
    BrowserProfileManager,
    ChromiumCDPAdapter,
    FirefoxWebDriverAdapter,
    UnsupportedBrowserOperationError,
)
from backend.browser_config import BrowserConfig, load_browser_config, validate_browser_config


class BrowserManager:
    """Central browser selection, lifecycle, configuration, and unified diagnostics manager."""

    def __init__(
        self,
        config: BrowserConfig | None = None,
        *,
        discovery: BrowserDiscovery | None = None,
        profile_manager: BrowserProfileManager | None = None,
        brave_connector: BraveCDPConnector | None = None,
    ) -> None:
        self.config = config or load_browser_config()
        validate_browser_config(self.config)
        self.profile_manager = profile_manager or BrowserProfileManager()
        self.discovery = discovery or BrowserDiscovery(profile_manager=self.profile_manager)
        self._adapters: dict[str, BrowserAdapter] = {}
        self._live_verified: dict[str, bool] = {}

        if brave_connector is not None:
            self._adapters["brave"] = ChromiumCDPAdapter(
                "brave",
                self.config,
                discovery=self.discovery,
                profile_manager=self.profile_manager,
                connector=brave_connector,
            )

    def get_adapter(self, browser_name: str | None = None) -> BrowserAdapter:
        name = (browser_name or self.config.provider or "brave").lower()
        if name not in BROWSER_SPECS:
            raise UnsupportedBrowserOperationError(
                "UNSUPPORTED_BROWSER",
                f"Browser '{name}' is not supported. Available adapters: {', '.join(BROWSER_SPECS)}.",
            )
        if name not in self._adapters:
            spec = BROWSER_SPECS[name]
            cfg = replace(self.config, provider=name)
            if spec.family == "firefox":
                self._adapters[name] = FirefoxWebDriverAdapter(
                    cfg,
                    discovery=self.discovery,
                    profile_manager=self.profile_manager,
                )
            else:
                self._adapters[name] = ChromiumCDPAdapter(
                    name,
                    cfg,
                    discovery=self.discovery,
                    profile_manager=self.profile_manager,
                )
        return self._adapters[name]

    def select_browser(
        self,
        browser_name: str,
        *,
        connection_mode: str | None = None,
        executable_path: str | None = None,
    ) -> dict[str, Any]:
        new_cfg = replace(
            self.config,
            provider=browser_name.lower(),
            connection_mode=connection_mode or self.config.connection_mode,
            executable_path=executable_path if executable_path is not None else self.config.executable_path,
        )
        validate_browser_config(new_cfg)
        self.config = new_cfg
        # Refresh adapter with updated config if not currently connected
        if browser_name.lower() in self._adapters and not self._adapters[browser_name.lower()].is_connected():
            del self._adapters[browser_name.lower()]
        adapter = self.get_adapter(browser_name.lower())
        return {
            "ok": True,
            "selected_browser": browser_name.lower(),
            "config": self.config.to_dict(),
            "capabilities": adapter.get_capabilities().to_dict(),
        }

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        allowed = {"provider", "connection_mode", "auto_discover", "user_data_dir", "devtools_active_port_file", "host", "executable_path"}
        filtered = {k: v for k, v in updates.items() if k in allowed and v is not None}
        if "provider" in filtered:
            filtered["provider"] = str(filtered["provider"]).lower()
        new_cfg = replace(self.config, **filtered)
        validate_browser_config(new_cfg)
        self.config = new_cfg
        if new_cfg.provider in self._adapters and not self._adapters[new_cfg.provider].is_connected():
            del self._adapters[new_cfg.provider]
        return {"ok": True, "config": self.config.to_dict()}

    def mark_live_verified(self, browser_name: str, verified: bool = True) -> None:
        self._live_verified[browser_name.lower()] = verified

    async def get_diagnostics(self) -> dict[str, Any]:
        adapter = self.get_adapter()
        status = adapter.get_status()
        discovered = self.discovery.inspect_browser(
            adapter.browser_name,
            explicit_executable=self.config.executable_path,
            probe_version=True,
        )
        auth = await adapter.check_target_auth_state(url_contains="chatgpt.com")
        chatgpt_tabs = auth.get("tabs", [])

        return {
            "ok": True,
            "selected_browser": adapter.browser_name,
            "display_name": discovered["display_name"],
            "version": discovered.get("version"),
            "executable_path": discovered["executable_path"],
            "installed": discovered["installed"],
            "compatible": discovered["compatible"],
            "protocol": discovered["protocol"],
            "extension_family": discovered.get("extension_family"),
            "session_mode": status.get("connection_mode") or self.config.connection_mode,
            "cdp": status,
            "auth": auth,
            "capabilities": adapter.get_capabilities().to_dict(),
            "chatgpt_tab_available": auth.get("tab_found") if adapter.is_connected() else None,
            "chatgpt_tabs": chatgpt_tabs,
            "live_verified": self._live_verified.get(adapter.browser_name, False),
        }

    async def cleanup(self, *, timeout_per_adapter: float = 5.0) -> dict[str, Any]:
        """Close only MCPOrchestrator-owned browser sessions on shutdown with bounded timeouts."""
        logger = logging.getLogger("mcporchestrator.browser_manager")
        results: dict[str, Any] = {}
        for name, adapter in list(self._adapters.items()):
            try:
                res = await asyncio.wait_for(adapter.stop_managed_session(), timeout=timeout_per_adapter)
                results[name] = {"ok": True, "result": res}
            except Exception as exc:
                msg = redact_sensitive_text(str(exc))
                logger.warning("Browser adapter '%s' cleanup failed: %s", name, msg)
                results[name] = {"ok": False, "error": msg}
        return results

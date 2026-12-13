from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from backend.browser_adapters import BrowserDiscovery, BrowserProfileManager
from backend.browser_config import BrowserConfig
from backend.browser_manager import BrowserManager


class CrossBrowserLiveIntegrationTests(unittest.TestCase):
    """Live integration tests for every installed browser on this machine.

    Uses isolated temporary profiles and dedicated ports; never touches user profiles
    or unrelated running browser processes.
    """

    def _run_browser_live(self, browser_name: str) -> None:
        disc = BrowserDiscovery()
        info = disc.inspect_browser(browser_name, probe_version=True)
        if not info["installed"]:
            self.skipTest(f"NOT_INSTALLED: {browser_name}")
        if not info["compatible"]:
            self.skipTest(f"NOT_SUPPORTED: {browser_name} ({info['notes']})")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                pm = BrowserProfileManager(home_dir=Path(tmp))
                cfg = BrowserConfig(
                    provider=browser_name,
                    connection_mode="dedicated_profile",
                    user_data_dir=str(Path(tmp) / f"prof-{browser_name}"),
                )
                mgr = BrowserManager(config=cfg, discovery=disc, profile_manager=pm)
                adapter = mgr.get_adapter(browser_name)
                try:
                    launched = await adapter.launch_dedicated(headless=True)
                    self.assertTrue(launched["ok"])
                    self.assertTrue(adapter.is_connected())
                    if adapter.get_capabilities().protocol == "cdp":
                        self.assertGreater(adapter.get_status()["port"], 0)
                    else:
                        self.assertIsNone(adapter.get_status()["port"])

                    tabs = await adapter.list_tabs()
                    self.assertGreaterEqual(len(tabs), 1)
                    created = await adapter.create_tab(url="about:blank")
                    self.assertTrue(created["ok"])
                    content = await adapter.get_page_content(tab_index=0)
                    self.assertTrue(content["ok"])
                    dom = await adapter.inspect_dom("body", tab_index=0)
                    self.assertTrue(dom["ok"])
                    auth = await adapter.check_target_auth_state(url_contains="chatgpt.com")
                    self.assertIn("tab_found", auth)

                    # Stop/disconnect and verify detection + reconnect recovery
                    await adapter.stop_managed_session()
                    self.assertFalse(adapter.is_connected())

                    if adapter.get_capabilities().protocol == "cdp":
                        await adapter.launch_dedicated(headless=True)
                    else:
                        await adapter.reconnect()
                    self.assertTrue(adapter.is_connected())
                finally:
                    await mgr.cleanup()

        asyncio.run(_run())

    def test_live_brave(self) -> None:
        self._run_browser_live("brave")

    def test_live_chrome(self) -> None:
        self._run_browser_live("chrome")

    def test_live_chromium(self) -> None:
        self._run_browser_live("chromium")

    def test_live_firefox(self) -> None:
        self._run_browser_live("firefox")

    def test_live_edge_if_installed(self) -> None:
        self._run_browser_live("edge")

    def test_live_opera_if_installed(self) -> None:
        self._run_browser_live("opera")

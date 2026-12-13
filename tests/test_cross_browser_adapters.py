from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.browser_adapters import (
    BROWSER_SPECS,
    BrowserDiscovery,
    BrowserProfileManager,
    FirefoxWebDriverAdapter,
    UnsupportedBrowserOperationError,
)
from backend.browser_config import BrowserConfig, validate_browser_config
from backend.browser_manager import BrowserManager
from backend.browser_routes import create_browser_router


class FakeFirefoxDriver:
    def __init__(self) -> None:
        self.window_handles = ["w1"]
        self.current_window_handle = "w1"
        self.current_url = "https://chatgpt.com/c/demo"
        self.title = "ChatGPT"
        self.quit_called = False
        self.switch_to = self

    def window(self, handle: str) -> None:
        self.current_window_handle = handle

    def new_window(self, kind: str) -> None:
        h = f"w{len(self.window_handles) + 1}"
        self.window_handles.append(h)
        self.current_window_handle = h
        self.current_url = "about:blank"
        self.title = "New Tab"

    def get(self, url: str) -> None:
        self.current_url = url

    def execute_script(self, script: str, *args):
        if "querySelectorAll" in script:
            return [{"tag": "div", "id": "root", "classes": [], "text": "hello", "attributes": {"id": "root"}}]
        return "Authorization: Bearer secret_tok\nChatGPT ready"

    def quit(self) -> None:
        self.quit_called = True


class CrossBrowserAdapterUnitTests(unittest.TestCase):
    def test_config_validation_and_profile_isolation(self) -> None:
        validate_browser_config(BrowserConfig(provider="chrome", connection_mode="dedicated_profile"))
        self.assertNotIn("dedicated_port", BrowserConfig().to_dict())
        with self.assertRaises(ValueError):
            validate_browser_config(BrowserConfig(provider="safari"))
        with self.assertRaises(ValueError):
            validate_browser_config(BrowserConfig(host="0.0.0.0"))

        with tempfile.TemporaryDirectory() as tmp:
            pm = BrowserProfileManager(home_dir=Path(tmp))
            brave_prof = pm.get_dedicated_profile_dir("brave")
            chrome_prof = pm.get_dedicated_profile_dir("chrome")
            ff_prof = pm.get_dedicated_profile_dir("firefox")
            self.assertNotEqual(brave_prof, pm.get_default_user_profile_dir("brave"))
            self.assertNotEqual(chrome_prof, pm.get_default_user_profile_dir("chrome"))
            self.assertNotEqual(ff_prof, pm.get_default_user_profile_dir("firefox"))

    def test_discovery_reports_all_registered_browsers(self) -> None:
        disc = BrowserDiscovery()
        items = disc.discover_all(probe_version=False)
        names = {item["browser"] for item in items}
        self.assertEqual(names, set(BROWSER_SPECS.keys()))
        for item in items:
            self.assertIn(item["status"], ("available", "not_installed", "not_supported"))
            self.assertIn("capabilities", item)

    def test_firefox_adapter_rejects_attach_and_supports_managed_session(self) -> None:
        async def _run() -> None:
            drv = FakeFirefoxDriver()
            ff_attach = FirefoxWebDriverAdapter(
                BrowserConfig(provider="firefox", connection_mode="existing_instance"),
                driver_factory=lambda profile_dir, headless: drv,
            )
            with self.assertRaises(UnsupportedBrowserOperationError):
                await ff_attach.connect()

            with tempfile.TemporaryDirectory() as tmp:
                pm = BrowserProfileManager(home_dir=Path(tmp))
                ff = FirefoxWebDriverAdapter(
                    BrowserConfig(provider="firefox", connection_mode="dedicated_profile"),
                    profile_manager=pm,
                    driver_factory=lambda profile_dir, headless: drv,
                )
                res = await ff.launch_dedicated(headless=True)
                self.assertTrue(res["ok"])
                self.assertTrue(ff.is_connected())

                tabs = await ff.list_tabs()
                self.assertEqual(len(tabs), 1)
                auth = await ff.check_target_auth_state(url_contains="chatgpt.com")
                self.assertTrue(auth["tab_found"])

                content = await ff.get_page_content(tab_index=0)
                self.assertTrue(content["untrusted_content"])
                self.assertNotIn("secret_tok", content["text"])

                dom = await ff.inspect_dom("div#root", tab_index=0)
                self.assertEqual(dom["count"], 1)

                await ff.disconnect()
                self.assertTrue(drv.quit_called)
                self.assertFalse(ff.is_connected())

        asyncio.run(_run())

    def test_browser_manager_and_router_endpoints(self) -> None:
        mgr = BrowserManager()
        app = FastAPI()
        app.include_router(create_browser_router(lambda: None, manager=mgr))
        client = TestClient(app)

        disc = client.get("/browser/discover?probe_version=false")
        self.assertEqual(disc.status_code, 200)
        self.assertGreaterEqual(len(disc.json()["browsers"]), 5)

        sel = client.post("/browser/select", json={"browser": "chrome", "connection_mode": "dedicated_profile"})
        self.assertEqual(sel.status_code, 200)
        self.assertEqual(sel.json()["selected_browser"], "chrome")

        bad = client.post("/browser/select", json={"browser": "unknown_browser"})
        self.assertEqual(bad.status_code, 422)

        cfg = client.patch("/browser/config", json={"connection_mode": "dedicated_profile"})
        self.assertEqual(cfg.status_code, 200)
        self.assertEqual(cfg.json()["config"]["connection_mode"], "dedicated_profile")

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.app as app_module
from backend.brave_cdp_connector import BraveCDPConnector
from backend.browser_adapters import BrowserProfileManager, ChromiumCDPAdapter
from backend.browser_config import BrowserConfig
from backend.browser_manager import BrowserManager
from backend.browser_routes import create_browser_router
from tests.test_brave_cdp_connector import FakeBrowser, FakeChromium, FakeContext, FakePage, FakePlaywright, FakePlaywrightCM


class _AuthFakePage(FakePage):
    def __init__(self, url: str, title: str, text: str = "", *, has_composer: bool = False) -> None:
        super().__init__(url, title, text=text)
        self.has_composer = has_composer

    async def evaluate(self, script: str, arg=None):
        if "querySelectorAll" in script:
            if self.has_composer:
                return [{"tag": "div", "id": "prompt-textarea", "classes": ["ProseMirror"], "text": "", "attributes": {"contenteditable": "true"}}]
            return []
        return self._text


class CrossBrowserAuthTests(unittest.TestCase):
    def _make_adapter(self, tmp: str, pages: list[FakePage], *, connected: bool = True) -> ChromiumCDPAdapter:
        udir = Path(tmp) / "prof"
        udir.mkdir(parents=True, exist_ok=True)
        (udir / "DevToolsActivePort").write_text("42100\n/devtools/browser/auth\n", encoding="utf-8")
        browser = FakeBrowser([FakeContext(pages)])
        conn = BraveCDPConnector(
            BrowserConfig(provider="chrome", connection_mode="dedicated_profile", user_data_dir=str(udir)),
            playwright_factory=lambda: FakePlaywrightCM(FakePlaywright(FakeChromium(browser=browser))),
        )
        if connected:
            asyncio.run(conn.connect())
        return ChromiumCDPAdapter("chrome", BrowserConfig(provider="chrome", user_data_dir=str(udir)), connector=conn)

    def test_all_six_authentication_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. browser_not_running
            ad_off = self._make_adapter(tmp + "/off", [], connected=False)
            self.assertEqual(asyncio.run(ad_off.check_target_auth_state())["auth_state"], "browser_not_running")

            # 2. target_not_found
            ad_nf = self._make_adapter(tmp + "/nf", [_AuthFakePage("https://example.org", "Example")])
            self.assertEqual(asyncio.run(ad_nf.check_target_auth_state())["auth_state"], "target_not_found")

            # 3. login_required (redirect)
            ad_lr1 = self._make_adapter(tmp + "/lr1", [_AuthFakePage("https://auth.openai.com/u/login", "Login")])
            self.assertEqual(asyncio.run(ad_lr1.check_target_auth_state())["auth_state"], "login_required")

            # 4. login_required (ChatGPT URL without composer / with Log in + Sign up)
            ad_lr2 = self._make_adapter(
                tmp + "/lr2",
                [_AuthFakePage("https://chatgpt.com/", "ChatGPT", text="Log in\nSign up for free", has_composer=False)],
            )
            self.assertEqual(asyncio.run(ad_lr2.check_target_auth_state())["auth_state"], "login_required")

            # 5. challenge_required (Cloudflare URL)
            ad_ch = self._make_adapter(
                tmp + "/ch",
                [_AuthFakePage("https://chatgpt.com/?__cf_chl_rt_tk=abc", "Just a moment...")],
            )
            self.assertEqual(asyncio.run(ad_ch.check_target_auth_state())["auth_state"], "challenge_required")

            # 6. authenticated (ChatGPT URL + observable composer DOM)
            ad_ok = self._make_adapter(
                tmp + "/ok",
                [_AuthFakePage("https://chatgpt.com/c/123", "ChatGPT", text="New chat", has_composer=True)],
            )
            self.assertEqual(asyncio.run(ad_ok.check_target_auth_state())["auth_state"], "authenticated")

            # 7. connection_error when list_tabs raises
            async def _boom():
                raise RuntimeError("CDP socket lost")

            ad_ok.list_tabs = _boom  # type: ignore[method-assign]
            self.assertEqual(asyncio.run(ad_ok.check_target_auth_state())["auth_state"], "connection_error")

    def test_auth_routes_and_profile_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pm = BrowserProfileManager(home_dir=Path(tmp))
            prof = pm.ensure_dedicated_profile("chrome")
            marker = prof / "session_marker.txt"
            marker.write_text("persisted-user-session", encoding="utf-8")

            # Re-instantiating BrowserProfileManager preserves existing dedicated profile data
            pm2 = BrowserProfileManager(home_dir=Path(tmp))
            self.assertEqual((pm2.ensure_dedicated_profile("chrome") / "session_marker.txt").read_text(), "persisted-user-session")

            # Router endpoints: unauthenticated -> 409 on run-e2e-test; authenticated -> 200
            ad_unauth = self._make_adapter(tmp + "/r1", [_AuthFakePage("https://chatgpt.com/", "ChatGPT", text="Log in\nSign up", has_composer=False)])
            mgr = BrowserManager()
            mgr._adapters["brave"] = ad_unauth
            app = FastAPI()
            app.include_router(create_browser_router(lambda: None, manager=mgr))
            client = TestClient(app)

            chk = client.post("/browser/check-auth", json={"target": "chatgpt.com"})
            self.assertEqual(chk.status_code, 200)
            self.assertEqual(chk.json()["auth_state"], "login_required")

            blocked = client.post("/browser/run-e2e-test")
            self.assertEqual(blocked.status_code, 409)
            self.assertEqual(blocked.json()["detail"]["auth_state"], "login_required")

            # Switch to authenticated stub
            mgr._adapters["brave"] = self._make_adapter(tmp + "/r2", [_AuthFakePage("https://chatgpt.com/c/1", "ChatGPT", text="Ready", has_composer=True)])
            ok_e2e = client.post("/browser/run-e2e-test")
            self.assertEqual(ok_e2e.status_code, 200)
            self.assertEqual(ok_e2e.json()["auth_state"], "authenticated")

    def test_dashboard_has_auth_controls(self) -> None:
        client = TestClient(app_module.app)
        html = client.get("/").text
        for label in ("Launch Browser", "Open Login", "Check Authentication", "Run E2E Test"):
            self.assertIn(label, html)

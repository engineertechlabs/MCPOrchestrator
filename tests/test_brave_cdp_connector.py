from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.brave_cdp_connector import (
    BraveBrowserOperations,
    BraveCDPError,
    BraveCDPConnector,
    BrowserDisconnectedError,
    BrowserSecurityError,
    ConnectionAuthorizationDeniedError,
    DevToolsActivePortMalformedError,
    DevToolsActivePortMissingError,
    PlaywrightInitializationError,
    StaleEndpointError,
    discover_brave_user_data_dir,
    redact_sensitive_text,
    resolve_devtools_active_port,
)
from backend.browser_config import BrowserConfig, BrowserSecurityConfig, ReconnectConfig, load_browser_config
from backend.browser_routes import create_browser_router


class FakePage:
    def __init__(self, url: str, title: str, text: str = "hello", closed: bool = False) -> None:
        self.url = url
        self._title = title
        self._text = text
        self._closed = closed
        self.navigated_to: list[str] = []

    def is_closed(self) -> bool:
        return self._closed

    async def title(self) -> str:
        return self._title

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.url = url
        self.navigated_to.append(url)

    async def evaluate(self, script: str, arg=None):
        if "querySelectorAll" in script:
            return [{"tag": "div", "id": "main", "classes": ["box"], "text": "sample", "attributes": {"id": "main"}}]
        return self._text


class FakeContext:
    def __init__(self, pages: list[FakePage]) -> None:
        self.pages = pages

    async def new_page(self) -> FakePage:
        p = FakePage("about:blank", "New Tab")
        self.pages.append(p)
        return p


class FakeBrowser:
    def __init__(self, contexts: list[FakeContext]) -> None:
        self.contexts = contexts
        self._connected = True
        self.closed_called = False

    def is_connected(self) -> bool:
        return self._connected

    async def close(self) -> None:
        self.closed_called = True
        self._connected = False


class FakeChromium:
    def __init__(self, browser: FakeBrowser | None = None, exc: Exception | None = None) -> None:
        self.browser = browser
        self.exc = exc
        self.connected_urls: list[str] = []

    async def connect_over_cdp(self, ws_url: str) -> FakeBrowser:
        self.connected_urls.append(ws_url)
        if self.exc is not None:
            raise self.exc
        assert self.browser is not None
        return self.browser


class FakePlaywright:
    def __init__(self, chromium: FakeChromium) -> None:
        self.chromium = chromium
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


class FakePlaywrightCM:
    def __init__(self, pw: FakePlaywright | None = None, init_exc: Exception | None = None) -> None:
        self.pw = pw
        self.init_exc = init_exc

    async def start(self) -> FakePlaywright:
        if self.init_exc is not None:
            raise self.init_exc
        assert self.pw is not None
        return self.pw


class BraveCDPConnectorUnitTests(unittest.TestCase):
    def test_profile_discovery_across_platforms(self) -> None:
        home = Path("/home/tester")
        self.assertEqual(
            discover_brave_user_data_dir(system_name="Linux", home_dir=home),
            home / ".config" / "BraveSoftware" / "Brave-Browser",
        )
        self.assertEqual(
            discover_brave_user_data_dir(system_name="Darwin", home_dir=home),
            home / "Library" / "Application Support" / "BraveSoftware" / "Brave-Browser",
        )
        self.assertEqual(
            discover_brave_user_data_dir(
                system_name="Windows",
                home_dir=home,
                env={"LOCALAPPDATA": "C:/Users/tester/AppData/Local"},
            ),
            Path("C:/Users/tester/AppData/Local") / "BraveSoftware" / "Brave-Browser" / "User Data",
        )
        self.assertEqual(
            discover_brave_user_data_dir(explicit_dir="/custom/brave"),
            Path("/custom/brave"),
        )

    def test_endpoint_parsing_and_error_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            udir = Path(tmp)
            cfg = BrowserConfig(user_data_dir=str(udir))

            # Missing DevToolsActivePort
            with self.assertRaises(DevToolsActivePortMissingError):
                resolve_devtools_active_port(config=cfg)

            # Incomplete / partially written
            port_file = udir / "DevToolsActivePort"
            port_file.write_text("9222\n", encoding="utf-8")
            with self.assertRaises(DevToolsActivePortMalformedError):
                resolve_devtools_active_port(config=cfg)

            # Invalid port
            port_file.write_text("notaport\n/devtools/browser/abc\n", encoding="utf-8")
            with self.assertRaises(DevToolsActivePortMalformedError):
                resolve_devtools_active_port(config=cfg)

            # Invalid WS path
            port_file.write_text("9222\n/bad/path\n", encoding="utf-8")
            with self.assertRaises(DevToolsActivePortMalformedError):
                resolve_devtools_active_port(config=cfg)

            # Valid file
            port_file.write_text("9333\n/devtools/browser/uuid-1234\n", encoding="utf-8")
            ep = resolve_devtools_active_port(config=cfg)
            self.assertEqual(ep.port, 9333)
            self.assertEqual(ep.ws_url, "ws://127.0.0.1:9333/devtools/browser/uuid-1234")

            # Non-loopback host rejected when expose_remote=False
            bad_cfg = BrowserConfig(user_data_dir=str(udir), host="0.0.0.0")
            with self.assertRaises(BrowserSecurityError):
                resolve_devtools_active_port(config=bad_cfg)

    def test_yaml_config_loading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "browser.yaml"
            cfg_path.write_text(
                "browser:\n"
                "  provider: brave\n"
                "  user_data_dir: /tmp/custom-brave\n"
                "  reconnect:\n"
                "    enabled: true\n"
                "    max_attempts: 5\n"
                "    backoff_seconds: 0.5\n",
                encoding="utf-8",
            )
            cfg = load_browser_config(cfg_path)
            self.assertEqual(cfg.user_data_dir, "/tmp/custom-brave")
            self.assertEqual(cfg.reconnect.max_attempts, 5)
            self.assertEqual(cfg.reconnect.backoff_seconds, 0.5)

    def test_connection_lifecycle_tabs_contexts_navigation_and_disconnect(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                udir = Path(tmp)
                (udir / "DevToolsActivePort").write_text("9222\n/devtools/browser/test-id\n", encoding="utf-8")
                p1 = FakePage("https://chatgpt.com/c/123", "ChatGPT", text="Authorization: Bearer secret123\nHello")
                p2 = FakePage("https://github.com/org/repo", "GitHub")
                p3 = FakePage("devtools://devtools/bundled/inspector.html", "DevTools")
                browser = FakeBrowser([FakeContext([p1, p2]), FakeContext([p3])])
                pw = FakePlaywright(FakeChromium(browser=browser))

                conn = BraveCDPConnector(
                    BrowserConfig(user_data_dir=str(udir)),
                    playwright_factory=lambda: FakePlaywrightCM(pw=pw),
                )
                status = await conn.connect()
                self.assertTrue(status["connected"])
                self.assertEqual(status["contexts_count"], 2)
                self.assertEqual(status["tabs_count"], 3)

                ops = BraveBrowserOperations(conn)
                tabs = await ops.list_tabs()
                self.assertEqual(len(tabs), 3)
                active = await ops.get_active_tabs()
                self.assertEqual(len(active), 2)

                nav = await ops.navigate("https://example.org", tab_index=1)
                self.assertEqual(nav["url"], "https://example.org")
                created = await ops.create_tab(url="https://example.com", context_index=1)
                self.assertEqual(created["context_index"], 1)

                content = await ops.get_page_content(tab_index=0)
                self.assertTrue(content["untrusted_content"])
                self.assertIn("[REDACTED]", content["text"])
                self.assertNotIn("secret123", content["text"])

                dom = await ops.inspect_dom("div#main", tab_index=0)
                self.assertEqual(dom["count"], 1)

                disc = await conn.disconnect()
                self.assertFalse(disc["connected"])
                self.assertTrue(pw.stopped)
                self.assertTrue(browser.closed_called)

                with self.assertRaises(BrowserDisconnectedError):
                    conn.get_browser()

        asyncio.run(_run())

    def test_error_classification_restart_and_security_redaction(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                udir = Path(tmp)
                (udir / "DevToolsActivePort").write_text("9222\n/devtools/browser/stale\n", encoding="utf-8")

                # Stale endpoint
                conn_stale = BraveCDPConnector(
                    BrowserConfig(user_data_dir=str(udir), reconnect=ReconnectConfig(max_attempts=2, backoff_seconds=0.0)),
                    playwright_factory=lambda: FakePlaywrightCM(
                        FakePlaywright(FakeChromium(exc=RuntimeError("connect ECONNREFUSED 127.0.0.1:9222")))
                    ),
                )
                with self.assertRaises(StaleEndpointError):
                    await conn_stale.reconnect()

                # Authorization denied
                conn_denied = BraveCDPConnector(
                    BrowserConfig(user_data_dir=str(udir)),
                    playwright_factory=lambda: FakePlaywrightCM(
                        FakePlaywright(FakeChromium(exc=RuntimeError("403 Forbidden: authorization denied")))
                    ),
                )
                with self.assertRaises(ConnectionAuthorizationDeniedError):
                    await conn_denied.connect()

                # Playwright driver init failure
                conn_pw = BraveCDPConnector(
                    BrowserConfig(user_data_dir=str(udir)),
                    playwright_factory=lambda: FakePlaywrightCM(init_exc=RuntimeError("driver missing")),
                )
                with self.assertRaises(PlaywrightInitializationError):
                    await conn_pw.connect()

        asyncio.run(_run())
        redacted = redact_sensitive_text("Cookie: session=abc123; Authorization: Bearer xyz999; password=mysecret")
        self.assertNotIn("abc123", redacted)
        self.assertNotIn("xyz999", redacted)
        self.assertNotIn("mysecret", redacted)

    def test_browser_router_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            udir = Path(tmp)
            (udir / "DevToolsActivePort").write_text("9222\n/devtools/browser/api-id\n", encoding="utf-8")
            browser = FakeBrowser([FakeContext([FakePage("https://chatgpt.com", "ChatGPT")])])
            pw = FakePlaywright(FakeChromium(browser=browser))
            conn = BraveCDPConnector(
                BrowserConfig(user_data_dir=str(udir)),
                playwright_factory=lambda: FakePlaywrightCM(pw=pw),
            )
            app = FastAPI()
            app.include_router(create_browser_router(lambda: None, connector=conn))
            client = TestClient(app)

            r = client.get("/browser/status?auto_connect=true")
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()["connected"])
            tabs = client.get("/browser/tabs")
            self.assertEqual(tabs.status_code, 200)
            self.assertEqual(tabs.json()["count"], 1)
            disc = client.post("/browser/disconnect")
            self.assertEqual(disc.status_code, 200)
            self.assertFalse(disc.json()["connected"])

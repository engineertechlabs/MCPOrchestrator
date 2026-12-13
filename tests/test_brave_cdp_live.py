from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from backend.brave_cdp_connector import (
    BraveBrowserOperations,
    BraveCDPError,
    BraveCDPConnector,
)


class BraveCDPLiveIntegrationTests(unittest.TestCase):
    """Live integration test using the installed Brave binary and a dedicated CDP profile.

    Never touches the user's normal Brave profile (~/.config/BraveSoftware/Brave-Browser)
    or unrelated running Brave processes.
    """

    def test_live_brave_cdp_connect_tabs_disconnect_and_reconnect(self) -> None:
        try:
            BraveCDPConnector.discover_brave_executable()
        except BraveCDPError as exc:
            self.skipTest(f"Brave executable not installed: {exc}")

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                dedicated_profile = Path(tmp) / "brave-cdp-profile"
                connector = BraveCDPConnector(connect_timeout_ms=10000)
                try:
                    launch_info = await connector.launch_dedicated_brave(
                        user_data_dir=dedicated_profile,
                        headless=True,
                        startup_timeout_seconds=15.0,
                    )
                    self.assertTrue(launch_info["ok"])
                    assigned_port = launch_info["port"]
                    self.assertGreater(assigned_port, 0)
                    self.assertTrue(launch_info["probe"]["json_version_ok"])

                    # Verify /json/version and /json/list + DevToolsActivePort match dynamic port
                    endpoint = connector.resolve_endpoint()
                    self.assertEqual(endpoint.port, assigned_port)
                    probe = connector.probe_cdp_http_endpoints("127.0.0.1", assigned_port)
                    self.assertTrue(probe["json_version_ok"])
                    self.assertTrue(probe["json_list_ok"])

                    # Connect via Playwright connect_over_cdp()
                    status = await connector.connect()
                    self.assertTrue(status["connected"])
                    self.assertEqual(status["port"], assigned_port)
                    self.assertGreaterEqual(status["contexts_count"], 1)

                    ops = BraveBrowserOperations(connector)
                    tabs = await ops.list_tabs()
                    self.assertGreaterEqual(len(tabs), 1)

                    created = await ops.create_tab(url="about:blank")
                    self.assertTrue(created["ok"])

                    content = await ops.get_page_content(tab_index=0)
                    self.assertTrue(content["ok"])
                    dom = await ops.inspect_dom("body", tab_index=0)
                    self.assertTrue(dom["ok"])

                    # Deliberately disconnect/terminate dedicated Brave and verify detection
                    connector.stop_dedicated_brave()
                    for _ in range(20):
                        if not connector.is_connected():
                            break
                        await asyncio.sleep(0.1)
                    self.assertFalse(connector.is_connected())

                    # Relaunch dedicated Brave with OS-assigned ephemeral port and verify reconnect() recovery
                    await connector.launch_dedicated_brave(
                        user_data_dir=dedicated_profile,
                        headless=True,
                        startup_timeout_seconds=15.0,
                    )
                    rec_status = await connector.reconnect()
                    self.assertTrue(rec_status["connected"])
                    self.assertGreater(rec_status["port"], 0)
                    self.assertGreaterEqual(rec_status["reconnect_attempts"], 1)
                finally:
                    await connector.disconnect()
                    connector.stop_dedicated_brave()

        asyncio.run(_run())

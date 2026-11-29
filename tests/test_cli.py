from __future__ import annotations

import unittest
from pathlib import Path

from backend import cli


class MCPOrchestratorCliTests(unittest.TestCase):
    def test_render_systemd_unit(self) -> None:
        unit = cli.render_systemd_unit("/opt/venv/bin/python", Path("/srv/mcporchestrator"), 18421, "tok123")
        self.assertIn("WorkingDirectory=/srv/mcporchestrator", unit)
        self.assertIn("Environment=MCPORCH_PORT=18421", unit)
        self.assertIn("Environment=MCPORCH_API_TOKEN=tok123", unit)
        self.assertIn("-m backend.cli start --port 18421", unit)

    def test_render_launchd_plist(self) -> None:
        plist = cli.render_launchd_plist(
            "/opt/venv/bin/python",
            Path("/Users/dev/mcporchestrator"),
            18421,
            "tok&123",
            Path("/Users/dev/Logs"),
        )
        self.assertIn("<string>com.mcporchestrator.server</string>", plist)
        self.assertIn("<string>18421</string>", plist)
        self.assertIn("<string>tok&amp;123</string>", plist)
        self.assertIn("<key>RunAtLoad</key>", plist)

    def test_render_windows_task_cmd(self) -> None:
        cmd = cli.render_windows_task_cmd(r"C:\mcporchestrator\.venv\Scripts\python.exe", Path(r"C:\mcporchestrator"), 18421)
        self.assertIn("-m backend.cli start --port 18421", cmd)

    def test_dry_run_install_and_uninstall(self) -> None:
        self.assertEqual(cli.main(["install-service", "--dry-run", "--port", "18421"]), 0)
        self.assertEqual(cli.main(["uninstall-service", "--dry-run"]), 0)

    def test_setup_exports_extensions(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            rc = cli.main(["setup", "--out", tmp])
            self.assertEqual(rc, 0)
            self.assertTrue((Path(tmp) / "chromium" / "manifest.json").exists())
            self.assertTrue((Path(tmp) / "firefox" / "manifest.json").exists())


if __name__ == "__main__":
    unittest.main()

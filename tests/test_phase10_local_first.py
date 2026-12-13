from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import backend.app as app_module
from backend import hardening as hard
from backend.brave_cdp_connector import BrowserSecurityError, DevToolsActivePortMissingError, redact_sensitive_text, resolve_devtools_active_port
from backend.browser_config import BrowserConfig


class Phase10LocalFirstTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_phase10.sqlite3"
        self.orig_db_path = app_module.DB_PATH
        self.orig_token = app_module.API_TOKEN
        app_module.DB_PATH = self.db_path
        app_module.init_db()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        app_module.API_TOKEN = self.orig_token
        app_module.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    def test_offline_local_operations_and_storage_diagnostics(self) -> None:
        # Project creation, planning, scheduler, and diagnostics work completely offline
        pid = self.client.post("/projects", json={"name": "OfflineProj", "original_requirements": "Work offline"}).json()["id"]
        self.assertTrue(pid)

        diag = self.client.get("/diagnostics").json()
        self.assertTrue(diag["local_first"]["offline_capable"])
        self.assertFalse(diag["local_first"]["paid_cloud_required"])
        self.assertIn("storage", diag)
        self.assertGreater(diag["storage"]["db_size_bytes"], 0)
        self.assertFalse(diag["storage"]["low_disk_warning"])

        # Low-disk warning triggers when free space drops below threshold
        with mock.patch.object(shutil, "disk_usage", return_value=shutil._ntuple_diskusage(1024 * 1024 * 1024, 900 * 1024 * 1024, 100 * 1024 * 1024)):
            storage_low = hard.collect_local_storage_metrics(self.db_path)
            self.assertTrue(storage_low["low_disk_warning"])

    def test_browser_unavailable_does_not_block_local_queuing(self) -> None:
        missing_dir = Path(self.tmpdir.name) / "no-brave"
        with self.assertRaises(DevToolsActivePortMissingError):
            resolve_devtools_active_port(config=BrowserConfig(user_data_dir=str(missing_dir)))

        # Pending bridge requests remain durable in SQLite even when browser is unavailable
        pid = self.client.post("/projects", json={"name": "QueuedOffline", "original_requirements": "Queue safely"}).json()["id"]
        plan = self.client.post(
            f"/projects/{pid}/plans",
            json={
                "project_requirements": "Offline queue",
                "functional_requirements": [{"id": "FR-1", "description": "Core", "priority": "must"}],
                "overall_acceptance_criteria": ["passes"],
                "phases": [
                    {
                        "phase_number": 1,
                        "name": "P1",
                        "objectives": ["Build"],
                        "modules": [
                            {
                                "module_number": 1,
                                "name": "M1",
                                "implementation_objectives": ["Build M1"],
                                "affected_components": ["m1.py"],
                                "acceptance_criteria": ["m1 passes"],
                                "testing_requirements": ["pytest"],
                                "requirement_ids": ["FR-1"],
                            }
                        ],
                    }
                ],
            },
        ).json()["plan"]
        self.client.post(f"/plans/{plan['plan_id']}/approve")
        self.client.post(f"/projects/{pid}/authorize")
        self.client.post(f"/projects/{pid}/conversation", json={"conversation_id": "conv-offline"})
        self.client.post(f"/projects/{pid}/execution/start", json={"actor": "test"})

        q = self.client.get("/scheduler/queue-stats").json()
        self.assertEqual(q["bridge_by_status"].get("pending"), 1)

    def test_backup_and_restore_to_disposable_database(self) -> None:
        pid = self.client.post("/projects", json={"name": "BackupProj", "original_requirements": "Survive restore"}).json()["id"]
        backup_res = hard.backup_database(self.db_path, backup_dir=Path(self.tmpdir.name) / "backups")
        self.assertTrue(backup_res["ok"])

        restored_path = Path(self.tmpdir.name) / "restored.sqlite3"
        restore_res = hard.restore_database(Path(backup_res["backup_path"]), restored_path)
        self.assertTrue(restore_res["ok"])
        self.assertEqual(restore_res["integrity_check"], "ok")

        # Verify restored DB preserves project record & supports schema init
        con = sqlite3.connect(restored_path)
        row = con.execute("SELECT id, name FROM projects WHERE id=?", (pid,)).fetchone()
        con.close()
        self.assertEqual(row, (pid, "BackupProj"))

    def test_security_auth_loopback_and_redaction(self) -> None:
        # API token enforcement
        app_module.API_TOKEN = "local-secret-token"
        self.assertEqual(self.client.get("/projects").status_code, 401)
        self.assertEqual(self.client.get("/browser/diagnostics").status_code, 401)
        self.assertEqual(
            self.client.get("/projects", headers={"X-MCPOrch-Token": "local-secret-token"}).status_code,
            200,
        )

        # CDP non-loopback rejection
        with self.assertRaises(BrowserSecurityError):
            resolve_devtools_active_port(config=BrowserConfig(user_data_dir=self.tmpdir.name, host="192.168.1.50"))

        # Secret redaction
        cleaned = redact_sensitive_text("Authorization: Bearer tok_12345; api_key=secret_999")
        self.assertNotIn("tok_12345", cleaned)
        self.assertNotIn("secret_999", cleaned)

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import backend.app as app_module
from backend.brave_cdp_connector import BraveCDPConnector
from backend.browser_adapters import BrowserAdapter, BrowserCapabilities
from backend.browser_config import BrowserConfig
from backend.browser_manager import BrowserManager


class _StubAdapter(BrowserAdapter):
    def __init__(self, name: str, *, fail_stop: bool = False) -> None:
        self.browser_name = name
        self.fail_stop = fail_stop
        self.stopped = False

    def get_capabilities(self) -> BrowserCapabilities:
        return BrowserCapabilities(name, name, "chromium", "cdp", True, True, True, True, True, True, True, True)

    def is_connected(self) -> bool:
        return not self.stopped

    def get_status(self) -> dict:
        return {"connected": not self.stopped}

    async def launch_dedicated(self, *, port=None, headless=False) -> dict:
        return {"ok": True}

    async def connect(self) -> dict:
        return {"connected": True}

    async def disconnect(self) -> dict:
        self.stopped = True
        return {"connected": False}

    async def reconnect(self) -> dict:
        return {"connected": True}

    async def stop_managed_session(self) -> dict:
        if self.fail_stop:
            raise RuntimeError("cleanup boom Authorization: Bearer secret_tok")
        self.stopped = True
        return {"ok": True, "stopped": True}

    async def list_tabs(self) -> list[dict]:
        return []

    async def get_active_tabs(self) -> list[dict]:
        return []

    async def find_tabs(self, *, url_contains=None, title_contains=None) -> list[dict]:
        return []

    async def navigate(self, url, *, tab_index=None, url_match=None, wait_until="domcontentloaded") -> dict:
        return {"ok": True}

    async def create_tab(self, *, url=None, context_index=0) -> dict:
        return {"ok": True}

    async def get_page_content(self, *, tab_index=None, url_match=None, max_length=20000) -> dict:
        return {"ok": True}

    async def inspect_dom(self, selector, *, tab_index=None, url_match=None, limit=25) -> dict:
        return {"ok": True}


class FinalReliabilityVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_final_rel.sqlite3"
        self.orig_db_path = app_module.DB_PATH
        app_module.DB_PATH = self.db_path
        app_module.init_db()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        app_module.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    def test_phase3_process_group_termination_safety(self) -> None:
        # Spawn an unrelated process in its own session to prove cleanup never touches it
        unrelated = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        # Spawn a managed parent that immediately spawns a lingering child and exits
        child_pid_file = Path(self.tmpdir.name) / "child.pid"
        parent = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import subprocess, sys, pathlib; "
                    f"c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                    f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid))"
                ),
            ],
            start_new_session=True,
        )
        try:
            parent.wait(timeout=5.0)
            for _ in range(30):
                if child_pid_file.is_file():
                    break
                time.sleep(0.05)
            child_pid = int(child_pid_file.read_text().strip())

            conn = BraveCDPConnector()
            conn._dedicated_process = parent
            conn._dedicated_pgid = parent.pid

            # Cleanup kills the lingering child in the owned PGID even though parent already exited
            res1 = conn.stop_dedicated_brave(timeout_seconds=2.0)
            self.assertTrue(res1["stopped"])

            # Verify child exited, unrelated process is still running, and repeated cleanup is safe
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)
            self.assertIsNone(unrelated.poll())
            res2 = conn.stop_dedicated_brave()
            self.assertFalse(res2["stopped"])
        finally:
            unrelated.terminate()
            unrelated.wait(timeout=3.0)

    def test_phase3_sigkill_escalation_on_sigterm_ignoring_process(self) -> None:
        ready_file = Path(self.tmpdir.name) / "stubborn.ready"
        stubborn = subprocess.Popen(
            [
                sys.executable,
                "-c",
                f"import signal, time, pathlib; signal.signal(signal.SIGTERM, signal.SIG_IGN); pathlib.Path({str(ready_file)!r}).write_text('1'); time.sleep(30)",
            ],
            start_new_session=True,
        )
        for _ in range(40):
            if ready_file.is_file():
                break
            time.sleep(0.05)
        conn = BraveCDPConnector()
        conn._dedicated_process = stubborn
        conn._dedicated_pgid = stubborn.pid
        res = conn.stop_dedicated_brave(timeout_seconds=0.3)
        self.assertTrue(res["stopped"])
        self.assertTrue(res["escalated"])
        self.assertIsNotNone(stubborn.poll())

    def test_phase4_browser_manager_shutdown_isolation_and_lifespan(self) -> None:
        async def _run() -> None:
            mgr = BrowserManager()
            # 0 sessions
            self.assertEqual(await mgr.cleanup(), {})
            # Multiple sessions where one fails
            a1 = _StubAdapter("brave", fail_stop=True)
            a2 = _StubAdapter("chrome", fail_stop=False)
            mgr._adapters = {"brave": a1, "chrome": a2}
            res = await mgr.cleanup(timeout_per_adapter=2.0)
            self.assertFalse(res["brave"]["ok"])
            self.assertNotIn("secret_tok", res["brave"]["error"])
            self.assertTrue(res["chrome"]["ok"])
            self.assertTrue(a2.stopped)

        asyncio.run(_run())

        # FastAPI lifespan enters and exits cleanly
        with TestClient(app_module.app) as c:
            self.assertEqual(c.get("/health").status_code, 200)

    def test_phase5_concurrent_sessions_lease_expiry_and_restart_recovery(self) -> None:
        def _mk(name: str, conv: str) -> tuple[str, str]:
            pid = self.client.post("/projects", json={"name": name, "original_requirements": f"Build {name}"}).json()["id"]
            plan = self.client.post(
                f"/projects/{pid}/plans",
                json={
                    "project_requirements": f"Build {name}",
                    "functional_requirements": [{"id": "FR-1", "description": "core", "priority": "must"}],
                    "overall_acceptance_criteria": ["passes"],
                    "phases": [{"phase_number": 1, "name": "P1", "objectives": ["Build"], "modules": [{"module_number": 1, "name": "M1", "implementation_objectives": ["Build M1"], "affected_components": ["m1.py"], "acceptance_criteria": ["m1 passes"], "testing_requirements": ["pytest"], "requirement_ids": ["FR-1"]}]}],
                },
            ).json()["plan"]
            self.client.post(f"/plans/{plan['plan_id']}/approve")
            self.client.post(f"/projects/{pid}/authorize")
            self.client.post(f"/projects/{pid}/conversation", json={"conversation_id": conv})
            mods = self.client.get(f"/projects/{pid}/modules").json()
            self.client.post(f"/projects/{pid}/execution/start", json={"actor": "test"})
            return pid, mods[0]["id"]

        p1, m1 = _mk("SessA", "conv-sess-a")
        p2, m2 = _mk("SessB", "conv-sess-b")

        # Lease both bridge prompts, then expire p1's lease (simulating browser disconnect) while p2 succeeds
        b1 = self.client.get("/bridge/next?worker_id=sess-a&lease_seconds=1").json()["message"]
        b2 = self.client.get("/bridge/next?worker_id=sess-b&lease_seconds=120").json()["message"]
        self.assertNotEqual(b1["task_id"], b2["task_id"])

        def _prompt_reply(msg: dict, pid: str, mid: str) -> str:
            fp_m = re.search(r'"context_fingerprint"\s*:\s*"([^"]+)"', msg.get("prompt") or "")
            fp = msg.get("context_fingerprint") or (fp_m.group(1) if fp_m else "fp")
            return json.dumps(
                {
                    "request_id": msg["task_id"],
                    "project_id": pid,
                    "module_id": mid,
                    "prompt_type": "implementation",
                    "status": "ready",
                    "implementation_prompt": f"Implement {mid}",
                    "context_fingerprint": fp,
                    "notes": "ok",
                }
            )

        # Session B succeeds unaffected
        r_b2 = self.client.post(
            "/bridge/response",
            json={"message_id": b2["message_id"], "task_id": b2["task_id"], "kind": b2["kind"], "lease_token": b2["lease_token"], "conversation_id": "conv-sess-b", "response": _prompt_reply(b2, p2, m2)},
        )
        self.assertEqual(r_b2.status_code, 200)

        # Simulate lease expiration for Session A + backend restart (init_db)
        with app_module.db(write=True) as con:
            con.execute("UPDATE bridge_queue SET lease_expires_at = 1.0 WHERE id=?", (b1["message_id"],))
        app_module.init_db()

        # Reclaim expired Session A request after reconnect, answer, and verify duplicate replay is idempotent
        b1_reclaimed = self.client.get("/bridge/next?worker_id=sess-a-2&lease_seconds=120").json()["message"]
        self.assertEqual(b1_reclaimed["message_id"], b1["message_id"])
        reply_a = _prompt_reply(b1_reclaimed, p1, m1)
        ok_a = self.client.post(
            "/bridge/response",
            json={"message_id": b1_reclaimed["message_id"], "task_id": b1_reclaimed["task_id"], "kind": b1_reclaimed["kind"], "lease_token": b1_reclaimed["lease_token"], "conversation_id": "conv-sess-a", "response": reply_a},
        )
        self.assertEqual(ok_a.status_code, 200)
        dup_a = self.client.post(
            "/bridge/response",
            json={"message_id": b1_reclaimed["message_id"], "task_id": b1_reclaimed["task_id"], "kind": b1_reclaimed["kind"], "lease_token": b1_reclaimed["lease_token"], "conversation_id": "conv-sess-a", "response": reply_a},
        )
        self.assertEqual(dup_a.status_code, 200)
        self.assertTrue(dup_a.json().get("duplicate"))

        # Check invariants for both projects
        self.assertTrue(self.client.get(f"/projects/{p1}/invariants").json()["healthy"])
        self.assertTrue(self.client.get(f"/projects/{p2}/invariants").json()["healthy"])

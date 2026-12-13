from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import backend.app as app_module
from backend import context_engine as ctx_eng
from backend import prompt_engine as peng


def _sample_plan_payload() -> dict:
    return {
        "project_requirements": "Build an API service with auth and caching.",
        "functional_requirements": [
            {"id": "FR-1", "description": "Auth module", "priority": "must"},
            {"id": "FR-2", "description": "Cache module", "priority": "must"},
        ],
        "non_functional_requirements": [],
        "technical_constraints": ["Python 3.11+"],
        "architecture_decisions": ["SQLite WAL"],
        "assumptions": ["Localhost"],
        "out_of_scope_requirements": ["Billing"],
        "overall_acceptance_criteria": ["All tests pass"],
        "phases": [
            {
                "phase_number": 1,
                "name": "Phase 1",
                "description": "Core",
                "objectives": ["Build auth and cache"],
                "scope": "Core modules",
                "dependencies": [],
                "expected_outcomes": ["Auth + Cache ready"],
                "acceptance_criteria": ["Core tests pass"],
                "estimated_complexity": "medium",
                "modules": [
                    {
                        "module_number": 1,
                        "name": "Auth Module",
                        "description": "Implement JWT auth",
                        "implementation_objectives": ["Verify JWT tokens"],
                        "technical_specifications": ["HS256"],
                        "technical_requirements": ["Python 3.11+"],
                        "affected_components": ["backend/auth.py"],
                        "prerequisites": [],
                        "dependencies": [],
                        "acceptance_criteria": ["Valid JWT accepted"],
                        "testing_requirements": ["pytest tests/test_auth.py"],
                        "expected_deliverables": ["backend/auth.py"],
                        "completion_conditions": ["Tests pass"],
                        "requirement_ids": ["FR-1"],
                    },
                    {
                        "module_number": 2,
                        "name": "Cache Module",
                        "description": "Implement TTL cache",
                        "implementation_objectives": ["Cache auth lookups"],
                        "technical_specifications": ["LRU + TTL"],
                        "technical_requirements": ["Python 3.11+"],
                        "affected_components": ["backend/cache.py"],
                        "prerequisites": ["Auth Module"],
                        "dependencies": ["P1.M1"],
                        "acceptance_criteria": ["Cache hits and expires"],
                        "testing_requirements": ["pytest tests/test_cache.py"],
                        "expected_deliverables": ["backend/cache.py"],
                        "completion_conditions": ["Tests pass"],
                        "requirement_ids": ["FR-2"],
                    },
                ],
            }
        ],
    }


class Phase3ContextAndPromptsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_phase3.sqlite3"
        self.orig_db_path = app_module.DB_PATH
        app_module.DB_PATH = self.db_path
        app_module.init_db()
        self.client = TestClient(app_module.app)

    def tearDown(self) -> None:
        app_module.DB_PATH = self.orig_db_path
        self.tmpdir.cleanup()

    def _setup_authorized_project(self) -> tuple[str, list[dict], str]:
        proj = self.client.post(
            "/projects",
            json={
                "name": "Phase3 Proj",
                "description": "Service",
                "original_requirements": "Build an API service with auth and caching.",
            },
        ).json()
        pid = proj["id"]
        plan = self.client.post(f"/projects/{pid}/plans", json=_sample_plan_payload()).json()["plan"]
        self.client.post(f"/plans/{plan['plan_id']}/approve", json={"approved_by": "karthik"})
        self.client.post(f"/projects/{pid}/authorize", json={"authorized_by": "karthik"})
        self.client.post(
            f"/projects/{pid}/conversation",
            json={"conversation_id": "conv-abc-123", "conversation_url": "https://chatgpt.com/c/conv-abc-123"},
        )
        mods = self.client.get(f"/projects/{pid}/modules").json()
        return pid, mods, plan["plan_id"]

    def test_execution_gates_block_unapproved_unauthorized_paused_and_dependent_modules(self) -> None:
        proj = self.client.post(
            "/projects",
            json={"name": "Gated", "original_requirements": "Req 1"},
        ).json()
        pid = proj["id"]
        p1 = self.client.post(f"/projects/{pid}/phases", json={"phase_number": 1, "name": "P1"}).json()
        m1 = self.client.post(
            f"/projects/{pid}/phases/{p1['id']}/modules",
            json={
                "module_number": 1,
                "name": "M1",
                "implementation_objectives": ["Obj 1"],
                "acceptance_criteria": ["AC 1"],
                "testing_requirements": ["Test 1"],
            },
        ).json()

        # Unapproved plan -> 409
        self.assertEqual(self.client.post(f"/modules/{m1['id']}/generate-prompt").status_code, 409)

        # Approve a plan -> still unauthorized -> 409
        plan = self.client.post(f"/projects/{pid}/plans", json=_sample_plan_payload()).json()["plan"]
        self.client.post(f"/plans/{plan['plan_id']}/approve")
        mods = self.client.get(f"/projects/{pid}/modules").json()
        self.assertEqual(self.client.post(f"/modules/{mods[0]['id']}/generate-prompt").status_code, 409)

        # Authorize execution -> dependent module M2 is still blocked by dependency on M1 -> 409
        self.client.post(f"/projects/{pid}/authorize")
        self.assertEqual(self.client.post(f"/modules/{mods[1]['id']}/generate-prompt").status_code, 409)

        # Pause project -> M1 cannot generate prompt -> 409
        self.client.post(f"/projects/{pid}/pause")
        self.assertEqual(self.client.post(f"/modules/{mods[0]['id']}/generate-prompt").status_code, 409)

    def test_context_engine_fingerprint_stability_updates_and_size_trimming(self) -> None:
        pid, mods, plan_id = self._setup_authorized_project()
        m1_id = mods[0]["id"]

        ctx1 = self.client.get(f"/projects/{pid}/context", params={"module_id": m1_id}).json()
        ctx2 = self.client.get(f"/projects/{pid}/context", params={"module_id": m1_id}).json()
        self.assertEqual(ctx1["context_fingerprint"], ctx2["context_fingerprint"])
        self.assertEqual(ctx1["planning_context"]["plan_id"], plan_id)
        self.assertEqual(ctx1["planning_context"]["module_id"], m1_id)

        # Updating project finalized_requirements changes the fingerprint
        self.client.patch(f"/projects/{pid}", json={"finalized_requirements": "Updated requirements v2"})
        ctx3 = self.client.get(f"/projects/{pid}/context", params={"module_id": m1_id}).json()
        self.assertNotEqual(ctx1["context_fingerprint"], ctx3["context_fingerprint"])

        # Large-context trimming records omitted_sections without discarding acceptance criteria
        with app_module.db() as con:
            # Add synthetic completed modules via direct context test on small max_chars
            trimmed = ctx_eng.build_module_context(con, m1_id, max_chars=100)
            self.assertEqual(trimmed["planning_context"]["acceptance_criteria"], ["Valid JWT accepted"])

        # Missing module returns 404
        self.assertEqual(self.client.get(f"/projects/{pid}/context", params={"module_id": "missing"}).status_code, 404)

    def test_prompt_engine_validation_and_direct_prompt_construction(self) -> None:
        pid, mods, _ = self._setup_authorized_project()
        m1_id = mods[0]["id"]
        with app_module.db() as con:
            ctx = ctx_eng.build_module_context(con, m1_id)
            direct = peng.build_direct_implementation_prompt(ctx)
            self.assertIn("Inspect the actual repository before changing files.", direct)
            self.assertIn("Valid JWT accepted", direct)

            # Missing acceptance criteria rejected
            bad_ctx = {**ctx, "planning_context": {**ctx["planning_context"], "acceptance_criteria": []}}
            with self.assertRaises(peng.PromptValidationError):
                peng.build_direct_implementation_prompt(bad_ctx)

            # Review prompt structure includes evidence policy
            rev_struct = peng.build_review_prompt_structure(
                ctx, {"id": "sub-1", "summary": "Done", "tests_run": "pytest -> 0", "exit_code": 0}
            )
            self.assertEqual(rev_struct["prompt_type"], "review")
            self.assertIn("untrusted claims", rev_struct["review_policy"])

    def test_full_implementation_prompt_and_correction_prompt_bridge_roundtrip(self) -> None:
        pid, mods, _ = self._setup_authorized_project()
        m1_id = mods[0]["id"]

        # Request implementation prompt -> module moves to prompt_requested (NOT executing)
        gen = self.client.post(f"/modules/{m1_id}/generate-prompt")
        self.assertEqual(gen.status_code, 200, gen.text)
        self.assertFalse(gen.json()["duplicate"])
        req_id = gen.json()["request"]["request_id"]
        fp = gen.json()["context_fingerprint"]
        self.assertEqual(self.client.get(f"/modules/{m1_id}").json()["status"], "prompt_requested")

        # Duplicate request is idempotent
        dup = self.client.post(f"/modules/{m1_id}/generate-prompt")
        self.assertEqual(dup.status_code, 200)
        self.assertTrue(dup.json()["duplicate"])
        self.assertEqual(dup.json()["request"]["request_id"], req_id)

        # Lease from /bridge/next
        msg = self.client.get("/bridge/next?worker_id=ext-1").json()["message"]
        self.assertIsNotNone(msg)
        self.assertEqual(msg["kind"], "implementation_prompt")
        self.assertEqual(msg["request_id"], req_id)
        self.assertEqual(msg["conversation_id"], "conv-abc-123")

        # Malformed JSON response -> 422 and requeued (bounded retry)
        bad_resp = self.client.post(
            "/bridge/response",
            json={
                "message_id": msg["message_id"],
                "task_id": msg["task_id"],
                "kind": msg["kind"],
                "lease_token": msg["lease_token"],
                "response": "Here is some prose without JSON.",
            },
        )
        self.assertEqual(bad_resp.status_code, 422)
        self.assertEqual(bad_resp.json()["status"], "requeued")

        # Re-lease and test fingerprint mismatch -> 422
        msg2 = self.client.get("/bridge/next?worker_id=ext-1").json()["message"]
        mismatch_resp = self.client.post(
            "/bridge/response",
            json={
                "message_id": msg2["message_id"],
                "task_id": msg2["task_id"],
                "kind": msg2["kind"],
                "lease_token": msg2["lease_token"],
                "response": json.dumps(
                    {
                        "request_id": req_id,
                        "project_id": pid,
                        "module_id": m1_id,
                        "prompt_type": "implementation",
                        "status": "ready",
                        "implementation_prompt": "Implement JWT verification in backend/auth.py with full tests.",
                        "context_fingerprint": "wrong-fingerprint",
                        "notes": "ok",
                    }
                ),
            },
        )
        self.assertEqual(mismatch_resp.status_code, 422)

        # Re-lease and submit valid structured JSON -> module becomes prompt_ready (still NOT executing)
        msg3 = self.client.get("/bridge/next?worker_id=ext-1").json()["message"]
        valid_payload = {
            "request_id": req_id,
            "project_id": pid,
            "module_id": m1_id,
            "prompt_type": "implementation",
            "status": "ready",
            "implementation_prompt": "Implement JWT verification in backend/auth.py and run pytest tests/test_auth.py.",
            "context_fingerprint": fp,
            "notes": "Follows HS256 spec",
        }
        ok_resp = self.client.post(
            "/bridge/response",
            json={
                "message_id": msg3["message_id"],
                "task_id": msg3["task_id"],
                "kind": msg3["kind"],
                "lease_token": msg3["lease_token"],
                "response": json.dumps(valid_payload),
                "conversation_id": "conv-abc-123",
            },
        )
        self.assertEqual(ok_resp.status_code, 200, ok_resp.text)
        prompt_id = ok_resp.json()["prompt_id"]
        self.assertEqual(self.client.get(f"/modules/{m1_id}").json()["status"], "prompt_ready")

        # Retrieve persisted prompt
        prompts = self.client.get(f"/modules/{m1_id}/prompts").json()["prompts"]
        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0]["prompt_id"], prompt_id)
        self.assertEqual(prompts[0]["context_fingerprint"], fp)

        # Execute, submit, and review with changes_needed -> test correction prompt workflow
        exec_res = self.client.post(
            f"/modules/{m1_id}/transition",
            json={"to_state": "executing", "owner_id": "antigravity-1"},
        ).json()
        self.client.post(
            f"/modules/{m1_id}/submit",
            json={
                "summary": "Initial JWT verifier",
                "tests_run": "1 failed",
                "exit_code": 1,
                "changed_files": ["backend/auth.py"],
                "lease_token": exec_res["lease_token"],
            },
        )
        rev = self.client.post(
            f"/modules/{m1_id}/reviews",
            json={
                "decision": "changes_needed",
                "identified_issues": ["Expired token not rejected"],
                "failed_acceptance_criteria": ["Valid JWT accepted"],
                "required_modifications": ["Check exp claim"],
                "correction_instructions": "Reject expired tokens in auth.py",
            },
        ).json()["review"]

        corr_gen = self.client.post(f"/modules/{m1_id}/generate-correction")
        self.assertEqual(corr_gen.status_code, 200, corr_gen.text)
        corr_req_id = corr_gen.json()["request"]["request_id"]
        corr_fp = corr_gen.json()["context_fingerprint"]

        c_msg = self.client.get("/bridge/next?worker_id=ext-1").json()["message"]
        self.assertEqual(c_msg["kind"], "correction_prompt")
        corr_payload = {
            "request_id": corr_req_id,
            "project_id": pid,
            "module_id": m1_id,
            "prompt_type": "correction",
            "status": "ready",
            "review_id": rev["id"],
            "correction_prompt": "Fix expired token handling in backend/auth.py without rewriting valid token logic.",
            "required_changes": ["Check exp claim"],
            "context_fingerprint": corr_fp,
            "notes": "Targeted fix",
        }
        c_ok = self.client.post(
            "/bridge/response",
            json={
                "message_id": c_msg["message_id"],
                "task_id": c_msg["task_id"],
                "kind": c_msg["kind"],
                "lease_token": c_msg["lease_token"],
                "response": json.dumps(corr_payload),
            },
        )
        self.assertEqual(c_ok.status_code, 200, c_ok.text)
        self.assertEqual(self.client.get(f"/modules/{m1_id}").json()["status"], "fix_prompt_ready")

        # Both original implementation prompt and correction prompt are preserved!
        all_prompts = self.client.get(f"/modules/{m1_id}/prompts").json()["prompts"]
        self.assertEqual(len(all_prompts), 2)
        self.assertEqual([p["prompt_type"] for p in all_prompts], ["implementation", "correction"])
        self.assertEqual(all_prompts[1]["parent_prompt_id"], prompt_id)
        self.assertEqual(all_prompts[1]["review_id"], rev["id"])

    def test_expired_conversation_mismatch_retry_and_cancel(self) -> None:
        pid, mods, _ = self._setup_authorized_project()
        m1_id = mods[0]["id"]

        # Create request and test cancel
        gen = self.client.post(f"/modules/{m1_id}/generate-prompt").json()
        req_id = gen["request"]["request_id"]
        cancelled = self.client.post(f"/bridge/requests/{req_id}/cancel")
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["status"], "cancelled")

        # Retry cancelled request -> pending again
        retried = self.client.post(f"/bridge/requests/{req_id}/retry")
        self.assertEqual(retried.status_code, 200)
        self.assertEqual(retried.json()["status"], "pending")

        # Conversation mismatch rejected with 409
        msg = self.client.get("/bridge/next?worker_id=ext-1").json()["message"]
        mismatch = self.client.post(
            "/bridge/response",
            json={
                "message_id": msg["message_id"],
                "task_id": msg["task_id"],
                "kind": msg["kind"],
                "lease_token": msg["lease_token"],
                "response": "{}",
                "conversation_id": "wrong-conv-999",
            },
        )
        self.assertEqual(mismatch.status_code, 409)

        # Expired request cannot be leased
        gen2 = self.client.post(f"/modules/{m1_id}/generate-prompt", json={"ttl_seconds": 60}).json()
        req2_id = gen2["request"]["request_id"]
        with mock.patch.object(app_module, "now", return_value=9999999999.0):
            nxt = self.client.get("/bridge/next").json()["message"]
            self.assertIsNone(nxt)
            self.assertEqual(self.client.get(f"/bridge/requests/{req2_id}").json()["status"], "expired")


if __name__ == "__main__":
    unittest.main()

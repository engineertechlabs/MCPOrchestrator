# MCPOrchestrator 2.0 — Phase 7 Implementation Report

## 1. Executive Summary

Phase 7 extends MCPOrchestrator 2.0 with a persistent, resource-aware **Multi-Project Scheduler** and **Global Orchestration Center** (`backend/scheduler.py`, `backend/resource_manager.py`, `backend/scheduler_routes.py`, `backend/state_machine.py`, `mcp-server/server.py`, and `backend/mcporchestrator.html`).

The scheduler coordinates multiple independent, authorized projects without duplicating Phase 1–6 lifecycle, planning, bridge, review, or hardening subsystems.

---

## 2. Repository Inspection & Reused Subsystems

- **State Machine (`backend/state_machine.py`)**: Extended with `SchedulerStatus` (`stopped`, `starting`, `running`, `throttled`, `paused`, `recovering`, `failed`), `VALID_SCHEDULER_TRANSITIONS`, and `validate_scheduler_transition()`.
- **Execution Orchestrator (`backend/orchestrator.py`)**: Reused directly for starting project execution (`start_project_execution`), advancing eligible modules (`advance_project_execution`), claiming tasks (`claim_next_execution_task`), pausing/resuming/stopping, and generating completion reports (`verify_project_completion`).
- **Hardening & Diagnostics (`backend/hardening.py`)**: Reused for structured logging (`log_structured`), SHA-256 artifact verification, state invariants, and schema versioning (`SCHEMA_VERSION` bumped to `7`).
- **Bridge Queue (`backend/app.py`)**: Reused `bridge_queue` for dispatch tracking and conversation-level exclusivity (`conversation_id`).

---

## 3. New & Modified Components

| Component | Path | Summary |
|---|---|---|
| Scheduler State Machine | `backend/state_machine.py` | Added `SchedulerStatus` and validated transitions. |
| Resource Manager | `backend/resource_manager.py` | Deterministic local CPU/memory/workload monitoring and throttling rules. |
| Persistent Scheduler | `backend/scheduler.py` | Multi-project discovery, FIFO/round-robin/priority+aging policies, global/per-project/bridge concurrency limits, worker lease fencing, pause/resume/stop/recover, and schema migration v7. |
| Scheduler REST API | `backend/scheduler_routes.py` | Protected FastAPI router for `/scheduler/*` and `/projects/{project_id}/scheduling`. |
| App Wiring | `backend/app.py` | Initializes scheduler schema v7 in `init_db()` and mounts scheduler router. |
| MCP Tools | `mcp-server/server.py` | Added 15 `mcporch_*` scheduler and resource-monitoring tools. |
| Dashboard | `backend/mcporchestrator.html` | Added **Global Scheduler** tab with live status, resource metrics, eligible projects table, priority controls, and concurrency configuration. |
| Automated Tests | `tests/test_phase7_scheduler.py`, `tests/test_mcp_server.py`, `tests/test_phase6_reliability.py` | Added 6 Phase 7 scheduler/concurrency/benchmark tests, MCP routing test for all 15 tools, and forward-compatible `schema_version >= 6` assertion in Phase 6 test. |

---

## 4. Database Schema Changes (Migration v7)

`init_scheduler_schema(con)` in `backend/scheduler.py` applies idempotent, additive DDL and records schema version `7`:

- `scheduler_config` — singleton persistent configuration (`max_concurrent_projects`, `max_concurrent_active_tasks`, `max_active_tasks_per_project`, `max_bridge_concurrency`, `policy`, `default_priority`, `aging_seconds`, `poll_interval_seconds`, `lease_duration_seconds`, `max_dispatch_retries`, `cpu_threshold_percent`, `memory_threshold_percent`, `min_available_memory_mb`, `max_queue_depth`).
- `scheduler_state` — singleton runtime state (`status`, `worker_id`, `lease_expires_at`, `heartbeat_at`, `last_processed_event_id`, `last_round_robin_project_id`, `recovery_attempts`, `last_error`, `updated_at`).
- `scheduler_runs` — audit log of each scheduler cycle (`run_id`, `worker_id`, `policy`, `throttled`, `eligible_count`, `dispatched_count`, `duration_ms`, timestamps).
- `scheduler_decisions` — per-project decision log (`run_id`, `project_id`, `execution_id`, `module_id`, `policy`, `queue_position`, `effective_priority`, `resource_state`, `outcome`, `reason`).
- `project_scheduling_config` — per-project overrides (`project_id` FK, `priority`, `max_active_tasks`, `updated_at`).

---

## 5. Automated Test Results

- `PYTHONPATH=. .venv/bin/python -m pytest -v`: **59 passed in 6.12s** (0 failed, 0 skipped), covering:
  - Phase 1–6 regression suites (`test_backend.py`, `test_cli.py`, `test_project_lifecycle.py`, `test_planning_engine.py`, `test_phase3_context_and_prompts.py`, `test_phase4_review_and_correction.py`, `test_phase5_orchestrator.py`, `test_phase6_reliability.py`).
  - Phase 7 scheduler suite (`tests/test_phase7_scheduler.py`): FIFO/round-robin/priority+aging & concurrency limits, conversation exclusivity & bridge concurrency, resource throttling & recovery without terminating active projects, concurrent worker threads & fencing, pause/resume/stop/recover & dashboard HTML, and 10-project benchmark.
  - MCP tool routing (`tests/test_mcp_server.py::McpServerToolTests::test_phase7_scheduler_tools_route_correctly`).
- `node --test tests/bridge.test.js`: **19 passed, 0 failed**.
- `.venv/bin/python scripts/release_check.py`: `{"ok": true, "package_version": "1.1.2", "extension_version": "1.0.0"}`.

---

## 6. Live Multi-Project Verification Results

### 6.1 Live Backend HTTP Daemon Verification (Verified)

Executed against a live `uvicorn` backend (`http://127.0.0.1:18421`) backed by SQLite WAL (`/tmp/mcporch_p7_live.sqlite3`) with three independent 2-module projects (`Calculator`, `StringUtils`, `DataFormatter`), `max_concurrent_projects=2`, `max_bridge_concurrency=1`, `policy="round_robin"`:

- **Concurrency & Queueing**: Cycle 1 dispatched `Calculator` (`duration_ms: 3.23`), Cycle 2 dispatched `StringUtils` (`duration_ms: 2.927`), and `DataFormatter` was delayed with `outcome="delayed"`, `reason="Global max_concurrent_projects (2) reached."`.
- **Resource Throttling & Recovery**: Lowering `min_available_memory_mb` to `65536.0` transitioned the scheduler to `throttled` without terminating active projects; restoring `256.0` recovered to `running`.
- **Pause/Resume Isolation**: Pausing `Calculator` transitioned its execution to `paused` without interrupting `StringUtils`, then resumed cleanly.
- **Backend Restart Recovery**: Killed the `uvicorn` process mid-execution (`Calculator` in `waiting_for_agent`, `StringUtils` in `waiting_for_prompt`, `DataFormatter` queued), restarted `uvicorn` against the same SQLite database, called `POST /scheduler/recover` (`recovery_attempts: 1`, `status: "running"`), and drove all 3 projects to completion in 10 steps using real Python implementations, real `pytest` runs, and SHA-256 artifacts:
  - `Calculator` (`1a8eb065-f3fe-4ecb-a9be-7a3d58a6dc62`): `verified: true`, `completed_modules: 2/2`, `approved_reviews: 2`, `requirement_coverage: 2/2`, `total_execution_duration_seconds: 21.107`.
  - `StringUtils` (`0f965cf0-c148-4c7e-a49f-840e26ae17b8`): `verified: true`, `completed_modules: 2/2`, `approved_reviews: 2`, `requirement_coverage: 2/2`, `total_execution_duration_seconds: 21.112`.
  - `DataFormatter` (`a7ee4584-f1eb-4dc4-9695-dd73e977a2e2`): `verified: true`, `completed_modules: 2/2`, `approved_reviews: 2`, `requirement_coverage: 2/2`, `total_execution_duration_seconds: 0.814`.

### 6.2 Real Browser / ChatGPT Web UI Status (Not Re-Run in Phase 7)

When probing Brave remote debugging on `http://127.0.0.1:9223/json/version`, the browser subagent reported `ECONNREFUSED 127.0.0.1:9223` (Brave was not running with remote debugging enabled). Accordingly, bridge responses during the live HTTP verification were posted by a local HTTP bridge worker script rather than a live ChatGPT Web tab.

---

## 7. Known Limitations

1. **Single-Browser-Bridge Sequentiality**: The Chromium/Firefox extension polls one active browser session; therefore `max_bridge_concurrency=1` and conversation-level exclusivity are enforced for scheduler dispatches to prevent response cross-contamination.
2. **Same-Conversation Parallelism**: Multiple projects bound to the *same* `conversation_id` cannot dispatch simultaneous ChatGPT requests; one waits until the active request in that conversation completes.

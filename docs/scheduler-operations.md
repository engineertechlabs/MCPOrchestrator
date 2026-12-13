# MCPOrchestrator 2.0 — Scheduler Operations Guide

## 1. Starting & Managing the Scheduler

### REST API
- `POST /scheduler/start` — Start scheduler (`{"worker_id": "scheduler-main"}`).
- `POST /scheduler/cycle` — Execute one scheduling cycle (`{"worker_id": "scheduler-main"}`).
- `GET /scheduler/status` — Inspect scheduler state, config, resource metrics, and active counts.
- `POST /scheduler/pause` — Pause new dispatches (`{"reason": "..."}`). Active projects are not terminated.
- `POST /scheduler/resume` — Resume dispatching.
- `POST /scheduler/stop` — Stop the scheduler cleanly.
- `POST /scheduler/recover` — Reconcile state after an unexpected backend restart.

### MCP Tools (`mcp-server/server.py`)
- `mcporch_start_scheduler`, `mcporch_get_scheduler_status`, `mcporch_pause_scheduler`, `mcporch_resume_scheduler`, `mcporch_stop_scheduler`, `mcporch_run_scheduler_cycle`
- `mcporch_get_scheduler_config`, `mcporch_update_scheduler_config`
- `mcporch_get_eligible_projects`, `mcporch_get_scheduler_decisions`, `mcporch_get_scheduler_events`
- `mcporch_get_resource_metrics`, `mcporch_get_queue_stats`
- `mcporch_get_project_scheduling`, `mcporch_update_project_scheduling`

## 2. Configuration Parameters

| Field | Default | Bounds | Purpose |
|---|---|---|---|
| `max_concurrent_projects` | `2` | `1..32` | Max simultaneous non-terminal project executions |
| `max_concurrent_active_tasks` | `2` | `1..64` | Global active task cap |
| `max_active_tasks_per_project` | `1` | `1..8` | Per-project active task cap |
| `max_bridge_concurrency` | `1` | `1..16` | Max active ChatGPT bridge requests dispatched by scheduler |
| `policy` | `round_robin` | `fifo`, `round_robin`, `priority` | Project selection policy |
| `default_priority` | `50` | `1..100` | Default project priority |
| `aging_seconds` | `60.0` | `>= 1.0` | Seconds per +1 aging priority boost |
| `cpu_threshold_percent` | `90.0` | `10.0..100.0` | CPU utilization throttle threshold |
| `memory_threshold_percent` | `90.0` | `10.0..100.0` | Memory utilization throttle threshold |
| `min_available_memory_mb` | `256.0` | `32.0..65536.0` | Minimum free RAM before throttling |
| `max_queue_depth` | `20` | `1..500` | Max pending bridge queue depth before throttling |

## 3. Troubleshooting

- **Scheduler is `throttled`**: Inspect `GET /scheduler/status` (`resources.throttle_reasons`). Free system memory/CPU or adjust thresholds via `PATCH /scheduler/config`. Active projects continue running and are not killed.
- **Project stays queued**: Check `GET /scheduler/decisions?project_id=<id>` for exact `outcome` (`delayed` / `skipped`) and `reason` (e.g., `Global max_concurrent_projects (2) reached.`, `Bridge concurrency limit (1) reached.`, or `Active bridge request exists for conversation ...`).
- **Backend crash/restart**: Restart `backend.cli start`, then call `POST /scheduler/recover` (or `mcporch_run_scheduler_cycle`) to increment `recovery_attempts` and resume from persisted SQLite state.

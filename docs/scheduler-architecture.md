# MCPOrchestrator 2.0 — Scheduler Architecture

## 1. Overview

The Phase 7 scheduler (`backend/scheduler.py`) sits above the per-project execution controller (`backend/orchestrator.py`) and coordinates multiple authorized projects concurrently while preserving per-project sequential module execution and strict bridge/conversation isolation.

```
+-------------------------------------------------------------------+
|                  Global Orchestration Center                      |
|         (backend/mcporchestrator.html + scheduler_routes.py)      |
+---------------------------------+---------------------------------+
                                  |
                                  v
+-------------------------------------------------------------------+
|                   Persistent Scheduler                            |
|   backend/scheduler.py + backend/resource_manager.py              |
|   - Policies: fifo | round_robin | priority (with aging)          |
|   - Limits: global projects, global tasks, per-project, bridge    |
|   - Fencing: worker_id + lease_expires_at                         |
+---------------------------------+---------------------------------+
                                  |
         +------------------------+------------------------+
         v                        v                        v
+-----------------+      +-----------------+      +-----------------+
| Project A       |      | Project B       |      | Project C       |
| orchestrator.py |      | orchestrator.py |      | orchestrator.py |
| (running)       |      | (running)       |      | (queued)        |
+--------+--------+      +--------+--------+      +--------+--------+
         |                        |                        |
         +------------------------+------------------------+
                                  |
                                  v
+-------------------------------------------------------------------+
|            Shared Bridge Queue (bridge_queue in SQLite)           |
|   - Conversation-level exclusivity (conversation_id)              |
|   - Global bridge concurrency limit (default: 1)                  |
+-------------------------------------------------------------------+
```

## 2. Scheduler State Machine (`backend/state_machine.py`)

`SchedulerStatus` defines seven explicit states:
- `stopped` → `starting` → `running`
- `running` ↔ `throttled` (automatic when resource thresholds are exceeded or recover)
- `running` / `throttled` → `paused` → `running`
- `running` / `throttled` / `paused` / `failed` → `recovering` → `running` / `paused` / `failed`
- Any active state → `stopped`

The scheduler state is independent of individual project execution states: a project may be `paused` or `blocked` while the scheduler remains `running` for other eligible projects.

## 3. Scheduling Policies

1. **`fifo`**: Orders eligible projects by `enqueued_at` ascending.
2. **`round_robin`**: Rotates past `last_round_robin_project_id` so every eligible project receives fair dispatch turns.
3. **`priority`**: Orders by effective priority descending:
   - `effective_priority = base_priority + int(wait_seconds / aging_seconds)` (capped to prevent overflow), preventing low-priority starvation.

## 4. Concurrency, Bridge Coordination & Fencing

- **SQLite `BEGIN IMMEDIATE` Transactions**: All scheduler state changes, lease claims, and dispatches run inside write transactions (`backend/app.py::db(write=True)`).
- **Worker Fencing**: `scheduler_state` stores `worker_id` and `heartbeat_at` / `lease_expires_at`; competing workers cannot hijack an active lease until it expires or is explicitly stopped/recovered.
- **Conversation Exclusivity**: Before dispatching a project bound to `conversation_id`, the scheduler checks `bridge_queue` for any active (`pending` / `leased` / `in_progress`) request targeting the same `conversation_id` and delays the dispatch if one is active.

## 5. Resource Manager (`backend/resource_manager.py`)

Reads local system metrics (`/proc/stat`, `/proc/meminfo` on Linux) and SQLite workload counts (`active_project_executions`, `pending_bridge_requests`, `queue_depth`):
- Applies deterministic throttling rules against `cpu_threshold_percent`, `memory_threshold_percent`, `min_available_memory_mb`, and `max_queue_depth`.
- Reduces `recommended_max_projects` gradually under pressure rather than terminating active projects.
- Falls back to conservative configured limits if OS metrics are unavailable.

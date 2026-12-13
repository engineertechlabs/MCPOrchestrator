# Changelog

All notable changes to **MCPOrchestrator** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.2.0] - 2026-12-13

### Added
- **Project Lifecycle, Planning, Context & Prompt Generation (Phases 1–3)**: Persistent projects, phases, modules, validated execution state machine, versioned plans with dependency graph & requirements traceability, context fingerprinting, and structured prompt generation.
- **Independent Review, Autonomous Execution & Hardening (Phases 4–6)**: Evidence-based review/correction loop, SHA-256 artifact integrity, transactional outbox, invariant checks, online backup/restore, and autonomous multi-module orchestrator.
- **Multi-Project Scheduler & Resource Manager (Phase 7)**: Persistent FIFO/round-robin/priority+aging scheduler with global/per-project/bridge concurrency limits, lease fencing, and Global Scheduler dashboard.
- **Cross-Browser Integration & Interactive Auth (Phases 8–11)**: `BraveCDPConnector` with OS-assigned ephemeral CDP port discovery (`--remote-debugging-port=0`), `BrowserManager` + `BrowserDiscovery` + `BrowserProfileManager`, `ChromiumCDPAdapter` (Brave, Chrome, Edge, Opera, Chromium), `FirefoxWebDriverAdapter` (`geckodriver`), 6-state target authentication detection, `Open Login` / `Check Authentication` / `Run E2E Test` dashboard controls, and local-first storage/backup diagnostics.

## [1.1.0] - 2026-11-29

### Added
- **Local Web Dashboard (`GET /`)**: Built-in HTML dashboard for creating tasks, inspecting plans/events/verdicts, resetting bridge leases, and cancelling tasks.
- **Per-Project Concurrent Tasks**: Active-task uniqueness is scoped by `project_path`, and `GET /agent/next` / `mcporch_get_task` support optional `project_path` filtering.
- **Blocking Wait MCP Tool**: Added `mcporch_wait_for_task` in `mcp-server/server.py`.
- **Pluggable Web AI Adapters (`adapters.js`)**: Added site adapters for `chatgpt.com`, `claude.ai`, and `gemini.google.com` across Chromium and Firefox extensions.

## [1.0.0] - 2026-11-28

### Added
- **FastAPI + SQLite Orchestrator (`backend/app.py`)**:
  - Task lifecycle management (`planning` → `agent_pending` → `executing` → `verifying` → `complete` / `manual_review` / `failed`).
  - Atomic lease management for browser bridge (`/bridge/next`, `/bridge/release`, `/bridge/response`) and MCP agents (`/agent/next`, `/agent/heartbeat`, `/agent/report`).
  - Task cancellation (`POST /tasks/{task_id}/cancel`) and bridge lease reset (`POST /tasks/{task_id}/reset-bridge-lease`).
  - Optional shared-secret authentication via `MCPORCH_API_TOKEN` (`X-MCPOrch-Token` / `Authorization: Bearer`).
  - Non-common default port `18421` (`MCPORCH_PORT`).
- **Cross-Platform CLI & OS User Services (`backend/cli.py`, `pyproject.toml`)**:
  - `mcporchestrator start`, `status`, `install-service`, `uninstall-service`.
  - Native user-level background services for Linux (`systemd --user`), macOS (`launchd`), and Windows (Task Scheduler).
- **Browser Extensions (`chromium-extension/`, `firefox-extension/`)**:
  - Manifest V3 support for Chromium-based browsers (Chrome, Brave, Edge, Vivaldi, Opera, Arc) and Firefox 109+.
  - Cross-tab serialized ownership lock, bounded per-message retries with exponential backoff, context-invalidation teardown, ProseMirror normalization, and live ChatGPT DOM response capture.
  - Interactive extension popup (`popup.html` / `popup.js`) for health status, Pause/Resume, Backend URL, and API Token configuration.
- **MCP Server (`mcp-server/server.py`)**:
  - Stdio FastMCP server exposing `mcporch_create_task`, `mcporch_task_status`, `mcporch_list_tasks`, `mcporch_cancel_task`, `mcporch_get_task`, `mcporch_heartbeat`, and `mcporch_submit_result`.
- **Tests & CI**:
  - Python `unittest` suite (`tests/test_backend.py`, `tests/test_cli.py`).
  - Node.js `node:test` suite (`tests/bridge.test.js`).
  - GitHub Actions CI matrix across Ubuntu, macOS, and Windows (`.github/workflows/ci.yml`).

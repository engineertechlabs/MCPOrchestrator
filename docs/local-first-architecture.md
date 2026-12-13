# MCPOrchestrator 2.0 — Local-First Architecture

## 1. Component Dependency Matrix

| Component | Offline Capable | Network Required | Browser Required | Persistence |
|---|---|---|---|---|
| FastAPI Backend (`backend/app.py`) | Yes | No (loopback `127.0.0.1:18421`) | No | SQLite WAL (`mcporchestrator.sqlite3`) |
| Project / Plan / State Machine | Yes | No | No | SQLite |
| Multi-Project Scheduler & Resource Manager | Yes | No | No | SQLite + `/proc` local metrics |
| MCP Server (`mcp-server/server.py`) | Yes | No (loopback HTTP to backend) | No | Stateless proxy |
| Native Brave CDP (`backend/brave_cdp_connector.py`) | Local tabs yes | Only for remote websites | Yes (existing Brave) | None (no secrets stored) |
| Browser Extension (`chromium-extension/`, `firefox-extension/`) | Polls local backend | Only for ChatGPT/Claude/Gemini tabs | Yes | None |
| ChatGPT Web Generation / Review | No | Yes | Yes | Responses persisted in SQLite |

## 2. Paid Cloud Services

MCPOrchestrator 2.0 requires **zero** paid cloud API keys, cloud databases, cloud queues, or hosted telemetry. Local LLM inference is **not** claimed; Web AI prompt generation and independent review occur through the user's authenticated browser session when online, while all local project, planning, queuing, scheduling, backup, and diagnostics work offline.

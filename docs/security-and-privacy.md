# MCPOrchestrator 2.0 — Security and Privacy

## 1. Local Service Exposure
- Backend binds to `127.0.0.1:18421` by default.
- Native Brave CDP enforces loopback-only (`127.0.0.1` / `localhost`) whenever `security.expose_remote` is `false`.
- Optional `MCPORCH_API_TOKEN` protects all project, planning, prompt, review, orchestrator, scheduler, diagnostics, and browser routes via `require_api_token`.

## 2. Data & Credential Privacy
- Project files, artifacts, SHA-256 hashes, submissions, reviews, and SQLite state remain strictly on the local filesystem.
- No browser cookies, passwords, or session tokens are read, exported, or persisted by `BraveCDPConnector` or `/browser/diagnostics`.
- `redact_sensitive_text()` strips `Authorization`, `Cookie`, `Set-Cookie`, `password`, and `api_key` values from logs, errors, and page content; `inspect_dom()` redacts password inputs.
- Only the explicit prompt constructed by `prompt_engine.py` / `review_engine.py` is sent to ChatGPT Web when queued in `bridge_queue`.

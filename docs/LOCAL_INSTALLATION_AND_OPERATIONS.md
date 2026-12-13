# MCPOrchestrator 2.0 — Local Installation & Operations

## 1. Local Setup
1. Use `.venv/bin/python` with dependencies from `pyproject.toml` (`fastapi`, `uvicorn[standard]`, `pydantic`, `httpx`, `mcp`), `playwright` (Chromium CDP), and `geckodriver` + `selenium` (Firefox WebDriver).
2. Installed browsers verified on this host: Brave (`159.1.101.63`), Google Chrome (`159.0.8154.58`), Chromium (`156.0.8078.129`), Mozilla Firefox (`153.8.0esr`).
3. Optionally set `MCPORCH_API_TOKEN` and `MCPORCH_DB`. Copy `browser_config.example.yaml` to `browser_config.yaml` to customize `provider` (`brave`, `chrome`, `edge`, `firefox`, `opera`, `chromium`) or `connection_mode` (Chromium dedicated sessions use OS-assigned ephemeral ports via `--remote-debugging-port=0` and `DevToolsActivePort`, never a hardcoded port).

## 2. Running Locally
- **Start Backend & Dashboard**:
  ```bash
  PYTHONPATH=. .venv/bin/python -m backend.cli start --host 127.0.0.1 --port 18421
  ```
- **Discover & Select Browser**:
  - `GET /browser/discover` (or MCP `mcporch_browser_discover`)
  - `POST /browser/select` (`{"browser": "chrome"}` or MCP `mcporch_browser_select`)
  - `POST /browser/launch-dedicated` to start an isolated dedicated profile without touching normal user browser data.
- **Interactive Authentication & E2E Flow**:
  1. Select browser (`brave`, `chrome`, `chromium`, `firefox`) in the dashboard **Browser Integration (Cross-Browser)** panel (or `POST /browser/select`).
  2. Click **Launch Browser** (`POST /browser/launch-dedicated`) or **Open Login** (`POST /browser/open-login`) to open a non-headless isolated profile at `https://chatgpt.com`.
  3. Complete login, MFA, or Cloudflare verification manually in the browser window.
  4. Click **Check Authentication** (`POST /browser/check-auth`) until `auth_state` is `authenticated`, then click **Run E2E Test** (`POST /browser/run-e2e-test`).
- **Verify Release Candidate**:
  ```bash
  PYTHONPATH=. .venv/bin/python -m pytest -v
  node --test tests/bridge.test.js
  .venv/bin/python scripts/release_check.py
  ```

## 3. Backup & Restore
- Online backup: `POST /backup` (or `backend.hardening.backup_database`).
- Restore: Stop backend, run `backend.hardening.restore_database(backup_path, target_db_path)`, and restart backend.

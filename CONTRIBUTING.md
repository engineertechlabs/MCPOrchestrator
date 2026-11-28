# Contributing to MCPOrchestrator

Thank you for contributing to MCPOrchestrator!

## Repository Layout

- `backend/` — FastAPI orchestrator and SQLite persistence (`app.py`)
- `mcp-server/` — Stdio FastMCP server (`server.py`)
- `chromium-extension/` — Manifest V3 extension for Chromium-based browsers
- `firefox-extension/` — Manifest V3 extension for Firefox 109+
- `tests/` — Python backend unit tests (`test_backend.py`) and Node.js extension unit tests (`bridge.test.js`)

## Running Tests

Run both test suites before opening a pull request:

```bash
# Backend unit tests
python -m unittest discover -s tests -v

# Extension unit tests & syntax checks
node --check chromium-extension/*.js firefox-extension/*.js
python -m json.tool chromium-extension/manifest.json > /dev/null
python -m json.tool firefox-extension/manifest.json > /dev/null
node --test tests/bridge.test.js
```

## Guidelines

- Keep `chromium-extension/` and `firefox-extension/` JS logic (`background.js`, `bridge_utils.js`, `content.js`, `coordinator.js`) in sync.
- Never commit `.sqlite3` database files, `.env` files, or credentials.
- Add or update unit tests in `tests/` for any bug fix or new feature.

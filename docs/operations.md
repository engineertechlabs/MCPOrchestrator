# MCPOrchestrator 2.0 — Operations, Release & Upgrade Guide

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `MCPORCH_PORT` | `18421` | Local FastAPI server port |
| `MCPORCH_DB` | `backend/mcporchestrator.sqlite3` | SQLite database file path |
| `MCPORCH_API_TOKEN` | _(empty)_ | Optional API token (`X-MCPOrch-Token` or `Authorization: Bearer`) |
| `MCPORCH_ALLOWED_HOSTS` | `127.0.0.1,localhost,::1,[::1],testserver` | Allowed `Host` headers |
| `MCPORCH_WORKSPACE_ROOT` | _(empty)_ | Optional root directory restricting `project_path` |
| `MCPORCH_MAX_RETRIES` | `3` | Default bridge retry limit |
| `MCPORCH_URL` | `http://127.0.0.1:18421` | Backend URL used by `mcp-server/server.py` |

## Startup & Shutdown

```bash
# Start local backend
.venv/bin/python -m backend.cli start --host 127.0.0.1 --port 18421

# Check health & schema version
curl -s http://127.0.0.1:18421/health

# Stop cleanly via Ctrl+C (SIGINT) or service manager
```

## Database Backup, Migration & Rollback

1. **Online Backup** (authenticated when `MCPORCH_API_TOKEN` is set):
   - `POST /admin/backup` creates a consistent SQLite snapshot in `backend/backups/`.
   - Or offline: `cp backend/mcporchestrator.sqlite3 backend/mcporchestrator.sqlite3.bak`.
2. **Migration**: Startup (`init_db()`) runs idempotent `CREATE TABLE IF NOT EXISTS` and additive `ALTER TABLE` migrations, recording versions `1..6` in `schema_migrations` without modifying or deleting existing records.
3. **Rollback**: Stop the server and restore the pre-upgrade `.sqlite3` backup file.

## Local Release Checklist

1. Run `.venv/bin/python scripts/release_check.py`.
2. Run `PYTHONPATH=. .venv/bin/python -m pytest -v`.
3. Run `node --test tests/bridge.test.js`.
4. Package extensions locally: `.venv/bin/python scripts/package_extensions.py` (outputs to `dist/`).
5. Verify `/health` and `/diagnostics` on a fresh startup.

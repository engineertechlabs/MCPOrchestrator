# MCPOrchestrator 2.0 — Local Operations Guide

## 1. Startup & Health Checks
- Start backend: `.venv/bin/python -m backend.cli start --host 127.0.0.1 --port 18421`
- Check health & storage: `GET /health`, `GET /diagnostics` (includes `local_first` status, `db_size_bytes`, `disk_free_mb`, and `low_disk_warning`), `GET /browser/diagnostics`.
- Start MCP server: `.venv/bin/python mcp-server/server.py`

## 2. Backup & Restore
- **Online Backup**: Call `POST /backup` or `backend.hardening.backup_database(db_path)` to create a consistent snapshot via `sqlite3.Connection.backup()`.
- **Restore**: Call `backend.hardening.restore_database(backup_path, target_db_path)` (which verifies `PRAGMA integrity_check == 'ok'`) into a target database path while the backend is stopped, then restart the backend. Never overwrite the active production DB during tests.

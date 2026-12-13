# MCPOrchestrator 2.0 — Final Test Matrix

| Test File | Scope | Result | Command |
|---|---|---|---|
| `tests/test_backend.py` | Core bridge, leases, follow-ups, auth | 9 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_cli.py` | CLI install/uninstall, systemd/launchd/windows, extensions | 5 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_mcp_server.py` | All Phase 1–9 `mcporch_*` MCP tool routing | 11 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_project_lifecycle.py` | Phase 1 projects, phases, modules, state machine, migrations | 8 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_planning_engine.py` | Phase 2 plans, dependencies, cycles, traceability, approval | 5 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_phase3_context_and_prompts.py` | Phase 3 context fingerprinting, prompt generation, bridge roundtrip | 5 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_phase4_review_and_correction.py` | Phase 4 evidence-based review, correction loop, retry budget | 5 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_phase5_orchestrator.py` | Phase 5 autonomous multi-phase loop, pause/resume/stop/recover | 2 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_phase6_reliability.py` | Phase 6 SHA-256 artifacts, idempotency, invariants, backup, auth | 4 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_phase7_scheduler.py` | Phase 7 FIFO/RR/priority+aging, concurrency, throttling, fencing | 6 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_brave_cdp_connector.py` | Brave CDP discovery, `DevToolsActivePort`, lifecycle, security, routes | 6 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_brave_cdp_live.py` | Live dedicated Brave CDP launch, `/json/version`, tabs, disconnect, reconnect | 1 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v tests/test_brave_cdp_live.py` |
| `tests/test_phase9_browser_integration.py` | Conversation isolation, duplicates, diagnostics, dashboard | 2 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_phase10_local_first.py` | Offline ops, low-disk warning, backup/restore, auth, redaction | 4 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_cross_browser_adapters.py` | Cross-browser config validation, profile isolation, discovery, Firefox & Manager | 4 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v` |
| `tests/test_cross_browser_live.py` | Live Brave, Chrome, Chromium, Firefox adapters (Edge & Opera `NOT_INSTALLED`) | 4 passed, 2 skipped | `PYTHONPATH=. .venv/bin/python -m pytest -v tests/test_cross_browser_live.py` |
| `tests/test_audit_comprehensive.py` | Areas 1–7 audit: session_id, cleanup, concurrent CDP, auth redirect, closed tabs, out-of-order/expired bridge, mocked Edge/Opera, prompt injection | 6 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v tests/test_audit_comprehensive.py` |
| `tests/test_final_reliability_verification.py` | Process-group child/SIGKILL safety, FastAPI lifespan & manager shutdown isolation, concurrent sessions + lease expiry + restart recovery | 4 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v tests/test_final_reliability_verification.py` |
| `tests/test_cross_browser_auth.py` | All 6 auth states, `/browser/{open-login,check-auth,run-e2e-test}`, persistent profile, dashboard auth controls | 3 passed | `PYTHONPATH=. .venv/bin/python -m pytest -v tests/test_cross_browser_auth.py` |
| `tests/bridge.test.js` | Extension prompt insertion, DOM matching, lease/tab coordination | 19 passed | `node --test tests/bridge.test.js` |
| `scripts/release_check.py` | Package/extension version & asset consistency | `ok: true` | `.venv/bin/python scripts/release_check.py` |

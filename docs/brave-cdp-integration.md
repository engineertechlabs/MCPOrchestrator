# Native Brave CDP Integration (Phase 8)

## 1. Architecture

`BraveCDPConnector` (`backend/brave_cdp_connector.py`) connects MCPOrchestrator directly to the user's **already-running, authenticated Brave browser** via Chrome DevTools Protocol (CDP) without launching a separate browser or creating a temporary profile:

```text
MCPOrchestrator (mcp-server/server.py -> mcporch_browser_*)
       |
       v
Browser REST Router (backend/browser_routes.py)
       |
       v
BraveCDPConnector & BraveBrowserOperations (backend/brave_cdp_connector.py)
       |
       +-- Brave Profile Discovery (OS -> ~/.config/BraveSoftware/Brave-Browser)
       +-- DevToolsActivePort Reader (port + /devtools/browser/<id>)
       +-- WebSocket Endpoint Resolver (ws://127.0.0.1:<port><ws_path>)
       +-- Playwright CDP Connector (connect_over_cdp)
       |
       v
Existing Brave Browser (Existing Contexts & Authenticated Tabs)
```

## 2. Traditional Remote Debugging vs. Brave Authorization-Based Debugging

| Aspect | Traditional Chromium (`--remote-debugging-port`) | Modern Brave Authorization-Based Debugging |
|---|---|---|
| Discovery HTTP endpoints | Exposes `/json/version` and `/json/list` | May **not** expose `/json/version` or `/json/list` |
| Endpoint discovery | HTTP JSON or `DevToolsActivePort` | `DevToolsActivePort` (`<port>\n/devtools/browser/<id>`) |
| Authorization | Open to any local process | Prompts user in Brave UI to authorize the CDP client; handshake waits until approved |
| Health check | Often probed `/json/version` | Connect directly over WebSocket via `connect_over_cdp()` and check `browser.is_connected()` |

Because `/json/version` and `/json/list` are not guaranteed to be exposed, `BraveCDPConnector` **never** relies on them for discovery or connection health.

## 3. Installation & Brave Setup

1. Ensure `playwright` is available in your Python environment (do **not** use `--break-system-packages`).
2. Start your normal Brave browser (`/opt/brave.com/brave/brave` on Linux) with remote debugging enabled (or enable it via `brave://inspect/#remote-debugging`).
3. Verify `DevToolsActivePort` exists in your normal Brave profile:
   - Linux: `~/.config/BraveSoftware/Brave-Browser/DevToolsActivePort`
   - macOS (planned/supported path): `~/Library/Application Support/BraveSoftware/Brave-Browser/DevToolsActivePort`
   - Windows (planned/supported path): `%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data\DevToolsActivePort`
4. When MCPOrchestrator initiates its first CDP connection, approve the authorization prompt in Brave if prompted.

## 4. Configuration (`browser_config.example.yaml`)

Place `browser_config.yaml` in the working directory or `~/.config/mcporchestrator/browser.yaml` (or set `MCPORCH_BROWSER_CONFIG`):

```yaml
browser:
  provider: brave
  connection_mode: existing_instance
  auto_discover: true
  user_data_dir: null
  devtools_active_port_file: null
  host: 127.0.0.1
  reconnect:
    enabled: true
    max_attempts: 3
    backoff_seconds: 2
  security:
    expose_remote: false
    log_sensitive_data: false
```

## 5. Connection Lifecycle & MCP Tools

- `connect()` resolves `DevToolsActivePort` dynamically and calls `playwright.chromium.connect_over_cdp(ws_url)`. It never calls `launch()` or `launch_persistent_context()`.
- `disconnect()` detaches the Playwright CDP client (`browser.close()` + `playwright.stop()`) without terminating the user's Brave process.
- `reconnect()` re-reads `DevToolsActivePort` (handling Brave restarts that assign a new port/UUID) with bounded retry and backoff.

Registered MCP tools in `mcp-server/server.py`:
- `mcporch_browser_get_status`
- `mcporch_browser_list_tabs`
- `mcporch_browser_get_active_tabs`
- `mcporch_browser_navigate`
- `mcporch_browser_create_tab`
- `mcporch_browser_get_page_content`
- `mcporch_browser_inspect_dom`

## 6. Security Considerations

- Loopback-only binding (`127.0.0.1` / `localhost`) is enforced whenever `security.expose_remote` is `false`.
- `redact_sensitive_text()` strips `Authorization`, `Cookie`, `Set-Cookie`, and credential tokens from error messages, logs, and page content.
- `inspect_dom()` redacts password input values and sensitive attributes.
- Page text and DOM payloads are marked `untrusted_content: true`.
- Only `http://`, `https://`, and `about:` URLs are permitted for navigation.

## 7. Troubleshooting

- **`DEVTOOLS_ACTIVE_PORT_MISSING`**: Brave is not running or remote debugging is disabled.
- **`DEVTOOLS_ACTIVE_PORT_INCOMPLETE` / `INVALID_*`**: `DevToolsActivePort` is empty or partially written; retry once Brave finishes starting.
- **`STALE_CDP_ENDPOINT`**: Brave restarted or closed; call `POST /browser/reconnect`.
- **`CDP_CONNECTION_TIMEOUT`**: Brave's authorization dialog is waiting for user approval in the browser UI, or debugging is blocked.
- **`CDP_AUTHORIZATION_DENIED`**: The user/browser denied the remote debugging authorization prompt.

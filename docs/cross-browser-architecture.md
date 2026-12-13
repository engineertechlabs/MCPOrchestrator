# MCPOrchestrator 2.0 — Cross-Browser Architecture & Support Matrix

## 1. Architecture

```text
MCPOrchestrator (REST / MCP / Dashboard)
       |
       v
BrowserManager (backend/browser_manager.py)
  - Browser selection, config validation, unified diagnostics, owned-session cleanup
       |
       +-- BrowserDiscovery (executable, version, driver & capability detection)
       +-- BrowserProfileManager (isolated profiles under ~/.config/mcporchestrator/)
       |
       +--> ChromiumCDPAdapter (Brave, Chrome, Edge, Opera, Chromium)
       |      -> BraveCDPConnector + Playwright connect_over_cdp()
       |
       +--> FirefoxWebDriverAdapter (Mozilla Firefox)
              -> geckodriver + selenium.webdriver.Firefox (dedicated profile)
```

## 2. Browser Support Matrix (Observed on This Machine)

| Browser | Detected Executable & Version | Adapter / Protocol | Session Mode | Automated Unit/Adapter | Live Adapter Test | Live ChatGPT Web E2E |
|---|---|---|---|---|---|---|
| **Brave** | `/opt/brave.com/brave/brave` (`Brave Browser 159.1.101.63`) | `ChromiumCDPAdapter` (CDP) | `dedicated_profile` (OS-assigned ephemeral port via `--remote-debugging-port=0` + `DevToolsActivePort`) or `existing_instance` (`9222` w/ UI Allow) | `PASS` | `PASS` (`test_live_brave`) | `PASS` (via extension bridge `94bf87d3-4bd1-4ca7-afed-8446392dd317`) |
| **Google Chrome** | `/usr/bin/google-chrome` (`Google Chrome 159.0.8154.58`) | `ChromiumCDPAdapter` (CDP) | `dedicated_profile` (OS-assigned ephemeral port via `--remote-debugging-port=0`) | `PASS` | `PASS` (`test_live_chrome`) | `NOT_VERIFIED` |
| **Chromium** | `/usr/bin/chromium` (`Chromium 156.0.8078.129`) | `ChromiumCDPAdapter` (CDP) | `dedicated_profile` (OS-assigned ephemeral port via `--remote-debugging-port=0`) | `PASS` | `PASS` (`test_live_chromium`) | `NOT_VERIFIED` |
| **Mozilla Firefox** | `/usr/bin/firefox` (`Mozilla Firefox 153.8.0esr`) | `FirefoxWebDriverAdapter` (WebDriver/`geckodriver`) | `dedicated_profile` only (`existing_instance` attach unsupported) | `PASS` | `PASS` (`test_live_firefox`) | `NOT_VERIFIED` |
| **Microsoft Edge** | Not found | `ChromiumCDPAdapter` (CDP) | `dedicated_profile` / `existing_instance` | `PASS` (discovery/config) | `NOT_INSTALLED` | `NOT_INSTALLED` |
| **Opera** | Not found | `ChromiumCDPAdapter` (CDP) | `dedicated_profile` / `existing_instance` | `PASS` (discovery/config) | `NOT_INSTALLED` | `NOT_INSTALLED` |

## 3. Onboarding Additional Chromium Browsers

Additional browsers are added via `BROWSER_SPECS` in `backend/browser_adapters.py` with explicit binary paths, user-data directories, capability flags, and dedicated live tests in `tests/test_cross_browser_live.py`. A browser is never marked `PASS` without executed adapter and live verification.

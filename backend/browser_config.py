from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ReconnectConfig:
    enabled: bool = True
    max_attempts: int = 3
    backoff_seconds: float = 2.0


@dataclass(frozen=True)
class BrowserSecurityConfig:
    expose_remote: bool = False
    log_sensitive_data: bool = False


@dataclass(frozen=True)
class BrowserConfig:
    provider: str = "brave"
    connection_mode: str = "existing_instance"
    auto_discover: bool = True
    user_data_dir: str | None = None
    devtools_active_port_file: str | None = None
    host: str = "127.0.0.1"
    brave_executable: str | None = None
    executable_path: str | None = None
    reconnect: ReconnectConfig = field(default_factory=ReconnectConfig)
    security: BrowserSecurityConfig = field(default_factory=BrowserSecurityConfig)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_config_file(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore
        except ImportError:
            # Minimal fallback if PyYAML is absent: try JSON first
            return json.loads(raw)
        loaded = yaml.safe_load(raw)
        return loaded if isinstance(loaded, dict) else {}
    loaded = json.loads(raw)
    return loaded if isinstance(loaded, dict) else {}


def load_browser_config(config_path: str | Path | None = None) -> BrowserConfig:
    """Load browser CDP configuration from optional YAML/JSON file and environment overrides."""
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(Path(config_path).expanduser())
    elif os.environ.get("MCPORCH_BROWSER_CONFIG"):
        candidates.append(Path(os.environ["MCPORCH_BROWSER_CONFIG"]).expanduser())
    else:
        candidates.extend(
            [
                Path.cwd() / "browser_config.yaml",
                Path.cwd() / "browser_config.json",
                Path.home() / ".config" / "mcporchestrator" / "browser.yaml",
            ]
        )

    data: dict[str, Any] = {}
    for candidate in candidates:
        if candidate.is_file():
            loaded = _parse_config_file(candidate)
            data = loaded.get("browser", loaded) if isinstance(loaded.get("browser", loaded), dict) else {}
            break

    rec_raw = data.get("reconnect") if isinstance(data.get("reconnect"), dict) else {}
    sec_raw = data.get("security") if isinstance(data.get("security"), dict) else {}

    user_data_dir = os.environ.get("MCPORCH_BRAVE_USER_DATA_DIR") or data.get("user_data_dir")
    port_file = os.environ.get("MCPORCH_BRAVE_DEVTOOLS_FILE") or data.get("devtools_active_port_file")
    host = (os.environ.get("MCPORCH_BRAVE_HOST") or data.get("host") or "127.0.0.1").strip()
    brave_executable = os.environ.get("MCPORCH_BRAVE_EXECUTABLE") or data.get("brave_executable")
    executable_path = os.environ.get("MCPORCH_BROWSER_EXECUTABLE") or data.get("executable_path") or brave_executable

    return BrowserConfig(
        provider=str(data.get("provider") or "brave").lower(),
        connection_mode=str(data.get("connection_mode") or "existing_instance"),
        auto_discover=bool(data.get("auto_discover", True)),
        user_data_dir=str(user_data_dir) if user_data_dir else None,
        devtools_active_port_file=str(port_file) if port_file else None,
        host=host,
        brave_executable=str(brave_executable) if brave_executable else None,
        executable_path=str(executable_path) if executable_path else None,
        reconnect=ReconnectConfig(
            enabled=bool(rec_raw.get("enabled", True)),
            max_attempts=max(1, int(rec_raw.get("max_attempts", 3))),
            backoff_seconds=max(0.0, float(rec_raw.get("backoff_seconds", 2.0))),
        ),
        security=BrowserSecurityConfig(
            expose_remote=bool(sec_raw.get("expose_remote", False)),
            log_sensitive_data=bool(sec_raw.get("log_sensitive_data", False)),
        ),
    )


SUPPORTED_BROWSER_PROVIDERS = ("brave", "chrome", "edge", "firefox", "opera", "chromium")
SUPPORTED_CONNECTION_MODES = ("existing_instance", "dedicated_profile")


def validate_browser_config(cfg: BrowserConfig) -> None:
    """Validate browser configuration before applying or persisting."""
    if cfg.provider not in SUPPORTED_BROWSER_PROVIDERS:
        raise ValueError(f"Unsupported browser provider '{cfg.provider}'. Allowed: {', '.join(SUPPORTED_BROWSER_PROVIDERS)}")
    if cfg.connection_mode not in SUPPORTED_CONNECTION_MODES:
        raise ValueError(f"Unsupported connection_mode '{cfg.connection_mode}'. Allowed: {', '.join(SUPPORTED_CONNECTION_MODES)}")
    if not cfg.security.expose_remote and cfg.host not in ("127.0.0.1", "localhost"):
        raise ValueError(f"Non-loopback host '{cfg.host}' is forbidden when security.expose_remote is false.")

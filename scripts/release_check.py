from __future__ import annotations

import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def check_versions() -> dict[str, str]:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg_ver = pyproject["project"]["version"]

    app_text = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
    m = re.search(r'FastAPI\(title="MCPOrchestrator",\s*version="([^"]+)"\)', app_text)
    if not m or m.group(1) != pkg_ver:
        raise AssertionError(f"backend/app.py FastAPI version mismatch vs pyproject.toml ({pkg_ver})")

    chr_manifest = json.loads((ROOT / "chromium-extension" / "manifest.json").read_text(encoding="utf-8"))
    ff_manifest = json.loads((ROOT / "firefox-extension" / "manifest.json").read_text(encoding="utf-8"))
    if chr_manifest["version"] != ff_manifest["version"]:
        raise AssertionError("Chromium and Firefox manifest versions differ.")

    return {
        "package_version": pkg_ver,
        "extension_version": chr_manifest["version"],
    }


def check_required_files() -> None:
    required = [
        "pyproject.toml",
        "requirements.txt",
        "mcp-server/requirements.txt",
        "backend/app.py",
        "backend/cli.py",
        "backend/orchestrator.py",
        "backend/hardening.py",
        "scripts/package_extensions.py",
        "docs/operations.md",
    ]
    for rel in required:
        if not (ROOT / rel).exists():
            raise AssertionError(f"Missing required release file: {rel}")


def main() -> int:
    check_required_files()
    versions = check_versions()
    print(json.dumps({"ok": True, **versions}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

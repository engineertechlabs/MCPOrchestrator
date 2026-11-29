from __future__ import annotations

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"


def package_dir(src_dir: Path, out_zip: Path) -> None:
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(src_dir.rglob("*")):
            if path.is_file() and not path.name.startswith("."):
                zf.write(path, arcname=path.relative_to(src_dir))


def main() -> int:
    DIST.mkdir(parents=True, exist_ok=True)
    targets = [
        (ROOT / "chromium-extension", DIST / "mcporchestrator-chromium.zip"),
        (ROOT / "firefox-extension", DIST / "mcporchestrator-firefox.zip"),
    ]
    for src, out in targets:
        if not src.exists():
            continue
        package_dir(src, out)
        print(f"Packaged {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

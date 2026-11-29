from __future__ import annotations

import argparse
import importlib.resources
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

import httpx
import uvicorn

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("MCPORCH_PORT") or os.environ.get("MCPORCH_PORT") or "18421")
SERVICE_NAME = "mcporchestrator"
LAUNCHD_LABEL = "com.mcporchestrator.server"
WINDOWS_TASK_NAME = "MCPOrchestratorServer"


def render_systemd_unit(
    python_exec: str,
    workdir: Path,
    port: int,
    token: str = "",
    env_file: Path | None = None,
) -> str:
    env_lines = [f"Environment=MCPORCH_PORT={port}"]
    if env_file is not None:
        env_lines.append(f"EnvironmentFile={env_file}")
    elif token:
        env_lines.append(f"Environment=MCPORCH_API_TOKEN={token}")
    env_block = "\n".join(env_lines)
    exec_cmd = f"{shlex.quote(python_exec)} -m backend.cli start --port {port}"
    return (
        "[Unit]\n"
        "Description=MCPOrchestrator Local Server\n"
        "After=network.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={workdir}\n"
        f"{env_block}\n"
        f"ExecStart={exec_cmd}\n"
        "Restart=on-failure\n"
        "RestartSec=3\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def render_launchd_plist(
    python_exec: str,
    workdir: Path,
    port: int,
    token: str = "",
    log_dir: Path | None = None,
) -> str:
    logs = log_dir or (Path.home() / "Library" / "Logs" / "MCPOrchestrator")
    env_entries = [
        f"    <key>MCPORCH_PORT</key>\n    <string>{port}</string>"
    ]
    if token:
        env_entries.append(
            f"    <key>MCPORCH_API_TOKEN</key>\n    <string>{xml_escape(token)}</string>"
        )
    env_xml = "\n".join(env_entries)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        f"  <key>Label</key>\n  <string>{LAUNCHD_LABEL}</string>\n"
        "  <key>ProgramArguments</key>\n"
        "  <array>\n"
        f"    <string>{xml_escape(python_exec)}</string>\n"
        "    <string>-m</string>\n"
        "    <string>backend.cli</string>\n"
        "    <string>start</string>\n"
        "    <string>--port</string>\n"
        f"    <string>{port}</string>\n"
        "  </array>\n"
        f"  <key>WorkingDirectory</key>\n  <string>{xml_escape(str(workdir))}</string>\n"
        "  <key>EnvironmentVariables</key>\n"
        "  <dict>\n"
        f"{env_xml}\n"
        "  </dict>\n"
        "  <key>RunAtLoad</key>\n  <true/>\n"
        "  <key>KeepAlive</key>\n  <true/>\n"
        f"  <key>StandardOutPath</key>\n  <string>{xml_escape(str(logs / 'mcporchestrator.out.log'))}</string>\n"
        f"  <key>StandardErrorPath</key>\n  <string>{xml_escape(str(logs / 'mcporchestrator.err.log'))}</string>\n"
        "</dict>\n"
        "</plist>\n"
    )


def windows_pythonw(python_exec: str) -> str:
    exe = Path(python_exec)
    pythonw = exe.with_name("pythonw.exe")
    return str(pythonw) if pythonw.exists() else python_exec


def render_windows_task_cmd(python_exec: str, workdir: Path, port: int) -> str:
    py = windows_pythonw(python_exec)
    return f'cmd /c cd /d "{workdir}" && "{py}" -m backend.cli start --port {port}'


def cmd_start(args: argparse.Namespace) -> int:
    os.environ["MCPORCH_PORT"] = str(args.port)
    uvicorn.run(
        "backend.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    url = args.url.rstrip("/")
    try:
        res = httpx.get(f"{url}/health", timeout=5)
        print(json.dumps(res.json(), indent=2))
        return 0 if res.is_success else 1
    except Exception as exc:
        print(f"MCPOrchestrator backend unreachable at {url}: {exc}", file=sys.stderr)
        return 1


def cmd_install_service(args: argparse.Namespace) -> int:
    system = platform.system()
    port = args.port
    token = args.token or os.environ.get("MCPORCH_API_TOKEN", "").strip()
    py = sys.executable

    if system == "Linux":
        unit_path = Path.home() / ".config" / "systemd" / "user" / f"{SERVICE_NAME}.service"
        env_path = unit_path.with_suffix(".env")
        content = render_systemd_unit(py, PROJECT_ROOT, port, token, env_file=env_path if token else None)
        if args.dry_run:
            print(f"# Target: {unit_path}\n{content}")
            return 0
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        if token:
            env_path.write_text(f"MCPORCH_API_TOKEN={token}\n", encoding="utf-8")
            os.chmod(env_path, 0o600)
        elif env_path.exists():
            env_path.unlink()
        unit_path.write_text(content, encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", f"{SERVICE_NAME}.service"], check=True)
        print(f"Installed and started systemd user service: {unit_path}")
        return 0

    if system == "Darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        log_dir = Path.home() / "Library" / "Logs" / "MCPOrchestrator"
        content = render_launchd_plist(py, PROJECT_ROOT, port, token, log_dir)
        if args.dry_run:
            print(f"# Target: {plist_path}\n{content}")
            return 0
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        log_dir.mkdir(parents=True, exist_ok=True)
        plist_path.write_text(content, encoding="utf-8")
        uid = str(os.getuid())
        subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist_path)], check=False)
        subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], check=True)
        print(f"Installed and started launchd user agent: {plist_path}")
        return 0

    if system == "Windows":
        task_cmd = render_windows_task_cmd(py, PROJECT_ROOT, port)
        if args.dry_run:
            print(f"# Scheduled Task {WINDOWS_TASK_NAME}: {task_cmd}")
            return 0
        subprocess.run(
            ["schtasks", "/Create", "/F", "/SC", "ONLOGON", "/TN", WINDOWS_TASK_NAME, "/TR", task_cmd],
            check=True,
        )
        subprocess.run(["schtasks", "/Run", "/TN", WINDOWS_TASK_NAME], check=True)
        print(f"Installed and started Windows Scheduled Task: {WINDOWS_TASK_NAME}")
        return 0

    print(f"Unsupported OS for service installation: {system}", file=sys.stderr)
    return 1


def cmd_uninstall_service(args: argparse.Namespace) -> int:
    system = platform.system()

    if system == "Linux":
        unit_path = Path.home() / ".config" / "systemd" / "user" / f"{SERVICE_NAME}.service"
        env_path = unit_path.with_suffix(".env")
        if args.dry_run:
            print(f"# Would disable and remove {unit_path}")
            return 0
        subprocess.run(["systemctl", "--user", "disable", "--now", f"{SERVICE_NAME}.service"], check=False)
        if unit_path.exists():
            unit_path.unlink()
        if env_path.exists():
            env_path.unlink()
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        print(f"Removed systemd user service: {unit_path}")
        return 0

    if system == "Darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        if args.dry_run:
            print(f"# Would bootout and remove {plist_path}")
            return 0
        uid = str(os.getuid())
        subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist_path)], check=False)
        if plist_path.exists():
            plist_path.unlink()
        print(f"Removed launchd user agent: {plist_path}")
        return 0

    if system == "Windows":
        if args.dry_run:
            print(f"# Would end and delete Windows Scheduled Task {WINDOWS_TASK_NAME}")
            return 0
        subprocess.run(["schtasks", "/End", "/TN", WINDOWS_TASK_NAME], check=False)
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", WINDOWS_TASK_NAME], check=False)
        print(f"Removed Windows Scheduled Task: {WINDOWS_TASK_NAME}")
        return 0

    print(f"Unsupported OS for service removal: {system}", file=sys.stderr)
    return 1


def cmd_watch(args: argparse.Namespace) -> int:
    url = args.url.rstrip("/")
    token = args.token or os.environ.get("MCPORCH_API_TOKEN", "").strip()
    headers = {"X-MCPOrch-Token": token} if token else {}
    last_line = ""
    try:
        with httpx.Client(timeout=None) as client:
            with client.stream("GET", f"{url}/tasks/{args.task_id}/stream", headers=headers) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines():
                    if not line.startswith("data: "):
                        continue
                    snap = json.loads(line[6:])
                    prog = snap.get("bridge_progress") or {}
                    prog_str = (
                        f" | bridge={prog.get('progress_stage')} ({prog.get('progress_chars', 0)} chars)"
                        if prog.get("progress_stage")
                        else ""
                    )
                    summary = f"[{snap.get('status')}] {snap.get('title', args.task_id)}{prog_str}"
                    if summary != last_line:
                        print(summary, flush=True)
                        last_line = summary
                    if snap.get("status") in ("complete", "failed", "manual_review"):
                        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"Watch failed: {exc}", file=sys.stderr)
        return 1
    return 0


def _export_extension_dir(pkg_name: str, fallback_dir: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    try:
        pkg_files = importlib.resources.files(pkg_name)
        for item in pkg_files.iterdir():
            if item.name in ("__init__.py", "__pycache__") or item.name.endswith(".pyc"):
                continue
            if item.is_file():
                (dest_dir / item.name).write_bytes(item.read_bytes())
                copied += 1
    except Exception:
        copied = 0

    if copied == 0 and fallback_dir.exists():
        for src in fallback_dir.iterdir():
            if src.name in ("__init__.py", "__pycache__") or src.name.endswith(".pyc"):
                continue
            if src.is_file():
                shutil.copy2(src, dest_dir / src.name)
    return dest_dir


def cmd_setup(args: argparse.Namespace) -> int:
    out_root = Path(args.out).expanduser().resolve()
    chromium_dir = _export_extension_dir("mcporch_ext_chromium", PROJECT_ROOT / "chromium-extension", out_root / "chromium")
    firefox_dir = _export_extension_dir("mcporch_ext_firefox", PROJECT_ROOT / "firefox-extension", out_root / "firefox")

    mcp_exec = shutil.which("mcporchestrator-mcp") or "mcporchestrator-mcp"
    banner = f"""
====================================================================
  MCPOrchestrator Setup Complete!
====================================================================

1. BROWSER EXTENSIONS EXTRACTED TO:
   - Chromium (Chrome / Brave / Edge):
     {chromium_dir}
     -> Open chrome://extensions (or brave://extensions)
     -> Enable "Developer mode" -> Click "Load unpacked" -> Select the folder above.

   - Firefox:
     {firefox_dir}
     -> Open about:debugging#/runtime/this-firefox
     -> Click "Load Temporary Add-on..." -> Select manifest.json in the folder above.

2. START THE LOCAL ORCHESTRATOR SERVER:
   mcporchestrator start
   # Or run permanently in the background:
   mcporchestrator install-service

   Dashboard URL: http://127.0.0.1:{DEFAULT_PORT}/

3. CONNECT YOUR MCP CODING AGENT (Antigravity / Cursor / Claude Code):
   Add this to your MCP config JSON:
   {{
     "mcpServers": {{
       "mcporchestrator": {{
         "command": "{mcp_exec}"
       }}
     }}
   }}

4. OPEN A WEB AI TAB:
   Log in to https://chatgpt.com, https://claude.ai, or https://gemini.google.com
   and keep the tab open while your coding agent works.

Guide: https://pypi.org/project/mcporch/
====================================================================
"""
    print(banner)
    if not getattr(args, "no_browser", False):
        try:
            webbrowser.open("https://pypi.org/project/mcporch/", new=2)
        except Exception:
            pass
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mcporchestrator", description="MCPOrchestrator local server CLI")
    sub = parser.add_subparsers(dest="command", required=False)

    p_setup = sub.add_parser("setup", help="Extract browser extensions and print full setup instructions")
    p_setup.add_argument("--out", default="~/.mcporchestrator/extensions", help="Directory to extract browser extensions")
    p_setup.add_argument("--no-browser", action="store_true", help="Do not auto-open the PyPI setup guide")
    p_setup.set_defaults(func=cmd_setup)

    p_start = sub.add_parser("start", help="Start the MCPOrchestrator FastAPI server")
    p_start.add_argument("--host", default=DEFAULT_HOST)
    p_start.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_start.add_argument("--reload", action="store_true")
    p_start.set_defaults(func=cmd_start)

    p_status = sub.add_parser("status", help="Check MCPOrchestrator backend health")
    p_status.add_argument("--url", default=f"http://{DEFAULT_HOST}:{DEFAULT_PORT}")  # NOSONAR (local loopback)
    p_status.set_defaults(func=cmd_status)

    p_inst = sub.add_parser("install-service", help="Install MCPOrchestrator as a user-level OS background service")
    p_inst.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_inst.add_argument("--token", default="")
    p_inst.add_argument("--dry-run", action="store_true")
    p_inst.set_defaults(func=cmd_install_service)

    p_uninst = sub.add_parser("uninstall-service", help="Remove the MCPOrchestrator user-level OS background service")
    p_uninst.add_argument("--dry-run", action="store_true")
    p_uninst.set_defaults(func=cmd_uninstall_service)

    p_watch = sub.add_parser("watch", help="Stream live status and Web AI progress for a task")
    p_watch.add_argument("task_id", help="Task ID to watch")
    p_watch.add_argument("--url", default=f"http://{DEFAULT_HOST}:{DEFAULT_PORT}")  # NOSONAR (local loopback)
    p_watch.add_argument("--token", default="")
    p_watch.set_defaults(func=cmd_watch)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        return cmd_setup(argparse.Namespace(out="~/.mcporchestrator/extensions", no_browser=False))
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

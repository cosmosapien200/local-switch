"""XDG autostart entry so Local Switch starts at login."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from .paths import atomic_write

FILE_NAME = "localswitch.desktop"


def autostart_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME", "").strip()
    root = Path(base) if base and os.path.isabs(base) else Path.home() / ".config"
    return root / "autostart" / FILE_NAME


def _quote(arg: str) -> str:
    if arg and all(c.isalnum() or c in "/._-+=:@" for c in arg):
        return arg
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
    return f'"{escaped}"'


def launch_command() -> list[str]:
    exe = shutil.which("localswitch")
    if exe:
        return [os.path.abspath(exe), "run"]
    argv0 = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    if argv0.endswith("/localswitch") and os.access(argv0, os.X_OK):
        return [argv0, "run"]
    return [sys.executable, "-m", "localswitch", "run"]


def desktop_entry(cmd: list[str]) -> str:
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Name=Local Switch",
        "Comment=Local LLM profile manager",
        "Exec=" + " ".join(_quote(a) for a in cmd),
        "Icon=applications-system",
        "Terminal=false",
        "X-GNOME-Autostart-enabled=true",
        "X-KDE-autostart-after=panel",
        "",
    ])


def enable_autostart() -> Path:
    path = autostart_path()
    atomic_write(path, desktop_entry(launch_command()))
    return path


def disable_autostart() -> Path:
    path = autostart_path()
    if path.exists():
        path.unlink()
    return path


def autostart_status() -> dict:
    path = autostart_path()
    exec_line = ""
    if path.exists():
        for line in path.read_text().splitlines():
            if line.startswith("Exec="):
                exec_line = line[5:]
    return {"enabled": path.exists(), "path": str(path), "exec": exec_line}

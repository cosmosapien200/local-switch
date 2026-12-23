"""Starts Local Switch at login: a systemd user service where systemd runs the user session, otherwise a desktop autostart entry.

An entry that already exists is kept and refreshed, never doubled: two starts would open the web page instead."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from .paths import atomic_write

FILE_NAME = "localswitch.desktop"
UNIT = "localswitch.service"


def _config_home() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return Path(base) if base and os.path.isabs(base) else Path.home() / ".config"


def autostart_path() -> Path:
    return _config_home() / "autostart" / FILE_NAME


def unit_path() -> Path:
    return _config_home() / "systemd" / "user" / UNIT


def _systemctl(*args: str) -> subprocess.CompletedProcess | None:
    """None when there is no systemctl or it does not answer."""
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _quote(arg: str) -> str:
    arg = arg.replace("%", "%%")   # % starts a field code in Exec lines
    if arg and all(c.isalnum() or c in "/._-+=:@%" for c in arg):
        return arg
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
    return f'"{escaped}"'


def exec_line(cmd: list[str]) -> str:
    return " ".join(_quote(a) for a in cmd)


def launch_command() -> list[str]:
    launcher = os.environ.get("LOCALSWITCH_LAUNCHER", "")   # set by the installer's launcher, whose path survives updates
    if os.path.isabs(launcher) and os.access(launcher, os.X_OK):
        return [launcher, "run"]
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
        "Exec=" + exec_line(cmd),
        "Icon=localswitch",
        "Terminal=false",
        "X-GNOME-Autostart-enabled=true",
        "X-KDE-autostart-after=panel",
        "",
    ])


def _unit_quote(arg: str) -> str:
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def service_unit(cmd: list[str], target: str) -> str:
    """target: graphical-session.target, so the tray has a display, or default.target on machines without one."""
    graphical = [f"PartOf={target}", f"After={target}"] if target != "default.target" else []
    return "\n".join([
        "[Unit]",
        "Description=Local Switch, local LLM profile manager",
        *graphical,
        "StartLimitIntervalSec=120",   # give up when it cannot start at all, e.g. because the port is taken
        "StartLimitBurst=5",
        "",
        "[Service]",
        "ExecStart=" + " ".join(_unit_quote(a) for a in cmd),
        "Restart=on-failure",
        "RestartSec=5",
        "KillMode=mixed",        # Local Switch stops the engine itself; systemd only cleans up what is left
        "TimeoutStopSec=60",
        "",
        "[Install]",
        f"WantedBy={target}",
        "",
    ])


def enable_autostart() -> Path:
    path, unit = autostart_path(), unit_path()
    if not path.exists():
        up = _systemctl("is-active", "default.target")
        if up is not None and up.stdout.strip() == "active":
            session = _systemctl("is-active", "graphical-session.target")
            target = "graphical-session.target" if session is not None and session.stdout.strip() == "active" else "default.target"
            _systemctl("disable", UNIT)   # drops a link to another target
            atomic_write(unit, service_unit(launch_command(), target))
            _systemctl("daemon-reload")
            done = _systemctl("enable", UNIT)
            if done is not None and done.returncode == 0:
                return unit
            unit.unlink(missing_ok=True)
    atomic_write(path, desktop_entry(launch_command()))
    return path


def disable_autostart() -> Path:
    """Only stops it from starting at login; a running Local Switch keeps running."""
    path, unit = autostart_path(), unit_path()
    if unit.exists():
        _systemctl("disable", UNIT)
        unit.unlink(missing_ok=True)
        _systemctl("daemon-reload")
        if not path.exists():
            return unit
    path.unlink(missing_ok=True)
    return path


def autostart_status() -> dict:
    path, unit = autostart_path(), unit_path()
    found = next((p for p in (path, unit) if p.exists()), None)
    exec_line_ = ""
    if found is not None:
        for line in found.read_text().splitlines():
            if line.startswith(("Exec=", "ExecStart=")):
                exec_line_ = line.split("=", 1)[1]
    return {"enabled": found is not None, "path": str(found or path), "exec": exec_line_}

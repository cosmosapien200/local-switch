"""The entry in the desktop's application menu, following the freedesktop.org specs (KDE, GNOME, Xfce, ...)."""

from __future__ import annotations

import os
from pathlib import Path

from .autostart import exec_line, launch_command
from .paths import atomic_write

ICON = Path(__file__).parent / "ui" / "icon.svg"


def _data_home() -> Path:
    base = os.environ.get("XDG_DATA_HOME", "").strip()
    return Path(base) if base and os.path.isabs(base) else Path.home() / ".local" / "share"


def entry_path() -> Path:
    return _data_home() / "applications" / "localswitch.desktop"


def icon_path() -> Path:
    return _data_home() / "icons" / "hicolor" / "scalable" / "apps" / "localswitch.svg"


def menu_entry(cmd: list[str]) -> str:
    """cmd: the launcher without its 'run' argument."""
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Name=Local Switch",
        "GenericName=Local LLM manager",
        "Comment=Run and switch local LLM profiles",
        f"Exec={exec_line([*cmd, 'run', '--open'])}",
        "Icon=localswitch",
        "Terminal=false",
        "Categories=Development;",
        "Keywords=LLM;AI;llama;strata;model;",
        "Actions=quit;",
        "",
        "[Desktop Action quit]",
        "Name=Quit Local Switch",
        f"Exec={exec_line([*cmd, 'quit'])}",
        "",
    ])


def enable_menu() -> Path:
    icon = icon_path()
    atomic_write(icon, ICON.read_text())
    atomic_write(entry_path(), menu_entry(launch_command()[:-1]))
    try:
        os.utime(icon.parents[2])   # GTK only trusts an existing icon cache that is newer than the theme folder
    except OSError:
        pass
    return entry_path()


def disable_menu() -> Path:
    for p in (entry_path(), icon_path()):
        p.unlink(missing_ok=True)
    return entry_path()

"""Start at login and the application menu entry."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from localswitch import autostart, desktop


@pytest.fixture
def home(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("LOCALSWITCH_LAUNCHER", raising=False)
    monkeypatch.setattr(autostart, "_systemctl", lambda *a: None)   # never the real user session
    return tmp_path


def fake_systemd(monkeypatch, active: set[str], enable_ok: bool = True) -> list[tuple]:
    calls: list[tuple] = []

    def run(*args):
        calls.append(args)
        if args[0] == "is-active":
            return subprocess.CompletedProcess(args, 0, "active\n" if args[1] in active else "inactive\n", "")
        return subprocess.CompletedProcess(args, 0 if args[0] != "enable" or enable_ok else 1, "", "")
    monkeypatch.setattr(autostart, "_systemctl", run)
    return calls


def test_autostart_with_systemd(home, monkeypatch):
    calls = fake_systemd(monkeypatch, {"default.target", "graphical-session.target"})
    path = autostart.enable_autostart()
    assert path == home / "cfg/systemd/user/localswitch.service" and ("enable", "localswitch.service") in calls
    text = path.read_text()
    assert "WantedBy=graphical-session.target" in text and "After=graphical-session.target" in text
    st = autostart.autostart_status()
    assert st["enabled"] and st["path"] == str(path) and '"run"' in st["exec"]
    assert not autostart.autostart_path().exists()
    autostart.disable_autostart()
    assert not path.exists() and not autostart.autostart_status()["enabled"]


def test_autostart_without_a_desktop(home, monkeypatch):
    fake_systemd(monkeypatch, {"default.target"})
    text = autostart.enable_autostart().read_text()
    assert "WantedBy=default.target" in text and "graphical" not in text


@pytest.mark.parametrize("systemd", ["none", "enable fails"])
def test_autostart_falls_back_to_the_desktop_entry(home, monkeypatch, systemd):
    if systemd != "none":
        fake_systemd(monkeypatch, {"default.target"}, enable_ok=False)
    path = autostart.enable_autostart()
    assert path == home / "cfg/autostart/localswitch.desktop" and not autostart.unit_path().exists()
    assert autostart.autostart_status()["exec"].endswith(" run")
    assert autostart.disable_autostart() == path and not path.exists()


def test_an_existing_desktop_entry_is_kept(home, monkeypatch):
    path = autostart.enable_autostart()
    fake_systemd(monkeypatch, {"default.target", "graphical-session.target"})
    assert autostart.enable_autostart() == path and not autostart.unit_path().exists()   # never both


def test_menu_entry(home, monkeypatch):
    launcher = home / "my bin" / "localswitch"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    monkeypatch.setenv("LOCALSWITCH_LAUNCHER", str(launcher))   # survives updates, unlike the versioned environment
    text = desktop.enable_menu().read_text()
    assert f'Exec="{launcher}" run --open' in text and f'Exec="{launcher}" quit' in text and "Icon=localswitch" in text
    assert desktop.icon_path().read_text().startswith("<svg")
    desktop.disable_menu()
    assert not desktop.entry_path().exists() and not desktop.icon_path().exists()


def test_percent_is_escaped():
    assert autostart.exec_line(["/a%b", "run"]) == "/a%%b run"
    assert 'ExecStart="/a%%b" "run"' in autostart.service_unit(["/a%b", "run"], "default.target")

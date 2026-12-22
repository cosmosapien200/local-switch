"""System tray icon: a coloured dot for the current state, and a menu to switch profiles.

Runs the GTK main loop on the main thread. Every action is handed to the asyncio loop
with call_soon_threadsafe; pystray marshals icon/menu updates onto the GTK thread itself.
"""

from __future__ import annotations

import logging
import os
import signal
import webbrowser
from typing import TYPE_CHECKING, Callable

from .events import Event, ProfilesChanged, SettingsChanged, StateChanged
from .supervisor.supervisor import LocalSwitchError

if TYPE_CHECKING:
    from .app import Core

log = logging.getLogger(__name__)

COLORS = {
    "ready": (46, 160, 67),
    "loading": (230, 140, 20),
    "draining": (230, 140, 20),
    "stopping": (230, 140, 20),
    "crashed": (215, 45, 45),
    "idle": (140, 140, 140),
}
STATE_WORDS = {"ready": "ready", "loading": "loading…", "draining": "finishing requests…", "stopping": "stopping…",
               "crashed": "crashed", "idle": "idle"}


MENU_SLOTS = 3   # profiles per section: tray menus cannot scroll (the desktop draws them), so they are kept short


def menu_sections(profiles: dict[str, str], recent: list[str], favourites: list[str],
                  slots: int = MENU_SLOTS) -> tuple[list[str], list[str]]:
    """(recently used, favourites) profile ids for the menu. A favourite already listed as recent is not repeated."""
    rec = [p for p in recent if p in profiles][:slots]
    fav = [p for p in favourites if p in profiles and p not in rec][:slots]
    return rec, fav


def make_icon(color: tuple[int, int, int], size: int = 64):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = size // 8
    d.ellipse((pad, pad, size - pad, size - pad), fill=color + (255,), outline=(255, 255, 255, 230), width=max(2, size // 16))
    return img


def _status_notifier_present() -> tuple[bool, str]:
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False, "no graphical session"
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "NameHasOwner",
                            GLib.Variant("(s)", ("org.kde.StatusNotifierWatcher",)), GLib.VariantType("(b)"),
                            Gio.DBusCallFlags.NONE, 2000, None)
        if not res.unpack()[0]:
            desk = os.environ.get("XDG_CURRENT_DESKTOP", "")
            hint = " (on GNOME, enable the 'AppIndicator and KStatusNotifierItem Support' extension)" if "GNOME" in desk.upper() else ""
            return False, "the desktop has no tray (StatusNotifier) host" + hint
        return True, ""
    except Exception as e:
        return False, f"cannot check for a tray host: {e}"


class Tray:
    def __init__(self, core: "Core", request_quit: Callable[[], None]):
        self.core = core
        self.request_quit = request_quit
        self.icon = None
        self._images: dict[str, object] = {}
        self._snap = {"state": "idle", "profile_id": None, "profile_name": None, "profiles": {}, "recent": [], "favourites": [], "detail": ""}

    def available(self) -> tuple[bool, str]:
        ok, note = _status_notifier_present()
        if not ok:
            return ok, note
        try:
            os.environ.setdefault("PYSTRAY_BACKEND", "appindicator")
            import pystray  # noqa: F401
        except Exception as e:
            return False, f"pystray could not load a tray backend: {e}"
        return True, ""

    # ---------------------------------------------------------------- state (loop thread)
    def _refresh_snapshot(self) -> None:
        st = self.core.supervisor.status()
        self._snap = {
            "state": st["state"],
            "profile_id": st["profile_id"],
            "profile_name": st["profile_name"],
            "detail": st["detail"],
            "profiles": {p.id: p.name for p in self.core.profiles.values()},
            "recent": list(self.core.recent),
            "favourites": list(self.core.settings.favourites),
        }

    def _on_event(self, ev: Event) -> None:
        if not isinstance(ev, (StateChanged, ProfilesChanged, SettingsChanged)):
            return
        self._refresh_snapshot()
        self._apply()

    def _apply(self) -> None:
        icon = self.icon
        if icon is None:
            return
        s = self._snap
        try:
            icon.icon = self._image(s["state"])
            icon.title = self._title()
            icon.update_menu()
        except Exception:
            log.exception("tray update failed")

    def _image(self, state: str):
        if state not in self._images:
            self._images[state] = make_icon(COLORS.get(state, COLORS["idle"]))
        return self._images[state]

    def _title(self) -> str:
        s = self._snap
        if s["state"] == "idle":
            return "Local Switch: idle"
        return f"Local Switch: {s['profile_name'] or s['profile_id']} {STATE_WORDS.get(s['state'], s['state'])}"

    # ---------------------------------------------------------------- actions (GTK thread)
    def _call(self, fn: Callable, *args) -> None:
        loop = self.core.loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(fn, *args)

    def _swap(self, pid: str) -> None:
        def run() -> None:
            try:
                self.core.supervisor.swap_to(pid)
            except LocalSwitchError as e:
                self.core.warn(e.message)
        self._call(run)

    def _stop_engine(self) -> None:
        self._call(self.core.supervisor.stop)

    def _open(self) -> None:
        try:
            webbrowser.open(self.core.ui_url)
        except Exception:
            log.exception("could not open browser")

    def _quit(self) -> None:
        self.request_quit()

    def _menu(self):
        import pystray
        from pystray import Menu, MenuItem

        def items():
            s = self._snap
            head = self._title().removeprefix("Local Switch: ")
            yield MenuItem(f"Local Switch — {head}", None, enabled=False)
            yield Menu.SEPARATOR
            recent, favourites = menu_sections(s["profiles"], s["recent"], s["favourites"])
            for title, ids in (("Recently used", recent), ("Favourites", favourites)):
                if not ids:
                    continue
                yield MenuItem(title, None, enabled=False)
                for pid in ids:
                    star = "★ " if pid in s["favourites"] and ids is recent else ""
                    yield MenuItem(
                        star + s["profiles"][pid],
                        (lambda p: (lambda icon, item: self._swap(p)))(pid),
                        checked=(lambda p: (lambda item: self._snap["profile_id"] == p and self._snap["state"] != "idle"))(pid),
                        radio=True,
                    )
                yield Menu.SEPARATOR
            if not recent and not favourites:
                yield MenuItem("Pick or star a profile in the window" if s["profiles"] else "No profiles yet: add one in the window",
                               None, enabled=False)
                yield Menu.SEPARATOR
            yield MenuItem("Stop model", lambda icon, item: self._stop_engine(), enabled=lambda item: self._snap["state"] != "idle")
            yield MenuItem("Open window", lambda icon, item: self._open(), default=True)
            yield MenuItem("Quit Local Switch", lambda icon, item: self._quit())

        return pystray.Menu(items)

    def run(self) -> None:
        import pystray

        # Snapshot from the loop thread before showing anything.
        self._refresh_snapshot()
        self.icon = pystray.Icon("localswitch", self._image(self._snap["state"]), self._title(), menu=self._menu())
        loop = self.core.loop
        if loop is not None:
            loop.call_soon_threadsafe(self.core.bus.on, self._on_event)
            loop.call_soon_threadsafe(lambda: (self._refresh_snapshot(), self._apply()))

        def setup(icon) -> None:
            icon.visible = True
            try:
                from gi.repository import GLib

                def on_signal(*_):
                    self.request_quit()
                    return True

                for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                    GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, on_signal)
            except Exception:
                log.exception("could not install signal handlers")

        self.icon.run(setup=setup)

    def stop(self) -> None:
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                log.exception("tray stop failed")

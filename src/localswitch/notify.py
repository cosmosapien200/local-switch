"""Desktop notifications for loads, stops, crashes and warnings."""

from __future__ import annotations

import asyncio
import logging
import shutil
import webbrowser
from typing import Callable

from .events import EngineStopped, Event, EventBus, LoadFinished, SwapStarted, Warning_

log = logging.getLogger(__name__)

_CAUSE = {"request": "requested by a client", "manual": "switched from Local Switch", "startup": "startup profile",
          "restart": "automatic restart after a crash"}
_STOP_REASON = {"swap": "swapped out for another profile", "stop": "stopped from Local Switch", "quit": "Local Switch quit",
                "load_failed": "failed to load"}


class Notifier:
    def __init__(self, bus: EventBus, settings: Callable[[], object], names: Callable[[str], str], ui_url: str,
                 enabled: bool = True):
        self._settings = settings
        self._names = names
        self._ui_url = ui_url
        self._enabled = enabled
        self._dn = None
        self._loading_id: str | None = None
        self._tasks: set[asyncio.Task] = set()
        self._fallback = shutil.which("notify-send")
        if enabled:
            try:
                from desktop_notifier import DesktopNotifier
                self._dn = DesktopNotifier(app_name="Local Switch")
            except Exception as e:  # pragma: no cover - depends on the desktop
                log.info("desktop-notifier unavailable (%s); using notify-send", e)
        bus.on(self._on_event)

    def _toggle(self, name: str) -> bool:
        n = getattr(self._settings(), "notifications", None)
        return bool(getattr(n, name, True))

    def _on_event(self, ev: Event) -> None:
        if not self._enabled:
            return
        msg = self._render(ev)
        if msg is None:
            return
        kind, title, body, critical = msg
        task = asyncio.get_running_loop().create_task(self._send(kind, title, body, critical))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _render(self, ev: Event) -> tuple[str, str, str, bool] | None:
        if isinstance(ev, SwapStarted) and self._toggle("loading"):
            return "loading", f"Loading {self._names(ev.to_id)}", _CAUSE.get(ev.cause, ev.cause), False
        if isinstance(ev, LoadFinished):
            if ev.ok and self._toggle("ready"):
                return "ready", f"{self._names(ev.profile_id)} ready", f"Loaded in {ev.load_s:.1f} s", False
            if not ev.ok and self._toggle("crashed"):
                tail = " Retrying once…" if ev.will_retry else ""
                return "failed", f"{self._names(ev.profile_id)} failed to load", f"{ev.error}.{tail}", True
        if isinstance(ev, EngineStopped):
            if ev.reason == "crash" and self._toggle("crashed"):
                last = ev.tail[-1] if ev.tail else ""
                action = "Restarting it once…" if ev.will_restart else "Open Local Switch to see the logs."
                body = f"{ev.detail or 'exited unexpectedly'}. {action}"
                if last:
                    body += f"\nLast log line: {last[:160]}"
                return "crashed", f"{self._names(ev.profile_id)} crashed", body, True
            if ev.reason in ("swap", "stop", "quit") and self._toggle("terminated"):
                return "stopped", f"{self._names(ev.profile_id)} stopped", _STOP_REASON.get(ev.reason, ev.reason), False
        if isinstance(ev, Warning_) and self._toggle("warnings"):
            return "warning", "Local Switch", ev.message, False
        return None

    async def _send(self, kind: str, title: str, body: str, critical: bool) -> None:
        if self._dn is not None:
            try:
                from desktop_notifier import Button, Urgency
                if kind in ("ready", "failed") and self._loading_id:
                    old, self._loading_id = self._loading_id, None
                    try:
                        await asyncio.wait_for(self._dn.clear(old), 2)
                    except Exception:
                        pass
                buttons = [Button(title="Open Local Switch", on_pressed=self._open_ui)] if critical else []
                ident = await asyncio.wait_for(self._dn.send(
                    title=title, message=body,
                    urgency=Urgency.Critical if critical else Urgency.Normal,
                    buttons=buttons, on_clicked=self._open_ui), 5)
                if kind == "loading":
                    self._loading_id = ident
                return
            except Exception as e:
                log.info("desktop notification failed (%s); falling back to notify-send", e)
        if self._fallback:
            try:
                proc = await asyncio.create_subprocess_exec(
                    self._fallback, "-a", "Local Switch", "-u", "critical" if critical else "normal", title, body,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                await asyncio.wait_for(proc.wait(), 5)
            except Exception as e:
                log.info("notify-send failed: %s", e)

    def _open_ui(self) -> None:
        try:
            webbrowser.open(self._ui_url)
        except Exception:
            pass

    async def drain(self, timeout: float = 2.0) -> None:
        if self._tasks:
            await asyncio.wait(list(self._tasks), timeout=timeout)

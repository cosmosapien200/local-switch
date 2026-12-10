"""In-process event bus. Publishing never blocks; slow subscribers lose their oldest events."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Event:
    ts: float = field(default_factory=time.time, kw_only=True)

    @property
    def type(self) -> str:
        return type(self).__name__

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["type"] = self.type
        return d


@dataclass(frozen=True)
class StateChanged(Event):
    state: str
    profile_id: str | None
    reason: str = ""
    detail: str = ""


@dataclass(frozen=True)
class ShuttingDown(Event):
    """Local Switch is quitting (tray Quit, Ctrl+C, SIGTERM): open UI tabs close themselves."""


@dataclass(frozen=True)
class SwapStarted(Event):
    from_id: str | None
    to_id: str
    cause: str  # request | manual | startup | restart


@dataclass(frozen=True)
class LoadFinished(Event):
    profile_id: str
    ok: bool
    load_s: float
    error: str = ""
    will_retry: bool = False
    cause: str = ""


@dataclass(frozen=True)
class EngineStopped(Event):
    profile_id: str
    reason: str  # swap | stop | quit | crash | load_failed
    returncode: int | None = None
    detail: str = ""
    tail: tuple[str, ...] = ()
    will_restart: bool = False


@dataclass(frozen=True)
class Warning_(Event):
    message: str
    profile_id: str | None = None

    @property
    def type(self) -> str:  # type: ignore[override]
        return "Warning"


@dataclass(frozen=True)
class RequestFinished(Event):
    profile_id: str
    session_id: int | None
    endpoint: str
    status: int
    tokens_in: int | None = None
    tokens_out: int | None = None
    tokens_estimated: bool = False
    prefill_tps: float | None = None
    gen_tps: float | None = None
    ttft_ms: float | None = None
    duration_ms: float | None = None
    error: str = ""


@dataclass(frozen=True)
class ResourceSample(Event):
    session_id: int | None
    profile_id: str | None
    cpu_pct: float | None
    rss_bytes: int | None
    gpu_util_pct: float | None
    vram_bytes: int | None
    gpu_mem_used_bytes: int | None = None
    gpu_mem_total_bytes: int | None = None


@dataclass(frozen=True)
class LogLine(Event):
    session_id: int | None
    profile_id: str | None
    stream: str  # O | E
    level: str
    line: str


@dataclass(frozen=True)
class ProfilesChanged(Event):
    ids: tuple[str, ...]
    errors: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class SettingsChanged(Event):
    pass


class Subscription:
    def __init__(self, bus: "EventBus", maxsize: int, types: frozenset[str] | None):
        self._bus = bus
        self.queue: asyncio.Queue[Event] = asyncio.Queue(maxsize)
        self.types = types
        self.dropped = 0

    def offer(self, ev: Event) -> None:
        if self.types is not None and ev.type not in self.types:
            return
        while True:
            try:
                self.queue.put_nowait(ev)
                return
            except asyncio.QueueFull:
                try:
                    self.queue.get_nowait()
                    self.dropped += 1
                except asyncio.QueueEmpty:  # pragma: no cover
                    pass

    async def get(self) -> Event:
        return await self.queue.get()

    def close(self) -> None:
        self._bus._subs.discard(self)

    def __enter__(self) -> "Subscription":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class EventBus:
    """Must be used from the event loop thread; use publish_threadsafe elsewhere."""

    def __init__(self) -> None:
        self._subs: set[Subscription] = set()
        self._callbacks: list[Callable[[Event], None]] = []
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self, types: set[str] | None = None, maxsize: int = 2000) -> Subscription:
        sub = Subscription(self, maxsize, frozenset(types) if types else None)
        self._subs.add(sub)
        return sub

    def on(self, callback: Callable[[Event], None]) -> None:
        """Synchronous callback, run in the loop thread for every event. Must be quick."""
        self._callbacks.append(callback)

    def publish(self, ev: Event) -> None:
        for sub in list(self._subs):
            sub.offer(ev)
        for cb in list(self._callbacks):
            try:
                cb(ev)
            except Exception:  # a broken listener must never break the publisher
                log.exception("event callback failed for %s", ev.type)

    def publish_threadsafe(self, ev: Event) -> None:
        if self._loop is None:
            return
        self._loop.call_soon_threadsafe(self.publish, ev)

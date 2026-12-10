"""In-memory view of the last 5 minutes, for the Live page."""

from __future__ import annotations

import collections
import time

from ..events import Event, RequestFinished, ResourceSample, StateChanged

WINDOW_S = 300.0


class LiveBuffers:
    def __init__(self, window_s: float = WINDOW_S):
        self.window_s = window_s
        self.samples: collections.deque[ResourceSample] = collections.deque()
        self.requests: collections.deque[RequestFinished] = collections.deque()
        self.session_id: int | None = None
        self.profile_id: str | None = None
        self.counters = {"requests": 0, "tokens_in": 0, "tokens_out": 0, "errors": 0}
        self._last_sample: ResourceSample | None = None

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_s
        while self.samples and self.samples[0].ts < cutoff:
            self.samples.popleft()
        while self.requests and self.requests[0].ts < cutoff:
            self.requests.popleft()

    def _reset_session(self, session_id: int | None, profile_id: str | None) -> None:
        self.session_id = session_id
        self.profile_id = profile_id
        self.counters = {"requests": 0, "tokens_in": 0, "tokens_out": 0, "errors": 0}

    def on_event(self, ev: Event) -> None:
        if isinstance(ev, ResourceSample):
            if ev.session_id is not None:
                self.samples.append(ev)
                self._last_sample = ev
            self._prune(ev.ts)
        elif isinstance(ev, RequestFinished):
            if ev.session_id != self.session_id:
                self._reset_session(ev.session_id, ev.profile_id)
            self.requests.append(ev)
            self.counters["requests"] += 1
            self.counters["tokens_in"] += ev.tokens_in or 0
            self.counters["tokens_out"] += ev.tokens_out or 0
            if ev.status >= 400 or ev.status == 0:
                self.counters["errors"] += 1
            self._prune(ev.ts)
        elif isinstance(ev, StateChanged):
            if ev.state in ("loading", "idle"):
                self._last_sample = None

    def on_ready(self, session_id: int | None, profile_id: str | None) -> None:
        if session_id != self.session_id:
            self._reset_session(session_id, profile_id)

    def last_vram(self) -> int | None:
        s = self._last_sample
        if s is None or time.time() - s.ts > 10:
            return None
        return s.vram_bytes

    def snapshot(self) -> dict:
        self._prune(time.time())
        return {
            "window_s": self.window_s,
            "session_id": self.session_id,
            "profile_id": self.profile_id,
            "counters": dict(self.counters),
            "samples": [
                {"ts": s.ts, "cpu_pct": s.cpu_pct, "rss_bytes": s.rss_bytes, "gpu_util_pct": s.gpu_util_pct,
                 "vram_bytes": s.vram_bytes, "gpu_mem_used_bytes": s.gpu_mem_used_bytes, "gpu_mem_total_bytes": s.gpu_mem_total_bytes}
                for s in self.samples
            ],
            "requests": [r.to_dict() for r in self.requests],
        }

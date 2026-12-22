"""Strata's own per-request records, copied into the structured log.

Strata's server prints text only, but its /metrics page returns JSON: the engine's facts and the last requests with
token counts, prefix-cache reuse, draft acceptance and expert-cache hit rate. It holds no prompt or answer text.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

import httpx

from ..profiles import Profile
from ..store.logs import SessionLog

log = logging.getLogger(__name__)

SEEN_MAX = 2000   # Strata keeps at most a few hundred requests


class StrataTelemetry:
    def __init__(self, client: httpx.AsyncClient, profile: Profile, slog: SessionLog, interval: float = 5.0):
        self.url = profile.endpoint.rstrip("/").removesuffix("/v1") + "/metrics"
        self.client = client
        self.log = slog
        self.interval = interval
        self._seen: dict[str, None] = {}
        self._engine_logged = False
        self._supported = True
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="strata-telemetry")

    def cancel(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def finish(self) -> None:
        """A last read before the engine is stopped."""
        self.cancel()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.poll(), 2.0)

    async def _run(self) -> None:
        while self._supported:
            try:
                await self.poll()
            except httpx.HTTPError:
                pass   # busy or going away; the liveness check reports that
            except Exception:
                log.exception("reading Strata telemetry failed")
            await asyncio.sleep(self.interval)

    async def _get(self, query: str = "") -> dict | None:
        r = await self.client.get(self.url + query, headers={"accept": "application/json"}, timeout=3.0)
        try:
            data = r.json() if r.status_code == 200 else None
        except ValueError:
            data = None
        return data if isinstance(data, dict) else None

    async def poll(self) -> None:
        if not self._supported:
            return
        data = await self._get()
        if data is None:
            self._supported = False
            self.log.note("localswitch: this Strata has no JSON telemetry at /metrics; only its log lines are structured")
            return
        rows = self._new(data)
        listed = data.get("requests") or []
        if rows and len(rows) == len(listed) and (data.get("requests_kept") or 0) > len(listed):
            # more finished since the last read than the short list holds
            rows = self._new(await self._get("?requests=all") or data)
        if not self._engine_logged and isinstance(data.get("engine"), dict):
            self._engine_logged = True
            self.log.record("engine", {**data["engine"], "hardware": data.get("hardware_static")}, source="strata")
        for r in rows:
            self._seen[r["id"]] = None
            self.log.record("engine_request", r, source="strata", ts=r.get("time"))
        while len(self._seen) > SEEN_MAX:
            del self._seen[next(iter(self._seen))]

    def _new(self, data: dict) -> list[dict]:
        rows = [r for r in data.get("requests") or [] if isinstance(r, dict) and r.get("id") and r["id"] not in self._seen]
        return sorted(rows, key=lambda r: r.get("time") or 0)

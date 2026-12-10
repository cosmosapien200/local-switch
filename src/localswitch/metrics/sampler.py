"""Resource sampler: every 2 s, CPU/RAM of the engine's process tree and its GPU use."""

from __future__ import annotations

import asyncio
import logging
import time

import psutil

from ..events import EventBus, ResourceSample
from ..supervisor.gpu import Gpu
from ..supervisor.process import EngineProcess
from ..supervisor.supervisor import Supervisor

log = logging.getLogger(__name__)


class Sampler:
    def __init__(self, supervisor: Supervisor, gpu: Gpu | None, bus: EventBus, interval: float = 2.0):
        self.sup = supervisor
        self.gpu = gpu
        self.bus = bus
        self.interval = interval
        self._procs: dict[tuple[int, float], psutil.Process] = {}
        self._engine_pid: int | None = None
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="sampler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            eng = self.sup.engine
            if eng is None or eng.returncode is not None:
                self._procs.clear()
                self._engine_pid = None
                continue
            session_id, profile = self.sup.session_id, self.sup.current
            try:
                sample = await asyncio.to_thread(self._sample, eng)
            except Exception:
                log.exception("resource sample failed")
                continue
            if self.sup.engine is not eng:
                continue  # engine changed while sampling
            cpu, rss, util, vram, used, total = sample
            self.bus.publish(ResourceSample(
                session_id=session_id, profile_id=profile.id if profile else None,
                cpu_pct=cpu, rss_bytes=rss, gpu_util_pct=util, vram_bytes=vram,
                gpu_mem_used_bytes=used, gpu_mem_total_bytes=total, ts=time.time()))

    def _sample(self, eng: EngineProcess):
        if self._engine_pid != eng.pid:
            self._procs.clear()
            self._engine_pid = eng.pid
        live = eng.live_processes()
        cpu = 0.0
        rss = 0
        seen = set()
        for p in live:
            try:
                key = (p.pid, p.create_time())
                proc = self._procs.get(key)
                if proc is None:
                    proc = psutil.Process(p.pid)
                    proc.cpu_percent(None)  # first call primes the counter
                    self._procs[key] = proc
                    seen.add(key)
                    rss += proc.memory_info().rss
                    continue
                seen.add(key)
                cpu += proc.cpu_percent(None)
                rss += proc.memory_info().rss
            except psutil.Error:
                continue
        for key in list(self._procs):
            if key not in seen:
                del self._procs[key]
        util = vram = used = total = None
        if self.gpu is not None and self.gpu.available:
            snap = self.gpu.snapshot()
            if snap is not None:
                util, used, total = snap.util_pct, snap.mem_used, snap.mem_total
            vram = self.gpu.process_memory({p.pid for p in live})
        return cpu, rss, util, vram, used, total

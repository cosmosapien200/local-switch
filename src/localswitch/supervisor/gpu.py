"""NVIDIA GPU readings through NVML. Every call degrades to 'unavailable' instead of failing."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

try:  # nvidia-ml-py
    import pynvml  # type: ignore
except Exception:  # pragma: no cover
    pynvml = None


@dataclass(frozen=True)
class GpuSnapshot:
    util_pct: float
    mem_used: int
    mem_total: int


class Gpu:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._handles: list = []
        self._seen_on_gpu: set[int] = set()  # pids observed holding GPU memory (sampler / waits)
        self.available = False
        self.error = ""
        if pynvml is None:
            self.error = "nvidia-ml-py is not installed"
            return
        try:
            pynvml.nvmlInit()
            count = pynvml.nvmlDeviceGetCount()
            self._handles = [pynvml.nvmlDeviceGetHandleByIndex(i) for i in range(count)]
            self.available = count > 0
            if not self.available:
                self.error = "no NVIDIA GPU found"
        except Exception as e:
            self.error = f"NVML unavailable: {e}"
            log.info(self.error)

    def snapshot(self) -> GpuSnapshot | None:
        if not self.available:
            return None
        util = 0.0
        used = total = 0
        with self._lock:
            try:
                for h in self._handles:
                    mem = pynvml.nvmlDeviceGetMemoryInfo(h)
                    used += int(mem.used)
                    total += int(mem.total)
                    try:
                        util = max(util, float(pynvml.nvmlDeviceGetUtilizationRates(h).gpu))
                    except Exception:
                        pass
            except Exception as e:
                log.debug("NVML snapshot failed: %s", e)
                return None
        return GpuSnapshot(util, used, total)

    def _proc_lists(self, h) -> list:
        procs = []
        for fn_name in ("nvmlDeviceGetComputeRunningProcesses", "nvmlDeviceGetGraphicsRunningProcesses"):
            fn = getattr(pynvml, fn_name, None)
            if fn is None:
                continue
            try:
                procs.extend(fn(h))
            except Exception:
                pass
        return procs

    def process_memory(self, pids: set[int]) -> int | None:
        """VRAM used by the given pids (summed across GPUs), or None if unknown."""
        if not self.available:
            return None
        total = 0
        seen: set[tuple[int, int]] = set()
        with self._lock:
            for idx, h in enumerate(self._handles):
                for p in self._proc_lists(h):
                    if p.pid in pids and (idx, p.pid) not in seen:
                        seen.add((idx, p.pid))
                        self._seen_on_gpu.add(p.pid)
                        mem = getattr(p, "usedGpuMemory", None)
                        if isinstance(mem, int) and mem > 0:
                            total += mem
        return total

    def pids_on_gpu(self) -> set[int]:
        if not self.available:
            return set()
        out: set[int] = set()
        with self._lock:
            for h in self._handles:
                out.update(p.pid for p in self._proc_lists(h))
            self._seen_on_gpu.update(out)
            if len(self._seen_on_gpu) > 4096:
                self._seen_on_gpu = set(out)
        return out

    def _recently_seen(self, pids: set[int]) -> bool:
        with self._lock:
            return bool(pids & self._seen_on_gpu)

    async def wait_released(self, pids: set[int], baseline_used: int | None, timeout: float) -> tuple[bool, str]:
        """Wait until none of `pids` holds GPU memory, then briefly for usage to fall back to the baseline."""
        if not self.available or timeout <= 0:
            return True, ""
        deadline = time.monotonic() + timeout
        if not pids & await asyncio.to_thread(self.pids_on_gpu):
            # Nothing of the engine is on the GPU (anymore). If it never was, there is nothing to wait for;
            # if it just let go, the driver may still be reclaiming, so allow a short settle below.
            if not self._recently_seen(pids):
                return True, ""
        while True:
            holders = pids & await asyncio.to_thread(self.pids_on_gpu)
            if not holders:
                break
            if time.monotonic() >= deadline:
                return False, f"processes {sorted(holders)} still hold GPU memory after {timeout:.0f}s"
            await asyncio.sleep(0.25)
        if baseline_used is not None:
            settle = min(deadline, time.monotonic() + 3.0)
            margin = 256 * 1024 * 1024
            while time.monotonic() < settle:
                snap = await asyncio.to_thread(self.snapshot)
                if snap is None or snap.mem_used <= baseline_used + margin:
                    break
                await asyncio.sleep(0.2)
        return True, ""

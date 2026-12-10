"""Swap soak test (the M0 gate). Run with:  pytest -m soak -s   (SOAK_SWAPS=1000 by default)."""

from __future__ import annotations

import asyncio
import gc
import os
import random
import time

import httpx
import psutil
import pytest

from helpers import FAKE, running, write_profile, write_settings

SWAPS = int(os.environ.get("SOAK_SWAPS", "1000"))


def fake_engines(ports: set[int]) -> list[psutil.Process]:
    out = []
    for p in psutil.process_iter(["cmdline"]):
        try:
            cmd = p.info["cmdline"] or []
            if str(FAKE) in cmd and "--port" in cmd and int(cmd[cmd.index("--port") + 1]) in ports:
                if p.status() != psutil.STATUS_ZOMBIE:
                    out.append(p)
        except (psutil.Error, ValueError, IndexError):
            pass
    return out


@pytest.mark.soak
async def test_swap_soak(paths):
    write_settings(paths, drain_grace_s=1.0, term_timeout_s=1.0, queue_timeout_s=60)
    ports = set()
    for pid in ("p1", "p2", "p3"):
        ports.add(write_profile(paths, pid, "--load-delay", "0.05", "--tokens", "6", "--tps", "60", "--spawn-grandchild"))
    me = psutil.Process()
    t_test = time.time() - 1
    violations: list[str] = []
    outcomes: dict[str, int] = {}
    max_latency = 0.0
    stop = asyncio.Event()

    async with running(paths, liveness_interval=1.0, sample_interval=0.5) as h:
        fds_start = me.num_fds()

        async def watchdog():
            # at most one engine (leader) alive at any moment
            while not stop.is_set():
                engines = await asyncio.to_thread(fake_engines, ports)
                if len(engines) > 1:
                    violations.append(f"{len(engines)} engines alive at once: {[e.pid for e in engines]}")
                await asyncio.sleep(0.05)

        async def client(n: int):
            nonlocal max_latency
            rng = random.Random(n)
            async with httpx.AsyncClient(base_url=h.core.settings.base_url, timeout=httpx.Timeout(90), trust_env=False) as c:
                while not stop.is_set():
                    model = rng.choice(["p1", "p2", "p3"])
                    stream = rng.random() < 0.6
                    disconnect = stream and rng.random() < 0.15
                    tokens = rng.choice([1, 3, 6, 30])
                    body = {"model": model, "stream": stream, "max_tokens": tokens, "messages": [{"role": "user", "content": "x"}]}
                    t0 = time.monotonic()
                    try:
                        if disconnect:
                            async with c.stream("POST", "/v1/chat/completions", json=body) as r:
                                async for _ in r.aiter_bytes():
                                    break
                            key = "disconnected"
                        else:
                            r = await c.post("/v1/chat/completions", json=body)
                            if r.status_code == 200 and stream:
                                key = "stream-error-chunk" if '"error"' in r.text else "ok"
                                if not r.text.rstrip().endswith("[DONE]"):
                                    violations.append(f"stream without [DONE]: {r.text[-200:]}")
                            else:
                                key = "ok" if r.status_code == 200 else f"http-{r.status_code}"
                    except httpx.HTTPError as e:
                        key = f"transport-{e.__class__.__name__}"
                        violations.append(f"transport error {e!r}")
                    lat = time.monotonic() - t0
                    max_latency = max(max_latency, lat)
                    if lat > 60:
                        violations.append(f"request took {lat:.1f}s")
                    outcomes[key] = outcomes.get(key, 0) + 1
                    if key.startswith("http-") and key != "http-200":
                        violations.append(f"unexpected status {key}")
                    await asyncio.sleep(rng.random() * 0.05)

        wd = asyncio.create_task(watchdog())
        clients = [asyncio.create_task(client(i)) for i in range(4)]
        t_start = time.monotonic()
        last_report = 0
        while True:
            swaps = len([e for e in h.events if e.type == "LoadFinished" and e.ok])
            if swaps >= SWAPS or violations:
                break
            if swaps - last_report >= 100:
                last_report = swaps
                print(f"  {swaps} swaps, {time.monotonic() - t_start:.0f}s, outcomes={outcomes}", flush=True)
            await asyncio.sleep(0.25)
        stop.set()
        await asyncio.gather(*clients, return_exceptions=True)
        wd.cancel()
        await asyncio.sleep(1.5)
        st = h.sup.status()
        assert st["inflight"] == 0, st
        assert st["waiting"] == {}, st
        gc.collect()
        fds_end = me.num_fds()
        print(f"\nswaps={swaps} in {time.monotonic() - t_start:.0f}s  outcomes={outcomes}  max_latency={max_latency:.1f}s  "
              f"fds {fds_start}->{fds_end}  tasks={len(asyncio.all_tasks())}")
        assert fds_end - fds_start < 40, "file descriptor leak"
    assert not violations, violations[:10]
    await asyncio.sleep(0.5)
    assert fake_engines(ports) == [], "engines survived shutdown"
    leftovers = []
    for p in psutil.process_iter(["cmdline", "create_time"]):
        try:
            if "time.sleep(3600)" in " ".join(p.info["cmdline"] or []) and p.info["create_time"] >= t_test \
                    and p.status() != psutil.STATUS_ZOMBIE:
                leftovers.append(p)
        except psutil.Error:
            pass
    assert not leftovers, f"grandchildren survived: {[p.pid for p in leftovers]}"

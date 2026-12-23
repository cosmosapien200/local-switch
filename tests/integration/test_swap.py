"""Swap, drain, stop and crash behaviour against real subprocesses (the fake engine)."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import time

import psutil
import pytest

from helpers import free_port, running, write_profile, write_settings


def pid_alive(pid: int) -> bool:
    try:
        p = psutil.Process(pid)
        return p.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


async def wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        await asyncio.sleep(0.05)
    return False


def sse_text(r) -> str:
    return r.text


async def test_model_rewrite_and_listing(paths):
    write_settings(paths)
    write_profile(paths, "alpha", "--model-name", "upstream-a")
    write_profile(paths, "beta", "--model-name", "upstream-b", provider="strata")
    async with running(paths) as h:
        ids = [m["id"] for m in (await h.client.get("/v1/models")).json()["data"]]
        assert ids == ["alpha", "beta"]
        r = await h.chat("beta")
        assert r.status_code == 200
        assert r.json()["model"] == "upstream-b"  # the engine received its own model name
        r = await h.chat("alpha")
        assert r.json()["model"] == "upstream-a"
        assert h.sup.current.id == "alpha"


async def test_unknown_model_is_404_in_openai_format(paths):
    write_settings(paths)
    write_profile(paths, "alpha")
    async with running(paths) as h:
        r = await h.chat("nope")
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "model_not_found"
        r = await h.client.post("/v1/chat/completions", content=b"not json")
        assert r.status_code == 400
        r = await h.client.post("/v1/embeddings", json={"model": "alpha"})
        assert r.status_code == 404
        assert h.sup.state.value == "idle"  # nothing was loaded


async def test_swap_waits_for_inflight_stream(paths):
    write_settings(paths, drain_grace_s=10)
    write_profile(paths, "alpha", "--tokens", "40", "--tps", "20")  # ~2 s stream
    write_profile(paths, "beta")
    async with running(paths) as h:
        await h.chat("alpha")  # load alpha
        a_pid = h.sup.engine.pid

        async def stream_a():
            return await h.chat("alpha", stream=True)

        ta = asyncio.create_task(stream_a())
        await asyncio.sleep(0.4)
        assert h.sup.status()["inflight"] == 1
        t0 = time.monotonic()
        rb = await h.chat("beta")
        ra = await ta
        assert ra.status_code == 200
        text = ra.text
        assert "tok39" in text and "error" not in text and text.rstrip().endswith("[DONE]")
        assert rb.status_code == 200
        assert time.monotonic() - t0 >= 1.0  # beta waited for alpha's stream
        assert not pid_alive(a_pid)
        stops = h.types("EngineStopped")
        assert stops[-1].reason == "swap" and stops[-1].profile_id == "alpha"


async def test_drain_grace_expires_and_stream_gets_error(paths):
    write_settings(paths, drain_grace_s=0.5)
    write_profile(paths, "alpha", "--tokens", "200", "--tps", "20")  # 10 s stream
    write_profile(paths, "beta")
    async with running(paths) as h:
        await h.chat("alpha")
        ta = asyncio.create_task(h.chat("alpha", stream=True))
        await asyncio.sleep(0.4)
        t0 = time.monotonic()
        rb = await h.chat("beta")
        ra = await ta
        assert rb.status_code == 200
        assert time.monotonic() - t0 < 6
        assert ra.status_code == 200
        assert '"error"' in ra.text and ra.text.rstrip().endswith("[DONE]")


async def test_sigterm_ignored_escalates_to_sigkill(paths):
    write_settings(paths, term_timeout_s=1)
    write_profile(paths, "alpha", "--ignore-sigterm")
    write_profile(paths, "beta")
    async with running(paths) as h:
        await h.chat("alpha")
        a_pid = h.sup.engine.pid
        t0 = time.monotonic()
        r = await h.chat("beta")
        assert r.status_code == 200
        assert time.monotonic() - t0 < 6
        assert not pid_alive(a_pid)
        stop = [e for e in h.types("EngineStopped") if e.profile_id == "alpha"][-1]
        assert stop.detail == "killed after timeout"


async def test_children_and_daemonized_children_are_stopped(paths, tmp_path):
    write_settings(paths)
    pidfile = tmp_path / "pids.json"
    write_profile(paths, "alpha", "--spawn-grandchild", "--daemonize-child", "--pidfile", str(pidfile))
    async with running(paths) as h:
        await h.chat("alpha")
        info = json.loads(pidfile.read_text())
        assert len(info["children"]) == 2
        for c in info["children"]:
            assert pid_alive(c)
        h.sup.stop()
        await h.wait_state("idle")
        for c in info["children"] + [info["pid"]]:
            assert await wait_gone(c), f"pid {c} survived"


async def test_port_taken_by_other_program_fails_clearly(paths):
    write_settings(paths)
    port = write_profile(paths, "alpha")
    blocker = socket.socket()
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    blocker.bind(("127.0.0.1", port))
    blocker.listen(1)
    try:
        async with running(paths) as h:
            r = await h.chat("alpha")
            assert r.status_code == 503
            assert "port" in r.json()["error"]["message"]
            assert h.sup.state.value == "crashed"
    finally:
        blocker.close()


async def test_crash_mid_stream_then_one_automatic_restart(paths):
    write_settings(paths)
    write_profile(paths, "alpha", "--crash-mid-stream", "1", "--tokens", "20", "--tps", "50")
    async with running(paths) as h:
        r = await h.chat("alpha", stream=True)
        assert r.status_code == 200
        assert '"error"' in r.text and r.text.rstrip().endswith("[DONE]")
        for _ in range(100):   # the state stays "ready" until the exit is noticed, which takes longer on Python 3.11
            if h.types("EngineStopped"):
                break
            await asyncio.sleep(0.02)
        await h.wait_state("ready", "alpha", timeout=20)
        crashes = [e for e in h.types("EngineStopped") if e.reason == "crash"]
        assert len(crashes) == 1 and crashes[0].will_restart
        assert crashes[0].tail  # last log lines are reported
        # the restarted engine serves (its counter restarted, so request 1 would crash again: use non-stream)
        r = await h.chat("alpha")
        assert r.status_code == 200


async def test_second_crash_stays_red_until_user_acts(paths):
    write_settings(paths)
    write_profile(paths, "alpha", "--crash-after-requests", "1")
    async with running(paths) as h:
        assert (await h.chat("alpha")).status_code == 200
        await h.wait_state("ready", "alpha")  # auto-restarted after crash 1
        while not [e for e in h.types("LoadFinished") if e.cause == "restart" and e.ok]:
            await asyncio.sleep(0.05)
        assert (await h.chat("alpha")).status_code == 200  # crashes again afterwards
        await h.wait_state("crashed", "alpha")
        await asyncio.sleep(1.0)
        assert h.sup.state.value == "crashed"  # no second automatic restart
        crashes = [e for e in h.types("EngineStopped") if e.reason == "crash"]
        assert [c.will_restart for c in crashes] == [True, False]
        # a new request counts as the user acting: it loads again
        assert (await h.chat("alpha")).status_code == 200


async def test_no_auto_restart_when_disabled(paths):
    write_settings(paths, auto_restart_on_crash=False)
    write_profile(paths, "alpha", "--crash-after-requests", "1")
    async with running(paths) as h:
        assert (await h.chat("alpha")).status_code == 200
        await h.wait_state("crashed", "alpha")
        await asyncio.sleep(0.8)
        assert h.sup.state.value == "crashed"


async def test_load_failure_is_reported_to_waiting_requests(paths):
    write_settings(paths)
    write_profile(paths, "broken", "--crash-on-start")
    async with running(paths) as h:
        r = await h.chat("broken")
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "model_load_failed"
        assert "exited before it was ready" in r.json()["error"]["message"]
        assert h.sup.state.value == "crashed"
        loads = h.types("LoadFinished")
        assert len(loads) == 1 and not loads[0].ok  # requests get no retry


async def test_startup_profile_retries_once(paths):
    write_settings(paths, startup_profile="broken")
    write_profile(paths, "broken", "--crash-on-start")
    async with running(paths) as h:
        await h.wait_state("crashed", "broken")
        await asyncio.sleep(0.5)
        loads = h.types("LoadFinished")
        assert [l.will_retry for l in loads] == [True, False]


async def test_load_timeout(paths):
    write_settings(paths)
    write_profile(paths, "slow", "--load-delay", "30", load_timeout_s=1)
    async with running(paths) as h:
        r = await h.chat("slow")
        assert r.status_code == 503
        assert "not ready after" in r.json()["error"]["message"]


async def test_burst_of_mixed_requests_all_succeed(paths):
    write_settings(paths)
    for pid in ("a", "b", "c"):
        write_profile(paths, pid, "--tokens", "5", "--tps", "100")
    async with running(paths) as h:
        order = ["a", "b", "a", "c", "b", "a", "a", "c"]
        results = await asyncio.gather(*(h.chat(p, stream=(i % 2 == 0)) for i, p in enumerate(order)))
        assert all(r.status_code == 200 for r in results), [r.text for r in results]
        loads = [e for e in h.types("LoadFinished") if e.ok]
        # batching by profile: at most one load per distinct profile in arrival order (a, b, c)
        assert len(loads) <= 4
        assert h.sup.status()["inflight"] == 0


async def test_client_disconnect_mid_stream_releases_lease(paths):
    write_settings(paths, drain_grace_s=20)
    write_profile(paths, "alpha", "--tokens", "400", "--tps", "20")
    write_profile(paths, "beta")
    async with running(paths) as h:
        await h.chat("alpha")
        async with h.client.stream("POST", "/v1/chat/completions",
                                   json={"model": "alpha", "stream": True, "messages": []}) as r:
            async for _ in r.aiter_bytes():
                break
        for _ in range(100):
            if h.sup.status()["inflight"] == 0:
                break
            await asyncio.sleep(0.05)
        assert h.sup.status()["inflight"] == 0
        t0 = time.monotonic()
        assert (await h.chat("beta")).status_code == 200
        assert time.monotonic() - t0 < 8  # did not sit out the 20 s grace


async def test_client_disconnect_while_queued_removes_waiter(paths):
    write_settings(paths)
    write_profile(paths, "slow", "--load-delay", "3")
    async with running(paths) as h:
        task = asyncio.create_task(h.chat("slow"))
        for _ in range(100):
            if h.sup.status()["waiting"]:
                break
            await asyncio.sleep(0.02)
        assert h.sup.status()["waiting"] == {"slow": 1}
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        for _ in range(100):
            if not h.sup.status()["waiting"]:
                break
            await asyncio.sleep(0.02)
        assert h.sup.status()["waiting"] == {}
        await h.wait_state("ready", "slow")  # the load itself still completes


async def test_stop_interrupts_a_load(paths):
    write_settings(paths)
    write_profile(paths, "slow", "--load-delay", "30")
    async with running(paths) as h:
        task = asyncio.create_task(h.chat("slow"))
        await h.wait_state("loading", "slow")
        pid = h.sup.engine.pid
        t0 = time.monotonic()
        h.sup.stop()
        r = await task
        assert r.status_code == 503 and r.json()["error"]["code"] == "stopped"
        await h.wait_state("idle")
        assert time.monotonic() - t0 < 5
        assert await wait_gone(pid)


async def test_manual_swap_during_load_switches_target(paths):
    write_settings(paths)
    write_profile(paths, "slow", "--load-delay", "30")
    write_profile(paths, "fast")
    async with running(paths) as h:
        h.sup.swap_to("slow")
        await h.wait_state("loading", "slow")
        h.sup.swap_to("fast")
        await h.wait_state("ready", "fast", timeout=10)


async def test_manual_stop_and_last_profile_state(paths):
    write_settings(paths)
    write_profile(paths, "alpha")
    async with running(paths) as h:
        h.sup.swap_to("alpha")
        await h.wait_state("ready", "alpha")
        assert json.loads(paths.state_file.read_text())["last_profile"] == "alpha"
        assert json.loads(paths.state_file.read_text())["engine"]["profile"] == "alpha"
    # quitting keeps 'last' but clears the engine record
    data = json.loads(paths.state_file.read_text())
    assert data["last_profile"] == "alpha" and data["engine"] is None


async def test_startup_profile_last_and_missing(paths):
    write_settings(paths, startup_profile="last")
    write_profile(paths, "alpha")
    paths.state_file.write_text(json.dumps({"last_profile": "alpha"}))
    async with running(paths) as h:
        await h.wait_state("ready", "alpha")
    paths.state_file.write_text(json.dumps({"last_profile": "deleted-one"}))
    async with running(paths) as h:
        await asyncio.sleep(0.5)
        assert h.sup.state.value == "idle"
        assert any("no longer exists" in w["message"] for w in h.core.warnings)
    write_settings(paths, startup_profile="ghost")
    async with running(paths) as h:
        await asyncio.sleep(0.3)
        assert h.sup.state.value == "idle"
        assert any("does not exist" in w["message"] for w in h.core.warnings)


async def test_orphan_engine_from_previous_run_is_stopped(paths):
    write_settings(paths)
    port = free_port()
    import subprocess
    import sys
    from helpers import FAKE
    proc = subprocess.Popen([sys.executable, str(FAKE), "--port", str(port)], start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ctime = psutil.Process(proc.pid).create_time()
        paths.state_file.write_text(json.dumps({"last_profile": None, "engine": {"pid": proc.pid, "create_time": ctime, "profile": "x"}}))
        async with running(paths) as h:
            assert proc.wait(timeout=5) is not None
            assert any("left over" in w["message"] for w in h.core.warnings)
    finally:
        if proc.poll() is None:
            proc.kill()


async def test_unrelated_pid_in_state_file_is_left_alone(paths):
    write_settings(paths)
    paths.state_file.write_text(json.dumps({"engine": {"pid": os.getpid(), "create_time": 1.0, "profile": "x"}}))
    async with running(paths) as h:
        assert h.core.warnings == []


async def test_shared_port_between_profiles(paths):
    """Profiles may share a port: only one runs at a time."""
    write_settings(paths)
    port = free_port()
    write_profile(paths, "one", port=port, **{"name": "One"})
    write_profile(paths, "two", port=port, **{"name": "Two"})
    async with running(paths) as h:
        assert set(h.core.profiles) == {"one", "two"}
        for p in ("one", "two", "one", "two"):
            r = await h.chat(p)
            assert r.status_code == 200, r.text
        assert h.sup.current.id == "two"


async def test_quit_stops_engine(paths):
    write_settings(paths)
    write_profile(paths, "alpha", "--spawn-grandchild")
    async with running(paths) as h:
        await h.chat("alpha")
        pid = h.sup.engine.pid
        events = h.events
    assert await wait_gone(pid)
    assert [e for e in events if e.type == "EngineStopped"][-1].reason == "quit"


@pytest.mark.parametrize("provider", ["llama.cpp", "strata"])
async def test_health_checks_per_provider(paths, provider):
    write_settings(paths)
    write_profile(paths, "p", "--load-delay", "1.0", provider=provider)
    async with running(paths) as h:
        t0 = time.monotonic()
        assert (await h.chat("p")).status_code == 200
        assert time.monotonic() - t0 >= 0.9  # waited for the engine to finish loading

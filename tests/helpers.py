from __future__ import annotations

import asyncio
import contextlib
import shlex
import socket
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

from localswitch.app import Core
from localswitch.paths import Paths

FAKE = Path(__file__).parent / "fake_engine.py"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(config_dir=tmp_path / "cfg", data_dir=tmp_path / "data", state_dir=tmp_path / "state", runtime_dir=tmp_path / "run")
    p.ensure()
    return p


def write_settings(paths: Paths, **overrides) -> None:
    base = {"listen_host": "127.0.0.1", "listen_port": free_port(), "drain_grace_s": 3, "term_timeout_s": 2,
            "vram_release_timeout_s": 0, "queue_timeout_s": 60, "auto_restart_on_crash": True}
    base.update(overrides)
    paths.config_file.write_text(yaml.safe_dump(base))


def fake_command(port: int, *flags: str, provider: str = "llama.cpp") -> str:
    parts = [sys.executable, str(FAKE), "--port", str(port), "--provider", provider, *flags]
    return " ".join(shlex.quote(p) for p in parts)


def write_profile(paths: Paths, pid: str, *flags: str, provider: str = "llama.cpp", port: int | None = None, **extra) -> int:
    port = port or free_port()
    data = {"id": pid, "name": f"Profile {pid}", "provider": provider,
            "command": fake_command(port, *flags, provider=provider), "endpoint": f"http://127.0.0.1:{port}/v1"}
    data.update(extra)
    (paths.profiles_dir / f"{pid}.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
    return port


class Harness:
    def __init__(self, core: Core, client: httpx.AsyncClient, events: list):
        self.core = core
        self.client = client
        self.events = events

    @property
    def sup(self):
        return self.core.supervisor

    async def wait_state(self, state: str, profile: str | None = None, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.sup.state.value == state and (profile is None or self.sup.state_profile_id == profile):
                return
            await asyncio.sleep(0.02)
        raise AssertionError(f"state is {self.sup.state.value}/{self.sup.state_profile_id}, wanted {state}/{profile}")

    def types(self, *names: str) -> list:
        return [e for e in self.events if e.type in names]

    async def chat(self, model: str, stream: bool = False, **body) -> httpx.Response:
        payload = {"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": stream, **body}
        return await self.client.post("/v1/chat/completions", json=payload)


@contextlib.asynccontextmanager
async def running(paths: Paths, **core_kw):
    core = Core(paths, use_gpu=core_kw.pop("use_gpu", False), notifications=False, liveness_interval=core_kw.pop("liveness_interval", 0.5),
                sample_interval=core_kw.pop("sample_interval", 0.2), watch_interval=0.2)
    events: list = []
    core.bus.on(events.append)
    sock = core.bind_socket()
    await core.start()
    server = asyncio.create_task(core.serve(sock))
    base = core.settings.base_url
    async with httpx.AsyncClient(base_url=base, timeout=httpx.Timeout(60.0), trust_env=False) as client:
        # wait for the server
        for _ in range(200):
            try:
                await client.get("/ui/api/status")
                break
            except httpx.TransportError:
                await asyncio.sleep(0.02)
        h = Harness(core, client, events)
        try:
            yield h
        finally:
            await core.shutdown()
            if core.server is not None:
                core.server.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server, 5)

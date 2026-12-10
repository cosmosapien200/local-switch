"""Readiness and port checks."""

from __future__ import annotations

import asyncio
import time

import httpx

from ..profiles import Profile


async def probe(client: httpx.AsyncClient, profile: Profile, timeout: float = 2.0) -> bool:
    """One readiness check. llama.cpp: /health returns 200. Strata: /v1/models answers with a model list."""
    try:
        r = await client.get(profile.health_url, timeout=timeout)
    except (httpx.HTTPError, OSError):
        return False
    if r.status_code != 200:
        return False
    if profile.health is None and profile.provider == "strata":
        try:
            data = r.json()
        except ValueError:
            return False
        return isinstance(data, dict) and isinstance(data.get("data"), list)
    return True


async def discover_upstream_model(client: httpx.AsyncClient, profile: Profile) -> str | None:
    try:
        r = await client.get(profile.models_url, timeout=5.0)
        if r.status_code == 200:
            data = r.json().get("data")
            if isinstance(data, list) and data and isinstance(data[0], dict) and isinstance(data[0].get("id"), str):
                return data[0]["id"]
    except (httpx.HTTPError, OSError, ValueError, AttributeError):
        pass
    return None


async def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    """True if something holds host:port. Only a refused connection counts as free:
    a listener whose backlog is full makes connects time out, and that port is still taken."""
    if host in ("0.0.0.0", "", "::"):
        host = "127.0.0.1"
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except asyncio.TimeoutError:
        return True
    except OSError:
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return True


async def wait_port_free(host: str, port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if not await port_open(host, port):
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.25)

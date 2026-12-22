"""Structured logs end to end, favourites and recents."""

from __future__ import annotations

import json

from helpers import running, write_profile, write_settings


def by_type(path) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for line in path.read_text().splitlines():
        r = json.loads(line)
        out.setdefault(r["type"], []).append(r)
    return out


async def test_text_is_the_default(paths):
    write_settings(paths)
    write_profile(paths, "one")
    async with running(paths) as h:
        assert (await h.chat("one")).status_code == 200
        assert [p.suffix for p in paths.logs_dir.iterdir()] == [".log"]
        assert "LOG_JSONL" not in next(paths.logs_dir.iterdir()).read_text()


async def test_both_formats_llama(paths):
    write_settings(paths, log_format="both")
    write_profile(paths, "one")
    async with running(paths) as h:
        assert (await h.chat("one", stream=True)).status_code == 200
        h.sup.stop()
        await h.wait_state("idle")
        s = (await h.client.get("/ui/api/history/sessions")).json()["sessions"][0]
        assert s["logs"] == ["structured", "text"] and s["has_log"]
        text = (await h.client.get(f"/ui/api/sessions/{s['id']}/log")).json()
        assert text["kind"] == "text" and text["kinds"] == ["structured", "text"]
        assert "loading tensors" in [l["line"] for l in text["lines"]]
        d = (await h.client.get(f"/ui/api/sessions/{s['id']}/log", params={"kind": "structured", "type": "request"})).json()
        assert d["total"] == 1 and d["lines"][0]["data"]["status"] == 200 and d["lines"][0]["data"]["tokens_out"]
        assert {"log", "request", "fit_memory_breakdown"} <= set(d["types"])
        size = (await h.client.get("/ui/api/history/logs")).json()
        assert size["sessions"] == 1 and size["total_bytes"] == sum(p.stat().st_size for p in paths.logs_dir.iterdir())


async def test_structured_only_strata_with_telemetry(paths):
    write_settings(paths, log_format="structured")
    write_profile(paths, "s", provider="strata")
    async with running(paths) as h:
        for _ in range(4):   # more than the short list holds, all since the first poll
            assert (await h.chat("s", stream=True)).status_code == 200
        h.sup.stop()
        await h.wait_state("idle")
        files = list(paths.logs_dir.iterdir())
        assert [p.suffix for p in files] == [".jsonl"]
        recs = by_type(files[0])
        assert len(recs["engine"]) == 1 and recs["engine"][0]["data"]["kv"] == "int8"
        assert sorted(r["data"]["id"] for r in recs["engine_request"]) == ["r1", "r2", "r3", "r4"]
        assert len(recs["request"]) == 4
        sid = (await h.client.get("/ui/api/history/sessions")).json()["sessions"][0]["id"]
        assert (await h.client.get(f"/ui/api/sessions/{sid}/log")).json()["kind"] == "structured"


async def test_favourites_and_recents(paths):
    write_settings(paths)
    port = write_profile(paths, "one")
    write_profile(paths, "two", port=port)
    async with running(paths) as h:
        assert (await h.client.put("/ui/api/profiles/one/favourite", json={"favourite": True})).status_code == 200
        assert (await h.client.put("/ui/api/profiles/nope/favourite", json={"favourite": True})).status_code == 404
        await h.client.put("/ui/api/settings", json={"log_format": "both"})
        st = (await h.client.get("/ui/api/status")).json()
        assert st["favourites"] == ["one"]
        for p in ("one", "two"):
            assert (await h.chat(p)).status_code == 200
        assert h.core.recent == ["two", "one"]
        p = h.core.profiles["one"].model_dump(exclude_none=True) | {"id": "uno"}
        assert (await h.client.put("/ui/api/profiles/one", json={"profile": p})).status_code == 200
        assert h.core.settings.favourites == ["uno"]
        await h.client.request("DELETE", "/ui/api/profiles/uno")
        assert h.core.settings.favourites == []
    async with running(paths) as h:   # recents come back from the history after a restart
        assert h.core.recent == ["two", "one"]

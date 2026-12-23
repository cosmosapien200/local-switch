"""Ollama-compatible API, UI API, security checks, metrics and history."""

from __future__ import annotations

import asyncio
import json

import httpx
import yaml

from helpers import running, write_profile, write_settings


# ------------------------------------------------------------------ Ollama discovery (what OpenCode calls)
async def test_ollama_discovery_matches_opencode_contract(paths):
    write_settings(paths)
    write_profile(paths, "qwen-coder", context=262144)
    write_profile(paths, "strata-chat", provider="strata", tools=False, vision=True)
    async with running(paths) as h:
        tags = (await h.client.get("/api/tags")).json()
        models = tags["models"]
        assert [m["model"] for m in models] == ["qwen-coder", "strata-chat"]
        for m in models:
            # every field OpenCode's schema requires, with the right types
            for key in ("name", "model", "modified_at", "digest"):
                assert isinstance(m[key], str) and m[key]
            assert isinstance(m["size"], (int, float))
            for key in ("format", "family", "parameter_size", "quantization_level"):
                assert isinstance(m["details"][key], str)
        show = (await h.client.post("/api/show", json={"model": "qwen-coder"})).json()
        assert "completion" in show["capabilities"] and "tools" in show["capabilities"]
        ctx = [v for k, v in show["model_info"].items() if k.endswith(".context_length")]
        assert ctx == [262144]
        show2 = (await h.client.post("/api/show", json={"name": "strata-chat:latest"})).json()
        assert show2["capabilities"] == ["completion", "vision"]
        assert not [k for k in show2["model_info"] if k.endswith(".context_length")]
        r = await h.client.post("/api/show", json={"model": "nope"})
        assert r.status_code == 404 and "not found" in r.json()["error"]
        assert (await h.client.get("/api/version")).json()["version"]
        assert h.sup.state.value == "idle"  # discovery never loads a model


async def test_digest_changes_when_profile_changes(paths):
    write_settings(paths)
    write_profile(paths, "alpha")
    async with running(paths) as h:
        d1 = (await h.client.get("/api/tags")).json()["models"][0]["digest"]
        write_profile(paths, "alpha", context=4096)
        await asyncio.sleep(0.6)  # profile watcher interval is 0.2 s in tests
        d2 = (await h.client.get("/api/tags")).json()["models"][0]["digest"]
        assert d1 != d2


async def test_openai_route_with_ollama_base_url(paths):
    """OpenCode strips /v1 for discovery, then chats at {baseURL}/chat/completions."""
    write_settings(paths)
    write_profile(paths, "alpha")
    async with running(paths) as h:
        r = await h.client.post("/v1/chat/completions", json={"model": "alpha", "messages": [{"role": "user", "content": "x"}], "stream": True})
        lines = [l for l in r.text.splitlines() if l.startswith("data: ")]
        assert lines[-1] == "data: [DONE]"
        usage_chunks = [json.loads(l[6:]) for l in lines[:-1] if json.loads(l[6:]).get("usage")]
        assert usage_chunks, "include_usage was requested so token counts arrive"


# ------------------------------------------------------------------ Ollama chat / generate
async def test_ollama_chat_streaming(paths):
    write_settings(paths)
    write_profile(paths, "alpha", "--tokens", "5")
    async with running(paths) as h:
        r = await h.client.post("/api/chat", json={"model": "alpha", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/x-ndjson")
        objs = [json.loads(l) for l in r.text.splitlines() if l.strip()]
        content = "".join(o["message"]["content"] for o in objs if not o["done"])
        assert content == "tok0 tok1 tok2 tok3 tok4 "
        final = objs[-1]
        assert final["done"] is True and final["done_reason"] == "stop"
        assert final["eval_count"] == 5 and final["prompt_eval_count"] > 0
        assert final["total_duration"] > 0


async def test_ollama_chat_non_streaming_and_tool_calls(paths):
    write_settings(paths)
    write_profile(paths, "alpha", "--tokens", "3")
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]
    async with running(paths) as h:
        r = await h.client.post("/api/chat", json={"model": "alpha", "stream": False, "messages": [{"role": "user", "content": "hi"}]})
        j = r.json()
        assert j["done"] and j["message"]["content"] == "tok0 tok1 tok2 " and j["eval_count"] == 3
        # tool call, non-streaming
        r = await h.client.post("/api/chat", json={"model": "alpha", "stream": False, "tools": tools,
                                                   "messages": [{"role": "user", "content": "CALL_TOOL please"}]})
        calls = r.json()["message"]["tool_calls"]
        assert calls == [{"function": {"name": "get_weather", "arguments": {"city": "Paris"}}}]
        # tool call, streaming: assembled from argument fragments
        r = await h.client.post("/api/chat", json={"model": "alpha", "tools": tools,
                                                   "messages": [{"role": "user", "content": "CALL_TOOL please"}]})
        objs = [json.loads(l) for l in r.text.splitlines() if l.strip()]
        calls = [c for o in objs for c in o.get("message", {}).get("tool_calls", [])]
        assert calls == [{"function": {"name": "get_weather", "arguments": {"city": "Paris"}}}]
        # a follow-up with the tool result is accepted
        r = await h.client.post("/api/chat", json={"model": "alpha", "stream": False, "messages": [
            {"role": "user", "content": "weather?"},
            {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "get_weather", "arguments": {"city": "Paris"}}}]},
            {"role": "tool", "content": "sunny", "tool_name": "get_weather"},
        ]})
        assert r.status_code == 200 and r.json()["done"]


async def test_ollama_generate_and_load_unload(paths):
    write_settings(paths)
    write_profile(paths, "alpha", "--tokens", "2")
    async with running(paths) as h:
        r = await h.client.post("/api/generate", json={"model": "alpha"})  # load only
        assert r.json()["done_reason"] == "load"
        assert h.sup.state.value == "ready"
        r = await h.client.post("/api/generate", json={"model": "alpha", "prompt": "x", "stream": False})
        assert r.json()["response"] == "tok0 tok1 "
        r = await h.client.post("/api/generate", json={"model": "alpha", "prompt": "x"})
        objs = [json.loads(l) for l in r.text.splitlines() if l.strip()]
        assert "".join(o["response"] for o in objs) == "tok0 tok1 " and objs[-1]["done"]
        r = await h.client.post("/api/generate", json={"model": "alpha", "prompt": "x", "raw": True, "stream": False})
        assert r.json()["response"] == "tok0 tok1 "
        ps = (await h.client.get("/api/ps")).json()["models"]
        assert [m["model"] for m in ps] == ["alpha"]
        r = await h.client.post("/api/generate", json={"model": "alpha", "keep_alive": 0})
        assert r.json()["done_reason"] == "unload"
        await h.wait_state("idle")
        assert (await h.client.get("/api/ps")).json()["models"] == []
        r = await h.client.post("/api/pull", json={"model": "x"})
        assert r.status_code == 501
        r = await h.client.post("/api/chat", json={"model": "ghost", "messages": [{"role": "user", "content": "x"}]})
        assert r.status_code == 404


async def test_ollama_errors_are_ollama_shaped(paths):
    write_settings(paths)
    write_profile(paths, "broken", "--crash-on-start")
    async with running(paths) as h:
        r = await h.client.post("/api/chat", json={"model": "broken", "messages": [{"role": "user", "content": "x"}]})
        assert r.status_code == 503
        assert isinstance(r.json()["error"], str)


# ------------------------------------------------------------------ security
async def test_foreign_host_and_origin_are_refused(paths):
    write_settings(paths)
    write_profile(paths, "alpha")
    async with running(paths) as h:
        r = await h.client.get("/v1/models", headers={"host": "evil.example:8090"})
        assert r.status_code == 403
        r = await h.client.post("/ui/api/stop", json={}, headers={"origin": "http://evil.example"})
        assert r.status_code == 403
        r = await h.client.post("/v1/chat/completions", json={"model": "alpha"}, headers={"origin": "https://evil.example"})
        assert r.status_code == 403
        port = h.core.settings.listen_port
        r = await h.client.post("/ui/api/stop", json={}, headers={"origin": f"http://127.0.0.1:{port}"})
        assert r.status_code == 202
        r = await h.client.post("/ui/api/stop", content=b"{}", headers={"content-type": "text/plain"})
        assert r.status_code == 415  # simple (no-preflight) browser POSTs are refused


async def test_allowed_origins_setting(paths):
    write_settings(paths, allowed_origins=["http://localhost:3000"])
    async with running(paths) as h:
        r = await h.client.get("/api/tags", headers={"origin": "http://localhost:3000"})
        assert r.status_code == 200


# ------------------------------------------------------------------ UI API
async def test_ui_profile_crud(paths):
    write_settings(paths)
    async with running(paths) as h:
        c = h.client
        assert (await c.get("/ui/api/profiles")).json()["profiles"] == []
        prof = {"id": "my-model", "name": "My model", "provider": "llama.cpp", "command": "/bin/true", "endpoint": "http://127.0.0.1:8111/v1"}
        r = await c.post("/ui/api/profiles/validate", json={"profile": prof})
        assert r.json()["ok"] is True
        r = await c.put("/ui/api/profiles/new", json={"profile": prof})
        assert r.status_code == 200, r.text
        assert (paths.profiles_dir / "my-model.yaml").exists()
        assert "my-model" in h.core.profiles
        # duplicate id is rejected
        r = await c.put("/ui/api/profiles/new", json={"profile": prof})
        assert r.status_code == 422 and "already used" in r.text
        # bad id and missing script
        bad = dict(prof, id="Bad_ID")
        r = await c.put("/ui/api/profiles/new", json={"profile": bad})
        assert r.status_code == 422
        bad = dict(prof, id="other", command="~/does/not/exist.sh")
        r = await c.put("/ui/api/profiles/new", json={"profile": bad})
        assert r.status_code == 422 and "does not exist" in r.text
        # edit via YAML with rename
        y = yaml.safe_dump(dict(prof, id="renamed", context=8192))
        r = await c.put("/ui/api/profiles/my-model", json={"yaml": y})
        assert r.status_code == 200, r.text
        assert not (paths.profiles_dir / "my-model.yaml").exists()
        assert h.core.profiles["renamed"].context == 8192
        r = await c.delete("/ui/api/profiles/renamed")
        assert r.status_code == 200 and h.core.profiles == {}


async def test_running_profile_cannot_be_deleted(paths):
    write_settings(paths)
    write_profile(paths, "alpha")
    async with running(paths) as h:
        await h.chat("alpha")
        r = await h.client.delete("/ui/api/profiles/alpha")
        assert r.status_code == 409


async def test_invalid_profile_file_is_reported_not_fatal(paths):
    write_settings(paths)
    write_profile(paths, "good")
    (paths.profiles_dir / "broken.yaml").write_text("id: broken\nprovider: nope\n")
    (paths.profiles_dir / "wrong-name.yaml").write_text(yaml.safe_dump(
        {"id": "other", "name": "x", "provider": "strata", "command": "true", "endpoint": "http://127.0.0.1:1/v1"}))
    async with running(paths) as h:
        st = (await h.client.get("/ui/api/status")).json()
        assert [p["id"] for p in st["profiles"]] == ["good"]
        assert set(st["profile_errors"]) == {"broken.yaml", "wrong-name.yaml"}


async def test_settings_roundtrip_and_validation(paths):
    write_settings(paths)
    write_profile(paths, "alpha")
    async with running(paths) as h:
        c = h.client
        r = await c.put("/ui/api/settings", json={"startup_profile": "alpha", "notifications": {"loading": False}})
        assert r.status_code == 200, r.text
        s = (await c.get("/ui/api/settings")).json()["settings"]
        assert s["startup_profile"] == "alpha" and s["notifications"]["loading"] is False and s["notifications"]["ready"] is True
        assert yaml.safe_load(paths.config_file.read_text())["startup_profile"] == "alpha"
        r = await c.put("/ui/api/settings", json={"startup_profile": "ghost"})
        assert r.status_code == 422
        r = await c.put("/ui/api/settings", json={"drain_grace_s": -1})
        assert r.status_code == 422


async def test_swap_and_stop_via_ui_api(paths):
    write_settings(paths)
    write_profile(paths, "alpha")
    async with running(paths) as h:
        r = await h.client.post("/ui/api/swap", json={"id": "alpha"})
        assert r.status_code == 202
        await h.wait_state("ready", "alpha")
        r = await h.client.post("/ui/api/swap", json={"id": "ghost"})
        assert r.status_code == 404
        r = await h.client.post("/ui/api/stop", json={})
        assert r.status_code == 202
        await h.wait_state("idle")


async def test_event_stream_reports_swaps(paths):
    write_settings(paths)
    write_profile(paths, "alpha")
    async with running(paths) as h:
        seen: list[str] = []

        async def listen():
            async with h.client.stream("GET", "/ui/api/events") as r:
                async for line in r.aiter_lines():
                    if line.startswith("event: "):
                        seen.append(line[7:])
                        if "LoadFinished" in seen:
                            return

        task = asyncio.create_task(listen())
        await asyncio.sleep(0.3)
        await h.client.post("/ui/api/swap", json={"id": "alpha"})
        await asyncio.wait_for(task, 15)
        assert seen[0] == "hello" and "StateChanged" in seen and "SwapStarted" in seen


async def test_log_stream_and_session_log(paths):
    write_settings(paths)
    write_profile(paths, "alpha", "--log-every", "0.1")
    async with running(paths) as h:
        lines: list[dict] = []

        async def listen():
            async with h.client.stream("GET", "/ui/api/logs/stream", params={"q": "heartbeat"}) as r:
                async for line in r.aiter_lines():
                    if line.startswith("data: "):
                        lines.append(json.loads(line[6:]))
                        if len(lines) >= 2:
                            return

        task = asyncio.create_task(listen())
        await asyncio.sleep(0.2)
        await h.chat("alpha")
        await asyncio.wait_for(task, 15)
        assert all("heartbeat" in l["line"] for l in lines)
        cur = (await h.client.get("/ui/api/logs/current")).json()
        assert any("fake engine starting" in l["line"] for l in cur["lines"])
        assert any(l["stream"] == "S" for l in cur["lines"])  # Local Switch's own notes
        sid = h.sup.session_id
        log = (await h.client.get(f"/ui/api/sessions/{sid}/log", params={"level": "warn"})).json()
        assert log["lines"] and all(l["level"] in ("warn", "error") for l in log["lines"])
        log = (await h.client.get(f"/ui/api/sessions/{sid}/log", params={"q": "fake engine"})).json()
        assert log["total"] >= 1


# ------------------------------------------------------------------ metrics & history
async def test_metrics_recorded_and_history(paths):
    write_settings(paths)
    write_profile(paths, "alpha", "--tokens", "10", "--tps", "100")
    write_profile(paths, "beta", "--tokens", "4", provider="strata")
    async with running(paths, sample_interval=0.1) as h:
        await h.chat("alpha", stream=True)
        await h.chat("alpha")
        await asyncio.sleep(0.5)  # a few resource samples
        await h.chat("beta", stream=True)
        await asyncio.sleep(1.3)  # store flush interval is 1 s
        live = (await h.client.get("/ui/api/live")).json()
        assert live["profile_id"] == "beta" and live["counters"]["requests"] == 1 and live["counters"]["tokens_out"] == 4
        assert any(r["profile_id"] == "alpha" and r["gen_tps"] for r in live["requests"])
        stats = {s["profile_id"]: s for s in (await h.client.get("/ui/api/history/profiles")).json()["profiles"]}
        a, b = stats["alpha"], stats["beta"]
        assert a["requests"] == 2 and a["tokens_out"] == 20 and a["sessions"] == 1 and a["avg_load_s"] > 0
        assert a["avg_gen_tps"] > 0 and a["avg_prefill_tps"] > 0
        assert b["requests"] == 1 and b["tokens_out"] == 4  # strata: from usage, measured at the proxy
        assert b["avg_gen_tps"] and b["avg_gen_tps"] > 0
        sessions = (await h.client.get("/ui/api/history/sessions")).json()["sessions"]
        assert [s["profile_id"] for s in sessions] == ["beta", "alpha"]
        assert sessions[1]["end_reason"] == "swap" and sessions[1]["has_log"]
        detail = (await h.client.get(f"/ui/api/sessions/{sessions[1]['id']}")).json()
        assert detail["samples"], "resource samples were stored"
        tokens = (await h.client.get("/ui/api/history/tokens")).json()["rows"]
        assert sum(r["tokens_out"] for r in tokens) == 24


async def test_retention_prunes(paths):
    import time as _t
    write_settings(paths, retention={"requests_days": 1, "samples_raw_days": 1, "log_sessions": 1})
    write_profile(paths, "alpha")
    write_profile(paths, "beta")
    async with running(paths) as h:
        await h.chat("alpha")
        await h.chat("beta")
        await asyncio.sleep(1.2)
        old = _t.time() - 3 * 86400

        def age():
            db = h.core.store._db()
            db.execute("UPDATE requests SET ts=?", (old,))
            db.execute("INSERT INTO samples(ts, session_id, profile_id, cpu_pct, rss_bytes, gpu_util_pct, vram_bytes) VALUES(?,1,'alpha',10,100,5,1000)", (old,))
            db.execute("INSERT INTO samples(ts, session_id, profile_id, cpu_pct, rss_bytes, gpu_util_pct, vram_bytes) VALUES(?,1,'alpha',30,300,15,3000)", (old + 1,))

        await h.core.store._run(age)
        res = await h.core.run_retention()
        assert res["requests_deleted"] == 2
        assert res["samples_rolled_up"] >= 2
        assert res["log_files_deleted"] == 1  # alpha's log; beta's is current
        rows = await h.core.store._run(lambda: [dict(r) for r in h.core.store._db().execute("SELECT * FROM samples_minute")])
        assert rows and abs(rows[0]["cpu_pct"] - 20) < 1e-6
        sessions = (await h.client.get("/ui/api/history/sessions")).json()["sessions"]
        assert {s["profile_id"]: s["has_log"] for s in sessions} == {"alpha": False, "beta": True}


async def test_ui_is_served(paths):
    write_settings(paths)
    async with running(paths) as h:
        r = await h.client.get("/ui/")
        assert r.status_code == 200 and "Local Switch" in r.text
        r = await h.client.get("/")
        assert r.status_code == 200


# ------------------------------------------------------------------ video parts
async def test_video_needs_a_video_profile_and_is_expanded(paths):
    import base64
    import shutil
    import subprocess
    import pytest
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    write_settings(paths)
    write_profile(paths, "text-only")
    write_profile(paths, "seer", vision=True, video=True)
    mp4 = paths.profiles_dir.parent / "c.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x120:d=2:r=10", "-pix_fmt", "yuv420p", str(mp4)], check=True)
    part = {"type": "video_url", "video_url": {"url": "data:video/mp4;base64," + base64.b64encode(mp4.read_bytes()).decode(), "max_frames": 3}}
    async with running(paths) as h:
        r = await h.client.post("/v1/chat/completions", json={"model": "text-only", "messages": [{"role": "user", "content": [part]}]})
        assert r.status_code == 400 and "does not take video" in r.json()["error"]["message"]
        assert h.sup.state.value == "idle"
        r = await h.client.post("/v1/chat/completions", json={"model": "seer", "max_tokens": 2, "messages": [{"role": "user", "content": [part]}]})
        assert r.status_code == 200, r.text


async def test_quit_and_agent_prompt(paths):
    write_settings(paths)
    async with running(paths) as h:
        assert (await h.client.get("/ui/api/status")).json()["can_quit"] is False
        assert (await h.client.post("/ui/api/quit", json={})).status_code == 503   # not started by run_app
        asked = []
        h.core.request_quit = lambda: asked.append(1)
        assert (await h.client.get("/ui/api/status")).json()["can_quit"] is True
        assert (await h.client.post("/ui/api/quit", content=b"{}")).status_code == 415 and not asked   # not from another website's form
        assert (await h.client.post("/ui/api/quit", json={})).status_code == 202 and asked
        text = (await h.client.get("/ui/agent-setup.md")).text
        for name in (t["name"] for t in (await h.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})).json()["result"]["tools"]):
            assert f"`{name}`" in text   # the prompt lists the tools that exist

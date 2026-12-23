"""The MCP server at /mcp: protocol, profile and settings tools, log search and log download links."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import datetime

import pytest
import yaml
from helpers import fake_command, free_port, running, write_profile, write_settings

from localswitch.store.db import Store


async def rpc(h, method: str, params: dict | None = None, **headers):
    msg = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return await h.client.post("/mcp", json=msg, headers=headers)


async def call(h, tool: str, **args) -> dict:
    """A tool call that must work; its structured result, which must match the text."""
    r = (await rpc(h, "tools/call", {"name": tool, "arguments": args})).json()["result"]
    assert r["isError"] is False, r["content"][0]["text"]
    assert json.loads(r["content"][0]["text"]) == r["structuredContent"]
    return r["structuredContent"]


async def refused(h, tool: str, **args) -> str:
    r = (await rpc(h, "tools/call", {"name": tool, "arguments": args})).json()["result"]
    assert r["isError"] is True, r
    assert "internal error" not in r["content"][0]["text"], r["content"][0]["text"]
    return r["content"][0]["text"]


def new_profile(pid: str, **extra) -> dict:
    port = free_port()
    return {"id": pid, "name": f"New {pid}", "provider": "llama.cpp", "command": fake_command(port),
            "endpoint": f"http://127.0.0.1:{port}/v1", **extra}


# ------------------------------------------------------------------------ protocol
async def test_protocol(paths):
    write_settings(paths)
    async with running(paths) as h:
        r = (await rpc(h, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})).json()
        assert r["id"] == 1 and r["result"]["protocolVersion"] == "2025-06-18" and "tools" in r["result"]["capabilities"]
        assert r["result"]["serverInfo"]["name"] == "local-switch" and "create_profile" in r["result"]["instructions"]
        assert (await rpc(h, "initialize", {"protocolVersion": "1999-01-01"})).json()["result"]["protocolVersion"] == "2025-11-25"
        assert (await rpc(h, "ping")).json() == {"jsonrpc": "2.0", "id": 1, "result": {}}

        tools = (await rpc(h, "tools/list")).json()["result"]["tools"]
        assert {t["name"] for t in tools} == {"list_profiles", "get_profile", "create_profile", "update_profile", "list_sessions",
                                              "get_log_link", "get_settings", "update_settings"}
        for t in tools:
            assert t["description"] and t["inputSchema"]["type"] == "object" and t["inputSchema"]["additionalProperties"] is False
            assert set(t["inputSchema"]["required"]) <= set(t["inputSchema"]["properties"])

        post = h.client.post
        r = await post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert r.status_code == 202 and r.content == b""
        r = await post("/mcp", json=[{"jsonrpc": "2.0", "id": 7, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/x"}])
        assert r.json() == [{"jsonrpc": "2.0", "id": 7, "result": {}}]


async def test_protocol_errors(paths):
    write_settings(paths)
    async with running(paths) as h:
        for method in ("GET", "DELETE"):
            r = await h.client.request(method, "/mcp")
            assert r.status_code == 405 and r.headers["allow"] == "POST"
        r = await h.client.post("/mcp", content=b"{nope", headers={"content-type": "application/json"})
        assert r.status_code == 400 and r.json()["error"]["code"] == -32700
        assert (await rpc(h, "resources/list")).json()["error"]["code"] == -32601
        assert (await rpc(h, "tools/call", {"name": "delete_profile"})).json()["error"]["code"] == -32602
        assert (await h.client.post("/mcp", json={"id": 1, "method": "ping"})).json()["error"]["code"] == -32600
        assert (await h.client.post("/mcp", json=[])).json()["error"]["code"] == -32600
        assert (await rpc(h, "ping", **{"mcp-protocol-version": "2025-06-18"})).status_code == 200
        assert (await rpc(h, "ping", **{"mcp-protocol-version": "1.0"})).status_code == 400
        # a web page must not be able to reach it
        assert (await rpc(h, "ping", origin="https://evil.example")).status_code == 403
        assert (await h.client.post("/mcp", content=b'{"jsonrpc":"2.0","id":1,"method":"ping"}', headers={"content-type": "text/plain"})).status_code >= 400
        assert (await rpc(h, "ping", origin=str(h.client.base_url).rstrip("/"))).status_code == 200


# ------------------------------------------------------------------------ profiles
async def test_list_and_get_match_the_ui(paths):
    write_settings(paths)
    write_profile(paths, "one", context=4096)
    write_profile(paths, "two", provider="strata", vision=True)
    (paths.profiles_dir / "broken.yaml").write_text("id: [")
    async with running(paths) as h:
        ui = {p["profile"]["id"]: p for p in (await h.client.get("/ui/api/profiles")).json()["profiles"]}
        listed = await call(h, "list_profiles")
        assert {p["id"] for p in listed["profiles"]} == set(ui) == {"one", "two"} and listed["unreadable_files"]
        got = await call(h, "get_profile", id="one")
        assert got["profile"] == ui["one"]["profile"] and got["yaml"] == ui["one"]["yaml"] and got["state"] == "idle"
        assert got["file"] == str(paths.profiles_dir / "one.yaml")
        assert "one, two" in await refused(h, "get_profile", id="three")


async def test_create_profile(paths):
    write_settings(paths)
    async with running(paths) as h:
        new = new_profile("fresh", context=8192, vision=True)
        dry = await call(h, "create_profile", **new, dry_run=True)
        assert dry["ok"] and not dry["saved"] and "id: fresh" in dry["yaml"] and not list(paths.profiles_dir.iterdir())
        made = await call(h, "create_profile", **new)
        assert made["saved"] and made["file"] == str(paths.profiles_dir / "fresh.yaml")
        stored = yaml.safe_load((paths.profiles_dir / "fresh.yaml").read_text())
        assert all(stored[k] == v for k, v in new.items())
        assert [m["name"].split(":")[0] for m in (await h.client.get("/api/tags")).json()["models"]] == ["fresh"]
        assert [p["id"] for p in (await h.client.get("/ui/api/status")).json()["profiles"]] == ["fresh"]
        assert h.sup.state.value == "idle" and not h.types("load_started")   # stored, not loaded
        assert (await h.chat("fresh")).status_code == 200                    # and it works


async def test_create_profile_refusals(paths):
    write_settings(paths)
    write_profile(paths, "taken")
    (paths.profiles_dir / "broken.yaml").write_text("id: [")
    async with running(paths) as h:
        own = h.core.settings.listen_port
        cases = [
            (new_profile("taken"), "already exists"),
            (new_profile("broken"), "could not be read"),
            (new_profile("x", command="/no/such/start.sh"), "/no/such/start.sh"),
            (new_profile("Bad Id"), "id"),
            (new_profile("x", colour="red"), "unknown argument: colour"),
            (new_profile("x", endpoint=f"http://127.0.0.1:{own}/v1"), str(own)),
            (new_profile("x", provider="vllm"), "llama.cpp, strata"),
            (new_profile("x", context="8k"), "context must be of type integer"),
            (new_profile("x", context=True), "context must be of type integer"),
            (new_profile("x", context=0), "at least 1"),
            (new_profile("x", load_timeout_s=0), "load_timeout_s"),
            ({"id": "x"}, "missing argument: name, provider, command, endpoint"),
        ]
        for args, expected in cases:
            assert expected in await refused(h, "create_profile", **args)
        for args, expected in cases[:7]:   # a dry run reports the same problems, as refusals or in its errors
            r = (await rpc(h, "tools/call", {"name": "create_profile", "arguments": {**args, "dry_run": True}})).json()["result"]
            assert expected in r["content"][0]["text"] and (r["isError"] or not r["structuredContent"]["ok"])
        assert sorted(p.name for p in paths.profiles_dir.iterdir()) == ["broken.yaml", "taken.yaml"]
        assert (paths.profiles_dir / "broken.yaml").read_text() == "id: ["


async def test_update_profile_while_running(paths):
    write_settings(paths)
    write_profile(paths, "one", context=4096, vision=True)
    async with running(paths) as h:
        assert (await h.chat("one")).status_code == 200
        pid, before = h.sup._engine.pid, yaml.safe_load((paths.profiles_dir / "one.yaml").read_text())
        assert (await call(h, "update_profile", id="one", context=8192, dry_run=True))["saved"] is False
        assert yaml.safe_load((paths.profiles_dir / "one.yaml").read_text()) == before
        await call(h, "update_profile", id="one", context=8192, name="Renamed")
        after = yaml.safe_load((paths.profiles_dir / "one.yaml").read_text())
        assert after == before | {"context": 8192, "name": "Renamed"}
        await call(h, "update_profile", id="one", context=None, vision=None)
        got = (await call(h, "get_profile", id="one"))
        assert not got["profile"].get("context") and got["profile"]["vision"] is False and got["state"] == "ready"
        assert h.sup._engine.pid == pid and h.sup.state.value == "ready"
        assert (await h.chat("one")).status_code == 200 and h.sup._engine.pid == pid
        assert "at least one field" in await refused(h, "update_profile", id="one")
        assert "name must be of type string" in await refused(h, "update_profile", id="one", name=None)
        assert "no profile" in await refused(h, "update_profile", id="two", context=1)


# ------------------------------------------------------------------------ settings
async def test_settings(paths):
    write_settings(paths)
    async with running(paths) as h:
        got = await call(h, "get_settings")
        assert "log_format" in got["editable"] and "listen_port" not in got["editable"] and got["settings"]["mcp"] == {"download_link_minutes": 10}
        await call(h, "update_settings", settings={"log_format": "both", "retention": {"log_sessions": 7}})
        saved = yaml.safe_load(paths.config_file.read_text())
        assert saved["log_format"] == "both" and saved["retention"]["log_sessions"] == 7
        assert h.core.settings.retention.requests_days == got["settings"]["retention"]["requests_days"]   # the rest of the group stays
        for key, value in (("listen_host", "0.0.0.0"), ("listen_port", 1), ("allowed_origins", ["*"]), ("mcp", {"download_link_minutes": 99}), ("nope", 1)):
            assert f"cannot change {key}" in await refused(h, "update_settings", settings={key: value})
        for bad in ({}, {"log_format": "xml"}, {"retention": 5}, {"retention": {"nope": 1}}, {"drain_grace_s": "soon"}):
            await refused(h, "update_settings", settings=bad)
        assert yaml.safe_load(paths.config_file.read_text()) == saved
        # the user can change the link expiry, within bounds
        put = lambda n: h.client.put("/ui/api/settings", json={"mcp": {"download_link_minutes": n}})
        assert (await put(0)).status_code == 422 and (await put(1441)).status_code == 422 and (await put(25)).status_code == 200
        assert h.core.settings.mcp.download_link_minutes == 25


# ------------------------------------------------------------------------ finding sessions
async def test_sessions_are_recorded_as_they_ran(paths):
    write_settings(paths, log_format="both")
    port = write_profile(paths, "one", vision=True)
    write_profile(paths, "two", port=port, provider="strata")
    async with running(paths) as h:
        for p in ("one", "two"):
            assert (await h.chat(p, stream=True)).status_code == 200
        r = await call(h, "list_sessions")
        assert [(s["profile_id"], s["ended_by"]) for s in r["sessions"]] == [("two", "running"), ("one", "swap")]
        one = r["sessions"][1]
        assert set(one["logs"]) == {"text", "structured"} and one["log_bytes"] > 0 and one["capabilities"] == ["tools", "vision"]
        assert one["requests"] == 1 and one["tokens_out"] and datetime.fromisoformat(one["started_at"]).tzinfo
        command = one["command"]
        await call(h, "update_profile", id="one", command="sleep 1", name="Other")
        assert (await call(h, "list_sessions", match="one", match_in=["id"]))["sessions"][0]["command"] == command
        assert (await h.client.request("DELETE", "/ui/api/profiles/one")).status_code == 200
        s = (await call(h, "list_sessions", match="Profile one", match_in=["name"]))["sessions"][0]
        assert s["command"] == command and s["profile_details_from"] == "session"
        assert h.sup.state.value == "ready" and h.sup.state_profile_id == "two"


async def seed(paths, now: float) -> None:
    """Five sessions with different profiles, ages, outcomes and logs."""
    store = Store(paths.db_file)
    await store.open()
    rows = [("a-coder", "llama.cpp", "Coder 128k", {"vision": True}, 1, "swap", ("log",), 3),
            ("b-chat", "strata", "Chat", {"vision": True, "video": True}, 5, "crash", ("log", "jsonl"), 1),
            ("c-coder", "strata", "Coder big", {"tools": False}, 30, "stop", ("jsonl",), 0),
            ("d-old", "llama.cpp", "Old", {}, 24 * 9, "load_failed", ("log",), 0),
            ("e-gone", "llama.cpp", "Gone", {}, 24 * 20, "quit", (), 2)]
    for n, (pid, provider, name, extra, hours, ended, kinds, requests) in enumerate(rows):
        profile = {"id": pid, "name": name, "provider": provider, "command": f"/srv/{pid}.sh", "endpoint": "http://x/v1", "tools": True, **extra}
        sid = await store.open_session(pid, now - hours * 3600, json.dumps(profile))
        for suffix in kinds:
            (paths.logs_dir / f"{sid:06d}-{pid}.{suffix}").write_text("x" * (100 * (n + 1)))
        db = sqlite3.connect(paths.db_file)
        ready = None if ended == "load_failed" else now - hours * 3600 + 10 + n
        log_file = str(paths.logs_dir / f"{sid:06d}-{pid}.{kinds[0]}") if kinds else None
        db.execute("UPDATE sessions SET ready_at=?, ended_at=?, end_reason=?, log_file=? WHERE id=?",
                   (ready, now - hours * 3600 + 600 * (n + 1), ended, log_file, sid))
        for _ in range(requests):
            db.execute("INSERT INTO requests(session_id, profile_id, ts, tokens_in, tokens_out) VALUES(?,?,?,?,?)", (sid, pid, now, 10 * (n + 1), 5))
        db.commit()
        db.close()
    await store.close()


async def test_search_filters_sorting_and_paging(paths):
    write_settings(paths, retention={"requests_days": 90, "samples_raw_days": 7, "log_sessions": 50})
    now = time.time()
    await seed(paths, now)
    async with running(paths) as h:
        async def ids(**args) -> str:
            return "".join(s["profile_id"][0] for s in (await call(h, "list_sessions", **args))["sessions"])

        iso = lambda hours: datetime.fromtimestamp(now - hours * 3600).isoformat()
        for args, expected in [
            ({}, "abcd"), ({"include_without_logs": True}, "abcde"),
            ({"match": "CODER"}, "ac"), ({"match": "*-coder"}, "ac"), ({"match": "coder*", "match_in": ["name"]}, "ac"),
            ({"match": "coder*", "match_in": ["id"]}, ""), ({"match": "/srv/b"}, "b"), ({"match": "/srv/b", "match_in": ["id", "name"]}, ""),
            ({"match": "[ab]-*"}, "ab"), ({"match": "?-old"}, "d"),
            ({"provider": "strata"}, "bc"), ({"capabilities": ["vision"]}, "ab"), ({"capabilities": ["vision", "video"]}, "b"),
            ({"capabilities": ["tools"]}, "abd"), ({"since": "24h"}, "ab"), ({"until": "24h"}, "cd"), ({"since": "2w", "until": "1d"}, "cd"),
            ({"since": iso(6), "until": iso(2)}, "b"), ({"ended_by": ["crash", "load_failed"]}, "bd"), ({"ended_by": ["running"]}, ""),
            ({"log_format": "structured"}, "bc"), ({"log_format": "text"}, "abd"),
            ({"provider": "strata", "match": "coder", "log_format": "structured", "since": "7d", "ended_by": ["stop"]}, "c"),
            ({"sort": "started_at", "order": "asc"}, "dcba"),
            ({"sort": "requests"}, "abcd"), ({"sort": "tokens_in", "order": "asc"}, "cdba"), ({"sort": "tokens_out"}, "abcd"),
            ({"sort": "log_bytes"}, "bdca"), ({"sort": "ran_s"}, "cbad"), ({"sort": "ran_s", "order": "asc"}, "abcd"),
            ({"sort": "load_s"}, "cbad"), ({"sort": "load_s", "order": "asc"}, "abcd"),
            ({"limit": 2}, "ab"), ({"limit": 2, "offset": 2}, "cd"), ({"offset": 9}, ""),
        ]:
            got = await ids(**args)
            if args.get("sort") in ("requests", "tokens_out"):   # c and d are equal
                got = got[:2] + "".join(sorted(got[2:]))
            if args.get("sort") == "tokens_in":
                got = "".join(sorted(got[:2])) + got[2:]
            assert got == expected, args
        r = await call(h, "list_sessions", limit=1)
        assert r["total"] == 4 and len(r["sessions"]) == 1
        for args, expected in [({"since": "yesterday"}, "cannot read the time"), ({"limit": 0}, "from 1 to 200"), ({"limit": 201}, "from 1 to 200"),
                               ({"offset": -1}, "at least 0"), ({"sort": "size"}, "must be one of"), ({"capabilities": ["audio"]}, "must be one of"),
                               ({"capabilities": "vision"}, "type array"), ({"match": 5}, "type string"), ({"nope": 1}, "unknown argument")]:
            assert expected in await refused(h, "list_sessions", **args)


async def test_history_from_an_older_version(paths):
    """A database without the profile column is upgraded, and its sessions still show."""
    write_settings(paths)
    write_profile(paths, "a-coder")
    await seed(paths, time.time())
    db = sqlite3.connect(paths.db_file)
    db.execute("ALTER TABLE sessions DROP COLUMN profile_json")
    db.commit()
    db.close()
    async with running(paths) as h:
        found = {s["profile_id"]: s for s in (await call(h, "list_sessions"))["sessions"]}
        assert set(found) == {"a-coder", "b-chat", "c-coder", "d-old"}
        assert found["a-coder"]["profile_details_from"] == "current profile" and found["a-coder"]["provider"] == "llama.cpp"
        assert found["b-chat"]["provider"] is None and "deleted" in found["b-chat"]["profile_details_from"]
        assert len((await h.client.get("/ui/api/history/sessions")).json()["sessions"]) == 5
        assert (await h.chat("a-coder")).status_code == 200
        assert (await call(h, "list_sessions", limit=1))["sessions"][0]["profile_details_from"] == "session"


# ------------------------------------------------------------------------ download links
@pytest.fixture
def one_log(paths):
    write_settings(paths)
    data = "".join(f"line {i}\n" for i in range(60_000)).encode()   # more than one chunk

    async def setup() -> bytes:
        await seed(paths, time.time())
        (paths.logs_dir / "000001-a-coder.log").write_bytes(data)
        return data
    return setup


async def test_download_link(paths, one_log):
    data = await one_log()
    async with running(paths) as h:
        link = await call(h, "get_log_link", session_id=1)
        base = str(h.client.base_url).rstrip("/")
        assert link["url"].startswith(base + "/mcp/logs/") and link["bytes"] == len(data) and link["expires_in_minutes"] == 10
        assert link["url"] in link["download"] and link["log_format"] == "text"
        get = h.client.get
        r = await get(link["url"])
        assert r.status_code == 200 and r.content == data and r.headers["content-length"] == str(len(data))
        r = await h.client.head(link["url"])
        assert r.status_code == 200 and r.content == b"" and r.headers["content-length"] == str(len(data)) and r.headers["accept-ranges"] == "bytes"
        etag, n = r.headers["etag"], len(data)
        for rng, (a, b) in {"bytes=0-9": (0, 10), "bytes=300000-": (300000, n), "bytes=-5": (n - 5, n), f"bytes=5-{n * 2}": (5, n)}.items():
            r = await get(link["url"], headers={"range": rng})
            assert r.status_code == 206 and r.content == data[a:b] and r.headers["content-range"] == f"bytes {a}-{b - 1}/{n}", rng
        r = await get(link["url"], headers={"range": f"bytes={n}-"})
        assert r.status_code == 416 and r.headers["content-range"] == f"bytes */{n}"
        assert (await get(link["url"], headers={"range": "bytes=5-", "if-range": '"other"'})).content == data
        assert (await get(link["url"], headers={"range": "bytes=5-", "if-range": etag})).content == data[5:]
        # a changed token, and a name that is not the link's own
        assert (await get(link["url"].replace("/mcp/logs/", "/mcp/logs/x"))).status_code == 410
        assert (await get(link["url"].replace("000001", "000002"))).status_code == 410
        assert (await get(f"{base}/mcp/logs/{link['url'].split('/')[-2]}/..%2F..%2Fconfig.yaml")).status_code in (404, 410)
        # formats
        assert (await call(h, "get_log_link", session_id=2))["log_format"] == "structured"
        assert (await call(h, "get_log_link", session_id=2, log_format="text"))["file"].endswith(".log")
        assert "no structured log" in await refused(h, "get_log_link", session_id=1, log_format="structured")
        assert "no longer kept" in await refused(h, "get_log_link", session_id=5)
        assert "no session with id 99" in await refused(h, "get_log_link", session_id=99)
        (paths.logs_dir / "000001-a-coder.log").unlink()
        assert (await get(link["url"])).status_code == 404


async def test_link_expiry_and_restart(paths, one_log, monkeypatch):
    data = await one_log()
    async with running(paths) as h:
        link = await call(h, "get_log_link", session_id=1)
        real = time.time
        with monkeypatch.context() as m:
            m.setattr(time, "time", lambda: real() + 9.9 * 60)
            assert (await h.client.get(link["url"])).status_code == 200
            m.setattr(time, "time", lambda: real() + 10.1 * 60)
            r = await h.client.get(link["url"])
            assert r.status_code == 410 and "get_log_link" in r.text
        # resuming with a new link after the first one expired
        new = await call(h, "get_log_link", session_id=1)
        assert new["url"] != link["url"]
        assert (await h.client.get(new["url"], headers={"range": "bytes=1000-"})).content == data[1000:]
        path = new["url"].removeprefix(str(h.client.base_url).rstrip("/"))
        write = {"mcp": {"download_link_minutes": 60}}
        await h.client.put("/ui/api/settings", json=write)
        assert (await call(h, "get_log_link", session_id=1))["expires_in_minutes"] == 60
    async with running(paths) as h:
        assert (await h.client.get(path)).status_code == 410


async def test_running_log_downloads_while_it_grows(paths):
    write_settings(paths)
    write_profile(paths, "one", "--log-every", "0.01")
    async with running(paths) as h:
        assert (await h.chat("one")).status_code == 200
        link = await call(h, "get_log_link", session_id=1)
        assert "still running" in link["note"]
        await asyncio.sleep(0.6)
        r = await h.client.get(link["url"])
        path = next(paths.logs_dir.iterdir())
        now = path.read_bytes()
        assert len(now) > link["bytes"] == len(r.content) and now.startswith(r.content)
        newer = await call(h, "get_log_link", session_id=1)   # continuing with a newer link adds the rest
        rest = await h.client.get(newer["url"], headers={"range": f"bytes={link['bytes']}-"})
        assert path.read_bytes().startswith(r.content + rest.content) and rest.content


async def test_links_use_the_address_the_agent_used(paths, one_log):
    await one_log()
    async with running(paths) as h:
        ask = {"name": "get_log_link", "arguments": {"session_id": 1}}
        assert (await rpc(h, "tools/call", ask, host="192.168.1.50:8090")).status_code == 403   # listening on this machine only
        h.core.settings.listen_host = "0.0.0.0"   # as if open to the network; the socket stays on loopback
        r = await rpc(h, "tools/call", ask, host="192.168.1.50:8090")
        assert r.json()["result"]["structuredContent"]["url"].startswith("http://192.168.1.50:8090/mcp/logs/")

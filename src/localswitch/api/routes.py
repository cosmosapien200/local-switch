"""JSON API and live streams for the web UI, under /ui/api."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

import orjson
import yaml
from fastapi import APIRouter, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import ValidationError

from .. import __version__
from ..config import Settings
from ..events import LogLine
from ..profiles import ID_RE, Check, Profile, check_profile, format_validation_error
from ..store.logs import LEVELS, log_files, logs_size, read_jsonl_file, read_log_file
from ..supervisor.supervisor import LocalSwitchError

if TYPE_CHECKING:
    from ..app import Core

router = APIRouter(prefix="/ui/api")


def core_of(request: Request) -> "Core":
    return request.app.state.core


def ok(data: Any, status: int = 200) -> Response:
    return Response(orjson.dumps(data, option=orjson.OPT_NON_STR_KEYS), status_code=status, media_type="application/json")


def err(status: int, message: str, **extra: Any) -> Response:
    return ok({"error": message, **extra}, status)


async def body_json(request: Request) -> Any:
    try:
        return orjson.loads(await request.body())
    except orjson.JSONDecodeError:
        return None


def require_json(request: Request) -> Response | None:
    """State-changing calls must be JSON: browsers can't send that cross-site without a CORS preflight."""
    ctype = request.headers.get("content-type", "")
    if not ctype.startswith("application/json"):
        return err(415, "content-type must be application/json")
    return None


# ------------------------------------------------------------------------ status
def lan_urls(settings: Settings) -> list[str]:
    """Addresses other machines can use, when the app listens on every interface (0.0.0.0 / ::)."""
    if settings.listen_host not in ("0.0.0.0", "::", ""):
        return []
    import ipaddress
    import socket

    import psutil
    urls = []
    stats = psutil.net_if_stats()
    for name, addrs in psutil.net_if_addrs().items():
        if name in stats and not stats[name].isup:
            continue
        for a in addrs:
            if a.family != socket.AF_INET:
                continue
            ip = ipaddress.ip_address(a.address)
            if ip.is_loopback or ip.is_link_local:
                continue
            urls.append(f"http://{a.address}:{settings.listen_port}")
    return sorted(set(urls))


@router.get("/status")
async def status(request: Request) -> Response:
    core = core_of(request)
    sup = core.supervisor.status()
    return ok({
        "version": __version__,
        "supervisor": sup,
        "profiles": [{"id": p.id, "name": p.name, "provider": p.provider} for p in core.profiles.values()],
        "favourites": [p for p in core.settings.favourites if p in core.profiles],
        "profile_errors": core.profile_errors,
        "settings_error": core.settings_error,
        "base_url": core.settings.base_url,
        "mcp_path": "/mcp",
        "can_quit": core.request_quit is not None,
        "lan_urls": lan_urls(core.settings),
        "gpu": {"available": bool(core.gpu and core.gpu.available), "error": core.gpu.error if core.gpu else "disabled"},
        "tray": {"available": core.tray_available, "note": core.tray_note},
        "warnings": core.warnings[-10:],
        "paths": {"config": str(core.paths.config_file), "profiles": str(core.paths.profiles_dir),
                  "data": str(core.paths.data_dir)},
    })


# ------------------------------------------------------------------------ control
@router.post("/swap")
async def swap(request: Request) -> Response:
    if (bad := require_json(request)) is not None:
        return bad
    body = await body_json(request)
    pid = body.get("id") if isinstance(body, dict) else None
    if not isinstance(pid, str):
        return err(400, "'id' is required")
    try:
        core_of(request).supervisor.swap_to(pid)
    except LocalSwitchError as e:
        return err(e.status, e.message)
    return ok({"ok": True}, 202)


@router.post("/stop")
async def stop(request: Request) -> Response:
    if (bad := require_json(request)) is not None:
        return bad
    core_of(request).supervisor.stop()
    return ok({"ok": True}, 202)


@router.post("/quit")
async def quit_app(request: Request) -> Response:
    """Quit Local Switch, for desktops without a tray."""
    if (bad := require_json(request)) is not None:
        return bad
    core = core_of(request)
    if core.request_quit is None:
        return err(503, "this instance cannot be quit from here")
    core.request_quit()
    return ok({"ok": True}, 202)


# ------------------------------------------------------------------------ profiles
def profile_view(core: "Core", p: Profile) -> dict:
    others = {k: v for k, v in core.profiles.items() if k != p.id}
    c = check_profile(p, others, core.settings.listen_port)
    return {"profile": p.model_dump(), "yaml": p.to_yaml(), "warnings": c.warnings, "errors": c.errors,
            "health_url": p.health_url, "argv": p.argv(), "mtime": core.profile_mtime(p.id)}


@router.get("/profiles")
async def profiles(request: Request) -> Response:
    core = core_of(request)
    core.reload_profiles()
    return ok({"profiles": [profile_view(core, p) for p in core.profiles.values()], "errors": core.profile_errors,
               "dir": str(core.paths.profiles_dir)})


def parse_profile(body: Any) -> tuple[Profile | None, str | None]:
    if not isinstance(body, dict):
        return None, "body must be a JSON object"
    if "yaml" in body:
        try:
            raw = yaml.safe_load(body["yaml"] or "")
        except yaml.YAMLError as e:
            return None, f"YAML error: {e}"
        if not isinstance(raw, dict):
            return None, "the YAML must be a mapping of fields"
    else:
        raw = body.get("profile")
        if not isinstance(raw, dict):
            return None, "'profile' or 'yaml' is required"
        raw = {k: v for k, v in raw.items() if v not in (None, "")}
    try:
        return Profile.model_validate(raw), None
    except ValidationError as e:
        return None, format_validation_error(e)


@router.post("/profiles/validate")
async def validate_profile(request: Request) -> Response:
    if (bad := require_json(request)) is not None:
        return bad
    core = core_of(request)
    body = await body_json(request)
    p, error = parse_profile(body)
    if p is None:
        return ok({"ok": False, "errors": [error], "warnings": []})
    original = body.get("original_id") if isinstance(body, dict) else None
    others = {k: v for k, v in core.profiles.items() if k not in (p.id if original is None else original,)}
    if original is not None and p.id != original and p.id in core.profiles:
        others[p.id] = core.profiles[p.id]
    c = check_profile(p, others, core.settings.listen_port)
    return ok({"ok": c.ok, "errors": c.errors, "warnings": c.warnings, "yaml": p.to_yaml(), "profile": p.model_dump()})


def check_new_profile(core: "Core", p: Profile, existing: str | None) -> Check:
    """Check a profile about to be saved as new (existing=None) or over the profile `existing`."""
    return check_profile(p, {k: v for k, v in core.profiles.items() if k != existing}, core.settings.listen_port)


def apply_profile(core: "Core", p: Profile, existing: str | None) -> tuple[int, dict]:
    """Check and save a profile, renaming `existing` when the id differs. Returns (HTTP status, body)."""
    c = check_new_profile(core, p, existing)
    if not c.ok:
        return 422, {"error": "; ".join(c.errors), "errors": c.errors, "warnings": c.warnings}
    sup = core.supervisor
    if existing is not None and p.id != existing and sup.state_profile_id == existing and sup.state.value != "idle":
        return 409, {"error": "stop the profile before renaming it"}
    try:
        core.profile_store.save(p, original_id=existing)
    except OSError as e:
        return 500, {"error": f"could not save: {e}"}
    core.reload_profiles()
    if existing is not None and p.id != existing:
        core.set_favourite(existing, True, renamed_to=p.id)
    return 200, {"ok": True, "id": p.id, "warnings": c.warnings,
                 "note": "changes apply the next time this profile loads" if sup.state_profile_id == p.id else ""}


@router.put("/profiles/{profile_id}")
async def put_profile(profile_id: str, request: Request) -> Response:
    """Create (profile_id = 'new') or update a profile; the id inside the body may rename it."""
    if (bad := require_json(request)) is not None:
        return bad
    core = core_of(request)
    body = await body_json(request)
    p, error = parse_profile(body)
    if p is None:
        return err(422, error or "invalid profile", errors=[error])
    creating = profile_id == "new"
    if not creating and profile_id not in core.profiles:
        return err(404, f"no profile named '{profile_id}'")
    status, data = apply_profile(core, p, None if creating else profile_id)
    return ok(data, status)


@router.put("/profiles/{profile_id}/favourite")
async def put_favourite(profile_id: str, request: Request) -> Response:
    if (bad := require_json(request)) is not None:
        return bad
    core = core_of(request)
    if profile_id not in core.profiles:
        return err(404, f"no profile named '{profile_id}'")
    body = await body_json(request)
    if not isinstance(body, dict) or not isinstance(body.get("favourite"), bool):
        return err(400, "'favourite' (true/false) is required")
    try:
        core.set_favourite(profile_id, body["favourite"])
    except OSError as e:
        return err(500, f"could not save: {e}")
    return ok({"ok": True, "favourite": body["favourite"]})


@router.delete("/profiles/{profile_id}")
async def delete_profile(profile_id: str, request: Request) -> Response:
    core = core_of(request)
    if not ID_RE.fullmatch(profile_id) or (
            profile_id not in core.profiles and not core.profile_store.path_for(profile_id).exists()):
        return err(404, f"no profile named '{profile_id}'")
    sup = core.supervisor
    if sup.state_profile_id == profile_id and sup.state.value in ("ready", "loading", "draining", "stopping"):
        return err(409, "this profile is running; stop it first")
    core.profile_store.delete(profile_id)
    core.reload_profiles()
    core.set_favourite(profile_id, False)
    return ok({"ok": True})


# ------------------------------------------------------------------------ settings
@router.get("/settings")
async def get_settings(request: Request) -> Response:
    core = core_of(request)
    return ok({"settings": core.settings.model_dump(mode="json"), "error": core.settings_error,
               "path": str(core.paths.config_file)})


def apply_settings(core: "Core", changes: dict) -> tuple[int, dict]:
    """Merge changes into the settings and save them. Returns (HTTP status, body)."""
    merged = core.settings.model_dump(mode="json")
    for k, v in changes.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = {**merged[k], **v}
        else:
            merged[k] = v
    try:
        new = Settings.model_validate(merged)
    except ValidationError as e:
        return 422, {"error": format_validation_error(e)}
    sp = new.startup_profile
    if sp not in ("none", "last") and sp not in core.profiles:
        return 422, {"error": f"startup_profile: no profile named '{sp}'"}
    restart_needed = (new.listen_host, new.listen_port) != (core.settings.listen_host, core.settings.listen_port)
    try:
        core.save_settings(new)
    except OSError as e:
        return 500, {"error": f"could not save: {e}"}
    return 200, {"ok": True, "restart_needed": restart_needed}


@router.put("/settings")
async def put_settings(request: Request) -> Response:
    if (bad := require_json(request)) is not None:
        return bad
    core = core_of(request)
    body = await body_json(request)
    if not isinstance(body, dict):
        return err(400, "body must be a JSON object")
    status, data = apply_settings(core, body)
    return ok(data, status)


@router.get("/autostart")
async def get_autostart(request: Request) -> Response:
    from ..autostart import autostart_status
    return ok(autostart_status())


@router.put("/autostart")
async def put_autostart(request: Request) -> Response:
    if (bad := require_json(request)) is not None:
        return bad
    from ..autostart import disable_autostart, enable_autostart
    body = await body_json(request)
    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
        return err(400, "'enabled' (true/false) is required")
    try:
        path = await asyncio.to_thread(enable_autostart if body["enabled"] else disable_autostart)
    except OSError as e:
        return err(500, str(e))
    return ok({"ok": True, "enabled": body["enabled"], "path": str(path)})


# ------------------------------------------------------------------------ live data
@router.get("/live")
async def live(request: Request) -> Response:
    core = core_of(request)
    snap = core.live.snapshot()
    snap["status"] = core.supervisor.status()
    return ok(snap)


@router.get("/logs/current")
async def logs_current(request: Request, n: int = 2000) -> Response:
    core = core_of(request)
    return ok({"session_id": core.ring.session_id, "lines": [l.to_dict() for l in core.ring.tail(max(0, min(n, 5000)))]})


def _sse(event: str, data: Any) -> bytes:
    return b"event: " + event.encode() + b"\ndata: " + orjson.dumps(data, option=orjson.OPT_NON_STR_KEYS) + b"\n\n"


@router.get("/events")
async def events(request: Request) -> StreamingResponse:
    """State, request, sample, profile and warning events. Log lines go to /logs/stream."""
    core = core_of(request)
    sub = core.bus.subscribe(types={"StateChanged", "SwapStarted", "LoadFinished", "EngineStopped", "Warning",
                                    "RequestFinished", "ResourceSample", "ProfilesChanged", "SettingsChanged", "ShuttingDown"}, maxsize=500)

    async def gen():
        try:
            yield _sse("hello", {"status": core.supervisor.status()})
            while True:
                try:
                    ev = await asyncio.wait_for(sub.get(), 15)
                except asyncio.TimeoutError:
                    yield b": keepalive\n\n"
                    continue
                yield _sse(ev.type, ev.to_dict())
        finally:
            sub.close()

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"cache-control": "no-cache", "x-accel-buffering": "no"})


@router.get("/logs/stream")
async def logs_stream(request: Request, level: str = "", q: str = "") -> StreamingResponse:
    core = core_of(request)
    min_rank = LEVELS.index(level) if level in LEVELS else 0
    ql = q.lower()
    sub = core.bus.subscribe(types={"LogLine"}, maxsize=5000)

    async def gen():
        try:
            yield b": connected\n\n"
            while True:
                try:
                    ev = await asyncio.wait_for(sub.get(), 15)
                except asyncio.TimeoutError:
                    yield b": keepalive\n\n"
                    continue
                assert isinstance(ev, LogLine)
                if LEVELS.index(ev.level) < min_rank or (ql and ql not in ev.line.lower()):
                    continue
                yield _sse("log", {"ts": ev.ts, "session_id": ev.session_id, "stream": ev.stream, "level": ev.level, "line": ev.line})
        finally:
            sub.close()

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"cache-control": "no-cache", "x-accel-buffering": "no"})


# ------------------------------------------------------------------------ history
@router.get("/history/profiles")
async def history_profiles(request: Request, days: float = 30) -> Response:
    core = core_of(request)
    stats = await core.store.profile_stats(max(0.01, min(days, 3650)))
    for s in stats:
        s["name"] = core.profile_name(s["profile_id"])
        s["exists"] = s["profile_id"] in core.profiles
    return ok({"days": days, "profiles": stats})


@router.get("/history/tokens")
async def history_tokens(request: Request, days: int = 30) -> Response:
    core = core_of(request)
    return ok({"days": days, "rows": await core.store.tokens_per_day(max(1, min(days, 3650)))})


@router.get("/history/sessions")
async def history_sessions(request: Request, profile: str = "", limit: int = 50, before: float | None = None) -> Response:
    core = core_of(request)
    rows = await core.store.sessions(profile or None, limit, before)
    for r in rows:
        r["name"] = core.profile_name(r["profile_id"])
        r["logs"] = sorted(log_files(r["log_file"])) if r.get("log_file") else []
        r["has_log"] = bool(r["logs"])
    return ok({"sessions": rows})


@router.get("/history/logs")
async def history_logs(request: Request) -> Response:
    """Disk space taken by the engine logs of all kept sessions."""
    return ok(await asyncio.to_thread(logs_size, core_of(request).paths.logs_dir))


@router.get("/history/requests")
async def history_requests(request: Request, limit: int = 100, profile: str = "") -> Response:
    core = core_of(request)
    return ok({"requests": await core.store.recent_requests(max(1, min(limit, 1000)), profile or None)})


@router.get("/sessions/{session_id}")
async def session_detail(session_id: int, request: Request) -> Response:
    core = core_of(request)
    s = await core.store.session(session_id)
    if s is None:
        return err(404, "no such session")
    s["name"] = core.profile_name(s["profile_id"])
    s["samples"] = await core.store.session_samples(session_id)
    return ok(s)


def session_logs(core: "Core", session: dict) -> dict[str, Path]:
    """A session's existing log files by kind. Only ever files inside our own logs directory."""
    path = session.get("log_file")
    if not path and core.supervisor.session_id == session["id"] and core.supervisor._session_log_path:
        path = str(core.supervisor._session_log_path)
    logs_dir = core.paths.logs_dir.resolve()
    files = {k: p.resolve() for k, p in (log_files(path) if path else {}).items()}
    return {k: p for k, p in files.items() if logs_dir in p.parents}


@router.get("/sessions/{session_id}/log")
async def session_log(session_id: int, request: Request, q: str = "", level: str = "", offset: int = 0,
                      limit: int = 2000, tail: bool = True, kind: str = "", type: str = "") -> Response:
    """One session's log. kind: 'text' or 'structured' (default: the text log when there is one)."""
    core = core_of(request)
    s = await core.store.session(session_id)
    if s is None:
        return err(404, "no such session")
    files = session_logs(core, s)
    if not files:
        return err(404, "the log of this session is no longer kept")
    if kind not in files:
        kind = "text" if "text" in files else "structured"
    real = files[kind]
    page = (max(0, offset), max(1, min(limit, 20000)), tail)
    if kind == "structured":
        data = await asyncio.to_thread(read_jsonl_file, real, q, level, type, *page)
    else:
        data = await asyncio.to_thread(read_log_file, real, q, level, *page)
    data.update(session=s, kind=kind, kinds=sorted(files))
    return ok(data)

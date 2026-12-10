"""Client-facing endpoints: OpenAI (/v1) and Ollama (/api)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import orjson
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from ..supervisor.supervisor import State, LocalSwitchError
from .forward import OpenAIAdapter, ProxyCall, openai_error_body
from .video import VideoError, expand_videos, video_parts
from .ollama import OLLAMA_VERSION, OllamaChatAdapter, now_iso, ps_entry, show_entry, tag_entry

if TYPE_CHECKING:
    from ..app import Core

router = APIRouter()


def core_of(request: Request) -> "Core":
    return request.app.state.core


def oai_error(status: int, code: str, message: str) -> Response:
    return Response(openai_error_body(code, message), status_code=status, media_type="application/json")


def ollama_error(status: int, message: str) -> Response:
    return Response(orjson.dumps({"error": message}), status_code=status, media_type="application/json")


async def _json_body(request: Request) -> dict | None:
    try:
        body = orjson.loads(await request.body())
    except orjson.JSONDecodeError:
        return None
    return body if isinstance(body, dict) else None


def resolve(core: "Core", name: Any) -> str | None:
    if not isinstance(name, str) or not name:
        return None
    profiles = core.profiles
    if name in profiles:
        return name
    if name.endswith(":latest") and name[: -len(":latest")] in profiles:
        return name[: -len(":latest")]
    return None


# ------------------------------------------------------------------------ root
@router.get("/", include_in_schema=False)
async def root() -> Response:
    return PlainTextResponse("Local Switch is running. Web UI: /ui  OpenAI API: /v1  Ollama API: /api\n")


@router.head("/", include_in_schema=False)
async def root_head() -> Response:
    return Response(status_code=200)


# ------------------------------------------------------------------------ OpenAI
@router.get("/v1/models")
async def v1_models(request: Request) -> Response:
    core = core_of(request)
    data = []
    st = core.supervisor.status()
    for p in core.profiles.values():
        data.append({
            "id": p.id,
            "object": "model",
            "created": int(core.profile_mtime(p.id)),
            "owned_by": "localswitch",
            "localswitch": {"name": p.name, "provider": p.provider,
                           "state": st["state"] if st["profile_id"] == p.id else "unloaded",
                           "context": p.context},
        })
    return JSONResponse({"object": "list", "data": data})


@router.get("/v1/models/{model_id}")
async def v1_model(model_id: str, request: Request) -> Response:
    core = core_of(request)
    pid = resolve(core, model_id)
    if pid is None:
        return oai_error(404, "model_not_found", f"no profile named '{model_id}'")
    return JSONResponse({"id": pid, "object": "model", "created": int(core.profile_mtime(pid)), "owned_by": "localswitch"})


async def _openai_call(request: Request, upstream_path: str, endpoint_name: str) -> Response | ProxyCall:
    core = core_of(request)
    body = await _json_body(request)
    if body is None:
        return oai_error(400, "invalid_request", "request body must be a JSON object")
    model = body.get("model")
    if not isinstance(model, str) or not model:
        return oai_error(400, "invalid_request", "'model' is required")
    pid = resolve(core, model)
    if pid is None:
        return oai_error(404, "model_not_found", f"no profile named '{model}'. Available: {', '.join(core.profiles) or 'none'}")
    if video_parts(body.get("messages")):
        profile = core.profiles.get(pid)
        if not (profile and profile.video):
            return oai_error(400, "invalid_request", f"profile '{pid}' does not take video (set 'video: true' on a vision profile)")
        try:
            body = {**body, "messages": await expand_videos(body["messages"])}
        except VideoError as e:
            return oai_error(400, "invalid_request", str(e))
    adapter = OpenAIAdapter(body, upstream_path, core.settings.inject_usage)
    return ProxyCall(supervisor=core.supervisor, client=core.http, bus=core.bus, profile_id=pid, adapter=adapter,
                     endpoint_name=endpoint_name, auth_header=request.headers.get("authorization"))


@router.post("/v1/chat/completions")
async def v1_chat(request: Request):
    return await _openai_call(request, "/chat/completions", "chat")


@router.post("/v1/completions")
async def v1_completions(request: Request):
    return await _openai_call(request, "/completions", "completions")


@router.api_route("/v1/{rest:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"], include_in_schema=False)
async def v1_other(rest: str) -> Response:
    return oai_error(404, "not_found", f"/v1/{rest} is not supported by Local Switch (only /v1/models, /v1/chat/completions, /v1/completions)")


# ------------------------------------------------------------------------ Ollama
@router.get("/api/version")
async def api_version() -> Response:
    return JSONResponse({"version": OLLAMA_VERSION})


@router.get("/api/tags")
async def api_tags(request: Request) -> Response:
    core = core_of(request)
    models = [tag_entry(p, core.profile_mtime(p.id)) for p in core.profiles.values()]
    return JSONResponse({"models": models})


@router.post("/api/show")
async def api_show(request: Request) -> Response:
    core = core_of(request)
    body = await _json_body(request)
    if body is None:
        return ollama_error(400, "request body must be a JSON object")
    name = body.get("model") or body.get("name")
    pid = resolve(core, name)
    if pid is None:
        return ollama_error(404, f"model '{name}' not found")
    return JSONResponse(show_entry(core.profiles[pid], core.profile_mtime(pid)))


@router.get("/api/ps")
async def api_ps(request: Request) -> Response:
    core = core_of(request)
    sup = core.supervisor
    models = []
    if sup.state == State.READY and sup.current is not None:
        vram = core.live.last_vram()
        models.append(ps_entry(sup.current, sup.state_since, vram))
    return JSONResponse({"models": models})


def _is_load_only(body: dict, generate: bool) -> bool:
    if generate:
        return not body.get("prompt") and not body.get("images")
    return not body.get("messages")


async def _ollama_call(request: Request, generate: bool):
    core = core_of(request)
    body = await _json_body(request)
    if body is None:
        return ollama_error(400, "request body must be a JSON object")
    name = body.get("model") or body.get("name")
    if not name:
        return ollama_error(400, "model is required")
    pid = resolve(core, name)
    if pid is None:
        return ollama_error(404, f"model '{name}' not found")

    if _is_load_only(body, generate):
        # Ollama semantics: an empty request loads the model; keep_alive 0 unloads it.
        base: dict[str, Any] = {"model": name, "created_at": now_iso()}
        if generate:
            base["response"] = ""
        else:
            base["message"] = {"role": "assistant", "content": ""}
        if body.get("keep_alive") in (0, "0", "0s", "0m"):
            sup = core.supervisor
            if sup.state_profile_id == pid and sup.state in (State.READY, State.LOADING, State.CRASHED):
                sup.stop()
            return JSONResponse({**base, "done": True, "done_reason": "unload"})
        t0 = time.monotonic()
        try:
            async with core.supervisor.lease(pid):
                pass
        except LocalSwitchError as e:
            return ollama_error(e.status, e.message)
        return JSONResponse({**base, "done": True, "done_reason": "load", "load_duration": int((time.monotonic() - t0) * 1e9)})

    adapter = OllamaChatAdapter(body, generate=generate)
    return ProxyCall(supervisor=core.supervisor, client=core.http, bus=core.bus, profile_id=pid, adapter=adapter,
                     endpoint_name="ollama-generate" if generate else "ollama-chat",
                     auth_header=request.headers.get("authorization"))


@router.post("/api/chat")
async def api_chat(request: Request):
    return await _ollama_call(request, generate=False)


@router.post("/api/generate")
async def api_generate(request: Request):
    return await _ollama_call(request, generate=True)


@router.api_route("/api/{op}", methods=["GET", "POST", "PUT", "DELETE", "HEAD"], include_in_schema=False)
async def api_unsupported(op: str) -> Response:
    return ollama_error(501, f"/api/{op} is not supported by Local Switch: models are managed as profiles in its web UI")

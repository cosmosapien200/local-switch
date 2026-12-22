"""MCP server at /mcp, so coding agents can view and create profiles.

Streamable HTTP transport, stateless: each POST carries JSON-RPC and is answered with plain JSON. There are no
sessions and no server-initiated messages, so GET (the event stream) and DELETE (end of session) answer 405.

Nothing here loads, stops or deletes a profile: an agent adding a profile must not interrupt a running model.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable

import orjson
from fastapi import APIRouter, Request
from fastapi.responses import Response

from .. import __version__
from ..config import NotificationSettings, RetentionSettings, Settings
from ..profiles import Profile
from .routes import apply_profile, apply_settings, check_new_profile, core_of, parse_profile, profile_view, require_json

if TYPE_CHECKING:
    from ..app import Core

log = logging.getLogger(__name__)
router = APIRouter()

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")   # newest first
INSTRUCTIONS = (
    "Local Switch runs one local LLM server at a time. Each profile is a launch command plus the endpoint it serves on, "
    "and appears to clients as a model. Before creating a profile, call list_profiles and get_profile on a similar one "
    "and follow its conventions (port, script style, naming). If the command is a script, write the script first: "
    "create_profile only stores the profile. Creating or changing a profile never loads it or stops the running model."
)

# Settings an agent may change. Network exposure (listen address, port, allowed origins) stays with the user.
NETWORK_SETTINGS = {"listen_host", "listen_port", "allowed_origins"}
EDITABLE_SETTINGS = [k for k in Settings.model_fields if k not in NETWORK_SETTINGS]


class ToolError(Exception):
    """Shown to the agent as a failed tool call, so it can correct itself."""


# ------------------------------------------------------------------------ schemas
PROFILE_FIELDS: dict[str, dict] = {
    "id": {"type": "string", "maxLength": 64, "pattern": "^[a-z0-9]+(-[a-z0-9]+)*$",
           "description": "Model name clients use: lowercase letters, digits and single dashes, e.g. qwen-coder-128k."},
    "name": {"type": "string", "maxLength": 200, "description": "Display name, e.g. 'Qwen Coder · llama.cpp · 128k'."},
    "provider": {"type": "string", "enum": ["llama.cpp", "strata"], "description": "The engine the command starts."},
    "command": {"type": "string", "description": "Bash command, or the path of a script, that starts the server in the foreground. "
                                                 "Paths must exist on the Local Switch machine."},
    "endpoint": {"type": "string", "description": "OpenAI base URL the started server listens on, e.g. http://127.0.0.1:8189/v1. "
                                                  "Must match the command's host and port. Profiles may share a port."},
    "context": {"type": "integer", "minimum": 1, "description": "Context length in tokens, reported to clients. Match the command."},
    "tools": {"type": "boolean", "description": "The model supports tool calling (default true)."},
    "vision": {"type": "boolean", "description": "The server accepts images (default false)."},
    "video": {"type": "boolean", "description": "Accept video by turning it into frames; needs vision (default false)."},
    "load_timeout_s": {"type": "number", "exclusiveMinimum": 0, "description": "Seconds the server may take to become ready (default 600)."},
    "health": {"type": "string", "description": "Health URL, only if not the default (/health for llama.cpp, /v1/models for Strata)."},
    "upstream_model": {"type": "string", "description": "Model name the server expects, only if not the first one it lists."},
}
DRY_RUN = {"type": "boolean", "description": "Only check the profile and return errors and warnings; save nothing."}


def _object(properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": properties, "required": required or [], "additionalProperties": False}


def _nullable(schema: dict) -> dict:
    return {**schema, "type": [schema["type"], "null"]}


# ------------------------------------------------------------------------ tools
def _known(core: "Core", args: dict) -> Profile:
    pid = args.get("id")
    core.reload_profiles()
    p = core.profiles.get(pid) if isinstance(pid, str) else None
    if p is None:
        raise ToolError(f"no profile with id {pid!r}. Existing ids: {', '.join(core.profiles) or 'none'}")
    return p


def _state(core: "Core", pid: str) -> str:
    sup = core.supervisor
    return sup.state.value if sup.state_profile_id == pid else "idle"


def list_profiles(core: "Core", args: dict) -> dict:
    core.reload_profiles()
    return {"profiles": [{"id": p.id, "name": p.name, "provider": p.provider, "endpoint": p.endpoint, "context": p.context,
                          "tools": p.tools, "vision": p.vision, "video": p.video, "state": _state(core, p.id),
                          "favourite": p.id in core.settings.favourites} for p in core.profiles.values()],
            "unreadable_files": core.profile_errors}


def get_profile(core: "Core", args: dict) -> dict:
    p = _known(core, args)
    v = profile_view(core, p)
    return {"profile": v["profile"], "yaml": v["yaml"], "file": str(core.profile_store.path_for(p.id)), "state": _state(core, p.id),
            "errors": v["errors"], "warnings": v["warnings"]}


def _save(core: "Core", raw: dict, existing: str | None, dry_run: bool) -> dict:
    p, error = parse_profile({"profile": raw})
    if p is None:
        raise ToolError(error or "invalid profile")
    path = core.profile_store.path_for(p.id)
    if existing is None and path.exists():   # a file that could not be read, so it is not in the list
        raise ToolError(f"{path} already exists but could not be read; the user should fix or remove it, or pick another id")
    if dry_run:
        c = check_new_profile(core, p, existing)
        return {"ok": c.ok, "saved": False, "errors": c.errors, "warnings": c.warnings, "yaml": p.to_yaml()}
    status, data = apply_profile(core, p, existing)
    if status != 200:
        raise ToolError(data["error"])
    return {**data, "saved": True, "file": str(core.profile_store.path_for(p.id)), "yaml": p.to_yaml()}


def create_profile(core: "Core", args: dict) -> dict:
    core.reload_profiles()
    raw = dict(args)
    dry_run = bool(raw.pop("dry_run", False))
    pid = raw.get("id")
    if pid in core.profiles:
        raise ToolError(f"a profile with id '{pid}' already exists; pick another id, or use update_profile to change it")
    return _save(core, raw, None, dry_run)


def update_profile(core: "Core", args: dict) -> dict:
    p = _known(core, args)
    changes = {k: v for k, v in args.items() if k not in ("id", "dry_run")}
    if not changes:
        raise ToolError("give at least one field to change")
    raw = {**p.model_dump(exclude_none=True), **changes}
    # null removes a field, which brings back its default
    return _save(core, {k: v for k, v in raw.items() if v is not None}, p.id, bool(args.get("dry_run", False)))


def get_settings(core: "Core", args: dict) -> dict:
    return {"settings": core.settings.model_dump(mode="json"), "editable": EDITABLE_SETTINGS, "error": core.settings_error}


def update_settings(core: "Core", args: dict) -> dict:
    changes = args["settings"]
    if not changes:
        raise ToolError("give at least one setting to change")
    for key, model in (("notifications", NotificationSettings), ("retention", RetentionSettings)):
        value = changes.get(key)
        if key in changes and (not isinstance(value, dict) or set(value) - set(model.model_fields)):
            raise ToolError(f"{key} must be an object with only these fields: {', '.join(model.model_fields)}")
    bad = [k for k in changes if k not in EDITABLE_SETTINGS]
    if bad:
        raise ToolError(f"cannot change {', '.join(bad)} here. Editable: {', '.join(EDITABLE_SETTINGS)}. "
                        "Network settings are changed by the user on the Settings page.")
    status, data = apply_settings(core, changes)
    if status != 200:
        raise ToolError(data["error"])
    return {"ok": True, "settings": core.settings.model_dump(mode="json")}


def _tool(fn: Callable[["Core", dict], dict], title: str, description: str, schema: dict, **hints: bool) -> tuple[str, tuple]:
    spec = {"name": fn.__name__, "title": title, "description": description, "inputSchema": schema,
            "annotations": {"title": title, "openWorldHint": False, **hints}}
    return fn.__name__, (fn, spec)


_ID = {"id": {"type": "string", "description": "Profile id, from list_profiles."}}
TOOLS: dict[str, tuple[Callable, dict]] = dict([
    _tool(list_profiles, "List profiles", "List every profile with its engine, endpoint, context length, capabilities and state.",
          _object({}), readOnlyHint=True),
    _tool(get_profile, "View a profile", "Show one profile in full, including its launch command and any problems found with it.",
          _object(_ID, ["id"]), readOnlyHint=True),
    _tool(create_profile, "Create a profile",
          "Create a profile from a launch command and the endpoint it serves on. It is checked first (id free, script exists, port allowed) "
          "and then listed as a model at once. It is not loaded. Use dry_run to check without saving.",
          _object({**PROFILE_FIELDS, "dry_run": DRY_RUN}, ["id", "name", "provider", "command", "endpoint"]),
          readOnlyHint=False, destructiveHint=False, idempotentHint=False),
    _tool(update_profile, "Change a profile",
          "Change fields of an existing profile; fields left out stay as they are and null resets one to its default. "
          "A running profile keeps running and uses the change the next time it loads.",
          _object({**_ID, **{k: _nullable(v) if k not in ("name", "provider", "command", "endpoint") else v
                             for k, v in PROFILE_FIELDS.items() if k != "id"}, "dry_run": DRY_RUN}, ["id"]),
          readOnlyHint=False, destructiveHint=True, idempotentHint=True),
    _tool(get_settings, "View settings", "Show Local Switch's settings and which of them update_settings can change.",
          _object({}), readOnlyHint=True),
    _tool(update_settings, "Change settings",
          "Change Local Switch settings. Only do this when the user asked for it. Network settings cannot be changed here.",
          _object({"settings": {"type": "object", "description": f"Settings to change, as returned by get_settings: {', '.join(EDITABLE_SETTINGS)}. "
                                                                 "Settings left out stay as they are."}}, ["settings"]),
          readOnlyHint=False, destructiveHint=True, idempotentHint=True),
])


def _check_args(schema: dict, args: Any) -> dict:
    if not isinstance(args, dict):
        raise ToolError("arguments must be an object")
    known = schema["properties"]
    if unknown := [k for k in args if k not in known]:
        raise ToolError(f"unknown argument: {', '.join(unknown)}. Allowed: {', '.join(known) or 'none'}")
    if missing := [k for k in schema["required"] if k not in args]:
        raise ToolError(f"missing argument: {', '.join(missing)}")
    if not isinstance(args.get("settings", {}), dict):
        raise ToolError("settings must be an object")
    if not isinstance(args.get("dry_run", False), bool):
        raise ToolError("dry_run must be true or false")
    return args


def _call_tool(core: "Core", params: dict) -> dict:
    fn, spec = TOOLS[params["name"]]
    try:
        data = fn(core, _check_args(spec["inputSchema"], params.get("arguments") or {}))
    except ToolError as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    except Exception as e:
        log.exception("MCP tool %s failed", params["name"])
        return {"content": [{"type": "text", "text": f"internal error: {e}"}], "isError": True}
    return {"content": [{"type": "text", "text": orjson.dumps(data, option=orjson.OPT_INDENT_2).decode()}],
            "structuredContent": data, "isError": False}


# ------------------------------------------------------------------------ JSON-RPC
def _error(mid: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _handle(core: "Core", msg: Any) -> dict | None:
    """The answer to one message, or None for notifications and responses."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _error(None, -32600, "not a JSON-RPC 2.0 message")
    method, mid = msg.get("method"), msg.get("id")
    if method is None and ("result" in msg or "error" in msg):
        return None
    if not isinstance(method, str):
        return _error(mid, -32600, "'method' is required")
    if "id" not in msg:
        return None
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        return _error(mid, -32602, "'params' must be an object")

    if method == "initialize":
        wanted = params.get("protocolVersion")
        result: dict = {"protocolVersion": wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "local-switch", "title": "Local Switch", "version": __version__},
                        "instructions": INSTRUCTIONS}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [spec for _, spec in TOOLS.values()]}
    elif method == "tools/call":
        if params.get("name") not in TOOLS:
            return _error(mid, -32602, f"unknown tool: {params.get('name')}")
        result = _call_tool(core, params)
    else:
        return _error(mid, -32601, f"method not found: {method}")
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _json(data: Any, status: int = 200) -> Response:
    return Response(orjson.dumps(data), status_code=status, media_type="application/json")


@router.post("/mcp")
async def mcp(request: Request) -> Response:
    if (bad := require_json(request)) is not None:
        return bad
    version = request.headers.get("mcp-protocol-version")
    if version is not None and version not in PROTOCOL_VERSIONS:
        return _json(_error(None, -32600, f"unsupported MCP protocol version {version}"), 400)
    try:
        body = orjson.loads(await request.body())
    except orjson.JSONDecodeError:
        return _json(_error(None, -32700, "invalid JSON"), 400)
    core = core_of(request)
    if isinstance(body, list):   # batches: only in protocol 2025-03-26
        answers = [a for m in body if (a := _handle(core, m)) is not None] if body else _error(None, -32600, "empty batch")
    else:
        answers = _handle(core, body)
    if not answers:
        return Response(status_code=202)
    return _json(answers)


@router.api_route("/mcp", methods=["GET", "DELETE"], include_in_schema=False)
async def mcp_no_stream() -> Response:
    return Response("This is an MCP server (streamable HTTP). Add this address to your coding agent.\n", status_code=405,
                    media_type="text/plain", headers={"allow": "POST"})

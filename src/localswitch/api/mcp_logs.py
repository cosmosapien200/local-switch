"""MCP tools for finding engine logs: search the sessions that have them, then hand out a download link."""

from __future__ import annotations

import asyncio
import fnmatch
import re
import shlex
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

import orjson

from .routes import session_logs

if TYPE_CHECKING:
    from ..app import Core

CAPABILITIES = ("tools", "vision", "video")
ENDED_BY = ("running", "swap", "stop", "quit", "crash", "load_failed")
SORT_KEYS = ("started_at", "ran_s", "load_s", "requests", "tokens_in", "tokens_out", "log_bytes")
MATCH_FIELDS = ("id", "name", "command")
_AGO_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([mhdw])")
_UNIT_S = {"m": 60, "h": 3600, "d": 86400, "w": 604800}

_TIME = "ISO 8601 (e.g. 2026-12-23T04:00, local time unless it has an offset) or an age such as 30m, 24h, 7d."
SEARCH_SCHEMA: dict[str, dict] = {
    "match": {"type": "string", "description": "Text or wildcard pattern (* ? [abc]), ignoring case, looked for in the profile's id, name "
                                               "and command. Without wildcards it may appear anywhere."},
    "match_in": {"type": "array", "items": {"type": "string", "enum": list(MATCH_FIELDS)}, "description": "Only look in these fields."},
    "provider": {"type": "string", "enum": ["llama.cpp", "strata"]},
    "capabilities": {"type": "array", "items": {"type": "string", "enum": list(CAPABILITIES)}, "description": "The profile must have all of these."},
    "since": {"type": "string", "description": f"Sessions started at or after this time. {_TIME}"},
    "until": {"type": "string", "description": f"Sessions started at or before this time. {_TIME}"},
    "ended_by": {"type": "array", "items": {"type": "string", "enum": list(ENDED_BY)},
                 "description": "How the session ended, any of these; 'running' is the current one."},
    "log_format": {"type": "string", "enum": ["text", "structured"], "description": "Sessions that have a log in this format."},
    "include_without_logs": {"type": "boolean", "description": "Also list sessions whose log was already deleted (default false)."},
    "sort": {"type": "string", "enum": list(SORT_KEYS), "description": "Default started_at."},
    "order": {"type": "string", "enum": ["desc", "asc"], "description": "Default desc: newest or largest first."},
    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Default 20."},
    "offset": {"type": "integer", "minimum": 0, "description": "Skip this many, for the next page."},
}
LINK_SCHEMA: dict[str, dict] = {
    "session_id": {"type": "integer", "description": "The session's id, from list_sessions."},
    "log_format": {"type": "string", "enum": ["text", "structured"],
                   "description": "Default: structured when the session has it, otherwise text."},
}


def parse_time(value: str, now: float | None = None) -> float:
    """A timestamp from ISO 8601 or an age like '24h'. Raises ValueError."""
    if m := _AGO_RE.fullmatch(value.strip().lower()):
        return (time.time() if now is None else now) - float(m.group(1)) * _UNIT_S[m.group(2)]
    try:
        return datetime.fromisoformat(value.strip()).timestamp()
    except (ValueError, OverflowError, OSError):
        raise ValueError(f"cannot read the time {value!r}. Use {_TIME}") from None


def matcher(pattern: str):
    """Case-insensitive wildcard match; a pattern without wildcards may appear anywhere."""
    p = pattern.lower()
    if not any(c in p for c in "*?["):
        return lambda text: p in text.lower()
    rx = re.compile(fnmatch.translate(p), re.DOTALL)
    return lambda text: rx.match(text.lower()) is not None


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds") if ts else None


def _profile_of(core: "Core", row: dict) -> tuple[dict, str]:
    """The session's profile as it ran, or as it is now for sessions recorded before that was kept."""
    if row.get("profile_json"):
        try:
            return orjson.loads(row["profile_json"]), "session"
        except orjson.JSONDecodeError:
            pass
    p = core.profiles.get(row["profile_id"])
    return (p.model_dump(), "current profile") if p else ({}, "unknown: profile deleted")


def _describe(core: "Core", row: dict, now: float) -> dict:
    p, source = _profile_of(core, row)
    ready, ended = row["ready_at"], row["ended_at"]
    logs = {}
    for kind, path in session_logs(core, row).items():
        try:
            logs[kind] = {"file": path.name, "bytes": path.stat().st_size}
        except OSError:
            continue   # deleted meanwhile
    return {"session_id": row["id"], "profile_id": row["profile_id"], "profile_name": p.get("name"), "provider": p.get("provider"),
            "command": p.get("command"), "context": p.get("context"), "capabilities": [c for c in CAPABILITIES if p.get(c)],
            "profile_details_from": source,
            "started_at": row["started_at"], "ended_at": ended,
            "ended_by": (row["end_reason"] or "stop") if ended else "running", "exit_code": row["exit_code"],
            "load_s": round(ready - row["started_at"], 1) if ready else None, "ran_s": round((ended or now) - ready, 1) if ready else None,
            "requests": row["requests"], "tokens_in": row["tokens_in"], "tokens_out": row["tokens_out"],
            "logs": logs, "log_bytes": sum(l["bytes"] for l in logs.values())}


async def search(core: "Core", args: dict) -> dict:
    """Sessions matching every given filter. Raises ValueError on an unreadable time."""
    now = time.time()
    since = parse_time(args["since"], now) if args.get("since") else None
    until = parse_time(args["until"], now) if args.get("until") else None
    rows = await core.store.sessions_between(since, until)

    fields = args.get("match_in") or MATCH_FIELDS
    matches = matcher(args["match"]) if args.get("match") else None
    keys = {"id": "profile_id", "name": "profile_name", "command": "command"}

    def wanted(s: dict) -> bool:
        return ((matches is None or any(matches(s[keys[f]] or "") for f in fields))
                and args.get("provider") in (None, s["provider"])
                and set(args.get("capabilities") or ()) <= set(s["capabilities"])
                and (not args.get("ended_by") or s["ended_by"] in args["ended_by"])
                and (bool(s["logs"]) or args.get("include_without_logs", False))
                and (not args.get("log_format") or args["log_format"] in s["logs"]))

    def run() -> list[dict]:   # looks at every log file, so off the event loop
        return [s for r in rows if wanted(s := _describe(core, r, now))]

    found = await asyncio.to_thread(run)
    key = args.get("sort", "started_at")
    known, unknown = [s for s in found if s[key] is not None], [s for s in found if s[key] is None]
    found = sorted(known, key=lambda s: s[key], reverse=args.get("order", "desc") == "desc") + unknown
    offset, limit = args.get("offset", 0), args.get("limit", 20)
    page = found[offset:offset + limit]
    for s in page:
        s["started_at"], s["ended_at"] = _iso(s["started_at"]), _iso(s["ended_at"])
    return {"total": len(found), "offset": offset, "sessions": page}


async def make_link(core: "Core", args: dict, base_url: str) -> dict:
    """A temporary download link. Raises LookupError with a message for the agent."""
    sid = args["session_id"]
    row = await core.store.session(sid)
    if row is None:
        raise LookupError(f"no session with id {sid}; use list_sessions")
    files = session_logs(core, row)
    if not files:
        raise LookupError(f"the log of session {sid} is no longer kept")
    kind = args.get("log_format") or ("structured" if "structured" in files else "text")
    if kind not in files:
        raise LookupError(f"session {sid} has no {kind} log, only: {', '.join(files)}")
    minutes = core.settings.mcp.download_link_minutes
    try:
        link = core.downloads.create(files[kind], minutes)
    except OSError as e:
        raise LookupError(f"the log of session {sid} cannot be read: {e}") from None
    url = base_url.rstrip("/") + link.url_path
    result: dict[str, Any] = {
        "url": url, "file": link.path.name, "log_format": kind, "bytes": link.size,
        "expires_at": _iso(link.expires_at), "expires_in_minutes": minutes,
        "download": f"curl -f -C - -o {shlex.quote(link.path.name)} {shlex.quote(url)}",
        "note": "Run the same command again to resume a stopped download. After the link expires, get a new one and resume with that.",
    }
    if row["ended_at"] is None:
        result["note"] += " The session is still running: this link has the log up to now."
    return result

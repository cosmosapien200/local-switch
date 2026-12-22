"""Temporary links to log files, under /mcp/logs, for agents that download a log with curl.

A link holds an unguessable token and stops working when it expires or Local Switch restarts. It serves the file as it was
when the link was made: logs only grow, so a paused download (HTTP range request) of a running session continues with the
same bytes. A transfer already under way when the link expires is allowed to finish.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response, StreamingResponse

from .routes import core_of

router = APIRouter()

PREFIX = "/mcp/logs"
CHUNK = 256 * 1024
MEDIA_TYPES = {".log": "text/plain; charset=utf-8", ".jsonl": "application/x-ndjson"}
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


@dataclass(frozen=True)
class Link:
    token: str
    path: Path
    size: int
    expires_at: float

    @property
    def url_path(self) -> str:
        return f"{PREFIX}/{self.token}/{quote(self.path.name)}"

    @property
    def etag(self) -> str:
        return f'"{self.path.stem}-{self.size}"'


class DownloadLinks:
    """The links that are currently valid. Kept in memory only."""

    def __init__(self) -> None:
        self._links: dict[str, Link] = {}

    def create(self, path: Path, minutes: float) -> Link:
        now = time.time()
        self._links = {t: l for t, l in self._links.items() if l.expires_at > now}
        link = Link(secrets.token_urlsafe(24), path, path.stat().st_size, now + minutes * 60)
        self._links[link.token] = link
        return link

    def get(self, token: str) -> Link | None:
        link = self._links.get(token)
        return link if link is not None and link.expires_at > time.time() else None


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """(start, end) of a single byte range, end exclusive. None: send the whole file. Raises ValueError when out of bounds."""
    m = _RANGE_RE.fullmatch((header or "").strip())
    if not m or m.group(1) == m.group(2) == "":
        return None   # no range, or several at once: a server may ignore those
    first, last = m.groups()
    if first == "":
        start, end = max(0, size - int(last)), size
    else:
        start, end = int(first), min(size, int(last) + 1) if last else size
        if last and int(last) < start:
            return None
    if start >= size or start >= end:
        raise ValueError("range out of bounds")
    return start, end


def _read(fh: BinaryIO, length: int) -> Iterator[bytes]:
    with fh:
        while length > 0 and (chunk := fh.read(min(CHUNK, length))):
            length -= len(chunk)
            yield chunk


def _open_at(path: Path, start: int) -> BinaryIO:
    fh = open(path, "rb")
    fh.seek(start)
    return fh


@router.api_route(PREFIX + "/{token}/{name}", methods=["GET", "HEAD"])
async def download(token: str, name: str, request: Request) -> Response:
    link = core_of(request).downloads.get(token)
    if link is None or name != link.path.name:
        return PlainTextResponse("This link has expired. Ask for a new one with the get_log_link tool.\n", status_code=410)
    headers = {"accept-ranges": "bytes", "etag": link.etag, "cache-control": "no-store", "x-content-type-options": "nosniff",
               "content-disposition": f'attachment; filename="{link.path.name}"'}
    wanted = request.headers.get("range")
    if request.headers.get("if-range", link.etag) != link.etag:
        wanted = None
    try:
        part = parse_range(wanted, link.size)
    except ValueError:
        return Response(status_code=416, headers={**headers, "content-range": f"bytes */{link.size}"})
    start, end = part or (0, link.size)
    headers["content-length"] = str(end - start)
    if part:
        headers["content-range"] = f"bytes {start}-{end - 1}/{link.size}"
    status, media = 206 if part else 200, MEDIA_TYPES.get(link.path.suffix, "application/octet-stream")
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers, media_type=media)
    try:
        fh = await asyncio.to_thread(_open_at, link.path, start)
    except OSError:
        return PlainTextResponse("This log is no longer kept.\n", status_code=404)
    return StreamingResponse(_read(fh, end - start), status_code=status, headers=headers, media_type=media)

"""Forward one request to the loaded engine, streaming included, and record its numbers.

A ProxyCall is a raw ASGI response that owns the whole request: it waits for its lease
(possibly through a swap), forwards, streams back, and in every case releases the lease.
A client disconnect cancels the work at any point, including while waiting in the queue.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, Callable

import httpx
import orjson
from starlette.responses import Response

from ..events import EventBus, RequestFinished
from ..metrics.parsers import StreamTap
from ..supervisor.supervisor import Lease, Supervisor, LocalSwitchError

log = logging.getLogger(__name__)

Send = Callable[[dict], Any]
Receive = Callable[[], Any]


class Adapter:
    """How a client-facing API maps onto the engine's OpenAI API."""

    upstream_path = "/chat/completions"
    client_stream = False
    upstream_stream = False
    stream_media_type = "text/event-stream"

    def build_body(self, lease: Lease) -> dict:
        raise NotImplementedError

    def full_response(self, status: int, body: bytes, content_type: str, tap: StreamTap) -> tuple[int, bytes, str]:
        raise NotImplementedError

    def stream_chunk(self, raw: bytes, events: list[dict], tap: StreamTap) -> bytes:
        raise NotImplementedError

    def stream_end(self, tap: StreamTap) -> bytes:
        return b""

    def stream_error(self, message: str) -> bytes:
        raise NotImplementedError

    def error(self, status: int, code: str, message: str) -> tuple[int, bytes, str]:
        raise NotImplementedError


def openai_error_body(code: str, message: str, etype: str | None = None) -> bytes:
    return orjson.dumps({"error": {"message": message, "type": etype or code, "code": code, "param": None}})


class OpenAIAdapter(Adapter):
    """Pass-through: only `model` is rewritten (and usage reporting requested for streams)."""

    def __init__(self, body: dict, upstream_path: str, inject_usage: bool):
        self.body = body
        self.upstream_path = upstream_path
        self.client_stream = bool(body.get("stream"))
        self.upstream_stream = self.client_stream
        self.inject_usage = inject_usage

    def build_body(self, lease: Lease) -> dict:
        body = dict(self.body)
        body["model"] = lease.upstream_model
        if self.client_stream and self.inject_usage and "stream_options" not in body:
            body["stream_options"] = {"include_usage": True}
        return body

    def full_response(self, status, body, content_type, tap):
        if status == 200:
            with contextlib.suppress(orjson.JSONDecodeError):
                tap.observe_json(orjson.loads(body))
        return status, body, content_type or "application/json"

    def stream_chunk(self, raw, events, tap):
        return raw

    def stream_error(self, message: str) -> bytes:
        return b"data: " + openai_error_body("engine_error", message, "server_error") + b"\n\ndata: [DONE]\n\n"

    def error(self, status, code, message):
        return status, openai_error_body(code, message), "application/json"


class ProxyCall(Response):
    def __init__(
        self,
        *,
        supervisor: Supervisor,
        client: httpx.AsyncClient,
        bus: EventBus,
        profile_id: str,
        adapter: Adapter,
        endpoint_name: str,
        auth_header: str | None = None,
    ):
        super().__init__(content=None)
        self.sup = supervisor
        self.client = client
        self.bus = bus
        self.profile_id = profile_id
        self.adapter = adapter
        self.endpoint_name = endpoint_name
        self.auth_header = auth_header
        self.status: int | None = None
        self.error = ""
        self.lease: Lease | None = None
        self.tap: StreamTap | None = None
        self.t_sent: float | None = None
        self._started = False

    async def __call__(self, scope: dict, receive: Receive, send: Send) -> None:
        work = asyncio.create_task(self._work(send))
        watch = asyncio.create_task(self._watch_disconnect(receive))
        try:
            done, _ = await asyncio.wait({work, watch}, return_when=asyncio.FIRST_COMPLETED)
            if work not in done:
                work.cancel()
                self.status = self.status or 499
                self.error = self.error or "client disconnected"
            with contextlib.suppress(asyncio.CancelledError):
                await work
        finally:
            for t in (work, watch):
                if not t.done():
                    t.cancel()
            for t in (work, watch):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t

    async def _watch_disconnect(self, receive: Receive) -> None:
        while True:
            msg = await receive()
            if msg.get("type") == "http.disconnect":
                return

    async def _send_full(self, send: Send, status: int, body: bytes, content_type: str) -> None:
        self._started = True
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", content_type.encode()), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body, "more_body": False})

    async def _work(self, send: Send) -> None:
        try:
            try:
                self.lease = await self.sup._acquire(self.profile_id)
            except LocalSwitchError as e:
                self.status, self.error = e.status, e.message
                await self._send_full(send, *self.adapter.error(e.status, e.code, e.message))
                return
            await self._forward(send)
        except asyncio.CancelledError:
            self.status = self.status or 499
            self.error = self.error or "client disconnected"
            raise
        except Exception as e:  # never leave a client hanging
            log.exception("proxy failure")
            self.status, self.error = 500, f"internal error: {e}"
            if not self._started:
                with contextlib.suppress(Exception):
                    await self._send_full(send, *self.adapter.error(500, "internal_error", self.error))
        finally:
            if self.lease is not None:
                self.lease.release()
            self._record()

    async def _forward(self, send: Send) -> None:
        lease = self.lease
        assert lease is not None
        body = self.adapter.build_body(lease)
        headers = {"content-type": "application/json", "accept": "text/event-stream" if self.adapter.upstream_stream else "application/json"}
        if self.auth_header:
            headers["authorization"] = self.auth_header
        url = lease.profile.upstream_url(self.adapter.upstream_path)
        self.t_sent = time.monotonic()
        self.tap = tap = StreamTap(self.t_sent)
        try:
            req = self.client.build_request("POST", url, content=orjson.dumps(body), headers=headers)
            resp = await self.client.send(req, stream=True)
        except httpx.HTTPError as e:
            self.status, self.error = 502, f"engine unreachable: {e.__class__.__name__}: {e}"
            await self._send_full(send, *self.adapter.error(502, "engine_unreachable", self.error))
            return
        try:
            ctype = resp.headers.get("content-type", "")
            if not (resp.status_code == 200 and self.adapter.upstream_stream and ctype.startswith("text/event-stream")):
                try:
                    data = await resp.aread()
                except httpx.HTTPError as e:
                    self.status, self.error = 502, f"engine connection lost: {e.__class__.__name__}"
                    await self._send_full(send, *self.adapter.error(502, "engine_error", self.error))
                    return
                status, out, out_type = self.adapter.full_response(resp.status_code, data, ctype, tap)
                self.status = status
                if status >= 400:
                    self.error = data[:300].decode("utf-8", "replace")
                await self._send_full(send, status, out, out_type)
                return

            self._started = True
            self.status = 200
            await send({"type": "http.response.start", "status": 200, "headers": [
                (b"content-type", self.adapter.stream_media_type.encode()),
                (b"cache-control", b"no-cache"),
                (b"x-accel-buffering", b"no"),
            ]})
            try:
                async for raw in resp.aiter_raw():
                    events = tap.feed(raw)
                    out = self.adapter.stream_chunk(raw, events, tap)
                    if out:
                        await send({"type": "http.response.body", "body": out, "more_body": True})
                tail_events = tap.flush()
                tail = self.adapter.stream_chunk(b"", tail_events, tap) if tail_events else b""
                tail += self.adapter.stream_end(tap)
                await send({"type": "http.response.body", "body": tail, "more_body": False})
            except httpx.HTTPError as e:
                self.status, self.error = 502, f"engine stream broke: {e.__class__.__name__}"
                msg = f"The model engine stopped while answering ({e.__class__.__name__}). It may have crashed; Local Switch will report and restart it."
                await send({"type": "http.response.body", "body": self.adapter.stream_error(msg), "more_body": False})
        finally:
            with contextlib.suppress(Exception):
                await resp.aclose()

    def _record(self) -> None:
        if self.lease is None:
            return  # never reached an engine: nothing to measure
        m = self.tap.metrics() if self.tap is not None else None
        try:
            self.bus.publish(RequestFinished(
                profile_id=self.lease.profile.id,
                session_id=self.lease.session_id,
                endpoint=self.endpoint_name,
                status=self.status or 0,
                tokens_in=m.tokens_in if m else None,
                tokens_out=m.tokens_out if m else None,
                tokens_estimated=m.tokens_estimated if m else False,
                prefill_tps=m.prefill_tps if m else None,
                gen_tps=m.gen_tps if m else None,
                ttft_ms=m.ttft_ms if m else None,
                duration_ms=m.duration_ms if m else None,
                error=self.error[:300],
            ))
        except Exception:
            log.exception("could not record request")

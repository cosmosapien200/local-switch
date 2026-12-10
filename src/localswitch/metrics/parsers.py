"""Per-request numbers from OpenAI-style responses (SSE or JSON), plus llama.cpp `timings`."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import orjson


@dataclass
class RequestMetrics:
    tokens_in: int | None = None
    tokens_out: int | None = None
    tokens_estimated: bool = False
    prefill_tps: float | None = None
    gen_tps: float | None = None
    ttft_ms: float | None = None
    duration_ms: float | None = None


def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and v == v and v >= 0:  # not NaN
        return float(v)
    return None


def _int(v: Any) -> int | None:
    f = _num(v)
    return int(f) if f is not None else None


def _has_content(obj: dict) -> bool:
    for choice in obj.get("choices") or ():
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict):
            if delta.get("content") or delta.get("reasoning_content") or delta.get("reasoning") or delta.get("tool_calls"):
                return True
        if choice.get("text"):
            return True
    return False


class StreamTap:
    """Feed raw upstream bytes; get back parsed `data:` JSON objects. Never alters the bytes."""

    def __init__(self, t_start: float | None = None):
        self.t_start = t_start if t_start is not None else time.monotonic()
        self.t_first: float | None = None
        self.t_last_content: float | None = None
        self.content_chunks = 0
        self.usage: dict | None = None
        self.timings: dict | None = None
        self.finish_reason: str | None = None
        self.done = False
        self._buf = b""

    def feed(self, chunk: bytes) -> list[dict]:
        self._buf += chunk
        out: list[dict] = []
        while True:
            i = self._buf.find(b"\n")
            if i < 0:
                break
            line, self._buf = self._buf[:i].rstrip(b"\r"), self._buf[i + 1:]
            obj = self._line(line)
            if obj is not None:
                out.append(obj)
        if len(self._buf) > 8 * 1024 * 1024:  # pathological line; stop buffering it
            self._buf = b""
        return out

    def flush(self) -> list[dict]:
        line, self._buf = self._buf.rstrip(b"\r"), b""
        obj = self._line(line)
        return [obj] if obj is not None else []

    def _line(self, line: bytes) -> dict | None:
        if not line.startswith(b"data:"):
            return None
        payload = line[5:].strip()
        if not payload:
            return None
        if payload == b"[DONE]":
            self.done = True
            return None
        try:
            obj = orjson.loads(payload)
        except orjson.JSONDecodeError:
            return None
        if not isinstance(obj, dict):
            return None
        self.observe(obj)
        return obj

    def observe(self, obj: dict) -> None:
        now = time.monotonic()
        if _has_content(obj):
            if self.t_first is None:
                self.t_first = now
            self.t_last_content = now
            self.content_chunks += 1
        if isinstance(obj.get("usage"), dict):
            self.usage = obj["usage"]
        if isinstance(obj.get("timings"), dict):
            self.timings = obj["timings"]
        for choice in obj.get("choices") or ():
            if isinstance(choice, dict) and choice.get("finish_reason"):
                self.finish_reason = choice["finish_reason"]

    def observe_json(self, obj: Any) -> None:
        """A complete (non-streaming) response body."""
        if not isinstance(obj, dict):
            return
        if isinstance(obj.get("usage"), dict):
            self.usage = obj["usage"]
        if isinstance(obj.get("timings"), dict):
            self.timings = obj["timings"]
        for choice in obj.get("choices") or ():
            if isinstance(choice, dict) and choice.get("finish_reason"):
                self.finish_reason = choice["finish_reason"]

    def metrics(self, t_end: float | None = None) -> RequestMetrics:
        t_end = t_end if t_end is not None else time.monotonic()
        m = RequestMetrics(duration_ms=(t_end - self.t_start) * 1000.0)
        if self.t_first is not None:
            m.ttft_ms = (self.t_first - self.t_start) * 1000.0

        u = self.usage or {}
        t = self.timings or {}
        # Input = whole prompt. llama.cpp's timings.prompt_n counts only tokens it had to process,
        # with cache hits in cache_n, so fall back to their sum when `usage` is missing.
        m.tokens_in = _int(u.get("prompt_tokens"))
        if m.tokens_in is None and _int(t.get("prompt_n")) is not None:
            m.tokens_in = _int(t.get("prompt_n")) + (_int(t.get("cache_n")) or 0)
        m.tokens_out = _int(u.get("completion_tokens"))
        if m.tokens_out is None:
            m.tokens_out = _int(t.get("predicted_n"))
        if m.tokens_out is None and self.content_chunks:
            m.tokens_out = self.content_chunks
            m.tokens_estimated = True

        pps, gps = _num(t.get("prompt_per_second")), _num(t.get("predicted_per_second"))
        if pps is not None and pps > 0:
            m.prefill_tps = pps
        elif m.ttft_ms and m.ttft_ms > 0 and m.tokens_in:
            m.prefill_tps = m.tokens_in / (m.ttft_ms / 1000.0)
        if gps is not None and gps > 0:
            m.gen_tps = gps
        elif m.tokens_out and self.t_first is not None and self.t_last_content is not None and self.t_last_content > self.t_first:
            # the first token arrives at t_first; the rest are produced over (last - first)
            if m.tokens_out > 1:
                m.gen_tps = (m.tokens_out - 1) / (self.t_last_content - self.t_first)
        return m

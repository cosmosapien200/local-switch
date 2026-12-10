"""Ollama-compatible API on top of the engine's OpenAI API.

Discovery (/api/tags, /api/show) is what OpenCode's Ollama provider uses; it then chats
through /v1/chat/completions. /api/chat and /api/generate are translated for other clients.
"""

from __future__ import annotations

import contextlib
import hashlib
import time
from datetime import datetime, timezone
from typing import Any

import orjson

from ..metrics.parsers import StreamTap
from ..profiles import Profile
from ..supervisor.supervisor import Lease
from .forward import Adapter

OLLAMA_VERSION = "0.13.0"


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def now_iso() -> str:
    return iso(time.time())


def profile_digest(p: Profile) -> str:
    return hashlib.sha256(p.to_yaml().encode()).hexdigest()


def _details(p: Profile) -> dict:
    return {
        "parent_model": "",
        "format": "gguf",
        "family": p.provider,
        "families": [p.provider],
        "parameter_size": "",
        "quantization_level": "",
    }


def tag_entry(p: Profile, modified: float) -> dict:
    return {
        "name": p.id,
        "model": p.id,
        "modified_at": iso(modified),
        "size": 0,
        "digest": profile_digest(p),
        "details": _details(p),
    }


def show_entry(p: Profile, modified: float) -> dict:
    caps = ["completion"]
    if p.tools:
        caps.append("tools")
    if p.vision:
        caps.append("vision")
    info: dict[str, Any] = {"general.architecture": p.provider, "general.basename": p.name}
    if p.context:
        info[f"{p.provider}.context_length"] = p.context
    return {
        "license": "",
        "modelfile": f"# Local Switch profile '{p.id}'\n",
        "parameters": "",
        "template": "",
        "details": _details(p),
        "model_info": info,
        "capabilities": caps,
        "modified_at": iso(modified),
    }


def ps_entry(p: Profile, since: float, vram: int | None) -> dict:
    return {
        "name": p.id,
        "model": p.id,
        "size": vram or 0,
        "digest": profile_digest(p),
        "details": _details(p),
        "expires_at": "2318-01-01T00:00:00Z",
        "size_vram": vram or 0,
        "context_length": p.context or 0,
    }


# ---------------------------------------------------------------- request translation
_OPTION_MAP = {
    "temperature": "temperature",
    "top_p": "top_p",
    "top_k": "top_k",
    "min_p": "min_p",
    "seed": "seed",
    "num_predict": "max_tokens",
    "stop": "stop",
    "presence_penalty": "presence_penalty",
    "frequency_penalty": "frequency_penalty",
    "repeat_penalty": "repeat_penalty",
    "typical_p": "typical_p",
}


def _options(req: dict) -> dict:
    out: dict[str, Any] = {}
    opts = req.get("options")
    if isinstance(opts, dict):
        for k, v in opts.items():
            if k in _OPTION_MAP and v is not None:
                if k == "num_predict" and isinstance(v, int) and v < 0:
                    continue  # -1 = unlimited in Ollama
                out[_OPTION_MAP[k]] = v
    fmt = req.get("format")
    if fmt == "json":
        out["response_format"] = {"type": "json_object"}
    elif isinstance(fmt, dict):
        out["response_format"] = {"type": "json_schema", "json_schema": {"name": "response", "schema": fmt}}
    think = req.get("think")
    if isinstance(think, bool):
        out["chat_template_kwargs"] = {"enable_thinking": think}
    return out


def _image_part(img: str) -> dict:
    data = img if img.startswith("data:") else f"data:image/png;base64,{img}"
    return {"type": "image_url", "image_url": {"url": data}}


def convert_messages(messages: list) -> list[dict]:
    out: list[dict] = []
    pending_ids: list[str] = []
    counter = 0
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role", "user")
        content = m.get("content", "")
        msg: dict[str, Any] = {"role": role}
        images = m.get("images") or []
        if images and role == "user":
            parts: list[dict] = []
            if content:
                parts.append({"type": "text", "text": content})
            parts.extend(_image_part(i) for i in images if isinstance(i, str))
            msg["content"] = parts
        else:
            msg["content"] = content if content is not None else ""
        if role == "assistant":
            if m.get("thinking"):
                msg["reasoning_content"] = m["thinking"]
            calls = []
            for tc in m.get("tool_calls") or []:
                fn = (tc or {}).get("function") or {}
                args = fn.get("arguments", {})
                counter += 1
                cid = tc.get("id") or f"call_{counter}"
                pending_ids.append(cid)
                calls.append({"id": cid, "type": "function", "function": {
                    "name": fn.get("name", ""),
                    "arguments": args if isinstance(args, str) else orjson.dumps(args).decode(),
                }})
            if calls:
                msg["tool_calls"] = calls
        if role == "tool":
            cid = m.get("tool_call_id") or (pending_ids.pop(0) if pending_ids else f"call_{counter or 1}")
            msg["tool_call_id"] = cid
            if m.get("tool_name"):
                msg["name"] = m["tool_name"]
        out.append(msg)
    return out


def _ns(ms: float | None) -> int:
    return int((ms or 0) * 1_000_000)


def final_stats(tap: StreamTap, t_end: float) -> dict:
    m = tap.metrics(t_end)
    t = tap.timings or {}
    prompt_ms = t.get("prompt_ms") if isinstance(t.get("prompt_ms"), (int, float)) else m.ttft_ms
    eval_ms = t.get("predicted_ms") if isinstance(t.get("predicted_ms"), (int, float)) else (
        (m.duration_ms or 0) - (m.ttft_ms or 0) if m.ttft_ms is not None else m.duration_ms)
    return {
        "total_duration": _ns(m.duration_ms),
        "load_duration": 0,
        "prompt_eval_count": m.tokens_in or 0,
        "prompt_eval_duration": _ns(prompt_ms),
        "eval_count": m.tokens_out or 0,
        "eval_duration": _ns(eval_ms),
    }


def _done_reason(finish: str | None) -> str:
    if finish == "length":
        return "length"
    return "stop"


class _ToolAccumulator:
    def __init__(self) -> None:
        self.calls: dict[int, dict] = {}

    def add(self, deltas: list) -> None:
        for d in deltas or []:
            if not isinstance(d, dict):
                continue
            idx = d.get("index", len(self.calls))
            c = self.calls.setdefault(idx, {"name": "", "arguments": ""})
            fn = d.get("function") or {}
            if fn.get("name"):
                c["name"] += fn["name"]
            if fn.get("arguments"):
                c["arguments"] += fn["arguments"]

    def take(self) -> list[dict]:
        out = []
        for idx in sorted(self.calls):
            c = self.calls[idx]
            args: Any = c["arguments"]
            with contextlib.suppress(orjson.JSONDecodeError, TypeError):
                args = orjson.loads(c["arguments"]) if c["arguments"] else {}
            out.append({"function": {"name": c["name"], "arguments": args}})
        self.calls = {}
        return out


def _msg_tool_calls(calls: list | None) -> list[dict]:
    out = []
    for tc in calls or []:
        fn = (tc or {}).get("function") or {}
        args: Any = fn.get("arguments", {})
        if isinstance(args, str):
            with contextlib.suppress(orjson.JSONDecodeError):
                args = orjson.loads(args) if args else {}
        out.append({"function": {"name": fn.get("name", ""), "arguments": args}})
    return out


class OllamaChatAdapter(Adapter):
    stream_media_type = "application/x-ndjson"

    def __init__(self, req: dict, generate: bool):
        self.req = req
        self.generate = generate
        self.model = req.get("model") or req.get("name") or ""
        self.client_stream = req.get("stream", True) is not False
        self.upstream_stream = self.client_stream
        self.raw = generate and bool(req.get("raw"))
        self.upstream_path = "/completions" if self.raw else "/chat/completions"
        self.tools = _ToolAccumulator()

    def build_body(self, lease: Lease) -> dict:
        r = self.req
        body: dict[str, Any] = {"model": lease.upstream_model, "stream": self.upstream_stream}
        if self.upstream_stream:
            body["stream_options"] = {"include_usage": True}
        if self.raw:
            body["prompt"] = r.get("prompt", "")
        elif self.generate:
            msgs: list[dict] = []
            if r.get("system"):
                msgs.append({"role": "system", "content": r["system"]})
            user: dict[str, Any] = {"role": "user", "content": r.get("prompt", "")}
            if r.get("images"):
                user["images"] = r["images"]
            msgs.append(user)
            body["messages"] = convert_messages(msgs)
        else:
            body["messages"] = convert_messages(r.get("messages") or [])
            if r.get("tools"):
                body["tools"] = r["tools"]
        body.update(_options(r))
        return body

    # ---- responses ---------------------------------------------------------
    def _base(self) -> dict:
        return {"model": self.model, "created_at": now_iso()}

    def _piece(self, content: str = "", thinking: str = "", tool_calls: list | None = None) -> dict:
        d = self._base()
        if self.generate:
            d["response"] = content
            if thinking:
                d["thinking"] = thinking
        else:
            msg: dict[str, Any] = {"role": "assistant", "content": content}
            if thinking:
                msg["thinking"] = thinking
            if tool_calls:
                msg["tool_calls"] = tool_calls
            d["message"] = msg
        d["done"] = False
        return d

    def _final(self, tap: StreamTap) -> dict:
        d = self._base()
        if self.generate:
            d["response"] = ""
        else:
            d["message"] = {"role": "assistant", "content": ""}
        d["done"] = True
        d["done_reason"] = _done_reason(tap.finish_reason)
        d.update(final_stats(tap, time.monotonic()))
        return d

    def stream_chunk(self, raw: bytes, events: list[dict], tap: StreamTap) -> bytes:
        out = bytearray()
        for ev in events:
            for choice in ev.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                if "text" in choice and self.raw:
                    if choice.get("text"):
                        out += orjson.dumps(self._piece(content=choice["text"])) + b"\n"
                    continue
                delta = choice.get("delta") or {}
                content = delta.get("content") or ""
                thinking = delta.get("reasoning_content") or delta.get("reasoning") or ""
                if delta.get("tool_calls"):
                    self.tools.add(delta["tool_calls"])
                if content or thinking:
                    out += orjson.dumps(self._piece(content=content, thinking=thinking)) + b"\n"
                if choice.get("finish_reason") and self.tools.calls:
                    out += orjson.dumps(self._piece(tool_calls=self.tools.take())) + b"\n"
        return bytes(out)

    def stream_end(self, tap: StreamTap) -> bytes:
        out = b""
        if self.tools.calls:
            out += orjson.dumps(self._piece(tool_calls=self.tools.take())) + b"\n"
        return out + orjson.dumps(self._final(tap)) + b"\n"

    def stream_error(self, message: str) -> bytes:
        return orjson.dumps({"error": message}) + b"\n"

    def full_response(self, status: int, body: bytes, content_type: str, tap: StreamTap) -> tuple[int, bytes, str]:
        if status != 200:
            msg = body.decode("utf-8", "replace")
            with contextlib.suppress(orjson.JSONDecodeError, AttributeError, TypeError):
                j = orjson.loads(body)
                err = j.get("error")
                msg = err.get("message", msg) if isinstance(err, dict) else (err or msg)
            return status, orjson.dumps({"error": msg}), "application/json"
        try:
            j = orjson.loads(body)
        except orjson.JSONDecodeError:
            return 502, orjson.dumps({"error": "engine returned invalid JSON"}), "application/json"
        tap.observe_json(j)
        choice = (j.get("choices") or [{}])[0] if isinstance(j, dict) else {}
        d = self._base()
        if self.raw:
            d["response"] = choice.get("text", "")
        else:
            msg = choice.get("message") or {}
            content = msg.get("content") or ""
            thinking = msg.get("reasoning_content") or msg.get("reasoning") or ""
            if self.generate:
                d["response"] = content
                if thinking:
                    d["thinking"] = thinking
            else:
                m: dict[str, Any] = {"role": "assistant", "content": content}
                if thinking:
                    m["thinking"] = thinking
                calls = _msg_tool_calls(msg.get("tool_calls"))
                if calls:
                    m["tool_calls"] = calls
                d["message"] = m
        d["done"] = True
        d["done_reason"] = _done_reason(choice.get("finish_reason"))
        # no streaming timestamps: use the engine's own timings if present
        t_end = time.monotonic()
        d.update(final_stats(tap, t_end))
        return 200, orjson.dumps(d), "application/json"

    def error(self, status: int, code: str, message: str) -> tuple[int, bytes, str]:
        return status, orjson.dumps({"error": message}), "application/json"


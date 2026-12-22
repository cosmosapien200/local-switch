"""A scriptable stand-in for llama-server / Strata, used by the tests.

Serves /health, /v1/models, /v1/chat/completions and /v1/completions (streaming and not),
with knobs for slow loads, crashes, ignoring SIGTERM and spawning child processes.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time

import uvicorn
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, required=True)
ap.add_argument("--provider", default="llama.cpp", choices=["llama.cpp", "strata"])
ap.add_argument("--model-name", default="fake-model")
ap.add_argument("--load-delay", type=float, default=0.3)
ap.add_argument("--tokens", type=int, default=8)
ap.add_argument("--tps", type=float, default=200.0)
ap.add_argument("--ttft-ms", type=float, default=20.0)
ap.add_argument("--crash-on-start", action="store_true")
ap.add_argument("--crash-after-requests", type=int, default=0, help="exit(3) after this many finished requests")
ap.add_argument("--crash-mid-stream", type=int, default=0, help="exit(4) halfway through the Nth request")
ap.add_argument("--ignore-sigterm", action="store_true")
ap.add_argument("--spawn-grandchild", action="store_true")
ap.add_argument("--daemonize-child", action="store_true")
ap.add_argument("--pidfile", default="")
ap.add_argument("--log-every", type=float, default=0.0, help="print a log line this often (seconds)")
ap.add_argument("--no-timings", action="store_true")
args = ap.parse_args()

if args.ignore_sigterm:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

print(f"fake engine starting provider={args.provider} port={args.port} pid={os.getpid()}", flush=True)
print("warning: this is a fake engine", file=sys.stderr, flush=True)

if args.provider == "llama.cpp" and os.environ.get("LLAMA_ARG_LOG_JSONL"):
    for obj in ({"type": "log", "time": 1, "level": "warn", "msg": "srv  setup: no API key\n"},
                {"type": "log", "time": 2, "level": "info", "msg": "loading "}, {"type": "log", "time": 3, "level": "cont", "msg": "tensors\n"},
                {"type": "fit_memory_breakdown", "data": {"unit": "MiB", "rows": []}}):
        print(json.dumps(obj), flush=True)

if args.crash_on_start:
    time.sleep(0.2)
    print("error: model file is corrupt (simulated)", file=sys.stderr, flush=True)
    sys.exit(1)

children: list[subprocess.Popen] = []
if args.spawn_grandchild:
    children.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"]))
if args.daemonize_child:
    children.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"], start_new_session=True))
if args.pidfile:
    with open(args.pidfile, "w") as f:
        json.dump({"pid": os.getpid(), "children": [c.pid for c in children]}, f)

loaded_at = time.monotonic() + args.load_delay
finished = 0
started = 0


def loaded() -> bool:
    return time.monotonic() >= loaded_at


async def health(request: Request) -> Response:
    if not loaded():
        return JSONResponse({"error": {"code": 503, "message": "Loading model"}}, status_code=503)
    return JSONResponse({"status": "ok"})


async def models(request: Request) -> Response:
    if not loaded():
        return JSONResponse({"error": "loading"}, status_code=503)
    return JSONResponse({"object": "list", "data": [{"id": args.model_name, "object": "model"}]})


def timings(n_prompt: int, n_gen: int, gen_s: float) -> dict:
    return {"prompt_n": n_prompt, "prompt_ms": args.ttft_ms, "prompt_per_second": n_prompt / (args.ttft_ms / 1000.0),
            "predicted_n": n_gen, "predicted_ms": gen_s * 1000, "predicted_per_second": n_gen / gen_s if gen_s else 0.0,
            "cache_n": 0}


async def metrics(request: Request) -> Response:
    if args.provider != "strata":
        return Response("# prometheus text", media_type="text/plain")
    rows = [{"id": f"r{i}", "time": time.time(), "output_tokens": args.tokens, "hit_rate": 0.8} for i in range(finished, 0, -1)]
    listed = rows if request.query_params.get("requests") == "all" else rows[:2]
    return JSONResponse({"engine": {"model": args.model_name, "kv": "int8"}, "requests": listed, "requests_kept": len(rows),
                         "hardware_static": {"gpu_name": "fake"}})


def maybe_crash_after() -> None:
    global finished
    finished += 1
    if args.crash_after_requests and finished >= args.crash_after_requests:
        print("error: simulated crash after requests", file=sys.stderr, flush=True)
        os._exit(3)


async def completion(request: Request) -> Response:
    global started
    if not loaded():
        return JSONResponse({"error": {"message": "Loading model"}}, status_code=503)
    body = await request.json()
    started += 1
    my_number = started
    chat = request.url.path.endswith("/chat/completions")
    stream = bool(body.get("stream"))
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    max_tokens = body.get("max_tokens") or args.tokens
    n = int(min(max_tokens, args.tokens if "max_tokens" not in body else max_tokens))
    text_in = json.dumps(body.get("messages") or body.get("prompt") or "")
    n_prompt = max(1, len(text_in) // 4)
    want_tool = chat and bool(body.get("tools")) and "CALL_TOOL" in text_in
    model = body.get("model")
    cid = f"chatcmpl-{my_number}"
    gap = 1.0 / args.tps if args.tps > 0 else 0

    def chunk(delta: dict | None = None, finish: str | None = None, text: str | None = None, extra: dict | None = None) -> bytes:
        if chat:
            choice = {"index": 0, "delta": delta or {}, "finish_reason": finish}
            obj = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model, "choices": [choice]}
        else:
            choice = {"index": 0, "text": text or "", "finish_reason": finish}
            obj = {"id": cid, "object": "text_completion", "created": int(time.time()), "model": model, "choices": [choice]}
        if extra:
            obj.update(extra)
        return b"data: " + json.dumps(obj).encode() + b"\n\n"

    if stream:
        async def gen():
            t0 = time.monotonic()
            await asyncio.sleep(args.ttft_ms / 1000.0)
            if chat:
                yield chunk({"role": "assistant", "content": ""})
            t_first = time.monotonic()
            if want_tool:
                yield chunk({"tool_calls": [{"index": 0, "id": "call_a", "type": "function",
                                             "function": {"name": "get_weather", "arguments": ""}}]})
                for piece in ('{"city":', ' "Paris"}'):
                    yield chunk({"tool_calls": [{"index": 0, "function": {"arguments": piece}}]})
                finish = "tool_calls"
            else:
                for i in range(n):
                    if args.crash_mid_stream and my_number == args.crash_mid_stream and i == n // 2:
                        print("error: simulated crash mid-stream", file=sys.stderr, flush=True)
                        os._exit(4)
                    piece = f"tok{i} "
                    yield chunk({"content": piece}) if chat else chunk(text=piece)
                    if gap:
                        await asyncio.sleep(gap)
                finish = "stop"
            gen_s = time.monotonic() - t_first
            extra = {}
            if args.provider == "llama.cpp" and not args.no_timings:
                extra["timings"] = timings(n_prompt, n, gen_s)
            yield chunk({}, finish, extra=extra) if chat else chunk(text="", finish=finish, extra=extra)
            if include_usage:
                usage = {"prompt_tokens": n_prompt, "completion_tokens": n, "total_tokens": n_prompt + n}
                yield b"data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "model": model, "choices": [], "usage": usage}).encode() + b"\n\n"
            yield b"data: [DONE]\n\n"
            maybe_crash_after()
            del t0

        return StreamingResponse(gen(), media_type="text/event-stream")

    await asyncio.sleep(args.ttft_ms / 1000.0 + (n * gap))
    content = "".join(f"tok{i} " for i in range(n))
    usage = {"prompt_tokens": n_prompt, "completion_tokens": n, "total_tokens": n_prompt + n}
    if chat:
        msg = {"role": "assistant", "content": content}
        finish = "stop"
        if want_tool:
            msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "call_a", "type": "function", "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'}}]}
            finish = "tool_calls"
        obj = {"id": cid, "object": "chat.completion", "model": model, "choices": [{"index": 0, "message": msg, "finish_reason": finish}], "usage": usage}
    else:
        obj = {"id": cid, "object": "text_completion", "model": model, "choices": [{"index": 0, "text": content, "finish_reason": "stop"}], "usage": usage}
    if args.provider == "llama.cpp" and not args.no_timings:
        obj["timings"] = timings(n_prompt, n, n * gap or 0.001)
    return JSONResponse(obj, background=BackgroundTask(maybe_crash_after))


async def logger() -> None:
    i = 0
    while args.log_every > 0:
        await asyncio.sleep(args.log_every)
        i += 1
        print(f"info: heartbeat {i}", flush=True)


app = Starlette(routes=[
    Route("/health", health),
    Route("/metrics", metrics),
    Route("/v1/models", models),
    Route("/v1/chat/completions", completion, methods=["POST"]),
    Route("/v1/completions", completion, methods=["POST"]),
])


async def main() -> None:
    config = uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning", lifespan="off")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    server.capture_signals = contextlib.nullcontext  # default SIGTERM = die (or ignore, with --ignore-sigterm)
    asyncio.get_running_loop().create_task(logger())
    await server.serve()


asyncio.run(main())

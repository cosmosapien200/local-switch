"""Video input for engines that read pictures but not video.

A `video_url` content part ({"type": "video_url", "video_url": {"url": ...}}, the vLLM / Qwen convention)
is replaced by frames sampled evenly across the clip, each sent as an image_url part with its timestamp,
so a vision model sees the video as an ordered set of pictures. Needs ffmpeg and ffprobe on PATH.
Sources: data: URLs (data:video/mp4;base64,...) and http(s) URLs.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import os
import shutil
import tempfile
from typing import Any

DEFAULT_FRAMES = 8
MAX_FRAMES = 32
MAX_SIDE = 640          # frames are scaled down so the longer side is at most this many pixels
FFMPEG_TIMEOUT_S = 120.0


class VideoError(Exception):
    pass


def video_parts(messages: Any) -> bool:
    """True when any message has a video part."""
    if not isinstance(messages, list):
        return False
    for m in messages:
        content = m.get("content") if isinstance(m, dict) else None
        if isinstance(content, list) and any(_is_video(p) for p in content):
            return True
    return False


def _is_video(part: Any) -> bool:
    return isinstance(part, dict) and part.get("type") in ("video_url", "video")


def _source(part: dict) -> tuple[str, int]:
    v = part.get("video_url") if part.get("type") == "video_url" else part.get("video")
    frames = DEFAULT_FRAMES
    if isinstance(v, dict):
        frames = v.get("max_frames") or v.get("frames") or frames
        v = v.get("url")
    if not isinstance(v, str) or not v:
        raise VideoError("a video part needs a url (data:video/...;base64,... or http(s)://...)")
    if not isinstance(frames, int) or not 1 <= frames <= MAX_FRAMES:
        raise VideoError(f"max_frames must be an integer from 1 to {MAX_FRAMES}")
    return v, frames


async def _run(*args: str) -> bytes:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), FFMPEG_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise VideoError("reading the video took too long") from None
    if proc.returncode != 0:
        msg = err.decode(errors="replace").strip().splitlines()
        raise VideoError(f"could not read the video: {msg[-1] if msg else 'ffmpeg failed'}")
    return out


async def _duration(src: str) -> float | None:
    out = await _run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", src)
    try:
        d = float(out.decode().strip())
    except ValueError:
        return None
    return d if d > 0 else None


async def _frames(src: str, count: int) -> list[tuple[float, str]]:
    duration = await _duration(src)
    if duration is None:
        raise VideoError("could not read the video's length")
    count = max(1, min(count, int(duration * 10) or 1))      # never more than 10 frames a second of video
    times = [duration * (i + 0.5) / count for i in range(count)]
    scale = f"scale='if(gt(iw,ih),min({MAX_SIDE},iw),-2)':'if(gt(iw,ih),-2,min({MAX_SIDE},ih))'"
    out: list[tuple[float, str]] = []
    for t in times:
        png = await _run("ffmpeg", "-v", "error", "-nostdin", "-ss", f"{t:.3f}", "-i", src, "-frames:v", "1",
                         "-vf", scale, "-f", "image2pipe", "-vcodec", "png", "-")
        if png:
            out.append((t, base64.b64encode(png).decode()))
    if not out:
        raise VideoError("no frames could be read from the video")
    return out


async def _expand(part: dict, tmpdir: str, n: int) -> list[dict]:
    url, count = _source(part)
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        if ";base64" not in header:
            raise VideoError("a data: video must be base64-encoded")
        try:
            raw = base64.b64decode(data, validate=False)
        except (binascii.Error, ValueError):
            raise VideoError("the data: video is not valid base64") from None
        src = os.path.join(tmpdir, f"video{n}")
        with open(src, "wb") as f:
            f.write(raw)
    elif url.startswith(("http://", "https://")):
        src = url
    else:
        raise VideoError("video url must be a data: URL or an http(s) URL")
    frames = await _frames(src, count)
    parts: list[dict] = [{"type": "text", "text": f"[Video: {len(frames)} frames sampled in order across the clip]"}]
    for t, b64 in frames:
        parts.append({"type": "text", "text": f"Frame at {t:.1f}s:"})
        parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
    return parts


async def expand_videos(messages: list) -> list:
    """The messages with every video part replaced by its frames (other parts and messages untouched)."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise VideoError("video input needs ffmpeg and ffprobe installed on the Local Switch machine")
    result = []
    n = 0
    with tempfile.TemporaryDirectory(prefix="localswitch-video-") as tmpdir:
        for m in messages:
            content = m.get("content") if isinstance(m, dict) else None
            if not isinstance(content, list) or not any(_is_video(p) for p in content):
                result.append(m)
                continue
            new: list = []
            for p in content:
                if _is_video(p):
                    n += 1
                    new.extend(await _expand(p, tmpdir, n))
                else:
                    new.append(p)
            result.append({**m, "content": new})
    return result

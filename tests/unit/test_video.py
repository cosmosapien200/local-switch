"""Video parts are turned into timestamped frames (needs ffmpeg)."""

from __future__ import annotations

import base64
import shutil
import subprocess

import pytest

from localswitch.proxy.video import VideoError, expand_videos, video_parts

needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed")


def clip(tmp_path, seconds=3) -> str:
    out = tmp_path / "c.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s=320x240:d={seconds}:r=10",
                    "-pix_fmt", "yuv420p", str(out)], check=True)
    return "data:video/mp4;base64," + base64.b64encode(out.read_bytes()).decode()


def test_video_parts_detection():
    assert not video_parts([{"role": "user", "content": "hi"}])
    assert not video_parts(None)
    assert video_parts([{"role": "user", "content": [{"type": "video_url", "video_url": {"url": "x"}}]}])


@needs_ffmpeg
async def test_expand_replaces_video_with_frames(tmp_path):
    msgs = [{"role": "system", "content": "s"},
            {"role": "user", "content": [{"type": "text", "text": "what happens?"},
                                         {"type": "video_url", "video_url": {"url": clip(tmp_path), "max_frames": 4}}]}]
    out = await expand_videos(msgs)
    assert out[0] == msgs[0]
    parts = out[1]["content"]
    assert parts[0] == {"type": "text", "text": "what happens?"}
    images = [p for p in parts if p["type"] == "image_url"]
    assert len(images) == 4 and all(p["image_url"]["url"].startswith("data:image/png;base64,") for p in images)
    stamps = [p["text"] for p in parts if p["type"] == "text" and p["text"].startswith("Frame at")]
    assert stamps == ["Frame at 0.4s:", "Frame at 1.1s:", "Frame at 1.9s:", "Frame at 2.6s:"]
    assert not any(p["type"] == "video_url" for p in parts)


@pytest.mark.parametrize("part, msg", [
    ({"type": "video_url", "video_url": {"url": "/etc/passwd"}}, r"data: URL or an http\(s\) URL"),
    ({"type": "video_url", "video_url": {}}, "needs a url"),
    ({"type": "video_url", "video_url": {"url": "data:video/mp4;base64,AAAA", "max_frames": 99}}, "max_frames"),
    ({"type": "video_url", "video_url": {"url": "data:video/mp4;base64,AAAA"}}, "could not read"),
])
@needs_ffmpeg
async def test_expand_rejects_bad_input(part, msg):
    with pytest.raises(VideoError, match=msg):
        await expand_videos([{"role": "user", "content": [part]}])

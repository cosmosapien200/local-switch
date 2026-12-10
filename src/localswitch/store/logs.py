"""Engine logs: one file per session plus an in-memory ring for live viewing."""

from __future__ import annotations

import collections
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from ..events import EventBus, LogLine

_LEVEL_PATTERNS = [
    ("error", re.compile(r"\b(error|err|fatal|panic|exception|traceback|failed|failure|abort(ed)?|segmentation fault|out of memory|oom)\b", re.I)),
    ("warn", re.compile(r"\b(warn(ing)?|deprecated)\b", re.I)),
    ("debug", re.compile(r"\b(debug|trace)\b", re.I)),
]
LEVELS = ("debug", "info", "warn", "error")


def detect_level(line: str) -> str:
    for level, pat in _LEVEL_PATTERNS:
        if pat.search(line):
            return level
    return "info"


@dataclass(frozen=True)
class Line:
    ts: float
    stream: str
    level: str
    text: str

    def to_dict(self) -> dict:
        return {"ts": self.ts, "stream": self.stream, "level": self.level, "line": self.text}


class SessionLog:
    """Receives raw output lines of one engine session."""

    def __init__(self, path: Path | None, session_id: int | None, profile_id: str, bus: EventBus | None, ring: "LogRing"):
        self.path = path
        self.session_id = session_id
        self.profile_id = profile_id
        self._bus = bus
        self._ring = ring
        self._fh = open(path, "a", buffering=1, encoding="utf-8", errors="replace") if path else None

    def write(self, stream: str, text: str) -> None:
        text = text.rstrip("\r\n")
        ts = time.time()
        level = detect_level(text)
        if self._fh is not None:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) + f".{int((ts % 1) * 1000):03d}"
            try:
                self._fh.write(f"{stamp} {stream} {text}\n")
            except (OSError, ValueError):
                pass
        line = Line(ts, stream, level, text)
        self._ring.append(line)
        if self._bus is not None:
            self._bus.publish(LogLine(session_id=self.session_id, profile_id=self.profile_id, stream=stream, level=level, line=text, ts=ts))

    def note(self, text: str) -> None:
        """A line written by Local Switch itself (marked 'S')."""
        self.write("S", text)

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


class LogRing:
    """Last N lines of the current (or last) session."""

    def __init__(self, size: int = 5000):
        self._lines: collections.deque[Line] = collections.deque(maxlen=size)
        self.session_id: int | None = None

    def reset(self, session_id: int | None) -> None:
        self._lines.clear()
        self.session_id = session_id

    def append(self, line: Line) -> None:
        self._lines.append(line)

    def tail(self, n: int) -> list[Line]:
        if n <= 0:
            return []
        return list(self._lines)[-n:]

    def lines(self) -> list[Line]:
        return list(self._lines)


_FILE_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}) ([OES]) (.*)$")


def parse_file_line(raw: str) -> tuple[str, str, str]:
    m = _FILE_LINE_RE.match(raw.rstrip("\n"))
    if not m:
        return "", "O", raw.rstrip("\n")
    return m.group(1), m.group(2), m.group(3)


def read_log_file(path: Path, q: str = "", level: str = "", offset: int = 0, limit: int = 1000, tail: bool = True) -> dict:
    """Filtered page of a session log file. With tail=True and offset=0 the last `limit` matches are returned."""
    min_rank = LEVELS.index(level) if level in LEVELS else 0
    ql = q.lower()

    def matches() -> Iterator[dict]:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                stamp, stream, text = parse_file_line(raw)
                lvl = detect_level(text)
                if LEVELS.index(lvl) < min_rank:
                    continue
                if ql and ql not in text.lower():
                    continue
                yield {"time": stamp, "stream": stream, "level": lvl, "line": text}

    if tail and offset == 0:
        buf: collections.deque[dict] = collections.deque(maxlen=limit)
        total = 0
        for item in matches():
            buf.append(item)
            total += 1
        return {"total": total, "offset": max(0, total - len(buf)), "lines": list(buf)}
    out = []
    total = 0
    for item in matches():
        if offset <= total < offset + limit:
            out.append(item)
        total += 1
    return {"total": total, "offset": offset, "lines": out}

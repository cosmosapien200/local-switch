"""Engine logs: per session a text file (.log), a JSON-lines file (.jsonl) or both, plus an in-memory ring for live viewing.

Each .jsonl line is an object with `ts`, `time`, `type` and `source` (localswitch, llama.cpp or strata). Type "log" carries
`level`, `stream` and `msg`; every other type (request, engine, engine_request, ...) carries its fields in `data`.
"""

from __future__ import annotations

import collections
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import orjson

from ..events import EventBus, LogLine

_LEVEL_PATTERNS = [
    ("error", re.compile(r"\b(error|err|fatal|panic|exception|traceback|failed|failure|abort(ed)?|segmentation fault|out of memory|oom)\b", re.I)),
    ("warn", re.compile(r"\b(warn(ing)?|deprecated)\b", re.I)),
    ("debug", re.compile(r"\b(debug|trace)\b", re.I)),
]
# llama.cpp builds without a JSON log mark the level themselves: "0.00.068.353 W srv  llama_server: ..."
_LLAMA_PREFIX_RE = re.compile(r"\d+\.\d\d\.\d{3}\.\d{3} ([DIWE]) ")
_LLAMA_LEVELS = {"D": "debug", "I": "info", "W": "warn", "E": "error"}
LEVELS = ("debug", "info", "warn", "error")
LOG_SUFFIXES = {"text": ".log", "structured": ".jsonl"}
_MAX_PARTIAL = 64 * 1024


def detect_level(line: str) -> str:
    if m := _LLAMA_PREFIX_RE.match(line):
        return _LLAMA_LEVELS[m.group(1)]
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


def _stamp(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) + f".{int((ts % 1) * 1000):03d}"


def _open(path: Path | None):
    return open(path, "a", buffering=1, encoding="utf-8", errors="replace") if path else None


class SessionLog:
    """Receives raw output lines of one engine session."""

    def __init__(self, path: Path | None, session_id: int | None, profile_id: str, bus: EventBus | None, ring: "LogRing",
                 jsonl_path: Path | None = None, provider: str = ""):
        self.path = path
        self.session_id = session_id
        self.profile_id = profile_id
        self.provider = provider
        self._bus = bus
        self._ring = ring
        self._fh = _open(path)
        self._jh = _open(jsonl_path)
        self.structured = jsonl_path is not None
        self._partial = ""          # llama.cpp may send one line as several JSON messages
        self._partial_level = "info"
        self._partial_stream = "O"

    def write(self, stream: str, text: str) -> None:
        text = text.rstrip("\r\n")
        if stream != "S" and self.provider == "llama.cpp" and text.startswith("{") and self._write_llama_json(stream, text):
            return
        self._line(stream, detect_level(text), text)

    def _write_llama_json(self, stream: str, text: str) -> bool:
        """A line of `llama-server --log-jsonl`: keep its level and message. False when it is something else."""
        try:
            obj = orjson.loads(text)
        except orjson.JSONDecodeError:
            return False
        if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
            return False
        if obj["type"] == "log" and isinstance(obj.get("msg"), str):
            level = obj.get("level")
            if level not in ("cont", "none"):   # these two continue the line before
                self._flush_partial()
            if not self._partial:
                self._partial_level = level if level in LEVELS else "info"
                self._partial_stream = stream
            *lines, self._partial = (self._partial + obj["msg"]).split("\n")
            for line in lines:
                if line.strip():
                    self._line(stream, self._partial_level, line)
            if len(self._partial) > _MAX_PARTIAL:
                self._flush_partial()
            return True
        if "data" in obj:
            self.record(obj["type"], obj["data"], source=self.provider)
            self._line(stream, "info", f"{obj['type']} {orjson.dumps(obj['data']).decode()}", jsonl=False)
            return True
        return False

    def _flush_partial(self) -> None:
        text, self._partial = self._partial, ""
        if text.strip():
            self._line(self._partial_stream, self._partial_level, text)

    def _line(self, stream: str, level: str, text: str, jsonl: bool = True) -> None:
        ts = time.time()
        if self._fh is not None:
            try:
                self._fh.write(f"{_stamp(ts)} {stream} {text}\n")
            except (OSError, ValueError):
                pass
        if jsonl:
            self._json(ts, "log", "localswitch" if stream == "S" else self.provider,
                       {"level": level, "stream": {"O": "stdout", "E": "stderr"}.get(stream), "msg": text})
        self._ring.append(Line(ts, stream, level, text))
        if self._bus is not None:
            self._bus.publish(LogLine(session_id=self.session_id, profile_id=self.profile_id, stream=stream, level=level, line=text, ts=ts))

    def record(self, type: str, data: Any, source: str = "localswitch", ts: float | None = None) -> None:
        """A typed event for the structured log only (nothing happens when that log is off)."""
        self._json(ts or time.time(), type, source, {"data": data})

    def _json(self, ts: float, type: str, source: str, fields: dict) -> None:
        if self._jh is None:
            return
        try:
            self._jh.write(orjson.dumps({"ts": ts, "time": _stamp(ts), "type": type, "source": source, **fields},
                                        default=str).decode() + "\n")
        except (OSError, ValueError, TypeError):
            pass

    def note(self, text: str) -> None:
        """A line written by Local Switch itself (marked 'S')."""
        self.write("S", text)

    def close(self) -> None:
        self._flush_partial()
        for fh in (self._fh, self._jh):
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
        self._fh = self._jh = None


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


def log_files(log_file: str | Path) -> dict[str, Path]:
    """The existing logs of the session `log_file` belongs to, by kind ('text', 'structured')."""
    found = {}
    for kind, suffix in LOG_SUFFIXES.items():
        p = Path(log_file).with_suffix(suffix)
        if p.is_file():
            found[kind] = p
    return found


def logs_size(logs_dir: Path) -> dict:
    """Bytes on disk by kind, and how many sessions they belong to."""
    sizes = dict.fromkeys(LOG_SUFFIXES, 0)
    stems = set()
    for kind, suffix in LOG_SUFFIXES.items():
        for p in logs_dir.glob(f"*{suffix}"):
            try:
                sizes[kind] += p.stat().st_size
            except OSError:
                continue   # pruned meanwhile
            stems.add(p.stem)
    return {**{f"{k}_bytes": v for k, v in sizes.items()}, "total_bytes": sum(sizes.values()), "sessions": len(stems)}


def _page(items: Iterator[dict], offset: int, limit: int, tail: bool) -> dict:
    """With tail=True and offset=0 the last `limit` items, otherwise `limit` items from `offset`."""
    if tail and offset == 0:
        buf: collections.deque[dict] = collections.deque(maxlen=limit)
        total = 0
        for item in items:
            buf.append(item)
            total += 1
        return {"total": total, "offset": max(0, total - len(buf)), "lines": list(buf)}
    out = []
    total = 0
    for item in items:
        if offset <= total < offset + limit:
            out.append(item)
        total += 1
    return {"total": total, "offset": offset, "lines": out}


def read_log_file(path: Path, q: str = "", level: str = "", offset: int = 0, limit: int = 1000, tail: bool = True) -> dict:
    """Filtered page of a session's text log."""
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

    return _page(matches(), offset, limit, tail)


def read_jsonl_file(path: Path, q: str = "", level: str = "", type: str = "", offset: int = 0, limit: int = 1000,
                    tail: bool = True) -> dict:
    """Filtered page of a session's structured log. `types` lists every record type in the file."""
    min_rank = LEVELS.index(level) if level in LEVELS else 0
    ql = q.lower()
    types: set[str] = set()

    def matches() -> Iterator[dict]:
        with open(path, "rb") as fh:
            for raw in fh:
                try:
                    obj = orjson.loads(raw)
                except orjson.JSONDecodeError:
                    continue   # the last line of a session that was cut off
                if not isinstance(obj, dict):
                    continue
                kind = str(obj.get("type"))
                types.add(kind)
                if type and kind != type:
                    continue
                lvl = obj.get("level") if obj.get("level") in LEVELS else "info"
                if LEVELS.index(lvl) < min_rank:
                    continue
                text = obj.get("msg") if kind == "log" else orjson.dumps(obj.get("data")).decode()
                if ql and ql not in f"{kind} {text}".lower():
                    continue
                source = obj.get("source")
                yield {"time": obj.get("time", ""), "stream": "S" if source == "localswitch" and kind == "log" else "O",
                       "level": lvl, "type": kind, "source": source, "line": text or "", "data": obj.get("data")}

    page = _page(matches(), offset, limit, tail)
    page["types"] = sorted(types)
    return page

"""Structured logs, log retention across formats, and the tray menu's sections."""

from __future__ import annotations

import json
import os
import subprocess
import sys

from localswitch.config import Settings
from localswitch.store.db import prune_log_files
from localswitch.store.logs import LogRing, SessionLog, log_files, logs_size, read_jsonl_file, read_log_file
from localswitch.tray import menu_sections


def records(path) -> list[dict]:
    return [json.loads(l) for l in path.read_text().splitlines()]


def test_log_format_setting():
    assert Settings().log_format == "text"
    assert Settings.model_validate({"log_format": "both"}).log_format == "both"


def test_both_formats_from_llama_json(tmp_path):
    t, j = tmp_path / "1-p.log", tmp_path / "1-p.jsonl"
    log = SessionLog(t, 1, "p", None, LogRing(), jsonl_path=j, provider="llama.cpp")
    log.note("localswitch: starting")
    log.write("O", '{"type":"log","time":5,"level":"warn","msg":"no API key\\n"}')
    log.write("O", '{"type":"log","time":6,"level":"info","msg":"loading "}')
    log.write("O", '{"type":"log","time":7,"level":"cont","msg":"model\\nnext"}')
    log.write("O", '{"type":"fit_memory_breakdown","data":{"unit":"MiB"}}')
    log.write("E", "error: plain line")
    log.write("O", '{"not": "a log record"}')
    log.record("request", {"tokens_out": 7})
    log.close()
    text = read_log_file(t)["lines"]
    assert [l["line"] for l in text] == ["localswitch: starting", "no API key", "loading model", 'fit_memory_breakdown {"unit":"MiB"}',
                                         "error: plain line", '{"not": "a log record"}', "next"]
    recs = records(j)
    logs = [(r["source"], r["level"], r["msg"]) for r in recs if r["type"] == "log"]
    assert logs == [("localswitch", "info", "localswitch: starting"), ("llama.cpp", "warn", "no API key"), ("llama.cpp", "info", "loading model"),
                    ("llama.cpp", "error", "error: plain line"), ("llama.cpp", "info", '{"not": "a log record"}'), ("llama.cpp", "info", "next")]
    assert [r["data"] for r in recs if r["type"] != "log"] == [{"unit": "MiB"}, {"tokens_out": 7}]


def test_text_only_writes_no_json(tmp_path):
    log = SessionLog(tmp_path / "1-p.log", 1, "p", None, LogRing(), provider="strata")
    log.write("O", "[strata] done: 31 tokens")
    log.record("request", {})
    log.close()
    assert not log.structured and list(log_files(tmp_path / "1-p.log")) == ["text"]


def test_read_jsonl_filters(tmp_path):
    j = tmp_path / "1-p.jsonl"
    log = SessionLog(None, 1, "p", None, LogRing(), jsonl_path=j, provider="strata")
    log.write("O", "hello")
    log.write("O", "warning: hot")
    log.record("request", {"tokens_out": 7})
    log.close()
    with open(j, "a") as f:
        f.write('{"cut off')
    d = read_jsonl_file(j)
    assert d["total"] == 3 and d["types"] == ["log", "request"]
    assert [l["line"] for l in read_jsonl_file(j, level="warn")["lines"]] == ["warning: hot"]
    assert read_jsonl_file(j, type="request")["lines"][0]["data"] == {"tokens_out": 7}
    assert read_jsonl_file(j, q="tokens_out")["total"] == 1


def test_size_and_pruning_treat_both_files_as_one_session(tmp_path):
    for i in range(1, 5):
        for suffix in (".log", ".jsonl"):
            p = tmp_path / f"{i}-p{suffix}"
            p.write_text("x" * 10)
            os.utime(p, (i, i))
    assert logs_size(tmp_path) == {"text_bytes": 40, "structured_bytes": 40, "total_bytes": 80, "sessions": 4}
    prune_log_files(tmp_path, 2, {str(tmp_path / "1-p.log")})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["1-p.jsonl", "1-p.log", "3-p.jsonl", "3-p.log", "4-p.jsonl", "4-p.log"]


def test_menu_sections():
    names = {k: k.upper() for k in "abcdefgh"}
    assert menu_sections(names, ["a", "gone", "b", "c", "d"], ["b", "e", "f", "g", "h"]) == (["a", "b", "c"], ["e", "f", "g"])
    assert menu_sections(names, [], []) == ([], [])


def test_menu_items():
    """The real menu, built with pystray's dummy backend (no tray icon appears)."""
    code = """
from types import SimpleNamespace as N
from localswitch.tray import Tray
t = Tray(N(), lambda: None)
t._snap = {"state": "ready", "profile_id": "a", "profile_name": "A", "detail": "", "profiles": {k: k.upper() for k in "abcde"},
           "recent": ["a", "b", "c", "d"], "favourites": ["b", "e"]}
print([("*" if i.checked else "") + i.text for i in t._menu().items])
"""
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**os.environ, "PYSTRAY_BACKEND": "dummy"})
    assert out.returncode == 0, out.stderr
    assert eval(out.stdout) == ["Local Switch — A ready", "- - - -", "Recently used", "*A", "★ B", "C", "- - - -", "Favourites", "E", "- - - -",
                                "Stop model", "Open window", "Quit Local Switch"]

from __future__ import annotations

import json
import os
import stat

import pytest
import yaml
from pydantic import ValidationError

from localswitch.autostart import desktop_entry
from localswitch.config import Settings, load_settings
from localswitch.metrics.parsers import StreamTap
from localswitch.profiles import Profile, ProfileStore, check_profile
from localswitch.proxy.ollama import convert_messages, show_entry, tag_entry
from localswitch.store.logs import LogRing, SessionLog, detect_level, read_log_file
from localswitch.supervisor.process import describe_returncode


def prof(**kw) -> Profile:
    base = dict(id="qwen-coder-128k", name="Qwen", provider="llama.cpp", command="llama-server -m x.gguf --port 8101",
                endpoint="http://127.0.0.1:8101/v1")
    base.update(kw)
    return Profile.model_validate(base)


# ---------------------------------------------------------------- profiles
@pytest.mark.parametrize("bad", ["Qwen", "a_b", "-a", "a-", "a--b", "", "none", "last", "x" * 65])
def test_bad_ids(bad):
    with pytest.raises(ValidationError):
        prof(id=bad)


def test_derived_urls():
    p = prof()
    assert p.health_url == "http://127.0.0.1:8101/health"
    assert p.models_url == "http://127.0.0.1:8101/v1/models"
    assert p.upstream_url("/chat/completions") == "http://127.0.0.1:8101/v1/chat/completions"
    s = prof(provider="strata", endpoint="http://127.0.0.1:8102/v1/")
    assert s.endpoint == "http://127.0.0.1:8102/v1"
    assert s.health_url == "http://127.0.0.1:8102/v1/models"
    assert prof(health="/ready").health_url == "http://127.0.0.1:8101/ready"
    assert prof(health="http://127.0.0.1:9/x").health_url == "http://127.0.0.1:9/x"
    assert p.port == 8101 and p.host == "127.0.0.1"


@pytest.mark.parametrize("bad", ["127.0.0.1:8101", "ftp://x/v1", "http://", "http://h:99999/v1", "http://h:1/v1?x=1"])
def test_bad_endpoints(bad):
    with pytest.raises(ValidationError):
        prof(endpoint=bad)


def test_unknown_fields_rejected():
    with pytest.raises(ValidationError):
        prof(temprature=0.2)


def test_argv_for_scripts_and_commands(tmp_path):
    script = tmp_path / "start.sh"
    script.write_text("#!/bin/bash\necho hi\n")
    assert prof(command=str(script)).argv() == ["/bin/bash", str(script)]  # not executable
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    assert prof(command=str(script)).argv() == [str(script)]
    assert prof(command="echo hi there").argv() == ["/bin/bash", "-c", "echo hi there"]
    home = os.path.expanduser("~")
    assert prof(command="~/x.sh").script_path() == __import__("pathlib").Path(home) / "x.sh"


def test_argv_executable_script_without_shebang(tmp_path):
    script = tmp_path / "no_shebang.sh"
    script.write_text("/bin/true\n")  # executable but no '#!' line -> ENOEXEC if exec'd directly
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    assert prof(command=str(script)).argv() == ["/bin/bash", str(script)]
    c = check_profile(prof(command=str(script)), {}, 8090)
    assert c.ok and any("no '#!' line" in w for w in c.warnings)


def test_check_profile(tmp_path):
    p = prof(command=str(tmp_path / "missing.sh"))
    c = check_profile(p, {}, 8090)
    assert any("does not exist" in e for e in c.errors)
    c = check_profile(prof(endpoint="http://127.0.0.1:8090/v1"), {}, 8090)
    assert any("Local Switch's own port" in e for e in c.errors)
    other = prof(id="other")
    assert check_profile(prof(), {"other": other}, 8090).ok  # shared port is fine
    assert not check_profile(prof(), {"qwen-coder-128k": prof()}, 8090).ok
    c = check_profile(prof(command="definitely-not-a-binary-xyz --x"), {}, 8090)
    assert c.ok and any("not found on PATH" in w for w in c.warnings)
    c = check_profile(prof(command="FOO=1 /bin/true"), {}, 8090)
    assert c.ok and not c.warnings
    c = check_profile(prof(endpoint="http://10.0.0.5:8101/v1", command="/bin/true"), {}, 8090)
    assert any("loopback" in w for w in c.warnings)


def test_yaml_roundtrip_and_store(tmp_path):
    store = ProfileStore(tmp_path)
    p = prof(command="llama-server \\\n  -m a.gguf\n  --port 8101", context=131072)
    store.save(p)
    text = (tmp_path / "qwen-coder-128k.yaml").read_text()
    assert "command: |" in text and "load_timeout_s" not in text and "tools" not in text
    loaded, errors = store.load()
    assert errors == {} and loaded["qwen-coder-128k"] == p
    store.save(prof(id="renamed"), original_id="qwen-coder-128k")
    assert sorted(x.name for x in tmp_path.iterdir()) == ["renamed.yaml"]
    assert store.delete("renamed") and not store.delete("renamed")


def test_store_reports_bad_files(tmp_path):
    (tmp_path / "a.yaml").write_text(": : :")
    (tmp_path / "b.yaml").write_text("- list")
    (tmp_path / ".hidden.yaml").write_text("ignored")
    loaded, errors = ProfileStore(tmp_path).load()
    assert loaded == {} and set(errors) == {"a.yaml", "b.yaml"}


# ---------------------------------------------------------------- settings
def test_settings_defaults_and_bad_file(tmp_path):
    s, err = load_settings(tmp_path / "missing.yaml")
    assert err is None and s.listen_port == 8090 and s.startup_profile == "none"
    f = tmp_path / "c.yaml"
    f.write_text("listen_port: 99999\n")
    s, err = load_settings(f)
    assert err and s.listen_port == 8090
    with pytest.raises(ValidationError):
        Settings(startup_profile="Bad Id")
    assert Settings(listen_host="::1").base_url == "http://[::1]:8090"


# ---------------------------------------------------------------- metrics
def _sse(obj) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


def test_stream_tap_llama_timings():
    tap = StreamTap(t_start=0.0)
    data = _sse({"choices": [{"delta": {"content": "hi"}}]}) + _sse({"choices": [{"delta": {}, "finish_reason": "stop"}],
        "timings": {"prompt_n": 90, "cache_n": 10, "prompt_per_second": 500.0, "predicted_n": 7, "predicted_per_second": 40.0}})
    # split at awkward places
    events = []
    for i in range(0, len(data), 7):
        events += tap.feed(data[i:i + 7])
    events += tap.feed(b"data: [DONE]\n\n")
    assert len(events) == 2 and tap.done and tap.finish_reason == "stop"
    m = tap.metrics(t_end=1.0)
    assert m.tokens_in == 100 and m.tokens_out == 7 and m.prefill_tps == 500.0 and m.gen_tps == 40.0
    assert not m.tokens_estimated


def test_stream_tap_usage_wins_and_estimates():
    tap = StreamTap()
    tap.feed(_sse({"choices": [{"delta": {"content": "a"}}]}) + _sse({"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 3}}))
    m = tap.metrics()
    assert m.tokens_in == 12 and m.tokens_out == 3 and m.ttft_ms is not None
    tap = StreamTap()
    tap.feed(_sse({"choices": [{"delta": {"reasoning_content": "hmm"}}]}) + _sse({"choices": [{"delta": {"content": "b"}}]}))
    m = tap.metrics()
    assert m.tokens_out == 2 and m.tokens_estimated


def test_stream_tap_ignores_garbage():
    tap = StreamTap()
    assert tap.feed(b": comment\nevent: x\ndata: {not json\ndata: [1,2]\n\n") == []
    assert tap.metrics().tokens_in is None


# ---------------------------------------------------------------- ollama
def test_convert_messages_with_tools_and_images():
    msgs = convert_messages([
        {"role": "system", "content": "s"},
        {"role": "user", "content": "look", "images": ["QUJD"]},
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "f", "arguments": {"a": 1}}}]},
        {"role": "tool", "content": "42", "tool_name": "f"},
    ])
    assert msgs[1]["content"][1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}
    call = msgs[2]["tool_calls"][0]
    assert call["function"]["arguments"] == '{"a":1}'
    assert msgs[3]["tool_call_id"] == call["id"] and msgs[3]["name"] == "f"


def test_tag_and_show_entries():
    p = prof(context=4096, vision=True)
    t = tag_entry(p, 0)
    assert t["model"] == "qwen-coder-128k" and t["modified_at"] == "1970-01-01T00:00:00Z" and len(t["digest"]) == 64
    s = show_entry(p, 0)
    assert s["capabilities"] == ["completion", "tools", "vision"]
    assert s["model_info"]["llama.cpp.context_length"] == 4096


# ---------------------------------------------------------------- logs
def test_log_level_detection():
    assert detect_level("ggml_cuda_init: error while allocating") == "error"
    assert detect_level("WARNING: deprecated flag") == "warn"
    assert detect_level("srv  load_model: loading model") == "info"
    assert detect_level("0.00.068.353 W srv  llama_server: CORS is set to allow all origins") == "warn"
    assert detect_level("0.22.360.386 I slot release: failed drafts 0") == "info"   # the engine's own mark wins over the words


def test_session_log_file_and_reader(tmp_path):
    ring = LogRing(3)
    log = SessionLog(tmp_path / "s.log", 1, "p", None, ring)
    for i in range(5):
        log.write("O", f"line {i}")
    log.write("E", "error: boom")
    log.note("localswitch: hello")
    log.close()
    assert [l.text for l in ring.lines()] == ["line 4", "error: boom", "localswitch: hello"]
    r = read_log_file(tmp_path / "s.log")
    assert r["total"] == 7 and r["lines"][-1]["stream"] == "S"
    r = read_log_file(tmp_path / "s.log", level="error")
    assert [l["line"] for l in r["lines"]] == ["error: boom"]
    r = read_log_file(tmp_path / "s.log", q="LINE", limit=2)
    assert [l["line"] for l in r["lines"]] == ["line 3", "line 4"] and r["offset"] == 3
    r = read_log_file(tmp_path / "s.log", offset=1, limit=2, tail=False)
    assert [l["line"] for l in r["lines"]] == ["line 1", "line 2"]


# ---------------------------------------------------------------- misc
def test_describe_returncode():
    assert describe_returncode(-9) == "killed by SIGKILL"
    assert describe_returncode(139) == "exit code 139 (SIGSEGV)"
    assert describe_returncode(1) == "exit code 1"


def test_desktop_entry_quotes():
    e = desktop_entry(["/home/u/my apps/localswitch", "run"])
    assert 'Exec="/home/u/my apps/localswitch" run' in e


def test_cli_delete_offline(paths, monkeypatch, capsys):
    from helpers import write_profile
    from localswitch.__main__ import main
    from localswitch.profiles import ProfileStore
    write_profile(paths, "keep-me")
    write_profile(paths, "junk-one")
    write_profile(paths, "junk-two")
    monkeypatch.setattr("localswitch.__main__.Paths.from_env", classmethod(lambda cls: paths))
    monkeypatch.setattr("localswitch.__main__._running", lambda: False)
    assert main(["delete", "-y", "nope"]) == 1                     # unknown id: nothing touched
    monkeypatch.setattr("builtins.input", lambda _: "n")
    assert main(["delete", "junk-one"]) == 1                       # declined
    assert main(["delete", "-y", "junk-one", "junk-two"]) == 0
    profiles, _ = ProfileStore(paths.profiles_dir).load()
    assert set(profiles) == {"keep-me"}
    assert ProfileStore(paths.profiles_dir).delete("../config") is False


def test_base_url_wildcard_uses_loopback():
    from localswitch.config import Settings
    assert Settings(listen_host="0.0.0.0").base_url == "http://127.0.0.1:8090"
    assert Settings(listen_host="::").base_url == "http://[::1]:8090"
    assert Settings(listen_host="192.168.1.5").base_url == "http://192.168.1.5:8090"

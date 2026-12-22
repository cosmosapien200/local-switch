# Local Switch

**Switch between local LLM setups by picking a model in your editor.**

If you tinker with local inference, you probably keep a pile of launch scripts: same model, different context sizes,
KV-cache types, offload settings, engines. Trying one means stopping the server, starting another script, waiting,
and fixing your client config. Local Switch removes that step.

Each launch setup becomes a **profile**. Local Switch exposes every profile as a model on one endpoint
(`http://127.0.0.1:8090`). Pick a model in OpenCode (or any OpenAI/Ollama client) and Local Switch stops the running
engine, waits for its VRAM and port to be released, starts the one you picked, and answers the request. No manual
reloading, no config edits.

```
OpenCode ──► Local Switch :8090 ──► one engine at a time (llama.cpp / Strata) :8189
             picks profile, swaps,
             streams the answer back
```

## Features

- **Swap on request**: asking for a different model swaps engines automatically. Requests already streaming finish first.
- **Clean handover**: the whole process tree is stopped, then Local Switch waits for VRAM and the port to be released before starting the next engine. No OOMs from overlap.
- **OpenAI and Ollama APIs**: `/v1` and `/api`. OpenCode's Ollama provider discovers every profile, with context length and tool support.
- **Web UI** (`/ui/`): live prefill and generation speed, CPU/RAM/GPU/VRAM charts, the engine log, per-profile history (load times, tokens, speeds, crashes) and a profile editor.
- **Tray icon and notifications**: see the state and switch between your 3 last used and 3 favourite profiles (star them on the Profiles page) from the panel; get notified on load, ready, stop and crash.
- **Crash handling**: one automatic restart, and the engine's last log line in the notification.

Works with llama.cpp (`llama-server`) and Strata on Linux. NVIDIA GPU readings come from NVML.

## Install

Needs Python 3.11+ and [uv](https://docs.astral.sh/uv/). PyGObject (system package) is needed for the tray.

```bash
git clone https://github.com/cosmosapien200/local-switch.git
cd local-switch
uv venv --system-site-packages .venv
uv pip install -e .
ln -s "$PWD/.venv/bin/localswitch" ~/.local/bin/localswitch
localswitch run
```

Open <http://127.0.0.1:8090/ui/>, or run `localswitch autostart on` to start it at login.

## Add your setups

Add one YAML file per setup to `~/.config/localswitch/profiles/`, or use the **New profile** button in the UI.
The command is usually your existing start script:

```yaml
id: qwen4-llama-256k                 # the model name clients see
name: Qwen4 · llama.cpp · 256k
provider: llama.cpp                  # llama.cpp or strata
command: ~/.models/start_qwen4_256k.sh
endpoint: http://127.0.0.1:8189/v1   # where the engine serves its OpenAI API
context: 262144                      # shown to clients
```

Optional fields: `tools` (default true), `vision` (default false), `video` (default false: OpenAI `video_url` parts with a data: or http(s) URL are sampled into up to 8 frames with ffmpeg and sent as pictures; set `max_frames` in the part for up to 32), `load_timeout_s` (default 600), `health`, `upstream_model`.
Profiles can share a port. Changes are picked up live. Check them all with `localswitch check`.

## Connect OpenCode

Local Switch exposes an Ollama-compatible `/api/tags` endpoint, so OpenCode v2 discovers every profile automatically — no manual model list needed.

In `~/.config/opencode/opencode.json`:

```json
{
  "providers": {
    "ollama": {
      "name": "Local Switch",
      "settings": {
        "baseURL": "http://127.0.0.1:8090/v1"
      }
    }
  }
}
```

Every profile appears as `ollama/<id>` (e.g. `ollama/qwen4-strata-256k`). Picking one loads it; swapping to a different profile stops the current engine, waits for VRAM and the port to be released, then starts the new one.

Other clients: use `http://127.0.0.1:8090/v1` as an OpenAI base URL (any API key, model = profile id), or `http://127.0.0.1:8090` as an Ollama host.

Other clients: use `http://127.0.0.1:8090/v1` as an OpenAI base URL (any API key, model = profile id), or
`http://127.0.0.1:8090` as an Ollama host.

## Let your coding agent manage profiles (MCP)

Local Switch is also an MCP server, at `http://127.0.0.1:8090/mcp` (streamable HTTP). For Claude Code:

```bash
claude mcp add --transport http --scope user local-switch http://127.0.0.1:8090/mcp
```

For OpenCode v2, in `opencode.json`:

```json
{ "mcp": { "servers": { "local-switch": { "type": "remote", "url": "http://127.0.0.1:8090/mcp" } } } }
```

Tools: `list_profiles`, `get_profile`, `create_profile`, `update_profile`, `get_settings`, `update_settings` (not the network
settings). It can't load, stop or delete a profile. A profile holds a shell command, so anyone who can reach the port can
add one that runs when it is loaded; keep that in mind when listening on `0.0.0.0`.

## Commands

| Command | Does |
|---|---|
| `localswitch run` | Start (tray + API + UI). `--no-tray` for headless |
| `localswitch swap <id>` / `stop` | Load a profile / stop the engine |
| `localswitch status` / `list` | What's running / all profiles |
| `localswitch delete <id>...` | Delete profiles (asks first) |
| `localswitch check` | Validate settings and profiles |
| `localswitch open` | Open the web UI |
| `localswitch autostart on\|off` | Start at login |

## Files

| | |
|---|---|
| Settings | `~/.config/localswitch/config.yaml` (or the Settings page) |
| Profiles | `~/.config/localswitch/profiles/*.yaml` |
| History and engine logs | `~/.local/share/localswitch/` |

### Engine logs

Settings → Storage picks what is kept per session, from the next model load on (`log_format` in `config.yaml`):

- `text` (default): the engine's output as plain lines, `logs/<session>-<profile>.log`.
- `structured`: one JSON object per line, `logs/<session>-<profile>.jsonl`.
- `both`.

Structured records have a `type`: `log` (level and message), `request` (tokens, speeds, time to first token, as measured by
Local Switch), and what the engine offers: llama.cpp's own JSON log (`--log-jsonl`, switched on through its environment
variable; older builds get their text lines wrapped), or Strata's `engine` facts and `engine_request` records (cache reuse,
draft acceptance, expert-cache hits) read from its `/metrics` page. None of these add prompts or answers.

```bash
jq -c 'select(.type == "request") | .data' ~/.local/share/localswitch/logs/*.jsonl
```

## Development

```bash
uv pip install -e '.[test]'
.venv/bin/python -m pytest tests -q                                # unit + integration, using a fake engine
SOAK_SWAPS=1000 .venv/bin/python -m pytest tests/soak -m soak -s   # swap soak test
```

---

Made with [Claude](https://claude.ai).

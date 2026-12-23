<div align="center">

# Local Switch

**All your local LLM setups behind one endpoint. Pick a model in your editor, and the right engine starts.**

Python 3.11+ · Linux · llama.cpp · Strata · OpenAI and Ollama APIs

[Install](#install) · [First model](#first-model) · [Add a profile](#add-a-profile) · [Connect a client](#connect-a-client) · [MCP server](#mcp-server) · [Logs](#engine-logs)

<img src="docs/images/live.jpg" alt="Live page: prefill and generation speed, CPU, RAM, GPU and VRAM charts" width="100%">

<sub>Screenshots use demo data; the speeds are not benchmarks.</sub>

</div>

## Why

If you run models locally, you probably have a pile of launch scripts: the same model with different context sizes, KV-cache
types, offload settings or engines. Trying another one means stopping a server, starting a script, waiting, and fixing your
client's config.

With Local Switch, each script becomes a **profile**, and every profile shows up as a model on one address. Ask for a
different model, and it swaps the engine for you.

```mermaid
flowchart LR
    A["OpenCode or any<br>OpenAI / Ollama client"] -->|"model = profile id"| B["Local Switch<br>:8090"]
    B -->|"stops the old engine,<br>waits for VRAM,<br>starts the new one"| C["One engine at a time<br>llama.cpp or Strata"]
    C -->|"streamed answer"| A
```

## Features

- 🔀 **Swap on request.** Running requests get time to finish, then VRAM and the port are released before the next engine starts.
- 🔌 **OpenAI and Ollama APIs.** OpenCode finds every profile by itself, with its context length and capabilities.
- 📊 **Web UI.** Live speeds and hardware use, per-profile history, the engine log and a profile editor.
- 🖥️ **Tray icon.** Your 3 last used and 3 favourite profiles, one click away, plus desktop notifications.
- 🧾 **Structured logs.** Optional JSON lines with a record per request, next to the plain text log.
- 🤖 **MCP server.** Your coding agent creates profiles and fetches logs for you.
- 🧭 **Guided setup.** A prompt for your coding agent that takes you from nothing to a working engine, model and profile.
- 📦 **One-command install and update.** App menu entry and start at login included, no root needed.
- 🖼️ **Images and video.** Images pass straight through; video is sampled into frames for vision models.
- 🛟 **Crash handling.** One automatic restart, and the engine's last log line in the notification.

## Install

For Linux, without root:

```bash
git clone https://github.com/cosmosapien200/local-switch.git
cd local-switch
./install.sh
```

This adds Local Switch to your application menu, starts it at login (`--no-autostart` to skip that) and puts `localswitch` in
`~/.local/bin`. You can delete the folder afterwards.

| | |
|---|---|
| Update | `localswitch update` |
| Remove | `localswitch uninstall` (keeps profiles and history) |
| Repair, after a system Python upgrade | `bash ~/.local/share/localswitch-app/install.sh` |

You need Python 3.11+ and git; [uv](https://docs.astral.sh/uv/) is used when present. The tray icon needs a few system packages, and the
installer shows the command for Arch, Debian, Ubuntu, Fedora and openSUSE and asks first. Without a tray, as on stock GNOME, use the
web page. GPU readings need an NVIDIA card. So far it has only been tried on Arch with KDE; see [TODO.md](TODO.md).

## First model

Local Switch does not include an engine or a model. On first start its page offers a **setup prompt for your coding agent**: copy it, paste it into
Claude Code, OpenCode or another agent on the same machine, and it checks your hardware, asks a few questions, helps you pick llama.cpp or
Strata with a model that fits, and creates the profile. The prompt is also under Settings, and [here](src/localswitch/ui/agent-setup.md).

## Add a profile

Use **New profile** in the web UI, [ask your coding agent](#mcp-server), or add a file to `~/.config/localswitch/profiles/`,
named after its id:

```yaml
# qwen4-llama-256k.yaml
id: qwen4-llama-256k                 # the model name clients see
name: Qwen4 · llama.cpp · 256k
provider: llama.cpp                  # or strata
command: ~/models/start_qwen4.sh     # your existing script, or a full command
endpoint: http://127.0.0.1:8189/v1   # where that server listens
context: 262144
```

Changes are picked up live, and profiles can share a port because only one runs at a time.

<img src="docs/images/profiles.jpg" alt="Profiles page with four profiles, two of them starred" width="100%">

<details>
<summary><b>Optional fields</b></summary>

| Field | Default | Meaning |
|---|---|---|
| `tools` | `true` | The model supports tool calling |
| `vision` | `false` | The server accepts images |
| `video` | `false` | Accept OpenAI `video_url` parts (data: or http(s) URLs). They become up to 8 frames, or up to 32 with `max_frames`. Needs `vision` and ffmpeg |
| `load_timeout_s` | `600` | How long the engine may take to become ready |
| `health` | `/health` (llama.cpp), `/v1/models` (Strata) | Full URL to check for readiness |
| `upstream_model` | first model listed | Model name the engine expects |

</details>

## Connect a client

**OpenCode v2**, in `~/.config/opencode/opencode.json`. Every profile then appears as `ollama/<id>`:

```json
{
  "providers": {
    "ollama": {
      "name": "Local Switch",
      "settings": { "baseURL": "http://127.0.0.1:8090/v1" }
    }
  }
}
```

| Other clients | Address |
|---|---|
| OpenAI-compatible | `http://127.0.0.1:8090/v1`, any API key, model = profile id |
| Ollama | `http://127.0.0.1:8090` |

## MCP server

> [!NOTE]
> Tested with OpenCode and a local Qwen4. Claude Code connects, but a full agent run with it is still on the
> [list of pending tests](PENDING_TESTS.md).

Two chores are easier to hand to an agent, including one running on a local model:

- **Creating profiles.** Writing one by hand means getting the script, port, context length and capabilities to agree. Your
  agent can read a profile you already have, write the new script, check the result and save it.
- **Analysing logs.** Your agent finds the right sessions, downloads their logs with `curl`, and studies them with whichever
  tools or MCP servers you like.

```bash
claude mcp add --transport http --scope user local-switch http://127.0.0.1:8090/mcp
```

<details>
<summary><b>OpenCode v2 and other agents</b></summary>

In `opencode.json`:

```json
{ "mcp": { "servers": { "local-switch": { "type": "remote", "url": "http://127.0.0.1:8090/mcp" } } } }
```

Any other agent: add a remote (streamable HTTP) MCP server with the address `http://127.0.0.1:8090/mcp`. The Settings page
shows these with your own address filled in.

<img src="docs/images/mcp.jpg" alt="MCP panel on the Settings page" width="100%">

</details>

Then ask for what you want:

> *Create a Local Switch profile for `~/models/start_qwen.sh`, like my existing Qwen one.*
>
> *Get the logs of my Strata sessions from the last 24 hours and find out why some requests were slow.*

| Tool | What it does |
|---|---|
| `list_profiles`, `get_profile` | View profiles, including the launch command |
| `create_profile`, `update_profile` | Check and save a profile, or only check it with `dry_run` |
| `list_sessions` | Find past runs by time, name, id or command pattern, engine, capabilities or outcome; sorted and paged |
| `get_log_link` | A temporary, resumable download link for one session's log |
| `get_settings`, `update_settings` | View and change settings, except the network and MCP ones |

There is no tool to load, stop or delete a profile. Download links expire after 10 minutes; change that in the MCP panel
on the Settings page.

## Engine logs

Every session, meaning one run of a profile, keeps its own log. Choose the format under Settings → Storage; it applies the
next time a model loads.

| Format | File | Content |
|---|---|---|
| Text (default) | `.log` | The engine's output as plain lines |
| Structured | `.jsonl` | One JSON object per line, including a record per request |
| Both | both | |

<img src="docs/images/structured-log.jpg" alt="Structured log with engine, request and engine_request records" width="100%">

| Record `type` | From | Content |
|---|---|---|
| `log` | everything | Level and message |
| `request` | Local Switch | Tokens, speeds and time to first token |
| `engine`, `engine_request` | Strata | Engine facts; cache reuse, draft acceptance and expert-cache hits per request |

llama.cpp's own JSON log (`--log-jsonl`) is switched on for you. Builds without that option have their text lines wrapped
instead.

```bash
jq -c 'select(.type == "request") | .data' ~/.local/share/localswitch/logs/*.jsonl
```

The History page shows how much space the logs take, next to per-profile speeds, load times and crashes:

<img src="docs/images/history.jpg" alt="History page with per-profile statistics and tokens per day" width="100%">

## Security

Local Switch has **no login**. By default it only listens on your own machine.

If you set `listen_host: 0.0.0.0`, everyone who can reach the port can use your models and add or edit profiles, through the
web UI or MCP. A profile contains a shell command that runs when it is loaded, so only do this on a network you trust.

## Commands

| Command | Does |
|---|---|
| `localswitch run` | Start the tray, API and web UI (`--no-tray` for headless, `--open` to open the page) |
| `localswitch swap <id>` | Load a profile |
| `localswitch stop` | Stop the engine |
| `localswitch status`, `list` | What is running, all profiles |
| `localswitch check` | Validate the settings and every profile |
| `localswitch delete <id>...` | Delete profiles (asks first) |
| `localswitch open` | Open the web UI |
| `localswitch quit` | Stop the engine and quit |
| `localswitch update`, `uninstall` | Update or remove an installed copy |
| `localswitch menu on\|off` | Application menu entry |
| `localswitch autostart on\|off\|status` | Start at login |

## Files

| | |
|---|---|
| Settings | `~/.config/localswitch/config.yaml` |
| Profiles | `~/.config/localswitch/profiles/*.yaml` |
| History and logs | `~/.local/share/localswitch/` |
| Program, when installed with `install.sh` | `~/.local/share/localswitch-app/`, command in `~/.local/bin/localswitch` |
| Start at login | `~/.config/systemd/user/localswitch.service`, or `~/.config/autostart/localswitch.desktop` without systemd |

## Development

```bash
uv venv --system-site-packages .venv
uv pip install -e '.[test]'
.venv/bin/localswitch run
.venv/bin/python -m pytest tests -q    # uses a fake engine: no GPU or model needed
```

[AGENTS.md](AGENTS.md) explains how the code is laid out, for AI agents and people alike. [TODO.md](TODO.md) lists larger plans, and
[PENDING_TESTS.md](PENDING_TESTS.md) what is built but not yet proven.

---

<div align="center"><sub>Made with <a href="https://claude.ai">Claude</a></sub></div>

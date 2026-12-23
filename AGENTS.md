# Working on Local Switch

Local Switch runs **one** local LLM engine (llama.cpp or Strata) at a time behind one port, and swaps it when a client asks for
another model. A *profile* is a launch command plus the endpoint it serves on. A *session* is one run of a profile.
[README.md](README.md) covers what users see; this file covers what you need to change the code.

## Rules

1. **Never disturb the live instance.** The maintainer runs Local Switch on port 8090, from this very checkout or from an installed
   copy, with an engine on 8189 that is busy with real work. Do not restart, stop or swap it, load models, or use the GPU unless asked to in
   the current task. Reading `GET /ui/api/status` is fine.
2. **UI edits are live at once** when it runs from this checkout. `src/localswitch/ui/` is served from disk, while the running Python process keeps its old
   code. For larger changes use a `git worktree`. New UI code must cope with a backend that lacks the new field or route: hide
   or disable the control.
3. **Do not touch the user's files:** `~/.config/localswitch/`, `~/.local/share/localswitch/`, `~/.local/share/localswitch-app/`,
   `~/.local/bin/localswitch`, their autostart and menu entries, launch scripts, or `~/.config/opencode/`. Tests and demos use temporary folders.
4. **No `sudo`. Commit or push only when asked.**
5. **Be honest about testing.** Whatever has not been tried for real goes into [PENDING_TESTS.md](PENDING_TESTS.md); tick or
   remove items once they pass.

## Commands

```bash
uv venv --system-site-packages .venv && uv pip install -e '.[test]'
.venv/bin/python -m pytest tests -q                         # about 2 minutes, fake engine, no GPU
.venv/bin/python -m pytest tests/unit -q                    # a few seconds
.venv/bin/python -m pytest tests -q -k video                # one topic
node --check --input-type=module < src/localswitch/ui/app.js
bash -n install.sh
```

In a worktree, prefix with `PYTHONPATH=$PWD/src`: the venv's editable install points at the main checkout.
`tests/soak` (many swaps, slow) only runs with `-m soak`. `tests/integration/test_swap.py` takes most of the time; the test files do not depend
on each other, so they can run side by side. The oldest supported Python is 3.11.

**Trying the installer or a second instance** without touching the real one: set `HOME` and `XDG_RUNTIME_DIR` to temporary folders, unset
`XDG_CONFIG_HOME`, `XDG_DATA_HOME` and `XDG_STATE_HOME`, put another `listen_port` in its `config.yaml`, and set `BROWSER=true` so no page opens.
`LOCALSWITCH_REPO=file:///path/to/clone` makes updates come from a local clone. A second instance with the real `XDG_RUNTIME_DIR`
finds the lock, opens the web page and exits.

## How it fits together

One asyncio loop runs in a worker thread and owns everything. The main thread runs only the GTK tray.

```
client ─► proxy/routes.py ─► ProxyCall (proxy/forward.py) ─► supervisor.lease(profile) ─► engine
                                     │                            └ loads or swaps when needed
                                     └► RequestFinished on the EventBus ─► store, live charts, structured log
```

- `Core` (`app.py`) builds and connects all parts. Request handlers reach it with `core_of(request)`.
- Only the **supervisor's reconcile task** starts or stops engines. Everything else states a wish (`swap_to`, `stop`, `lease`).
- Parts talk through the **EventBus** (`events.py`). Callbacks run on the loop thread and must be quick.
- Profiles and settings are YAML files. Profile files are re-read every 2 seconds, so edits need no restart.

## Where things are

All under `src/localswitch/`:

| File | Responsibility |
|---|---|
| `app.py` | `Core`, HTTP server, `LocalOnly` (Host/Origin checks), startup, shutdown and quit |
| `__main__.py` | Command line |
| `config.py` | `Settings`, `config.yaml` |
| `profiles.py` | `Profile` model, `check_profile`, `ProfileStore` |
| `events.py` | Event types and the bus |
| `paths.py` | Where files go (XDG folders); `atomic_write` |
| `tray.py`, `notify.py` | Tray icon, notifications |
| `autostart.py`, `desktop.py` | Start at login (systemd user service, else XDG entry); application menu entry |
| `supervisor/supervisor.py` | State machine: load, swap, drain, crash and restart, session log lifecycle |
| `supervisor/process.py` | Starts and stops the engine's whole process tree |
| `supervisor/health.py`, `gpu.py` | Readiness and port checks; NVML readings |
| `proxy/routes.py`, `forward.py` | `/v1` and `/api` endpoints; streaming to the engine |
| `proxy/ollama.py`, `video.py` | Ollama translation; video to frames |
| `metrics/parsers.py`, `live.py`, `sampler.py` | Token speeds; last 5 minutes; CPU, RAM and GPU samples |
| `metrics/strata.py` | Strata's `/metrics` records into the structured log |
| `store/db.py`, `logs.py` | SQLite history and log pruning; text and JSONL logs |
| `api/routes.py` | `/ui/api`: the web UI's backend |
| `api/mcp.py`, `mcp_logs.py`, `downloads.py` | `/mcp` server, log search, expiring download links |
| `ui/` | Plain HTML, CSS and ES modules; no build step and no dependencies |

`ui/agent-setup.md` is the prompt users paste into their coding agent; `{{BASE}}` becomes the address of the page. Keep it in step with
the MCP tools and profile fields.

`install.sh` (repo root) installs, updates and removes, with one environment per version under `~/.local/share/localswitch-app`. It is also shipped
inside the package, because the installed copy runs updates. Updates install the newest commit on `main`, so whatever is pushed reaches users.
[TODO.md](TODO.md) lists known larger gaps, such as other GPUs and distributions.

Tests: `tests/fake_engine.py` imitates both engines (slow loads, crashes, ignored SIGTERM), and `tests/helpers.py` has
`running(paths)`, which starts a complete app in a temporary folder.

## Recipes

- **New setting:** field with a default in `config.py`; control in `ui/index.html`; load and save it in `app.js`
  (`loadSettings`, `settings-save`). Agents may change it over MCP unless it is listed in `USER_SETTINGS` in `api/mcp.py`.
- **New profile field:** `Profile` in `profiles.py`, plus the defaults list in `to_yaml`; form field in the UI;
  `PROFILE_FIELDS` in `api/mcp.py`; the README's field table.
- **New MCP tool:** write a function `(core, args) -> dict`, sync or async, raise `ToolError` with a message the agent can act on,
  and register it with `_tool(...)` in `TOOLS`. Arguments are checked against its schema first.
- **New event for the UI:** dataclass in `events.py`; add its name to the list in `/ui/api/events` and a listener in `app.js`.
- **New database column:** add it with `ALTER TABLE` in `Store._open`, only when missing. Old rows hold `NULL`.
- **Saving profiles or settings from new code:** use `apply_profile` and `apply_settings` in `api/routes.py`, so every path
  runs the same checks.

## Easy to get wrong

- `Profile` rejects unknown fields; `Settings` ignores them. Adding a profile field makes older versions refuse that file.
- All SQLite access goes through `Store._run` (one thread). Never use the connection directly.
- Do not block the loop: use `asyncio.to_thread` for file work.
- A session's log may be `.log`, `.jsonl` or both. Use `session_logs()` or `log_files()`, never the `log_file` column alone.
- Engines run in their own process group and may start children; always stop them through `EngineProcess.stop`.
- State-changing HTTP routes call `require_json`, which stops other websites from triggering them.
- The app has no login, and a profile is a shell command. Keep the `LocalOnly` checks, and think of LAN users when adding a route.
- `base_url` maps `0.0.0.0` to loopback. For links handed to a remote client, use the address the request came in on.
- UI tab changes use `location.replace`, so the tab keeps a single history entry and can close itself when the app quits.
- Tray menus cannot scroll: the desktop draws them. Keep them short.
- In an installed copy the code sits in a folder per version. For anything that must survive an update (autostart, menu entry), use
  `launch_command()`, not `sys.argv[0]`.
- Tests must never reach the real `systemctl --user`; patch `autostart._systemctl`.
- `pkill -f` or `pgrep -f` with a pattern that is in your own command line kills your own shell.

## Style

Match the code around you: type hints, short docstrings that say *why*, lines up to about 140 characters, few dependencies.
User-facing text is plain and short. When behaviour changes, update README.md, and this file if the layout changes.

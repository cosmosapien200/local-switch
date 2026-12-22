# Pending tests

Features that are written but not yet proven in real use. Tick an item when it passes; remove a section once it is all ticked.

**Before starting:** these need a Local Switch restart (`Quit` in the tray, then `localswitch run`), which stops the loaded
model. Items marked **GPU** load a model. Do them when no inference is running.

## 1. MCP server (`/mcp`): nothing has been run yet

Only the syntax was checked. `src/localswitch/api/mcp.py` is new, and saving profiles and settings in `api/routes.py` was
moved into functions shared with the web UI, so re-check those too.

- [ ] The existing test suite still passes: `.venv/bin/python -m pytest tests -q`
- [ ] Automated tests written for `/mcp` (the cases below, with a temporary config folder)

Protocol:
- [ ] `initialize`, `tools/list` and `ping` answer correctly; a notification gets an empty 202
- [ ] GET answers 405; bad JSON, an unknown method and an unknown tool give proper errors
- [ ] A request from a foreign browser Origin gets 403

Tools:
- [ ] `list_profiles` and `get_profile` match the Profiles page
- [ ] `create_profile` writes the YAML file, and the profile appears in the UI and in `/api/tags` without a restart
- [ ] `create_profile` with `dry_run` writes nothing
- [ ] `create_profile` refuses an id in use, an id whose YAML file is broken, a missing script, a bad id, an unknown field
      and Local Switch's own port, each with a message an agent can act on
- [ ] `update_profile` changes only the given fields; `null` resets one; a running profile keeps running
- [ ] `update_settings` saves; it refuses `listen_host`, `listen_port`, `allowed_origins` and unknown names
- [ ] No tool call loads or stops a model

Real agents:
- [ ] Claude Code: the command shown in the UI connects, and it can create a working profile from a plain request
- [ ] OpenCode v2: the JSON shown in the UI connects, and it can do the same
- [ ] From another machine on the LAN

UI:
- [ ] Settings page shows the MCP panel with the right address, also when opened through the LAN address
- [ ] Creating, editing, renaming and deleting profiles, and saving settings, still work in the web UI

## 2. Tray menu

Menu contents are covered by automated tests; the real panel is not.

- [ ] Shows "Recently used" (3) and "Favourites" (3) in the desktop panel, with the running profile marked
- [ ] Starring a profile and switching profiles update the open tray without a restart
- [ ] Clicking an entry in each section loads that profile (**GPU**)

## 3. Structured logs

Tested with fake engines. The Strata reader was also checked once against a live engine, and llama.cpp's JSON log without a model.

- [ ] Strata, `Both`: a real session gives a readable text log plus `engine`, `engine_request` and `request` records (**GPU**)
- [ ] llama.cpp mainline, `Both`: levels and messages are right, and lines are not split or missing (**GPU**)
- [ ] llama.cpp codacus fork: still starts with the setting on, and its text lines are wrapped (**GPU**; this profile has not loaded before)
- [ ] `Structured` alone: the live log on the Live page still works (**GPU**)
- [ ] No noticeable drop in tokens/s with structured logs on (**GPU**)
- [ ] The size on the History page matches `du -cb ~/.local/share/localswitch/logs/*`

## 4. Older items never checked in real use

- [ ] Tray `Quit` closes the web UI tab in Brave (tested only in another browser)
- [ ] OpenCode can attach an image with the Qwen4 vision profile (**GPU**; tested only with direct API calls)
- [ ] Video from an http(s) link (**GPU**; tested only with embedded data)

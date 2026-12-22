# Pending tests

Features that are written but not yet proven in real use. Tick an item when it passes; remove a section once it is all ticked.

**Before starting:** these need a Local Switch restart (`Quit` in the tray, then `localswitch run`), which stops the loaded
model. Items marked **GPU** load a model. Do them when no inference is running.

## 1. MCP server (`/mcp`): nothing has been run yet

Only the syntax was checked. `mcp.py`, `mcp_logs.py` and `downloads.py` in `src/localswitch/api/` are new, and saving profiles and settings in `api/routes.py` was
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
- [ ] `update_settings` saves; it refuses `listen_host`, `listen_port`, `allowed_origins`, `mcp` and unknown names
- [ ] No tool call loads or stops a model
- [ ] Wrong argument types, unknown enum values and out-of-range numbers give clear errors

Log search (`list_sessions`):
- [ ] The existing history database gets its new `profile_json` column on first start, and old sessions still show
- [ ] New sessions show the command as it was when they ran, also after the profile is edited or deleted
- [ ] Each filter alone and combined: `match` (plain and wildcard, with `match_in`), `provider`, `capabilities`, `since`/`until`
      (ISO and ages like `24h`), `ended_by`, `log_format`, `include_without_logs`
- [ ] Every `sort` key in both orders, `limit`/`offset`, and `total`; the running session is listed as `running`

Log links (`get_log_link`):
- [ ] The returned curl command downloads a file identical to the one on disk, for text and structured logs
- [ ] Pause and resume: `curl --limit-rate 50k`, stop it, run the same command again; the result is identical
- [ ] Resuming with a new link after the first expired, and resuming a finished download
- [ ] A running session's log downloads cleanly while it grows
- [ ] The link stops working after the set time and after a Local Switch restart; a changed or guessed token fails
- [ ] An agent on another LAN machine gets a link with an address that works from there
- [ ] Expiry field in the MCP panel: shows 10 by default, saves, refuses 0 and 1441; `update_settings` cannot change it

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

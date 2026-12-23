# Pending tests

Features that are written but not yet proven in real use. Tick an item when it passes; remove a section once it is all ticked.

Everything else that was listed here passed on 2026-12-23: the MCP server (automated in `tests/integration/test_mcp.py`, plus real
curl downloads and OpenCode with a local Qwen4), the tray menu in the KDE panel, structured logs with Strata and both llama.cpp
builds, the web UI, and image and video input.

## MCP server

- [ ] Claude Code creates a working profile from a plain request. It connects (`claude mcp list`), but the agent run needs a signed-in CLI.
- [ ] An agent on another LAN machine connects and downloads a log. The addresses it gets are right; a container on this machine
      could not reach port 8090, probably because of the `ufw` firewall.

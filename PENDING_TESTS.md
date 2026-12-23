# Pending tests

Features that are written but not yet proven in real use. Tick an item when it passes; remove a section once it is all ticked.

Everything else that was listed here passed on 2026-12-23: the MCP server (automated in `tests/integration/test_mcp.py`, plus real
curl downloads and OpenCode with a local Qwen4), the tray menu in the KDE panel, structured logs with Strata and both llama.cpp
builds, the web UI, and image and video input.

## MCP server

- [ ] Claude Code creates a working profile from a plain request. It connects (`claude mcp list`), but the agent run needs a signed-in CLI.
- [ ] An agent on another LAN machine connects and downloads a log. The addresses it gets are right; a container on this machine
      could not reach port 8090, probably because of the `ufw` firewall.

## Installer and other distributions

Tested on Arch with KDE only: install, update, failed update, repair message and uninstall in throwaway home folders, with `uv` and with plain
`venv`; the systemd service with a temporary unit, including restart after a crash; and the test suite on Python 3.11 and 3.14.

- [ ] Real install on the maintainer's machine: the menu entry and icon show up, and it starts at the next login
- [ ] `localswitch update` from one version to the next against GitHub (installing from GitHub and "up to date" work)
- [ ] Debian, Ubuntu, Fedora and openSUSE: `./install.sh`, the tray package names it prints, the test suite, and the tray in GNOME and KDE
- [ ] A window manager without a desktop (Sway, Hyprland) and a machine without a display

## Agent setup prompt

- [ ] A coding agent follows the prompt from start to finish on a machine without an engine
- [ ] The copy button on a page opened through a LAN address, where browsers offer no clipboard API

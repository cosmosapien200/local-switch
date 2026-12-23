# To do

Bigger pieces of work that are known but not started. Things that are built and only need testing are in [PENDING_TESTS.md](PENDING_TESTS.md).

## Running on other people's machines

From reading the code on 2026-12-23. What already works everywhere: no paths or model names of the author's machine are in the code,
folders follow the XDG rules, Python 3.11 to 3.14, and running without a GPU, a tray or systemd.

- [ ] **GPU readings for AMD and Intel.** Load and VRAM come only from NVIDIA's library (`supervisor/gpu.py`). On other cards models still run,
      but the charts are empty, a "GPU readings unavailable" notice stays on screen, and a swap does not wait until the old model's VRAM is
      free. AMD exposes both numbers in `/sys/class/drm/card*/device/` (`gpu_busy_percent`, `mem_info_vram_used`).
- [ ] **A tray without system packages.** The icon needs PyGObject, GTK 3 and Ayatana AppIndicator from the distribution, and
      the distribution's own Python. Speaking the tray protocol (StatusNotifierItem) directly over D-Bus would remove all of that. Stock GNOME
      shows no tray icons without an extension either way; there, quit from Settings, the menu entry or `localswitch quit`.
- [ ] **Old distributions.** Where Python is older than 3.11 (Ubuntu 22.04), the installer needs `uv`, and there is no tray icon.
- [ ] **Native packages** (AUR, .deb, .rpm), so Local Switch updates along with the system. Needs numbered releases first.
- [ ] **Autostart without systemd or a desktop** (OpenRC, runit, dinit, or a plain window manager on such a system).
      Now: a systemd user service, else a desktop autostart entry, which bare window managers ignore.
- [ ] **Autostart on machines nobody logs in to.** The systemd service starts at login; a server also needs `loginctl enable-linger`.
- [ ] **More engines.** Only llama.cpp and Strata are known. Ollama, vLLM and others may work as `llama.cpp` with a `health` address.
- [ ] **macOS and Windows.** Linux only today: process groups, signals, tray, autostart and file locking all assume it.

## Before sharing the project

- [ ] The GitHub repository is private, so installing and updating only works for people with access to it.
- [ ] `pyproject.toml` says MIT, but there is no `LICENSE` file.
- [ ] There is no login. That is fine on one machine, but not when it is opened to a shared network.

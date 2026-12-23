"""Command line: `localswitch run` starts the app; other commands talk to a running instance."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
import webbrowser

from . import __version__
from .config import load_settings
from .paths import Paths
from .profiles import ProfileStore, check_profile


def _api(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    settings, _ = load_settings(Paths.from_env().config_file)
    url = settings.base_url + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": str(e)}
    except (urllib.error.URLError, OSError) as e:
        print(f"Local Switch is not running at {settings.base_url} ({e})", file=sys.stderr)
        sys.exit(2)


def cmd_run(args) -> int:
    from .app import run_app
    return run_app(tray=not args.no_tray, verbose=args.verbose, open_ui=args.open)


def cmd_check(args) -> int:
    paths = Paths.from_env()
    settings, serr = load_settings(paths.config_file)
    bad = False
    print(f"config:   {paths.config_file}{'' if paths.config_file.exists() else ' (not created yet, defaults used)'}")
    if serr:
        print(f"  ERROR {serr}")
        bad = True
    print(f"profiles: {paths.profiles_dir}")
    profiles, errors = ProfileStore(paths.profiles_dir).load()
    for name, e in errors.items():
        print(f"  ERROR {name}: {e}")
        bad = True
    for p in profiles.values():
        c = check_profile(p, {k: v for k, v in profiles.items() if k != p.id}, settings.listen_port)
        mark = "ok   " if c.ok else "ERROR"
        print(f"  {mark} {p.id:<28} {p.provider:<10} {p.endpoint}")
        for e in c.errors:
            print(f"        error: {e}")
            bad = True
        for w in c.warnings:
            print(f"        warning: {w}")
    sp = settings.startup_profile
    if sp not in ("none", "last") and sp not in profiles:
        print(f"  ERROR startup_profile '{sp}' does not exist")
        bad = True
    if not profiles and not errors:
        print("  (no profiles yet)")
    return 1 if bad else 0


def cmd_status(args) -> int:
    code, data = _api("GET", "/ui/api/status")
    if code != 200:
        print(data.get("error", data), file=sys.stderr)
        return 1
    s = data["supervisor"]
    line = f"{s['state']}"
    if s["profile_id"]:
        line += f": {s['profile_name']} ({s['profile_id']})"
    if s.get("detail"):
        line += f" - {s['detail']}"
    print(line)
    if s.get("inflight"):
        print(f"requests in flight: {s['inflight']}")
    if s.get("waiting"):
        print("waiting: " + ", ".join(f"{k}×{v}" for k, v in s["waiting"].items()))
    print(f"endpoint: {data['base_url']}/v1 (OpenAI)  {data['base_url']} (Ollama)  UI: {data['base_url']}/ui/")
    return 0


def cmd_swap(args) -> int:
    code, data = _api("POST", "/ui/api/swap", {"id": args.profile})
    if code >= 400:
        print(data.get("error", data), file=sys.stderr)
        return 1
    print(f"switching to {args.profile}")
    return 0


def cmd_stop(args) -> int:
    code, data = _api("POST", "/ui/api/stop", {})
    if code >= 400:
        print(data.get("error", data), file=sys.stderr)
        return 1
    print("stopping")
    return 0


def cmd_quit(args) -> int:
    code, data = _api("POST", "/ui/api/quit", {})
    if code >= 400:
        print(data.get("error", data), file=sys.stderr)
        return 1
    print("quitting")
    return 0


def cmd_menu(args) -> int:
    from .desktop import disable_menu, enable_menu
    if args.action == "on":
        print(f"added to the application menu: {enable_menu()}")
    else:
        print(f"removed from the application menu: {disable_menu()}")
    return 0


def cmd_installer(args) -> int:
    """update and uninstall: done by the installer's launcher before Python starts, so this is another kind of install."""
    print(f"This copy was not installed with install.sh, so it cannot {args.cmd} itself.\n"
          "For a git checkout, use `git pull` and restart Local Switch.", file=sys.stderr)
    return 1


def _running() -> bool:
    settings, _ = load_settings(Paths.from_env().config_file)
    try:
        with urllib.request.urlopen(settings.base_url + "/ui/api/status", timeout=3):
            return True
    except (urllib.error.URLError, OSError):
        return False


def cmd_delete(args) -> int:
    paths = Paths.from_env()
    store = ProfileStore(paths.profiles_dir)
    profiles, _ = store.load()
    missing = [i for i in args.profiles if i not in profiles and not store.path_for(i).exists()]
    if missing:
        print(f"no such profile: {', '.join(missing)} (see `localswitch list`)", file=sys.stderr)
        return 1
    if not args.yes:
        print("Delete these profiles? Their YAML files are removed; their history stays.")
        for i in args.profiles:
            print(f"  {i}" + (f"  ({profiles[i].name})" if i in profiles else ""))
        try:
            if input("Type y to delete: ").strip().lower() not in ("y", "yes"):
                print("nothing deleted")
                return 1
        except EOFError:
            print("nothing deleted (no answer; pass -y to skip the question)", file=sys.stderr)
            return 1
    live = _running()
    bad = 0
    for i in args.profiles:
        if live:
            code, data = _api("DELETE", f"/ui/api/profiles/{i}")
            if code >= 400:
                print(f"{i}: {data.get('error', data)}", file=sys.stderr)
                bad += 1
                continue
        else:
            store.delete(i)
        print(f"deleted {i}")
    return 1 if bad else 0


def cmd_list(args) -> int:
    paths = Paths.from_env()
    profiles, errors = ProfileStore(paths.profiles_dir).load()
    for p in profiles.values():
        ctx = f"{p.context:,} ctx" if p.context else ""
        print(f"{p.id:<30} {p.provider:<10} {ctx:<12} {p.name}")
    for name, e in errors.items():
        print(f"(invalid) {name}: {e}", file=sys.stderr)
    return 0


def cmd_open(args) -> int:
    settings, _ = load_settings(Paths.from_env().config_file)
    webbrowser.open(settings.base_url + "/ui/")
    return 0


def cmd_autostart(args) -> int:
    from .autostart import autostart_status, disable_autostart, enable_autostart
    if args.action == "on":
        print(f"autostart enabled: {enable_autostart()}")
    elif args.action == "off":
        print(f"autostart disabled: {disable_autostart()}")
    else:
        st = autostart_status()
        print(f"autostart {'enabled' if st['enabled'] else 'disabled'}: {st['path']}")
        if st["exec"]:
            print(f"  runs: {st['exec']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="localswitch", description="Run one local LLM profile at a time behind one endpoint.")
    ap.add_argument("--version", action="version", version=f"localswitch {__version__}")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("run", help="start Local Switch (tray, API and web UI)")
    p.add_argument("--no-tray", action="store_true", help="run without a tray icon")
    p.add_argument("--open", action="store_true", help="also open the web UI")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(fn=cmd_run)
    sub.add_parser("check", help="validate the settings and every profile").set_defaults(fn=cmd_check)
    sub.add_parser("list", help="list profiles").set_defaults(fn=cmd_list)
    sub.add_parser("status", help="show what the running instance is doing").set_defaults(fn=cmd_status)
    p = sub.add_parser("swap", help="load a profile (stopping the current one)")
    p.add_argument("profile")
    p.set_defaults(fn=cmd_swap)
    sub.add_parser("stop", help="stop the running profile").set_defaults(fn=cmd_stop)
    p = sub.add_parser("delete", help="delete profiles (removes their YAML files)")
    p.add_argument("profiles", nargs="+", metavar="profile")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    p.set_defaults(fn=cmd_delete)
    sub.add_parser("open", help="open the web UI").set_defaults(fn=cmd_open)
    sub.add_parser("quit", help="stop the engine and quit Local Switch").set_defaults(fn=cmd_quit)
    p = sub.add_parser("menu", help="add or remove the application menu entry")
    p.add_argument("action", choices=["on", "off"])
    p.set_defaults(fn=cmd_menu)
    sub.add_parser("update", help="install the latest version").set_defaults(fn=cmd_installer)
    sub.add_parser("uninstall", help="remove Local Switch, keeping profiles and history").set_defaults(fn=cmd_installer)
    p = sub.add_parser("autostart", help="start Local Switch at login")
    p.add_argument("action", choices=["on", "off", "status"])
    p.set_defaults(fn=cmd_autostart)

    args = ap.parse_args(argv)
    if not getattr(args, "fn", None):
        ap.print_help()
        return 0
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    sys.exit(main())

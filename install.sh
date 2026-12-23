#!/usr/bin/env bash
# Installs Local Switch for the current user, on any Linux desktop. No root needed, except for optional tray packages.
#
#   ./install.sh               install, or repair (from this checkout, or from GitHub when run on its own)
#   ./install.sh --update      install the latest version from GitHub  (same as: localswitch update)
#   ./install.sh --uninstall   remove it, keeping profiles and history (same as: localswitch uninstall)
#   -y, --yes                  don't ask anything: installs system packages when needed (sudo may ask for a password)
#   --no-autostart             don't start Local Switch at login (default: on; an update keeps what you have)
#   --no-system-packages       never touch system packages; without them there may be no tray icon
#
# Each version gets its own Python environment under ~/.local/share/localswitch-app. The previous one is kept, so a running
# Local Switch is not disturbed by an update, and a failed update changes nothing.
set -euo pipefail

REPO=${LOCALSWITCH_REPO:-https://github.com/cosmosapien200/local-switch.git}
APP="${XDG_DATA_HOME:-$HOME/.local/share}/localswitch-app"
LAUNCHER="$HOME/.local/bin/localswitch"
MARK="# Local Switch launcher, written by install.sh"
MIN_PY="3.11"

say()  { printf '%s\n' "$*"; }
step() { printf '\033[1m%s\033[0m\n' "$*"; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

mode=install yes=0 system=1 autostart=1
for arg in "$@"; do
  case $arg in
    --update) mode=update ;;
    --uninstall) mode=uninstall ;;
    -y|--yes) yes=1 ;;
    --no-autostart) autostart=0 ;;
    --no-system-packages) system=0 ;;
    -h|--help) sed -n '2,13s/^# \{0,1\}//p' "$0"; exit 0 ;;
    *) die "unknown option $arg (see --help)" ;;
  esac
done
[ "$(id -u)" -ne 0 ] || die "run this as your normal user, not as root"
[ "$(uname -s)" = Linux ] || die "Local Switch supports Linux only"

ours() { [ -f "$LAUNCHER" ] && [ ! -L "$LAUNCHER" ] && grep -qF "$MARK" "$LAUNCHER"; }
running() { ours && "$LAUNCHER" status >/dev/null 2>&1; }

# ------------------------------------------------------------------ uninstall
if [ "$mode" = uninstall ]; then
  running && die "Local Switch is running. Quit it first (this stops the loaded model): localswitch quit"
  if ours; then
    "$LAUNCHER" menu off || true
    "$LAUNCHER" autostart off || true
    rm -f "$LAUNCHER"
  fi
  rm -rf "$APP"
  say "Local Switch is removed. Your profiles, settings and history are still in:"
  say "  ${XDG_CONFIG_HOME:-$HOME/.config}/localswitch"
  say "  ${XDG_DATA_HOME:-$HOME/.local/share}/localswitch"
  exit 0
fi

# ------------------------------------------------------------------ system packages, for the tray icon only
py_ok()  { "$1" -c "import sys; sys.exit(sys.version_info < tuple(map(int, '$MIN_PY'.split('.'))))" 2>/dev/null; }
tray_ok() {
  "$1" - 2>/dev/null <<'PY'
import gi
gi.require_version("Gtk", "3.0")
try:
    gi.require_version("AyatanaAppIndicator3", "0.1")
except ValueError:
    gi.require_version("AppIndicator3", "0.1")
PY
}
tray_packages() {   # the command that installs them here, or nothing when the distribution is not known
  if have pacman; then echo "sudo pacman -S --needed python-gobject gtk3 libayatana-appindicator"
  elif have apt-get; then echo "sudo apt-get install -y python3-venv python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1"
  elif have dnf; then echo "sudo dnf install -y python3-gobject gtk3 libayatana-appindicator-gtk3"
  elif have zypper; then echo "sudo zypper install -y python3-gobject python3-gobject-Gdk typelib-1_0-Gtk-3_0 typelib-1_0-AyatanaAppIndicator3-0_1"
  fi
}

# The distribution's own Python comes first: only that one can use the distribution's tray packages.
PY=""
for c in /usr/bin/python3 python3; do
  if have "$c" && py_ok "$c"; then PY=$(command -v "$c"); break; fi
done

if [ -n "$PY" ] && ! tray_ok "$PY"; then
  cmd=$(tray_packages)
  say "The tray icon needs a few system packages${cmd:+:}"
  if [ -z "$cmd" ]; then
    say "PyGObject, GTK 3 and the Ayatana AppIndicator library, with their GObject introspection files."
  else
    say "  $cmd"
    answer=n
    if [ "$system" = 1 ] && [ "$yes" = 1 ]; then answer=y
    elif [ "$system" = 1 ] && [ -t 0 ]; then read -r -p "Install them now? [y/N] " answer; fi
    case $answer in [yY]*) $cmd || say "That did not work; continuing without the tray icon." ;; esac
  fi
  tray_ok "$PY" || say "Continuing without a tray icon. Local Switch works without it, through its web page."
fi

# ------------------------------------------------------------------ what to install
here=$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)
if [ "$mode" = install ] && [ -n "$here" ] && grep -qs '^name = "localswitch"' "$here/pyproject.toml"; then
  source=$here version=checkout
else
  have git || die "git is needed to download Local Switch"
  commit=$(git ls-remote "$REPO" HEAD | cut -f1) || true
  [ -n "$commit" ] || die "cannot reach $REPO (is the network up, and may you read that repository?)"
  source="git+$REPO@$commit" version=${commit:0:12}
  if [ "$mode" = update ] && [ "$(cat "$APP/version" 2>/dev/null)" = "$version" ] && ours && "$LAUNCHER" --version >/dev/null 2>&1; then
    say "Local Switch is up to date ($version)."
    exit 0
  fi
fi

# ------------------------------------------------------------------ the new environment, beside the current one
if [ -e "$LAUNCHER" ] && [ ! -L "$LAUNCHER" ] && ! ours; then die "$LAUNCHER exists and is not from this installer; move it away first"; fi
mkdir -p "$APP" "$(dirname "$LAUNCHER")"
new="$APP/env-$(date +%Y%m%d-%H%M%S)"
trap 'rm -rf "$new"' EXIT
step "Installing Local Switch ($version)"
if have uv; then
  if [ -n "$PY" ]; then uv venv -q --system-site-packages --python "$PY" "$new"
  else
    say "No Python $MIN_PY or newer found; uv will provide one (without a tray icon)."
    uv venv -q --python 3.12 "$new"
  fi
  uv pip install -q --refresh-package localswitch --python "$new/bin/python" "$source"   # uv would reuse an older build of a checkout
else
  [ -n "$PY" ] || die "Python $MIN_PY or newer is needed. Install it, or install uv (https://docs.astral.sh/uv/), and run this again"
  "$PY" -m venv --system-site-packages "$new" || die "could not create a Python environment (Debian and Ubuntu need: sudo apt-get install python3-venv)"
  "$new/bin/python" -m pip install -q --disable-pip-version-check "$source"
fi
"$new/bin/localswitch" --version >/dev/null || die "the new version does not start; nothing was changed"

# ------------------------------------------------------------------ switch over
previous=$(readlink "$APP/current" 2>/dev/null || true)
ln -sfn "$(basename "$new")" "$APP/current.new" && mv -T "$APP/current.new" "$APP/current"
trap - EXIT
cp "$("$new/bin/python" -c 'import localswitch, pathlib; print(pathlib.Path(localswitch.__file__).parent / "install.sh")')" "$APP/install.sh"
echo "$version" > "$APP/version"

[ ! -L "$LAUNCHER" ] || say "Replacing the link $LAUNCHER -> $(readlink "$LAUNCHER")"
rm -f "$LAUNCHER"   # never write through a link
cat > "$LAUNCHER" <<SH
#!/usr/bin/env bash
$MARK
app=$(printf %q "$APP")
case "\${1:-}" in
  update|uninstall) cmd=\$1; shift; exec bash "\$app/install.sh" "--\$cmd" "\$@" ;;
esac
if ! "\$app/current/bin/python" -c 'import localswitch' 2>/dev/null; then
  msg="Local Switch cannot start, probably because the system's Python was upgraded. To repair it, run: bash \"\$app/install.sh\""
  echo "\$msg" >&2
  command -v notify-send >/dev/null && notify-send -a "Local Switch" "Local Switch needs a repair" "\$msg"
  exit 1
fi
export LOCALSWITCH_LAUNCHER=$(printf %q "$LAUNCHER")
exec "\$app/current/bin/localswitch" "\$@"
SH
chmod +x "$LAUNCHER"
"$LAUNCHER" menu on >/dev/null
if [ "$mode" = install ] && [ -z "$previous" ] && [ "$autostart" = 1 ]; then "$LAUNCHER" autostart on >/dev/null || say "Could not turn on starting at login."; fi

for old in "$APP"/env-*; do   # keep the previous version: it may still be running
  case $(basename "$old") in "$(basename "$new")"|"$previous") ;; *) rm -rf "$old" ;; esac
done

# ------------------------------------------------------------------ done
step "Done."
if "$LAUNCHER" status >/dev/null 2>&1; then
  say "Local Switch is running and keeps using the old version. When no model is busy: localswitch quit, then start it again."
else
  say "Start \"Local Switch\" from your application menu, or run: localswitch run --open"
fi
say "Starting at login: $("$LAUNCHER" autostart status | head -n 1 | cut -d: -f1). Change it with: localswitch autostart on|off"
say "To update later: localswitch update"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) say "Note: ~/.local/bin is not in your PATH, so in a terminal use $LAUNCHER" ;; esac

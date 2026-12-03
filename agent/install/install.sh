#!/bin/sh
# Bot Office device companion: user-level install (no root, no open port, no pip, no network needed to install).
#   ./install.sh                      install or update; uses the server in server.txt next to this script
#   ./install.sh --pair ABCD-EFGH     ...and pair with the one-time code from Bot Office (Settings > Computers)
#   ./install.sh --server https://HOST [--pair CODE]
# Then press Activate in Bot Office after checking the fingerprint this prints. Undo: ./uninstall.sh
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
SERVER=""; CODE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --server) SERVER=${2:?--server needs a URL}; shift 2 ;;
    --pair) CODE=${2:?--pair needs the code}; shift 2 ;;
    -h|--help) sed -n '2,7p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
die() { echo "install.sh: $*" >&2; exit 1; }
[ "$(id -u)" -ne 0 ] || die "run this as your own user, not root (no sudo)"
[ -n "$SERVER" ] || { [ -f "$HERE/server.txt" ] && SERVER=$(tr -d ' \n\r' < "$HERE/server.txt"); }
case "$SERVER" in *"
"*) die "the server URL has a line break";; esac
printf '%s' "$SERVER" | grep -Eq '^https://[A-Za-z0-9.-]+(:[0-9]+)?/?$' || die "give the Bot Office URL: --server https://HOST"
PY=$(command -v python3 || true)
[ -n "$PY" ] || die "python3 is missing"
case "$PY" in *[!A-Za-z0-9/._-]*) die "python3 path has unusual characters: $PY";; esac
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || die "python3 is $("$PY" -V 2>&1); 3.10 or newer is needed"
"$PY" -c 'import ssl, asyncio, json' || die "this python3 lacks ssl/asyncio"
[ -d "$HERE/payload/botoffice_agent" ] && [ -d "$HERE/payload/websockets" ] || die "payload/ is missing next to install.sh"

LIB="$HOME/.local/share/botoffice-agent/lib"
BIN="$HOME/.local/bin"
CFG="${XDG_CONFIG_HOME:-$HOME/.config}/botoffice-agent"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
umask 077
mkdir -p "$(dirname "$LIB")" "$BIN" "$CFG" "$UNIT_DIR"
rm -rf "$LIB.new"
cp -R "$HERE/payload" "$LIB.new"
rm -rf "$LIB.old"; [ -d "$LIB" ] && mv "$LIB" "$LIB.old"
mv "$LIB.new" "$LIB"; rm -rf "$LIB.old"

# the launcher: this python3, isolated from PYTHONPATH and user site-packages, with only our lib on the path
cat > "$BIN/botoffice-agent.new" <<LAUNCH
#!$PY -sE
import sys
sys.path.insert(0, "$LIB")
from botoffice_agent.cli import main
raise SystemExit(main())
LAUNCH
chmod 700 "$BIN/botoffice-agent.new"; mv "$BIN/botoffice-agent.new" "$BIN/botoffice-agent"

if [ ! -f "$CFG/config.toml" ]; then
  cat > "$CFG/config.toml" <<CONF
# Bot Office device companion (botoffice-agent). Restart after editing: systemctl --user restart botoffice-agent
server = "$SERVER"
# the device token in a 0600 file here (works for the user service without an unlocked keyring);
# "auto" uses the desktop keyring (secret-tool) when it is there
token_store = "file"
CONF
elif ! grep -q "^server *= *\"$SERVER\"" "$CFG/config.toml"; then
  echo "note: $CFG/config.toml already exists and was left alone; its server line should be: server = \"$SERVER\""
fi
[ -f "$CFG/deny.toml" ] || cat > "$CFG/deny.toml" <<'DENY'
# Your own additions to the built-in deny-lists (they only add; Bot Office cannot change this file).
# paths = ["~/Private", "~/.aws", "~/.kube"]
# commands = ['\bgit\s+push\b']
DENY
cp "$HERE/botoffice-agent.service" "$UNIT_DIR/botoffice-agent.service"
"$BIN/botoffice-agent" --version >/dev/null || die "the agent does not start with $PY"
echo "installed botoffice-agent $("$BIN/botoffice-agent" --version) for $(id -un) (python: $("$PY" -V 2>&1))"

HAVE_SYSTEMD=0
systemctl --user show-environment >/dev/null 2>&1 && HAVE_SYSTEMD=1
if [ -n "$CODE" ]; then
  "$BIN/botoffice-agent" pair "$CODE" --server "$SERVER" --force
fi
if [ "$HAVE_SYSTEMD" = 1 ]; then
  systemctl --user daemon-reload
  # the confirm pop-up and screenshots need the desktop session
  systemctl --user import-environment DISPLAY WAYLAND_DISPLAY XAUTHORITY DBUS_SESSION_BUS_ADDRESS 2>/dev/null || true
  systemctl --user enable botoffice-agent.service >/dev/null 2>&1
  if "$BIN/botoffice-agent" status >/dev/null 2>&1 && [ -f "$CFG/device.json" ]; then
    systemctl --user restart botoffice-agent.service
    echo "service started: systemctl --user status botoffice-agent"
  else
    echo "not paired yet: run  $0 --pair CODE  (code from Bot Office, Settings > Computers > Add computer)"
  fi
else
  echo "no systemd user session here: run  $BIN/botoffice-agent run  yourself (it reconnects on its own)"
fi
case ":$PATH:" in *":$BIN:"*) ;; *) echo "note: add $BIN to PATH to type botoffice-agent directly";; esac

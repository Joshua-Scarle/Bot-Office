#!/bin/sh
# Remove the Bot Office device companion from this computer (user level).
#   ./uninstall.sh           stop it, forget the pairing (token), remove the program and the service
#   ./uninstall.sh --purge   also remove config.toml, deny.toml and the local audit log
# Also press Revoke for this computer in Bot Office (Settings > Computers).
set -eu
PURGE=0; [ "${1:-}" = "--purge" ] && PURGE=1
CFG="${XDG_CONFIG_HOME:-$HOME/.config}/botoffice-agent"
STATE="${XDG_STATE_HOME:-$HOME/.local/state}/botoffice-agent"
UNIT="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/botoffice-agent.service"
if systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user disable --now botoffice-agent.service 2>/dev/null || true
fi
pkill -u "$(id -u)" -f "$HOME/.local/bin/botoffice-agent run" 2>/dev/null || true
[ -x "$HOME/.local/bin/botoffice-agent" ] && "$HOME/.local/bin/botoffice-agent" unpair || true
rm -f "$UNIT" "$HOME/.local/bin/botoffice-agent"
rm -rf "$HOME/.local/share/botoffice-agent"
systemctl --user daemon-reload 2>/dev/null || true
if [ "$PURGE" = 1 ]; then rm -rf "$CFG" "$STATE"; echo "removed, including config and the local audit log"
else echo "removed; kept $CFG (config, deny.toml) and $STATE (audit log). --purge removes them too"; fi
echo "Now press Revoke for this computer in Bot Office (Settings > Computers)."

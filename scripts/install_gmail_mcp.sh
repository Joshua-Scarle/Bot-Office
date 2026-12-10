#!/usr/bin/env bash
# Wire the Gmail MCP (bin/gmail-mcp-safe) into every engine Bot-Office runs. Idempotent; backs up what it edits
# as <file>.bak-pre-gmail-<date>. Does not sign in (that is `gmail-auth`, by the owner) and writes no secret.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROXY="${GMAIL_MCP_PROXY:-$ROOT/bin/gmail-mcp-safe}"
VENV="$HOME/.local/share/workspace-mcp/.venv"
STAMP="$(date +%Y%m%d)"
[ -x "$PROXY" ] || { echo "no $PROXY" >&2; exit 1; }
if [ ! -x "$VENV/bin/workspace-mcp" ]; then
  mkdir -p "$HOME/.local/share/workspace-mcp"
  uv venv --python 3.12 "$VENV"
  uv pip install --python "$VENV/bin/python" "workspace-mcp==2.10.0"
fi
umask 077
mkdir -p "$HOME/.config/bot-office/gmail/credentials"
chmod 700 "$HOME/.config/bot-office/gmail" "$HOME/.config/bot-office/gmail/credentials"
# the one account the connection serves: GMAIL_ACCOUNT=<address> on the first run (kept out of the repo)
if [ -n "${GMAIL_ACCOUNT:-}" ]; then printf '%s\n' "$GMAIL_ACCOUNT" | tr 'A-Z' 'a-z' > "$HOME/.config/bot-office/gmail/account"; fi
backup() { [ -f "$1" ] && [ ! -f "$1.bak-pre-gmail-$STAMP" ] && cp -p "$1" "$1.bak-pre-gmail-$STAMP"; true; }

python3 - "$PROXY" "$STAMP" <<'PY'
import json, os, re, sys
proxy, stamp = sys.argv[1], sys.argv[2]
home = os.path.expanduser("~")
def backup(path):
    if os.path.isfile(path) and not os.path.exists(f"{path}.bak-pre-gmail-{stamp}"):
        import shutil; shutil.copy2(path, f"{path}.bak-pre-gmail-{stamp}")
def load(path):
    if not os.path.exists(path):
        return {}
    with open(path) as handle:   # an unreadable or commented file stops the script rather than being overwritten
        return json.load(handle)
def save(path, data):
    backup(path)
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        json.dump(data, handle, indent=2); handle.write("\n")
    os.chmod(tmp, os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o600)
    os.replace(tmp, path)
# Claude Code (user scope) and Antigravity (agy) and Cursor: mcpServers {command, args}
entry = {"command": proxy, "args": []}
for path, key in ((os.path.join(home, ".claude.json"), "mcpServers"),
                  (os.path.join(home, ".gemini", "config", "mcp_config.json"), "mcpServers"),
                  (os.path.join(home, ".cursor", "mcp.json"), "mcpServers")):
    data = load(path)
    claude = path.endswith(".claude.json")
    server = dict(entry, type="stdio", env={}) if claude else entry
    if data.setdefault(key, {}).get("gmail") != server:
        data[key]["gmail"] = server
        save(path, data)
        print("wired", path)
# OpenCode: mcp {gmail: {type: local, command: [..], enabled: true}}
path = os.path.join(home, ".config", "opencode", "opencode.jsonc")
data = load(path)
want = {"type": "local", "command": [proxy], "enabled": True}
if data.setdefault("mcp", {}).get("gmail") != want:
    data["mcp"]["gmail"] = want
    save(path, data)
    print("wired", path)
# Claude: deny any send-ish gmail tool even under bypassPermissions (the proxy lists none; belt and braces)
path = os.path.join(home, ".claude", "settings.json")
data = load(path)
deny = data.setdefault("permissions", {}).setdefault("deny", [])
extra = [t for t in ("mcp__gmail__send_gmail_message", "mcp__gmail__send_gmail_draft", "mcp__gmail__forward_gmail_message",
                     "mcp__gmail__manage_gmail_filter", "mcp__gmail__delete_gmail_draft") if t not in deny]
if extra:
    deny.extend(extra)
    save(path, data)
    print("claude deny rules added", len(extra))
# Codex: TOML table appended once (only the tools the proxy lists)
path = os.path.join(home, ".codex", "config.toml")
text = open(path).read() if os.path.exists(path) else ""
if "[mcp_servers.gmail]" not in text:
    backup(path)
    tools = ["search_gmail_messages", "get_gmail_message_content", "get_gmail_messages_content_batch",
             "get_gmail_attachment_content", "get_gmail_thread_content", "get_gmail_threads_content_batch",
             "list_gmail_labels", "manage_gmail_label", "modify_gmail_message_labels",
             "batch_modify_gmail_message_labels", "draft_gmail_message"]
    block = ('\n[mcp_servers.gmail]\nargs = []\ncommand = "%s"\nenabled_tools = [%s]\n'
             % (proxy, ", ".join(json.dumps(t) for t in tools)))
    with open(path, "a") as handle:
        handle.write(block)
    print("wired", path)
PY
"$PROXY" --refresh || echo "note: tool cache not built (fine before sign-in; the proxy lists the tools once signed in)"

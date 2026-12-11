# Gmail for Bot-Office bots (1.1.11)

One account: the owner's Gmail, named in `~/.config/bot-office/gmail/account` (not in the repo). Bots can **search and read mail, list and change labels, and create, update and list drafts**.
Bots cannot send, forward, delete, change filters or settings. A message goes out when the owner opens the draft in Gmail and presses Send.

## How it is built

- Server: [`workspace-mcp`](https://github.com/taylorwilsdon/google_workspace_mcp) 2.10 (MIT, Python), installed in
  `~/.local/share/workspace-mcp/.venv`, run only through `bin/gmail-mcp-safe`.
- `bin/gmail-mcp-safe` (stdlib proxy, same idea as `railway-mcp-readonly`):
  1. starts the server with `--permissions gmail:drafts` (read, labels, drafts: no send tool is registered);
  2. an allowlist (`ALLOWED`), fail closed: a tool a later version adds stays hidden until reviewed;
  3. refuses `draft_gmail_message` with `action=delete` (permanent) and any `user_google_email` that is not that account;
  4. answers `initialize` and `tools/list` itself and starts the real server only on the first tool call (about 100 MB each, and many bots run at once);
  5. without a stored sign-in, a tool call returns "Gmail is not connected yet" and starts nothing;
  6. the child gets no `BOT_OFFICE_*` environment, and local file attachments are off (`WORKSPACE_MCP_DISABLE_LOCAL_FILES`).
- Tokens: `~/.config/bot-office/gmail/` (directory 700, files 600): `client_secret.json`, `credentials/<account>.json`, `account`.
  The path is in `SECRET_MARKERS` (rules.py and bin/bot-office-gate), so a command or tool that names it is refused as a protected path, in YOLO too.
- Wired by `scripts/install_gmail_mcp.sh` (idempotent): `~/.claude.json` (user scope), `~/.codex/config.toml`, `~/.config/opencode/opencode.jsonc`,
  `~/.gemini/config/mcp_config.json` (Antigravity `agy mcp`) and `~/.cursor/mcp.json`. Claude's `~/.claude/settings.json` also denies any `mcp__gmail__send*`, `forward*` name.

## Why a send can never go out without a card

| Layer | What it does |
| --- | --- |
| No send tool | The Gmail server has no send, forward or draft-send tool for any engine, hooked or not (opencode and restricted Codex have no gate hook). |
| Proxy allowlist | Even if the server adds one, `gmail-mcp-safe` neither lists nor forwards it. |
| Gate (send class) | A connector tool whose name sends (`send_*`, `reply`, `forward`, `drafts_send`, `draftsSend`, ...) or a shell send always asks. Locked on; no allow rule, class switch, bot setting, run kind, **YOLO** or per-bot YOLO opens it (`Rules._decide`: a send is treated like a sudo hard stop; `issue_ticket` too). |
| CLI flags | `--dangerously-skip-permissions` (Claude, agy), `--dangerously-bypass-approvals-and-sandbox` (Codex): the PreToolUse hook still runs; Claude's deny rules apply under bypass. |
| Token folder | Protected path: a bot cannot name the token files in a command to call the Gmail API itself. (A same-user process that hides the path can; this is a tripwire, not a sandbox, as docs/APPROVALS.md says.) |

Tests: `tests/test_gmail_guard.py`, `tests/test_yolo_mode.py::test_mode_and_never`.

## One-time sign-in (owner)

Google needs a Desktop-app OAuth client in the owner's own Google Cloud project. Then, on the VPS (never from a bot's task: `gmail-auth` refuses to run inside one):

1. Google Cloud Console: new project, enable the **Gmail API**, OAuth consent screen (External; add his Gmail as a test user; then **Publish app** so it is "In production":
   in Testing mode Google expires the refresh token after 7 days), Credentials, **Create OAuth client ID**, type **Desktop app**, download the JSON.
2. `gmail-auth set-account <his Gmail address>`; `gmail-auth set-client < client_secret.json` (stdin, so the secret is in no command line).
3. `gmail-auth start` prints a Google link. Open it in a browser signed in to that account and approve every box (the app is unverified: Advanced, then continue).
   The browser then lands on `http://localhost:8765/?state=...&code=...` and shows "can't connect": that is expected. Copy that whole address.
4. `gmail-auth finish '<that address>'` stores the tokens (mode 600) and checks it is the configured account. A different account is refused and nothing is stored.

## Operations

- Status: `gmail-auth status`. Revoke: `gmail-auth revoke`.
- After upgrading workspace-mcp: `bin/gmail-mcp-safe --refresh` (rebuilds the cached tool list; it prints any tool it hides).
- Unattended strict Claude runs (trigger) refuse every MCP tool except the first-party team server (claude.py): Gmail is not available there.
- In "normal" Permissions, draft and label calls ask like any connector write; in YOLO (the default) they run, and only a send asks.

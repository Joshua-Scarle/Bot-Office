# Google Sheets Control Plane Bridge (`bot-office-sheets-bridge`)

A lightweight, loopback-only daemon that mirrors Bot-Office state into one shared Google Sheet and executes an explicit allowlist of commands queued by an external assistant (such as Gemini) — with zero shell prompts, no custom subdomain, and no public internet exposure of Bot-Office.

## Architecture

- **Loopback only:** The bridge runs on the same VPS as Bot-Office and talks exclusively to `http://127.0.0.1:8787` (or another configured loopback port) using the local bearer token. Non-loopback URLs are rejected at startup.
- **Google Service Account auth:** Authenticates to the Google Sheets v4 API using a dedicated Service Account JSON key (`mode 0600`) shared only with the single control-plane spreadsheet.
- **No external client lock-in:** Uses direct Sheets v4 REST calls with `valueInputOption=RAW` and exponential backoff with jitter (capped at 60 s) on HTTP `429` and `5xx`.

## 6-Tab Schema & Strict Write Ownership

| Tab | Owner | Columns | Notes |
| --- | --- | --- | --- |
| `Meta` | VPS only | `key`, `value` | `bridge_version`, `bo_version`, `last_sync_utc`, `last_cmd_poll_utc`, `bridge_health`, `allowed_actions` |
| `Bots` | VPS only (hash-gated, ~30 s) | `bot_id`, `name`, `status`, `current_task`, `last_turn_utc`, `last_status_line`, `unread_count` | Rewritten only when the SHA-256 hash of rows changes (or on `refresh_state`) |
| `Inbox_Questions` | VPS only (hash-gated) | `item_id`, `bot_name`, `kind`, `created_utc`, `summary`, `full_text` | Open questions and Needs-you items (excluding approvals); `full_text` truncated at 45,000 chars |
| `Approvals` | VPS only (hash-gated) | `card_id`, `bot_name`, `action_type`, `status`, `created_utc`, `expires_utc`, `summary` | Read-only mirror of Bot-Office approval cards |
| `Command_Queue` | Gemini appends; VPS updates `G:H` only | `cmd_id`, `created_utc`, `actor`, `action`, `target_bot`, `payload_json`, `status`, `processed_utc` | Gemini appends rows with `status=PENDING`; VPS updates only `status` and `processed_utc` |
| `Command_Results` | VPS append-only | `cmd_id`, `completed_utc`, `ok`, `http_or_exit_code`, `summary`, `response_json` | `response_json` truncated at 45,000 chars |

## Security Controls

1. **Formula-injection defense:** Every Sheets write uses `valueInputOption="RAW"` and neutralizes leading formula trigger characters (`=`, `+`, `-`, `@`, `\t`, `\r`) on non-numeric strings.
2. **Idempotency ledger:** Processed `cmd_id` values are atomically claimed in `~/.local/state/bot-office-sheets-bridge/seen.db` (`mode 0600`, SQLite WAL) before execution so a command is never executed twice. Duplicate rows are marked `DUPLICATE`.
3. **Hard server-side allowlist:** Only eight actions are permitted:
   - `assign_task` → `POST /v1/bots/{bot_id}/tasks`
   - `send_message` → `POST /v1/bots/{bot_id}/messages`
   - `reply_question` → `POST /v1/bots/{bot_id}/questions/{question_id}/answer`
   - `read_report` → reads regular files strictly inside `~/bot-office-reports/` (blocks `..`, symlinks, `/workspace/secure`, `~/bot-office-private`, `~/grok-mirror`)
   - `create_github_issue` → `POST /repos/Joshua-Scarle/Bot-Office/issues` (strictly `Joshua-Scarle/Bot-Office` only)
   - `refresh_state` → forces an immediate state mirror pass
   - `approve_card` → `POST /v1/approvals/{card_id}/approve`
   - `deny_card` → `POST /v1/approvals/{card_id}/deny`
4. **Hard-rejected actions:** Direct merges, deploys, spend, repo deletion, arbitrary shell execution, and any unknown action are marked `REJECTED` (`code=403`) and recorded in the SQLite `audit_log` table.

5. **Card decisions:** Use `{"card_id":42}` as the payload and consult the Approvals tab for the bot, summary, creation time and expiry. The bridge fetches the card immediately before a decision and rejects unknown, non-numeric, expired or non-pending cards. Approval text is screened for repository deletion, archive or transfer and secret disclosure; these matches are rejected. The text screening is heuristic and relies on the API card summary and other returned fields; it cannot prove the safety of an opaque or misleading action. The API makes the final decision, so changes between the fetch and POST can still affect the result.
6. **Approval rate and audit:** At most 20 approval requests per rolling hour are reserved in the SQLite ledger, including failed or uncertain POSTs; denials do not consume the limit. Set `SHEETS_BRIDGE_APPROVALS_PER_HOUR` to a positive integer to change it. Each card command's result is appended to `data/sheets-bridge-approvals.jsonl` relative to the service working directory, including time, command ID, actor, card ID, short summary and result. Set `SHEETS_BRIDGE_APPROVALS_AUDIT` to change the path. Results also appear in Command_Results. The actor is the unverified Sheet column value. Protect both the Sheet and audit file appropriately.

## Setup on the VPS

### 1. Create the Google Service Account & Shared Sheet

1. In Google Cloud Console, enable the **Google Sheets API** and create a Service Account (no project-wide IAM roles needed).
2. Download the Service Account JSON key and copy it to the VPS:

   ```sh
   mkdir -p /home/ubuntu/bot-office-private
   chmod 700 /home/ubuntu/bot-office-private
   # Copy key to /home/ubuntu/bot-office-private/google-sheets-sa.json
   chmod 600 /home/ubuntu/bot-office-private/google-sheets-sa.json
   ```

3. Create a new Google Sheet, copy its `SPREADSHEET_ID` from the URL, and share the Sheet (**Editor**) with the Service Account's `client_email`.

### 2. Create the Private Env File (`mode 0600`)

```sh
cat <<'EOF' > /home/ubuntu/bot-office-private/sheets-bridge.env
SPREADSHEET_ID=<your-spreadsheet-id>
GOOGLE_SHEETS_SA_JSON=/home/ubuntu/bot-office-private/google-sheets-sa.json
BOT_OFFICE_API_URL=http://127.0.0.1:8787
BOT_OFFICE_TOKEN_FILE=/home/ubuntu/printpilot-agentdesk/data/token
BOT_OFFICE_REPORTS_DIR=/home/ubuntu/bot-office-reports
# Optional: only needed if using create_github_issue
# GITHUB_TOKEN_FILE=/home/ubuntu/printpilot-agentdesk/data/github-token
EOF
chmod 600 /home/ubuntu/bot-office-private/sheets-bridge.env
```

### 3. Initialize the 6 Tabs & Test One Pass

```sh
cd ~/printpilot-agentdesk
./bin/bot-office-sheets-bridge --init-sheet
./bin/bot-office-sheets-bridge --once
```

### 4. Install & Enable the `systemd` User Service

```sh
mkdir -p ~/.config/systemd/user
cp ~/printpilot-agentdesk/deploy/bot-office-sheets-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now bot-office-sheets-bridge.service
systemctl --user status bot-office-sheets-bridge.service
journalctl --user -u bot-office-sheets-bridge.service -f
```

## Example `Command_Queue` Rows

| `cmd_id` | `created_utc` | `actor` | `action` | `target_bot` | `payload_json` | `status` |
| --- | --- | --- | --- | --- | --- | --- |
| `cmd-20261129-001` | `2026-11-29T22:00:00Z` | `gemini` | `send_message` | `Web Lead (BO)` | `{"text":"Status check on PR #42"}` | `PENDING` |
| `cmd-20261129-002` | `2026-11-29T22:01:00Z` | `gemini` | `assign_task` | `DPE (BO)` | `{"title":"Verify ingestion","goal":"Run smoke checks","priority":"high","start":true}` | `PENDING` |
| `cmd-20261129-003` | `2026-11-29T22:02:00Z` | `gemini` | `reply_question` | `Web Lead (BO)` | `{"question_id":"<uuid>","custom":"Proceed with option 1"}` | `PENDING` |
| `cmd-20261129-004` | `2026-11-29T22:03:00Z` | `gemini` | `read_report` | `` | `{"path":"dpe/2026-11-29.md"}` | `PENDING` |
| `cmd-20261129-005` | `2026-11-29T22:04:00Z` | `gemini` | `create_github_issue` | `` | `{"title":"Track bridge metrics","body":"Add latency metric to Meta tab"}` | `PENDING` |
| `cmd-20261129-006` | `2026-11-29T22:05:00Z` | `gemini` | `refresh_state` | `` | `{}` | `PENDING` |

| `cmd-20261129-007` | `2026-11-29T22:06:00Z` | `joshua` | `approve_card` |  | `{"card_id":42}` | `PENDING` |
| `cmd-20261129-008` | `2026-11-29T22:07:00Z` | `joshua` | `deny_card` |  | `{"card_id":43}` | `PENDING` |

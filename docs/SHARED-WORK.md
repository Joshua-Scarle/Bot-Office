# Shared work: every bot's work where other bots can reach it (1.0.11)

The owner, Dec 3 2026: "I need all bots to put all their work on GitHub/Google Drive so other bots can access it."

## Where things go

| Kind of work | Where |
|---|---|
| Code | Its project's repo, through branches and PRs, as before. |
| Everything else: reports, research notes, plans, data summaries, experiment results, drafts | One private repo, `BOT_OFFICE_WORK_REPO` (owner/name, set in the service environment; one repo for all bots), mirrored to the Google Drive folder **Bot Office Work** once Drive is connected. |
| Files over 1 MiB, bulk raw output | Not in git: a `*.pointer.md` / `_BULK-POINTER.md` names the VPS path (and the Drive copy when the Drive mirror is on). |

Repo layout: `README.md` (generated index), `bots/<bot>/saved/<project>/` (what a bot saved with `bot-work save`),
`bots/<bot>/work/` (mirror of `~/bot-office-work/<bot>[-bo]/`), `bots/<bot>/reports/` (mirror of
`~/bot-office-reports/<bot>/`), `bots/_shared/`. The VPS clone is `~/printpilot-bot-work`; bots read it directly.

## How it is automatic

- **SELF.md** (every turn, every bot): "Shared work: put all your work in the shared work repo (or Drive) so other
  bots can access it; check it before redoing work ..." with the `bot-work` commands. The same rule is in the
  shared rules (RULES-FOR-ALL-BOTS.md).
- **`bot-work save <file-or-folder> --project <name>`** (inside a turn): the controller copies the files under the
  calling bot's own folder (the bot comes from the job token, never an argument) and syncs within ~5 minutes.
  `bot-work find <words>` searches the clone; `bot-work where` prints the paths.
- **A finished task** (`bot-task done`, assignment status done) asks for a sync within ~5 minutes.
- **Periodic**: the scheduler sweep syncs every `BOT_OFFICE_WORK_MINUTES` (default 30) minutes, never while paused.

## Safety

- Every sync first checks that the clone's origin is `BOT_OFFICE_WORK_REPO`, then with the GitHub API that the repo is **private**; anything else (public, or the check
  failed) stops the pass before anything is copied or pushed (`state: not_private`).
- Filters (`shared_work.admit`): allow-listed types only (documents, data, figures; scripts only through
  `bot-work save`); never hidden files or folders, `.env`, keys, tokens, credentials, cookies, databases, logs, `.jsonl` transcripts,
  symlinks, hidden folders, venvs, site-packages, caches, worktrees, git checkouts or source trees.
- Every batch (≤150 MB) is scanned with `gitleaks git --pre-commit --staged --redact` before its commit; a flagged
  file is removed from the commit and the clone and quarantined (`data/shared-work-quarantine.json`: path and rule
  only, never the value) and not copied again until it changes. Outgoing commits are scanned again before each push.
- Plain pushes only (never forced). A diverged clone stops the sync for a human look. Nothing is deleted from the
  repo or from Drive. Commits are by `Bot Office <bot-office@users.noreply.github.com>`.
- Git and gh are called by absolute path (not the bots' guard shims). The push uses the host's gh credential
  helper; jobs never receive it.

## Status

- `/healthz` → `shared_work: {state: ok|failed|not_private|never_run|not_set_up|off, age_minutes, drive:
  ok|failed|not_configured, stale}` (enums and numbers only).
- `GET /v1/shared-work` (master token): the last sync's counts and detail; `POST /v1/shared-work/sync` runs one now.
- Settings → Shared work shows the same and has **Sync now**.
- Log: `data/logs/shared-work.log` (one JSON line per sync).
- Operator CLI: `PYTHONPATH=src .venv/bin/python -m botoffice.shared_work sync|status|drive-status`.
- Setup: create the repo private, clone it to `~/printpilot-bot-work`, set `BOT_OFFICE_WORK_REPO=owner/name` in a
  service drop-in; every sync checks that the clone's origin is that repo.
- Off switch: `BOT_OFFICE_WORK_DIR=off` (or `BOT_OFFICE_WORK_MINUTES=0` for no periodic sync) in the service env.

## Turning on the Google Drive copy (one time, the owner)

The Drive mirror is built and stays off until an rclone remote named `bo-drive` exists on the VPS. Connecting it
needs the owner's own Google sign-in in a browser; a bot cannot do it, and **no password is ever typed into the VPS
or given to a bot**: Google hands rclone an access token for Drive only.

1. On the VPS (SSH as `ubuntu`): `rclone config`
2. `n` (new remote) → name: `bo-drive` → storage: `drive` (Google Drive)
3. client_id / client_secret: leave empty (Enter) → scope: **`drive.file`** (rclone can see only the files it
   creates: the "Bot Office Work" folder, nothing else in your Drive) → root_folder_id, service_account_file: Enter
4. Edit advanced config: `n` → Use auto config / web browser: **`n`** (the VPS has no browser)
5. rclone prints a command like `rclone authorize "drive" "eyJzY29wZSI6ImRyaXZlLmZpbGUifQ"`. Run that on your own
   computer (install rclone from https://rclone.org/downloads/ if needed), sign in with Google in the browser that
   opens, and paste the result it prints back into the VPS prompt.
6. Shared drive (Team Drive): `n` → keep the remote: `y` → `q` to quit.
7. Check: `rclone lsd bo-drive:` (no error). The next sync (≤30 min, or Settings → Shared work → Sync now) creates
   the folder **Bot Office Work** in your My Drive and copies the repo content plus files over 1 MiB (up to 500 MB
   each). /healthz then shows `drive: ok`. Share that folder with anyone you like from Drive.

To stop it: `rclone config delete bo-drive` (the Drive folder stays).

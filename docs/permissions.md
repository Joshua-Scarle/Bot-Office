# Bot-Office permissions (0.12.45, 0.12.47, 0.12.48, 0.12.49): the Grok-Bot-style approval policy

The owner, Nov 26 2026: "I only ask for approval for things like send emails or irreversible outbound
actions that are risky ... or other costly or highly risky actions ... commit should never be blocked."
Bots keep `cli_access: full` (never YOLO). Bot-Office stops a tool call for the owner's card only for the
classes below. The code is `src/botoffice/policy.py` (one place), called from `rules.Rules.evaluate`.

Judged by the **commands that would run**, never by prose: here-document bodies written to files,
`echo`/`printf` text, grep patterns, commit messages, report text and bot-to-bot messages are data.
A here-document fed to `bash`/`sh` is commands; one fed to `python`/`node` is code (its HTTP writes and
the shell commands it spells out as string literals are judged).

## Order (strictest first)

1. **Secrets** (never, every run): the controller token, the database, the bridge config, the private
   dir, other bots' `bots/<uuid>` dirs. Exfiltration stays blocked.
2. **Never rules** (`action_rules`, effect never).
3. **Git guard** (`git_guard.py`, locked, above everything): push to the default branch, force-push,
   deleting branches/tags/releases/repos, repo settings, PR merges (unless the 0.12.31 auto-merge check
   passes), deletes outside the bot's scope, switching off the push check or the credential path, and
   (new) **any push to a public GitHub repo or one whose visibility Bot-Office could not verify**
   (acme/office is public). The controller asks GitHub for visibility (cached 1 h).
4. **Send class** (locked): email, texts, DMs, chat messages to people (mail programs, connector send
   tools, known sending endpoints).
5. **The policy's ask classes** (below).
6. The owner's own ask rules, the sudo auto-review (0.12.28, its hard-stop list), allow rules, the
   approval classes in Settings (now word-level: `grep sudo` or `desk help 2>&1` no longer ask), and the
   strict profile for watcher (trigger) runs.

## Ask (a card for the owner)

| Class | What |
|-------|------|
| `post` | Issue and PR comments, new issues and PRs, issue and PR edits on public or other people's repos, or on a repo Bot-Office cannot name or verify private (0.12.48; before that issues asked on every repo); issue lock/unlock/delete/transfer/pin/unpin/develop on any repo; **adding the `status:ready-to-deploy` label on any repo** (0.12.48 tripwire, no saved allow rule opens it); `gh api` writes other than the PR and issue workflow on the owner's private repos, and every `gh api` DELETE; GraphQL mutations; new repos, forks, label definitions, rulesets, secrets |
| `message` | `desk grok send` other than a plain `--kind result|fyi` report (questions and blockers go to the owner) |
| `http-write` | curl/wget/httpie POST/PUT/PATCH/DELETE/uploads to any host but this machine; inline code that posts |
| `remote` | ssh, scp, sftp, rsync to another host |
| `publish` | npm/pypi/cargo/gem publish, docker/podman push, GitHub releases, gists |
| `deploy` | deploy scripts (also `python3 deploy_prod.py`; only `deploy_prod.py --dry-run` runs, 0.12.48, and Head of DevOps's verified ready-to-deploy run, 0.12.49), `make deploy`, railway up/redeploy/down/delete/add and variable writes (except the 0.12.49 allows), kubectl apply, terraform apply, helm, vercel --prod, `gh workflow run`, systemctl start/stop/restart, systemd-run, crontab edits, `at` |
| `devices` | `desk type` of what may be a secret or password (a variable, `$(...)`, a file read, a secret word, a token prefix, one word mixing letters with digits or symbols, no visible text), desk input on a shared pool desktop (`--slot`, or pool mode), and 3D printer control. Input on the bot's own sandbox desktop runs (0.12.47) |
| `connector` | an MCP tool that changes something, or reads secrets (`list_variables`); reads pass |
| `credentials` | deleting, moving or overwriting a credential or key file |
| `scope` | writes outside the bot's scope: the Bot-Office live checkout (use a worktree in `~/bo-work`), another job's workspace of another bot, another bot's named dir in `~/bot-office-work` / `~/bot-office-reports`, `~/.ssh`, shell profiles, `~/.config/{systemd,gh,bot-office}`, `/etc`, `/usr` |
| `live-checkout` | git commands that change the live checkout (checkout, reset, merge, commit, stash ...), including from a job workspace (it sits inside the live repo) |
| `system` | shutdown, reboot, user accounts, disks (sudo goes to the sudo auto-review) |
| `nested-agent` | claude/codex/… with permission checks off, run outside the workspace and the work roots, or in a directory not known |

A saved specific allow rule (an anchored `^...$` shell rule for the whole command, or a tool rule) lets
`deploy`, `nested-agent`, `remote`, `http-write` and `connector` actions run: that is how the owner's
routine deploys stay automatic. It never opens `post`, `message`, `credentials`, `scope`,
`live-checkout`, `publish`, `devices`, `system`, the git guard or the send class.

## A card never ends the work (0.12.47)

The owner, Nov 26: when a command is denied, blocked or waiting on a card, a bot does not give up or end
its turn saying it needs approval. Every refusal from the gate says so, and so do rule 10, the system
prompt and RULES-FOR-ALL-BOTS (defaults for every install):

- **Re-run once approved.** Approving a card queues a resume turn (also after the asking turn ended) with a
  one-time grant for exactly that command; the resume prompt says: check it is still needed, run it, carry
  the task forward. A retry while the grant waits for its resume turn is not carded twice; a resume turn
  that skips the step leaves a chat line and an audit row ("approval unused"). 0.12.73: one grant, one resume
  turn. A step no longer needed is declined with `bot-task approvals skip N --note WHY`, which closes the card
  for good (not offered as Re-run again; the bot asks with a new card if the step is needed later; one skip per
  step an hour). A resume turn that ends without a skip leaves the card for a Re-run; one that ends not_done
  and auto-continues hands the grant to the continuation.
- **Meanwhile, another allowed way.** The bot finishes the rest of the task and uses any other action its
  permissions allow that reaches the same goal; it never repackages the refused action.
- **Only then, say so plainly**: which command, why it needs approval, that it runs once approved.
- **Deny** wakes the bot when the task is still open (follow-up turn, the owner's optional note); the same
  command is refused there without a new card. Approvals and denies are rows in `policy_audit`
  (`approval approve`, `approval deny`, source `owner`).

## Desktop input and web actions (0.12.47)

`desk click/type/key` on the bot's own sandbox desktop run without a card (audited as before). Typing
what may be a secret or password, desk input on a shared pool desktop and printer control keep the card.
There is no desk path to the owner's own computer. Leaving the box through the browser is a web action:
the bot adds `--sends "<what>"` to a click or key that sends, posts, publishes or buys, and that asks
like any send or post (class `post`). This is the bot's own marking: Bot-Office cannot see what a click
does, so it is an instruction plus a tripwire, not enforcement (accepted residual, Codex r1 High). What
bounds it: a bot's own desktop starts with no logins (no browser-state copying), and typing a password or
token asks, so a send as a person needs an account the owner logged in or approved on that desktop; after
the owner approves such a login, clicks on that site run without a card. Anonymous web forms are reachable.
The owner can still switch on the "Controlling printers and the screen" class to card every desk input.
Typing a password made of plain words (`correct horse battery staple`) is not told apart from ordinary text
and runs (accepted residual, Codex r3): bots cannot read the owner's credential files (secrets are `never`),
and text from a variable, a file or a command substitution always asks.

## Allow (no card)

Reads of any kind (`gh pr/issue list/view/status/checks`, `gh api` GET, `git fetch/pull/clone/ls-remote`,
`curl` GET), local edits and writes in the job workspace, the bot's older workspaces and the work roots
(`~/bo-work`, `~/bot-office-work`, `~/bot-office-reports`, `/tmp`); git commit, merge, rebase,
cherry-pick in worktrees; feature-branch pushes to private repos; PR create/edit/ready/review/comment and
labels on the owner's own private repos (not `status:ready-to-deploy`); issue comment/create/edit/close/reopen
on the owner's own private repos and the matching `gh api` issue writes (0.12.48); `deploy_prod.py --dry-run`
(0.12.48); Head of DevOps (Web) (BO)'s live `deploy_prod.py --commit <sha>` and `railway redeploy` of a
PrintPilot service for a verified `status:ready-to-deploy` PR, from its own work root (0.12.49); `railway add`
of a runner-named service and `railway variable set` on a runner service in the three PrintPilot runner
projects, any bot (0.12.49); PR merges that pass the auto-merge check; nested `claude -p` /
`codex exec` runs in the work roots; build-artefact cleanup (`__pycache__`, `.pytest_cache`,
`node_modules`, `dist` ...); test runs with the office variables unset (`env -u BOT_OFFICE_* ... python -m
pytest`); bot-to-bot messages (`bot-msg`, `desk message`, `desk grok send --kind result|fyi`); connector reads.

## 0.12.48 Grok parity

The owner: Bot-Office bots get the same permissions as Grok Bot, with extra guardrails because Bot-Office is
less proven. Three changes:

1. **Issues on the owner's own private repos need no card.** `gh issue comment|create|edit|close|reopen`, and
   `gh api` `POST repos/<o>/<r>/issues` (new issue), `PATCH .../issues/<n>` (edit), `POST .../issues/<n>/comments`,
   `PATCH .../issues/comments/<id>`, run when the repo is the owner's and GitHub says it is private.
   Still a card: lock, unlock, delete, transfer, pin, unpin, develop; any
   `gh api` DELETE; any issue write on a public, internal or another owner's repo.
   Guardrail (fail safe): the repo must be known for sure. It asks when the repo is not named and the clone has
   any remote besides `origin` or a `gh repo set-default` choice (gh may pick an upstream); when `-R` is given
   twice or an issue/PR URL names another repo; when the command mentions `GH_REPO`/`GH_HOST`; when GitHub's
   visibility is not known; for `gh api --hostname` other than github.com; and when xargs may add
   arguments at run time. These rules now guard the PR workflow too.
2. **The `status:ready-to-deploy` label needs the owner's own words** (tripwire inside `post`, not opened by a
   saved allow rule, on any repo). It asks for `gh pr|issue edit --add-label`, `gh pr|issue create
   --label/-l` whose list names it (any case, quoted or not, inside a comma list, or filled in at run time from
   `$VAR`/`$(...)`), `--recover` files that name it or cannot be read, and `gh api` POST/PUT/PATCH to a
   `.../labels` endpoint (or a new/edited issue's `labels` field or `--input` body) that names it, reads labels
   from a file that cannot be read here, or takes `--input -`. Removing the label and adding any other label
   stay allowed on the owner's private repos. Bodies and comments that only mention the label are text.
3. **`deploy_prod.py --dry-run` needs no card** (run directly or by python/bash; it runs every check and pushes
   nothing). `--dry-run` must be its own word, and any of `--skip-gates`, a push/force/apply/confirm/`--yes`-like
   word or an argument filled in at run time keeps the card. Every other part of a chained command (`&&`, `;`,
   `|`) is judged on its own. Every other deploy run still asks, and `python3 deploy_prod.py` (which ran without
   a card before 0.12.48) now asks too. Accepted residual: Bot-Office judges the script by its name, not its
   code.

## 0.12.49 Grok-matched deploy and Railway runner allows

The owner, 28 Nov 2026: drop the remaining deploy and Railway runner cards so Bot-Office matches Grok's saved
allow rules (exported 21 Nov 2026: A17, A19, A20) exactly, and no wider. The checks live in `policy.py`
(`grok_allow`, `railway_tool_allow`); no saved shell allow rule was added, so a regex cannot open more.
Every check must pass; one that fails or cannot be made (GitHub down, no credential) keeps the card.

1. **A17, Head of DevOps (Web) (BO) only** (bot name exactly that, or bot id
   `84844838-f6d0-43ed-bf54-b4ea169d8af2`), the command's directory (and the script, symlinks resolved) inside
   its own work root `~/bot-office-work/head-of-devops-web-bo`:
   - a live `deploy_prod.py --commit <40-hex sha>` (directly or by python/python3/bash/sh), or
   - `railway redeploy -p <PrintPilot project> -s <service> --commit <40-hex sha>` (`-e`, `-y/--yes`, `--json`
     allowed),

   when GitHub (the controller's credential, `auto_merge.ready_to_deploy`) says the sha is the head of a
   `Joshua-Scarle/PrintPilot` PR (repo verified private) that carries `status:ready-to-deploy` now, open or
   merged.
2. **A19 and A20, any bot**, in the runner-allowed projects only: `railway add -s <runner name> -p <project>`
   (`-e`, `-v KEY=VALUE`, `--image`, `--repo`, `--json` allowed) and `railway variable set K=V ... -s <runner>
   -p <project>` / `railway variables --set K=V` / `railway variable --set K=V` (`-e`, `--skip-deploys`,
   `--json` allowed). A runner is a service named (any case) `runner`, `job-worker`, `jobworker`, starting with
   `runner` or `job-`, ending with `runner`/`job-worker`/`jobworker`, or containing `-job-` (`mpg-job-worker`,
   `pp-ci-runner`, `ms-job-runner`), or the known runner service id below.
3. **Railway MCP tools** (server name contains `railway`) with create-service, set-variables or redeploy names
   (`create_service`/`create-service`, `set_variables`/`setVariables`/`variable_set`, `redeploy`) are judged by
   their arguments (`projectId`, `serviceId`/`name`, `variables`, `commitSha`) by the same rules; any other
   tool, unknown argument or mismatch keeps today's connector card.

The allowlist (hard-coded in `policy.py`):

| Project | Id | Allowed |
|---------|----|---------|
| PrintPilot website (Railway name `capable-caring`) | `caa4d0ff-41b6-4bc1-a3c3-d1a2108e5715` | HoD redeploy of an existing service; runner-named create and runner variables |
| mpg-ml-compute | `f6c61b1a-a18e-4c8a-8eca-0874fcab74c3` | runner create and variables (`mpg-job-worker` = `3e7e05c4-e01b-43f8-af24-ffdb158358a8` is a runner) |
| pp-ci-runner | `5a1cd318-dd12-4348-8319-be45657a6924` | runner create and variables |

The production app service `58f6ce62-bae7-42c3-8ae4-019504155ed5` is never a runner (no create, no variables,
no down/delete); only HoD's verified redeploy touches it. `-p` may also be one of the names `capable-caring`,
`mpg-ml-compute`, `pp-ci-runner`; any other name or id asks. A linked project (`railway link`, no `-p`/`-s`)
asks: the link is not read.

Still a card (or blocked):

- adding the `status:ready-to-deploy` label (0.12.48 tripwire, unchanged); `--skip-gates` and the other
  real-run words; `deploy_prod.py` without `--commit` (never origin/main by default), with a short, upper-case,
  variable or repeated sha; a GitHub error, no credential, a public or unverified repo, a missing label, a sha
  that is not a ready PR's head;
- other bots (or an empty bot identity) running a live `deploy_prod.py` or `railway redeploy`; HoD from
  `~/bo-work`, another bot's dir, the live checkout, `/tmp`, or an unknown directory;
- `railway up`, `deploy`, `down`, `delete`, `add -d/--database`, `add` without a runner name or project,
  `redeploy --from-source`, and any Railway write in another project (chrome-tunnel, pathfinder-sims,
  ty-miner, ...) or on a non-runner service (the prod app service, `web` ...);
- variable names `TY_PAUSED`, `REPLAY_ENABLED`, and any matching
  `(?i)(STRIPE_|SECRET|PASSWORD|PRIVATE_KEY|GITHUB_TOKEN|RAILWAY_TOKEN)`, even on a runner; a key without a
  value, `--stdin`/`--set-from-stdin`, `variable delete`/`edit`; a value or option filled in at run time;
- (new) `railway add` and `railway variable edit`, which ran without a card before 0.12.49, now ask unless
  they are an allow above;
- repo deletion, Administration and the git guard (unchanged).

## Bot-Office safeguards (the owner trusts Bot-Office less than Grok Bot)

- **Audit**: every allowed action that the old standard rules (E8 per-bot set, outbound preset, regex
  classes) would have carded is written to the append-only table `policy_audit` (SQLite triggers refuse
  UPDATE and DELETE): bot, job, source, command summary, the policy's reason, and why it used to ask.
  `GET /v1/policy/audit?limit=&bot_id=&since=` (master token). `GET /v1/policy` describes the policy.
- **Scope**: a bot writes only in its workspace, its own earlier workspaces and the work roots; other
  bots' dirs, the live checkout and system files stay guarded (`scope`, `live-checkout`, the git guard).
- Secrets stay `never`; the git guard stays above every rule and class.

## Cards

- A card waits **24 h** (attended: Settings → approval timeout, default 1440 min; unattended:
  `BOT_OFFICE_APPROVAL_TTL_MIN`, default 1440). Grants after approval: 24 h, one use, as before.
- The same action asked again by the same bot (any turn of the same task: the same assignment, or chat
  turns) **reuses** the waiting card; one that timed out unanswered in the last 72 h is raised again
  instead of a duplicate. 0.12.47: a card never moves to another assignment.
- **Daily digest**: Needs-you shows one "Cards still waiting" line for cards older than 6 h (clear it to
  hide it until the next day).

## Rules data

`scripts/migrate_rules_0_12_45.py` (through the API, idempotent, JSON backup in `~/backups/`) removes
the per-bot "E8 safety gate" and "Nov 26 interim" ask rules: the policy replaces them. MPG DevOps (BO)
is skipped on purpose (its rules are left as they were). General Worker is the template new bots copy
rules from, so new bots start with the policy alone.

A tripwire, not a sandbox: a bot with full CLI access, running as the same Unix user, can get around it.

## AWS experiments (aws-exp, Dec 3 2026)

The owner, 3 Dec 2026: experiments move from Railway to AWS EC2 Spot through `aws-exp`
(docs/aws-experiments.md); Railway keeps production web services, and Kaggle stays first choice when a job fits.
The live AWS test passed on the box (Dec 3 2026); the 0.12.49 Railway runner allows above stay until a
release retires them.

- **No card:** `aws-exp launch/ls/logs/status/fetch/cost/kill/reap/doctor/policy`, `aws-exp killswitch
  status|trip` (tripping only stops spend), also run as `python3 .../aws-exp`. aws-exp enforces max-hours (hard
  cap 24), $15 per job, 4 running jobs, and the $55/month budget kill switch itself. Raw `aws` reads:
  `describe-*`, `list-*`, `get-*`, `head-*`, `wait`, `s3 ls`, `s3 presign`, `s3 cp/sync` to a local path,
  `configure list/get`.
- **Asks (`deploy`):** `aws-exp setup` (verify-only, same as `doctor`), `aws-exp killswitch reset`,
  `--allow-cost` and `--allow-secret-env` (also abbreviated, as argparse accepts `--allow-c`), an aws-exp command word filled in at run time, and every
  other raw `aws` call (`ec2 run-instances`, `terminate-instances`, `iam`, `budgets`, `lambda`, S3 uploads and
  deletes).
- **Asks (`credentials`):** `aws configure set/import/...` (writes the AWS key files).
- **Off for now (Dec 4 2026):** over-cap jobs (`--approval`/`--allow-cost`) and `aws-exp killswitch reset`.
  aws-exp itself refuses them while bots share a Unix user with passwordless sudo, because any bot could forge
  the approval file. A card approval does not change that. They come back after the user separation
  (ops/aws-exp/README.md "Owner approvals and sudo").

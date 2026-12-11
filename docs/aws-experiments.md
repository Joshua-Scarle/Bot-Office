# Experiments on AWS (aws-exp)
Owner, Dec 3 2026: cloud experiments move from Railway to AWS. Railway keeps hosting production web services
(the PrintPilot site and its services); only experiments move. Kaggle's free GPU stays first choice when a job
fits there (the standing rule: prefer cheap or free compute).
**Status:** the live AWS test passed on the box (Dec 3 2026: one t3.micro Spot job, payload by presigned URL,
result in S3, instance terminated itself). This branch is not released yet; until it is, the Railway runner
(`~/bo-tools/railway_job`, `mpg-ml-compute` / `mpg-job-worker`) keeps its 0.12.49 allows. Nothing here removes
Railway.
## Where an experiment runs
1. **Kaggle** (free GPU/CPU, 12 h sessions) when the job fits: public data or a private Kaggle dataset, no
   secrets, under Kaggle's quotas.
2. **AWS EC2 Spot through `aws-exp`** for everything else that runs on CPU: sweeps, model training, MS/MPG/BT
   experiment batches.
3. **Railway**: production web services only. Do not create new Railway runner services for experiments.
**No GPU on AWS yet:** the account's GPU Spot quota is 0, so `--type gpu`, `gpu-big` or any g/p type fails at
once with a message (nothing is launched). GPU jobs stay on Kaggle until the owner gets a GPU quota.
## aws-exp
`aws-exp` is on the bots' PATH (`bin/aws-exp` runs `ops/aws-exp/bin/aws-exp`). It needs AWS CLI v2 on PATH or
in `~/.local/bin`, the `printpilot-exp` profile in `~/.aws`, and the machine-local config
`~/.config/aws-exp/config.toml` with the account ID and bucket (this repo is public, so the vendored
`config.toml` is a template; with no account ID aws-exp refuses to act). One Spot instance per job; logs and
results go to the experiments bucket under `jobs/<id>/`; the instance always terminates.
```bash
aws-exp launch --job-dir JOB_DIR --type cpu-big --python --max-hours 3 --wait   # results -> JOB_DIR/_aws_out
aws-exp launch --repo https://github.com/org/repo --ref main --cmd 'python train.py --out results' --type cpu
aws-exp launch ... --dry-run      # price it first (Spot $/h, max price and dollar worst case per candidate)
aws-exp ls | logs JOB -f | status JOB | fetch JOB --out DIR | cost | kill JOB | reap | doctor
```
`JOB_DIR` follows the Railway runner contract (`run_job.sh`, `$OUT_DIR`, `$NPROCS`, `_job_meta.json`), so
`job_pass.py JOB_DIR/_aws_out` works unchanged. Types: `tiny` (t3.micro, smoke tests), `cpu-small` 4 vCPU,
`cpu` 16, `cpu-big` 32. The account's Spot limit is 32 vCPUs in total, shared by MPG and MS (two `cpu` jobs or
one `cpu-big` fill it): a launch that does not fit waits for a free slot (`--quota-wait-min`, default 60; exit
75 = nothing launched, re-run later), or with `--step-down` runs on the biggest smaller cpu class that fits. It
never fails with MaxSpotInstanceCountExceeded. Do not ask AWS for a quota raise: only the owner can. `--python`
installs the Railway image pins (numpy, pandas, scipy, scikit-learn 1.9.1, xgboost 3.4.1) so numbers stay
comparable with earlier Railway runs. The job source reaches the instance through a short-lived presigned
download link (the instance itself may only write results).
## Limits (built in, no card needed)
- `--max-hours` (default 4, hard cap 24): the instance powers itself off at the deadline (and stops the job
  10 minutes earlier so results upload), and `aws-exp reap`, run every 15 minutes on the machine, terminates
  anything past its deadline.
- At most **$5 per job** and 4 jobs running at once. The worst case counts Spot MaxPrice (always set to
  min(on-demand, what $5 leaves per hour)), the disk (`--disk` at most 200 GB), the public IPv4 address and
  0.5 h of reaper grace past max-hours. A config file can lower these limits, never raise them.
- **Nothing above $5 for now.** Over-cap jobs and `aws-exp killswitch reset` are off until bots run as a separate
  Unix user without sudo. Today any bot could forge the owner's approval file, so aws-exp refuses every
  `--approval` and prints no approval line. Fit the job under $5 (lower `--max-hours`, `--disk` or `--type`), or
  ask the owner. The approval path, a root-owned file written on the owner's card and used once, comes back when
  the owner has separated the users and the flag is turned on (ops/aws-exp/README.md "Owner approvals and
  sudo").
- Budget kill switch: the AWS budget is **$55/month** (the same stop line as Railway's spend guard); the
  kill switch trips at 85% ($46.75). A launch is refused when spend + running jobs' remaining worst case + the
  new job's worst case would pass that line. `aws-exp reap` and `aws-exp killswitch check` compare the
  budget's spend plus recent job runtime with it; when it trips, aws-exp terminates every
  `project=printpilot-exp` instance and blocks launches until the owner resets it. For now the owner does that by
  deleting `control/KILLSWITCH` with the owner's own AWS login; `killswitch reset` is off (see above).
- **Budget lines (1.2.1).** The data pipeline v2 has its own line: `aws-exp launch --line pipeline-v2` is capped at
  $10 a day (midnight America/New_York) and pauses at $50 total, separate from the shared $55/month. See the next
  section.
- A failing reap, including one that cannot load its config, sends one chat line to the job's bot and the Head
  of DevOps bot. `aws-exp reap-heartbeat --max-age-min 45` exits 1 and alerts when no reap has succeeded for
  45 minutes.
- Everything carries the tag `project=printpilot-exp`.
## Budget lines

How a bot uses a line: add `--line pipeline-v2` to `aws-exp launch` (the pipeline's launches only; everything else stays
on the shared line). Check it with `aws-exp line status` (or `aws-exp cost`): today's $, total $ of the $50 cap, paused or
not.

- Caps (owner, Dec 11 2026): **$10/day** (the day ends at midnight America/New_York) and **$50 total**. A launch is
  refused when spend + the line's running jobs' remaining worst case + the new job's worst case would pass either cap;
  the message has the numbers. Daily refusals clear at the next midnight; no marker.
- At **$50 total** the line **pauses**: marker `control/LINE-pipeline-v2-PAUSED`, the line's instances are terminated, and
  the owners get a chat alert. The pipeline then waits for Joshua: he either optimises it or raises the cap (a code
  change in `cli.LINES`).
- Reopening is owner-only: `aws-exp line reset pipeline-v2` prints the approval line for his card, then rerun with
  `--approval ID`; or he deletes the marker with his own AWS login. A bot never reopens a line.
- The shared $55 line and its 85% kill switch do not count line spend, and line jobs do not count shared spend.
- A failed pause (the marker cannot be written because the IAM policy is not re-applied, or an S3 error) never blocks
  the shared kill switch; the line's launches are still refused while its spend is at the cap, and the owners get one
  alert per pause.
- The launch lock is per Unix user per machine: launch `--line pipeline-v2` only from the VPS user (a second machine or
  user could pass the line check at the same time).

## Approval policy (Dec 3 2026)
Runs without a card: every `aws-exp` command except the ones below, and raw `aws` reads (`describe-*`,
`list-*`, `get-*`, `s3 ls`, S3 downloads, `sts get-caller-identity`).
Asks (`deploy` class): `aws-exp setup` (verify-only now, same as `doctor`), `aws-exp killswitch reset`,
`--allow-cost` (a job above $5; aws-exp itself also requires the owner's approval file for it and for a reset,
so a YOLO-allowed card is not enough), `--allow-secret-env`, and any other raw `aws` call (`ec2 run-instances`,
`iam ...`, `s3 cp` uploads, `s3 rm`, Budgets changes). `aws configure set/import` asks as `credentials`. Bots
never read, print or copy the AWS keys; `~/.aws` stays a guarded path.
## Deploy and rollback (live Bot Office checkout)
Do this only after an independent review of the exact HEAD has approved and the test comparison against the live
baseline is no worse. Use your own paths; nothing here needs a secret, account ID or bucket name.
1. **Backup tag** on the live checkout: `git -C ~/printpilot-agentdesk tag pre-aws-experiments-$(date +%Y%m%d-%H%M%S)`.
   Note the previous version (`python -c "import botoffice; print(botoffice.__version__)"`) and the commit.
2. **SQLite backup** while the service runs, with the online backup API, then verify it:
   `python3 -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); print(d.execute('pragma integrity_check').fetchone()[0])" ~/printpilot-agentdesk/data/agentdesk.sqlite3 ~/backups/agentdesk.sqlite3.pre-aws-experiments-<stamp>`.
   The last line must be `ok`; otherwise stop.
3. **Busy-jobs check**: no running jobs and no queued jobs due now except held automatic wakes (`first_deploy_pause.sh` also checks). Check immediately before any restart; held and future-scheduled jobs do not block.
4. **Fast-forward only**: `git -C ~/printpilot-agentdesk merge --ff-only <reviewed commit>` (fetch it from the
   worktree first). If it is not a fast-forward, stop and rebase and re-review; never force or merge through a UI.
5. **Import check** with the live venv: `~/printpilot-agentdesk/.venv/bin/python -c "import botoffice, agentdesk"`.
6. **Restart paused**: `cd ~/printpilot-agentdesk && BOT_OFFICE_DATA_DIR=~/printpilot-agentdesk/data ~/printpilot-agentdesk/scripts/first_deploy_pause.sh`. It writes
   `PAUSE`, waits for scheduler acknowledgement and zero running or due unheld jobs, then re-checks after a few seconds (aborting before stop if the check fails), stops and starts the unit. The new process starts paused.
7. **Healthz**: `curl -fsS http://127.0.0.1:8787/healthz` must answer OK and the version must be the new one. Then
   `rm ~/printpilot-agentdesk/data/PAUSE` to resume (after a final recheck that no job is running).
8. **Machine setup** (not part of the git deploy): the machine-local `~/.config/aws-exp/config.toml`, the
   `printpilot-exp` profile, and the reap cron (`*/15 * * * * aws-exp reap`, plus the `reap-heartbeat` check).
   Verify with `aws-exp doctor` and a tiny `aws-exp launch --type tiny --dry-run`, then one real `tiny` job.

**Rollback** (any failed healthz, import error or regression). The runner entry points exist only on the branch, so
never reset the code while AWS jobs may still run:
1. **Pause and trip the kill switch first.** `cd ~/printpilot-agentdesk && touch ~/printpilot-agentdesk/data/PAUSE`
   (the absolute live data path, not a relative `data/PAUSE` from some other directory). Trip the aws-exp kill switch
   (`aws-exp killswitch trip`, never delete `control/KILLSWITCH`: that reopens launches).
2. **Kill and verify jobs**: wait until no Bot Office job is running or queued; run `aws-exp kill JOB` for every
   running AWS job and check with `aws-exp ls` that none is left (or keep an independent runner/reaper until they
   end). Keep the reap cron until then: it is the deadline backstop.
3. **Only then return the code** to the backup tag: `cd ~/printpilot-agentdesk && git reset --hard <backup tag>` (the
   tag points at the previous HEAD; only on the live checkout whose tree is clean, and never push it). Or check out
   the previous commit in a second directory and point the unit at it.
4. Recheck for running jobs or due unheld queued jobs immediately before each restart, then `systemctl --user restart bot-office`.
   `PAUSE` stays in place.
5. Restore the database only if the new code changed it badly: stop the unit, copy the verified backup over
   `data/agentdesk.sqlite3` (keep the broken file aside, remove stale `-wal`/`-shm` files), start. `PAUSE` stays
   through the restore. The aws-exp changes add no database migration, so normally the code rollback alone is enough.
6. **Resume last**: recheck that no job is running or queued, confirm `curl -fsS http://127.0.0.1:8787/healthz`
   answers OK with the previous version after the final restart, and only then `rm ~/printpilot-agentdesk/data/PAUSE`.
7. aws-exp is independent of the service, so a Bot Office rollback alone does not stop AWS jobs (step 2 does). Remove
   the reap cron only after `aws-exp ls` shows no job.

## Reporting
Report AWS runs like Railway runs: job id, instance type and region, wall time, the `aws-exp cost` figure, and
where the results are (`_aws_out` or `jobs/<id>/results/` in the experiments bucket). A job that ends
`timeout`, `interrupted` (Spot reclaimed the instance), `setup_failed` or `upload_failed` is reported as such,
not as a result.

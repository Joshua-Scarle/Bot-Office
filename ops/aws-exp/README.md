# aws-exp: experiments on EC2 Spot

`bin/aws-exp` runs one experiment per EC2 Spot instance, ships logs and results to S3, and always terminates
the instance. Stdlib Python 3.11+ plus the official AWS CLI v2 (`~/.local/bin/aws`); no boto3 needed to run it.
Kaggle's free GPU stays first choice when a job fits there; aws-exp replaces the Railway `mpg-job-worker` runner
for everything else. Railway keeps hosting production web services.

Credentials come from the AWS CLI chain: the `printpilot-exp` profile in `~/.aws` (from `config.toml`), unless
`AWS_PROFILE` or `AWS_ACCESS_KEY_ID` is already set. aws-exp never prints, stores or forwards them: errors are
redacted, instances use an IAM role, and launches refuse `--env` keys, URLs with embedded credentials, or
commands that contain key material. It refuses to run against any account other than `account_id`.

## Account (exists; created by Chief Of Staff)

One account (ID in the machine-local config), us-east-1, IAM user `printpilot-exp-runner` (profile
`printpilot-exp`). One private results bucket (name in the machine-local config), instance profile
`printpilot-exp-instance` (writes objects to the bucket), budget `printpilot-exp` ($55/month, email
alerts), default security group, no SSH key. Every instance, volume and Spot request carries the tag
`project=printpilot-exp`; IAM denies launches without it. The vendored `config.toml` is a template:
the real one is `~/.config/aws-exp/config.toml` on each machine (or `AWS_EXP_CONFIG`).

The runner key cannot create IAM roles/users, budgets, security groups, key pairs, EventBridge schedules or
Lambdas, so aws-exp creates none of them: `aws-exp setup` is verify-only (same as `doctor`).

```bash
aws-exp doctor            # identity/account, bucket read/write, budget, default SG, launch dry run, quotas
aws-exp policy            # reference IAM policy: exactly what aws-exp calls (iam/operator-policy.json)
```

## Jobs

```bash
# Railway-runner contract: JOB_DIR with run_job.sh; $OUT_DIR and $NPROCS set; _job_meta.json written
aws-exp launch --job-dir JOB_DIR --type cpu-big --python --max-hours 3 --wait   # results -> JOB_DIR/_aws_out
python3 /workspace/tools/railway_job/job_pass.py JOB_DIR/_aws_out

# git repo (URL is cloned on the instance; a local path uploads committed files)
aws-exp launch --repo https://github.com/org/repo --ref main --cmd 'python train.py --out $OUT_DIR' --type cpu
aws-exp launch --repo . --cmd 'bash scripts/sweep.sh' --type cpu --region cheapest --dry-run   # price it first

aws-exp ls [--all]        # running jobs (and recent finished ones)
aws-exp logs JOB -f       # follow the log (shipped every 30 s)
aws-exp status JOB
aws-exp fetch JOB --out DIR
aws-exp cost [--by-service]
aws-exp kill JOB... | --all
aws-exp reap              # terminate anything past its deadline, then the budget check (cron, every 15 min)
aws-exp reap-heartbeat --max-age-min 45   # exit 1 and alert if no reap succeeded recently (HoD routine)
aws-exp killswitch status|check|trip      # reset: OFF for now (see "Owner approvals and sudo")
aws-exp launch ... --line pipeline-v2     # charge the job to a budget line (see "Budget lines" below)
aws-exp line status [NAME] | check | reset NAME [--approval ID]   # budget lines (reset: owner approval)
```

`--cmd` alone (no `--job-dir`/`--repo`) runs a command in an empty directory. `--type` takes a class from
`config.toml` (`tiny` t3.micro, `cpu-small` 4 vCPU, `cpu` 16, `cpu-big` 32, `gpu` T4/L4/A10G,
`gpu-big`) or an EC2 type. Candidates are tried cheapest-first by current Spot price, falling back on capacity
errors. `--python` provisions Python 3.13 with uv from the job's `requirements.txt`, or the Railway image pins
in `aws_exp/requirements-ml.txt` so numbers stay comparable. Anything written to `$OUT_DIR` is uploaded.

The GPU Spot vCPU quota is 0 on this account (`gpu_spot_vcpus = 0` in `config.toml`), so `--type gpu`,
`gpu-big` or any g/p type fails at once with a message, before any AWS call. Standard Spot is 32 vCPUs
(`standard_spot_vcpus`), shared by MPG and MS.

Spot vCPU quota at launch (under the launch lock): the vCPUs of running `printpilot-exp` jobs (plus jobs launched
here in the last 10 minutes that describe-instances does not show yet) + the new job's must fit the quota per
region (GPU types count against `gpu_spot_vcpus` instead). vCPUs come from the size name (`Nxlarge` = 4N) or
`[vcpus]` in config; an unknown size counts as the whole quota. If the job does not fit, or `max_running` is
reached, aws-exp releases the lock and checks again every 60 s for up to `--quota-wait-min` (config
`quota_wait_min`, default 60) and exits 75 if nothing freed up (nothing launched; re-run later). `--step-down`
launches the biggest smaller cpu class that fits now instead (not for GPU jobs or type-bound approvals; same
per-job cap). A job that could never fit (bigger than the quota) is refused at once. If AWS still answers
MaxSpotInstanceCountExceeded (something untagged holds vCPUs), the launch waits the same way. aws-exp never
suggests a quota raise: only the owner can request one.

Job source delivery: the instance role (`printpilot-exp-instance`) may only write objects
(PutObject/AbortMultipartUpload), so it cannot read its own source from S3. aws-exp uploads `in.tar.gz`, signs a
presigned GET URL for it with the runner key (`aws s3 presign`, expiry = the job's max-hours, never more than
7 days) and puts that URL in user-data; the instance downloads it with curl. The URL names the runner's access
key ID (an identifier) but carries no secret key; aws-exp refuses temporary credentials, whose session token
would end up in the URL. Results still upload with the instance role.

## Safety limits

- Hard max-hours, three layers: the instance schedules its own power-off at the deadline (shutdown behavior
  = terminate) and kills the command `GRACE` (10 min) earlier so results upload; `aws-exp reap` from cron
  terminates anything past its `exp-deadline` tag. (No EventBridge layer: the account grants no Scheduler.)
- Owner limits live in the code (`cli.CEILINGS`): `max_job_usd` $5, `budget_usd` $55, `killswitch_pct` 85,
  `hard_max_hours` 24, `max_running` 4, `max_disk_gb` 200. `config.toml` (or any `AWS_EXP_CONFIG`) can lower
  them, never raise them.
- Per-job worst case = (Spot MaxPrice + EBS gp3 + public IPv4) x (max-hours + 0.5 h reaper grace). Every launch
  sets Spot `MaxPrice` = min(on-demand, cap / (max-hours + 0.5) - disk - IPv4, `--max-price`), so a Spot price
  rise cannot take a job past its cap; a candidate already priced above that is skipped. `--disk` is 8..200 GB.
  `--dry-run` prints the dollar worst case per candidate.
- **Over-cap jobs and `killswitch reset` are OFF today.** Bots share a Unix user with passwordless sudo, so
  any bot can forge an approval file. Until bots run as a separate Unix user without sudo,
  `approvals.REQUIRE_SUDO_SEPARATION` stays False and aws-exp refuses every `--approval` and every
  `killswitch reset`. It does not print the `sudo tee` line either. The message is: "over-cap jobs and
  killswitch reset are off until bots run as a separate Unix user without sudo; ask the owner". The $5
  per-job cap is the only per-job limit. The owner reopens launches after a budget stop by deleting
  `control/KILLSWITCH` with the owner's own AWS login. The rest of this item describes the code path that comes
  back once the flag is set to True after the separation.
- Above the cap needs the owner: `launch --approval ID` (alias `--allow-cost ID`) reads
  `/etc/bot-office/aws-exp/approvals/ID.json`, which must be root-owned and not group/world-writable all the
  way up from `/`, not a symlink, `{"action": "launch", "max_usd" (at most $46.75), "max_hours" (at most 24),
  "type"?, "expires"}`, unexpired (at most 14 days) and unused. Use is recorded by an S3 conditional put
  (`If-None-Match: *`) of `control/approvals-used/ID`, so two launches can never share one approval. The claim
  happens only after `run-instances` succeeds (an instance whose claim loses is terminated), so a failed launch
  or a slot wait that runs out leaves the approval unused. `killswitch reset` deletes the marker first and
  claims after; if the claim loses, it writes the marker back. Without an
  approval, an over-cap launch is refused and aws-exp prints the exact `sudo tee` line that asks the owner:
  writing under `/etc/bot-office` is a Bot-Office sudo hard stop, so it is the owner's card even in YOLO.
  It would not be a hard gate on the VPS today, so it is off: see "Owner approvals and sudo" below.
- At launch: month spend + the remaining worst case of running jobs (to deadline + 0.5 h) + the new job's worst
  case must stay under the kill switch line (85% of $55 = $46.75), or the launch is refused.
- One launch at a time per machine: `flock` on `<state dir>/launch.lock` from the
  budget check through `job.json` and the local launch record; a launch that waits 120 s fails closed. The job
  source is packed and uploaded before the lock. A job launched from this machine in the last 10 minutes counts
  as running (for `max_running` and the remaining worst case) even if describe-instances has not shown it yet,
  unless its `status.json` already shows a final state. The state dir (lock, `jobs.json`, alert state, reap
  heartbeat) is fixed: `~/.local/state/aws-exp` of the Unix user, taken from the passwd entry. `$HOME` and other
  environment variables do not change it, so bots with different `HOME` values share one lock. Only the tests
  move it (`alerts.set_state_dir_for_tests`). Two different machines or Unix users still do not share the lock;
  run aws-exp from one place.
- Budget kill switch, run by `aws-exp reap` / `aws-exp killswitch check` (and before every launch): spend =
  the `printpilot-exp` budget's actual (budgets:ViewBudget) + every recorded job in the last 48 h (Budgets lags)
  + active tagged instances with no job record. That double-counts on purpose. At `killswitch_pct` (85%) of
  $55 it writes `control/KILLSWITCH`, terminates every `project=printpilot-exp` instance (even if the marker
  write fails) and blocks launches until the owner resets it (`killswitch reset --approval ID`, a
  `{"action": "killswitch-reset", "expires"}` approval as above). With the reference policy (below) the runner
  key cannot delete the marker at all, and the reset is the owner deleting `control/KILLSWITCH` with the
  owner's own AWS login; `killswitch reset` then says so. If the budget cannot be read it fails open
  to the month's recorded jobs (Spot price x hours x 1.25). A launch whose `job.json` cannot be written is
  terminated, so no job escapes the estimate. If that terminate itself fails, the error prints the instance ID
  and the command to stop it by hand. Budgets also sends email alerts.
- Recorded-job reads stay fast as jobs pile up (`reap` has a 400 s timeout; every launch runs the budget check
  under the launch lock): a *settled* job never changes, so its launch, end and Spot price go into
  `<state dir>/spend-cache.json` (temp file + rename under a short `flock`) and are not read from S3 again.
  Settled = its instance is not live and its end is fixed: a final `status.json` (end = its time), no final
  status but deadline + 0.5 h reaper grace + 20 min already past (end = that bound, never shortened later), or
  no `job.json` (S3 says 404) while the id time is more than 48 h launch lag + 2 h old (it can never launch:
  zero); a `job.json` that exists but is not a valid record fails the budget check closed. Nothing is settled
  while an instance with no `exp-job-id` tag is active, and the budget check scans every region a launch can
  use (`region`, `candidate_regions` and `home_region`), so a job is never settled because its instance was
  looked for in the wrong place. `job.json` is written once
  at launch, so its launch-time fields go into `<state dir>/job-meta-cache.json`: a live job costs no S3 read
  (it counts to now, so its status is not read), an unsettled one only its `status.json`, and the launch's
  remaining-worst-case check reads nothing. The `jobs/` listing, `describe-budget` and `describe-instances` run
  at once. A cache entry is never used for a job whose instance is live again. A cache that is
  unreadable, for another bucket or has any bad entry is ignored whole and rebuilt. A job whose id time
  (`MMDD-HHMMSS`) proves it ended before the window (id time + 48 h launch lag + 24 h + 0.5 h + 20 min + 1 h
  margin) is skipped unread unless its instance is still active; an id that does not parse is always read. A
  launch refuses to start more than 48 h after its job id was made (long slot waits), which is what makes that
  skip safe (there is no month filter). The remaining reads run 8 at a time. A read that fails for any reason
  other than "no such object" fails the budget check closed, and a job whose instance is still up counts to now
  and is not cached. Every `aws` CLI call has a 60 s timeout (a timeout is an error; the source upload and
  `fetch` have none).
  No Lambda (the account grants none); `aws_exp/killswitch.py` is the Lambda variant for later, not deployed.
- A failing `reap` (expired key, IAM change, any error) sends one Bot-Office chat line per failure streak to the
  bots whose jobs may still run (recorded at launch from `AWS_EXP_OWNER` or `BOT_OFFICE_BOT_NAME`) and to
  `notify_hod`, through the agent message API (`aws_exp/alerts.py`). From cron it needs `notify_token_file` and
  `notify_from` in the machine-local config; without them the reap log says "not sent" (the live cron does
  this until they are set). Every reap failure alerts, including a config that is missing or invalid, a failing
  `Ctx()` or rejected arguments. A recipient whose send failed is retried on the next failing reap; a
  recipient who already got the line is not sent it again. Use a minimal-scope agent token for one bot, never the master or owner token: any
  process of the same Unix user can read it. Each alert is a `steer` wake and counts against the 24-a-day wake
  cap. Each good reap writes `<state dir>/reap-heartbeat.json`. `aws-exp reap-heartbeat --max-age-min 45` exits 1
  and alerts (once per streak) when that heartbeat is missing or older than the limit. This catches a removed
  cron line, a broken venv or a hung reap. Run it from the HoD routine, or from a second cron line.
- `reap --grace-min` is clamped to 0..15: the 0.5 h pad in every worst case is 15 min of grace plus one 15-min
  cron period.
- Spot interruption: the instance polls the interruption notice and uploads partial results.
- No SSH key and the default security group; logs and results go to S3 only.
- Spend without Cost Explorer: `aws-exp cost` and the kill switch use the budget figure (budgets:ViewBudget)
  plus recent job runtime x Spot price; if the budget is unreadable, the whole month's job runtime x Spot
  price (x1.25). `--by-service` needs ce:GetCostAndUsage and is skipped with a warning without it.

## Budget lines

A budget line is a workload's own money cap, separate from the shared $55/month. Owner limits live in code
(`cli.LINES`, like `CEILINGS`); config `[lines.NAME]` may lower `daily_usd` / `total_usd`, never raise them.

| line | daily cap | total (pause) | start |
|---|---|---|---|
| `pipeline-v2` | $10 (midnight America/New_York) | $50 | 2026-12-11 |

- `aws-exp launch --line pipeline-v2 ...` writes `"line"` into `job.json`. An unknown name is refused. A job without
  `--line` is on the shared line, as before.
- Line spend = the recorded Spot cost (same method and 1.25 pad as the shared figure) of the line's jobs.
- Before the instance starts, under the launch lock, a launch is refused if the line's spend today + the line's running
  jobs' remaining worst case + this job's worst case passes the daily cap, or the same with the total passes the total
  cap. The message names the numbers. If spend cannot be read the launch fails closed. A daily refusal ends at the next
  midnight ET; nothing is written.
- **Pause:** when the line's total spend reaches its cap (checked at launch, in `reap` and in `killswitch check` /
  `line check`), aws-exp writes `control/LINE-NAME-PAUSED` (reason, spend, time), terminates the line's instances and
  alerts the owners (the same Bot-Office alert path as a failed reap). While the marker exists every launch on the line
  is refused. The shared kill switch is untouched.
- **Reset is owner-only,** like `killswitch reset`: `aws-exp line reset NAME` prints the approval line for the owner's
  card (`{"action": "line-reset", "line": NAME}`), then `aws-exp line reset NAME --approval ID`; or the owner deletes the
  marker with the owner's own AWS login. The cap itself only moves with a code change, so after a reset at the cap the
  next check pauses again; the owner optimises the pipeline or raises `LINES` first.
- **Shared line:** `budget_check` subtracts each line's spend this month (capped at its total) from the shared figure
  before comparing with the kill switch, but never goes below the shared jobs' own recorded spend. Line spend does not
  trip the shared kill switch, and shared spend does not count toward a line. `aws-exp cost` and `aws-exp line status`
  print today / total of cap / paused for each line.
- **Fix round 1 (1.2.1):** the shared kill switch trips first, then lines pause, and a failed pause (marker write
  denied, an S3 error on one line) is a warning, never an error that skips the shared switch. A line at its total cap
  refuses launches by the number even without the marker; apply the IAM policy (`aws-exp policy`) so the marker can be
  written. The pause alert is sent once per pause (`line-alert.json` in the state dir; `line reset` clears it). The
  shared figure subtracts the line's *unpadded* spend (the pad is only an upper bound), and no more than what is left of
  the line's total cap. A job's line comes from the same strict read as its launch time; a line launch is refused if a
  live instance has no readable job record. Settled jobs on a line stay in the local caches while the line exists.
- **One machine, one user:** the launch lock is per Unix user per machine (`launch.lock` in the state dir). Launch
  `--line pipeline-v2` only from the VPS user: launches from another machine or user do not see each other's lock and
  could both pass the line's cap check.

## Owner approvals and sudo

The approval file is only a hard gate if no bot can become root. Checked Dec 4 2026 on the VPS with `sudo -n -l`
(lists rules, reads no secrets): the Unix user that every bot, the Bot-Office controller and aws-exp run as has
passwordless sudo for every command (`NOPASSWD: ALL`). So:

- Any process of a bot can run `sudo tee /etc/bot-office/aws-exp/approvals/X.json` without a password. The
  Bot-Office sudo hard stop is a text match on the bot's own Bash command; a script file, `python -c`, or a child
  CLI that runs sudo never shows that text, so it never reaches the owner's card.
- The same user can read `~/.aws` and call AWS directly, and can edit aws-exp. On this box the limits that
  hold against a bot that sets out to get around aws-exp are only the AWS-side ones: the IAM policy (Spot only,
  listed types, tagged resources; no deletes under `control/` once the policy below is applied), the instance's
  own power-off, the cron reaper and the AWS budget.

So aws-exp fails closed. While `approvals.REQUIRE_SUDO_SEPARATION` is False (today), over-cap jobs and the
approval-gated `killswitch reset` are off. aws-exp refuses them with "over-cap jobs and killswitch reset are off
until bots run as a separate Unix user without sudo; ask the owner". `aws-exp doctor` prints "owner approvals:
OFF". The code path stays in place. After step 1 below, setting the flag to True turns it back on. Even then,
`approvals.read` refuses every approval if this user ever has passwordless sudo for everything again.

Recommended design (needs root and the owner):

1. **Bots run as their own Unix user with no sudo.** E.g. `bo-bot`: no sudoers rules, no read access to the
   controller's data dir or tokens. The controller and the owner keep the current user. This split is required: any
   `NOPASSWD` rule the controller's user has, a bot on that same user has too, including one for the helper.
   (Keeping one user and only making sudo ask for a password also stops forging, but then no card can write an
   approval; the owner would type `sudo` in a terminal. Any `NOPASSWD` rule for a shell, editor, `tee`, `cp`,
   `install`, `python` or similar is the same as `ALL`.)
2. **A root-owned helper is the only writer of approvals.** `sbin/aws-exp-approve` (in this repo, not
   installed): stdlib Python run with `python3 -I`, imports nothing from the repo, validates the body with the
   same limits as `approvals.read` (action, `max_usd` <= 46.75, `max_hours` <= 24, `type` name, expiry <= 14
   days, no unknown fields), refuses an existing ID, writes 0644 root:root with `O_EXCL|O_NOFOLLOW` under
   root-owned, non-writable directories, and appends a line to `/var/log/aws-exp-approvals.log`. Install:
   ```
   install -o root -g root -m 0755 ops/aws-exp/sbin/aws-exp-approve /usr/local/sbin/aws-exp-approve
   install -d -o root -g root -m 0755 /etc/bot-office/aws-exp/approvals
   echo 'CONTROLLER_USER ALL=(root) NOPASSWD: /usr/local/sbin/aws-exp-approve write *' \
     > /etc/sudoers.d/aws-exp-approve
   chmod 0440 /etc/sudoers.d/aws-exp-approve && visudo -c
   ```
   (CONTROLLER_USER is the controller's user after step 1; bots on `bo-bot` get no such rule. The trailing `*`
   lets only `write <anything>` through; the helper validates the ID itself.)
3. **The controller calls it only on the owner's own decision.** A Bot-Office card kind "aws-exp approval"
   whose Approve, pressed in the owner session (not YOLO, a relay, a batch card or the sudo auto-reviewer), runs
   `sudo -n /usr/local/sbin/aws-exp-approve write ID` with the body on stdin. Not built yet (controller change).
   Until then the owner's card on the printed `sudo tee` line remains the path.
4. **Then turn approvals back on**: set `approvals.REQUIRE_SUDO_SEPARATION = True`. Over-cap jobs and
   `killswitch reset --approval` work again, and `approvals.read` still refuses every approval if passwordless
   sudo for everything ever comes back.
5. **For a gate that also covers raw `aws` calls and edits to aws-exp**: a dedicated `aws-exp` Unix user owns
   `~/.aws` (0600) and a root-owned install of this code, and bots run it with
   `sudo -u aws-exp /usr/local/bin/aws-exp ...`. This is the real fix for the client-side caps (next section):
   as long as a bot can read the runner key, it can call `aws ec2 run-instances` directly and skip every
   aws-exp check. It is a larger change and **the owner's decision**.

The used markers need no root helper: with the reference IAM policy the runner key can create
`control/approvals-used/ID` but never delete it, so an approval cannot be replayed.

## IAM: what the runner key may do under control/

`aws-exp policy` (and `iam/operator-policy.json`) is the reference policy. Since Dec 4 2026 it splits S3 object
access: read everything; write and delete under `jobs/`; write only (no delete) `control/KILLSWITCH` and
`control/approvals-used/*`; and an explicit Deny on `s3:DeleteObject`/`s3:DeleteObjectVersion` under
`control/*`. A bot holding the key therefore cannot reopen launches by deleting the kill switch marker or
replay an approval by deleting its used marker. Consequences: a launch that claimed an approval and then
started nothing keeps the approval used (ask the owner again), and resetting the kill switch is the owner
deleting the marker with the owner's own AWS login. **The live runner policy is managed by Chief Of Staff and
has not been changed**; until it is, the old whole-bucket delete still applies.

## IAM: launch limits AWS itself enforces

Every cap above (per-job dollars, Spot `MaxPrice`, `max_running`, vCPUs, the month check, the lock, approvals)
is enforced by aws-exp, on the client. A bot holding the runner key can call `aws ec2 run-instances` directly and
skip them all. The reference policy (`iam/operator-policy.json`, `aws-exp policy`) now limits what IAM can limit:

- Region: `aws:RequestedRegion` must be one of the configured regions (`region` and `candidate_regions`, today
  us-east-1). This applies to every RunInstances allow, plus an explicit Deny outside them.
- Instance type: `ec2:InstanceType` must be one of the `[types]` in config. It is `StringEquals` (no longer
  `IfExists`), plus an explicit Deny for any other type.
- Disk: a volume is allowed only with `ec2:VolumeSize` <= `max_disk_gb` (200, never above the ceiling), plus an
  explicit Deny above it.
- Still Spot only, tagged `project=printpilot-exp`.

IAM cannot cap Spot price, instance count or vCPUs, so a bot with the key can still overspend within these
limits until the budget kill switch acts. The real fix is step 5 above: a separate `aws-exp` Unix user owns the
credentials and bots run aws-exp through it. That is the owner's decision. **Only the file was changed. The live
runner policy is managed by Chief Of Staff and nothing was applied to AWS.**

## Layout

- `bin/aws-exp`: entry point. `aws_exp/cli.py`: commands. `aws_exp/bootstrap.sh`: user-data body.
  `aws_exp/approvals.py`: owner approvals. `aws_exp/alerts.py`: reap-failure alerts.
  `sbin/aws-exp-approve`: the root-owned approval writer (design above; not installed).
- `iam/operator-policy.json`: reference policy (`aws-exp policy`). `iam/setup-policy.json` and
  `aws_exp/killswitch.py`: from the original design (aws-exp created its own resources); not used on this account.
- S3: `jobs/<id>/{job.json,in.tar.gz,job.log,status.json,DONE.json,out.tar.gz,results/}`, `control/KILLSWITCH`,
  `control/approvals-used/<id>`.

## Tests

```bash
.venv/bin/pytest -q tests/    # moto server + real AWS CLI, local bootstrap runs, kill switch, secrets
```

In this repo, `ops/aws-exp/tests/` holds unit tests with a fake AWS CLI layer (no AWS calls, no credentials,
no real sudo). They run alone or together with the Bot-Office suite:
`PYTHONPATH=src pytest -q ops/aws-exp/tests tests/test_policy_aws_exp.py`. Shared helpers live in
`tests/awsexp_testlib.py`; import them from there, never `from conftest` (the repo root `tests/conftest.py`
would win).

`tests/test_live.py` runs only with real credentials and `AWS_EXP_LIVE=1`: one `tiny` Spot job (well under a
cent) that writes a unique marker, checked in S3, then waits for the instance to terminate itself.

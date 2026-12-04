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
aws-exp killswitch status|check|trip|reset --approval ID   # reset: owner only
```

`--cmd` alone (no `--job-dir`/`--repo`) runs a command in an empty directory. `--type` takes a class from
`config.toml` (`tiny` t3.micro, `cpu-small` 4 vCPU, `cpu` 16, `cpu-big` 32, `gpu` T4/L4/A10G,
`gpu-big`) or an EC2 type. Candidates are tried cheapest-first by current Spot price, falling back on capacity
errors. `--python` provisions Python 3.13 with uv from the job's `requirements.txt`, or the Railway image pins
in `aws_exp/requirements-ml.txt` so numbers stay comparable. Anything written to `$OUT_DIR` is uploaded.

The GPU Spot vCPU quota is 0 on this account (`gpu_spot_vcpus = 0` in `config.toml`), so `--type gpu`,
`gpu-big` or any g/p type fails at once with a message, before any AWS call. Standard Spot is 32 vCPUs.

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
- Above the cap needs the owner: `launch --approval ID` (alias `--allow-cost ID`) reads
  `/etc/bot-office/aws-exp/approvals/ID.json`, which must be root-owned and not group/world-writable all the
  way up from `/`, not a symlink, `{"action": "launch", "max_usd", "max_hours", "type"?, "expires"}`, unexpired
  (at most 14 days) and unused (S3 `control/approvals-used/ID`). Without one, an over-cap launch is refused and
  aws-exp prints the exact `sudo tee` line that asks the owner: writing under `/etc/bot-office` is a Bot-Office
  sudo hard stop, so it is the owner's card even in YOLO. A bot running as the same user can still edit this
  code; the gate closes the flag path, not that.
- At launch: month spend + the remaining worst case of running jobs (to deadline + 0.5 h) + the new job's worst
  case must stay under the kill switch line (85% of $55 = $46.75), or the launch is refused.
- Budget kill switch, run by `aws-exp reap` / `aws-exp killswitch check` (and before every launch): spend =
  the `printpilot-exp` budget's actual (budgets:ViewBudget) + every recorded job in the last 48 h (Budgets lags)
  + active tagged instances with no job record. That double-counts on purpose. At `killswitch_pct` (85%) of
  $55 it writes `control/KILLSWITCH`, terminates every `project=printpilot-exp` instance (even if the marker
  write fails) and blocks launches until the owner resets it (`killswitch reset --approval ID`, a
  `{"action": "killswitch-reset", "expires"}` approval as above). If the budget cannot be read it fails open
  to the month's recorded jobs (Spot price x hours x 1.25). A launch whose `job.json` cannot be written is
  terminated, so no job escapes the estimate. Budgets also sends email alerts.
  No Lambda (the account grants none); `aws_exp/killswitch.py` is the Lambda variant for later, not deployed.
- A failing `reap` (expired key, IAM change, any error) sends one Bot-Office chat line per failure streak to the
  bots whose jobs may still run (recorded at launch from `AWS_EXP_OWNER` or `BOT_OFFICE_BOT_NAME`) and to
  `notify_hod`, through the agent message API (`aws_exp/alerts.py`). From cron it needs `notify_token_file` and
  `notify_from` in the machine-local config; without them the reap log says "not sent".
- Spot interruption: the instance polls the interruption notice and uploads partial results.
- No SSH key and the default security group; logs and results go to S3 only.
- Spend without Cost Explorer: `aws-exp cost` and the kill switch use the budget figure (budgets:ViewBudget)
  plus recent job runtime x Spot price; if the budget is unreadable, the whole month's job runtime x Spot
  price (x1.25). `--by-service` needs ce:GetCostAndUsage and is skipped with a warning without it.

## Layout

- `bin/aws-exp`: entry point. `aws_exp/cli.py`: commands. `aws_exp/bootstrap.sh`: user-data body.
  `aws_exp/approvals.py`: owner approvals. `aws_exp/alerts.py`: reap-failure alerts.
- `iam/operator-policy.json`: reference policy (`aws-exp policy`). `iam/setup-policy.json` and
  `aws_exp/killswitch.py`: from the original design (aws-exp created its own resources); not used on this account.
- S3: `jobs/<id>/{job.json,in.tar.gz,job.log,status.json,DONE.json,out.tar.gz,results/}`, `control/KILLSWITCH`.

## Tests

```bash
.venv/bin/pytest -q tests/    # moto server + real AWS CLI, local bootstrap runs, kill switch, secrets
```

In this repo, `ops/aws-exp/tests/` holds unit tests with a fake AWS CLI layer (no AWS calls, no credentials):
`pytest -q ops/aws-exp/tests`.

`tests/test_live.py` runs only with real credentials and `AWS_EXP_LIVE=1`: one `tiny` Spot job (well under a
cent) that writes a unique marker, checked in S3, then waits for the instance to terminate itself.

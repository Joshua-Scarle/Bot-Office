# aws-exp: experiments on EC2 Spot

`bin/aws-exp` runs one experiment per EC2 Spot instance, ships logs and results to S3, and always terminates
the instance. Stdlib Python 3.11+ plus the official AWS CLI v2 (`~/.local/bin/aws`); no boto3 needed to run it.
Kaggle's free GPU stays first choice when a job fits there; aws-exp replaces the Railway `mpg-job-worker` runner
for everything else. Railway keeps hosting production web services.

Credentials come only from `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` or `~/.aws` (the AWS CLI chain).
aws-exp never prints, stores or forwards them: errors are redacted, instances use an IAM role, and launches
refuse `--env` keys, URLs with embedded credentials, or commands that contain key material.

## One-time

```bash
aws-exp policy            # day-to-day IAM policy for the operator access key (iam/operator-policy.json)
aws-exp policy --setup    # extra one-time policy for setup / killswitch reset (iam/setup-policy.json)
aws-exp setup             # bucket, IAM roles, $55/month budget alarm -> team@, budget kill switch
aws-exp doctor            # credentials, resources, Spot vCPU quotas
```

## Jobs

```bash
# Railway-runner contract: JOB_DIR with run_job.sh; $OUT_DIR and $NPROCS set; _job_meta.json written
aws-exp launch --job-dir JOB_DIR --type cpu-big --python --max-hours 3 --wait   # results -> JOB_DIR/_aws_out
python3 /workspace/tools/railway_job/job_pass.py JOB_DIR/_aws_out

# git repo (URL is cloned on the instance; a local path uploads committed files)
aws-exp launch --repo https://github.com/org/repo --ref main --cmd 'python train.py --out $OUT_DIR' --type gpu
aws-exp launch --repo . --cmd 'bash scripts/sweep.sh' --type cpu --region cheapest --dry-run   # price it first

aws-exp ls [--all]        # running jobs (and recent finished ones)
aws-exp logs JOB -f       # follow the log (shipped every 30 s)
aws-exp status JOB
aws-exp fetch JOB --out DIR
aws-exp cost [--by-service]
aws-exp kill JOB... | --all
aws-exp reap              # terminate anything past its deadline (cron-safe)
aws-exp killswitch status|trip|reset
```

`--type` takes a class from `config.toml` (`cpu-small` 4 vCPU, `cpu` 16, `cpu-big` 32, `gpu` T4/L4/A10G,
`gpu-big`) or an EC2 type. Candidates are tried cheapest-first by current Spot price, falling back on capacity
errors. `--python` provisions Python 3.13 with uv from the job's `requirements.txt`, or the Railway image pins
in `aws_exp/requirements-ml.txt` so numbers stay comparable. Anything written to `$OUT_DIR` is uploaded.

## Safety limits

- Hard max-hours, three layers: the instance schedules its own power-off at the deadline (shutdown behavior
  = terminate) and kills the command `GRACE` (10 min) earlier so results upload; an EventBridge Scheduler
  one-shot terminates the instance 5 min after the deadline even if the OS hangs; `aws-exp reap` from cron.
- `hard_max_hours` (24), `max_job_usd` (Spot price x max-hours, $15), `max_running` (4) in `config.toml`.
- Budget: AWS Budgets $55/month on the whole account; emails team@ at 80% actual, 100% forecast, 100% actual.
  At 100% actual it also publishes to SNS, which runs the `printpilot-exp-killswitch` Lambda: it terminates
  every `printpilot-exp=true` instance in all configured regions and writes `control/KILLSWITCH`, which blocks
  new launches until `aws-exp killswitch reset`. Budgets data refreshes a few times a day, so the per-job
  limits above are the fast guard and the budget is the backstop.
- Spot interruption: the instance polls the interruption notice and uploads partial results.
- Everything is tagged `printpilot-exp=true` (instance, volume, Spot request, roles, bucket, topic, Lambda).
- S3 `jobs/` expire after 90 days.

## Layout

- `bin/aws-exp`: entry point. `aws_exp/cli.py`: commands. `aws_exp/bootstrap.sh`: user-data body.
- `aws_exp/killswitch.py`: budget Lambda. `iam/operator-policy.json`: access-key policy (attach as a managed
  policy; it is over the 2048-character inline limit). `iam/setup-policy.json`: attach only while running
  `aws-exp setup` or `killswitch reset`, then detach. `config.toml`.
- S3: `jobs/<id>/{job.json,in.tar.gz,job.log,status.json,DONE.json,out.tar.gz,results/}`, `control/KILLSWITCH`.

## Tests

```bash
.venv/bin/pytest -q tests/    # moto server + real AWS CLI, local bootstrap runs, kill switch, secrets
```

`tests/test_live.py` runs only when real credentials are present and `AWS_EXP_LIVE=1`.

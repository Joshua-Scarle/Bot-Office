# Experiments on AWS (aws-exp)

Owner, Dec 3 2026: cloud experiments move from Railway to AWS. Railway keeps hosting production web services
(the PrintPilot site and its services); only experiments move. Kaggle's free GPU stays first choice when a job
fits there (the standing rule: prefer cheap or free compute).

**Status: prepared, not live.** Until the owner's AWS account exists and the live aws-exp test has passed, the
Railway runner (`~/bo-tools/railway_job`, `mpg-ml-compute` / `mpg-job-worker`) keeps working and keeps its
0.12.49 allows. After the live test the owner flips the rule; nothing here removes Railway.

## Where an experiment runs

1. **Kaggle** (free GPU/CPU, 12 h sessions) when the job fits: public data or a private Kaggle dataset, no
   secrets, under Kaggle's quotas.
2. **AWS EC2 Spot through `aws-exp`** for everything else: CPU sweeps, model training, MS/MPG/BT experiment
   batches, GPU jobs that do not fit Kaggle.
3. **Railway**: production web services only. Do not create new Railway runner services for experiments.

## aws-exp

`aws-exp` is on the bots' PATH (`bin/aws-exp` runs `ops/aws-exp/bin/aws-exp`; it needs AWS CLI v2 on PATH and
the operator key in `~/.aws/credentials`). One Spot instance per job; logs and results go to
`s3://printpilot-exp-<account>/jobs/<id>/`; the instance always terminates.

```bash
aws-exp launch --job-dir JOB_DIR --type cpu-big --python --max-hours 3 --wait   # results -> JOB_DIR/_aws_out
aws-exp launch --repo https://github.com/org/repo --ref main --cmd 'python train.py --out $OUT_DIR' --type gpu
aws-exp launch ... --dry-run      # price it first (Spot $/h per candidate, the job's worst case)
aws-exp ls | logs JOB -f | status JOB | fetch JOB --out DIR | cost | kill JOB | reap | doctor
```

`JOB_DIR` follows the Railway runner contract (`run_job.sh`, `$OUT_DIR`, `$NPROCS`, `_job_meta.json`), so
`job_pass.py JOB_DIR/_aws_out` works unchanged. Types: `cpu-small` 4 vCPU, `cpu` 16, `cpu-big` 32, `gpu`
(T4/L4/A10G), `gpu-big`. `--python` installs the Railway image pins (numpy, pandas, scipy, scikit-learn 1.9.1,
xgboost 3.4.1) so numbers stay comparable with earlier Railway runs.

## Limits (built in, no card needed)

- `--max-hours` (default 4, hard cap 24): the instance powers itself off at the deadline, an EventBridge
  schedule terminates it 5 minutes later even if the OS hangs, and `aws-exp reap` sweeps anything left.
- At most $15 per job (Spot price x max-hours) and 4 jobs running at once.
- AWS Budgets at **$55/month** (the same stop line as Railway's spend guard) emails the team inbox
  (`alert_email` in the box config, kept out of this public repo) at 80% actual, 100% forecast and 100%
  actual. At 100% actual a kill switch Lambda terminates every `printpilot-exp` instance and blocks new
  launches until the owner resets it.
- Everything is tagged `printpilot-exp`.

## Approval policy (Dec 3 2026)

Runs without a card: every `aws-exp` command except the ones below, and raw `aws` reads (`describe-*`,
`list-*`, `get-*`, `s3 ls`, S3 downloads, `sts get-caller-identity`).

Asks (`deploy` class): `aws-exp setup`, `aws-exp killswitch reset`, `--allow-cost` (a job above $15),
`--allow-secret-env`, and any other raw `aws` call (`ec2 run-instances`, `iam ...`, `s3 cp` uploads, `s3 rm`,
Lambda/Budgets changes). `aws configure set/import` asks as `credentials`. Bots never read, print or copy the
AWS keys; `~/.aws` stays a guarded path.

## Reporting

Report AWS runs like Railway runs: job id, instance type and region, wall time, the `aws-exp cost` figure, and
where the results are (`_aws_out` or `s3://.../jobs/<id>/results/`). A job that ends `timeout`, `interrupted`
(Spot reclaimed the instance) or `upload_failed` is reported as such, not as a result.

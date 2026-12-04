# Vendored copy

Copied from the box's aws-runner repo (`/workspace/aws-runner`, commit 01c8dbb, Dec 3 2026). The tests (moto
server + real AWS CLI, local bootstrap runs, presigned payload, kill switch, secret hygiene, live Spot test)
live there; change the code there first and copy it back here.

`bin/aws-exp` at the repo root puts it on the bots' PATH. It needs AWS CLI v2 on PATH (or `~/.local/bin/aws`),
the `printpilot-exp` profile in `~/.aws`, and the machine-local config `~/.config/aws-exp/config.toml` (the
real account ID and bucket; this repo is public, so `config.toml` here is a template with them left empty).

Not yet ported back: the Dec 4 2026 follow-up review fixes made here first (launch lock and atomic approval claim,
owner-only `control/` IAM policy, sudo posture check, `sbin/aws-exp-approve`, `--grace-min` clamp, approval upper
bounds, alerts fixes; and review 2: approvals off until user separation, IAM region/type/disk
limits, fixed state dir, reap setup alerts and `reap-heartbeat`, claim after launch, per-recipient alerts). Copy them to the aws-runner repo before the next re-vendor, or the re-vendor will undo them.

Also not yet ported back (fix/aws-spend-cache, Dec 4 2026): `recorded_spend` settled-job cache
(`spend-cache.json`: final, past-deadline and never-launched jobs), the `job.json` meta cache (`job-meta-cache.json`),
parallel fixed calls in `budget_check`, skip-by-job-id, parallel reads, fail-closed job reads, the 60 s `aws` CLI timeout, and the 48 h job-id launch-lag guard
in `launch`.

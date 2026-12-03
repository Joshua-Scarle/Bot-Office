# Vendored copy

Copied from the box's aws-runner repo (`/workspace/aws-runner`, commit 01c8dbb, Dec 3 2026). The tests (moto
server + real AWS CLI, local bootstrap runs, presigned payload, kill switch, secret hygiene, live Spot test)
live there; change the code there first and copy it back here.

`bin/aws-exp` at the repo root puts it on the bots' PATH. It needs AWS CLI v2 on PATH (or `~/.local/bin/aws`),
the `printpilot-exp` profile in `~/.aws`, and the machine-local config `~/.config/aws-exp/config.toml` (the
real account ID and bucket; this repo is public, so `config.toml` here is a template with them left empty).

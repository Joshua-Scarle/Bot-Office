# Vendored copy

Copied from the box's aws-runner repo (`/workspace/aws-runner`, commit b53a795, Dec 3 2026). The tests (moto
server + real AWS CLI, local bootstrap runs, kill switch, secret hygiene) live there; change the code there
first and copy it back here. `bin/aws-exp` at the repo root puts it on the bots' PATH. It needs AWS CLI v2 on
PATH (or `~/.local/bin/aws`) and the operator key in `~/.aws/credentials` (docs/aws-experiments.md).

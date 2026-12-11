"""aws-exp (Dec 3 2026): experiments run on AWS EC2 Spot through aws-exp (docs/aws-experiments.md).

Day-to-day aws-exp commands run without a card (aws-exp caps time, cost and running jobs itself, and the $55
budget kill switch stops everything); one-time setup, a kill switch reset, --allow-cost, --allow-secret-env and
--on-demand (Dec 4 2026: on-demand for expensive jobs needs the owner) ask. Raw `aws` calls run when they only
read; any other raw aws call asks.
"""
import pytest

from botoffice import policy


def judge(tmp_path, command):
    scope = policy.Scope(workspace=str(tmp_path), cwd=str(tmp_path))
    return policy.judge("Bash", command, [], {"command": command}, scope)


ALLOWED = [
    "aws-exp launch --job-dir /tmp/ms-run --type cpu-big --python --max-hours 3 --wait",
    "aws-exp launch --repo https://github.com/acme/app --ref main --cmd 'python train.py --out results' --type gpu",
    "aws-exp launch --repo . --cmd 'bash sweep.sh' --type cpu --region cheapest --dry-run",
    "aws-exp launch --job-dir d --type cpu-small --max-hours 1 --on-demand-ok old-1204-100000-abcd",
    "aws-exp ls --all",
    "aws-exp logs exp-20261203-abc -f",
    "aws-exp status exp-20261203-abc",
    "aws-exp fetch exp-20261203-abc --out /tmp/r",
    "aws-exp cost --by-service",
    "aws-exp kill --all",
    "aws-exp kill exp-20261203-abc",
    "aws-exp reap",
    "aws-exp doctor",
    "aws-exp policy --setup",
    "aws-exp killswitch status",
    "aws-exp line status",
    "aws-exp line status pipeline-v2",
    "aws-exp line check",
    "aws-exp launch --job-dir d --type cpu --line pipeline-v2",
    "aws-exp killswitch trip --reason 'runaway sweep'",
    "python3 ~/printpilot-agentdesk/ops/aws-exp/bin/aws-exp ls",
    "aws --version",
    "aws sts get-caller-identity",
    "aws ec2 describe-instances --region us-east-1 --filters Name=tag:printpilot-exp,Values=true",
    "aws ec2 describe-spot-price-history --instance-types c7a.8xlarge --max-items 5",
    "aws --region us-west-2 ce get-cost-and-usage --time-period Start=2026-12-01,End=2026-12-03",
    "aws s3 ls s3://printpilot-exp-123/jobs/",
    "aws s3 cp s3://printpilot-exp-123/jobs/x/out.tar.gz /tmp/out.tar.gz",
    "aws s3 sync s3://printpilot-exp-123/jobs/x/results/ ./results/",
    "aws s3 cp s3://printpilot-exp-123/jobs/x/results/ ./r --recursive --exclude *.tmp",
    "aws configure list",
]


@pytest.mark.parametrize("command", ALLOWED)
def test_experiment_work_runs_without_a_card(tmp_path, command):
    verdict = judge(tmp_path, command)
    assert verdict.effect == "allow", verdict.reason


ASKED = [
    ("aws-exp setup", "deploy", "setup"),
    ("aws-exp setup --email someone@example.com --budget 500", "deploy", "setup"),
    ("aws-exp killswitch reset", "deploy", "reset"),
    ("aws-exp line reset pipeline-v2", "deploy", "line reset"),
    ("aws-exp line reset pipeline-v2 --approval x-1a2b3c", "deploy", "line reset"),
    ("aws-exp line $ACTION pipeline-v2", "deploy", "line reset"),
    ("aws-exp launch --job-dir d --type cpu --allow-cost", "deploy", "--allow-cost"),
    ("aws-exp launch --job-dir d --type cpu --allow-c", "deploy", "--allow-cost"),
    ("aws-exp launch --job-dir d --env API_TOKEN=x --allow-secret-env", "deploy", "--allow-secret-env"),
    ("aws-exp launch --job-dir d --allow-s", "deploy", "--allow-secret-env"),
    ("aws-exp launch --job-dir d --type cpu --on-demand", "deploy", "--on-demand"),
    ("aws-exp launch --job-dir d --type cpu --max-hours 1 --on-demand --wait", "deploy", "--on-demand"),
    ("python3 ops/aws-exp/bin/aws-exp setup", "deploy", "setup"),
    ("bash -c 'aws-exp killswitch reset'", "deploy", "reset"),
    ("aws-exp $VERB", "deploy", "run time"),
    ("aws ec2 run-instances --image-id ami-1 --instance-type p5.48xlarge", "deploy", "run-instances"),
    ("aws ec2 terminate-instances --instance-ids i-1", "deploy", "terminate-instances"),
    ("aws iam create-access-key --user-name x", "deploy", "create-access-key"),
    ("aws budgets delete-budget --account-id 1 --budget-name b", "deploy", "delete-budget"),
    ("aws --region us-east-1 lambda update-function-code --function-name f --zip-file fileb://f.zip", "deploy", "lambda"),
    ("aws s3 rm s3://printpilot-exp-123/control/KILLSWITCH", "deploy", "s3 rm"),
    ("aws s3 cp ./data s3://printpilot-exp-123/x --recursive", "deploy", "s3 cp"),
    ("aws s3 mb s3://new-bucket", "deploy", "s3 mb"),
    ("aws s3 cp ./data s3://printpilot-exp-123/x --recursive --exclude foo", "deploy", "s3 cp"),
    ("aws s3 sync s3://printpilot-exp-123/a s3://other-bucket/b", "deploy", "s3 sync"),
    ("aws s3 mv s3://printpilot-exp-123/a ./a", "deploy", "s3 mv"),
    ("aws configure set aws_access_key_id AKIAEXAMPLE", "credentials", "configure"),
    ("aws configure", "credentials", "configure"),
    ("aws $ARGS", "deploy", "run time"),
    ("aws --region $ARGS", "deploy", "run time"),
    ("aws --profile `echo x` s3 ls", "deploy", "run time"),
    ("aws-exp killswitch re${ACTION}", "deploy", "reset"),
    ("aws-exp launch --job-dir d --allow-${SUFFIX}", "deploy", "run time"),
    ("aws-exp launch --job-dir d --allow-$(echo secret-env)", "deploy", "run time"),
    ("aws s3 cp s3://printpilot-exp-123/jobs/x/o.tgz \"$DEST\"", "deploy", "s3 cp"),
    ("aws s3 sync s3://printpilot-exp-123/jobs/x/ ${DEST}", "deploy", "s3 sync"),
    ("aws-exp killswitch \"$action\"", "deploy", "reset"),
    ("aws-exp launch --job-dir d $FLAGS", "deploy", "run time"),
    ("aws --region=$ARGS s3 ls", "deploy", "run time"),
    ("aws --profile=`echo x` s3 ls", "deploy", "run time"),
    ("aws-exp launch --job-dir d --env FOO=x$FLAGS", "deploy", "run time"),
    ("aws-exp launch --job-dir d --cmd \"run `echo --allow-secret-env`\"", "deploy", "run time"),
]


@pytest.mark.parametrize(("command", "key", "why"), ASKED)
def test_account_changes_and_raw_aws_writes_ask(tmp_path, command, key, why):
    verdict = judge(tmp_path, command)
    assert (verdict.effect, verdict.key) == ("ask", key), verdict.reason
    assert why in verdict.reason


def test_deploy_class_names_aws_exp():
    assert "aws-exp setup" in policy.ASK_CLASSES["deploy"][1]


# --- review fixes (Dec 4 2026): the owner-approval line aws-exp prints must always reach the owner's card ---------

def _aws_exp_approvals():
    import importlib
    import sys
    from pathlib import Path
    root = str(Path(__file__).resolve().parents[1] / "ops" / "aws-exp")
    if root not in sys.path:
        sys.path.insert(0, root)
    return importlib.import_module("aws_exp.approvals")


@pytest.mark.parametrize("action, fields", [("launch", {"max_usd": 12.5, "max_hours": 16, "type": "cpu"}),
                                            ("killswitch-reset", {})])
def test_owner_approval_line_is_a_sudo_hard_stop(action, fields):
    """Writing an aws-exp approval needs sudo into /etc/bot-office/...: a deterministic sudo hard stop, so it is
    the owner's card even in YOLO (rules.py keeps the card for a sudo hard stop) and the model is never asked."""
    from botoffice import sudo_review
    approvals = _aws_exp_approvals()
    line = approvals.owner_command("cost-x-1a2b3c", approvals.request_body(action, **fields))
    assert sudo_review.is_sudo(line) and policy.runs_sudo(line)
    assert sudo_review.hard_stop(line, "/tmp")


@pytest.mark.parametrize("command", [
    "aws-exp launch --job-dir d --type cpu --allow-cost cost-run-1a2b3c",
    "aws-exp launch --job-dir d --type cpu --allow-cost=cost-run-1a2b3c",
])
def test_allow_cost_with_an_id_still_asks(tmp_path, command):
    assert judge(tmp_path, command).effect == "ask"

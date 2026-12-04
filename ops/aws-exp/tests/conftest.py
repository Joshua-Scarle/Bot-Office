"""Unit tests for aws-exp with a fake AWS CLI layer: no AWS call, no AWS credentials or profiles are read."""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from aws_exp import alerts, approvals, cli  # noqa: E402


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Never reach the real account, credentials, Bot-Office or the real approval dir."""
    monkeypatch.setenv("AWS_PROFILE", "aws-exp-unit-test-no-such-profile")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent/aws-exp-test-config")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent/aws-exp-test-credentials")
    monkeypatch.setenv("AWS_EXP_AWS_BIN", "/nonexistent/aws")
    monkeypatch.setenv("AWS_EXP_STATE_DIR", str(tmp_path / "state"))
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_EXP_OWNER",
              "BOT_OFFICE_AGENT_TOKEN", "BOT_OFFICE_BOT_NAME", "BOT_OFFICE_API_URL"):
        monkeypatch.delenv(k, raising=False)
    top = tmp_path / "trust"
    adir = top / "etc" / "bot-office" / "aws-exp" / "approvals"
    adir.mkdir(parents=True)
    for d in (top, *adir.relative_to(top).parents, adir.relative_to(top)):
        os.chmod(top / d, 0o755)
    monkeypatch.setattr(approvals, "TRUST_TOP", top)
    monkeypatch.setattr(approvals, "APPROVAL_DIR", adir)
    monkeypatch.setattr(approvals, "TRUSTED_UID", os.getuid())
    monkeypatch.setattr(alerts, "_post", lambda *a, **k: pytest.fail("unexpected Bot-Office call"))
    monkeypatch.setattr(subprocess, "run", _no_subprocess(subprocess.run))


def _no_subprocess(real):
    def run(cmd, *a, **k):
        if cmd and "aws" in Path(str(cmd[0])).name:
            pytest.fail(f"real AWS CLI call attempted: {cmd[:3]}")
        return real(cmd, *a, **k)
    return run


class Proc:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class FakeAws:
    """Answers the AWS CLI calls aws-exp makes, from in-memory state."""

    def __init__(self):
        self.objects = {}                 # S3 key -> text
        self.instances = []               # describe-instances rows (dicts with Tags etc.)
        self.spot = {"c7a.4xlarge": 0.30, "c6a.4xlarge": 0.32, "c7i.4xlarge": 0.33, "c6i.4xlarge": 0.34,
                     "t3.micro": 0.004, "t3a.micro": 0.0035}
        self.budget_actual = 1.0
        self.calls = []
        self.fail = {}                    # "service op" -> stderr

    def _key(self, url):
        return re.sub(r"^s3://[^/]+/", "", url)

    def run(self, *args, region=None, stdin=None):
        args = [str(a) for a in args]
        self.calls.append(args)
        op = " ".join(args[:2])
        if op in self.fail:
            return Proc(254, "", self.fail[op])
        if op == "sts get-caller-identity":
            return Proc(0, json.dumps({"Account": "123456789012"}))
        if op == "s3api head-object":
            key = args[args.index("--key") + 1]
            return Proc(0, "{}") if key in self.objects else Proc(254, "", "An error occurred (404) when calling "
                                                                         "the HeadObject operation: Not Found")
        if op == "s3 cp":
            src, dst = args[2], args[3]
            if src == "-":
                self.objects[self._key(dst)] = stdin
                return Proc(0)
            if dst == "-":
                k = self._key(src)
                return Proc(0, self.objects[k]) if k in self.objects else Proc(1, "", "(404) Not Found")
            self.objects[self._key(dst)] = "<upload>"
            return Proc(0)
        if op == "s3 rm":
            self.objects.pop(self._key(args[2]), None)
            return Proc(0)
        if op == "s3 presign":
            return Proc(0, "https://b.s3.amazonaws.com/" + self._key(args[2]) + "?X-Amz-Signature=abc")
        if op == "s3api list-objects-v2":
            jobs = sorted({k.split("/")[1] for k in self.objects if k.startswith("jobs/")})
            return Proc(0, json.dumps({"CommonPrefixes": [{"Prefix": f"jobs/{j}/"} for j in jobs]}))
        if op == "budgets describe-budget":
            return Proc(0, json.dumps({"Budget": {"BudgetLimit": {"Amount": "55"}, "CalculatedSpend": {
                "ActualSpend": {"Amount": str(self.budget_actual)}}}}))
        if op == "ec2 describe-spot-price-history":
            types = args[args.index("--instance-types") + 1:args.index("--product-descriptions")]
            return Proc(0, json.dumps({"SpotPriceHistory": [{"InstanceType": t, "SpotPrice": str(self.spot[t])}
                                                            for t in types if t in self.spot]}))
        if op == "ec2 describe-instances":
            return Proc(0, json.dumps({"Reservations": [{"Instances": self.instances}] if self.instances else []}))
        if op == "ec2 describe-images":
            return Proc(0, json.dumps({"Images": [{"ImageId": "ami-1", "RootDeviceName": "/dev/xvda",
                                                   "CreationDate": "2026-12-01"}]}))
        if op == "ec2 run-instances":
            return Proc(0, json.dumps({"Instances": [{"InstanceId": f"i-{len(self.calls):04d}"}]}))
        if op == "ec2 terminate-instances":
            return Proc(0, "{}")
        raise AssertionError(f"unexpected aws call {args}")

    def __call__(self, *args, region=None, stdin=None):
        p = self.run(*args, region=region, stdin=stdin)
        if p.returncode:
            raise cli.AwsError([str(a) for a in args], p.stderr)
        s = (p.stdout or "").strip()
        try:
            return json.loads(s) if s else {}
        except json.JSONDecodeError:
            return s

    def ok(self, *args, ignore=(), region=None):
        try:
            return self(*args, region=region)
        except cli.AwsError as e:
            if e.code in ignore:
                return None
            raise

    def ran(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]

    def add_instance(self, job, itype="c7a.4xlarge", hours_left=2.0, launched_ago_h=1.0):
        now = time.time()
        self.instances.append({"InstanceId": f"i-{job}", "InstanceType": itype, "State": {"Name": "running"},
                               "LaunchTime": cli.iso(now - launched_ago_h * 3600),
                               "Tags": [{"Key": "exp-job-id", "Value": job},
                                        {"Key": "exp-deadline", "Value": cli.iso(now + hours_left * 3600)}]})


TEMPLATE = (ROOT / "config.toml").read_text()


@pytest.fixture
def cfg_text():
    return TEMPLATE.replace('account_id = ""', 'account_id = "123456789012"').replace(
        'bucket = ""', 'bucket = "printpilot-exp-test"')


@pytest.fixture
def fake(monkeypatch, tmp_path, cfg_text):
    f = FakeAws()
    path = tmp_path / "config.toml"
    path.write_text(cfg_text)
    monkeypatch.setenv("AWS_EXP_CONFIG", str(path))
    monkeypatch.setattr(cli, "Aws", lambda profile=None: f)
    f.config_path = path
    return f


@pytest.fixture
def run_cli(capsys):
    def run(*argv):
        rc = cli.main([str(a) for a in argv])
        cap = capsys.readouterr()
        return rc, cap.out, cap.err
    return run


@pytest.fixture
def job_dir(tmp_path):
    d = tmp_path / "job"
    d.mkdir()
    (d / "run_job.sh").write_text("echo hi > $OUT_DIR/x\n")
    return d


def write_approval(approval_id, body, mode=0o644):
    p = approvals.APPROVAL_DIR / f"{approval_id}.json"
    p.write_text(json.dumps(body))
    os.chmod(p, mode)
    return p

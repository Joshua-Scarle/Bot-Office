"""Shared helpers for the aws-exp unit tests (fake AWS CLI layer, approval files).

Kept out of conftest.py so `from conftest import ...` never picks up the repo-root tests/conftest.py
when both suites run in one pytest session."""
import json
import os
import re
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aws_exp import approvals, cli  # noqa: E402


def _no_subprocess(real):
    def run(cmd, *a, **k):
        if cmd and "aws" in Path(str(cmd[0])).name:
            pytest.fail(f"real AWS CLI call attempted: {cmd[:3]}")
        if cmd and Path(str(cmd[0])).name == "sudo":
            pytest.fail(f"real sudo call attempted: {cmd[:3]}")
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
        self.deny_delete = []             # key prefixes `s3 rm` is denied on (the owner-only IAM policy)
        self.deny_put = []                # key prefixes `s3 cp - KEY` (a write) is denied on (policy not re-applied)
        self.head_error = []              # key prefixes `s3api head-object` fails on with a 500 (not a 404)
        self.get_error = []               # key prefixes `s3 cp KEY -` (a read) fails on with a 500

    def _key(self, url):
        return re.sub(r"^s3://[^/]+/", "", url)

    def run(self, *args, region=None, stdin=None, timeout=None):
        args = [str(a) for a in args]
        self.calls.append(args)
        op = " ".join(args[:2])
        if op in self.fail:
            return Proc(254, "", self.fail[op])
        if op == "sts get-caller-identity":
            return Proc(0, json.dumps({"Account": "123456789012"}))
        if op == "s3api head-object":
            key = args[args.index("--key") + 1]
            if any(key.startswith(pre) for pre in self.head_error):
                return Proc(254, "", "An error occurred (500) when calling the HeadObject operation: InternalError")
            return Proc(0, "{}") if key in self.objects else Proc(254, "", "An error occurred (404) when calling "
                                                                         "the HeadObject operation: Not Found")
        if op == "s3 cp":
            src, dst = args[2], args[3]
            if src == "-":
                if any(self._key(dst).startswith(pre) for pre in self.deny_put):
                    return Proc(1, "", "upload failed: An error occurred (AccessDenied) when calling the PutObject "
                                       "operation: Access Denied")
                self.objects[self._key(dst)] = stdin
                return Proc(0)
            if dst == "-":
                k = self._key(src)
                if any(k.startswith(pre) for pre in self.get_error):
                    return Proc(1, "", "An error occurred (500) when calling the GetObject operation: InternalError")
                return Proc(0, self.objects[k]) if k in self.objects else Proc(1, "", "(404) Not Found")
            self.objects[self._key(dst)] = "<upload>"
            return Proc(0)
        if op == "s3 rm":
            key = self._key(args[2])
            if any(key.startswith(pre) for pre in self.deny_delete):
                return Proc(1, "", "delete failed: An error occurred (AccessDenied) when calling the DeleteObject "
                                   "operation: Access Denied")
            self.objects.pop(key, None)
            return Proc(0)
        if op == "s3api put-object":
            key = args[args.index("--key") + 1]
            if "--if-none-match" in args and key in self.objects:
                return Proc(254, "", "An error occurred (PreconditionFailed) when calling the PutObject operation: "
                                     "At least one of the pre-conditions you specified did not hold")
            self.objects[key] = Path(args[args.index("--body") + 1]).read_text()
            return Proc(0, json.dumps({"ETag": '"x"'}))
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

    def __call__(self, *args, region=None, stdin=None, timeout=None):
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



def write_approval(approval_id, body, mode=0o644):
    p = approvals.APPROVAL_DIR / f"{approval_id}.json"
    p.write_text(json.dumps(body))
    os.chmod(p, mode)
    return p

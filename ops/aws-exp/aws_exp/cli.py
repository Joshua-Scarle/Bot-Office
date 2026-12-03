"""aws-exp: run experiments on EC2 Spot instances, results and logs in S3.

Every call goes through the official AWS CLI v2. Credentials come only from the AWS CLI's own chain
(AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY or ~/.aws); aws-exp never prints, stores, or forwards them.
"""
import argparse
import base64
import datetime as dt
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import uuid
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FINAL_STATES = {"done", "timeout", "setup_failed", "interrupted", "upload_failed"}
CAPACITY_ERRORS = {"InsufficientInstanceCapacity", "SpotMaxPriceTooLow", "InsufficientCapacity",
                   "Unsupported", "InsufficientHostCapacity", "InvalidParameterCombination"}
USERDATA_LIMIT = 16 * 1024


class ExpError(Exception):
    pass


class AwsError(ExpError):
    def __init__(self, args, stderr):
        m = re.search(r"\(([A-Za-z0-9.]+)\)", stderr or "")
        self.code = m.group(1) if m else ""
        super().__init__(f"aws {' '.join(args[:2])} failed: {stderr}")


# ---------------------------------------------------------------- secret hygiene

KEY_ID_RE = re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])")
SECRET_ENV = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
SECRETISH_NAME = re.compile(r"SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE|CREDENTIAL|(^|_)KEY($|_)", re.I)


def secret_values():
    vals = {os.environ.get(n) for n in SECRET_ENV}
    cred = Path(os.environ.get("AWS_SHARED_CREDENTIALS_FILE", "~/.aws/credentials")).expanduser()
    try:
        for line in cred.read_text().splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip().lower() in ("aws_access_key_id", "aws_secret_access_key", "aws_session_token"):
                vals.add(v.strip())
    except OSError:
        pass
    return {v for v in vals if v and len(v) >= 8}


def redact(text):
    if not text:
        return text
    for v in secret_values():
        text = text.replace(v, "***")
    return KEY_ID_RE.sub("***", text)


def assert_no_secrets(text, what):
    if KEY_ID_RE.search(text) or any(v in text for v in secret_values()):
        raise ExpError(f"refusing: {what} contains AWS credentials")


def out(msg=""):
    print(redact(str(msg)), flush=True)


def warn(msg):
    print("aws-exp: " + redact(str(msg)), file=sys.stderr, flush=True)


# ---------------------------------------------------------------- aws cli wrapper

class Aws:
    def __init__(self):
        self.bin = (os.environ.get("AWS_EXP_AWS_BIN") or shutil.which("aws")
                    or str(Path.home() / ".local/bin/aws"))

    def run(self, *args, region=None, stdin=None):
        cmd = [self.bin, *map(str, args), "--output", "json", "--no-cli-pager"]
        if region:
            cmd += ["--region", region]
        try:
            return subprocess.run(cmd, capture_output=True, text=True, input=stdin)
        except FileNotFoundError:
            raise ExpError(f"AWS CLI v2 not found ({self.bin}); install it or set AWS_EXP_AWS_BIN")

    def __call__(self, *args, region=None, stdin=None):
        p = self.run(*args, region=region, stdin=stdin)
        if p.returncode:
            raise AwsError([str(a) for a in args], redact(p.stderr.strip()))
        s = p.stdout.strip()
        try:
            return json.loads(s) if s else {}
        except json.JSONDecodeError:
            return s

    def ok(self, *args, ignore=(), region=None):
        """Call, treating the listed error codes as success (idempotent setup)."""
        try:
            return self(*args, region=region)
        except AwsError as e:
            if e.code in ignore:
                return None
            raise


# ---------------------------------------------------------------- config and names

def load_config():
    path = Path(os.environ.get("AWS_EXP_CONFIG", ROOT / "config.toml"))
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    cfg.setdefault("types", {})
    cfg.setdefault("ami", {})
    return cfg


class Ctx:
    def __init__(self, cfg=None, aws=None):
        self.cfg = cfg or load_config()
        self.aws = aws or Aws()
        self._account = None

    @property
    def p(self):
        return self.cfg.get("name_prefix", "printpilot-exp")

    @property
    def tag(self):
        return self.cfg.get("tag_key", "printpilot-exp")

    @property
    def home(self):
        return self.cfg.get("home_region", "us-east-1")

    @property
    def regions(self):
        regs = list(self.cfg.get("candidate_regions", []))
        default = self.cfg.get("region", "us-east-1")
        if default != "cheapest" and default not in regs:
            regs.insert(0, default)
        return regs or ["us-east-1"]

    @property
    def account(self):
        if not self._account:
            try:
                self._account = self.aws("sts", "get-caller-identity", region=self.home)["Account"]
            except AwsError as e:
                raise ExpError(f"no usable AWS credentials ({e.code or 'error'}); set AWS_ACCESS_KEY_ID/"
                               "AWS_SECRET_ACCESS_KEY or configure ~/.aws, then run `aws-exp doctor`")
        return self._account

    @property
    def bucket(self):
        return self.cfg.get("bucket") or f"{self.p}-{self.account}"

    def s3(self, key=""):
        return f"s3://{self.bucket}/{key}"

    def role(self, kind):
        return f"{self.p}-{kind}"

    def role_arn(self, kind):
        return f"arn:aws:iam::{self.account}:role/{self.role(kind)}"


# ---------------------------------------------------------------- s3 helpers

def s3_get_text(ctx, key):
    p = ctx.aws.run("s3", "cp", ctx.s3(key), "-", region=ctx.home)
    return p.stdout if p.returncode == 0 else None


def s3_get_json(ctx, key):
    t = s3_get_text(ctx, key)
    try:
        return json.loads(t) if t else None
    except json.JSONDecodeError:
        return None


def s3_put_text(ctx, key, text):
    ctx.aws("s3", "cp", "-", ctx.s3(key), "--only-show-errors", region=ctx.home, stdin=text)


def killswitch_marker(ctx):
    """The marker dict if tripped, None only when S3 confirms there is no marker; anything else fails closed."""
    p = ctx.aws.run("s3api", "head-object", "--bucket", ctx.bucket, "--key", "control/KILLSWITCH", region=ctx.home)
    if p.returncode:
        if re.search(r"\(404\)|Not Found|NoSuchKey", p.stderr):
            return None
        raise ExpError(f"cannot verify the kill switch: {redact(p.stderr.strip())}")
    return s3_get_json(ctx, "control/KILLSWITCH") or {"reason": "marker present (unreadable)"}


# ---------------------------------------------------------------- instances

ACTIVE_STATES = "pending,running,stopping,stopped,shutting-down"


def find_instances(ctx, job_id=None, states="pending,running", regions=None):
    rows = []
    filters = [f"Name=tag:{ctx.tag},Values=true", f"Name=instance-state-name,Values={states}"]
    if job_id:
        filters.append(f"Name=tag:exp-job-id,Values={job_id}")
    for region in regions or ctx.regions:
        res = ctx.aws("ec2", "describe-instances", "--filters", *filters, region=region)
        for r in res.get("Reservations", []):
            for i in r["Instances"]:
                tags = {t["Key"]: t["Value"] for t in i.get("Tags", [])}
                rows.append({"region": region, "id": i["InstanceId"], "type": i["InstanceType"],
                             "state": i["State"]["Name"], "launched": i.get("LaunchTime", ""),
                             "job": tags.get("exp-job-id", "?"), "deadline": tags.get("exp-deadline", ""),
                             "owner": tags.get("exp-owner", "")})
    return rows


def terminate(ctx, rows):
    by_region = {}
    for r in rows:
        by_region.setdefault(r["region"], []).append(r["id"])
    for region, ids in by_region.items():
        ctx.aws("ec2", "terminate-instances", "--instance-ids", *ids, region=region)
    return sum(len(v) for v in by_region.values())


def is_gpu(type_or_class):
    return type_or_class.startswith("gpu") or bool(re.match(r"^(g|p)\d", type_or_class))


def spot_prices(ctx, region, types):
    """Lowest current Linux Spot price per instance type in a region ({} if unavailable)."""
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        res = ctx.aws("ec2", "describe-spot-price-history", "--instance-types", *types,
                      "--product-descriptions", "Linux/UNIX", "--start-time", now, region=region)
    except AwsError as e:
        warn(f"spot price lookup failed in {region}: {e.code}")
        return {}
    prices = {}
    for h in res.get("SpotPriceHistory", []):
        p = float(h["SpotPrice"])
        if p > 0:
            prices[h["InstanceType"]] = min(p, prices.get(h["InstanceType"], p))
    return prices


def plan_candidates(ctx, type_arg, region_arg):
    """Return [(region, type, price|None)] cheapest first."""
    types = ctx.cfg["types"].get(type_arg) or [type_arg]
    region = region_arg or ctx.cfg.get("region", "us-east-1")
    if region != "cheapest" and region not in ctx.regions:
        raise ExpError(f"region {region} is not in candidate_regions {ctx.regions}; the kill switch and reap only "
                       "scan those (add it to config.toml and re-run `aws-exp setup`)")
    regions = ctx.cfg.get("candidate_regions", [ctx.home]) if region == "cheapest" else [region]
    cands = []
    for reg in regions:
        prices = spot_prices(ctx, reg, types)
        cands += [(reg, t, prices.get(t)) for t in types]
    if region == "cheapest" and not any(c[2] for c in cands):
        cands = [c for c in cands if c[0] == ctx.home]
    cands.sort(key=lambda c: (c[2] is None, c[2] or 0, types.index(c[1])))
    return cands


def resolve_ami(ctx, region, gpu, override=None):
    if override:
        ami = override
    else:
        param = ctx.cfg["ami"]["gpu" if gpu else "cpu"]
        ami = ctx.aws("ssm", "get-parameter", "--name", param, region=region)["Parameter"]["Value"]
    try:
        imgs = ctx.aws("ec2", "describe-images", "--image-ids", ami, region=region).get("Images", [])
        root = (imgs[0].get("RootDeviceName") if imgs else None) or "/dev/xvda"
    except AwsError:
        root = "/dev/xvda"
    return ami, root


# ---------------------------------------------------------------- job source and user-data

PACK_EXCLUDE = {"_railway_out", "_aws_out", ".git", ".venv", "venv", "__pycache__", "node_modules", ".aws"}


def pack_dir(src):
    buf = io.BytesIO()

    def filt(ti):
        parts = Path(ti.name).parts
        if any(p in PACK_EXCLUDE for p in parts) or Path(ti.name).name in (".env", "credentials"):
            return None
        return ti
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        t.add(src, arcname=".", filter=filt)
    return buf.getvalue()


def pack_git(path, ref):
    dirty = subprocess.run(["git", "-C", path, "status", "--porcelain"], capture_output=True, text=True).stdout
    if dirty.strip():
        warn(f"{path} has uncommitted changes; only committed files at {ref or 'HEAD'} are sent")
    p = subprocess.run(["git", "-C", path, "archive", "--format=tar.gz", ref or "HEAD"], capture_output=True)
    if p.returncode:
        raise ExpError(f"git archive failed: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout


RESERVED_ENV = {"JOB_ID", "BUCKET", "DEADLINE_EPOCH", "GRACE_SECS", "SRC_KIND", "REPO", "REF", "CMD_B64", "SETUP_PY",
                "PY_VERSION", "NPROCS", "DEFAULT_REQS", "JOB_ENV_B64", "OUT_DIR", "PATH", "HOME", "ROOT", "LOG",
                "WORK", "S3", "PREFIX", "SHUTDOWN", "IMDS", "SHIPPER", "START", "LD_PRELOAD", "LD_LIBRARY_PATH",
                "BASH_ENV", "ENV", "VIRTUAL_ENV", "PYTHONPATH"}


def check_env(pairs, allow_secret):
    env = {}
    for kv in pairs or []:
        k, sep, v = kv.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            raise ExpError(f"--env wants NAME=value, got {kv.split('=')[0]!r}")
        if k in RESERVED_ENV or k.startswith(("EXP_", "UV_")):
            raise ExpError(f"refusing --env {k}: reserved for the job runner")
        if k.upper().startswith("AWS_"):
            raise ExpError(f"refusing --env {k}: instances get S3 access from their IAM role, never from keys")
        if SECRETISH_NAME.search(k) and not allow_secret:
            raise ExpError(f"refusing --env {k}: user-data is readable by anyone with ec2:DescribeInstanceAttribute. "
                           "Pass --allow-secret-env only for low-value tokens")
        env[k] = v
    return env


def render_userdata(job_id, bucket, deadline_epoch, cmd, src_kind, repo="", ref="", setup_py=False,
                    py_version="3.13", nprocs="", env=None, grace_secs=600):
    reqs = (HERE / "requirements-ml.txt").read_text()
    vals = {
        "JOB_ID": job_id, "BUCKET": bucket, "DEADLINE_EPOCH": str(int(deadline_epoch)),
        "GRACE_SECS": str(int(grace_secs)), "SRC_KIND": src_kind, "REPO": repo, "REF": ref,
        "CMD_B64": base64.b64encode(cmd.encode()).decode(), "SETUP_PY": "1" if setup_py else "0",
        "PY_VERSION": py_version, "NPROCS": str(nprocs or ""), "DEFAULT_REQS": reqs,
        "JOB_ENV_B64": base64.b64encode("".join(f"export {k}={shlex.quote(v)}\n" for k, v in (env or {}).items())
                                        .encode()).decode(),
    }
    head = ["#!/bin/bash", "# aws-exp job bootstrap (generated)"]
    head += [f"{k}={shlex.quote(v)}" for k, v in vals.items()]
    ud = "\n".join(head) + "\n" + (HERE / "bootstrap.sh").read_text()
    plain = cmd + "\n" + "\n".join(f"{k}={v}" for k, v in (env or {}).items())
    assert_no_secrets(ud + "\n" + plain, "user-data")  # cmd and env are base64 inside ud, so check them decoded
    return ud


def has_userinfo(url):
    """True for https://user[:pw]@host/... or https://TOKEN@host/...; scp-style git@host:org/repo is allowed."""
    from urllib.parse import urlsplit
    if "://" not in url:
        return False
    parts = urlsplit(url)
    return bool(parts.username or parts.password or "@" in parts.netloc)


def new_job_id(name=None):
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "exp").lower()).strip("-")[:24] or "exp"
    return f"{slug}-{time.strftime('%m%d-%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:4]}"


def iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- commands

def cmd_launch(ctx, a):
    cfg = ctx.cfg
    hours = float(a.max_hours or cfg.get("default_max_hours", 4))
    if not 0 < hours <= float(cfg.get("hard_max_hours", 24)):
        raise ExpError(f"--max-hours must be in (0, {cfg.get('hard_max_hours', 24)}]")
    env = check_env(a.env, a.allow_secret_env)
    if not (a.job_dir or a.repo):
        raise ExpError("give --job-dir DIR or --repo URL|PATH")
    cmd = a.cmd or ("bash run_job.sh" if a.job_dir else None)
    if not cmd:
        raise ExpError("--cmd is required with --repo")
    if a.job_dir and not Path(a.job_dir, "run_job.sh").is_file() and not a.cmd:
        raise ExpError("run_job.sh missing in --job-dir (or pass --cmd)")

    job_id = new_job_id(a.name or (Path(a.job_dir).resolve().name if a.job_dir else Path(a.repo.rstrip("/")).stem))
    cands = plan_candidates(ctx, a.type, a.region)
    cap = float(cfg.get("max_job_usd", 15))
    if not a.allow_cost:
        allowed = [c for c in cands if c[2] is not None and c[2] * hours <= cap]
        if not allowed:
            priced = [c for c in cands if c[2] is not None]
            if not priced:
                raise ExpError("no Spot price data, so the per-job cost guard cannot be checked; retry, or pass "
                               "--allow-cost (Joshua's OK) to launch unpriced")
            p = min(c[2] for c in priced)
            raise ExpError(f"worst case ${p * hours:.2f} ({p:.3f}/h x {hours:g} h) exceeds max_job_usd={cap:g}; "
                           "lower --max-hours or pass --allow-cost")
        cands = allowed
    if a.dry_run:
        out(json.dumps({"job_id": job_id, "candidates": cands, "max_hours": hours, "cmd": cmd}, indent=1))
        return 0

    if killswitch_marker(ctx):
        raise ExpError("budget kill switch is tripped; see `aws-exp killswitch status` (Joshua resets it)")
    running = find_instances(ctx, regions=ctx.regions + [c[0] for c in cands if c[0] not in ctx.regions])
    if len(running) >= int(cfg.get("max_running", 4)):
        raise ExpError(f"{len(running)} printpilot-exp instances already running (max_running={cfg.get('max_running')})")

    deadline = time.time() + hours * 3600
    if a.job_dir:
        src_kind, payload, repo = "s3", pack_dir(a.job_dir), ""
    elif Path(a.repo).expanduser().is_dir():
        src_kind, payload, repo = "s3", pack_git(str(Path(a.repo).expanduser()), a.ref), ""
    else:
        src_kind, payload, repo = "git", None, a.repo
    if repo and has_userinfo(repo):
        raise ExpError("refusing a --repo URL with embedded credentials; push a public repo or pass a local path")
    ud = render_userdata(job_id, ctx.bucket, deadline, cmd, src_kind, repo=repo, ref=a.ref or "",
                         setup_py=a.python, nprocs=a.nprocs or "", env=env)
    if len(ud.encode()) > USERDATA_LIMIT:
        raise ExpError(f"user-data is {len(ud.encode())} bytes (limit 16 KB); put the command in a script")

    with tempfile.TemporaryDirectory() as td:
        if payload is not None:
            if len(payload) > 2 * 1024 ** 3:
                raise ExpError("job source is over 2 GB; keep data in S3 and fetch it from the job")
            Path(td, "in.tar.gz").write_bytes(payload)
            ctx.aws("s3", "cp", Path(td, "in.tar.gz"), ctx.s3(f"jobs/{job_id}/in.tar.gz"), "--only-show-errors",
                    region=ctx.home)
            out(f"uploaded source ({len(payload) / 1e6:.1f} MB)")
        Path(td, "ud.sh").write_text(ud)
        inst, region, itype, iprice = None, None, None, None
        last_err = None
        for region, itype, iprice in cands:
            ami, root = resolve_ami(ctx, region, is_gpu(a.type) or is_gpu(itype), a.ami)
            tags = [{"Key": ctx.tag, "Value": "true"}, {"Key": "Name", "Value": f"{ctx.p}:{job_id}"},
                    {"Key": "exp-job-id", "Value": job_id}, {"Key": "exp-deadline", "Value": iso(deadline)},
                    {"Key": "exp-max-hours", "Value": f"{hours:g}"},
                    {"Key": "exp-owner", "Value": os.environ.get("AWS_EXP_OWNER") or os.environ.get("USER", "?")}]
            spot = {"SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate"}
            if a.max_price:
                spot["MaxPrice"] = str(a.max_price)
            try:
                res = ctx.aws(
                    "ec2", "run-instances", "--image-id", ami, "--instance-type", itype, "--count", "1",
                    "--iam-instance-profile", f"Name={ctx.role('instance')}",
                    "--instance-market-options", json.dumps({"MarketType": "spot", "SpotOptions": spot}),
                    "--instance-initiated-shutdown-behavior", "terminate",
                    "--metadata-options", "HttpTokens=required,HttpEndpoint=enabled",
                    "--block-device-mappings", json.dumps([{"DeviceName": root, "Ebs": {
                        "VolumeSize": int(a.disk or cfg.get("default_disk_gb", 40)), "VolumeType": "gp3",
                        "DeleteOnTermination": True}}]),
                    "--tag-specifications", json.dumps([{"ResourceType": rt, "Tags": tags}
                                                        for rt in ("instance", "volume", "spot-instances-request")]),
                    "--user-data", f"file://{Path(td, 'ud.sh')}", region=region)
                inst = res["Instances"][0]["InstanceId"]
                break
            except AwsError as e:
                last_err = e
                if e.code not in CAPACITY_ERRORS:
                    raise
                warn(f"{itype} in {region}: {e.code}; trying next candidate")
        if not inst:
            raise ExpError(f"no Spot capacity for {a.type}: {last_err}")
    try:
        schedule_terminate(ctx, job_id, region, inst, deadline)
        if killswitch_marker(ctx):
            raise ExpError("kill switch tripped during launch")
    except Exception as e:  # without the deadline schedule a hung instance could run forever: fail closed
        ctx.aws.ok("ec2", "terminate-instances", "--instance-ids", inst, region=region, ignore={"InvalidInstanceID.NotFound"})
        raise ExpError(f"launch protection failed, instance {inst} terminated: {e}")

    meta = {"job_id": job_id, "region": region, "instance_id": inst, "instance_type": itype,
            "spot_price_usd_h": iprice, "launched": iso(time.time()), "deadline": iso(deadline),
            "max_hours": hours, "cmd": cmd, "repo": a.repo or "", "ref": a.ref or "",
            "job_dir": str(Path(a.job_dir).resolve()) if a.job_dir else "",
            "owner": os.environ.get("AWS_EXP_OWNER") or os.environ.get("USER", "?")}
    try:
        s3_put_text(ctx, f"jobs/{job_id}/job.json", json.dumps(meta, indent=1))
    except AwsError as e:
        warn(f"could not write job.json ({e.code}); the job runs and stops at its deadline, but logs/fetch need it")
    out(f"launched {job_id}: {itype} spot in {region} ({inst}), "
        f"${iprice or 0:.3f}/h, hard stop {iso(deadline)}")
    out(f"  logs:    aws-exp logs {job_id} -f\n  results: aws-exp fetch {job_id}\n  stop:    aws-exp kill {job_id}")
    if a.wait:
        dest = a.out or (str(Path(a.job_dir, "_aws_out")) if a.job_dir else f"./{job_id}")
        return wait_job(ctx, job_id, dest, deadline)
    return 0


def schedule_terminate(ctx, job_id, region, inst, deadline):
    """Layer 3 of the hard limit: EventBridge Scheduler terminates the instance at the deadline (+5 min)."""
    at = dt.datetime.fromtimestamp(deadline + 300, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    ctx.aws("scheduler", "create-schedule", "--name", f"{ctx.p}-{job_id}"[:64],
            "--schedule-expression", f"at({at})", "--schedule-expression-timezone", "UTC",
            "--flexible-time-window", "Mode=OFF", "--action-after-completion", "DELETE",
            "--target", json.dumps({"Arn": "arn:aws:scheduler:::aws-sdk:ec2:terminateInstances",
                                    "RoleArn": ctx.role_arn("scheduler"),
                                    "Input": json.dumps({"InstanceIds": [inst]})}), region=region)


def job_meta(ctx, job_id):
    meta = s3_get_json(ctx, f"jobs/{job_id}/job.json")
    if not meta:
        raise ExpError(f"unknown job {job_id} (no jobs/{job_id}/job.json in {ctx.bucket})")
    return meta


def wait_job(ctx, job_id, dest, deadline, poll=20):
    offset, lost_polls = 0, 0
    while True:
        offset = print_log_from(ctx, job_id, offset)
        st = s3_get_json(ctx, f"jobs/{job_id}/status.json") or {}
        if st.get("state") in FINAL_STATES:
            break
        meta = s3_get_json(ctx, f"jobs/{job_id}/job.json") or {}
        if not find_instances(ctx, job_id=job_id, states="pending,running",
                              regions=[meta.get("region") or ctx.home]):
            lost_polls += 1
            if lost_polls >= 3:
                out(f"instance for {job_id} is gone without a final status (spot reclaim or crash)")
                return 2
        if time.time() > deadline + 1200:
            out(f"{job_id}: no final status 20 min after the deadline")
            return 2
        time.sleep(poll)
    print_log_from(ctx, job_id, offset)
    fetch(ctx, job_id, dest)
    out(f"AWS JOB {st['state'].upper()} {json.dumps(st)} -> {dest}")
    return 0 if st.get("state") == "done" and st.get("rc") == 0 else (1 if st.get("state") == "done" else 2)


def print_log_from(ctx, job_id, offset):
    text = s3_get_text(ctx, f"jobs/{job_id}/job.log") or ""
    if len(text) > offset:
        sys.stdout.write(redact(text[offset:]))
        sys.stdout.flush()
    return max(offset, len(text))


def fetch(ctx, job_id, dest):
    Path(dest).mkdir(parents=True, exist_ok=True)
    ctx.aws("s3", "sync", "--only-show-errors", ctx.s3(f"jobs/{job_id}/results/"), dest, region=ctx.home)
    for name in ("status.json", "job.log"):
        t = s3_get_text(ctx, f"jobs/{job_id}/{name}")
        if t is not None:
            Path(dest, f"_aws_{name}").write_text(t)


def cmd_logs(ctx, a):
    meta = job_meta(ctx, a.job)
    offset = print_log_from(ctx, a.job, 0)
    while a.follow:
        st = s3_get_json(ctx, f"jobs/{a.job}/status.json") or {}
        if st.get("state") in FINAL_STATES:
            print_log_from(ctx, a.job, offset)
            out(f"[aws-exp] {a.job} {st['state']} rc={st.get('rc')}")
            break
        if not find_instances(ctx, job_id=a.job, regions=[meta["region"]]):
            out(f"[aws-exp] instance gone; last status {st.get('state', 'unknown')}")
            break
        time.sleep(15)
        offset = print_log_from(ctx, a.job, offset)
    return 0


def cmd_fetch(ctx, a):
    job_meta(ctx, a.job)
    dest = a.out or f"./{a.job}"
    fetch(ctx, a.job, dest)
    out(f"results -> {dest}")
    return 0


def cmd_status(ctx, a):
    meta = job_meta(ctx, a.job)
    st = s3_get_json(ctx, f"jobs/{a.job}/status.json") or {"state": "booting"}
    inst = find_instances(ctx, job_id=a.job, states=ACTIVE_STATES + ",terminated", regions=[meta["region"]])
    out(json.dumps({**meta, "status": st, "instance_state": inst[0]["state"] if inst else "gone"}, indent=1))
    return 0


def cmd_ls(ctx, a):
    rows = find_instances(ctx, states=ACTIVE_STATES)
    now = time.time()
    out(f"{'JOB':40} {'REGION':10} {'TYPE':13} {'STATE':9} {'UP_H':>5}  DEADLINE")
    for r in rows:
        try:
            up = (now - dt.datetime.fromisoformat(r["launched"].replace("Z", "+00:00")).timestamp()) / 3600
        except ValueError:
            up = 0
        out(f"{r['job']:40} {r['region']:10} {r['type']:13} {r['state']:9} {up:5.1f}  {r['deadline']}")
    if not rows:
        out("(no running printpilot-exp instances)")
    if a.all:
        res = ctx.aws("s3api", "list-objects-v2", "--bucket", ctx.bucket, "--prefix", "jobs/",
                      "--delimiter", "/", region=ctx.home) or {}
        jobs = sorted(p["Prefix"].split("/")[1] for p in res.get("CommonPrefixes", []))[-a.limit:]
        out("\nRECENT JOBS (S3)")
        for j in jobs:
            st = s3_get_json(ctx, f"jobs/{j}/status.json") or {}
            out(f"{j:40} {st.get('state', '?'):13} rc={st.get('rc')}")
    return 0


def cmd_cost(ctx, a):
    try:
        b = ctx.aws("budgets", "describe-budget", "--account-id", ctx.account,
                    "--budget-name", f"{ctx.p}-monthly", region=ctx.home)["Budget"]
        spend = b.get("CalculatedSpend", {})
        actual = float(spend.get("ActualSpend", {}).get("Amount", 0))
        fc = float(spend.get("ForecastedSpend", {}).get("Amount", 0))
        out(f"month to date: ${actual:.2f} of ${float(b['BudgetLimit']['Amount']):.2f} "
            f"(forecast ${fc:.2f}; AWS Budgets refreshes a few times a day)")
    except AwsError as e:
        warn(f"budget not readable ({e.code}); run `aws-exp setup`")
    rows = find_instances(ctx)
    total = 0.0
    for r in rows:
        meta = s3_get_json(ctx, f"jobs/{r['job']}/job.json") or {}
        rate = meta.get("spot_price_usd_h") or 0
        try:
            hrs = (time.time() - dt.datetime.fromisoformat(r["launched"].replace("Z", "+00:00")).timestamp()) / 3600
        except ValueError:
            hrs = 0
        total += rate * hrs
        out(f"  running {r['job']}: {r['type']} {hrs:.1f} h x ${rate:.3f}/h = ${rate * hrs:.2f}")
    out(f"running instances so far: ~${total:.2f} (not yet in the budget figure)")
    if a.by_service:
        today = dt.date.today()
        start = today.replace(day=1)
        end = today + dt.timedelta(days=1)
        res = ctx.aws("ce", "get-cost-and-usage", "--time-period", f"Start={start},End={end}",
                      "--granularity", "MONTHLY", "--metrics", "UnblendedCost",
                      "--group-by", "Type=DIMENSION,Key=SERVICE", region="us-east-1")
        for g in (res.get("ResultsByTime") or [{}])[0].get("Groups", []):
            amt = float(g["Metrics"]["UnblendedCost"]["Amount"])
            if amt >= 0.005:
                out(f"  {g['Keys'][0]:45} ${amt:.2f}")
    return 0


def cmd_kill(ctx, a):
    if not a.all and not a.jobs:
        raise ExpError("give job ids or --all")
    rows = find_instances(ctx, states="pending,running,stopping,stopped")
    if not a.all:
        rows = [r for r in rows if r["job"] in a.jobs]
    n = terminate(ctx, rows)
    for r in rows:
        ctx.aws.ok("scheduler", "delete-schedule", "--name", f"{ctx.p}-{r['job']}"[:64],
                   ignore={"ResourceNotFoundException"}, region=r["region"])
    out(f"terminated {n} instance(s): {', '.join(r['job'] for r in rows) or '-'}")
    return 0


def cmd_reap(ctx, a):
    """Terminate printpilot-exp instances past their exp-deadline tag (safe to run from cron)."""
    now = time.time()
    late = []
    for r in find_instances(ctx, states="pending,running,stopping,stopped"):
        try:
            dl = dt.datetime.fromisoformat(r["deadline"].replace("Z", "+00:00")).timestamp()
        except ValueError:
            dl = 0  # untagged deadline = treat as overdue
        if now > dl + a.grace_min * 60:
            late.append(r)
    n = terminate(ctx, late)
    out(f"reaped {n} overdue instance(s)" + (": " + ", ".join(r["job"] for r in late) if late else ""))
    return 0


def cmd_killswitch(ctx, a):
    if a.action == "status":
        m = killswitch_marker(ctx)
        out("kill switch: " + (f"TRIPPED {json.dumps(m)}" if m else "armed (not tripped)"))
    elif a.action == "trip":
        s3_put_text(ctx, "control/KILLSWITCH", json.dumps({"tripped_at": iso(time.time()),
                                                           "reason": a.reason or "manual trip"}))
        n, failed = 0, []
        for region in ctx.regions:
            try:
                n += terminate(ctx, find_instances(ctx, states="pending,running,stopping,stopped", regions=[region]))
            except AwsError as e:
                failed.append(f"{region} ({e.code})")
        out(f"kill switch tripped; terminated {n} instance(s); launches are blocked")
        if failed:
            raise ExpError("could not sweep " + ", ".join(failed) + "; re-run `aws-exp killswitch trip`")
    elif a.action == "reset":
        ctx.aws("s3", "rm", ctx.s3("control/KILLSWITCH"), "--only-show-errors", region=ctx.home)
        out("kill switch reset; launches allowed")
    return 0


# ---------------------------------------------------------------- setup

def _doc(statements):
    return json.dumps({"Version": "2012-10-17", "Statement": statements})


def _trust(service, account):
    return _doc([{"Effect": "Allow", "Principal": {"Service": service}, "Action": "sts:AssumeRole",
                  **({"Condition": {"StringEquals": {"aws:SourceAccount": account}}}
                     if service != "ec2.amazonaws.com" else {})}])


def role_policies(ctx):
    b, acct, tag, p = ctx.bucket, ctx.account, ctx.tag, ctx.p
    term = {"Effect": "Allow", "Action": "ec2:TerminateInstances", "Resource": "arn:aws:ec2:*:*:instance/*",
            "Condition": {"StringEquals": {f"aws:ResourceTag/{tag}": "true"}}}
    return {
        "instance": ("ec2.amazonaws.com", [
            {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"], "Resource": f"arn:aws:s3:::{b}/jobs/*"},
            {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": f"arn:aws:s3:::{b}",
             "Condition": {"StringLike": {"s3:prefix": ["jobs/*"]}}}]),
        "scheduler": ("scheduler.amazonaws.com", [term]),
        "killswitch": ("lambda.amazonaws.com", [
            {"Effect": "Allow", "Action": "ec2:DescribeInstances", "Resource": "*"}, term,
            {"Effect": "Allow", "Action": "s3:PutObject", "Resource": f"arn:aws:s3:::{b}/control/KILLSWITCH"},
            {"Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
             "Resource": f"arn:aws:logs:*:{acct}:log-group:/aws/lambda/{p}-killswitch*"}]),
    }


def ensure_role(ctx, kind, service, statements):
    name = ctx.role(kind)
    trust = _trust(service, ctx.account)
    try:
        ctx.aws("iam", "create-role", "--role-name", name, "--assume-role-policy-document", trust,
                "--tags", f"Key={ctx.tag},Value=true", "--description", f"aws-exp {kind} role")
        out(f"  created role {name}")
    except AwsError as e:
        if e.code != "EntityAlreadyExists":
            raise
        ctx.aws("iam", "update-assume-role-policy", "--role-name", name, "--policy-document", trust)
    ctx.aws("iam", "put-role-policy", "--role-name", name, "--policy-name", f"{name}-policy",
            "--policy-document", _doc(statements))


def retry(fn, codes, tries=12, delay=5):
    for i in range(tries):
        try:
            return fn()
        except AwsError as e:
            if e.code not in codes or i == tries - 1:
                raise
            time.sleep(delay)


def lambda_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(HERE / "killswitch.py", "killswitch.py")
    return buf.getvalue()


def cmd_setup(ctx, a):
    cfg = ctx.cfg
    email = a.email or cfg.get("alert_email")
    if not email:
        raise ExpError("no alert email: set alert_email in config.toml or pass --email")
    limit = float(a.budget or cfg.get("budget_usd", 55))
    home, acct, b, p = ctx.home, ctx.account, ctx.bucket, ctx.p
    out(f"account {acct}, home region {home}, bucket {b}")

    out("[1/5] S3 bucket")
    args = ["s3api", "create-bucket", "--bucket", b]
    if home != "us-east-1":
        args += ["--create-bucket-configuration", f"LocationConstraint={home}"]
    ctx.aws.ok(*args, ignore={"BucketAlreadyOwnedByYou"}, region=home)
    ctx.aws("s3api", "put-public-access-block", "--bucket", b, "--public-access-block-configuration",
            "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true", region=home)
    ctx.aws("s3api", "put-bucket-lifecycle-configuration", "--bucket", b, "--lifecycle-configuration", json.dumps(
        {"Rules": [{"ID": "expire-jobs", "Status": "Enabled", "Filter": {"Prefix": "jobs/"},
                    "Expiration": {"Days": int(cfg.get("results_expire_days", 90))},
                    "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}}]}), region=home)
    ctx.aws("s3api", "put-bucket-tagging", "--bucket", b, "--tagging",
            json.dumps({"TagSet": [{"Key": ctx.tag, "Value": "true"}]}), region=home)

    out("[2/5] IAM roles (instance, scheduler, killswitch)")
    for kind, (service, stmts) in role_policies(ctx).items():
        ensure_role(ctx, kind, service, stmts)
    prof = ctx.role("instance")
    ctx.aws.ok("iam", "create-instance-profile", "--instance-profile-name", prof, ignore={"EntityAlreadyExists"})
    ctx.aws.ok("iam", "add-role-to-instance-profile", "--instance-profile-name", prof, "--role-name", prof,
               ignore={"LimitExceeded", "EntityAlreadyExists"})

    out("[3/5] kill switch (SNS topic -> Lambda)")
    topic = ctx.aws("sns", "create-topic", "--name", f"{p}-budget", "--tags", f"Key={ctx.tag},Value=true",
                    region=home)["TopicArn"]
    ctx.aws("sns", "set-topic-attributes", "--topic-arn", topic, "--attribute-name", "Policy", "--attribute-value",
            _doc([{"Sid": "budgets", "Effect": "Allow", "Principal": {"Service": "budgets.amazonaws.com"},
                   "Action": "SNS:Publish", "Resource": topic,
                   "Condition": {"StringEquals": {"aws:SourceAccount": acct}}}]), region=home)
    fn = f"{p}-killswitch"
    env = json.dumps({"Variables": {"REGIONS": ",".join(ctx.regions), "TAG_KEY": ctx.tag, "BUCKET": b}})
    with tempfile.TemporaryDirectory() as td:
        zp = Path(td, "ks.zip")
        zp.write_bytes(lambda_zip())
        try:
            ctx.aws("lambda", "get-function", "--function-name", fn, region=home)
            ctx.aws("lambda", "update-function-code", "--function-name", fn, "--zip-file", f"fileb://{zp}",
                    region=home)
            retry(lambda: ctx.aws("lambda", "update-function-configuration", "--function-name", fn,
                                  "--environment", env, region=home), {"ResourceConflictException"})
        except AwsError as e:
            if e.code != "ResourceNotFoundException":
                raise
            retry(lambda: ctx.aws("lambda", "create-function", "--function-name", fn, "--runtime", "python3.13",
                                  "--handler", "killswitch.handler", "--role", ctx.role_arn("killswitch"),
                                  "--zip-file", f"fileb://{zp}", "--timeout", "120", "--environment", env,
                                  "--tags", f"{ctx.tag}=true", region=home),
                  {"InvalidParameterValueException"})  # new IAM roles take a few seconds to become assumable
    fn_arn = f"arn:aws:lambda:{home}:{acct}:function:{fn}"
    ctx.aws.ok("lambda", "add-permission", "--function-name", fn, "--statement-id", "budget-sns",
               "--action", "lambda:InvokeFunction", "--principal", "sns.amazonaws.com", "--source-arn", topic,
               ignore={"ResourceConflictException"}, region=home)
    ctx.aws("sns", "subscribe", "--topic-arn", topic, "--protocol", "lambda", "--notification-endpoint", fn_arn,
            region=home)

    out(f"[4/5] budget ${limit:g}/month -> {email} + kill switch")
    name = f"{p}-monthly"
    budget = {"BudgetName": name, "BudgetLimit": {"Amount": f"{limit:g}", "Unit": "USD"},
              "TimeUnit": "MONTHLY", "BudgetType": "COST"}
    mail = {"SubscriptionType": "EMAIL", "Address": email}
    notes = [
        ({"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN", "Threshold": 100,
          "ThresholdType": "PERCENTAGE"}, [mail, {"SubscriptionType": "SNS", "Address": topic}]),
        ({"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN", "Threshold": 80,
          "ThresholdType": "PERCENTAGE"}, [mail]),
        ({"NotificationType": "FORECASTED", "ComparisonOperator": "GREATER_THAN", "Threshold": 100,
          "ThresholdType": "PERCENTAGE"}, [mail]),
    ]
    try:
        ctx.aws("budgets", "create-budget", "--account-id", acct, "--budget", json.dumps(budget),
                region="us-east-1")
    except AwsError as e:
        if e.code != "DuplicateRecordException":
            raise
        ctx.aws("budgets", "update-budget", "--account-id", acct, "--new-budget", json.dumps(budget),
                region="us-east-1")
    existing = ctx.aws("budgets", "describe-notifications-for-budget", "--account-id", acct, "--budget-name", name,
                       region="us-east-1").get("Notifications", [])
    for n, subs in notes:
        for e in existing:  # re-create so a changed --email or topic always takes effect
            if all(float(e.get(k)) == float(n[k]) if k == "Threshold" else e.get(k) == n[k] for k in n):
                ctx.aws("budgets", "delete-notification", "--account-id", acct, "--budget-name", name,
                        "--notification", json.dumps(e), region="us-east-1")
        ctx.aws("budgets", "create-notification", "--account-id", acct, "--budget-name", name,
                "--notification", json.dumps(n), "--subscribers", json.dumps(subs), region="us-east-1")

    out("[5/5] Spot quotas")
    quota_report(ctx)
    out("setup done. Run `aws-exp doctor`, then a smoke test: "
        "aws-exp launch --repo https://github.com/octocat/Hello-World --cmd 'ls > $OUT_DIR/ls.txt' "
        "--type cpu-small --max-hours 0.5 --wait")
    return 0


QUOTAS = {"L-34B43A08": "Standard (C/M/R/T) Spot vCPUs", "L-3819A6DF": "G and VT Spot vCPUs"}


def quota_report(ctx):
    for code, label in QUOTAS.items():
        try:
            v = ctx.aws("service-quotas", "get-service-quota", "--service-code", "ec2", "--quota-code", code,
                        region=ctx.cfg.get("region") if ctx.cfg.get("region") != "cheapest" else ctx.home)
            val = v["Quota"]["Value"]
            out(f"  {label}: {val:g}" + ("  <- request an increase in the Service Quotas console" if val < 8 else ""))
        except AwsError as e:
            out(f"  {label}: unknown ({e.code})")


def cmd_doctor(ctx, a):
    ok = True
    p = ctx.aws.run("--version")
    out(f"aws cli: {(p.stdout or p.stderr).strip() or 'missing'}")
    try:
        out(f"account: {ctx.account} (credentials ok)")
    except ExpError as e:
        out(f"credentials: MISSING - {e}")
        return 1
    checks = [
        ("bucket", lambda: ctx.aws("s3api", "head-bucket", "--bucket", ctx.bucket, region=ctx.home)),
        ("instance profile", lambda: ctx.aws("iam", "get-instance-profile", "--instance-profile-name",
                                             ctx.role("instance"))),
        ("budget", lambda: ctx.aws("budgets", "describe-budget", "--account-id", ctx.account,
                                   "--budget-name", f"{ctx.p}-monthly", region="us-east-1")),
        ("kill switch lambda", lambda: ctx.aws("lambda", "get-function", "--function-name",
                                               f"{ctx.p}-killswitch", region=ctx.home)),
    ]
    for label, fn in checks:
        try:
            fn()
            out(f"{label}: ok")
        except AwsError as e:
            ok = False
            out(f"{label}: MISSING ({e.code}) - run `aws-exp setup`")
    out("kill switch: " + ("TRIPPED" if killswitch_marker(ctx) else "armed"))
    quota_report(ctx)
    return 0 if ok else 1


def operator_policies(cfg):
    """(runtime, setup) IAM policies for the operator access key, generated from config.

    Runtime is what bots use every day: no IAM writes (so no privilege escalation through the roles it may pass),
    Spot only, instance types limited to the configured classes, terminate only printpilot-exp instances, and no
    S3 deletes (so only Joshua's setup credentials can reset the kill switch). Setup is attached only while
    running `aws-exp setup`, then detached.
    """
    p, tag = cfg.get("name_prefix", "printpilot-exp"), cfg.get("tag_key", "printpilot-exp")
    types = sorted({t for v in cfg.get("types", {}).values() for t in v})
    tagged = [f"arn:aws:ec2:*:*:{r}/*" for r in ("instance", "volume", "spot-instances-request")]
    runtime = [
        {"Sid": "Identity", "Effect": "Allow", "Action": "sts:GetCallerIdentity", "Resource": "*"},
        {"Sid": "Read", "Effect": "Allow", "Resource": "*", "Action": [
            "ec2:DescribeInstances", "ec2:DescribeImages", "ec2:DescribeSpotPriceHistory", "ec2:DescribeInstanceTypes",
            "ec2:DescribeSubnets", "ec2:DescribeVpcs", "ec2:DescribeSecurityGroups", "ce:GetCostAndUsage",
            "servicequotas:GetServiceQuota"]},
        {"Sid": "RunSpotAllowedTypes", "Effect": "Allow", "Action": "ec2:RunInstances",
         "Resource": "arn:aws:ec2:*:*:instance/*", "Condition": {
             "StringEquals": {f"aws:RequestTag/{tag}": "true", "ec2:InstanceMarketType": "spot"},
             "StringEqualsIfExists": {"ec2:InstanceType": types}}},
        {"Sid": "RunTaggedVolumesAndRequests", "Effect": "Allow", "Action": "ec2:RunInstances",
         "Resource": tagged[1:], "Condition": {"StringEquals": {f"aws:RequestTag/{tag}": "true"}}},
        {"Sid": "RunSupporting", "Effect": "Allow", "Action": "ec2:RunInstances", "Resource": [
            "arn:aws:ec2:*::image/*", "arn:aws:ec2:*:*:subnet/*", "arn:aws:ec2:*:*:network-interface/*",
            "arn:aws:ec2:*:*:security-group/*"]},
        {"Sid": "TagOnLaunch", "Effect": "Allow", "Action": "ec2:CreateTags", "Resource": tagged,
         "Condition": {"StringEquals": {"ec2:CreateAction": "RunInstances"}}},
        {"Sid": "TerminateTaggedOnly", "Effect": "Allow", "Action": "ec2:TerminateInstances",
         "Resource": "arn:aws:ec2:*:*:instance/*", "Condition": {"StringEquals": {f"aws:ResourceTag/{tag}": "true"}}},
        {"Sid": "SpotServiceLinkedRole", "Effect": "Allow", "Action": "iam:CreateServiceLinkedRole", "Resource": "*",
         "Condition": {"StringEquals": {"iam:AWSServiceName": "spot.amazonaws.com"}}},
        {"Sid": "PassInstanceRole", "Effect": "Allow", "Action": "iam:PassRole",
         "Resource": f"arn:aws:iam::*:role/{p}-instance",
         "Condition": {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}}},
        {"Sid": "PassSchedulerRole", "Effect": "Allow", "Action": "iam:PassRole",
         "Resource": f"arn:aws:iam::*:role/{p}-scheduler",
         "Condition": {"StringEquals": {"iam:PassedToService": "scheduler.amazonaws.com"}}},
        {"Sid": "ReadProfiles", "Effect": "Allow", "Action": ["iam:GetInstanceProfile", "iam:GetRole"],
         "Resource": [f"arn:aws:iam::*:instance-profile/{p}-*", f"arn:aws:iam::*:role/{p}-*"]},
        {"Sid": "BucketRead", "Effect": "Allow", "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
         "Resource": f"arn:aws:s3:::{p}-*"},
        {"Sid": "Objects", "Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"],
         "Resource": f"arn:aws:s3:::{p}-*/*"},
        {"Sid": "DeadlineSchedules", "Effect": "Allow", "Action": [
            "scheduler:CreateSchedule", "scheduler:DeleteSchedule", "scheduler:GetSchedule"],
         "Resource": f"arn:aws:scheduler:*:*:schedule/default/{p}-*"},
        {"Sid": "PublicAmiParams", "Effect": "Allow", "Action": ["ssm:GetParameter", "ssm:GetParameters"],
         "Resource": "arn:aws:ssm:*::parameter/aws/service/*"},
        {"Sid": "BudgetRead", "Effect": "Allow", "Action": "budgets:ViewBudget",
         "Resource": f"arn:aws:budgets::*:budget/{p}-*"},
        {"Sid": "KillSwitchRead", "Effect": "Allow", "Action": "lambda:GetFunction",
         "Resource": f"arn:aws:lambda:*:*:function:{p}-*"},
    ]
    setup = [
        {"Sid": "SetupRoles", "Effect": "Allow", "Action": [
            "iam:CreateRole", "iam:GetRole", "iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy", "iam:TagRole",
            "iam:CreateInstanceProfile", "iam:GetInstanceProfile", "iam:AddRoleToInstanceProfile"],
         "Resource": [f"arn:aws:iam::*:role/{p}-*", f"arn:aws:iam::*:instance-profile/{p}-*"]},
        {"Sid": "PassKillSwitchRole", "Effect": "Allow", "Action": "iam:PassRole",
         "Resource": f"arn:aws:iam::*:role/{p}-killswitch",
         "Condition": {"StringEquals": {"iam:PassedToService": "lambda.amazonaws.com"}}},
        {"Sid": "SetupBucket", "Effect": "Allow", "Action": [
            "s3:CreateBucket", "s3:PutBucketPublicAccessBlock", "s3:PutLifecycleConfiguration", "s3:PutBucketTagging",
            "s3:DeleteObject"], "Resource": [f"arn:aws:s3:::{p}-*", f"arn:aws:s3:::{p}-*/control/*"]},
        {"Sid": "SetupBudget", "Effect": "Allow", "Action": ["budgets:ViewBudget", "budgets:ModifyBudget"],
         "Resource": f"arn:aws:budgets::*:budget/{p}-*"},
        {"Sid": "SetupTopic", "Effect": "Allow", "Action": [
            "sns:CreateTopic", "sns:SetTopicAttributes", "sns:GetTopicAttributes", "sns:Subscribe", "sns:TagResource"],
         "Resource": f"arn:aws:sns:*:*:{p}-*"},
        {"Sid": "SetupLambda", "Effect": "Allow", "Action": [
            "lambda:CreateFunction", "lambda:GetFunction", "lambda:UpdateFunctionCode",
            "lambda:UpdateFunctionConfiguration", "lambda:AddPermission", "lambda:TagResource"],
         "Resource": f"arn:aws:lambda:*:*:function:{p}-*"},
        {"Sid": "QuotaRequests", "Effect": "Allow", "Action": "servicequotas:RequestServiceQuotaIncrease",
         "Resource": "*"},
    ]
    doc = lambda st: {"Version": "2012-10-17", "Statement": st}  # noqa: E731
    return doc(runtime), doc(setup)


def cmd_policy(ctx, a):
    runtime, setup = operator_policies(ctx.cfg)
    out(json.dumps(setup if a.setup else runtime, indent=2))
    return 0


# ---------------------------------------------------------------- argparse

def build_parser():
    ap = argparse.ArgumentParser(prog="aws-exp", description="Run experiments on EC2 Spot (printpilot-exp).")
    sub = ap.add_subparsers(dest="command", required=True)

    s = sub.add_parser("launch", help="start a job on a Spot instance")
    s.add_argument("--job-dir", help="self-contained dir with run_job.sh (Railway runner contract)")
    s.add_argument("--repo", help="git URL to clone, or a local git repo path (committed files are uploaded)")
    s.add_argument("--ref", help="branch, tag or commit")
    s.add_argument("--cmd", help="shell command run in the checkout (default with --job-dir: bash run_job.sh)")
    s.add_argument("--type", default="cpu", help="instance class from config (cpu-small, cpu, cpu-big, gpu, "
                                                  "gpu-big) or an EC2 type")
    s.add_argument("--region", help="region or 'cheapest' (default from config)")
    s.add_argument("--max-hours", type=float, help="hard limit; the instance terminates at this point")
    s.add_argument("--disk", type=int, help="root volume GB")
    s.add_argument("--nprocs", help="NPROCS for the job (default: all vCPUs)")
    s.add_argument("--python", action="store_true", help="provision Python 3.13 via uv with requirements.txt "
                                                         "or the Railway-image pins")
    s.add_argument("--env", action="append", metavar="NAME=VALUE", help="extra env for the job (no secrets)")
    s.add_argument("--allow-secret-env", action="store_true")
    s.add_argument("--max-price", type=float, help="Spot max price USD/h (default: on-demand price)")
    s.add_argument("--ami", help="override the AMI id")
    s.add_argument("--name", help="job name prefix")
    s.add_argument("--allow-cost", action="store_true", help="allow a job above max_job_usd")
    s.add_argument("--wait", action="store_true", help="stream the log, wait, then fetch results")
    s.add_argument("--out", help="with --wait: results dir (default JOB_DIR/_aws_out or ./JOB_ID)")
    s.add_argument("--dry-run", action="store_true", help="price the job and print the plan only")
    s.set_defaults(fn=cmd_launch)

    s = sub.add_parser("logs", help="print a job's log (-f to follow)")
    s.add_argument("job")
    s.add_argument("-f", "--follow", action="store_true")
    s.set_defaults(fn=cmd_logs)

    s = sub.add_parser("fetch", help="download a job's results")
    s.add_argument("job")
    s.add_argument("--out")
    s.set_defaults(fn=cmd_fetch)

    s = sub.add_parser("status", help="job metadata, status and instance state")
    s.add_argument("job")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("ls", help="list running jobs (--all adds recent finished jobs)")
    s.add_argument("--all", action="store_true")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(fn=cmd_ls)

    s = sub.add_parser("cost", help="month-to-date spend vs budget, plus running instances")
    s.add_argument("--by-service", action="store_true", help="Cost Explorer breakdown ($0.01 per call)")
    s.set_defaults(fn=cmd_cost)

    s = sub.add_parser("kill", help="terminate jobs")
    s.add_argument("jobs", nargs="*")
    s.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_kill)

    s = sub.add_parser("reap", help="terminate instances past their deadline (cron-safe)")
    s.add_argument("--grace-min", type=int, default=15)
    s.set_defaults(fn=cmd_reap)

    s = sub.add_parser("killswitch", help="budget kill switch: status | trip | reset")
    s.add_argument("action", choices=["status", "trip", "reset"])
    s.add_argument("--reason")
    s.set_defaults(fn=cmd_killswitch)

    s = sub.add_parser("setup", help="one-time: bucket, IAM roles, budget alarm, kill switch")
    s.add_argument("--email")
    s.add_argument("--budget", type=float)
    s.set_defaults(fn=cmd_setup)

    sub.add_parser("doctor", help="check credentials, setup and Spot quotas").set_defaults(fn=cmd_doctor)
    s = sub.add_parser("policy", help="print the IAM policy for the operator access key (--setup: one-time extra)")
    s.add_argument("--setup", action="store_true")
    s.set_defaults(fn=cmd_policy)
    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        return a.fn(Ctx(), a) or 0
    except ExpError as e:
        warn(str(e))
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())

"""aws-exp: run experiments on EC2 Spot instances, results and logs in S3.

Every call goes through the official AWS CLI v2. Credentials come only from the AWS CLI's own chain
(AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY or ~/.aws); aws-exp never prints, stores, or forwards them.
"""
import argparse
import base64
import contextlib
import datetime as dt
import fcntl
import io
import json
import math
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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from aws_exp import alerts, approvals

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FINAL_STATES = {"done", "timeout", "setup_failed", "interrupted", "upload_failed"}
CAPACITY_ERRORS = {"InsufficientInstanceCapacity", "SpotMaxPriceTooLow", "InsufficientCapacity",
                   "Unsupported", "InsufficientHostCapacity", "InvalidParameterCombination"}
USERDATA_LIMIT = 16 * 1024

# The owner's limits (Dec 3 2026: USD 5 per job, USD 55 a month, kill switch at 85%). A config file can lower
# them, never raise them: AWS_EXP_CONFIG may point anywhere, so a higher value in it is ignored with a warning.
# Above the per-job cap needs an owner approval (approvals.py); the monthly line never moves without a code change.
CEILINGS = {"max_job_usd": 5.0, "budget_usd": 55.0, "killswitch_pct": 85.0, "hard_max_hours": 24.0,
            "max_running": 4, "max_disk_gb": 200}
# Budget lines (Dec 11 2026, owner): a workload with its own money line, separate from the shared monthly budget.
# `aws-exp launch --line NAME` puts a job on a line. Daily cap = USD since midnight America/New_York; total cap =
# USD since the line's start, at which the line PAUSES (marker control/LINE-NAME-PAUSED, only the owner reopens).
# Config [lines.NAME] may lower daily_usd / total_usd, never raise them, and never moves "start".
LINES = {"pipeline-v2": {"daily_usd": 10.0, "total_usd": 50.0, "start": "2026-12-11T00:00:00-05:00"}}
LINE_TZ = "America/New_York"
# Worst-case pricing: every launch sets Spot MaxPrice = min(on-demand, what the cap leaves per hour), so a Spot
# price rise cannot push a job past its cap. EBS gp3 storage and the public IPv4 address are billed on top, and
# an instance may outlive its deadline by the reaper's grace plus one cron period, so jobs are priced for
# max-hours + GRACE_PAD_HOURS. Config values below these are ignored (they would under-count).
EBS_GP3_USD_GB_MONTH = 0.08
IPV4_USD_H = 0.005
GRACE_PAD_HOURS = 0.5
MAX_REAP_GRACE_MIN = 15  # GRACE_PAD_HOURS = this + one 15-min cron period; a larger --grace-min voids it
# recorded_spend counts a job with no final status whose instance is gone to deadline + this (reaper grace + 20 min
# for the instance to stop), and only then treats that end as fixed (cacheable)
UNFINISHED_PAD_SECS = GRACE_PAD_HOURS * 3600 + 1200
LAUNCH_LOCK_TIMEOUT = 120  # seconds a launch waits for another launch on this machine, then fails closed
LAG_WINDOW_SECS = 600  # a job launched here this recently counts as running even if describe-instances lags
# Spot vCPU quota (L-34B43A08, us-east-1): 32 for the whole account, shared by MPG and MS. A launch that would not
# fit waits for a free slot (or steps down with --step-down) instead of failing with MaxSpotInstanceCountExceeded.
DEFAULT_STANDARD_SPOT_VCPUS = 32
DEFAULT_QUOTA_WAIT_MIN = 60
QUOTA_POLL_SECS = 60
QUOTA_NOTE_SECS = 600  # while waiting, repeat the "waiting for a slot" line this often
EX_TEMPFAIL = 75  # exit code: nothing launched because no slot freed up in time; re-run later
# Linux on-demand USD/h, us-east-1 (config [on_demand_usd_h] adds or overrides types). A type not listed gets
# MaxPrice from the cap alone.
ON_DEMAND_USD_H = {
    "t3.micro": 0.0104, "t3a.micro": 0.0094,
    "c7a.xlarge": 0.20532, "c6a.xlarge": 0.153, "c7i.xlarge": 0.1785, "m7a.xlarge": 0.23184,
    "c7a.4xlarge": 0.82128, "c6a.4xlarge": 0.612, "c7i.4xlarge": 0.714, "c6i.4xlarge": 0.68,
    "c7a.8xlarge": 1.64256, "c6a.8xlarge": 1.224, "c7i.8xlarge": 1.428, "c6i.8xlarge": 1.36,
    "g4dn.xlarge": 0.526, "g6.xlarge": 0.8048, "g5.xlarge": 1.006,
    "g6e.xlarge": 1.861, "g5.2xlarge": 1.212, "g6.2xlarge": 0.9776,
}


class ExpError(Exception):
    rc = 2


class QuotaFull(ExpError):
    """AWS refused every candidate with a Spot vCPU quota error: wait for a slot, do not fail the job."""


class SlotWaitExpired(ExpError):
    rc = EX_TEMPFAIL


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

AWS_TIMEOUT_SECS = 60  # per aws CLI call; bulk transfers (source upload, fetch) pass timeout=None
_DEFAULT = object()


class Aws:
    def __init__(self, profile=None):
        self.bin = (os.environ.get("AWS_EXP_AWS_BIN") or shutil.which("aws")
                    or str(Path.home() / ".local/bin/aws"))
        # the config profile applies only when the caller has not chosen credentials already
        self.env = None
        if profile and not os.environ.get("AWS_PROFILE") and not os.environ.get("AWS_ACCESS_KEY_ID"):
            self.env = {**os.environ, "AWS_PROFILE": profile}

    def run(self, *args, region=None, stdin=None, timeout=_DEFAULT):
        """The finished process. A call that runs past the timeout (AWS_TIMEOUT_SECS unless given; None = no limit)
        is killed and raises AwsError code "Timeout", so a hung CLI never hangs aws-exp and callers fail closed."""
        cmd = [self.bin, *map(str, args), "--output", "json", "--no-cli-pager"]
        if region:
            cmd += ["--region", region]
        timeout = AWS_TIMEOUT_SECS if timeout is _DEFAULT else timeout
        try:
            return subprocess.run(cmd, capture_output=True, text=True, input=stdin, env=self.env, timeout=timeout)
        except FileNotFoundError:
            raise ExpError(f"AWS CLI v2 not found ({self.bin}); install it or set AWS_EXP_AWS_BIN")
        except subprocess.TimeoutExpired:
            raise AwsError([str(a) for a in args], "(Timeout) no answer from the AWS CLI" + (f" in {timeout:g} s" if timeout is not None else ""))

    def __call__(self, *args, region=None, stdin=None, timeout=_DEFAULT):
        p = self.run(*args, region=region, stdin=stdin, timeout=timeout)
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

def limit(cfg, key):
    """The configured value of an owner limit, never above its ceiling."""
    ceiling = CEILINGS[key]
    v = cfg.get(key)
    if v is None:
        return ceiling
    if float(v) > ceiling:
        warn(f"config {key}={v} is above the owner's limit {ceiling:g}; using {ceiling:g}")
        return ceiling
    return float(v)


def line_limits(cfg, name):
    """{"daily_usd", "total_usd", "start" (epoch)} of budget line *name*; an unknown line is refused. Config can
    lower the two caps, never raise them (as limit())."""
    if name not in LINES:
        raise ExpError(f"unknown budget line {name!r} (known: {', '.join(sorted(LINES))}); jobs without --line "
                       "use the shared monthly budget")
    base, mine = LINES[name], (cfg.get("lines") or {}).get(name) or {}
    res = {"start": _ts(base["start"])}
    for k in ("daily_usd", "total_usd"):
        v = mine.get(k)
        if v is not None:
            try:
                ok = 0 <= float(v) <= base[k]  # False for nan, inf, negative, above the owner's limit
            except (TypeError, ValueError):
                ok = False
            if not ok:
                warn(f"config lines.{name}.{k}={v!r} is not a number from 0 to the owner's limit {base[k]:g}; "
                     f"using {base[k]:g}")
                v = None
        res[k] = base[k] if v is None else float(v)
    return res


def et_midnight(now=None):
    """Epoch of the last midnight in America/New_York (the budget lines' day boundary)."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(LINE_TZ)
    n = dt.datetime.fromtimestamp(time.time() if now is None else now, tz)
    return dt.datetime(n.year, n.month, n.day, tzinfo=tz).timestamp()


def on_demand(cfg, itype):
    v = (cfg.get("on_demand_usd_h") or {}).get(itype) or ON_DEMAND_USD_H.get(itype)
    return float(v) if v else None


def fixed_usd_h(cfg, disk_gb):
    """EBS gp3 storage plus the public IPv4 address, USD per hour."""
    ebs = max(float(cfg.get("ebs_usd_gb_month", EBS_GP3_USD_GB_MONTH)), EBS_GP3_USD_GB_MONTH)
    ipv4 = max(float(cfg.get("ipv4_usd_h", IPV4_USD_H)), IPV4_USD_H)
    return disk_gb * ebs / 730 + ipv4


def price_plan(cfg, cands, hours, disk_gb, cap, user_max_price=None):
    """([(region, type, spot, max_price, worst_usd)], why): the candidates that fit under *cap* for max-hours +
    GRACE_PAD_HOURS with MaxPrice = min(on-demand, cap/hours - disk - IPv4, --max-price). A candidate whose
    current Spot price is already above that MaxPrice is dropped (AWS would refuse it)."""
    hp = hours + GRACE_PAD_HOURS
    fixed = fixed_usd_h(cfg, disk_gb)
    budget_rate = cap / hp - fixed
    if budget_rate <= 0:
        return [], f"disk ({disk_gb} GB) and public IPv4 alone cost ${fixed * hp:.2f} over {hp:g} h"
    plans, notes = [], []
    for region, itype, spot in cands:
        od = on_demand(cfg, itype)
        caps = [budget_rate] + ([od] if od else []) + ([float(user_max_price)] if user_max_price else [])
        maxp = math.floor(min(caps) * 1e5) / 1e5
        if maxp <= 0 or (spot is not None and spot > maxp):
            notes.append(f"{itype} in {region}: Spot ${spot or 0:.4f}/h is above the max ${maxp:.4f}/h")
            continue
        plans.append((region, itype, spot, maxp, round((maxp + fixed) * hp, 4)))
    return plans, "; ".join(notes) or "no candidate types"


def needed_usd(cfg, cands, hours, disk_gb):
    """The smallest cap (rounded up to $0.50) under which some candidate fits, for the approval request."""
    hp = hours + GRACE_PAD_HOURS
    fixed = fixed_usd_h(cfg, disk_gb)
    rates = [on_demand(cfg, t) or spot or float(cfg.get("unpriced_usd_h", 1.0)) for _, t, spot in cands]
    return math.ceil((min(rates) + fixed) * hp * 2) / 2 if rates else None


def job_owner():
    """(owner label, owner bot name or ''): the bot whose turn launched the job, when known."""
    bot = os.environ.get("AWS_EXP_OWNER") or os.environ.get("BOT_OFFICE_BOT_NAME") or ""
    return bot or os.environ.get("USER", "?"), bot


def load_config():
    path = os.environ.get("AWS_EXP_CONFIG")
    if not path:  # the machine-local config (outside the repo) wins over the repository template
        local = Path.home() / ".config/aws-exp/config.toml"
        path = local if local.is_file() else ROOT / "config.toml"
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    cfg.setdefault("types", {})
    cfg.setdefault("ami", {})
    return cfg


class Ctx:
    def __init__(self, cfg=None, aws=None):
        self.cfg = cfg or load_config()
        self.aws = aws or Aws(self.cfg.get("profile"))
        self._account = None

    @property
    def p(self):
        return self.cfg.get("name_prefix", "printpilot-exp")

    @property
    def tag(self):
        return self.cfg.get("tag_key", "project")

    @property
    def tag_value(self):
        return self.cfg.get("tag_value", "printpilot-exp")

    @property
    def tags(self):
        """The required ownership tag as an EC2 tag list."""
        return [{"Key": self.tag, "Value": self.tag_value}]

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
    def spend_regions(self):
        """Every region a launch can use: ctx.regions plus all candidate_regions and the home region (plan_candidates
        picks from these; launch scans ctx.regions + plan regions). budget_check scans all of them, because
        recorded_spend treats a job as finished (and may cache it for good) when its instance is not seen."""
        return list(dict.fromkeys(self.regions + list(self.cfg.get("candidate_regions", [])) + [self.home]))

    @property
    def account(self):
        if not self._account:
            if not str(self.cfg.get("account_id") or ""):
                raise ExpError("config has no account_id: point AWS_EXP_CONFIG at the machine's aws-exp config "
                               "(e.g. ~/.config/aws-exp/config.toml) with account_id and bucket set")
            try:
                self._account = self.aws("sts", "get-caller-identity", region=self.home)["Account"]
            except AwsError as e:
                raise ExpError(f"no usable AWS credentials ({e.code or 'error'}); configure AWS profile "
                               f"{self.cfg.get('profile') or '(none)'} in ~/.aws, then run `aws-exp doctor`")
            want = str(self.cfg.get("account_id") or "")
            if want and self._account != want:
                got, self._account = self._account, None
                raise ExpError(f"credentials are for account {got}, but config.toml expects {want}; refusing")
        return self._account

    @property
    def bucket(self):
        return self.cfg.get("bucket") or f"{self.p}-{self.account}"

    @property
    def instance_profile(self):
        return self.cfg.get("instance_profile") or f"{self.p}-instance"

    def s3(self, key=""):
        return f"s3://{self.bucket}/{key}"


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


def s3_get_json_or_absent(ctx, key):
    """Parsed JSON at *key*; None when S3 says there is no such object, or it is not JSON. Any other read failure
    (throttling, 5xx, expired credentials, timeout) raises: spend counting must fail closed, never skip a job."""
    p = ctx.aws.run("s3", "cp", ctx.s3(key), "-", region=ctx.home)
    if p.returncode:
        if re.search(r"\(404\)|Not Found|NoSuchKey", p.stderr or ""):
            return None
        raise ExpError(f"cannot read {key}: {redact((p.stderr or '').strip())}")
    try:
        return json.loads(p.stdout) if p.stdout.strip() else None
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
    filters = [f"Name=tag:{ctx.tag},Values={ctx.tag_value}", f"Name=instance-state-name,Values={states}"]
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
    if rows:
        ctx.account  # never act on an account other than config.account_id
    by_region = {}
    for r in rows:
        by_region.setdefault(r["region"], []).append(r["id"])
    for region, ids in by_region.items():
        ctx.aws("ec2", "terminate-instances", "--instance-ids", *ids, region=region)
    return sum(len(v) for v in by_region.values())


def is_gpu(type_or_class):
    return type_or_class.startswith("gpu") or bool(re.match(r"^(g|gr|p|vt|dl)\d", type_or_class))


def check_gpu_quota(ctx, type_arg):
    """Fail fast when a GPU launch cannot start: the account's GPU Spot vCPU quota (config gpu_spot_vcpus)
    is 0. The runner key cannot read Service Quotas, so the value comes from config.toml."""
    types = [type_arg] + list(ctx.cfg["types"].get(type_arg) or [])
    quota = ctx.cfg.get("gpu_spot_vcpus")
    # fail safe: a config without gpu_spot_vcpus counts as 0 (only a positive value opens GPU launches)
    if any(is_gpu(t) for t in types) and (quota is None or float(quota) <= 0):
        raise ExpError(f"--type {type_arg} needs a GPU, but the account's GPU Spot vCPU quota is 0 or not set "
                       "(\"All G and VT Spot Instance Requests\", L-3819A6DF, us-east-1), so AWS would refuse it. "
                       "Nothing was launched. Use a cpu class. Only the owner can ask AWS for a GPU Spot quota; "
                       "once he has one, set gpu_spot_vcpus in config.toml.")


# ---------------------------------------------------------------- Spot vCPU quota (shared by every team's jobs)

SIZE_VCPUS = {"nano": 2, "micro": 2, "small": 2, "medium": 2, "large": 2, "xlarge": 4}


def type_vcpus(cfg, itype):
    """vCPUs of an EC2 type from config [vcpus] or its size name (Nxlarge = 4N), else None. Sizes that have 1 vCPU
    on some families (m7a.medium) count 2: over-counting only makes a launch wait, never fail at AWS."""
    v = (cfg.get("vcpus") or {}).get(itype)
    if v:
        return int(v)
    m = re.fullmatch(r"[a-z][a-z0-9-]*\.(\d*)(nano|micro|small|medium|large|xlarge)", itype or "")
    if not m or (m.group(1) and m.group(2) != "xlarge"):
        return None
    return SIZE_VCPUS[m.group(2)] * (int(m.group(1)) if m.group(1) else 1)


def quota_vcpus(cfg, gpu):
    """The account's Spot vCPU quota for standard or G/VT types (config; the key cannot read Service Quotas).
    None for gpu when unset (no check). Never raised from here: only the owner can ask AWS for more."""
    if gpu:
        q = cfg.get("gpu_spot_vcpus")
        return None if q is None else int(q)
    return int(cfg.get("standard_spot_vcpus", DEFAULT_STANDARD_SPOT_VCPUS))


def used_vcpus(cfg, rows, region, gpu):
    """vCPUs that active jobs hold against *region*'s standard (or GPU) Spot quota. A row with no region (a launch
    recorded here that describe-instances does not show yet) counts in every region; a type of unknown size
    counts as the whole quota, so the launch waits rather than hitting MaxSpotInstanceCountExceeded."""
    total = 0
    for r in rows:
        itype = r.get("type") or ""
        if r.get("region") not in ("", None, region) or is_gpu(itype) != gpu:
            continue
        v = type_vcpus(cfg, itype)
        total += v if v is not None else (quota_vcpus(cfg, gpu) or 0)
    return total


def quota_fit(cfg, plans, rows):
    """(plans that fit the Spot vCPU quota now, plans that could fit once others finish, note)."""
    fit, later, notes = [], [], []
    for p in plans:
        region, itype = p[0], p[1]
        gpu = is_gpu(itype)
        quota, need = quota_vcpus(cfg, gpu), type_vcpus(cfg, itype)
        if quota is None:
            fit.append(p)
            continue
        if need is None or need > quota:
            notes.append(f"{itype} needs {need or '?'} vCPUs, above the {quota} vCPU Spot quota")
            continue
        used = used_vcpus(cfg, rows, region, gpu)
        later.append(p)
        if used + need <= quota:
            fit.append(p)
        else:
            notes.append(f"{itype} in {region}: {used} + {need} vCPUs > the {quota} vCPU "
                         f"{'GPU' if gpu else 'standard'} Spot quota")
    return fit, later, "; ".join(dict.fromkeys(notes))


def step_down_classes(cfg, type_arg):
    """Smaller cpu classes than *type_arg*, biggest first: non-GPU, non-burstable classes from [types] whose
    largest member has fewer vCPUs than *type_arg*'s largest."""
    def size(types):
        return max((type_vcpus(cfg, t) or 0) for t in types) if types else 0
    classes = cfg.get("types") or {}
    top = size(classes.get(type_arg) or [type_arg])
    out_ = []
    for name, types in classes.items():
        if name == type_arg or not types or any(is_gpu(t) for t in types):
            continue
        if all(re.match(r"^t\d", t) for t in types):
            continue  # burstable smoke-test types (tiny) are no place for a real job
        if 0 < size(types) < top:
            out_.append((size(types), name))
    return [n for _, n in sorted(out_, reverse=True)]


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
        spec = ctx.cfg["ami"]["gpu" if gpu else "cpu"]
        if spec.startswith("/aws/service/"):
            ami = ctx.aws("ssm", "get-parameter", "--name", spec, region=region)["Parameter"]["Value"]
        else:  # newest Amazon-owned image by name (the runner key has no ssm:GetParameter)
            imgs = ctx.aws("ec2", "describe-images", "--owners", "amazon", "--filters", f"Name=name,Values={spec}",
                           "Name=state,Values=available", "Name=architecture,Values=x86_64",
                           region=region).get("Images", [])
            if not imgs:
                raise ExpError(f"no Amazon AMI named {spec!r} in {region}; fix [ami] in config.toml or pass --ami")
            ami = max(imgs, key=lambda i: i.get("CreationDate", ""))["ImageId"]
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


RESERVED_ENV = {"JOB_ID", "BUCKET", "DEADLINE_EPOCH", "GRACE_SECS", "SRC_KIND", "SRC_URL", "REPO", "REF", "CMD_B64", "SETUP_PY",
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


MAX_PRESIGN_SECS = 7 * 24 * 3600  # SigV4 presigned URLs cannot live longer


def presign_payload(ctx, key, hours):
    """Short-lived GET URL for the job source. The instance role may only write objects (no s3:GetObject), so
    the runner signs the download with its own key; the URL expires after the job's max-hours (7 days at most).
    The URL carries the runner's access key ID (an identifier, not a secret) but never the secret key."""
    expires = max(1, min(int(hours * 3600), MAX_PRESIGN_SECS))
    url = ctx.aws("s3", "presign", ctx.s3(key), "--expires-in", str(expires), region=ctx.home)
    url = url.strip() if isinstance(url, str) else ""
    if not re.match(r"https?://", url):
        raise ExpError("aws s3 presign returned no URL for the job source")
    check_presigned(url)
    return url, expires


def check_presigned(url):
    """A presigned URL may name the access key ID; it must not carry a secret key or session token."""
    if re.search(r"X-Amz-Security-Token=", url, re.I):
        raise ExpError("refusing: temporary credentials would put a session token in user-data via the presigned "
                       "URL; run aws-exp with the printpilot-exp profile (long-term runner key)")
    if any(v in url for v in secret_values() - set(KEY_ID_RE.findall(url))):
        raise ExpError("refusing: the presigned URL contains AWS credentials")


def render_userdata(job_id, bucket, deadline_epoch, cmd, src_kind, repo="", ref="", setup_py=False,
                    py_version="3.13", nprocs="", env=None, grace_secs=600, src_url=""):
    reqs = (HERE / "requirements-ml.txt").read_text()
    vals = {
        "JOB_ID": job_id, "BUCKET": bucket, "DEADLINE_EPOCH": str(int(deadline_epoch)),
        "GRACE_SECS": str(int(grace_secs)), "SRC_KIND": src_kind, "SRC_URL": src_url, "REPO": repo, "REF": ref,
        "CMD_B64": base64.b64encode(cmd.encode()).decode(), "SETUP_PY": "1" if setup_py else "0",
        "PY_VERSION": py_version, "NPROCS": str(nprocs or ""), "DEFAULT_REQS": reqs,
        "JOB_ENV_B64": base64.b64encode("".join(f"export {k}={shlex.quote(v)}\n" for k, v in (env or {}).items())
                                        .encode()).decode(),
    }
    head = ["#!/bin/bash", "# aws-exp job bootstrap (generated)"]
    head += [f"{k}={shlex.quote(v)}" for k, v in vals.items()]
    ud = "\n".join(head) + "\n" + (HERE / "bootstrap.sh").read_text()
    plain = cmd + "\n" + "\n".join(f"{k}={v}" for k, v in (env or {}).items())
    # cmd and env are base64 inside ud, so check them decoded; the presigned URL is checked on its own
    if src_url:
        check_presigned(src_url)
    assert_no_secrets((ud.replace(shlex.quote(src_url), "''") if src_url else ud) + "\n" + plain, "user-data")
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
    if not 0 < hours <= limit(cfg, "hard_max_hours"):
        raise ExpError(f"--max-hours must be in (0, {limit(cfg, 'hard_max_hours'):g}]")
    disk = int(a.disk or cfg.get("default_disk_gb", 40))
    if not 8 <= disk <= int(limit(cfg, "max_disk_gb")):
        raise ExpError(f"--disk must be 8..{int(limit(cfg, 'max_disk_gb'))} GB (EBS is billed per GB and counted in "
                       "the job's worst case)")
    env = check_env(a.env, a.allow_secret_env)
    if a.job_dir and a.repo:
        raise ExpError("give --job-dir DIR or --repo URL|PATH, not both")
    cmd = a.cmd or ("bash run_job.sh" if a.job_dir else None)
    if not cmd:
        raise ExpError("give --job-dir DIR, or --cmd (optionally with --repo URL|PATH)")
    if a.job_dir and not Path(a.job_dir, "run_job.sh").is_file() and not a.cmd:
        raise ExpError("run_job.sh missing in --job-dir (or pass --cmd)")
    if a.repo and "://" in a.repo and has_userinfo(a.repo):
        raise ExpError("refusing a --repo URL with embedded credentials; push a public repo or pass a local path")

    line = a.line
    if line:
        line_limits(cfg, line)  # unknown line: refused before anything is priced or uploaded
    check_gpu_quota(ctx, a.type)
    cap, approval = limit(cfg, "max_job_usd"), None
    if a.approval:
        try:
            approval = approvals.read(a.approval, "launch")
        except approvals.ApprovalError as e:
            raise ExpError(f"--approval {a.approval}: {e}")
        if hours > float(approval["max_hours"]):
            raise ExpError(f"--approval {a.approval} covers at most {approval['max_hours']:g} h, not {hours:g} h")
        if approval.get("type") and approval["type"] != a.type:
            raise ExpError(f"--approval {a.approval} is for --type {approval['type']}, not {a.type}")
        cap = max(cap, float(approval["max_usd"]))
        if w := approvals.trust_warning():
            warn(w)
    job_id = new_job_id(a.name or (Path(a.job_dir).resolve().name if a.job_dir else
                                   Path(a.repo.rstrip("/")).stem if a.repo else "cmd"))
    cands = plan_candidates(ctx, a.type, a.region)
    plans, why = price_plan(cfg, cands, hours, disk, cap, a.max_price)
    if not plans:
        hp = hours + GRACE_PAD_HOURS
        msg = (f"no {a.type} candidate fits the ${cap:g} per-job cap for {hours:g} h + {GRACE_PAD_HOURS:g} h reaper "
               f"grace with a {disk} GB disk ({why}).")
        if approval is not None:
            raise ExpError(msg + f" The owner approved up to ${cap:g}; lower --max-hours, --disk or --type.")
        need = needed_usd(cfg, cands, hours, disk)
        if not approvals.enabled():
            raise ExpError(msg + " Lower --max-hours, --disk or use a smaller --type. Owner approvals are off: "
                           + approvals.DISABLED_MSG + ".")
        aid = approvals.new_id(f"cost-{job_id.rsplit('-', 3)[0]}")
        body = approvals.request_body("launch", max_usd=need or round(cap * 2, 2), max_hours=hours, type=a.type)
        raise ExpError(msg + " Lower --max-hours, --disk or use a smaller --type; or, only if the owner wants this "
                       f"job (worst case about ${need or 0:.2f} over {hp:g} h), ask him with this exact line (it "
                       f"raises his approval card; never ask anyone else to approve it):\n  "
                       f"{approvals.owner_command(aid, body)}\nthen re-run the same launch with --approval {aid}")
    if a.dry_run:
        out(json.dumps({"job_id": job_id, "max_hours": hours, "priced_hours": hours + GRACE_PAD_HOURS,
                        "disk_gb": disk, "cap_usd": cap, "line": line or "shared", "worst_case_usd": max(p[4] for p in plans),
                        "candidates": [{"region": r, "type": t, "vcpus": type_vcpus(cfg, t), "spot_usd_h": s,
                                        "max_price_usd_h": m, "worst_case_usd": w} for r, t, s, m, w in plans],
                        "standard_spot_vcpus": quota_vcpus(cfg, False), "cmd": cmd}, indent=1))
        return 0

    ctx.account  # wrong-account credentials stop here
    if killswitch_marker(ctx):
        raise ExpError("budget kill switch is tripped; see `aws-exp killswitch status` (only the owner can reset it)")
    if line and (mk := line_marker(ctx, line)):
        raise ExpError(f"budget line {line} is PAUSED ({mk.get('reason', 'paused')}); only the owner reopens it "
                       f"(`aws-exp line reset {line}`). Nothing was launched.")
    # source first, outside the launch lock (packing and uploading can be slow); removed again on any refusal
    if a.job_dir:
        src_kind, payload, repo = "url", pack_dir(a.job_dir), ""
    elif not a.repo:
        src_kind, payload, repo = "none", None, ""
    elif Path(a.repo).expanduser().is_dir():
        src_kind, payload, repo = "url", pack_git(str(Path(a.repo).expanduser()), a.ref), ""
    else:
        src_kind, payload, repo = "git", None, a.repo
    if repo and has_userinfo(repo):
        raise ExpError("refusing a --repo URL with embedded credentials; push a public repo or pass a local path")
    if payload is not None and len(payload) > 2 * 1024 ** 3:
        raise ExpError("job source is over 2 GB; keep data in S3 and fetch it from the job")
    src_key, src_url = f"jobs/{job_id}/in.tar.gz", ""
    inst = None
    wait_min = a.quota_wait_min if a.quota_wait_min is not None else float(
        cfg.get("quota_wait_min", DEFAULT_QUOTA_WAIT_MIN))
    wait_end = time.monotonic() + max(0.0, float(wait_min)) * 60
    # --step-down: a smaller cpu class may stand in when the requested one does not fit the Spot vCPU quota now.
    # Not for GPU jobs or approvals bound to one --type. The same per-job cap prices the smaller class.
    can_step = bool(a.step_down) and not is_gpu(a.type) and not (approval is not None and approval.get("type"))
    step_plans, next_note = {}, 0.0
    try:
        if payload is not None:  # the instance fetches the source with curl via a presigned URL (no S3 read)
            with tempfile.TemporaryDirectory() as td:
                Path(td, "in.tar.gz").write_bytes(payload)
                ctx.aws("s3", "cp", Path(td, "in.tar.gz"), ctx.s3(src_key), "--only-show-errors", region=ctx.home,
                        timeout=None)
            out(f"uploaded source ({len(payload) / 1e6:.1f} MB)")
        while True:
            wait_reason = None
            # One launch at a time on this machine, from the budget and slot checks to job.json and the local
            # record: two concurrent launches could otherwise both pass the budget, max_running and vCPU checks or
            # share one approval. Waiting for a slot happens outside the lock.
            with launch_lock():
                st = budget_check(ctx)
                if st["tripped"]:
                    raise ExpError("budget limit reached: kill switch tripped, launches are blocked "
                                   "(see `aws-exp cost`)")
                running = find_instances(ctx, regions=ctx.regions + [c[0] for c in plans
                                                                     if c[0] not in ctx.regions])
                lagging = lagging_rows(running, ctx=ctx)  # launched here moments ago, not yet visible
                active = running + lagging
                use_type, (use_plans, could_fit, why_quota) = a.type, quota_fit(cfg, plans, active)
                if not use_plans and can_step:
                    for cls in step_down_classes(cfg, a.type):
                        if cls not in step_plans:
                            step_plans[cls] = price_plan(cfg, plan_candidates(ctx, cls, a.region), hours, disk,
                                                         cap, a.max_price)[0]
                        fit2, later2, _ = quota_fit(cfg, step_plans[cls], active)
                        could_fit = could_fit or later2
                        if fit2:
                            use_type, use_plans = cls, fit2
                            break
                if not use_plans and not could_fit:
                    raise ExpError(f"--type {a.type} can never fit the account's Spot vCPU quota ({why_quota}). "
                                   "Nothing was launched: use a smaller --type"
                                   + ("" if can_step or is_gpu(a.type) else " or add --step-down")
                                   + ". Do not ask AWS for a bigger quota: only the owner can.")
                n_max = int(limit(cfg, "max_running"))
                if len(active) >= n_max:
                    wait_reason = f"{len(active)} printpilot-exp instances already running (max_running={n_max})"
                elif not use_plans:
                    wait_reason = why_quota
                else:
                    if use_type != a.type:
                        out(f"stepping down: {a.type} does not fit the Spot vCPU quota now ({why_quota}); "
                            f"launching --type {use_type} instead")
                    remaining = remaining_worst(ctx, st["active"] + lagging)
                    new_worst = max(p[4] for p in use_plans)
                    if line:  # the line's own caps, from the same spend read (no second pass over S3)
                        check_line_launch(ctx, st, line, remaining_worst(
                            ctx, line_instances(ctx, line, st["active"] + lagging, strict=True), strict=True),
                            new_worst)
                    if st["total"] + remaining + new_worst > st["threshold"]:
                        raise ExpError(
                            f"month budget: spent ~${st['total']:.2f} [{st['source']}] + running jobs' remaining "
                            f"worst case ${remaining:.2f} + this job's worst case ${new_worst:.2f} = "
                            f"${st['total'] + remaining + new_worst:.2f}, above the ${st['threshold']:.2f} stop "
                            f"line ({st['pct']:g}% of ${st['limit']:g}). Nothing was launched: wait for running "
                            "jobs to finish, or lower --max-hours, --disk or --type.")
                    try:
                        if payload is not None:  # signed per attempt, so time spent waiting never shortens it
                            src_url, _ = presign_payload(ctx, src_key, hours)
                        id_t = job_id_epoch(job_id)
                        if id_t is not None and time.time() - id_t > MAX_LAUNCH_LAG_SECS:
                            raise ExpError(f"{job_id} was made over {MAX_LAUNCH_LAG_SECS // 3600} h ago (slot wait); "
                                           "nothing was launched, re-run the launch for a fresh job id")
                        deadline = time.time() + hours * 3600
                        ud = render_userdata(job_id, ctx.bucket, deadline, cmd, src_kind, repo=repo, ref=a.ref or "",
                                             setup_py=a.python, nprocs=a.nprocs or "", env=env, src_url=src_url)
                        if len(ud.encode()) > USERDATA_LIMIT:
                            raise ExpError(f"user-data is {len(ud.encode())} bytes (limit 16 KB); put the command "
                                           "in a script")
                        if approval is not None and approval_used(ctx, a.approval):  # cheap early refusal
                            raise ExpError(f"approval {a.approval} was already used; each owner approval is good "
                                           "for one action")
                        with tempfile.TemporaryDirectory() as td:
                            Path(td, "ud.sh").write_text(ud)
                            inst, region, itype, iprice, maxp, worst = run_spot(
                                ctx, a, use_plans, job_id, deadline, hours, disk, Path(td, "ud.sh"))
                    except QuotaFull as e:  # vCPUs held by something aws-exp cannot see: wait like a full slot
                        wait_reason = str(e)
                    else:
                        payload = None  # launched: the instance reads the uploaded source
                        if approval is not None:
                            # Claimed only now, so a failed or waiting launch never burns the approval. Single use
                            # (atomic): if another launch won it, this instance goes.
                            try:
                                claim_approval(ctx, a.approval)
                            except ExpError as e:
                                terminate_or_report(ctx, inst, region, job_id, str(e))
                        _record_launch(ctx, a, cfg, job_id, inst, region, itype, iprice, maxp, worst, disk,
                                       deadline, hours, cmd, use_type, line)
            if wait_reason is None:
                break
            now = time.monotonic()
            if now >= wait_end:
                raise SlotWaitExpired(
                    f"no free Spot slot for --type {a.type} after {float(wait_min):g} min ({wait_reason}). Nothing "
                    "was launched; re-run the same launch later" + ("" if can_step else
                                                                   " (or add --step-down for a smaller class)")
                    + ". Do not ask AWS for a bigger quota: only the owner can.")
            if now >= next_note:
                left = max(0.0, (wait_end - now) / 60)
                out(f"waiting for a free Spot slot ({wait_reason}); checking every {QUOTA_POLL_SECS:g} s for up "
                    f"to {left:.0f} more min")
                next_note = now + QUOTA_NOTE_SECS
            time.sleep(QUOTA_POLL_SECS)
    except (ExpError, AwsError):
        if payload is not None:  # nothing will read the uploaded source
            try:
                ctx.aws.run("s3", "rm", ctx.s3(src_key), "--only-show-errors", region=ctx.home)
            except AwsError as e:  # best-effort cleanup: keep the original error
                warn(f"could not delete {src_key} ({e.code})")
        raise
    out(f"launched {job_id}: {itype} spot in {region} ({inst}), "
        f"${iprice or 0:.3f}/h now, max ${maxp:.4f}/h; worst case ${worst:.2f} incl. disk, IPv4 and "
        f"{GRACE_PAD_HOURS:g} h reaper grace; hard stop {iso(deadline)}")
    out(f"  logs:    aws-exp logs {job_id} -f\n  results: aws-exp fetch {job_id}\n  stop:    aws-exp kill {job_id}")
    if a.wait:
        dest = a.out or (str(Path(a.job_dir, "_aws_out")) if a.job_dir else f"./{job_id}")
        return wait_job(ctx, job_id, dest, deadline)
    return 0


def _record_launch(ctx, a, cfg, job_id, inst, region, itype, iprice, maxp, worst, disk, deadline, hours, cmd,
                   type_class, line=None):
    """After run_spot, still under the launch lock: kill-switch recheck, job.json and the local launch record.
    Terminates the instance (fail closed) if either of the first two fails."""
    try:  # the kill switch may have tripped while we launched: fail closed
        if killswitch_marker(ctx):
            raise ExpError("kill switch tripped during launch")
    except Exception as e:
        terminate_or_report(ctx, inst, region, job_id, f"launch protection failed: {e}")

    owner, owner_bot = job_owner()
    fixed = fixed_usd_h(cfg, disk)
    meta = {"job_id": job_id, "region": region, "instance_id": inst, "instance_type": itype,
            "type_requested": a.type, "type_class": type_class, "vcpus": type_vcpus(cfg, itype),
            "spot_price_usd_h": iprice, "max_price_usd_h": maxp, "worst_usd_h": round(maxp + fixed, 5),
            "worst_case_usd": worst, "disk_gb": disk, "approval": a.approval or "",
            "launched": iso(time.time()), "deadline": iso(deadline),
            "max_hours": hours, "cmd": cmd, "repo": a.repo or "", "ref": a.ref or "",
            "job_dir": str(Path(a.job_dir).resolve()) if a.job_dir else "", "owner": owner}
    if line:  # no key = the shared line (every job before 1.2.1)
        meta["line"] = line
    try:
        s3_put_text(ctx, f"jobs/{job_id}/job.json", json.dumps(meta, indent=1))
    except AwsError as e:  # without the record the job is invisible to the spend estimate: fail closed
        terminate_or_report(ctx, inst, region, job_id, f"could not write jobs/{job_id}/job.json ({e.code})")
    try:  # who to alert if the reaper fails while this job may still run; also the lag guard and vCPU count
        alerts.record_launch(job_id, owner_bot, deadline, itype=itype)
    except OSError as e:
        warn(f"could not record the launch locally for reap alerts: {e}")


def terminate_or_report(ctx, inst, region, job_id, why):
    """Fail closed after a launch: terminate *inst*, then raise ExpError naming it. If the terminate itself fails,
    the error says so and prints the instance ID, so whoever reads it can stop it by hand."""
    try:
        ctx.aws.ok("ec2", "terminate-instances", "--instance-ids", inst, region=region,
                   ignore={"InvalidInstanceID.NotFound"})
    except Exception as te:  # AwsError, or the AWS CLI gone: never hide the instance
        raise ExpError(f"{why}; instance {inst} in {region} could NOT be terminated "
                       f"({redact(str(te))}). It is still running: stop it with `aws-exp kill {job_id}` or "
                       f"`aws ec2 terminate-instances --instance-ids {inst} --region {region}`; the reaper ends it "
                       "at its deadline otherwise")
    raise ExpError(f"{why}; instance {inst} in {region} terminated")


def run_spot(ctx, a, plans, job_id, deadline, hours, disk, ud_path):
    """Try the priced candidates cheapest-first; return (instance_id, region, type, price, max_price, worst).
    Every request carries MaxPrice (price_plan), so a Spot price rise cannot take the job past its cap."""
    last_err, quota_err = None, None
    for region, itype, iprice, maxp, worst in plans:
        ami, root = resolve_ami(ctx, region, is_gpu(a.type) or is_gpu(itype), a.ami)
        tags = ctx.tags + [
            {"Key": "Name", "Value": f"{ctx.p}:{job_id}"},
            {"Key": "exp-job-id", "Value": job_id}, {"Key": "exp-deadline", "Value": iso(deadline)},
            {"Key": "exp-max-hours", "Value": f"{hours:g}"},
            {"Key": "exp-owner", "Value": job_owner()[0]}]
        spot = {"SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate",
                "MaxPrice": f"{maxp:.5f}"}
        try:
            res = ctx.aws(
                "ec2", "run-instances", "--image-id", ami, "--instance-type", itype, "--count", "1",
                "--iam-instance-profile", f"Name={ctx.instance_profile}",
                "--instance-market-options", json.dumps({"MarketType": "spot", "SpotOptions": spot}),
                "--instance-initiated-shutdown-behavior", "terminate",
                "--metadata-options", "HttpTokens=required,HttpEndpoint=enabled",
                "--block-device-mappings", json.dumps([{"DeviceName": root, "Ebs": {
                    "VolumeSize": int(disk), "VolumeType": "gp3",
                    "DeleteOnTermination": True}}]),
                "--tag-specifications", json.dumps([{"ResourceType": rt, "Tags": tags}
                                                    for rt in ("instance", "volume", "spot-instances-request")]),
                "--user-data", f"file://{ud_path}", region=region,
                timeout=None)  # no limit: a timed-out call may still have started an instance; a retry would double it
            return res["Instances"][0]["InstanceId"], region, itype, iprice, maxp, worst
        except AwsError as e:
            last_err = e
            if e.code in QUOTA_ERRORS:  # something aws-exp cannot see holds vCPUs: wait, never fail the job
                quota_err = e
                warn(f"{itype} in {region}: {e.code} (Spot vCPU quota full); trying next candidate")
                continue
            if e.code in LAUNCH_HINTS:
                raise ExpError(f"{e}\n{LAUNCH_HINTS[e.code]}")
            if e.code not in CAPACITY_ERRORS:
                raise
            warn(f"{itype} in {region}: {e.code}; trying next candidate")
    if quota_err is not None:
        raise QuotaFull(f"AWS reports the Spot vCPU quota full ({quota_err.code})")
    raise ExpError(f"no Spot capacity for {a.type}: {last_err}")


QUOTA_ERRORS = {"MaxSpotInstanceCountExceeded", "VcpuLimitExceeded"}


LAUNCH_HINTS = {
    "AuthFailure.ServiceLinkedRoleCreationNotPermitted":
        "The account has no EC2 Spot service-linked role yet and the runner key may not create it. An admin runs "
        "once: aws iam create-service-linked-role --aws-service-name spot.amazonaws.com (or grants the runner "
        "iam:CreateServiceLinkedRole with iam:AWSServiceName=spot.amazonaws.com).",
    "UnauthorizedOperation": "IAM denied the launch: compare with `aws-exp policy` (tag project=printpilot-exp, "
                             "Spot, allowed types, iam:PassRole on the instance role).",
}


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
    ctx.aws("s3", "sync", "--only-show-errors", ctx.s3(f"jobs/{job_id}/results/"), dest, region=ctx.home,
            timeout=None)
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


def month_start():
    now = dt.datetime.now(dt.timezone.utc)
    return dt.datetime(now.year, now.month, 1, tzinfo=dt.timezone.utc)


def _ts(text):
    try:
        return dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def running_estimate(ctx, rows=None):
    """[(row, usd_per_h, hours)] for running printpilot-exp instances (not yet in the AWS Budgets figure)."""
    res, prices = [], {}
    rows = find_instances(ctx) if rows is None else rows
    metas = job_metas(ctx, [r["job"] for r in rows])
    for r in rows:
        meta = metas.get(r["job"]) or {}
        rate = meta.get("spot_price_usd_h")
        if not rate:  # no job record: the type's current Spot price, else the cautious unpriced rate
            key = (r["region"], r["type"])
            if key not in prices:
                prices[key] = spot_prices(ctx, r["region"], [r["type"]]).get(r["type"])
            rate = prices[key] or float(ctx.cfg.get("unpriced_usd_h", 1.0))
        start = _ts(r["launched"])
        res.append((r, rate, max(0.0, (time.time() - start) / 3600) if start else 0.0))
    return res


JOB_TIME_RE = re.compile(r"-(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})-[0-9a-f]{4}$")  # new_job_id's MMDD-HHMMSS (UTC)
# A launch refuses to start an instance more than this long after its job id was made (slot waits, uploads), so
# the id time is never more than this before the real launch. recorded_spend relies on it to skip old jobs unread.
# The check runs just before run_spot, so the launch stamp can be a little later still; job_cannot_overlap's extra
# 1 h (plus the 20 min) covers that, on the assumption that run_spot takes well under an hour.
MAX_LAUNCH_LAG_SECS = 48 * 3600
SPEND_CACHE = "spend-cache.json"  # in alerts.state_dir(): settled jobs' (launched, end, rate), see recorded_spend
SPEND_CACHE_VERSION = 1
META_CACHE = "job-meta-cache.json"  # in alerts.state_dir(): launch-time job.json fields, see job_metas
META_CACHE_VERSION = 2  # 2: 1.2.1 -- a 1.2.0 process drops entries with "line"; never read its cache as "no line"
META_REQUIRED = ("launched", "deadline", "spot_price_usd_h", "worst_usd_h", "disk_gb")  # written once, at launch
# "line" (budget line, 1.2.1) is only there for a job launched with --line: a cached entry without it (every entry
# written before 1.2.1) stays valid and means the shared line.
META_KEYS = META_REQUIRED + ("line",)
# A job folder with no job.json whose id time is older than this can never get one: launch refuses to start an
# instance MAX_LAUNCH_LAG_SECS after the id time, and job.json follows run_spot at once (2 h margin, as in
# job_cannot_overlap). recorded_spend caches such a job as zero cost.
NEVER_LAUNCHED_SECS = MAX_LAUNCH_LAG_SECS + 2 * 3600
SPEND_CACHE_KEEP_SECS = 75 * 86400  # entries that ended longer ago are dropped (job_cannot_overlap skips them)
SPEND_CACHE_LOCK_SECS = 5
SPEND_READ_WORKERS = 8


def job_id_epoch(job, now=None):
    """Epoch of the MMDD-HHMMSS (UTC) in a job id made by new_job_id, else None. The id has no year: it takes the
    latest year that puts the time no later than now + 1 day (clock skew), i.e. the latest possible time, which
    is the cautious choice for skipping old jobs. An id that does not parse, or names no real date, gives None."""
    m = JOB_TIME_RE.search(job)
    if not m:
        return None
    now = time.time() if now is None else now
    mo, d, hh, mi, ss = map(int, m.groups())
    year = dt.datetime.fromtimestamp(now, dt.timezone.utc).year
    for y in (year, year - 1):
        try:
            t = dt.datetime(y, mo, d, hh, mi, ss, tzinfo=dt.timezone.utc).timestamp()
        except ValueError:  # e.g. Feb 29 in a common year, month 13
            return None
        if t <= now + 86400:
            return t
    return None


def job_cannot_overlap(job, since, now=None):
    """True only if the job id proves the job ended before `since`: launched at most MAX_LAUNCH_LAG_SECS after the
    id time, it ran at most the hard_max_hours ceiling + GRACE_PAD_HOURS, and recorded_spend counts an unfinished
    job to its deadline + UNFINISHED_PAD_SECS at most (a job still live is never skipped; see recorded_spend)."""
    t = job_id_epoch(job, now)
    if t is None:
        return False
    latest_end = t + MAX_LAUNCH_LAG_SECS + CEILINGS["hard_max_hours"] * 3600 + UNFINISHED_PAD_SECS + 3600
    return latest_end < since


def _valid_cache_entry(v):
    if not isinstance(v, dict) or set(v) != {"launched", "end", "rate"}:
        return False
    nums = [v["launched"], v["end"]] + ([] if v["rate"] is None else [v["rate"]])
    return (all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in nums)
            and (v["rate"] is None or v["rate"] > 0) and v["end"] >= v["launched"] > 0)


def load_spend_cache(bucket):
    """{job_id: {"launched", "end", "rate"}} for final jobs of *bucket*, or {} if the cache is missing, unreadable,
    for another bucket or has any bad entry (never trusted in part)."""
    try:
        data = json.loads((alerts.state_dir() / SPEND_CACHE).read_text())
    except (OSError, ValueError):
        return {}
    if (not isinstance(data, dict) or data.get("version") != SPEND_CACHE_VERSION or data.get("bucket") != bucket
            or not isinstance(data.get("jobs"), dict)):
        return {}
    jobs = data["jobs"]
    if not all(isinstance(k, str) and _valid_cache_entry(v) for k, v in jobs.items()):
        return {}
    return jobs


def _save_cache(name, loader, bucket, version, new, keep):
    """Merge *new* entries into the cache file *name*: re-read under a short flock (loader(bucket)), drop entries
    for which keep(job, v) is false, then temp file + rename. Any failure only warns: a cache is a speed-up, without it
    the jobs are read from S3 again."""
    try:
        d = alerts.state_dir()
        d.mkdir(parents=True, exist_ok=True)
        fd = os.open(d / (name.removesuffix(".json") + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        warn(f"{name} not saved ({e})")
        return
    try:
        end = time.monotonic() + SPEND_CACHE_LOCK_SECS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    warn(f"{name} not saved (another aws-exp holds its lock)")
                    return
                time.sleep(0.1)
        jobs = {k: v for k, v in {**loader(bucket), **new}.items() if keep(k, v)}
        fd2, tmp = tempfile.mkstemp(dir=d, prefix=f".{name}.", suffix=".tmp")
        try:
            with os.fdopen(fd2, "w") as f:
                f.write(json.dumps({"version": version, "bucket": bucket, "jobs": jobs}))
            os.replace(tmp, d / name)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError as e:
        warn(f"{name} not saved ({e})")
    finally:
        os.close(fd)  # releases the lock


def save_spend_cache(bucket, new, now=None):
    """Merge *new* settled-job entries into spend-cache.json (see _save_cache); entries that ended more than
    SPEND_CACHE_KEEP_SECS ago are dropped, except jobs on a budget line (job-meta-cache.json names the line)."""
    now = time.time() if now is None else now
    # the lock file name predates _save_cache: keep "spend-cache.lock" so old and new code share one lock
    # a settled job on a budget line stays while its line exists: the line's spend counts from the line's start
    line_jobs = {j for j, m in load_meta_cache(bucket).items() if job_line(m)}
    _save_cache(SPEND_CACHE, load_spend_cache, bucket, SPEND_CACHE_VERSION, new,
                lambda k, v: v["end"] + SPEND_CACHE_KEEP_SECS > now or k in line_jobs)


def _valid_meta_entry(v):
    return (isinstance(v, dict) and set(v) in (set(META_REQUIRED), set(META_KEYS)) and bool(_ts(v["launched"]))
            and all(x is None or isinstance(x, (str, int, float, bool)) for x in v.values())
            and isinstance(v.get("line", ""), str)
            and all(math.isfinite(x) for x in v.values() if isinstance(x, float)))


def load_meta_cache(bucket):
    """{job_id: {META_KEYS}} of *bucket*, or {} if the cache is missing, unreadable, for another bucket or has any
    bad entry (never trusted in part)."""
    try:
        data = json.loads((alerts.state_dir() / META_CACHE).read_text())
    except (OSError, ValueError):
        return {}
    if (not isinstance(data, dict) or data.get("version") != META_CACHE_VERSION or data.get("bucket") != bucket
            or not isinstance(data.get("jobs"), dict)):
        return {}
    jobs = data["jobs"]
    if not all(isinstance(k, str) and _valid_meta_entry(v) for k, v in jobs.items()):
        return {}
    return jobs


def save_meta_cache(bucket, new, now=None):
    now = time.time() if now is None else now
    _save_cache(META_CACHE, load_meta_cache, bucket, META_CACHE_VERSION, new,
                lambda k, v: _ts(v["launched"]) + SPEND_CACHE_KEEP_SECS > now or bool(job_line(v)))


def meta_entry(meta):
    """The META_KEYS of a parsed job.json, or None if it is not a launched job's record (no launch time)."""
    if not isinstance(meta, dict):
        return None
    e = {k: meta.get(k) for k in META_REQUIRED}
    if meta.get("line"):
        e["line"] = meta["line"]
    return e if _valid_meta_entry(e) else None


def job_metas(ctx, jobs, strict=False):
    """{job: job.json fields (META_KEYS)} for *jobs*: from <state dir>/job-meta-cache.json, else read from S3
    (leniently, as s3_get_json: an unreadable record is just missing) and cached. job.json is written once at
    launch (_record_launch) and never changed, so a cached copy stays right; a job with no record (or one
    without a launch time) is read again every time. *strict*: any read failure other than "no such object"
    raises (s3_get_json_or_absent), so a caller that assigns spend to a budget line never takes a miss for "shared"."""
    cache = load_meta_cache(ctx.bucket)
    res, new = {}, {}
    for job in dict.fromkeys(jobs):
        if job in cache:
            res[job] = cache[job]
            continue
        key = f"jobs/{job}/job.json"
        meta = s3_get_json_or_absent(ctx, key) if strict else s3_get_json(ctx, key)
        e = meta_entry(meta)
        if e is not None:
            res[job] = new[job] = e
        elif isinstance(meta, dict):
            res[job] = meta
    if new:
        save_meta_cache(ctx.bucket, new)
    return res


def _read_job_record(ctx, job, metas, live):
    """(meta, status) for one job: job.json from *metas* (the meta cache) or S3, status.json from S3, read only
    when job.json has a launch time and the job is not live (a live job counts to now whatever its status).
    meta is {} only when S3 says job.json does not exist (404); a job.json that exists but is not JSON or has no
    valid launch time raises (fails closed: it is never counted, or cached, as a never-launched zero)."""
    meta = metas.get(job)
    if meta is None:
        key = f"jobs/{job}/job.json"
        p = ctx.aws.run("s3", "cp", ctx.s3(key), "-", region=ctx.home)
        if p.returncode:
            if not re.search(r"\(404\)|Not Found|NoSuchKey", p.stderr or ""):
                raise ExpError(f"cannot read {key}: {redact((p.stderr or '').strip())}")
            meta = {}  # no such object: nothing was launched under this record
        else:
            try:
                meta = json.loads(p.stdout)
            except (json.JSONDecodeError, TypeError):
                meta = None
            if meta_entry(meta) is None:  # written once at launch, always with a launch time: unreadable = unknown
                raise ExpError(f"{key} exists but is not a valid job record; refusing to guess its spend "
                               "(fix or remove it by hand)")
    if not _ts(meta.get("launched", "")) or job in live:
        return meta, {}
    st = s3_get_json_or_absent(ctx, f"jobs/{job}/status.json") or {}
    return meta, st if isinstance(st, dict) else {}


def list_job_prefixes(ctx):
    res = ctx.aws("s3api", "list-objects-v2", "--bucket", ctx.bucket, "--prefix", "jobs/", "--delimiter", "/",
                  region=ctx.home) or {}
    return [pre["Prefix"].split("/")[1] for pre in res.get("CommonPrefixes", [])]


def span_usd(span, since, now):
    """USD (with recorded_spend's 1.25 pad) of one (launched, end, rate) span from `since` to now."""
    launched, end, rate = span[:3]
    return rate * max(0.0, min(end, now) - max(launched, since)) / 3600 * 1.25


def recorded_spend(ctx, since, active, jobs=None, spans_out=None):
    """(usd, job_ids): Spot cost of every recorded job between `since` and now, from the job records in S3.

    A job counts from launch to its final status; with no final status, to now while its instance is still active
    (`active` = find_instances rows), else to its deadline + GRACE_PAD_HOURS + 20 min (UNFINISHED_PAD_SECS).
    Unpriced jobs count at unpriced_usd_h ($1/h). Times 1.25 for disk, public IPv4 and S3. *jobs* is
    list_job_prefixes(ctx) if the caller already has it.

    Speed (reap runs every 15 min with a 400 s timeout; every launch runs this under the launch lock): a job that
    is *settled* never changes, so its launch, end and recorded Spot price are kept in <state dir>/spend-cache.json
    and not read again. Settled = its instance is not live and its end is fixed: a final status (end = its ts), no
    final status but deadline + UNFINISHED_PAD_SECS already past (end = that bound, as counted uncached; a later
    final status never shortens it), or job.json absent (S3 404) while the id time is older than
    NEVER_LAUNCHED_SECS (never launched: zero, stored as a zero-length span; a job.json that exists but is invalid
    raises). Nothing is settled while an instance with no or a "?" exp-job-id tag is active (it could be any
    job's); `active` must cover every region a launch can use (budget_check passes ctx.spend_regions). job.json
    itself comes from the meta cache (job_metas), so a live job costs no read at all and an unsettled one only its
    status.json. Jobs whose id proves they ended
    before `since` (job_cannot_overlap) are skipped unread unless still active; ids that do not parse are always
    read. No month filter: a job made on the 30th and launched on the 1st counts. The rest are read in parallel.
    The sum is the same as reading every job. *spans_out* (a dict) gets job -> (launched, end, rate, line) of every
    counted job (rate already unpriced-filled; line = the budget line of its job.json, None = shared, from the same
    strict read as the launch time: a counted job with no readable job.json is read again, never taken as shared), so a caller can price other windows and sums per budget line
    (span_usd) without a second pass over S3.

    Fails closed: a read of job.json or status.json that fails for any reason other than "no such object" raises
    (budget_check then fails), so a throttled or timed-out read never drops a job from the total. A job whose
    instance is live counts to now even if its status is final; a cache entry is never used (nor written) for a
    live job, so a job that shows up live again is read and counted to now.
    """
    now = time.time()
    live = {r["job"] for r in active}
    # An instance with no (or a "?") exp-job-id tag could belong to any job: while one is up nothing new is
    # settled (cached), as that job would otherwise be frozen with an end before its instance stops. budget_check
    # counts such an instance itself (unrecorded, from its launch time).
    untagged = any(r.get("job") in (None, "", "?") for r in active)
    jobs = list_job_prefixes(ctx) if jobs is None else jobs
    cache = load_spend_cache(ctx.bucket)
    metas = load_meta_cache(ctx.bucket)
    unpriced = float(ctx.cfg.get("unpriced_usd_h", 1.0))
    spans, to_read = {}, []  # job -> (launched, end, rate or None, line)
    for job in jobs:
        if job not in live and job_cannot_overlap(job, since, now):
            continue
        if job in cache and job not in live and (job in metas or cache[job]["end"] <= cache[job]["launched"]):
            # no meta entry = line unknown: read it again, unless the span is zero (never launched: costs nothing)
            c = cache[job]
            if c["end"] > c["launched"]:  # a zero-length span (e.g. never launched) costs nothing
                spans[job] = (c["launched"], c["end"], c["rate"], job_line(metas[job]))
        else:
            to_read.append(job)
    if to_read:
        with ThreadPoolExecutor(max_workers=min(SPEND_READ_WORKERS, len(to_read))) as pool:
            records = list(pool.map(lambda j: _read_job_record(ctx, j, metas, live), to_read))
    else:
        records = []
    settled, new_meta = {}, {}
    for job, (meta, st) in zip(to_read, records):
        launched = _ts(meta.get("launched", ""))
        if not launched:  # no job.json (or no launch time in it): nothing ran under this record
            t = job_id_epoch(job, now)
            if job not in live and t is not None and t + NEVER_LAUNCHED_SECS < now:
                settled[job] = {"launched": t, "end": t, "rate": None}  # can never launch now: zero, for good
            continue
        if job not in metas:
            e = meta_entry(meta)
            if e is not None:
                new_meta[job] = e
        end = _ts(st.get("ts", "")) if st.get("state") in FINAL_STATES else None
        rate = meta.get("spot_price_usd_h")
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate) or rate <= 0:
            rate = None  # missing, non-numeric or non-positive: priced at unpriced_usd_h
        if job in live:  # instance still up (e.g. shutdown failed): counts to now, never cached while live
            end = now
        elif end is None:
            # The reaper may leave the instance up to GRACE_PAD_HOURS past its deadline, then + 20 min to stop
            deadline = _ts(meta.get("deadline", ""))
            end = min(now, (deadline or now) + UNFINISHED_PAD_SECS)
            if deadline and deadline + UNFINISHED_PAD_SECS <= now:  # not live, past that bound: the end is fixed
                settled[job] = {"launched": launched, "end": deadline + UNFINISHED_PAD_SECS, "rate": rate}
        else:
            settled[job] = {"launched": launched, "end": end, "rate": rate}
        spans[job] = (launched, end, rate, job_line(meta))
    total = 0.0
    for launched, end, rate, _line in spans.values():
        total += (rate or unpriced) * max(0.0, min(end, now) - max(launched, since)) / 3600
    if spans_out is not None:
        spans_out.update({j: (l, e, r or unpriced, ln) for j, (l, e, r, ln) in spans.items()})
    settled = {} if untagged else {k: v for k, v in settled.items() if _valid_cache_entry(v)}
    if new_meta:  # first: save_spend_cache keeps a line job's entry by its meta entry
        save_meta_cache(ctx.bucket, new_meta, now)
    if settled:
        save_spend_cache(ctx.bucket, settled, now)
    return total * 1.25, set(spans)


def job_line(meta):
    """The budget line a job.json (or cached meta entry) names; None = the shared line. A name that is no longer
    in LINES counts as shared (the cautious side for the line caps, which only ever shrink the shared figure by
    what a known line spent)."""
    line = (meta or {}).get("line")
    return line if line in LINES else None


def line_spends(ctx, spans, now):
    """({line: {"today", "total", "month"}}, shared_month) in USD from *spans* (recorded_spend's spans_out).
    today = since midnight America/New_York (not before the line's start), total = since the line's start,
    month = since the 1st (UTC, as budget_check) -- not capped here. shared_month = the month's jobs on no line.
    The line of a job is the one recorded_spend read with its launch time (span[3]): never a second, lenient read."""
    midnight, month = et_midnight(now), month_start().timestamp()
    res = {n: {"today": 0.0, "total": 0.0, "month": 0.0} for n in LINES}
    shared_month = 0.0
    for job, span in spans.items():
        line = span[3]
        if line is None:
            shared_month += span_usd(span, month, now)
            continue
        start = line_limits(ctx.cfg, line)["start"]
        r = res[line]
        r["total"] += span_usd(span, start, now)
        r["today"] += span_usd(span, max(start, midnight), now)
        r["month"] += span_usd(span, max(start, month), now)
    return res, shared_month


def line_marker(ctx, name):
    """The pause marker dict of line *name*, None only when S3 confirms there is none; fails closed otherwise."""
    key = f"control/LINE-{name}-PAUSED"
    p = ctx.aws.run("s3api", "head-object", "--bucket", ctx.bucket, "--key", key, region=ctx.home)
    if p.returncode:
        if re.search(r"\(404\)|Not Found|NoSuchKey", p.stderr):
            return None
        raise ExpError(f"cannot verify budget line {name}: {redact(p.stderr.strip())}")
    return s3_get_json(ctx, key) or {"reason": "marker present (unreadable)"}


def line_instances(ctx, name, rows=None, strict=False):
    """The active instance rows (find_instances shape) whose job is on line *name*. *strict* (the launch check):
    a row whose job.json cannot be read raises, so its line is never guessed as "shared"."""
    rows = find_instances(ctx, states="pending,running,stopping,stopped", regions=ctx.spend_regions) \
        if rows is None else rows
    metas = job_metas(ctx, [r["job"] for r in rows], strict=strict)
    if strict:
        for r in rows:
            if not (metas.get(r["job"]) or {}).get("launched"):
                raise ExpError(f"cannot tell whether instance {r.get('id') or r.get('job')} (job {r.get('job')}) is on "
                               f"budget line {name}: no readable job record. Nothing was launched on the line.")
    return [r for r in rows if job_line(metas.get(r["job"])) == name]


def pause_line(ctx, name, spend, why):
    """Write the pause marker (launches on the line are refused until the owner reopens it), terminate the line's
    instances, then alert the owners once per pause. Never raises for a failed marker write, sweep or alert: those
    are warnings (the shared kill switch must never wait on a line). Launches on the line are refused by
    `total >= cap` whether or not the marker exists. Returns the number of instances terminated."""
    failed = []
    try:
        s3_put_text(ctx, f"control/LINE-{name}-PAUSED",
                    json.dumps({"reason": why, "spend_usd": round(spend, 2), "ts": iso(time.time())}))
    except (AwsError, ExpError) as e:
        failed.append(f"marker write ({getattr(e, 'code', None) or e}): the marker is missing; the line's launches "
                      "are still refused while its spend is at the cap")
    n = 0
    try:
        n = terminate(ctx, line_instances(ctx, name, strict=True))  # a missed record = warn + retry, not skip
    except (AwsError, ExpError) as e:
        failed.append(f"terminate ({getattr(e, 'code', None) or e})")
    out(f"budget line {name} PAUSED ({why}); terminated {n} instance(s)" + ("" if failed else "; launches blocked"))
    for f in failed:
        warn(f"budget line {name} pause incomplete: {f}; `aws-exp line check` retries")
    try:
        text = (f"aws-exp budget line {name} PAUSED: {why}. Its running jobs were terminated and its launches are "
                f"refused. Only the owner reopens it: `aws-exp line reset {name}` (approval card) or delete "
                f"s3://{ctx.bucket}/control/LINE-{name}-PAUSED."
                + (" The pause marker could NOT be written (check the IAM policy: `aws-exp policy`); launches are "
                   "still refused while the line's spend is at its cap." if failed else ""))
        res = alerts.line_paused(ctx.cfg, name, text)
        out("line alert: " + ("already sent for this pause" if res is None else
                              "; ".join(f"{k}: {v}" for k, v in res.items())))
    except Exception as e:  # never let the alert path hide the pause
        warn(f"line alert not sent: {e}")
    return n


def check_line_pause(ctx, st):
    """Pause every line whose total spend reached its cap and has no marker yet (reap / killswitch check). Runs
    after the shared kill switch and never raises: one line's S3 error is a warning (that line only fails closed:
    its launches check the marker themselves), the other lines are still checked."""
    for name, ls in st["lines"].items():
        try:
            if ls["total"] >= ls["total_cap"]:
                if not line_marker(ctx, name):
                    pause_line(ctx, name, ls["total"], f"${ls['total']:.2f} spent >= the ${ls['total_cap']:g} total cap")
            else:  # under its cap (e.g. the owner raised it): the next pause alerts again
                alerts.line_alert_clear(name)
        except Exception as e:
            warn(f"budget line {name} pause check failed: {e}")


def check_line_launch(ctx, st, name, remaining, new_worst):
    """Refuse a launch on line *name* (under the launch lock, before the instance starts): paused, total cap
    reached (pauses the line), or daily/total cap would be passed by spend + the line's running jobs' remaining
    worst case + this job's worst case."""
    ls = st["lines"][name]
    mk = line_marker(ctx, name)
    if mk:
        raise ExpError(f"budget line {name} is PAUSED ({mk.get('reason', 'paused')}); only the owner reopens it "
                       f"(`aws-exp line reset {name}`). Nothing was launched.")
    if ls["total"] >= ls["total_cap"]:
        pause_line(ctx, name, ls["total"], f"${ls['total']:.2f} spent >= the ${ls['total_cap']:g} total cap")
        raise ExpError(f"budget line {name} reached its ${ls['total_cap']:g} total cap (spent ~${ls['total']:.2f}) "
                       "and is now paused; only the owner reopens it. Nothing was launched.")
    for what, spent, cap in (("daily", ls["today"], ls["daily_cap"]), ("total", ls["total"], ls["total_cap"])):
        if spent + remaining + new_worst > cap:
            raise ExpError(
                f"budget line {name} {what} cap: spent ~${spent:.2f} + the line's running jobs' remaining worst "
                f"case ${remaining:.2f} + this job's worst case ${new_worst:.2f} = ${spent + remaining + new_worst:.2f}"
                f", above the ${cap:g} {what} cap. Nothing was launched: wait for running jobs to finish"
                + (" or for the next day (midnight America/New_York)" if what == "daily" else "")
                + ", or lower --max-hours, --disk or --type.")


def budget_check(ctx, trip=True):
    """Compare month-to-date spend with the budget; at killswitch_pct trip the kill switch (if trip).

    AWS Budgets (budgets:ViewBudget) lags by hours, so spend = Budgets actual + every recorded job in the last
    budget_lag_hours (24) + active instances that have no job record. That double-counts on purpose: it errs
    high. If the budget cannot be read, it fails open to the recorded spend for the whole month.

    The three independent AWS calls (describe-instances, describe-budget, the jobs/ listing) run at once: on a
    loaded machine each aws CLI call takes seconds, and launches run this under the launch lock.
    """
    cfg = ctx.cfg
    limit_usd = limit(cfg, "budget_usd")
    pct = limit(cfg, "killswitch_pct")

    def read_budget():
        try:
            return ctx.aws("budgets", "describe-budget", "--account-id", ctx.account,
                           "--budget-name", cfg.get("budget_name", ctx.p), region="us-east-1")["Budget"], None
        except AwsError as e:
            return None, e

    ctx.account, ctx.bucket  # resolved (and the account checked) once, before the threads share ctx
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_active = pool.submit(find_instances, ctx, states=ACTIVE_STATES, regions=ctx.spend_regions)
        f_budget = pool.submit(read_budget)
        f_jobs = pool.submit(list_job_prefixes, ctx)
        active, (b, err), jobs = f_active.result(), f_budget.result(), f_jobs.result()
    now = time.time()
    try:
        if err is not None:
            raise err
        spend = b.get("CalculatedSpend", {})
        actual = float(spend.get("ActualSpend", {}).get("Amount", 0))
        forecast = float(spend.get("ForecastedSpend", {}).get("Amount", 0) or 0)
        limit_usd = min(limit_usd, float(b["BudgetLimit"]["Amount"]))
        # Budgets can lag more than a day: recorded jobs this far back are added on top (double-counting errs high)
        since = max(month_start().timestamp(), now - max(float(cfg.get("budget_lag_hours", 48)), 24) * 3600)
        source = "AWS Budgets"
    except AwsError as e:
        actual, forecast, since = 0.0, 0.0, month_start().timestamp()
        source = f"local estimate (budget unreadable: {e.code or 'error'})"
    spans = {}
    lim = {n: line_limits(cfg, n) for n in LINES}
    # one pass over the jobs for every window: the budget lag window, the month and each line's total
    read_since = min([since, month_start().timestamp()] + [v["start"] for v in lim.values()])
    _, seen = recorded_spend(ctx, read_since, active, jobs, spans_out=spans)
    recent = sum(span_usd(sp, since, now) for sp in spans.values())
    lines, shared_month = line_spends(ctx, spans, now)
    unrecorded, prices = 0.0, {}
    for r in active:  # e.g. job.json never written: count from launch (or `since`) at the higher of the type's
        if r["job"] not in seen and (_ts(r["launched"]) or now) < now:  # current Spot price and unpriced_usd_h
            key = (r["region"], r["type"])
            if key not in prices:
                prices[key] = spot_prices(ctx, r["region"], [r["type"]]).get(r["type"]) or 0.0
            rate = max(float(cfg.get("unpriced_usd_h", 1.0)), prices[key])
            unrecorded += rate * (now - max(_ts(r["launched"]), since)) / 3600
    gross = actual + recent + max(0.0, unrecorded)
    # The shared line excludes what budget lines spent this month: AWS Budgets and the recorded jobs both contain it.
    # Each line's part is capped at what is left of its total cap (spend past the cap stays shared) and taken
    # without the 1.25 pad (a lower bound of its real cost, so the shared figure errs high). Never below the shared
    # jobs' own recorded spend this month.
    excluded = sum(min(lines[n]["month"], max(0.0, lim[n]["total_usd"] - (lines[n]["total"] - lines[n]["month"])))
                   / 1.25 for n in LINES)
    total = max(gross - excluded, shared_month)
    for n in LINES:
        lines[n].update(daily_cap=lim[n]["daily_usd"], total_cap=lim[n]["total_usd"])
    st = {"actual": actual, "running": recent + unrecorded, "total": total, "gross_total": gross,
          "lines_excluded": excluded, "lines": lines, "forecast": forecast,
          "limit": limit_usd, "pct": pct, "threshold": limit_usd * pct / 100, "source": source,
          "tripped": total >= limit_usd * pct / 100, "active": active}
    if trip:
        try:  # the shared kill switch first: a line's pause (or its failure) never blocks or skips it
            if st["tripped"]:
                trip_killswitch(ctx, f"budget: ${total:.2f} >= {pct:g}% of ${limit_usd:g} ({source})")
        finally:
            check_line_pause(ctx, st)  # never raises
    return st


def remaining_worst(ctx, rows, now=None, strict=False):
    """USD the active instances can still cost from now: worst $/h (MaxPrice + disk + IPv4 from the job record;
    without one, the higher of on-demand, the recorded Spot price and unpriced_usd_h, plus the default disk)
    x the time left to deadline + GRACE_PAD_HOURS. An instance with no deadline tag counts the pad only."""
    cfg = ctx.cfg
    now = time.time() if now is None else now
    total = 0.0
    metas = job_metas(ctx, [r["job"] for r in rows], strict=strict)  # job.json never changes: cached after the first read
    for r in rows:
        meta = metas.get(r["job"]) or {}
        rate = meta.get("worst_usd_h")
        if not rate:
            rate = max(on_demand(cfg, r["type"]) or 0.0, float(meta.get("spot_price_usd_h") or 0),
                       float(cfg.get("unpriced_usd_h", 1.0))) \
                + fixed_usd_h(cfg, int(meta.get("disk_gb") or cfg.get("default_disk_gb", 40)))
        end = (_ts(r.get("deadline") or "") or now) + GRACE_PAD_HOURS * 3600
        total += float(rate) * max(0.0, end - now) / 3600
    return total


@contextlib.contextmanager
def launch_lock(timeout=None):
    """Exclusive flock on <state dir>/launch.lock; fails closed (ExpError) after *timeout* seconds or if the
    state dir is unusable. The state dir is fixed per Unix user (alerts.state_dir: the passwd home, never $HOME
    or an env override), so every process of that user shares it; another machine or Unix user does not."""
    timeout = LAUNCH_LOCK_TIMEOUT if timeout is None else timeout
    try:
        d = alerts.state_dir()
        d.mkdir(parents=True, exist_ok=True)
        fd = os.open(d / "launch.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        raise ExpError(f"cannot open the launch lock ({e}); nothing was launched")
    try:
        end = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise ExpError(f"another aws-exp launch on this machine held the launch lock for {timeout:g} s; "
                                   "nothing was launched, try again")
                time.sleep(0.5)
        yield
    finally:
        os.close(fd)  # releases the lock


def lagging_rows(running, now=None, ctx=None):
    """Rows for jobs launched from this machine in the last LAG_WINDOW_SECS that describe-instances does not show
    yet (it is eventually consistent), so a launch right after another one still counts it. With *ctx*, a job
    whose status.json already shows a final state has ended and is dropped (it holds no slot or vCPUs)."""
    now = time.time() if now is None else now
    seen = {r["job"] for r in running}
    try:
        recent = alerts.recent_launches(now - LAG_WINDOW_SECS)
    except OSError:
        return []
    rows = []
    for j, v in sorted(recent.items()):
        if j in seen:
            continue
        if ctx is not None:
            try:
                st = s3_get_json(ctx, f"jobs/{j}/status.json") or {}
            except ExpError:  # unreadable: keep counting it (fail closed)
                st = {}
            if isinstance(st, dict) and st.get("state") in FINAL_STATES:
                continue
        rows.append({"job": j, "type": v.get("type", ""), "region": "", "deadline": iso(float(v.get("deadline", now))),
                     "launched": iso(float(v.get("launched", now)))})
    return rows


def claim_approval(ctx, approval_id):
    """Mark an owner approval used: an S3 conditional put (If-None-Match: *) of control/approvals-used/ID, so of two
    concurrent claims exactly one wins. Refuses one already used; fails closed on any other error."""
    key = f"control/approvals-used/{approval_id}"
    with tempfile.TemporaryDirectory() as td:
        body = Path(td, "used.json")
        body.write_text(json.dumps({"used_at": iso(time.time()), "by": job_owner()[0]}))
        p = ctx.aws.run("s3api", "put-object", "--bucket", ctx.bucket, "--key", key, "--body", body,
                        "--content-type", "application/json", "--if-none-match", "*", region=ctx.home)
    if p.returncode == 0:
        return
    err = p.stderr or ""
    if re.search(r"PreconditionFailed|\(412\)|ConditionalRequestConflict|\(409\)", err):
        raise ExpError(f"approval {approval_id} was already used; each owner approval is good for one action")
    raise ExpError(f"cannot mark approval {approval_id} used: {redact(err.strip())}")


def approval_used(ctx, approval_id):
    """True if control/approvals-used/ID exists. Only an early refusal: claim_approval is the atomic check."""
    p = ctx.aws.run("s3api", "head-object", "--bucket", ctx.bucket, "--key",
                    f"control/approvals-used/{approval_id}", region=ctx.home)
    if p.returncode == 0:
        return True
    if re.search(r"\(404\)|Not Found|NoSuchKey", p.stderr or ""):
        return False
    raise ExpError(f"cannot check approval {approval_id}: {redact((p.stderr or '').strip())}")


def cmd_cost(ctx, a):
    st = budget_check(ctx, trip=False)
    out(f"month to date: ${st['actual']:.2f} of ${st['limit']:.2f} [{st['source']}]"
        + (f" (forecast ${st['forecast']:.2f}; AWS Budgets refreshes a few times a day)" if st["forecast"] else ""))
    total = 0.0
    for r, rate, hrs in running_estimate(ctx):
        total += rate * hrs
        out(f"  running {r['job']}: {r['type']} {hrs:.1f} h x ${rate:.3f}/h = ${rate * hrs:.2f}")
    out(f"running instances so far: ~${total:.2f} (not yet in the budget figure)")
    out(f"kill switch trips at ${st['threshold']:.2f}" + ("  <- REACHED" if st["tripped"] else ""))
    if st["lines_excluded"]:
        out(f"shared line: ${st['total']:.2f} (all spend ${st['gross_total']:.2f} minus ${st['lines_excluded']:.2f} "
            "on budget lines)")
    print_lines(ctx, st, None)
    if a.by_service:
        today = dt.date.today()
        start = today.replace(day=1)
        end = today + dt.timedelta(days=1)
        try:
            res = ctx.aws("ce", "get-cost-and-usage", "--time-period", f"Start={start},End={end}",
                          "--granularity", "MONTHLY", "--metrics", "UnblendedCost",
                          "--group-by", "Type=DIMENSION,Key=SERVICE", region="us-east-1")
        except AwsError as e:
            warn(f"Cost Explorer not readable ({e.code}); the runner key needs ce:GetCostAndUsage for --by-service")
            return 0
        for g in (res.get("ResultsByTime") or [{}])[0].get("Groups", []):
            amt = float(g["Metrics"]["UnblendedCost"]["Amount"])
            if amt >= 0.005:
                out(f"  {g['Keys'][0]:45} ${amt:.2f}")
    return 0


def print_lines(ctx, st, only):
    """One line per budget line: today $, total $ of cap, paused or not (reads the pause markers)."""
    for name, ls in st["lines"].items():
        if only and name != only:
            continue
        mk = line_marker(ctx, name)
        out(f"budget line {name}: today ${ls['today']:.2f} of ${ls['daily_cap']:g}/day, total ${ls['total']:.2f} of "
            f"${ls['total_cap']:g}; " + (f"PAUSED {json.dumps(mk)}" if mk else "not paused"))


def cmd_line(ctx, a):
    ctx.account  # every action reads or changes this account's markers and instances only
    if a.name:
        line_limits(ctx.cfg, a.name)
    if a.action == "status":
        print_lines(ctx, budget_check(ctx, trip=False), a.name)
    elif a.action == "check":
        st = budget_check(ctx)  # pauses any line at its total cap
        print_lines(ctx, st, a.name)
    elif a.action == "reset":
        if not a.name:
            raise ExpError("line reset needs the line name: aws-exp line reset NAME")
        name, key = a.name, f"control/LINE-{a.name}-PAUSED"
        if not approvals.enabled():
            raise ExpError("refusing line reset: " + approvals.DISABLED_MSG + ". The owner can delete "
                           f"s3://{ctx.bucket}/{key} with the owner's own AWS login.")
        if not a.approval:
            aid = approvals.new_id(f"line-{name}")
            body = approvals.request_body("line-reset", line=name)
            raise ExpError(f"only the owner can reopen budget line {name} after its pause. Ask him with this exact "
                           "line (it raises his approval card; never ask anyone else to approve it):\n  "
                           f"{approvals.owner_command(aid, body)}\nthen run: aws-exp line reset {name} "
                           f"--approval {aid}")
        try:
            approvals.read(a.approval, "line-reset", line=name)
        except approvals.ApprovalError as e:
            raise ExpError(f"--approval {a.approval}: {e}")
        if w := approvals.trust_warning():
            warn(w)
        marker = line_marker(ctx, name)
        if not marker:
            out(f"budget line {name} is not paused; nothing to reset (the approval was not used)")
            return 0
        if approval_used(ctx, a.approval):
            raise ExpError(f"approval {a.approval} was already used; each owner approval is good for one action")
        p = ctx.aws.run("s3", "rm", ctx.s3(key), "--only-show-errors", region=ctx.home)
        if p.returncode:
            if re.search(r"AccessDenied|\(403\)|Forbidden", p.stderr or ""):
                raise ExpError(f"this key may not delete {key} (the owner-only reference policy: `aws-exp policy`). "
                               f"The owner deletes it with the owner's own AWS login (`aws s3 rm s3://{ctx.bucket}/"
                               f"{key}`); approval {a.approval} was not used")
            raise ExpError(f"could not delete {key}: {redact((p.stderr or '').strip())}")
        try:
            claim_approval(ctx, a.approval)
        except ExpError as e:  # lost the claim: put the pause back
            try:
                s3_put_text(ctx, key, json.dumps(marker))
            except AwsError as pe:
                raise ExpError(f"{e}; and could NOT restore {key} ({pe.code}): launches are open, run "
                               f"`aws-exp line check` now")
            raise ExpError(f"{e}; {key} restored, launches stay blocked")
        alerts.line_alert_clear(name)
        out(f"budget line {name} reset with owner approval {a.approval}; launches allowed. If it is still at its "
            "total cap the next check pauses it again: the owner raises the cap in code first.")
    return 0


def cmd_kill(ctx, a):
    if not a.all and not a.jobs:
        raise ExpError("give job ids or --all")
    ctx.account  # never look at or act on instances in an account other than config.account_id
    rows = find_instances(ctx, states="pending,running,stopping,stopped")
    if not a.all:
        rows = [r for r in rows if r["job"] in a.jobs]
    n = terminate(ctx, rows)
    out(f"terminated {n} instance(s): {', '.join(r['job'] for r in rows) or '-'}")
    return 0


def cmd_reap(ctx, a):
    """`reap`, plus one Bot-Office alert per failure streak (alerts.py) to the bots whose jobs may still run and
    the Head of DevOps bot. A failing reap is how overdue instances and budget overruns would go unnoticed."""
    try:
        rc = _reap(ctx, a)
    except Exception as e:
        failure = redact(str(e) if isinstance(e, ExpError) else f"{type(e).__name__}: {e}")
        try:
            res = alerts.reap_failed(ctx.cfg, failure)
            if res is not None:
                out("reap alert: " + "; ".join(f"{k}: {v}" for k, v in res.items()))
        except OSError as ae:
            warn(f"reap alert state unusable: {ae}")
        e.reap_alerted = True  # main() must not alert again
        raise
    try:
        alerts.reap_ok()
    except OSError as e:
        warn(f"reap alert state unusable: {e}")
    return rc


def reap_setup_failed(failure):
    """A reap that failed before cmd_reap could run (config load, Ctx, arguments): alert as for any failed reap.
    The machine-local config may be what failed, so it is read again best effort for the notify settings."""
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    try:
        res = alerts.reap_failed(cfg, redact(failure))
        if res is not None:
            out("reap alert: " + "; ".join(f"{k}: {v}" for k, v in res.items()))
    except Exception as ae:  # never let the alert path hide the original failure
        warn(f"reap alert not sent: {ae}")


DEFAULT_HEARTBEAT_MAX_AGE_MIN = 45


def cmd_reap_heartbeat(a):
    """Exit 1 (and alert, once per streak) when no reap succeeded on this machine in the last --max-age-min
    minutes: catches a cron line that was removed, a broken venv or a reap that hangs. Needs no AWS call."""
    max_age = float(a.max_age_min)
    if not max_age > 0:
        raise ExpError("--max-age-min must be > 0")
    try:
        last = alerts.last_reap_ok()
    except OSError as e:
        last, why = None, f"heartbeat unreadable ({e})"
    else:
        why = "no successful reap recorded on this machine"
    now = time.time()
    if last is not None and now - last <= max_age * 60:
        out(f"reap heartbeat ok: last good reap {iso(last)} ({(now - last) / 60:.0f} min ago)")
        return 0
    if last is not None:
        why = f"no successful reap for {(now - last) / 60:.0f} min (last {iso(last)}; limit {max_age:g} min)"
    warn(f"reap heartbeat STALE: {why}")
    reap_setup_failed(f"reap heartbeat stale: {why}; is the reap cron running?")
    return 1


def _reap(ctx, a):
    """Terminate printpilot-exp instances past their exp-deadline tag, then run the budget kill switch check.

    Safe to run from cron (every 15 min). With no EventBridge or Lambda on this account, this plus the instance's
    own power-off at its deadline is the hard max-hours limit and the budget kill switch. Each region is swept on
    its own, and the budget check runs even if a sweep failed.
    """
    ctx.account  # wrong-account credentials stop here, before any sweep
    grace_min = min(max(int(a.grace_min), 0), MAX_REAP_GRACE_MIN)
    if grace_min != a.grace_min:
        warn(f"--grace-min {a.grace_min} clamped to {grace_min} (0..{MAX_REAP_GRACE_MIN}: jobs are priced for "
             f"{GRACE_PAD_HOURS:g} h past their deadline)")
    now = time.time()
    late, failed = [], []
    for region in ctx.regions:
        try:
            rows = [r for r in find_instances(ctx, states="pending,running,stopping,stopped", regions=[region])
                    if now > (_ts(r["deadline"]) or 0) + grace_min * 60]  # no deadline tag = overdue
            terminate(ctx, rows)
            late += rows
        except AwsError as e:
            failed.append(f"{region} ({e.code})")
    out(f"reaped {len(late)} overdue instance(s)" + (": " + ", ".join(r["job"] for r in late) if late else ""))
    if not a.no_budget:
        try:
            st = budget_check(ctx)
            out(f"budget: ${st['total']:.2f} of ${st['limit']:.2f} [{st['source']}]"
                + ("; KILL SWITCH TRIPPED" if st["tripped"] else ""))
            for n, ls in st["lines"].items():
                out(f"line {n}: today ${ls['today']:.2f}/{ls['daily_cap']:g}, total ${ls['total']:.2f}/"
                    f"{ls['total_cap']:g}")
        except ExpError as e:
            failed.append(f"budget check ({e})")
    if failed:
        raise ExpError("reap incomplete: " + "; ".join(failed))
    return 0


def trip_killswitch(ctx, reason):
    """Block launches (marker), then terminate every tagged instance. A failed marker write or a failing region
    does not stop the sweep; failures are raised at the end."""
    failed = []
    try:
        s3_put_text(ctx, "control/KILLSWITCH", json.dumps({"tripped_at": iso(time.time()), "reason": reason}))
    except AwsError as e:
        failed.append(f"marker write ({e.code}): launches are NOT blocked")
    n = 0
    for region in ctx.regions:
        try:
            n += terminate(ctx, find_instances(ctx, states="pending,running,stopping,stopped", regions=[region]))
        except AwsError as e:
            failed.append(f"{region} ({e.code})")
    out(f"kill switch tripped ({reason}); terminated {n} instance(s)" + ("" if failed else "; launches are blocked"))
    if failed:
        raise ExpError("kill switch incomplete: " + ", ".join(failed) + "; re-run `aws-exp killswitch trip`")
    return n


def cmd_killswitch(ctx, a):
    ctx.account  # every action reads or changes this account's marker and instances only
    if a.action == "status":
        m = killswitch_marker(ctx)
        out("kill switch: " + (f"TRIPPED {json.dumps(m)}" if m else "armed (not tripped)"))
    elif a.action == "check":
        st = budget_check(ctx)
        out(f"budget: ${st['total']:.2f} of ${st['limit']:.2f} (trips at ${st['threshold']:.2f}) [{st['source']}]"
            + ("; TRIPPED" if st["tripped"] else "; ok"))
    elif a.action == "trip":
        trip_killswitch(ctx, a.reason or "manual trip")
    elif a.action == "reset":
        if not approvals.enabled():
            raise ExpError("refusing killswitch reset: " + approvals.DISABLED_MSG + ". The owner can delete "
                           f"s3://{ctx.bucket}/control/KILLSWITCH with the owner's own AWS login.")
        if not a.approval:
            aid = approvals.new_id("ks-reset")
            body = approvals.request_body("killswitch-reset")
            raise ExpError("only the owner can reopen launches after the budget stop. Ask him with this exact line "
                           "(it raises his approval card; never ask anyone else to approve it):\n  "
                           f"{approvals.owner_command(aid, body)}\nthen run: aws-exp killswitch reset --approval {aid}")
        try:
            approvals.read(a.approval, "killswitch-reset")
        except approvals.ApprovalError as e:
            raise ExpError(f"--approval {a.approval}: {e}")
        if w := approvals.trust_warning():
            warn(w)
        marker = killswitch_marker(ctx)
        if not marker:
            out("kill switch is not tripped; nothing to reset (the approval was not used)")
            return 0
        if approval_used(ctx, a.approval):
            raise ExpError(f"approval {a.approval} was already used; each owner approval is good for one action")
        # Same order as launch: act first, claim after, so a failed delete never burns the approval.
        p = ctx.aws.run("s3", "rm", ctx.s3("control/KILLSWITCH"), "--only-show-errors", region=ctx.home)
        if p.returncode:
            if re.search(r"AccessDenied|\(403\)|Forbidden", p.stderr or ""):
                raise ExpError("this key may not delete control/KILLSWITCH (the owner-only reference policy: "
                               "`aws-exp policy`). The owner deletes it with the owner's own AWS login (S3 console, or "
                               f"`aws s3 rm s3://{ctx.bucket}/control/KILLSWITCH` from the owner's machine); approval "
                               f"{a.approval} was not used")
            raise ExpError(f"could not delete control/KILLSWITCH: {redact((p.stderr or '').strip())}")
        try:
            claim_approval(ctx, a.approval)
        except ExpError as e:  # lost the claim (or could not record it): put the stop back
            try:
                s3_put_text(ctx, "control/KILLSWITCH", json.dumps(marker))
            except AwsError as pe:
                raise ExpError(f"{e}; and could NOT restore control/KILLSWITCH ({pe.code}): launches are open, "
                               "run `aws-exp killswitch trip` now")
            raise ExpError(f"{e}; control/KILLSWITCH restored, launches stay blocked")
        out(f"kill switch reset with owner approval {a.approval}; launches allowed")
    return 0


# ---------------------------------------------------------------- doctor (setup is verify-only)

QUOTAS = {"L-34B43A08": ("Standard (C/M/R/T) Spot vCPUs", "standard_spot_vcpus"),
          "L-3819A6DF": ("G and VT Spot vCPUs", "gpu_spot_vcpus")}


def quota_report(ctx):
    for code, (label, cfg_key) in QUOTAS.items():
        try:
            v = ctx.aws("service-quotas", "get-service-quota", "--service-code", "ec2", "--quota-code", code,
                        region=ctx.cfg.get("region") if ctx.cfg.get("region") != "cheapest" else ctx.home)
            val = v["Quota"]["Value"]
            out(f"  {label}: {val:g}" + ("  <- low; only the owner can ask AWS for more" if val < 8 else ""))
        except AwsError as e:
            known = ctx.cfg.get(cfg_key)
            out(f"  {label}: unknown ({e.code or 'error'}; the key has no servicequotas:GetServiceQuota)"
                + (f"; config.toml {cfg_key} = {known:g}" if known is not None else ""))


def launch_dry_run(ctx, itype="t3.micro"):
    """ec2 run-instances --dry-run with the real tag, instance profile and Spot options: checks the IAM side of a
    launch (tag condition, PassRole, Spot) without starting anything. Quota is not checked by a dry run."""
    region = ctx.cfg.get("region") if ctx.cfg.get("region") != "cheapest" else ctx.home
    ami, _ = resolve_ami(ctx, region, False)
    tags = ctx.tags + [{"Key": "Name", "Value": f"{ctx.p}:doctor"}]
    p = ctx.aws.run("ec2", "run-instances", "--dry-run", "--image-id", ami, "--instance-type", itype,
                    "--count", "1", "--iam-instance-profile", f"Name={ctx.instance_profile}",
                    "--instance-market-options", json.dumps({"MarketType": "spot", "SpotOptions": {
                        "SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate"}}),
                    "--instance-initiated-shutdown-behavior", "terminate",
                    "--tag-specifications", json.dumps([{"ResourceType": rt, "Tags": tags}
                                                        for rt in ("instance", "volume", "spot-instances-request")]),
                    region=region)
    if "DryRunOperation" in p.stderr:
        return "a dry run does not cover quota or the one-time Spot service-linked role"
    raise AwsError(["ec2", "run-instances"], redact(p.stderr.strip()) or "dry run unexpectedly succeeded")


def cmd_doctor(ctx, a):
    """Verify the existing account resources. Creates nothing (the runner key cannot create IAM, budgets,
    security groups, key pairs, EventBridge schedules or Lambdas, and aws-exp never tries)."""
    ok = True
    p = ctx.aws.run("--version")
    out(f"aws cli: {(p.stdout or p.stderr).strip() or 'missing'}")
    prof = os.environ.get("AWS_PROFILE") or ("env keys" if os.environ.get("AWS_ACCESS_KEY_ID")
                                             else ctx.cfg.get("profile") or "default")
    try:
        out(f"account: {ctx.account} (credentials ok, profile {prof})")
    except ExpError as e:
        out(f"credentials: FAILED - {e}")
        return 1
    region = ctx.cfg.get("region") if ctx.cfg.get("region") != "cheapest" else ctx.home
    probe = f"jobs/.doctor-probe-{uuid.uuid4().hex[:8]}"  # jobs/: the runner key may not delete under control/

    def s3_rw():
        s3_put_text(ctx, probe, "ok")
        if (s3_get_text(ctx, probe) or "").strip() != "ok":
            raise ExpError("wrote a probe object but could not read it back")
        ctx.aws.ok("s3", "rm", ctx.s3(probe), "--only-show-errors", region=ctx.home, ignore={"AccessDenied", "403"})

    def budget():
        st = budget_check(ctx, trip=False)
        if not st["source"].startswith("AWS Budgets"):
            raise ExpError(st["source"])
        return f"${st['actual']:.2f} of ${st['limit']:g} this month"

    def default_sg():
        g = ctx.aws("ec2", "describe-security-groups", "--group-names", "default", region=region)
        return g["SecurityGroups"][0]["GroupId"]

    checks = [
        (f"bucket {ctx.bucket}", lambda: ctx.aws("s3api", "head-bucket", "--bucket", ctx.bucket, region=ctx.home)
         and None),
        ("bucket read/write", s3_rw),
        (f"budget {ctx.cfg.get('budget_name', ctx.p)}", budget),
        (f"default security group ({region})", default_sg),
        (f"launch permission (dry run: Spot, tag {ctx.tag}={ctx.tag_value}, profile {ctx.instance_profile})",
         lambda: launch_dry_run(ctx)),
    ]
    for label, fn in checks:
        try:
            detail = fn()
            out(f"{label}: ok" + (f" ({detail})" if detail else ""))
        except ExpError as e:
            ok = False
            out(f"{label}: FAILED ({getattr(e, 'code', '') or e})")
    out("kill switch: " + ("TRIPPED" if killswitch_marker(ctx) else "armed"))
    state, detail = approvals.sudo_posture()
    if not approvals.enabled():
        out(f"owner approvals: OFF - {approvals.DISABLED_MSG} (sudo: {detail} [{state}])")
    else:
        out(f"owner approvals: {'REFUSED - ' if state == 'nopasswd-all' else 'on - '}{detail} [{state}]"
            + (" (README: Owner approvals and sudo)" if state == "nopasswd-all" else ""))
    last = alerts.last_reap_ok()
    out("reap heartbeat: " + (f"last good reap {iso(last)}" if last else "no good reap recorded on this machine"))
    quota_report(ctx)
    return 0 if ok else 1


def cmd_setup(ctx, a):
    out("setup creates nothing: the bucket, instance profile, budget and default security group already exist "
        "and the runner key may not create them. Verifying instead.")
    return cmd_doctor(ctx, a)


def operator_policies(cfg):
    """Reference IAM policy for the runner key: exactly the calls aws-exp makes, nothing that creates IAM,
    budgets, security groups, key pairs, schedules or Lambdas. The real policy is managed by Chief Of Staff;
    `aws-exp policy` prints this to compare or to request a missing permission."""
    tag, val = cfg.get("tag_key", "project"), cfg.get("tag_value", "printpilot-exp")
    p = cfg.get("name_prefix", "printpilot-exp")
    b = cfg.get("bucket") or f"{p}-*"
    prof = cfg.get("instance_profile") or f"{p}-instance"
    types = sorted({t for v in cfg.get("types", {}).values() for t in v})
    tagged = [f"arn:aws:ec2:*:*:{r}/*" for r in ("instance", "volume", "spot-instances-request")]
    # Launch limits IAM itself can hold (a bot calling `aws ec2 run-instances` directly skips aws-exp): region,
    # instance type and root volume size. Spot price, instance count and vCPUs cannot be limited in IAM.
    regions = sorted({*cfg.get("candidate_regions", []), *([cfg["region"]] if cfg.get("region", "cheapest")
                                                             != "cheapest" else [])} or {"us-east-1"})
    disk_cap = int(min(float(cfg.get("max_disk_gb") or CEILINGS["max_disk_gb"]), CEILINGS["max_disk_gb"]))
    in_regions = {"aws:RequestedRegion": regions}
    runtime = [
        {"Sid": "Identity", "Effect": "Allow", "Action": "sts:GetCallerIdentity", "Resource": "*"},
        {"Sid": "Read", "Effect": "Allow", "Resource": "*", "Action": [
            "ec2:DescribeInstances", "ec2:DescribeImages", "ec2:DescribeSpotPriceHistory",
            "ec2:DescribeSecurityGroups", "servicequotas:GetServiceQuota", "ce:GetCostAndUsage"]},
        {"Sid": "RunSpotAllowedTypes", "Effect": "Allow", "Action": "ec2:RunInstances",
         "Resource": "arn:aws:ec2:*:*:instance/*", "Condition": {
             "StringEquals": {f"aws:RequestTag/{tag}": val, "ec2:InstanceMarketType": "spot",
                              "ec2:InstanceType": types, **in_regions}}},
        {"Sid": "RunTaggedVolumesUpToDiskCap", "Effect": "Allow", "Action": "ec2:RunInstances",
         "Resource": tagged[1], "Condition": {
             "StringEquals": {f"aws:RequestTag/{tag}": val, **in_regions},
             "NumericLessThanEquals": {"ec2:VolumeSize": disk_cap}}},
        {"Sid": "RunTaggedSpotRequests", "Effect": "Allow", "Action": "ec2:RunInstances",
         "Resource": tagged[2], "Condition": {"StringEquals": {f"aws:RequestTag/{tag}": val, **in_regions}}},
        {"Sid": "RunSupporting", "Effect": "Allow", "Action": "ec2:RunInstances", "Resource": [
            "arn:aws:ec2:*::image/*", "arn:aws:ec2:*:*:subnet/*", "arn:aws:ec2:*:*:network-interface/*",
            "arn:aws:ec2:*:*:security-group/*"], "Condition": {"StringEquals": in_regions}},
        # Explicit denies: hold even if another policy on the key allows more.
        {"Sid": "DenyRunOutsideRegions", "Effect": "Deny", "Action": "ec2:RunInstances", "Resource": "*",
         "Condition": {"StringNotEquals": in_regions}},
        {"Sid": "DenyOtherInstanceTypes", "Effect": "Deny", "Action": "ec2:RunInstances",
         "Resource": tagged[0], "Condition": {"StringNotEquals": {"ec2:InstanceType": types}}},
        {"Sid": "DenyVolumesAboveDiskCap", "Effect": "Deny", "Action": "ec2:RunInstances",
         "Resource": tagged[1], "Condition": {"NumericGreaterThan": {"ec2:VolumeSize": disk_cap}}},
        {"Sid": "TagOnLaunch", "Effect": "Allow", "Action": "ec2:CreateTags", "Resource": tagged,
         "Condition": {"StringEquals": {"ec2:CreateAction": "RunInstances"}}},
        {"Sid": "TerminateTaggedOnly", "Effect": "Allow", "Action": "ec2:TerminateInstances",
         "Resource": "arn:aws:ec2:*:*:instance/*", "Condition": {"StringEquals": {f"aws:ResourceTag/{tag}": val}}},
        {"Sid": "SpotServiceLinkedRole", "Effect": "Allow", "Action": "iam:CreateServiceLinkedRole",
         "Resource": "arn:aws:iam::*:role/aws-service-role/spot.amazonaws.com/AWSServiceRoleForEC2Spot",
         "Condition": {"StringEquals": {"iam:AWSServiceName": "spot.amazonaws.com"}}},
        {"Sid": "PassInstanceRole", "Effect": "Allow", "Action": "iam:PassRole",
         "Resource": f"arn:aws:iam::*:role/{prof}",
         "Condition": {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}}},
        {"Sid": "BucketList", "Effect": "Allow", "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
         "Resource": f"arn:aws:s3:::{b}"},
        # control/ holds the kill switch marker and the used-approval markers: the runner key may write them but
        # never delete them, so a bot holding the key cannot reopen launches or replay an approval. Resetting the
        # kill switch is the owner's own AWS login.
        {"Sid": "ObjectsRead", "Effect": "Allow", "Action": "s3:GetObject", "Resource": f"arn:aws:s3:::{b}/*"},
        {"Sid": "JobObjects", "Effect": "Allow", "Action": ["s3:PutObject", "s3:DeleteObject"],
         "Resource": f"arn:aws:s3:::{b}/jobs/*"},
        {"Sid": "ControlMarkersWriteOnly", "Effect": "Allow", "Action": "s3:PutObject", "Resource": [
            f"arn:aws:s3:::{b}/control/KILLSWITCH", f"arn:aws:s3:::{b}/control/LINE-*-PAUSED",
            f"arn:aws:s3:::{b}/control/approvals-used/*"]},
        {"Sid": "NeverDeleteControl", "Effect": "Deny",
         "Action": ["s3:DeleteObject", "s3:DeleteObjectVersion"], "Resource": f"arn:aws:s3:::{b}/control/*"},
        {"Sid": "BudgetRead", "Effect": "Allow", "Action": "budgets:ViewBudget",
         "Resource": f"arn:aws:budgets::*:budget/{cfg.get('budget_name', p)}"},
    ]
    return {"Version": "2012-10-17", "Statement": runtime}


def cmd_policy(ctx, a):
    out(json.dumps(operator_policies(ctx.cfg), indent=2))
    return 0


# ---------------------------------------------------------------- argparse

def build_parser():
    ap = argparse.ArgumentParser(prog="aws-exp", description="Run experiments on EC2 Spot (printpilot-exp).")
    sub = ap.add_subparsers(dest="command", required=True)

    s = sub.add_parser("launch", help="start a job on a Spot instance")
    s.add_argument("--job-dir", help="self-contained dir with run_job.sh (Railway runner contract)")
    s.add_argument("--repo", help="git URL to clone, or a local git repo path (committed files are uploaded); "
                                  "omit both --repo and --job-dir to run --cmd alone")
    s.add_argument("--ref", help="branch, tag or commit")
    s.add_argument("--cmd", help="shell command run in the checkout (default with --job-dir: bash run_job.sh)")
    s.add_argument("--type", default="cpu", help="instance class from config (cpu-small, cpu, cpu-big, gpu, "
                                                  "gpu-big) or an EC2 type")
    s.add_argument("--region", help="region or 'cheapest' (default from config)")
    s.add_argument("--max-hours", type=float, help="hard limit; the instance terminates at this point")
    s.add_argument("--disk", type=int, help="root volume GB (default 40, at most max_disk_gb = 200; counted "
                                            "in the worst case)")
    s.add_argument("--nprocs", help="NPROCS for the job (default: all vCPUs)")
    s.add_argument("--python", action="store_true", help="provision Python 3.13 via uv with requirements.txt "
                                                         "or the Railway-image pins")
    s.add_argument("--env", action="append", metavar="NAME=VALUE", help="extra env for the job (no secrets)")
    s.add_argument("--allow-secret-env", action="store_true")
    s.add_argument("--max-price", type=float, help="lower the Spot max price USD/h (it is always at most "
                                                   "min(on-demand, what the cost cap allows per hour))")
    s.add_argument("--ami", help="override the AMI id")
    s.add_argument("--name", help="job name prefix")
    s.add_argument("--approval", "--allow-cost", dest="approval", metavar="ID",
                   help="an owner approval (approvals.py) for a job above max_job_usd; without one such a job is "
                        "refused and aws-exp prints the line that asks the owner")
    s.add_argument("--step-down", action="store_true",
                   help="if the Spot vCPU quota (standard_spot_vcpus, shared by all teams) has no room for --type "
                        "now, launch the biggest smaller cpu class that fits (same per-job cap) instead of waiting")
    s.add_argument("--quota-wait-min", type=float, metavar="MIN",
                   help="when the vCPU quota or max_running is full, wait up to MIN minutes for a free slot "
                        f"(default quota_wait_min in config, else {DEFAULT_QUOTA_WAIT_MIN}; 0 = do not wait). "
                        f"Nothing launched in time exits {EX_TEMPFAIL}: re-run later")
    s.add_argument("--wait", action="store_true", help="stream the log, wait, then fetch results")
    s.add_argument("--out", help="with --wait: results dir (default JOB_DIR/_aws_out or ./JOB_ID)")
    s.add_argument("--dry-run", action="store_true", help="price the job and print the plan only")
    s.add_argument("--line", metavar="NAME", help="budget line the job is charged to (known: "
                   + ", ".join(sorted(LINES)) + "); default = the shared monthly budget")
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

    s = sub.add_parser("reap", help="terminate instances past their deadline, then the budget check (cron-safe)")
    s.add_argument("--grace-min", type=int, default=MAX_REAP_GRACE_MIN,
                   help=f"minutes past a deadline before reaping (0..{MAX_REAP_GRACE_MIN})")
    s.add_argument("--no-budget", action="store_true", help="skip the budget kill switch check")
    s.set_defaults(fn=cmd_reap)

    s = sub.add_parser("reap-heartbeat", help="exit 1 and alert if no reap succeeded recently (cron/routine check)")
    s.add_argument("--max-age-min", type=float, default=DEFAULT_HEARTBEAT_MAX_AGE_MIN,
                   help=f"minutes since the last good reap before it counts as stale "
                        f"(default {DEFAULT_HEARTBEAT_MAX_AGE_MIN})")
    s.set_defaults(fn=cmd_reap_heartbeat, needs_ctx=False)

    s = sub.add_parser("killswitch", help="budget kill switch: status | check | trip | reset")
    s.add_argument("action", choices=["status", "check", "trip", "reset"])
    s.add_argument("--reason")
    s.add_argument("--approval", metavar="ID", help="reset: the owner's approval (only the owner may reset)")
    s.set_defaults(fn=cmd_killswitch)

    s = sub.add_parser("line", help="budget lines: status | check | reset NAME (owner approval)")
    s.add_argument("action", choices=["status", "check", "reset"])
    s.add_argument("name", nargs="?", help="line name (all lines for status/check)")
    s.add_argument("--approval", metavar="ID", help="reset: the owner's approval (only the owner may reopen a line)")
    s.set_defaults(fn=cmd_line)

    sub.add_parser("setup", help="verify only (creates nothing): same as doctor").set_defaults(fn=cmd_setup)
    sub.add_parser("doctor", help="verify credentials, bucket, budget, launch permission, quotas"
                   ).set_defaults(fn=cmd_doctor)
    sub.add_parser("policy", help="print the reference IAM policy for the runner key").set_defaults(fn=cmd_policy)
    return ap


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    is_reap = bool(argv) and argv[0] == "reap"
    try:
        a = build_parser().parse_args(argv)
    except SystemExit as e:
        if is_reap and e.code not in (0, None):  # a cron line argparse rejects never reaps: alert
            reap_setup_failed(f"reap arguments rejected (exit {e.code}): {' '.join(argv)[:120]}")
        raise
    if is_reap:
        return _main_reap(a)
    try:
        if not getattr(a, "needs_ctx", True):
            return a.fn(a) or 0
        return a.fn(Ctx(), a) or 0
    except ExpError as e:
        warn(str(e))
        return e.rc
    except KeyboardInterrupt:
        return 130


def _main_reap(a):
    """reap from cron: every failure alerts, including config load and Ctx() before cmd_reap runs."""
    try:
        ctx = Ctx()
    except Exception as e:
        failure = str(e) if isinstance(e, ExpError) else f"{type(e).__name__}: {e}"
        warn(f"reap could not start: {redact(failure)}")
        reap_setup_failed(f"reap could not start: {failure}")
        return e.rc if isinstance(e, ExpError) else 1
    try:
        return a.fn(ctx, a) or 0
    except Exception as e:
        if not getattr(e, "reap_alerted", False):
            reap_setup_failed(f"{type(e).__name__}: {e}")
        warn(str(e) if isinstance(e, ExpError) else f"reap failed: {type(e).__name__}: {e}")
        return e.rc if isinstance(e, ExpError) else 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())

"""Follow-up review (Dec 4 2026, bo-runs/aws-exp-fix/review.log): P2.1 approval trust and the root-owned helper,
P2.2 control/ markers the runner key cannot delete, P2.3 the launch lock and atomic approval claim, and the cheap
P3s (token decode error, jobs.json temp race, --grace-min clamp, approval upper bounds)."""
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
import threading
import time

import pytest
from aws_exp import alerts, approvals, cli
from awsexp_testlib import write_approval


def iso_in(hours):
    return cli.iso(time.time() + hours * 3600)


NOPASSWD_ALL = (0, "User bot may run the following commands on host:\n    (ALL : ALL) ALL\n    (ALL) NOPASSWD: ALL\n")


# ---------------------------------------------------------------- P2.3: launch lock, atomic claim, lag guard

def test_claim_is_one_conditional_put(fake):
    ctx = cli.Ctx()
    cli.claim_approval(ctx, "cost-c1")
    (call,) = fake.ran("s3api", "put-object")
    assert call[call.index("--if-none-match") + 1] == "*"
    assert call[call.index("--key") + 1] == "control/approvals-used/cost-c1"
    assert not fake.ran("s3api", "head-object")  # no check-then-put window
    with pytest.raises(cli.ExpError, match="already used"):
        cli.claim_approval(ctx, "cost-c1")


def test_claim_conflict_and_other_errors_fail_closed(fake):
    ctx = cli.Ctx()
    fake.fail["s3api put-object"] = "An error occurred (ConditionalRequestConflict) when calling PutObject: busy"
    with pytest.raises(cli.ExpError, match="already used"):
        cli.claim_approval(ctx, "cost-c2")
    fake.fail["s3api put-object"] = "An error occurred (AccessDenied) when calling PutObject: no"
    with pytest.raises(cli.ExpError, match="cannot mark approval cost-c2 used"):
        cli.claim_approval(ctx, "cost-c2")


def _hold_lock():
    d = alerts.state_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(d / "launch.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def test_launch_waits_for_the_lock_then_fails_closed(fake, run_cli, job_dir, monkeypatch):
    monkeypatch.setattr(cli, "LAUNCH_LOCK_TIMEOUT", 0.3)
    write_approval("cost-lk", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    fd = _hold_lock()
    try:
        rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "16",
                               "--approval", "cost-lk")
    finally:
        os.close(fd)
    assert rc == 2 and "launch lock" in err
    assert not fake.ran("ec2", "run-instances")
    assert not fake.ran("budgets", "describe-budget")  # the budget check runs under the lock
    assert "control/approvals-used/cost-lk" not in fake.objects
    assert not [k for k in fake.objects if k.endswith("in.tar.gz")]  # uploaded source removed again
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "16",
                           "--approval", "cost-lk")
    assert rc == 0, err  # lock free: the same approval still works


def test_concurrent_launches_share_no_approval(fake, run_cli, job_dir, monkeypatch):
    """Two launches race on one approval: the second blocks on the lock, then finds the approval used (the first
    claims it right after its run-instances, still under the lock)."""
    write_approval("cost-race", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    order = []
    real_claim = cli.claim_approval
    gate = threading.Event()

    def slow_claim(ctx, aid):
        real_claim(ctx, aid)
        order.append("claimed")
        gate.wait(2)

    monkeypatch.setattr(cli, "claim_approval", slow_claim)
    argv = ["launch", "--job-dir", str(job_dir), "--type", "cpu", "--max-hours", "16", "--approval", "cost-race"]
    results = []
    t = threading.Thread(target=lambda: results.append(cli.main(argv)))
    t.start()
    while not order:
        time.sleep(0.01)
    t2 = threading.Thread(target=lambda: results.append(cli.main(argv)))
    t2.start()
    time.sleep(0.3)
    assert len(fake.ran("ec2", "run-instances")) == 1 and len(results) == 0  # second waits on the lock
    gate.set()
    t.join(5)
    t2.join(5)
    assert sorted(results) == [0, 2]
    assert len(fake.ran("ec2", "run-instances")) == 1


def test_recent_local_launch_counts_while_describe_lags(fake, run_cli, job_dir, monkeypatch):
    for j in ("a", "b", "c"):
        fake.add_instance(f"exp-{j}")
    alerts.record_launch("exp-just-now", "bot", time.time() + 3 * 3600, itype="c7a.4xlarge")
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "1")
    assert rc == cli.EX_TEMPFAIL and "4 printpilot-exp instances already running" in err  # waits, never fails
    assert not fake.ran("ec2", "run-instances")


def test_lagging_rows_skip_visible_and_old_launches(monkeypatch):
    now = time.time()
    alerts.record_launch("exp-new", "bot", now + 3600, itype="t3.micro")
    alerts.record_launch("exp-seen", "bot", now + 3600)
    jobs = json.loads((alerts.state_dir() / "jobs.json").read_text())
    jobs["exp-old"] = {"owner": "bot", "deadline": now + 3600, "launched": now - 3600, "type": ""}
    (alerts.state_dir() / "jobs.json").write_text(json.dumps(jobs))
    rows = cli.lagging_rows([{"job": "exp-seen"}], now=now)
    assert [r["job"] for r in rows] == ["exp-new"] and rows[0]["type"] == "t3.micro"


def test_lagging_job_adds_remaining_worst_case(fake):
    ctx = cli.Ctx()
    alerts.record_launch("exp-lag", "bot", time.time() + 2 * 3600)
    rows = cli.lagging_rows([])
    worst = cli.remaining_worst(ctx, rows)
    assert worst >= 1.0 * 2.5 - 0.01  # unpriced $1/h x (2 h + 0.5 h pad), no job.json yet


def test_unusable_state_dir_fails_closed(fake, run_cli, job_dir, monkeypatch, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    alerts.set_state_dir_for_tests(blocker / "state")
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "1")
    assert rc == 2 and "cannot open the launch lock" in err
    assert not fake.ran("ec2", "run-instances")


# ---------------------------------------------------------------- P2.2: control/ is write-only for the runner key

def _statements(cfg=None):
    import tomllib
    cfg = cfg or tomllib.loads((cli.ROOT / "config.toml").read_text())
    return cli.operator_policies(cfg)["Statement"]


def _allows(stmts, action, resource_suffix):
    hits = []
    for s in stmts:
        acts = [s["Action"]] if isinstance(s["Action"], str) else s["Action"]
        res = [s["Resource"]] if isinstance(s["Resource"], str) else s["Resource"]
        if action in acts and any(r.endswith(resource_suffix) for r in res):
            hits.append(s["Effect"])
    return hits


def test_policy_never_lets_the_runner_delete_control_markers():
    st = _statements()
    assert "Allow" not in _allows(st, "s3:DeleteObject", "/control/*")
    assert "Deny" in _allows(st, "s3:DeleteObject", "/control/*")
    assert "Allow" in _allows(st, "s3:PutObject", "/control/KILLSWITCH")
    assert "Allow" in _allows(st, "s3:PutObject", "/control/approvals-used/*")
    assert "Allow" in _allows(st, "s3:DeleteObject", "/jobs/*")  # failed-launch cleanup of in.tar.gz
    for s in st:  # nothing grants a delete on the whole bucket any more
        acts = [s["Action"]] if isinstance(s["Action"], str) else s["Action"]
        if s["Effect"] == "Allow" and "s3:DeleteObject" in acts:
            assert s["Resource"].endswith("/jobs/*")


def test_vendored_policy_file_matches_the_code():
    import tomllib
    cfg = tomllib.loads((cli.ROOT / "config.toml").read_text())
    assert json.loads((cli.ROOT / "iam" / "operator-policy.json").read_text()) == cli.operator_policies(cfg)


def test_reset_with_owner_only_policy_points_at_the_owner_login(fake, run_cli):
    fake.objects["control/KILLSWITCH"] = json.dumps({"reason": "budget"})
    fake.deny_delete = ["control/"]
    write_approval("ks-reset-2", {"action": "killswitch-reset", "expires": iso_in(2)})
    rc, _out, err = run_cli("killswitch", "reset", "--approval", "ks-reset-2")
    assert rc == 2 and "owner's own AWS login" in err and "control/KILLSWITCH" in err
    assert "control/KILLSWITCH" in fake.objects
    assert "was not used" in err and "control/approvals-used/ks-reset-2" not in fake.objects  # delete first


def test_failed_launch_under_owner_only_policy_does_not_burn_the_approval(fake, run_cli, job_dir):
    """Review 2 P2 #5: the claim comes after run_spot, so a failed launch never needs a delete under control/."""
    fake.deny_delete = ["control/"]
    write_approval("cost-kept", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    fake.fail["ec2 run-instances"] = "An error occurred (UnauthorizedOperation) when calling RunInstances: no"
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "16",
                           "--approval", "cost-kept")
    assert rc == 2 and "stays used" not in err
    assert "control/approvals-used/cost-kept" not in fake.objects
    del fake.fail["ec2 run-instances"]
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "16",
                           "--approval", "cost-kept")
    assert rc == 0, err
    assert "control/approvals-used/cost-kept" in fake.objects


def test_doctor_probe_is_not_under_control():
    src = (cli.HERE / "cli.py").read_text()
    assert 'probe = f"jobs/.doctor-probe-' in src


# ---------------------------------------------------------------- P2.1: sudo posture and approval trust

@pytest.mark.parametrize("listing, state", [
    (NOPASSWD_ALL, "nopasswd-all"),
    ((0, "    (ALL : ALL) SETENV: NOPASSWD: ALL\n"), "nopasswd-all"),
    ((0, "    (root) NOPASSWD: /usr/local/sbin/aws-exp-approve\n"), "restricted"),
    ((1, "sudo: a password is required\n"), "password-required"),
    ((1, "Sorry, user bot may not run sudo on host.\n"), "no-sudo"),
    ((None, "No such file"), "unknown"),
])
def test_sudo_posture(monkeypatch, listing, state):
    monkeypatch.setattr(approvals, "_sudo_list", lambda: listing)
    assert approvals.sudo_posture()[0] == state


def test_approval_refused_when_approvals_are_forgeable(fake, run_cli, job_dir, monkeypatch):
    """Even with the flag on, passwordless sudo for everything coming back refuses the approval (no launch)."""
    monkeypatch.setattr(approvals, "_sudo_list", lambda: NOPASSWD_ALL)
    write_approval("cost-w", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "16",
                           "--approval", "cost-w")
    assert rc == 2 and "passwordless sudo" in err
    assert not fake.ran("ec2", "run-instances")


def test_strict_mode_refuses_approvals_while_sudo_is_open(monkeypatch):
    write_approval("cost-s", {"action": "launch", "max_usd": 9, "max_hours": 4, "expires": iso_in(2)})
    monkeypatch.setattr(approvals, "_sudo_list", lambda: NOPASSWD_ALL)
    monkeypatch.setattr(approvals, "REQUIRE_SUDO_SEPARATION", False)
    with pytest.raises(approvals.ApprovalError, match="separate Unix user"):  # today: off (fail closed)
        approvals.read("cost-s", "launch")
    monkeypatch.setattr(approvals, "REQUIRE_SUDO_SEPARATION", True)
    with pytest.raises(approvals.ApprovalError, match="passwordless sudo"):
        approvals.read("cost-s", "launch")
    monkeypatch.setattr(approvals, "_sudo_list", lambda: (1, "sudo: a password is required\n"))
    assert approvals.read("cost-s", "launch")


@pytest.mark.parametrize("body, why", [
    ({"action": "launch", "max_usd": 50, "max_hours": 4}, "max_usd 50 is above"),
    ({"action": "launch", "max_usd": 9, "max_hours": 30}, "max_hours 30 is above"),
])
def test_approval_upper_bounds(body, why):
    write_approval("cost-ub", {**body, "expires": iso_in(2)})
    with pytest.raises(approvals.ApprovalError, match=why):
        approvals.read("cost-ub", "launch")


# ---------------------------------------------------------------- P2.1: the root-owned helper (not installed)

@pytest.fixture
def helper(monkeypatch, tmp_path):
    mod = _fresh("aws_exp_approve_helper", cli.ROOT / "sbin" / "aws-exp-approve")
    monkeypatch.setattr(mod, "TRUST_TOP", approvals.TRUST_TOP)
    monkeypatch.setattr(mod, "APPROVAL_DIR", approvals.APPROVAL_DIR)
    monkeypatch.setattr(mod, "TRUSTED_UID", os.getuid())
    monkeypatch.setattr(mod, "LOG", tmp_path / "approvals.log")
    monkeypatch.setattr(mod, "_euid", os.getuid)
    return mod


def _fresh(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


def test_helper_limits_match_the_reader():
    """Unpatched copies: the helper duplicates the reader's limits (it must not import repo code as root)."""
    helper = _fresh("aws_exp_approve_fresh", cli.ROOT / "sbin" / "aws-exp-approve")
    prod = _fresh("aws_exp_approvals_fresh", cli.ROOT / "aws_exp" / "approvals.py")
    assert helper.MAX_USD == prod.MAX_USD and helper.MAX_HOURS == prod.MAX_HOURS
    assert helper.MAX_VALID_DAYS == prod.MAX_VALID_DAYS and helper.ACTIONS == prod.ACTIONS
    assert helper.ID_RE.pattern == prod.ID_RE.pattern
    assert helper.APPROVAL_DIR == prod.APPROVAL_DIR == helper.Path("/etc/bot-office/aws-exp/approvals")
    assert helper.TRUSTED_UID == prod.TRUSTED_UID == 0 and str(helper.TRUST_TOP) == str(prod.TRUST_TOP) == "/"
    assert prod.MAX_HOURS == cli.CEILINGS["hard_max_hours"]
    assert prod.MAX_USD == cli.CEILINGS["budget_usd"] * cli.CEILINGS["killswitch_pct"] / 100
    assert prod.REQUIRE_SUDO_SEPARATION is False  # flipped only after the owner narrows sudoers


def test_helper_shebang_isolates_python():
    first = (cli.ROOT / "sbin" / "aws-exp-approve").read_text().splitlines()[0]
    assert first == "#!/usr/bin/python3 -I"
    assert os.access(cli.ROOT / "sbin" / "aws-exp-approve", os.X_OK)


def test_helper_write_is_accepted_by_the_reader(helper, capsys):
    body = {"action": "launch", "max_usd": 12, "max_hours": 10, "type": "cpu", "expires": iso_in(24)}
    rc = helper.main(["write", "cost-h1"], stdin=io.StringIO(json.dumps(body)))
    assert rc == 0, capsys.readouterr().err
    p = approvals.APPROVAL_DIR / "cost-h1.json"
    assert oct(p.stat().st_mode & 0o777) == "0o644"
    assert approvals.read("cost-h1", "launch")["max_usd"] == 12
    log = [json.loads(x) for x in (helper.LOG).read_text().splitlines()]
    assert log[0]["id"] == "cost-h1"
    rc = helper.main(["write", "cost-h1"], stdin=io.StringIO(json.dumps(body)))
    assert rc == 3  # one approval per ID, never overwritten


@pytest.mark.parametrize("aid, body, why", [
    ("../x", {"action": "killswitch-reset"}, "bad approval id"),
    ("cost-h2", {"action": "launch", "max_usd": 60, "max_hours": 4}, "max_usd"),
    ("cost-h2", {"action": "launch", "max_usd": 9, "max_hours": 25}, "max_hours"),
    ("cost-h2", {"action": "launch", "max_usd": 9, "max_hours": 4, "extra": 1}, "unexpected fields"),
    ("cost-h2", {"action": "killswitch-reset", "max_usd": 9}, "unexpected fields"),
    ("cost-h2", {"action": "launch", "max_usd": 9, "max_hours": 4, "type": "$(id)"}, "type must be"),
    ("cost-h2", {"action": "delete-all"}, "action must be"),
])
def test_helper_refuses_bad_input(helper, aid, body, why):
    body.setdefault("expires", iso_in(2))
    with pytest.raises(helper.Refused, match=why):
        helper.write(aid, json.dumps(body))
    assert not (approvals.APPROVAL_DIR / "cost-h2.json").exists()


def test_helper_refuses_long_or_naive_expiry(helper):
    base = {"action": "killswitch-reset"}
    with pytest.raises(helper.Refused, match="at most 14 days"):
        helper.write("ks-h3", json.dumps({**base, "expires": iso_in(15 * 24)}))
    with pytest.raises(helper.Refused, match="time zone"):
        helper.write("ks-h3", json.dumps({**base, "expires": "2030-01-01T00:00:00"}))


def test_helper_refuses_without_root_or_with_unsafe_dirs(helper, monkeypatch):
    body = json.dumps({"action": "killswitch-reset", "expires": iso_in(2)})
    monkeypatch.setattr(helper, "_euid", lambda: os.getuid() + 1)
    assert helper.main(["write", "ks-h4"], stdin=io.StringIO(body)) == 4
    monkeypatch.setattr(helper, "_euid", os.getuid)
    os.chmod(approvals.APPROVAL_DIR, 0o777)
    try:
        assert helper.main(["write", "ks-h4"], stdin=io.StringIO(body)) == 4
    finally:
        os.chmod(approvals.APPROVAL_DIR, 0o755)
    assert not (approvals.APPROVAL_DIR / "ks-h4.json").exists()


# ---------------------------------------------------------------- P3s

def test_non_utf8_token_file_does_not_mask_the_reap_error(fake, tmp_path):
    tok = tmp_path / "tok"
    tok.write_bytes(b"\xff\xfe\x00bad")
    os.chmod(tok, 0o600)
    res = alerts.send({"notify_token_file": str(tok), "notify_from": "Chief of Staff"}, ["X"], "hi")
    assert res["*"].startswith("not sent: notify_token_file unusable")


def test_concurrent_state_writes_do_not_collide():
    errors = []

    def writer(n):
        try:
            for i in range(30):
                alerts._save("jobs.json", {f"job-{n}-{i}": {"owner": "x", "deadline": time.time()}})
        except OSError as e:  # the old shared .jobs.json.tmp raised FileNotFoundError here
            errors.append(e)

    ts = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors
    assert json.loads((alerts.state_dir() / "jobs.json").read_text())
    assert not [p for p in alerts.state_dir().iterdir() if p.name.endswith(".tmp")]


def test_non_dict_state_file_is_ignored():
    alerts.state_dir().mkdir(parents=True, exist_ok=True)
    (alerts.state_dir() / "jobs.json").write_text("[1, 2]")
    alerts.record_launch("exp-x", "bot", time.time() + 60)
    assert "exp-x" in json.loads((alerts.state_dir() / "jobs.json").read_text())


@pytest.mark.parametrize("grace, reaped", [(120, True), (-30, True), (15, True)])
def test_grace_min_is_clamped(fake, run_cli, grace, reaped):
    fake.add_instance("exp-late", hours_left=-0.3)  # 18 min past its deadline
    rc, out, err = run_cli("reap", "--no-budget", "--grace-min", grace)
    assert rc == 0, err
    assert ("reaped 1 overdue" in out) is reaped
    assert ("clamped" in err) is (grace != 15)

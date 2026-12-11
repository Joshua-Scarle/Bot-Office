"""Second follow-up review (Dec 4 2026, bo-runs/aws-exp-fix/review2.log): P1 #1 approvals fail closed while bots
share a sudo user, P1 #2 IAM launch limits, P2 #3 fixed state dir, P2 #4 reap setup alerts and heartbeat, P2 #5
claim after launch, and the P3s (terminate failure, per-recipient alerts, finished lag rows). AWS is faked."""
import json
import os
import pwd
import time
from pathlib import Path

import pytest
from aws_exp import alerts, approvals, cli
from awsexp_testlib import write_approval


def iso_in(hours):
    return cli.iso(time.time() + hours * 3600)


LAUNCH_16H = ("launch", "--type", "cpu", "--max-hours", "16")


@pytest.fixture
def posts(monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "_post", lambda url, token, body: sent.append((url, token, body)))
    return sent


@pytest.fixture
def notify_cfg(fake, tmp_path):
    tok = tmp_path / "relay-token"
    tok.write_text("test-token-not-real\n")
    os.chmod(tok, 0o600)
    top = (f'notify_from = "Chief of Staff"\nnotify_token_file = "{tok}"\n'
           'notify_api_url = "http://127.0.0.1:9"\n')
    fake.config_path.write_text(top + fake.config_path.read_text())
    return tok


@pytest.fixture
def separation_off(monkeypatch):
    """Today's production setting: bots share the Unix user, which has passwordless sudo."""
    monkeypatch.setattr(approvals, "REQUIRE_SUDO_SEPARATION", False)


# ---------------------------------------------------------------- P1 #1: fail closed while approvals are forgeable

def test_launch_with_approval_is_refused_while_separation_is_off(fake, run_cli, job_dir, separation_off):
    write_approval("cost-off", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    rc, _out, err = run_cli(*LAUNCH_16H, "--job-dir", job_dir, "--approval", "cost-off")
    assert rc == 2 and approvals.DISABLED_MSG in err
    assert not fake.ran("ec2", "run-instances")
    assert "control/approvals-used/cost-off" not in fake.objects


def test_over_cap_launch_prints_no_owner_line_while_separation_is_off(fake, run_cli, job_dir, separation_off):
    rc, _out, err = run_cli(*LAUNCH_16H, "--job-dir", job_dir)
    assert rc == 2 and "$5 per-job cap" in err and approvals.DISABLED_MSG in err
    assert "sudo tee" not in err and "--approval" not in err
    assert not fake.ran("ec2", "run-instances")


def test_under_cap_launch_still_works_while_separation_is_off(fake, run_cli, job_dir, separation_off):
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "tiny", "--max-hours", "2")
    assert rc == 0, err


@pytest.mark.parametrize("extra", [(), ("--approval", "ks-off")])
def test_killswitch_reset_is_refused_while_separation_is_off(fake, run_cli, separation_off, extra):
    fake.objects["control/KILLSWITCH"] = json.dumps({"reason": "budget"})
    write_approval("ks-off", {"action": "killswitch-reset", "expires": iso_in(2)})
    rc, _out, err = run_cli("killswitch", "reset", *extra)
    assert rc == 2 and approvals.DISABLED_MSG in err and "sudo tee" not in err
    assert "control/KILLSWITCH" in fake.objects
    assert not fake.ran("s3", "rm") and "control/approvals-used/ks-off" not in fake.objects


def test_read_refuses_every_approval_while_separation_is_off(separation_off):
    write_approval("cost-r", {"action": "launch", "max_usd": 9, "max_hours": 4, "expires": iso_in(2)})
    with pytest.raises(approvals.ApprovalError, match="separate Unix user without sudo"):
        approvals.read("cost-r", "launch")


def test_flipping_the_flag_turns_approvals_back_on(fake, run_cli, job_dir, monkeypatch):
    monkeypatch.setattr(approvals, "REQUIRE_SUDO_SEPARATION", True)  # after separation; posture "no sudo"
    write_approval("cost-on", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    rc, _out, err = run_cli(*LAUNCH_16H, "--job-dir", job_dir, "--approval", "cost-on")
    assert rc == 0, err


def test_doctor_says_approvals_are_off(fake, run_cli, separation_off, monkeypatch):
    monkeypatch.setattr(cli, "launch_dry_run", lambda ctx, itype="t3.micro": None)
    monkeypatch.setattr(cli, "quota_report", lambda ctx: None)
    fake.run_orig = fake.run

    def run(*args, **k):
        if [str(x) for x in args[:2]] in (["--version"], ["s3api", "head-bucket"],
                                          ["ec2", "describe-security-groups"]):
            return type("P", (), {"returncode": 0, "stdout": '{"SecurityGroups":[{"GroupId":"sg-1"}]}',
                                  "stderr": ""})()
        return fake.run_orig(*args, **k)
    monkeypatch.setattr(fake, "run", run)
    _rc, out, _err = run_cli("doctor")
    assert "owner approvals: OFF" in out and approvals.DISABLED_MSG in out


def test_production_flag_is_off():
    src = (cli.HERE / "approvals.py").read_text()
    assert "\nREQUIRE_SUDO_SEPARATION = False\n" in src


# ---------------------------------------------------------------- P1 #2: IAM limits disk, types and region

def _policy():
    return json.loads((cli.ROOT / "iam" / "operator-policy.json").read_text())["Statement"]


def _sid(sid):
    return next(s for s in _policy() if s["Sid"] == sid)


def test_policy_caps_volume_size_at_the_disk_cap():
    allow = _sid("RunTaggedVolumesUpToDiskCap")
    assert allow["Resource"].endswith(":volume/*")
    assert allow["Condition"]["NumericLessThanEquals"]["ec2:VolumeSize"] == cli.CEILINGS["max_disk_gb"]
    deny = _sid("DenyVolumesAboveDiskCap")
    assert deny["Effect"] == "Deny" and deny["Condition"]["NumericGreaterThan"]["ec2:VolumeSize"] == 200
    for s in _policy():  # no other allow covers volumes without the size condition
        res = [s["Resource"]] if isinstance(s["Resource"], str) else s["Resource"]
        if s["Effect"] == "Allow" and s["Action"] == "ec2:RunInstances" and any(":volume/" in r for r in res):
            assert "ec2:VolumeSize" in s["Condition"].get("NumericLessThanEquals", {})


def test_policy_limits_instance_types_strictly():
    cond = _sid("RunSpotAllowedTypes")["Condition"]
    assert "StringEqualsIfExists" not in cond and "c7a.4xlarge" in cond["StringEquals"]["ec2:InstanceType"]
    assert _sid("DenyOtherInstanceTypes")["Condition"]["StringNotEquals"]["ec2:InstanceType"] == \
        cond["StringEquals"]["ec2:InstanceType"]


def test_policy_limits_region_on_every_run_allow():
    for s in _policy():
        if s["Action"] == "ec2:RunInstances" and s["Effect"] == "Allow":
            assert s["Condition"]["StringEquals"]["aws:RequestedRegion"] == ["us-east-1"], s["Sid"]
    assert _sid("DenyRunOutsideRegions")["Condition"]["StringNotEquals"]["aws:RequestedRegion"] == ["us-east-1"]


def test_policy_follows_lower_disk_cap_and_regions():
    st = cli.operator_policies({"max_disk_gb": 100, "region": "cheapest",
                                "candidate_regions": ["us-east-2", "us-east-1"], "types": {}})["Statement"]
    vol = next(s for s in st if s["Sid"] == "RunTaggedVolumesUpToDiskCap")
    assert vol["Condition"]["NumericLessThanEquals"]["ec2:VolumeSize"] == 100
    assert vol["Condition"]["StringEquals"]["aws:RequestedRegion"] == ["us-east-1", "us-east-2"]
    st = cli.operator_policies({"max_disk_gb": 999, "types": {}})["Statement"]  # never above the ceiling
    assert next(s for s in st if s["Sid"] == "DenyVolumesAboveDiskCap")["Condition"]["NumericGreaterThan"][
        "ec2:VolumeSize"] == 200


# ---------------------------------------------------------------- P2 #3: fixed state dir and lock path

def test_state_dir_ignores_home_and_env(monkeypatch, tmp_path):
    alerts.set_state_dir_for_tests(None)
    monkeypatch.setattr(alerts, "STATE_DIR", alerts._fixed_state_dir())
    monkeypatch.setenv("HOME", str(tmp_path / "other-home"))
    monkeypatch.setenv("AWS_EXP_STATE_DIR", str(tmp_path / "elsewhere"))
    want = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state" / "aws-exp"
    assert alerts._fixed_state_dir() == want and alerts.state_dir() == want


def test_only_the_test_hook_moves_the_state_dir(tmp_path, monkeypatch):
    alerts.set_state_dir_for_tests(tmp_path / "s1")
    assert alerts.state_dir() == tmp_path / "s1"
    with cli.launch_lock(timeout=1):
        assert (tmp_path / "s1" / "launch.lock").exists()
    src = (cli.HERE / "alerts.py").read_text()
    assert "AWS_EXP_STATE_DIR" not in src and "Path.home()" not in src and "environ.get(\"HOME" not in src


# ---------------------------------------------------------------- P2 #4: reap setup failures alert; heartbeat

@pytest.fixture
def alert_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(alerts, "reap_failed", lambda cfg, failure, **k: calls.append((cfg, failure)) or {})
    return calls


def test_reap_with_missing_config_alerts(monkeypatch, run_cli, alert_calls, tmp_path):
    monkeypatch.setenv("AWS_EXP_CONFIG", str(tmp_path / "missing.toml"))
    rc, _out, err = run_cli("reap")
    assert rc == 1 and "reap could not start" in err
    assert len(alert_calls) == 1 and "FileNotFoundError" in alert_calls[0][1]


def test_reap_with_invalid_config_alerts(fake, run_cli, alert_calls):
    fake.config_path.write_text("this is = = not toml")
    rc, _out, _err = run_cli("reap")
    assert rc == 1 and len(alert_calls) == 1 and "TOMLDecodeError" in alert_calls[0][1]


def test_reap_with_no_account_id_alerts(fake, run_cli, alert_calls, cfg_text):
    fake.config_path.write_text(cfg_text.replace('account_id = "123456789012"', 'account_id = ""'))
    rc, _out, _err = run_cli("reap")
    assert rc == 2 and len(alert_calls) == 1 and "no account_id" in alert_calls[0][1]


def test_reap_bad_arguments_alert(fake, alert_calls):
    with pytest.raises(SystemExit):
        cli.main(["reap", "--grace-min", "abc"])
    assert len(alert_calls) == 1 and "arguments rejected" in alert_calls[0][1]


def test_unexpected_reap_error_alerts_once_and_exits_nonzero(fake, run_cli, monkeypatch, notify_cfg, posts):
    monkeypatch.setattr(cli, "_reap", lambda ctx, a: (_ for _ in ()).throw(RuntimeError("boom")))
    rc, _out, err = run_cli("reap")
    assert rc == 1 and "boom" in err
    assert [b["to"] for _, _, b in posts] == ["Head of DevOps (Web)"]  # cmd_reap alerted; main did not repeat


def test_good_reap_writes_heartbeat(fake, run_cli):
    assert alerts.last_reap_ok() is None
    assert run_cli("reap")[0] == 0
    assert time.time() - alerts.last_reap_ok() < 60


def test_heartbeat_fresh_is_ok(fake, run_cli, alert_calls):
    alerts.reap_ok()
    rc, out, _err = run_cli("reap-heartbeat", "--max-age-min", "45")
    assert rc == 0 and "reap heartbeat ok" in out and not alert_calls
    assert not fake.calls  # no AWS call


def test_heartbeat_stale_exits_nonzero_and_alerts(fake, run_cli, notify_cfg, posts):
    alerts.reap_ok(now=time.time() - 50 * 60)
    rc, _out, err = run_cli("reap-heartbeat", "--max-age-min", "45")
    assert rc == 1 and "STALE" in err
    assert [b["to"] for _, _, b in posts] == ["Head of DevOps (Web)"]
    assert "heartbeat stale" in posts[0][2]["body"]
    assert run_cli("reap-heartbeat", "--max-age-min", "45")[0] == 1
    assert len(posts) == 1  # same streak: one line
    assert not fake.calls


def test_heartbeat_missing_is_stale_even_without_config(monkeypatch, run_cli, alert_calls, tmp_path):
    monkeypatch.setenv("AWS_EXP_CONFIG", str(tmp_path / "missing.toml"))
    rc, _out, err = run_cli("reap-heartbeat")
    assert rc == 1 and "no successful reap recorded" in err and len(alert_calls) == 1


# ---------------------------------------------------------------- P2 #5: claim after the launch succeeds

def test_slot_wait_expiry_does_not_burn_the_approval(fake, run_cli, job_dir):
    write_approval("cost-wait", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    fake.fail["ec2 run-instances"] = "An error occurred (MaxSpotInstanceCountExceeded) when calling RunInstances: x"
    rc, _out, _err = run_cli(*LAUNCH_16H, "--job-dir", job_dir, "--approval", "cost-wait")
    assert rc == cli.EX_TEMPFAIL
    assert "control/approvals-used/cost-wait" not in fake.objects
    del fake.fail["ec2 run-instances"]
    assert run_cli(*LAUNCH_16H, "--job-dir", job_dir, "--approval", "cost-wait")[0] == 0


def test_capacity_failure_does_not_burn_the_approval(fake, run_cli, job_dir):
    write_approval("cost-cap", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    fake.fail["ec2 run-instances"] = "An error occurred (InsufficientInstanceCapacity) when calling RunInstances: x"
    assert run_cli(*LAUNCH_16H, "--job-dir", job_dir, "--approval", "cost-cap")[0] == 2
    assert "control/approvals-used/cost-cap" not in fake.objects


def test_claim_is_after_run_instances(fake, run_cli, job_dir):
    write_approval("cost-ord", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    assert run_cli(*LAUNCH_16H, "--job-dir", job_dir, "--approval", "cost-ord")[0] == 0
    ops = [" ".join(c[:2]) for c in fake.calls]
    claim = next(i for i, c in enumerate(fake.calls) if c[:2] == ["s3api", "put-object"])
    assert ops.index("ec2 run-instances") < claim


def test_lost_claim_terminates_the_instance(fake, run_cli, job_dir, monkeypatch):
    """Another launch claimed the approval between the early check and the claim: this instance goes."""
    write_approval("cost-lost", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    monkeypatch.setattr(cli, "approval_used", lambda ctx, aid: False)
    fake.objects["control/approvals-used/cost-lost"] = "{}"
    rc, _out, err = run_cli(*LAUNCH_16H, "--job-dir", job_dir, "--approval", "cost-lost")
    assert rc == 2 and "already used" in err and "terminated" in err
    (term,) = fake.ran("ec2", "terminate-instances")
    assert term[3] in err  # instance id printed
    assert not [k for k in fake.objects if k.endswith("job.json")]


def test_used_approval_is_refused_before_any_launch(fake, run_cli, job_dir):
    write_approval("cost-pre", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    fake.objects["control/approvals-used/cost-pre"] = "{}"
    rc, _out, err = run_cli(*LAUNCH_16H, "--job-dir", job_dir, "--approval", "cost-pre")
    assert rc == 2 and "already used" in err and not fake.ran("ec2", "run-instances")


def test_reset_failed_delete_does_not_burn_the_approval(fake, run_cli):
    fake.objects["control/KILLSWITCH"] = json.dumps({"reason": "budget"})
    write_approval("ks-del", {"action": "killswitch-reset", "expires": iso_in(2)})
    fake.fail["s3 rm"] = "delete failed: An error occurred (SlowDown) when calling DeleteObject: retry"
    rc, _out, err = run_cli("killswitch", "reset", "--approval", "ks-del")
    assert rc == 2 and "could not delete" in err
    assert "control/approvals-used/ks-del" not in fake.objects and "control/KILLSWITCH" in fake.objects
    del fake.fail["s3 rm"]
    rc, out, err = run_cli("killswitch", "reset", "--approval", "ks-del")
    assert rc == 0, err
    assert "control/KILLSWITCH" not in fake.objects and "control/approvals-used/ks-del" in fake.objects
    ops = [" ".join(c[:2]) for c in fake.calls]
    assert max(i for i, o in enumerate(ops) if o == "s3 rm") < max(i for i, o in enumerate(ops)
                                                                     if o == "s3api put-object")


def test_reset_lost_claim_restores_the_marker(fake, run_cli, monkeypatch):
    fake.objects["control/KILLSWITCH"] = json.dumps({"reason": "budget"})
    write_approval("ks-lost", {"action": "killswitch-reset", "expires": iso_in(2)})
    monkeypatch.setattr(cli, "approval_used", lambda ctx, aid: False)
    fake.objects["control/approvals-used/ks-lost"] = "{}"
    rc, _out, err = run_cli("killswitch", "reset", "--approval", "ks-lost")
    assert rc == 2 and "already used" in err and "restored" in err
    assert json.loads(fake.objects["control/KILLSWITCH"])["reason"] == "budget"


# ---------------------------------------------------------------- P3: terminate failure, alerts, lag rows

def test_terminate_failure_prints_the_instance_id(fake):
    ctx = cli.Ctx()
    fake.fail["ec2 terminate-instances"] = "An error occurred (RequestLimitExceeded) when calling Terminate: x"
    with pytest.raises(cli.ExpError) as ei:
        cli.terminate_or_report(ctx, "i-0abc", "us-east-1", "exp-j", "launch protection failed: x")
    msg = str(ei.value)
    assert "i-0abc" in msg and "could NOT be terminated" in msg and "aws-exp kill exp-j" in msg


def test_launch_protection_with_failing_terminate(fake, run_cli, job_dir, monkeypatch):
    seen = []
    real = cli.killswitch_marker

    def marker(ctx):  # armed at the pre-check, tripped at the recheck after run-instances
        seen.append(1)
        return real(ctx) if len(seen) == 1 else {"reason": "budget"}
    monkeypatch.setattr(cli, "killswitch_marker", marker)
    fake.fail["ec2 terminate-instances"] = "An error occurred (UnauthorizedOperation) when calling Terminate: x"
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "tiny", "--max-hours", "2")
    assert rc == 2 and "kill switch tripped during launch" in err and "could NOT be terminated" in err
    assert "i-" in err and "aws-exp kill" in err


def test_alert_retries_only_the_recipient_that_failed(fake, run_cli, notify_cfg, monkeypatch, job_dir):
    monkeypatch.setenv("AWS_EXP_OWNER", "MPG DPE")
    assert run_cli("launch", "--job-dir", job_dir, "--type", "tiny", "--max-hours", "2")[0] == 0
    calls, hod_up = [], [False]

    def post(url, token, body):
        calls.append(body["to"])
        if body["to"] == "Head of DevOps (Web)" and not hod_up[0]:
            raise OSError("connection refused")
    monkeypatch.setattr(alerts, "_post", post)
    fake.fail["sts get-caller-identity"] = "An error occurred (ExpiredToken) when calling GetCallerIdentity: x"
    run_cli("reap")
    assert sorted(calls) == ["Head of DevOps (Web)", "MPG DPE"]
    hod_up[0] = True
    run_cli("reap")
    assert sorted(calls) == ["Head of DevOps (Web)", "Head of DevOps (Web)", "MPG DPE"]  # HoD only
    run_cli("reap")
    assert len(calls) == 3  # everyone has it now


def test_finished_lag_rows_are_dropped(fake):
    ctx = cli.Ctx()
    alerts.record_launch("exp-done", "bot", time.time() + 3600, itype="c7a.4xlarge")
    alerts.record_launch("exp-live", "bot", time.time() + 3600, itype="c7a.4xlarge")
    fake.objects["jobs/exp-done/status.json"] = json.dumps({"state": "done", "rc": 0})
    fake.objects["jobs/exp-live/status.json"] = json.dumps({"state": "running"})
    assert [r["job"] for r in cli.lagging_rows([], ctx=ctx)] == ["exp-live"]
    assert sorted(r["job"] for r in cli.lagging_rows([])) == ["exp-done", "exp-live"]  # without ctx: unchanged

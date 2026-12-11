"""Review fixes (Dec 4 2026, review.out items 1-8): owner-gated over-cap launches and kill switch reset, the
monthly launch check, the $5 default, Spot MaxPrice / disk / IPv4 / grace pricing, reap-failure alerts."""
import json
import os
import time

import pytest
from awsexp_testlib import write_approval

from aws_exp import alerts, approvals, cli


def iso_in(hours):
    return cli.iso(time.time() + hours * 3600)


def launch_spec(fake):
    (call,) = fake.ran("ec2", "run-instances")
    spot = json.loads(call[call.index("--instance-market-options") + 1])["SpotOptions"]
    disk = json.loads(call[call.index("--block-device-mappings") + 1])[0]["Ebs"]["VolumeSize"]
    return spot, disk, call[call.index("--instance-type") + 1]


# ---------------------------------------------------------------- item 3: code default $5, config cannot raise it

def test_default_cap_is_5_without_config_value():
    assert cli.limit({}, "max_job_usd") == 5
    assert cli.limit({}, "killswitch_pct") == 85


def test_config_cannot_raise_owner_limits(capsys):
    assert cli.limit({"max_job_usd": 15}, "max_job_usd") == 5
    assert "above the owner's limit" in capsys.readouterr().err
    assert cli.limit({"max_job_usd": 3}, "max_job_usd") == 3
    assert cli.limit({"budget_usd": 500}, "budget_usd") == 55


def test_template_config_says_5():
    import tomllib
    cfg = tomllib.loads((cli.ROOT / "config.toml").read_text())
    assert cfg["max_job_usd"] == 5 and cfg["killswitch_pct"] == 85 and cfg["max_disk_gb"] == 200


def test_pointing_config_at_15_still_caps_at_5(fake, run_cli, job_dir):
    fake.config_path.write_text(fake.config_path.read_text().replace("max_job_usd = 5", "max_job_usd = 15"))
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "20")
    assert rc == 2 and "$5 per-job cap" in err
    assert not fake.ran("ec2", "run-instances")


# ---------------------------------------------------------------- item 4: MaxPrice, disk, IPv4, grace

def test_maxprice_is_on_demand_when_cap_allows_more(fake, run_cli, job_dir):
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "4")
    assert rc == 0, err
    spot, disk, itype = launch_spec(fake)
    assert itype == "c7a.4xlarge" and disk == 40
    assert float(spot["MaxPrice"]) == pytest.approx(cli.ON_DEMAND_USD_H["c7a.4xlarge"], abs=1e-5)
    meta = json.loads(next(v for k, v in fake.objects.items() if k.endswith("job.json")))
    fixed = 40 * 0.08 / 730 + 0.005
    assert meta["worst_case_usd"] == pytest.approx((float(spot["MaxPrice"]) + fixed) * 4.5, abs=1e-3)
    assert meta["worst_case_usd"] <= 5


def test_maxprice_is_cap_over_hours_plus_grace_when_lower_than_on_demand(fake, run_cli, job_dir):
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "8")
    assert rc == 0, err
    spot, _, _ = launch_spec(fake)
    fixed = 40 * 0.08 / 730 + 0.005
    want = 5 / 8.5 - fixed
    assert float(spot["MaxPrice"]) == pytest.approx(want, abs=1e-4)
    assert float(spot["MaxPrice"]) < cli.ON_DEMAND_USD_H["c7a.4xlarge"]
    assert (float(spot["MaxPrice"]) + fixed) * 8.5 <= 5 + 1e-9


def test_candidate_above_the_maxprice_is_dropped(fake, run_cli, job_dir):
    fake.spot.update({"c7a.4xlarge": 0.62, "c6a.4xlarge": 0.30})  # 5/8.5 - fixed ~= 0.579
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "8")
    assert rc == 0, err
    assert launch_spec(fake)[2] == "c6a.4xlarge"


def test_user_max_price_can_only_lower(fake, run_cli, job_dir):
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "4", "--max-price", "50")
    assert rc == 0, err
    assert float(launch_spec(fake)[0]["MaxPrice"]) <= cli.ON_DEMAND_USD_H["c7a.4xlarge"]


def test_unknown_type_without_spot_price_is_capped_by_maxprice():
    plans, _ = cli.price_plan({}, [("us-east-1", "x9.weird", None)], 4, 40, 5)
    (_region, _itype, _spot, maxp, worst), = plans
    assert worst <= 5 and maxp == pytest.approx(5 / 4.5 - cli.fixed_usd_h({}, 40), abs=1e-4)


def test_disk_and_ipv4_count_in_worst_case():
    small = cli.price_plan({}, [("r", "x9.weird", None)], 4, 40, 5)[0][0]
    big = cli.price_plan({}, [("r", "x9.weird", None)], 4, 200, 5)[0][0]
    assert big[3] < small[3]  # more disk leaves less per hour for the instance
    assert cli.fixed_usd_h({}, 0) == pytest.approx(0.005)
    assert cli.fixed_usd_h({"ebs_usd_gb_month": 0, "ipv4_usd_h": 0}, 730) == pytest.approx(0.085)


def test_disk_is_capped(fake, run_cli, job_dir):
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "tiny", "--max-hours", "4", "--disk", "16000")
    assert rc == 2 and "--disk must be 8..200" in err
    assert not fake.ran("ec2", "run-instances")


def test_dry_run_prints_dollar_worst_case(fake, run_cli, job_dir):
    rc, out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "4", "--dry-run")
    assert rc == 0, err
    plan = json.loads(out)
    assert plan["priced_hours"] == 4.5 and 0 < plan["worst_case_usd"] <= 5
    assert all("max_price_usd_h" in c for c in plan["candidates"])


# ---------------------------------------------------------------- item 1: --allow-cost needs an owner approval

def test_over_cap_without_approval_is_refused_with_owner_line(fake, run_cli, job_dir):
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "16")
    assert rc == 2
    assert "$5 per-job cap" in err and "--approval cost-" in err
    assert f"sudo tee {approvals.APPROVAL_DIR}/cost-" in err
    assert not fake.ran("ec2", "run-instances")


def test_bare_allow_cost_flag_no_longer_skips_the_check(fake, run_cli, job_dir):
    with pytest.raises(SystemExit):  # argparse: --allow-cost now needs an approval id
        cli.main(["launch", "--job-dir", str(job_dir), "--type", "cpu", "--max-hours", "16", "--allow-cost"])
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "16",
                           "--allow-cost", "made-up-id")
    assert rc == 2 and "no owner approval made-up-id" in err
    assert not fake.ran("ec2", "run-instances")


def test_owner_approval_allows_over_cap_once(fake, run_cli, job_dir):
    write_approval("cost-big-run", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    rc, out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "16",
                           "--approval", "cost-big-run")
    assert rc == 0, err
    spot, _, _ = launch_spec(fake)
    fixed = 40 * 0.08 / 730 + 0.005
    assert (float(spot["MaxPrice"]) + fixed) * 16.5 <= 15 + 1e-9
    assert "control/approvals-used/cost-big-run" in fake.objects
    meta = json.loads(next(v for k, v in fake.objects.items() if k.endswith("job.json")))
    assert meta["approval"] == "cost-big-run"
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "16",
                           "--approval", "cost-big-run")
    assert rc == 2 and "already used" in err
    assert len(fake.ran("ec2", "run-instances")) == 1


def test_approval_limits_hours_and_type(fake, run_cli, job_dir):
    write_approval("cost-short", {"action": "launch", "max_usd": 15, "max_hours": 10, "type": "cpu",
                                  "expires": iso_in(24)})
    rc, _, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "16", "--approval", "cost-short")
    assert rc == 2 and "at most 10 h" in err
    rc, _, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu-big", "--max-hours", "4", "--approval", "cost-short")
    assert rc == 2 and "is for --type cpu" in err
    assert not fake.ran("ec2", "run-instances")


def test_failed_launch_releases_the_approval(fake, run_cli, job_dir):
    write_approval("cost-retry", {"action": "launch", "max_usd": 15, "max_hours": 16, "expires": iso_in(24)})
    fake.fail["ec2 run-instances"] = "An error occurred (UnauthorizedOperation) when calling RunInstances: no"
    rc, _, _err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "16", "--approval", "cost-retry")
    assert rc == 2
    assert "control/approvals-used/cost-retry" not in fake.objects


@pytest.mark.parametrize("mutate, why", [
    (lambda p: os.chmod(p, 0o664), "group- or world-writable"),
    (lambda p: os.chmod(p.parent, 0o777), "group- or world-writable"),
])
def test_writable_approval_is_refused(mutate, why):
    p = write_approval("cost-x1", {"action": "launch", "max_usd": 9, "max_hours": 4, "expires": iso_in(2)})
    mutate(p)
    with pytest.raises(approvals.ApprovalError, match=why):
        approvals.read("cost-x1", "launch")


def test_approval_not_owned_by_root_is_refused(monkeypatch):
    write_approval("cost-x2", {"action": "launch", "max_usd": 9, "max_hours": 4, "expires": iso_in(2)})
    monkeypatch.setattr(approvals, "TRUSTED_UID", os.getuid() + 1)  # as in production: the bot is not root
    with pytest.raises(approvals.ApprovalError, match="not owned by root"):
        approvals.read("cost-x2", "launch")


def test_symlinked_approval_is_refused(tmp_path):
    real = tmp_path / "elsewhere.json"
    real.write_text(json.dumps({"action": "launch", "max_usd": 9, "max_hours": 4, "expires": iso_in(2)}))
    (approvals.APPROVAL_DIR / "cost-x3.json").symlink_to(real)
    with pytest.raises(approvals.ApprovalError, match="symlink"):
        approvals.read("cost-x3", "launch")


@pytest.mark.parametrize("body, why", [
    ({"action": "killswitch-reset", "expires": "X"}, "not 'launch'"),
    ({"action": "launch", "max_usd": 9, "max_hours": 4, "expires": cli.iso(time.time() - 60)}, "expired"),
    ({"action": "launch", "max_usd": 9, "max_hours": 4, "expires": cli.iso(time.time() + 30 * 86400)}, "more than 14"),
    ({"action": "launch", "max_hours": 4, "expires": cli.iso(time.time() + 3600)}, "positive max_usd"),
])
def test_bad_approval_content_is_refused(body, why):
    write_approval("cost-x4", body)
    with pytest.raises(approvals.ApprovalError, match=why):
        approvals.read("cost-x4", "launch")


def test_bad_approval_id_is_refused():
    with pytest.raises(approvals.ApprovalError, match="bad approval id"):
        approvals.read("../../etc/passwd", "launch")


def test_production_approval_dir_is_a_root_bot_office_path():
    import importlib
    fresh = importlib.reload(approvals)  # module defaults, not the test fixture's
    try:
        assert str(fresh.APPROVAL_DIR) == "/etc/bot-office/aws-exp/approvals" and fresh.TRUSTED_UID == 0
        assert "bot-office" in fresh.owner_command("cost-a1b2", {"action": "launch"})
    finally:
        importlib.reload(approvals)


# ---------------------------------------------------------------- item 2: monthly check at launch

def test_launch_refused_when_spend_plus_running_plus_new_passes_stop_line(fake, run_cli, job_dir):
    fake.budget_actual = 41.0  # + ~0.4 recorded + 2.9 remaining (run-a) + 3.74 new = ~48 > 46.75
    fake.add_instance("run-a", hours_left=3.0)
    fake.objects["jobs/run-a/job.json"] = json.dumps({"launched": cli.iso(time.time() - 3600), "worst_usd_h": 0.83,
                                                      "spot_price_usd_h": 0.3})
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "4")
    assert rc == 2 and "month budget" in err and "stop line" in err
    assert "$46.75" in err  # 85% of $55
    assert not fake.ran("ec2", "run-instances")


def test_launch_allowed_with_headroom(fake, run_cli, job_dir):
    fake.budget_actual = 39.0  # ~0.4 + 2.9 + 3.74: ~46.1, just under 46.75
    fake.add_instance("run-b", hours_left=3.0)
    fake.objects["jobs/run-b/job.json"] = json.dumps({"launched": cli.iso(time.time() - 3600), "worst_usd_h": 0.83,
                                                      "spot_price_usd_h": 0.3})
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "4")
    assert rc == 0, err


def test_remaining_worst_counts_deadline_plus_grace(fake):
    ctx = cli.Ctx()
    now = time.time()
    rows = [{"job": "a", "type": "c7a.4xlarge", "deadline": cli.iso(now + 2 * 3600)},
            {"job": "b", "type": "c7a.4xlarge", "deadline": ""}]
    fake.objects["jobs/a/job.json"] = json.dumps({"worst_usd_h": 1.0})
    got = cli.remaining_worst(ctx, rows, now=now)
    no_record_rate = max(cli.ON_DEMAND_USD_H["c7a.4xlarge"], 1.0) + cli.fixed_usd_h({}, 40)
    assert got == pytest.approx(1.0 * 2.5 + no_record_rate * 0.5, abs=0.01)


# ---------------------------------------------------------------- item 6: kill switch reset is owner-only

def test_reset_without_approval_is_refused(fake, run_cli):
    fake.objects["control/KILLSWITCH"] = json.dumps({"reason": "budget"})
    rc, _out, err = run_cli("killswitch", "reset")
    assert rc == 2 and "only the owner" in err and "--approval ks-reset-" in err
    assert "control/KILLSWITCH" in fake.objects


def test_reset_with_owner_approval_once(fake, run_cli):
    fake.objects["control/KILLSWITCH"] = json.dumps({"reason": "budget"})
    write_approval("ks-reset-1", {"action": "killswitch-reset", "expires": iso_in(2)})
    rc, out, err = run_cli("killswitch", "reset", "--approval", "ks-reset-1")
    assert rc == 0, err
    assert "control/KILLSWITCH" not in fake.objects
    fake.objects["control/KILLSWITCH"] = json.dumps({"reason": "budget again"})
    rc, _out, err = run_cli("killswitch", "reset", "--approval", "ks-reset-1")
    assert rc == 2 and "already used" in err
    assert "control/KILLSWITCH" in fake.objects


def test_launch_approval_cannot_reset_the_kill_switch(fake, run_cli):
    fake.objects["control/KILLSWITCH"] = json.dumps({"reason": "budget"})
    write_approval("cost-y", {"action": "launch", "max_usd": 9, "max_hours": 4, "expires": iso_in(2)})
    rc, _out, err = run_cli("killswitch", "reset", "--approval", "cost-y")
    assert rc == 2 and "not 'killswitch-reset'" in err
    assert "control/KILLSWITCH" in fake.objects


# ---------------------------------------------------------------- item 5: reap failure alerts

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
    fake.config_path.write_text(top + fake.config_path.read_text())  # top-level keys, before any [table]
    return tok


def test_reap_failure_alerts_job_bot_and_hod_once_per_streak(fake, run_cli, posts, notify_cfg, monkeypatch, job_dir):
    monkeypatch.setenv("AWS_EXP_OWNER", "MPG DPE")
    assert run_cli("launch", "--job-dir", job_dir, "--type", "tiny", "--max-hours", "2")[0] == 0
    fake.fail["sts get-caller-identity"] = "An error occurred (ExpiredToken) when calling GetCallerIdentity: x"
    rc, out, _err = run_cli("reap")
    assert rc == 2 and "reap alert" in out
    assert sorted(b["to"] for _, _, b in posts) == ["Head of DevOps (Web)", "MPG DPE"]
    url, token, body = posts[0]
    assert url == "http://127.0.0.1:9/v1/bots/Chief%20of%20Staff/message-agent" and token == "test-token-not-real"
    assert "aws-exp reap FAILED" in body["body"] and "\n" not in body["body"]
    run_cli("reap")
    assert len(posts) == 2  # same streak: no second line
    del fake.fail["sts get-caller-identity"]
    assert run_cli("reap")[0] == 0
    fake.fail["sts get-caller-identity"] = "An error occurred (ExpiredToken) when calling GetCallerIdentity: x"
    run_cli("reap")
    assert len(posts) == 4  # a new streak alerts again


def test_undelivered_alert_is_retried(fake, run_cli, notify_cfg, monkeypatch):
    calls = []

    def down(url, token, body):
        calls.append(body["to"])
        raise OSError("connection refused")
    monkeypatch.setattr(alerts, "_post", down)
    fake.fail["sts get-caller-identity"] = "An error occurred (AccessDenied) when calling GetCallerIdentity: x"
    run_cli("reap")
    run_cli("reap")
    assert calls == ["Head of DevOps (Web)", "Head of DevOps (Web)"]


def test_reap_failure_without_credentials_says_not_sent(fake, run_cli):
    fake.fail["sts get-caller-identity"] = "An error occurred (AccessDenied) when calling GetCallerIdentity: x"
    rc, out, _err = run_cli("reap")
    assert rc == 2 and "not sent: no Bot-Office credentials" in out


def test_inside_a_bot_turn_the_agent_token_is_used(fake, posts, monkeypatch):
    monkeypatch.setenv("BOT_OFFICE_AGENT_TOKEN", "agent-tok")
    monkeypatch.setenv("BOT_OFFICE_BOT_NAME", "MS DPE")
    monkeypatch.setenv("BOT_OFFICE_API_URL", "http://127.0.0.1:9")
    res = alerts.send({}, ["MS DPE", "Head of DevOps (Web)"], "x")
    assert res == {"MS DPE": "skipped: same bot as the sender", "Head of DevOps (Web)": "sent"}
    assert posts[0][1] == "agent-tok"


def test_token_file_must_be_private(fake, notify_cfg):
    os.chmod(notify_cfg, 0o644)
    res = alerts.send(cli.load_config(), ["Head of DevOps (Web)"], "x")
    assert "must be mode 0600" in res["*"]


def test_reap_success_sends_nothing(fake, run_cli, notify_cfg):
    assert run_cli("reap")[0] == 0  # the autouse fixture fails the test on any Bot-Office call

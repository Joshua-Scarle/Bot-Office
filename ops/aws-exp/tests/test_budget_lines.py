"""Budget lines (1.2.1): `launch --line`, the daily and total caps, the pause marker, owner-only reset, and the
shared budget_check that excludes line spend. Written against the FakeAws layer; no AWS call."""
import json
import time

import pytest
from awsexp_testlib import write_approval  # noqa: F401  (puts ops/aws-exp on sys.path)

from aws_exp import alerts, cli

H = 3600
LINE = "pipeline-v2"
MARKER = f"control/LINE-{LINE}-PAUSED"


def iso_in(hours):
    return cli.iso(time.time() + hours * H)


def put_job(fake, job, launched_ago_h, hours=1.0, rate=1.0, line=None, state="done"):
    """A finished job that ran `hours` h at $rate/h, launched launched_ago_h ago (cost = hours*rate*1.25)."""
    t0 = time.time() - launched_ago_h * H
    meta = {"job_id": job, "launched": cli.iso(t0), "deadline": cli.iso(t0 + hours * H), "max_hours": hours,
            "spot_price_usd_h": rate, "worst_usd_h": rate, "disk_gb": 40}
    if line:
        meta["line"] = line
    fake.objects[f"jobs/{job}/job.json"] = json.dumps(meta)
    if state:
        fake.objects[f"jobs/{job}/status.json"] = json.dumps({"state": state, "ts": cli.iso(t0 + hours * H)})


def jid(name, ago_h):
    return f"{name}-{time.strftime('%m%d-%H%M%S', time.gmtime(time.time() - ago_h * H))}-ab12"


@pytest.fixture(autouse=True)
def line_started(monkeypatch):
    """The line has been running since a week ago, so test jobs fall inside it."""
    monkeypatch.setitem(cli.LINES[LINE], "start", "2000-01-01T00:00:00-05:00")


def launch(run_cli, job_dir, *extra):
    return run_cli("launch", "--job-dir", job_dir, "--type", "cpu", "--max-hours", "1", *extra)


def test_job_json_carries_the_line(fake, run_cli, job_dir):
    rc, _out, err = launch(run_cli, job_dir, "--line", LINE)
    assert rc == 0, err
    metas = [json.loads(v) for k, v in fake.objects.items() if k.endswith("/job.json")]
    assert [m["line"] for m in metas] == [LINE]


def test_job_without_line_has_no_line_key(fake, run_cli, job_dir):
    rc, _out, err = launch(run_cli, job_dir)
    assert rc == 0, err
    metas = [json.loads(v) for k, v in fake.objects.items() if k.endswith("/job.json")]
    assert "line" not in metas[0]


def test_unknown_line_is_refused(fake, run_cli, job_dir):
    rc, _out, err = launch(run_cli, job_dir, "--line", "nope")
    assert rc == 2 and "unknown budget line" in err
    assert not fake.ran("ec2", "run-instances")


def test_daily_cap_refuses_with_the_numbers(fake, run_cli, job_dir):
    put_job(fake, jid("old", 2), 2, hours=1.0, rate=7.92, line=LINE)  # $9.90 with the pad: today (unless just past ET midnight); this job's worst case (~$0.6, set by the per-job cap) tips it over $10
    if time.time() - cli.et_midnight() < 3 * H:
        pytest.skip("too close to ET midnight for a launched-2h-ago job to count as today")
    rc, _out, err = launch(run_cli, job_dir, "--line", LINE)
    assert rc == 2 and "daily cap" in err and "$10" in err and "$9.90" in err
    assert not fake.ran("ec2", "run-instances")
    assert MARKER not in fake.objects  # a daily refusal never pauses


def test_daily_cap_counts_only_today(fake, run_cli, job_dir):
    put_job(fake, jid("yday", 40), 40, hours=1.0, rate=7.0, line=LINE)  # before today's ET midnight
    rc, _out, err = launch(run_cli, job_dir, "--line", LINE)
    assert rc == 0, err


def test_total_cap_refusal_without_pause_when_still_under(fake, run_cli, job_dir, monkeypatch):
    monkeypatch.setitem(cli.LINES[LINE], "daily_usd", 1000.0)
    put_job(fake, jid("old", 30), 30, hours=1.0, rate=39.9, line=LINE)  # $49.88: under $50 but + this job's worst case (~$0.6) > $50
    rc, _out, err = launch(run_cli, job_dir, "--line", LINE)
    assert rc == 2 and "total cap" in err and "$50" in err
    assert MARKER not in fake.objects
    assert not fake.ran("ec2", "run-instances")


def test_total_cap_reached_pauses_writes_marker_and_terminates(fake, run_cli, job_dir, monkeypatch):
    monkeypatch.setitem(cli.LINES[LINE], "daily_usd", 1000.0)
    put_job(fake, jid("big", 30), 30, hours=1.0, rate=45.0, line=LINE)  # $56.25 >= $50
    put_job(fake, jid("live", 1), 1, hours=3.0, rate=0.5, line=LINE, state=None)
    live = jid("live", 1)
    fake.add_instance(live, itype="c7a.xlarge", hours_left=2.0)  # 4 vCPU each: the 32-vCPU Spot quota must not make the launch wait (rc 75)
    fake.add_instance("shared-job", itype="c7a.xlarge", hours_left=2.0)  # another line's instance must survive
    put_job(fake, "shared-job", 1, hours=3.0, rate=0.5, state=None)
    rc, _out, err = launch(run_cli, job_dir, "--line", LINE)
    assert rc == 2 and "PAUSED" in err
    marker = json.loads(fake.objects[MARKER])
    assert marker["spend_usd"] >= 50 and "reason" in marker and "ts" in marker
    killed = [c for c in fake.ran("ec2", "terminate-instances")]
    assert killed and f"i-{live}" in killed[0] and "i-shared-job" not in killed[0]
    assert not fake.ran("ec2", "run-instances")
    # every later launch on the line is refused by the marker, shared launches still work
    rc, _out, err = launch(run_cli, job_dir, "--line", LINE)
    assert rc == 2 and "PAUSED" in err
    rc, _out, err = launch(run_cli, job_dir)
    assert rc == 0, err


def test_reap_pauses_a_line_at_its_total_cap(fake, run_cli):
    put_job(fake, jid("big", 30), 30, hours=1.0, rate=45.0, line=LINE)
    rc, out, err = run_cli("reap")
    assert rc == 0, err
    assert MARKER in fake.objects and "PAUSED" in out
    assert "control/KILLSWITCH" not in fake.objects  # pipeline spend never trips the shared switch


def test_pause_alerts_the_owners(fake, run_cli, monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "send", lambda cfg, recipients, text, post=None: sent.append((recipients, text)) or {"x": "sent"})
    put_job(fake, jid("big", 30), 30, hours=1.0, rate=45.0, line=LINE)
    run_cli("killswitch", "check")
    assert sent and LINE in sent[0][1] and "PAUSED" in sent[0][1]


def test_reset_needs_an_owner_approval(fake, run_cli):
    fake.objects[MARKER] = json.dumps({"reason": "cap"})
    rc, _out, err = run_cli("line", "reset", LINE)
    assert rc == 2 and "only the owner" in err and "--approval line-" in err
    assert MARKER in fake.objects
    # an approval for another action or another line does not count
    write_approval("ks-reset-1", {"action": "killswitch-reset", "expires": iso_in(2)})
    rc, _out, err = run_cli("line", "reset", LINE, "--approval", "ks-reset-1")
    assert rc == 2 and "not 'line-reset'" in err and MARKER in fake.objects
    write_approval("line-other-1", {"action": "line-reset", "line": "other", "expires": iso_in(2)})
    rc, _out, err = run_cli("line", "reset", LINE, "--approval", "line-other-1")
    assert rc == 2 and "budget line" in err and MARKER in fake.objects


def test_reset_with_approval_works_once(fake, run_cli):
    fake.objects[MARKER] = json.dumps({"reason": "cap"})
    write_approval("line-ok-1", {"action": "line-reset", "line": LINE, "expires": iso_in(2)})
    rc, out, err = run_cli("line", "reset", LINE, "--approval", "line-ok-1")
    assert rc == 0, err
    assert MARKER not in fake.objects
    fake.objects[MARKER] = json.dumps({"reason": "again"})
    rc, _out, err = run_cli("line", "reset", LINE, "--approval", "line-ok-1")
    assert rc == 2 and "already used" in err and MARKER in fake.objects


def test_line_status_is_read_only(fake, run_cli):
    put_job(fake, jid("a", 30), 30, hours=1.0, rate=2.0, line=LINE)
    rc, out, err = run_cli("line", "status")
    assert rc == 0, err
    assert f"budget line {LINE}:" in out and "of $50" in out and "not paused" in out
    assert not fake.ran("ec2", "terminate-instances") and MARKER not in fake.objects
    rc, out, _err = run_cli("cost")
    assert f"budget line {LINE}" in out


def test_shared_budget_check_excludes_line_spend(fake):
    ctx = cli.Ctx()
    fake.budget_actual = 30.0  # AWS Budgets: includes the pipeline's $12.50 and the shared $6.25
    put_job(fake, jid("p", 30), 30, hours=1.0, rate=10.0, line=LINE)   # $12.50
    put_job(fake, jid("s", 30), 30, hours=1.0, rate=5.0)               # $6.25
    st = cli.budget_check(ctx, trip=False)
    assert st["gross_total"] > st["total"]
    assert st["lines_excluded"] == pytest.approx(10.0, abs=0.01)  # unpadded: the 1.25 pad is not subtracted
    assert st["lines"][LINE]["total"] == pytest.approx(12.5, abs=0.01)
    assert st["total"] >= 6.25  # clamp: never below the shared jobs' own recorded spend


def test_shared_total_is_clamped_to_shared_jobs(fake):
    ctx = cli.Ctx()
    fake.budget_actual = 0.0  # Budgets lags: it has not seen anything yet
    put_job(fake, jid("p", 30), 30, hours=1.0, rate=10.0, line=LINE)
    put_job(fake, jid("s", 30), 30, hours=1.0, rate=5.0)
    st = cli.budget_check(ctx, trip=False)
    # 12.5 + 6.25 recorded, minus the line's unpadded 10.0 = 8.75: errs high, never below the shared job's own 6.25
    assert st["total"] == pytest.approx(8.75, abs=0.01)
    assert st["total"] >= 6.25


def test_line_spend_above_total_cap_is_excluded_only_up_to_the_cap(fake):
    ctx = cli.Ctx()
    fake.budget_actual = 100.0
    put_job(fake, jid("p", 30), 30, hours=1.0, rate=60.0, line=LINE)  # $75 > the $50 cap
    st = cli.budget_check(ctx, trip=False)
    assert st["lines_excluded"] == pytest.approx(40.0)  # $50 cap / 1.25
    assert st["tripped"]  # the $25 above the cap is still on the shared line


def test_old_meta_cache_entries_without_line_still_load(fake):
    ctx = cli.Ctx()
    old = {"launched": cli.iso(time.time() - 5 * H), "deadline": cli.iso(time.time()), "spot_price_usd_h": 0.3,
           "worst_usd_h": 0.4, "disk_gb": 40}
    new = {**old, "line": LINE}
    cli.save_meta_cache(ctx.bucket, {"job-old-0101-000000-ab12": old, "job-new-0101-000001-ab12": new})
    cache = cli.load_meta_cache(ctx.bucket)
    assert set(cache) == {"job-old-0101-000000-ab12", "job-new-0101-000001-ab12"}
    assert cli.job_line(cache["job-old-0101-000000-ab12"]) is None  # missing line = shared
    assert cli.job_line(cache["job-new-0101-000001-ab12"]) == LINE


def test_meta_entry_keeps_line_only_when_set():
    base = {"launched": cli.iso(time.time()), "deadline": cli.iso(time.time()), "spot_price_usd_h": 0.3,
            "worst_usd_h": 0.4, "disk_gb": 40}
    assert "line" not in cli.meta_entry(base)
    assert cli.meta_entry({**base, "line": LINE})["line"] == LINE


def test_config_can_lower_but_not_raise_a_line(fake, capsys):
    fake.config_path.write_text(fake.config_path.read_text() + '\n[lines.pipeline-v2]\ndaily_usd = 4\ntotal_usd = 500\n')
    cfg = cli.Ctx().cfg
    lim = cli.line_limits(cfg, LINE)
    assert lim["daily_usd"] == 4.0 and lim["total_usd"] == 50.0
    assert "the owner's limit 50" in capsys.readouterr().err


# ---- fix round 1 (1.2.1): the line pause never blocks the shared kill switch ----

def alert_spy(monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "send", lambda cfg, recipients, text, post=None:
                        sent.append((list(recipients), text)) or {n: "sent" for n in recipients})
    return sent


def test_denied_marker_write_does_not_skip_the_shared_killswitch(fake, run_cli):
    fake.deny_put = ["control/LINE-"]  # the IAM policy is not re-applied yet
    fake.budget_actual = 70.0          # the shared line is over its $46.75 stop too
    put_job(fake, jid("big", 30), 30, hours=1.0, rate=45.0, line=LINE)  # $56.25 >= $50
    st = cli.budget_check(cli.Ctx(), trip=True)  # must not raise
    assert st["tripped"] and "control/KILLSWITCH" in fake.objects
    assert MARKER not in fake.objects


def test_denied_marker_write_still_terminates_refuses_the_line_and_alerts_once(fake, run_cli, job_dir, monkeypatch):
    sent = alert_spy(monkeypatch)
    fake.deny_put = ["control/LINE-"]
    put_job(fake, jid("big", 30), 30, hours=1.0, rate=45.0, line=LINE)
    put_job(fake, jid("live", 1), 1, hours=3.0, rate=0.5, line=LINE, state=None)
    fake.add_instance(jid("live", 1), hours_left=2.0)
    rc, out, err = run_cli("killswitch", "check")
    assert rc == 0, err
    assert "control/KILLSWITCH" not in fake.objects and MARKER not in fake.objects
    assert any(f"i-{jid('live', 1)}" in c for c in fake.ran("ec2", "terminate-instances"))
    assert "pause incomplete" in err
    rc, _out, err = run_cli("killswitch", "check")  # a second reap: no second alert
    assert rc == 0, err
    assert len(sent) == 1 and "could NOT be written" in sent[0][1]
    # no marker, but the total cap still refuses the line; shared launches work
    rc, _out, err = launch(run_cli, job_dir, "--line", LINE)
    assert rc == 2 and "total cap" in err and not fake.ran("ec2", "run-instances")
    rc, _out, err = launch(run_cli, job_dir)
    assert rc == 0, err


def test_marker_head_error_fails_only_that_line_closed(fake, run_cli, job_dir):
    put_job(fake, jid("big", 30), 30, hours=1.0, rate=45.0, line=LINE)
    fake.head_error = ["control/LINE-"]
    st = cli.budget_check(cli.Ctx(), trip=True)  # shared check does not raise
    assert st["lines"][LINE]["total"] >= 50
    rc, _out, err = launch(run_cli, job_dir)  # shared launch is not affected
    assert rc == 0, err
    rc, _out, err = launch(run_cli, job_dir, "--line", LINE)  # the line fails closed
    assert rc == 2 and "cannot verify budget line" in err


def test_pause_alert_is_sent_again_only_after_a_reset(fake, run_cli, monkeypatch):
    sent = alert_spy(monkeypatch)
    put_job(fake, jid("big", 30), 30, hours=1.0, rate=45.0, line=LINE)
    run_cli("killswitch", "check")
    assert len(sent) == 1
    del fake.objects[MARKER]  # owner deleted the marker by hand while the spend is still over the cap
    run_cli("killswitch", "check")
    assert len(sent) == 1
    alerts.line_alert_clear(LINE)
    del fake.objects[MARKER]
    run_cli("killswitch", "check")
    assert len(sent) == 2


# ---- line assignment fails closed ----

def test_line_comes_from_the_strict_read_after_the_meta_cache_is_lost(fake):
    ctx = cli.Ctx()
    put_job(fake, jid("p", 30), 30, hours=1.0, rate=10.0, line=LINE)
    assert cli.budget_check(ctx, trip=False)["lines"][LINE]["total"] == pytest.approx(12.5, abs=0.01)  # settles + caches
    (alerts.state_dir() / cli.META_CACHE).unlink()  # a dropped meta cache (a 1.2.0 process, a bad entry)
    st = cli.budget_check(ctx, trip=False)
    assert st["lines"][LINE]["total"] == pytest.approx(12.5, abs=0.01)  # not 0: the job is not "shared"


def test_unreadable_job_record_fails_the_budget_check_not_open(fake):
    ctx = cli.Ctx()
    jid_ = jid("p", 30)
    put_job(fake, jid_, 30, hours=1.0, rate=10.0, line=LINE)
    cli.budget_check(ctx, trip=False)
    (alerts.state_dir() / cli.META_CACHE).unlink()
    fake.get_error = [f"jobs/{jid_}/job.json"]
    with pytest.raises(cli.ExpError):
        cli.budget_check(ctx, trip=False)


def test_line_launch_refused_when_a_live_instance_has_no_readable_job_record(fake, run_cli, job_dir):
    fake.add_instance("ghost-1209-000000-ab12", hours_left=2.0)  # no jobs/<id>/job.json
    rc, _out, err = launch(run_cli, job_dir, "--line", LINE)
    assert rc == 2 and "cannot tell whether instance" in err and not fake.ran("ec2", "run-instances")
    rc, _out, err = launch(run_cli, job_dir)  # a shared launch does not need the line of the instance
    assert rc == 0, err


def test_meta_cache_from_1_2_0_is_never_read(fake):
    ctx = cli.Ctx()
    d = alerts.state_dir()
    d.mkdir(parents=True, exist_ok=True)
    entry = {"launched": cli.iso(time.time() - H), "deadline": cli.iso(time.time()), "spot_price_usd_h": 1.0,
             "worst_usd_h": 1.0, "disk_gb": 40}
    (d / cli.META_CACHE).write_text(json.dumps({"version": 1, "bucket": ctx.bucket, "jobs": {"j-0101-000000-ab12": entry}}))
    assert cli.META_CACHE_VERSION == 2 and cli.load_meta_cache(ctx.bucket) == {}


# ---- the cap that is left, config validation, settled line jobs stay cached ----

def test_cap_excluded_per_line_is_what_is_left_of_the_total_cap(fake, monkeypatch):
    now = time.time()
    import datetime as dt
    monkeypatch.setattr(cli, "month_start", lambda: dt.datetime.fromtimestamp(now - 5 * H, dt.timezone.utc))
    fake.budget_actual = 100.0
    put_job(fake, jid("prev", 30), 30, hours=1.0, rate=32.0, line=LINE)  # $40 before this "month"
    put_job(fake, jid("cur", 3), 3, hours=1.0, rate=20.0, line=LINE)     # $25 this "month"; total $65 > $50
    st = cli.budget_check(cli.Ctx(), trip=False)
    assert st["lines"][LINE]["month"] == pytest.approx(25.0, abs=0.01)
    assert st["lines_excluded"] == pytest.approx((50 - 40) / 1.25, abs=0.01)  # not the whole $25 / 1.25


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, "x", 51.0])
def test_line_limits_reject_bad_config(bad, capsys):
    lim = cli.line_limits({"lines": {LINE: {"daily_usd": bad, "total_usd": bad}}}, LINE)
    assert lim["daily_usd"] == 10.0 and lim["total_usd"] == 50.0  # back to the owner's limits
    assert "using" in capsys.readouterr().err


def test_line_limits_accept_a_lower_cap_and_zero():
    lim = cli.line_limits({"lines": {LINE: {"daily_usd": 0, "total_usd": 20}}}, LINE)
    assert lim["daily_usd"] == 0.0 and lim["total_usd"] == 20.0


def test_settled_line_jobs_stay_in_the_caches_past_75_days(fake):
    ctx = cli.Ctx()
    old = time.time() - 100 * 86400
    e = {"launched": cli.iso(old), "deadline": cli.iso(old + H), "spot_price_usd_h": 1.0, "worst_usd_h": 1.0,
         "disk_gb": 40}
    cli.save_meta_cache(ctx.bucket, {"line-job": {**e, "line": LINE}, "shared-job": e})
    assert set(cli.load_meta_cache(ctx.bucket)) == {"line-job"}  # the shared one is past 75 days
    cli.save_spend_cache(ctx.bucket, {"line-job": {"launched": old, "end": old + H, "rate": 1.0},
                                      "shared-job": {"launched": old, "end": old + H, "rate": 1.0}})
    assert set(cli.load_spend_cache(ctx.bucket)) == {"line-job"}

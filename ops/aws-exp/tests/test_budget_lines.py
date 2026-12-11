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
    put_job(fake, jid("old", 2), 2, hours=1.0, rate=7.0, line=LINE)  # $8.75 with the pad: today (unless just past ET midnight)
    if time.time() - cli.et_midnight() < 3 * H:
        pytest.skip("too close to ET midnight for a launched-2h-ago job to count as today")
    rc, _out, err = launch(run_cli, job_dir, "--line", LINE)
    assert rc == 2 and "daily cap" in err and "$10" in err and "$8.75" in err
    assert not fake.ran("ec2", "run-instances")
    assert MARKER not in fake.objects  # a daily refusal never pauses


def test_daily_cap_counts_only_today(fake, run_cli, job_dir):
    put_job(fake, jid("yday", 40), 40, hours=1.0, rate=7.0, line=LINE)  # before today's ET midnight
    rc, _out, err = launch(run_cli, job_dir, "--line", LINE)
    assert rc == 0, err


def test_total_cap_refusal_without_pause_when_still_under(fake, run_cli, job_dir, monkeypatch):
    monkeypatch.setitem(cli.LINES[LINE], "daily_usd", 1000.0)
    put_job(fake, jid("old", 30), 30, hours=1.0, rate=39.0, line=LINE)  # $48.75: under $50 but + worst case > $50
    rc, _out, err = launch(run_cli, job_dir, "--line", LINE)
    assert rc == 2 and "total cap" in err and "$50" in err
    assert MARKER not in fake.objects
    assert not fake.ran("ec2", "run-instances")


def test_total_cap_reached_pauses_writes_marker_and_terminates(fake, run_cli, job_dir, monkeypatch):
    monkeypatch.setitem(cli.LINES[LINE], "daily_usd", 1000.0)
    put_job(fake, jid("big", 30), 30, hours=1.0, rate=45.0, line=LINE)  # $56.25 >= $50
    put_job(fake, jid("live", 1), 1, hours=3.0, rate=0.5, line=LINE, state=None)
    live = jid("live", 1)
    fake.add_instance(live, hours_left=2.0)
    fake.add_instance("shared-job", hours_left=2.0)  # another line's instance must survive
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
    assert st["lines_excluded"] == pytest.approx(12.5, abs=0.01)
    assert st["lines"][LINE]["total"] == pytest.approx(12.5, abs=0.01)
    assert st["total"] >= 6.25  # clamp: never below the shared jobs' own recorded spend


def test_shared_total_is_clamped_to_shared_jobs(fake):
    ctx = cli.Ctx()
    fake.budget_actual = 0.0  # Budgets lags: it has not seen anything yet
    put_job(fake, jid("p", 30), 30, hours=1.0, rate=10.0, line=LINE)
    put_job(fake, jid("s", 30), 30, hours=1.0, rate=5.0)
    st = cli.budget_check(ctx, trip=False)
    assert st["total"] == pytest.approx(6.25, abs=0.01)  # not 12.5+6.25-12.5 below the shared job's own cost


def test_line_spend_above_total_cap_is_excluded_only_up_to_the_cap(fake):
    ctx = cli.Ctx()
    fake.budget_actual = 100.0
    put_job(fake, jid("p", 30), 30, hours=1.0, rate=60.0, line=LINE)  # $75 > the $50 cap
    st = cli.budget_check(ctx, trip=False)
    assert st["lines_excluded"] == pytest.approx(50.0)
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
    assert "above the owner's limit" in capsys.readouterr().err

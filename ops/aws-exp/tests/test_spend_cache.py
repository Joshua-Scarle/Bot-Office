"""recorded_spend speed-ups: the final-job cache, the skip-by-job-id rule and parallel reads must never change
(and above all never lower) the spend figure."""
import datetime as dt
import json
import re
import time

import pytest
from awsexp_testlib import FakeAws  # noqa: F401  (puts ops/aws-exp on sys.path)

from aws_exp import alerts, cli

H = 3600


def jid(name, epoch, tail="ab12"):
    return f"{name}-{time.strftime('%m%d-%H%M%S', time.gmtime(epoch))}-{tail}"


def put_job(fake, job, launched, hours=4.0, rate=0.3, state=None, end=None):
    meta = {"job_id": job, "launched": cli.iso(launched), "deadline": cli.iso(launched + hours * H),
            "max_hours": hours}
    if rate is not None:
        meta["spot_price_usd_h"] = rate
    fake.objects[f"jobs/{job}/job.json"] = json.dumps(meta)
    if state:
        fake.objects[f"jobs/{job}/status.json"] = json.dumps({"state": state, "ts": cli.iso(end or launched)})


def reads(fake, job):
    return [c for c in fake.ran("s3", "cp") if f"/jobs/{job}/" in c[2]]


def reference_spend(ctx, since, active):
    """The pre-cache algorithm: every job of the window's months read from S3, one by one."""
    now = time.time()
    live = {r["job"] for r in active}
    months = {dt.datetime.fromtimestamp(since, dt.timezone.utc).month, dt.datetime.now(dt.timezone.utc).month}
    res = ctx.aws("s3api", "list-objects-v2", "--bucket", ctx.bucket, "--prefix", "jobs/", "--delimiter", "/",
                  region=ctx.home) or {}
    total, seen = 0.0, set()
    for pre in res.get("CommonPrefixes", []):
        job = pre["Prefix"].split("/")[1]
        m = cli.JOB_MONTH_RE.search(job)
        if m and int(m.group(1)) not in months:
            continue
        meta = cli.s3_get_json(ctx, f"jobs/{job}/job.json") or {}
        launched = cli._ts(meta.get("launched", ""))
        if not launched:
            continue
        seen.add(job)
        st = cli.s3_get_json(ctx, f"jobs/{job}/status.json") or {}
        end = cli._ts(st.get("ts", "")) if st.get("state") in cli.FINAL_STATES else None
        if end is None:
            end = now if job in live else min(now, (cli._ts(meta.get("deadline", "")) or now) + 1200)
        rate = meta.get("spot_price_usd_h") or float(ctx.cfg.get("unpriced_usd_h", 1.0))
        total += rate * max(0.0, min(end, now) - max(launched, since)) / 3600
    return total * 1.25, seen


@pytest.fixture
def jobs(fake):
    """A mixed set of jobs inside a 48 h window (all within the last 3 days, so the month filter keeps them)."""
    now = time.time()
    j = {
        "done": jid("done", now - 10 * H),
        "timeout": jid("tmo", now - 30 * H),
        "unpriced": jid("unp", now - 5 * H),
        "running": jid("run", now - 2 * H),
        "lost": jid("lost", now - 20 * H),  # no final status, instance gone: counted to deadline + 20 min
        "nometa": jid("nometa", now - 1 * H),
    }
    put_job(fake, j["done"], now - 10 * H, state="done", end=now - 8 * H)
    put_job(fake, j["timeout"], now - 30 * H, hours=24, state="timeout", end=now - 6 * H)
    put_job(fake, j["unpriced"], now - 5 * H, rate=None, state="setup_failed", end=now - 4.5 * H)
    put_job(fake, j["running"], now - 2 * H, state="running")
    put_job(fake, j["lost"], now - 20 * H, hours=4)
    fake.objects[f"jobs/{j['nometa']}/in.tar.gz"] = "<upload>"
    fake.add_instance(j["running"], launched_ago_h=2)
    return j


def active_rows(ctx):
    return cli.find_instances(ctx, states=cli.ACTIVE_STATES)


def test_total_equals_uncached_computation_cold_and_warm(fake, jobs):
    ctx = cli.Ctx()
    since = time.time() - 48 * H
    active = active_rows(ctx)
    want, want_seen = reference_spend(ctx, since, active)
    cold, cold_seen = cli.recorded_spend(ctx, since, active)
    warm, warm_seen = cli.recorded_spend(ctx, since, active)
    assert want > 0
    assert cold == pytest.approx(want, rel=1e-4) and warm == pytest.approx(want, rel=1e-4)
    assert cold_seen == warm_seen == want_seen
    assert jobs["nometa"] not in cold_seen


def test_cached_final_jobs_are_not_read_again(fake, jobs):
    ctx = cli.Ctx()
    since = time.time() - 48 * H
    active = active_rows(ctx)
    cli.recorded_spend(ctx, since, active)
    cached = json.loads((alerts.state_dir() / cli.SPEND_CACHE).read_text())["jobs"]
    assert set(cached) == {jobs["done"], jobs["timeout"], jobs["unpriced"]}
    assert cached[jobs["unpriced"]]["rate"] is None  # unpriced_usd_h is applied at use, not frozen in the cache
    fake.calls.clear()
    cli.recorded_spend(ctx, since, active)
    for k in ("done", "timeout", "unpriced"):
        assert not reads(fake, jobs[k]), k


def test_non_final_jobs_are_read_every_time(fake, jobs):
    ctx = cli.Ctx()
    since = time.time() - 48 * H
    active = active_rows(ctx)
    cli.recorded_spend(ctx, since, active)
    fake.calls.clear()
    cli.recorded_spend(ctx, since, active)
    for k in ("running", "lost"):
        keys = {c[2].rsplit("/", 1)[1] for c in reads(fake, jobs[k])}
        assert keys == {"job.json", "status.json"}, k
    assert reads(fake, jobs["nometa"])  # no job.json yet: tried again next time


def test_job_that_finishes_later_is_counted_to_its_final_ts_then_cached(fake, jobs):
    ctx = cli.Ctx()
    since = time.time() - 48 * H
    cli.recorded_spend(ctx, since, active_rows(ctx))
    now = time.time()
    fake.instances.clear()
    put_job(fake, jobs["running"], now - 2 * H, state="done", end=now - 1 * H)
    want, _ = reference_spend(ctx, since, [])
    got, _ = cli.recorded_spend(ctx, since, [])
    assert got == pytest.approx(want, rel=1e-4)
    assert jobs["running"] in json.loads((alerts.state_dir() / cli.SPEND_CACHE).read_text())["jobs"]


@pytest.mark.parametrize("garbage", ["{not json", "[]", '{"version": 1}', "\xff\xfe"])
def test_corrupt_cache_is_ignored_and_rebuilt(fake, jobs, garbage):
    ctx = cli.Ctx()
    since = time.time() - 48 * H
    active = active_rows(ctx)
    d = alerts.state_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / cli.SPEND_CACHE).write_text(garbage, errors="surrogateescape")
    want, _ = reference_spend(ctx, since, active)
    fake.calls.clear()
    got, _ = cli.recorded_spend(ctx, since, active)
    assert got == pytest.approx(want, rel=1e-4)
    assert reads(fake, jobs["done"])
    data = json.loads((d / cli.SPEND_CACHE).read_text())
    assert data["version"] == cli.SPEND_CACHE_VERSION and jobs["done"] in data["jobs"]


def test_one_bad_entry_voids_the_whole_cache(fake, jobs):
    """A cache with one bad entry is not trusted in part: a good-looking but understated entry is re-read too."""
    ctx = cli.Ctx()
    since = time.time() - 48 * H
    active = active_rows(ctx)
    want, _ = reference_spend(ctx, since, active)
    cli.recorded_spend(ctx, since, active)
    p = alerts.state_dir() / cli.SPEND_CACHE
    data = json.loads(p.read_text())
    e = data["jobs"][jobs["timeout"]]
    e["end"] = e["launched"]  # understated, still well-formed
    data["jobs"]["bogus-1204-000000-ffff"] = {"launched": "x", "end": 1, "rate": 0.3}
    p.write_text(json.dumps(data))
    fake.calls.clear()
    got, _ = cli.recorded_spend(ctx, since, active)
    assert got == pytest.approx(want, rel=1e-4)
    assert reads(fake, jobs["timeout"])


def test_cache_for_another_bucket_is_ignored(fake, jobs):
    ctx = cli.Ctx()
    since = time.time() - 48 * H
    active = active_rows(ctx)
    cli.recorded_spend(ctx, since, active)
    p = alerts.state_dir() / cli.SPEND_CACHE
    data = json.loads(p.read_text())
    data["bucket"] = "some-other-bucket"
    p.write_text(json.dumps(data))
    fake.calls.clear()
    cli.recorded_spend(ctx, since, active)
    assert reads(fake, jobs["done"])


def test_unwritable_cache_still_gives_the_right_total(fake, jobs, monkeypatch):
    ctx = cli.Ctx()
    since = time.time() - 48 * H
    active = active_rows(ctx)
    want, _ = reference_spend(ctx, since, active)
    monkeypatch.setattr(cli.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("read-only")))
    got, _ = cli.recorded_spend(ctx, since, active)
    assert got == pytest.approx(want, rel=1e-4)
    assert not (alerts.state_dir() / cli.SPEND_CACHE).exists()
    assert not list(alerts.state_dir().glob(".spend-cache.json.*.tmp"))


def test_old_jobs_are_skipped_by_id_without_any_read(fake, monkeypatch):
    monkeypatch.setattr(cli, "JOB_MONTH_RE", re.compile(r"(?!x)x"))  # month filter off: test the id rule alone
    ctx = cli.Ctx()
    now = time.time()
    since = now - 48 * H
    old = jid("old", since - cli.MAX_LAUNCH_LAG_SECS - 30 * H)  # provably ended before since
    near = jid("near", since - 20 * H)  # could still have been running at since
    odd = "hand-made-job"  # no time in the id: always read
    put_job(fake, old, since - 30 * H, hours=24, state="done", end=since + 5 * H)  # record disagrees: never read
    put_job(fake, near, since - 20 * H, hours=24, state="done", end=since + 3 * H)
    put_job(fake, odd, since + 1 * H, state="done", end=since + 2 * H)
    fake.calls.clear()
    got, seen = cli.recorded_spend(ctx, since, [])
    assert not reads(fake, old) and old not in seen
    assert reads(fake, near) and reads(fake, odd)
    assert got == pytest.approx((3 + 1) * 0.3 * 1.25, rel=1e-3)


def test_old_id_is_still_read_while_its_instance_is_live(fake):
    ctx = cli.Ctx()
    now = time.time()
    since = now - 48 * H
    old = jid("stuck", since - cli.MAX_LAUNCH_LAG_SECS - 30 * H)
    put_job(fake, old, since - 30 * H, hours=24, state="running")
    fake.add_instance(old)
    got, seen = cli.recorded_spend(ctx, since, active_rows(ctx))
    assert reads(fake, old) and old in seen
    assert got == pytest.approx(48 * 0.3 * 1.25, rel=1e-3)


def test_job_id_epoch_parsing():
    now = dt.datetime(2026, 12, 4, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()
    t = cli.job_id_epoch("my-exp-2-1203-235959-ab12", now)
    assert t == dt.datetime(2026, 12, 3, 23, 59, 59, tzinfo=dt.timezone.utc).timestamp()
    # December id seen in January: last year
    jan = dt.datetime(2027, 1, 2, tzinfo=dt.timezone.utc).timestamp()
    assert cli.job_id_epoch("x-1231-120000-0000", jan) == dt.datetime(
        2026, 12, 31, 12, tzinfo=dt.timezone.utc).timestamp()
    # up to a day of clock skew still counts as this year (the later, cautious choice)
    assert cli.job_id_epoch("x-1205-060000-0000", now) == dt.datetime(
        2026, 12, 5, 6, tzinfo=dt.timezone.utc).timestamp()
    for bad in ("hand-made-job", "x-1332-000000-0000", "x-0229-000000-0000", "x-1203-000000-ABCD",
                "x-1203-246000-0000"):
        assert cli.job_id_epoch(bad, now) is None, bad
        assert not cli.job_cannot_overlap(bad, now, now)


def test_job_cannot_overlap_margin():
    now = time.time()
    t = now - 10 * 86400
    job = jid("m", t)
    t = cli.job_id_epoch(job, now)
    worst_end = t + cli.MAX_LAUNCH_LAG_SECS + (cli.CEILINGS["hard_max_hours"] + cli.GRACE_PAD_HOURS) * H + 1200
    assert not cli.job_cannot_overlap(job, worst_end, now)
    assert cli.job_cannot_overlap(job, worst_end + 2 * H, now)


def test_launch_refuses_a_job_id_older_than_the_launch_lag(fake, run_cli, job_dir, monkeypatch):
    stale = jid("stale", time.time() - cli.MAX_LAUNCH_LAG_SECS - H)
    monkeypatch.setattr(cli, "new_job_id", lambda name=None: stale)
    rc, _out, err = run_cli("launch", "--job-dir", job_dir, "--type", "tiny", "--max-hours", "2")
    assert rc == 2 and "re-run the launch" in err
    assert not fake.ran("ec2", "run-instances")

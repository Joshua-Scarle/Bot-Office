"""recorded_spend speed-ups: the final-job cache, the skip-by-job-id rule and parallel reads must never change
(and above all never lower) the spend figure."""
import datetime as dt
import json
import subprocess
import time

import pytest
from awsexp_testlib import FakeAws, Proc  # noqa: F401  (puts ops/aws-exp on sys.path)

from aws_exp import alerts, cli

H = 3600
PAD = 0.5 * H + 1200  # reaper grace + 20 min: an unfinished job whose instance is gone counts to deadline + PAD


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
    """The pre-cache algorithm without any filter: every job read from S3, one by one."""
    now = time.time()
    live = {r["job"] for r in active}
    res = ctx.aws("s3api", "list-objects-v2", "--bucket", ctx.bucket, "--prefix", "jobs/", "--delimiter", "/",
                  region=ctx.home) or {}
    total, seen = 0.0, set()
    for pre in res.get("CommonPrefixes", []):
        job = pre["Prefix"].split("/")[1]
        meta = cli.s3_get_json(ctx, f"jobs/{job}/job.json") or {}
        launched = cli._ts(meta.get("launched", ""))
        if not launched:
            continue
        seen.add(job)
        st = cli.s3_get_json(ctx, f"jobs/{job}/status.json") or {}
        end = cli._ts(st.get("ts", "")) if st.get("state") in cli.FINAL_STATES else None
        if end is None:
            end = now if job in live else min(now, (cli._ts(meta.get("deadline", "")) or now) + PAD)
        rate = meta.get("spot_price_usd_h") or float(ctx.cfg.get("unpriced_usd_h", 1.0))
        total += rate * max(0.0, min(end, now) - max(launched, since)) / 3600
    return total * 1.25, seen


@pytest.fixture
def jobs(fake):
    """A mixed set of jobs inside a 48 h window."""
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
    # "lost" is settled too: instance gone, deadline + 20 min past (see test_settled_unfinished_job_*)
    assert set(cached) == {jobs["done"], jobs["timeout"], jobs["unpriced"], jobs["lost"]}
    assert cached[jobs["unpriced"]]["rate"] is None  # unpriced_usd_h is applied at use, not frozen in the cache
    fake.calls.clear()
    cli.recorded_spend(ctx, since, active)
    for k in ("done", "timeout", "unpriced"):
        assert not reads(fake, jobs[k]), k


def test_warm_run_reads_only_unsettled_jobs(fake, jobs):
    """Warm: the live job's job.json comes from the meta cache and its status is not needed (it counts to now);
    "lost" is settled; only the young folder with no job.json is tried again."""
    ctx = cli.Ctx()
    since = time.time() - 48 * H
    active = active_rows(ctx)
    cli.recorded_spend(ctx, since, active)
    fake.calls.clear()
    cli.recorded_spend(ctx, since, active)
    for k in ("running", "lost", "done", "timeout", "unpriced"):
        assert not reads(fake, jobs[k]), k
    assert [c[2].rsplit("/", 1)[1] for c in reads(fake, jobs["nometa"])] == ["job.json"]
    assert len(fake.ran("s3", "cp")) == 1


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


@pytest.mark.parametrize("garbage", [b"{not json", b"[]", b'{"version": 1}', b"\xff\xfe"])
def test_corrupt_cache_is_ignored_and_rebuilt(fake, jobs, garbage):
    ctx = cli.Ctx()
    since = time.time() - 48 * H
    active = active_rows(ctx)
    d = alerts.state_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / cli.SPEND_CACHE).write_bytes(garbage)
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


def test_old_jobs_are_skipped_by_id_without_any_read(fake):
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


def test_last_months_id_launched_this_month_is_counted(fake, monkeypatch):
    """No month filter: an id made Nov 30 whose job launched Dec 1 (inside the launch lag) counts in December,
    though it is not live any more and AWS Budgets may still lag."""
    utc = dt.timezone.utc
    now = dt.datetime(2026, 12, 2, 12, tzinfo=utc).timestamp()
    monkeypatch.setattr(cli.time, "time", lambda: now)
    since = dt.datetime(2026, 12, 1, tzinfo=utc).timestamp()  # budget_check's month start
    job = "nov-job-1130-220000-ab12"
    put_job(fake, job, since + 1 * H, hours=8, state="done", end=since + 5 * H)
    ctx = cli.Ctx()
    got, seen = cli.recorded_spend(ctx, since, [])
    assert job in seen
    assert got == pytest.approx(4 * 0.3 * 1.25, rel=1e-6)


@pytest.mark.parametrize("which", ["job.json", "status.json"])
@pytest.mark.parametrize("err", ["An error occurred (SlowDown) when calling the GetObject operation: Please reduce "
                                 "your request rate", "(Timeout) no answer from the AWS CLI in 60 s"])
def test_failed_job_read_fails_closed(fake, jobs, monkeypatch, which, err):
    """A read error other than "no such object" must not drop the job: recorded_spend and budget_check raise."""
    real = fake.run
    bad = f"/jobs/{jobs['done']}/{which}"

    def run(*args, **kw):
        a = [str(x) for x in args]
        if a[:2] == ["s3", "cp"] and a[2].endswith(bad):
            if "Timeout" in err:
                raise cli.AwsError(a, err)  # what Aws.run raises on a timeout
            return Proc(254, "", err)
        return real(*args, **kw)
    monkeypatch.setattr(fake, "run", run)
    ctx = cli.Ctx()
    active = active_rows(ctx)
    with pytest.raises(cli.ExpError):
        cli.recorded_spend(ctx, time.time() - 48 * H, active)
    with pytest.raises(cli.ExpError):
        cli.budget_check(ctx)
    assert not fake.ran("s3", "cp", "-")  # no kill-switch marker written from a partial figure


def test_missing_status_is_absent_not_an_error(fake):
    """404 on status.json is normal (not written yet): the job counts to deadline + PAD, no error."""
    ctx = cli.Ctx()
    now = time.time()
    job = jid("nostat", now - 10 * H)
    put_job(fake, job, now - 10 * H, hours=4)
    got, seen = cli.recorded_spend(ctx, now - 48 * H, [])
    assert job in seen and got == pytest.approx((4 + PAD / H) * 0.3 * 1.25, rel=1e-3)


def test_live_job_with_final_status_counts_to_now_and_is_not_cached(fake):
    ctx = cli.Ctx()
    now = time.time()
    since = now - 48 * H
    job = jid("stuck", now - 6 * H)
    put_job(fake, job, now - 6 * H, state="done", end=now - 5 * H)  # final status, but shutdown failed
    fake.add_instance(job, launched_ago_h=6)
    got, _ = cli.recorded_spend(ctx, since, active_rows(ctx))
    assert got == pytest.approx(6 * 0.3 * 1.25, rel=1e-3)
    cache = alerts.state_dir() / cli.SPEND_CACHE
    assert not cache.exists() or job not in json.loads(cache.read_text())["jobs"]
    # once gone, it is counted to its final ts and cached
    fake.instances.clear()
    got, _ = cli.recorded_spend(ctx, since, [])
    assert got == pytest.approx(1 * 0.3 * 1.25, rel=1e-3)
    assert job in json.loads(cache.read_text())["jobs"]


def test_cached_job_that_is_live_again_is_read_and_counted_to_now(fake):
    ctx = cli.Ctx()
    now = time.time()
    since = now - 48 * H
    job = jid("back", now - 6 * H)
    put_job(fake, job, now - 6 * H, state="done", end=now - 5 * H)
    cli.recorded_spend(ctx, since, [])  # cached as final
    fake.add_instance(job, launched_ago_h=6)
    fake.calls.clear()
    got, _ = cli.recorded_spend(ctx, since, active_rows(ctx))
    assert not [c for c in reads(fake, job) if c[2].endswith("/status.json")]  # live: counts to now whatever its status (job.json is cached)
    assert got == pytest.approx(6 * 0.3 * 1.25, rel=1e-3)


@pytest.mark.parametrize("rate", [-0.5, 0, "0.3", True, None])
def test_bad_spot_rate_is_priced_as_unpriced(fake, rate):
    ctx = cli.Ctx()
    now = time.time()
    job = jid("rate", now - 4 * H)
    put_job(fake, job, now - 4 * H, rate=None, state="done", end=now - 2 * H)
    meta = json.loads(fake.objects[f"jobs/{job}/job.json"])
    if rate is not None:
        meta["spot_price_usd_h"] = rate
    fake.objects[f"jobs/{job}/job.json"] = json.dumps(meta)
    got, _ = cli.recorded_spend(ctx, now - 48 * H, [])
    unpriced = float(ctx.cfg.get("unpriced_usd_h", 1.0))
    assert got == pytest.approx(2 * unpriced * 1.25, rel=1e-3)


def test_aws_run_times_out_with_a_clear_error(monkeypatch):
    seen = {}

    def hang(cmd, *a, **kw):
        seen["timeout"] = kw.get("timeout")
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    monkeypatch.setattr(cli.subprocess, "run", hang)
    aws = cli.Aws()
    with pytest.raises(cli.AwsError) as e:
        aws.run("s3", "cp", "s3://b/k", "-")
    assert seen["timeout"] == cli.AWS_TIMEOUT_SECS == 60
    assert e.value.code == "Timeout" and "60 s" in str(e.value)
    with pytest.raises(cli.AwsError):
        aws("sts", "get-caller-identity")
    with pytest.raises(cli.AwsError):
        aws.run("s3", "sync", "a", "b", timeout=None)
    assert seen["timeout"] is None  # bulk transfers may opt out of the limit


def test_kill_switch_check_fails_closed_on_timeout(fake, monkeypatch):
    real = fake.run

    def run(*args, **kw):
        if [str(x) for x in args[:2]] == ["s3api", "head-object"]:
            raise cli.AwsError(["s3api", "head-object"], "(Timeout) no answer from the AWS CLI in 60 s")
        return real(*args, **kw)
    monkeypatch.setattr(fake, "run", run)
    with pytest.raises(cli.ExpError):
        cli.killswitch_marker(cli.Ctx())


# ---------------------------------------------------------------- settled unfinished / never-launched jobs, meta cache

def spend_cache():
    p = alerts.state_dir() / cli.SPEND_CACHE
    return json.loads(p.read_text())["jobs"] if p.exists() else {}


def test_settled_unfinished_job_is_cached_at_its_deadline_bound(fake):
    """No final status, instance gone, deadline + PAD past: end is fixed at deadline + PAD, so it is cached
    with that end and not read again; a final status written later (earlier ts) never shortens it."""
    ctx = cli.Ctx()
    now = time.time()
    since = now - 48 * H
    job = jid("lost", now - 20 * H)
    put_job(fake, job, now - 20 * H, hours=4)
    want = (4 + PAD / H) * 0.3 * 1.25
    got, seen = cli.recorded_spend(ctx, since, [])
    assert got == pytest.approx(want, rel=1e-3) and job in seen
    e = spend_cache()[job]
    assert e["end"] == pytest.approx(cli._ts(cli.iso(now - 16 * H)) + PAD, abs=1)
    put_job(fake, job, now - 20 * H, hours=4, state="done", end=now - 19 * H)
    fake.calls.clear()
    got, seen = cli.recorded_spend(ctx, since, [])
    assert not reads(fake, job) and job in seen
    assert got == pytest.approx(want, rel=1e-3)


def test_unfinished_job_before_its_deadline_is_not_cached(fake):
    """Instance gone but deadline + 20 min not reached: the end still moves (to now), so it is read every time."""
    ctx = cli.Ctx()
    now = time.time()
    job = jid("early", now - 1 * H)
    put_job(fake, job, now - 1 * H, hours=4)
    got, _ = cli.recorded_spend(ctx, now - 48 * H, [])
    assert got == pytest.approx(1 * 0.3 * 1.25, rel=1e-2)
    assert job not in spend_cache()
    fake.calls.clear()
    cli.recorded_spend(ctx, now - 48 * H, [])
    assert [c[2].rsplit("/", 1)[1] for c in reads(fake, job)] == ["status.json"]  # job.json: meta cache


def test_unfinished_job_without_deadline_is_not_cached(fake):
    ctx = cli.Ctx()
    now = time.time()
    job = jid("nodl", now - 30 * H)
    put_job(fake, job, now - 30 * H, hours=4)
    meta = json.loads(fake.objects[f"jobs/{job}/job.json"])
    del meta["deadline"]
    fake.objects[f"jobs/{job}/job.json"] = json.dumps(meta)
    got, _ = cli.recorded_spend(ctx, now - 48 * H, [])
    assert got == pytest.approx(30 * 0.3 * 1.25, rel=1e-2)  # counted to now, as before
    assert job not in spend_cache()


def test_live_job_past_its_deadline_is_not_cached_until_gone(fake):
    ctx = cli.Ctx()
    now = time.time()
    since = now - 48 * H
    job = jid("overrun", now - 10 * H)
    put_job(fake, job, now - 10 * H, hours=4)  # deadline 6 h ago, no status, instance still up
    fake.add_instance(job, launched_ago_h=10)
    got, _ = cli.recorded_spend(ctx, since, active_rows(ctx))
    assert got == pytest.approx(10 * 0.3 * 1.25, rel=1e-3)
    assert job not in spend_cache()
    fake.instances.clear()
    got, _ = cli.recorded_spend(ctx, since, [])
    assert got == pytest.approx((4 + PAD / H) * 0.3 * 1.25, rel=1e-3)
    assert job in spend_cache()


def test_settled_entry_is_ignored_when_the_job_is_live_again(fake):
    ctx = cli.Ctx()
    now = time.time()
    since = now - 48 * H
    job = jid("zombie", now - 20 * H)
    put_job(fake, job, now - 20 * H, hours=4)
    cli.recorded_spend(ctx, since, [])
    assert job in spend_cache()
    fake.add_instance(job, launched_ago_h=20)
    got, _ = cli.recorded_spend(ctx, since, active_rows(ctx))
    assert got == pytest.approx(20 * 0.3 * 1.25, rel=1e-3)  # to now, not to the cached deadline bound


def test_never_launched_folder_is_cached_as_zero(fake):
    """A job folder with no job.json whose id is older than the launch lag + 2 h can never launch: cached as a
    zero-length span (valid in the v1 cache format) and not read again. Younger ones and ids that do not parse
    are read every time."""
    ctx = cli.Ctx()
    now = time.time()
    since = now - 48 * H
    old = jid("refused", now - cli.NEVER_LAUNCHED_SECS - 1 * H)
    young = jid("waiting", now - cli.MAX_LAUNCH_LAG_SECS + 1 * H)  # may still be in a slot wait
    odd = "hand-made-noid"
    for j in (old, young, odd):
        fake.objects[f"jobs/{j}/in.tar.gz"] = "<upload>"
    assert not cli.job_cannot_overlap(old, since, now)
    got, seen = cli.recorded_spend(ctx, since, [])
    assert got == 0 and not seen & {old, young, odd}
    cache = spend_cache()
    assert set(cache) == {old}
    assert cache[old]["end"] == cache[old]["launched"] and cache[old]["rate"] is None
    assert cli.load_spend_cache(ctx.bucket) == cache  # passes the v1 validity check
    fake.calls.clear()
    got, seen = cli.recorded_spend(ctx, since, [])
    assert got == 0 and old not in seen
    assert not reads(fake, old) and reads(fake, young) and reads(fake, odd)


def test_never_launched_margin():
    assert cli.NEVER_LAUNCHED_SECS >= cli.MAX_LAUNCH_LAG_SECS + 2 * H


def test_never_launched_job_live_is_not_cached_and_counts_as_unrecorded(fake):
    ctx = cli.Ctx()
    now = time.time()
    job = jid("norecord", now - cli.NEVER_LAUNCHED_SECS - 1 * H)
    fake.objects[f"jobs/{job}/in.tar.gz"] = "<upload>"
    fake.add_instance(job, launched_ago_h=2)  # an instance with no job.json (should not happen; fail closed)
    st = cli.budget_check(ctx, trip=False)
    assert job not in spend_cache()
    assert st["running"] >= 2 * 1.0 - 0.01  # unrecorded: at least unpriced $1/h x 2 h


def test_cached_zero_entry_is_ignored_once_live(fake):
    ctx = cli.Ctx()
    now = time.time()
    job = jid("late", now - cli.NEVER_LAUNCHED_SECS - 1 * H)
    fake.objects[f"jobs/{job}/in.tar.gz"] = "<upload>"
    cli.recorded_spend(ctx, now - 48 * H, [])
    assert job in spend_cache()
    fake.add_instance(job, launched_ago_h=2)
    fake.calls.clear()
    st = cli.budget_check(ctx, trip=False)
    assert reads(fake, job)  # re-read, not served from the cache
    assert st["running"] >= 2 * 1.0 - 0.01


# ---------------------------------------------------------------- job.json meta cache

def test_live_job_meta_is_read_once_across_spend_remaining_and_estimate(fake):
    ctx = cli.Ctx()
    now = time.time()
    job = jid("live", now - 2 * H)
    put_job(fake, job, now - 2 * H, hours=4, state="running")
    meta = json.loads(fake.objects[f"jobs/{job}/job.json"])
    meta.update(worst_usd_h=0.9, disk_gb=40)
    fake.objects[f"jobs/{job}/job.json"] = json.dumps(meta)
    fake.add_instance(job, launched_ago_h=2, hours_left=2)
    st = cli.budget_check(ctx, trip=False)
    assert [c[2].rsplit("/", 1)[1] for c in reads(fake, job)] == ["job.json"]  # no status.json while live
    fake.calls.clear()
    st = cli.budget_check(ctx, trip=False)
    worst = cli.remaining_worst(ctx, st["active"], now=now)
    est = cli.running_estimate(ctx, st["active"])
    assert not reads(fake, job)
    assert worst == pytest.approx(0.9 * (2 + cli.GRACE_PAD_HOURS), rel=1e-2)
    assert est[0][1] == pytest.approx(0.3)
    assert st["running"] == pytest.approx(2 * 0.3 * 1.25, rel=1e-2)


def test_meta_cache_skips_records_without_launch_time(fake):
    ctx = cli.Ctx()
    fake.objects["jobs/a/job.json"] = json.dumps({"worst_usd_h": 1.0})
    assert cli.job_metas(ctx, ["a", "b"]) == {"a": {"worst_usd_h": 1.0}}
    assert "a" not in cli.load_meta_cache(ctx.bucket)
    fake.calls.clear()
    cli.job_metas(ctx, ["a"])
    assert fake.ran("s3", "cp")  # read again


@pytest.mark.parametrize("garbage", [b"{not json", b"[]", b'{"version": 1}', b"\xff\xfe"])
def test_corrupt_meta_cache_is_ignored(fake, garbage):
    ctx = cli.Ctx()
    now = time.time()
    job = jid("m", now - 2 * H)
    put_job(fake, job, now - 2 * H, rate=0.5, state="running")
    d = alerts.state_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / cli.META_CACHE).write_bytes(garbage)
    assert cli.job_metas(ctx, [job])[job]["spot_price_usd_h"] == 0.5
    assert job in cli.load_meta_cache(ctx.bucket)


def test_meta_cache_with_one_bad_entry_is_not_trusted(fake):
    ctx = cli.Ctx()
    now = time.time()
    job = jid("m", now - 2 * H)
    put_job(fake, job, now - 2 * H, rate=0.5, state="running")
    cli.job_metas(ctx, [job])
    p = alerts.state_dir() / cli.META_CACHE
    data = json.loads(p.read_text())
    data["jobs"]["bad"] = {"launched": "not a time"}
    p.write_text(json.dumps(data))
    assert cli.load_meta_cache(ctx.bucket) == {}


def test_meta_cache_for_another_bucket_is_ignored(fake):
    ctx = cli.Ctx()
    now = time.time()
    job = jid("m", now - 2 * H)
    put_job(fake, job, now - 2 * H, state="running")
    cli.job_metas(ctx, [job])
    assert cli.load_meta_cache("other-bucket") == {}


def test_failed_job_json_read_with_meta_cached_still_fails_closed_on_status(fake, monkeypatch):
    """With job.json cached, a failing status.json read of an unsettled job still raises."""
    ctx = cli.Ctx()
    now = time.time()
    job = jid("flaky", now - 1 * H)
    put_job(fake, job, now - 1 * H, hours=4)
    cli.recorded_spend(ctx, now - 48 * H, [])
    real = fake.run

    def run(*args, **kw):
        a = [str(x) for x in args]
        if a[:2] == ["s3", "cp"] and a[2].endswith(f"/jobs/{job}/status.json"):
            return Proc(254, "", "An error occurred (SlowDown) when calling the GetObject operation")
        return real(*args, **kw)
    monkeypatch.setattr(fake, "run", run)
    with pytest.raises(cli.ExpError):
        cli.recorded_spend(ctx, now - 48 * H, [])


# ---------------------------------------------------------------- budget_check fixed calls

def test_budget_check_makes_each_fixed_call_once(fake, jobs):
    ctx = cli.Ctx()
    ctx.account  # resolved once per process
    fake.calls.clear()
    st = cli.budget_check(ctx, trip=False)
    assert st["source"] == "AWS Budgets"
    assert len(fake.ran("s3api", "list-objects-v2")) == 1
    assert len(fake.ran("budgets", "describe-budget")) == 1
    assert len(fake.ran("ec2", "describe-instances")) == len(ctx.spend_regions)


def test_budget_check_parallel_matches_reference(fake, jobs):
    ctx = cli.Ctx()
    active = active_rows(ctx)
    st = cli.budget_check(ctx, trip=False)
    since = max(cli.month_start().timestamp(), time.time() - 48 * H)
    want, _ = reference_spend(ctx, since, active)
    assert st["running"] == pytest.approx(want, rel=1e-3)
    assert st["total"] == pytest.approx(fake.budget_actual + want, rel=1e-3)


def test_budget_check_unreadable_budget_still_falls_back(fake, jobs):
    fake.fail["budgets describe-budget"] = "An error occurred (AccessDeniedException) when calling DescribeBudget"
    ctx = cli.Ctx()
    st = cli.budget_check(ctx, trip=False)
    assert st["source"].startswith("local estimate") and st["actual"] == 0.0


# ---------------------------------------------------------------- review 3: settle bound, 404-only zero, regions

def test_pad_matches_the_reaper_grace():
    assert cli.UNFINISHED_PAD_SECS == PAD == cli.GRACE_PAD_HOURS * H + 1200


def test_unfinished_job_inside_the_reaper_grace_is_not_settled(fake):
    """Deadline + 25 min past, no final status, instance not seen: the reaper may still have had it up until now
    (grace 30 min), so it counts to now and is not cached."""
    ctx = cli.Ctx()
    now = time.time()
    job = jid("grace", now - 4 * H - 25 * 60)
    put_job(fake, job, now - 4 * H - 25 * 60, hours=4)
    got, _ = cli.recorded_spend(ctx, now - 48 * H, [])
    assert got == pytest.approx((4 * H + 25 * 60) / H * 0.3 * 1.25, rel=1e-2)
    assert job not in spend_cache()


def test_final_status_later_than_the_deadline_bound_is_honoured_not_cut(fake):
    """The unsafe direction: a final status whose ts is past deadline + PAD (e.g. a stuck reaper) counts to that
    ts, and is cached with that end, never cut to the deadline bound."""
    ctx = cli.Ctx()
    now = time.time()
    since = now - 48 * H
    job = jid("late", now - 20 * H)
    late_end = now - 16 * H + 3 * H  # deadline + 3 h, well past deadline + PAD
    put_job(fake, job, now - 20 * H, hours=4, state="done", end=late_end)
    want = 7 * 0.3 * 1.25
    got, _ = cli.recorded_spend(ctx, since, [])
    assert got == pytest.approx(want, rel=1e-3)
    assert spend_cache()[job]["end"] == pytest.approx(late_end, abs=1)
    fake.calls.clear()
    got, _ = cli.recorded_spend(ctx, since, [])
    assert not reads(fake, job) and got == pytest.approx(want, rel=1e-3)


@pytest.mark.parametrize("body", ["{not json", "[]", '{"job_id": "x"}', '{"launched": "not a time"}', ""])
def test_present_but_invalid_job_json_fails_closed_and_is_never_cached(fake, body):
    """Only a real 404 makes an old job folder a never-launched zero; a job.json that exists but is not a valid
    record raises (budget_check fails closed) and nothing is cached for it."""
    ctx = cli.Ctx()
    now = time.time()
    job = jid("broken", now - cli.NEVER_LAUNCHED_SECS - 1 * H)
    fake.objects[f"jobs/{job}/job.json"] = body
    with pytest.raises(cli.ExpError):
        cli.recorded_spend(ctx, now - 48 * H, [])
    with pytest.raises(cli.ExpError):
        cli.budget_check(ctx, trip=False)
    assert job not in spend_cache()
    assert job not in cli.load_meta_cache(ctx.bucket)


def test_spend_regions_cover_every_region_a_launch_can_use(fake):
    text = fake.config_path.read_text()
    text = text.replace('candidate_regions = ["us-east-1"]', 'candidate_regions = ["us-east-1", "us-east-2"]')
    text = text.replace('home_region = "us-east-1"', 'home_region = "us-west-2"')
    fake.config_path.write_text(text)
    ctx = cli.Ctx()
    assert set(ctx.spend_regions) == {"us-east-1", "us-east-2", "us-west-2"}
    assert set(ctx.regions) <= set(ctx.spend_regions)
    for region in ("cheapest", None):  # plan_candidates picks only from these
        assert {c[0] for c in cli.plan_candidates(ctx, "c7a.4xlarge", region)} <= set(ctx.spend_regions)


def test_budget_check_scans_every_launch_region(fake, monkeypatch):
    text = fake.config_path.read_text()
    fake.config_path.write_text(text.replace('home_region = "us-east-1"', 'home_region = "us-west-2"'))
    ctx = cli.Ctx()
    seen = []
    real = cli.find_instances

    def spy(ctx, *a, regions=None, **kw):
        seen.append(list(regions or ctx.regions))
        return real(ctx, *a, regions=regions, **kw)
    monkeypatch.setattr(cli, "find_instances", spy)
    cli.budget_check(ctx, trip=False)
    assert seen and set(seen[0]) == set(ctx.spend_regions) == {"us-east-1", "us-west-2"}


def test_untagged_live_instance_blocks_settling_and_is_counted(fake):
    """An active printpilot-exp instance without an exp-job-id tag could be any job's: nothing new is cached
    while it is up, and budget_check counts it itself (unrecorded, at least unpriced_usd_h)."""
    ctx = cli.Ctx()
    now = time.time()
    since = now - 48 * H
    done = jid("done", now - 10 * H)
    lost = jid("lost", now - 20 * H)
    put_job(fake, done, now - 10 * H, state="done", end=now - 8 * H)
    put_job(fake, lost, now - 20 * H, hours=4)
    fake.add_instance("x", launched_ago_h=3)
    fake.instances[-1]["Tags"] = [t for t in fake.instances[-1]["Tags"] if t["Key"] != "exp-job-id"]
    active = active_rows(ctx)
    assert [r["job"] for r in active] == ["?"]
    got, seen = cli.recorded_spend(ctx, since, active)
    assert got == pytest.approx((2 + 4 + PAD / H) * 0.3 * 1.25, rel=1e-3) and {done, lost} <= seen
    assert spend_cache() == {}
    st = cli.budget_check(ctx, trip=False)
    assert st["running"] >= 3 * 1.0 - 0.01  # the untagged instance: unpriced $1/h x 3 h at least
    assert spend_cache() == {}
    fake.instances.clear()
    cli.recorded_spend(ctx, since, [])
    assert {done, lost} <= set(spend_cache())


def test_budget_check_resolves_the_account_once_before_its_threads(fake):
    ctx = cli.Ctx()
    cli.budget_check(ctx, trip=False)
    sts = [i for i, c in enumerate(fake.calls) if c[:2] == ["sts", "get-caller-identity"]]
    assert sts == [0]  # once, and before any of the parallel calls


def test_concurrent_budget_checks_agree_with_the_reference(fake, jobs):
    """Several budget checks at once (reap and launches; separate Ctx, shared state dir): each gets the uncached
    figure, and the caches they write together stay valid."""
    from concurrent.futures import ThreadPoolExecutor
    ref_ctx = cli.Ctx()
    since = max(cli.month_start().timestamp(), time.time() - 48 * H)
    want, _ = reference_spend(ref_ctx, since, active_rows(ref_ctx))
    with ThreadPoolExecutor(max_workers=6) as pool:
        sts = list(pool.map(lambda _: cli.budget_check(cli.Ctx(), trip=False), range(6)))
    for st in sts:
        assert st["running"] == pytest.approx(want, rel=1e-3)
    st = cli.budget_check(cli.Ctx(), trip=False)  # warm, after the concurrent writes
    assert st["running"] == pytest.approx(want, rel=1e-3)
    cache = cli.load_spend_cache(ref_ctx.bucket)  # still valid as a whole after the concurrent merges
    assert {jobs["done"], jobs["timeout"], jobs["unpriced"], jobs["lost"]} <= set(cache)
    assert jobs["running"] not in cache

"""1.1.2: bots start again on their own when a usage limit resets (Dec 5 Antigravity quota outage).

Compact reset durations are read, usage-limit parks have their own hourly bucket, not_before is UTC and
compared as instants, and a limit without a stated reset retries for 5h45m."""
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone

import pytest
from test_retries import Scripted, provider_error

from botoffice import continuation, failures
from botoffice import store as store_mod
from botoffice.config import Settings
from botoffice.domain import JobStatus, Slot
from botoffice.providers.base import RunResult
from botoffice.scheduler import Scheduler
from botoffice.store import USAGE_RELEASE_STAGGER_SECONDS, JobStore

NOW = datetime(2026, 12, 5, 21, 30, tzinfo=UTC)
EASTERN = timezone(timedelta(hours=-5))
PLUS1 = timezone(timedelta(hours=1))
PLUS5 = timezone(timedelta(hours=5))
ANTIGRAVITY = ("Individual quota reached. Please upgrade your subscription to increase your limits. "
               "Resets in 2h37m9s.")


# --- 1. compact and compound reset durations ---

@pytest.mark.parametrize(("text", "want"), [
    (ANTIGRAVITY, timedelta(hours=2, minutes=37, seconds=9)),
    ("Individual quota reached. Resets in 1h58m56s.", timedelta(hours=1, minutes=58, seconds=56)),
    ("quota reached, resets in 45m", timedelta(minutes=45)),
    ("quota reached, try again in 30s", timedelta(seconds=30)),
    ("quota reached, resets in 1d2h3m", timedelta(days=1, hours=2, minutes=3)),
    ("quota reached, resets in 2h 30m", timedelta(hours=2, minutes=30)),
    ("limit reached, try again in 2 hours and 15 minutes", timedelta(hours=2, minutes=15)),
    ("limit reached, try again in 2 hours, and 15 minutes.", timedelta(hours=2, minutes=15)),
    ("limit reached, resets in 1d, 2h, 3m", timedelta(days=1, hours=2, minutes=3)),
    ("model available in about 2h 5m", timedelta(hours=2, minutes=5)),
    ("try again in 3 hours", timedelta(hours=3)),  # the pre-1.1.2 form still works
    ("retry in 1.5 hours", timedelta(hours=1, minutes=30)),
    ("resets in 2h. Then 5m later something", timedelta(hours=2)),  # stops at the sentence end
])
def test_compact_and_compound_durations(text, want):
    assert failures.parse_reset(text, NOW) == NOW + want


@pytest.mark.parametrize("text", [
    "retry in 500ms", "resets in 2 months", "try again in 5 models", "resets in 0s", "resets in 0h0m",
    "available in our plan", "rate limited",
])
def test_not_a_reset_duration(text):
    assert failures.parse_reset(text, NOW) is None


def test_a_zero_duration_keeps_searching_for_a_later_one():
    assert failures.parse_reset("resets in 0s; try again in 10 minutes", NOW) == NOW + timedelta(minutes=10)


def test_re_in_stays_exported():
    assert failures.RE_IN.search("try again in 3 hours")


def test_antigravity_text_is_classified_and_parked_until_its_reset():
    assert failures.classify(ANTIGRAVITY, 1) == failures.USAGE_LIMIT
    reset = failures.parse_reset(ANTIGRAVITY, NOW)
    assert failures.retry_at(failures.USAGE_LIMIT, 0, reset, NOW) == reset + failures.USAGE_GRACE


# --- 3. UTC not_before, compared as instants ---

def test_retry_at_answers_in_utc():
    clock = failures.parse_reset("resets 6:10pm", NOW)  # a New York clock time
    assert clock.utcoffset() != timedelta(0)
    for reset in (clock, (NOW + timedelta(hours=1)).astimezone(PLUS1)):
        when = failures.retry_at(failures.USAGE_LIMIT, 0, reset, NOW.astimezone(EASTERN))
        assert when.utcoffset() == timedelta(0) and when == reset + failures.USAGE_GRACE
    fallback = failures.retry_at(failures.USAGE_LIMIT, 0, None, NOW.astimezone(EASTERN))
    assert fallback.utcoffset() == timedelta(0) and fallback == NOW + failures.USAGE_FALLBACK_DELAYS[0]
    assert failures.retry_at(failures.PROVIDER_ERROR, 0, None, NOW.astimezone(PLUS1)).utcoffset() == timedelta(0)


def _store(settings):
    settings.ensure_dirs()
    return JobStore(settings.data_dir / "agentdesk.sqlite3")


def _raw_not_before(store, job_id):
    with closing(store._connect()) as db:
        return db.execute("SELECT not_before FROM jobs WHERE id=?", (str(job_id),)).fetchone()[0]


def _set_raw(store, job_id, not_before, kind=failures.USAGE_LIMIT):
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='queued', failure_kind=?, not_before=? WHERE id=?",
                   (kind, not_before, str(job_id)))
        db.commit()


@pytest.mark.parametrize("zone", [EASTERN, PLUS1, None])
def test_requeue_stores_not_before_in_utc(settings, zone):
    store = _store(settings)
    job = store.create("x", "codex")
    assert store.claim(Slot.DESKTOP_1, {"codex"}).id == job.id
    moment = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=2)
    given = moment.astimezone(zone) if zone else moment.replace(tzinfo=None)  # naive is taken as UTC
    assert store.requeue(job.id, given, failures.USAGE_LIMIT, error="limit", reply_text=None, max_per_hour=5)
    raw = _raw_not_before(store, job.id)
    assert raw == moment.isoformat() and raw.endswith("+00:00")
    events = [e for e in store.list_events(job.id) if e["kind"] == "retry"]
    assert events[-1]["not_before"] == moment.isoformat()
    with closing(store._connect()) as db:
        assert db.execute("SELECT not_before FROM job_attempts WHERE job_id=?", (str(job.id),)).fetchone()[0] == raw


def _freeze(monkeypatch, moment):
    monkeypatch.setattr(store_mod, "now", lambda: moment)


def test_claim_does_not_wake_an_old_minus_five_row_early(settings, monkeypatch):
    store = _store(settings)
    job = store.create("x", "codex")
    stamp = datetime.now(UTC)
    future = stamp + timedelta(hours=1)
    raw = future.astimezone(EASTERN).isoformat()
    assert raw < stamp.isoformat()  # as text it sorts before now: the pre-1.1.2 claim took it 5 hours early
    _set_raw(store, job.id, raw)
    assert store.claim(Slot.DESKTOP_1, {"codex"}) is None
    _freeze(monkeypatch, future + timedelta(seconds=1))
    claimed = store.claim(Slot.DESKTOP_1, {"codex"})
    assert claimed is not None and claimed.id == job.id


def test_claim_takes_a_due_plus_five_row(settings):
    store = _store(settings)
    job = store.create("x", "codex")
    stamp = datetime.now(UTC)
    raw = (stamp - timedelta(minutes=30)).astimezone(PLUS5).isoformat()
    assert raw > stamp.isoformat()  # as text it sorts after now: the pre-1.1.2 claim left it waiting
    _set_raw(store, job.id, raw)
    assert store.claim(Slot.DESKTOP_1, {"codex"}).id == job.id


def test_claim_why_compares_instants(settings):
    store = _store(settings)
    bot = store.create_bot("Ada", "", "codex", None)
    job = store.create("x", "codex", bot_id=bot.id)
    stamp = datetime.now(UTC)
    _set_raw(store, job.id, (stamp + timedelta(hours=1)).astimezone(EASTERN).isoformat())
    [item], _ = store.claim_blockers(bot.id, {"codex"})
    assert any("is in the future (a usage-limit park)" in why for why in item["why"]), item["why"]
    _set_raw(store, job.id, (stamp - timedelta(minutes=30)).astimezone(PLUS5).isoformat())
    [item], _ = store.claim_blockers(bot.id, {"codex"})
    assert not any("is in the future" in why for why in item["why"]), item["why"]


def test_is_held_compares_instants():
    stamp = datetime.now(UTC)
    ahead_et = (stamp + timedelta(hours=1)).astimezone(EASTERN).isoformat()
    past_plus5 = (stamp - timedelta(minutes=30)).astimezone(PLUS5).isoformat()
    assert continuation.is_held(failures.USAGE_LIMIT, ahead_et, stamp)
    assert continuation.is_held(failures.BUDGET, ahead_et, stamp)
    assert not continuation.is_held(failures.USAGE_LIMIT, past_plus5, stamp)
    assert continuation.is_held(failures.USAGE_LIMIT, (stamp + timedelta(hours=1)).replace(tzinfo=None).isoformat(),
                                stamp)  # naive = UTC
    assert continuation.is_held(failures.USAGE_LIMIT, ahead_et)  # default stamp is now
    assert not continuation.is_held(failures.USAGE_LIMIT, None, stamp)


def test_held_bots_compares_instants(settings):
    store = _store(settings)
    ahead, past = store.create_bot("Ahead", "", "codex", None), store.create_bot("Past", "", "codex", None)
    stamp = datetime.now(UTC)
    one = store.create("x", "codex", bot_id=ahead.id)
    two = store.create("y", "codex", bot_id=past.id)
    _set_raw(store, one.id, (stamp + timedelta(hours=1)).astimezone(EASTERN).isoformat())
    _set_raw(store, two.id, (stamp - timedelta(minutes=30)).astimezone(PLUS5).isoformat())
    with closing(store._connect()) as db:
        held = continuation.held_bots(db)
    assert str(ahead.id) in held and held[str(ahead.id)]["held_kind"] == "usage_limit"
    assert str(past.id) not in held


# --- 2. a quota outage parks every bot; other retries are not starved ---

class Always(Scripted):
    """Each run returns *make()* (fresh results, e.g. a reset time relative to now)."""

    def __init__(self, make):
        super().__init__(make())
        self.make = make

    async def run(self, job, workspace, log_path, timeout):
        self.results = [self.make()]
        return await super().run(job, workspace, log_path, timeout)


def _quota(reset_in=timedelta(hours=2, minutes=37, seconds=9)):
    return RunResult("failed", exit_code=1, error=ANTIGRAVITY, failure_kind=failures.USAGE_LIMIT,
                     retry_at=datetime.now(UTC) + reset_in)


def _run(store, scheduler, provider="codex"):
    claimed = store.claim(Slot.DESKTOP_1, {provider})
    assert claimed is not None
    asyncio.run(scheduler._execute(Slot.DESKTOP_1, claimed))
    return store.get(claimed.id)


def test_a_25_bot_burst_parks_every_job_and_all_restart(settings, monkeypatch):
    settings = Settings(data_dir=settings.data_dir, token="t", job_timeout=2, max_retries_per_hour=1)
    store = _store(settings)
    quota = Always(_quota)
    flaky = Scripted(provider_error(), RunResult("succeeded", exit_code=0, final_text="ok"))
    flaky.name = "claude"
    scheduler = Scheduler(store, settings, {"codex": quota, "claude": flaky})
    jobs = []
    for index in range(25):
        bot = store.create_bot(f"Bot{index:02d}", "", "codex", None)
        jobs.append(scheduler.turns.post_message(bot, "work")[1])
    for _ in jobs:
        _run(store, scheduler)
    parked = [store.get(job.id) for job in jobs]
    assert all(job.status == JobStatus.QUEUED and job.failure_kind == failures.USAGE_LIMIT for job in parked)
    assert not any("retries per hour reached" in (job.error or "") for job in parked)
    # the shared bucket (max_retries_per_hour=1) is untouched: a provider error still gets its retry
    other = store.create_bot("Other", "", "claude", None)
    _, retried = scheduler.turns.post_message(other, "other work")
    saved = _run(store, scheduler, "claude")
    assert saved.id == retried.id and saved.status == JobStatus.QUEUED and saved.failure_kind == "provider_error"
    assert store.claim(Slot.DESKTOP_1, {"codex"}) is None  # nobody wakes before the reset
    # the reset passes: every parked job is claimable again
    latest = max(job.not_before for job in parked)
    _freeze(monkeypatch, latest + timedelta(seconds=1))
    claimed = {store.claim([Slot.DESKTOP_1, Slot.DESKTOP_2], {"codex"}).id for _ in jobs}
    assert claimed == {job.id for job in jobs}
    assert store.claim(Slot.DESKTOP_1, {"codex"}) is None


def test_a_25_bot_burst_restarts_on_an_early_release(settings, monkeypatch):
    settings = Settings(data_dir=settings.data_dir, token="t", job_timeout=2, max_retries_per_hour=1)
    store = _store(settings)
    scheduler = Scheduler(store, settings, {"codex": Always(_quota)})
    jobs = []
    for index in range(25):
        bot = store.create_bot(f"Bot{index:02d}", "", "codex", None)
        jobs.append(scheduler.turns.post_message(bot, "work")[1])
    for _ in jobs:
        _run(store, scheduler)
    assert all(store.get(job.id).status == JobStatus.QUEUED for job in jobs)
    started = datetime.now(UTC) + timedelta(seconds=1)
    assert store.release_usage_parked("codex", jobs[0].model, started_at=started) == 25
    _freeze(monkeypatch, datetime.now(UTC) + timedelta(seconds=USAGE_RELEASE_STAGGER_SECONDS * 25 + 1))
    claimed = {store.claim([Slot.DESKTOP_1], {"codex"}).id for _ in jobs}
    assert claimed == {job.id for job in jobs}


def test_usage_parks_have_their_own_hourly_bucket(settings):
    store = _store(settings)
    stamp = datetime.now(UTC).isoformat()
    with closing(store._connect()) as db:
        for _ in range(3):  # the shared bucket is full (max 3 below); usage-limit parks are not counted in it
            db.execute("INSERT INTO job_attempts (job_id,attempt,kind,finished_at,automatic) VALUES ('z',0,?,?,1)",
                       (failures.PROVIDER_ERROR, stamp))
        db.commit()

    def requeue(kind, cap):
        job = store.create("x", "codex")
        assert store.claim(Slot.DESKTOP_1, {"codex"}).id == job.id
        done = store.requeue(job.id, datetime.now(UTC) + timedelta(hours=1), kind, error="e", reply_text=None,
                             max_per_hour=cap)
        store.cancel(job.id)
        return done

    assert not requeue(failures.PROVIDER_ERROR, 3)
    assert requeue(failures.USAGE_LIMIT, 2) and requeue(failures.USAGE_LIMIT, 2)
    assert not requeue(failures.USAGE_LIMIT, 2)  # its own bucket is full now
    assert not requeue(failures.TIMEOUT, 3)  # and the shared one still counts only the 3 above
    assert requeue(failures.TIMEOUT, 4)
    assert failures.USAGE_PARK_MAX_PER_HOUR == 500


def test_a_full_usage_bucket_fails_with_its_own_wording(settings, monkeypatch):
    monkeypatch.setattr(failures, "USAGE_PARK_MAX_PER_HOUR", 0)
    store = _store(settings)
    scheduler = Scheduler(store, settings, {"codex": Always(_quota)})
    bot = store.create_bot("Ada", "", "codex", None)
    scheduler.turns.post_message(bot, "work")
    saved = _run(store, scheduler)
    assert saved.status == JobStatus.FAILED
    assert "limit of 0 usage-limit re-queues per hour reached" in saved.error


# --- 4. no stated reset: 7 retries over 5h45m; a stated reset keeps USAGE_MAX_RETRIES ---

def test_fallback_schedule_without_a_reset():
    assert len(failures.USAGE_FALLBACK_DELAYS) == 7
    assert sum(failures.USAGE_FALLBACK_DELAYS, timedelta()) == timedelta(hours=5, minutes=45)
    for done, delay in enumerate(failures.USAGE_FALLBACK_DELAYS):
        assert failures.retry_at(failures.USAGE_LIMIT, done, None, NOW) == NOW + delay
    assert failures.retry_at(failures.USAGE_LIMIT, 7, None, NOW) is None
    # a stated reset still gets USAGE_MAX_RETRIES
    reset = NOW + timedelta(hours=1)
    assert failures.USAGE_MAX_RETRIES == 2 and failures.USAGE_FALLBACK == timedelta(minutes=30)
    assert failures.retry_at(failures.USAGE_LIMIT, 1, reset, NOW) == reset + failures.USAGE_GRACE
    assert failures.retry_at(failures.USAGE_LIMIT, 2, reset, NOW) is None
    assert failures.retry_at(failures.USAGE_LIMIT, 0, NOW + timedelta(days=8), NOW) is None


def _make_due(store, job_id):
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET not_before=? WHERE id=?",
                   ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), str(job_id)))
        db.commit()


def test_a_job_without_a_reset_retries_seven_times_then_fails(settings):
    store = _store(settings)
    no_reset = RunResult("failed", exit_code=1, error="You've hit your usage limit", failure_kind=failures.USAGE_LIMIT)
    scheduler = Scheduler(store, settings, {"codex": Scripted(no_reset)})
    bot = store.create_bot("Ada", "", "codex", None)
    _, job = scheduler.turns.post_message(bot, "work")
    for done, delay in enumerate(failures.USAGE_FALLBACK_DELAYS):
        before = datetime.now(UTC)
        saved = _run(store, scheduler)
        assert saved.status == JobStatus.QUEUED and saved.attempts == done + 1, done
        assert before + delay - timedelta(seconds=1) <= saved.not_before <= datetime.now(UTC) + delay
        _make_due(store, job.id)
    final = _run(store, scheduler)
    assert final.status == JobStatus.FAILED and final.attempts == len(failures.USAGE_FALLBACK_DELAYS)
    assert "retries per hour" not in (final.error or "")


def test_a_job_with_a_reset_still_stops_after_two_retries(settings):
    store = _store(settings)
    scheduler = Scheduler(store, settings, {"codex": Always(lambda: _quota(timedelta(minutes=30)))})
    bot = store.create_bot("Ada", "", "codex", None)
    _, job = scheduler.turns.post_message(bot, "work")
    for _ in range(failures.USAGE_MAX_RETRIES):
        assert _run(store, scheduler).status == JobStatus.QUEUED
        _make_due(store, job.id)
    assert _run(store, scheduler).status == JobStatus.FAILED

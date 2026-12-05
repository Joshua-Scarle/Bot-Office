"""1.0.20.2 (Bot-Office#13): a turn that succeeds on a provider (a real model call, not a compaction) releases
the jobs parked on that provider's and model's usage limit before the turn started (staggered, oldest first; their
notices closed; a retry event each). Never another provider's or model's, never on a failed run, never a job due
within USAGE_RELEASE_HORIZON. A release refunds one usage-limit retry."""
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone

from test_retries import OK, provider_error
from test_usage_notice import limit, notices, park, rig

from botoffice import failures, needs_you
from botoffice.domain import JobStatus, Slot
from botoffice.providers.base import RunResult
from botoffice.scheduler import _used_tokens
from botoffice.store import USAGE_RELEASE_HORIZON, USAGE_RELEASE_STAGGER_SECONDS

# a success that made a model call (OK reports no usage, so it proves nothing about the limit)
REAL = RunResult("succeeded", exit_code=0, final_text="all done", usage={"input_tokens": 120, "output_tokens": 30})


def run_other(store, scheduler, provider, text="quick question"):
    """Run one turn of a second bot on *provider* to completion."""
    other = store.create_bot("Bea", "", provider, None)
    _, job = scheduler.turns.post_message(other, text)
    claimed = store.claim(Slot.DESKTOP_2, {provider})
    assert claimed is not None and claimed.id == job.id
    asyncio.run(scheduler._execute(Slot.DESKTOP_2, claimed))
    return store.get(job.id)


def test_success_on_the_same_provider_releases_parked_jobs_and_closes_notices(settings):
    store, scheduler, bot, codex, _ = rig(settings)
    codex.results = [limit(60), REAL]
    job = park(store, scheduler, bot)
    attempts = job.attempts
    assert needs_you.post_usage_notices(store) == 1
    before = datetime.now(UTC)
    finished = run_other(store, scheduler, "codex")  # codex's next scripted result is OK
    assert finished.status == JobStatus.SUCCEEDED
    saved = store.get(job.id)
    assert saved.status == JobStatus.QUEUED and saved.attempts == attempts
    assert saved.not_before <= datetime.now(UTC) and saved.not_before >= before - timedelta(seconds=1)
    [notice] = notices(store, bot)
    assert notice.notice["open"] is False
    assert not [item for item in needs_you.needs_you(store) if item["kind"] == "usage_limit"]
    assert store.claim(Slot.DESKTOP_1, {"codex"}).id == job.id
    [event] = [e for e in store.list_events(job.id) if e["kind"] == "retry" and e.get("released")]
    assert event["after_job"] == str(finished.id) and event["not_before"] == saved.not_before.isoformat()
    assert store.usage_releases(job.id) == 1


def test_success_without_a_model_call_releases_nothing(settings):
    store, scheduler, bot, codex, _ = rig(settings)
    codex.results = [limit(60), OK]  # succeeded, but no tokens reported
    job = park(store, scheduler, bot)
    assert run_other(store, scheduler, "codex").status == JobStatus.SUCCEEDED
    assert store.get(job.id).not_before == job.not_before


def test_compaction_turn_releases_nothing(settings):
    store, scheduler, bot, codex, _ = rig(settings)
    codex.results = [limit(60), REAL]
    job = park(store, scheduler, bot)
    codex.during = lambda running: scheduler._compact_lines.__setitem__(str(running.id), "Conversation compacted")
    assert run_other(store, scheduler, "codex").status == JobStatus.SUCCEEDED
    assert store.get(job.id).not_before == job.not_before


def test_used_tokens_needs_a_positive_token_count():
    assert _used_tokens(REAL)
    assert not _used_tokens(None) and not _used_tokens(OK)
    assert not _used_tokens(RunResult("succeeded", usage={"input_tokens": 0, "cost_usd": 0.5}))
    assert _used_tokens(RunResult("succeeded", usage={"cached_input_tokens": 0, "output_tokens": 3}))


def test_released_job_that_hits_the_limit_again_keeps_its_retry_budget(settings):
    store, scheduler, bot, codex, _ = rig(settings)
    codex.results = [limit(60), limit(60), limit(60), limit(60)]
    job = park(store, scheduler, bot)
    assert job.attempts == 1
    assert store.release_usage_parked("codex", job.model, started_at=datetime.now(UTC) + timedelta(seconds=1)) == 1

    def run_again():
        with closing(store._connect()) as db:  # due now
            db.execute("UPDATE jobs SET not_before=? WHERE id=?",
                       ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), str(job.id)))
        claimed = store.claim(Slot.DESKTOP_1, {"codex"})
        assert claimed is not None and claimed.id == job.id
        asyncio.run(scheduler._execute(Slot.DESKTOP_1, claimed))
        return store.get(job.id)

    assert failures.USAGE_MAX_RETRIES == 2
    # retries counted = attempts - releases: 1 - 1 = 0, then 2 - 1 = 1 (both re-park; without the refund the
    # second would already fail), then 3 - 1 = 2 = USAGE_MAX_RETRIES: fails
    again = run_again()
    assert again.status == JobStatus.QUEUED and again.failure_kind == "usage_limit" and again.attempts == 2
    again = run_again()
    assert again.status == JobStatus.QUEUED and again.attempts == 3
    last = run_again()
    assert last.status == JobStatus.FAILED and store.usage_releases(job.id) == 1


def test_success_on_another_provider_releases_nothing(settings):
    store, scheduler, bot, *_ = rig(settings, claude_results=(REAL,))
    job = park(store, scheduler, bot)
    needs_you.post_usage_notices(store)
    assert run_other(store, scheduler, "claude").status == JobStatus.SUCCEEDED
    saved = store.get(job.id)
    assert saved.not_before == job.not_before and saved.not_before > datetime.now(UTC)
    assert notices(store, bot)[0].notice["open"] is True


def test_failed_run_releases_nothing(settings):
    store, scheduler, bot, codex, _ = rig(settings)
    codex.results = [limit(60), provider_error()]
    job = park(store, scheduler, bot)
    assert run_other(store, scheduler, "codex").status != JobStatus.SUCCEEDED
    assert store.get(job.id).not_before == job.not_before


def test_release_is_staggered_oldest_first_and_skips_due_late_other_providers_and_models(settings):
    store, *_ = rig(settings)
    stamp = datetime.now(UTC)
    eastern, plus5 = timezone(timedelta(hours=-5)), timezone(timedelta(hours=5))
    future = (stamp + timedelta(hours=3)).isoformat()
    future_et = (stamp + timedelta(hours=3)).astimezone(eastern).isoformat()  # as a string it sorts before now
    past_plus5 = (stamp - timedelta(minutes=1)).astimezone(plus5).isoformat()  # as a string it sorts after now
    soon = (stamp + USAGE_RELEASE_HORIZON - timedelta(minutes=1)).isoformat()
    parked_at = (stamp - timedelta(hours=1)).isoformat()
    late = (stamp + timedelta(minutes=1)).isoformat()  # parked after the succeeded turn started
    rows = {}
    with closing(store._connect()) as db:
        for name, provider, model, created, not_before, attempt_at in (
                ("second", "codex", None, 2, future, parked_at), ("first", "codex", None, 1, future_et, parked_at),
                ("third", "codex", "", 3, future, parked_at), ("other", "claude", None, 0, future, parked_at),
                ("due", "codex", None, 0, past_plus5, parked_at), ("soon", "codex", None, 0, soon, parked_at),
                ("late", "codex", None, 0, future, late), ("sonnet", "codex", "gpt-mini", 0, future, parked_at),
                ("never", "codex", None, 0, future, None)):
            job = store.create(name, provider)
            rows[name] = str(job.id)
            db.execute("UPDATE jobs SET status='queued', failure_kind='usage_limit', not_before=?, created_at=?, "
                       "attempts=1, model=? WHERE id=?",
                       (not_before, (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=created)).isoformat(),
                        model, rows[name]))
            if attempt_at:
                db.execute("INSERT INTO job_attempts (job_id,attempt,kind,started_at,finished_at,automatic,not_before)"
                           " VALUES (?,0,?,?,?,1,?)", (rows[name], failures.USAGE_LIMIT, attempt_at, attempt_at,
                                                       not_before))
        db.commit()
    before = {key: store.get(value).not_before for key, value in rows.items()}
    assert store.release_usage_parked("codex", None, started_at=stamp) == 3
    first, second, third = (store.get(rows[name]).not_before for name in ("first", "second", "third"))
    assert first <= datetime.now(UTC)
    assert (second - first).total_seconds() == USAGE_RELEASE_STAGGER_SECONDS
    assert (third - second).total_seconds() == USAGE_RELEASE_STAGGER_SECONDS
    for name in ("other", "due", "soon", "late", "sonnet", "never"):
        assert store.get(rows[name]).not_before == before[name], name
    assert all(store.get(key).attempts == 1 for key in rows.values())
    assert [store.usage_releases(rows[name]) for name in ("first", "second", "third", "soon")] == [1, 1, 1, 0]
    # the staggered times are within the horizon: a second success releases nothing again
    assert store.release_usage_parked("codex", None, started_at=datetime.now(UTC)) == 0
    assert store.release_usage_parked("codex", "gpt-mini", started_at=stamp) == 1  # same model only


def test_release_failure_never_breaks_finish(settings, monkeypatch):
    store, scheduler, bot, *_ = rig(settings)
    park(store, scheduler, bot)

    def broken(provider, model, **kwargs):
        raise RuntimeError("database gone")

    monkeypatch.setattr(store, "release_usage_parked", broken)
    assert run_other(store, scheduler, "codex").status == JobStatus.SUCCEEDED

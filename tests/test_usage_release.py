"""1.0.20.2 (Bot-Office#13): a turn that succeeds on a provider releases the jobs still parked on that
provider's usage limit (staggered, oldest first; their notices closed). Never another provider's, never on a
failed run, never a job whose retry time is already past."""
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta

from test_retries import OK, provider_error
from test_usage_notice import limit, notices, park, rig

from botoffice import needs_you
from botoffice.domain import JobStatus, Slot
from botoffice.store import USAGE_RELEASE_STAGGER_SECONDS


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


def test_success_on_another_provider_releases_nothing(settings):
    store, scheduler, bot, *_ = rig(settings)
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


def test_release_is_staggered_oldest_first_and_skips_past_and_other_providers(settings):
    store, *_ = rig(settings)
    future = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    rows = {}
    with closing(store._connect()) as db:
        for name, provider, created, not_before in (("second", "codex", 2, future), ("first", "codex", 1, future),
                                                     ("third", "codex", 3, future), ("other", "claude", 0, future),
                                                     ("due", "codex", 0, past)):
            job = store.create(name, provider)
            rows[name] = str(job.id)
            db.execute("UPDATE jobs SET status='queued', failure_kind='usage_limit', not_before=?, created_at=?, "
                       "attempts=1 WHERE id=?",
                       (not_before, (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=created)).isoformat(),
                        rows[name]))
    assert store.release_usage_parked("codex") == 3
    first, second, third = (store.get(rows[name]).not_before for name in ("first", "second", "third"))
    assert first <= datetime.now(UTC)
    assert (second - first).total_seconds() == USAGE_RELEASE_STAGGER_SECONDS
    assert (third - second).total_seconds() == USAGE_RELEASE_STAGGER_SECONDS
    assert store.get(rows["other"]).not_before.isoformat() == future
    assert store.get(rows["due"]).not_before.isoformat() == past
    assert all(store.get(key).attempts == 1 for key in rows.values())
    assert store.release_usage_parked("codex") == 0  # nothing left in the future: cheap no-op


def test_release_failure_never_breaks_finish(settings, monkeypatch):
    store, scheduler, bot, *_ = rig(settings)
    park(store, scheduler, bot)

    def broken(provider):
        raise RuntimeError("database gone")

    monkeypatch.setattr(store, "release_usage_parked", broken)
    assert run_other(store, scheduler, "codex").status == JobStatus.SUCCEEDED

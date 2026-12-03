"""draft: no RUNNING job is left without a lane task, and a claim error never ends the run loop.

- _reap_tasks logs a run task that failed outside _execute's handlers at ERROR and fails the job row
  (retrying while the database is locked, else marking it for the watchdog);
- the watchdog finishes or requeues RUNNING rows that no live lane runs (older than ORPHAN_GRACE_SECONDS, or
  marked), the way recover_interrupted does after a restart;
- the run loop logs a claim that raised, sleeps briefly and goes on.
"""
import asyncio
import logging
import sqlite3
import time
from contextlib import closing
from datetime import timedelta

from botoffice import procs
from botoffice import scheduler as scheduler_module
from botoffice.domain import JobStatus
from botoffice.providers.fake import FakeAdapter
from botoffice.scheduler import ORPHAN_GRACE_SECONDS, Scheduler
from botoffice.store import JobStore, now


def make(settings, **adapter):
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    scheduler = Scheduler(store, settings, {"codex": FakeAdapter(**adapter)})
    scheduler.orphan_runner = lambda fn: fn()  # the watchdog's recovery runs inline in tests
    return store, scheduler


def started_ago(store, job_id, seconds):
    with closing(store._connect()) as db, db:
        db.execute("UPDATE jobs SET started_at=? WHERE id=?",
                   ((now() - timedelta(seconds=seconds)).isoformat(), str(job_id)))


async def wait_for(check, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        await asyncio.sleep(0.02)
    return False


def test_a_run_task_that_raises_outside_its_handlers_fails_the_job_and_is_logged(settings, monkeypatch, caplog):
    store, scheduler = make(settings, delay=0.01)
    bot = store.create_bot("Ada", "", "codex", None)

    class Broken:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("event sink could not open its file")

    monkeypatch.setattr(scheduler_module, "EventSink", Broken)  # before _execute's try (the bb2395f bug)

    async def scenario():
        job = store.create("p", "codex", bot_id=bot.id, source="chat")
        await scheduler.start()
        try:
            assert await wait_for(lambda: store.get(job.id).status != JobStatus.RUNNING
                                  and store.get(job.id).status != JobStatus.QUEUED)
            await asyncio.sleep(0.1)
            return store.get(job.id)
        finally:
            await scheduler.stop()

    with caplog.at_level(logging.ERROR, logger="botoffice.scheduler"):
        job = asyncio.run(scenario())
    assert job.status == JobStatus.FAILED
    assert job.error.startswith("Bot-Office internal error: the turn's runner failed (RuntimeError: event sink")
    assert job.slot is None
    assert any(r.levelno == logging.ERROR and r.exc_info and "outside its own error handling" in r.getMessage()
               for r in caplog.records)
    assert any("failed inside Bot-Office" in m.text for m in store.list_messages(bot.id) if m.role == "system")
    # the bot's next job is not blocked by a stranded row
    assert not store.list_running()


def test_a_cancel_whose_end_was_not_recorded_is_failed(settings):
    store, scheduler = make(settings)

    async def scenario():
        job = store.create("p", "codex")
        claimed = store.claim(["desktop-1"], {"codex"})
        assert claimed.id == job.id

        async def cancelled():
            raise asyncio.CancelledError

        task = asyncio.create_task(cancelled())
        await asyncio.sleep(0)
        scheduler._tasks[0], scheduler._job_ids[0] = task, str(job.id)
        scheduler._reap_tasks()
        assert not scheduler._tasks and str(job.id) in scheduler._finishing
        assert await wait_for(lambda: store.get(job.id).status == JobStatus.FAILED)
        await asyncio.sleep(0.05)
        return store.get(job.id)

    job = asyncio.run(scenario())
    assert "cancelled but its end could not be recorded" in job.error
    assert not scheduler._finishing and not scheduler._orphans


def test_a_locked_database_is_retried_then_left_to_the_watchdog(settings, monkeypatch):
    store, scheduler = make(settings)
    monkeypatch.setattr(scheduler_module, "ORPHAN_FINISH_DELAYS", (0.01, 0.01))
    calls = []

    def locked(job_id, error):
        calls.append(job_id)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "fail_orphan", locked)
    monkeypatch.setattr(procs, "recovery_proof", lambda ids: set(ids))

    async def scenario():
        job = store.create("p", "codex")
        store.claim(["desktop-1"], {"codex"})

        async def broken():
            raise RuntimeError("boom")

        task = asyncio.create_task(broken())
        await asyncio.sleep(0)
        scheduler._tasks[0], scheduler._job_ids[0] = task, str(job.id)
        scheduler._reap_tasks()
        assert await wait_for(lambda: str(job.id) in scheduler._orphans)
        return job

    job = asyncio.run(scenario())
    assert len(calls) == 3  # first try and two retries with backoff
    assert store.get(job.id).status == JobStatus.RUNNING
    # marked: the watchdog does not wait ORPHAN_GRACE_SECONDS for it
    scheduler.watchdog()
    after = store.get(job.id)
    assert after.status == JobStatus.QUEUED and after.restart_attempts == 1 and after.slot is None
    assert not scheduler._orphans


def test_the_watchdog_recovers_running_rows_with_no_lane(settings, monkeypatch):
    store, scheduler = make(settings, delay=60)
    proven: set[str] = set()
    monkeypatch.setattr(procs, "recovery_proof", lambda ids: {i for i in ids if i in proven})
    bot = store.create_bot("Ada", "", "codex", None)
    other = store.create_bot("Bea", "", "codex", None)
    third = store.create_bot("Cid", "", "codex", None)
    orphan = store.create("p", "codex", bot_id=bot.id, source="chat")
    store.claim(["desktop-1"], {"codex"})
    unproven = store.create("p", "codex", bot_id=other.id, source="chat")
    store.claim(["desktop-1"], {"codex"})
    fresh = store.create("p", "codex", bot_id=third.id, source="chat")
    store.claim(["desktop-1"], {"codex"})
    proven.add(str(orphan.id))
    started_ago(store, orphan.id, ORPHAN_GRACE_SECONDS + 30)
    started_ago(store, unproven.id, ORPHAN_GRACE_SECONDS + 30)
    started_ago(store, fresh.id, 30)  # a just-claimed job is never an orphan
    waiting = store.create("next", "codex", bot_id=bot.id, source="chat")

    async def scenario():
        live = store.create("p", "codex")
        store.claim(["desktop-1"], {"codex"})
        started_ago(store, live.id, ORPHAN_GRACE_SECONDS + 30)
        task = asyncio.create_task(asyncio.sleep(5))
        scheduler._tasks[0], scheduler._job_ids[0] = task, str(live.id)
        assert sorted(scheduler.orphaned_jobs()) == sorted([str(orphan.id), str(unproven.id)])
        scheduler.watchdog()
        task.cancel()
        return store.get(live.id)

    live = asyncio.run(scenario())
    assert live.status == JobStatus.RUNNING  # a live lane runs it
    assert store.get(fresh.id).status == JobStatus.RUNNING
    requeued = store.get(orphan.id)
    assert requeued.status == JobStatus.QUEUED and requeued.restart_attempts == 1  # replayed once, like a restart
    failed = store.get(unproven.id)
    assert failed.status == JobStatus.FAILED  # its processes could not be proven gone: not replayed
    assert failed.error == ("interrupted: the turn's runner stopped unexpectedly; not retried: "
                            "its earlier processes could not be proven stopped")
    assert any("stopped unexpectedly" in m.text for m in store.list_messages(bot.id) if m.role == "system")
    # the bot's queue moves again: claim takes its oldest queued job (the replay), then its next one
    assert store.claim(["desktop-1"], {"codex"}).id == orphan.id
    assert store.get(waiting.id).status == JobStatus.QUEUED


def test_a_claim_error_never_ends_the_run_loop(settings, monkeypatch, caplog):
    store, scheduler = make(settings, delay=0.01)
    monkeypatch.setattr(scheduler_module, "CLAIM_ERROR_SLEEP", 0.05)
    real = store.claim
    failures = {"left": 2}

    def flaky(*args, **kwargs):
        if failures["left"]:
            failures["left"] -= 1
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "claim", flaky)

    async def scenario():
        job = store.create("p", "codex")
        await scheduler.start()
        try:
            done = await wait_for(lambda: store.get(job.id).status == JobStatus.SUCCEEDED)
            return done, scheduler.liveness()["alive"]
        finally:
            await scheduler.stop()

    with caplog.at_level(logging.ERROR, logger="botoffice.scheduler"):
        done, alive = asyncio.run(scenario())
    assert done and alive and failures["left"] == 0
    claims = [r for r in caplog.records if r.levelno == logging.ERROR and "claim failed" in r.getMessage()]
    assert len(claims) == 2 and all(r.exc_info for r in claims)


def test_leftover_processes_are_stopped_before_an_orphan_is_failed(settings, monkeypatch):
    # review P2: the bot's next job must not start while the old CLI may still run
    store, scheduler = make(settings)
    order = []
    monkeypatch.setattr(procs, "stop_job_processes", lambda job_id: order.append(("stop", job_id)) or True)
    real = store.fail_orphan

    def fail_orphan(job_id, error):
        order.append(("fail", job_id))
        return real(job_id, error)

    monkeypatch.setattr(store, "fail_orphan", fail_orphan)

    async def scenario():
        job = store.create("p", "codex")
        store.claim(["desktop-1"], {"codex"})

        async def broken():
            raise RuntimeError("boom")

        task = asyncio.create_task(broken())
        await asyncio.sleep(0)
        scheduler._tasks[0], scheduler._job_ids[0] = task, str(job.id)
        scheduler._reap_tasks()
        assert await wait_for(lambda: not scheduler._finishing)
        return job

    job = asyncio.run(scenario())
    assert order == [("stop", str(job.id)), ("fail", str(job.id))]
    assert store.get(job.id).status == JobStatus.FAILED


def test_an_orphan_whose_processes_cannot_be_stopped_is_still_failed_and_logged(settings, monkeypatch, caplog):
    store, scheduler = make(settings)

    def cannot(job_id):
        raise PermissionError("no access to /proc")

    monkeypatch.setattr(procs, "stop_job_processes", cannot)

    async def scenario():
        job = store.create("p", "codex")
        store.claim(["desktop-1"], {"codex"})
        await scheduler._finish_orphan(str(job.id), "Bot-Office internal error: test")
        return job

    with caplog.at_level(logging.ERROR, logger="botoffice.scheduler"):
        job = asyncio.run(scenario())
    assert store.get(job.id).status == JobStatus.FAILED  # never replayed, so failing it is safe
    assert any("could not be proven stopped" in r.getMessage() for r in caplog.records)


def test_a_reap_error_never_ends_the_run_loop(settings, monkeypatch, caplog):
    # review P3: _reap_tasks reads the database; an error there is logged and the loop goes on
    store, scheduler = make(settings, delay=0.01)
    real = scheduler._reap_tasks
    failures = {"left": 2}

    def flaky():
        if failures["left"]:
            failures["left"] -= 1
            raise sqlite3.OperationalError("database is locked")
        real()

    monkeypatch.setattr(scheduler, "_reap_tasks", flaky)

    async def scenario():
        job = store.create("p", "codex")
        await scheduler.start()
        try:
            done = await wait_for(lambda: store.get(job.id).status == JobStatus.SUCCEEDED)
            await asyncio.sleep(0.1)
            return done, scheduler.liveness()["alive"]
        finally:
            await scheduler.stop()

    with caplog.at_level(logging.ERROR, logger="botoffice.scheduler"):
        done, alive = asyncio.run(scenario())
    assert done and alive and failures["left"] == 0
    reaps = [r for r in caplog.records
             if r.levelno == logging.ERROR and "reaping finished run tasks failed" in r.getMessage()]
    assert len(reaps) == 2 and all(r.exc_info for r in reaps)


def test_the_recovery_thread_hands_orphan_discards_to_the_loop(settings, monkeypatch):
    # review P3: _orphans is changed on the loop thread only
    import threading
    store, scheduler = make(settings, delay=0.01)
    monkeypatch.setattr(procs, "recovery_proof", lambda ids: set(ids))
    seen = {}

    async def scenario():
        await scheduler.start()
        try:
            job = store.create("p", "codex")
            claimed = store.claim(["desktop-1"], {"codex"})
            assert claimed.id == job.id
            scheduler._orphans.add(str(job.id))
            loop_thread = threading.get_ident()

            class Watched(set):
                def discard(self, item):
                    seen.setdefault("threads", []).append(threading.get_ident() == loop_thread)
                    super().discard(item)

            scheduler._orphans = Watched(scheduler._orphans)
            await asyncio.to_thread(scheduler.recover_orphans, [str(job.id)])
            assert await wait_for(lambda: not scheduler._orphans)
            return job
        finally:
            await scheduler.stop()

    job = asyncio.run(scenario())
    assert seen["threads"] and all(seen["threads"])  # discarded on the loop thread, not the recovery thread
    assert store.get(job.id).restart_attempts == 1

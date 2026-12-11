"""1.2.5: an idle Claude bot is compacted shortly before its 1-hour prompt cache expires (owner, Dec 5 2026: "We
should compact whenever cache is about to expire and a bot goes idle to reduce cache write costs").

The compaction must run on the warm cache (55 minutes after the bot's last model call by default), once per idle
period, only on a bot with nothing running, queued or due within the hour and a context large enough to pay."""
import asyncio
import json
from contextlib import closing
from datetime import timedelta
from uuid import uuid4

import pytest
from test_smart_compact import ContextAdapter, _queued, _run_one, _setup, _system

from botoffice import pacing, smart_compact
from botoffice.cron import to_cron_time
from botoffice.domain import JobStatus
from botoffice.store import now

SMALL = {"tokens": 6_000, "compactions": [{"trigger": "manual", "before": 180_000, "after": 6_000, "duration_ms": 31_000}]}


def _trigger(row):
    raw = row["slash"] if isinstance(row, dict) else row.slash
    return (json.loads(raw) if raw else {}).get("trigger")


def _idle_bot(settings, tokens=180_000, idle_minutes=56, provider="claude", reports=None):
    adapter = ContextAdapter(name=provider, reports=reports or [{"tokens": tokens}, SMALL])
    store, scheduler, bot = _setup(settings, adapter, provider)
    smart_compact.update(store, {"soft_pct": 95})  # no smart compaction after the first turn
    scheduler.turns.post_message(bot, "earlier work")
    first = _run_one(store, scheduler, provider)
    _age(store, first, idle_minutes)
    return adapter, store, scheduler, bot


def _age(store, job, minutes):
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET finished_at=? WHERE id=?", ((now() - timedelta(minutes=minutes)).isoformat(), str(job.id)))


def _scan(scheduler):
    return scheduler._cache_expiry_compactions(force=True)


def test_an_idle_bot_is_compacted_just_before_its_cache_expires_and_the_next_turn_starts_from_it(settings):
    adapter, store, scheduler, bot = _idle_bot(settings)
    assert _scan(scheduler) == [str(bot.id)]
    [queued] = _queued(store, bot)
    assert _trigger(queued) == "cache"
    assert not [m for m in store.list_messages(bot.id) if m.text == "/compact"]  # the owner never typed it
    assert _scan(scheduler) == []  # one compaction per idle period, also while it is still queued
    done = _run_one(store, scheduler)
    assert adapter.jobs[-1].prompt == "/compact" and done.status == JobStatus.SUCCEEDED
    assert _system(store, bot)[-1] == "Compacted to save cache cost (180k → 6k tokens, 31.0s)"
    [entry] = smart_compact.recent(settings.data_dir, str(bot.id))
    assert (entry["trigger"], entry["before"], entry["after"], entry["ran"]) == ("cache", 180_000, 6_000, True)
    assert smart_compact.read_state(scheduler.memory.bot_dir(bot.id))["tokens"] == 6_000  # the next turn starts from it
    assert _scan(scheduler) == [] and _queued(store, bot) == []
    # no other turn follows: nobody is woken, and the compaction is not an automatic turn
    with closing(store._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0] == 0
        assert db.execute("SELECT auto_kind FROM jobs WHERE id=?", (str(done.id),)).fetchone()[0] is None


def test_a_failed_or_unreported_compaction_is_not_retried_in_the_same_idle_period(settings):
    adapter, store, scheduler, bot = _idle_bot(settings, reports=[{"tokens": 180_000}, {"tokens": 180_000}])
    assert _scan(scheduler) == [str(bot.id)]
    _run_one(store, scheduler)
    with closing(store._connect()) as db:  # the compaction left the context large and its turn is old again
        db.execute("UPDATE jobs SET finished_at=? WHERE slash IS NOT NULL", ((now() - timedelta(minutes=56)).isoformat(),))
    assert _scan(scheduler) == []


@pytest.mark.parametrize("minutes", [20, 54, 59.5, 75])
def test_only_the_window_before_the_cache_expires_compacts(settings, minutes):
    _adapter, store, scheduler, bot = _idle_bot(settings, idle_minutes=minutes)
    assert _scan(scheduler) == []
    assert _queued(store, bot) == []


def test_a_small_context_is_not_compacted(settings):
    _adapter, store, scheduler, bot = _idle_bot(settings, tokens=30_000)
    assert _scan(scheduler) == []
    smart_compact.update(store, {"idle_cache_min_tokens": 20_000})
    assert _scan(scheduler) == [str(bot.id)]


def test_the_off_switch(settings, monkeypatch):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    smart_compact.update(store, {"idle_cache": False})
    assert _scan(scheduler) == [] and _queued(store, bot) == []
    smart_compact.update(store, {"idle_cache": True})
    assert _scan(scheduler) == [str(bot.id)]
    with pytest.raises(ValueError):
        smart_compact.update(store, {"idle_cache": "yes"})
    monkeypatch.setenv("BOT_OFFICE_IDLE_CACHE_COMPACT", "off")
    assert smart_compact.defaults()["idle_cache"] is False


def test_the_scan_is_rate_limited_in_time(settings):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    assert scheduler._cache_expiry_compactions() == [str(bot.id)]  # first call scans
    assert scheduler._cache_expiry_compactions() == []  # the next one within CACHE_SCAN_SECONDS does not


def test_never_with_work_running_queued_or_due_within_the_hour(settings):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    scheduler.turns.post_message(bot, "do this", source="wakeup")
    assert _scan(scheduler) == []
    assert [_trigger(q) for q in _queued(store, bot)] == [None]
    with closing(store._connect()) as db:  # a wake-up due in 30 minutes
        db.execute("UPDATE jobs SET not_before=? WHERE status='queued'", ((now() + timedelta(minutes=30)).isoformat(),))
    assert _scan(scheduler) == []
    with closing(store._connect()) as db:  # one due in 3 hours is after the cache is gone: compacting still pays
        db.execute("UPDATE jobs SET not_before=? WHERE status='queued'", ((now() + timedelta(hours=3)).isoformat(),))
    assert _scan(scheduler) == [str(bot.id)]


def test_never_while_a_turn_is_running(settings):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    scheduler.turns.post_message(bot, "go")
    job = store.claim(("desktop-1",), {"claude"})
    assert job is not None
    assert _scan(scheduler) == []


def test_never_when_a_routine_is_due_within_the_hour(settings):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    soon = now() + timedelta(minutes=20)
    local = to_cron_time(soon)  # cron fields are in the office's local time
    routine = store.create_routine(bot.id, f"{local.minute} {local.hour} * * *", "check", True)
    assert _scan(scheduler) == []
    store.update_routine(routine.id, enabled=False)
    assert _scan(scheduler) == [str(bot.id)]
    later = to_cron_time(now() + timedelta(hours=4))
    store.update_routine(routine.id, enabled=True, cron=f"{later.minute} {later.hour} * * *")
    assert not scheduler._routine_due(str(bot.id), now(), smart_compact.CACHE_TTL_SECONDS)  # 4 hours away: fine
    assert scheduler._routine_due(str(bot.id), now() + timedelta(hours=3, minutes=30), smart_compact.CACHE_TTL_SECONDS)


def test_mid_task_holds_it_back_but_an_open_question_does_not(settings, monkeypatch):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    real = store.compaction_blockers
    monkeypatch.setattr(store, "compaction_blockers", lambda *a, **k: ["a task is in progress"])
    assert _scan(scheduler) == []
    monkeypatch.setattr(store, "compaction_blockers", lambda *a, **k: ["a message is waiting to steer a turn"])
    assert _scan(scheduler) == []
    monkeypatch.setattr(store, "compaction_blockers", lambda *a, **k: ["a question is open", "an approval is pending"])
    assert _scan(scheduler) == [str(bot.id)]  # waiting on the owner: the summary keeps the question
    assert real  # (the real check is the store's; covered by test_smart_compact)


def test_a_turn_that_lands_while_it_is_being_queued_cancels_it(settings, monkeypatch):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    real = scheduler.turns.post_message

    def racing(bot_, text, **kw):
        if text == "/compact":  # the owner's message lands between the checks and the enqueue
            with closing(store._connect()) as db:
                db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,bot_id,source,priority) "
                           "VALUES ('late','x','queued','claude','2026-11-29',?,'chat',0)", (str(bot.id),))
        return real(bot_, text, **kw)
    monkeypatch.setattr(scheduler.turns, "post_message", racing)
    assert _scan(scheduler) == []
    assert [_trigger(q) for q in _queued(store, bot)] == [None]  # only the owner's turn, no compaction


def test_the_owners_message_after_the_compaction_is_queued_is_kept_and_answered(settings):
    adapter, store, scheduler, bot = _idle_bot(settings, reports=[{"tokens": 180_000}, SMALL, {"tokens": 7_000}])
    assert _scan(scheduler) == [str(bot.id)]
    scheduler.turns.post_message(bot, "Joshua here: ship it tonight")
    texts = [m.text for m in store.list_messages(bot.id) if m.role == "user"]
    assert "Joshua here: ship it tonight" in texts and "/compact" not in texts
    first = _run_one(store, scheduler)  # 1.2.5: the compaction is background work: the owner's turn goes first
    assert "Joshua here: ship it tonight" in first.prompt and _trigger(first) is None
    assert _run_one(store, scheduler) is None  # the bot is active again: the queued compaction no longer pays
    with closing(store._connect()) as db:
        row = db.execute("SELECT status, error FROM jobs WHERE slash LIKE '%cache%'").fetchone()
    assert row["status"] == "cancelled" and "ran a turn since it was queued" in row["error"]
    assert all(job.prompt != "/compact" for job in adapter.jobs[1:])


def test_a_cache_compaction_does_not_reset_the_owner_clock_or_count_toward_pacing(settings):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    with closing(store._connect()) as db:
        before = pacing._owner_last(db, str(bot.id))
    _scan(scheduler)
    _run_one(store, scheduler)
    with closing(store._connect()) as db:
        assert pacing._owner_last(db, str(bot.id)) == before
        row = db.execute("SELECT source, auto_kind, assignment_id FROM jobs WHERE slash LIKE '%cache%'").fetchone()
    assert row["auto_kind"] is None and row["assignment_id"] is None


def test_rate_limit_across_bots(settings):
    adapter, store, scheduler, bot = _idle_bot(settings)
    other = store.create_bot("Bea", "", "claude", None)
    scheduler.turns.post_message(other, "earlier work")
    adapter.reports.insert(0, {"tokens": 180_000})
    second = _run_one(store, scheduler)
    _age(store, second, 56)
    smart_compact.update(store, {"idle_cache_per_hour": 1})
    assert len(_scan(scheduler)) == 1
    smart_compact.update(store, {"idle_cache_per_hour": 2})
    assert len(_scan(scheduler)) == 1  # the other bot now


def test_engines_without_cache_write_costs_are_left_alone(settings):
    _adapter, store, scheduler, bot = _idle_bot(settings, provider="codex")
    assert _scan(scheduler) == [] and _queued(store, bot) == []


def test_the_decision_and_the_window_are_pure_functions():
    settings = smart_compact.defaults()
    assert [smart_compact.cache_due(s, settings) for s in (None, 3000, 3300, 3480, 3481, 3600)] == \
        [False, False, True, True, False, False]
    assert smart_compact.decide("cache", tokens=50_000, hard=0, settings=settings, blockers=[], last=None,
                                now=now())[0] is True
    assert smart_compact.decide("cache", tokens=39_999, hard=0, settings=settings, blockers=[], last=None,
                                now=now())[0] is False
    assert smart_compact.status_line("cache", 100_000, 5_000, 12_000) == "Compacted to save cache cost (100k → 5k tokens, 12.0s)"


def _queue_cache_job(store, scheduler, bot):
    assert _scan(scheduler) == [str(bot.id)]
    [queued] = _queued(store, bot)
    return queued


@pytest.mark.parametrize("spoil", ["work", "steer", "cold", "task"])
def test_a_queued_compaction_is_cancelled_at_claim_when_the_bot_got_work_a_steer_or_the_cache_is_gone(settings, spoil):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    queued = _queue_cache_job(store, scheduler, bot)
    with closing(store._connect()) as db:
        if spoil == "work":
            db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,bot_id,source,priority) "
                       "VALUES (?,'x','queued','claude','2999-01-01',?,'chat',5)", (str(uuid4()), str(bot.id)))
        elif spoil == "steer":
            db.execute("INSERT INTO messages (bot_id,role,source,text,created_at,steer_status,attachments) "
                       "VALUES (?,'user','chat','wait',?,'pending','[]')", (str(bot.id), now().isoformat()))
        elif spoil == "cold":
            db.execute("UPDATE jobs SET finished_at=? WHERE slash IS NULL", ((now() - timedelta(minutes=70)).isoformat(),))
            db.execute("DELETE FROM job_events")
        else:
            db.execute("INSERT INTO assignments (id,bot_id,status,title,created_at,updated_at) VALUES ('a1',?,'active','t',?,?)", (str(bot.id), now().isoformat(), now().isoformat()))
    job = store.claim(("desktop-1",), {"claude"})
    assert job is None or str(job.id) != queued["id"], spoil
    row = store.get(queued["id"])
    assert row.status == JobStatus.CANCELLED and row.error.startswith("not run:"), spoil


def test_a_compaction_turn_never_takes_the_owners_pending_steer(settings):
    adapter, store, scheduler, bot = _idle_bot(settings)
    queued = _queue_cache_job(store, scheduler, bot)
    with closing(store._connect()) as db:  # (as if the steer landed after the claim gate)
        db.execute("INSERT INTO messages (bot_id,role,source,text,created_at,steer_status,steer_job_id,attachments) "
                   "VALUES (?,'user','chat','wait',?,'pending',?,'[]')", (str(bot.id), now().isoformat(), queued["id"]))
        db.execute("UPDATE jobs SET status='running', started_at=? WHERE id=?", (now().isoformat(), queued["id"]))
    asyncio.run(scheduler._execute(0, store.get(queued["id"])))
    assert adapter.jobs[-1].prompt == "/compact"
    with closing(store._connect()) as db:
        assert db.execute("SELECT steer_status FROM messages WHERE text='wait'").fetchone()[0] != "delivered"  # kept, and queued as its own turn


def test_a_usage_limit_parked_turn_counts_as_work(settings):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    with closing(store._connect()) as db:
        db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,bot_id,source,priority,failure_kind,not_before) "
                   "VALUES (?,'x','queued','claude','2026-11-29',?,'chat',0,'usage_limit',?)",
                   (str(uuid4()), str(bot.id), (now() + timedelta(hours=3)).isoformat()))
    assert _scan(scheduler) == []
    assert [_trigger(q) for q in _queued(store, bot)] == [None]


def _park_usage_limit(store, bot, not_before):
    with closing(store._connect()) as db:
        db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,bot_id,source,priority,failure_kind,not_before) "
                   "VALUES (?,'x','queued','claude','2026-11-29',?,'chat',0,'usage_limit',?)",
                   (str(uuid4()), str(bot.id), not_before.isoformat()))


def test_cache_compact_names_the_usage_limit_park_beyond_the_hour(settings):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    _park_usage_limit(store, bot, now() + timedelta(hours=3))
    why = scheduler._cache_compact(str(bot.id), smart_compact.get(store), now())
    assert "parked on a usage limit" in why
    assert [_trigger(q) for q in _queued(store, bot)] == [None]


def test_cache_compact_names_the_usage_limit_park_already_due(settings):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    _park_usage_limit(store, bot, now() - timedelta(minutes=5))
    why = scheduler._cache_compact(str(bot.id), smart_compact.get(store), now())
    assert "parked on a usage limit" in why
    assert [_trigger(q) for q in _queued(store, bot)] == [None]


def test_the_loop_runs_the_scan_in_a_worker_thread_not_on_the_event_loop(settings):
    import threading
    _adapter, store, scheduler, bot = _idle_bot(settings)
    seen = []
    real = scheduler._cache_scan_body

    def spy():
        seen.append(threading.get_ident())
        return real()

    scheduler._cache_scan_body = spy

    async def go():
        loop_thread = threading.get_ident()
        first = await scheduler._cache_expiry_scan()
        second = await scheduler._cache_expiry_scan()  # throttled on the loop side
        return loop_thread, first, second

    loop_thread, first, second = asyncio.run(go())
    assert first == [str(bot.id)] and second == []
    assert len(seen) == 1 and seen[0] != loop_thread


def test_the_cache_age_is_measured_from_the_last_model_call_not_the_end_of_the_turn(settings):
    _adapter, store, scheduler, bot = _idle_bot(settings, idle_minutes=40)  # the turn ended 40 minutes ago ...
    with closing(store._connect()) as db:  # ... but its last event was 56 minutes ago (a long tool ran after it)
        db.execute("INSERT OR REPLACE INTO job_events (job_id,seq,kind,data,created_at) SELECT job_id,9998,'text','{}',? "
                   "FROM job_events LIMIT 1", ((now() - timedelta(minutes=56)).isoformat(),))
        db.execute("INSERT OR REPLACE INTO job_events (job_id,seq,kind,data,created_at) SELECT job_id,9999,'done','{}',? "
                   "FROM job_events LIMIT 1", ((now() - timedelta(minutes=40)).isoformat(),))
    assert _scan(scheduler) == [str(bot.id)]


@pytest.mark.parametrize("margin", [1, 2, 3])
def test_a_margin_that_leaves_no_window_is_refused(settings, margin):
    _adapter, store, _scheduler, _bot = _idle_bot(settings)
    with pytest.raises(ValueError):
        smart_compact.update(store, {"idle_cache_margin_min": margin})


def test_a_bot_that_deferred_its_compaction_on_the_ladder_is_left_alone(settings):
    """1.2.5: live's ladder (1.1.5) wins: a bot that chose to keep its context to a later rung is not compacted."""
    _adapter, store, scheduler, bot = _idle_bot(settings)
    bot_dir = scheduler.memory.bot_dir(bot.id)
    state = smart_compact.read_state(bot_dir)
    smart_compact._write_state(bot_dir, {**state, "defer_until_tokens": 200_000})
    assert _scan(scheduler) == [] and _queued(store, bot) == []
    smart_compact._write_state(bot_dir, state)
    assert _scan(scheduler) == [str(bot.id)]


def test_the_cache_compaction_is_background_work_never_on_an_owner_lane(settings):
    _adapter, store, scheduler, bot = _idle_bot(settings)
    [queued] = [_queue_cache_job(store, scheduler, bot)]
    assert queued["priority"] == 2  # a wake-up's priority, not the owner's chat 0
    assert store.claim(("desktop-1",), {"claude"}, max_priority=1) is None  # an owner lane never takes it
    job = store.claim(("desktop-1",), {"claude"})
    assert job is not None and str(job.id) == queued["id"]


def test_the_stored_slash_carries_the_mark_the_gates_match():
    from botoffice import slash as slash_mod
    assert smart_compact.CACHE_SLASH_MARK in slash_mod.encode_slash("compact", "", "raw", trigger="cache")
    assert smart_compact.CACHE_SLASH_MARK not in slash_mod.encode_slash("compact", "", "raw", trigger="idle")

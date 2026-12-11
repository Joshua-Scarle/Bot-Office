"""1.0.6: the pause after N (default 10) automatic turns in a row without an owner reply is removed
(Joshua, Dec 2 2026). The other guards stay; a saved "consecutive" is ignored; a one-time startup step
resumes tasks paused only by the retired guard. 1.0.14: the chat limit and the per-bot cap are gone too
(smart limits: pacing.py)."""
import json
from contextlib import closing
from datetime import timedelta
from uuid import uuid4

import pytest
from test_autocontinue import REAL_LOOP
from test_bot_reply_wake import ASYNC, Desk
from test_continuation import fresh, run_all, run_next, save, system_lines, task_queued, task_setup

from botoffice import continuation
from botoffice.domain import JobStatus
from botoffice.store import now

pytestmark = pytest.mark.continuation_defaults
RETIRED_NOTE = "paused, not blocked: 10 automatic turns in a row without a reply from you. Reply to resume."


# --- automatic turns keep going ---

def test_the_task_loop_runs_past_eleven_automatic_turns(settings):
    store, scheduler, _, bot, item = task_setup(settings, *fresh(30), budget_turns=25)
    save(store, consecutive=2)  # a saved value of the retired setting changes nothing
    jobs = run_all(store, scheduler)
    assert len(jobs) == 25  # the owner's Start + 24 automatic turns, then the task's own budget
    after = scheduler.assignments.get(item.id)
    assert after.status == "blocked" and "budget used" in after.status_note
    with closing(store._connect()) as db:
        codes = {row[0] for row in db.execute("SELECT auto_decision FROM jobs WHERE assignment_id=?", (str(item.id),))}
    assert "consecutive" not in codes
    assert not any("without a reply from you" in line for line in system_lines(store, bot))


@pytest.mark.parametrize("automatic", [10, 11, 50])
def test_decide_does_not_count_automatic_turns(automatic):
    settings = continuation.load(json.dumps({"consecutive": 1}))
    task = continuation.Turn(path="task", run=[(fresh(1)[0], "next")], automatic=automatic)
    assert continuation.decide(settings, task).go
    wake = continuation.Turn(path="chat", kind="wakeup", automatic=0)
    assert continuation.decide(settings, wake).go


def test_a_chat_reply_wake_fires_after_many_automatic_turns(settings):
    desk = Desk(settings, lambda job: (desk.ask(job), ASYNC)[1])
    desk.start_chat()
    with closing(desk.store._connect()) as db:  # 15 automatic turns since the owner last spoke
        for _ in range(15):
            db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,bot_id,source,auto_kind) "
                       "VALUES (?,'x','succeeded','codex',?,?,'chat','chat')",
                       (str(uuid4()), now().isoformat(), str(desk.asker_bot.id)))
    desk.all()
    assert desk.jobs_of(desk.asker_bot, source="wakeup")
    assert not any("in a row without a reply" in line for line in system_lines(desk.store, desk.asker_bot))


def test_a_two_bot_reply_ping_pong_is_paced_not_dropped(settings):
    """1.0.14 smart limits: the chat limit "max" no longer cancels reply wake-ups. Two bots that keep
    messaging each other without getting anywhere ("Asked the other bot.") are paced: after a few turns with
    no progress their next reply wake-up waits (queued, held), nothing is cancelled, and each bot's chat
    says so once."""
    count = iter(range(1000))

    def both(job):
        me = desk.store.get_bot(job.bot_id)
        other = desk.peer_bot if str(me.id) == str(desk.asker_bot.id) else desk.asker_bot
        with closing(desk.store._connect()) as db:  # past the 10-second gap between two messages to one bot
            db.execute("UPDATE agent_messages SET created_at=?", ((now() - timedelta(seconds=20)).isoformat(),))
            db.commit()
        desk.scheduler.turns.post_agent_message(me, other, f"question {next(count)}: what next?", str(job.id),
                                                mode="queue")
        return ASYNC

    desk = Desk(settings, both, peer=both)
    save(desk.store, per_hour=None)  # no office ceiling: only pacing is left to slow it
    desk.start_chat()
    desk.all(limit=200)
    turns = [job for bot in (desk.asker_bot, desk.peer_bot)
             for job in desk.jobs_of(bot, source="wakeup") + desk.jobs_of(bot, source="inbox")]
    held = [job for job in turns if job.status == JobStatus.QUEUED and job.failure_kind == continuation.HELD]
    assert any(job.source == "inbox" for job in held)
    assert all("no progress" in job.error for job in held) and len(turns) <= 20
    held_bot = desk.store.get_bot(held[0].bot_id)
    assert len([line for line in system_lines(desk.store, held_bot) if line.startswith("Pacing ")]) == 1
    with closing(desk.store._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM wakeups WHERE status='cancelled'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM reply_wake_jobs").fetchone()[0] > 0
    assert desk.store.claim(["desktop-1"], {"codex"}) is None  # the ping-pong waits; it is not dropped
    desk.store.add_message(held_bot.id, "user", "Please continue", source="chat")
    delivered = desk.next()
    assert delivered and delivered.id in {job.id for job in held} and delivered.status == JobStatus.SUCCEEDED


def test_reply_wakes_have_no_count_limit(settings):
    desk = Desk(settings, lambda job: (desk.ask(job), ASYNC)[1] if job.source == "chat"
                else "ok, used the answer to finish the report\nBOT-OFFICE-STATUS: done — checked the answer "
                     "against the source, it matches")
    desk.start_chat()  # the owner writes first; then 12 reply wake-ups (more than the old limit of 10)
    with closing(desk.store._connect()) as db:
        for _ in range(12):
            message = str(uuid4())
            db.execute("INSERT INTO agent_messages (id,from_bot,to_bot,body,job_id,thread_id,hop,created_at) "
                       "VALUES (?,?,?,'x',?,?,0,?)",
                       (message, str(desk.asker_bot.id), str(desk.peer_bot.id), str(uuid4()), str(uuid4()),
                        (now() - timedelta(minutes=1)).isoformat()))  # outside the bot-message spacing
            db.execute("INSERT INTO agent_message_origin (message_id,origin_job,woke_at,wake_decision) "
                       "VALUES (?,?,?,'woke')", (message, str(uuid4()), now().isoformat()))
        db.commit()
    desk.all()
    [wake] = desk.jobs_of(desk.asker_bot, source="wakeup")
    assert wake.status == JobStatus.SUCCEEDED
    assert not any("the chat limit" in line for line in system_lines(desk.store, desk.asker_bot))


# --- the other guards still stop ---

def test_no_progress_still_pauses_the_task(settings):
    store, scheduler, _, _, item = task_setup(settings, *REAL_LOOP)
    assert len(run_all(store, scheduler)) == 3
    after = scheduler.assignments.get(item.id)
    assert after.status == "waiting_on_user" and "no progress" in after.status_note


def test_needs_user_still_pauses_the_task(settings):
    store, scheduler, _, _, item = task_setup(settings, *fresh(1),
                                              "Please send a photo of the bed.\nBOT-OFFICE-STATUS: continue — wait")
    assert len(run_all(store, scheduler)) == 2
    after = scheduler.assignments.get(item.id)
    assert after.status == "waiting_on_user" and "blocked or needs you" in after.status_note


def test_the_retired_per_bot_cap_holds_nothing(settings):
    store, scheduler, _, bot, _item = task_setup(settings, *fresh(30), budget_turns=25)
    save(store, per_bot_day=12, per_hour=None)  # 1.0.14: a saved per-bot cap is ignored
    assert len(run_all(store, scheduler)) == 25  # the owner's Start + 24 automatic turns, then the task budget
    with closing(store._connect()) as db:
        assert not db.execute("SELECT 1 FROM jobs WHERE failure_kind=?", (continuation.HELD,)).fetchone()
    assert not any("cap" in line or line.startswith("Pacing ") for line in system_lines(store, bot))


def test_the_hourly_ceiling_and_no_progress_are_kept_and_chat_max_is_gone():
    got = continuation.defaults()
    assert got["per_hour"] == 240 and got["no_progress"] == 3
    assert not {"per_bot_day", "max", "hold_hours"} & set(got)
    for automatic in (10, 50):
        assert continuation.decide(got, continuation.Turn(path="chat", state="not_done", automatic=automatic)).go


# --- the saved setting ---

def test_saved_retired_settings_are_ignored_without_error(settings, monkeypatch):
    monkeypatch.setenv("BOT_OFFICE_AUTO_CONSECUTIVE", "1")
    monkeypatch.setenv("BOT_OFFICE_AUTO_HOLD_HOURS", "1")
    for raw in ({"consecutive": 2, "max": 7}, {"consecutive": "bogus", "max": 7}, {"consecutive": None, "max": 7}):
        got = continuation.load(json.dumps(raw))
        assert not {"consecutive", "max", "hold_hours"} & set(got)
    store = task_setup(settings, "x")[0]
    store.set_meta(continuation.KEY, json.dumps({"consecutive": 3, "per_bot_day": 35, "per_hour": 99}))
    assert continuation.get(store)["per_hour"] == 99 and "per_bot_day" not in continuation.get(store)
    after = save(store, consecutive=5, max=50, per_bot_day=1, hold_hours=1)
    assert not set(continuation.RETIRED) & set(after)
    assert not set(continuation.RETIRED) & set(json.loads(store.get_meta(continuation.KEY)))  # dropped


# --- the one-time resume ---

def _pause(store, item, note, decision):
    """Make *item* look paused by the loop: its last turn finished with *decision*, nothing queued."""
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='cancelled' WHERE assignment_id=? AND status='queued'", (str(item.id),))
        last = db.execute("SELECT id FROM jobs WHERE assignment_id=? AND status NOT IN ('queued','running') "
                          "ORDER BY assignment_turn DESC LIMIT 1", (str(item.id),)).fetchone()[0]
        db.execute("UPDATE jobs SET auto_decision=? WHERE id=?", (decision, last))
        db.execute("UPDATE assignments SET status='waiting_on_user', status_note=? WHERE id=?", (note, str(item.id)))


def test_the_migration_resumes_a_guard_paused_task_once(settings):
    store, scheduler, _, bot, item = task_setup(settings, *fresh(10))
    book = scheduler.assignments
    run_next(store, scheduler)  # the owner's Start
    _pause(store, item, RETIRED_NOTE, "consecutive")
    other = book.create(bot.id, {"title": "Other", "goal": "g", "start": True})
    run_next(store, scheduler)
    _pause(store, other, "paused, not blocked: 3 turns in a row with no progress. Reply to resume.", "no_progress")
    # the guard's note, but its last decision was not the guard: not cleanly identifiable, left alone
    third = book.create(bot.id, {"title": "Third", "goal": "g", "start": True})
    run_next(store, scheduler)
    _pause(store, third, RETIRED_NOTE, "needs_user")

    assert book.resume_consecutive_paused() == [str(item.id)]
    resumed = book.get(item.id)
    assert resumed.status == "active" and "1.0.6" in resumed.status_note
    [queued] = task_queued(store, item)
    with closing(store._connect()) as db:
        assert db.execute("SELECT auto_kind FROM jobs WHERE id=?", (str(queued.id),)).fetchone()[0] == "loop"
        assert db.execute("SELECT 1 FROM meta WHERE key=?", (continuation.NO_CONSECUTIVE_MIGRATION,)).fetchone()
    for left in (other, third):
        assert book.get(left.id).status == "waiting_on_user" and not task_queued(store, left)
    assert run_next(store, scheduler).assignment_id == item.id  # it gets its next turn

    # once only: a task paused like that later is not resumed by a second start
    _pause(store, item, RETIRED_NOTE, "consecutive")
    assert book.resume_consecutive_paused() == []
    assert book.get(item.id).status == "waiting_on_user"


def test_the_migration_leaves_a_pause_older_than_48_hours(settings, caplog):
    import logging
    store, scheduler, _, bot, item = task_setup(settings, *fresh(10))
    book = scheduler.assignments
    run_next(store, scheduler)
    _pause(store, item, RETIRED_NOTE, "consecutive")
    recent = book.create(bot.id, {"title": "Recent", "goal": "g", "start": True})
    run_next(store, scheduler)
    _pause(store, recent, RETIRED_NOTE, "consecutive")
    with closing(store._connect()) as db:  # the old one paused 49 hours ago, the recent one 47
        for task, hours in ((item, 49), (recent, 47)):
            db.execute("UPDATE jobs SET finished_at=? WHERE assignment_id=?",
                       ((now() - timedelta(hours=hours)).isoformat(), str(task.id)))
    with caplog.at_level(logging.INFO, logger="botoffice.continuation"):
        assert book.resume_consecutive_paused() == [str(recent.id)]
    assert book.get(item.id).status == "waiting_on_user" and not task_queued(store, item)
    [line] = [r for r in caplog.records if str(item.id) in r.getMessage() and "older than 48 hours" in r.getMessage()]
    assert line.levelno == logging.INFO
    with closing(store._connect()) as db:  # still once only
        assert db.execute("SELECT 1 FROM meta WHERE key=?", (continuation.NO_CONSECUTIVE_MIGRATION,)).fetchone()


def test_the_migration_skips_a_task_something_else_would_stop(settings):
    store, scheduler, _, _, item = task_setup(settings, *fresh(10), budget_turns=1)
    run_next(store, scheduler)  # the owner's Start uses the whole budget
    _pause(store, item, RETIRED_NOTE, "consecutive")
    assert scheduler.assignments.resume_consecutive_paused() == []
    assert scheduler.assignments.get(item.id).status == "waiting_on_user"


def test_the_migration_is_one_transaction(settings, monkeypatch):
    store, scheduler, _, _, item = task_setup(settings, *fresh(10))
    book = scheduler.assignments
    run_next(store, scheduler)
    _pause(store, item, RETIRED_NOTE, "consecutive")

    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(book, "_enqueue_turn", boom)
    with pytest.raises(RuntimeError):
        book.resume_consecutive_paused()
    assert book.get(item.id).status == "waiting_on_user"  # nothing half-applied
    with closing(store._connect()) as db:
        assert not db.execute("SELECT 1 FROM meta WHERE key=?", (continuation.NO_CONSECUTIVE_MIGRATION,)).fetchone()
    monkeypatch.undo()
    assert book.resume_consecutive_paused() == [str(item.id)]  # retried at the next start


def test_the_scheduler_runs_the_migration_at_start(settings):
    import asyncio
    store, scheduler, _, _, item = task_setup(settings, *fresh(10))
    run_next(store, scheduler)
    _pause(store, item, RETIRED_NOTE, "consecutive")

    async def start_and_stop():
        await scheduler.start()
        await scheduler.stop()

    asyncio.run(start_and_stop())
    assert scheduler.assignments.get(item.id).status == "active" and task_queued(store, item)

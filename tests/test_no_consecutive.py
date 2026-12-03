"""1.0.5: the pause after N (default 10) automatic turns in a row without an owner reply is removed
(Joshua, Dec 2 2026). The other guards stay; a saved "consecutive" is ignored; a one-time startup step
resumes tasks paused only by the retired guard."""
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


def test_a_two_bot_reply_ping_pong_stops_at_the_chat_max(settings):
    """1.0.5 review: with the retired guard gone, the chat limit "max" (10) still bounds reply wake-ups:
    two bots that keep messaging each other are each woken at most 10 times since the owner wrote."""
    count = iter(range(1000))

    peer_started = []

    def both(job):
        """Each reply wakes its asker, which asks back (a new question each time, so msg_guard lets it
        pass): two chains, Test Bot's (from the owner's chat) and Peer's (from its first inbox turn)."""
        me = desk.store.get_bot(job.bot_id)
        other = desk.peer_bot if str(me.id) == str(desk.asker_bot.id) else desk.asker_bot
        if job.source == "inbox" and (me.id != desk.peer_bot.id or peer_started):
            return "Answered.\nBOT-OFFICE-STATUS: done — checked the answer against the source, it matches"
        if job.source == "inbox":
            peer_started.append(1)
        with closing(desk.store._connect()) as db:  # past the 10-second gap between two messages to one bot
            db.execute("UPDATE agent_messages SET created_at=?", ((now() - timedelta(seconds=20)).isoformat(),))
            db.commit()
        desk.scheduler.turns.post_agent_message(me, other, f"question {next(count)}: what next?", str(job.id),
                                                mode="queue")
        return ASYNC

    desk = Desk(settings, both, peer=both)
    save(desk.store, per_bot_day=None, per_hour=None)  # only the chat limit is left to stop it
    desk.start_chat()
    desk.all(limit=200)
    for bot in (desk.asker_bot, desk.peer_bot):
        wakes = desk.jobs_of(bot, source="wakeup")
        assert len(wakes) == 10, (bot.name, len(wakes))
        assert any("10 bot reply wake-ups in a row since you last wrote (the chat limit)" in line
                   for line in system_lines(desk.store, bot))
    assert desk.store.claim(["desktop-1"], {"codex"}) is None  # the ping-pong ended


def test_the_owner_writing_resets_the_reply_wake_count(settings):
    desk = Desk(settings, lambda job: (desk.ask(job), ASYNC)[1] if job.source == "chat"
                else "ok\nBOT-OFFICE-STATUS: done — checked the answer against the source, it matches")
    with closing(desk.store._connect()) as db:  # 10 reply wake-ups before the owner wrote
        for _ in range(10):
            message = str(uuid4())
            db.execute("INSERT INTO agent_messages (id,from_bot,to_bot,body,job_id,thread_id,hop,created_at) "
                       "VALUES (?,?,?,'x',?,?,0,?)",
                       (message, str(desk.asker_bot.id), str(desk.peer_bot.id), str(uuid4()), str(uuid4()),
                        (now() - timedelta(minutes=1)).isoformat()))
            db.execute("INSERT INTO agent_message_origin (message_id,origin_job,woke_at,wake_decision) "
                       "VALUES (?,?,?,'woke')", (message, str(uuid4()), now().isoformat()))
        assert desk.book._reply_wakes_since_owner(db, str(desk.asker_bot.id)) == 10
    desk.start_chat()  # the owner writes: the count starts again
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


def test_the_per_bot_cap_still_holds_turns(settings):
    store, scheduler, _, bot, item = task_setup(settings, *fresh(30))
    save(store, per_bot_day=12, per_hour=None)
    assert len(run_all(store, scheduler)) == 13  # the owner's Start + 12 automatic turns
    [held] = task_queued(store, item)
    with closing(store._connect()) as db:
        assert db.execute("SELECT failure_kind FROM jobs WHERE id=?", (str(held.id),)).fetchone()[0] == continuation.HELD
    assert "per-bot cap of 12" in system_lines(store, bot)[-1]


def test_the_hourly_cap_and_chat_max_are_unchanged():
    got = continuation.defaults()
    assert got["per_bot_day"] == 80 and got["per_hour"] == 80 and got["max"] == 10 and got["no_progress"] == 3
    stop = continuation.decide(got, continuation.Turn(path="chat", state="not_done", automatic=10))
    assert not stop.go and stop.code == "chain_max"


# --- the saved setting ---

def test_a_saved_consecutive_is_ignored_without_error(settings, monkeypatch):
    monkeypatch.setenv("BOT_OFFICE_AUTO_CONSECUTIVE", "1")
    for raw in ({"consecutive": 2, "max": 7}, {"consecutive": "bogus", "max": 7}, {"consecutive": None, "max": 7}):
        got = continuation.load(json.dumps(raw))
        assert got["max"] == 7 and "consecutive" not in got and continuation.chat_limit(got) == 7
    store = task_setup(settings, "x")[0]
    store.set_meta(continuation.KEY, json.dumps({"consecutive": 3, "per_bot_day": 35}))
    assert continuation.get(store)["per_bot_day"] == 35
    after = save(store, consecutive=5, max=50)  # max above the old consecutive is fine now
    assert after["max"] == 50 and "consecutive" not in after
    assert "consecutive" not in json.loads(store.get_meta(continuation.KEY))  # dropped from the saved row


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
    assert resumed.status == "active" and "1.0.5" in resumed.status_note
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

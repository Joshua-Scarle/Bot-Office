"""0.12.74: overnight MPG task stalls (Dec 1).

(c) a task waiting on a Railway job was parked waiting_on_user because its reply said "still blocked":
    a blocked/waiting status whose reason is an external job or another bot now waits on that
    (waiting_on_bot: its watch, a wake-up or the stall sweep resumes it); the owner is parked on only
    for an explicit waiting_on_user, a reason naming the owner, or a real owner question.
(d) a Not started task sat 14 h because auto-start needed the bot to have no task in progress: a bot
    whose tasks in progress all wait on a bot or job now gets its next task too (at most 2 in progress,
    never while one waits on the owner, never a task the owner stopped).
"""
from contextlib import closing
from uuid import uuid4

import pytest
from test_continuation import run_all, task_setup

from botoffice import autocontinue, continuation
from botoffice.assignments import Assignments
from botoffice.store import JobStore, now

pytestmark = pytest.mark.continuation_defaults


# --- (c) classification ---

@pytest.mark.parametrize("reason", [
    "waiting for Railway job 7f3a to finish",
    "still blocked on the Railway job",
    "blocked until the CI run completes",
    "waiting on the review from MPG Lead",
    "watch on the training job is pending",
    "waiting on another bot's reply",
])
def test_external_wait_reasons(reason):
    assert autocontinue.external_wait(reason)


@pytest.mark.parametrize("reason", [
    "waiting for your approval of the Railway job",
    "blocked until Joshua confirms the build budget",
    "need the owner to log in to Railway",
    "should I rerun the job?",
    "can't run the tests: permission denied",
    "the placement check fails",
    "",
])
def test_owner_or_plain_reasons_are_not_external(reason):
    assert autocontinue.external_wait(reason) is None


def test_decide_external_wait_is_not_needs_user():
    turn = continuation.Turn(path="task", run=[("Still blocked: the Railway job is still running.",
                                                "waiting for Railway job abc to finish")])
    decision = continuation.decide(continuation.defaults(), turn)
    assert not decision.go and decision.code == "external"


def test_decide_real_owner_question_still_parks_on_owner():
    turn = continuation.Turn(path="task", run=[("Still blocked on the Railway job. Would you like me to cancel it?",
                                                "waiting for Railway job abc")])
    decision = continuation.decide(continuation.defaults(), turn)
    assert decision.code == "needs_user"


def test_decide_chat_path_unchanged():
    turn = continuation.Turn(path="chat", state="not_done",
                             run=[("Still blocked on the Railway job.", "waiting for Railway job abc")])
    assert continuation.decide(continuation.defaults(), turn).code == "needs_user"


# --- (c) end to end through the task loop ---

def test_continue_still_blocked_on_railway_job_waits_on_the_job(settings):
    """The a2c9b40d case: a continue turn whose reply says "still blocked" while a Railway job runs."""
    store, scheduler, _, _bot, item = task_setup(
        settings, "Submitted the sweep. Still blocked: Railway job r-17 is still running.\n"
                  "BOT-OFFICE-STATUS: continue — waiting for Railway job r-17 to finish")
    assert len(run_all(store, scheduler)) == 1
    after = scheduler.assignments.get(item.id)
    assert after.status == "waiting_on_bot" and "external job" in after.status_note


def test_blocked_status_with_external_reason_waits_on_the_job(settings):
    store, scheduler, _, _bot, item = task_setup(
        settings, "Kicked off the build.\nBOT-OFFICE-STATUS: blocked — waiting on the CI build to finish")
    run_all(store, scheduler)
    after = scheduler.assignments.get(item.id)
    assert after.status == "waiting_on_bot"
    assert any(e["kind"] == "guard" and "external job" in e["note"] for e in scheduler.assignments.events(item.id))


def test_blocked_status_naming_the_owner_stays_blocked(settings):
    store, scheduler, _, _bot, item = task_setup(
        settings, "Ready to run.\nBOT-OFFICE-STATUS: blocked — waiting for your approval to start the Railway job")
    run_all(store, scheduler)
    assert scheduler.assignments.get(item.id).status == "blocked"


def test_explicit_waiting_on_user_still_parks_on_owner(settings):
    store, scheduler, _, _bot, item = task_setup(
        settings, "Job submitted.\nBOT-OFFICE-STATUS: waiting_on_user — waiting for the Railway job")
    run_all(store, scheduler)
    assert scheduler.assignments.get(item.id).status == "waiting_on_user"


def test_still_blocked_without_a_job_still_parks_on_owner(settings):
    store, scheduler, _, _bot, item = task_setup(
        settings, "Still blocked on the photo.\nBOT-OFFICE-STATUS: continue — wait")
    run_all(store, scheduler)
    assert scheduler.assignments.get(item.id).status == "waiting_on_user"


def test_external_wait_keeps_its_wakeups_and_a_watch_resumes_it(settings):
    store, scheduler, _, bot, item = task_setup(
        settings, "Still blocked: Railway job r-17 is still running.\n"
                  "BOT-OFFICE-STATUS: continue — waiting for Railway job r-17 to finish",
        "Railway job r-17 finished; results saved.\nBOT-OFFICE-STATUS: continue — next")
    run_all(store, scheduler, limit=1)
    tasks = scheduler.assignments
    assert tasks.get(item.id).status == "waiting_on_bot"
    wake = str(uuid4())
    with closing(tasks._tx()) as db:
        db.execute("INSERT INTO wakeups (id,bot_id,assignment_id,note,status,created_at) VALUES (?,?,?,?,'pending',?)",
                   (wake, str(bot.id), str(item.id), "Railway job finished", now().isoformat()))
        row = db.execute("SELECT * FROM wakeups WHERE id=?", (wake,)).fetchone()
        assert tasks._fire(db, row) == 1  # a waiting_on_user task would be skipped here
        db.commit()
    assert tasks.get(item.id).status == "active"


# --- (d) auto-start beside a task that waits on a bot or job ---

def _bot(tmp_path):
    store = JobStore(tmp_path / "db.sqlite")
    bot = store.create_bot("Worker", "", "codex", None)
    return store, bot, Assignments(store)


def _between_turns(store, assignment_id, status="active"):
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='done', assignment_settled=1 WHERE assignment_id=?", (str(assignment_id),))
        db.execute("UPDATE assignments SET status=? WHERE id=?", (status, str(assignment_id)))


def _watch(store, bot_id, assignment_id):
    with closing(store._connect()) as db:
        db.execute("INSERT INTO run_watches (id,bot_id,assignment_id,note,created_at,deadline,status) "
                   "VALUES (?,?,?,?,?,?,'pending')",
                   (str(uuid4()), str(bot_id), str(assignment_id), "railway job", now().isoformat(), now().isoformat()))


def test_next_task_starts_while_the_active_one_waits_on_a_bot(tmp_path):
    store, bot, tasks = _bot(tmp_path)
    first = tasks.create(bot.id, {"title": "first", "priority": "high"})
    second = tasks.create(bot.id, {"title": "second"})
    tasks.auto_start()
    _between_turns(store, first.id, "waiting_on_bot")
    tasks.auto_start()
    assert tasks.get(second.id).status == "active"
    assert any("auto-started" in e["note"] for e in tasks.events(second.id))


def test_next_task_starts_while_the_active_one_has_a_pending_watch(tmp_path):
    store, bot, tasks = _bot(tmp_path)
    first = tasks.create(bot.id, {"title": "first", "priority": "high"})
    second = tasks.create(bot.id, {"title": "second"})
    tasks.auto_start()
    _between_turns(store, first.id)
    tasks.auto_start()
    assert tasks.get(second.id).status == "open"  # active between turns, no watch: being worked on
    _watch(store, bot.id, first.id)
    tasks.auto_start()
    assert tasks.get(second.id).status == "active"


def test_at_most_two_tasks_in_progress(tmp_path):
    store, bot, tasks = _bot(tmp_path)
    first = tasks.create(bot.id, {"title": "first", "priority": "high"})
    second = tasks.create(bot.id, {"title": "second", "priority": "high"})
    third = tasks.create(bot.id, {"title": "third"})
    tasks.auto_start()
    _between_turns(store, first.id, "waiting_on_bot")
    tasks.auto_start()
    _between_turns(store, second.id, "waiting_on_bot")
    tasks.auto_start()
    assert tasks.get(second.id).status == "waiting_on_bot"
    assert tasks.get(third.id).status == "open"


def test_never_while_a_task_waits_on_the_owner(tmp_path):
    store, bot, tasks = _bot(tmp_path)
    asked = tasks.create(bot.id, {"title": "asked", "priority": "high"})
    first = tasks.create(bot.id, {"title": "first", "priority": "high"})
    second = tasks.create(bot.id, {"title": "second"})
    tasks.auto_start()
    _between_turns(store, asked.id, "waiting_on_user")
    tasks.auto_start()
    assert tasks.get(first.id).status == "active"  # idle apart from the owner's task: as before
    _between_turns(store, first.id, "waiting_on_bot")
    tasks.auto_start()
    assert tasks.get(second.id).status == "open"


def test_respects_the_owner_setting_and_owner_stopped_tasks(tmp_path):
    store, bot, tasks = _bot(tmp_path)
    first = tasks.create(bot.id, {"title": "first", "priority": "high"})
    stopped = tasks.create(bot.id, {"title": "stopped", "priority": "high"})
    tasks.auto_start()
    _between_turns(store, first.id, "waiting_on_bot")
    tasks.start(stopped.id)
    tasks.stop(stopped.id)
    store.update_bot(bot.id, auto_start_tasks=0)
    fresh = tasks.create(bot.id, {"title": "fresh"})
    tasks.auto_start()
    assert tasks.get(fresh.id).status == "open"
    store.update_bot(bot.id, auto_start_tasks=1)
    tasks.auto_start()
    assert tasks.get(stopped.id).status == "open"  # the owner stopped it: only the owner starts it
    assert tasks.get(fresh.id).status == "active"


def test_not_while_the_bot_has_a_job_queued(tmp_path):
    store, bot, tasks = _bot(tmp_path)
    first = tasks.create(bot.id, {"title": "first", "priority": "high"})
    second = tasks.create(bot.id, {"title": "second"})
    tasks.auto_start()  # first's turn is queued
    with closing(store._connect()) as db:
        db.execute("UPDATE assignments SET status='waiting_on_bot' WHERE id=?", (str(first.id),))
    tasks.auto_start()
    assert tasks.get(second.id).status == "open"

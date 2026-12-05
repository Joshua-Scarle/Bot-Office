"""Usage fixes (owner, Dec 2 2026; usage-waste report items 1, 2, 5 and 7):

1. smart compaction at about 150k (soft_pct 38 of the 400k hard limit); a requested compaction runs before the
   bot's next queued turn (open cards, tasks in progress and queued turns no longer hold it back; only a running
   turn does, and then it runs when that turn ends); a wake after more than an hour idle with over 100k of
   context compacts first;
2. a model-free pre-check before opted-in check routines: skipped (no model call) when nothing changed (an idle
   worker or a subordinate's finished turn is a change; an error fails open; nothing is opted in by name);
5. acknowledgement / FYI-only bot messages and replies go to the next real turn as context instead of waking;
7. the stall sweep leaves a bot with a live background job (a systemd --user unit, a process, a watch) alone.
"""
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from test_smart_compact import ContextAdapter, _queued, _run_one, _setup

from botoffice import background, msg_guard, routine_precheck, smart_compact, stall_sweep
from botoffice import slash as slash_mod
from botoffice.assignments import Assignments
from botoffice.domain import JobStatus
from botoffice.store import JobStore, now


def _trigger(job_or_row):
    raw = job_or_row["slash"] if isinstance(job_or_row, dict) else job_or_row.slash
    return (json.loads(raw) if raw else {}).get("trigger")


def _open_question(store, bot):
    with closing(store._connect()) as db:
        db.execute("INSERT INTO questions (id, bot_id, job_id, message_id, payload, status, blocking, created_at) "
                   "VALUES ('q1', ?, NULL, 0, '{}', 'open', 0, ?)", (str(bot.id), now().isoformat()))


# ---- 1. compaction ----
def test_soft_threshold_is_about_150k_of_the_400k_hard_limit(settings, monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_COMPACT_TOKENS", raising=False)
    monkeypatch.delenv("BOT_OFFICE_SMART_COMPACT_PCT", raising=False)
    store, _scheduler, bot = _setup(settings, ContextAdapter())
    assert smart_compact.DEFAULTS["soft_pct"] == 38
    assert smart_compact.limits(store, bot) == (400_000, 152_000)
    merged = smart_compact.get(store)
    assert smart_compact.decide("smart", tokens=160_000, hard=400_000, settings=merged, blockers=[], last=None,
                                now=datetime.now(UTC))[0] is True
    assert smart_compact.decide("smart", tokens=140_000, hard=400_000, settings=merged, blockers=[], last=None,
                                now=datetime.now(UTC))[0] is False


def test_requested_compaction_runs_before_a_queued_routine_turn_despite_an_open_card(settings):
    def ask(job):
        if not _trigger(job):
            smart_compact.request(scheduler.memory.bot_dir(bot.id), str(job.id), "step finished")
            scheduler.turns.post_message(bot, "Progress check", source="routine")  # queued meanwhile

    adapter = ContextAdapter(reports=[{"tokens": 240_000}], during=ask)
    store, scheduler, bot = _setup(settings, adapter)
    _open_question(store, bot)
    scheduler.turns.post_message(bot, "work")
    _run_one(store, scheduler)
    adapter.during = None
    assert store.compaction_blockers(bot.id) == ["another turn is queued or running", "a question is open"]
    assert sorted(_trigger(q) or "" for q in _queued(store, bot)) == ["", "bot"]
    compaction = _run_one(store, scheduler)  # claimed first, ahead of the routine turn
    assert _trigger(compaction) == "bot" and adapter.jobs[-1].prompt == "/compact"
    routine = _run_one(store, scheduler)
    assert routine.source == "routine"
    assert not [m.text for m in store.list_messages(bot.id) if "Compaction asked by the bot" in m.text]


def test_a_running_turn_holds_a_requested_compaction_until_it_ends(settings):
    adapter = ContextAdapter(reports=[{"tokens": 240_000}])
    store, scheduler, bot = _setup(settings, adapter)
    bot_dir = scheduler.memory.bot_dir(bot.id)
    other = store.create("other lane", "claude", bot_id=bot.id, source="inbox")

    def ask(job):
        if str(job.id) != str(other.id):
            smart_compact.request(bot_dir, str(job.id), "done here")
            with closing(store._connect()) as db:  # another turn of the bot started meanwhile
                db.execute("UPDATE jobs SET status='running', started_at=? WHERE id=?", (now().isoformat(), str(other.id)))

    adapter.during = ask
    scheduler.turns.post_message(bot, "work")
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (str(other.id),))  # not claimable before
    _run_one(store, scheduler)
    adapter.during = None
    assert _queued(store, bot) == []
    assert smart_compact.pending(bot_dir)["reason"] == "done here"
    assert "waits: another turn is running" in [m.text for m in store.list_messages(bot.id)][-1]
    store.finish(other.id, JobStatus.SUCCEEDED)
    assert scheduler._maybe_compact(store.get(other.id), JobStatus.SUCCEEDED) == "queued"
    [queued] = _queued(store, bot)
    assert _trigger(queued) == "bot" and smart_compact.pending(bot_dir) is None


def _idle_bot(settings, tokens, idle_minutes):
    adapter = ContextAdapter(reports=[{"tokens": tokens}])
    store, scheduler, bot = _setup(settings, adapter)
    smart_compact.update(store, {"soft_pct": 95})  # no smart compaction after the first turn
    scheduler.turns.post_message(bot, "earlier work")
    first = _run_one(store, scheduler)
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET finished_at=? WHERE id=?",
                   ((now() - timedelta(minutes=idle_minutes)).isoformat(), str(first.id)))
    return adapter, store, scheduler, bot


def test_a_wake_after_an_idle_hour_with_a_large_context_compacts_first(settings):
    adapter, store, scheduler, bot = _idle_bot(settings, 180_000, idle_minutes=75)
    scheduler.turns.post_message(bot, "You scheduled this wake-up", source="wakeup")
    scheduler._idle_wake_compactions()
    assert sorted(_trigger(q) or "" for q in _queued(store, bot)) == ["", "idle"]
    scheduler._idle_wake_compactions()  # checked once: no second compaction
    assert len(_queued(store, bot)) == 2
    compaction = _run_one(store, scheduler)
    assert _trigger(compaction) == "idle" and adapter.jobs[-1].prompt == "/compact"
    assert _run_one(store, scheduler).source == "wakeup"


@pytest.mark.parametrize("tokens, idle_minutes, source", [(180_000, 30, "wakeup"), (90_000, 120, "wakeup"),
                                                          (180_000, 120, "chat")])
def test_no_idle_compaction_when_recent_small_or_the_owner_writes(settings, tokens, idle_minutes, source):
    _adapter, store, scheduler, bot = _idle_bot(settings, tokens, idle_minutes)
    scheduler.turns.post_message(bot, "hello", source=source)
    scheduler._idle_wake_compactions()
    assert [_trigger(q) for q in _queued(store, bot)] == [None]


# ---- 2. routine pre-check ----
def _routine_setup(settings):
    adapter = ContextAdapter()
    store, scheduler, bot = _setup(settings, adapter)
    routine = store.create_routine(bot.id, "* * * * *", "Progress check: look at your workers", True,
                                   name="Progress check", precheck=True)
    started = (now() - timedelta(minutes=30)).isoformat()
    with closing(store._connect()) as db:  # its last run started 30 minutes ago
        db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,started_at,finished_at,bot_id,source,"
                   "routine_id,priority) VALUES (?,'check','succeeded','claude',?,?,?,?,'routine',?,3)",
                   (str(uuid4()), started, started, started, str(bot.id), str(routine.id)))
    return store, scheduler, bot, routine


def _fire(store, scheduler, routine):
    current = datetime.now(UTC).replace(second=0, microsecond=0)
    store.update_routine(routine.id, scan_cursor=current - timedelta(minutes=1))
    scheduler._fire_routine(store.get_routine(routine.id), current)
    return [j for j in store.list() if j.routine_id == routine.id and j.status == JobStatus.QUEUED]


def test_precheck_skips_a_check_routine_when_nothing_changed(settings):
    store, scheduler, bot, routine = _routine_setup(settings)
    # an acknowledgement queued as context is not a change
    other = store.create_bot("Worker", "", "claude", None)
    assert scheduler.turns.post_agent_message(other, bot, "Thanks!")[2]["delivery"] == "context"
    assert _fire(store, scheduler, routine) == []
    after = store.get_routine(routine.id)
    assert after.precheck_skips == 1 and after.last_skip_at is not None and after.last_run_at is not None


def test_precheck_runs_the_check_routine_when_something_changed(settings):
    store, scheduler, bot, routine = _routine_setup(settings)
    scheduler.turns.post_message(bot, "please also look at the logs")  # the owner wrote meanwhile
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='succeeded' WHERE bot_id=? AND source='chat'", (str(bot.id),))
    [queued] = _fire(store, scheduler, routine)
    assert queued.source == "routine" and store.get_routine(routine.id).precheck_skips == 0


def test_precheck_sees_a_subordinates_task_change_and_never_guesses_from_text(settings):
    store, scheduler, lead, routine = _routine_setup(settings)
    store.update_routine(routine.id, name="MPG Lead check")
    worker = store.create_bot("Ada Worker", "", "claude", None)
    with closing(store._connect()) as db:
        db.execute("INSERT INTO meta (key, value) VALUES ('stall_sweep', ?) ON CONFLICT(key) DO UPDATE SET "
                   "value=excluded.value", (json.dumps({"leads": {str(worker.id): str(lead.id)}}),))
        db.commit()
        since = (now() - timedelta(minutes=30)).isoformat()
        assert routine_precheck.changes(db, str(lead.id), since) == []
    Assignments(store).create(worker.id, {"title": "New work", "goal": "g"})
    with closing(store._connect()) as db:
        assert routine_precheck.changes(db, str(lead.id), since) == ["a task changed"]
    # a routine that did not opt in is never pre-checked, whatever its text says
    plain = store.create_routine(lead.id, "* * * * *", "Progress check", True)
    assert plain.precheck is False and len(_fire(store, scheduler, plain)) == 1


def test_one_time_migration_only_logs_candidates_and_opts_nothing_in(settings, caplog):
    store, _scheduler, bot = _setup(settings, ContextAdapter())
    names = ["Progress check", "hourly subordinate check", "Hourly check", "Daily report", None]
    made = {name: store.create_routine(bot.id, "0 * * * *", "check things", True, name=name) for name in names}
    with closing(store._connect()) as db, caplog.at_level("INFO", logger="botoffice.routine_precheck"):
        db.execute("DELETE FROM meta WHERE key=?", (routine_precheck.MIGRATION_KEY,))
        ids = set(routine_precheck.migrate(db))
        assert routine_precheck.migrate(db) == []  # once only
    assert ids == {str(made[n].id) for n in ("Progress check", "hourly subordinate check", "Hourly check")}
    assert all(store.get_routine(routine.id).precheck is False for routine in made.values())  # left opted out
    assert any("pre-check candidates" in r.getMessage() and str(made["Hourly check"].id) in r.getMessage()
               for r in caplog.records)


def _lead_and_worker(store, lead, routine_prompt_names=False):
    worker = store.create_bot("Ada Worker", "", "claude", None)
    if not routine_prompt_names:
        with closing(store._connect()) as db:
            db.execute("INSERT INTO meta (key, value) VALUES ('stall_sweep', ?) ON CONFLICT(key) DO UPDATE SET "
                       "value=excluded.value", (json.dumps({"leads": {str(worker.id): str(lead.id)}}),))
            db.commit()
    return worker


def test_precheck_runs_when_a_subordinate_turn_succeeded(settings):
    store, _scheduler, lead, _routine = _routine_setup(settings)
    worker = _lead_and_worker(store, lead)
    since = (now() - timedelta(minutes=30)).isoformat()
    with closing(store._connect()) as db:
        assert routine_precheck.changes(db, str(lead.id), since) == []
        stamp = (now() - timedelta(minutes=5)).isoformat()
        db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,started_at,finished_at,bot_id,source,"
                   "priority) VALUES (?,'work','succeeded','claude',?,?,?,?,'chat',3)",
                   (str(uuid4()), stamp, stamp, stamp, str(worker.id)))
        assert routine_precheck.changes(db, str(lead.id), since) == ["a subordinate's turn ended"]


def test_precheck_runs_for_a_worker_idle_on_an_active_task_and_sees_bots_its_prompt_names(settings):
    store, _scheduler, owner_bot, _routine = _routine_setup(settings)
    # the check's bot is not the worker's lead: only the prompt names the worker
    worker = _lead_and_worker(store, owner_bot, routine_prompt_names=True)
    task = Assignments(store).create(worker.id, {"title": "Train the model", "goal": "g"})
    old = (now() - timedelta(minutes=50)).isoformat()
    with closing(store._connect()) as db:
        db.execute("UPDATE assignments SET status='active', updated_at=?, created_at=? WHERE id=?",
                   (old, old, str(task.id)))
        db.execute("UPDATE assignment_events SET created_at=? WHERE assignment_id=?", (old, str(task.id)))
        since, current = (now() - timedelta(minutes=30)).isoformat(), now()
        assert routine_precheck.changes(db, str(owner_bot.id), since, current) == []  # not named: not looked at
        prompt = "Hourly check: look at Ada Worker and nudge it if idle"
        assert routine_precheck.changes(db, str(owner_bot.id), since, current, prompt) == [
            "a task has had no event or turn for 45 min"]
        # a turn of the worker 10 minutes ago: not idle
        recent = (now() - timedelta(minutes=10)).isoformat()
        db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,started_at,finished_at,bot_id,source,"
                   "priority) VALUES (?,'w','succeeded','claude',?,?,?,?,'chat',3)",
                   (str(uuid4()), recent, recent, recent, str(worker.id)))
        assert "a task has had no event or turn for 45 min" not in routine_precheck.changes(
            db, str(owner_bot.id), since, current, prompt)
    assert routine_precheck.MAX_SKIP_HOURS == 2


def test_a_precheck_error_fails_open_and_the_routine_runs(settings, monkeypatch, caplog):
    store, scheduler, _bot, routine = _routine_setup(settings)

    def broken(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(routine_precheck, "decide", broken)
    with caplog.at_level("WARNING"):
        [queued] = _fire(store, scheduler, routine)
    assert queued.source == "routine" and store.get_routine(routine.id).precheck_skips == 0
    assert any("pre-check failed, so it runs" in r.getMessage() for r in caplog.records)


# ---- 5. acknowledgements and FYIs as queued context ----
@pytest.mark.parametrize("text", ["Thanks!", "got it, thanks 👍", "FYI, no action needed: I handed my part over.",
                                  "Nothing's left for me.\nBOT-OFFICE-STATUS: done"])
def test_ack_and_fyi_only_messages_are_context(text):
    assert msg_guard.is_context_only(text)


@pytest.mark.parametrize("text", ["Can you check the log?", "Thanks! Could you rerun it", "FYI the deploy failed",
                                  "FYI build 12 is green", "Done, merged in abc1234", "ok, starting the migration now",
                                  "FYI I finished, but please review it", "FYI, the proposal was rejected",
                                  "Merged and approved, no reply needed", "FYI: the fix is live, nothing for you to do",
                                  "Heads-up: shipped. No action needed."])
def test_questions_requests_new_data_and_outcomes_still_wake(text):
    assert not msg_guard.is_context_only(text)


def test_fyi_rejected_wakes_the_bot(settings):
    store, scheduler, bot = _setup(settings, ContextAdapter())
    sender = store.create_bot("Peer Bot", "", "claude", None)
    _m, job, item = scheduler.turns.post_agent_message(sender, bot, "FYI, the proposal was rejected")
    assert item["delivery"] == "start" and job is not None


def test_a_reply_to_the_targets_own_question_wakes_it(settings):
    store, scheduler, bot = _setup(settings, ContextAdapter())
    peer = store.create_bot("Peer Bot", "", "claude", None)
    # the bot asked the peer a question; the peer answers with a message of its own that reads like an FYI
    _m, asked_job, _i = scheduler.turns.post_agent_message(bot, peer, "Can you look whether my parser is right?")
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='running', started_at=? WHERE id=?", (now().isoformat(), str(asked_job.id)))
    text = "Looks correct, nothing for you to do."
    assert msg_guard.is_context_only(text)
    _m, job, item = scheduler.turns.post_agent_message(peer, bot, text)
    assert item["delivery"] == "start" and job is not None
    # an acknowledgement from a bot it asked nothing is still context
    other = store.create_bot("Third Bot", "", "claude", None)
    assert scheduler.turns.post_agent_message(other, bot, "Thanks!")[2]["delivery"] == "context"


def test_an_open_task_waiting_on_the_sender_gets_woken_by_its_ack(settings):
    store, scheduler, bot = _setup(settings, ContextAdapter())
    peer = store.create_bot("Peer Bot", "", "claude", None)
    task = Assignments(store).create(bot.id, {"title": "Hand over", "goal": "g"})
    origin = store.create("task turn", "claude", bot_id=bot.id, source="chat")
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET assignment_id=?, status='succeeded', outcome='done' WHERE id=?",
                   (str(task.id), str(origin.id)))
    scheduler.turns.post_agent_message(bot, peer, "FYI I handed the UI tests over to you.", str(origin.id))
    assert scheduler.turns.post_agent_message(peer, bot, "Thanks!")[2]["delivery"] != "context"


def test_an_ack_is_queued_for_the_next_turn_while_a_question_still_wakes(settings):
    adapter = ContextAdapter()
    store, scheduler, bot = _setup(settings, adapter)
    sender = store.create_bot("Peer Bot", "", "claude", None)
    _msg, job, item = scheduler.turns.post_agent_message(sender, bot, "Thanks, got it!")
    assert item["delivery"] == "context" and job is None and item["mode"] == "context"
    assert _queued(store, bot) == []  # no turn of its own
    assert any(m.text == "Thanks, got it!" and m.job_id is None for m in store.list_messages(bot.id))
    asker = store.create_bot("Asking Bot", "", "claude", None)  # (one message per pair per 10 s)
    _msg, job, item = scheduler.turns.post_agent_message(asker, bot, "Can you send me the log path?",
                                                         context_ok=True)
    assert item["delivery"] == "start" and job is not None
    _run_one(store, scheduler)
    prompt = adapter.jobs[-1].resume_prompt
    assert "Message from bot Peer Bot: Thanks, got it!" in prompt and "no reply is needed" in prompt
    scheduler.turns.post_message(bot, "next")
    _run_one(store, scheduler)
    assert "Thanks, got it!" not in adapter.jobs[-1].resume_prompt  # shown once


def test_a_send_that_waits_for_the_reply_is_never_deferred(settings):
    store, scheduler, bot = _setup(settings, ContextAdapter())
    sender = store.create_bot("Peer Bot", "", "claude", None)
    assert scheduler.turns.post_agent_message(sender, bot, "Thanks!", context_ok=False)[2]["delivery"] == "start"


def _ack_reply(scheduler, store, bot, peer, sent):
    origin = store.create("asked", "claude", bot_id=bot.id, source="chat")
    # the turn sent a message with bot-msg and ended done; the peer's inbox turn answered with an ack
    _m, reply_job, _item = scheduler.turns.post_agent_message(bot, peer, sent, str(origin.id), mode="queue",
                                                              context_ok=False)
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='succeeded', outcome='done', finished_at=? WHERE id=?",
                   (now().isoformat(), str(origin.id)))
        db.execute("UPDATE jobs SET status='succeeded', reply_text='Thanks, nothing for me to do.', finished_at=? "
                   "WHERE id=?", (now().isoformat(), str(reply_job.id)))


def test_an_ack_reply_to_the_bots_own_question_wakes_it(settings):
    store, scheduler, bot = _setup(settings, ContextAdapter())
    peer = store.create_bot("Peer Bot", "", "claude", None)
    _ack_reply(scheduler, store, bot, peer, "is the build green?")
    assert scheduler.assignments.wake_for_replies(bot.id) == 1
    assert store.take_queued_context(bot.id, "next-job") == []


def test_an_ack_reply_is_queued_as_context_not_a_wake(settings):
    store, scheduler, bot = _setup(settings, ContextAdapter())
    peer = store.create_bot("Peer Bot", "", "claude", None)
    _ack_reply(scheduler, store, bot, peer, "FYI I took over the UI tests.")  # an FYI, not a question
    assert scheduler.assignments.wake_for_replies(bot.id) == 0
    assert not [j for j in store.list() if j.bot_id == bot.id and j.source == "wakeup"]
    assert store.take_queued_context(bot.id, "next-job") == [
        "Peer Bot replied to the message you sent: Thanks, nothing for me to do."]


def test_a_note_of_a_replaced_failed_turn_goes_to_the_next_turn(settings):
    store, _scheduler, bot = _setup(settings, ContextAdapter())
    with closing(store._connect()) as db:
        from botoffice.store import add_queued_context
        add_queued_context(db, str(bot.id), "Message from bot Peer: thanks")
    first = store.create("turn", "claude", bot_id=bot.id, source="chat")
    assert store.take_queued_context(bot.id, first.id) == ["Message from bot Peer: thanks"]
    assert store.take_queued_context(bot.id, first.id) == ["Message from bot Peer: thanks"]  # a retry: again
    second = store.create("turn 2", "claude", bot_id=bot.id, source="chat")
    assert store.take_queued_context(bot.id, second.id) == []  # still with the first turn while that runs
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='failed' WHERE id=?", (str(first.id),))
    # the failed turn was replaced (a new turn, not a retry): the note is released to it
    replacement = store.create("continuation", "claude", bot_id=bot.id, source="chat")
    assert store.take_queued_context(bot.id, replacement.id) == ["Message from bot Peer: thanks"]
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (str(replacement.id),))
    assert store.take_queued_context(bot.id, uuid4()) == []  # a succeeded turn keeps its notes


# ---- 7. the stall sweep sees background jobs ----
def _stalled(tmp_path):
    store = JobStore(tmp_path / "db.sqlite3")
    asg = Assignments(store)
    bot = store.create_bot("MPG Worker 1 (BO)", "", "claude", None)
    task = asg.create(bot.id, {"title": "Run the UI tests", "goal": "g"})
    with closing(store._connect()) as db:
        db.execute("UPDATE assignments SET status='active', last_progress_at=? WHERE id=?",
                   ((now() - timedelta(hours=5)).isoformat(), str(task.id)))
    return store, asg, bot


def _units(*names):
    def run(*args):
        if args[0] == "list-units":
            return "".join(f"{name} loaded active running {name} job\n" for name in names)
        return "".join(f"Id={name}\nWorkingDirectory=/home/x\n\n" for name in names)
    return run


def test_stall_sweep_leaves_a_bot_with_a_live_systemd_unit_alone(tmp_path, monkeypatch):
    store, asg, bot = _stalled(tmp_path)
    monkeypatch.setattr(background, "processes", lambda *a, **k: [])
    monkeypatch.setattr(background, "_systemctl", _units("mpg-worker-1-ui-tests.service", "other.service"))
    counts = stall_sweep.sweep(store, asg, 3)
    assert counts["woken"] == 0 and counts["skipped"] == 1
    assert not [j for j in store.list() if j.bot_id == bot.id]
    # another bot's unit (mpg-worker-10) does not count: once nothing of this bot runs, it is woken
    monkeypatch.setattr(background, "_systemctl", _units("mpg-worker-10-train.service"))
    assert stall_sweep.sweep(store, asg, 3)["woken"] == 1


def test_stall_sweep_leaves_a_bot_with_a_pending_watch_alone(tmp_path, monkeypatch):
    store, asg, bot = _stalled(tmp_path)
    monkeypatch.setattr(background, "processes", lambda *a, **k: [])
    monkeypatch.setattr(background, "_systemctl", lambda *a: "")
    with closing(store._connect()) as db:
        db.execute("INSERT INTO run_watches (id,bot_id,path,note,created_at,deadline) VALUES ('w1',?,'/tmp/x',"
                   "'railway job 7f3a',?,?)", (str(bot.id), now().isoformat(), (now() + timedelta(hours=2)).isoformat()))
    assert stall_sweep.sweep(store, asg, 3)["woken"] == 0


def test_a_unit_older_than_24h_does_not_count_and_skips_end_after_24h(tmp_path, monkeypatch):
    start = background._unit_started("Thu 2026-12-03 04:46:58 CET")
    assert start is not None and background._unit_started("") is None and background._unit_started("@100") == 100.0
    units = [{"id": "mpg-worker-1-old.service", "description": "", "cwd": "", "started": repr(1000.0)},
             {"id": "mpg-worker-1-new.service", "description": "", "cwd": "", "started": repr(1000.0 + 30 * 3600)},
             {"id": "mpg-worker-1-unknown.service", "description": "", "cwd": "", "started": ""}]
    assert background.units_of("ffff", "MPG Worker 1 (BO)", [], units, now=1000.0 + 26 * 3600) == [
        "unit mpg-worker-1-new.service", "unit mpg-worker-1-unknown.service"]

    def run(*args):
        if args[0] == "list-units":
            return "mpg-worker-1-old.service loaded active running old\n"
        assert "ActiveEnterTimestamp" in args
        return "Id=mpg-worker-1-old.service\nWorkingDirectory=/home/x\nActiveEnterTimestamp=@1000\n\n"

    assert background.running_units(run)[0]["started"] == repr(1000.0)
    # a unit that names the bot and is recent: the stall is left alone, but only for 24 h of skips
    store, asg, _bot = _stalled(tmp_path)
    monkeypatch.setattr(background, "processes", lambda *a, **k: [])
    monkeypatch.setattr(background, "_systemctl", _units("mpg-worker-1-ui-tests.service"))
    first = now()
    assert stall_sweep.sweep(store, asg, 3, stamp=first)["woken"] == 0
    assert stall_sweep.sweep(store, asg, 3, stamp=first + timedelta(hours=12))["woken"] == 0
    with closing(store._connect()) as db:
        assert db.execute("SELECT skips FROM stall_background_skips").fetchone()["skips"] == 2
    assert stall_sweep.sweep(store, asg, 3, stamp=first + timedelta(hours=24, minutes=1))["woken"] == 1


def test_background_processes_by_marker_or_working_directory(tmp_path):
    proc = tmp_path / "proc"
    (proc / "stat").parent.mkdir(parents=True)
    (proc / "stat").write_text("cpu 1 2 3\nbtime 0\n")
    bot_dir = tmp_path / "data" / "bots" / "b1"
    bot_dir.mkdir(parents=True)

    def process(pid, environ=b"", cwd=None, state="S"):
        entry = proc / str(pid)
        entry.mkdir()
        (entry / "environ").write_bytes(environ)
        (entry / "comm").write_text(f"cmd{pid}\n")
        (entry / "stat").write_text(f"{pid} (cmd) {state} " + " ".join(["0"] * 30))
        (entry / "cwd").symlink_to(cwd or tmp_path)

    process(11, b"HOME=/x\0BOT_OFFICE_BOT_ID=b1\0")
    process(12, cwd=bot_dir / "..")  # a sibling directory, not the bot's
    process(13, cwd=bot_dir)
    process(14, b"BOT_OFFICE_BOT_ID=b1\0", state="Z")  # a zombie runs nothing
    process(15, b"BOT_OFFICE_BOT_ID=b10\0")
    found = background.processes("b1", [bot_dir], proc, now=1000.0)
    assert sorted(found) == ["cmd11 (pid 11)", "cmd13 (pid 13)"]


def test_unit_names_match_the_bot_id_or_name_slug_only():
    units = [{"id": "run-u42.service", "description": "b5e3c0de tests", "cwd": ""},
             {"id": "mpg-worker-1.service", "description": "", "cwd": ""},
             {"id": "mpg-worker-12.service", "description": "", "cwd": ""},
             {"id": "x.service", "description": "", "cwd": "/data/bots/b5e3c0de-0000/work"}]
    assert background.units_of("b5e3c0de-1111-2222-3333-444455556666", "Other", [], units) == ["unit run-u42.service"]
    assert background.units_of("ffffffff-1111", "MPG Worker 1 (BO)", [], units) == ["unit mpg-worker-1.service"]
    from pathlib import Path
    assert background.units_of("aaaa", "Zed", [Path("/data/bots/b5e3c0de-0000")], units) == ["unit x.service"]


def test_requested_compaction_trigger_labels_and_slash_round_trip():
    encoded = slash_mod.encode_slash("compact", "", "raw", trigger="idle")
    assert slash_mod.decode_slash(encoded)["trigger"] == "idle"
    assert smart_compact.status_line("idle", 200_000, 30_000) == (
        "Conversation compacted (on a wake after an idle hour, 200k → 30k tokens)")


def test_an_empty_reply_is_not_a_wake_up_for_the_sender():
    from botoffice import msg_guard
    for text in ("", "BOT-OFFICE-STATUS: done: nothing new", "(no reply)", "  \n"):
        assert msg_guard.is_empty_reply(text)
    for text in ("Done, merged.", "Which branch?", "ok thanks"):
        assert not msg_guard.is_empty_reply(text)


@pytest.mark.parametrize("outcome,as_context", [("done", True), ("done: nothing new", True),
                                                ("done: merged the change", False)])
def test_an_empty_reply_wakes_the_sender_only_when_its_status_says_something(tmp_path, outcome, as_context):
    store = JobStore(tmp_path / "db.sqlite3")
    sender = store.create_bot("Lead", "", "codex", None)
    job_id = str(uuid4())
    with closing(store._connect()) as db:
        db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,outcome) VALUES (?,?,'succeeded','codex',?,?)",
                   (job_id, "p", now().isoformat(), outcome))
        db.commit()
    reply = {"status": "succeeded", "reply_text": "", "id": "m1", "target": "Worker", "origin_job": job_id,
             "reply_job": job_id}
    with closing(store._connect()) as db:
        assert Assignments(store)._reply_as_context(db, str(sender.id), reply, None) is as_context

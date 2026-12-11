"""1.0.14 smart limits (pacing.py): no hard cap on a bot's turns or wake-ups. A bot is slowed only while its
automatic turns make no progress, with a growing wait; its work waits and is never dropped; it recovers by
itself; the owner is told once per bot per day in the bot's chat."""
import json
from contextlib import closing
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from test_continuation import fresh, run_all, system_lines, task_setup

from botoffice import continuation, pacing, quiet
from botoffice.assignments import Assignments
from botoffice.domain import JobStatus
from botoffice.store import JobStore, now

OLD_WAKE_LIMIT, OLD_BUDGET_TURNS, OLD_AUTO_PER_BOT = 24, 40, 80  # the retired hard caps
SAME = "Checked the build again; it is still running, nothing new to report yet."


def reply_wake(n, who="Bea"):
    """1.0.20.4: the prompt of a reply wake-up (assignments._reply_wake): another bot answered."""
    return f"{who} {quiet.REPLY_WAKE_HEAD}\n<reply from {who}>answer {n}</reply from {who}>"


def self_wake(note, minute):
    """The prompt of a wake-up the bot scheduled itself (assignments._fire): stamped with the minute it was made."""
    return f"You scheduled this wake-up at 5 Dec 3:{minute:02d} PM ET: {note}"


@pytest.fixture
def store(settings):
    settings.ensure_dirs()
    return JobStore(settings.data_dir / "agentdesk.sqlite3")


def finished(store, bot, reply=SAME, *, ago=timedelta(minutes=1), tools=(), kind="wakeup", prompt="p",
             outcome="continue: waiting", seconds=120, source="wakeup", evidence=None):
    """A finished automatic turn of *bot* that ended *ago*; *tools* are (name, summary) tool events."""
    job_id, end = str(uuid4()), now() - ago
    with closing(store._connect()) as db:
        db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,started_at,finished_at,bot_id,source,"
                   "auto_kind,reply_text,outcome,evidence) VALUES (?,?,'succeeded','codex',?,?,?,?,?,?,?,?,?)",
                   (job_id, prompt, (end - timedelta(seconds=seconds)).isoformat(),
                    (end - timedelta(seconds=seconds)).isoformat(), end.isoformat(), str(bot.id), source, kind, reply,
                    outcome, evidence))
        for seq, (name, summary) in enumerate(tools, 1):
            db.execute("INSERT INTO job_events (job_id,seq,kind,data,created_at) VALUES (?,?,'tool',?,?)",
                       (job_id, seq, json.dumps({"name": name, "summary": summary}), end.isoformat()))
        db.commit()
    return job_id


def queue_wake(store, bot, prompt="wake"):
    job = store.create(prompt, "codex", bot_id=bot.id, source="wakeup")
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET auto_kind='wakeup' WHERE id=?", (str(job.id),))
        db.commit()
    return str(job.id)


def row(store, job_id):
    with closing(store._connect()) as db:
        return dict(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


def pacing_lines(store, bot):
    return [line for line in system_lines(store, bot) if line.startswith("Pacing ")]


def age(store, bot, by):
    """Time passes: every finished turn of *bot* and every wait of its queued turns move *by* into the past."""
    with closing(store._connect()) as db:
        for job in db.execute("SELECT id, not_before FROM jobs WHERE bot_id=? AND status='queued' AND not_before "
                              "IS NOT NULL", (str(bot.id),)).fetchall():
            db.execute("UPDATE jobs SET not_before=? WHERE id=?",
                       ((datetime.fromisoformat(job["not_before"]) - by).isoformat(), job["id"]))
        for job in db.execute("SELECT id, started_at, finished_at FROM jobs WHERE bot_id=? AND finished_at IS NOT NULL",
                              (str(bot.id),)).fetchall():
            start, end = (datetime.fromisoformat(job[key]) - by for key in ("started_at", "finished_at"))
            db.execute("UPDATE jobs SET started_at=?, finished_at=? WHERE id=?",
                       (start.isoformat(), end.isoformat(), job["id"]))
        db.commit()


# --- a productive bot is never slowed ---

def test_a_productive_task_loop_runs_past_every_old_limit(settings):
    store, scheduler, _, bot, _item = task_setup(settings, *fresh(50), budget_turns=46)
    jobs = run_all(store, scheduler, limit=100)
    assert len(jobs) == 46 > OLD_BUDGET_TURNS > OLD_WAKE_LIMIT  # Start + 45 automatic turns, then its task budget
    with closing(store._connect()) as db:
        assert not db.execute("SELECT 1 FROM jobs WHERE failure_kind=?", (continuation.HELD,)).fetchone()
    assert not pacing_lines(store, bot)


def test_a_bot_with_progress_is_never_held_whatever_its_count(store):
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(OLD_AUTO_PER_BOT + 20):  # 100 automatic turns today, each edits a file
        finished(store, bot, SAME, ago=timedelta(minutes=100 - n), tools=[("Edit", f"src/m{n}.py")])
    wake = queue_wake(store, bot)
    assert str(store.claim(["desktop-1"], {"codex"}).id) == wake
    assert not pacing_lines(store, bot)


@pytest.mark.parametrize("tools,event", [
    ([("Write", "notes.md")], None), ([("apply_patch", "")], None), ([("Bash", "git commit -m 'fix'")], None),
    ([("command", "git -C /repo push origin feat")], None), ([], "checkpoint"), ([], "status"),
])
def test_each_kind_of_progress_counts(store, tools, event):
    bot = store.create_bot("Ada", "", "codex", None)
    for _ in range(5):
        finished(store, bot, ago=timedelta(minutes=3))
    newest = finished(store, bot, ago=timedelta(minutes=1), tools=tools)
    if event:
        with closing(store._connect()) as db:
            db.execute("INSERT INTO assignment_events (assignment_id,kind,note,job_id,created_at) VALUES ('t',?,'',?,?)",
                       (event, newest, now().isoformat()))
            db.commit()
    with closing(store._connect()) as db:
        assert pacing.state(db, str(bot.id), now()).streak == 0


# --- a looping bot is paced, then recovers ---

def test_a_looping_bot_is_paced_with_a_flat_wait_and_recovers(store):
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(4):  # a wake-up, then three more in a row with the same reply and nothing done
        finished(store, bot, ago=timedelta(minutes=4 - n))
    wake = queue_wake(store, bot)
    assert store.claim(["desktop-1"], {"codex"}) is None
    held = row(store, wake)
    assert held["status"] == "queued" and held["failure_kind"] == continuation.HELD and pacing.is_paced(held["error"])
    assert "3 automatic turns in a row with no progress (near-identical replies)" in held["error"]
    first_wait = continuation.held_view(held["not_before"], held["error"])
    assert first_wait["held_kind"] == "paced"
    # five minutes after the last turn it runs (paced, not stopped) ...
    age(store, bot, timedelta(minutes=5))
    claimed = store.claim(["desktop-1"], {"codex"})
    assert str(claimed.id) == wake
    store.finish(wake, JobStatus.SUCCEEDED, reply_text=SAME)
    # ... and with a fourth turn without progress the next wait is the same 5 minutes (1.0.20.3: never doubles)
    second = queue_wake(store, bot)
    assert store.claim(["desktop-1"], {"codex"}) is None
    with closing(store._connect()) as db:
        state, settings = pacing.state(db, str(bot.id), now()), pacing.read(db)
    assert state.streak == 4 and pacing.delay(settings, 4) == timedelta(minutes=5)
    age(store, bot, timedelta(minutes=3))
    assert store.claim(["desktop-1"], {"codex"}) is None  # 3 < 5 minutes: still waiting
    age(store, bot, timedelta(minutes=3))
    assert str(store.claim(["desktop-1"], {"codex"}).id) == second
    # a turn with progress: full speed at once
    store.finish(second, JobStatus.SUCCEEDED, reply_text=SAME)
    finished(store, bot, "Fixed the build script and pushed it.", ago=timedelta(seconds=5),
             tools=[("Bash", "git push origin main")])
    third = queue_wake(store, bot)
    assert str(store.claim(["desktop-1"], {"codex"}).id) == third


def test_the_wait_is_flat_and_never_doubles(store):
    """1.0.20.3 (the owner, Dec 5: no exponential backoff): base_minutes after the last turn, whatever the
    streak; max_minutes is still accepted but no longer used."""
    settings = pacing.load(None)
    assert [pacing.delay(settings, n).total_seconds() // 60 for n in (2, 3, 4, 5, 6, 7, 8, 20, 100)] == \
        [0, 5, 5, 5, 5, 5, 5, 5, 5]
    settings = pacing.load('{"base_minutes": 7, "max_minutes": 30}')
    assert settings["max_minutes"] == 30
    assert {pacing.delay(settings, n) for n in range(3, 40)} == {timedelta(minutes=7)}


@pytest.mark.parametrize("reply,outcome,evidence,source,kind", [
    ("", "done", "nothing new", "wakeup", "wakeup"),            # BOT-OFFICE-STATUS: done — nothing new
    ("", "done", None, "wakeup", "wakeup"),                      # done with no reply text
    ("(no reply)", "done", None, "wakeup", "wakeup"),
    ("Nothing new.", "done", "nothing new", "wakeup", "wakeup"),  # next to no text with "nothing new"
    ("", "done", "nothing new", "inbox", "chat"),               # an inbox continuation answering another bot
])
def test_a_quiet_answer_to_a_wake_up_is_left_out_of_the_streak(store, reply, outcome, evidence, source, kind):
    """1.0.20.3 (Bot-Office#11): a quiet status-only answer to a wake-up or a bot's reply neither counts nor
    ends the streak."""
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(3):  # two turns without progress (the oldest has nothing to compare: progress) ...
        finished(store, bot, ago=timedelta(minutes=10 - n))
    for n in range(5):  # ... then five quiet answers to different wake-ups
        finished(store, bot, reply, ago=timedelta(minutes=6 - n), outcome=outcome, evidence=evidence,
                 source=source, kind=kind, prompt=reply_wake(n))
    with closing(store._connect()) as db:
        assert pacing.state(db, str(bot.id), now()).streak == 2  # not counted, and the streak is not reset
    wake = queue_wake(store, bot)
    assert str(store.claim(["desktop-1"], {"codex"}).id) == wake  # below stuck_after: not paced


def test_a_quiet_answer_does_not_end_a_streak_and_a_real_reply_still_counts(store):
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(4):  # three turns without progress
        finished(store, bot, ago=timedelta(minutes=7 - n))
    finished(store, bot, "", ago=timedelta(minutes=2), outcome="done", evidence="nothing new", prompt=reply_wake(9))
    with closing(store._connect()) as db:
        state = pacing.state(db, str(bot.id), now())
    assert state.streak == 3 and state.why.startswith("near-identical")  # still paced: the quiet turn is skipped
    # not quiet: a done with a longer body, a not_done, an owner-sourced chat turn
    for reply, outcome, source, kind in [("ok", "continue: x", "wakeup", "wakeup"), ("", "done", "chat", "chat"),
                                         ("", "done", "assignment", "loop")]:
        other = store.create_bot(f"B{kind}{source}", "", "codex", None)
        finished(store, other, reply, outcome=outcome, source=source, kind=kind)
        with closing(store._connect()) as db:
            assert pacing.state(db, str(other.id), now()).streak == 1, (reply, outcome, source)


def test_the_same_wake_up_answered_quietly_again_still_counts(store):
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(3):
        finished(store, bot, "", ago=timedelta(minutes=3 - n), outcome="done", evidence="nothing new",
                 prompt=reply_wake(1))
    with closing(store._connect()) as db:
        state = pacing.state(db, str(bot.id), now())
    # judged as usual (empty turns), not left out; the oldest has nothing to compare, so it is a quiet answer
    assert state.streak == 2 and state.why.startswith("empty turns")


def test_a_self_scheduled_quiet_wake_up_loop_is_paced(store):
    """1.0.20.4 (review #1): a bot that schedules a wake-up, answers "done — nothing new" and schedules the next
    gets a differently stamped prompt each time. Those quiet answers are not left out of the streak (only answers
    to another bot are), so the loop is paced."""
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(4):
        finished(store, bot, "", ago=timedelta(seconds=30 * (4 - n)), outcome="done", evidence="nothing new",
                 prompt=self_wake("check the deploy", n))
    with closing(store._connect()) as db:
        state = pacing.state(db, str(bot.id), now())
    assert state.streak == 4 and state.why.startswith("empty turns")
    wake = queue_wake(store, bot, prompt=self_wake("check the deploy", 9))
    assert store.claim(["desktop-1"], {"codex"}) is None  # paced: it waits
    assert row(store, wake)["status"] == "queued"


def test_a_self_scheduled_wake_up_is_the_same_wake_up_whatever_its_stamp(store):
    """1.0.20.4 (review #1): "the same wake-up firing again" ignores the minute the wake-up was scheduled."""
    bot = store.create_bot("Ada", "", "codex", None)
    variants = ["Looked at the deploy log, the rollout is still at step two of five.",
                "Deploy is at step three now, the health checks are green so far.",
                "Deploy finished step four; waiting for the canary to report back."]
    for n in range(3):
        finished(store, bot, variants[n], ago=timedelta(minutes=3 - n), outcome="done",
                 tools=[("Bash", f"kubectl rollout status deploy/web --step {n}")], prompt=self_wake("check the deploy", n))
    with closing(store._connect()) as db:
        rows = db.execute("SELECT * FROM jobs WHERE bot_id=? ORDER BY finished_at DESC", (str(bot.id),)).fetchall()
        assert pacing.judge(db, rows[0], rows[1:]).why == "the same wake-up firing again"
    assert pacing._wake_key(self_wake("a", 1)) == pacing._wake_key(self_wake("a", 59)) != pacing._wake_key(self_wake("b", 1))


def test_the_owner_writing_ends_the_pacing(store):
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(6):
        finished(store, bot, ago=timedelta(seconds=30 * (6 - n)))  # newest 30 s ago: inside the flat 5-minute wait
    wake = queue_wake(store, bot)
    assert store.claim(["desktop-1"], {"codex"}) is None
    store.add_message(bot.id, "user", "try the other build server", source="chat")
    assert str(store.claim(["desktop-1"], {"codex"}).id) == wake  # a held wake-up is kept, not dropped


def test_new_hold_after_owner_message_is_not_released_by_old_message(store):
    bot = store.create_bot("Ada", "", "codex", None)
    wake = queue_wake(store, bot)
    stamp = now()
    with closing(store._connect()) as db:
        pacing.hold(db, wake, "no progress", stamp + timedelta(minutes=5), stamp - timedelta(minutes=1))
        db.commit()
    store.add_message(bot.id, "user", "continue", source="chat")
    with closing(store._connect()) as db:
        pacing.release_after_owner(db)
        assert db.execute("SELECT not_before FROM jobs WHERE id=?", (wake,)).fetchone()[0] is None
        continuation.unhold(db, wake)
        later = now() + timedelta(seconds=1)
        pacing.hold(db, wake, "no progress", later + timedelta(minutes=5), later)
        pacing.release_after_owner(db)
        assert db.execute("SELECT not_before FROM jobs WHERE id=?", (wake,)).fetchone()[0] is not None


@pytest.mark.parametrize("reply,tools,outcome,prompt,why", [
    ("ok", [], "continue: x", "p", "empty turns"),
    ("Still waiting for the CI run on the branch to finish before I can merge.", [("Bash", "gh run view")],
     "continue: waiting for the github actions run on the release branch", "p", "the same status reason again"),
])
def test_the_no_progress_reasons(store, reply, tools, outcome, prompt, why):
    bot = store.create_bot("Ada", "", "codex", None)
    variants = ["Looked at the CI run; nothing changed yet.", "Polled the pipeline status once more.",
                "Another look at the workflow; it is queued.", "The release job has not started its tests."]
    for n in range(4):
        finished(store, bot, reply if why == "empty turns" else variants[n], ago=timedelta(minutes=4 - n),
                 tools=tools, outcome=outcome, prompt=prompt)
    with closing(store._connect()) as db:
        state = pacing.state(db, str(bot.id), now())
    assert state.streak == (4 if why == "empty turns" else 3) and state.why.startswith(why)


def test_a_standing_reason_with_new_tool_calls_is_progress(store):
    """Review P2: a bot running a new experiment batch per turn (Bash only) under one status reason is not
    slowed; the same reason with the very same tool calls (polling) still is."""
    bot = store.create_bot("Ada", "", "codex", None)
    replies = ["Batch one done: validation loss dropped to 0.41 on the porosity split.",
               "Second sweep finished, learning rate 3e-4 beats 1e-3 by a clear margin.",
               "Dropout ablation: removing it hurts the held-out labs, keeping 0.1.",
               "Tried the wider network; no gain over baseline, reverting that branch.",
               "Ensemble of five seeds gives the most stable ranking accuracy so far."]
    for n in range(5):
        finished(store, bot, replies[n],
                 ago=timedelta(minutes=5 - n), tools=[("Bash", f"python train.py --seeds {n * 8}-{n * 8 + 7}")],
                 outcome="continue: running the next seed batch of the sweep", kind="loop")
    with closing(store._connect()) as db:
        assert pacing.state(db, str(bot.id), now()).streak == 0
    wake = queue_wake(store, bot)
    assert str(store.claim(["desktop-1"], {"codex"}).id) == wake


def owner_task_turn(store, bot, priority):
    """A finished non-automatic task turn of *bot*: priority 1 is the owner's Start or Reply."""
    job_id = str(uuid4())
    with closing(store._connect()) as db:
        db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,started_at,finished_at,bot_id,source,"
                   "priority,reply_text) VALUES (?,'(the user replied) go on','succeeded','codex',?,?,?,?,'assignment',?,"
                   "'Done: switched build server.')",
                   (job_id, now().isoformat(), now().isoformat(), now().isoformat(), str(bot.id), priority))
        db.commit()


@pytest.mark.parametrize("priority,paced", [(1, False), (2, True)])
def test_the_owners_task_reply_or_start_ends_the_pacing(store, priority, paced):
    """Review P2: the owner's Start or Reply on a task (source 'assignment', not a chat message) resets the
    streak like a chat message; a bot's or the system's own start (loop priority) does not."""
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(6):
        finished(store, bot, ago=timedelta(seconds=30 * (6 - n)))  # newest 30 s ago: inside the flat 5-minute wait
    wake = queue_wake(store, bot)
    assert store.claim(["desktop-1"], {"codex"}) is None
    owner_task_turn(store, bot, priority)
    continuation.release_held(store)
    claimed = store.claim(["desktop-1"], {"codex"})
    assert (claimed is None) if paced else (str(claimed.id) == wake)


def test_the_office_pacing_line_is_once_per_bot_per_day(store):
    """Review P3: the office ceiling's chat line is posted once per bot per New York day, not per held job."""
    ada, bea = store.create_bot("Ada", "", "codex", None), store.create_bot("Bea", "", "codex", None)
    until, why = now() + timedelta(minutes=20), "office pacing: all bots together started 240 automatic turns"
    with closing(store._connect()) as db:
        for bot in (ada, ada, ada, bea):
            continuation.hold(db, queue_wake(store, bot), why, until, now())
        db.commit()

    def slowed(bot):
        return [line for line in system_lines(store, bot) if line.startswith("Automatic work slowed")]
    assert len(slowed(ada)) == 1 and len(slowed(bea)) == 1
    with closing(store._connect()) as db:  # a new day: told again
        db.execute("UPDATE meta SET value='2000-01-01' WHERE key=?", (continuation.CEILING_NOTICE_KEY + str(ada.id),))
        continuation.hold(db, queue_wake(store, ada), why, until, now())
        db.commit()
    assert len(slowed(ada)) == 2 and len(slowed(bea)) == 1


def test_the_same_wake_up_firing_again_is_no_progress(store):
    bot = store.create_bot("Ada", "", "codex", None)
    replies = ["Looked at the queue: two items, both in progress.", "Polled the deployment, it reports running.",
               "Checked the job list; one finished, one queued."]
    for n in range(3):
        finished(store, bot, replies[n], ago=timedelta(minutes=3 - n), tools=[("Bash", "ls")],
                 prompt="You scheduled this wake-up: check the deploy", outcome=f"continue: r{n}")
    with closing(store._connect()) as db:
        state = pacing.state(db, str(bot.id), now())
    assert state.streak == 2 and state.why == "the same wake-up firing again"  # the oldest has nothing to compare


def test_pacing_off_and_settings(store, monkeypatch):
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(5):
        finished(store, bot, ago=timedelta(minutes=5 - n))
    wake = queue_wake(store, bot)
    pacing.update(store, {"enabled": False})
    assert str(store.claim(["desktop-1"], {"codex"}).id) == wake
    with pytest.raises(ValueError):
        pacing.update(store, {"stuck_after": 0})
    monkeypatch.setenv("BOT_OFFICE_PACING_MAX_MINUTES", "30")
    monkeypatch.setenv("BOT_OFFICE_PACING_STUCK_AFTER", "bogus")
    got = pacing.load(None)
    assert got["max_minutes"] == 30 and got["stuck_after"] == 3 and got["base_minutes"] == 5
    assert "empty_seconds" not in got


# --- wake-ups and replies over the old 24 a day wait, never dropped ---

def test_wake_ups_and_replies_past_24_a_day_are_deferred_not_dropped(store):
    book = Assignments(store)
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(5):  # the bot is looping: it will be paced
        finished(store, bot, ago=timedelta(minutes=5 - n))
    stamp = now().isoformat()
    with closing(store._connect()) as db:
        for n in range(OLD_WAKE_LIMIT + 6):
            db.execute("INSERT INTO wakeups (id,bot_id,note,status,created_at,due_at) VALUES (?,?,?,'pending',?,?)",
                       (str(uuid4()), str(bot.id), f"check {n}", stamp, stamp))
        db.commit()
    assert book.fire_due() == OLD_WAKE_LIMIT + 6  # every one fires: no daily limit
    with closing(store._connect()) as db:
        for n in range(6):  # bot-to-bot replies too (the old chain limit was 10 in a row)
            db.execute("BEGIN IMMEDIATE")
            # 1.0.20.3: the first queues a turn; the rest are merged into it (one queued reply wake-up per bot)
            assert book._queue_reply_wake(db, str(bot.id), {"target": "Bea", "status": "succeeded",
                                                             "reply_text": f"answer {n}", "error": None,
                                                             "failure_kind": None}, None) == (1 if n == 0 else 0)
            db.commit()
        assert db.execute("SELECT COUNT(*) FROM wakeups WHERE status='cancelled'").fetchone()[0] == 0
        queued = db.execute("SELECT COUNT(*) FROM jobs WHERE bot_id=? AND status='queued' AND auto_kind='wakeup'",
                            (str(bot.id),)).fetchone()[0]
        [merged] = db.execute("SELECT prompt FROM jobs j JOIN wakeups w ON w.job_id=j.id WHERE w.note='reply from Bea' "
                              "GROUP BY j.id").fetchall()
    assert queued == OLD_WAKE_LIMIT + 7
    assert all(f"answer {n}" in merged["prompt"] for n in range(6))
    assert store.claim(["desktop-1"], {"codex"}) is None  # paced: they wait
    with closing(store._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM jobs WHERE bot_id=? AND status='queued'",
                          (str(bot.id),)).fetchone()[0] == OLD_WAKE_LIMIT + 7  # none cancelled
    assert not any("skipped" in line for line in system_lines(store, bot))
    age(store, bot, timedelta(minutes=30))  # its wait is over: they run, one at a time
    assert store.claim(["desktop-1"], {"codex"}) is not None


# --- the owner hears about it once per bot per day ---

def test_one_chat_notice_per_bot_per_day(store):
    ada, bea = store.create_bot("Ada", "", "codex", None), store.create_bot("Bea", "", "codex", None)
    for bot in (ada, bea):
        for n in range(4):
            finished(store, bot, ago=timedelta(minutes=4 - n))
    for _ in range(4):  # held again and again (claims, releases): still one line each
        for bot in (ada, bea):
            queue_wake(store, bot)
        assert store.claim(["desktop-1"], {"codex"}) is None
        continuation.release_held(store)
    for bot in (ada, bea):
        [line] = pacing_lines(store, bot)
        assert line.startswith(f"Pacing {bot.name}: 3 automatic turns in a row with no progress (near-identical replies)")
        assert "Nothing is dropped" in line and "(Shown once a day per bot.)" in line
    with closing(store._connect()) as db:  # a new day: told again
        db.execute("UPDATE meta SET value='2000-01-01' WHERE key=?", (pacing.NOTICE_KEY + str(ada.id),))
        db.commit()
    continuation.release_held(store)
    assert store.claim(["desktop-1"], {"codex"}) is None
    assert len(pacing_lines(store, ada)) == 2 and len(pacing_lines(store, bea)) == 1


# --- 1.2.4 (Bot-Office#11): quiet answers to reactive wake-ups neither count nor use up the look-back ---

def reply_wake(n):  # each firing differs, as real ones do (an identical prompt again is the same wake-up repeating)
    return f"MS Worker 1 {quiet.REPLY_WAKE_HEAD}\n(no reply {n})"


def test_a_quiet_answer_to_a_reply_wake_is_not_stuck(store):  # a watch wake-up answered quietly is still paced (1.0.20.4)
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(8):
        finished(store, bot, "", ago=timedelta(minutes=10 - n), prompt=reply_wake(n), outcome="done")
    with closing(store._connect()) as db:
        assert pacing.state(db, str(bot.id), now()).streak == 0
    wake = queue_wake(store, bot)
    assert str(store.claim(["desktop-1"], {"codex"}).id) == wake
    assert not pacing_lines(store, bot)


def test_a_self_driven_empty_wake_loop_is_still_paced(store):
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(5):
        finished(store, bot, "ok", ago=timedelta(minutes=10 - n), prompt=f"Bot-Office wakeup: poll {n}")
    with closing(store._connect()) as db:
        state = pacing.state(db, str(bot.id), now())
    assert state.streak == 5 and "empty" in state.why


def test_a_quiet_reactive_turn_neither_breaks_nor_extends_a_real_streak(store):
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(3):
        finished(store, bot, "ok", ago=timedelta(minutes=20 - n), prompt=f"Bot-Office wakeup: poll {n}")
        finished(store, bot, "", ago=timedelta(minutes=10 - n), prompt=reply_wake(n), outcome="done")
    with closing(store._connect()) as db:
        assert pacing.state(db, str(bot.id), now()).streak == 3


def test_many_quiet_reactive_turns_do_not_hide_a_real_streak(store):
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(5):
        finished(store, bot, "ok", ago=timedelta(minutes=100 - n), prompt=f"Bot-Office wakeup: poll {n}")
    for n in range(20):
        finished(store, bot, "", ago=timedelta(minutes=50 - n), prompt=reply_wake(n), outcome="done")
    with closing(store._connect()) as db:
        assert pacing.state(db, str(bot.id), now()).streak == 5


def test_a_short_real_reply_to_a_reactive_wake_is_still_judged(store):
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(4):
        finished(store, bot, "ok", ago=timedelta(minutes=20 - n), prompt=f"Bot-Office wakeup: poll {n}")
    finished(store, bot, "fixed it", ago=timedelta(minutes=5), prompt=reply_wake(0))
    with closing(store._connect()) as db:
        assert pacing.state(db, str(bot.id), now()).streak == 5


def test_an_empty_reactive_turn_that_did_not_succeed_is_still_judged(store):
    bot = store.create_bot("Ada", "", "codex", None)
    for n in range(4):
        job = finished(store, bot, "", ago=timedelta(minutes=20 - n), prompt=reply_wake(0))
        with closing(store._connect()) as db:
            db.execute("UPDATE jobs SET status='incomplete' WHERE id=?", (job,))
            db.commit()
    with closing(store._connect()) as db:
        assert pacing.state(db, str(bot.id), now()).streak == 4

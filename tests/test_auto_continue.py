"""0.11.10: a turn that ends not_done is continued automatically, within the owner's limit."""
import asyncio
from contextlib import closing
from pathlib import Path

import pytest

from botoffice import baseline
from botoffice.domain import JobStatus
from botoffice.providers.base import RunResult
from botoffice.providers.fake import FakeAdapter
from botoffice.scheduler import AUTO_CONTINUE_LINE, Scheduler
from botoffice.store import JobStore


class ReplyAdapter(FakeAdapter):
    """Replies with the next scripted text (the last one repeats); *during* runs inside a turn."""

    def __init__(self, replies, during=None):
        super().__init__()
        self.replies, self.during, self.jobs = list(replies), during, []

    async def run(self, job, workspace, log_path, timeout):
        self.jobs.append(job)
        if self.during:
            self.during(job)
        text = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        (workspace / "reply.txt").write_text(text)
        log_path.write_text("ok\n")
        return RunResult("succeeded", exit_code=0)


NOT_DONE = "Halfway there.\nBOT-OFFICE-STATUS: not_done — next: write the tests"


def _setup(settings, replies, during=None, source="chat"):
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    adapter = ReplyAdapter(replies, during)
    scheduler = Scheduler(store, settings, {"codex": adapter})
    bot = store.create_bot("Ada", "", "codex", None)
    scheduler.turns.post_message(bot, "build the thing", source=source)
    return store, scheduler, adapter, bot


def _run_one(store, scheduler):
    job = store.claim(("desktop-1",), {"codex"})
    if job is None:
        return None
    asyncio.run(scheduler._execute(0, job))
    return store.get(job.id)


def _run_all(store, scheduler, limit=60):
    done = []
    while (job := _run_one(store, scheduler)) is not None and len(done) < limit:
        done.append(job)
    return done


def _queued(store, bot):
    with closing(store._connect()) as db:
        return [dict(r) for r in db.execute("SELECT * FROM jobs WHERE bot_id=? AND status='queued'", (str(bot.id),))]


def test_not_done_queues_a_continuation_in_the_same_source(settings):
    store, scheduler, _, bot = _setup(settings, [NOT_DONE, "All done.\nBOT-OFFICE-STATUS: done"])
    first = _run_one(store, scheduler)
    assert first.status == JobStatus.INCOMPLETE
    [queued] = _queued(store, bot)
    assert queued["source"] == "chat" and queued["continue_count"] == 1 and queued["continued_from"] == str(first.id)
    assert "Automatic continuation 1:" in queued["prompt"]
    # the continuation is machinery: kept (and shown with ?archived=true) but not in the chat
    assert not [m for m in store.list_messages(bot.id) if m.sender == "Bot-Office"]
    assert not [m for m in store.list_messages(bot.id) if m.role == "system" and m.text.startswith("Not done")]
    lines = [m for m in store.list_messages(bot.id, include_hidden=True) if m.sender == "Bot-Office"]
    assert lines[-1].text == AUTO_CONTINUE_LINE.format(n=1) and lines[-1].hidden
    assert lines[-1].author == "office"
    second = _run_one(store, scheduler)
    assert second.status == JobStatus.SUCCEEDED and second.continue_count == 1
    assert "an automatic continuation of your unfinished task" in (
        settings.data_dir / "workspaces" / str(second.id) / "prompt.txt").read_text()
    assert _queued(store, bot) == []  # done: the chain ends


@pytest.mark.parametrize("ending", [
    "Need the API key.\nBOT-OFFICE-STATUS: waiting_on_user — which key?",
    "Can't reach the server.\nBOT-OFFICE-STATUS: blocked — host down",
    "Finished.\nBOT-OFFICE-STATUS: done",
    "Finished, no status line.",
])
def test_only_not_done_continues(settings, ending):
    store, scheduler, _, bot = _setup(settings, [ending])
    _run_one(store, scheduler)
    assert _queued(store, bot) == []


def test_a_productive_chain_has_no_chat_limit(settings):
    # 1.0.14 smart limits: the chat limit "max" (10 continuations in a row) is retired; a chain whose turns each
    # bring something new runs past it until the work is done, even with an old saved max of 3
    work = ["Parsed the invoice export into rows", "Mapped vendor codes onto ledger accounts",
            "Added currency conversion with daily rates", "Wrote reconciliation against bank statements",
            "Flagged duplicate payments by amount and date", "Built the monthly summary sheet",
            "Exported tax categories for the accountant", "Drafted the variance explanation notes",
            "Archived processed files under the dated folder", "Linked receipts to their journal entries",
            "Generated charts of spending by department", "Checked totals against the general ledger",
            "Wrote a short handbook for next month's run"]
    steps = [f"{line}.\nBOT-OFFICE-STATUS: not_done — next: step {n + 2}" for n, line in enumerate(work)]
    steps.append("Everything for the month is reconciled and filed.\nBOT-OFFICE-STATUS: done")
    store, scheduler, _, bot = _setup(settings, steps)
    baseline.set_auto_continue(store, maximum=3)
    runs = _run_all(store, scheduler)
    assert [job.continue_count for job in runs] == list(range(14))
    assert runs[-1].status == JobStatus.SUCCEEDED
    assert _queued(store, bot) == []
    assert not any("Stopped continuing automatically" in m.text or "Pacing" in m.text
                   for m in store.list_messages(bot.id) if m.role == "system")


def test_switched_off_by_the_owner(settings):
    store, scheduler, _, bot = _setup(settings, [NOT_DONE])
    baseline.set_auto_continue(store, enabled=False)
    _run_one(store, scheduler)
    assert _queued(store, bot) == []


def test_stop_ends_the_chain(settings):
    store, scheduler, _, bot = _setup(settings, [NOT_DONE])
    _run_one(store, scheduler)
    [queued] = _queued(store, bot)
    store.cancel(queued["id"])  # the user pressed Stop on the queued continuation
    assert _run_all(store, scheduler) == [] and _queued(store, bot) == []


def test_a_queued_user_message_wins(settings):
    holder = {}

    def user_writes(job):
        if "job" not in holder:
            holder["job"] = holder["scheduler"].turns.post_message(holder["bot"], "actually, do X instead")[1]

    store, scheduler, _, bot = _setup(settings, [NOT_DONE], during=user_writes)
    holder.update(scheduler=scheduler, bot=bot)
    _run_one(store, scheduler)
    queued = _queued(store, bot)
    assert [q["id"] for q in queued] == [str(holder["job"].id)] and queued[0]["continue_count"] == 0


def test_a_steered_message_starts_a_fresh_count(settings):
    store, scheduler, _, bot = _setup(settings, [NOT_DONE])
    first = _run_one(store, scheduler)
    with closing(store._connect()) as db:
        # as if not decided yet (the scheduler already decided it once; a second call would be refused)
        db.execute("UPDATE jobs SET continue_count=7, continued_from=?, auto_decision=NULL WHERE id=?",
                   (str(first.id), str(first.id)))
        db.execute("UPDATE jobs SET status='cancelled' WHERE bot_id=? AND status='queued'", (str(bot.id),))
        db.execute("INSERT INTO messages (bot_id,role,source,text,created_at,attachments,steer_job_id,steer_status) "
                   "VALUES (?,'user','chat','also add docs','2026-11-17T00:00:00+00:00','[]',?,'delivered')",
                   (str(bot.id), str(first.id)))
    assert scheduler._auto_continue(store.get(first.id)) == "continued"
    [queued] = _queued(store, bot)
    assert queued["continue_count"] == 1 and queued["continued_from"] == str(first.id)


@pytest.mark.parametrize("blocker", ["has_open_question", "pending_approval"])
def test_open_question_or_approval_holds_it(settings, monkeypatch, blocker):
    store, scheduler, _, bot = _setup(settings, [NOT_DONE])
    monkeypatch.setattr(store, blocker, lambda job_id: True)
    _run_one(store, scheduler)
    assert _queued(store, bot) == []


def test_not_for_watcher_turns(settings):
    # 1.0.16: inbox (bot-to-bot) turns are continued now (the inbox tests below); watcher runs are not
    store, scheduler, _, bot = _setup(settings, [NOT_DONE])
    job = store.get(_queued(store, bot)[0]["id"]).model_copy(update={"source": "trigger"})
    assert scheduler._auto_continue(job) == "not eligible"


def test_routine_continuation_stays_unattended(settings):
    store, scheduler, _, bot = _setup(settings, [NOT_DONE], source="routine")
    _run_one(store, scheduler)
    [queued] = _queued(store, bot)
    assert queued["source"] == "routine" and queued["continue_count"] == 1


def test_assignment_turns_use_their_own_loop(settings):
    store, scheduler, _, bot = _setup(settings, [NOT_DONE])
    job = store.get(_queued(store, bot)[0]["id"]).model_copy(update={"assignment_id": bot.id})
    assert scheduler._auto_continue(job) == "not eligible"


def test_rule_seven_asks_to_keep_working():
    from botoffice.workspace import RULES
    seven = next(line for line in RULES.splitlines() if line.startswith("7."))
    assert "Keep working until the task is done" in seven and "not_done means you will carry on" in seven


def test_a_crash_while_deciding_leaves_a_line_not_silence(settings, monkeypatch):
    """decide raising (or the process dying) after the job was claimed for a decision: the caller's
    except posts the line at once; a row left 'deciding' gets it at the next start."""
    from botoffice import continuation
    store, scheduler, _, bot = _setup(settings, [NOT_DONE])

    def boom(*_args):
        raise RuntimeError("boom")

    monkeypatch.setattr(continuation, "decide", boom)
    job = _run_one(store, scheduler)
    with closing(store._connect()) as db:
        assert db.execute("SELECT auto_decision FROM jobs WHERE id=?", (str(job.id),)).fetchone()[0] == "error"
    assert [m.text for m in store.list_messages(bot.id) if m.role == "system"][-1].startswith(
        "Could not continue automatically")
    # a crash between the claim and the decision: the row stays 'deciding' until the next start
    other = store.create("p", "codex", bot_id=bot.id, source="chat")
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET auto_decision='deciding', status='incomplete' WHERE id=?", (str(other.id),))
    before = len([m for m in store.list_messages(bot.id) if m.role == "system"])

    async def start_and_stop():
        await scheduler.start()
        await scheduler.stop()

    asyncio.run(start_and_stop())
    with closing(store._connect()) as db:
        assert db.execute("SELECT auto_decision FROM jobs WHERE id=?", (str(other.id),)).fetchone()[0] == "error"
    lines = [m.text for m in store.list_messages(bot.id) if m.role == "system"]
    assert len(lines) == before + 1 and lines[-1] == "Could not continue automatically. Reply to keep it going."


def test_retired_limits_are_accepted_and_ignored(settings, monkeypatch):
    from fastapi.testclient import TestClient

    from botoffice.api import create_app
    client = TestClient(create_app(settings, {"codex": FakeAdapter()}))
    owner = {"Authorization": "Bearer test-token"}
    # an old client still sending the retired keys (consecutive 1.0.6; max, per_bot_day, hold_hours 1.0.14):
    # accepted, ignored, not returned
    old = client.put("/v1/settings", headers=owner, json={"auto_continue": {
        "max": 8, "consecutive": 5, "per_bot_day": 3, "hold_hours": 1, "per_hour": 500}})
    assert old.status_code == 200
    shown = old.json()["auto_continue"]
    for key in ("max", "consecutive", "per_bot_day", "hold_hours"):
        assert key not in shown
    assert shown["per_hour"] == 500  # the office ceiling (pacing only) is still a setting
    assert "auto_continue_chat_limit" not in old.json() and old.json()["pacing"]["stuck_after"] == 3
    html = (Path(__file__).parents[1] / "src" / "botoffice" / "static" / "bot-office.html").read_text()
    for gone in ("auto-consecutive", "auto-continue-effective", "auto-continue-max", "auto-per-bot-day",
                 "auto-hold-hours", "f-budget-turns", "budget/allow", "Allow +10"):
        assert gone not in html


def test_the_continuing_bubble_counts_without_a_max(settings):
    from botoffice import continuation
    store, scheduler, _, bot = _setup(settings, [NOT_DONE])
    continuation.update(store, {"consecutive": 3, "max": 2})  # retired (1.0.6, 1.0.14), ignored
    _run_one(store, scheduler)
    [queued] = _queued(store, bot)
    assert "Automatic continuation 1:" in queued["prompt"]


# --- 1.0.16: an inbox turn (another bot's message) that ends not_done is continued too. Reply routing is as
# before (the not_done reply goes back to the sender at once); each continuation's reply is copied back as well ---

ASKED = "Asked Ada for the parser.\nBOT-OFFICE-STATUS: waiting_on_user — reply arrives asynchronously"
STEP = "Read the spec and drafted the parser module.\nBOT-OFFICE-STATUS: not_done — next: write the tests"
FINAL = "Parser, tests and edge cases are finished; the number is 7.\nBOT-OFFICE-STATUS: done"
ASK_TEXT = "please build the parser"


class BotsAdapter(FakeAdapter):
    """Scripted replies per bot (the last repeats); a callable gets the job and returns the reply."""

    def __init__(self, scripts):
        super().__init__()
        self.scripts, self.jobs = scripts, []

    async def run(self, job, workspace, log_path, timeout):
        self.jobs.append(job)
        script = self.scripts[str(job.bot_id)]
        text = script.pop(0) if len(script) > 1 else script[0]
        if callable(text):
            text = text(job)
        (workspace / "reply.txt").write_text(text)
        log_path.write_text("ok\n")
        return RunResult("succeeded", exit_code=0)


def _inbox_setup(settings, ada_replies):
    """Lead's chat turn sends Ada a message (a queued inbox turn, as bot-msg does) and waits for the reply."""
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    scripts: dict = {}
    adapter = BotsAdapter(scripts)
    scheduler = Scheduler(store, settings, {"codex": adapter})
    lead = store.create_bot("Lead", "", "codex", None)
    ada = store.create_bot("Ada", "", "codex", None)
    sent: dict = {}

    def ask(job):
        sent["item"] = scheduler.turns.post_agent_message(store.get_bot(job.bot_id), ada, ASK_TEXT, str(job.id),
                                                          mode="queue", context_ok=False)[2]
        return ASKED

    scripts[str(lead.id)] = [ask, "Got the parser, thanks.\nBOT-OFFICE-STATUS: done"]
    scripts[str(ada.id)] = list(ada_replies)
    scheduler.turns.post_message(lead, "ask Ada for the parser")
    return store, scheduler, adapter, lead, ada, sent


def _replies_to(store, bot):
    """The copies of another bot's reply in *bot*'s chat."""
    return [m for m in store.list_messages(bot.id, include_hidden=True)
            if m.role == "assistant" and m.source == "inbox" and (m.sender or "").startswith("from ")]


def _of(runs, bot, **where):
    return [j for j in runs if str(j.bot_id) == str(bot.id) and all(getattr(j, k) == v for k, v in where.items())]


def _wakes(store, bot):
    with closing(store._connect()) as db:
        return [dict(r) for r in db.execute("SELECT * FROM jobs WHERE bot_id=? AND source='wakeup' ORDER BY created_at",
                                            (str(bot.id),))]


def test_an_inbox_turn_that_ends_not_done_continues(settings):
    from botoffice import team
    store, scheduler, _, lead, ada, sent = _inbox_setup(settings, [STEP, FINAL])
    asked = _run_one(store, scheduler)
    assert str(asked.bot_id) == str(lead.id) and asked.outcome == "done"
    first = _run_one(store, scheduler)
    assert str(first.bot_id) == str(ada.id) and first.source == "inbox" and first.status == JobStatus.INCOMPLETE
    [queued] = _queued(store, ada)
    # an automatic turn (auto_kind, so pacing.py paces it) that keeps the inbox source (unattended rules)
    assert queued["source"] == "inbox" and queued["auto_kind"] == "chat"
    assert queued["continue_count"] == 1 and queued["continued_from"] == str(first.id)
    # the message is not delivered again and no new bot message is made
    assert "Automatic continuation 1:" in queued["prompt"] and ASK_TEXT not in queued["prompt"]
    with closing(store._connect()) as db:
        assert db.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 1
    # reply routing as before: the message stays on its turn, the not_done reply is already Lead's answer
    item = store.get_agent_message(sent["item"]["id"])
    assert item["job_id"] == str(first.id) and item["status"] == "not_done"
    assert team.find_reply(store, sent["item"]["id"])["status"] == "answered"
    [interim] = _replies_to(store, lead)
    assert interim.text.startswith("Message not done") and "drafted the parser" in interim.text
    # Ada's own interim reply stays in her chat (an inbox reply is never hidden as a step)
    assert any("drafted the parser" in m.text for m in store.list_messages(ada.id) if m.role == "assistant")


def test_the_sender_gets_the_interim_reply_and_the_continuations_reply(settings):
    store, scheduler, _, lead, ada, sent = _inbox_setup(settings, [STEP, FINAL])
    runs = _run_all(store, scheduler)
    first, cont = _of(runs, ada)
    assert cont.continued_from == first.id and cont.status == JobStatus.SUCCEEDED
    # two rows in Lead's chat, in order, both under the message's turn (so an edit of Lead's ask drops them)
    interim, final = _replies_to(store, lead)
    assert "drafted the parser" in interim.text and "the number is 7" in final.text
    assert "drafted the parser" not in final.text
    assert str(interim.job_id) == str(first.id) and str(final.job_id) == str(first.id)
    # two wakes, one per reply, and no more
    wakes = _wakes(store, lead)
    assert len(wakes) == 2
    assert "drafted the parser" in wakes[0]["prompt"] and "the number is 7" in wakes[1]["prompt"]
    assert scheduler.assignments.wake_for_replies(lead.id) == 0 and _run_all(store, scheduler) == []
    with closing(store._connect()) as db:
        [row] = db.execute("SELECT * FROM agent_message_followups").fetchall()
        assert row["job_id"] == str(cont.id) and row["message_id"] == sent["item"]["id"]
        assert row["woke_at"] and row["wake_decision"] == "woke"
    # a second finish of the same continuation copies nothing more (one copy per continuation)
    assert not store.claim_reply_follow_up(cont.id, sent["item"]["id"])
    assert len(_replies_to(store, lead)) == 2


def test_a_cancelled_continuation_leaves_the_sender_with_the_interim_reply(settings):
    store, scheduler, _, lead, ada, _sent = _inbox_setup(settings, [STEP, FINAL])
    _run_one(store, scheduler)  # Lead asks
    _run_one(store, scheduler)  # Ada's inbox turn: not_done, its reply goes back at once
    [queued] = _queued(store, ada)
    store.cancel(queued["id"])
    runs = _run_all(store, scheduler)
    assert _of(runs, ada) == []
    [reply] = _replies_to(store, lead)  # already delivered; nothing else arrives
    assert reply.text.startswith("Message not done") and "drafted the parser" in reply.text
    assert len(_wakes(store, lead)) == 1
    with closing(store._connect()) as db:
        assert db.execute("SELECT count(*) FROM agent_message_followups").fetchone()[0] == 0


def test_a_continuation_that_fails_copies_nothing(settings):
    store, scheduler, adapter, lead, ada, _sent = _inbox_setup(settings, [STEP, FINAL])
    _run_one(store, scheduler)
    first = _run_one(store, scheduler)
    [queued] = _queued(store, ada)
    job = store.get(queued["id"])
    scheduler._copy_continued_reply(job, Path("."), JobStatus.FAILED, "", "boom", "crash")
    scheduler._copy_continued_reply(job, Path("."), JobStatus.CANCELLED, "", "cancelled", None)
    assert len(_replies_to(store, lead)) == 1 and str(_replies_to(store, lead)[0].job_id) == str(first.id)


def test_no_copy_when_the_root_message_is_gone(settings):
    store, scheduler, _, lead, ada, _sent = _inbox_setup(settings, [STEP, FINAL])
    _run_one(store, scheduler)
    _run_one(store, scheduler)
    with closing(store._connect()) as db:
        db.execute("DELETE FROM agent_messages")
        db.commit()
    runs = _run_all(store, scheduler)
    [cont] = _of(runs, ada)
    assert cont.status == JobStatus.SUCCEEDED
    assert len(_replies_to(store, lead)) == 1  # only the interim reply, from before


def test_an_inbox_chain_that_stops_answers_the_sender_once_as_before(settings, monkeypatch):
    store, scheduler, _, lead, ada, sent = _inbox_setup(settings, [STEP])
    monkeypatch.setattr(store, "has_open_question", lambda job_id: str(store.get(job_id).bot_id) == str(ada.id))
    runs = _run_all(store, scheduler)
    [only] = _of(runs, ada)
    assert only.status == JobStatus.INCOMPLETE and _queued(store, ada) == []
    [reply] = _replies_to(store, lead)
    assert reply.text.startswith("Message not done") and "drafted the parser" in reply.text
    assert len(_wakes(store, lead)) == 1


def test_an_inbox_turn_is_paced_after_no_progress_turns_then_delivered(settings):
    from datetime import timedelta

    from test_pacing import age, finished

    from botoffice import continuation, pacing
    store, scheduler, _, lead, ada, _sent = _inbox_setup(settings, [STEP, FINAL])
    for n in range(4):  # Ada's last automatic turns made no progress (the same reply, no tool use)
        finished(store, ada, ago=timedelta(minutes=5 - n))
    _run_one(store, scheduler)  # Lead asks
    # a bot-origin inbox turn is automatic, so Ada's streak holds it: paced, queued, not dropped
    assert _run_one(store, scheduler) is None
    [queued] = _queued(store, ada)
    with closing(store._connect()) as db:
        held = dict(db.execute("SELECT * FROM jobs WHERE id=?", (queued["id"],)).fetchone())
    assert held["status"] == "queued" and held["failure_kind"] == continuation.HELD and pacing.is_paced(held["error"])
    assert _replies_to(store, lead) == []
    age(store, ada, timedelta(minutes=30))  # past the wait: it runs and is delivered
    runs = _run_all(store, scheduler)
    assert queued["id"] in {str(j.id) for j in runs}
    interim, final = _replies_to(store, lead)
    assert interim.text.startswith("Message not done") and "the number is 7" in final.text
    assert len(_wakes(store, lead)) == 2


def test_the_owner_writing_releases_a_paced_inbox_turn(settings):
    from datetime import timedelta

    from test_pacing import finished

    store, scheduler, _, lead, ada, _sent = _inbox_setup(settings, [STEP, FINAL])
    for n in range(4):
        finished(store, ada, ago=timedelta(minutes=5 - n))
    _run_one(store, scheduler)
    assert _run_one(store, scheduler) is None
    [queued] = _queued(store, ada)
    store.add_message(ada.id, "user", "carry on", source="chat")  # the owner steps in: the streak ends
    runs = _run_all(store, scheduler)
    assert queued["id"] in {str(j.id) for j in runs}
    interim, final = _replies_to(store, lead)
    assert interim.text.startswith("Message not done") and "the number is 7" in final.text
    assert len(_wakes(store, lead)) == 2


def test_the_exchange_usage_guard_counts_the_inbox_continuations(settings):
    import json

    from botoffice import msg_guard
    from botoffice.store import now
    store, scheduler, _, lead, ada, _sent = _inbox_setup(settings, [STEP, FINAL])
    runs = _run_all(store, scheduler)
    root, cont = _of(runs, ada)
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET usage_json=? WHERE id=?", (json.dumps({"input_tokens": 600}), str(root.id)))
        db.execute("UPDATE jobs SET usage_json=? WHERE id=?", (json.dumps({"input_tokens": 500}), str(cont.id)))
        db.commit()
        verdict = msg_guard.check(db, str(lead.id), str(ada.id), "one more question about the release notes", now(),
                                  msg_guard.Limits(tokens_soft=100, tokens_hard=1000))
    assert verdict.held and "1,100 tokens" in verdict.held


# --- review fixes (P2-1, P2-2, P3-4) ---

def test_inbox_turns_not_from_a_bot_are_not_continued(settings):
    # a bridge / API / inbox-file turn has no agent message: no bot to copy the reply to, so no continuation
    store, scheduler, _, bot = _setup(settings, [NOT_DONE], source="inbox")
    [run] = _run_all(store, scheduler)
    assert run.status == JobStatus.INCOMPLETE and _queued(store, bot) == []
    with closing(store._connect()) as db:  # refused before the decision was claimed
        assert db.execute("SELECT auto_decision FROM jobs WHERE id=?", (str(run.id),)).fetchone()[0] is None
    assert scheduler._auto_continue(run) == "not eligible"


def test_inbox_continuations_do_not_count_toward_the_hourly_caps(settings):
    from botoffice.store import _inbox_limit
    store, scheduler, _, lead, ada, _sent = _inbox_setup(settings, [STEP, FINAL])
    _run_one(store, scheduler)  # Lead asks
    _run_one(store, scheduler)  # Ada's inbox turn: not_done, a continuation is queued
    [queued] = _queued(store, ada)
    assert queued["source"] == "inbox" and queued["continued_from"]
    with closing(store._connect()) as db:
        # only Ada's own inbox turn counts (1 of 2): the continuation is not counted
        _inbox_limit(db, (5, 2), sender="someone")
        # the continuation's line is sender 'Bot-Office': a bridge sender of that name is not throttled by it
        _inbox_limit(db, (1, 5), sender="Bot-Office")


def test_an_owner_steer_mid_chain_still_copies_later_replies(settings):
    def steered(job):
        # the owner steers this (first) continuation; it ends not_done again, so the chain restarts at it
        with closing(store._connect()) as db:
            db.execute("INSERT INTO messages (bot_id,role,source,text,created_at,attachments,steer_job_id,"
                       "steer_status) VALUES (?,'user','chat','also handle unicode','2026-11-17T00:00:00+00:00',"
                       "'[]',?,'delivered')", (str(job.bot_id), str(job.id)))
            db.commit()
        return "Unicode handling started.\nBOT-OFFICE-STATUS: not_done — next: finish unicode"

    store, scheduler, _, lead, ada, sent = _inbox_setup(settings, [STEP, steered, FINAL])
    runs = _run_all(store, scheduler)
    first, cont1, cont2 = _of(runs, ada)
    assert cont1.continued_from == first.id and cont2.continued_from == cont1.id  # restarted at the steer
    interim, middle, final = _replies_to(store, lead)
    assert "drafted the parser" in interim.text and "Unicode handling" in middle.text
    assert "the number is 7" in final.text
    # all under the message's turn, not the steered continuation's
    assert {str(m.job_id) for m in (interim, middle, final)} == {str(first.id)}
    with closing(store._connect()) as db:
        rows = db.execute("SELECT job_id, message_id FROM agent_message_followups ORDER BY created_at").fetchall()
    assert [(r["job_id"], r["message_id"]) for r in rows] == [(str(cont1.id), sent["item"]["id"]),
                                                              (str(cont2.id), sent["item"]["id"])]

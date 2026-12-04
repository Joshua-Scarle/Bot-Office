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
    # 1.0.13 smart limits: the chat limit "max" (10 continuations in a row) is retired; a chain whose turns each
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


@pytest.mark.parametrize("source", ["inbox", "trigger"])
def test_not_for_bot_to_bot_or_watcher_turns(settings, source):
    store, scheduler, _, bot = _setup(settings, [NOT_DONE])
    job = store.get(_queued(store, bot)[0]["id"]).model_copy(update={"source": source})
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
    # an old client still sending the retired keys (consecutive 1.0.6; max, per_bot_day, hold_hours 1.0.13):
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
    continuation.update(store, {"consecutive": 3, "max": 2})  # retired (1.0.6, 1.0.13), ignored
    _run_one(store, scheduler)
    [queued] = _queued(store, bot)
    assert "Automatic continuation 1:" in queued["prompt"]

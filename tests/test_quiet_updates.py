"""Quiet updates (owner request, Dec 3): turns the owner did not start post routine progress quietly or
not at all; asks, blocks, failures and owner-started turns post as before (botoffice/quiet.py)."""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

from botoffice import continuation, quiet
from botoffice.domain import JobStatus, Slot
from botoffice.providers.base import RunResult
from botoffice.scheduler import Scheduler
from botoffice.store import JobStore


class Replying:
    name = "codex"
    enabled = True

    def __init__(self):
        self.reply = ""

    async def login_status(self):
        return "ok"

    async def run(self, job, workspace, log_path, timeout):
        log_path.write_text("log")
        return RunResult("succeeded", exit_code=0, final_text=self.reply)


class Office:
    def __init__(self, settings, monkeypatch):
        # one turn at a time: no automatic continuation queued behind a not_done
        monkeypatch.setattr(continuation, "get", lambda store: {**continuation.defaults(), "enabled": False})
        settings.ensure_dirs()
        self.settings = settings
        self.store = JobStore(settings.data_dir / "agentdesk.sqlite3")
        self.engine = Replying()
        self.scheduler = Scheduler(self.store, settings, {"codex": self.engine})
        self.bot = self.store.create_bot("MS Lead", "", "codex", None)

    def turn(self, reply, source="chat", sender=None, text="go"):
        self.engine.reply = reply
        _, job = self.scheduler.turns.post_message(self.bot, text, source=source, sender=sender)
        asyncio.run(self.scheduler._execute(Slot.DESKTOP_1, self.store.claim(Slot.DESKTOP_1, {"codex"})))
        return self.store.get(job.id)

    def shown(self, job=None):
        return [(m.role, m.text) for m in self.store.list_messages(self.bot.id)
                if m.role != "user" and (job is None or m.job_id == job.id)]

    def stored(self, job):
        return [(m.role, m.text, m.hidden) for m in self.store.list_messages(self.bot.id, include_hidden=True)
                if m.role != "user" and m.job_id == job.id]

    def unread(self):
        return self.store.bot_unread(self.bot.id).unread_count


def test_owner_started_turns_still_post_and_count(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    job = office.turn("BOT-OFFICE-STATUS: done — D69 logged")
    assert office.shown(job) == [("assistant", "Done — D69 logged")] and office.unread() == 1
    job = office.turn("D69 logged.\nBOT-OFFICE-STATUS: done — D69 logged")
    assert office.shown(job) == [("assistant", "D69 logged.")] and office.unread() == 2


def test_status_only_reply_of_a_non_owner_turn_posts_nothing(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    for source, sender in (("routine", None), ("wakeup", "Bot-Office"), ("inbox", "from CoS"),
                           ("trigger", None), ("chat", "Bot-Office")):
        job = office.turn("BOT-OFFICE-STATUS: done — W1 and W2 moving", source=source, sender=sender)
        assert job.status == JobStatus.SUCCEEDED and job.outcome == "done"
        assert office.shown(job) == [], source
        # kept: the job's chat row (hidden, like other machinery) and the Activity record
        assert office.stored(job) == [("assistant", "Done — W1 and W2 moving", True)], source
        assert job.evidence == "W1 and W2 moving"
    assert office.unread() == 0
    hits, _ = office.store.search_messages("moving", bot_id=office.bot.id)
    assert hits and all(hit["hidden"] for hit in hits)


def test_status_only_not_done_of_a_non_owner_turn_is_quiet(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    job = office.turn("BOT-OFFICE-STATUS: not_done — W1 and W2 moving", source="routine")
    assert job.status == JobStatus.INCOMPLETE
    # no "(not_done: ...)" line; the stop is still shown, but not as unread
    assert office.shown(job)[0] == ("system", "Not done: W1 and W2 moving")
    assert ("assistant", "(not_done: W1 and W2 moving)", True) in office.stored(job)
    assert office.unread() == 1  # only the "Stopped continuing automatically" line (auto-continue is off here)


def test_short_routine_progress_is_shown_but_not_unread(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    job = office.turn("D69 logged; W1 and W2 moving.\nBOT-OFFICE-STATUS: done — logged D69", source="wakeup",
                      sender="Bot-Office")
    assert office.shown(job) == [("assistant", "D69 logged; W1 and W2 moving.")]
    assert job.reply_text == "D69 logged; W1 and W2 moving." and office.unread() == 0


def test_replies_that_matter_still_count_as_unread(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    loud = [
        "The nightly build failed on step 3.\nBOT-OFFICE-STATUS: done — reported",
        "Should I merge W2 now?\nBOT-OFFICE-STATUS: done — asked",
        "Please confirm the new price list.\nBOT-OFFICE-STATUS: done — drafted",
        "Weekly report:\n" + "\n".join(f"- item {n}: shipped and checked" for n in range(12))
        + "\nBOT-OFFICE-STATUS: done — report written",
        "Ran it, no status line at all.",
    ]
    for count, reply in enumerate(loud, start=1):
        job = office.turn(reply, source="routine")
        assert office.shown(job) and office.unread() == count, reply


def test_waiting_on_user_and_blocked_still_notify(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    job = office.turn("BOT-OFFICE-STATUS: waiting_on_user — pick W1 or W2", source="routine")
    assert office.shown(job) == [("assistant", "(waiting_on_user: pick W1 or W2)"),
                                 ("system", "Not done (waiting on you): pick W1 or W2")]
    assert office.unread() == 2
    job = office.turn("Deploy is stuck.\nBOT-OFFICE-STATUS: blocked — no Railway token", source="wakeup",
                      sender="Bot-Office")
    assert office.shown(job) == [("assistant", "Deploy is stuck."), ("system", "Not done (blocked): no Railway token")]
    assert office.unread() == 4


def test_ask_card_is_never_hidden(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    card = '```ask\n{"prompt": "Ship W2?", "options": [{"label": "Yes"}, {"label": "No"}]}\n```\nBOT-OFFICE-STATUS: done — asked'
    job = office.turn(card, source="routine")
    assert office.shown(job) == [("assistant", "Asked a question.")] and office.unread() >= 1


def test_repeated_waiting_on_user_folds_into_the_open_ask(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    first = office.turn("BOT-OFFICE-STATUS: waiting_on_user — approve  the D69 budget", source="routine")
    assert len(office.shown(first)) == 2 and office.unread() == 2
    again = office.turn("Still need this.\nBOT-OFFICE-STATUS: waiting_on_user — approve the D69 \t budget",
                        source="wakeup", sender="Bot-Office")
    assert office.shown(again) == [] and office.unread() == 2
    assert [hidden for _, _, hidden in office.stored(again)] == [True, True]
    assert again.outcome.startswith("waiting_on_user") and again.reply_text == "Still need this."
    # a different ask is shown
    other = office.turn("BOT-OFFICE-STATUS: waiting_on_user — approve the D70 budget", source="routine")
    assert len(office.shown(other)) == 2 and office.unread() == 4
    # once the owner has written since, the same ask is shown again
    office.turn("Noted.\nBOT-OFFICE-STATUS: done — noted", text="I'll look later")
    repeat = office.turn("BOT-OFFICE-STATUS: waiting_on_user — approve the D70 budget", source="routine")
    assert len(office.shown(repeat)) == 2


def test_off_switch_restores_the_old_behaviour(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    (settings.data_dir / quiet.OFF_FILE).write_text("")
    job = office.turn("BOT-OFFICE-STATUS: done — W1 and W2 moving", source="routine")
    assert office.shown(job) == [("assistant", "Done — W1 and W2 moving")] and office.unread() == 1


def test_owner_started_rule():
    class Store:
        def __init__(self, steers=0, sender=None):
            self.steers, self.sender = steers, sender

        def delivered_steers(self, job_id):
            return self.steers

        def job_message(self, bot_id, job_id):
            return SimpleNamespace(sender=self.sender)

    def job(source, auto_kind=None):
        return SimpleNamespace(id=uuid4(), bot_id=uuid4(), source=source, auto_kind=auto_kind)

    assert quiet.owner_started(Store(), job("chat"))
    assert quiet.owner_started(Store(), job("api"))
    assert quiet.owner_started(Store(), job("assignment"))  # the owner's Start / Reply
    assert quiet.owner_started(Store(), job("chat", "chat"))  # continuing the owner's own request
    assert quiet.owner_started(Store(steers=1), job("routine"))  # the owner steered into it
    assert not quiet.owner_started(Store(), job("routine", "chat"))  # a routine's continuation
    assert not quiet.owner_started(Store(), job("assignment", "loop"))
    assert not quiet.owner_started(Store(), job("wakeup", "wakeup"))
    assert not quiet.owner_started(Store(sender="Bot-Office"), job("chat"))
    for source in ("routine", "wakeup", "inbox", "trigger"):
        assert not quiet.owner_started(Store(), job(source))


def test_routine_progress_rule():
    assert quiet.routine_progress("D69 logged.", "logged D69")
    assert quiet.routine_progress("W1 and W2 moving.")
    assert not quiet.routine_progress("")
    assert not quiet.routine_progress("Is W2 next?")
    assert not quiet.routine_progress("Tests failed twice.")
    assert not quiet.routine_progress("Done.", "could not reach the API")
    assert not quiet.routine_progress("I need you to approve this.")
    assert not quiet.routine_progress("x" * (quiet.QUIET_MAX_CHARS + 1))


def test_task_loop_turns(settings):
    from test_loop import run_all
    from test_loop import setup as loop_setup
    # a task's closing report stays a normal (unread) message
    store, scheduler, _, bot, _item = loop_setup(settings, "step one\nBOT-OFFICE-STATUS: continue — next",
                                                "Report filed.\nBOT-OFFICE-STATUS: done — filed")
    run_all(store, scheduler)
    assert [m.text for m in store.list_messages(bot.id) if m.role == "assistant"] == ["Report filed."]
    assert store.bot_unread(bot.id).unread_count >= 1


def test_task_loop_status_only_done_is_hidden(settings):
    from test_loop import run_all
    from test_loop import setup as loop_setup
    store, scheduler, _, bot, _item = loop_setup(settings, "step one\nBOT-OFFICE-STATUS: continue — next",
                                                "BOT-OFFICE-STATUS: done — D69 logged")
    run_all(store, scheduler)
    assert not [m for m in store.list_messages(bot.id) if m.role == "assistant"]
    assert "Done — D69 logged" in [m.text for m in store.list_messages(bot.id, include_hidden=True) if m.hidden]

"""Quiet updates (owner requests, Dec 3-4): on turns the owner did not start, "done — nothing new" posts
nothing to the chat (stored hidden, the job keeps the reply); a status-only "done" and a repeat of the open
ask are shown but not counted as unread; everything else posts as before (botoffice/quiet.py)."""
import asyncio
from contextlib import closing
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

    def quiet(self, job):
        with closing(self.store._connect()) as db:
            return [(row["role"], bool(row["quiet"])) for row in db.execute(
                "SELECT role, quiet FROM messages WHERE job_id=? AND role!='user' ORDER BY id", (str(job.id),))]

    def unread(self):
        return self.store.bot_unread(self.bot.id).unread_count


def test_owner_started_turns_still_post_and_count(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    job = office.turn("BOT-OFFICE-STATUS: done — D69 logged")
    assert office.shown(job) == [("assistant", "Done — D69 logged")] and office.unread() == 1
    job = office.turn("D69 logged.\nBOT-OFFICE-STATUS: done — D69 logged")
    assert office.shown(job) == [("assistant", "D69 logged.")] and office.unread() == 2


def test_status_only_done_of_a_non_owner_turn_is_shown_but_not_unread(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    for source, sender in (("routine", None), ("wakeup", "Bot-Office"), ("inbox", "from CoS"),
                           ("trigger", None), ("chat", "Bot-Office")):
        job = office.turn("BOT-OFFICE-STATUS: done — idea 5 retest: no detectable change", source=source,
                          sender=sender)
        assert job.status == JobStatus.SUCCEEDED and job.outcome == "done"
        # shown in the chat (never hidden), only left out of the unread count
        assert office.shown(job) == [("assistant", "Done — idea 5 retest: no detectable change")], source
        assert office.stored(job) == [("assistant", "Done — idea 5 retest: no detectable change", False)], source
        assert office.quiet(job) == [("assistant", True)], source
    assert office.unread() == 0
    hits, _ = office.store.search_messages("detectable", bot_id=office.bot.id)
    assert hits and not any(hit["hidden"] for hit in hits)


def test_status_only_not_done_and_continue_still_count(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    job = office.turn("BOT-OFFICE-STATUS: not_done — W1 and W2 moving", source="routine")
    assert job.status == JobStatus.INCOMPLETE
    assert ("assistant", "(not_done: W1 and W2 moving)") in office.shown(job)
    assert ("system", "Not done: W1 and W2 moving") in office.shown(job)
    assert not [hidden for _, _, hidden in office.stored(job) if hidden]
    assert not [q for _, q in office.quiet(job) if q]
    before = office.unread()
    assert before >= 2
    job = office.turn("BOT-OFFICE-STATUS: continue — next step", source="wakeup", sender="Bot-Office")
    assert office.shown(job) and not [q for _, q in office.quiet(job) if q]
    assert office.unread() > before


def test_a_reply_with_a_body_still_counts(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    loud = [
        "D69 logged.\nBOT-OFFICE-STATUS: done — logged D69",
        "idea 5 retest: no detectable change; CANDIDATE on UTS\nBOT-OFFICE-STATUS: done — retested",
        "The nightly build failed on step 3.\nBOT-OFFICE-STATUS: done — reported",
        "Should I merge W2 now?\nBOT-OFFICE-STATUS: done — asked",
        "Ran it, no status line at all.",
    ]
    for count, reply in enumerate(loud, start=1):
        job = office.turn(reply, source="routine")
        assert office.shown(job) and office.unread() == count, reply
        assert office.quiet(job) == [("assistant", False)], reply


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


def test_repeated_waiting_on_user_is_shown_but_not_unread(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    first = office.turn("BOT-OFFICE-STATUS: waiting_on_user — approve  the D69 budget", source="routine")
    assert len(office.shown(first)) == 2 and office.unread() == 2
    again = office.turn("Still need this.\nBOT-OFFICE-STATUS: waiting_on_user — approve the D69 \t budget",
                        source="wakeup", sender="Bot-Office")
    # folded: still shown in the chat, not hidden, only left out of the unread count
    assert office.shown(again) == [("assistant", "Still need this."),
                                   ("system", "Not done (waiting on you): approve the D69 \t budget")]
    assert [hidden for _, _, hidden in office.stored(again)] == [False, False]
    assert office.quiet(again) == [("assistant", True), ("system", True)] and office.unread() == 2
    assert again.outcome.startswith("waiting_on_user") and again.reply_text == "Still need this."
    # a different ask counts
    other = office.turn("BOT-OFFICE-STATUS: waiting_on_user — approve the D70 budget", source="routine")
    assert len(office.shown(other)) == 2 and office.unread() == 4
    # once the owner has written since (chat), the same ask counts again
    office.turn("Noted.\nBOT-OFFICE-STATUS: done — noted", text="I'll look later")
    repeat = office.turn("BOT-OFFICE-STATUS: waiting_on_user — approve the D70 budget", source="routine")
    assert office.quiet(repeat) == [("assistant", False), ("system", False)]


def test_owner_task_reply_resets_the_fold(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.turn("BOT-OFFICE-STATUS: waiting_on_user — approve the D69 budget", source="routine")
    # the owner's Reply on a task: source "assignment", no sender
    office.turn("Noted.\nBOT-OFFICE-STATUS: done — noted", source="assignment", text="Approved, go ahead")
    repeat = office.turn("BOT-OFFICE-STATUS: waiting_on_user — approve the D69 budget", source="routine")
    assert office.quiet(repeat) == [("assistant", False), ("system", False)]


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


def test_task_loop_turns(settings):
    from test_loop import run_all
    from test_loop import setup as loop_setup
    # a task's closing report stays a normal (unread) message
    store, scheduler, _, bot, _item = loop_setup(settings, "step one\nBOT-OFFICE-STATUS: continue — next",
                                                "Report filed.\nBOT-OFFICE-STATUS: done — filed")
    run_all(store, scheduler)
    assert [m.text for m in store.list_messages(bot.id) if m.role == "assistant"] == ["Report filed."]
    assert store.bot_unread(bot.id).unread_count >= 1


def test_task_loop_status_only_done_is_shown_but_not_unread(settings):
    from test_loop import run_all
    from test_loop import setup as loop_setup
    store, scheduler, _, bot, _item = loop_setup(settings, "step one\nBOT-OFFICE-STATUS: continue — next",
                                                "BOT-OFFICE-STATUS: done — D69 logged")
    run_all(store, scheduler)
    assert "Done — D69 logged" in [m.text for m in store.list_messages(bot.id) if m.role == "assistant"]
    assert not [m for m in store.list_messages(bot.id, include_hidden=True) if m.hidden and m.role == "assistant"
                and m.text.startswith("Done")]


NOISE = ("Nothing's changed. 1.0.14 is still healthy with nothing running, and the card is still waiting on you.\n"
         "BOT-OFFICE-STATUS: done — nothing new")


def test_nothing_new_of_a_non_owner_turn_posts_nothing(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    for source, sender in (("routine", None), ("wakeup", "Bot-Office"), ("inbox", "from CoS"), ("trigger", None)):
        for reply in (NOISE, "BOT-OFFICE-STATUS: done — nothing new",
                      "All quiet.\nBOT-OFFICE-STATUS: done -  Nothing New."):
            job = office.turn(reply, source=source, sender=sender)
            assert job.status == JobStatus.SUCCEEDED and job.outcome.startswith("done"), (source, reply)
            assert office.shown(job) == [], (source, reply)
            # stored hidden: the job record and the hidden row keep the reply
            assert [hidden for _, _, hidden in office.stored(job)] == [True], (source, reply)
    assert office.store.get(job.id).reply_text == "All quiet."
    assert office.unread() == 0


def test_nothing_new_still_posts_when_the_owner_started_it(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    job = office.turn(NOISE)
    assert office.shown(job) == [("assistant", NOISE.split("\n")[0])] and office.unread() == 1


def test_nothing_new_with_a_card_still_posts(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    card = ('```ask\n{"prompt": "Ship W2?", "options": [{"label": "Yes"}, {"label": "No"}]}\n```\n'
            "BOT-OFFICE-STATUS: done — nothing new")
    job = office.turn(card, source="routine")
    assert office.shown(job) == [("assistant", "Asked a question.")] and office.unread() >= 1


def test_done_with_a_real_reason_still_posts(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    job = office.turn("Fixed the nightly build.\nBOT-OFFICE-STATUS: done — fixed X", source="routine")
    assert office.shown(job) == [("assistant", "Fixed the nightly build.")] and office.unread() == 1
    job = office.turn("BOT-OFFICE-STATUS: done — nothing newsworthy but fixed X", source="routine")
    assert office.shown(job) == [("assistant", "Done — nothing newsworthy but fixed X")]


def test_off_switch_posts_nothing_new_too(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    (settings.data_dir / quiet.OFF_FILE).write_text("")
    job = office.turn(NOISE, source="routine")
    assert office.shown(job) == [("assistant", NOISE.split("\n")[0])] and office.unread() == 1


def test_nothing_new_rule():
    for reason in ("nothing new", "Nothing  New.", "— nothing new.", "- nothing new"):
        assert quiet.nothing_new(reason), reason
    for reason in ("", "nothing", "nothing newsworthy", "fixed X; nothing new otherwise", "nothing new; build red"):
        assert not quiet.nothing_new(reason), reason


def test_silent_only_on_unattended_non_assignment_turns():
    from types import SimpleNamespace
    from uuid import uuid4
    from botoffice import quiet

    class Store:
        def delivered_steers(self, _): return []
        def pending_approval(self, _): return None
        def has_open_question(self, _): return False

    def decide(source, auto_kind):
        job = SimpleNamespace(id=uuid4(), bot_id=uuid4(), source=source, auto_kind=auto_kind)
        return quiet.decide(Store(), job, data_dir=None, state="done", reason="nothing new", from_reply=True,
                            has_card=False, has_files=False)

    assert decide("wakeup", "wakeup") == "silent"
    assert decide("routine", "chat") == "silent"
    for kind in ("loop", "evidence", "verify"):
        assert decide("assignment", kind) != "silent"
        assert decide("wakeup", kind) != "silent"

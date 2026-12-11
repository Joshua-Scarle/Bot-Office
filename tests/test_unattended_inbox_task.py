"""1.2.2: inbox task handoffs do not get the quiet unattended rule; a failed gate cannot end as nothing new."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from botoffice import gate_status, quiet, unattended, workspace
from botoffice.domain import Job, JobStatus, Slot
from botoffice.providers.base import RunResult
from botoffice.scheduler import Scheduler
from botoffice.store import JobStore

HANDOFF = (
    "[Grok handoff from Bot-Office Lead; kind=task; outbound/deploy/send/push/destructive actions "
    "still need Joshua's approval card]\nShip Stage 0 as 1.1.4."
)
FYI = "[Grok handoff from Bot-Office Lead; kind=fyi; outbound/deploy/send/push/destructive actions still need Joshua's approval card]\nThe server is up."
NOTHING = "BOT-OFFICE-STATUS: done — nothing new"


def _job(source, prompt="go", origin=None):
    return Job(id=uuid4(), prompt=prompt, status=JobStatus.RUNNING, created_at=__import__("datetime").datetime.now(),
               bot_id=uuid4(), source=source, origin_job_id=origin)


def test_kind_task_or_task_heading_is_a_task_prompt_but_fyi_is_not():
    assert unattended.is_task_or_handoff_prompt(HANDOFF)
    assert unattended.is_task_or_handoff_prompt("kind: task\nDo the ship.")
    assert unattended.is_task_or_handoff_prompt("TASK: ship Stage 0 as 1.1.4")
    assert unattended.is_task_or_handoff_prompt("# TASK\nship it")
    assert unattended.is_task_or_handoff_prompt("HANDOFF: continue the release")
    assert not unattended.is_task_or_handoff_prompt(FYI)
    assert not unattended.is_task_or_handoff_prompt("Please check the mailbox.")
    assert not unattended.is_task_or_handoff_prompt("")


def test_unattended_rule_skips_inbox_tasks_but_keeps_routines_and_inbox_fyi():
    assert unattended.unattended_rule_applies(_job("routine"))
    assert unattended.unattended_rule_applies(_job("wakeup"))
    assert unattended.unattended_rule_applies(_job("trigger"))
    assert unattended.unattended_rule_applies(_job("inbox", FYI))
    assert unattended.unattended_rule_applies(_job("inbox", "Please check the mailbox."))
    assert not unattended.unattended_rule_applies(_job("inbox", HANDOFF))
    assert not unattended.unattended_rule_applies(_job("inbox", "TASK: ship Stage 0"))
    assert not unattended.unattended_rule_applies(_job("chat", HANDOFF))


def test_reply_rule_omits_unattended_text_for_inbox_tasks():
    quiet_bit = "Nobody is watching this turn"
    assert quiet_bit in workspace._reply_rule(_job("routine"))
    assert quiet_bit in workspace._reply_rule(_job("inbox", FYI))
    rule = workspace._reply_rule(_job("inbox", HANDOFF))
    assert quiet_bit not in rule
    assert "done — nothing new when a release or gate you started failed" in rule
    assert quiet_bit not in workspace._reply_rule(_job("chat"))


def test_quiet_decide_still_silences_true_routine_and_inbox_fyi_checks():
    class Store:
        def delivered_steers(self, _): return []
        def pending_approval(self, _): return None
        def has_open_question(self, _): return False

    def decide(source, prompt, auto_kind=None, workspace_dir=None):
        job = SimpleNamespace(id=uuid4(), bot_id=uuid4(), source=source, auto_kind=auto_kind, prompt=prompt)
        return quiet.decide(Store(), job, data_dir=None, state="done", reason="nothing new", from_reply=True,
                            has_card=False, has_files=False, workspace_dir=workspace_dir)

    assert decide("wakeup", "check the mailbox", "wakeup") == "silent"
    assert decide("routine", "Check the mailbox") == "silent"
    assert decide("inbox", FYI) == "silent"
    assert decide("inbox", HANDOFF) == "show"
    assert decide("inbox", "TASK: ship Stage 0") == "show"


def test_quiet_decide_shows_nothing_new_when_a_gate_failed(tmp_path):
    class Store:
        def delivered_steers(self, _): return []
        def pending_approval(self, _): return None
        def has_open_question(self, _): return False

    (tmp_path / "AWS-STATUS.log").write_text("AWS_DONE rc=1\n")
    job = SimpleNamespace(id=uuid4(), bot_id=uuid4(), source="routine", auto_kind=None, prompt="check")
    assert quiet.decide(Store(), job, data_dir=None, state="done", reason="nothing new", from_reply=True,
                        has_card=False, has_files=False, workspace_dir=tmp_path) == "show"
    # a clean workspace still silences a true no-change routine
    clean = tmp_path / "clean"
    clean.mkdir()
    assert quiet.decide(Store(), job, data_dir=None, state="done", reason="nothing new", from_reply=True,
                        has_card=False, has_files=False, workspace_dir=clean) == "silent"


class _Engine:
    name = "codex"
    enabled = True

    def __init__(self, status="AWS_DONE rc=1\n", files=None):
        self.reply = NOTHING
        self.status = status
        self.files = files or {}

    async def login_status(self):
        return "ok"

    async def run(self, job, workspace, log_path, timeout):
        if self.status is not None:
            Path(workspace, "AWS-STATUS.log").write_text(self.status)
        for name, text in self.files.items():
            Path(workspace, name).write_text(text)
        log_path.write_text("log")
        return RunResult("succeeded", exit_code=0, final_text=self.reply)


def test_finish_rejects_nothing_new_when_a_started_gate_failed(settings, monkeypatch):
    from botoffice import continuation
    monkeypatch.setattr(continuation, "get", lambda store: {**continuation.defaults(), "enabled": False})
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    engine = _Engine("AWS_DONE rc=1\n")
    scheduler = Scheduler(store, settings, {"codex": engine})
    bot = store.create_bot("Ada", "", "codex", None)
    _, job = scheduler.turns.post_message(bot, HANDOFF, source="inbox", sender="from Lead")
    asyncio.run(scheduler._execute(Slot.DESKTOP_1, store.claim(Slot.DESKTOP_1, {"codex"})))
    finished = store.get(job.id)
    assert finished.status == JobStatus.INCOMPLETE
    assert finished.outcome.startswith("not_done")
    assert "failed or is still in progress" in (finished.outcome or "")
    shown = [m for m in store.list_messages(bot.id) if m.role != "user" and not m.hidden]
    assert shown, "a failed gate must not be silenced in the chat"


def test_finish_still_silences_a_clean_routine_nothing_new(settings, monkeypatch):
    from botoffice import continuation
    monkeypatch.setattr(continuation, "get", lambda store: {**continuation.defaults(), "enabled": False})
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    engine = _Engine(None)
    scheduler = Scheduler(store, settings, {"codex": engine})
    bot = store.create_bot("Ada", "", "codex", None)
    _, job = scheduler.turns.post_message(bot, "Check the mailbox", source="routine")
    asyncio.run(scheduler._execute(Slot.DESKTOP_1, store.claim(Slot.DESKTOP_1, {"codex"})))
    finished = store.get(job.id)
    assert finished.status == JobStatus.SUCCEEDED and finished.outcome == "done"
    hidden = [m for m in store.list_messages(bot.id, include_hidden=True)
              if m.role == "assistant" and m.job_id == finished.id]
    assert hidden and hidden[0].hidden


def test_finish_rejects_nothing_new_when_live_sha_is_behind_the_candidate(settings, monkeypatch):
    # review finding: two SHAs that start with digits ("9abcdef" vs "1abcdef") were read as versions 9 and 1
    from botoffice import continuation
    monkeypatch.setattr(continuation, "get", lambda store: {**continuation.defaults(), "enabled": False})
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    engine = _Engine("AWS_DONE rc=0\n", files={"LIVE": "9abcdef\n", "CANDIDATE": "1abcdef\n"})
    scheduler = Scheduler(store, settings, {"codex": engine})
    bot = store.create_bot("Ada", "", "codex", None)
    _, job = scheduler.turns.post_message(bot, "Check the release", source="routine")
    asyncio.run(scheduler._execute(Slot.DESKTOP_1, store.claim(Slot.DESKTOP_1, {"codex"})))
    finished = store.get(job.id)
    assert finished.status == JobStatus.INCOMPLETE
    assert "failed or is still in progress" in (finished.outcome or "")


def test_finish_rejects_nothing_new_when_rc_is_not_a_whole_integer(settings, monkeypatch):
    from botoffice import continuation
    monkeypatch.setattr(continuation, "get", lambda store: {**continuation.defaults(), "enabled": False})
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    engine = _Engine("AWS_DONE rc=0.1\n")
    scheduler = Scheduler(store, settings, {"codex": engine})
    bot = store.create_bot("Ada", "", "codex", None)
    _, job = scheduler.turns.post_message(bot, "Check the release", source="routine")
    asyncio.run(scheduler._execute(Slot.DESKTOP_1, store.claim(Slot.DESKTOP_1, {"codex"})))
    assert store.get(job.id).status == JobStatus.INCOMPLETE


def test_the_gate_end_rule_is_only_for_inbox_tasks():
    # 1.2.3 review fix: an owner chat or assignment turn headed "Task" keeps its usual reply rule
    gate = "done — nothing new when a release or gate you started failed"
    assert gate in workspace._reply_rule(_job("inbox", HANDOFF))
    assert gate not in workspace._reply_rule(_job("chat", "TASK: ship Stage 0"))
    assert gate not in workspace._reply_rule(_job("assignment", "HANDOFF: continue the release"))


def test_the_not_done_reason_names_the_status_file(settings, monkeypatch):
    from botoffice import continuation
    monkeypatch.setattr(continuation, "get", lambda store: {**continuation.defaults(), "enabled": False})
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    scheduler = Scheduler(store, settings, {"codex": _Engine("AWS_DONE rc=1\n")})
    bot = store.create_bot("Ada", "", "codex", None)
    _, job = scheduler.turns.post_message(bot, "Check the release", source="routine")
    asyncio.run(scheduler._execute(Slot.DESKTOP_1, store.claim(Slot.DESKTOP_1, {"codex"})))
    assert "AWS-STATUS.log shows a failed gate" in (store.get(job.id).outcome or "")

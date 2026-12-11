"""One continuous provider session per bot, small prompts on resume, bounded WORKING.md."""
import asyncio
import json
from datetime import datetime
from uuid import uuid4

import pytest

from botoffice.compaction import WORKING_CUT_MARK, WORKING_HARD_LIMIT, WORKING_LIMIT, cap_working, estimate_tokens
from botoffice.domain import Job, JobStatus, Slot
from botoffice.providers.antigravity import AntigravityAdapter
from botoffice.providers.claude import ClaudeAdapter
from botoffice.providers.codex import CodexAdapter
from botoffice.providers.cursor import CursorAdapter
from botoffice.providers.streams import session_id_from

SID = "01a1dac2-d19d-7170-89ee-9ee7e0b1454f"


def _job(**extra):
    base = dict(id=uuid4(), prompt="FULL PROMPT", resume_prompt="SHORT PROMPT", status=JobStatus.RUNNING,
                created_at=datetime.now(), slot=Slot.DESKTOP_1, bot_id=uuid4())
    base.update(extra)
    return Job(**base)


def _workspace(tmp_path):
    ws = tmp_path / "data" / "workspaces" / "job"
    ws.mkdir(parents=True)
    return ws


def test_session_ids_from_each_stream():
    assert session_id_from({"type": "thread.started", "thread_id": SID}) == SID
    assert session_id_from({"type": "system", "session_id": SID}) == SID
    assert session_id_from({"event": "result", "result": {"conversation_id": SID}}) == SID
    assert session_id_from({"event": "result", "result": {"conversation_id": ""}}) is None
    assert session_id_from({"session_id": "../../etc"}) is None


def test_resume_argv(tmp_path):
    ws = _workspace(tmp_path)
    job = _job(attachment_paths=["/x/a.png"])
    codex = CodexAdapter(executable="codex")._exec_args(ws, job, SID)
    assert codex[:2] == ["exec", "resume"] and codex[-2:] == [SID, "-"]
    assert "--dangerously-bypass-approvals-and-sandbox" in codex and "--image=/x/a.png" in codex
    assert "-m" in codex and "model_reasoning_effort=high" in codex
    assert any(a.startswith("compact_prompt=") for a in codex)
    assert any(a.startswith("model_auto_compact_token_limit=") for a in codex)
    claude = ClaudeAdapter(executable="claude")._exec_args(ws, job, SID)
    assert claude[claude.index("--resume") + 1] == SID
    settings = json.loads(claude[claude.index("--settings") + 1])
    assert "PreCompact" in settings["hooks"] and "--autocompact" in claude
    agy = AntigravityAdapter(executable="agy")._exec_args(ws, job, SID)
    assert agy[agy.index("--conversation") + 1] == SID
    cursor = CursorAdapter(executable="cursor-agent")._exec_args(ws, job, SID)
    assert cursor[cursor.index("--resume") + 1] == SID
    assert cursor[cursor.index("--workspace") + 1].endswith("/cursor-workspace")
    assert "prompt-resume.txt" in cursor[-1]


def test_restricted_codex_and_cursor_never_resume(tmp_path):
    ws = _workspace(tmp_path)
    job = _job(cli_access="restricted")
    for adapter in (CodexAdapter(executable="codex"), CursorAdapter(executable="cursor-agent")):
        adapter._save_session(ws, job, SID)
        assert adapter._saved_session(ws, job) is None


class Proc:
    def __init__(self, lines, code):
        self.lines, self.returncode, self.pid = list(lines), code, 0
        self.stdin = None
        self.stdout = self
        self.stderr = Err()

    async def readline(self):
        return self.lines.pop(0) if self.lines else b""

    async def wait(self):
        return self.returncode


class Err:
    async def read(self, n):
        return b""


def _fake(monkeypatch, plan, calls):
    async def fake_exec(*args, **kwargs):
        if args[1:3] == ("login", "status"):
            p = Proc([], 0)
            async def communicate():
                return b"Logged in with ChatGPT", b""
            p.communicate = communicate
            return p
        calls.append(args)
        lines, code = plan.pop(0)
        return Proc(lines, code)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)


def test_codex_saves_then_resumes_same_session_with_short_prompt(monkeypatch, tmp_path):
    ws = _workspace(tmp_path)
    adapter = CodexAdapter(executable="codex")
    bot = uuid4()
    started = json.dumps({"type": "thread.started", "thread_id": SID}).encode() + b"\n"
    calls = []
    _fake(monkeypatch, [([started], 0), ([started], 0)], calls)
    first = _job(bot_id=bot)
    assert asyncio.run(adapter.run(first, ws, tmp_path / "1.log", 5)).status == "succeeded"
    assert (tmp_path / "data" / "bots" / str(bot) / "codex-session").read_text() == SID
    assert adapter._stdin(first) == b"FULL PROMPT" and "resume" not in calls[0]
    second = _job(bot_id=bot)
    assert asyncio.run(adapter.run(second, ws, tmp_path / "2.log", 5)).status == "succeeded"
    assert calls[1][1:3] == ("exec", "resume") and SID in calls[1]


def test_failed_resume_falls_back_to_fresh_session(monkeypatch, tmp_path):
    ws = _workspace(tmp_path)
    adapter = CodexAdapter(executable="codex")
    job = _job()
    adapter._save_session(ws, job, SID)
    new = "11111111-2222-3333-4444-555555555555"
    calls = []
    _fake(monkeypatch, [([], 1), ([json.dumps({"type": "thread.started", "thread_id": new}).encode() + b"\n"], 0)], calls)
    assert asyncio.run(adapter.run(job, ws, tmp_path / "j.log", 5)).status == "succeeded"
    assert calls[0][1:3] == ("exec", "resume") and "resume" not in calls[1]
    assert adapter._saved_session(ws, job) == new
    assert "starting a fresh session" in (tmp_path / "j.log").read_text()
    # 0.9.0: the failed pointer is archived for audit, not deleted
    bot_dir = ws.parent.parent / "bots" / str(job.bot_id)
    assert (bot_dir / "codex-session.resume-failed").read_text() == SID


def _turn_failed(message):
    return [json.dumps({"type": "turn.failed", "error": {"message": message}}).encode() + b"\n"]


def test_resume_hitting_a_usage_limit_keeps_the_session(monkeypatch, tmp_path):
    ws = _workspace(tmp_path)
    adapter = CodexAdapter(executable="codex")
    job = _job()
    adapter._save_session(ws, job, SID)
    calls = []
    _fake(monkeypatch, [(_turn_failed("You've hit your usage limit. Try again in 2 hours."), 1)], calls)
    result = asyncio.run(adapter.run(job, ws, tmp_path / "j.log", 5))
    assert result.status == "failed" and result.failure_kind == "usage_limit" and len(calls) == 1
    assert adapter._saved_session(ws, job) == SID


def test_transient_resume_failure_retries_the_same_session_once(monkeypatch, tmp_path):
    ws = _workspace(tmp_path)
    adapter = CodexAdapter(executable="codex")
    adapter.resume_retry_delay = 0
    job = _job()
    adapter._save_session(ws, job, SID)
    calls = []
    ok = [json.dumps({"type": "thread.started", "thread_id": SID}).encode() + b"\n"]
    _fake(monkeypatch, [(_turn_failed("stream disconnected: connection reset"), 1), (ok, 0)], calls)
    assert asyncio.run(adapter.run(job, ws, tmp_path / "j.log", 5)).status == "succeeded"
    assert [call[1:3] for call in calls] == [("exec", "resume"), ("exec", "resume")]
    assert adapter._saved_session(ws, job) == SID
    assert "retrying it once" in (tmp_path / "j.log").read_text()


def test_reset_session_archives_pointer(tmp_path):
    ws = _workspace(tmp_path)
    adapter = ClaudeAdapter(executable="claude")
    job = _job()
    adapter._save_session(ws, job, SID)
    bot_dir = ws.parent.parent / "bots" / str(job.bot_id)
    assert adapter.reset_session(bot_dir) is True
    assert adapter._saved_session(ws, job) is None and adapter.reset_session(bot_dir) is False


def test_working_md_is_capped():
    assert cap_working("x" * 10) == "x" * 10
    short = "# State\n## A\nnote\n## B\nmore\n"
    assert cap_working(short) == short
    # no newlines at all: still capped, the newest characters survive
    flat = "a" * WORKING_HARD_LIMIT + "z" * 500
    capped = cap_working(flat)
    assert len(capped) <= WORKING_HARD_LIMIT and WORKING_CUT_MARK in capped and capped.endswith("z" * 500)
    assert capped.startswith("a" * 1000)


def test_working_md_cap_keeps_head_and_newest_tail():
    head = "# WORKING\nState as of Dec 2: goal X, branch fix/y\n"
    old = "".join(f"## Dec 2 note {i}\n" + "old detail line\n" * 20 for i in range(330))
    newest = "## Dec 4\nnewest state: PR 123 merged, next step deploy\n"
    text = head + old + newest
    assert len(text) > WORKING_HARD_LIMIT
    capped = cap_working(text)
    assert len(capped) <= WORKING_HARD_LIMIT
    assert capped.endswith(newest)
    # head = everything up to the second "## " line
    assert capped.startswith(head + "## Dec 2 note 0\n" + "old detail line\n" * 20)
    assert "## Dec 2 note 1\n" not in capped
    marker = next(line for line in capped.splitlines() if WORKING_CUT_MARK in line)
    assert "older characters" in marker and str(WORKING_HARD_LIMIT) in marker
    # cut on line boundaries: every kept line is a whole line of the original (blank lines frame the marker)
    original = set(text.splitlines())
    assert all(line in original for line in capped.splitlines() if line and line != marker)
    # the reported count matches what was dropped
    cut = int(marker.removeprefix(WORKING_CUT_MARK).split()[0])
    assert cut == len(text) - (len(capped) - len(marker) - 3)  # marker framed by "\n" + marker + "\n\n"
    # capping again after more notes keeps a single marker
    again = cap_working(capped + "more\n" * 50)
    assert len(again) <= WORKING_HARD_LIMIT and again.count(WORKING_CUT_MARK) == 1


def test_working_md_cap_head_limited_without_headings():
    lines = "".join(f"line {i:05d}\n" for i in range(12000))
    capped = cap_working(lines)
    assert len(capped) <= WORKING_HARD_LIMIT and capped.startswith("line 00000\n")
    head = capped[: capped.index(WORKING_CUT_MARK)]
    assert len(head) <= 1500 and head.endswith("\n")
    assert capped.endswith("line 11999\n")


def test_prompts_reply_rule_and_resume_prompt_is_small():
    from botoffice.workspace import build_prompt, build_resume_prompt
    from types import SimpleNamespace
    bot = SimpleNamespace(name="B")
    codex = _job(provider="codex", prompt="hi", source="chat")
    agy = _job(provider="antigravity", prompt="hi", source="chat")
    assert "Do not write reply.txt" in build_prompt(bot, codex, "W", "R")
    assert "Do not write reply.txt" in build_prompt(bot, agy)  # 0.10.5: Antigravity replies with its final message too
    short = build_resume_prompt(codex)
    assert len(short) < 850 and "history.md" not in short and short.rstrip().endswith("hi")  # 0.12.38: +150 chars for the house-style reminder (Claude keeps an old session on its recorded system prompt)


def test_repeated_transient_resume_failure_keeps_the_session_and_fails_as_transient(monkeypatch, tmp_path):
    ws = _workspace(tmp_path)
    adapter = CodexAdapter(executable="codex")
    adapter.resume_retry_delay = 0
    job = _job()
    adapter._save_session(ws, job, SID)
    calls = []
    outage = "stream disconnected: connection reset"
    _fake(monkeypatch, [(_turn_failed(outage), 1), (_turn_failed(outage), 1)], calls)
    result = asyncio.run(adapter.run(job, ws, tmp_path / "j.log", 5))
    assert result.status == "failed" and result.failure_kind == "provider_error" and len(calls) == 2
    assert adapter._saved_session(ws, job) == SID  # not archived; the scheduler retries later
    bot_dir = ws.parent.parent / "bots" / str(job.bot_id)
    assert not (bot_dir / "codex-session.resume-failed").exists()
    assert "keeping the session" in (tmp_path / "j.log").read_text()


def test_cap_working_quoted_marker_text_is_kept():
    from botoffice.compaction import WORKING_CUT_RE
    note = "- ignore the [Bot-Office cut 12 older chars] mention in my notes\n"
    text = "## Head\n" + note + ("x" * 80 + "\n") * 1400
    capped = cap_working(text)
    assert len(capped) <= WORKING_HARD_LIMIT and note in capped and len(WORKING_CUT_RE.findall(capped)) == 1
    assert len(WORKING_CUT_RE.findall(cap_working(capped + ("y" * 80 + "\n") * 30))) == 1


def _working_turn(settings, text):
    """Run one fake turn whose bot leaves `text` in WORKING.md; return (store, scheduler, bot, seen prompts)."""
    from botoffice.providers.fake import FakeAdapter
    from botoffice.scheduler import Scheduler
    from botoffice.store import JobStore
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    scheduler = Scheduler(store, settings, {"codex": FakeAdapter()})
    bot = store.create_bot("Ada", "", "codex", None)
    scheduler.memory.write_working(bot.id, text, who="Ada")
    seen = {}

    class Reads(FakeAdapter):
        async def run(self, job, ws, log_path, timeout):
            seen["prompt"] = (ws / "prompt.txt").read_text()
            seen["resume"] = (ws / "prompt-resume.txt").read_text()
            return await super().run(job, ws, log_path, timeout)

    scheduler.providers["codex"] = Reads()
    scheduler.turns.post_message(bot, "go")
    asyncio.run(scheduler._execute(0, store.claim(("desktop-1",), {"codex"})))
    return scheduler, bot, seen


def test_working_md_between_limits_is_saved_untouched_and_the_prompts_carry_the_error(settings):
    text = "## State\n" + "- keep this note going\n" * 1400  # about 31,000 characters
    assert WORKING_LIMIT < len(text) < WORKING_HARD_LIMIT
    scheduler, bot, seen = _working_turn(settings, text)
    assert scheduler.memory.read_working(bot.id) == text  # saved untouched, no marker
    assert WORKING_LIMIT == 24_000 and WORKING_HARD_LIMIT == 100_000
    note = (f"ERROR: your WORKING.md is about {estimate_tokens(text):,} tokens ({len(text):,} characters), "
            "over the 6,000-token limit.")
    assert note in seen["prompt"] and note in seen["resume"]
    assert "Bot-Office does not trim it for you" in seen["prompt"] and WORKING_CUT_MARK not in seen["prompt"]


def test_working_md_under_the_limit_has_no_error_note(settings):
    scheduler, bot, seen = _working_turn(settings, "## State\n" + "- note\n" * 100)
    assert "ERROR: your WORKING.md" not in seen["prompt"] and "ERROR: your WORKING.md" not in seen["resume"]


def test_working_md_past_the_hard_limit_is_still_cut_with_a_marker(settings):
    text = "## State\n" + ("- runaway line of notes " + "x" * 40 + "\n") * 2000
    assert len(text) > WORKING_HARD_LIMIT
    scheduler, bot, seen = _working_turn(settings, text)
    stored = scheduler.memory.read_working(bot.id)
    assert len(stored) <= WORKING_HARD_LIMIT and stored.count(WORKING_CUT_MARK) == 1
    cut_note = f"to keep it under {WORKING_HARD_LIMIT:,} characters"
    assert cut_note in seen["prompt"] and cut_note in seen["resume"]

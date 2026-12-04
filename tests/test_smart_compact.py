"""0.12.54: hard compaction limit (400k), smart early compaction at natural breaks, bot-requested compaction,
the per-bot context meter and the compaction log."""
import asyncio
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from teamkit import MASTER, Desk, run_job

from botoffice import compaction, smart_compact
from botoffice import slash as slash_mod
from botoffice.domain import Job, JobStatus, Slot
from botoffice.memory import Memory
from botoffice.providers.base import RunResult
from botoffice.providers.claude import ClaudeAdapter
from botoffice.providers.codex import CodexAdapter, read_rollout
from botoffice.providers.fake import FakeAdapter
from botoffice.providers.streams import ClaudeParser
from botoffice.scheduler import Scheduler
from botoffice.store import SLASH_BUSY_NOTE, JobStore

SID = "01a1dac2-d19d-7170-89ee-9ee7e0b1454f"


# ---- limits ----
def test_hard_limit_defaults_to_400k_with_env_override_and_bounds(monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_COMPACT_TOKENS", raising=False)
    assert compaction.compact_token_limit() == 400_000
    monkeypatch.setenv("BOT_OFFICE_COMPACT_TOKENS", "250000")
    assert compaction.compact_token_limit() == 250_000
    monkeypatch.setenv("BOT_OFFICE_COMPACT_TOKENS", "5000")
    assert compaction.compact_token_limit() == 100_000  # Claude's --autocompact minimum
    monkeypatch.setenv("BOT_OFFICE_COMPACT_TOKENS", "9000000")
    assert compaction.compact_token_limit() == 1_000_000
    monkeypatch.setenv("BOT_OFFICE_COMPACT_TOKENS", "lots")
    assert compaction.compact_token_limit() == 400_000


def test_a_smaller_window_clamps_to_a_safe_share(monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_COMPACT_TOKENS", raising=False)
    assert compaction.hard_limit(None) == 400_000
    assert compaction.hard_limit(1_000_000) == 400_000
    assert compaction.hard_limit(200_000) == 180_000
    assert compaction.cli_limit("codex", None) == 400_000  # gpt-6.1-terra: 475k usable window
    assert compaction.cli_limit("codex", 34_200) == 30_780
    assert compaction.cli_limit("claude", 100_000) == 100_000  # Claude refuses less; it clamps itself


def _job(**extra):
    base = dict(id=uuid4(), prompt="P", resume_prompt="R", status=JobStatus.RUNNING, created_at=datetime.now(),
                slot=Slot.DESKTOP_1, bot_id=uuid4())
    base.update(extra)
    return Job(**base)


def _ws(tmp_path):
    ws = tmp_path / "data" / "workspaces" / "job"
    ws.mkdir(parents=True)
    return ws


def test_cli_flags_use_the_limit_and_the_observed_window(tmp_path, monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_COMPACT_TOKENS", raising=False)
    ws, job = _ws(tmp_path), _job()
    claude = ClaudeAdapter(executable="claude")._exec_args(ws, job, SID)
    assert claude[claude.index("--autocompact") + 1] == "400000"
    codex = CodexAdapter(executable="codex")._exec_args(ws, job, SID)
    assert "model_auto_compact_token_limit=400000" in codex
    bot_dir = tmp_path / "data" / "bots" / str(job.bot_id)
    smart_compact.record_usage(bot_dir, engine="claude", model="claude-sonnet-5-5", session=SID, tokens=1000, window=200_000)
    claude = ClaudeAdapter(executable="claude")._exec_args(ws, job, SID)
    assert claude[claude.index("--autocompact") + 1] == "400000"  # that window was another model's
    job = job.model_copy(update={"model": "claude-sonnet-5-5"})
    claude = ClaudeAdapter(executable="claude")._exec_args(ws, job, SID)
    assert claude[claude.index("--autocompact") + 1] == "180000"
    codex = CodexAdapter(executable="codex")._exec_args(ws, job.model_copy(update={"compact_limit": 12345}), SID)
    assert "model_auto_compact_token_limit=12345" in codex  # a checkpoint turn


# ---- what the CLIs report ----
def test_claude_stream_reports_context_window_and_compactions():
    parser = ClaudeParser()
    parser.feed({"type": "assistant", "message": {"model": "claude-opus-5-5", "content": [], "usage": {
        "input_tokens": 2, "cache_creation_input_tokens": 800, "cache_read_input_tokens": 58_000, "output_tokens": 150}}})
    assert parser.context_tokens == 58_952
    parser.feed({"type": "assistant", "parent_tool_use_id": "sub", "message": {"usage": {"input_tokens": 9}}})
    assert parser.context_tokens == 58_952  # a subagent's call is not this context
    parser.feed({"type": "system", "subtype": "compact_boundary",
                 "compact_metadata": {"trigger": "auto", "pre_tokens": 69_425, "post_tokens": 14_119, "duration_ms": 28_499}})
    assert parser.compactions == [{"trigger": "hard", "before": 69_425, "after": 14_119, "duration_ms": 28_499}]
    assert parser.context_tokens == 14_119
    parser.feed({"type": "result", "result": "ok", "modelUsage": {
        "claude-sonnet-5-5": {"contextWindow": 200_000}, "claude-opus-5-5": {"contextWindow": 1_000_000}}})
    assert parser.context_window == 1_000_000


def _rollout(path, lines):
    with open(path, "a") as handle:
        for line in lines:
            handle.write(json.dumps(line) + "\n")


def _count(total, window=475_000):
    return {"type": "event_msg", "payload": {"type": "token_count", "info": {
        "last_token_usage": {"input_tokens": total, "total_tokens": total}, "model_context_window": window}}}


def test_codex_rollout_reports_context_and_compactions_from_an_offset(tmp_path):
    path = tmp_path / "rollout.jsonl"
    _rollout(path, [_count(100_000), _count(250_000)])
    first = read_rollout(path, 0, 1 << 20)
    assert first["tokens"] == 250_000 and first["window"] == 475_000 and first["compactions"] == []
    _rollout(path, [{"type": "compacted", "payload": {"message": ""}}, _count(0), _count(21_000)])
    with open(path, "a") as handle:
        handle.write('{"type": "event_msg", "payl')  # still being written: read next time
    second = read_rollout(path, first["offset"], 1 << 20, prior=250_000)
    assert second["compactions"] == [{"trigger": "hard", "before": 250_000, "after": 21_000, "duration_ms": None}]
    assert second["tokens"] == 21_000
    again = read_rollout(path, second["offset"], 1 << 20, prior=21_000)
    assert again["tokens"] == 21_000 and again["compactions"] == []
    assert read_rollout(tmp_path / "missing.jsonl", 0, 1 << 20) is None


def test_codex_job_context_finds_the_threads_rollout(tmp_path, monkeypatch):
    home = tmp_path / "codexhome"
    day = home / "sessions" / "2026" / "11" / "29"
    day.mkdir(parents=True)
    _rollout(day / f"rollout-2026-11-29T21-50-45-{SID}.jsonl", [_count(123_000)])
    adapter = CodexAdapter(executable="codex")
    monkeypatch.setattr(adapter, "_auth_env", lambda: {"CODEX_HOME": str(home)})
    parser = adapter._new_parser()
    parser.session_id = SID
    state = type("S", (), {"parsers": [parser], "session": None})()
    ws, job = _ws(tmp_path), _job()
    report = adapter._job_context(ws, job, state)
    assert report == {"tokens": 123_000, "window": 475_000, "compactions": [], "session": SID}
    assert adapter._job_context(ws, job, state)["tokens"] is None  # nothing new since the saved offset


# ---- the decision ----
NOW = datetime(2026, 11, 29, 21, 0, tzinfo=UTC)


def _decide(trigger="smart", tokens=300_000, blockers=(), last=None, **settings):
    merged = {**smart_compact.DEFAULTS, **settings}
    return smart_compact.decide(trigger, tokens=tokens, hard=400_000, settings=merged, blockers=list(blockers),
                                last=last, now=NOW)


def test_decide_needs_a_natural_break_and_the_soft_threshold():
    assert _decide()[0] is True
    assert _decide(tokens=140_000) == (False, "140k is below the soft threshold 152k")  # usage fixes: 38%
    assert _decide(blockers=["a question is open"])[1] == "not at a natural break: a question is open"
    assert _decide(smart=False)[0] is False
    assert _decide(tokens=None)[0] is False
    recent = {"at": (NOW - timedelta(minutes=3)).isoformat(), "after": 20_000}
    assert _decide(last=recent) == (False, "compacted recently")
    assert _decide(last=recent, cooldown_min=0)[0] is True
    stuck = {"at": (NOW - timedelta(hours=1)).isoformat(), "after": 230_000}
    assert _decide(tokens=260_000, last=stuck)[1] == "the last compaction left the context near the threshold"
    assert _decide(tokens=340_000, last=stuck)[0] is True


def test_decide_for_a_bot_request():
    assert _decide("bot", tokens=5_000)[0] is True  # the bot judged the break; no soft threshold
    assert _decide("bot", blockers=["another turn is queued or running"])[0] is False
    assert _decide("bot", bot_requests=False)[0] is False
    assert _decide("bot", last={"at": (NOW - timedelta(seconds=30)).isoformat()})[0] is False


def test_settings_round_trip_and_validation(settings):
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    store.initialize()
    assert smart_compact.get(store) == smart_compact.DEFAULTS
    assert smart_compact.update(store, {"soft_pct": 5, "smart": False})["soft_pct"] == 5
    with pytest.raises(ValueError):
        smart_compact.update(store, {"soft_pct": 99})
    with pytest.raises(ValueError):
        smart_compact.update(store, {"smart": "yes"})
    assert smart_compact.view(store)["hard_tokens"] == compaction.compact_token_limit()


# ---- the scheduler ----
class ContextAdapter(FakeAdapter):
    """A resumable Claude-like engine that reports scripted context use."""

    def __init__(self, name="claude", reports=None, during=None):
        super().__init__()
        self.name, self.reports, self.during, self.jobs = name, list(reports or []), during, []

    def _can_resume(self, job):
        return True

    def _saved_session(self, workspace, job):
        return SID

    async def run(self, job, workspace, log_path, timeout):
        self.jobs.append(job)
        if self.during:
            self.during(job)
        report = self.reports.pop(0) if self.reports else {"tokens": 1000}
        log_path.write_text("ok\n")
        if not (slash_mod.decode_slash(job.slash) or {}).get("trigger"):
            (workspace / "reply.txt").write_text(report.pop("reply", "Finished.\nBOT-OFFICE-STATUS: done"))
        return RunResult("succeeded", exit_code=0, context={"session": SID, "window": 1_000_000, "compactions": [], **report})


def _setup(settings, adapter, provider="claude"):
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    scheduler = Scheduler(store, settings, {provider: adapter})
    bot = store.create_bot("Ada", "", provider, None)
    return store, scheduler, bot


def _run_one(store, scheduler, provider="claude"):
    job = store.claim(("desktop-1",), {provider})
    if job is None:
        return None
    asyncio.run(scheduler._execute(0, job))
    return store.get(job.id)


def _queued(store, bot):
    with closing(store._connect()) as db:
        return [dict(r) for r in db.execute("SELECT * FROM jobs WHERE bot_id=? AND status='queued'", (str(bot.id),))]


def _system(store, bot):
    return [m.text for m in store.list_messages(bot.id) if m.role == "system"]


def test_smart_compaction_runs_between_turns_and_logs_it(settings, monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_COMPACT_TOKENS", raising=False)
    adapter = ContextAdapter(reports=[{"tokens": 300_000},
                                      {"tokens": 20_000, "compactions": [
                                          {"trigger": "manual", "before": 300_000, "after": 20_000, "duration_ms": 41_000}]}])
    store, scheduler, bot = _setup(settings, adapter)
    scheduler.turns.post_message(bot, "build it")
    first = _run_one(store, scheduler)
    assert first.status == JobStatus.SUCCEEDED
    [queued] = _queued(store, bot)
    assert json.loads(queued["slash"]) == {"name": "compact", "args": "", "mode": "raw", "trigger": "smart"}
    # the owner never typed "/compact": its chat line is hidden
    assert not [m for m in store.list_messages(bot.id) if m.text == "/compact"]
    second = _run_one(store, scheduler)
    assert adapter.jobs[-1].prompt == "/compact" and second.status == JobStatus.SUCCEEDED
    assert _system(store, bot)[-1] == "Conversation compacted (smart, 300k → 20k tokens, 41.0s)"
    assert not [m for m in store.list_messages(bot.id) if m.role == "assistant" and m.job_id == second.id]
    assert _queued(store, bot) == []  # a compaction turn never queues another
    bot_dir = scheduler.memory.bot_dir(bot.id)
    state = smart_compact.read_state(bot_dir)
    assert state["tokens"] == 20_000 and state["last"]["trigger"] == "smart"
    [entry] = smart_compact.recent(settings.data_dir, str(bot.id))
    assert (entry["trigger"], entry["before"], entry["after"], entry["ran"]) == ("smart", 300_000, 20_000, True)
    assert oct((settings.data_dir / smart_compact.LOG_FILE).stat().st_mode & 0o777) == "0o600"


def test_no_compaction_below_the_threshold_or_away_from_a_break(settings):
    adapter = ContextAdapter(reports=[{"tokens": 100_000}, {"tokens": 300_000}, {"tokens": 300_000}])
    store, scheduler, bot = _setup(settings, adapter)
    scheduler.turns.post_message(bot, "one")
    _run_one(store, scheduler)
    assert _queued(store, bot) == []
    # a second message is already queued when the turn ends: no natural break
    scheduler.turns.post_message(bot, "two")
    scheduler.turns.post_message(bot, "three")
    _run_one(store, scheduler)
    assert [q["slash"] for q in _queued(store, bot)] == [None]


def test_no_compaction_while_a_task_is_in_progress_or_a_question_is_open(settings):
    adapter = ContextAdapter(reports=[{"tokens": 300_000}])
    store, scheduler, bot = _setup(settings, adapter)
    scheduler.turns.post_message(bot, "one")
    with closing(store._connect()) as db:
        db.execute("INSERT INTO questions (id, bot_id, job_id, message_id, payload, status, blocking, created_at) "
                   "VALUES ('q1', ?, NULL, 0, '{}', 'open', 0, '2026-11-29')", (str(bot.id),))
    _run_one(store, scheduler)
    assert _queued(store, bot) == []
    assert store.compaction_blockers(bot.id) == ["a question is open"]


def test_bot_requested_compaction_after_its_turn(settings):
    def ask(job):
        if not (slash_mod.decode_slash(job.slash) or {}).get("trigger"):
            smart_compact.request(scheduler.memory.bot_dir(bot.id), str(job.id), "task finished")

    adapter = ContextAdapter(reports=[{"tokens": 30_000}, {"tokens": 9_000, "compactions": [
        {"trigger": "manual", "before": 30_000, "after": 9_000}]}], during=ask)
    store, scheduler, bot = _setup(settings, adapter)
    scheduler.turns.post_message(bot, "do it")
    _run_one(store, scheduler)
    [queued] = _queued(store, bot)
    assert json.loads(queued["slash"])["trigger"] == "bot"
    _run_one(store, scheduler)
    assert _system(store, bot)[-1] == "Conversation compacted (asked by the bot, 30k → 9k tokens)"
    assert "request" not in smart_compact.read_state(scheduler.memory.bot_dir(bot.id))


def test_bot_request_runs_ahead_of_work_queued_meanwhile(settings):
    # usage fixes: a requested compaction is no longer refused because work is queued; it runs first
    def ask(job):
        smart_compact.request(scheduler.memory.bot_dir(bot.id), str(job.id), "done")
        scheduler.turns.post_message(bot, "more work")

    adapter = ContextAdapter(reports=[{"tokens": 30_000}], during=ask)
    store, scheduler, bot = _setup(settings, adapter)
    scheduler.turns.post_message(bot, "do it")
    adapter.during = ask
    _run_one(store, scheduler)
    adapter.during = None
    assert sorted(q["slash"] is None for q in _queued(store, bot)) == [False, True]
    assert json.loads(store.claim(("desktop-1",), {"claude"}).slash)["trigger"] == "bot"


def test_a_turn_queued_while_the_compaction_is_queued_cancels_it(settings, monkeypatch):
    adapter = ContextAdapter(reports=[{"tokens": 300_000}])
    store, scheduler, bot = _setup(settings, adapter)
    scheduler.turns.post_message(bot, "one")
    real = store.compaction_blockers
    calls = []

    def racing(bot_id, job_id=None, db=None, **kw):
        if db is not None and not calls:  # the owner's message lands between the check and the enqueue
            calls.append(1)
            db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,bot_id,source,priority) "
                       "VALUES ('late','x','queued','claude','2026-11-29',?,'chat',0)", (str(bot.id),))
        return real(bot_id, job_id, db=db, **kw)
    monkeypatch.setattr(store, "compaction_blockers", racing)
    _run_one(store, scheduler)
    assert [q["slash"] for q in _queued(store, bot)] == []  # rolled back with the whole enqueue
    assert calls


def test_a_small_context_is_not_worth_a_bot_requested_compaction():
    assert _decide("bot", tokens=1_500) == (False, "the context is too small to compact")
    assert smart_compact.codex_limit(5_000) == 2_500 and smart_compact.codex_limit(None) == 1_000


def test_a_running_compaction_turn_takes_no_steer(settings):
    adapter = ContextAdapter(reports=[{"tokens": 300_000}])
    store, scheduler, bot = _setup(settings, adapter)
    scheduler.turns.post_message(bot, "one")
    _run_one(store, scheduler)
    running = store.claim(("desktop-1",), {"claude"})
    assert (slash_mod.decode_slash(running.slash) or {}).get("trigger") == "smart"
    result, note = store.post_steer_explained(bot.id, "hello", [])
    assert result is None and note == SLASH_BUSY_NOTE


def test_hard_compaction_inside_a_turn_is_logged_with_a_line(settings):
    adapter = ContextAdapter(reports=[{"tokens": 50_000, "compactions": [
        {"trigger": "hard", "before": 390_000, "after": 30_000, "duration_ms": None}]}])
    store, scheduler, bot = _setup(settings, adapter)
    scheduler.turns.post_message(bot, "long work")
    _run_one(store, scheduler)
    assert "Conversation compacted (auto at the hard limit, 390k → 30k tokens)" in _system(store, bot)
    state = smart_compact.read_state(scheduler.memory.bot_dir(bot.id))
    assert state["tokens"] == 50_000 and state["last"]["trigger"] == "hard"


def test_codex_checkpoint_turn_sets_a_low_limit_and_reports_one_line(settings):
    adapter = ContextAdapter(name="codex", reports=[{"tokens": 300_000}, {"tokens": 25_000, "compactions": [
        {"trigger": "hard", "before": 300_000, "after": 24_000}]}])
    store, scheduler, bot = _setup(settings, adapter, provider="codex")
    scheduler.turns.post_message(bot, "build it")
    _run_one(store, scheduler, "codex")
    _run_one(store, scheduler, "codex")
    checkpoint = adapter.jobs[-1]
    assert checkpoint.prompt == smart_compact.CODEX_PROMPT and checkpoint.compact_limit == 150_000
    assert _system(store, bot)[-1] == "Conversation compacted (smart, 300k → 24k tokens)"


def test_codex_checkpoint_that_did_not_compact_says_so(settings):
    adapter = ContextAdapter(name="codex", reports=[{"tokens": 300_000}, {"tokens": 300_100}])
    store, scheduler, bot = _setup(settings, adapter, provider="codex")
    scheduler.turns.post_message(bot, "build it")
    _run_one(store, scheduler, "codex")
    _run_one(store, scheduler, "codex")
    assert _system(store, bot)[-1].startswith("Compaction did not run (smart)")
    assert smart_compact.recent(settings.data_dir, str(bot.id))[0]["ran"] is False


def test_other_engines_are_left_alone(settings):
    adapter = ContextAdapter(name="cursor", reports=[{"tokens": 900_000}])
    store, scheduler, bot = _setup(settings, adapter, provider="cursor")
    scheduler.turns.post_message(bot, "x")
    _run_one(store, scheduler, "cursor")
    assert _queued(store, bot) == []
    assert smart_compact.read_state(scheduler.memory.bot_dir(bot.id)) == {}


# ---- API ----
def test_context_meter_settings_and_agent_request_api(settings):
    with Desk(settings) as d:
        bot = d.bot("Meter")
        bot_dir = Memory(settings.data_dir).bot_dir(bot.id)
        smart_compact.record_usage(bot_dir, engine="codex", model=None, session=SID, tokens=120_000, window=475_000)
        meter = d.client.get(f"/v1/bots/{bot.id}/context", headers=MASTER).json()
        assert meter["tokens"] == 120_000 and meter["hard_limit"] == 400_000 and meter["soft_limit"] == 152_000
        assert meter["percent"] == 30.0 and meter["supported"] and meter["recent"] == []
        out = d.client.put("/v1/settings", headers=MASTER, json={"compaction": {"soft_pct": 50, "cooldown_min": 0}})
        assert out.status_code == 200 and out.json()["compaction"]["soft_pct"] == 50
        assert d.client.put("/v1/settings", headers=MASTER, json={"compaction": {"soft_pct": 0}}).status_code == 422
        assert d.client.get(f"/v1/bots/{bot.id}/context", headers=MASTER).json()["soft_limit"] == 200_000
        job, headers = run_job(d.store, bot)
        assert d.client.post("/v1/agent/compact", headers=MASTER, json={}).status_code == 401
        asked = d.client.post("/v1/agent/compact", headers=headers, json={"reason": "task done"})
        assert asked.status_code == 200 and asked.json()["requested"] and asked.json()["tokens"] == 120_000
        assert smart_compact.read_state(bot_dir)["request"]["job_id"] == str(job.id)
        assert d.client.get(f"/v1/bots/{bot.id}/context", headers=MASTER).json()["requested"] is True
        d.client.put("/v1/settings", headers=MASTER, json={"compaction": {"bot_requests": False}})
        assert d.client.post("/v1/agent/compact", headers=headers, json={}).status_code == 409
        # Reset session clears the meter
        d.store.finish(job.id, JobStatus.SUCCEEDED)
        assert d.client.post(f"/v1/bots/{bot.id}/session/reset", headers=MASTER).status_code == 200
        assert d.client.get(f"/v1/bots/{bot.id}/context", headers=MASTER).json()["tokens"] is None


def test_desk_compact_needs_a_turn(monkeypatch, capsys):
    from botoffice import desk
    monkeypatch.delenv("BOT_OFFICE_JOB_ID", raising=False)
    assert desk.main(["compact"]) == 1
    assert "only inside a bot's turn" in capsys.readouterr().err
    assert desk.main(["compact", "--bogus"]) == 1


def test_a_compaction_turn_with_no_report_is_logged_as_unknown(settings):
    adapter = ContextAdapter(name="codex", reports=[{"tokens": 300_000}])
    store, scheduler, bot = _setup(settings, adapter, provider="codex")
    scheduler.turns.post_message(bot, "build it")
    _run_one(store, scheduler, "codex")
    real = adapter.run

    async def silent(job, workspace, log_path, timeout):
        result = await real(job, workspace, log_path, timeout)
        result.context = None
        return result
    adapter.run = silent
    _run_one(store, scheduler, "codex")
    assert _system(store, bot)[-1].startswith("Compaction turn finished (smart); the CLI did not report")
    assert smart_compact.recent(settings.data_dir, str(bot.id))[0]["ran"] is None


def test_first_read_of_a_thread_skips_compactions_from_before_the_job(tmp_path):
    path = tmp_path / "rollout.jsonl"
    _rollout(path, [_count(99_000), {"timestamp": "2026-11-29T20:00:00.000Z", "type": "compacted", "payload": {}},
                    _count(30_000), _count(120_000),
                    {"timestamp": "2026-11-29T22:30:00.000Z", "type": "compacted", "payload": {}}, _count(25_000)])
    since = datetime(2026, 11, 29, 22, 0, tzinfo=UTC)
    report = read_rollout(path, 0, 1 << 20, since=since)
    assert report["compactions"] == [{"trigger": "hard", "before": 120_000, "after": 25_000, "duration_ms": None}]
    assert report["tokens"] == 25_000
    assert len(read_rollout(path, 0, 1 << 20)["compactions"]) == 2

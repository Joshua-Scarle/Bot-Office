"""1.1.3: Antigravity usage efficiency — orchestrator effort, role-based compaction, fresh worker tasks,
headless compaction, and persistent bot-review sessions."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from botoffice import compaction, review_sessions, smart_compact
from botoffice import slash as slash_mod
from botoffice.domain import Job, JobStatus, Slot
from botoffice.memory import Memory
from botoffice.providers.antigravity import AntigravityAdapter
from botoffice.providers.streams import AntigravityParser
from botoffice.scheduler import Scheduler
from botoffice.store import JobStore
from botoffice.workspace import build_self

CONV = "9f1c2a3e-1111-4222-8333-444455556666"
CONV_2 = "1a2b3c4d-2222-4333-8444-555566667777"
ROOT = Path(__file__).resolve().parents[1]


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "data" / "workspaces" / f"job-{uuid4().hex[:8]}"
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _job(ws: Path, bot_id=None, **extra) -> Job:
    base = dict(
        id=uuid4(),
        prompt="Run task",
        resume_prompt="Continue",
        status=JobStatus.RUNNING,
        created_at=datetime.now(),
        slot=Slot.DESKTOP_1,
        bot_id=bot_id or uuid4(),
        provider="antigravity",
    )
    return Job(**(base | extra))


# ---- Deliverable 1: Orchestrator Neon effort ----

def test_orchestrator_neon_exec_args_and_effort_mapping(tmp_path):
    ws = _ws(tmp_path)
    adapter = AntigravityAdapter(executable="agy")
    model = "gemini-pro-orchestrator-neon"

    for raw_effort, expected in (
        (None, "Medium"),
        ("low", "Low"),
        ("medium", "Medium"),
        ("high", "High"),
        ("xhigh", "High"),
        ("max", "High"),
    ):
        args = adapter._exec_args(ws, _job(ws, model=model, effort=raw_effort), None)
        assert "--model" not in args
        assert "--effort" not in args
        assert "--settings" in args
        settings_payload = json.loads(args[args.index("--settings") + 1])
        assert settings_payload == {
            "model": "Orchestrator (Neon)",
            "orchestrator": {
                "planner": f"Gemini 4 Neon ({expected})",
                "executor": f"Gemini 4 Hydrogen ({expected})",
                "effortByBase": {
                    "Gemini 4 Neon": expected,
                    "Gemini 4 Hydrogen": expected,
                },
            },
        }


def test_orchestrator_neon_override_config_and_carbon_rejected(tmp_path):
    ws = _ws(tmp_path)
    adapter = AntigravityAdapter(executable="agy")
    job = _job(ws, model="gemini-pro-orchestrator-neon", effort="medium")
    bot_dir = tmp_path / "data" / "bots" / str(job.bot_id)
    bot_dir.mkdir(parents=True, exist_ok=True)

    # planner_effort / executor_effort and slug normalization
    (bot_dir / "antigravity-orchestrator.json").write_text(json.dumps({
        "planner": "gemini-4-neon",
        "planner_effort": "low",
        "executor": "gemini-4-hydrogen-high",
    }))
    args = adapter._exec_args(ws, job, None)
    assert json.loads(args[args.index("--settings") + 1]) == {
        "model": "Orchestrator (Neon)",
        "orchestrator": {
            "planner": "Gemini 4 Neon (Low)",
            "executor": "Gemini 4 Hydrogen (High)",
            "effortByBase": {
                "Gemini 4 Neon": "Low",
                "Gemini 4 Hydrogen": "High",
            },
        },
    }

    # nested orchestrator dict + Carbon & dotted Fable 5.1 rejection
    (bot_dir / "antigravity-orchestrator.json").write_text(json.dumps({
        "orchestrator": {
            "planner": "gemini-4-carbon-high",
            "executor": "Claude Fable 5.1 (High)",
        }
    }))
    args_rejected = adapter._exec_args(ws, job, None)
    assert json.loads(args_rejected[args_rejected.index("--settings") + 1]) == {
        "model": "Orchestrator (Neon)",
        "orchestrator": {
            "planner": "Gemini 4 Neon (Medium)",
            "executor": "Gemini 4 Hydrogen (Medium)",
            "effortByBase": {
                "Gemini 4 Neon": "Medium",
                "Gemini 4 Hydrogen": "Medium",
            },
        },
    }

    # non-orchestrator models keep --model
    neon_args = adapter._exec_args(ws, _job(ws, model="gemini-4-neon-low", effort="low"), None)
    assert neon_args[neon_args.index("--model") + 1] == "gemini-4-neon-low"
    assert "--settings" not in neon_args and "--effort" not in neon_args


# ---- Deliverable 2b: AntigravityParser context tokens ----

def test_antigravity_parser_context_tokens_no_double_count():
    parser = AntigravityParser()
    parser.feed({"event": "init", "conversation_id": CONV, "init": {"model": "gemini-4-neon-medium"}})
    assert parser.context_window == 512_000

    # cache_read_tokens is already included in input_tokens -> must NOT double count
    parser.feed({
        "event": "step_update",
        "step_update": {
            "conversation_id": CONV,
            "step_type": "agent_response",
            "state": "DONE",
            "usage": {
                "input_tokens": 120_000,
                "cache_read_input_tokens": 95_000,
                "cache_read_tokens": 95_000,
                "output_tokens": 1_500,
            },
        },
    })
    assert parser.context_tokens == 121_500

    # zero usage does not clobber positive context_tokens
    parser.feed({
        "event": "result",
        "result": {"conversation_id": CONV, "status": "SUCCESS", "response": "ok", "usage": {"input_tokens": 0, "output_tokens": 0}},
    })
    assert parser.context_tokens == 121_500

    # total_tokens fallback when input_tokens is absent
    parser2 = AntigravityParser()
    parser2.feed({"event": "result", "result": {"conversation_id": CONV, "status": "SUCCESS", "response": "ok", "usage": {"total_tokens": 48_000}}})
    assert parser2.context_tokens == 48_000
    assert parser2.context_window == 512_000

    # Claude model on Antigravity infers 1M window
    parser3 = AntigravityParser()
    parser3.feed({"event": "init", "conversation_id": CONV, "init": {"model": "claude-sonnet-5-5"}})
    assert parser3.context_window == 1_000_000


# ---- Deliverable 2a & 2c: Role-based compaction limits, defer, and env override ----

def test_role_based_compaction_limits_and_overrides(monkeypatch, tmp_path):
    monkeypatch.delenv("BOT_OFFICE_WORKER_COMPACT_PCT", raising=False)

    assert compaction.window_for_model("antigravity", "gemini-4-neon-medium") == 512_000
    assert compaction.window_for_model("antigravity", None) == 512_000
    assert compaction.window_for_model("antigravity", "claude-opus-5-5") == 1_000_000
    assert compaction.window_for("codex", None, "gpt-6.1-terra") == 475_000
    assert compaction.window_for("codex", None, "gpt-6.2-sol") is None

    # Long-context bots -> 75% of 512k = 384_000
    for name in ("Chief of Staff", "Head of Engineering", "Engineering Lead", "Project Lead"):
        assert compaction.is_long_context_bot(name) is True
        assert compaction.role_soft_limit("antigravity", "gemini-4-neon-medium", bot_name=name) == 384_000

    assert compaction.is_long_context_bot("Worker", app_admin=True) is True
    assert compaction.role_soft_limit("antigravity", "gemini-4-neon-medium", bot_name="Worker", app_admin=True) == 384_000

    # Workers (including Lead Generator) -> 35% of 512k = 179_200
    for name in ("Lead Generator", "Scout", "Extractor", "Paper Downloader", "DPE", "Tester", "Worker"):
        assert compaction.is_long_context_bot(name) is False
        assert compaction.role_soft_limit("antigravity", "gemini-4-neon-medium", bot_name=name) == 179_200

    # BOT_OFFICE_WORKER_COMPACT_PCT supports percentage or fraction and clamps to 0.20..0.75
    monkeypatch.setenv("BOT_OFFICE_WORKER_COMPACT_PCT", "50")
    assert compaction.role_soft_limit("antigravity", "gemini-4-neon-medium", bot_name="Scout") == 256_000
    monkeypatch.setenv("BOT_OFFICE_WORKER_COMPACT_PCT", "0.05")
    assert compaction.role_soft_limit("antigravity", "gemini-4-neon-medium", bot_name="Scout") == int(512_000 * 0.20)
    monkeypatch.setenv("BOT_OFFICE_WORKER_COMPACT_PCT", "95")
    assert compaction.role_soft_limit("antigravity", "gemini-4-neon-medium", bot_name="Scout") == 384_000
    monkeypatch.delenv("BOT_OFFICE_WORKER_COMPACT_PCT", raising=False)

    # Hard cap 400k (e.g., 1M Claude window for a Lead -> 750k clamped to 400k) and floor 40k
    assert compaction.role_soft_limit("antigravity", "claude-opus-5-5", bot_name="Chief of Staff") == 400_000
    assert compaction.role_soft_limit("antigravity", "gemini-4-neon-medium", bot_name="Scout", observed_window=60_000) == 40_000

    # Deferral steps up by +50k up to 400k hard cap
    bot_dir = tmp_path / "bot"
    assert compaction.effective_agy_compact_limit(bot_dir, "gemini-4-neon-medium", bot_name="Scout", defer_until=230_000) == 230_000
    assert compaction.effective_agy_compact_limit(bot_dir, "gemini-4-neon-medium", bot_name="Scout", defer_until=500_000) == 400_000


def test_smart_compact_defer_steps_and_adapter_env(settings, monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_WORKER_COMPACT_PCT", raising=False)
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    store.initialize()
    worker = store.create_bot("Paper Downloader", "", "antigravity", "gemini-4-neon-medium")
    lead = store.create_bot("Engineering Lead", "", "antigravity", "gemini-4-neon-medium")
    worker_dir = Memory(settings.data_dir).bot_dir(worker.id)

    smart_compact.record_usage(worker_dir, engine="antigravity", model=worker.model, session=CONV, tokens=185_000, window=512_000)
    m = smart_compact.meter(store, worker, worker_dir)
    assert (m["supported"], m["window"], m["hard_limit"], m["soft_limit"]) == (True, 512_000, 400_000, 179_200)

    # Nudge triggers at 185k >= 179.2k
    job_obj = SimpleNamespace(id=uuid4(), provider="antigravity")
    asked = smart_compact.nudge(store, worker, worker_dir, job_obj)
    assert asked and asked["soft"] == 179_200 and asked["hard"] == 400_000

    # Defer +50k -> 185k + 50k = 235k
    smart_compact.request(worker_dir, str(job_obj.id), "mid-batch", defer=True, engine="antigravity", soft=179_200)
    assert smart_compact.read_state(worker_dir)["defer_until_tokens"] == 235_000
    assert smart_compact.meter(store, worker, worker_dir)["soft_limit"] == 235_000
    assert smart_compact.nudge(store, worker, worker_dir, job_obj) is None

    # Adapter env reflects deferred limit for worker, and 384k for lead
    ws = _ws(settings.data_dir.parent)
    adapter = AntigravityAdapter(executable="agy")
    worker_env = adapter._env(ws, _job(ws, bot_id=worker.id, model=worker.model, bot_name=worker.name))
    assert worker_env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "235000"

    lead_env = adapter._env(ws, _job(ws, bot_id=lead.id, model=lead.model, bot_name=lead.name))
    assert lead_env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "384000"

    # Reached 240k -> nudged again, second defer clamps at 400k if near cap
    smart_compact.record_usage(worker_dir, engine="antigravity", model=worker.model, session=CONV, tokens=370_000, window=512_000)
    asked2 = smart_compact.nudge(store, worker, worker_dir, job_obj)
    assert asked2 and asked2["soft"] == 235_000
    smart_compact.request(worker_dir, str(job_obj.id), "almost done", defer=True, engine="antigravity", soft=235_000)
    assert smart_compact.read_state(worker_dir)["defer_until_tokens"] == 400_000

    # forget_session clears defer_until_tokens
    smart_compact.forget_session(worker_dir)
    assert "defer_until_tokens" not in smart_compact.read_state(worker_dir)


# ---- Deliverable 2d: Worker fresh session per assignment & headless compaction ----

def test_worker_resets_session_on_new_assignment_while_lead_keeps_session(settings):
    settings.ensure_dirs()
    adapter = AntigravityAdapter(executable="agy")
    ws = settings.data_dir / "workspaces" / "j1"
    ws.mkdir(parents=True, exist_ok=True)

    worker_id = uuid4()
    bot_dir = settings.data_dir / "bots" / str(worker_id)
    a1, a2 = uuid4(), uuid4()

    # Worker runs assignment 1, saves session CONV
    j1 = _job(ws, bot_id=worker_id, bot_name="Scout", assignment_id=a1, assignment_turn=1, prompt='Start assignment "One"')
    adapter._stable_dir(ws, j1)
    adapter._prepare_session(ws, j1)
    adapter._save_session(ws, j1, CONV)
    smart_compact.record_usage(bot_dir, engine="antigravity", model="gemini-4-neon-medium", session=CONV, tokens=90_000, window=512_000)
    assert adapter._saved_session(ws, j1) == CONV

    # Same assignment turn 2 preserves session and context
    j1_t2 = _job(ws, bot_id=worker_id, bot_name="Scout", assignment_id=a1, assignment_turn=2, prompt="Continue task")
    adapter._prepare_session(ws, j1_t2)
    assert adapter._saved_session(ws, j1_t2) == CONV
    assert smart_compact.read_state(bot_dir)["last_assignment_id"] == str(a1)

    # New assignment 2 archives old session and starts fresh
    j2 = _job(ws, bot_id=worker_id, bot_name="Scout", assignment_id=a2, assignment_turn=1, prompt='Work on assignment "Two"')
    adapter._prepare_session(ws, j2)
    assert adapter._saved_session(ws, j2) is None
    assert (bot_dir / "antigravity-session.new-task").read_text() == CONV
    assert smart_compact.read_state(bot_dir)["last_assignment_id"] == str(a2)
    assert "tokens" not in smart_compact.read_state(bot_dir)

    # Lead keeps continuous session across assignments
    lead_id = uuid4()
    lead_dir = settings.data_dir / "bots" / str(lead_id)
    l1 = _job(ws, bot_id=lead_id, bot_name="Engineering Lead", assignment_id=a1, assignment_turn=1, prompt='Start assignment "L1"')
    adapter._stable_dir(ws, l1)
    adapter._prepare_session(ws, l1)
    adapter._save_session(ws, l1, CONV_2)
    l2 = _job(ws, bot_id=lead_id, bot_name="Engineering Lead", assignment_id=a2, assignment_turn=1, prompt='Start assignment "L2"')
    adapter._prepare_session(ws, l2)
    assert adapter._saved_session(ws, l2) == CONV_2
    assert not list(lead_dir.glob("antigravity-session.new-task*"))


def test_worker_resets_prior_non_assignment_session_on_first_assignment_turn_one(settings):
    settings.ensure_dirs()
    adapter = AntigravityAdapter(executable="agy")
    ws = settings.data_dir / "workspaces" / "j_non_assign"
    ws.mkdir(parents=True, exist_ok=True)

    worker_id = uuid4()
    bot_dir = settings.data_dir / "bots" / str(worker_id)
    prior_job = _job(ws, bot_id=worker_id, bot_name="Scout", assignment_id=None, prompt="Chat turn")
    adapter._stable_dir(ws, prior_job)
    adapter._save_session(ws, prior_job, CONV)
    smart_compact.record_usage(bot_dir, engine="antigravity", model="gemini-4-neon-medium", session=CONV, tokens=60_000, window=512_000)

    a1 = uuid4()
    turn1 = _job(ws, bot_id=worker_id, bot_name="Scout", assignment_id=a1, assignment_turn=1, prompt='Work on assignment "Alpha".')
    adapter._prepare_session(ws, turn1)
    assert adapter._saved_session(ws, turn1) is None
    assert (bot_dir / "antigravity-session.new-task").read_text() == CONV
    assert smart_compact.read_state(bot_dir)["last_assignment_id"] == str(a1)

    # Lead with prior non-assignment session keeps it on assignment turn 1
    lead_id = uuid4()
    lead_dir = settings.data_dir / "bots" / str(lead_id)
    lead_prior = _job(ws, bot_id=lead_id, bot_name="Engineering Lead", assignment_id=None, prompt="Lead chat")
    adapter._stable_dir(ws, lead_prior)
    adapter._save_session(ws, lead_prior, CONV_2)
    lead_turn1 = _job(ws, bot_id=lead_id, bot_name="Engineering Lead", assignment_id=a1, assignment_turn=1, prompt='Work on assignment "Alpha".')
    adapter._prepare_session(ws, lead_turn1)
    assert adapter._saved_session(ws, lead_turn1) == CONV_2
    assert not list(lead_dir.glob("antigravity-session.new-task*"))


def test_headless_antigravity_compaction_archives_without_running_agy(settings):
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    calls: list[Job] = []

    class SpyAgyAdapter(AntigravityAdapter):
        def _can_resume(self, job):
            return True

        async def run(self, job, workspace, log_path, timeout):
            calls.append(job)
            raise AssertionError("agy -p /compact must never be spawned")

    adapter = SpyAgyAdapter(executable="agy")
    scheduler = Scheduler(store, settings, {"antigravity": adapter})
    bot = store.create_bot("Scout", "", "antigravity", "gemini-4-neon-medium")
    bot_dir = scheduler.memory.bot_dir(bot.id)
    ws = settings.data_dir / "workspaces" / "seed"
    ws.mkdir(parents=True, exist_ok=True)
    seed_job = _job(ws, bot_id=bot.id, bot_name=bot.name)
    adapter._stable_dir(ws, seed_job)
    adapter._save_session(ws, seed_job, CONV)
    smart_compact.record_usage(bot_dir, engine="antigravity", model=bot.model, session=CONV, tokens=210_000, window=512_000)

    encoded = slash_mod.encode_slash("compact", "", "raw", trigger="smart")

    def mark(db, new_job):
        db.execute("UPDATE jobs SET slash=? WHERE id=?", (encoded, str(new_job.id)))
        new_job.slash = encoded

    scheduler.turns.post_message(bot, "/compact", source="chat", sender="Bot-Office", prompt="/compact", hook=mark, kick=False)
    claimed = store.claim(Slot.DESKTOP_1, {"antigravity"})
    asyncio.run(scheduler._execute(Slot.DESKTOP_1, claimed))
    finished = store.get(claimed.id)

    assert finished.status == JobStatus.SUCCEEDED
    assert calls == []
    assert not (bot_dir / "antigravity-session").exists()
    assert (bot_dir / "antigravity-session.compact-smart").read_text() == CONV
    state = smart_compact.read_state(bot_dir)
    assert state["tokens"] == 0 and state["last"]["trigger"] == "smart"
    [entry] = smart_compact.recent(settings.data_dir, str(bot.id))
    assert (entry["trigger"], entry["before"], entry["after"], entry["ran"], entry["duration_ms"]) == (
        "smart", 210_000, 0, True, 0
    )


# ---- Deliverable 3: Persistent bot-review sessions ----

def test_review_sessions_unlimited_rounds_efforts_kinds_and_reset(tmp_path):
    state_dir = tmp_path / "state"
    work_dir = tmp_path / "repo"
    work_dir.mkdir()
    invocations: list[dict] = []

    def fake_runner(argv, cwd=None, env=None, capture_output=True, text=True, timeout=900, check=False):
        invocations.append({"argv": list(argv), "cwd": cwd, "env": dict(env or {})})
        idx = len(invocations)
        conv = CONV if idx <= 5 else CONV_2
        payload = {"conversation_id": conv, "status": "SUCCESS", "response": f"Review round {idx}"}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    # Status before any run
    st0 = review_sessions.get_status("specs/plan.md", kind="review", state_dir=state_dir)
    assert st0["exists"] is False and invocations == []

    # Rounds 1..5 all work with no round cap
    for r in range(1, 6):
        res = review_sessions.run_review(
            "specs/plan.md",
            f"Check round {r}",
            effort="low" if r == 2 else "medium",
            kind="review",
            cwd=work_dir,
            state_dir=state_dir,
            executable="agy",
            runner=fake_runner,
        )
        assert res["round"] == r
        assert res["conversation_id"] == CONV
        assert res["response"] == f"Review round {r}"
        assert invocations[-1]["env"]["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "384000"
        argv = invocations[-1]["argv"]
        if r == 1:
            assert "--conversation" not in argv
            assert argv[argv.index("--model") + 1] == "gemini-4-neon-medium"
        else:
            assert argv[argv.index("--conversation") + 1] == CONV
            expected_model = "gemini-4-neon-low" if r == 2 else "gemini-4-neon-medium"
            assert argv[argv.index("--model") + 1] == expected_model

    # --kind plan is isolated from --kind review
    plan_res = review_sessions.run_review(
        "specs/plan.md",
        "Harden plan",
        effort="high",
        kind="plan",
        cwd=work_dir,
        state_dir=state_dir,
        executable="agy",
        runner=fake_runner,
    )
    assert plan_res["round"] == 1 and plan_res["model"] == "gemini-4-neon-high"
    assert "--conversation" not in invocations[-1]["argv"]

    # --reset starts a fresh conversation at round 1
    reset_res = review_sessions.run_review(
        "specs/plan.md",
        "Fresh review",
        effort="medium",
        kind="review",
        cwd=work_dir,
        reset=True,
        state_dir=state_dir,
        executable="agy",
        runner=fake_runner,
    )
    assert reset_res["round"] == 1 and reset_res["conversation_id"] == CONV_2
    assert "--conversation" not in invocations[-1]["argv"]

    st = review_sessions.get_status("specs/plan.md", kind="review", state_dir=state_dir)
    assert st["exists"] is True and st["round"] == 1 and len(st["history"]) == 1


def test_bot_review_cli_status_and_self_md(tmp_path):
    state_dir = tmp_path / "review-state"
    cli = ROOT / "bin" / "bot-review"
    assert cli.exists()
    proc = subprocess.run(
        [sys.executable, str(cli), "--artifact", "PR-42", "--kind", "plan", "--state-dir", str(state_dir), "--status"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["exists"] is False and data["kind"] == "plan" and data["artifact"] == "PR-42"

    with pytest.raises(review_sessions.ReviewSessionError):
        review_sessions.model_for_effort("turbo")

    def fail_stderr_runner(argv, cwd=None, env=None, capture_output=True, text=True, timeout=900, check=False):
        return SimpleNamespace(returncode=2, stdout="", stderr="real stderr failure")

    with pytest.raises(review_sessions.ReviewSessionError, match="real stderr failure"):
        review_sessions.run_review("specs/fail.md", "Review", state_dir=state_dir, executable="agy", runner=fail_stderr_runner)

    bot = SimpleNamespace(
        id=uuid4(),
        name="Scout",
        default_provider="antigravity",
        model="gemini-4-neon-medium",
        effort="medium",
        cli_access="full",
        chat_only=False,
        app_admin=False,
    )
    job = SimpleNamespace(slot=Slot.DESKTOP_1, effort="medium")
    assert "bot-review" in build_self(bot, job, 1800)

"""0.12.56: past the early-compaction threshold every turn asks the bot to decide: compact at the next break
(the default, also when it says nothing) or say in one line why compacting would hurt its current work.
The decision and its outcome are logged and shown with the meter."""
import json
from contextlib import closing

from teamkit import MASTER, Desk, run_job
from test_smart_compact import SID, ContextAdapter, _queued, _run_one, _setup, _system

from botoffice import slash as slash_mod
from botoffice import smart_compact
from botoffice.domain import JobStatus
from botoffice.memory import Memory

MARK = "early-compaction threshold. Decide this turn"


def _decisions(settings, bot):
    return smart_compact.recent(settings.data_dir, str(bot.id), 20, smart_compact.DECISIONS_FILE)[::-1]


def _task(store, bot):
    with closing(store._connect()) as db:
        db.execute("INSERT INTO assignments (id, bot_id, title, status, created_at, updated_at) "
                   "VALUES ('00000000-0000-4000-8000-000000000001', ?, 'long task', 'active', '2026-11-29', '2026-11-29')", (str(bot.id),))
        db.commit()


def _user_turns(adapter):
    return [j for j in adapter.jobs if not (slash_mod.decode_slash(j.slash) or {}).get("trigger")]


def test_reminder_only_above_the_threshold_and_silence_counts_as_compact(settings, monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_COMPACT_TOKENS", raising=False)
    adapter = ContextAdapter(reports=[{"tokens": 100_000}, {"tokens": 250_000}, {"tokens": 260_000},
                                      {"tokens": 20_000, "compactions": [{"trigger": "manual", "before": 260_000,
                                                                          "after": 20_000}]}])
    store, scheduler, bot = _setup(settings, adapter)
    _task(store, bot)  # the bot is mid-task: plain smart compaction would wait for the task to end
    scheduler.turns.post_message(bot, "one")
    _run_one(store, scheduler)
    scheduler.turns.post_message(bot, "two")
    _run_one(store, scheduler)  # 100k before it: below the 152k threshold (usage fixes: 38%)
    first, second = _user_turns(adapter)
    assert MARK not in first.prompt and MARK not in (first.resume_prompt or "")
    assert MARK not in second.prompt and MARK not in second.resume_prompt
    assert _decisions(settings, bot) == [] and _queued(store, bot) == []
    scheduler.turns.post_message(bot, "three")
    _run_one(store, scheduler)  # 250k before it: asked, in the resumed and the fresh prompt
    third = _user_turns(adapter)[-1]
    assert MARK in third.resume_prompt and MARK in third.prompt
    assert "250k of 400k tokens, past the 150k" in third.resume_prompt
    assert '`desk compact --defer "<one-line reason>"`' in third.resume_prompt
    # it said nothing: compact by default, and the task in progress does not hold it back
    [entry] = _decisions(settings, bot)
    assert (entry["decision"], entry["by"], entry["outcome"]) == ("compact", "default", "queued")
    assert entry["tokens"] == 250_000 and entry["soft"] == 150_000 and entry["hard"] == 400_000
    [queued] = _queued(store, bot)
    assert json.loads(queued["slash"])["trigger"] == "smart"
    _run_one(store, scheduler)  # the compaction turn is not asked
    assert adapter.jobs[-1].prompt == "/compact"
    assert _system(store, bot)[-1] == "Conversation compacted (smart, 260k → 20k tokens)"
    scheduler.turns.post_message(bot, "four")
    _run_one(store, scheduler)  # 20k now: no more reminder
    assert MARK not in _user_turns(adapter)[-1].resume_prompt
    assert len(_decisions(settings, bot)) == 1


def test_a_deferral_is_logged_holds_back_compaction_and_is_asked_again(settings, monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_COMPACT_TOKENS", raising=False)
    bot_box = {}

    def defer(job):
        if MARK in (job.resume_prompt or ""):
            smart_compact.request(scheduler.memory.bot_dir(bot_box["bot"].id), str(job.id),
                                  "mid-refactor of 14 files; the diff context is needed", defer=True)

    adapter = ContextAdapter(reports=[{"tokens": 300_000}, {"tokens": 310_000}, {"tokens": 360_000}, {"tokens": 370_000}], during=defer)
    store, scheduler, bot = _setup(settings, adapter)
    bot_box["bot"] = bot
    _task(store, bot)
    for text in ("one", "two", "three"):
        scheduler.turns.post_message(bot, text)
        _run_one(store, scheduler)
    # Turn 1 -> 300k; Turn 2 nudged at 150k -> defer pushes to 350k; Turn 3 at 310k is below 350k so not nudged
    entries = _decisions(settings, bot)
    assert [(e["decision"], e["by"]) for e in entries] == [("defer", "bot")]
    assert entries[-1]["reason"] == "mid-refactor of 14 files; the diff context is needed"
    assert entries[-1]["outcome"].startswith("deferred")
    assert smart_compact.read_state(scheduler.memory.bot_dir(bot.id))["defer_until_tokens"] == 350_000
    assert _queued(store, bot) == []  # not even the smart compaction at a break
    with closing(store._connect()) as db:
        db.execute("DELETE FROM assignments")
        db.commit()
    # Turn 3 reported 360k (>= 350k), so Turn 4 ("four") is nudged again and defers to 400k
    scheduler.turns.post_message(bot, "four")
    _run_one(store, scheduler)  # at a natural break now, but the bot deferred again
    assert _queued(store, bot) == [] and len(_decisions(settings, bot)) == 2
    state = smart_compact.read_state(scheduler.memory.bot_dir(bot.id))
    assert state["defer_until_tokens"] == 400_000
    assert state["decision"]["decision"] == "defer" and "nudge" not in state and "request" not in state


def test_an_explicit_compact_decision_is_logged_and_runs_ahead_of_queued_work(settings):
    bot_box = {}

    def ask(job):
        if MARK in (job.resume_prompt or ""):
            smart_compact.request(scheduler.memory.bot_dir(bot_box["bot"].id), str(job.id), "finished the step")
            scheduler.turns.post_message(bot_box["bot"], "more work")  # not a natural break

    adapter = ContextAdapter(reports=[{"tokens": 300_000}, {"tokens": 300_000}], during=ask)
    store, scheduler, bot = _setup(settings, adapter)
    bot_box["bot"] = bot
    scheduler.turns.post_message(bot, "one")
    scheduler.turns.post_message(bot, "two")
    _run_one(store, scheduler)
    adapter.during = ask
    _run_one(store, scheduler)
    [entry] = _decisions(settings, bot)
    assert (entry["decision"], entry["by"], entry["reason"]) == ("compact", "bot", "finished the step")
    assert entry["outcome"] == "queued"  # usage fixes: queued work no longer holds a requested compaction back
    assert not [t for t in _system(store, bot) if "Compaction asked by the bot" in t]
    assert json.loads(store.claim(("desktop-1",), {"claude"}).slash)["trigger"] == "bot"


def test_no_reminder_at_the_hard_limit_or_when_turned_off(settings, monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_COMPACT_TOKENS", raising=False)
    adapter = ContextAdapter(reports=[{"tokens": 300_000}] * 4)
    store, scheduler, bot = _setup(settings, adapter)
    bot_dir = scheduler.memory.bot_dir(bot.id)
    fake = type("J", (), {"id": "j1", "provider": "claude"})()
    smart_compact.record_usage(bot_dir, engine="claude", model=None, session=SID, tokens=400_000, window=1_000_000)
    assert smart_compact.nudge(store, bot, bot_dir, fake) is None  # the CLI compacts by itself now
    smart_compact.record_usage(bot_dir, engine="claude", model=None, session=SID, tokens=300_000, window=1_000_000)
    assert smart_compact.nudge(store, bot, bot_dir, fake)["tokens"] == 300_000
    smart_compact.update(store, {"nudge": False})
    assert smart_compact.nudge(store, bot, bot_dir, fake) is None
    smart_compact.update(store, {"nudge": True, "bot_requests": False})
    assert smart_compact.nudge(store, bot, bot_dir, fake) is None  # it could not answer
    smart_compact.update(store, {"bot_requests": True})
    other = type("J", (), {"id": "j2", "provider": "codex"})()
    assert smart_compact.nudge(store, bot, bot_dir, other) is None  # not the bot's own engine
    smart_compact._change_state(bot_dir, lambda d: d.update(last={"at": "2026-11-29T00:00:00+00:00",
                                                                  "trigger": "smart", "after": 250_000}))
    # a compaction that left it high: still asked every turn (the bot decides)
    assert smart_compact.nudge(store, bot, bot_dir, fake)["tokens"] == 300_000


def test_the_compaction_turn_itself_is_never_asked(settings):
    adapter = ContextAdapter(reports=[{"tokens": 300_000}, {"tokens": 300_000}])
    store, scheduler, bot = _setup(settings, adapter)
    scheduler.turns.post_message(bot, "one")
    _run_one(store, scheduler)  # smart compaction queued at the break
    _run_one(store, scheduler)
    assert adapter.jobs[-1].prompt == "/compact" and MARK not in (adapter.jobs[-1].resume_prompt or "")
    assert _decisions(settings, bot) == []


def test_defer_api_desk_and_meter(settings, monkeypatch, capsys):
    with Desk(settings) as d:
        bot = d.bot("Nudge")
        bot_dir = Memory(settings.data_dir).bot_dir(bot.id)
        smart_compact.record_usage(bot_dir, engine="codex", model=None, session=SID, tokens=300_000, window=475_000)
        job, headers = run_job(d.store, bot)
        assert d.client.post("/v1/agent/compact", headers=headers, json={"defer": True, "reason": "x"}).status_code == 409
        asked = smart_compact.nudge(d.store, bot, bot_dir, job)
        assert asked and asked["job_id"] == str(job.id)
        assert d.client.post("/v1/agent/compact", headers=headers, json={"defer": True}).status_code == 422
        out = d.client.post("/v1/agent/compact", headers=headers, json={"defer": True, "reason": "mid-migration"})
        assert out.status_code == 200 and out.json()["deferred"] and not out.json()["requested"]
        assert smart_compact.read_state(bot_dir)["request"]["defer"] is True
        meter = d.client.get(f"/v1/bots/{bot.id}/context", headers=MASTER).json()
        assert meter["requested"] is False and meter["nudge"] is True and meter["decisions"] == []
        smart_compact.log_decision(settings.data_dir, bot_dir, bot_id=str(bot.id), job_id=str(job.id), asked=asked,
                                   decision="defer", by="bot", reason="mid-migration", outcome="deferred")
        meter = d.client.get(f"/v1/bots/{bot.id}/context", headers=MASTER).json()
        assert meter["decision"]["reason"] == "mid-migration" and meter["decisions"][0]["decision"] == "defer"
        assert oct((settings.data_dir / smart_compact.DECISIONS_FILE).stat().st_mode & 0o777) == "0o600"
        put = d.client.put("/v1/settings", headers=MASTER, json={"compaction": {"nudge": False}})
        assert put.status_code == 200 and put.json()["compaction"]["nudge"] is False
        d.store.finish(job.id, JobStatus.SUCCEEDED)
    from botoffice import desk
    monkeypatch.delenv("BOT_OFFICE_JOB_ID", raising=False)
    assert desk.main(["compact", "--defer"]) == 1
    assert "--defer" in capsys.readouterr().err
    assert desk.main(["compact", "--defer", "  "]) == 1


def test_reminder_stays_short():
    note = smart_compact.nudge_note({"tokens": 250_000, "soft": 240_000, "hard": 400_000})
    assert len(note.split()) <= 70


def test_compact_decision_runs_ahead_of_the_turns_automatic_continuation(settings, monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_COMPACT_TOKENS", raising=False)
    not_done = "Step 1 of 3 done.\nBOT-OFFICE-STATUS: not_done — two more steps"
    adapter = ContextAdapter(reports=[{"tokens": 300_000, "reply": not_done}, {"tokens": 300_000, "reply": not_done},
                                      {"tokens": 20_000, "compactions": [{"trigger": "manual", "before": 300_000,
                                                                          "after": 20_000}]},
                                      {"tokens": 25_000}])
    store, scheduler, bot = _setup(settings, adapter)
    scheduler.turns.post_message(bot, "do the three steps")
    first = _run_one(store, scheduler)  # not asked yet (no usage known); continued automatically
    assert first.status == JobStatus.INCOMPLETE
    [cont] = _queued(store, bot)
    assert cont["auto_kind"] == "chat" and cont["slash"] is None
    second = _run_one(store, scheduler)  # asked: silent, so compact, ahead of the next continuation
    assert second.status == JobStatus.INCOMPLETE
    assert MARK in _user_turns(adapter)[-1].resume_prompt
    [entry] = _decisions(settings, bot)
    assert (entry["decision"], entry["by"], entry["outcome"]) == ("compact", "default", "queued")
    assert sorted(bool(q["slash"]) for q in _queued(store, bot)) == [False, True]
    _run_one(store, scheduler)
    assert adapter.jobs[-1].prompt == "/compact"  # the compaction ran first
    third = _run_one(store, scheduler)
    assert third.auto_kind == "chat" and MARK not in adapter.jobs[-1].resume_prompt


def test_owner_turn_queued_no_longer_blocks_a_compact_decision(settings):
    adapter = ContextAdapter(reports=[{"tokens": 300_000}, {"tokens": 300_000}])
    store, scheduler, bot = _setup(settings, adapter)
    scheduler.turns.post_message(bot, "one")
    scheduler.turns.post_message(bot, "two")
    _run_one(store, scheduler)
    scheduler.turns.post_message(bot, "three")
    _run_one(store, scheduler)  # asked, silent; the owner's "three" is queued
    [entry] = _decisions(settings, bot)
    assert entry["outcome"] == "queued"  # usage fixes: the compaction runs before the owner's queued turn
    assert sorted(q["slash"] is None for q in _queued(store, bot)) == [False, True]
    _run_one(store, scheduler)
    assert adapter.jobs[-1].prompt == "/compact"


def test_a_silent_answer_compacts_even_when_the_last_compaction_left_it_high(settings, monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_COMPACT_TOKENS", raising=False)
    adapter = ContextAdapter(reports=[{"tokens": 300_000}])
    store, scheduler, bot = _setup(settings, adapter)
    bot_dir = scheduler.memory.bot_dir(bot.id)
    smart_compact.record_usage(bot_dir, engine="claude", model=None, session=SID, tokens=260_000, window=1_000_000)
    smart_compact._change_state(bot_dir, lambda d: d.update(last={"at": "2026-11-29T00:00:00+00:00",
                                                                  "trigger": "smart", "after": 250_000}))
    scheduler.turns.post_message(bot, "one")
    _run_one(store, scheduler)
    [entry] = _decisions(settings, bot)
    assert (entry["by"], entry["outcome"]) == ("default", "queued")
    [queued] = _queued(store, bot)
    assert json.loads(queued["slash"])["trigger"] == "smart"

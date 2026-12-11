"""1.1.5: unified 150k/+50k/400k compaction ladder across all engines & weekly quota pacing (shadow-first)."""
from __future__ import annotations

import logging
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from teamkit import MASTER, Desk

from botoffice import compaction, smart_compact, weekly_pacing
from botoffice import slash as slash_mod
from botoffice.memory import Memory
from botoffice.store import JobStore


def test_unified_compaction_ladder_all_engines_and_resets(settings, monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_COMPACT_TOKENS", raising=False)
    monkeypatch.delenv("BOT_OFFICE_FIRST_COMPACT_TOKENS", raising=False)
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "ladder.sqlite3")
    store.initialize()

    for engine, model in (
        ("claude", "claude-sonnet-5-5"),
        ("codex", "gpt-6.1-terra"),
        ("antigravity", "gemini-4-neon-medium"),
    ):
        bot = store.create_bot(f"Bot-{engine}", "", engine, model)
        bot_dir = Memory(settings.data_dir).bot_dir(bot.id)
        smart_compact.record_usage(bot_dir, engine=engine, model=model, session="s1", tokens=149_999, window=None)
        hard, soft = smart_compact.limits(store, bot, smart_compact.read_state(bot_dir))
        assert (hard, soft) == (400_000, 150_000)
        assert smart_compact.nudge(store, bot, bot_dir, SimpleNamespace(id=uuid4(), provider=engine)) is None

        # Step through 150k -> 200k -> 250k -> 300k -> 350k -> 400k
        expected_rungs = [150_000, 200_000, 250_000, 300_000, 350_000, 400_000]
        for idx, rung in enumerate(expected_rungs[:-1]):
            smart_compact.record_usage(bot_dir, engine=engine, model=model, session="s1", tokens=rung + 1_000, window=None)
            job_obj = SimpleNamespace(id=uuid4(), provider=engine)
            asked = smart_compact.nudge(store, bot, bot_dir, job_obj)
            assert asked is not None and asked["soft"] == rung
            note = smart_compact.nudge_note(asked)
            next_rung = expected_rungs[idx + 1]
            if next_rung < 400_000:
                assert f"to {smart_compact.tokens_label(next_rung)}" in note
            else:
                assert "400k hard limit" in note
            smart_compact.request(bot_dir, str(job_obj.id), "mid-step", defer=True, engine=engine, soft=rung)
            assert smart_compact.limits(store, bot, smart_compact.read_state(bot_dir))[1] == next_rung

        # Compaction resets defer_until_tokens back to 150k
        smart_compact.log_compaction(
            settings.data_dir, bot_dir, bot_id=str(bot.id), engine=engine, model=model,
            trigger="smart", before=351_000, after=20_000, job_id="compact-1", ran=True,
        )
        assert "defer_until_tokens" not in smart_compact.read_state(bot_dir)
        assert smart_compact.limits(store, bot, smart_compact.read_state(bot_dir))[1] == 150_000

    # Small window (100k -> 90k hard cap) clamps first_threshold to 90k
    assert compaction.first_threshold("claude", "claude-sonnet-5-5", observed_window=100_000) == 90_000


def _seed_finished_job(store: JobStore, bot, *, provider: str, model: str, started_at: datetime,
                       usage_dict: dict | None, source: str = "routine") -> str:
    import json as _json
    job = store.create("work", provider, source=source, bot_id=bot.id, model=model)
    with closing(store._connect()) as db:
        db.execute(
            "UPDATE jobs SET status='succeeded', started_at=?, finished_at=?, usage_json=? WHERE id=?",
            (started_at.isoformat(), (started_at + timedelta(minutes=2)).isoformat(),
             _json.dumps(usage_dict) if usage_dict else None, str(job.id)),
        )
        db.commit()
    return str(job.id)


def _queued(store: JobStore, bot, prompt: str, **kw):
    """store.create() wrapper naming the job in the test's terms; extra columns set directly."""
    extra = {k: kw.pop(k) for k in list(kw) if k in ("auto_kind", "assignment_id", "priority")}
    job = store.create(prompt, kw.pop("provider", "antigravity"), source=kw.pop("source", "routine"),
                       bot_id=bot.id, **kw)
    if extra:
        cols = ", ".join(f"{k}=?" for k in extra)
        with closing(store._connect()) as db:
            db.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*extra.values(), str(job.id)))
            db.commit()
    return job


def test_weekly_pacing_allowance_shadow_enforce_exempt_and_rollover(settings, caplog):
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "wpacing.sqlite3")
    store.initialize()
    bot = store.create_bot("Worker", "", "antigravity", "gemini-4-neon-medium")

    anchor = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)  # Monday 00:00 ET
    day1 = anchor + timedelta(hours=4)
    day5 = anchor + timedelta(days=4, hours=4)
    day7 = anchor + timedelta(days=6, hours=4)

    _, _, idx1, roll1 = weekly_pacing.window_bounds(anchor.isoformat(), day1)
    assert idx1 == 1 and roll1 == anchor + timedelta(days=1)
    _, _, idx5, _ = weekly_pacing.window_bounds(anchor.isoformat(), day5)
    assert idx5 == 5
    _, _, idx7, _ = weekly_pacing.window_bounds(anchor.isoformat(), day7)
    assert idx7 == 7

    # Calibrate: $100/wk, 100M units/wk
    weekly_pacing.update(store, {
        "pct_per_day": 20.0,
        "providers": {
            "antigravity": {
                "reset_anchor": anchor.isoformat(),
                "calibrated_weekly_usd": 100.0,
                "calibrated_weekly_units": 100_000_000.0,
            }
        },
    })

    # Seed 25% of weekly USD ($25) on day 1 (allowance = 20%)
    # For neon ($12/1M output): 2,083,333 output tokens ~= $25.00
    _seed_finished_job(
        store, bot, provider="antigravity", model="gemini-4-neon-medium",
        started_at=day1 - timedelta(hours=1),
        usage_dict={"input_tokens": 10_000, "cache_read_tokens": 0, "output_tokens": 2_100_000},
    )

    # Default mode is shadow -> logs but never holds
    routine_job = _queued(store, bot, "routine", source="routine", provider="antigravity", model="gemini-4-neon-medium")
    with closing(store._connect()) as db, caplog.at_level(logging.INFO, logger="botoffice.weekly_pacing"):
        assert weekly_pacing.gate(db, str(routine_job.id), day1) is None
    assert any("[shadow]" in rec.message for rec in caplog.records)

    # Flip to enforce -> holds non-exempt routine, wakeup, inbox, continuation, non-urgent assignment
    weekly_pacing.update(store, {"mode": "enforce"})
    with closing(store._connect()) as db:
        res = weekly_pacing.gate(db, str(routine_job.id), day1)
        assert res is not None and res[1] == roll1
        weekly_pacing.hold(db, str(routine_job.id), res[0], res[1], day1)
        db.commit()

        # Held job has not_before=roll1 and one daily notice posted
        row = db.execute("SELECT not_before, failure_kind, error FROM jobs WHERE id=?", (str(routine_job.id),)).fetchone()
        assert row["not_before"] == roll1.isoformat() and row["failure_kind"] == "auto_cap"  # continuation.HELD
        assert weekly_pacing.is_weekly_paced(row["error"])
        notices = db.execute("SELECT text FROM messages WHERE bot_id=? AND role='system'", (str(bot.id),)).fetchall()
        assert len(notices) == 1 and "Weekly pacing (antigravity)" in notices[0]["text"]

        # Second hold same day does not duplicate notice
        wakeup_job = _queued(store, bot, "wake", source="wakeup", provider="antigravity", auto_kind="wakeup")
        res2 = weekly_pacing.gate(db, str(wakeup_job.id), day1)
        assert res2 is not None
        weekly_pacing.hold(db, str(wakeup_job.id), res2[0], res2[1], day1)
        db.commit()
        assert db.execute("SELECT COUNT(*) FROM messages WHERE bot_id=? AND role='system'", (str(bot.id),)).fetchone()[0] == 1

        # Exempt jobs are NEVER held: owner chat, urgent assignment, compaction turn
        chat_job = _queued(store, bot, "owner chat", source="chat", provider="antigravity")
        assert weekly_pacing.gate(db, str(chat_job.id), day1) is None

        urgent_id = str(uuid4())
        db.execute(
            "INSERT INTO assignments (id, bot_id, title, goal, status, priority, created_at, updated_at) "
            "VALUES (?, ?, 'Urgent', 'Go', 'active', 'urgent', ?, ?)",
            (urgent_id, str(bot.id), day1.isoformat(), day1.isoformat()),
        )
        db.commit()
        urgent_job = _queued(store, bot, "urgent work", source="assignment", provider="antigravity",
                                   assignment_id=urgent_id, priority=10)
        assert weekly_pacing.gate(db, str(urgent_job.id), day1) is None

        compact_job = _queued(store, bot, "/compact", source="chat", provider="antigravity")
        db.execute("UPDATE jobs SET slash=? WHERE id=?", (slash_mod.encode_slash("compact", "", "raw", trigger="smart"), str(compact_job.id)))
        db.commit()
        assert weekly_pacing.gate(db, str(compact_job.id), day1) is None

        # On day 2 (allowance = 40% > 25%), gate passes!
        day2 = anchor + timedelta(days=1, hours=1)
        assert weekly_pacing.gate(db, str(routine_job.id), day2) is None

    # release_held clears not_before on weekly-paced jobs
    assert weekly_pacing.release_held(store, provider="antigravity") == 2


def test_weekly_pacing_unknown_usage_guard_and_api(settings):
    settings.ensure_dirs()
    with Desk(settings) as d:
        bot = d.store.create_bot("GuardBot", "", "claude", None, model="claude-sonnet-5-5")
        now_utc = datetime.now(UTC)
        anchor = now_utc - timedelta(hours=2)

        # Calibrate claude and enable enforce mode
        put = d.client.put("/v1/settings", headers=MASTER, json={
            "weekly_pacing": {
                "mode": "enforce",
                "unknown_usage_max_pct": 20.0,
                "providers": {
                    "claude": {
                        "reset_anchor": anchor.isoformat(),
                        "calibrated_weekly_usd": 10.0,
                        "calibrated_weekly_units": 10_000_000.0,
                    }
                },
            }
        })
        assert put.status_code == 200
        assert put.json()["weekly_pacing"]["mode"] == "enforce"

        # 1 known heavy run ($5 = 50% > 20% day-1 allowance) + 1 unknown run = 50% unknown (> 20% guard!)
        _seed_finished_job(
            d.store, bot, provider="claude", model="claude-sonnet-5-5",
            started_at=now_utc - timedelta(minutes=30),
            usage_dict={"input_tokens": 100_000, "output_tokens": 350_000},
        )
        _seed_finished_job(
            d.store, bot, provider="claude", model="claude-sonnet-5-5",
            started_at=now_utc - timedelta(minutes=20),
            usage_dict=None,
        )

        meter = d.client.get("/v1/weekly-pacing", headers=MASTER)
        assert meter.status_code == 200
        claude_m = meter.json()["providers"]["claude"]
        assert claude_m["guard_tripped"] is True
        assert claude_m["effective_mode"] == "shadow"

        # Because guard tripped, routine job is NOT held
        routine_job = _queued(d.store, bot, "routine", source="routine", provider="claude", model="claude-sonnet-5-5")
        with closing(d.store._connect()) as db:
            assert weekly_pacing.gate(db, str(routine_job.id), now_utc) is None

        # record_usage_hit ignores 5h hits (<=12h) and records weekly hits (>12h)
        assert weekly_pacing.record_usage_hit(d.store, "claude", now_utc + timedelta(hours=3), now_utc) is False
        assert weekly_pacing.record_usage_hit(d.store, "claude", now_utc + timedelta(days=4), now_utc) is True


def test_weekly_pacing_subscription_aware_opencode_exempt(settings):
    """1.1.6: OpenCode has no subscription (free/provider-limited) so it is never held or
    calibrated; Claude/Antigravity are enforceable by default; a per-provider
    ``subscription`` flag can override the default for either direction."""
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "wpacing-sub.sqlite3")
    store.initialize()
    bot = store.create_bot("Worker", "", "opencode", "opencode/tinsel-alpha-free")

    anchor = datetime(2026, 12, 7, 5, 0, tzinfo=UTC)
    day1 = anchor + timedelta(hours=4)

    assert weekly_pacing.is_subscription_provider("claude")
    assert weekly_pacing.is_subscription_provider("antigravity")
    assert not weekly_pacing.is_subscription_provider("opencode")
    assert not weekly_pacing.is_subscription_provider("codex")
    assert not weekly_pacing.is_subscription_provider(None)

    # Calibrate OpenCode anyway and spend 25% on day 1 (allowance 20%): exempt, never held.
    weekly_pacing.update(store, {
        "mode": "enforce",
        "providers": {
            "opencode": {
                "reset_anchor": anchor.isoformat(),
                "calibrated_weekly_usd": 100.0,
                "calibrated_weekly_units": 100_000_000.0,
            }
        },
    })
    _seed_finished_job(
        store, bot, provider="opencode", model="opencode/tinsel-alpha-free",
        started_at=day1 - timedelta(hours=1),
        usage_dict={"input_tokens": 10_000, "output_tokens": 2_100_000},
    )
    routine_job = _queued(store, bot, "routine", source="routine", provider="opencode",
                          model="opencode/tinsel-alpha-free")
    with closing(store._connect()) as db:
        assert weekly_pacing.gate(db, str(routine_job.id), day1) is None
        summary = weekly_pacing.summarize_provider(db, "opencode", day1)
        assert summary["over_allowance"] is True
        assert summary["subscription"] is False and summary["enforceable"] is False
        assert summary["effective_mode"] == "exempt"

    # A weekly-looking hit on a non-subscription provider never calibrates pacing.
    assert weekly_pacing.record_usage_hit(store, "opencode", day1 + timedelta(days=4), day1) is False

    # Opting OpenCode in as a subscription provider makes the same spend hold.
    weekly_pacing.update(store, {"providers": {"opencode": {"subscription": True}}})
    with closing(store._connect()) as db:
        assert weekly_pacing.gate(db, str(routine_job.id), day1) is not None
        summary = weekly_pacing.summarize_provider(db, "opencode", day1)
        assert summary["subscription"] is True and summary["effective_mode"] == "enforce"

    # And opting a default subscription provider out exempts it again.
    weekly_pacing.update(store, {"providers": {"antigravity": {"subscription": False}}})
    with closing(store._connect()) as db:
        assert weekly_pacing.summarize_provider(db, "antigravity", day1)["effective_mode"] == "exempt"

"""Auto-continue cap migrations. 1.0.4 raised the caps 4x; 1.0.14 (smart limits) retired the per-bot daily
cap, the chat limit and hold_hours, raised the office-wide hourly ceiling to 240 (pacing only) and releases
every turn a cap or the daily budget held. Both migrations run once, at startup, in this order."""
import json
import logging
from contextlib import closing
from datetime import timedelta

from botoffice import continuation, failures
from botoffice.store import JobStore, now


def test_defaults(monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_AUTO_TURNS_PER_BOT_DAY", raising=False)
    monkeypatch.delenv("BOT_OFFICE_AUTO_TURNS_PER_HOUR", raising=False)
    assert "per_bot_day" not in continuation.DEFAULTS and "max" not in continuation.DEFAULTS
    assert "hold_hours" not in continuation.DEFAULTS and continuation.DEFAULTS["per_hour"] == 240
    monkeypatch.setenv("BOT_OFFICE_AUTO_TURNS_PER_BOT_DAY", "5")  # retired: ignored
    got = continuation.load(json.dumps({"per_bot_day": 5, "max": 2, "hold_hours": 1}))
    assert got["per_hour"] == 240 and not {"per_bot_day", "max", "hold_hours"} & set(got)


def _path(settings):
    settings.ensure_dirs()
    return settings.data_dir / "agentdesk.sqlite3"


def _as_before(path, saved, held=True, budget=False):
    """A database as 1.0.2 left it: *saved* caps in Settings, neither migration run, one held turn."""
    store = JobStore(path)
    bot = store.create_bot("Ada", "", "codex", None)
    job = store.create("loop", "codex", bot_id=bot.id, source="assignment")
    with closing(store._connect()) as db:
        db.execute("DELETE FROM meta WHERE key IN (?,?)", (continuation.CAP_RAISE_MIGRATION,
                                                           continuation.SMART_LIMITS_MIGRATION))
        db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)", (continuation.KEY, json.dumps(saved)))
        if held:
            continuation.hold(db, str(job.id), "the per-bot cap of 20 automatic turns a day is reached",
                              now() + timedelta(hours=3), now())
        if budget:
            db.execute("UPDATE jobs SET not_before=?, failure_kind=?, error=? WHERE id=?",
                       ((now() + timedelta(hours=9)).isoformat(), failures.BUDGET, "held: daily budget used (40 turns)",
                        str(job.id)))
        db.commit()
    return str(job.id)


def _job(store, job_id):
    with closing(store._connect()) as db:
        return dict(db.execute("SELECT not_before, failure_kind, status FROM jobs WHERE id=?", (job_id,)).fetchone())


def test_old_defaults_follow_the_new_ones_and_held_turns_are_released(settings, caplog):
    path = _path(settings)
    job_id = _as_before(path, {"per_bot_day": 20, "per_hour": 20, "max": 7, "hold_hours": 3})
    with caplog.at_level(logging.INFO, logger="botoffice.continuation"):
        store = JobStore(path)
        got = continuation.get(store)
    # 20 -> 80 (1.0.4) -> the new default 240 (1.0.14); the retired keys are dropped from the saved row
    assert got["per_hour"] == 240
    assert json.loads(store.get_meta(continuation.KEY)) == {}
    assert _job(store, job_id)["not_before"] is None  # released: pacing decides at the next claim
    assert store.get_meta(continuation.CAP_RAISE_MIGRATION) and store.get_meta(continuation.SMART_LIMITS_MIGRATION)
    assert any("smart limits (1.0.14): 1 capped turn(s) released" in r.getMessage() for r in caplog.records)


def test_an_owner_chosen_ceiling_is_kept(settings):
    path = _path(settings)
    job_id = _as_before(path, {"per_bot_day": 35, "per_hour": None})
    store = JobStore(path)
    assert continuation.get(store)["per_hour"] is None
    assert json.loads(store.get_meta(continuation.KEY)) == {"per_hour": None}
    assert _job(store, job_id)["not_before"] is None  # every cap hold is released for a re-check
    path2 = settings.data_dir / "other.sqlite3"
    _as_before(path2, {"per_hour": 150}, held=False)
    assert continuation.get(JobStore(path2))["per_hour"] == 150


def test_daily_budget_holds_are_released_at_once(settings):
    path = _path(settings)
    job_id = _as_before(path, {}, held=False, budget=True)
    store = JobStore(path)
    assert _job(store, job_id) == {"not_before": None, "failure_kind": None, "status": "queued"}


def test_runs_once_only(settings):
    path = _path(settings)
    _as_before(path, {"per_hour": 80}, held=False)
    store = JobStore(path)
    assert continuation.get(store)["per_hour"] == 240
    continuation.update(store, {"per_hour": 80})  # the owner sets 80 again after the upgrade
    again = JobStore(path)  # a later startup
    assert continuation.get(again)["per_hour"] == 80
    with closing(again._connect()) as db:
        continuation.migrate_smart_limits(db)
    assert continuation.get(again)["per_hour"] == 80

"""1.0.4: the auto-continue caps are raised 4x (80 a day per bot, 80 an hour for all bots); a cap saved at
the old default 20 is raised once at startup, any other saved value is kept."""
import json
import logging
from contextlib import closing
from datetime import timedelta

from botoffice import continuation
from botoffice.store import JobStore, now


def test_defaults_are_80_and_80(monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_AUTO_TURNS_PER_BOT_DAY", raising=False)
    monkeypatch.delenv("BOT_OFFICE_AUTO_TURNS_PER_HOUR", raising=False)
    assert continuation.DEFAULTS["per_bot_day"] == 80 and continuation.DEFAULTS["per_hour"] == 80
    got = continuation.load(None)
    assert got["per_bot_day"] == 80 and got["per_hour"] == 80


def _path(settings):
    settings.ensure_dirs()
    return settings.data_dir / "agentdesk.sqlite3"


def _as_before_1_0_4(path, saved, held=True):
    """A database as 1.0.2 left it: *saved* caps in Settings, the migration not run, one held turn."""
    store = JobStore(path)
    bot = store.create_bot("Ada", "", "codex", None)
    job = store.create("loop", "codex", bot_id=bot.id, source="assignment")
    with closing(store._connect()) as db:
        db.execute("DELETE FROM meta WHERE key=?", (continuation.CAP_RAISE_MIGRATION,))
        db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)", (continuation.KEY, json.dumps(saved)))
        if held:
            continuation.hold(db, str(job.id), "the per-bot cap of 20 automatic turns a day is reached",
                              now() + timedelta(hours=3), now())
    return str(job.id)


def _not_before(store, job_id):
    with closing(store._connect()) as db:
        return db.execute("SELECT not_before FROM jobs WHERE id=?", (job_id,)).fetchone()[0]


def test_saved_20s_are_raised_and_held_turns_released(settings, caplog):
    path = _path(settings)
    job_id = _as_before_1_0_4(path, {"per_bot_day": 20, "per_hour": 20, "max": 7})
    with caplog.at_level(logging.INFO, logger="botoffice.continuation"):
        store = JobStore(path)
        got = continuation.get(store)
    assert got["per_bot_day"] == 80 and got["per_hour"] == 80 and got["max"] == 7
    assert json.loads(store.get_meta(continuation.KEY)) == {"per_bot_day": 80, "per_hour": 80, "max": 7}
    assert _not_before(store, job_id) is None  # released for a re-check at the next claim
    assert store.get_meta(continuation.CAP_RAISE_MIGRATION)
    [line] = [r for r in caplog.records if "cap raise" in r.getMessage()]
    assert line.levelno == logging.INFO and "per_bot_day, per_hour raised 20 -> 80" in line.getMessage()


def test_other_saved_values_are_kept(settings):
    path = _path(settings)
    job_id = _as_before_1_0_4(path, {"per_bot_day": 35, "per_hour": None})
    store = JobStore(path)
    got = continuation.get(store)
    assert got["per_bot_day"] == 35 and got["per_hour"] is None
    assert json.loads(store.get_meta(continuation.KEY)) == {"per_bot_day": 35, "per_hour": None}
    assert _not_before(store, job_id) is not None  # nothing raised: the hold stands
    assert store.get_meta(continuation.CAP_RAISE_MIGRATION)


def test_one_saved_20_is_raised_the_other_kept(settings):
    path = _path(settings)
    _as_before_1_0_4(path, {"per_bot_day": 20, "per_hour": "unlimited"}, held=False)
    got = continuation.get(JobStore(path))
    assert got["per_bot_day"] == 80 and got["per_hour"] is None


def test_runs_once_only(settings):
    path = _path(settings)
    _as_before_1_0_4(path, {"per_bot_day": 20}, held=False)
    store = JobStore(path)
    assert continuation.get(store)["per_bot_day"] == 80
    continuation.update(store, {"per_bot_day": 20})  # the owner sets 20 again after the upgrade
    again = JobStore(path)  # a later startup
    assert continuation.get(again)["per_bot_day"] == 20
    with closing(again._connect()) as db:
        continuation.migrate_cap_raise(db)
    assert continuation.get(again)["per_bot_day"] == 20

"""1.1.4: an owner message to a bot whose turn is parked on a usage limit starts a fresh turn on the bot's
current model; it is never steered into the parked turn, and a released steer uses the bot's current model."""
from fastapi.testclient import TestClient
from test_retries import OK, H, Scripted, make, run_next
from test_usage_notice import Engine, limit, park, rig, steer_into

from botoffice import failures
from botoffice.api import create_app
from botoffice.domain import JobStatus, Slot
from botoffice.providers.base import RunResult


def test_owner_message_does_not_join_a_usage_parked_turn(settings):
    store, scheduler, bot, _codex, _claude = rig(settings, minutes=7 * 24 * 60 - 60)
    parked = park(store, scheduler, bot)
    # the owner switches the bot to another engine and model after the park
    store.update_bot(bot.id, default_provider="claude", model="claude-sonnet-5-5")
    bot = store.get_bot(bot.id)
    result, note = store.post_steer_explained(bot.id, "are you there?", [])
    assert result is None and note and "usage limit" in note and "new turn" in note
    assert not store.pending_steers(parked.id)
    message, job = scheduler.turns.post_message(bot, "are you there?")
    assert job.id != parked.id and job.model == "claude-sonnet-5-5" and job.provider == "claude"
    assert store.get(parked.id).status == JobStatus.QUEUED  # the parked turn is left alone


def test_released_steer_uses_the_bots_current_model(settings):
    store, scheduler, bot, _codex, _claude = rig(settings)
    parked = park(store, scheduler, bot)
    # a steer attached before this release (older rows, or a transient park) joined the parked turn
    steer_into(store, bot, parked, "hello")
    store.update_bot(bot.id, default_provider="claude", model="claude-sonnet-5-5", effort="high")
    store.cancel(parked.id)
    queued = [j for j in store.list() if j.id != parked.id]
    assert len(queued) == 1
    assert queued[0].prompt == "hello" and queued[0].model == "claude-sonnet-5-5" and queued[0].provider == "claude"
    assert queued[0].effort == "high"
    assert queued[0].status == JobStatus.QUEUED and queued[0].not_before is None


def test_a_transient_retry_park_still_takes_the_steer(settings):
    # unchanged behaviour (tests/test_steer_default.py): only a usage-limit park refuses the steer
    adapter = Scripted(RunResult("failed", exit_code=1, error="boom 500", failure_kind=failures.PROVIDER_ERROR))
    store, scheduler, bot = make(settings, adapter)
    _, job = scheduler.turns.post_message(bot, "first")
    run_next(store, scheduler)
    result, _ = store.post_steer_explained(bot.id, "more", [])
    assert result and result[1].id == job.id


def test_api_owner_message_to_usage_parked_bot_returns_delivery_note_and_uses_current_model(settings):
    from datetime import UTC, datetime, timedelta

    settings.ensure_dirs()
    codex = Engine("codex", limit(7 * 24 * 60 - 60), OK)
    claude = Engine("claude", OK)
    app = create_app(settings, {"codex": codex, "claude": claude})
    with TestClient(app) as client:
        store = app.state.store
        scheduler = app.state.scheduler
        scheduler._stopping = True
        created = client.post("/v1/bots", json={"name": "Ada", "default_provider": "codex"}, headers=H).json()
        bot = store.get_bot(created["id"])
        _, parked_job = scheduler.turns.post_message(bot, "first")
        claimed = store.claim(Slot.DESKTOP_1, {"codex", "claude"})
        while claimed and str(claimed.id) != str(parked_job.id):
            store.finish(claimed.id, JobStatus.SUCCEEDED)
            claimed = store.claim(Slot.DESKTOP_1, {"codex", "claude"})
        store.requeue(
            parked_job.id,
            datetime.now(UTC) + timedelta(days=6),
            failures.USAGE_LIMIT,
            error="limit",
            reply_text=None,
            max_per_hour=10,
        )
        assert store.get(parked_job.id).failure_kind == failures.USAGE_LIMIT

        # Switch bot to claude and send a new owner message via the HTTP API (the UI reads delivery + delivery_note)
        store.update_bot(bot.id, default_provider="claude", model="claude-sonnet-5-5")
        resp = client.post(f"/v1/bots/{bot.id}/messages", json={"text": "ping"}, headers=H)
        assert resp.status_code == 201
        data = resp.json()
        assert data["delivery"] == "queue"
        assert "earlier turn is parked" in data["delivery_note"]
        assert "Retry on another engine" in data["delivery_note"]
        new_job = store.get(data["job"]["id"])
        assert new_job.id != parked_job.id
        assert new_job.provider == "claude" and new_job.model == "claude-sonnet-5-5"


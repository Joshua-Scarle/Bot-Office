"""1.1.4: an owner message to a bot whose turn is parked on a usage limit starts a fresh turn on the bot's
current model; it is never steered into the parked turn, and a released steer uses the bot's current model."""
from test_retries import Scripted, make, run_next
from test_usage_notice import park, rig, steer_into

from botoffice import failures
from botoffice.domain import JobStatus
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
    store.update_bot(bot.id, default_provider="claude", model="claude-sonnet-5-5")
    store.cancel(parked.id)
    queued = [j for j in store.list() if j.id != parked.id]
    assert len(queued) == 1
    assert queued[0].prompt == "hello" and queued[0].model == "claude-sonnet-5-5" and queued[0].provider == "claude"
    assert queued[0].status == JobStatus.QUEUED and queued[0].not_before is None


def test_a_transient_retry_park_still_takes_the_steer(settings):
    # unchanged behaviour (tests/test_steer_default.py): only a usage-limit park refuses the steer
    adapter = Scripted(RunResult("failed", exit_code=1, error="boom 500", failure_kind=failures.PROVIDER_ERROR))
    store, scheduler, bot = make(settings, adapter)
    _, job = scheduler.turns.post_message(bot, "first")
    run_next(store, scheduler)
    result, _ = store.post_steer_explained(bot.id, "more", [])
    assert result and result[1].id == job.id

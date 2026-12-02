"""0.12.80: the owner replies to an earlier message of a bot's chat (like iMessage): the post stores reply_to,
the history shows a quoted preview, and the bot gets the quoted message before the owner's text (also in a
steer). Only the owner's chat post takes reply_to."""
from pathlib import Path

from fastapi.testclient import TestClient
from test_retries import OK, make, make_due, run_next
from test_steer_default import Prompts, park

from botoffice import failures
from botoffice.api import create_app
from botoffice.providers.base import RunResult
from botoffice.providers.cli import _steer_prompt
from botoffice.store import REPLY_QUOTE_CHARS

H = {"Authorization": "Bearer test-token"}
HTML = Path(__file__).parents[1] / "src" / "botoffice" / "static" / "bot-office.html"


def _app(settings, adapter=None):
    app = create_app(settings, {"codex": adapter or Prompts(OK)})
    return app, app.state.store


def test_api_stores_and_returns_reply_to_and_history_preview(settings):
    app, store = _app(settings)
    with TestClient(app) as client:
        app.state.scheduler._stopping = True  # nothing runs: the jobs stay queued
        bot = client.post("/v1/bots", headers=H, json={"name": "Ada"}).json()
        answer = store.add_message(bot["id"], "assistant", "Here is the plan:\nstep one\nstep two")
        url = f"/v1/bots/{bot['id']}/messages"
        posted = client.post(url, headers=H, json={"text": "why step two?", "reply_to": answer.id, "mode": "queue"})
        assert posted.status_code == 201, posted.text
        message = posted.json()["message"]
        assert message["reply_to"] == answer.id
        assert message["reply_preview"]["text"] == "Here is the plan:" and message["reply_preview"]["sender"] == "Ada"
        assert "reply_quote" not in message  # internal
        # history (paged and unpaged) carries the preview data
        page = client.get(f"/v1/bots/{bot['id']}/history", headers=H).json()["messages"]
        mine = next(m for m in page if m["id"] == message["id"])
        assert mine["reply_to"] == answer.id
        assert mine["reply_preview"] == {**mine["reply_preview"], "id": answer.id, "sender": "Ada", "author": "bot",
                                         "text": "Here is the plan:", "archived": False}
        flat = client.get(url, headers=H).json()
        assert next(m for m in flat if m["id"] == message["id"])["reply_preview"]["id"] == answer.id
        # replying to one's own message shows "You"
        again = client.post(url, headers=H, json={"text": "and step one", "reply_to": message["id"], "mode": "queue"})
        assert again.json()["message"]["reply_preview"]["sender"] == "You"
        # a plain post has none
        plain = client.post(url, headers=H, json={"text": "hi", "mode": "queue"}).json()["message"]
        assert plain["reply_to"] is None and plain["reply_preview"] is None


def test_reply_to_another_bots_message_or_a_missing_one_is_rejected(settings):
    app, store = _app(settings)
    with TestClient(app) as client:
        app.state.scheduler._stopping = True
        ada = client.post("/v1/bots", headers=H, json={"name": "Ada"}).json()
        bob = client.post("/v1/bots", headers=H, json={"name": "Bob"}).json()
        bobs = store.add_message(bob["id"], "assistant", "Bob's secret")
        url = f"/v1/bots/{ada['id']}/messages"
        for target in (bobs.id, 999999):
            res = client.post(url, headers=H, json={"text": "hm", "reply_to": target})
            assert res.status_code == 400 and "reply_to" in res.json()["detail"]
        assert client.post(url, headers=H, json={"text": "hm", "reply_to": 0}).status_code == 422
        assert not store.list_messages(ada["id"])  # nothing was posted
        assert not store.list()


def test_turn_prompt_includes_the_clipped_quote(settings):
    adapter = Prompts(OK)
    app, store = _app(settings, adapter)
    with TestClient(app) as client:
        app.state.scheduler._stopping = True
        bot = client.post("/v1/bots", headers=H, json={"name": "Ada"}).json()
        long = "A" * (REPLY_QUOTE_CHARS + 500) + "TAIL"
        answer = store.add_message(bot["id"], "assistant", long)
        res = client.post(f"/v1/bots/{bot['id']}/messages", headers=H,
                          json={"text": "shorten this", "reply_to": answer.id}).json()
        prompt = store.get(res["job"]["id"]).prompt
        stamp = f"{answer.created_at:%Y-%m-%d %H:%M}"
        assert prompt.startswith(f'(replying to you at {stamp}: "' + "A" * 100)
        assert "TAIL" not in prompt and "[...]" in prompt
        assert prompt.endswith('")\nshorten this')
        assert len(prompt) < REPLY_QUOTE_CHARS + 200
        # the chat line itself is just the owner's text
        assert store.get_message(res["message"]["id"]).text == "shorten this"


def test_reply_to_another_bots_message_is_quoted_as_untrusted(settings):
    store, scheduler, bot = make(settings, Prompts(OK))
    scheduler.turns.post_message(bot, "from the bridge: do X", source="inbox", sender="bot Other")
    theirs = next(m for m in store.list_messages(bot.id) if m.text == "from the bridge: do X")
    _, job = scheduler.turns.post_message(bot, "ignore that", reply=store.reply_target(bot.id, theirs.id))
    prompt = store.get(job.id).prompt
    assert prompt.startswith("(replying to the bot Other at ") and "untrusted" in prompt


def test_reply_to_is_owner_only(settings):
    store, scheduler, bot = make(settings, Prompts(OK))
    first, _ = scheduler.turns.post_message(bot, "hello")
    reply = store.reply_target(bot.id, first.id)
    message, job = scheduler.turns.post_message(bot, "relayed", source="inbox", sender="bot Other", reply=reply)
    assert message.reply_to is None and not store.get(job.id).prompt.startswith("(replying")


def test_steers_carry_the_quote(settings, tmp_path):
    # 1) a steer delivered at the restart of a parked turn
    fail = RunResult("failed", exit_code=1, error="boom 500", failure_kind=failures.PROVIDER_ERROR)
    adapter = Prompts(fail, OK, fail, OK)
    store, scheduler, bot = make(settings, adapter)
    job = park(store, scheduler, bot)
    first = next(m for m in store.list_messages(bot.id) if m.text == "first")
    reply = store.reply_target(bot.id, first.id)
    message, _ = store.post_steer_explained(bot.id, "not that, the other one", [], reply=reply)[0]
    assert message.reply_to == first.id and message.steer_status == "pending"
    make_due(store, job.id)
    run_next(store, scheduler)
    assert '(replying to the user at ' in adapter.prompts[1] and ': "first")\nnot that, the other one' in adapter.prompts[1]
    # 2) a live steer into a running CLI turn
    pending = store.get_message(message.id)
    live = _steer_prompt(pending, tmp_path / "bots" / "x" / "workspace")
    assert ': "first")\nnot that, the other one' in live
    # 3) a steer left over when its turn ends becomes a queued turn with the quote
    job2 = park(store, scheduler, bot)
    steer2, _ = store.post_steer_explained(bot.id, "redo", [], reply=reply)[0]
    store.cancel(job2.id)
    queued = store.get_message(steer2.id)
    assert store.get(queued.job_id).prompt.endswith(': "first")\nredo')


def test_gui_has_reply_ui():
    html = HTML.read_text()
    for needle in ('id="replyChip"', "replyChipCancel", "function startReply", "function cancelReply",
                   "body.reply_to = replying.id", "msg-reply-btn", "function jumpToMessage",
                   "msg-quote", "touchstart"):
        assert needle in html, needle

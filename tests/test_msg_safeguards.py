"""0.12.77: smarter bot-message safeguards replace the fixed 3-hop cap (msg_guard)."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from botoffice import msg_guard, needs_you, remote_access
from botoffice.api import create_app
from botoffice.domain import Slot
from botoffice.providers.fake import FakeAdapter

H = {"Authorization": "Bearer test-token"}


def _app(settings, **limits):
    if limits:
        settings = replace(settings, msg_limits=replace(msg_guard.Limits(), **limits))
    app = create_app(settings, {"codex": FakeAdapter()})
    app.state.store.initialize()
    return app, app.state.store


def _send(store, sender, target, text, origin=None, limits=msg_guard.DEFAULT):
    """Past the 10 s pair spacing (kept, tested elsewhere), so one test can send in a row."""
    since = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    return store.enqueue_agent_message(sender, target, text, str(origin.id) if origin else None, since,
                                       (20, 1000), limits=limits)[2]


def _age(store, seconds=15):
    """Move every bot message back past the 10 s pair spacing (for sends through the API)."""
    with store._connect() as db:
        for row in db.execute("SELECT id, created_at FROM agent_messages").fetchall():
            moved = datetime.fromisoformat(row["created_at"]) - timedelta(seconds=seconds)
            db.execute("UPDATE agent_messages SET created_at=? WHERE id=?", (moved.isoformat(), row["id"]))
        for row in db.execute("SELECT pair, held_at FROM message_holds WHERE held_at IS NOT NULL").fetchall():
            moved = datetime.fromisoformat(row["held_at"]) - timedelta(seconds=seconds)
            db.execute("UPDATE message_holds SET held_at=? WHERE pair=?", (moved.isoformat(), row["pair"]))


def _holds(store):
    return [item for item in needs_you.needs_you(store) if item["kind"] == "message_hold"]


def _count(store):
    return len(store.list_agent_messages())


def test_ten_message_real_work_exchange_goes_through(settings):
    _, store = _app(settings)
    a, b = store.create_bot("Chief of Staff", "", "codex", None), store.create_bot("Eng Lead", "", "codex", None)
    store.create("own task", "codex", bot_id=a.id)
    ja = store.claim(Slot.DESKTOP_1, {"codex"})
    store.create("own task", "codex", bot_id=b.id)
    jb = store.claim(Slot.DESKTOP_2, {"codex"})
    exchange = [
        (a, b, ja, "Worker 2 has stalled on the Railway deploy for 40 minutes; can you look?"),
        (b, a, jb, "Looking now. The deploy is waiting on migration 0042."),
        (a, b, ja, "Is 0042 safe to run against production while traffic is live?"),
        (b, a, jb, "Yes: it only adds a nullable column. Running it."),
        (a, b, ja, "Directive from the owner: finish before 3 PM ET and post the release notes."),
        (b, a, jb, "Migration done in 12 s; deploy resumed, build 731 in progress."),
        (a, b, ja, "Thanks. Please share the health check URL once it is green."),
        (b, a, jb, "Green: https://example.invalid/healthz returns ok, error rate 0.1%."),
        (a, b, ja, "Release notes draft is at notes/0731.md; please check the rollback section."),
        (b, a, jb, "Checked; rollback is `railway rollback 730`, added to the notes."),
    ]
    items = [_send(store, s, t, text, origin) for s, t, origin, text in exchange]
    assert _count(store) == 10
    assert max(item["hop"] for item in items) > 3  # hops are counted (telemetry), never a cap
    assert not any(item.get("warning") for item in items)
    assert not _holds(store)


def test_near_identical_loop_is_held_with_a_note_and_one_owner_item(settings):
    app, store = _app(settings)
    a, b = store.create_bot("Alpha", "", "codex", None), store.create_bot("Beta", "", "codex", None)
    client = TestClient(app)

    def post(sender, to, body):
        _age(store)
        return client.post(f"/v1/bots/{sender.id}/message-agent", headers=H, json={"to": to, "body": body})

    assert post(a, "Beta", "Please re-run the nightly export job and confirm it finished.").status_code == 200
    assert post(b, "Alpha", "Please re-run the nightly export job and confirm it finished!").status_code == 200
    held = post(a, "Beta", "please rerun the nightly export job, and confirm it finished")
    assert held.status_code == 429 and "message loop" in held.json()["detail"]
    assert _count(store) == 2  # not delivered
    assert any("not sent" in m.text and "message loop" in m.text for m in store.list_messages(a.id))
    assert post(b, "Alpha", "Please re-run the nightly export job and confirm it finished.").status_code == 429
    items = _holds(store)
    assert len(items) == 1 and items[0]["state"] == "held" and items[0]["held"] == 2
    assert items[0]["actions"] == ["allow_exchange", "dismiss_exchange"]
    assert "Alpha and Beta" in items[0]["ask"] or "Beta and Alpha" in items[0]["ask"]
    # new content in the same exchange still goes through
    assert post(a, "Beta", "Export finished at 02:14 with 3 rows rejected; see export.log.").status_code == 200


def test_acknowledgement_ping_pong_is_held_but_new_content_never_is(settings):
    _, store = _app(settings)
    a, b = store.create_bot("Alpha", "", "codex", None), store.create_bot("Beta", "", "codex", None)
    _send(store, a, b, "Build 412 passed; logs are in /tmp/build-412.log")
    _send(store, b, a, "Thanks!")  # one acknowledgement of real content is fine
    with pytest.raises(msg_guard.MessageHeld, match="ping-pong"):
        _send(store, a, b, "You're welcome 👍")
    assert _count(store) == 2
    # a question, a number, a directive are new content, never ping-pong
    for text in ("Thanks, got it. Can you also check 413?", "ok, deploy 413 next", "Thanks. Now merge the PR."):
        assert not msg_guard.is_ack(text)
    _send(store, a, b, "Thanks, got it. Can you also check 413?")
    assert msg_guard.is_ack("Ok, got it, thank you!") and msg_guard.is_ack("Sounds good 👍")
    assert len(_holds(store)) == 1


def test_burst_warns_first_then_holds_over_the_hard_budget(settings):
    limits = replace(msg_guard.Limits(), pair_soft=3, pair_hard=5)
    _, store = _app(settings)
    a, b = store.create_bot("Alpha", "", "codex", None), store.create_bot("Beta", "", "codex", None)
    texts = ["Caches rebuilt on host-7 in 41 s.", "Which region goes next, us-east or eu-west?",
             "eu-west next; the owner wants it before noon.", "Migration 0042 applied to eu-west (12 s).",
             "Smoke tests: 118 passed, 2 skipped, none failed."]
    sent = [_send(store, a if i % 2 == 0 else b, b if i % 2 == 0 else a, text, limits=limits)
            for i, text in enumerate(texts)]
    assert [bool(item.get("warning")) for item in sent] == [False, False, False, True, True]
    assert "usage warning" in sent[3]["warning"] and "hold at 5" in sent[3]["warning"]
    warned = _holds(store)
    assert len(warned) == 1 and warned[0]["state"] == "warned" and warned[0]["actions"] == ["allow_exchange", "dismiss_exchange"]
    with pytest.raises(msg_guard.MessageHeld, match="runaway usage hold: 6 messages between these two bots"):
        _send(store, a, b, "Rollout finished; dashboards attached in report.pdf", limits=limits)
    assert _count(store) == 5
    held = _holds(store)  # the same exchange's item became a hold: still one item
    assert len(held) == 1 and held[0]["state"] == "held" and held[0]["id"] != warned[0]["id"]


def test_sender_and_woken_turn_budgets(settings):
    limits = replace(msg_guard.Limits(), turns_soft=2, turns_hard=3)
    _, store = _app(settings)
    a = store.create_bot("Alpha", "", "codex", None)
    others = [store.create_bot(f"Bot{i}", "", "codex", None) for i in range(4)]
    items = [_send(store, a, other, f"Please review change {i} in repo {i}", limits=limits)
             for i, other in enumerate(others[:3])]
    assert "turns woken by your messages" in items[2]["warning"]
    with pytest.raises(msg_guard.MessageHeld, match="4 turns woken"):
        _send(store, a, others[3], "Please review change 4", limits=limits)


def test_owner_allow_clears_the_hold_and_bots_or_relays_cannot(settings, monkeypatch):
    app, store = _app(settings, pair_soft=1, pair_hard=2)
    limits = replace(msg_guard.Limits(), pair_soft=1, pair_hard=2)
    a, b = store.create_bot("Alpha", "", "codex", None), store.create_bot("Beta", "", "codex", None)
    _send(store, a, b, "First result: 12 rows", limits=limits)
    _send(store, b, a, "Second result: 40 rows", limits=limits)
    with pytest.raises(msg_guard.MessageHeld):
        _send(store, a, b, "Third result: 77 rows", limits=limits)
    pair = _holds(store)[0]["pair"]
    client = TestClient(app)
    path = f"/v1/message-holds/{pair}/allow"
    # a bot (its job's agent token) cannot clear it
    store.create("own task", "codex", bot_id=a.id)
    job = store.claim(Slot.DESKTOP_1, {"codex"})
    bot_header = {"Authorization": "Bearer " + store.issue_agent_token(job)}
    assert client.post(path, headers=bot_header).status_code == 401
    assert client.post(path).status_code == 401
    # a relay (remote client service token) cannot: off its route allowlist, and refused again in the route
    assert not remote_access.route_allowed("POST", path)

    class Relay:
        role = remote_access.ROLE_CLIENT

    class Context:
        @staticmethod
        def get():
            return Relay()

    with monkeypatch.context() as patch:
        patch.setattr(remote_access, "current_remote_identity", Context)
        assert client.post(path).status_code == 403
    assert len(_holds(store)) == 1
    # the owner (master token) can
    assert client.post("/v1/message-holds/not-a-pair/allow", headers=H).status_code == 400
    allowed = client.post(path, headers=H)
    assert allowed.status_code == 200 and allowed.json()["allowed"] == pair
    assert not _holds(store)
    item = _send(store, a, b, "Third result: 77 rows", limits=limits)  # over the hard line, allowed (x3)
    assert "hold at 6" in item["warning"] and not _holds(store)  # warned while allowed: recorded, not shown


def test_settings_from_env(monkeypatch):
    from botoffice.config import Settings
    monkeypatch.setenv("BOT_OFFICE_MSG_PAIR_HARD", "120")
    monkeypatch.setenv("BOT_OFFICE_MSG_ALLOW_HOURS", "2.5")
    limits = Settings.from_env().msg_limits
    assert limits.pair_hard == 120 and limits.allow_hours == 2.5 and limits.pair_soft == msg_guard.DEFAULT.pair_soft
    monkeypatch.setenv("BOT_OFFICE_MSG_PAIR_SOFT", "500")
    with pytest.raises(ValueError, match="BOT_OFFICE_MSG_"):
        Settings.from_env()


# ---- 0.12.77 review fixes ----

def _bots(store, *names):
    return [store.create_bot(name, "", "codex", None) for name in names]


def test_loop_through_three_bots_is_held_but_a_relay_and_a_broadcast_pass(settings):
    _, store = _app(settings)
    a, b, c, d, e = _bots(store, "Alpha", "Beta", "Gamma", "Delta", "Echo")
    text = "Please re-run the nightly export and report back when it is done."
    _send(store, a, b, text)
    _send(store, b, c, "Fwd: " + text)   # a relay passes
    _send(store, c, a, "Fwd: " + text)
    _send(store, a, b, text + " Thanks")  # A sends it round again (one received, one sent): still passes
    with pytest.raises(msg_guard.MessageHeld, match="going round several bots"):
        _send(store, b, c, "Fwd: " + text)  # B's second forward of the same text
    # one announcement to many bots is not a loop (nothing received)
    note = "Heads-up: the deploy freeze starts tonight; hold merges until the owner lifts it."
    for other in (b, c, d, e):
        _send(store, a, other, note)


def test_reworded_loop_warns_then_holds_on_thread_length(settings):
    limits = replace(msg_guard.Limits(), thread_soft=2, thread_hard=4)  # hops are round trips
    _, store = _app(settings)
    a, b = _bots(store, "Alpha", "Beta")
    store.create("own task", "codex", bot_id=a.id)
    ja = store.claim(Slot.DESKTOP_1, {"codex"})
    store.create("own task", "codex", bot_id=b.id)
    jb = store.claim(Slot.DESKTOP_2, {"codex"})
    lines = ["Could you take another look at the export?", "I think you should check the export again.",
             "Maybe you could have a look at that export?", "Perhaps the export needs your review once more.",
             "Would you mind reviewing the export again?", "The export probably wants another pass from you.",
             "Have a further look at the export please.", "It would help if you re-checked the export.",
             "Can you go over the export one more time?", "Please examine the export again when you can."]
    hops, warnings = [], []
    with pytest.raises(msg_guard.MessageHeld, match="bot-to-bot thread"):
        for i, line in enumerate(lines):
            sender, target, origin = (a, b, ja) if i % 2 == 0 else (b, a, jb)
            item = _send(store, sender, target, line, origin, limits=limits)
            hops.append(item["hop"])
            warnings.append(item.get("warning") or "")
    assert max(hops) == limits.thread_hard and hops == sorted(hops)
    assert any("bot-to-bot thread" in w for w in warnings)
    assert _holds(store)[0]["state"] == "held"


def test_templated_results_pass_but_the_same_line_over_and_over_does_not(settings):
    _, store = _app(settings)
    a, b = _bots(store, "Runner", "Lead")
    for n in range(12):
        item = _send(store, a, b, f"Job {100 + n} finished OK in {7 + n} s; log at logs/job-{100 + n}.log "
                                  f"(run 3f2a9c{n:02d})")
        assert not item.get("warning")
    _send(store, b, a, "Job 100 finished OK in 7 s; log at logs/job-100.log (run 3f2a9c00)")  # quoting one back
    for _ in range(4):
        _send(store, a, b, "Still waiting on the GPU queue.")
    with pytest.raises(msg_guard.MessageHeld, match="your last 4 messages"):
        _send(store, a, b, "Still waiting on the GPU queue!")
    assert _count(store) == 17


def test_confirm_and_directives_after_an_ack_are_content(settings):
    _, store = _app(settings)
    a, b = _bots(store, "Alpha", "Beta")
    _send(store, a, b, "Confirm")
    _send(store, b, a, "Confirmed")
    _send(store, a, b, "ok")
    _send(store, b, a, "Do it")
    _send(store, a, b, "Thanks")
    _send(store, b, a, "Update")
    for text in ("Confirm", "Confirmed", "Do it", "Update", "Yes", "No", "Right", "Will do", "Here", "Help",
                 "Back"):
        assert not msg_guard.is_ack(text), text
    for text in ("Thanks!", "Thank you", "OK", "okay", "Got it", "Noted.", "ack", "Roger", "👍", "Thanks again 🙏",
                 "Gracias", "de nada", "Merci", "Danke", "Got it, thanks!"):
        assert msg_guard.is_ack(text), text
    assert _count(store) == 6 and not _holds(store)


def test_allow_keeps_a_raised_hard_budget_and_records_warnings(settings):
    _, store = _app(settings)
    limits = replace(msg_guard.Limits(), pair_soft=1, pair_hard=2, allow_factor=3)
    a, b = _bots(store, "Alpha", "Beta")
    _send(store, a, b, "Result A: 12 rows", limits=limits)
    _send(store, b, a, "Result B: 40 rows", limits=limits)
    with pytest.raises(msg_guard.MessageHeld):
        _send(store, a, b, "Result C: 77 rows", limits=limits)
    pair = _holds(store)[0]["pair"]
    assert store.allow_message_exchange(pair, limits)
    same = "Please re-run the export and confirm."
    for i in range(4):  # messages 3..6 of the window pass (hard line 2 x 3); loop holds are skipped
        item = _send(store, a if i % 2 == 0 else b, b if i % 2 == 0 else a, same, limits=limits)
        assert "hold at 6" in item["warning"]
    assert not _holds(store)  # warnings while allowed are recorded but not shown
    with store._connect() as db:
        assert db.execute("SELECT messages FROM message_holds WHERE pair=?", (pair,)).fetchone()[0] == 4
    with pytest.raises(msg_guard.MessageHeld, match="hold line 6"):
        _send(store, a, b, "Result D: 91 rows", limits=limits)
    held = _holds(store)
    assert len(held) == 1 and held[0]["state"] == "held" and held[0]["notify"]


def test_dismiss_hides_the_item_without_allowing(settings, monkeypatch):
    app, store = _app(settings, pair_soft=1, pair_hard=3)
    limits = replace(msg_guard.Limits(), pair_soft=1, pair_hard=3)
    a, b = _bots(store, "Alpha", "Beta")
    _send(store, a, b, "Result A: 12 rows", limits=limits)
    _send(store, b, a, "Result B: 40 rows", limits=limits)
    warned = _holds(store)
    assert len(warned) == 1 and warned[0]["state"] == "warned" and warned[0]["notify"] is False  # shows only
    client = TestClient(app)
    path = f"/v1/message-holds/{warned[0]['pair']}/dismiss"
    assert client.post(path).status_code == 401

    class Relay:
        role = remote_access.ROLE_CLIENT

    class Context:
        @staticmethod
        def get():
            return Relay()

    with monkeypatch.context() as patch:
        patch.setattr(remote_access, "current_remote_identity", Context)
        assert client.post(path).status_code == 403
    assert client.post(path, headers=H).status_code == 200
    assert not _holds(store)
    _send(store, a, b, "Result C: 77 rows", limits=limits)  # still warned, still dismissed
    assert not _holds(store)
    with pytest.raises(msg_guard.MessageHeld):  # nothing was lifted
        _send(store, b, a, "Result D: 91 rows", limits=limits)
    held = _holds(store)  # worse than what was dismissed: shows again, and notifies
    assert len(held) == 1 and held[0]["state"] == "held" and held[0]["notify"] is True
    assert client.post("/v1/message-holds/" + "0" * 36 + ":" + "1" * 36 + "/dismiss", headers=H).status_code == 404


def test_held_retries_count_in_spacing_and_write_one_chat_line_a_minute(settings):
    app, store = _app(settings)
    a, b = _bots(store, "Alpha", "Beta")
    client = TestClient(app)

    def post(body):
        return client.post(f"/v1/bots/{a.id}/message-agent", headers=H, json={"to": "Beta", "body": body})

    assert post("Build 412 passed; logs in build-412.log").status_code == 200
    _age(store)
    assert client.post(f"/v1/bots/{b.id}/message-agent", headers=H, json={"to": "Alpha", "body": "Thanks!"}).status_code == 200
    _age(store)
    assert "ping-pong" in post("You're welcome 👍").json()["detail"]
    retry = post("Build 413 passed too.")  # within 10 s of the held attempt
    assert retry.status_code == 429 and "rate limit" in retry.json()["detail"]
    _age(store)
    assert post("You're welcome 👍").status_code == 429
    lines = [m.text for m in store.list_messages(a.id) if "not sent" in m.text]
    assert len(lines) == 1 and "ping-pong" in lines[0]


def test_message_holds_table_is_made_by_the_store_migration(settings):
    _, store = _app(settings)
    with store._connect() as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(message_holds)")}
    assert {"pair", "state", "allowed_until", "dismissed", "held_from", "held_at"} <= columns
    assert not hasattr(msg_guard, "ensure")
    assert _holds(store) == []

"""Dec 4 2026 owner policy: a sub-bot's question goes to its lead as a bot message, not to the owner's board."""
import io
import json
from contextlib import closing
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from botoffice import ask, ask_route, stall_sweep
from botoffice.api import create_app
from botoffice.providers.fake import FakeAdapter
from botoffice.store import now

PAYLOAD = {"prompt": "Which split?", "header": "Split",
           "options": [{"label": "Lab-held-out (Recommended)", "description": "stricter"},
                       {"label": "Random", "description": "faster"}]}


@pytest.fixture
def office(settings):
    app = create_app(settings, {"codex": FakeAdapter()})
    with TestClient(app) as client:
        store = app.state.store
        (settings.data_dir / "PAUSE").write_text("tests\n")  # nothing runs; hand-made jobs stay as they are

        def turn(bot, source="routine"):
            job = store.create("work", "codex", bot_id=bot.id, source=source)
            with closing(store._connect()) as db:
                db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(job.id),))
            return job, {"Authorization": "Bearer " + store.issue_agent_token(job)}

        yield client, store, turn


def bot(store, name):
    return store.create_bot(name, "", "codex", None)


def cards(store, b):
    return [m.question for m in store.list_messages(b.id) if m.question]


def asked(client, auth, payload=PAYLOAD, **extra):
    return client.post("/v1/agent/ask", headers=auth, json={**payload, **extra})


def assert_routed(client, store, worker, lead, auth):
    response = asked(client, auth)
    assert response.status_code == 201, response.text
    item = response.json()
    assert item["status"] == "routed" and item["routed_to"] == lead.name
    assert not cards(store, worker)  # no owner card
    message = store.get_agent_message(item["id"])
    assert message["from_bot"] == str(worker.id) and message["to_bot"] == str(lead.id)
    body = message["body"]
    assert body.startswith(ask_route.HEAD) and "Which split?" in body and "Random: faster" in body
    assert "Recommended: Lab-held-out (Recommended)" in body and body.endswith(ask_route.TAIL)
    job = store.get(UUID(message["job_id"]))
    assert job.bot_id == lead.id and job.source == "inbox"  # the lead is woken through its inbox
    return item


def test_sub_bot_by_name_prefix_routes_to_lead(office):
    client, store, turn = office
    lead = bot(store, "MS Lead (BO)")
    worker = bot(store, "MS Data Pipeline Engineer (BO)")
    _job, auth = turn(worker)
    assert_routed(client, store, worker, lead, auth)
    assert not cards(store, lead)


def test_explicit_leads_entry_routes(office):
    client, store, turn = office
    lead = bot(store, "Research Head")
    worker = bot(store, "Helper W3")
    stall_sweep.update(store, leads={"Helper W3": "Research Head"})
    _job, auth = turn(worker)
    assert_routed(client, store, worker, lead, auth)


def test_lead_and_default_only_bot_get_a_card(office):
    client, store, turn = office
    lead = bot(store, "MS Lead (BO)")
    chief = bot(store, "Chief of Staff")
    loner = bot(store, "Loner")
    stall_sweep.update(store, leads={"*": "Chief of Staff"})
    for asker in (lead, loner, chief):
        _job, auth = turn(asker)
        response = asked(client, auth, blocking=False)
        assert response.status_code == 201 and response.json()["status"] == "open"
        assert len(cards(store, asker)) == 1
    assert not store.list_agent_messages()


def test_owner_started_turn_gets_a_card(office):
    client, store, turn = office
    bot(store, "MS Lead (BO)")
    worker = bot(store, "MS Data Pipeline Engineer (BO)")
    _job, auth = turn(worker, source="chat")  # the owner is talking to this bot right now
    response = asked(client, auth, blocking=False)
    assert response.json()["status"] == "open" and len(cards(store, worker)) == 1
    assert not store.list_agent_messages()


def park(store, lead, section):
    if section == "excluded":
        stall_sweep.update(store, exclude=[lead.name])
        return
    with closing(store._connect()) as db:
        db.execute("INSERT OR IGNORE INTO bot_sections (id,name,position,collapsed,created_at) "
                   "VALUES (?,?,9,0,?)", (section, section, now().isoformat()))
        db.execute("DELETE FROM bot_section_members WHERE bot_id=?", (str(lead.id),))
        db.execute("INSERT INTO bot_section_members (bot_id,section_id,position) VALUES (?,?,0)",
                   (str(lead.id), section))


@pytest.mark.parametrize("path", ["api", "scheduler"])
@pytest.mark.parametrize("section", ["Retired", "Hidden", "excluded"])
def test_retired_hidden_or_excluded_lead_falls_back_to_card(office, section, path):
    client, store, turn = office
    lead = bot(store, "MS Lead (BO)")
    worker = bot(store, "MS Data Pipeline Engineer (BO)")
    park(store, lead, section)
    job, auth = turn(worker)
    if path == "api":
        response = asked(client, auth, blocking=False)
        assert response.json()["status"] == "open"
    else:
        client.app.state.scheduler._ask_card(job, PAYLOAD)
    assert len(cards(store, worker)) == 1
    assert not store.list_agent_messages()


def refuse_sends(monkeypatch, client):
    from botoffice.turns import MessageHeldError

    def held(*_args, **_kwargs):
        raise MessageHeldError("held: same pair within 10 seconds")

    monkeypatch.setattr(client.app.state.scheduler.turns, "post_agent_message", held)


def test_send_failure_on_api_path_makes_a_card(office, monkeypatch):
    client, store, turn = office
    lead = bot(store, "MS Lead (BO)")
    worker = bot(store, "MS Data Pipeline Engineer (BO)")
    _job, auth = turn(worker)
    refuse_sends(monkeypatch, client)
    response = asked(client, auth, blocking=False)
    assert response.status_code == 201, response.text
    item = response.json()
    assert item["status"] == "open" and lead.name in item["route_error"] and "held" in item["route_error"]
    assert len(cards(store, worker)) == 1  # the question is not lost


def test_send_failure_on_scheduler_path_makes_a_card(office, monkeypatch):
    client, store, turn = office
    bot(store, "MS Lead (BO)")
    worker = bot(store, "MS Data Pipeline Engineer (BO)")
    job, _auth = turn(worker)
    refuse_sends(monkeypatch, client)
    client.app.state.scheduler._ask_card(job, PAYLOAD)
    assert len(cards(store, worker)) == 1


def test_scheduler_path_does_not_swallow_other_errors(office, monkeypatch):
    client, store, turn = office
    bot(store, "MS Lead (BO)")
    worker = bot(store, "MS Data Pipeline Engineer (BO)")
    job, _auth = turn(worker)

    def boom(*_args, **_kwargs):
        raise RuntimeError("after the send")

    monkeypatch.setattr(ask_route, "route", boom)
    with pytest.raises(RuntimeError):
        client.app.state.scheduler._ask_card(job, PAYLOAD)
    assert not cards(store, worker)  # no duplicate card


@pytest.mark.parametrize("asker", ["MS Lead (BO)", "Chief of Staff", "Head of DevOps (Web) (BO)"])
def test_lead_bot_with_explicit_leads_entry_keeps_its_card(office, asker):
    client, store, turn = office
    boss = bot(store, "Owner Desk")
    lead = bot(store, asker)
    stall_sweep.update(store, leads={asker: "Owner Desk"})
    _job, auth = turn(lead)
    response = asked(client, auth, blocking=False)
    assert response.json()["status"] == "open" and len(cards(store, lead)) == 1
    assert not cards(store, boss) and not store.list_agent_messages()


def test_mutual_leads_get_a_card(office):
    client, store, turn = office
    a = bot(store, "Helper A")
    b = bot(store, "Helper B")
    stall_sweep.update(store, leads={"Helper A": "Helper B", "Helper B": "Helper A"})
    for asker in (a, b):
        _job, auth = turn(asker)
        response = asked(client, auth, blocking=False)
        assert response.json()["status"] == "open" and len(cards(store, asker)) == 1
    assert not store.list_agent_messages()


def test_name_prefix_collision_does_not_route(office):
    client, store, turn = office
    bot(store, "MS Lead (BO)")
    other = bot(store, "MSX Worker (BO)")  # "MSX" is not "MS": no "MSX Lead (BO)", so no lead
    _job, auth = turn(other)
    response = asked(client, auth, blocking=False)
    assert response.json()["status"] == "open" and len(cards(store, other)) == 1
    assert not store.list_agent_messages()


@pytest.mark.parametrize("blocking", [True, False])
def test_blocking_flag_sets_context_ok(office, monkeypatch, blocking):
    client, store, turn = office
    bot(store, "MS Lead (BO)")
    worker = bot(store, "MS Data Pipeline Engineer (BO)")
    _job, auth = turn(worker)
    turns = client.app.state.scheduler.turns
    real, seen = turns.post_agent_message, []

    def spy(*args, **kwargs):
        seen.append(kwargs["context_ok"])
        return real(*args, **kwargs)

    monkeypatch.setattr(turns, "post_agent_message", spy)
    assert asked(client, auth, blocking=blocking).json()["status"] == "routed"
    assert seen == [not blocking]


def test_lead_of_unchanged_and_direct_lead(office):
    _client, store, _turn = office
    lead = bot(store, "MS Lead (BO)")
    chief = bot(store, "Chief of Staff")
    stall_sweep.update(store, leads={"*": "Chief of Staff"})
    with closing(store._connect()) as db:
        cfg = stall_sweep._config_db(db)
        row = db.execute("SELECT * FROM bots WHERE id=?", (str(lead.id),)).fetchone()
        assert stall_sweep.direct_lead_of(db, row, cfg) is None
        assert stall_sweep.lead_of(db, row, cfg)["id"] == str(chief.id)  # the "*" default still applies there


def helper_env(monkeypatch, client, worker, auth):
    monkeypatch.setenv("BOT_OFFICE_AGENT_TOKEN", auth["Authorization"].split()[1])
    monkeypatch.setenv("BOT_OFFICE_API_URL", "http://testserver")
    monkeypatch.setenv("BOT_OFFICE_BOT_ID", str(worker.id))
    calls = []

    def urlopen(request, timeout):
        calls.append(request.full_url)
        response = client.request(request.get_method(), request.full_url, headers=dict(request.header_items()),
                                  content=request.data)
        assert response.status_code in (200, 201), response.text
        return io.BytesIO(response.content)

    monkeypatch.setattr(ask.urllib.request, "urlopen", urlopen)
    return calls


def test_helper_prints_routed_line_and_does_not_poll(office, monkeypatch, capsys):
    client, store, turn = office
    lead = bot(store, "MS Lead (BO)")
    worker = bot(store, "MS Data Pipeline Engineer (BO)")
    _job, auth = turn(worker)
    calls = helper_env(monkeypatch, client, worker, auth)
    assert ask.main([json.dumps(PAYLOAD)]) == 0  # blocking mode returns at once
    out = capsys.readouterr().out.strip()
    assert out.startswith(f"Routed to your lead {lead.name} (message ") and "waiting_on_bot" in out
    assert len(out.splitlines()) == 1 and calls == [  # no polling
        "http://testserver/v1/agent/ask"]
    assert not cards(store, worker)


def test_ask_fence_from_sub_bot_routes(office):
    client, store, turn = office
    lead = bot(store, "MS Lead (BO)")
    worker = bot(store, "MS Data Pipeline Engineer (BO)")
    job, _auth = turn(worker)
    client.app.state.scheduler._ask_card(job, PAYLOAD)
    assert not cards(store, worker)
    sent = [m for m in store.list_agent_messages() if m["to_bot"] == str(lead.id)]
    assert len(sent) == 1 and sent[0]["from_bot"] == str(worker.id)


def test_helper_no_wait_keeps_json(office, monkeypatch, capsys):
    client, store, turn = office
    lead = bot(store, "MS Lead (BO)")
    worker = bot(store, "MS Data Pipeline Engineer (BO)")
    _job, auth = turn(worker)
    helper_env(monkeypatch, client, worker, auth)
    assert ask.main(["--no-wait", json.dumps(PAYLOAD)]) == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["routed"] is True and out["routed_to"] == lead.name and out["id"]
    assert captured.err.startswith(f"Routed to your lead {lead.name}")

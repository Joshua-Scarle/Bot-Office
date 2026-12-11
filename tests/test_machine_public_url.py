"""1.0.9 device companion port: the public URL (Caddy + passkey host) lets only the companion's two endpoints
through without a sign-in; computer cards stay outside YOLO, batches, re-asks and remote approval; the bot
rule is in SELF.md; the agent reads its TOML on Python 3.10."""
import hashlib
import io
import json
import sys
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from botoffice import approval_batch, machines, passkey, workspace
from botoffice import remote_access as ra
from botoffice.api import create_app
from botoffice.rules import RuleError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent" / "src"))
from botoffice_agent import _toml  # noqa: E402

HOST = "office.example.test"


def remote(**extra):
    return {"host": HOST, "x-forwarded-for": "203.0.113.9", **extra}


@pytest.fixture
def public(settings, tmp_path, monkeypatch):
    monkeypatch.setenv(passkey.HOST_ENV, HOST)
    cfg = tmp_path / "remote_access.json"
    monkeypatch.setenv(ra.CONFIG_ENV, str(cfg))
    cfg.write_text(json.dumps({"enabled": True, "hostnames": [HOST]}))
    monkeypatch.setattr(machines, "_request_times", {})
    app = create_app(settings=settings)
    with TestClient(app) as c:
        c.app_state = app.state
        yield c


def test_pairing_works_through_the_public_url_without_a_sign_in(public):
    store = public.app_state.store
    code = machines.create_code(store, "laptop")["code"]
    r = public.post("/v1/machines/pair", headers=remote(), json={"code": code, "hostname": "joshua-s-Laptop",
                                                                  "os": "Linux 6", "version": "0.3.0"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending" and r.json()["token"].startswith("bom_")
    # a wrong code is just a refusal (rate limited), never a sign-in page
    r = public.post("/v1/machines/pair", headers=remote(), json={"code": "AAAA-BBBB"})
    assert r.status_code in (400, 403, 404, 409, 410) and "remote access" not in r.text, r.text


def test_only_the_device_paths_pass(public):
    # every other path still needs the owner's sign-in
    r = public.get("/v1/machines", headers=remote(), follow_redirects=False)
    assert r.status_code in (303, 401, 403)
    r = public.post("/v1/machines/pairing-codes", headers=remote(), json={"name": "x"}, follow_redirects=False)
    assert r.status_code in (303, 401, 403)
    r = public.get("/v1/machines/pair", headers=remote(), follow_redirects=False)
    assert r.status_code in (303, 401, 403)
    # a browser (Origin) never reaches the device endpoints
    r = public.post("/v1/machines/pair", headers=remote(origin=f"https://{HOST}"), json={"code": "x"})
    assert r.status_code == 403
    with pytest.raises(WebSocketDisconnect):
        with public.websocket_connect("/v1/machines/ws", headers=remote(origin=f"https://{HOST}")) as ws:
            ws.receive_text()


def test_the_device_socket_needs_an_active_token(public):
    store = public.app_state.store
    with pytest.raises(WebSocketDisconnect) as info:
        with public.websocket_connect("/v1/machines/ws", headers=remote(authorization="Bearer bom_nope")) as ws:
            ws.receive_text()
    assert info.value.code == 4401 or info.value.code >= 4000
    code = machines.create_code(store, "laptop")["code"]
    reply = machines.redeem(store, code, "lap", "Linux", "0.3.0")
    machines.activate(store, reply["machine_id"], reply["fingerprint"])
    with public.websocket_connect("/v1/machines/ws", headers=remote(authorization="Bearer " + reply["token"])) as ws:
        ws.send_text(json.dumps({"type": "hello", "version": "0.3.0", "os": "Linux", "hostname": "lap",
                                 "caps": sorted(__import__("botoffice.machine_hub", fromlist=["x"]).REQUIRED_CAPS)}))
        welcome = json.loads(ws.receive_text())
        assert welcome["type"] == "welcome" and welcome["machine_id"] == reply["machine_id"]


def _pending_card(store):
    bot = store.create_bot("Ada", "", "codex", None)
    job = store.create("work", "codex", bot_id=bot.id, source="chat")
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(job.id),))
    job = store.get(job.id)
    code = machines.create_code(store, "laptop")["code"]
    reply = machines.redeem(store, code, "lap", "Linux", "0.3.0")
    machine = machines.activate(store, reply["machine_id"], reply["fingerprint"])
    # 1.1.18: the only computer card left is a delete/overwrite action under the owner's chat lease
    from botoffice import machine_consent
    machine_consent.ask(store, job, machine, "tidy the build folder on the laptop for this job")
    message = store.add_message(bot.id, "user", "yes", job_id=job.id)
    assert machine_consent.on_owner_message(store, str(bot.id), message.id, "yes", str(job.id),
                                           interactive=True)["grant_id"]
    item = machines.record_request(store, job, machine, "run", {"argv": ["rm", "old.log"], "sh": None, "cwd": "/home/u",
                                                                "timeout": 30})
    assert item["status"] == "pending"
    return bot, job, item


def test_generic_approval_paths_never_decide_a_computer_card(public):
    store = public.app_state.store
    rules = public.app_state.rules if hasattr(public.app_state, "rules") else None
    bot, job, item = _pending_card(store)
    store.set_meta("approval_mode", "yolo")
    from botoffice.rules import Rules
    rules = rules or Rules(store)
    with pytest.raises(RuleError):
        rules.approve(item["approval_id"])
    with pytest.raises(RuleError):
        rules.approve(item["approval_id"], remote="sheets")
    with pytest.raises(RuleError):
        rules.mark_approved(item["approval_id"])
    with pytest.raises(approval_batch.BatchError):
        approval_batch.reask(rules, job, item["approval_id"], "please")
    with closing(store._connect()) as db:
        row = dict(db.execute("SELECT * FROM approvals WHERE id=?", (item["approval_id"],)).fetchone())
        with pytest.raises(approval_batch.BatchError):
            approval_batch._check_open(db, row)
        assert row["status"] == "pending"
    assert machines.get_request(store, item["id"])["status"] == "pending"


def test_self_md_carries_the_laptop_rule(public):
    store = public.app_state.store
    bot = store.create_bot("Ada", "", "codex", None)
    job = store.create("work", "codex", bot_id=bot.id, source="chat")
    text = workspace.build_self(bot, job)
    assert "Owner's laptop:" in text and "genuinely needs something there" in text and "never to browse" in text
    assert "machine ask --reason" in text and "Only Joshua's own reply in this chat is approval" in text
    assert "do not ask again in other words in this job" in text and "still needs his card" in text


def test_toml_fallback_reads_the_agent_files():
    data = _toml.loads('server = "https://office.example.test"  # public URL\n'
                       "sandbox = 'on'\nconfirm_timeout = 120\n"
                       'paths = ["~/Private",\n  "~/.aws", # cloud keys\n]\n'
                       "commands = ['\\bgit\\s+push\\b', '#not a comment']\n")
    assert data == {"server": "https://office.example.test", "sandbox": "on", "confirm_timeout": 120,
                    "paths": ["~/Private", "~/.aws"], "commands": ["\\bgit\\s+push\\b", "#not a comment"]}
    assert _toml.load(io.BytesIO(b'token_store = "file"\n')) == {"token_store": "file"}
    for bad in ("[table]\n", "a = 1\na = 2\n", "a = 1.5\n", "a = [1, 2]\n", "a = [\"x\"\n"):
        with pytest.raises(_toml.TOMLDecodeError):
            _toml.loads(bad)
    assert hashlib  # noqa: B018


def test_pair_is_rate_limited_per_client_and_junk_does_not_block_the_owner(public):
    store = public.app_state.store
    code = machines.create_code(store, "laptop")["code"]
    statuses = [public.post("/v1/machines/pair", headers=remote(**{"x-forwarded-for": "198.51.100.1"}),
                            json={"code": "ZZZZ-ZZZZ"}).status_code for _ in range(machines.PAIR_RATE_PER_IP[0] + 2)]
    assert statuses[-1] == 429 and statuses[0] == 403
    # another client (the owner's laptop) still pairs with the live code
    r = public.post("/v1/machines/pair", headers=remote(**{"x-forwarded-for": "198.51.100.2"}),
                    json={"code": code, "hostname": "lap", "os": "Linux", "version": "0.3.0"})
    assert r.status_code == 200, r.text

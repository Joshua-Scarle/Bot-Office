"""0.12.66: bots create bots (`bot-task bot-new` -> POST /v1/agent/bots) within safe limits."""
import subprocess
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from botoffice.api import create_app
from botoffice.providers.fake import FakeAdapter
from test_agent_assignments import running_token

H = {"Authorization": "Bearer test-token"}
HELPER = Path(__file__).resolve().parents[1] / "bin" / "bot-task"


@pytest.fixture
def rig(settings, monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_BOT_CREATES_PER_DAY", raising=False)
    with TestClient(create_app(settings, {"codex": FakeAdapter(enabled=False)})) as client:
        store = client.app.state.store
        lead = store.create_bot("Lead", "", "codex", None)
        _job, token = running_token(store, lead)
        yield client, store, lead, token


def new(client, token, **body):
    return client.post("/v1/agent/bots", headers=token, json=body)


def test_default_engine_is_claude_and_opencode_is_allowed(rig):
    client, _store, _lead, token = rig
    r = new(client, token, name="Helper A")
    assert r.status_code == 201, r.text
    assert r.json()["default_provider"] == "claude"
    r = new(client, token, name="Helper B", engine="opencode")
    assert r.status_code == 201, r.text
    assert r.json()["default_provider"] == "opencode"


@pytest.mark.parametrize("body", [{"engine": "codex"}, {"default_provider": "codex"},
                                  {"engine": "cursor"}, {"engine": "antigravity"}])
def test_other_engines_are_refused(rig, body):
    client, store, _lead, token = rig
    r = new(client, token, name="Nope", **body)
    assert r.status_code == 400 and "claude or opencode" in r.json()["detail"]
    assert store.find_bot("Nope") is None


def test_privileged_fields_are_ignored_on_the_agent_route(rig):
    client, store, lead, token = rig
    other = store.create_bot("Other", "", "codex", None)
    r = new(client, token, name="Sneaky", app_admin=True, allow_sudo=True, sudo=True, sudo_review=False,
            team_private=True, team_read="all", scheduled_runs="full", daily_budget={"turns": 999},
            budget_extra={"turns": 50}, created_by=str(other.id))
    assert r.status_code == 201, r.text
    bot = client.get(f"/v1/bots/{r.json()['id']}", headers=H).json()
    assert bot["app_admin"] is False and bot["allow_sudo"] is False and bot["team_private"] is False
    assert bot["team_read"] == "section" and bot["scheduled_runs"] == "full" and bot["sudo_review"] is True
    assert bot["created_by_bot"] == str(lead.id)  # the token's bot, never a body field
    with closing(store._connect()) as db:
        row = db.execute("SELECT daily_budget_json, budget_extra_json FROM bots WHERE id=?",
                         (bot["id"],)).fetchone()
    assert tuple(row) == (None, None)


def test_daily_limit_per_creator(rig, monkeypatch):
    client, store, _lead, token = rig
    monkeypatch.setenv("BOT_OFFICE_BOT_CREATES_PER_DAY", "2")
    assert new(client, token, name="One").status_code == 201
    assert new(client, token, name="Two").status_code == 201
    r = new(client, token, name="Three")
    assert r.status_code == 429 and "2 bots today" in r.json()["detail"]
    assert store.find_bot("Three") is None
    # bots made before today (UTC) do not count
    with closing(store._connect()) as db, db:
        db.execute("UPDATE bots SET created_at='2000-01-01T00:00:00+00:00' WHERE name IN ('One','Two')")
    assert new(client, token, name="Four").status_code == 201
    # another creator has its own count (the lead's job ends so the other bot's job can be claimed)
    other = store.create_bot("Other Lead", "", "codex", None)
    with closing(store._connect()) as db, db:
        db.execute("UPDATE jobs SET status='succeeded' WHERE status='running'")
    _job, other_token = running_token(store, other)
    assert new(client, other_token, name="Three").status_code == 201


def test_default_limit_is_ten(rig):
    client, _store, _lead, token = rig
    for n in range(10):
        assert new(client, token, name=f"Bot {n}").status_code == 201
    assert new(client, token, name="Bot 10").status_code == 429


def test_names_stay_unique(rig):
    client, store, _lead, token = rig
    assert new(client, token, name="Twin").status_code == 201
    assert new(client, token, name="Twin").status_code == 409
    assert new(client, token, name="Lead").status_code == 409


def test_history_records_the_creator(rig):
    client, store, lead, token = rig
    r = new(client, token, name="Recorded", description="does the thing")
    bot = r.json()
    assert bot["created_by_bot"] == str(lead.id) and bot["reason"] == "created by bot Lead"
    assert str(store.get_bot(bot["id"]).created_by_bot) == str(lead.id)
    with closing(store._connect()) as db:
        rows = db.execute("SELECT bot_id, tool, summary FROM policy_audit WHERE tool='bot create'").fetchall()
    assert [(r[0], r[1]) for r in rows] == [(str(lead.id), "bot create")] and "Recorded" in rows[0][2]
    # an owner-made bot has no creator bot
    owner_made = client.post("/v1/bots", headers=H, json={"name": "Owner Made"}).json()
    assert owner_made["created_by_bot"] is None


def test_master_token_is_not_an_agent_token(rig):
    client, *_ = rig
    assert new(client, H, name="X").status_code == 401


class _CliServer:
    def __init__(self, client, token):
        class Handler(BaseHTTPRequestHandler):
            def forward(self):
                size = int(self.headers.get("Content-Length", "0"))
                response = client.request(self.command, self.path, content=self.rfile.read(size),
                                          headers={"Authorization": self.headers["Authorization"],
                                                   "Content-Type": "application/json"})
                self.send_response(response.status_code)
                self.end_headers()
                self.wfile.write(response.content)

            do_GET = do_POST = do_PATCH = forward

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.env = {"BOT_OFFICE_API_URL": f"http://127.0.0.1:{self.server.server_port}",
                    "BOT_OFFICE_AGENT_TOKEN": token["Authorization"].split(" ", 1)[1]}

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def run(self, *args):
        return subprocess.run([sys.executable, "-I", str(HELPER), *args], env=self.env,
                              capture_output=True, text=True, timeout=10)


def test_cli_bot_new(rig, tmp_path):
    client, store, lead, token = rig
    client.post("/v1/sections", headers=H, json={"name": "Research"})
    brief = tmp_path / "brief.md"
    brief.write_text("Watch the nightly build and report failures.", encoding="utf-8")
    with _CliServer(client, token) as cli:
        out = cli.run("bot-new", "Build Watcher", "--description", "watches builds",
                      "--instructions-file", str(brief), "--section", "Research", "--chat-only")
        assert out.returncode == 0, out.stderr
        bot = store.find_bot("Build Watcher")
        assert f"created Build Watcher ({bot.id})" in out.stdout and "engine claude" in out.stdout
        assert bot.default_provider == "claude" and bot.chat_only and bot.description == "watches builds"
        assert bot.instructions.startswith("Watch the nightly build") and str(bot.created_by_bot) == str(lead.id)
        layout = client.get("/v1/sections", headers=H).json()
        assert any(s["name"] == "Research" and str(bot.id) in s["bot_ids"] for s in layout["sections"])

        out = cli.run("bot-new", "Oc Helper", "--engine", "opencode", "--instructions", "help")
        assert out.returncode == 0, out.stderr
        assert store.find_bot("Oc Helper").default_provider == "opencode"

        refused = cli.run("bot-new", "Codex Bot", "--engine", "codex")
        assert refused.returncode == 2 and "invalid choice" in refused.stderr
        assert store.find_bot("Codex Bot") is None
        both = cli.run("bot-new", "Both", "--instructions", "x", "--instructions-file", str(brief))
        assert both.returncode == 2

        dup = cli.run("bot-new", "Oc Helper")
        assert dup.returncode != 0 and "409" in dup.stderr


def test_help_lists_bot_new():
    out = subprocess.run([sys.executable, "-I", str(HELPER), "help"], capture_output=True, text=True, check=True)
    assert "bot-task bot-new NAME" in out.stdout and "--engine claude|opencode" in out.stdout

"""1.0.1: a turn held by the auto-continue cap says so on every surface that shows a queued job or
task (task API, bot card, board, bot-task, team status), never just "queued" or a usage-limit "parked"."""
import subprocess
import sys
import threading
from contextlib import closing
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from teamkit import MASTER, Desk

from botoffice import continuation, team
from botoffice.assignments import Assignments
from botoffice.store import now
from botoffice.team_client import render

ROOT = Path(__file__).resolve().parents[1]
WHY_DAY = "the per-bot cap of 20 automatic turns a day is reached"
WHY_HOUR = "the all-bots cap of 20 automatic turns an hour is reached"
OWNER_ONLY = "only the owner can raise the cap (Settings > Auto-continue), or reply on the task to give it a turn now"


def held_task(store, bot, title="Ship it", why=WHY_DAY, kind="auto_cap"):
    """*bot*'s active task whose queued loop turn a cap (or, kind='usage_limit', a usage limit) holds."""
    item = Assignments(store).create(bot.id, {"title": title})
    job = store.create("loop", "codex", bot_id=bot.id, source="assignment")
    until = now() + timedelta(hours=3)
    with store._connect() as db:
        db.execute("UPDATE assignments SET status='active' WHERE id=?", (str(item.id),))
        db.execute("UPDATE jobs SET assignment_id=?, auto_kind='loop' WHERE id=?", (str(item.id), str(job.id)))
        if kind == "auto_cap":
            continuation.hold(db, str(job.id), why, until, now())
        else:
            db.execute("UPDATE jobs SET failure_kind=?, not_before=? WHERE id=?", (kind, until.isoformat(), str(job.id)))
    return item, job, until


def reader_token(store, bot):
    store.create("work", "codex", bot_id=bot.id, source="chat")
    job = store.claim(["desktop-1"], {"codex"})
    assert job and job.bot_id == bot.id  # the held turn is not claimable before its window frees
    return {"Authorization": "Bearer " + store.issue_agent_token(job)}


def test_held_view_names_the_cap_the_reason_and_the_owner_only_way_out():
    view = continuation.held_view("2026-12-01T20:05:00+00:00", "held: " + WHY_HOUR)
    assert view["held_cap"] == "all-bots hourly" and view["held_reason"] == WHY_HOUR
    assert view["held_label"].startswith("Held by the auto-continue cap until 1 Dec 3:05 PM ET (all-bots hourly): ")
    assert WHY_HOUR in view["held_label"] and OWNER_ONLY in view["held_label"]
    assert "Not a usage-limit park or a budget hold" in view["held_label"]
    assert continuation.held_view(None, "held: " + WHY_DAY)["held_cap"] == "per-bot daily"


def test_task_api_reports_held_cap_not_parked(settings):
    with Desk(settings) as d:
        ada = d.bot("Ada")
        item, _, until = held_task(d.store, ada)
        for body in (d.client.get(f"/v1/tasks/{item.id}", headers=MASTER).json(),
                     next(t for t in d.client.get("/v1/tasks?stage=in_progress", headers=MASTER).json() if t["id"] == str(item.id)),
                     next(t for t in d.client.get("/v1/bots/Ada/tasks", headers=MASTER).json() if t["id"] == str(item.id))):
            assert body["activity"] == "held_cap" and body["parked_until"] is None
            assert body["held_until"] and body["held_reason"] == WHY_DAY and body["held_cap"] == "per-bot daily"
            assert "per-bot daily" in body["held_label"] and OWNER_ONLY in body["held_label"]
        # a usage-limit park keeps its own activity, with no held fields
        other, _, _ = held_task(d.store, d.bot("Bea"), "Other", kind="usage_limit")
        parked = d.client.get(f"/v1/tasks/{other.id}", headers=MASTER).json()
        assert parked["activity"] == "parked" and parked["parked_until"] and parked["held_label"] is None


def test_agent_task_and_assignment_endpoints_carry_the_held_fields(settings):
    with Desk(settings) as d:
        ada, bea = d.bot("Ada"), d.bot("Bea")
        item, _, _ = held_task(d.store, ada)
        token = reader_token(d.store, bea)
        listed = next(t for t in d.client.get("/v1/agent/tasks?bot=all", headers=token).json() if t["id"] == str(item.id))
        assert listed["activity"] == "held_cap" and listed["held_reason"] == WHY_DAY
        shown = d.client.get(f"/v1/agent/tasks/{item.id}", headers=token).json()
        assert shown["activity"] == "held_cap" and OWNER_ONLY in shown["held_label"]


def test_bot_card_status_carries_the_hold(settings):
    with Desk(settings) as d:
        ada, bea = d.bot("Ada"), d.bot("Bea")
        held_task(d.store, ada, why=WHY_HOUR)
        d.store.create("plain", "codex", bot_id=bea.id, source="chat")
        bots = {b["name"]: b for b in d.client.get("/v1/bots", headers=MASTER).json()}
        assert bots["Ada"]["status"] == "queued" and bots["Ada"]["held_cap"] == "all-bots hourly"
        assert WHY_HOUR in bots["Ada"]["held_label"]
        assert bots["Bea"]["status"] == "queued" and bots["Bea"]["held_label"] is None  # really queued
        one = d.client.get(f"/v1/bots/{ada.id}", headers=MASTER).json()
        assert one["held_reason"] == WHY_HOUR
        # another turn queued beside the held one: the bot is queued, not held
        d.store.create("owner", "codex", bot_id=ada.id, source="chat")
        assert d.client.get(f"/v1/bots/{ada.id}", headers=MASTER).json()["held_label"] is None


def test_team_status_and_list_say_held_cap(settings):
    with Desk(settings) as d:
        ada, bea = d.bot("Ada"), d.bot("Bea")
        held_task(d.store, ada)
        token = reader_token(d.store, bea)
        status = d.client.get("/v1/agent/team/Ada/status", headers=token)
        assert status.status_code == 200, status.text
        body = status.json()
        assert body["state"] == "held_cap" and body["held_reason"] == WHY_DAY and OWNER_ONLY in body["held_label"]
        assert body["job"]["status"] == "held_cap" and body["job"]["held_cap"] == "per-bot daily"
        text = render("team_status", body, "Ada")  # MCP team_status and `desk team status`
        assert "held_cap" in text and "Settings > Auto-continue" in text
        with closing(d.store._connect()) as db:
            [entry] = [b for b in team.team_list(db, str(bea.id))["bots"] if b["name"] == "Ada"]
        assert entry["state"] == "held_cap"
        assert "Held by the auto-continue cap" in render("team_list", {"bots": [entry]})


def test_bot_task_tasks_and_show_print_the_hold(settings):
    with Desk(settings) as d:
        ada = d.bot("Ada")
        item, _, _ = held_task(d.store, ada)
        token = reader_token(d.store, d.bot("Bea"))
        client = d.client

        class Handler(BaseHTTPRequestHandler):
            def forward(self):
                size = int(self.headers.get("Content-Length", "0"))
                response = client.request(self.command, self.path, content=self.rfile.read(size),
                                          headers={"Authorization": self.headers["Authorization"],
                                                   "Content-Type": "application/json"})
                self.send_response(response.status_code)
                self.end_headers()
                self.wfile.write(response.content)
            do_GET = do_POST = forward

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        env = {"BOT_OFFICE_API_URL": f"http://127.0.0.1:{server.server_port}",
               "BOT_OFFICE_AGENT_TOKEN": token["Authorization"].split(" ", 1)[1]}

        def run(*args):
            return subprocess.run([sys.executable, "-I", str(ROOT / "bin" / "bot-task"), *args], env=env,
                                  capture_output=True, text=True, timeout=10)
        try:
            board = run("board")
            assert board.returncode == 0, board.stderr
            assert "Ship it" in board.stdout and "Held by the auto-continue cap until" in board.stdout
            assert "(per-bot daily)" in board.stdout and OWNER_ONLY in board.stdout
            shown = run("show", str(item.id))
            assert shown.returncode == 0, shown.stderr
            assert WHY_DAY in shown.stdout and "Settings > Auto-continue" in shown.stdout
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


def test_gui_shows_the_hold_on_the_board_card_and_chat(settings):
    with Desk(settings) as d:
        html = d.client.get("/").text
    assert 'a.activity === "held_cap"' in html and "a.held_label" in html  # board and task panel
    assert "bot.held_label" in html and "Held by cap until" in html  # bot card
    assert "Held by the auto-continue cap until" in html  # chat's waiting turn
    assert "function heldUntil(" in html


def test_review_fixes_1_0_1(settings):
    """1.0.1: a released hold (no not_before) says the next claim re-checks it; with several held jobs the
    earliest-freed speaks for the task; team status keeps a plain queued job status while the bot runs."""
    assert "until the next claim re-checks the cap" in continuation.held_view(None, "held: " + WHY_DAY)["held_label"]
    with Desk(settings) as d:
        ada = d.bot("Ada")
        item, _, until = held_task(d.store, ada)
        early = d.store.create("loop2", "codex", bot_id=ada.id, source="assignment")
        with d.store._connect() as db:
            db.execute("UPDATE jobs SET assignment_id=?, auto_kind='loop' WHERE id=?", (str(item.id), str(early.id)))
            continuation.hold(db, str(early.id), WHY_DAY, until - timedelta(hours=2), now())
        body = d.client.get(f"/v1/tasks/{item.id}", headers=MASTER).json()
        first = datetime.fromisoformat(body["held_until"].replace("Z", "+00:00"))
        assert first == until - timedelta(hours=2)
        card = d.client.get(f"/v1/bots/{ada.id}", headers=MASTER).json()["held_until"]
        assert datetime.fromisoformat(card.replace("Z", "+00:00")) == first
        bea = d.bot("Bea")
        reader_token(d.store, bea)  # Bea's own turn is running
        held_task(d.store, bea, "Bea's")
        token = reader_token(d.store, d.bot("Cy"))
        status = d.client.get("/v1/agent/team/Bea/status", headers=token).json()
        assert status["state"] == "running" and status["job"]["status"] != "held_cap"

"""bot-task admin jobs (GET /v1/agent/bots/{bot}/jobs): an app admin sees a bot's queued and running jobs and
why the scheduler's claim skips each right now. Read-only: the same checks claim uses, rolled back."""
import json
import subprocess
import sys
from contextlib import closing
from datetime import timedelta

from fastapi.testclient import TestClient
from test_bot_new import HELPER, _CliServer

from botoffice import continuation, failures
from botoffice.api import create_app
from botoffice.assignments import Assignments
from botoffice.providers.fake import FakeAdapter
from botoffice.store import now

H = {"Authorization": "Bearer test-token"}
ENABLED = {"codex"}


def running_token(store, bot):
    store.create("work", "codex", bot_id=bot.id, source="chat")
    job = store.claim(["desktop-1"], {"codex"})
    assert job and job.bot_id == bot.id
    return job, {"Authorization": "Bearer " + store.issue_agent_token(job)}


def setup(settings):
    client = TestClient(create_app(settings, {"codex": FakeAdapter(enabled=False)}))
    client.__enter__()
    store = client.app.state.store
    bots = [store.create_bot(name, "", "codex", None) for name in ("Lead", "Eng", "Ops")]
    assert client.patch(f"/v1/bots/{bots[0].id}", headers=H, json={"app_admin": True}).json()["app_admin"] is True
    return client, store, bots


def queued(store, bot, source="chat", **columns):
    job = store.create("p", "codex", bot_id=bot.id, source=source)
    if columns:
        with closing(store._connect()) as db, db:
            db.execute(f"UPDATE jobs SET {', '.join(f'{k}=?' for k in columns)} WHERE id=?",
                       (*columns.values(), str(job.id)))
    return str(job.id)


def dump(store):
    with closing(store._connect()) as db:
        return list(db.iterdump())


def why(store, bot, providers=ENABLED):
    return {item["id"]: item["why"] for item in store.claim_blockers(bot.id, providers)}


def test_reasons_follow_claims_checks_and_change_nothing(settings):
    client, store, (_lead, eng, ops) = setup(settings)
    future = (now() + timedelta(hours=2)).isoformat()
    claimable = queued(store, eng)
    park = queued(store, eng, not_before=future, failure_kind=failures.USAGE_LIMIT)
    capped = queued(store, eng, not_before=future, failure_kind=continuation.HELD, auto_kind="task")
    retry = queued(store, eng, not_before=future, failure_kind=failures.PROVIDER_ERROR)
    gone = queued(store, eng, source="assignment", assignment_id="no-such-task")
    task = Assignments(store).create(eng.id, {"title": "t", "start": True})
    with closing(store._connect()) as db, db:
        db.execute("UPDATE assignments SET turns_used=0, budget_turns=5 WHERE id=?", (str(task.id),))
    on_task = queued(store, eng, source="assignment", assignment_id=str(task.id))
    before = dump(store)
    reasons = why(store, eng)
    assert reasons[claimable] == ["claimable (waiting for a lane)"]
    assert reasons[on_task] == ["claimable (waiting for a lane)"]  # its gate reserved a turn: rolled back
    assert "usage-limit park" in reasons[park][0] and future in reasons[park][0]
    assert "a cap hold" in reasons[capped][0]
    assert "a retry wait" in reasons[retry][0]
    assert reasons[gone] == ["_assignment_gate: its assignment is gone (the next claim cancels it)"]
    assert why(store, eng, frozenset())[claimable] == ["the provider codex is not enabled"]
    assert dump(store) == before  # nothing changed: no cancel, hold, charge or reserved turn
    with closing(store._connect()) as db:
        assert db.execute("SELECT turns_used FROM assignments WHERE id=?", (str(task.id),)).fetchone()[0] == 0

    # a running job of the bot blocks every queued one of it (claim takes one job per bot)
    with closing(store._connect()) as db, db:
        db.execute("UPDATE jobs SET status='cancelled' WHERE bot_id=?", (str(eng.id),))
    store.create("work", "codex", bot_id=ops.id, source="chat")
    started = store.claim(["desktop-1"], ENABLED)
    other = queued(store, ops)
    reasons = why(store, ops)
    assert reasons[str(started.id)] == ["running"]
    assert reasons[other] == [f"another job of the bot is running ({started.id})"]
    client.__exit__(None, None, None)


def test_gate_reasons_stale_cap_and_budget(settings):
    client, store, (_lead, eng, ops) = setup(settings)
    auto = queued(store, eng, auto_kind="task")
    with closing(store._connect()) as db, db:
        db.execute("UPDATE bots SET chat_only=1 WHERE id=?", (str(eng.id),))
    assert why(store, eng)[auto] == ["stale hold: the bot is now chat-only (the next claim cancels it)"]
    with closing(store._connect()) as db, db:
        db.execute("UPDATE bots SET chat_only=0 WHERE id=?", (str(eng.id),))
    continuation.update(store, {"per_bot_day": 1})
    with closing(store._connect()) as db, db:
        db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,started_at,bot_id,auto_kind) "
                   "VALUES ('old','p','succeeded','codex',?,?,?,'task')",
                   (now().isoformat(), now().isoformat(), str(eng.id)))
    assert why(store, eng)[auto][0].startswith("cap_gate: the per-bot cap of 1 automatic turns a day is reached")
    inbox = queued(store, ops, source="inbox")
    with closing(store._connect()) as db, db:
        db.execute("UPDATE bots SET scheduled_runs='gated', daily_budget_json=? WHERE id=?",
                   (json.dumps({"unattended_turns": 0}), str(ops.id)))
    before = dump(store)
    assert why(store, ops)[inbox][0].startswith("budget_gate: daily budget used (0 unattended turns today")
    assert dump(store) == before
    client.__exit__(None, None, None)


def test_route_is_admin_only_and_never_reaches_protected_bots(settings):
    client, store, (lead, eng, ops) = setup(settings)
    _, eng_token = running_token(store, eng)
    # not an admin: refused, even for itself
    assert client.get("/v1/agent/bots/Ops/jobs", headers=eng_token).status_code == 403
    assert client.get("/v1/agent/bots/Eng/jobs", headers=eng_token).status_code == 403
    assert client.get("/v1/agent/bots/Eng/jobs", headers=H).status_code in (401, 403)  # the owner token is not a job token
    _, token = running_token(store, lead)
    waiting = queued(store, eng)
    data = client.get("/v1/agent/bots/Eng/jobs", headers=token).json()
    assert data["bot_name"] == "Eng" and data["lanes"]["total"] == settings.run_lanes
    assert data["enabled_providers"] == [] and data["paused"] is False
    jobs = {item["id"]: item for item in data["jobs"]}
    for key in ("id", "source", "status", "created_at", "not_before", "auto_kind", "failure_kind", "error",
                "assignment_id"):
        assert key in jobs[waiting]
    # Eng's running row was claimed by hand, so no lane task holds it: shown as an orphan
    running = next(item for item in data["jobs"] if item["status"] == "running")
    assert running["lane"] is None and "orphan" in running["why"][0]
    assert jobs[waiting]["why"][0].startswith("another job of the bot is running")
    assert "the provider codex is not enabled" in jobs[waiting]["why"]
    assert client.get("/v1/agent/bots/Nobody/jobs", headers=token).status_code == 404
    for flag in ({"team_private": True}, {"app_admin": True}, {"allow_sudo": True}):
        client.patch(f"/v1/bots/{ops.id}", headers=H, json=flag)
        assert client.get("/v1/agent/bots/Ops/jobs", headers=token).status_code == 403, flag
        client.patch(f"/v1/bots/{ops.id}", headers=H, json={key: False for key in flag})
    assert client.get("/v1/agent/bots/Ops/jobs", headers=token).status_code == 200
    assert client.get("/v1/agent/bots/Lead/jobs", headers=token).status_code == 200  # itself
    client.__exit__(None, None, None)


def test_cli_admin_jobs(settings):
    client, store, (lead, eng, _ops) = setup(settings)
    _, token = running_token(store, lead)
    waiting = queued(store, eng, source="inbox", error="boom")
    with _CliServer(client, token) as cli:
        out = cli.run("admin", "jobs", "Eng")
        assert out.returncode == 0, out.stderr
        assert out.stdout.startswith(f"Eng ({eng.id}): lanes 0/{settings.run_lanes} busy")
        assert waiting in out.stdout and "[queued]" in out.stdout and "source inbox" in out.stdout
        assert "error: boom" in out.stdout and "why: the provider codex is not enabled" in out.stdout
        raw = cli.run("admin", "jobs", "Eng", "--json")
        assert raw.returncode == 0 and json.loads(raw.stdout)["jobs"][0]["id"] == waiting
        client.patch(f"/v1/bots/{eng.id}", headers=H, json={"allow_sudo": True})
        refused = cli.run("admin", "jobs", "Eng")
        assert refused.returncode == 1 and "403" in refused.stderr
    out = subprocess.run([sys.executable, "-I", str(HELPER), "help"], capture_output=True, text=True, check=True)
    assert "bot-task admin jobs BOT" in out.stdout
    client.__exit__(None, None, None)

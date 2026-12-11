"""bot-task admin jobs (GET /v1/agent/bots/{bot}/jobs): an app admin sees a bot's queued and running jobs and
why the scheduler's claim skips each right now. Read-only: the same checks claim uses, rolled back."""
import asyncio
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from test_bot_new import HELPER, _CliServer

from botoffice import continuation, failures
from botoffice.api import create_app
from botoffice.assignments import Assignments
from botoffice.providers.fake import FakeAdapter
from botoffice.scheduler import Scheduler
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
    return {item["id"]: item["why"] for item in store.claim_blockers(bot.id, providers)[0]}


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
    # its gate reserved a turn (rolled back); claim takes the older claimable job of the bot first
    assert reasons[on_task] == ["claimable (waiting for a lane) (if picked; another job of this bot is ahead)"]
    assert "usage-limit park" in reasons[park][0] and future in reasons[park][0]
    assert "office pacing" in reasons[capped][0]  # 1.0.14: a HELD job without a pacing reason
    assert "a retry wait" in reasons[retry][0]
    assert reasons[gone] == [("_assignment_gate: its assignment is gone (the next claim cancels it) "
                              "(if picked; another job of this bot is ahead)")]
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


def test_gate_reasons_stale_office_pacing_and_no_budget(settings):
    client, store, (_lead, eng, ops) = setup(settings)
    auto = queued(store, eng, auto_kind="task")
    with closing(store._connect()) as db, db:
        db.execute("UPDATE bots SET chat_only=1 WHERE id=?", (str(eng.id),))
    assert why(store, eng)[auto] == ["stale hold: the bot is now chat-only (the next claim cancels it)"]
    with closing(store._connect()) as db, db:
        db.execute("UPDATE bots SET chat_only=0 WHERE id=?", (str(eng.id),))
    # 1.0.14: the per-bot daily cap is retired (a saved value is ignored); the office ceiling paces
    continuation.update(store, {"per_bot_day": 1})
    with closing(store._connect()) as db, db:
        db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,started_at,bot_id,auto_kind) "
                   "VALUES ('old','p','succeeded','codex',?,?,?,'task')",
                   (now().isoformat(), now().isoformat(), str(eng.id)))
    assert why(store, eng)[auto] == ["claimable (waiting for a lane)"]
    continuation.update(store, {"per_hour": 1})
    assert why(store, eng)[auto][0].startswith(
        "cap_gate: office pacing: all bots together started 1 automatic turns in the last hour")
    assert "not dropped" in why(store, eng)[auto][0]
    # 1.0.14: no daily budget: a saved zero budget holds nothing
    inbox = queued(store, ops, source="inbox")
    with closing(store._connect()) as db, db:
        db.execute("UPDATE bots SET scheduled_runs='gated', daily_budget_json=? WHERE id=?",
                   (json.dumps({"unattended_turns": 0}), str(ops.id)))
    before = dump(store)
    assert why(store, ops)[inbox] == ["claimable (waiting for a lane)"]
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


def test_minutes_charged_by_the_gate_are_rolled_back(settings):
    # review P2: _assignment_gate charges the minutes of a job's finished earlier runs (job_attempts) before it
    # checks the budget; the view runs that gate, so the charge must not be kept
    client, store, (_lead, eng, _ops) = setup(settings)
    task = Assignments(store).create(eng.id, {"title": "t", "start": True})
    with closing(store._connect()) as db, db:
        db.execute("UPDATE assignments SET turns_used=0, budget_turns=5, minutes_used=0, budget_minutes=600 WHERE id=?",
                   (str(task.id),))
        db.execute("UPDATE jobs SET status='cancelled' WHERE bot_id=?", (str(eng.id),))
    retried = queued(store, eng, source="assignment", assignment_id=str(task.id), assignment_minutes=0)
    started = (now() - timedelta(minutes=30)).isoformat()
    with closing(store._connect()) as db, db:
        db.execute("INSERT INTO job_attempts (job_id,attempt,kind,error,started_at,finished_at,automatic) "
                   "VALUES (?,1,'provider_error','boom',?,?,1)", (retried, started, now().isoformat()))
        assert store_minutes(db, task, retried) == (0, 0)
    before = dump(store)
    reasons = why(store, eng)
    assert reasons[retried] == ["claimable (waiting for a lane)"]
    with closing(store._connect()) as db:
        assert store_minutes(db, task, retried) == (0, 0)  # minutes_used and jobs.assignment_minutes unchanged
        assert db.execute("SELECT turns_used FROM assignments WHERE id=?", (str(task.id),)).fetchone()[0] == 0
    assert dump(store) == before
    # the real claim does charge it: the test's attempt row is one the gate counts
    job = store.claim(["desktop-1"], ENABLED)
    assert str(job.id) == retried
    with closing(store._connect()) as db:
        minutes, charged = store_minutes(db, task, retried)
    assert minutes > 25 and charged > 25
    client.__exit__(None, None, None)


def store_minutes(db, task, job_id):
    used = db.execute("SELECT minutes_used FROM assignments WHERE id=?", (str(task.id),)).fetchone()[0]
    charged = db.execute("SELECT assignment_minutes FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
    return used or 0, charged or 0


def test_view_holds_the_write_lock_only_briefly_and_fails_rather_than_wait(settings):
    # review P2: no BEGIN IMMEDIATE around the whole view; a writer holding the lock makes it fail fast
    client, store, (_lead, eng, _ops) = setup(settings)
    for _ in range(3):
        queued(store, eng)
    blocker = sqlite3.connect(store.path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")  # another writer (e.g. a long claim) holds the write lock
    try:
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError):
            store.claim_blockers(eng.id, ENABLED)
        assert time.monotonic() - started < 2  # VIEW_BUSY_MS, not the 10 s every other connection waits
        # jobs the claim query itself skips need no gate and so no lock: still answered
        reasons = why(store, eng, frozenset())
        assert set(map(tuple, reasons.values())) == {("the provider codex is not enabled",)}
    finally:
        blocker.rollback()
        blocker.close()
    assert len(why(store, eng)) == 3
    client.__exit__(None, None, None)


def test_stale_hold_branches(settings):
    client, store, (_lead, eng, _ops) = setup(settings)
    held_at = (now() - timedelta(hours=1)).isoformat()
    # owner wrote since it was held
    spoke = queued(store, eng, auto_kind="task", failure_kind=continuation.HELD, held_at=held_at)
    store.add_message(eng.id, "user", "hello", source="chat")
    assert why(store, eng)[spoke] == [
        "stale hold: you wrote since it was held, and your message comes first (the next claim cancels it)"]
    with closing(store._connect()) as db, db:
        db.execute("UPDATE jobs SET status='cancelled' WHERE bot_id=?", (str(eng.id),))
    # its task is no longer active
    task = Assignments(store).create(eng.id, {"title": "t"})
    later = now().isoformat()
    gone = queued(store, eng, auto_kind="task", failure_kind=continuation.HELD, held_at=later,
                  source="assignment", assignment_id=str(task.id))
    assert why(store, eng)[gone] == ["stale hold: its task is no longer active (the next claim cancels it)"]
    with closing(store._connect()) as db, db:
        db.execute("UPDATE jobs SET status='cancelled' WHERE bot_id=?", (str(eng.id),))
    # 1.0.14: a turn held for a long time is not dropped for it (hold_hours is retired and ignored)
    continuation.update(store, {"hold_hours": 2})
    late = queued(store, eng, auto_kind="chat", failure_kind=continuation.HELD,
                  held_at=(now() - timedelta(hours=30)).isoformat())
    with closing(store._connect()) as db, db:  # no owner message after it was held
        db.execute("UPDATE messages SET created_at=? WHERE bot_id=?",
                   ((now() - timedelta(hours=31)).isoformat(), str(eng.id)))
    before = dump(store)
    assert why(store, eng)[late] == ["claimable (waiting for a lane)"]
    assert dump(store) == before
    with closing(store._connect()) as db, db:
        db.execute("UPDATE jobs SET status='cancelled' WHERE bot_id=?", (str(eng.id),))
    # 1.0.14: a held wake-up (a reply, a watch result) is not dropped because the owner wrote since
    wake = queued(store, eng, auto_kind="wakeup", source="wakeup", failure_kind=continuation.HELD, held_at=held_at)
    store.add_message(eng.id, "user", "hello again", source="chat")
    assert why(store, eng)[wake] == ["claimable (waiting for a lane)"]
    client.__exit__(None, None, None)


def test_running_job_with_a_live_lane(settings):
    client, store, (_lead, eng, _ops) = setup(settings)
    scheduler = Scheduler(store, settings, {"codex": FakeAdapter(enabled=False)})  # not started: lanes set by hand
    job = store.create("work", "codex", bot_id=eng.id, source="chat")
    assert store.claim(["desktop-1"], ENABLED).id == job.id
    waiting = queued(store, eng)

    async def scenario():
        gate = asyncio.Event()
        lane = asyncio.get_running_loop().create_task(gate.wait())
        scheduler._tasks[1], scheduler._job_ids[1] = lane, str(job.id)
        try:
            return await scheduler.claim_view(eng.id)
        finally:
            gate.set()
            await lane

    view = asyncio.run(scenario())
    jobs = {item["id"]: item for item in view["jobs"]}
    assert jobs[str(job.id)]["lane"] == 1 and jobs[str(job.id)]["why"] == ["running"]  # not an orphan
    assert jobs[waiting]["why"][0] == f"another job of the bot is running ({job.id})"
    assert view["lanes"]["busy"] == 1 and view["lanes"]["running_rows"] == 1
    client.__exit__(None, None, None)


def test_error_is_clipped(settings):
    client, store, (_lead, eng, _ops) = setup(settings)
    job = queued(store, eng, error="x" * 5000)
    item = next(i for i in store.claim_blockers(eng.id, ENABLED)[0] if i["id"] == job)
    assert item["error"] == failures.clip("x" * 5000) and len(item["error"]) < 5000
    client.__exit__(None, None, None)


def test_only_the_newest_queued_jobs_are_checked_and_the_output_says_so(settings, monkeypatch):
    # review P3: a long queue would take the write lock once per job; the view gates the 20 newest only
    from botoffice import store as store_module
    client, store, (lead, eng, _ops) = setup(settings)
    _, token = running_token(store, lead)
    base = now() - timedelta(hours=1)
    ids = [queued(store, eng, created_at=(base + timedelta(seconds=i)).isoformat()) for i in range(23)]
    gates = []
    real = store_module.continuation.stale_hold
    monkeypatch.setattr(store_module.continuation, "stale_hold",
                        lambda db, job_id, stamp: gates.append(job_id) or real(db, job_id, stamp))
    jobs, total = store.claim_blockers(eng.id, ENABLED)
    assert total == 23 and [item["id"] for item in jobs] == ids[3:]  # the 20 newest, in claim's order
    assert len(gates) == 20 and set(gates) == set(ids[3:])
    data = client.get("/v1/agent/bots/Eng/jobs", headers=token).json()
    assert data["queued"] == {"total": 23, "shown": 20, "limit": 20}
    with _CliServer(client, token) as cli:
        out = cli.run("admin", "jobs", "Eng")
        assert out.returncode == 0, out.stderr
        assert "showing the 20 newest of 23 queued jobs" in out.stdout and "3 older ones are not listed" in out.stdout
        assert ids[0] not in out.stdout and ids[-1] in out.stdout
    assert len(store.claim_blockers(eng.id, ENABLED, limit=50)[0]) == 23
    with _CliServer(client, token) as cli:
        out = cli.run("admin", "jobs", "Ops")  # a short queue: no note
        assert out.returncode == 0 and "newest of" not in out.stdout
    client.__exit__(None, None, None)


# --- 1.0.12: bot-task admin watches BOT [--since ISO] (GET /v1/agent/bots/{bot}/watches) ---

def _watch(store, bot, tmp_path, name, note="check the review"):
    from botoffice import run_watch
    return run_watch.add(Assignments(store), bot.id, path=str(tmp_path / name), pattern="^EXIT ",
                         note=note + " " + "x" * 200)


def test_admin_watches_route_is_admin_only_and_read_only(settings, tmp_path):
    from botoffice import run_watch
    client, store, (lead, eng, ops) = setup(settings)
    _, eng_token = running_token(store, eng)
    wid = _watch(store, eng, tmp_path, "secret-out.log")
    run_watch.remove(Assignments(store), eng.id, wid[:8])
    assert client.get("/v1/agent/bots/Ops/watches", headers=eng_token).status_code == 403
    assert client.get("/v1/agent/bots/Eng/watches", headers=eng_token).status_code == 403
    assert client.get("/v1/agent/bots/Eng/watches", headers=H).status_code in (401, 403)
    _, token = running_token(store, lead)
    before = dump(store)
    data = client.get("/v1/agent/bots/Eng/watches", headers=token).json()
    assert dump(store) == before
    assert data["bot_name"] == "Eng" and [w["id"] for w in data["watches"]] == [wid]
    item = data["watches"][0]
    assert item["kind"] == "regex" and item["status"] == "cancelled" and item["how_ended"] == "cancelled by the bot"
    assert len(item["note"]) == 80 and item["ended_at"] and item["wakeup"] is None
    text = json.dumps(data)
    assert "secret-out" not in text and "^EXIT" not in text  # no paths, regex or prompt
    later = client.get("/v1/agent/bots/Eng/watches", headers=token, params={"since": "2999-01-01T00:00"}).json()
    assert later["watches"] == [] and later["since"].startswith("2999-01-01T00:00:00+00:00")
    assert client.get("/v1/agent/bots/Eng/watches", headers=token, params={"since": "yesterday"}).status_code == 400
    assert client.get("/v1/agent/bots/Nobody/watches", headers=token).status_code == 404
    for flag in ({"team_private": True}, {"app_admin": True}, {"allow_sudo": True}):
        client.patch(f"/v1/bots/{ops.id}", headers=H, json=flag)
        assert client.get("/v1/agent/bots/Ops/watches", headers=token).status_code == 403, flag
        client.patch(f"/v1/bots/{ops.id}", headers=H, json={key: False for key in flag})
    assert client.get("/v1/agent/bots/Lead/watches", headers=token).status_code == 200  # itself
    client.__exit__(None, None, None)


def test_cli_admin_watches(settings, tmp_path):
    client, store, (lead, eng, _ops) = setup(settings)
    _, token = running_token(store, lead)
    wid = _watch(store, eng, tmp_path, "out.log", note="review done")
    with _CliServer(client, token) as cli:
        out = cli.run("admin", "watches", "Eng")
        assert out.returncode == 0, out.stderr
        assert out.stdout.startswith(f"Eng ({eng.id}): 1 watches, newest first")
        assert wid in out.stdout and "[pending]  regex" in out.stdout and "how: pending" in out.stdout
        assert "note: review done" in out.stdout
        none = cli.run("admin", "watches", "Eng", "--since", "2999-01-01")
        assert none.returncode == 0 and "0 watches since 2999-01-01" in none.stdout
        raw = cli.run("admin", "watches", "Eng", "--json")
        assert raw.returncode == 0 and json.loads(raw.stdout)["watches"][0]["id"] == wid
        client.patch(f"/v1/bots/{eng.id}", headers=H, json={"allow_sudo": True})
        refused = cli.run("admin", "watches", "Eng")
        assert refused.returncode == 1 and "403" in refused.stderr
    out = subprocess.run([sys.executable, "-I", str(HELPER), "help"], capture_output=True, text=True, check=True)
    assert "bot-task admin watches BOT [--since ISO]" in out.stdout
    client.__exit__(None, None, None)

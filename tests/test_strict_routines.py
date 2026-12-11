"""C2 (security audit 2026-12-10): a routine made or edited through the agent API by a job that runs under the
strict profile is stored strict, and every run of it (and of its resume and continuation turns) is judged like a
trigger run, through one predicate. Only the owner API can lift it."""
from contextlib import closing

from fastapi.testclient import TestClient
from test_gate_gap import GROK_REPORT, judge, setup

from botoffice import rules
from botoffice.api import create_app
from botoffice.providers.fake import FakeAdapter

H = {"Authorization": "Bearer test-token"}


def api(settings):
    client = TestClient(create_app(settings, {"codex": FakeAdapter(enabled=False)}))
    client.__enter__()
    return client, client.app.state.store


def token_for(store, bot, source, routine_id=None):
    with closing(store._connect()) as db:   # one running job per bot: end the earlier one
        db.execute("UPDATE jobs SET status='succeeded' WHERE bot_id=? AND status='running'", (str(bot.id),))
    store.create("work", "codex", bot_id=bot.id, source=source, routine_id=routine_id)
    job = store.claim(["desktop-1"], {"codex"})
    assert job and job.bot_id == bot.id and job.source == source
    return job, {"Authorization": "Bearer " + store.issue_agent_token(job)}


BODY = {"cron": "0 9 * * *", "prompt": "do the thing"}


def test_routine_created_by_a_strict_job_is_stored_strict(settings):
    client, store = api(settings)
    bot = store.create_bot("Ada", "", "codex", None)
    _, tok = token_for(store, bot, "trigger")
    made = client.post("/v1/agent/routines", headers=tok, json=BODY)
    assert made.status_code == 201 and made.json()["strict"] is True
    assert store.get_routine(made.json()["id"]).strict is True


def test_routine_created_by_a_full_job_is_unchanged(settings):
    client, store = api(settings)
    bot = store.create_bot("Ada", "", "codex", None)
    _, tok = token_for(store, bot, "chat")
    made = client.post("/v1/agent/routines", headers=tok, json=BODY)
    assert made.status_code == 201 and made.json()["strict"] is False
    # owner routines are not strict either
    owner = client.post(f"/v1/bots/{bot.id}/routines", headers=H, json=BODY).json()
    assert owner["strict"] is False


def test_a_gated_bots_scheduled_job_creates_a_strict_routine(settings):
    client, store = api(settings)
    bot = store.create_bot("Ada", "", "codex", None)
    store.update_bot(bot.id, scheduled_runs="gated")
    _, tok = token_for(store, bot, "wakeup")
    assert client.post("/v1/agent/routines", headers=tok, json=BODY).json()["strict"] is True


def test_for_bot_routine_from_a_strict_job_is_strict(settings):
    client, store = api(settings)
    lead = store.create_bot("Lead", "", "codex", None)
    ops = store.create_bot("Ops", "", "codex", None)
    assert client.patch(f"/v1/bots/{lead.id}", headers=H, json={"app_admin": True}).status_code == 200
    _, tok = token_for(store, lead, "trigger")
    made = client.post("/v1/agent/routines", headers=tok, json=BODY | {"for_bot": "Ops"})
    assert made.status_code == 201
    assert made.json()["bot_id"] == str(ops.id) and made.json()["strict"] is True


def test_a_bot_cannot_clear_strict_but_the_owner_can(settings):
    client, store = api(settings)
    bot = store.create_bot("Ada", "", "codex", None)
    _, strict_tok = token_for(store, bot, "trigger")
    rid = client.post("/v1/agent/routines", headers=strict_tok, json=BODY).json()["id"]
    # a full job of the same bot tries to clear it, several ways
    _, full_tok = token_for(store, bot, "chat")
    for body in ({"strict": False}, {"prompt": "new prompt"}, {"enabled": True}):
        r = client.patch(f"/v1/agent/routines/{rid}", headers=full_tok, json=body)
        assert r.status_code == 200 and r.json()["strict"] is True, body
    assert store.get_routine(rid).strict is True
    # the owner lifts it by an explicit field
    assert client.patch(f"/v1/routines/{rid}", headers=H, json={"prompt": "x"}).json()["strict"] is True
    assert client.patch(f"/v1/routines/{rid}", headers=H, json={"strict": False}).json()["strict"] is False
    assert store.get_routine(rid).strict is False
    assert client.patch(f"/v1/routines/{rid}", headers=H, json={"strict": True}).json()["strict"] is True


def test_a_strict_job_editing_a_non_strict_routine_makes_it_strict(settings):
    client, store = api(settings)
    bot = store.create_bot("Ada", "", "codex", None)
    _, full_tok = token_for(store, bot, "chat")
    rid = client.post("/v1/agent/routines", headers=full_tok, json=BODY).json()["id"]
    assert store.get_routine(rid).strict is False
    _, strict_tok = token_for(store, bot, "trigger")
    r = client.patch(f"/v1/agent/routines/{rid}", headers=strict_tok, json={"prompt": "now from a trigger"})
    assert r.status_code == 200 and r.json()["strict"] is True
    assert store.get_routine(rid).strict is True


def test_a_run_of_a_strict_routine_is_refused_what_a_trigger_run_is_refused(tmp_path):
    gate, trig, _bot = setup(tmp_path / "t", source="trigger")
    assert judge(gate, trig, GROK_REPORT)[0] == "ask"
    for strict, expected in ((True, "ask"), (False, "allow")):
        gate2, _, bot2 = setup(tmp_path / f"r{strict}", source="routine")
        routine = gate2.store.create_routine(bot2.id, "0 9 * * *", "p", True, created_by="bot", strict=strict)
        job = gate2.store.create("work", "claude", bot_id=bot2.id, source="routine", routine_id=routine.id)
        with closing(gate2.store._connect()) as db:
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(job.id),))
        job = gate2.store.get(job.id)
        assert judge(gate2, job, GROK_REPORT)[0] == expected, strict
        assert gate2.strict(job) is strict
        assert gate2.trigger_like(job) is strict
        # the scheduler's own consumers use the same predicate
        assert gate2.unattended(job, "full") is strict


def test_resume_and_continuation_turns_of_a_strict_routine_stay_strict(tmp_path):
    gate, _, bot = setup(tmp_path, source="routine")
    store = gate.store
    routine = store.create_routine(bot.id, "0 9 * * *", "p", True, created_by="bot", strict=True)
    root = store.create("work", "claude", bot_id=bot.id, source="routine", routine_id=routine.id)
    resume = store.create("resume", "claude", bot_id=bot.id, source="routine")   # no routine_id, like rules.py:2071
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET origin_job_id=? WHERE id=?", (str(root.id), str(resume.id)))
    assert gate.trigger_like(store.get(resume.id)) is True
    # a job of the same source with no routine at all is not
    plain = store.create("work", "claude", bot_id=bot.id, source="routine")
    assert gate.trigger_like(store.get(plain.id)) is False


def test_a_strict_run_whose_routine_was_deleted_stays_strict(tmp_path):
    gate, _, bot = setup(tmp_path, source="routine")
    store = gate.store
    routine = store.create_routine(bot.id, "0 9 * * *", "p", True, created_by="bot", strict=True)
    job = store.create("work", "claude", bot_id=bot.id, source="routine", routine_id=routine.id)
    store.delete_routine(routine.id)
    assert gate.trigger_like(store.get(job.id)) is True       # fail closed


def test_continuation_job_keeps_the_routine_id(tmp_path):
    """scheduler's auto-continue passes the routine id on, so the continuation is judged like the run."""
    import inspect

    from botoffice import scheduler
    src = inspect.getsource(scheduler)
    assert "continuation=True" in src and "routine_id=self.store.job_routine_id(job)" in src


def test_strict_routine_column_migration_is_idempotent(tmp_path):
    from botoffice.store import JobStore
    first = JobStore(tmp_path / "db.sqlite3")
    bot = first.create_bot("Ada", "", "codex", None)
    r = first.create_routine(bot.id, "0 9 * * *", "p", True)
    assert r.strict is False
    again = JobStore(tmp_path / "db.sqlite3")   # opening an existing DB again adds nothing twice
    assert again.get_routine(r.id).strict is False


def test_predicate_is_the_only_trigger_check():
    import re
    from pathlib import Path
    src = (Path(rules.__file__)).read_text()
    hits = re.findall(r"job\.source (?:not )?in STRICT_SOURCES", src)
    assert len(hits) == 1 and "return job.source in STRICT_SOURCES or self.store.job_in_strict_routine(job)" in src


def test_bot_to_bot_task_from_a_strict_run_is_not_strict_by_itself(tmp_path):
    """Reported, not changed: work a strict run starts for another bot is an inbox job of the TARGET; it is strict only
    when the target's scheduled_runs is gated."""
    gate, _, bot = setup(tmp_path, source="routine")
    store = gate.store
    inbox = store.create("work", "claude", bot_id=bot.id, source="inbox")
    assert gate.trigger_like(store.get(inbox.id)) is False
    assert gate.strict(store.get(inbox.id)) is False

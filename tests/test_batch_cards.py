"""0.12.72 (owner, Nov 30): "Default permissions mode should be yolo too and bots should be able to batch and
re-ask approval cards". 1: YOLO by default; 2: batch cards; 3: re-ask; 4: the system.md line."""
import importlib.machinery
import importlib.util
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from teamkit import MASTER, Desk, run_job
from test_policy_2_0_12_47 import ASKS, WORK, audit, bash, running, start

from botoffice import approval_batch, needs_you, yolo
from botoffice.approval_batch import BatchError
from botoffice.baseline import _read_default
from botoffice.domain import JobStatus
from botoffice.rules import Rules
from botoffice.store import JobStore, now

ROOT = Path(__file__).resolve().parents[1]
ASKS_B = "curl -sS -m 3 -X POST http://192.0.2.1:9/e2e-b"   # http-write as well: another card
ASKS_C = "curl -sS -m 3 -X POST http://192.0.2.1:9/e2e-c"


def setup(tmp_path, mode="normal"):
    store = JobStore(tmp_path / "db.sqlite3")
    if mode:
        store.set_meta("approval_mode", mode)
    bot = store.create_bot("Ada", "", "claude", None)
    return store, store.get_bot(bot.id), Rules(store)


def cards_in(store, rules, bot, *commands):
    """A turn that asked one card per command; returns (turn, ids)."""
    job = running(store, bot)
    ids = [rules.decide(job, bash(command)).approval_id for command in commands]
    assert all(ids) and len(set(ids)) == len(ids)
    return job, ids


def count(store, sql, *args):
    with closing(store._connect()) as db:
        return db.execute(sql, args).fetchone()[0]


# --- 1. YOLO by default ---

def test_office_permissions_default_to_yolo_and_explicit_normal_stays(tmp_path):
    store, bot, rules = setup(tmp_path, mode=None)
    assert store.get_meta("approval_mode") is None and yolo.office_mode(store) == "yolo"
    assert yolo.enabled(store, bot.id) and not yolo.enabled(store, None)
    job = running(store, bot)
    assert rules.decide(job, bash(ASKS)).decision == "allow"           # no card in YOLO
    assert count(store, "SELECT COUNT(*) FROM approvals") == 0
    store.set_meta("approval_mode", "normal")
    assert yolo.office_mode(store) == "normal" and not yolo.enabled(store, bot.id)
    assert rules.decide(job, bash(ASKS)).effect == "ask"
    # the per-bot setting is unchanged: a bot set to YOLO is YOLO under a normal office
    store.update_bot(bot.id, approval_mode="yolo")
    assert yolo.enabled(store, bot.id)


def test_yolo_default_still_refuses_never_rules_secrets_and_repo_deletion(tmp_path):
    store, bot, rules = setup(tmp_path, mode=None)
    job = running(store, bot)
    rules.add_rule(bot_id=None, effect="never", kind="shell", pattern="forbidden")
    for command in ("echo forbidden", "cat ~/printpilot-agentdesk/data/token", "gh repo delete o/r --yes"):
        decision = rules.decide(job, bash(command))
        assert decision.decision == "deny" and decision.effect == "never", command


@pytest.mark.parametrize("command", ["sudo tee /etc/cron.d/job", "sudo vim /etc/hosts"])
def test_yolo_default_keeps_the_card_for_sudo_hard_stops(tmp_path, command):
    from botoffice import sudo_review
    store, bot, rules = setup(tmp_path, mode=None)
    assert sudo_review.hard_stop(command, WORK)
    decision = rules.decide(running(store, bot), bash(command))
    assert decision.decision == "deny" and decision.effect == "ask" and decision.approval_id
    store.update_bot(bot.id, sudo_review=0)                                # the bot's review off: still carded
    assert rules.decide(running(store, bot), bash(command)).decision == "deny"


def test_settings_api_shows_yolo_until_set(settings):
    with Desk(settings) as d:
        assert d.client.get("/v1/settings", headers=MASTER).json()["approval_mode"] == "yolo"
        assert d.client.put("/v1/settings", headers=MASTER, json={"approval_mode": "normal"}).json()[
            "approval_mode"] == "normal"
        assert d.client.get("/v1/settings", headers=MASTER).json()["approval_mode"] == "normal"
        assert d.store.get_meta("approval_mode") == "normal"


def test_ui_shows_yolo_when_unset_and_lists_batches():
    page = (ROOT / "src/botoffice/static/bot-office.html").read_text()
    assert '$("office-approval-mode").value = settings.approval_mode || "yolo"' in page
    assert '"/v1/approval-batches/"' in page and 'approve_batch: "Approve all once"' in page
    assert "item.commands" in page


# --- 2. batch cards ---

def test_batch_of_own_cards_is_one_needs_you_item_and_one_click_grants_each_once(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, b) = cards_in(store, rules, bot, ASKS, ASKS_B)
    batch = approval_batch.create(rules, job, ids=[a, b], note="deploy steps")
    assert batch["approvals"] == [a, b] and batch["status"] == "pending"
    items = needs_you.needs_you(store)
    batches = [i for i in items if i["kind"] == "approval_batch"]
    assert len(batches) == 1 and [c["approval_id"] for c in batches[0]["commands"]] == [a, b]
    assert ASKS in batches[0]["command"] and ASKS_B in batches[0]["command"] and "deploy steps" in batches[0]["ask"]
    assert not [i for i in items if i["kind"] == "approval"]             # the cards show only inside the batch
    assert needs_you.clearable(batches[0])   # 1.1.18: Clear all hides it from the list only; the batch stays pending
    store.finish(job.id, JobStatus.INCOMPLETE, outcome=f"waiting_on_user: approval batch #{batch['id']}")

    approved = approval_batch.approve(rules, batch["id"], seen=0)
    assert approved["status"] == "approved" and not approved.get("already_decided")
    resume_id = approved["resume_job_id"]
    for card in approved["approvals"]:
        assert card["status"] == "approved" and card["resume_job_id"] == resume_id and card["decisions"] == 1
    assert sum(1 for row in audit(store) if row["tool"] == "approval approve") == 2
    # a second click (and a bare one) is a no-op
    assert approval_batch.approve(rules, batch["id"], seen=0)["already_decided"]
    assert approval_batch.approve(rules, batch["id"])["already_decided"]
    assert count(store, "SELECT COUNT(*) FROM jobs WHERE prompt LIKE 'Approval batch #%granted%'") == 1
    assert not [i for i in needs_you.needs_you(store) if i["kind"] in ("approval", "approval_batch")]

    # the one resume turn runs each command once
    resume = start(store, resume_id)
    first = rules.decide(resume, bash(ASKS))
    assert first.decision == "allow" and first.approval_id == a
    assert rules.decide(resume, bash(ASKS_B)).approval_id == b
    assert rules.get(a)["status"] == "consumed" and rules.get(b)["status"] == "consumed"
    again = rules.decide(resume, bash(ASKS))                             # one-time: a second run asks again
    assert again.decision == "deny" and again.effect == "ask" and again.approval_id not in (a, b)


def test_batch_from_commands_raises_cards_and_refuses_never_rules(tmp_path):
    store, bot, rules = setup(tmp_path)
    job = running(store, bot)
    rules.add_rule(bot_id=None, effect="never", kind="shell", pattern="e2e-c")
    with pytest.raises(BatchError, match="never allowed"):
        approval_batch.create(rules, job, commands=[ASKS, ASKS_C], cwd=WORK)
    assert count(store, "SELECT COUNT(*) FROM approvals") == 0           # nothing carded
    batch = approval_batch.create(rules, job, commands=[ASKS, ASKS_B, "ls -la"], cwd=WORK)
    assert len(batch["approvals"]) == 2 and batch["allowed"] == ["ls -la"]
    resume_id = approval_batch.approve(rules, batch["id"], seen=0)["resume_job_id"]
    resume = start(store, resume_id)
    # the card's fingerprint is the one the gate sees when the bot runs the command in the same place
    assert rules.decide(resume, bash(ASKS)).decision == "allow"
    assert rules.decide(resume, bash(ASKS_B)).decision == "allow"


def test_batch_needs_two_own_open_cards_and_not_yolo(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, b, c) = cards_in(store, rules, bot, ASKS, ASKS_B, ASKS_C)
    with pytest.raises(BatchError) as one:
        approval_batch.create(rules, job, ids=[a])
    assert one.value.status == 400
    rules.deny(c, follow_up=False, seen=0)
    with pytest.raises(BatchError, match="denied"):
        approval_batch.create(rules, job, ids=[a, c])
    other = store.get_bot(store.create_bot("Bea", "", "claude", None).id)
    _, (theirs,) = cards_in(store, rules, other, ASKS)
    with pytest.raises(BatchError) as foreign:
        approval_batch.create(rules, job, ids=[a, theirs])
    assert foreign.value.status == 404
    approval_batch.create(rules, job, ids=[a, b])
    with pytest.raises(BatchError, match="already in batch"):
        approval_batch.create(rules, job, ids=[a, b])
    store.update_bot(bot.id, approval_mode="yolo")
    with pytest.raises(BatchError, match="YOLO"):
        approval_batch.create(rules, job, commands=[ASKS, ASKS_B], cwd=WORK)


def test_deny_batch_denies_each_card_finally(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, b) = cards_in(store, rules, bot, ASKS, ASKS_B)
    batch = approval_batch.create(rules, job, ids=[a, b])
    denied = approval_batch.deny(rules, batch["id"], note="not today", follow_up=False, seen=0)
    assert denied["status"] == "denied"
    assert all(card["status"] == "denied" and card["owner_note"] == "not today" for card in denied["approvals"])
    assert approval_batch.deny(rules, batch["id"], seen=0)["already_decided"]
    assert approval_batch.approve(rules, batch["id"], seen=0)["already_decided"]
    assert rules.decide(job, bash(ASKS)).effect == "never"               # the owner's no stands in that turn
    with pytest.raises(BatchError, match="final"):
        approval_batch.reask(rules, job, a)


def test_deny_batch_wakes_the_bot_once_to_carry_on(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, b) = cards_in(store, rules, bot, ASKS, ASKS_B)
    batch = approval_batch.create(rules, job, ids=[a, b])
    store.finish(job.id, JobStatus.INCOMPLETE, outcome=f"waiting_on_user: approval batch #{batch['id']}")
    denied = approval_batch.deny(rules, batch["id"], note="no posts", seen=0)
    followups = {card["followup_job_id"] for card in denied["approvals"]}
    assert len(followups) == 1 and None not in followups
    follow = start(store, followups.pop())
    assert "batch" in follow.prompt and "no posts" in follow.prompt
    assert rules.decide(follow, bash(ASKS_B)).effect == "never"        # refused without a card there too
    assert sum(1 for row in audit(store) if row["tool"] == "approval deny") == 2


def test_card_decided_alone_is_skipped_by_the_batch(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, b, c) = cards_in(store, rules, bot, ASKS, ASKS_B, ASKS_C)
    batch = approval_batch.create(rules, job, ids=[a, b, c])
    rules.deny(c, follow_up=False, seen=0)
    approved = approval_batch.approve(rules, batch["id"], seen=0)
    status = {card["id"]: card["status"] for card in approved["approvals"]}
    assert status == {a: "approved", b: "approved", c: "denied"}


def test_agent_and_owner_endpoints(settings, normal_permissions):
    with Desk(settings) as d:
        bot = d.bot("A")
        job, agent = run_job(d.store, bot)
        rules = d.app.state.scheduler.rules
        a = rules.decide(job, bash(ASKS)).approval_id
        b = rules.decide(job, bash(ASKS_B)).approval_id
        made = d.client.post("/v1/agent/approvals/batch", headers=agent, json={"ids": [a, b], "note": "two posts"})
        assert made.status_code == 201, made.text
        batch = made.json()["id"]
        assert d.client.post("/v1/agent/approvals/batch", headers=MASTER, json={"ids": [a, b]}).status_code == 401
        mine = d.client.get("/v1/agent/approvals", headers=agent).json()
        assert {item["batch_id"] for item in mine} == {batch}
        listed = [i for i in d.client.get("/v1/needs-you", headers=MASTER).json() if i["kind"] == "approval_batch"]
        assert listed[0]["batch_id"] == batch and listed[0]["actions"] == ["approve_batch", "deny_batch"]
        d.store.finish(job.id, JobStatus.INCOMPLETE, outcome="waiting_on_user: batch")
        ok = d.client.post(f"/v1/approval-batches/{batch}/approve", headers=MASTER, json={"seen": 0})
        assert ok.status_code == 200 and ok.json()["status"] == "approved"
        again = d.client.post(f"/v1/approval-batches/{batch}/approve", headers=MASTER, json={"seen": 0})
        assert again.status_code == 200 and again.json()["already_decided"]
        assert d.client.post("/v1/approval-batches/999/approve", headers=MASTER).status_code == 404


# --- 3. re-ask ---

def test_reask_expired_card_brings_it_to_the_top_with_the_note_once_an_hour(tmp_path):
    store, bot, rules = setup(tmp_path)
    _job, (a, b) = cards_in(store, rules, bot, ASKS, ASKS_B)
    with closing(store._connect()) as db:
        db.execute("UPDATE approvals SET expires_at='2026-01-01T00:00:00+00:00' WHERE id=?", (a,))
    rules.expire()
    assert rules.get(a)["status"] == "expired"
    later = running(store, bot)
    item = approval_batch.reask(rules, later, a, note="needed for the release")
    assert item["status"] == "pending" and item["reask_note"] == "needed for the release" and item["reasks"] == 1
    assert item["job_id"] == str(_job.id)               # 0.12.72 review: it stays with the turn that first asked
    first = needs_you.needs_you(store)[0]
    assert first["kind"] == "approval" and first["approval_id"] == a and first["reasked"]
    assert "needed for the release" in first["ask"] and first["id"].endswith(":r1")
    assert count(store, "SELECT COUNT(*) FROM notify_events WHERE key=?", f"p:{a}:pending:r1") == 1
    with pytest.raises(BatchError) as nag:
        approval_batch.reask(rules, later, a)
    assert nag.value.status == 429
    with closing(store._connect()) as db:
        db.execute("UPDATE approvals SET reasked_at=? WHERE id=?", ((now() - timedelta(hours=2)).isoformat(), a))
    assert approval_batch.reask(rules, later, a)["reasks"] == 2
    # a still-pending card can be re-asked too; approving it resumes the turn that first asked
    assert approval_batch.reask(rules, later, b)["status"] == "pending"


def test_reask_refuses_denied_decided_and_foreign_cards(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, b) = cards_in(store, rules, bot, ASKS, ASKS_B)
    rules.deny(a, follow_up=False, seen=0)
    with pytest.raises(BatchError, match="denied by the owner; a denied card is final") as denied:
        approval_batch.reask(rules, job, a)
    assert denied.value.status == 409
    store.finish(job.id, JobStatus.INCOMPLETE, outcome="waiting_on_user: x")
    rules.approve(b, seen=0)
    with pytest.raises(BatchError, match="approved"):
        approval_batch.reask(rules, job, b)
    other = store.get_bot(store.create_bot("Bea", "", "claude", None).id)
    with pytest.raises(BatchError) as foreign:
        approval_batch.reask(rules, running(store, other), b)
    assert foreign.value.status == 404


def test_reask_endpoint_codes(settings, normal_permissions):
    with Desk(settings) as d:
        bot = d.bot("A")
        job, agent = run_job(d.store, bot)
        rules = d.app.state.scheduler.rules
        a = rules.decide(job, bash(ASKS)).approval_id
        b = rules.decide(job, bash(ASKS_B)).approval_id
        ok = d.client.post(f"/v1/agent/approvals/{a}/reask", headers=agent, json={"note": "still needed"})
        assert ok.status_code == 200 and ok.json()["reask_note"] == "still needed"
        assert d.client.post(f"/v1/agent/approvals/{a}/reask", headers=agent, json={}).status_code == 429
        rules.deny(b, follow_up=False, seen=0)
        denied = d.client.post(f"/v1/agent/approvals/{b}/reask", headers=agent, json={})
        assert denied.status_code == 409 and "final" in denied.json()["detail"]
        assert d.client.post("/v1/agent/approvals/99999/reask", headers=agent, json={}).status_code == 404


# --- bot-task and the prompt line ---

def _bot_task():
    loader = importlib.machinery.SourceFileLoader("bot_task_cli", str(ROOT / "bin/bot-task"))
    spec = importlib.util.spec_from_loader("bot_task_cli", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_bot_task_batch_and_reask_commands(monkeypatch, capsys):
    cli = _bot_task()
    calls = []

    def fake(method, path, body=None):
        calls.append((method, path, body))
        if path.endswith("/batch"):
            return {"id": 5, "approvals": [3, 4], "allowed": []}
        return {"id": 3, "status": "pending", "batch_id": None}

    monkeypatch.setattr(cli, "call", fake)
    assert cli.main(["approvals", "batch", "3", "#4", "--note", "release"]) == 0
    assert calls[-1] == ("POST", "/v1/agent/approvals/batch", {"ids": [3, 4], "commands": [], "note": "release"})
    assert cli.main(["approvals", "batch", "--command", "a", "--command", "b", "--cwd", "/w"]) == 0
    assert calls[-1][2] == {"ids": [], "commands": ["a", "b"], "note": None, "cwd": "/w"}
    assert cli.main(["approvals", "reask", "#3", "--note", "why"]) == 0
    assert calls[-1] == ("POST", "/v1/agent/approvals/3/reask", {"note": "why"})
    out = capsys.readouterr().out
    assert "batch #5 asked" in out and "#3 asked again" in out
    assert "approvals batch" in cli.HELP and "approvals reask" in cli.HELP


def test_system_prompt_tells_bots_to_batch_and_reask():
    system = _read_default("system.md")
    assert "bot-task approvals batch" in system and "bot-task approvals reask" in system


# --- 0.12.72 review fixes ---

def _expire(store, *ids, status=None):
    with closing(store._connect()) as db:
        for approval in ids:
            db.execute("UPDATE approvals SET expires_at=? WHERE id=?",
                       ((now() - timedelta(minutes=1)).isoformat(), approval))
            if status:
                db.execute("UPDATE approvals SET status=? WHERE id=?", (status, approval))


def _batched(store, *ids):
    with closing(store._connect()) as db:
        return [db.execute("SELECT batch_id FROM approvals WHERE id=?", (a,)).fetchone()[0] for a in ids]


def test_batch_approve_skips_a_card_that_timed_out_and_shows_it_for_rerun(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, b, c) = cards_in(store, rules, bot, ASKS, ASKS_B, ASKS_C)
    batch = approval_batch.create(rules, job, ids=[a, b, c])
    _expire(store, c)                                   # timed out since the batch was shown (not yet swept)
    item = next(i for i in needs_you.needs_you(store) if i["kind"] == "approval_batch")
    assert [x["approval_id"] for x in item["commands"]] == [a, b]
    store.finish(job.id, JobStatus.INCOMPLETE, outcome="waiting_on_user: batch")
    approved = approval_batch.approve(rules, batch["id"], seen=0)
    assert approved["granted"] == [a, b] and approved["needs_rerun"] == [c]
    card = rules.get(c)
    assert card["status"] == "pending" and card["resume_job_id"] is None and card["decisions"] == 0
    assert card["grant_expires_at"] is None
    rules.expire()
    singles = {i["approval_id"]: i for i in needs_you.needs_you(store) if i["kind"] == "approval"}
    assert singles[c]["actions"] == ["rerun", "deny"]   # shown on its own, needing a Re-run
    resume = start(store, approved["resume_job_id"])
    blocked = rules.decide(resume, bash(ASKS_C))
    assert blocked.decision == "deny" and blocked.effect == "ask"      # no grant for the expired card


def test_batch_with_only_expired_cards_grants_nothing_and_closes(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, b) = cards_in(store, rules, bot, ASKS, ASKS_B)
    batch = approval_batch.create(rules, job, ids=[a, b])
    _expire(store, a, b)
    rules.expire()
    assert not [i for i in needs_you.needs_you(store) if i["kind"] == "approval_batch"]
    out = approval_batch.approve(rules, batch["id"], seen=0)
    assert out["status"] == "expired" and out["granted"] == [] and sorted(out["needs_rerun"]) == [a, b]
    assert all(rules.get(x)["status"] == "expired" and rules.get(x)["decisions"] == 0 for x in (a, b))
    assert count(store, "SELECT COUNT(*) FROM jobs WHERE prompt LIKE 'Approval batch #%granted%'") == 0


def test_reopened_previously_approved_card_is_not_granted_twice_by_the_batch(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, b) = cards_in(store, rules, bot, ASKS, ASKS_B)
    batch = approval_batch.create(rules, job, ids=[a, b])
    store.finish(job.id, JobStatus.INCOMPLETE, outcome="waiting_on_user: batch")
    first = rules.approve(a, seen=0)                     # approved on its own
    assert first["status"] == "approved" and first["decisions"] == 1
    with closing(store._connect()) as db:                # its grant lapsed unused: re-opened as expired
        db.execute("UPDATE approvals SET grant_expires_at=? WHERE id=?", ((now() - timedelta(minutes=1)).isoformat(), a))
    rules.expire()
    assert rules.get(a)["status"] == "expired" and rules.get(a)["resume_job_id"] is None
    approved = approval_batch.approve(rules, batch["id"], seen=0)
    assert approved["granted"] == [b] and approved["needs_rerun"] == [a]
    assert rules.get(a)["decisions"] == 1 and rules.get(a)["status"] == "expired"
    # the same even if it is pending again (re-opened): decisions > 0 is never granted from a batch
    job2, (c, d) = cards_in(store, rules, bot, ASKS_C, "curl -sS -m 3 -X POST http://192.0.2.1:9/e2e-d")
    batch2 = approval_batch.create(rules, job2, ids=[c, d])
    with closing(store._connect()) as db:
        db.execute("UPDATE approvals SET decisions=1 WHERE id=?", (c,))
    assert approval_batch.approve(rules, batch2["id"], seen=0)["granted"] == [d]
    assert rules.get(c)["status"] == "pending" and rules.get(c)["decisions"] == 1
    # and a card decided once cannot be batched at all
    job3, (e,) = cards_in(store, rules, bot, "curl -sS -m 3 -X POST http://192.0.2.1:9/e2e-e")
    with pytest.raises(BatchError, match="decided once"):
        approval_batch.create(rules, job3, ids=[a, e])


def _refused_whole(store, rules, job, ids, match):
    before = count(store, "SELECT COUNT(*) FROM approvals")
    states = {a: dict(rules.get(a)) for a in ids}
    with pytest.raises(BatchError, match=match):
        approval_batch.create(rules, job, ids=ids)
    assert count(store, "SELECT COUNT(*) FROM approval_batches") == 0
    assert count(store, "SELECT COUNT(*) FROM approvals") == before
    for a, was in states.items():                       # no card raised or changed
        assert dict(rules.get(a)) == was


def test_batch_of_ids_refuses_sudo_and_git_guard_cards(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, sudo, push) = cards_in(store, rules, bot, ASKS, "sudo tee /etc/cron.d/job", "git push origin main")
    assert rules.get(sudo)["preset"] == "system" and rules.get(push)["preset"] == "git-guard"
    _refused_whole(store, rules, job, [a, sudo], "sudo or protected git")
    _refused_whole(store, rules, job, [a, push], "sudo or protected git")


def test_batch_of_ids_refuses_non_shell_tools_and_push_plans(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, b, c) = cards_in(store, rules, bot, ASKS, ASKS_B, ASKS_C)
    with closing(store._connect()) as db:
        db.execute("UPDATE approvals SET tool='Write', summary='Write: /tmp/x' WHERE id=?", (b,))
        db.execute("UPDATE approvals SET push_plan='[{}]' WHERE id=?", (c,))
    _refused_whole(store, rules, job, [a, b], "not a shell command")
    _refused_whole(store, rules, job, [a, c], "not a shell command")


@pytest.mark.parametrize("effect", ["review", "auto-merge", "never"])
def test_batch_of_ids_refuses_cards_now_reviewed_merged_or_never(tmp_path, monkeypatch, effect):
    store, bot, rules = setup(tmp_path)
    job, (a, b) = cards_in(store, rules, bot, ASKS, ASKS_B)
    real = rules.evaluate

    def evaluate(job, action):
        if "e2e-b" in (action.command or "") and action.cwd is None:   # only the card's full (unsplit) reading
            return effect, None, "judged now"
        return real(job, action)

    monkeypatch.setattr(rules, "evaluate", evaluate)
    _refused_whole(store, rules, job, [a, b], "own review|never allowed")


def test_batch_of_ids_refuses_a_card_hit_by_a_new_never_rule(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, b) = cards_in(store, rules, bot, ASKS, ASKS_B)
    rules.add_rule(bot_id=None, effect="never", kind="shell", pattern="e2e-b")
    _refused_whole(store, rules, job, [a, b], "never allowed")


def test_batch_of_commands_refuses_sudo_and_protected_git_steps(tmp_path):
    store, bot, rules = setup(tmp_path)
    job = running(store, bot)
    for step in ("sudo tee /etc/cron.d/job", "git push origin main"):
        with pytest.raises(BatchError):
            approval_batch.create(rules, job, commands=[ASKS, step], cwd=WORK)
    assert count(store, "SELECT COUNT(*) FROM approvals") == 0


def test_reask_keeps_the_card_with_its_own_job_assignment_source_and_task(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a,) = cards_in(store, rules, bot, ASKS)
    before = rules.get(a)
    other = store.create("work", "claude", bot_id=bot.id, source="routine")
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(other.id),))
    item = approval_batch.reask(rules, store.get(other.id), a, note="still needed")
    for key in ("job_id", "assignment_id", "source", "task_key", "input_hash"):
        assert item[key] == before[key], key
    assert item["reask_note"] == "still needed" and item["reasks"] == 1
    store.finish(job.id, JobStatus.INCOMPLETE, outcome="waiting_on_user: x")
    approved = rules.approve(a, seen=0)
    assert store.get(approved["resume_job_id"]).origin_job_id == job.id


def test_batch_reuse_of_a_timed_out_card_respects_the_hourly_reask_limit(tmp_path):
    store, bot, rules = setup(tmp_path)
    job, (a, b) = cards_in(store, rules, bot, ASKS, ASKS_B)
    _expire(store, a)
    rules.expire()
    approval_batch.reask(rules, job, a)                 # re-asked just now
    _expire(store, a)
    rules.expire()
    with pytest.raises(BatchError) as nag:
        approval_batch.create(rules, job, ids=[a, b])
    assert nag.value.status == 429
    assert count(store, "SELECT COUNT(*) FROM approval_batches") == 0 and _batched(store, a, b) == [None, None]
    # once the hour passed it can be batched, and that counts as its re-ask for the next hour
    with closing(store._connect()) as db:
        db.execute("UPDATE approvals SET reasked_at=? WHERE id=?", ((now() - timedelta(hours=2)).isoformat(), a))
    batch = approval_batch.create(rules, job, ids=[a, b])
    assert rules.get(a)["status"] == "pending" and rules.get(a)["batch_id"] == batch["id"]
    with pytest.raises(BatchError) as again:
        approval_batch.reask(rules, job, a)
    assert again.value.status == 429


def test_batch_reaches_the_email_digest_and_routing(tmp_path):
    from botoffice import email_policy, notify
    assert email_policy.NOUNS[("approval_batch", "pending")] == ("approval_batch", "approval_batches")
    store, bot, rules = setup(tmp_path)
    job, (a, b) = cards_in(store, rules, bot, ASKS, ASKS_B)
    batch = approval_batch.create(rules, job, ids=[a, b])
    prefs = notify.get_prefs(store)
    email_policy.route_all(store, prefs)
    key = f"pb:{batch['id']}:pending"
    routed = {row[0]: row[1] for row in _rows(store, "SELECT key, route FROM notify_events")}
    assert routed[key] == "digest"
    item = next(i for i in needs_you.needs_you(store) if i["kind"] == "approval_batch")
    assert item["id"] == key                             # the needs-you item is the routed event
    with closing(store._connect()) as db:
        assert email_policy.event_task(db, key, str(job.id)) == rules.get(a)["task_key"]
    lines = email_policy.digest_lines(store, prefs, now() - timedelta(days=1))
    assert any(line["kind"] == "one_approval_batch" and line["bot_id"] == str(bot.id) for line in lines), lines
    assert email_policy.item_base(f"{key}:r2") == f"pb:{batch['id']}"


def _rows(store, sql):
    with closing(store._connect()) as db:
        return db.execute(sql).fetchall()


# --- tri-state per-bot Permissions ---

def test_per_bot_permissions_inherit_normal_yolo(tmp_path):
    store, bot, rules = setup(tmp_path, mode=None)
    assert bot.approval_mode == "inherit" and yolo.enabled(store, bot.id)          # office YOLO (default)
    store.update_bot(bot.id, approval_mode="normal")                                # explicit normal wins
    assert not yolo.enabled(store, bot.id)
    assert rules.decide(running(store, bot), bash(ASKS)).effect == "ask"
    store.set_meta("approval_mode", "normal")
    store.update_bot(bot.id, approval_mode="yolo")                                  # explicit yolo wins
    assert yolo.enabled(store, bot.id)
    store.update_bot(bot.id, approval_mode="inherit")
    assert not yolo.enabled(store, bot.id)
    store.set_meta("approval_mode", "yolo")
    assert yolo.enabled(store, bot.id)


def test_stored_normal_was_the_old_default_and_becomes_inherit_once(tmp_path):
    from botoffice.store import PERMISSION_MIGRATION
    store, ada, _ = setup(tmp_path, mode=None)
    bo = store.create_bot("Bo", "", "claude", None)
    cy = store.create_bot("Cy", "", "claude", None)
    with closing(store._connect()) as db:             # as stored by 0.12.71: normal (the default) and yolo
        db.execute("UPDATE bots SET approval_mode='normal' WHERE id IN (?,?)", (str(ada.id), str(bo.id)))
        db.execute("UPDATE bots SET approval_mode='yolo' WHERE id=?", (str(cy.id),))
        db.execute("DELETE FROM meta WHERE key=?", (PERMISSION_MIGRATION,))
    store = JobStore(tmp_path / "db.sqlite3")
    assert [store.get_bot(b.id).approval_mode for b in (ada, bo, cy)] == ["inherit", "inherit", "yolo"]
    store.update_bot(bo.id, approval_mode="normal")     # an explicit choice after the upgrade stays
    store = JobStore(tmp_path / "db.sqlite3")
    assert store.get_bot(bo.id).approval_mode == "normal" and not yolo.enabled(store, bo.id)
    assert yolo.enabled(store, ada.id)


def test_bot_permissions_api_and_ui_offer_same_as_office(settings):
    with Desk(settings) as d:
        bot = d.bot("A")
        assert d.client.get(f"/v1/bots/{bot.id}", headers=MASTER).json()["approval_mode"] == "inherit"
        for mode in ("normal", "yolo", "inherit"):
            out = d.client.patch(f"/v1/bots/{bot.id}", headers=MASTER, json={"approval_mode": mode})
            assert out.status_code == 200 and out.json()["approval_mode"] == mode
        assert d.client.patch(f"/v1/bots/{bot.id}", headers=MASTER, json={"approval_mode": "x"}).status_code == 422
    page = (ROOT / "src/botoffice/static/bot-office.html").read_text()
    assert ('<option value="inherit">Same as office</option><option value="normal">Ask me to approve commands'
            '</option><option value="yolo">YOLO — don\'t ask me to approve commands</option>') in page
    assert 'bot.approval_mode || "inherit"' in page and "function botYolo(bot)" in page

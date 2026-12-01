"""0.12.73: one grant, one resume turn. Live Nov 30 - Dec 1 (#285, #340 Chief of Staff, #363 Engineering Lead):
each card woke its bot 2-4 times with the same "Approval #N granted by the owner..." prompt. Each wake was a new
grant. The resume turn ran, judged the step obsolete (the prompt invites that) and skipped it. resume_ended then
re-opened the card as 'expired', which notified the owner and put it back in Needs you as Re-run. The owner's
Re-run granted it again and woke the bot with the same prompt. A resume turn that answered without using its
grant now closes the card for good. Only a resume turn that never answered (failed, cancelled) leaves it
approvable again."""
from contextlib import closing

import pytest
from test_approve_once import card, resumes
from test_policy_2_0_12_47 import ASKS, audit, bash, running, setup, start

from botoffice import approval_batch
from botoffice.domain import JobStatus
from botoffice.needs_you import _approvals

pytestmark = pytest.mark.usefixtures("normal_permissions")


def needs_you_ids(store):
    items: list[dict] = []
    with closing(store._connect()) as db:
        bots = {row["id"]: dict(row) for row in db.execute("SELECT * FROM bots")}
        _approvals(db, bots, items, store)
    return {item.get("approval_id") for item in items if item.get("kind") == "approval"}


def notified(store, approval):
    with closing(store._connect()) as db:
        return db.execute("SELECT COUNT(*) FROM notify_events WHERE key=?", (f"p:{approval}:expired",)).fetchone()[0]


@pytest.mark.parametrize("status,outcome", [(JobStatus.SUCCEEDED, "done"),
                                            (JobStatus.INCOMPLETE, "waiting_on_user: #340 obsolete and skipped")])
def test_resume_turn_that_skips_closes_the_card_for_good(tmp_path, status, outcome):
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    resume = start(store, rules.approve(approval, seen=0)["resume_job_id"])
    store.finish(resume.id, status, outcome=outcome)     # the bot said the step is obsolete and skipped it
    assert rules.resume_ended(store.get(resume.id)) == [approval]
    item = rules.get(approval)
    assert item["status"] == "settled" and item["grant_expires_at"] is None
    assert item["resume_job_id"] == str(resume.id)       # it still names the one resume turn it had
    # not offered to the owner again: no expired notification, not in Needs you
    assert notified(store, approval) == 0
    assert approval not in needs_you_ids(store)
    texts = [m.text for m in store.list_messages(bot.id)]
    assert any(t.startswith(f"Approval #{approval} closed: the resume turn did not run") for t in texts)
    assert any(row["tool"] == "approval unused" and "card closed" in row["policy"] for row in audit(store))
    # every approve route is a no-op: the live Re-run (seen + rerun), a bare approve, a stale click
    for kwargs in ({"seen": 1, "rerun": True}, {}, {"seen": 0}, {"seen": 1}):
        assert rules.approve(approval, **kwargs)["already_decided"], kwargs
    rules.expire()                                       # the backstop does not re-open it either
    assert rules.get(approval)["status"] == "settled"
    assert resumes(store, approval) == (1, 1)
    assert rules.resume_ended(store.get(resume.id)) == []


def test_live_sequence_wakes_the_bot_once(tmp_path):
    # #340: approve 8:33 PM, skipped; Re-run 10:17 PM, skipped; Re-run 8:59 AM. Now only the first one runs.
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    for _ in range(3):
        result = rules.approve(approval, seen=int(rules.get(approval)["decisions"] or 0), rerun=True)
        if result.get("already_decided"):
            continue
        resume = start(store, result["resume_job_id"])
        store.finish(resume.id, JobStatus.INCOMPLETE, outcome="waiting_on_user: obsolete and skipped")
        rules.resume_ended(store.get(resume.id))
    assert resumes(store, approval) == (1, 1)
    with closing(store._connect()) as db:
        prompts = db.execute("SELECT COUNT(*) FROM jobs WHERE prompt LIKE ?",
                             (f"Approval #{approval} granted%",)).fetchone()[0]
    assert prompts == 1


def test_backstop_closes_an_answered_resume_turn_too(tmp_path):
    # resume_ended missed (e.g. an exception after finish): _reconcile_ended closes it the same way
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    resume = start(store, rules.approve(approval, seen=0)["resume_job_id"])
    store.finish(resume.id, JobStatus.SUCCEEDED, outcome="done")
    assert rules.expire() == 1
    assert rules.get(approval)["status"] == "settled"
    assert notified(store, approval) == 0 and approval not in needs_you_ids(store)
    assert rules.approve(approval, seen=1, rerun=True)["already_decided"]
    assert resumes(store, approval) == (1, 1)


@pytest.mark.parametrize("status", [JobStatus.FAILED, JobStatus.CANCELLED])
def test_resume_turn_that_never_answered_still_reruns(tmp_path, status):
    # the bot never saw the grant (provider failure, cancelled): the owner's Re-run is still offered, once
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    resume = start(store, rules.approve(approval, seen=0)["resume_job_id"])
    store.finish(resume.id, status, error="provider error")
    assert rules.resume_ended(store.get(resume.id)) == [approval]
    item = rules.get(approval)
    assert item["status"] == "expired" and item["resume_job_id"] is None
    assert approval in needs_you_ids(store)
    again = rules.approve(approval, seen=1, rerun=True)
    assert again["status"] == "approved" and not again.get("already_decided")
    assert rules.decide(start(store, again["resume_job_id"]), bash(ASKS)).decision == "allow"
    assert rules.get(approval)["status"] == "consumed"
    assert resumes(store, approval) == (2, 2)


def test_the_step_needed_later_gets_a_new_card(tmp_path):
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    resume = start(store, rules.approve(approval, seen=0)["resume_job_id"])
    store.finish(resume.id, JobStatus.SUCCEEDED, outcome="done")
    rules.resume_ended(store.get(resume.id))
    later = rules.decide(running(store, bot), bash(ASKS))
    assert later.approval_id not in (None, approval)
    assert rules.get(later.approval_id)["status"] == "pending"
    assert rules.get(approval)["status"] == "settled"


def test_batch_resume_turn_that_skips_closes_every_card(tmp_path):
    store, bot, rules = setup(tmp_path)
    origin = running(store, bot)
    created = approval_batch.create(rules, origin, commands=[ASKS, ASKS + " -o /dev/null"])
    store.finish(origin.id, JobStatus.INCOMPLETE, outcome="waiting_on_user: batch")
    approved = approval_batch.approve(rules, created["id"], seen=0)
    assert sorted(approved["granted"]) == sorted(created["approvals"])
    resume = start(store, approved["resume_job_id"])
    store.finish(resume.id, JobStatus.SUCCEEDED, outcome="done")
    assert sorted(rules.resume_ended(store.get(resume.id))) == sorted(created["approvals"])
    for approval in created["approvals"]:
        assert rules.get(approval)["status"] == "settled"
        assert rules.approve(approval, seen=1, rerun=True)["already_decided"]


def test_resume_prompt_says_a_skip_closes_the_card():
    from botoffice.rules import resume_prompt
    text = resume_prompt(7, "Bash: true")
    assert "If it is no longer needed, skip it and say why" in text and "new card" in text

"""0.12.73: one grant, one resume turn. Live Nov 30 - Dec 1 (#285, #340 Chief of Staff, #363 Engineering Lead):
each card woke its bot 2-4 times with the same "Approval #N granted by the owner..." prompt. The resume turn judged
the step obsolete and skipped it; resume_ended re-opened the card as 'expired' (owner notified, Re-run), and each
Re-run woke the bot again. Now the resume turn declines explicitly (``bot-task approvals skip N``) and the card
closes for good. Review fix: only an explicit skip closes a card. A resume turn that just ends (out of turns,
blocked on something else, an empty reply) never reached the step, so its card stays for the owner's Re-run; a
not_done resume turn that auto-continues hands its grant to the continuation."""
import asyncio
from contextlib import closing
from datetime import timedelta

import pytest
from test_approve_once import card, resumes
from test_auto_continue import NOT_DONE, ReplyAdapter
from test_policy_2_0_12_47 import ASKS, WORK, audit, bash, running, setup, start

from botoffice import approval_batch
from botoffice.domain import JobStatus
from botoffice.needs_you import _approvals
from botoffice.rules import resume_prompt
from botoffice.scheduler import Scheduler
from botoffice.store import JobStore, approval_card, now

pytestmark = pytest.mark.usefixtures("normal_permissions")


def needs_you(store):
    items: list[dict] = []
    with closing(store._connect()) as db:
        bots = {row["id"]: dict(row) for row in db.execute("SELECT * FROM bots")}
        _approvals(db, bots, items, store)
    return {item.get("approval_id"): item for item in items if item.get("kind") == "approval"}


def notified(store, approval):
    with closing(store._connect()) as db:
        return db.execute("SELECT COUNT(*) FROM notify_events WHERE key=?", (f"p:{approval}:expired",)).fetchone()[0]


def resumed(store, rules, approval, **kwargs):
    return start(store, rules.approve(approval, **kwargs)["resume_job_id"])


def age(store, job_id, minutes=5):
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET finished_at=? WHERE id=?",
                   ((now() - timedelta(minutes=minutes)).isoformat(), str(job_id)))


# --- P1 regression: an answered turn is not a declined step ---

@pytest.mark.parametrize("status,outcome", [
    (JobStatus.INCOMPLETE, "not_done: ran out of turns on the earlier work"),
    (JobStatus.INCOMPLETE, "blocked: needs a login for another tool"),
    (JobStatus.INCOMPLETE, "waiting_on_user: a question"),
    (JobStatus.SUCCEEDED, "done"),                       # an empty "(no reply)" turn too
])
def test_resume_turn_that_ends_without_skip_keeps_the_card_for_rerun(tmp_path, status, outcome):
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    resume = resumed(store, rules, approval, seen=0)
    store.finish(resume.id, status, outcome=outcome)
    assert rules.resume_ended(store.get(resume.id)) == [approval]
    item = rules.get(approval)
    assert item["status"] == "expired" and item["resume_job_id"] is None and not item["skipped_at"]
    assert notified(store, approval) == 1 and needs_you(store)[approval]["actions"] == ["rerun", "deny"]
    # the owner's Re-run grants it again and the step runs: never lost
    again = rules.approve(approval, seen=1, rerun=True)
    assert again["status"] == "approved" and not again.get("already_decided")
    assert rules.decide(start(store, again["resume_job_id"]), bash(ASKS)).decision == "allow"
    assert rules.get(approval)["status"] == "consumed"
    assert resumes(store, approval) == (2, 2)


def test_backstop_also_keeps_an_answered_card_for_rerun(tmp_path):
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    resume = resumed(store, rules, approval, seen=0)
    store.finish(resume.id, JobStatus.SUCCEEDED, outcome="done")
    # just finished: left to the turn's own _finish (auto-continue hand-off, skip) for a grace period
    assert rules.expire() == 0 and rules.get(approval)["status"] == "approved"
    age(store, resume.id)
    assert rules.expire() == 1
    item = rules.get(approval)
    assert item["status"] == "expired" and item["resume_job_id"] is None
    assert approval in needs_you(store)


@pytest.mark.parametrize("status", [JobStatus.FAILED, JobStatus.CANCELLED])
def test_backstop_reopens_a_failed_turn_at_once(tmp_path, status):
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    resume = resumed(store, rules, approval, seen=0)
    store.finish(resume.id, status, error="provider error")
    assert rules.expire() == 1 and rules.get(approval)["status"] == "expired"


def test_batch_turn_that_runs_one_keeps_the_others(tmp_path):
    # review scenario 3: the turn runs A and ends; B was approved too and must not be closed unrun
    store, bot, rules = setup(tmp_path)
    origin = running(store, bot)
    first, second = ASKS, ASKS + " -o /dev/null"
    created = approval_batch.create(rules, origin, commands=[first, second], cwd=WORK)
    store.finish(origin.id, JobStatus.INCOMPLETE, outcome="waiting_on_user: batch")
    approved = approval_batch.approve(rules, created["id"], seen=0)
    resume = start(store, approved["resume_job_id"])
    assert rules.decide(resume, bash(first)).decision == "allow"
    store.finish(resume.id, JobStatus.INCOMPLETE, outcome="not_done: out of turns")
    [a] = [n for n in created["approvals"] if rules.get(n)["status"] == "consumed"]
    [b] = [n for n in created["approvals"] if n != a]
    assert rules.resume_ended(store.get(resume.id)) == [b]
    assert rules.get(a)["status"] == "consumed" and rules.get(b)["status"] == "expired"
    assert needs_you(store)[b]["actions"] == ["rerun", "deny"]


# --- the explicit skip closes the card for good ---

def test_skip_closes_the_card_for_good(tmp_path):
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    resume = resumed(store, rules, approval, seen=0)
    out = approval_batch.skip(rules, resume, approval, note="already done another way")
    assert out["status"] == "settled" and out["skipped_at"] and out["skip_note"] == "already done another way"
    store.finish(resume.id, JobStatus.SUCCEEDED, outcome="done")
    assert rules.resume_ended(store.get(resume.id)) == []
    age(store, resume.id)
    rules.expire()
    item = rules.get(approval)
    assert item["status"] == "settled" and item["grant_expires_at"] is None
    assert item["resume_job_id"] == str(resume.id)
    assert notified(store, approval) == 0 and approval not in needs_you(store)
    shown = approval_card(store, item)
    assert shown["skipped"] and shown["skip_note"] == "already done another way"
    texts = [m.text for m in store.list_messages(bot.id)]
    assert any(t.startswith(f"Approval #{approval} closed: the bot skipped the approved step") for t in texts)
    assert any(row["tool"] == "approval skipped" and "card closed" in row["policy"] for row in audit(store))
    for kwargs in ({"seen": 1, "rerun": True}, {}, {"seen": 0}, {"seen": 1}):
        assert rules.approve(approval, **kwargs)["already_decided"], kwargs
    assert resumes(store, approval) == (1, 1)


def test_live_sequence_with_skip_wakes_the_bot_once(tmp_path):
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    for _ in range(3):
        result = rules.approve(approval, seen=int(rules.get(approval)["decisions"] or 0), rerun=True)
        if result.get("already_decided"):
            continue
        resume = start(store, result["resume_job_id"])
        approval_batch.skip(rules, resume, approval, note="obsolete")
        store.finish(resume.id, JobStatus.INCOMPLETE, outcome="waiting_on_user: obsolete and skipped")
        rules.resume_ended(store.get(resume.id))
    assert resumes(store, approval) == (1, 1)


def test_skip_only_from_the_turn_holding_the_grant(tmp_path):
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    with pytest.raises(approval_batch.BatchError):        # pending: nothing granted to skip
        approval_batch.skip(rules, running(store, bot), approval)
    resume = resumed(store, rules, approval, seen=0)
    with pytest.raises(approval_batch.BatchError):        # another turn of the same bot
        approval_batch.skip(rules, running(store, bot), approval)
    other = store.get_bot(store.create_bot("Bea", "", "claude", None).id)
    with pytest.raises(approval_batch.BatchError) as exc:  # another bot
        approval_batch.skip(rules, running(store, other), approval)
    assert exc.value.status == 404
    assert rules.decide(resume, bash(ASKS)).decision == "allow"
    with pytest.raises(approval_batch.BatchError, match="already ran"):
        approval_batch.skip(rules, resume, approval)


def test_step_needed_later_gets_a_new_card_and_a_second_skip_goes_to_the_owner(tmp_path):
    # review P2: ask, approve, skip, ask again cannot loop: the second skip within the hour is refused
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    resume = resumed(store, rules, approval, seen=0)
    approval_batch.skip(rules, resume, approval)
    store.finish(resume.id, JobStatus.SUCCEEDED, outcome="done")
    later = running(store, bot)
    second = rules.decide(later, bash(ASKS)).approval_id
    assert second not in (None, approval) and rules.get(second)["status"] == "pending"
    store.finish(later.id, JobStatus.INCOMPLETE, outcome=f"waiting_on_user: approval #{second}")
    again = resumed(store, rules, second, seen=0)
    with pytest.raises(approval_batch.BatchError) as exc:
        approval_batch.skip(rules, again, second)
    assert exc.value.status == 429 and rules.get(second)["status"] == "approved"
    store.finish(again.id, JobStatus.SUCCEEDED, outcome="done")
    assert rules.resume_ended(store.get(again.id)) == [second]
    assert rules.get(second)["status"] == "expired"       # back to the owner, Re-run


def test_batch_skip_closes_only_the_named_card(tmp_path):
    store, bot, rules = setup(tmp_path)
    origin = running(store, bot)
    created = approval_batch.create(rules, origin, commands=[ASKS, ASKS + " -o /dev/null"], cwd=WORK)
    store.finish(origin.id, JobStatus.INCOMPLETE, outcome="waiting_on_user: batch")
    resume = start(store, approval_batch.approve(rules, created["id"], seen=0)["resume_job_id"])
    a, b = created["approvals"]
    approval_batch.skip(rules, resume, a, note="not needed")
    store.finish(resume.id, JobStatus.SUCCEEDED, outcome="done")
    assert rules.resume_ended(store.get(resume.id)) == [b]
    assert rules.get(a)["status"] == "settled" and rules.get(b)["status"] == "expired"


# --- a card decided once and asked again is approved with Re-run, never a no-op Approve ---

def test_card_asked_again_after_rerun_shows_rerun_and_runs(tmp_path):
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    resume = resumed(store, rules, approval, seen=0)
    store.finish(resume.id, JobStatus.INCOMPLETE, outcome="not_done: out of turns")
    rules.resume_ended(store.get(resume.id))
    later = running(store, bot)                         # the bot asks again: the same card, pending again
    assert rules.decide(later, bash(ASKS)).approval_id == approval
    store.finish(later.id, JobStatus.INCOMPLETE, outcome=f"waiting_on_user: approval #{approval}")
    item = needs_you(store)[approval]
    assert item["state"] == "pending" and item["actions"] == ["rerun", "deny"]
    assert rules.approve(approval, seen=1)["already_decided"]          # a plain Approve does nothing
    granted = rules.approve(approval, seen=1, rerun=True)             # what the Re-run button sends
    assert rules.decide(start(store, granted["resume_job_id"]), bash(ASKS)).decision == "allow"


# --- a not_done resume turn hands its grant to the auto-continue turn ---

def test_not_done_resume_turn_hands_the_grant_to_its_continuation(settings):
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    adapter = ReplyAdapter([NOT_DONE, "done\nBOT-OFFICE-STATUS: done"])
    scheduler = Scheduler(store, settings, {"codex": adapter})
    rules = scheduler.rules
    bot = store.get_bot(store.create_bot("Ada", "", "codex", None).id)
    origin = store.create("work", "codex", bot_id=bot.id, source="chat")
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(origin.id),))
    approval = rules.decide(store.get(origin.id), bash(ASKS)).approval_id
    store.finish(origin.id, JobStatus.INCOMPLETE, outcome=f"waiting_on_user: approval #{approval}")
    resume_id = rules.approve(approval, seen=0)["resume_job_id"]
    job = store.claim(("desktop-1",), {"codex"})
    assert str(job.id) == resume_id
    asyncio.run(scheduler._execute(0, job))
    assert store.get(job.id).status == JobStatus.INCOMPLETE
    item = rules.get(approval)
    assert item["status"] == "approved" and item["resume_job_id"] not in (None, resume_id)
    follow = store.get(item["resume_job_id"])
    assert follow.continued_from is not None and str(follow.origin_job_id) == str(origin.id)
    assert notified(store, approval) == 0 and approval not in needs_you(store)
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(follow.id),))
    assert rules.decide(store.get(follow.id), bash(ASKS)).decision == "allow"
    assert rules.get(approval)["status"] == "consumed"
    assert resumes(store, approval) == (1, 1)


def test_resume_prompts_name_the_skip_command():
    text = resume_prompt(7, "Bash: true")
    assert "bot-task approvals skip 7 --note WHY" in text and "Re-run" not in text
    batch = approval_batch.batch_resume_prompt(3, [{"id": 8, "summary": "Bash: true"}], None)
    assert "bot-task approvals skip N --note WHY" in batch

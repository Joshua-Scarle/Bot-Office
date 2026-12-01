"""0.12.65: approving a card twice resumes the bot once. Live Nov 30: the owner's browser POSTed approve twice
(#273, #285); the first resume turn ended unused 8 s later, re-opening the card, so the second POST ran as a
Re-run and the bot was resumed twice. Approve/deny are now idempotent: a decided card, or one decided again
since the click was shown (seen), is a no-op that says already_decided."""
import threading
from contextlib import closing

import pytest
from teamkit import MASTER, Desk, run_job
from test_policy_2_0_12_47 import ASKS, audit, bash, running, setup, start

from botoffice import questions
from botoffice.domain import JobStatus

pytestmark = pytest.mark.usefixtures("normal_permissions")  # 0.12.72: these tests assume Permissions "normal"


def resumes(store, approval):
    """(owner approve audit rows, resume turns) for one card."""
    grants = sum(1 for row in audit(store) if row["tool"] == "approval approve"
                 and row["summary"].startswith(f"#{approval} "))
    with closing(store._connect()) as db:
        turns = db.execute("SELECT COUNT(*) FROM jobs WHERE prompt LIKE ?",
                           (f"Approval #{approval} granted%",)).fetchone()[0]
    return grants, turns


def card(store, bot):
    """An asked card whose turn ended waiting on the owner."""
    origin = running(store, bot)
    approval = rules_of(store).decide(origin, bash(ASKS)).approval_id
    store.finish(origin.id, JobStatus.INCOMPLETE, outcome=f"waiting_on_user: approval #{approval}")
    return approval


def rules_of(store):
    from botoffice.rules import Rules
    return Rules(store)


def test_double_approve_grants_and_resumes_once(tmp_path):
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    first = rules.approve(approval, seen=0)
    assert first["status"] == "approved" and first["resume_job_id"] and not first.get("already_decided")
    second = rules.approve(approval, seen=0)
    assert second["already_decided"] and second["resume_job_id"] == first["resume_job_id"]
    third = rules.approve(approval)            # no seen (scripts, an old page): approved is decided too
    assert third["already_decided"]
    assert resumes(store, approval) == (1, 1)


def test_concurrent_approves_resume_once(tmp_path):
    store, bot, _ = setup(tmp_path)
    approval = card(store, bot)
    gate = threading.Barrier(6)
    results, errors = [], []

    def click(seen):
        try:
            gate.wait()
            results.append(rules_of(store).approve(approval, seen=seen))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=click, args=(seen,)) for seen in (0, 0, 0, None, None, None)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert sum(1 for item in results if not item.get("already_decided")) == 1
    assert len({item["resume_job_id"] for item in results}) == 1
    assert resumes(store, approval) == (1, 1)


def test_deny_after_approve_is_a_no_op(tmp_path):
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    approved = rules.approve(approval, seen=0)
    before = [m.text for m in store.list_messages(bot.id)]
    denied = rules.deny(approval, note="no", seen=0)
    assert denied["already_decided"] and denied["status"] == "approved" and denied["owner_note"] is None
    assert rules.deny(approval)["already_decided"]
    assert rules.get(approval)["resume_job_id"] == approved["resume_job_id"]
    assert [m.text for m in store.list_messages(bot.id)] == before
    assert not any(row["tool"] == "approval deny" for row in audit(store))
    # and the other way round: approve after deny does nothing
    other_bot = store.get_bot(store.create_bot("Bea", "", "claude", None).id)
    other = card(store, other_bot)
    rules.deny(other, follow_up=False, seen=0)
    assert rules.approve(other, seen=0)["already_decided"] and rules.get(other)["status"] == "denied"
    assert rules.deny(other, seen=0)["already_decided"]
    assert resumes(store, other) == (0, 0)


def test_expired_card_reruns_once_and_a_second_click_is_a_no_op(tmp_path):
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    # the live case: approve, the resume turn ends unused (card re-opens as expired), the second click lands.
    # 0.12.73: only a resume turn that never answered (here: failed) re-opens it; one that answered closes it
    resume = start(store, rules.approve(approval, seen=0)["resume_job_id"])
    store.finish(resume.id, JobStatus.FAILED, error="provider error")
    assert rules.resume_ended(store.get(resume.id)) == [approval]
    item = rules.get(approval)
    assert item["status"] == "expired" and item["decisions"] == 1
    stale = rules.approve(approval, seen=0)     # the double click, shown when the card was still pending
    assert stale["already_decided"] and stale["status"] == "expired"
    assert resumes(store, approval) == (1, 1)
    # without the explicit Re-run (a bare approve, or seen alone) a card decided once is not granted again
    assert rules.approve(approval, seen=1)["already_decided"]
    assert rules.approve(approval, rerun=True)["already_decided"]      # Re-run needs the seen the card showed
    assert resumes(store, approval) == (1, 1)
    # Re-run from the card as it now shows: one more grant and resume turn
    rerun = rules.approve(approval, seen=1, rerun=True)
    assert rerun["status"] == "approved" and not rerun.get("already_decided")
    assert resumes(store, approval) == (2, 2)
    # a second click on the Re-run is a no-op (with or without seen)
    assert rules.approve(approval, seen=1, rerun=True)["already_decided"]
    assert rules.approve(approval)["already_decided"]
    assert resumes(store, approval) == (2, 2)


def test_timed_out_card_still_approves(tmp_path):
    # a card that timed out unanswered was never decided: the click shown on it (seen=0) still runs it
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    with closing(store._connect()) as db:
        db.execute("UPDATE approvals SET expires_at='2026-01-01T00:00:00+00:00' WHERE id=?", (approval,))
    rules.expire()
    assert rules.get(approval)["status"] == "expired"
    assert not rules.approve(approval, seen=0).get("already_decided")
    assert resumes(store, approval) == (1, 1)


def test_endpoints_answer_200_with_already_decided(settings):
    with Desk(settings) as d:
        bot = d.bot("A")
        job, _ = run_job(d.store, bot)
        rules = d.app.state.scheduler.rules
        approval = rules.decide(job, bash(ASKS)).approval_id
        d.store.finish(job.id, JobStatus.INCOMPLETE, outcome="waiting_on_user: x")
        cards = [item for item in d.client.get("/v1/needs-you", headers=MASTER).json() if item["kind"] == "approval"]
        assert cards[0]["decisions"] == 0
        first = d.client.post(f"/v1/approvals/{approval}/approve", headers=MASTER, json={"seen": 0})
        assert first.status_code == 200 and not first.json().get("already_decided")
        again = d.client.post(f"/v1/approvals/{approval}/approve", headers=MASTER, json={"seen": 0})
        assert again.status_code == 200 and again.json()["already_decided"]
        bare = d.client.post(f"/v1/approvals/{approval}/approve", headers=MASTER)   # no body still works
        assert bare.status_code == 200 and bare.json()["already_decided"]
        deny = d.client.post(f"/v1/approvals/{approval}/deny", headers=MASTER, json={"seen": 0})
        assert deny.status_code == 200 and deny.json()["already_decided"]
        assert resumes(d.store, approval) == (1, 1)


def test_question_answered_twice_reaches_the_bot_once(settings):
    payload = {"prompt": "Which?", "options": [{"label": "One", "value": "1"}, {"label": "Two"}]}
    with Desk(settings) as d:
        bot = d.bot("A")
        item = questions.create(d.store, bot.id, None, payload)
        url = f"/v1/bots/{bot.id}/questions/{item['id']}/answer"
        body = {"steps": [{"selected": ["One"]}]}
        first = d.client.post(url, headers=MASTER, json=body)
        assert first.status_code == 200, first.text
        second = d.client.post(url, headers=MASTER, json=body)
        assert second.status_code == 200 and second.json()["already_decided"]
        texts = [m.text for m in d.store.list_messages(bot.id) if m.role == "user"]
        assert sum(1 for text in texts if text.startswith("[Answer to your question]")) == 1


def test_gate_alert_dismissed_twice_is_fine(tmp_path):
    store, bot, rules = setup(tmp_path)
    job = running(store, bot)
    assert rules.decide(job, bash("cat /srv/bo/data/token")).preset == "secrets"
    alert = rules.alerts()[0]["id"]
    assert rules.dismiss_alert(alert) is True
    assert rules.dismiss_alert(alert) is True
    assert rules.dismiss_alert(alert + 999) is False
    assert rules.alerts() == []


def test_bare_approve_after_reopen_does_not_grant_again(tmp_path):
    # review item 1: approve (decisions 0 -> 1), the resume turn ends unused, the card re-opens as expired with
    # resume_job_id NULL; a second approve without seen (API client, script, retry, old page) must not resume
    store, bot, rules = setup(tmp_path)
    approval = card(store, bot)
    resume = start(store, rules.approve(approval)["resume_job_id"])     # first approve, no seen either
    store.finish(resume.id, JobStatus.FAILED, error="provider error")  # 0.12.73: never answered, so re-opened
    rules.resume_ended(store.get(resume.id))
    item = rules.get(approval)
    assert item["status"] == "expired" and item["resume_job_id"] is None and item["decisions"] == 1
    again = rules.approve(approval)
    assert again["already_decided"] and again["status"] == "expired"
    assert resumes(store, approval) == (1, 1)


def test_every_reopen_path_needs_an_explicit_rerun(tmp_path):
    # review item 3: each path that re-opens a card to expired (resume turn ended unused, resume turn
    # cancelled/failed seen by the backstop, unused grant lapsed) leaves it refusing a bare approve
    store, bot, rules = setup(tmp_path)

    def reopened(how):
        other = store.get_bot(store.create_bot(f"R{how}", "", "claude", None).id)
        approval = card(store, other)
        resume = rules.approve(approval, seen=0)["resume_job_id"]
        if how == "ended":
            job = start(store, resume)
            store.finish(job.id, JobStatus.FAILED, error="provider error")   # 0.12.73: answered ones close
            rules.resume_ended(store.get(job.id))
        elif how == "cancelled":
            with closing(store._connect()) as db:
                db.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (resume,))
            rules.expire()
        else:
            with closing(store._connect()) as db:
                db.execute("UPDATE approvals SET grant_expires_at='2026-01-01T00:00:00+00:00' WHERE id=?",
                           (approval,))
            rules.expire()
        item = rules.get(approval)
        assert item["status"] == "expired" and item["resume_job_id"] is None and item["decisions"] > 0, how
        return approval

    for how in ("ended", "cancelled", "lapsed"):
        approval = reopened(how)
        assert rules.approve(approval)["already_decided"], how
        assert rules.approve(approval, seen=0)["already_decided"], how
        assert resumes(store, approval) == (1, 1), how


def test_endpoint_bare_approve_after_reopen_is_a_no_op_and_rerun_runs(settings):
    with Desk(settings) as d:
        bot = d.bot("A")
        job, _ = run_job(d.store, bot)
        rules = d.app.state.scheduler.rules
        approval = rules.decide(job, bash(ASKS)).approval_id
        d.store.finish(job.id, JobStatus.INCOMPLETE, outcome="waiting_on_user: x")
        resume = d.client.post(f"/v1/approvals/{approval}/approve", headers=MASTER).json()["resume_job_id"]
        with closing(d.store._connect()) as db:
            db.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (resume,))
        rules.expire()
        assert rules.get(approval)["status"] == "expired"
        bare = d.client.post(f"/v1/approvals/{approval}/approve", headers=MASTER)
        assert bare.status_code == 200 and bare.json()["already_decided"]
        stale = d.client.post(f"/v1/approvals/{approval}/approve", headers=MASTER, json={"seen": 1})
        assert stale.status_code == 200 and stale.json()["already_decided"]
        assert resumes(d.store, approval) == (1, 1)
        rerun = d.client.post(f"/v1/approvals/{approval}/approve", headers=MASTER, json={"seen": 1, "rerun": True})
        assert rerun.status_code == 200 and not rerun.json().get("already_decided")
        assert resumes(d.store, approval) == (2, 2)


def test_late_answer_to_a_closed_question_is_an_error_not_already_decided(settings):
    # review item 2: only an answered question is already_decided; one closed without an answer (superseded
    # by a newer question, rewound, skipped) answers 409 as before, so the owner sees the answer did not land
    payload = {"prompt": "Which?", "options": [{"label": "One", "value": "1"}, {"label": "Two"}]}
    with Desk(settings) as d:
        bot = d.bot("A")
        old = questions.create(d.store, bot.id, None, payload)
        questions.create(d.store, bot.id, None, payload)        # supersedes the first (closed as skipped)
        assert questions.get(d.store, old["id"])["status"] == "skipped"
        late = d.client.post(f"/v1/bots/{bot.id}/questions/{old['id']}/answer", headers=MASTER,
                             json={"steps": [{"selected": ["One"]}]})
        assert late.status_code == 409, late.text
        assert "already_decided" not in late.text
        texts = [m.text for m in d.store.list_messages(bot.id) if m.role == "user"]
        assert not any(text.startswith("[Answer to your question]") for text in texts)

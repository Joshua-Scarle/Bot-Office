"""1.0.20.3 (Bot-Office#11, the owner on Dec 5): no pointless wake-ups and no piles of queued ones.

A reply from another bot with no content (empty, "(no reply)", a quiet status-only line) is still copied into
the asker's chat but does not wake it; a failed or unfinished reply, and one an open task waits on, still
wakes. A bot has at most one queued reply wake-up: a further reply is merged into it."""
from contextlib import closing

import pytest
from test_bot_reply_wake import ASYNC, Desk
from test_continuation import save

from botoffice import quiet

ANSWER = "The number is 7.\nBOT-OFFICE-STATUS: done — checked the answer against the source, it matches"
FINISH = "Used the answer.\nBOT-OFFICE-STATUS: done — wrote the report, ran the check: it passes"


def _asker(desk_ref):
    """Asks the peer on its first turn, then finishes."""
    turns = []

    def asker(job):
        turns.append(job)
        if len(turns) == 1:
            desk_ref[0].ask(job)
            return ASYNC
        return FINISH
    return asker


def _decisions(desk):
    with closing(desk.store._connect()) as db:
        return [row[0] for row in db.execute("SELECT wake_decision FROM agent_message_origin ORDER BY rowid")]


def _context(desk, bot):
    with closing(desk.store._connect()) as db:
        return [row[0] for row in db.execute("SELECT text FROM queued_context WHERE bot_id=?", (str(bot.id),))]


def _copies(desk):
    return [m for m in desk.store.list_messages(desk.asker_bot.id, include_hidden=True)
            if m.role == "assistant" and m.source == "inbox" and (m.sender or "").startswith("from ")]


@pytest.mark.parametrize("text,expected", [
    ("", True), (None, True), ("(no reply)", True), ("  (no reply)  ", True),
    ("BOT-OFFICE-STATUS: done — nothing new", True), ("**BOT-OFFICE-STATUS: done**", True),
    ("The number is 7.", False), ("ok", False), ("Nothing new here, but the build is red.", False),
])
def test_no_content(text, expected):
    assert quiet.no_content(text) is expected


@pytest.mark.parametrize("peer", [
    "BOT-OFFICE-STATUS: done — nothing new",
    "BOT-OFFICE-STATUS: done",
    "(no reply)\nBOT-OFFICE-STATUS: done — nothing new",
])
def test_a_reply_without_content_is_copied_but_does_not_wake(settings, peer):
    ref = [None]
    desk = ref[0] = Desk(settings, _asker(ref), peer=peer)
    desk.start_chat()
    jobs = desk.all()
    assert [str(j.bot_id) == str(desk.asker_bot.id) for j in jobs] == [True, False]  # ask, peer's turn; no wake
    assert not desk.jobs_of(desk.asker_bot, source="wakeup")
    [copy] = _copies(desk)  # the record stays in the asker's chat
    assert copy.text == "(no reply)" and copy.sender == "from Peer"
    assert _decisions(desk) == ["no content"]
    assert any("no reply text" in line for line in _context(desk, desk.asker_bot))  # for its next real turn
    assert desk.book.wake_for_replies(desk.asker_bot.id) == 0  # decided once


@pytest.mark.parametrize("peer", [
    ANSWER,  # a real reply
    "BOT-OFFICE-STATUS: blocked — no access",  # unfinished, even with no text
    "Could not reach the server.\nBOT-OFFICE-STATUS: blocked — no access",
])
def test_a_real_or_unfinished_reply_still_wakes(settings, peer):
    ref = [None]
    desk = ref[0] = Desk(settings, _asker(ref), peer=peer)
    desk.start_chat()
    desk.all()
    [wake] = desk.jobs_of(desk.asker_bot, source="wakeup")
    assert wake.auto_kind == "wakeup"
    assert _decisions(desk) == ["woke"]


def test_a_failed_reply_is_never_without_content(settings):
    book = Desk(settings, "x").book
    with closing(book.store._connect()) as db:
        for status in ("failed", "incomplete", "cancelled"):
            assert not book._reply_without_content(db, "b", {"status": status, "reply_text": "", "target": "Peer"}, None)
        assert book._reply_without_content(db, "b", {"status": "succeeded", "reply_text": "", "target": "Peer"}, None)


def test_a_task_waiting_on_the_bot_is_still_resumed_by_an_empty_reply(settings):
    ref = [None]
    desk = ref[0] = Desk(settings, _asker(ref), peer="BOT-OFFICE-STATUS: done — nothing new")
    save(desk.store, evidence=False)
    item = desk.book.create(desk.asker_bot.id, {"title": "Report", "goal": "write it", "start": True})
    desk.next()
    assert desk.book.get(item.id).status == "waiting_on_bot"
    desk.next()  # the peer's empty reply: the task waits on it, so it resumes the task
    woken = [j for j in desk.store.list() if j.assignment_id == item.id and j.source == "wakeup"]
    assert len(woken) == 1 and desk.book.get(item.id).status == "active"


def test_a_second_reply_merges_into_the_queued_reply_wake_up(settings):
    peer = lambda job: f"Answer from {desk.store.get_bot(job.bot_id).name}: 7.\nBOT-OFFICE-STATUS: done — " \
                       "checked the answer against the source, it matches"
    turns = []

    def asker(job):
        turns.append(job)
        if len(turns) == 1:  # one turn asks two bots
            desk.ask(job)
            desk.scheduler.turns.post_agent_message(desk.store.get_bot(job.bot_id), other, "what is the colour?",
                                                    str(job.id), mode="queue")
            return ASYNC
        return FINISH

    desk = Desk(settings, asker, peer=peer)
    other = desk.store.create_bot("Peer2", "", "codex", None)
    desk.start_chat()
    desk.next()  # the asker's turn: two messages
    desk.next()  # Peer answers: a reply wake-up is queued
    [wake] = desk.jobs_of(desk.asker_bot, source="wakeup")
    desk.next()  # Peer2 answers while that wake-up still waits: merged into it, no second job
    [merged] = desk.jobs_of(desk.asker_bot, source="wakeup")
    assert merged.id == wake.id
    assert "Answer from Peer: 7." in merged.prompt and "Answer from Peer2: 7." in merged.prompt
    assert merged.prompt.count("Carry on with the work that was waiting for it.") == 1
    assert merged.prompt.rstrip().endswith("do not send an acknowledgement or thanks back.")
    assert _decisions(desk) == ["woke", "merged"]
    with closing(desk.store._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM wakeups WHERE job_id=? AND status='fired'",
                          (str(wake.id),)).fetchone()[0] == 2
    desk.all()  # one turn reads both
    assert len(desk.jobs_of(desk.asker_bot, source="wakeup")) == 1


def test_a_held_reply_wake_up_still_takes_the_next_reply(settings):
    """A reply wake-up held by pacing is still queued and not started: the next reply joins it."""
    from datetime import timedelta

    from botoffice import continuation
    from botoffice.store import now
    desk = Desk(settings, "x")
    book, bot = desk.book, desk.asker_bot
    with closing(desk.store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        reply = {"target": "Bea", "status": "succeeded", "reply_text": "answer 0", "error": None, "failure_kind": None}
        assert book._queue_reply_wake(db, str(bot.id), reply, None) == 1
        [job_id] = [row[0] for row in db.execute("SELECT id FROM jobs WHERE bot_id=? AND source='wakeup'", (str(bot.id),))]
        continuation.hold(db, job_id, "paced: test", now() + timedelta(minutes=5), now())
        assert book._queue_reply_wake(db, str(bot.id), {**reply, "reply_text": "answer 1"}, None) == 0
        db.commit()
        [prompt] = [row[0] for row in db.execute("SELECT prompt FROM jobs WHERE bot_id=? AND source='wakeup'",
                                                 (str(bot.id),))]
    assert "answer 0" in prompt and "answer 1" in prompt

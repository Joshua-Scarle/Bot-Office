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
    # 1.0.20.4 (review #8): real content riding along with a status line is content
    ("Nothing new here, but the build is red.\nBOT-OFFICE-STATUS: done", False),
    ("![chart](out/chart.png)", False),  # image markup is content (review #5)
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


# --- 1.0.20.4: review fixes (quietwakes-review #3, #4, #5, #8) ---

def _reply(n, who="Bea", **extra):
    return {"target": who, "status": "succeeded", "reply_text": f"answer {n}", "error": None, "failure_kind": None,
            **extra}


def _wake_jobs(db, bot):
    return db.execute("SELECT id, prompt, assignment_id, status FROM jobs WHERE bot_id=? AND source='wakeup' "
                      "ORDER BY created_at, id", (str(bot.id),)).fetchall()


def _active_task(desk, title):
    item = desk.book.create(desk.asker_bot.id, {"title": title, "goal": "finish it"})
    with closing(desk.store._connect()) as db:
        db.execute("UPDATE assignments SET status='active' WHERE id=?", (str(item.id),))
        db.commit()
    return str(item.id)


def test_a_reply_for_another_task_gets_its_own_wake_up(settings):
    """Review #4: a reply is merged only into a queued reply wake-up on the same task, so the reply's own task
    gets its own wake-up checks (and is set active by its own wake-up)."""
    desk = Desk(settings, "x")
    book, bot = desk.book, desk.asker_bot
    first, second = _active_task(desk, "Report"), _active_task(desk, "Chart")
    with closing(desk.store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        assert book._reply_wake(db, str(bot.id), _reply(0), first) == "woke"
        assert book._reply_wake(db, str(bot.id), _reply(1), second) == "woke"  # another task: its own turn
        assert book._reply_wake(db, str(bot.id), _reply(2), first) == "merged"  # the same task: merged
        assert book._reply_wake(db, str(bot.id), _reply(3), None) == "woke"  # a plain chat reply: its own too
        assert book._reply_wake(db, str(bot.id), _reply(4), None) == "merged"
        db.commit()
        jobs = {j["assignment_id"]: j["prompt"] for j in _wake_jobs(db, bot)}
    assert len(jobs) == 3 and set(jobs) == {first, second, None}
    assert "answer 0" in jobs[first] and "answer 2" in jobs[first] and "answer 1" not in jobs[first]
    assert "answer 1" in jobs[second] and "answer 2" not in jobs[second]
    assert "answer 3" in jobs[None] and "answer 4" in jobs[None]


def test_no_merge_into_the_wake_up_of_a_task_that_is_no_longer_active(settings):
    """Review #3: a queued reply wake-up whose task was stopped or paused since takes no further reply (the
    claim would cancel it): the reply goes through a wake-up of its own and its checks."""
    desk = Desk(settings, "x")
    book, bot = desk.book, desk.asker_bot
    task = _active_task(desk, "Report")
    with closing(desk.store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        assert book._reply_wake(db, str(bot.id), _reply(0), task) == "woke"
        db.execute("UPDATE assignments SET status='waiting_on_user' WHERE id=?", (task,))  # paused meanwhile
        assert book._reply_wake(db, str(bot.id), _reply(1), task) != "merged"
        db.commit()
        jobs = _wake_jobs(db, bot)
    assert "answer 1" not in jobs[0]["prompt"]


def _two_replies_merged(settings):
    """The asker asks Peer and Peer2 in one turn; both answer while the reply wake-up waits: one job, merged."""
    peer = lambda job: f"Answer from {desk.store.get_bot(job.bot_id).name}: 7.\nBOT-OFFICE-STATUS: done — " \
                       "checked the answer against the source, it matches"
    turns = []

    def asker(job):
        turns.append(job)
        if len(turns) == 1:
            desk.ask(job)
            desk.scheduler.turns.post_agent_message(desk.store.get_bot(job.bot_id), other, "what is the colour?",
                                                    str(job.id), mode="queue")
            return ASYNC
        return FINISH

    desk = Desk(settings, asker, peer=peer)
    other = desk.store.create_bot("Peer2", "", "codex", None)
    desk.start_chat()
    desk.next()
    desk.next()
    desk.next()
    [wake] = desk.jobs_of(desk.asker_bot, source="wakeup")
    assert _decisions(desk) == ["woke", "merged"]
    return desk, wake


def _cancel(desk, job_id, error):
    with closing(desk.store._connect()) as db:
        db.execute("UPDATE jobs SET status='cancelled', finished_at=?, error=? WHERE id=?",
                   (desk.store.get(job_id).created_at.isoformat(), error, str(job_id)))
        db.commit()


@pytest.mark.parametrize("error", ["not run: its assignment is waiting_on_user", "assignment stopped"])
def test_replies_of_a_reply_wake_up_cancelled_before_it_started_are_woken_again(settings, error):
    """Review #3: the claim's task gate (or a stop, a cleanup) can cancel a queued reply wake-up after replies
    were merged into it. They are not lost: they are woken again (once), and one new turn reads them."""
    desk, wake = _two_replies_merged(settings)
    _cancel(desk, wake.id, error)
    desk.scheduler._requeue_cancelled_replies()  # the scheduler tick (also run by wake_for_replies)
    assert _decisions(desk) == ["woke", "merged"]  # decided afresh: one new turn, the second merged into it
    [new] = [j for j in desk.jobs_of(desk.asker_bot, source="wakeup") if str(j.id) != str(wake.id)]
    assert new.status.value == "queued"
    assert "Answer from Peer: 7." in new.prompt and "Answer from Peer2: 7." in new.prompt
    # cancelled again before it starts: no second round (no loop), the decision says so
    _cancel(desk, new.id, error)
    assert desk.book.requeue_cancelled_replies() == []
    assert _decisions(desk) == ["cancelled", "cancelled"]
    assert len(desk.jobs_of(desk.asker_bot, source="wakeup")) == 2


def test_replies_of_a_reply_wake_up_the_owner_cancelled_are_not_woken_again(settings):
    desk, wake = _two_replies_merged(settings)
    desk.store.cancel(wake.id, reason="cancelled by you")
    assert desk.book.requeue_cancelled_replies() == []
    assert _decisions(desk) == ["cancelled", "cancelled"]
    assert desk.book.wake_for_replies(desk.asker_bot.id) == 0


def test_replies_of_a_reply_wake_up_that_ran_are_settled(settings):
    desk, wake = _two_replies_merged(settings)
    desk.all()
    assert desk.book.requeue_cancelled_replies() == []
    assert _decisions(desk) == ["woke", "merged"]
    with closing(desk.store._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM reply_wake_jobs WHERE settled=0").fetchone()[0] == 0


def test_an_image_only_reply_is_not_without_content(settings):
    """Review #5: the image markup is taken out of the chat copy, and a sidecar attachment leaves no text at all:
    a reply whose turn posted images or files still wakes the asker."""
    desk = Desk(settings, "x")
    book = desk.book
    reply_job = desk.store.create("hi", "codex", bot_id=desk.peer_bot.id, source="inbox")
    reply = {"status": "succeeded", "reply_text": "", "target": "Peer", "reply_job": str(reply_job.id)}
    with closing(desk.store._connect()) as db:
        assert book._reply_without_content(db, str(desk.asker_bot.id), reply, None)
        db.execute("INSERT INTO messages (bot_id,role,source,text,job_id,created_at,attachments) "
                   "VALUES (?,'assistant','inbox','',?,?,?)",
                   (str(desk.peer_bot.id), str(reply_job.id), reply_job.created_at.isoformat(),
                    '["2026-12-05-0123456789abcdef0123456789abcdef.png"]'))
        db.commit()
        assert not book._reply_without_content(db, str(desk.asker_bot.id), reply, None)
        # markup left in the stored reply text is content as well
        assert not book._reply_without_content(
            db, str(desk.asker_bot.id), {**reply, "reply_text": "![chart](out/chart.png)", "reply_job": None}, None)


def test_a_merge_past_the_size_limit_keeps_the_tail(settings, monkeypatch):
    """Review #8: past REPLY_WAKE_MAX_CHARS a merged reply is only named (it is in the chat), and the closing
    instruction stays the last thing in the prompt."""
    from botoffice.assignments import Assignments
    monkeypatch.setattr(Assignments, "REPLY_WAKE_MAX_CHARS", 1500)
    desk = Desk(settings, "x")
    book, bot = desk.book, desk.asker_bot
    with closing(desk.store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        assert book._reply_wake(db, str(bot.id), _reply(0), None) == "woke"
        assert book._reply_wake(db, str(bot.id), {**_reply(1, "Cy"), "reply_text": "long " * 600}, None) == "merged"
        db.commit()
        [job] = _wake_jobs(db, bot)
    prompt = job["prompt"]
    assert prompt.endswith(Assignments.REPLY_WAKE_TAIL) and prompt.count(Assignments.REPLY_WAKE_TAIL) == 1
    assert "answer 0" in prompt and "long long" not in prompt
    assert "Cy replied as well (too long to add here" in prompt
    assert len(prompt) <= 1500 + 200


def test_a_merge_names_the_reply_in_the_turns_chat_line(settings):
    """Review #8: the queued turn's chat line gains "; reply from <bot>" per merged reply, up to 500 characters."""
    desk = Desk(settings, "x")
    book, bot = desk.book, desk.asker_bot
    with closing(desk.store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        book._reply_wake(db, str(bot.id), _reply(0), None)
        book._reply_wake(db, str(bot.id), _reply(1, "Cy"), None)
        db.commit()
        [job] = _wake_jobs(db, bot)
        line = db.execute("SELECT id, text FROM messages WHERE job_id=? AND role='user' ORDER BY id LIMIT 1",
                          (job["id"],)).fetchone()
        assert line["text"] == "Reply from Bea; reply from Cy"
        db.execute("UPDATE messages SET text=? WHERE id=?", ("x" * 500, line["id"]))
        db.execute("BEGIN IMMEDIATE")
        book._reply_wake(db, str(bot.id), _reply(2, "Dee"), None)
        db.commit()
        assert db.execute("SELECT text FROM messages WHERE id=?", (line["id"],)).fetchone()[0] == "x" * 500


# --- 1.0.20.5 (Dec 5 usage audit): a pure acknowledgement or thanks wakes no one ---

PURE_ACKS = ["Thanks!", "Got it, thanks.", "Noted.", "Acknowledged.", "Sounds good, thanks.", "Roger",
             "Copy that.", "Understood, thanks.", "OK, thanks", "Got it — thanks 👍"]
SUBSTANCE = ["Thanks, but the build is red", "Noted — can you check #12?", "Thanks?", "Thanks! Next step: rerun it",
             "Noted, blocked on access", "Got it, the deploy failed", "Thanks for report.md", "The number is 7.",
             "Noted. " + "Thanks a lot. " * 8, "", "(no reply)"]


@pytest.mark.parametrize("text", PURE_ACKS + [f"{PURE_ACKS[0]}\nBOT-OFFICE-STATUS: done — nothing new"])
def test_pure_ack(text):
    assert quiet.pure_ack(text) is True


@pytest.mark.parametrize("text", SUBSTANCE)
def test_not_a_pure_ack(text):
    assert quiet.pure_ack(text) is False


DONE = "\nBOT-OFFICE-STATUS: done — replied to Test Bot"


@pytest.mark.parametrize("peer", ["Thanks!", "Got it, thanks.", "Copy that."])
def test_a_pure_ack_reply_is_copied_but_does_not_wake(settings, peer):
    ref = [None]
    desk = ref[0] = Desk(settings, _asker(ref), peer=peer + DONE)
    desk.start_chat()
    desk.all()
    assert not desk.jobs_of(desk.asker_bot, source="wakeup")
    [copy] = _copies(desk)  # the record stays in the asker's chat
    assert copy.sender == "from Peer" and peer in copy.text
    assert _decisions(desk) == ["ack only"]
    assert any("acknowledged the message you sent" in line for line in _context(desk, desk.asker_bot))


@pytest.mark.parametrize("peer", ["Thanks, but the build is red", "Noted — can you check #12?",
                                  "Thanks! The run failed, see out/log.txt"])
def test_a_reply_with_substance_or_a_question_still_wakes(settings, peer):
    ref = [None]
    desk = ref[0] = Desk(settings, _asker(ref), peer=peer + DONE)
    desk.start_chat()
    desk.all()
    [wake] = desk.jobs_of(desk.asker_bot, source="wakeup")
    assert wake.auto_kind == "wakeup"
    assert _decisions(desk) == ["woke"]


def test_a_task_waiting_on_the_bot_is_still_resumed_by_a_pure_ack(settings):
    ref = [None]
    desk = ref[0] = Desk(settings, _asker(ref), peer="Thanks!" + DONE)
    save(desk.store, evidence=False)
    item = desk.book.create(desk.asker_bot.id, {"title": "Report", "goal": "write it", "start": True})
    desk.next()
    assert desk.book.get(item.id).status == "waiting_on_bot"
    desk.next()  # the peer's "Thanks!": the task waits on it, so it resumes the task
    woken = [j for j in desk.store.list() if j.assignment_id == item.id and j.source == "wakeup"]
    assert len(woken) == 1 and desk.book.get(item.id).status == "active"


def test_a_failed_pure_ack_reply_is_not_silenced(settings):
    book = Desk(settings, "x").book
    with closing(book.store._connect()) as db:
        for status in ("failed", "incomplete", "cancelled"):
            assert not book._reply_pure_ack(db, "b", {"status": status, "reply_text": "Thanks!", "target": "Peer"}, None)

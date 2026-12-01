"""0.12.76: a steer that lands as a turn ends never loses the bot's reply.

Owner report (Dec 1 2026): Chief of Staff's job b63951c5 gave a reply (Claude ``result``), then two steers
the owner had sent while it was finishing reached the same Claude process, which answered each as a further
turn. Every ``result`` replaced the previous one and only the last ("Yes, the prompt above is for Gemini")
was posted: the reply holding the prompt never reached the chat. The fake CLIs below replay that race
deterministically: they read the steer from stdin before they print their result, so it is always
delivered after the reply is complete.
"""
import dataclasses
import json
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from botoffice import autocontinue
from botoffice.api import create_app
from botoffice.domain import JobStatus
from botoffice.providers.claude import ClaudeAdapter
from botoffice.providers.codex import CodexAdapter
from botoffice.store import JobStore
from botoffice.streaming import EventSink

H = {"Authorization": "Bearer test-token"}


def wait_for(predicate, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("timed out waiting for the fake provider")


def fake_script(tmp_path, name, source):
    path = tmp_path / name
    path.write_text("#!/usr/bin/env python3\n" + source)
    path.chmod(0o755)
    return str(path)


# A Claude CLI that is finishing its turn when the owner's steers arrive: it reads STEERS user lines
# (written by Bot-Office while the turn ran), prints its result, then answers each steer as a further
# turn of the same process (echo, then a result) - exactly what the job log of b63951c5 shows.
CLAUDE_LATE_STEER = '''
import json, sys
from pathlib import Path
if sys.argv[1:3] == ["auth", "status"]:
    print('{"loggedIn":true}'); sys.exit(0)
sys.stdin.readline()
print(json.dumps({"type":"system", "session_id":"session_123456"}), flush=True)
Path("ready").touch()
steers = [sys.stdin.readline() for _ in range(STEERS)]
REPLY_FILE
print(json.dumps({"type":"result", "result":"I have nothing left on this one.\\n\\nBOT-OFFICE-STATUS: done — nothing new",
                  "session_id":"session_123456"}), flush=True)
answers = ["Here is the prompt for Gemini:\\n\\n```\\nPlease list what you approved today.\\n```\\n\\n"
           "BOT-OFFICE-STATUS: waiting_on_user — Gemini's answer",
           "Yes, the prompt above is for Gemini.\\n\\nBOT-OFFICE-STATUS: waiting_on_user — Gemini's answer"]
for index, line in enumerate(steers):
    echo = json.loads(line); echo["isReplay"] = True
    print(json.dumps(echo), flush=True)
    print(json.dumps({"type":"result", "result":answers[index - len(steers)], "session_id":"session_123456"}), flush=True)
sys.stdin.read()
'''


def _claude_app(settings, tmp_path, steers, reply_file=""):
    settings = dataclasses.replace(settings, job_timeout=10)
    source = CLAUDE_LATE_STEER.replace("STEERS", str(steers)).replace("REPLY_FILE", reply_file)
    exe = fake_script(tmp_path, f"fake_claude_{steers}", source)
    return settings, create_app(settings, {"claude": ClaudeAdapter(executable=exe)})


def _chat(store, bot_id):
    return [m for m in store.list_messages(bot_id) if not m.pending]


def _replies(store, bot_id, count):
    """The bot's job replies once *count* are posted (a job's status turns before its reply is posted)."""
    def ready():
        found = [m for m in _chat(store, bot_id) if m.role == "assistant" and m.job_id is not None]
        return found if len(found) >= count else None
    found = wait_for(ready)
    time.sleep(0.3)  # and nothing more arrives
    return [m for m in _chat(store, bot_id) if m.role == "assistant" and m.job_id is not None]


def _start(client, settings, name):
    bot = client.post("/v1/bots", headers=H, json={"name": name, "engine": "claude", "reason": "test"}).json()
    jid = client.post(f"/v1/bots/{bot['id']}/messages", headers=H, json={"text": "start"}).json()["job"]["id"]
    ws = settings.data_dir / "workspaces" / jid
    wait_for(lambda: (ws / "ready").exists())
    return bot, jid, ws


def test_claude_reply_before_a_late_steer_is_posted(settings, tmp_path):
    settings, app = _claude_app(settings, tmp_path, 1)
    store = app.state.store
    with TestClient(app) as client:
        bot, jid, _ = _start(client, settings, "Chief")
        steer = client.post(f"/v1/bots/{bot['id']}/messages", headers=H,
                            json={"text": "give me the prompt to give it"}).json()["message"]
        wait_for(lambda: store.get(jid).status not in (JobStatus.QUEUED, JobStatus.RUNNING))
        assert store.get_message(steer["id"]).steer_status == "delivered"
        replies = _replies(store, bot["id"], 2)
        texts = [m.text for m in replies]
        # both replies reach the chat, in order, without their status lines
        assert texts == ["I have nothing left on this one.", "Yes, the prompt above is for Gemini."]
        assert steer["id"] < replies[0].id
        # the steer was answered within the turn: nothing was queued as another turn
        assert len(store.list()) == 1
        # the audit copy holds every reply of the turn, mid-turn ones first
        assert store.get(jid).reply_text == "I have nothing left on this one.\n\nYes, the prompt above is for Gemini."


def test_claude_two_late_steers_keep_all_three_replies(settings, tmp_path):
    """The incident itself: two quick steers, three results; the middle one held the prompt."""
    settings, app = _claude_app(settings, tmp_path, 2)
    store = app.state.store
    with TestClient(app) as client:
        bot, jid, ws = _start(client, settings, "Chief")
        first = client.post(f"/v1/bots/{bot['id']}/messages", headers=H,
                            json={"text": "I'll ask it, give me the prompt to give it"}).json()["message"]
        second = client.post(f"/v1/bots/{bot['id']}/messages", headers=H,
                             json={"text": "To gemini, that is"}).json()["message"]
        _replies(store, bot["id"], 3)
        chat = [m for m in _chat(store, bot["id"]) if m.job_id is not None or m.steer_job_id is not None]
        assistant = [m.text for m in chat if m.role == "assistant"]
        assert assistant[0] == "I have nothing left on this one."
        assert assistant[1].startswith("Here is the prompt for Gemini")
        assert "Please list what you approved today." in assistant[1]
        assert assistant[2] == "Yes, the prompt above is for Gemini."
        assert len(assistant) == 3
        assert {first["id"], second["id"]} <= {m.id for m in chat}
        job = store.get(jid)
        assert job.reply_text.endswith("\n\nYes, the prompt above is for Gemini.")
        assert job.reply_text.startswith("I have nothing left on this one.\n\nHere is the prompt for Gemini")
        assert job.status == JobStatus.INCOMPLETE  # the last reply's own status line decides the turn
        events = [e for e in store.list_events(jid) if e["kind"] in ("final", "steer")]
        assert [e["kind"] for e in events][:4] == ["final", "steer", "final", "steer"]
        # an auto-continue would hide the turn's end reply as a step; a reply posted mid-turn answered
        # the owner and is never hidden
        mid_turn = {m.id for m in chat if m.role == "assistant" and m.text != "Yes, the prompt above is for Gemini."}
        assert len(mid_turn) == 2
        with closing(store._connect()) as db:
            hidden = autocontinue.interim_reply(db, jid)
            db.rollback()
        assert not mid_turn & set(hidden)
        # the next turn's history shows the bot what the owner saw
        nxt = client.post(f"/v1/bots/{bot['id']}/messages", headers=H, json={"text": "What prompt?"}).json()
        nws = settings.data_dir / "workspaces" / nxt["job"]["id"]
        wait_for(lambda: (nws / "history.md").exists())
        history = (nws / "history.md").read_text()
        assert "Please list what you approved today." in history
        assert history.index("give me the prompt") < history.index("Please list what you approved today.")
        client.post(f"/v1/jobs/{nxt['job']['id']}/cancel", headers=H)  # the fake now waits for steers


def test_claude_reply_txt_written_before_the_steer_is_not_reposted(settings, tmp_path):
    """A reply.txt the bot wrote for the superseded reply is posted with it, and is not the turn's
    final reply too (the last result, which wrote no reply.txt, is)."""
    settings, app = _claude_app(settings, tmp_path, 1,
                                reply_file='Path("reply.txt").write_text("The reply.txt version of the first reply.")')
    store = app.state.store
    with TestClient(app) as client:
        bot, jid, _ = _start(client, settings, "Chief")
        client.post(f"/v1/bots/{bot['id']}/messages", headers=H, json={"text": "and the prompt?"})
        wait_for(lambda: store.get(jid).status not in (JobStatus.QUEUED, JobStatus.RUNNING))
        assistant = [m.text for m in _replies(store, bot["id"], 2)]
        assert assistant == ["The reply.txt version of the first reply.", "Yes, the prompt above is for Gemini."]
        assert store.get(jid).reply_text == ("The reply.txt version of the first reply.\n\n"
                                             "Yes, the prompt above is for Gemini.")


# Codex (an "interrupt" engine): the turn has completed (agent message + turn.completed) and the CLI is
# still exiting when the steer arrives; Bot-Office interrupts it and resumes the session for the steer.
CODEX_LATE_STEER = '''
import json, signal, sys, time
from pathlib import Path
if sys.argv[1:3] == ["login", "status"]:
    print("Logged in"); sys.exit(0)
if sys.argv[1:3] == ["exec", "resume"]:
    Path("resume-input").write_text(sys.stdin.read())
    print(json.dumps({"type":"item.completed", "item":{"type":"agent_message", "text":"Yes, that prompt is for Gemini."}}), flush=True)
    print(json.dumps({"type":"turn.completed"}), flush=True)
    sys.exit(0)
signal.signal(signal.SIGINT, lambda *a: sys.exit(1))
sys.stdin.read()
print(json.dumps({"type":"thread.started", "thread_id":"thread_123456"}), flush=True)
print(json.dumps({"type":"item.completed", "item":{"type":"agent_message", "text":"FIRST_TEXT"}}), flush=True)
if COMPLETED:
    print(json.dumps({"type":"turn.completed"}), flush=True)
Path("ready").touch()
while True: time.sleep(.02)
'''


@pytest.mark.parametrize("completed", [True, False])
def test_codex_reply_before_an_interrupting_steer_is_posted(settings, tmp_path, completed):
    settings = dataclasses.replace(settings, job_timeout=10)
    first = "Here is the prompt for Gemini." if completed else "Now checking the logs."
    source = CODEX_LATE_STEER.replace("FIRST_TEXT", first).replace("COMPLETED", str(completed))
    exe = fake_script(tmp_path, "fake_codex_late", source)
    app = create_app(settings, {"codex": CodexAdapter(executable=exe)})
    store = app.state.store
    with TestClient(app) as client:
        bot = client.post("/v1/bots", headers=H, json={"name": "Codex"}).json()
        jid = client.post(f"/v1/bots/{bot['id']}/messages", headers=H, json={"text": "start"}).json()["job"]["id"]
        ws = settings.data_dir / "workspaces" / jid
        wait_for(lambda: (ws / "ready").exists())
        client.post(f"/v1/bots/{bot['id']}/messages", headers=H, json={"text": "to gemini, that is"})
        wait_for(lambda: store.get(jid).status not in (JobStatus.QUEUED, JobStatus.RUNNING))
        assistant = [m.text for m in _replies(store, bot["id"], 2 if completed else 1)]
        prompt = (ws / "resume-input").read_text()
        assert "to gemini, that is" in prompt
        assert store.get(jid).reply_text.endswith("Yes, that prompt is for Gemini.")
        if completed:
            # the finished reply is posted, and the bot is told the owner saw it
            assert assistant == ["Here is the prompt for Gemini.", "Yes, that prompt is for Gemini."]
            assert "Your previous reply was shown to the user" in prompt and "interrupted" not in prompt
            assert store.get(jid).reply_text == "Here is the prompt for Gemini.\n\nYes, that prompt is for Gemini."
        else:
            # a step cut off mid-turn is narration: never posted, and the bot is told it was interrupted
            assert assistant == ["Yes, that prompt is for Gemini."]
            assert "interrupted" in prompt and "was shown to the user" not in prompt


# --- the sink on its own ---

def _sink(settings):
    store = JobStore(settings.data_dir / "sink.sqlite3")
    store.initialize()
    return EventSink(store, "00000000-0000-0000-0000-000000000001")


def test_sink_posts_a_finished_reply_when_a_steer_is_delivered(settings):
    sink = _sink(settings)
    posted = []
    sink.on_reply = lambda text: posted.append(text) or True
    sink.emit("text", text="working on it")
    sink.emit("steer", message_id=1, status="delivered")  # a mid-turn steer: no reply was finished yet
    assert posted == []
    sink.emit("text", text="the answer")
    sink.emit("final", text="the answer")
    sink.emit("steer", message_id=2, status="delivered")
    assert posted == ["the answer"] and sink.final_text is None and sink.assembled == ""
    sink.emit("text", text="the next answer")
    sink.emit("final", text="the next answer")
    sink.emit("steer", message_id=3, status="queued")  # queued for the next turn: this turn's reply stands
    assert posted == ["the answer"] and sink.assembled == "the next answer"


def test_sink_keeps_the_reply_if_posting_fails(settings):
    sink = _sink(settings)

    def broken(text):
        raise RuntimeError("database is locked")

    sink.on_reply = broken
    sink.emit("final", text="the answer")
    sink.emit("steer", message_id=1, status="delivered")
    assert sink.assembled == "the answer"  # still the turn's reply: its end posts it


# --- review fixes ---

# A Claude CLI whose turn gives its reply, then a steer reaches it and the steer's turn ends without a
# further result: a clean exit ("exit"), or a failed result ("error").
CLAUDE_STEER_NO_SECOND_RESULT = '''
import json, sys
from pathlib import Path
if sys.argv[1:3] == ["auth", "status"]:
    print('{"loggedIn":true}'); sys.exit(0)
sys.stdin.readline()
print(json.dumps({"type":"system", "session_id":"session_123456"}), flush=True)
Path("ready").touch()
steer = sys.stdin.readline()
print(json.dumps({"type":"assistant", "message":{"content":[{"type":"text", "text":"I have nothing left on this one."}]}}), flush=True)
print(json.dumps({"type":"result", "result":"I have nothing left on this one.\\n\\nBOT-OFFICE-STATUS: done — nothing new",
                  "session_id":"session_123456"}), flush=True)
echo = json.loads(steer); echo["isReplay"] = True
print(json.dumps(echo), flush=True)
if "MODE" == "error":
    print(json.dumps({"type":"result", "is_error":True, "result":"API Error: overloaded", "session_id":"session_123456"}), flush=True)
    sys.exit(1)
sys.exit(0)
'''


@pytest.mark.parametrize("mode", ["exit", "error"])
def test_a_reply_posted_mid_turn_is_never_posted_again_at_the_end(settings, tmp_path, mode):
    """Finding 1: the parser still holds the first result when the steer's turn ends without one; the
    turn's end must not post it again (as the final reply, or after a failure line)."""
    settings = dataclasses.replace(settings, job_timeout=10)
    exe = fake_script(tmp_path, f"fake_claude_{mode}", CLAUDE_STEER_NO_SECOND_RESULT.replace("MODE", mode))
    app = create_app(settings, {"claude": ClaudeAdapter(executable=exe)})
    store = app.state.store
    with TestClient(app) as client:
        bot, jid, _ = _start(client, settings, "Chief")
        client.post(f"/v1/bots/{bot['id']}/messages", headers=H, json={"text": "and the prompt?"})
        # a provider error is re-queued for a later retry: the turn's end has run once it is not running
        wait_for(lambda: store.get(jid).status != JobStatus.RUNNING)
        _replies(store, bot["id"], 1)
        time.sleep(0.5)
        shown = [m.text for m in store.list_messages(bot["id"]) if "I have nothing left on this one." in (m.text or "")]
        assert shown == ["I have nothing left on this one."]
        job = store.get(jid)
        audit = job.reply_text if mode == "exit" else store.list_attempts(jid)[-1]["reply_text"]
        assert (audit or "").count("I have nothing left on this one.") == 1


# The steer's echo comes before the first result (Claude queued it while still answering): two results
# follow with no delivered steer between them.
CLAUDE_ECHO_FIRST = '''
import json, sys
from pathlib import Path
if sys.argv[1:3] == ["auth", "status"]:
    print('{"loggedIn":true}'); sys.exit(0)
sys.stdin.readline()
print(json.dumps({"type":"system", "session_id":"session_123456"}), flush=True)
Path("ready").touch()
echo = json.loads(sys.stdin.readline()); echo["isReplay"] = True
print(json.dumps(echo), flush=True)
print(json.dumps({"type":"result", "result":"Here is the prompt for Gemini.\\n\\nBOT-OFFICE-STATUS: done — written",
                  "session_id":"session_123456"}), flush=True)
print(json.dumps({"type":"result", "result":"Yes, the prompt above is for Gemini.\\n\\nBOT-OFFICE-STATUS: done — answered",
                  "session_id":"session_123456"}), flush=True)
sys.stdin.read()
'''


def test_claude_echo_before_the_first_result_keeps_both_replies(settings, tmp_path):
    """Finding 3: the guarantee does not depend on the steer's echo coming between the two results."""
    settings = dataclasses.replace(settings, job_timeout=10)
    exe = fake_script(tmp_path, "fake_claude_echo_first", CLAUDE_ECHO_FIRST)
    app = create_app(settings, {"claude": ClaudeAdapter(executable=exe)})
    store = app.state.store
    with TestClient(app) as client:
        bot, jid, _ = _start(client, settings, "Chief")
        client.post(f"/v1/bots/{bot['id']}/messages", headers=H, json={"text": "to gemini, that is"})
        wait_for(lambda: store.get(jid).status not in (JobStatus.QUEUED, JobStatus.RUNNING))
        assistant = [m.text for m in _replies(store, bot["id"], 2)]
        assert assistant == ["Here is the prompt for Gemini.", "Yes, the prompt above is for Gemini."]
        assert store.get(jid).outcome == "done"


def test_sink_commits_an_earlier_final_before_a_second_one(settings):
    """Finding 3 on the sink: steer delivered first, then two finals; and a failed post keeps both."""
    sink = _sink(settings)
    posted = []
    sink.on_reply = lambda text: posted.append(text) or True
    sink.emit("steer", message_id=1, status="delivered")
    sink.emit("final", text="the first answer")
    sink.emit("final", text="the second answer")
    assert posted == ["the first answer"] and sink.assembled == "the second answer"
    assert sink.was_posted("the first answer") and not sink.was_posted("the second answer")
    sink.on_reply = None  # the scheduler's closing final (the turn is over) never posts
    sink.emit("final", text="the audit copy")
    assert posted == ["the first answer"]

    broken = _sink(settings)

    def fail(text):
        raise RuntimeError("database is locked")

    broken.on_reply = fail
    broken.emit("steer", message_id=1, status="delivered")
    broken.emit("final", text="the first answer")
    broken.emit("final", text="the second answer")
    assert broken.assembled == "the first answer\n\nthe second answer"


def test_sink_without_a_steer_lets_a_final_replace_the_last(settings):
    sink = _sink(settings)
    posted = []
    sink.on_reply = lambda text: posted.append(text) or True
    sink.emit("final", text="a step")
    sink.emit("final", text="the answer")
    assert posted == [] and sink.assembled == "the answer"


def test_settle_reply_keeps_a_finished_reply_it_could_not_post(settings):
    """Finding 2: posting failed (or there is nothing to post with): the reply stays the turn's final."""
    from botoffice.providers.cli import _settle_reply
    from botoffice.providers.streams import StreamParser

    parser = StreamParser()
    parser.completed = True
    sink = _sink(settings)

    def fail(text):
        raise RuntimeError("database is locked")

    sink.on_reply = fail
    sink.final_text = "the answer"
    assert _settle_reply(sink, parser) is False and sink.final_text == "the answer"
    sink.on_reply = None
    assert _settle_reply(sink, parser) is False and sink.final_text == "the answer"
    # a cut-off step is narration: dropped
    parser.completed = False
    assert _settle_reply(sink, parser) is False and sink.final_text is None
    # posted: settled
    parser.completed = True
    sink.final_text = "the answer"
    sink.on_reply = lambda text: True
    assert _settle_reply(sink, parser) is True and sink.final_text is None


def test_a_status_only_reply_does_not_count_as_shown(settings):
    """Finding 6: nothing was shown, so it is not posted, not remembered, and returns False."""
    sink = _sink(settings)
    sink.on_reply = lambda text: False  # what _post_steered_reply returns for a status line alone
    sink.final_text = "BOT-OFFICE-STATUS: done — nothing new"
    assert sink.commit_reply() is False
    assert sink.final_text is None and sink.replies_posted == 0 and sink.posted_texts == []


def test_codex_status_only_reply_is_not_called_shown(settings, tmp_path):
    """Finding 6 end to end: the resumed bot is not told the owner saw a reply that was a status line."""
    settings = dataclasses.replace(settings, job_timeout=10)
    source = (CODEX_LATE_STEER.replace("FIRST_TEXT", "BOT-OFFICE-STATUS: done — nothing new")
              .replace("COMPLETED", "True"))
    exe = fake_script(tmp_path, "fake_codex_status_only", source)
    app = create_app(settings, {"codex": CodexAdapter(executable=exe)})
    store = app.state.store
    with TestClient(app) as client:
        bot = client.post("/v1/bots", headers=H, json={"name": "Codex"}).json()
        jid = client.post(f"/v1/bots/{bot['id']}/messages", headers=H, json={"text": "start"}).json()["job"]["id"]
        ws = settings.data_dir / "workspaces" / jid
        wait_for(lambda: (ws / "ready").exists())
        client.post(f"/v1/bots/{bot['id']}/messages", headers=H, json={"text": "to gemini, that is"})
        wait_for(lambda: store.get(jid).status not in (JobStatus.QUEUED, JobStatus.RUNNING))
        assistant = [m.text for m in _replies(store, bot["id"], 1)]
        prompt = (ws / "resume-input").read_text()
        assert assistant == ["Yes, that prompt is for Gemini."]
        assert "was shown to the user" not in prompt
        assert store.get(jid).reply_text == "Yes, that prompt is for Gemini."


def test_restart_suffix_says_the_reply_was_shown(tmp_path):
    """Finding 5: a restarted run whose reply was posted is told so, as a resumed one is."""
    from types import SimpleNamespace

    from botoffice.providers.cli import STEER_AFTER_REPLY_PROMPT, _restart_suffix

    message = SimpleNamespace(text="to gemini, that is", attachments=[], bot_id="b", source=None, sender=None)
    shown = _restart_suffix(["wrote the prompt"], [message], tmp_path, "do it", True)
    plain = _restart_suffix(["wrote the prompt"], [message], tmp_path, "do it", False)
    assert STEER_AFTER_REPLY_PROMPT in shown and STEER_AFTER_REPLY_PROMPT not in plain
    assert "to gemini, that is" in shown


def test_bot_to_bot_inbox_copy_has_the_reply_posted_mid_turn(settings):
    """Finding 4: the asking bot's inbox copy and the audit copy hold the early reply too; the turn's status
    is still the last reply's."""
    from test_bot_reply_wake import Desk

    from botoffice.streaming import current_sink

    early = "The number is 7.\nBOT-OFFICE-STATUS: done — read it from the source file, it matches"
    late = "And it was 7 yesterday too.\nBOT-OFFICE-STATUS: done — checked yesterday's log, it matches"

    def peer(job):
        sink = current_sink()
        sink.emit("final", text=early)
        sink.emit("steer", message_id=1, status="delivered")
        sink.emit("final", text=late)
        return late

    asked = []

    def asker(job):
        if not asked:
            asked.append(desk.ask(job))
            return "Asked the other bot.\nBOT-OFFICE-STATUS: waiting_on_bot — waiting for the peer's answer"
        return "Got it.\nBOT-OFFICE-STATUS: done — checked the answer against the source, it matches"

    desk = Desk(settings, asker, peer=peer)
    desk.start_chat()
    desk.all()
    peer_job = desk.jobs_of(desk.peer_bot)[0]
    assert peer_job.outcome == "done"
    assert peer_job.reply_text == "The number is 7.\n\nAnd it was 7 yesterday too."
    peer_chat = [m.text for m in desk.store.list_messages(desk.peer_bot.id) if m.role == "assistant"]
    assert peer_chat == ["The number is 7.", "And it was 7 yesterday too."]
    inbox = [m.text for m in desk.store.list_messages(desk.asker_bot.id) if m.source == "inbox" and m.role == "assistant"]
    assert len(inbox) == 1
    assert "The number is 7." in inbox[0] and "And it was 7 yesterday too." in inbox[0]

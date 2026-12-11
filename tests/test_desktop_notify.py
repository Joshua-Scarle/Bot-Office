"""1.1.18 desktop notifications: the read-only feed (desktop_notify.py) and the page's deep link."""
import io
import json
import re
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from botoffice import desktop_notify as dn
from botoffice.assignments import Assignments
from botoffice.store import JobStore, now

STATIC = Path(__file__).resolve().parents[1] / "src" / "botoffice" / "static" / "bot-office.html"


@pytest.fixture
def store(settings):
    return JobStore(settings.data_dir / "agentdesk.sqlite3")


def _scan(store, after=0, clock=None):
    with closing(dn._connect(store.path)) as db:
        return dn.scan(db, after, clock)


def _question(store, bot, text="Which branch?", status="open"):
    qid = str(uuid.uuid4())
    payload = json.dumps({"steps": [{"prompt": text}]})
    with closing(store._connect()) as db:
        db.execute("INSERT INTO questions (id, bot_id, message_id, payload, status, blocking, created_at) VALUES (?,?,?,?,?,?,?)",
                   (qid, str(bot.id), 1, payload, status, 1, now()))
    return qid


def _approval(store, bot, status="pending"):
    with closing(store._connect()) as db:
        cur = db.execute("INSERT INTO approvals (bot_id, job_id, tool, summary, input_hash, scope, source, status, created_at) "
                         "VALUES (?,?,?,?,?,?,?,?,?)", (str(bot.id), str(uuid.uuid4()), "Bash", "rm -rf /secret", "h", "once", "gate", status, now()))
        return cur.lastrowid


def _set(store, table, row_id, **fields):
    marks = ", ".join(f"{k}=?" for k in fields)
    with closing(store._connect()) as db:
        db.execute(f"UPDATE {table} SET {marks} WHERE id=?", (*fields.values(), row_id))


def test_question_and_approval_announce_their_bot_and_open_that_bot(store):
    ada = store.create_bot("Ada", "", "codex", None)
    _question(store, ada)
    _approval(store, ada)
    through, events = _scan(store)
    assert {e["kind"] for e in events} == {"question", "approval"}
    by = {e["kind"]: e for e in events}
    assert by["question"]["title"] == "Question for you: Ada" and by["question"]["body"] == "Which branch?"
    assert by["approval"]["title"] == "Approval needed: Ada"
    # the command text of an approval is never part of the notification
    assert "secret" not in json.dumps(events)
    assert all(e["hash"] == f"#bot={ada.id}" for e in events)
    assert through == _scan(store, through)[0] and _scan(store, through)[1] == []


def test_answered_or_resolved_items_are_not_announced(store):
    ada = store.create_bot("Ada", "", "codex", None)
    qid = _question(store, ada)
    aid = _approval(store, ada)
    _set(store, "questions", qid, status="answered")
    _set(store, "approvals", aid, status="consumed")
    through, events = _scan(store)
    assert events == [] and through > 0  # the cursor still moves past them


def test_task_waiting_or_blocked_on_the_owner_notifies_but_stalled_and_progress_do_not(store):
    ada = store.create_bot("Ada", "", "codex", None)
    book = Assignments(store)
    waiting = book.create(ada.id, {"title": "Pick a name"})
    blocked = book.create(ada.id, {"title": "Deploy"})
    other = book.create(ada.id, {"title": "Quiet"})
    for item, status in ((waiting, "waiting_on_user"), (blocked, "blocked"), (other, "active")):
        with closing(book._tx()) as db:
            book._set_status(db, book._row(db, item.id), status, "note")
            db.commit()
    _, events = _scan(store)
    assert {e["kind"] for e in events} == {"waiting", "blocked"}
    assert {e["body"] for e in events} == {"Pick a name", "Deploy"}
    # a stalled task is not "waiting on you"
    with closing(store._connect()) as db:
        db.execute("UPDATE assignments SET stalled_at=?, status='active' WHERE id=?", (now(), str(other.id)))
    through = _scan(store)[0]
    assert _scan(store, through)[1] == []


def test_ordinary_progress_and_usage_events_never_notify(store):
    ada = store.create_bot("Ada", "", "codex", None)
    with closing(store._connect()) as db:
        for kind, cls in (("succeeded", "done"), ("usage_limit_parked", "needs_you"), ("auto_cap_held", "needs_you"),
                          ("assignment_stalled", "needs_you"), ("timeout", "failed"), ("gate", "failed"),
                          ("approval_expired", "needs_you"), ("one_open_question", "needs_you")):
            db.execute("INSERT INTO notify_events (key, cls, bot_id, kind, created_at) VALUES (?,?,?,?,?)",
                       (f"x:{kind}", cls, str(ada.id), kind, now()))
    through, events = _scan(store)
    assert events == [] and through > 0


def test_same_bot_and_kind_in_one_pass_collapse_and_other_bots_do_not(store):
    ada, bob = store.create_bot("Ada", "", "codex", None), store.create_bot("Bob", "", "codex", None)
    for _ in range(3):
        _approval(store, ada)
    _approval(store, bob)
    _, events = _scan(store)
    by = {e["bot"]: e for e in events}
    assert by["Ada"]["count"] == 3 and by["Ada"]["title"] == "3 approvals: Ada"
    assert by["Bob"]["count"] == 1


def test_old_events_are_dropped(store):
    ada = store.create_bot("Ada", "", "codex", None)
    _question(store, ada)
    later = datetime.now(timezone.utc) + dn.MAX_AGE + timedelta(hours=1)
    assert _scan(store, clock=later)[1] == []


def test_failed_sign_in_notifies(store):
    ada = store.create_bot("Ada", "", "codex", None)
    job = str(uuid.uuid4())
    with closing(store._connect()) as db:
        db.execute("INSERT INTO jobs (id, prompt, status, provider, created_at, bot_id, attempts) VALUES (?,?,?,?,?,?,1)",
                   (job, "x", "queued", "codex", now(), str(ada.id)))
        db.execute("UPDATE jobs SET status='needs_login' WHERE id=?", (job,))
    _, events = _scan(store)
    assert [e["kind"] for e in events] == ["login"] and events[0]["title"] == "Sign-in needed: Ada"


def _run(store, after, polls=1, clock=None):
    out = io.StringIO()
    dn.serve(store.path, after, out, sleep=lambda s: None, polls=polls, clock=clock)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_stream_says_hello_starts_from_now_and_sends_new_events_once(store):
    ada = store.create_bot("Ada", "", "codex", None)
    _question(store, ada)  # before connecting: not replayed
    lines = _run(store, None)
    assert lines[0]["type"] == "hello" and len(lines) == 1
    resumed = _run(store, 0)
    assert [l["type"] for l in resumed] == ["hello", "event"]
    assert resumed[1]["seq"] == resumed[0]["newest"]


def test_a_long_backlog_becomes_one_summary(store):
    ada = store.create_bot("Ada", "", "codex", None)
    bots = [store.create_bot(f"B{i}", "", "codex", None) for i in range(7)]
    for bot in bots:
        _question(store, bot)
    lines = _run(store, 0)
    assert [l["type"] for l in lines] == ["hello", "summary"]
    assert lines[1]["count"] == 7 and lines[1]["hash"] == "#needs"


def test_the_ssh_command_is_parsed_strictly():
    assert dn.parse_original("after=42") == (False, 42)
    assert dn.parse_original("after=now") == (False, None)
    assert dn.parse_original("test") == (True, None)
    for bad in (None, "", "bash", "after=1; id", "after=-1", "after=1 2", "test; ls", "$(id)"):
        assert dn.parse_original(bad) == (False, None)


def test_test_mode_sends_one_synthetic_event_and_writes_nothing(store, monkeypatch):
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "test")
    before = _scan(store)[0]
    out = io.StringIO()
    assert dn.main(["serve", "--db", str(store.path)], out) == 0
    lines = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [l["type"] for l in lines] == ["hello", "event"] and lines[1]["kind"] == "test"
    with closing(store._connect()) as db:
        assert db.execute("SELECT COALESCE(MAX(seq),0) FROM notify_events").fetchone()[0] == before


def test_the_feed_connection_is_read_only(store):
    with closing(dn._connect(store.path)) as db:
        with pytest.raises(Exception):
            db.execute("INSERT INTO notify_events (key, cls, kind, created_at) VALUES ('k','needs_you','question_open','x')")


def test_page_opens_the_bot_or_needs_list_named_by_the_hash():
    html = STATIC.read_text()
    assert re.search(r"function applyDeepLink", html) and "#bot=" in html and '"#needs"' in html
    assert html.index("await loadBots();\n    applyDeepLink(true);") < html.index("await loadMessages();\n    poll();")
    assert re.search(r'addEventListener\("hashchange"', html)
    # the id is whitelisted before it is used
    assert "[0-9a-fA-F-]{1,64}" in html

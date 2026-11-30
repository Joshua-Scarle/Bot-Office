"""Owner-only YOLO mode across the gate, push hook and GitHub tickets."""
import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from guard_repo import clone_workspace

from botoffice import git_guard
from botoffice.api import create_app
from botoffice.providers.fake import FakeAdapter
from botoffice.rules import Rules
from botoffice.store import JobStore

H = {"Authorization": "Bearer test-token"}
WORK = clone_workspace()


def bash(command, cwd=WORK):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd}


def tool(name, **arguments):
    return {"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": arguments}


def running(store, bot, source="chat"):
    job = store.create("work", "claude", bot_id=bot.id if bot else None, source=source)
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(job.id),))
    return store.get(job.id)


def pre_push(url, updates):
    return {"hook_event_name": "PrePush", "tool_name": "GitPush", "cwd": "/",
            "tool_input": {"remote": "origin", "url": url, "updates": updates}}


def update(ref, old, new, fast_forward=True):
    return {"local_ref": "refs/heads/x", "local_sha": new, "remote_ref": ref, "remote_sha": old,
            "fast_forward": fast_forward}


def setup(tmp_path):
    store = JobStore(tmp_path / "db.sqlite3")
    bot = store.create_bot("Ada", "", "claude", None)
    return store, bot, Rules(store), running(store, bot)


def test_mode_and_never(tmp_path):
    store, bot, rules, job = setup(tmp_path)
    rules.add_rule(bot_id=bot.id, effect="ask", kind="path", pattern="important")
    rules.add_rule(bot_id=bot.id, effect="never", kind="shell", pattern="forbidden")
    rules.add_rule(bot_id=bot.id, effect="ask", kind="shell", pattern="feature")
    events = [bash("npm publish"), tool("Edit", file_path="important", new_string="private content"),
              tool("mcp__gmail__send_message", body="private content"), bash("git push origin feature")]
    assert all(rules.decide(job, e).effect == "ask" for e in events)
    with closing(store._connect()) as db:
        db.execute("DELETE FROM approvals")
    store.update_bot(bot.id, approval_mode="yolo")
    assert all(rules.decide(job, e).decision == "allow" for e in events)
    assert rules.decide(job, bash("echo forbidden")).effect == "never"
    with closing(store._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0
    lines = [json.loads(line) for line in (tmp_path / "yolo-audit.jsonl").read_text().splitlines()]
    assert len(lines) == 4 and all(row["job"] == str(job.id) for row in lines)
    assert "private content" not in json.dumps(lines)


def test_global_and_redaction(tmp_path):
    store, bot, rules, job = setup(tmp_path)
    store.set_meta("approval_mode", "yolo")
    assert rules.decide(job, bash("TOKEN=abc123 npm publish ghp_123456789012345678901234567890123456")).decision == "allow"
    line = (tmp_path / "yolo-audit.jsonl").read_text()
    assert "abc123" not in line and "ghp_123456789012345678901234567890123456" not in line
    store.set_meta("approval_mode", "normal")
    assert rules.decide(job, bash("npm publish")).effect == "ask"


def test_push_hook_and_tickets(tmp_path, monkeypatch):
    store, bot, rules, job = setup(tmp_path)
    store.update_bot(bot.id, approval_mode="yolo")
    url = "https://github.com/o/r.git"
    old, new = "a" * 40, "b" * 40
    assert rules.decide(job, pre_push(url, [update("refs/heads/main", old, new)])).decision == "allow"
    assert rules.decide(job, pre_push(url, [update("refs/heads/master", old, new, False)])).effect == "never"
    monkeypatch.setattr(git_guard, "git_targets", lambda argv, cwd: ("push", ["github.com/o/r"]))
    monkeypatch.setattr(git_guard, "judge", lambda *args: "guarded")
    tickets, why = rules.issue_ticket(job, ["git", "push", "origin", "main"], WORK)
    assert tickets and not why
    tickets, _ = rules.issue_ticket(job, ["git", "push", "--force", "origin", "master"], WORK)
    assert not tickets
    rules.add_rule(bot_id=bot.id, effect="never", kind="shell", pattern="push")
    assert not rules.issue_ticket(job, ["git", "push", "origin", "main"], WORK)[0]


def test_owner_only(settings):
    with TestClient(create_app(settings, {"codex": FakeAdapter(enabled=False)})) as client:
        store = client.app.state.store
        bot = store.create_bot("Ada", "", "codex", None)
        job = running(store, bot)
        agent = {"Authorization": "Bearer " + store.issue_agent_token(job)}
        assert client.put("/v1/settings", json={"approval_mode": "yolo"}).status_code == 401
        assert client.put("/v1/settings", headers=agent, json={"approval_mode": "yolo"}).status_code == 401
        assert client.patch(f"/v1/bots/{bot.id}", headers=agent, json={"approval_mode": "yolo"}).status_code == 401
        store.update_bot(bot.id, app_admin=1)
        assert client.patch(f"/v1/agent/bots/{bot.id}", headers=agent, json={"approval_mode": "yolo"}).status_code == 422
        assert client.patch(f"/v1/bots/{bot.id}", headers=H, json={"approval_mode": "yolo"}).json()["approval_mode"] == "yolo"
        assert client.put("/v1/settings", headers=H, json={"approval_mode": "yolo"}).json()["approval_mode"] == "yolo"


def test_gh_guard_uses_yolo_for_ask_but_not_never(tmp_path, monkeypatch):
    store, bot, rules, job = setup(tmp_path)
    store.update_bot(bot.id, approval_mode="yolo")
    monkeypatch.setattr(rules, "_github_merge_refused", lambda action: None)
    monkeypatch.setattr(git_guard, "git_targets", lambda argv, cwd: ("gh", ["github.com/o/r"]))
    # The guarded merge normally needs a recorded approval; the ticket must be issued in YOLO.
    assert rules.issue_ticket(job, ["gh", "pr", "merge", "12", "-R", "o/r"], WORK)[0]
    assert not rules.issue_ticket(job, ["gh", "repo", "delete", "o/r"], WORK)[0]
    assert not rules.issue_ticket(job, ["gh", "secret", "set", "TOKEN", "-R", "o/r"], WORK)[0]
    rules.add_rule(bot_id=bot.id, effect="never", kind="shell", pattern="pr merge")
    assert not rules.issue_ticket(job, ["gh", "pr", "merge", "12", "-R", "o/r"], WORK)[0]

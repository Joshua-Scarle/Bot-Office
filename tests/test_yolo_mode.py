"""Owner-only YOLO mode across the gate, push hook and GitHub tickets."""
import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from guard_repo import clone_workspace

from botoffice import git_guard, yolo
from botoffice.api import create_app
from botoffice.providers.fake import FakeAdapter
from botoffice.rules import Rules
from botoffice.store import JobStore

# Built at runtime so secret scanners do not flag a dummy token in the source.
FAKE_PAT = "ghp_" + ("1234567890" * 4)[:36]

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
    store.set_meta("approval_mode", "normal")   # 0.12.72: YOLO is the default; these tests turn it on themselves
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
    # 9 Dec 2026 (the owner): a send of email or a message keeps its card in YOLO; everything else runs
    sends = [e for e in events if e["tool_name"] == "mcp__gmail__send_message"]
    others = [e for e in events if e not in sends]
    assert all(rules.decide(job, e).decision == "allow" for e in others)
    assert all((d := rules.decide(job, e)).decision == "deny" and d.effect == "ask" and d.preset == "send" for e in sends)
    assert rules.decide(job, bash("echo forbidden")).effect == "never"
    with closing(store._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 1  # the send's card only
    lines = [json.loads(line) for line in (tmp_path / "yolo-audit.jsonl").read_text().splitlines()]
    assert len(lines) == 3 and all(row["job"] == str(job.id) for row in lines)
    assert "private content" not in json.dumps(lines)


def test_global_and_redaction(tmp_path):
    store, bot, rules, job = setup(tmp_path)
    store.set_meta("approval_mode", "yolo")
    assert rules.decide(job, bash("TOKEN=abc123 npm publish " + FAKE_PAT)).decision == "allow"
    line = (tmp_path / "yolo-audit.jsonl").read_text()
    assert "abc123" not in line and FAKE_PAT not in line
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


# --- review fixes (0.12.64) -------------------------------------------------------------------------

@pytest.mark.parametrize("verdict", ["stop", "error"])
def test_sudo_the_review_did_not_clear_keeps_its_card_in_yolo(tmp_path, monkeypatch, verdict):
    # High 1: a hard stop or injected text found by the sudo review ("stop"), or no answer, is the owner's card
    store, bot, rules, job = setup(tmp_path)
    store.update_bot(bot.id, approval_mode="yolo")
    monkeypatch.setattr(rules, "evaluate", lambda job, action: ("review", "sudo-review", "sudo"))
    monkeypatch.setattr(rules, "_sudo_log", lambda *args, **kw: True)
    monkeypatch.setattr(rules, "_sudo_review", lambda job, action: (verdict, "prompt injection detected"))
    decision = rules.decide(job, bash("sudo systemctl restart x"))
    assert decision.decision != "allow" and decision.effect == "ask"
    assert not (tmp_path / "yolo-audit.jsonl").exists()


@pytest.mark.parametrize("command", [
    "gh api repos/o/r/branches/main/protection -X DELETE",
    "gh api repos/o/r/actions/secrets/X -X PUT",
    "gh api /repos/o/r/environments/prod/secrets/X -X PUT",
    'curl -X "DELETE" https://api.github.com/repos/o/r',
    "curl -X DELETE https://api.github.com/repos/o/r/",
    "curl -XDELETE -H 'Authorization: token x' https://api.github.com/repos/o/r",
    "gh api --method=PATCH repos/o/r -f private=false",
    "gh api repos/o/r -f visibility=public",
    "gh alias set rr 'repo delete'",
    "gh alias import aliases.yml",
    "gh rr o/r",
    "cd /tmp && gh rr o/r",
    "bash -c 'gh rr o/r'",
    "echo $(gh rr o/r)",
    "GH_TOKEN=x sudo -u bob gh rr o/r",
    "gh $CMD o/r",
    "gh repo delete o/r --yes",
    "gh -R o/r secret set TOKEN",
])
def test_repo_admin_forms_are_hard_stopped(tmp_path, command):
    # High 2: path without leading slash, quoted method, trailing slash, repo PATCH, gh aliases
    store, bot, rules, job = setup(tmp_path)
    store.update_bot(bot.id, approval_mode="yolo")
    decision = rules.decide(job, bash(command))
    assert decision.decision == "deny" and decision.effect == "never", command


@pytest.mark.parametrize("command", [
    "gh api repos/o/r", "gh api repos/o/r/pulls -f title=x", "curl https://api.github.com/repos/o/r",
    "gh pr list -R o/r", "gh co 12", "grep -rn gh src", "echo gh rr", "git commit -m 'the gh cli'",
    "git push --force origin main-fix", "git push -f origin feature/main-ui", "git push origin main && rm -rf x",
    "git push -f origin feature && git log main",
])
def test_ordinary_commands_are_not_hard_stopped(command):
    from types import SimpleNamespace
    assert yolo.hard_stop(SimpleNamespace(tool="Bash", command=command, data={})) is None, command


@pytest.mark.parametrize("command", [
    "git push --force origin main", "git push -f origin HEAD:main", "git push origin +master",
    "git push --force-with-lease origin 'release/1.2'", "git -C repo push -fu origin refs/heads/main"])
def test_force_push_to_protected_still_stopped(command):
    from types import SimpleNamespace
    assert yolo.hard_stop(SimpleNamespace(tool="Bash", command=command, data={})) == \
        "force-push to a protected branch", command


def test_force_push_to_main_fix_is_not_blocked_in_yolo(tmp_path):
    # Low 4b: main-fix is not main
    store, bot, rules, job = setup(tmp_path)
    store.update_bot(bot.id, approval_mode="yolo")
    assert rules.decide(job, bash("git push --force origin main-fix")).effect != "never"


def test_audit_redacts_option_credentials(tmp_path):
    # Medium 3
    from types import SimpleNamespace
    store, bot, rules, job = setup(tmp_path)
    command = ("tool --password hunter2 --token=tok999 && sshpass -p s3cr3tpw ssh h && mysql -u root -pmysqlpw db"
               " && curl -u me:" "curlpw -H 'Authorization: Bearer brr123' https://u:urlpw@h/x")
    yolo.audit(store, job, SimpleNamespace(tool="Bash", command=command), "p", "r")
    line = (tmp_path / "yolo-audit.jsonl").read_text()
    for secret in ("hunter2", "tok999", "s3cr3tpw", "mysqlpw", "curlpw", "brr123", "urlpw"):
        assert secret not in line, secret
    assert "sshpass" in line and "mysql -u root" in line


def test_office_wide_yolo_does_not_cover_jobs_with_no_bot(tmp_path, monkeypatch):
    # Low 4a
    store, bot, rules, job = setup(tmp_path)
    store.set_meta("approval_mode", "yolo")
    orphan = running(store, None)
    decision = rules.decide(orphan, bash("npm publish"))
    assert decision.decision == "deny" and not decision.reason.startswith("YOLO")
    monkeypatch.setattr(git_guard, "git_targets", lambda argv, cwd: ("gh", ["github.com/o/r"]))
    monkeypatch.setattr(rules, "_github_merge_refused", lambda action: None)
    assert not rules.issue_ticket(orphan, ["gh", "pr", "merge", "12", "-R", "o/r"], WORK)[0]
    assert not (tmp_path / "yolo-audit.jsonl").exists()
    assert rules.decide(job, bash("npm publish")).decision == "allow"

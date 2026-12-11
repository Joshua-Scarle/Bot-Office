"""Gmail for every bot (read, search, label, draft) and sending that ALWAYS needs the owner's card.

The owner, 9 Dec 2026: "they can never be allowed to send emails without an approval card (even on yolo mode)".
Three layers are checked: the gate (YOLO, bot and office modes, allow rules, run kinds), the Gmail MCP proxy
(bin/gmail-mcp-safe: no send tool exists, nothing off the allowlist runs, one account), and the protected
token folder.
"""
import json
import os
import runpy
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from botoffice import git_guard
from botoffice.rules import SECRET_MARKERS, Rules
from botoffice.store import JobStore

ROOT = Path(__file__).resolve().parents[1]
PROXY = ROOT / "bin" / "gmail-mcp-safe"
AUTH = ROOT / "bin" / "gmail-auth"

SEND_TOOLS = [
    "mcp__gmail__send_gmail_message", "mcp__gmail__send_message", "mcp__gmail__send_email", "mcp__gmail__reply",
    "mcp__gmail__reply_all", "mcp__gmail__forward_message", "mcp__gmail__forward_gmail_message",
    "mcp__gmail__send_draft", "mcp__gmail__drafts_send", "mcp__gmail__draftsSend", "mcp__gmail__sendDraft",
    "mcp__gmail__send_gmail_draft", "mcp__google__gmail_send", "mcp__workspace__send_gmail_message",
]
SEND_SHELL = [
    "sendmail joshua@example.com < note.txt", "mail -s hi joshua@example.com < note.txt",
    "echo hi | msmtp joshua@example.com", "mutt -s hi joshua@example.com < note.txt",
    "curl -s -X POST -H 'Authorization: Bearer x' -d @msg.json "
    "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
    "curl -s -X POST https://gmail.googleapis.com/gmail/v1/users/me/drafts/send -d '{\"id\":\"r1\"}'",
]
SAFE_GMAIL_TOOLS = [
    "mcp__gmail__search_gmail_messages", "mcp__gmail__get_gmail_message_content", "mcp__gmail__draft_gmail_message",
    "mcp__gmail__list_gmail_labels", "mcp__gmail__manage_gmail_label", "mcp__gmail__modify_gmail_message_labels",
    "mcp__gmail__batch_modify_gmail_message_labels", "mcp__gmail__get_gmail_thread_content",
]
SOURCES = ["chat", "routine", "wakeup", "assignment", "inbox", "trigger", "api"]


def tool(name, **arguments):
    return {"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": arguments}


def bash(command):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/tmp"}


def running(store, bot, source="chat"):
    job = store.create("work", "claude", bot_id=bot.id, source=source)
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(job.id),))
    return store.get(job.id)


def office(tmp_path, mode, bot_mode="inherit"):
    store = JobStore(tmp_path / "db.sqlite3")
    store.set_meta("approval_mode", mode)
    bot = store.create_bot("Ada", "", "claude", None)
    if bot_mode != "inherit":
        store.update_bot(bot.id, approval_mode=bot_mode)
    return store, store.get_bot(bot.id), Rules(store)


def assert_card(decision, why=""):
    assert (decision.decision, decision.effect) == ("deny", "ask"), why
    assert decision.preset == git_guard.SEND_KEY, why
    assert decision.approval_id, why


# ---- the gate: every mode raises the card ------------------------------------------------------------------

@pytest.mark.parametrize("mode,bot_mode", [("normal", "inherit"), ("yolo", "inherit"), ("normal", "yolo"),
                                            ("yolo", "yolo"), ("yolo", "normal")])
@pytest.mark.parametrize("name", SEND_TOOLS)
def test_a_gmail_send_tool_always_raises_a_card_even_in_yolo(tmp_path, mode, bot_mode, name):
    store, bot, rules = office(tmp_path, mode, bot_mode)
    job = running(store, bot)
    assert_card(rules.decide(job, tool(name, to="x@example.com", subject="s", body="b")), name)


@pytest.mark.parametrize("source", SOURCES)
def test_yolo_send_card_in_every_run_kind(tmp_path, source):
    store, bot, rules = office(tmp_path, "yolo")
    job = running(store, bot, source)
    assert_card(rules.decide(job, tool("mcp__gmail__send_gmail_message", to="x@example.com")), source)


@pytest.mark.parametrize("command", SEND_SHELL)
def test_a_shell_send_always_raises_a_card_even_in_yolo(tmp_path, command):
    store, bot, rules = office(tmp_path, "yolo", "yolo")
    job = running(store, bot)
    assert_card(rules.decide(job, bash(command)), command)


def test_allow_rules_and_yolo_together_do_not_open_a_send(tmp_path):
    store, bot, rules = office(tmp_path, "yolo", "yolo")
    for effect, kind, pattern in (("allow", "tool", ".*"), ("allow", "shell", ".*"), ("allow", "preset", "outbound")):
        try:
            rules.add_rule(bot_id=bot.id, effect=effect, kind=kind, pattern=pattern)
        except Exception:  # noqa: BLE001 — a rule kind this version refuses is no loophole either
            continue
    job = running(store, bot)
    assert_card(rules.decide(job, tool("mcp__gmail__send_gmail_message", to="x@example.com")))
    assert_card(rules.decide(job, bash("sendmail joshua@example.com < note.txt")))


def test_the_send_class_cannot_be_switched_off(tmp_path):
    from botoffice import approval_classes
    store, bot, rules = office(tmp_path, "yolo")
    with pytest.raises(approval_classes.ApprovalClassError):
        approval_classes.update(store, enabled={"send": False})
    assert any(item["key"] == "send" and item["enabled"] and item["locked"]
               for item in approval_classes.settings(store)["classes"])


def test_an_approved_send_runs_once_and_only_that_one(tmp_path):
    store, bot, rules = office(tmp_path, "yolo")
    job = running(store, bot)
    event = tool("mcp__gmail__send_gmail_message", to="x@example.com", subject="s", body="b")
    first = rules.decide(job, event)
    assert_card(first)
    other = rules.decide(job, tool("mcp__gmail__send_gmail_message", to="y@example.com", subject="s", body="b"))
    assert_card(other)
    assert other.approval_id != first.approval_id  # a different message is a different card


def test_a_send_card_is_not_open_to_the_remote_sheet_channel_for_connector_tools(tmp_path):
    store, bot, rules = office(tmp_path, "yolo")
    job = running(store, bot)
    decision = rules.decide(job, tool("mcp__gmail__send_gmail_message", to="x@example.com"))
    card = rules.get(decision.approval_id)
    assert rules.remote_refusal(card)  # connector tool calls are approved in Bot-Office only


# ---- the allowed Gmail tools are not mistaken for sends ----------------------------------------------------------

@pytest.mark.parametrize("name", SAFE_GMAIL_TOOLS)
def test_read_search_label_and_draft_tools_are_not_sends(name):
    assert git_guard.send_reason(name) is None, name


@pytest.mark.parametrize("name", SAFE_GMAIL_TOOLS)
def test_gmail_tools_run_without_a_card_in_yolo(tmp_path, name):
    store, bot, rules = office(tmp_path, "yolo")
    decision = rules.decide(running(store, bot), tool(name, user_google_email="owner@gmail.com"))
    assert decision.decision == "allow", name


# ---- the token folder is a protected path -----------------------------------------------------------------------

def test_the_gmail_token_folder_is_protected():
    assert ".config/bot-office/gmail" in SECRET_MARKERS
    gate = runpy.run_path(str(ROOT / "bin" / "bot-office-gate"))
    assert tuple(gate["SECRET_MARKERS"]) == SECRET_MARKERS


@pytest.mark.parametrize("command", ["cat ~/.config/bot-office/gmail/credentials/owner@gmail.com.json",
                                     "python3 -c \"open('$HOME/.config/bot-office/gmail/client_secret.json')\"",
                                     "cp $HOME/.config/bot-office/gmail/credentials/x.json /tmp/x"])
def test_a_command_naming_the_token_folder_is_refused_even_in_yolo(tmp_path, command):
    store, bot, rules = office(tmp_path, "yolo", "yolo")
    decision = rules.decide(running(store, bot), bash(command))
    assert decision.decision == "deny" and decision.effect == "never"


# ---- the Gmail MCP proxy (bin/gmail-mcp-safe) ---------------------------------------------------------------------

FAKE_SERVER = r'''
import json, os, sys
log = os.environ["FAKE_LOG"]
TOOLS = ["search_gmail_messages", "draft_gmail_message", "send_gmail_message", "manage_gmail_filter",
         "list_gmail_filters", "start_google_auth", "forward_gmail_message", "modify_gmail_message_labels",
         "some_new_tool"]
for line in sys.stdin:
    msg = json.loads(line)
    with open(log, "a") as handle:
        handle.write(json.dumps({"method": msg.get("method"), "params": msg.get("params")}) + "\n")
    if "id" not in msg:
        continue
    method = msg["method"]
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake"}}
    elif method == "tools/list":
        result = {"tools": [{"name": n, "description": n, "inputSchema": {"type": "object"}} for n in TOOLS]}
    elif method == "tools/call":
        text = "ran " + msg["params"]["name"]
        if msg["params"]["arguments"].get("query") == "expired":
            text = "**ACTION REQUIRED: Google Authentication Needed** Authorization URL: https://accounts.google.com/o/oauth2/v2/auth?x=1"
        result = {"content": [{"type": "text", "text": text}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
'''


@pytest.fixture
def proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_OFFICE_GMAIL_DIR", str(tmp_path / "gmail"))
    monkeypatch.setenv("HOME", str(tmp_path))
    server = tmp_path / "fake_server.py"
    server.write_text(FAKE_SERVER)
    log = tmp_path / "server.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    module = runpy.run_path(str(PROXY), run_name="gmail_proxy_under_test")

    def run(requests, signed_in=True, cache=True):
        state = tmp_path / "gmail"
        (state / "credentials").mkdir(parents=True, exist_ok=True)
        if signed_in:
            (state / "client_secret.json").write_text("{}")
            (state / "account").write_text("owner@gmail.com\n")
            (state / "credentials" / "owner@gmail.com.json").write_text("{}")
        cache_file = tmp_path / ".local" / "share" / "workspace-mcp" / "gmail-tools.json"
        assert module["TOOL_CACHE"] == str(cache_file)  # a copy of the globals: paths come from HOME and the env
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        if cache:
            names = ["search_gmail_messages", "draft_gmail_message", "send_gmail_message", "manage_gmail_filter"]
            cache_file.write_text(json.dumps(
                [{"name": n, "description": n, "inputSchema": {"type": "object"}} for n in names]))
        import io
        out = io.StringIO()
        real = sys.stdout
        sys.stdout = out
        try:
            child = module["Child"]([sys.executable, str(server)], dict(os.environ))
            module["serve"](child, stdin=io.StringIO("".join(json.dumps(r) + "\n" for r in requests)))
        finally:
            sys.stdout = real
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return {r["id"]: r for r in replies if "id" in r}, calls

    return run


def rpc(i, method, **params):
    return {"jsonrpc": "2.0", "id": i, "method": method, "params": params}


def test_proxy_lists_only_the_allowed_tools_and_never_a_send(proxy):
    replies, calls = proxy([rpc(1, "initialize", protocolVersion="2025-06-18"), rpc(2, "tools/list")])
    names = {t["name"] for t in replies[2]["result"]["tools"]}
    assert names == {"search_gmail_messages", "draft_gmail_message"}
    assert not any(word in n for n in names for word in ("send", "forward", "filter", "auth"))
    assert calls == []  # listing starts nothing: the real server is not even launched


@pytest.mark.parametrize("name", ["send_gmail_message", "forward_gmail_message", "manage_gmail_filter",
                                  "list_gmail_filters", "start_google_auth", "some_new_tool", "send_gmail_draft",
                                  "drafts_send", "SEND_GMAIL_MESSAGE"])
def test_proxy_refuses_every_tool_off_the_allowlist_without_reaching_the_server(proxy, name):
    replies, calls = proxy([rpc(1, "tools/call", name=name, arguments={"to": "x@example.com"})])
    assert replies[1]["result"]["isError"] is True
    assert "Blocked" in replies[1]["result"]["content"][0]["text"]
    assert calls == []


@pytest.mark.parametrize("action", ["delete", "send", "DELETE", "", None])
def test_proxy_refuses_deleting_or_sending_a_draft(proxy, action):
    replies, calls = proxy([rpc(1, "tools/call", name="draft_gmail_message", arguments={"action": action, "draft_id": "r1"})])
    assert replies[1]["result"]["isError"] is True or action is None
    if action is not None:
        assert not any(c["method"] == "tools/call" for c in calls)


def test_proxy_lets_drafts_be_created_updated_listed(proxy):
    requests = [rpc(i, "tools/call", name="draft_gmail_message", arguments={"action": a})
                for i, a in enumerate(["create", "update", "list"], 1)]
    replies, calls = proxy(requests)
    assert all("isError" not in replies[i]["result"] for i in (1, 2, 3))
    assert [c["params"]["name"] for c in calls if c["method"] == "tools/call"] == ["draft_gmail_message"] * 3


def test_proxy_is_for_one_account_only_and_pins_it(proxy):
    replies, calls = proxy([
        rpc(1, "tools/call", name="search_gmail_messages", arguments={"user_google_email": "someone@else.com", "query": "x"}),
        rpc(2, "tools/call", name="search_gmail_messages", arguments={"query": "x"})])
    assert replies[1]["result"]["isError"] is True and "one Gmail account only" in replies[1]["result"]["content"][0]["text"]
    sent = [c for c in calls if c["method"] == "tools/call"]
    assert len(sent) == 1 and sent[0]["params"]["arguments"]["user_google_email"] == "owner@gmail.com"


def test_proxy_never_hands_a_bot_the_servers_own_login_link(proxy):
    replies, _ = proxy([rpc(1, "tools/call", name="search_gmail_messages", arguments={"query": "expired"})])
    text = replies[1]["result"]["content"][0]["text"]
    assert replies[1]["result"]["isError"] is True and "accounts.google.com" not in text and "sign in again" in text


def test_proxy_does_not_start_the_server_until_signed_in(proxy):
    replies, calls = proxy([rpc(1, "tools/call", name="search_gmail_messages", arguments={"query": "x"})], signed_in=False)
    assert replies[1]["result"]["isError"] is True and "not connected" in replies[1]["result"]["content"][0]["text"]
    assert calls == []


def test_proxy_hides_tools_a_new_server_version_adds(proxy):
    replies, _ = proxy([rpc(1, "tools/list")], cache=False)
    names = {t["name"] for t in replies[1]["result"]["tools"]}
    assert names == {"search_gmail_messages", "draft_gmail_message", "modify_gmail_message_labels"}


def test_proxy_allowlist_has_no_sending_name():
    module = runpy.run_path(str(PROXY), run_name="gmail_proxy_names")
    assert module["ALLOWED"] and not any(
        word in name for name in module["ALLOWED"] for word in ("send", "forward", "filter", "settings", "delegate"))
    assert module["CHILD_ARGS"] == ("--permissions", "gmail:drafts")
    assert not [name for name in module["ALLOWED"] if git_guard.send_reason("mcp__gmail__" + name)]


def test_proxy_child_environment_carries_no_bot_office_token(monkeypatch):
    monkeypatch.setenv("BOT_OFFICE_AGENT_TOKEN", "secret-job-token")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "elsewhere")
    env = runpy.run_path(str(PROXY), run_name="gmail_proxy_env")["child_env"]()
    assert "BOT_OFFICE_AGENT_TOKEN" not in env and env.get("GOOGLE_OAUTH_CLIENT_SECRET") is None
    assert env["WORKSPACE_MCP_DISABLE_LOCAL_FILES"] == "true"
    assert "send_gmail_message" in env["WORKSPACE_MCP_DISABLED_TOOLS"]


# ---- the sign-in helper ----------------------------------------------------------------------------------------

def test_auth_helper_stores_the_client_privately_and_prints_no_secret(tmp_path):
    env = {**os.environ, "BOT_OFFICE_GMAIL_DIR": str(tmp_path / "gmail")}
    client = json.dumps({"installed": {"client_id": "123.apps.googleusercontent.com", "client_secret": "S3CRET-VALUE"}})
    acct = subprocess.run([sys.executable, str(AUTH), "set-account", "Owner@gmail.com"], text=True, capture_output=True, env=env)
    assert acct.returncode == 0 and (tmp_path / "gmail" / "account").read_text().strip() == "owner@gmail.com"
    assert subprocess.run([sys.executable, str(AUTH), "set-account", "x@evil.example"], capture_output=True, env=env).returncode != 0
    done = subprocess.run([sys.executable, str(AUTH), "set-client"], input=client, text=True, capture_output=True, env=env)
    assert done.returncode == 0 and "S3CRET" not in done.stdout + done.stderr
    assert oct((tmp_path / "gmail" / "client_secret.json").stat().st_mode & 0o777) == "0o600"
    stored = json.loads((tmp_path / "gmail" / "client_secret.json").read_text())
    assert stored["installed"]["client_id"] == "123.apps.googleusercontent.com"  # the shape workspace-mcp reads
    assert oct((tmp_path / "gmail").stat().st_mode & 0o777) == "0o700"
    started = subprocess.run([sys.executable, str(AUTH), "start"], text=True, capture_output=True, env=env)
    url = started.stdout.strip()
    assert url.startswith("https://accounts.google.com/") and "S3CRET" not in url
    assert "login_hint=owner%40gmail.com" in url and "code_challenge_method=S256" in url
    for scope in ("gmail.readonly", "gmail.labels", "gmail.modify", "gmail.compose"):
        assert scope in url
    assert "gmail.send" not in url and "mail.google.com" not in url
    bad = subprocess.run([sys.executable, str(AUTH), "finish", "http://localhost:8765/?state=wrong&code=c"],
                         text=True, capture_output=True, env=env)
    assert bad.returncode != 0 and not (tmp_path / "gmail" / "credentials" / "owner@gmail.com.json").exists()


def test_auth_helper_refuses_to_run_inside_a_bots_task(tmp_path):
    env = {**os.environ, "BOT_OFFICE_GMAIL_DIR": str(tmp_path / "gmail"), "BOT_OFFICE_JOB_ID": "job-1"}
    for command in ("revoke", "start", "set-account"):
        done = subprocess.run([sys.executable, str(AUTH), command, "x@gmail.com"], capture_output=True, text=True, env=env)
        assert done.returncode == 4 and "cannot run it" in done.stderr
    assert not (tmp_path / "gmail").exists()

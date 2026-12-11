"""1.1.18 (owner, Dec 10): the red "needs you" clears itself when the owner is not needed, a click on it lists every
open ask of that bot, and "Clear all" in Needs-you clears all (cards and questions included, hide-only)."""
import re
import shutil
import subprocess
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from test_agent_assignments import running_token
from test_owner_asks import PAGE, Office, _iso

from botoffice import needs_you, owner_asks
from botoffice.api import create_app
from botoffice.providers.fake import FakeAdapter

H = {"Authorization": "Bearer test-token"}


def _ids(office, **kw):
    return [item["id"] for item in needs_you.needs_you(office.store, **kw)]


# ---- 1. auto-clear ----

def test_a_waiting_turn_of_a_finished_task_is_not_red(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    tid = office.task("waiting_on_user")
    job = office.turn("BOT-OFFICE-STATUS: waiting_on_user — pick W1 or W2")
    office.sql("UPDATE jobs SET assignment_id=? WHERE id=?", (tid, str(job.id)))
    office.sql("UPDATE assignments SET status='open' WHERE id=?", (tid,))
    assert office.badge() == (True, "waiting on you")
    office.sql("UPDATE assignments SET status='done' WHERE id=?", (tid,))
    assert office.badge() == (False, None)
    office.sql("UPDATE assignments SET status='dropped' WHERE id=?", (tid,))
    assert office.badge() == (False, None)
    office.sql("UPDATE assignments SET status='open', dismissed_at=? WHERE id=?", (_iso(seconds=1), tid))
    assert office.badge() == (False, None)


def test_a_later_done_turn_clears_the_red_badge(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.turn("BOT-OFFICE-STATUS: waiting_on_user — pick W1 or W2")
    assert office.badge() == (True, "waiting on you")
    office.turn("BOT-OFFICE-STATUS: done — shipped W1, checked the deploy log", text="W1")
    assert office.badge() == (False, None)


def test_a_settled_or_expired_card_leaves_the_badge_and_needs_you(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    card = office.approval()
    assert f"p:{card}:pending" in _ids(office) and office.badge() == (True, "approval")
    office.sql("UPDATE approvals SET status='denied', decided_at=? WHERE id=?", (_iso(seconds=1), card))
    assert f"p:{card}:pending" not in _ids(office) and office.badge() == (False, None)
    office.approval(expires_at=_iso(minutes=1))   # timed out: no red
    assert office.badge() == (False, None)


def test_unattended_waiting_item_clears_when_the_bot_moves_on(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.turn("BOT-OFFICE-STATUS: waiting_on_user — which routine?", source="routine")
    assert any(i["kind"] == "unattended" and i["state"] == "waiting_on_user" for i in needs_you.needs_you(office.store))
    office.turn("BOT-OFFICE-STATUS: done — answered in chat, checked", text="hello")
    assert not any(i["kind"] == "unattended" for i in needs_you.needs_you(office.store))


def test_the_bot_can_withdraw_its_own_reply_and_task_asks_but_not_cards(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    tid = office.task("waiting_on_user")
    office.turn("BOT-OFFICE-STATUS: waiting_on_user — pick W1 or W2")
    card = office.approval()
    with closing(office.store._connect()) as db:
        assert owner_asks.clear_own(db, str(office.other.id))["cleared"] == 0                                  # only its own asks
    assert office.badge() == (True, "approval +2")
    with closing(office.store._connect()) as db:
        done = owner_asks.clear_own(db, str(office.bot.id))
    assert done["cleared"] == 2 and [a["kind"] for a in done["left"]] == ["approval"]
    assert office.badge() == (True, "approval")                        # the card is the owner's
    assert not any(i["kind"] == "assignment" and i["assignment_id"] == tid for i in needs_you.needs_you(office.store))
    assert f"p:{card}:pending" in _ids(office)
    # a changed task is a new ask: it shows again
    office.sql("UPDATE assignments SET updated_at=? WHERE id=?", (_iso(seconds=1), tid))
    assert any(a["kind"] == "task" for a in office.asks())
    # a new waiting turn is a new ask too
    office.turn("BOT-OFFICE-STATUS: waiting_on_user — again?", text="x")
    assert any(a["kind"] == "reply" for a in office.asks())


def test_agent_endpoint_clears_only_the_callers_asks(settings, monkeypatch):
    with TestClient(create_app(settings, {"codex": FakeAdapter(enabled=False)})) as client:
        store = client.app.state.store
        ada, bea = (store.create_bot(n, "", "codex", None) for n in ("Ada", "Bea"))
        with closing(store._connect()) as db:
            for bot in (ada, bea):
                db.execute("INSERT INTO assignments (id, bot_id, title, status, escalate, created_at, updated_at) "
                           "VALUES (?,?,?,?,?,?,?)", (f"t-{bot.name}", str(bot.id), "T", "waiting_on_user", "on_block",
                                                      _iso(days=1), _iso(days=1)))
        job, headers = running_token(store, ada)
        done = client.post("/v1/agent/asks/clear", headers=headers, json={}).json()
        assert done["cleared"] == 1 and done["left"] == []
        assert client.get("/v1/agent/asks", headers=headers).json() == []
        with closing(store._connect()) as db:
            assert [a["ref"] for a in owner_asks.open_asks(db, str(bea.id))[str(bea.id)]] == ["t-Bea"]
        assert client.post("/v1/agent/asks/clear", json={}).status_code in (401, 403)


def test_rules_text_tells_bots_how_to_clear():
    from botoffice import baseline
    text = baseline.RULES.default_text()
    assert "no longer need the owner" in text and "bot-task asks clear" in text and "waiting_on_user" in text
    assert '"clear"' in open("bin/bot-task").read()


# ---- 2. the red badge's list ----

def test_owner_asks_endpoint_lists_every_open_ask(settings, monkeypatch):
    with TestClient(create_app(settings, {"codex": FakeAdapter(enabled=False)})) as client:
        store = client.app.state.store
        office = Office.__new__(Office)
        office.store, office.bot = store, store.create_bot("Ada", "", "codex", None)
        office.other = store.create_bot("Bea", "", "codex", None)
        assert client.get(f"/v1/bots/{office.bot.id}/owner-asks", headers=H).json() == []   # nothing open: no badge
        card = office.approval(summary="git push origin main")
        qid = str(__import__("uuid").uuid4())
        office.sql("INSERT INTO questions (id, bot_id, message_id, payload, status, blocking, created_at) VALUES (?,?,?,?,?,?,?)",
                   (qid, str(office.bot.id), 0, __import__("json").dumps({"steps": [{"prompt": "Ship W2?", "options": [
                       {"label": "Yes", "value": "yes"}, {"label": "No", "value": "no"}]}]}), "open", 1, _iso(hours=1)))
        office.task("waiting_on_user")
        items = client.get(f"/v1/bots/{office.bot.id}/owner-asks", headers=H).json()
        kinds = [i["kind"] for i in items]
        assert kinds == ["approval", "question", "assignment"]
        approval, question, task = items
        assert approval["command"] == "git push origin main" and approval["actions"] == ["approve", "deny"]
        assert question["steps"] == [{"prompt": "Ship W2?", "options": ["Yes", "No"]}]
        assert "need the Railway token" in task["status_note"]
        assert client.get(f"/v1/bots/{office.other.id}/owner-asks", headers=H).json() == []
        # clearing them in Needs-you does not hide them from the badge's list (nor decide them)
        listed = client.get("/v1/needs-you", headers=H).json()
        assert client.post("/v1/needs-you/clear", headers=H, json={"ids": [i["id"] for i in listed]}).json()["cleared"] == len(listed)
        assert len(client.get(f"/v1/bots/{office.bot.id}/owner-asks", headers=H).json()) == 3
        assert client.get("/v1/bots/00000000-0000-0000-0000-000000000000/owner-asks", headers=H).status_code == 404


def test_owner_asks_lists_the_waiting_reply_with_its_text(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.turn("I need a choice.\nBOT-OFFICE-STATUS: waiting_on_user — pick W1 or W2")
    with closing(office.store._connect()) as db:
        shown = owner_asks.panel(db, str(office.bot.id), [])
    assert [i["kind"] for i in shown] == ["reply"] and "pick W1 or W2" in shown[0]["ask"]
    assert "I need a choice" in shown[0]["text"] and shown[0]["mid"]


def test_a_batch_shows_once_in_the_list(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    first, second = office.approval(), office.approval(summary="git push origin dev")
    batch = {"id": "pb:1:pending", "kind": "approval_batch", "approval_ids": [first, second], "bot_id": str(office.bot.id)}
    with closing(office.store._connect()) as db:
        shown = owner_asks.panel(db, str(office.bot.id), [batch])
    assert [i["id"] for i in shown] == ["pb:1:pending"]


# ---- 3. Clear all clears all ----

def test_every_kind_is_clearable_and_sticks(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    card = office.approval()
    office.question()
    office.task("waiting_on_user")
    before = needs_you.needs_you(office.store)
    assert {"approval", "question", "assignment"} <= {i["kind"] for i in before}
    assert all(i["clearable"] for i in before)
    assert needs_you.clear(office.store, [i["id"] for i in before]) == len(before)
    assert needs_you.needs_you(office.store) == []
    assert needs_you.needs_you(office.store) == []                      # it stays cleared on the next poll
    # nothing was decided: the card is pending, the badge is still red, the card shows again when re-asked
    status = office.store._connect().execute("SELECT status FROM approvals WHERE id=?", (card,)).fetchone()[0]
    assert status == "pending" and office.badge()[0] is True
    office.sql("UPDATE approvals SET reasks=1, reasked_at=? WHERE id=?", (_iso(seconds=1), card))
    assert f"p:{card}:pending:r1" in _ids(office)


def test_clear_all_through_the_api_leaves_the_list_empty(settings, monkeypatch):
    with TestClient(create_app(settings, {"codex": FakeAdapter(enabled=False)})) as client:
        store = client.app.state.store
        office = Office.__new__(Office)
        office.store, office.bot = store, store.create_bot("Ada", "", "codex", None)
        office.approval(), office.approval(summary="ls")
        office.sql("INSERT INTO questions (id, bot_id, message_id, payload, status, blocking, created_at) VALUES (?,?,?,?,?,?,?)",
                   ("q1", str(office.bot.id), 0, '{"steps": [{"prompt": "Q?"}]}', "open", 1, _iso(hours=1)))
        items = client.get("/v1/needs-you", headers=H).json()
        assert len(items) >= 3 and all(i["clearable"] for i in items)
        assert client.post("/v1/needs-you/clear", headers=H, json={"ids": [i["id"] for i in items]}).json()["cleared"] == len(items)
        assert client.get("/v1/needs-you", headers=H).json() == []


# ---- UI ----

def _run(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is unavailable")
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False, timeout=60)
    assert result.returncode == 0, result.stderr + result.stdout


def test_page_has_the_asks_panel_and_clear_all_is_for_everything():
    assert 'id="owner-asks-dialog"' in PAGE and "/owner-asks" in PAGE and "async function showOwnerAsks(" in PAGE
    assert "Nothing is waiting on you" in PAGE and "Open in chat" in PAGE
    assert "not approved, denied or answered" in PAGE                    # the confirm and the status note say it
    assert "stay until you answer them" not in PAGE                      # the old "some stay" wording is gone
    assert "needsClearable = items.filter((item) => item.clearable)" in PAGE


def test_clicking_the_badge_opens_the_list_and_rows_show_command_options_and_reply():
    first = PAGE.index("const NEEDS_LABELS")
    code = PAGE[first:PAGE.index("async function loadNeedsYou()", first)]
    _run(r'''
const assert = require("assert");
function el(tag, cls, text) { const kids = []; const node = { tag, className: cls || "", textContent: text || "", children: kids,
  append: (...c) => kids.push(...c), prepend: (...c) => kids.unshift(...c), replaceChildren: (...c) => { kids.length = 0; kids.push(...c); },
  setAttribute() {} }; return node; }
const nodes = {};
const $ = (id) => nodes[id] || (nodes[id] = { id, children: [], open: false, textContent: "", append() {}, prepend() {},
  replaceChildren(...c) { this.children = c; }, showModal() { this.open = true; }, close() { this.open = false; }, addEventListener() {} });
const state = { selected: "x" };
const calls = [];
async function api(path) { calls.push(path); return [
  { id: "p:1:pending", kind: "approval", state: "pending", bot_id: "b", actions: ["approve", "deny"], ask: "run it", command: "git push", mid: 5 },
  { id: "q:2:open", kind: "question", bot_id: "b", actions: ["answer", "skip"], ask: "asks", steps: [{ prompt: "Ship?", options: ["Yes", "No"] }], mid: 6 },
  { id: "o:reply:j", kind: "reply", bot_id: "b", actions: [], ask: "waiting", text: "pick W1 or W2", mid: 7 }]; }
async function loadBots() {} function handleError(e) { throw e; } function openAssignments() {}
async function jumpToMessage() {} async function selectBot() {} function needsAction() {}
''' + code + r'''
(async () => {
  await showOwnerAsks({ id: "b", name: "Ada" });
  assert.deepStrictEqual(calls, ["/v1/bots/b/owner-asks"]);
  const dialog = $("owner-asks-dialog"); assert.ok(dialog.open);
  const rows = $("owner-asks-list").children; assert.strictEqual(rows.length, 3);
  const flat = (n) => [n.className, n.textContent, ...(n.children || []).flatMap(flat)].join("|");
  assert.ok(flat(rows[0]).includes("needs-command") && flat(rows[0]).includes("Approve once") && flat(rows[0]).includes("Deny"));
  assert.ok(flat(rows[1]).includes("needs-options") && flat(rows[1]).includes("Yes") && flat(rows[1]).includes("Ship?"));
  assert.ok(flat(rows[2]).includes("needs-reply") && flat(rows[2]).includes("pick W1 or W2") && flat(rows[2]).includes("Open in chat"));
  assert.ok(!flat(rows[0]).includes("Clear"));                          // no Clear in the badge's list
})().catch((e) => { console.error(e); process.exit(1); });
''')


def test_an_empty_list_says_nothing_is_waiting():
    first = PAGE.index("const NEEDS_LABELS")
    code = PAGE[first:PAGE.index("async function loadNeedsYou()", first)]
    _run(r'''
const assert = require("assert");
function el(tag, cls, text) { return { className: cls || "", textContent: text || "", children: [], append() {}, prepend() {} }; }
const nodes = {};
const $ = (id) => nodes[id] || (nodes[id] = { id, children: [], open: false, textContent: "", replaceChildren(...c) { this.children = c; },
  showModal() { this.open = true; }, close() { this.open = false; }, addEventListener() {} });
const state = {}; let reloaded = 0;
async function api() { return []; }
async function loadBots() { reloaded++; } function handleError(e) { throw e; }
''' + code + r'''
(async () => {
  await showOwnerAsks({ id: "b", name: "Ada" });
  const rows = $("owner-asks-list").children;
  assert.strictEqual(rows.length, 1); assert.ok(rows[0].textContent.includes("Nothing is waiting on you from Ada"));
  assert.strictEqual(reloaded, 1);                                       // the stale badge is refreshed away
})().catch((e) => { console.error(e); process.exit(1); });
''')

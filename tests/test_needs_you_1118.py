"""1.1.20 (owner, Dec 10): the red "needs you" clears itself when the owner is not needed, a click on it lists every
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
    # the fake engine writes no reply.txt, so the chat line is the status-only stand-in, not the model's words
    assert "pick W1 or W2" in shown[0]["text"] and shown[0]["mid"]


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


# ---- fix round (review M1-M3, m1, m2, m6, m10) ----

def test_a_later_not_done_turn_clears_a_waiting_item(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.turn("BOT-OFFICE-STATUS: waiting_on_user — which routine?", source="routine")
    assert any(i["kind"] == "unattended" and i["state"] == "waiting_on_user" for i in needs_you.needs_you(office.store))
    office.turn("Still on it.\nBOT-OFFICE-STATUS: not_done — working through it", source="inbox")
    assert not any(i["kind"] == "unattended" for i in needs_you.needs_you(office.store))


def test_a_blocked_item_needs_its_own_series_to_succeed(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.turn("BOT-OFFICE-STATUS: blocked — no token", source="routine")
    office.turn("Chat.\nBOT-OFFICE-STATUS: not_done — talking", text="hi")
    assert [i["state"] for i in needs_you.needs_you(office.store) if i["kind"] == "unattended"] == ["blocked"]


def test_pacing_item_id_survives_held_turns_being_released(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    for n in range(2):
        office.sql("INSERT INTO jobs (id, bot_id, status, source, prompt, provider, created_at, failure_kind, error, not_before) "
                   "VALUES (?,?,?,?,?,?,?,?,?,?)", (f"held{n}", str(office.bot.id), "queued", "routine", "p", "codex", _iso(minutes=10 - n),
                                                   "auto_cap", "held: paced: no progress", _iso(minutes=-30)))
    (first,) = [i for i in needs_you.needs_you(office.store) if i["kind"] == "auto_cap"]
    assert needs_you.clear(office.store, [first["id"]]) == 1
    office.sql("DELETE FROM jobs WHERE id='held0'")                    # the oldest held turn is released and gone
    assert [i for i in needs_you.needs_you(office.store) if i["kind"] == "auto_cap"] == []


def test_a_cleared_card_stays_cleared_when_it_times_out(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    card = office.approval()
    assert needs_you.clear(office.store, [f"p:{card}:pending"]) == 1
    office.sql("UPDATE approvals SET status='expired', decided_at=?, expires_at=? WHERE id=?", (_iso(seconds=1), _iso(seconds=1), card))
    assert f"p:{card}:expired" in _ids(office, with_cleared=True)
    assert f"p:{card}:expired" not in _ids(office)
    # a re-ask is something new
    office.sql("UPDATE approvals SET reasks=1, reasked_at=?, status='pending', expires_at=NULL WHERE id=?", (_iso(seconds=0), card))
    assert f"p:{card}:pending:r1" in _ids(office)


def test_an_expired_card_goes_once_the_bot_moved_on(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    card = office.approval(status="expired", expires_at=_iso(hours=2))
    assert f"p:{card}:expired" in _ids(office)
    office.turn("All good.\nBOT-OFFICE-STATUS: done — carried on, checked", text="go")
    assert f"p:{card}:expired" not in _ids(office)


def test_an_expired_card_stays_when_its_own_turn_parked_on_the_owner_after_the_expiry(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    card = office.approval(status="expired", expires_at=_iso(hours=2))
    own = "own-turn"
    office.sql("UPDATE approvals SET job_id=? WHERE id=?", (own, card))
    office.sql("INSERT INTO jobs (id, bot_id, status, source, prompt, provider, created_at, finished_at, outcome) "
               "VALUES (?,?,?,?,?,?,?,?,?)", (own, str(office.bot.id), "incomplete", "chat", "p", "codex", _iso(hours=3), _iso(hours=1),
                                             "waiting_on_user: approve it"))
    assert f"p:{card}:expired" in _ids(office)


def test_card_tail_keeps_its_colon():
    assert needs_you._card_tail("p:7:pending") == ""
    assert needs_you._card_tail("p:7:pending:r1") == ":r1"
    assert needs_you._card_tail("p:7:expired:r1:o1") == ":r1:o1"
    assert needs_you._covered("p:7:expired:r1", {"p:7:pending:r1"}, set())
    assert needs_you._covered("p:7:expired:o1", {"p:7:pending:o1"}, set())
    assert not needs_you._covered("p:7:expired:o2", {"p:7:pending:o1"}, set())


def test_bot_clear_counts_a_waiting_turn_once(settings, monkeypatch):
    # a waiting routine turn is both a reply ask and an unattended item: cleared is 1, not 2
    with TestClient(create_app(settings, {"codex": FakeAdapter(enabled=False)})) as client:
        store = client.app.state.store
        ada = store.create_bot("Ada", "", "codex", None)
        office = Office.__new__(Office)
        office.store, office.bot = store, ada
        office.sql("INSERT INTO jobs (id, bot_id, status, source, prompt, provider, created_at, finished_at, outcome) "
                   "VALUES (?,?,?,?,?,?,?,?,?)", ("w2", str(ada.id), "incomplete", "routine", "p", "codex", _iso(hours=2), _iso(hours=1),
                                                 "waiting_on_user: which?"))
        job, headers = running_token(store, ada)
        body = client.post("/v1/agent/asks/clear", headers=headers, json={}).json()
        assert body["cleared"] == 1 and "refs" not in body


def test_a_timed_out_card_asked_again_shows_again_after_it_was_cleared(settings, monkeypatch):
    # rules.py re-opens the same expired card (pending, reopens+1, no reask stamp): its id carries the reopen counter
    office = Office(settings, monkeypatch)
    card = office.approval()
    assert needs_you.clear(office.store, [f"p:{card}:pending"]) == 1
    office.sql("UPDATE approvals SET status='expired', decided_at=?, expires_at=? WHERE id=?", (_iso(seconds=1), _iso(seconds=1), card))
    assert f"p:{card}:expired" not in _ids(office)
    office.sql("UPDATE approvals SET status='pending', decided_at=NULL, expires_at=NULL, reopens=reopens+1 WHERE id=?", (card,))
    assert f"p:{card}:pending:o1" in _ids(office)
    # cleared again, it times out again: still hidden; one more re-open shows again
    assert needs_you.clear(office.store, [f"p:{card}:pending:o1"]) == 1
    office.sql("UPDATE approvals SET status='expired', expires_at=? WHERE id=?", (_iso(seconds=1), card))
    assert f"p:{card}:expired:o1" not in _ids(office)
    office.sql("UPDATE approvals SET status='pending', expires_at=NULL, reopens=reopens+1 WHERE id=?", (card,))
    assert f"p:{card}:pending:o2" in _ids(office)


def test_the_rules_engine_reopen_bumps_the_counter():
    import inspect

    from botoffice import rules
    assert "reopens=reopens+1" in inspect.getsource(rules.Rules)


def test_an_unused_or_lapsed_grant_keeps_its_rerun_item_after_a_later_turn(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    card = office.approval(status="expired", expires_at=_iso(hours=2))
    office.sql("UPDATE approvals SET decisions=1, decided_at=? WHERE id=?", (_iso(minutes=5), card))   # approved, then bounced back
    office.sql("INSERT INTO jobs (id, bot_id, status, source, prompt, provider, created_at, finished_at) VALUES (?,?,?,?,?,?,?,?)",
               ("resume1", str(office.bot.id), "failed", "api", "p", "codex", _iso(minutes=10), _iso(minutes=4)))
    assert f"p:{card}:expired" in _ids(office)
    lapsed = office.approval(status="expired", expires_at=_iso(hours=2), summary="git push origin dev")
    office.sql("UPDATE approvals SET grant_expires_at=? WHERE id=?", (_iso(hours=1), lapsed))
    assert f"p:{lapsed}:expired" in _ids(office)


def test_a_turn_finished_before_the_expiry_does_not_drop_a_timed_out_card(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.sql("INSERT INTO jobs (id, bot_id, status, source, prompt, provider, created_at, finished_at) VALUES (?,?,?,?,?,?,?,?)",
               ("old1", str(office.bot.id), "succeeded", "api", "p", "codex", _iso(hours=5), _iso(hours=4)))
    card = office.approval(status="expired", expires_at=_iso(hours=2))
    assert f"p:{card}:expired" in _ids(office)


def test_a_cleared_reasked_card_stays_cleared_when_it_expires(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    card = office.approval()
    office.sql("UPDATE approvals SET reasks=1, reasked_at=? WHERE id=?", (_iso(seconds=3), card))
    assert needs_you.clear(office.store, [f"p:{card}:pending:r1"]) == 1
    office.sql("UPDATE approvals SET status='expired', expires_at=? WHERE id=?", (_iso(seconds=1), card))
    assert f"p:{card}:expired:r1" not in _ids(office)
    office.sql("UPDATE approvals SET reasks=2 WHERE id=?", (card,))        # asked again once more: new
    assert f"p:{card}:expired:r2" in _ids(office)


def test_a_new_pacing_episode_gets_a_new_item_id(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.sql("INSERT INTO jobs (id, bot_id, status, source, prompt, provider, created_at, failure_kind, error, not_before) "
               "VALUES (?,?,?,?,?,?,?,?,?,?)", ("held1", str(office.bot.id), "queued", "routine", "p", "codex", _iso(minutes=10),
                                               "auto_cap", "held: paced: no progress", _iso(minutes=-30)))
    (first,) = [i for i in needs_you.needs_you(office.store) if i["kind"] == "auto_cap"]
    assert needs_you.clear(office.store, [first["id"]]) == 1
    assert [i for i in needs_you.needs_you(office.store) if i["kind"] == "auto_cap"] == []
    # the owner turns to the bot (pacing's own end of an episode), then it is paced again: a new item
    office.sql("INSERT INTO messages (bot_id, role, source, text, created_at) VALUES (?,?,?,?,?)",
               (str(office.bot.id), "user", "chat", "hello", _iso(minutes=1)))
    (second,) = [i for i in needs_you.needs_you(office.store) if i["kind"] == "auto_cap"]
    assert second["id"] != first["id"]


def test_bot_clear_also_dismisses_its_unattended_waiting_item(settings, monkeypatch):
    with TestClient(create_app(settings, {"codex": FakeAdapter(enabled=False)})) as client:
        store = client.app.state.store
        ada = store.create_bot("Ada", "", "codex", None)
        office = Office.__new__(Office)
        office.store, office.bot = store, ada
        office.sql("INSERT INTO jobs (id, bot_id, status, source, prompt, provider, created_at, finished_at, outcome) "
                   "VALUES (?,?,?,?,?,?,?,?,?)", ("w1", str(ada.id), "incomplete", "routine", "p", "codex", _iso(hours=2), _iso(hours=1),
                                                 "waiting_on_user: which one?"))
        assert any(i["kind"] == "unattended" for i in needs_you.needs_you(store))
        job, headers = running_token(store, ada)
        assert client.post("/v1/agent/asks/clear", headers=headers, json={}).json()["cleared"] == 1
        assert not any(i["kind"] == "unattended" for i in needs_you.needs_you(store))


def test_asks_clear_prunes_rows_of_asks_that_are_gone(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    tid = office.task("waiting_on_user")
    with closing(office.store._connect()) as db:
        owner_asks.clear_own(db, str(office.bot.id))
        assert len(owner_asks._bot_cleared(db, str(office.bot.id))) == 1
    office.sql("UPDATE assignments SET status='done' WHERE id=?", (tid,))
    with closing(office.store._connect()) as db:
        owner_asks.clear_own(db, str(office.bot.id))
        assert owner_asks._bot_cleared(db, str(office.bot.id)) == {}


def test_asks_clear_after_a_cancelled_turn_hides_the_older_waiting_reply(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.turn("BOT-OFFICE-STATUS: waiting_on_user — pick W1 or W2")
    office.sql("INSERT INTO jobs (id, bot_id, status, source, prompt, provider, created_at, finished_at) VALUES (?,?,?,?,?,?,?,?)",
               ("c1", str(office.bot.id), "cancelled", "chat", "p", "codex", _iso(seconds=1), _iso(seconds=1)))
    assert [a["kind"] for a in office.asks()] == ["reply"]
    with closing(office.store._connect()) as db:
        assert owner_asks.clear_own(db, str(office.bot.id))["cleared"] == 1
    assert office.asks() == []
    office.turn("BOT-OFFICE-STATUS: waiting_on_user — again?", text="x")
    assert [a["kind"] for a in office.asks()] == ["reply"]


def test_owner_only_endpoints_reject_the_agent_token(settings, monkeypatch):
    with TestClient(create_app(settings, {"codex": FakeAdapter(enabled=False)})) as client:
        store = client.app.state.store
        ada = store.create_bot("Ada", "", "codex", None)
        job, headers = running_token(store, ada)
        assert client.get(f"/v1/bots/{ada.id}/owner-asks", headers=headers).status_code in (401, 403)
        assert client.post("/v1/needs-you/clear", headers=headers, json={"ids": ["x"]}).status_code in (401, 403)


def test_a_single_choice_question_can_be_answered_from_the_badge_list():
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
const state = { selected: "b", msgSig: "x" }; const calls = [];
async function api(path, opts) { calls.push([path, opts && opts.body]); if (path.endsWith("/owner-asks")) return [
  { id: "q:2:open", kind: "question", bot_id: "b", question_id: "2", actions: ["answer", "skip"], ask: "asks",
    steps: [{ prompt: "Ship?", options: ["Yes", "No"] }], answer_options: [{ label: "Yes", value: "yes" }, { label: "No", value: "no" }] }]; return {}; }
async function loadBots() {} async function loadMessages() {} function setStatus() {} function handleError(e) { throw e; }
function openAssignments() {} async function jumpToMessage() {} async function selectBot() {} function needsAction() {}
''' + code + r'''
(async () => {
  await showOwnerAsks({ id: "b", name: "Ada" });
  const flat = (n) => [n, ...(n.children || []).flatMap(flat)];
  const yes = flat($("owner-asks-list").children[0]).find((n) => n.textContent === "Yes" && n.onclick);
  assert.ok(yes);
  await yes.onclick();
  assert.strictEqual(calls[1][0], "/v1/bots/b/questions/2/answer");
  assert.deepStrictEqual(JSON.parse(calls[1][1]), { steps: [{ selected: ["yes"], custom: "" }] });
  assert.strictEqual(calls[2][0], "/v1/bots/b/owner-asks");             // the list reloads
})().catch((e) => { console.error(e); process.exit(1); });
''')

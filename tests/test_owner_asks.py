"""Owner asks (owner request, Dec 4): the red "needs you" badge (needs_owner on each bot) and the "Still waiting
on the owner" prompt block, from the same live sources (botoffice/owner_asks.py). Opening the chat never clears
it; resolving the ask does."""
import asyncio
import json
import shutil
import subprocess
from contextlib import closing
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from botoffice import continuation, owner_asks, workspace
from botoffice.api import CHAT_PAGE
from botoffice.domain import Slot
from botoffice.memory import Memory
from botoffice.providers.base import RunResult
from botoffice.scheduler import Scheduler
from botoffice.store import JobStore

PAGE = CHAT_PAGE.read_text()


class Replying:
    name = "codex"
    enabled = True

    def __init__(self):
        self.reply = ""

    async def login_status(self):
        return "ok"

    async def run(self, job, workspace, log_path, timeout):
        log_path.write_text("log")
        return RunResult("succeeded", exit_code=0, final_text=self.reply)


def _iso(**ago) -> str:
    return (datetime.now(UTC) - timedelta(**ago)).isoformat()


class Office:
    def __init__(self, settings, monkeypatch):
        monkeypatch.setattr(continuation, "get", lambda store: {**continuation.defaults(), "enabled": False})
        settings.ensure_dirs()
        self.settings = settings
        self.store = JobStore(settings.data_dir / "agentdesk.sqlite3")
        self.engine = Replying()
        self.scheduler = Scheduler(self.store, settings, {"codex": self.engine})
        self.bot = self.store.create_bot("MS Lead", "", "codex", None)
        self.other = self.store.create_bot("MPG Lead", "", "codex", None)

    def turn(self, reply, source="chat", sender=None, text="go"):
        self.engine.reply = reply
        _, job = self.scheduler.turns.post_message(self.bot, text, source=source, sender=sender)
        asyncio.run(self.scheduler._execute(Slot.DESKTOP_1, self.store.claim(Slot.DESKTOP_1, {"codex"})))
        return self.store.get(job.id)

    def sql(self, query, args=()):
        with closing(self.store._connect()) as db:
            db.execute(query, args)
            db.commit()

    def approval(self, status="pending", expires_at=None, bot=None, summary="git push origin main", decided_at=None):
        with closing(self.store._connect()) as db:
            cur = db.execute(
                "INSERT INTO approvals (bot_id, job_id, tool, summary, input_hash, scope, source, preset, status, "
                "expires_at, decided_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (str((bot or self.bot).id), str(uuid4()), "Bash", summary, "f" * 64, "once", "claude", "git-guard",
                 status, expires_at, decided_at, _iso(hours=3)))
            db.commit()
            return cur.lastrowid

    def question(self, status="open", prompt="Ship W2?"):
        qid = str(uuid4())
        self.sql("INSERT INTO questions (id, bot_id, message_id, payload, status, blocking, created_at) "
                 "VALUES (?,?,?,?,?,?,?)",
                 (qid, str(self.bot.id), 0, json.dumps({"steps": [{"prompt": prompt}]}), status, 1, _iso(hours=1)))
        return qid

    def task(self, status, escalate="on_block", note="need the Railway token", dismissed=None):
        tid = str(uuid4())
        self.sql("INSERT INTO assignments (id, bot_id, title, status, escalate, status_note, dismissed_at, "
                 "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (tid, str(self.bot.id), "Deploy W2", status, escalate, note, dismissed, _iso(days=2), _iso(days=2)))
        return tid

    def badge(self, bot=None):
        listed = {b.id: b for b in self.store.list_bots()}[(bot or self.bot).id]
        single = self.store.bot_unread((bot or self.bot).id)
        assert (listed.needs_owner, listed.needs_owner_reason) == (single.needs_owner, single.needs_owner_reason)
        return listed.needs_owner, listed.needs_owner_reason

    def asks(self):
        with closing(self.store._connect()) as db:
            return owner_asks.open_asks(db, str(self.bot.id)).get(str(self.bot.id), [])


def test_nothing_open_is_not_red(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    assert office.badge() == (False, None)
    office.turn("Done.\nBOT-OFFICE-STATUS: done — shipped")
    assert office.badge() == (False, None) and office.asks() == []


def test_pending_approval_is_red_until_decided(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    card = office.approval()
    assert office.badge() == (True, "approval") and office.badge(office.other) == (False, None)
    office.store.mark_read(office.bot.id, explicit=True)  # opening the chat does not clear it
    assert office.badge() == (True, "approval")
    office.sql("UPDATE approvals SET status='approved', decided_at=? WHERE id=?", (_iso(seconds=1), card))
    assert office.badge() == (False, None)


def test_expired_or_denied_approval_is_not_red(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.approval(expires_at=_iso(minutes=1))
    office.approval(status="denied")
    assert office.badge() == (False, None)


def test_open_question_is_red_until_answered(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    qid = office.question()
    assert office.badge() == (True, "question")
    office.sql("UPDATE questions SET status='answered', answered_at=? WHERE id=?", (_iso(seconds=1), qid))
    assert office.badge() == (False, None)


@pytest.mark.parametrize("status,escalate,dismissed,red", [
    ("waiting_on_user", "on_block", None, True),
    ("blocked", "on_block", None, True),
    ("blocked", "never", None, False),          # a block the bot handles itself (no owner escalation)
    ("waiting_on_user", "on_block", "x", False),  # the owner dismissed it
    ("active", "on_block", None, False),
    ("waiting_on_bot", "on_block", None, False),
    ("done", "on_block", None, False),
])
def test_task_waiting_on_the_owner(settings, monkeypatch, status, escalate, dismissed, red):
    office = Office(settings, monkeypatch)
    office.task(status, escalate, dismissed=dismissed)
    assert office.badge() == ((True, "decision") if red else (False, None))


def test_unanswered_waiting_on_user_turn_is_red_until_the_owner_writes(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.turn("BOT-OFFICE-STATUS: waiting_on_user — pick W1 or W2", source="routine")
    assert office.badge() == (True, "waiting on you")
    [ask] = office.asks()
    assert ask["kind"] == "reply" and "pick W1 or W2" in ask["what"]
    office.store.mark_read(office.bot.id, explicit=True)  # reading is not answering
    assert office.badge() == (True, "waiting on you")
    # another bot's message is not the owner
    office.store.add_message(office.bot.id, "user", "FYI", sender="MPG Lead", source="inbox")
    assert office.badge() == (True, "waiting on you")
    office.store.add_message(office.bot.id, "user", "W2", source="chat")
    assert office.badge() == (False, None)


def test_a_wait_without_a_chat_line_is_answered_by_an_owner_message_in_the_same_second(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    job = office.turn("BOT-OFFICE-STATUS: waiting_on_user — pick W1 or W2", text="which one?")
    # the turn left no chat line of its own; the owner's message that started it still has its job_id
    office.sql("UPDATE messages SET job_id=NULL WHERE job_id=? AND role<>'user'", (str(job.id),))
    with closing(office.store._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM messages WHERE job_id=? AND role='user'", (str(job.id),)).fetchone()[0]
    assert office.badge() == (True, "waiting on you")  # the message that started the turn is not an answer
    finished = office.store.get(job.id).finished_at.astimezone(UTC)

    def owner_wrote(at):
        office.sql("INSERT INTO messages (bot_id, role, sender, source, text, created_at) VALUES (?,?,?,?,?,?)",
                   (str(office.bot.id), "user", None, "chat", "W2", at))

    owner_wrote((finished - timedelta(seconds=1)).isoformat())  # before the turn ended
    assert office.badge() == (True, "waiting on you")
    # 1 ms after, in the same second as a rule, and in the other timestamp style ('Z', milliseconds) than the
    # job's '+00:00' microseconds: compared as times, not strings
    owner_wrote((finished + timedelta(milliseconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z")
    assert office.badge() == (False, None)


def test_a_later_turn_in_another_state_clears_the_wait(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.turn("BOT-OFFICE-STATUS: waiting_on_user — pick W1 or W2", source="routine")
    office.turn("Found it in the notes.\nBOT-OFFICE-STATUS: done — picked W2 per D69", source="wakeup",
                sender="Bot-Office")
    assert office.badge() == (False, None)


def test_deciding_a_card_answers_the_waiting_turn(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.turn("BOT-OFFICE-STATUS: waiting_on_user — approve card #1", source="routine")
    office.approval(status="approved", decided_at=_iso(seconds=-5))
    assert office.badge() == (False, None)


def test_reason_names_the_first_kind_and_counts_the_rest(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    office.task("waiting_on_user")
    office.question()
    office.approval()
    assert office.badge() == (True, "approval +2")
    assert [ask["kind"] for ask in office.asks()] == ["approval", "question", "task"]


def test_list_bots_uses_a_fixed_number_of_queries(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    for n in range(6):
        office.store.create_bot(f"W{n}", "", "codex", None)
    calls = []
    real = owner_asks.open_asks
    monkeypatch.setattr(owner_asks, "open_asks", lambda *a, **k: calls.append(a) or real(*a, **k))
    office.store.list_bots()
    assert len(calls) == 1  # once for all bots, not per bot


# ---- prompt block ----

def _ask(n, kind="task", hours=3):
    return {"kind": kind, "ref": str(n), "what": f'task "T{n}" waiting on the owner: ' + "x" * 150,
            "since": _iso(hours=hours)}


def test_prompt_block_absent_when_nothing_is_open():
    assert owner_asks.prompt_block([]) == ""


def test_prompt_block_lists_asks_with_ages_and_the_rule():
    text = owner_asks.prompt_block([_ask(1, hours=3), _ask(2, hours=50)])
    assert "Still waiting on the owner" in text and "(open 3h)" in text and "(open 2d)" in text
    assert "do not ask again in new words" in text and "act on the answer" in text and "do not drop the work" in text


def test_prompt_block_cuts_a_long_ask_but_keeps_its_age():
    long = {**_ask(1, hours=3), "what": "y" * 2000}
    text = owner_asks.prompt_block([long, _ask(2, hours=5)])
    [line] = [line for line in text.splitlines() if line.startswith("- y")]
    assert line.endswith("(open 3h)") and len(line) < owner_asks.ITEM_CHARS + 20
    assert "(open 5h)" not in text and "and 1 more" in text  # counted at its cut length: 400 + 170 > 600


def test_prompt_block_is_capped():
    text = owner_asks.prompt_block([_ask(n) for n in range(12)])
    listed = [line for line in text.splitlines() if line.startswith('- task "T')]
    assert 1 <= len(listed) <= owner_asks.PROMPT_ITEMS
    assert sum(len(line) for line in listed) <= owner_asks.PROMPT_BUDGET
    assert f"and {12 - len(listed)} more" in text and "bot-task asks" in text


def test_turn_prompts_carry_the_block_until_resolved(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    qid = office.question(prompt="Ship W2 tonight?")

    def prompts():
        _, job = office.scheduler.turns.post_message(office.bot, "carry on", source="routine")
        ws = settings.data_dir / f"ws-{uuid4().hex[:6]}"
        ws.mkdir(parents=True)
        prompt, _, _ = workspace.prepare_bot_workspace(office.store, Memory(settings.data_dir), office.bot, job, ws)
        return prompt, job.resume_prompt

    fresh, resume = prompts()
    for text in (fresh, resume):
        assert "Still waiting on the owner" in text and "Ship W2 tonight?" in text
    office.sql("UPDATE questions SET status='answered', answered_at=? WHERE id=?", (_iso(seconds=1), qid))
    fresh, resume = prompts()
    assert "Still waiting on the owner" not in fresh and "Still waiting on the owner" not in resume


# ---- UI (node on the real page code) ----

def _run(script: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is unavailable")
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False, timeout=60)
    assert result.returncode == 0, result.stderr + result.stdout


def test_red_badge_css_is_its_own_class():
    assert ".unread.needs-owner {" in PAGE and "--needs: #c5221f; --needs-ink: #ffffff;" in PAGE


def test_badge_is_red_with_a_reason_and_shows_without_unread():
    first = PAGE.index("function ageText(")
    code = PAGE[first:PAGE.index("function applyUnread(", first)]
    _run(r'''
const assert = require("assert");
function el(tag, cls, text) { const attrs = {}; const node = { className: cls, textContent: text, title: "",
  classList: { add: (c) => { node.className += " " + c; } },
  setAttribute: (k, v) => { attrs[k] = v; }, getAttribute: (k) => attrs[k] }; return node; }
const state = { bots: [] }; const document = { title: "" };
''' + code + r'''
assert.strictEqual(unreadBadge({ unread_count: 0 }), null);
let b = unreadBadge({ unread_count: 2, unread_since: new Date().toISOString() });
assert.strictEqual(b.className, "unread");                           // plain unread stays accent
b = unreadBadge({ unread_count: 0, needs_owner: true, needs_owner_reason: "approval" });
assert.strictEqual(b.className, "unread needs-owner clickable"); assert.strictEqual(b.textContent, "!");
assert.strictEqual(b.getAttribute("aria-label"), "needs you: approval");
assert.strictEqual(b.title, "needs you: approval (click to open it)");
b = unreadBadge({ unread_count: 3, unread_since: new Date().toISOString(), needs_owner: true, needs_owner_reason: "question" });
assert.strictEqual(b.className, "unread needs-owner clickable"); assert.ok(b.textContent.startsWith("3"));
assert.ok(b.getAttribute("aria-label").startsWith("needs you: question, 3 unread messages"));
state.bots = [{ unread_count: 2 }]; updateTitle(); assert.strictEqual(document.title, "(2) Bot-Office");
state.bots = [{ unread_count: 2 }, { unread_count: 0, needs_owner: true }]; updateTitle();
assert.strictEqual(document.title, "! (2) Bot-Office");
state.bots = [{ unread_count: 0, needs_owner: true }]; updateTitle(); assert.strictEqual(document.title, "! Bot-Office");
''')


def test_collapsed_section_badge_turns_red():
    first = PAGE.index("function sectionHead(")
    code = PAGE[first:PAGE.index("\n}\n", first) + 3]
    _run(r'''
const assert = require("assert");
function el(tag, cls, text) { const attrs = {}; const node = { tag, className: cls, textContent: text, title: "",
  dataset: {}, children: [], append: (...kids) => node.children.push(...kids), addEventListener: () => {},
  setAttribute: (k, v) => { attrs[k] = v; }, getAttribute: (k) => attrs[k] }; return node; }
const state = { renaming: null, drag: null };
''' + code + r'''
function badge(bots, open = false) {
  const toggle = sectionHead({}, { id: "s1", name: "Research", bots }, open, false).children[0];
  return toggle.children.find((kid) => kid.className && kid.className.startsWith("unread")) || null;
}
assert.strictEqual(badge([{ unread_count: 0 }]), null);
let b = badge([{ unread_count: 2 }, { marked_unread: true }]);
assert.strictEqual(b.className, "unread"); assert.strictEqual(b.textContent, "3");      // plain unread stays accent
b = badge([{ unread_count: 0, needs_owner: true }]);
assert.strictEqual(b.className, "unread needs-owner"); assert.strictEqual(b.textContent, "!");
assert.strictEqual(b.getAttribute("aria-label"), "1 bot needs you in Research"); assert.strictEqual(b.title, b.getAttribute("aria-label"));
b = badge([{ unread_count: 2, needs_owner: true }, { unread_count: 0, needs_owner: true }]);
assert.strictEqual(b.className, "unread needs-owner"); assert.strictEqual(b.textContent, "2");
assert.strictEqual(b.getAttribute("aria-label"), "2 unread, 2 bots need you in Research");
assert.strictEqual(badge([{ unread_count: 2, needs_owner: true }], true), null);     // an open section has no badge
''')


# Dec 9 (owner): a click on the red "!" opens what the bot waits on: its approval or question card, the turn's
# reply that ended waiting on him (each by its chat line id), or the bot's task list for a task
def _target(office, bot=None):
    bot_id = (bot or office.bot).id
    listed = {b.id: b for b in office.store.list_bots()}[bot_id]
    assert listed.needs_owner_target == office.store.bot_unread(bot_id).needs_owner_target
    return listed.needs_owner_target


def test_badge_target_is_the_approval_cards_chat_line(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    assert _target(office) is None
    card = office.approval()
    line = office.store.add_message(office.bot.id, "system", "approval card", source="chat")
    office.sql("UPDATE messages SET approval_id=? WHERE id=?", (card, line.id))
    assert _target(office) == {"kind": "approval", "ref": str(card), "mid": line.id}
    assert _target(office, office.other) is None


def test_badge_target_is_the_question_cards_chat_line(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    qid = office.question()
    line = office.store.add_message(office.bot.id, "assistant", "Ship W2?", source="chat")
    office.sql("UPDATE questions SET message_id=? WHERE id=?", (line.id, qid))
    assert _target(office) == {"kind": "question", "ref": qid, "mid": line.id}


def test_badge_target_for_a_task_opens_the_task_list(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    tid = office.task("waiting_on_user", "on_block")
    assert _target(office) == {"kind": "task", "ref": tid, "mid": None}


def test_badge_target_is_the_waiting_turns_reply(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    job = office.turn("BOT-OFFICE-STATUS: waiting_on_user — pick W1 or W2", source="routine")
    target = _target(office)
    lines = [m.id for m in office.store.list_messages(office.bot.id, include_hidden=True)
             if m.job_id == job.id and m.role in ("assistant", "system")]
    assert target["kind"] == "reply" and target["ref"] == str(job.id) and target["mid"] == max(lines)


def test_approval_line_lookup_uses_its_index(settings, monkeypatch):
    office = Office(settings, monkeypatch)
    with closing(office.store._connect()) as db:
        plan = " ".join(str(row[3]) for row in db.execute(
            "EXPLAIN QUERY PLAN SELECT MAX(m.id) FROM messages m WHERE m.approval_id=? AND m.archived_at IS NULL", (1,)))
    assert "messages_approval" in plan


def test_clicking_the_red_badge_opens_the_ask():
    first = PAGE.index("function ageText(")
    code = PAGE[first:PAGE.index("function applyUnread(", first)]
    _run(r'''
const assert = require("assert");
function el(tag, cls, text) { const attrs = {}; const node = { className: cls, textContent: text, title: "",
  classList: { add: (c) => { node.className += " " + c; } },
  setAttribute: (k, v) => { attrs[k] = v; }, getAttribute: (k) => attrs[k] }; return node; }
const state = { bots: [], selected: "other" }; const document = { title: "" };
const calls = [];
async function jumpToMessage(id, mid) { calls.push(["jump", id, mid]); }
async function selectBot(id) { calls.push(["select", id]); state.selected = id; }
function openAssignments() { calls.push(["tasks"]); }
function handleError(e) { throw e; }
''' + code + r'''
const event = { stopped: false, preventDefault() {}, stopPropagation() { this.stopped = true; } };
(async () => {
  assert.strictEqual(unreadBadge({ unread_count: 2, unread_since: new Date().toISOString() }).onclick, undefined);
  let b = unreadBadge({ id: "a", needs_owner: true, needs_owner_reason: "approval", needs_owner_target: { kind: "approval", ref: "7", mid: 41 } });
  b.onclick(event); await new Promise((r) => setTimeout(r, 0));
  assert.ok(event.stopped);                                     // the row's own click (select only) does not run
  assert.deepStrictEqual(calls, [["jump", "a", 41]]);
  calls.length = 0;
  b = unreadBadge({ id: "a", needs_owner: true, needs_owner_reason: "decision", needs_owner_target: { kind: "task", ref: "t", mid: null } });
  b.onclick(event); await new Promise((r) => setTimeout(r, 0));
  assert.deepStrictEqual(calls, [["select", "a"], ["tasks"]]);
  calls.length = 0;
  b = unreadBadge({ id: "a", needs_owner: true, needs_owner_reason: "approval" });   // an older server: just opens the chat
  b.onclick(event); await new Promise((r) => setTimeout(r, 0));
  assert.deepStrictEqual(calls, []);                            // already selected: nothing else to do
})().catch((e) => { console.error(e); process.exit(1); });
''')

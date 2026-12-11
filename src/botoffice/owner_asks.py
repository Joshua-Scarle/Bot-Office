"""Owner asks (Dec 4, owner request): what each bot is waiting on the owner for, right now.

One source for two things:

- the red "needs you" badge in the bot list (``needs_owner`` + ``needs_owner_reason`` on each Bot, filled by
  ``store.list_bots`` / ``store.bot_unread``), and
- the "Still waiting on the owner" block in each turn's prompt (workspace.py), so a bot keeps tracking an ask
  the owner has not answered instead of forgetting it.

An ask is open while any of these is (the same sources as needs_you.py, only the ones that wait on the owner):

1. ``approval``: a live pending approval card of the bot (not past its expiry);
2. ``question``: an open ``desk ask`` / ``bot-office-ask`` question card of the bot;
3. ``task``: an open, not dismissed assignment ``waiting_on_user``, or ``blocked`` when it escalates to the
   owner (escalate is not "never"; needs_you._assignment_state's rule);
4. ``reply``: the bot's latest finished turn ended ``waiting_on_user`` and, since that turn's chat line, the
   owner has not written to the bot (quiet.OWNER_MESSAGE_SQL), answered one of its question cards or decided
   one of its approval cards. A turn of a task already listed under 3 is not listed twice.

Each ask clears by itself once resolved (the owner answers, approves/denies, replies; the bot finishes or changes
the task, or a later turn of the bot ends in another state). Opening or reading the chat never clears it. The only
stored thing is 1.1.20's ``owner_asks_cleared`` (a bot withdrawing its own reply/task asks). Model-free, read-only
(clear_own writes), a fixed number of queries for any number of bots.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

from . import script_files
from .quiet import OWNER_MESSAGE_SQL

# badge wording, in the order the badge names them (the first open kind is the reason shown)
REASONS = {"approval": "approval", "laptop": "laptop access", "question": "question", "task": "decision",
           "reply": "waiting on you"}
PROMPT_ITEMS = 5
PROMPT_BUDGET = 600  # characters of listed asks in one prompt
ITEM_CHARS = 400  # one ask's text, cut before its age so the age always shows


def _flat(text: str, limit: int) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _when(stamp: str | None) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def age(stamp: str | None, moment: datetime | None = None) -> str:
    """'45m', '3h', '2d' since *stamp* ('?' when unknown)."""
    start = _when(stamp)
    if start is None:
        return "?"
    seconds = max(0, int(((moment or datetime.now(UTC)) - start).total_seconds()))
    if seconds < 3600:
        return f"{max(1, seconds // 60)}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _scope(column: str, bot_id: str | None) -> tuple[str, tuple]:
    return (f" AND {column}=?", (bot_id,)) if bot_id else ("", ())


def open_asks(db: sqlite3.Connection, bot_id: str | None = None,
              moment: datetime | None = None, *, with_hidden: bool = False) -> dict[str, list[dict]]:
    """{bot id: [ask, ...]} for every bot (or only *bot_id*), oldest ask first within a kind, kinds in
    REASONS order. Each ask: kind, ref (approval #, question id, task id or job id), what, since, and mid: the id of
    the chat line that shows it (the approval or question card, the turn's reply; None for a task), so a click on
    the badge can open it (Dec 9 owner request)."""
    stamp = (moment or datetime.now(UTC)).isoformat()
    bot = str(bot_id) if bot_id else None
    asks: dict[str, list[dict]] = {}

    def add(owner: str, kind: str, ref: str, what: str, since: str | None, mid: int | None = None) -> None:
        asks.setdefault(str(owner), []).append({"kind": kind, "ref": str(ref), "what": what, "since": since,
                                                "mid": int(mid) if mid else None})

    where, args = _scope("bot_id", bot)
    # the card's chat line: messages_approval index (a re-ask posts a newer line, so the newest one)
    for row in db.execute("SELECT id, bot_id, summary, created_at, reasked_at, (SELECT MAX(m.id) FROM messages m "
                          "WHERE m.approval_id=approvals.id AND m.archived_at IS NULL) AS mid FROM approvals "
                          f"WHERE status='pending' AND (expires_at IS NULL OR expires_at>?){where} ORDER BY id",
                          (stamp, *args)):
        add(row["bot_id"], "approval", row["id"], f"approval card #{row['id']}: {_flat(script_files.command_part(row['summary']), 90)}",
            row["reasked_at"] or row["created_at"], row["mid"])
    # 1.1.21: a laptop access request waits on the owner's yes/no in the bot's chat (its request line is the mid)
    for row in db.execute("SELECT id, bot_id, reason, created_at, request_message_id FROM machine_consents "
                          f"WHERE status='pending' AND expires_at>?{where} ORDER BY id", (stamp, *args)):
        add(row["bot_id"], "laptop", row["id"], f"laptop access request: {_flat(row['reason'], 90)}",
            row["created_at"], row["request_message_id"])
    for row in db.execute(f"SELECT id, bot_id, payload, created_at, message_id FROM questions WHERE status='open'{where} "
                          "ORDER BY created_at", args):
        try:
            prompt = json.loads(row["payload"])["steps"][0]["prompt"]
        except (ValueError, KeyError, IndexError, TypeError):
            prompt = ""
        add(row["bot_id"], "question", row["id"], f"question card: {_flat(prompt, 90) or 'see the chat'}",
            row["created_at"], row["message_id"])
    tasks: set[str] = set()
    for row in db.execute("SELECT id, bot_id, title, status, status_note, updated_at FROM assignments "
                          "WHERE dismissed_at IS NULL AND (status='waiting_on_user' "
                          f"OR (status='blocked' AND escalate<>'never')){where} ORDER BY updated_at", args):
        tasks.add(row["id"])
        label = "waiting on the owner" if row["status"] == "waiting_on_user" else "blocked"
        note = _flat(row["status_note"], 80)
        add(row["bot_id"], "task", row["id"],
            f'task "{_flat(row["title"], 60)}" {label}' + (f": {note}" if note else ""), row["updated_at"])
    # 4. the latest finished turn of each bot, when it ended waiting on the owner and nothing answered it since
    bots_where, bots_args = _scope("b.id", bot)
    rows = db.execute(
        "WITH latest AS (SELECT j.id, j.bot_id, j.outcome, j.finished_at, j.assignment_id, "
        # the turn's own chat line (not the owner's message that started it); messages_job index
        "(SELECT MAX(m.id) FROM messages m WHERE m.job_id=j.id AND m.role IN ('assistant','system')) AS line "
        "FROM bots b JOIN jobs j ON j.id=(SELECT x.id FROM jobs x WHERE x.bot_id=b.id "
        "AND x.status NOT IN ('queued','running','cancelled') ORDER BY x.created_at DESC, x.id DESC LIMIT 1) "
        f"WHERE 1=1{bots_where}) "
        "SELECT l.*, (SELECT a.status FROM assignments a WHERE a.id=l.assignment_id) AS task_status, "
        "(SELECT a.dismissed_at FROM assignments a WHERE a.id=l.assignment_id) AS task_dismissed "
        "FROM latest l WHERE l.outcome LIKE 'waiting_on_user%' "
        # unqualified columns resolve to messages (latest has none of them)
        f"AND NOT EXISTS (SELECT 1 FROM messages WHERE messages.bot_id=l.bot_id AND {OWNER_MESSAGE_SQL} "
        # no chat line: compare times as times (julianday reads 'T'/' ', 'Z'/'+00:00'), the same moment counts
        "AND (messages.id>l.line OR (l.line IS NULL AND julianday(messages.created_at)>=julianday(l.finished_at)))) "
        "AND NOT EXISTS (SELECT 1 FROM questions q WHERE q.bot_id=l.bot_id AND q.answered_at>l.finished_at) "
        "AND NOT EXISTS (SELECT 1 FROM approvals a WHERE a.bot_id=l.bot_id AND a.decided_at>l.finished_at)",
        bots_args).fetchall()
    for row in rows:
        if row["assignment_id"] and row["assignment_id"] in tasks:
            continue
        # 1.1.20: the task that turn was about is finished or dropped (or dismissed): nobody waits on the owner
        if row["assignment_id"] and (row["task_status"] in ("done", "dropped") or row["task_dismissed"]):
            continue
        reason = (row["outcome"] or "").partition(":")[2]
        add(row["bot_id"], "reply", row["id"],
            f"your last turn ended waiting on the owner: {_flat(reason, 110) or 'no reason given'}", row["finished_at"],
            row["line"])
    order = list(REASONS)
    hidden = {} if with_hidden else _bot_cleared(db, bot)
    for owner, items in list(asks.items()):
        # 1.1.20: asks the bot itself withdrew (`bot-task asks clear`); a new state of the same task or a new
        # waiting turn has another "since"/ref, so it shows again
        items[:] = [item for item in items if hidden.get((owner, item["kind"], item["ref"])) != item["since"]]
        if not items:
            del asks[owner]
            continue
        items.sort(key=lambda item: order.index(item["kind"]))  # stable: oldest first within a kind
    return asks


# 1.1.20: what a bot may withdraw itself: its own "reply" (last turn ended waiting_on_user) and "task" asks. Approval
# and question cards stay the owner's to settle. The row keeps the ask's "since", so a changed task or a new waiting
# turn is a new ask and shows again.
BOT_CLEARABLE = ("reply", "task")


def _cleared_table(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS owner_asks_cleared (bot_id TEXT NOT NULL, kind TEXT NOT NULL, "
               "ref TEXT NOT NULL, since TEXT, cleared_at TEXT NOT NULL, PRIMARY KEY (bot_id, kind, ref))")


def _bot_cleared(db: sqlite3.Connection, bot_id: str | None = None) -> dict[tuple[str, str, str], str | None]:
    where, args = _scope("bot_id", bot_id)
    try:
        return {(row[0], row[1], row[2]): row[3] for row in
                db.execute(f"SELECT bot_id, kind, ref, since FROM owner_asks_cleared WHERE 1=1{where}", args)}
    except sqlite3.OperationalError:  # nothing was ever cleared: the table does not exist yet
        return {}


def clear_own(db: sqlite3.Connection, bot_id: str) -> dict:
    """The bot says it no longer needs the owner: hide its own reply and task asks. Returns {"cleared": n,
    "left": [asks only the owner can settle]}. Only this bot's asks; cards are never touched."""
    bot = str(bot_id)
    every = open_asks(db, bot, with_hidden=True).get(bot, [])
    mine = open_asks(db, bot).get(bot, [])
    stamp = datetime.now(UTC).isoformat()
    _cleared_table(db)
    # forget rows of asks that are gone for good
    live = {(item["kind"], item["ref"]) for item in every}
    db.executemany("DELETE FROM owner_asks_cleared WHERE bot_id=? AND kind=? AND ref=?",
                   [(bot, kind, ref) for (b, kind, ref) in _bot_cleared(db, bot) if b == bot and (kind, ref) not in live])
    chosen = [item for item in mine if item["kind"] in BOT_CLEARABLE]
    db.executemany("INSERT OR REPLACE INTO owner_asks_cleared (bot_id, kind, ref, since, cleared_at) VALUES (?,?,?,?,?)",
                   [(bot, item["kind"], item["ref"], item["since"], stamp) for item in chosen])
    return {"cleared": len(chosen), "left": [item for item in mine if item["kind"] not in BOT_CLEARABLE],
            "refs": [(item["kind"], item["ref"]) for item in chosen]}


def badge(asks: list[dict]) -> tuple[bool, str | None]:
    """(needs_owner, needs_owner_reason) for one bot's asks: the first kind, '+N' when there are more."""
    if not asks:
        return False, None
    reason = REASONS[asks[0]["kind"]]
    return True, reason + (f" +{len(asks) - 1}" if len(asks) > 1 else "")


def target(asks: list[dict]) -> dict | None:
    """Where a click on the red badge goes: the first ask's kind, ref and chat line id (mid, None for a task,
    which opens the bot's task list). None when nothing is open."""
    if not asks:
        return None
    first = asks[0]
    return {"kind": first["kind"], "ref": first["ref"], "mid": first.get("mid")}


def prompt_block(asks: list[dict], moment: datetime | None = None) -> str:
    """The "Still waiting on the owner" note for a turn's prompt ('' when nothing is open): at most
    PROMPT_ITEMS asks and about PROMPT_BUDGET characters of them, each with its age."""
    if not asks:
        return ""
    lines: list[str] = []
    used = 0
    for item in asks[:PROMPT_ITEMS]:
        line = f"- {_flat(item['what'], ITEM_CHARS)} (open {age(item['since'], moment)})"
        if lines and used + len(line) > PROMPT_BUDGET:
            break
        lines.append(line)
        used += len(line)
    more = len(asks) - len(lines)
    tail = f"\n- … and {more} more (`bot-task asks` lists all)" if more else ""
    return ("\nStill waiting on the owner (live, as this turn started; the owner has not answered these yet):\n"
            + "\n".join(lines) + tail + "\n"
            "Keep tracking these: do not drop the work that depends on them, and do not ask again in new words "
            "(the open card or message already asks). When the owner answers, act on the answer. If one no "
            "longer applies, close it yourself where you can (update or finish the task, say so in your reply); "
            "approval and question cards only the owner can settle.\n")


def panel(db: sqlite3.Connection, bot_id: str, items: list[dict]) -> list[dict]:
    """1.1.20: what the red badge's click shows for one bot: every open ask in the badge's own order, each as a
    Needs-you-style item (the whole command and Approve/Deny of a card, the options of a question, the task's
    note, the waiting turn's last reply) plus ``mid`` (the chat line, for "Open in chat"). *items* are the bot's
    Needs-you items (needs_you.needs_you, cleared ones included: clearing there never hides the badge's list)."""
    bot = str(bot_id)
    asks = open_asks(db, bot).get(bot, [])
    by_ref: dict[tuple[str, str], dict] = {}
    for item in items:
        if item.get("kind") == "approval" and item.get("state") == "pending":
            by_ref[("approval", str(item["approval_id"]))] = item
        elif item.get("kind") == "question":
            by_ref[("question", str(item["question_id"]))] = item
        elif item.get("kind") == "laptop":
            by_ref[("laptop", str(item["consent_id"]))] = item
        elif item.get("kind") == "assignment" and item.get("state") in ("waiting_on_user", "blocked"):
            by_ref[("task", str(item["assignment_id"]))] = item
    batches = [item for item in items if item.get("kind") == "approval_batch"]
    shown: list[dict] = []
    seen_batches: set[str] = set()
    for ask in asks:
        key = (ask["kind"], ask["ref"])
        if ask["kind"] == "reply":
            line = db.execute("SELECT text FROM messages WHERE id=?", (ask["mid"],)).fetchone() if ask["mid"] else None
            shown.append({"id": f"o:reply:{ask['ref']}", "kind": "reply", "state": "waiting_on_user",
                          "bot_id": bot, "title": "Waiting on you", "ask": ask["what"], "mid": ask["mid"],
                          "text": (line["text"] if line else "")[:1500], "at": ask["since"], "actions": []})
            continue
        item = by_ref.get(key)
        if item is None and ask["kind"] == "approval":
            batch = next((b for b in batches if int(ask["ref"]) in b.get("approval_ids", [])), None)
            if batch is not None and str(batch["id"]) not in seen_batches:
                seen_batches.add(str(batch["id"]))
                shown.append({**batch, "mid": ask["mid"]})
                continue
            if batch is not None:
                continue
        if item is None:
            shown.append({"id": f"o:{ask['kind']}:{ask['ref']}", "kind": ask["kind"], "state": "open", "bot_id": bot,
                          "title": ask["kind"], "ask": ask["what"], "mid": ask["mid"], "at": ask["since"], "actions": []})
            continue
        shown.append({**item, "mid": ask["mid"] or item.get("message_id")})
    return shown

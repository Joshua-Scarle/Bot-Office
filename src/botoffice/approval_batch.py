"""0.12.72 (owner, Nov 30): batch approval cards and re-asking a card.

Batch: a bot (not in YOLO) that needs several carded steps asks once. ``bot-task approvals batch`` names its own
pending or timed-out cards (ids) or several shell commands (each judged by the gate now: a never rule, a step the
owner denied, a sudo or merge step refuses the whole batch; a step the policy already allows is left out). The cards
join one approval_batches row, re-pointed at the asking turn, and Needs you shows one item listing each command.
Approving grants each listed command once, exactly as a single card does (status approved, a 24 h grant bound to
one resume turn, decisions counter +1, an audit row per card); that one resume turn names the asking turn, so it
can consume every grant, each once. Denying denies each card (final) and wakes the bot once to carry on without
them. A card decided on its own meanwhile is skipped.

Re-ask: ``bot-task approvals reask N [--note]`` raises the bot's own pending or timed-out card again (new expiry,
the note shown, top of Needs you, a new notification). A denied card is final. At most once per card per
REASK_EVERY, so a bot cannot nag.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from . import yolo
from .rules import (
    APPROVAL_LIMIT,
    GRANT_HOURS,
    KEEP_GOING,
    STOP_LINE,
    AlreadyDecided,
    RuleError,
    _short,
    parse_event,
    resume_where,
)
from .store import now

BATCH_MIN, BATCH_MAX = 2, 12
REASK_EVERY = timedelta(hours=1)
NOTE_LIMIT = 300
OPEN = ("pending", "expired")


class BatchError(RuleError):
    """A request the bot can fix (status: the HTTP status the agent API answers with)."""

    def __init__(self, detail: str, status: int = 409):
        super().__init__(detail)
        self.status = status


def _note(note: str | None) -> str | None:
    return " ".join((note or "").split())[:NOTE_LIMIT] or None


def get(store, batch_id: int) -> dict | None:
    with closing(store._connect()) as db:
        row = db.execute("SELECT * FROM approval_batches WHERE id=?", (batch_id,)).fetchone()
        if row is None:
            return None
        cards = [dict(r) for r in db.execute("SELECT * FROM approvals WHERE batch_id=? ORDER BY id", (batch_id,))]
    return {**dict(row), "approvals": cards}


def _open_cards(db: sqlite3.Connection, batch_id: int) -> list[dict]:
    return [dict(r) for r in db.execute("SELECT * FROM approvals WHERE batch_id=? AND status IN ('pending','expired') "
                                        "AND resume_job_id IS NULL ORDER BY id", (batch_id,))]


# ---- the bot asks ----

def create(rules, job, ids: list[int] | None = None, commands: list[str] | None = None, cwd: str | None = None,
           note: str | None = None) -> dict:
    """One batch card for the calling bot's cards *ids* and/or *commands* (shell, run in *cwd*)."""
    store, bot = rules.store, str(job.bot_id)
    ids, commands = list(dict.fromkeys(ids or [])), [c for c in (commands or []) if c and c.strip()]
    if yolo.enabled(store, job.bot_id):
        raise BatchError("your turns run in YOLO (no approval cards): run the commands directly")
    if not BATCH_MIN <= len(ids) + len(commands) <= BATCH_MAX:
        raise BatchError(f"a batch takes {BATCH_MIN} to {BATCH_MAX} cards or commands", 400)
    note = _note(note)
    stamp = now()
    at = stamp.isoformat()
    # judge the commands first (nothing is carded unless the whole batch can be)
    actions, allowed = [], []
    for command in commands:
        action = parse_event({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
                              "cwd": cwd})
        if rules.workspaces is not None:
            action.workspace = str(rules.workspaces / str(job.id))
        if len(action.detail) > APPROVAL_LIMIT:
            raise BatchError(f"command {_short(command, 60)!r} is over the {APPROVAL_LIMIT} characters an approval "
                             "can show; split it", 400)
        effect, preset, why = rules.evaluate(job, action)
        refused = rules._github_merge_refused(action) if effect != "never" else None
        if effect == "never" or refused:
            raise BatchError(f"{_short(command, 80)!r} is never allowed ({refused or why}); it cannot be in a batch")
        if rules._owner_denied(job, action) is not None:
            raise BatchError(f"{_short(command, 80)!r} was denied by the owner; a denied step cannot be asked again")
        if effect in ("review", "auto-merge"):
            raise BatchError(f"{_short(command, 80)!r} has its own review (sudo or merge); run it on its own")
        if effect == "allow":
            allowed.append(command)
            continue
        actions.append((action, preset))
    if len(ids) + len(actions) < BATCH_MIN:
        raise BatchError("fewer than two of these need a card (the policy allows the others now: run them directly): "
                         + "; ".join(_short(c, 60) for c in allowed), 400)
    rechecks = []
    with closing(store._connect()) as db:
        for approval in ids:
            row = db.execute("SELECT * FROM approvals WHERE id=?", (approval,)).fetchone()
            if row is None or row["bot_id"] != bot:
                raise BatchError(f"approval #{approval} is not one of your cards", 404)
            rechecks.append(dict(row))
    for item in rechecks:
        _check_card(rules, job, item)
    with closing(store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            members = []
            for item in rechecks:
                row = db.execute("SELECT * FROM approvals WHERE id=?", (item["id"],)).fetchone()
                _check_open(db, dict(row))
                members.append(int(row["id"]))
            for action, preset in actions:
                if rules._denied_row(db, job, action) is not None:
                    raise BatchError(f"{_short(action.command, 80)!r} was denied by the owner")
                held = db.execute(rules._IN_FLIGHT, (bot, action.fingerprint, rules._task_key(db, job), at,
                                                   str(job.id))).fetchone()
                if held is not None:
                    raise BatchError(f"{_short(action.command, 80)!r} is already approved (#{held['id']}) and runs in "
                                     "its resume turn")
                approval = rules._request_in(db, job, action, preset, stamp, rules._push_plan(action, preset),
                                             rules.strict(job))
                if approval is None:
                    raise BatchError("this turn already has too many approval cards", 429)
                members.append(approval)
            members = list(dict.fromkeys(members))
            if len(members) < BATCH_MIN:
                raise BatchError("these are one card; a batch needs at least two", 400)
            cursor = db.execute("INSERT INTO approval_batches (bot_id, job_id, note, status, created_at) "
                                "VALUES (?,?,?,'pending',?)", (bot, str(job.id), note, at))
            batch_id = int(cursor.lastrowid)
            assignment = str(job.assignment_id) if job.assignment_id else None
            for approval in members:
                row = db.execute("SELECT * FROM approvals WHERE id=?", (approval,)).fetchone()
                expires = row["expires_at"] if row["status"] == "pending" else \
                    rules._expiry(stamp, row["scope"] == "unattended")
                # every card follows the asking turn (one resume turn can then use every grant)
                if not db.execute("UPDATE approvals SET batch_id=?, job_id=?, assignment_id=?, source=?, status='pending', "
                                  "decided_at=NULL, expires_at=? WHERE id=? AND status IN ('pending','expired') AND "
                                  "resume_job_id IS NULL",
                                  (batch_id, str(job.id), assignment, job.source or "api", expires, approval)).rowcount:
                    raise BatchError(f"approval #{approval} was decided meanwhile")
            summaries = [db.execute("SELECT summary FROM approvals WHERE id=?", (a,)).fetchone()[0] for a in members]
            db.execute("INSERT INTO messages (bot_id,role,source,text,created_at) VALUES (?,?,?,?,?)",
                       (bot, "system", "chat", f"Approval batch #{batch_id} requested ({len(members)} commands: "
                        + ", ".join(f"#{a}" for a in members) + ")" + (f" — {note}" if note else "") + ": "
                        + "; ".join(_short(s, 80) for s in summaries), at))
            store.policy_audit_insert(db, bot_id=bot, job_id=str(job.id), source=job.source or "api",
                                      tool="approval batch", summary=f"batch #{batch_id}: "
                                      + ", ".join(f"#{a}" for a in members), policy="asked by the bot")
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return {"id": batch_id, "status": "pending", "approvals": members, "allowed": allowed, "note": note}


def _check_card(rules, job, item: dict) -> None:
    """A card named for a batch: open, not in another open batch, and its command still not a never rule."""
    if item["status"] == "denied":
        raise BatchError(f"approval #{item['id']} was denied by the owner; a denied card is final")
    if item["status"] not in OPEN or item["resume_job_id"]:
        raise BatchError(f"approval #{item['id']} is {item['status']}; only pending or timed-out cards can be batched")
    for command, cwd in rules._remote_commands(item)[-1:]:
        action = parse_event({"hook_event_name": "PreToolUse", "tool_name": item["tool"],
                              "tool_input": {"command": command}, "cwd": cwd})
        if rules.workspaces is not None:
            action.workspace = str(rules.workspaces / str(job.id))
        effect, _preset, why = rules.evaluate(job, action)
        if effect == "never" or rules._github_merge_refused(action):
            raise BatchError(f"approval #{item['id']} is now never allowed ({why}); it cannot be in a batch")


def _check_open(db: sqlite3.Connection, item: dict) -> None:
    if item["status"] not in OPEN or item["resume_job_id"]:
        raise BatchError(f"approval #{item['id']} is {item['status']}")
    if item.get("batch_id"):
        other = db.execute("SELECT status FROM approval_batches WHERE id=?", (item["batch_id"],)).fetchone()
        if other is not None and other["status"] == "pending":
            raise BatchError(f"approval #{item['id']} is already in batch #{item['batch_id']}")


def reask(rules, job, approval_id: int, note: str | None = None) -> dict:
    """The bot raises its own pending or timed-out card again (top of Needs you, with *note*)."""
    store, bot = rules.store, str(job.bot_id)
    item = rules.get(approval_id)
    if item is None or item["bot_id"] != bot:
        raise BatchError(f"approval #{approval_id} is not one of your cards", 404)
    if item["status"] == "denied":
        raise BatchError(f"approval #{approval_id} was denied by the owner; a denied card is final and cannot be "
                         "re-asked. Carry on without it.")
    if item["status"] not in OPEN or item["resume_job_id"]:
        raise BatchError(f"approval #{approval_id} is {item['status']}; only a pending or timed-out card can be re-asked")
    stamp = now()
    if item.get("reasked_at"):
        last = datetime.fromisoformat(item["reasked_at"])
        if stamp - last < REASK_EVERY:
            again = (last + REASK_EVERY).isoformat(timespec="minutes")
            raise BatchError(f"approval #{approval_id} was re-asked at {item['reasked_at'][:16]} UTC; a card can be "
                             f"re-asked once an hour (next after {again[:16]} UTC). Keep working meanwhile.", 429)
    note = _note(note)
    at = stamp.isoformat()
    expires = item["expires_at"] if item["status"] == "pending" else rules._expiry(stamp, item["scope"] == "unattended")
    batched = None
    with closing(store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            if item.get("batch_id"):
                found = db.execute("SELECT id FROM approval_batches WHERE id=? AND status='pending'",
                                   (item["batch_id"],)).fetchone()
                batched = int(found["id"]) if found else None
            # the card follows the turn that asks again (approving it resumes that turn), unless it is batched
            job_id = item["job_id"] if batched else str(job.id)
            changed = db.execute(
                "UPDATE approvals SET status='pending', decided_at=NULL, expires_at=?, reask_note=?, reasked_at=?, "
                "reasks=reasks+1, job_id=? WHERE id=? AND bot_id=? AND status IN ('pending','expired') AND "
                "resume_job_id IS NULL AND COALESCE(reasked_at,'')=?",
                (expires, note, at, job_id, approval_id, bot, item.get("reasked_at") or "")).rowcount
            if not changed:
                raise BatchError(f"approval #{approval_id} changed meanwhile; check it with bot-task approvals {approval_id}")
            if batched:
                db.execute("UPDATE approval_batches SET reasked_at=?, reask_note=COALESCE(?, reask_note), "
                           "reasks=reasks+1 WHERE id=?", (at, note, batched))
            reasks = db.execute("SELECT reasks FROM approvals WHERE id=?", (approval_id,)).fetchone()[0]
            key = f"pb:{batched}:pending:r{reasks}" if batched else f"p:{approval_id}:pending:r{reasks}"
            db.execute("INSERT OR IGNORE INTO notify_events (key, cls, bot_id, ref, kind, created_at) "
                       "VALUES (?,?,?,?,?,?)", (key, "needs_you", bot, job_id, "approval_pending", at))
            db.execute("INSERT INTO messages (bot_id,role,source,text,created_at,approval_id) VALUES (?,?,?,?,?,?)",
                       (bot, "system", "chat", f"Approval #{approval_id} asked again"
                        + (f" (batch #{batched})" if batched else "") + (f": {note}" if note else "")
                        + f" — {_short(item['summary'])}", at, approval_id))
            store.policy_audit_insert(db, bot_id=bot, job_id=str(job.id), source=job.source or "api",
                                      tool="approval reask", summary=f"#{approval_id} {item['summary']}",
                                      policy="asked again by the bot" + (f": {note}" if note else ""),
                                      legacy=item.get("preset") or "")
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return {**(rules.get(approval_id) or item), "batch_id": batched}


# ---- the owner decides ----

def batch_resume_prompt(batch_id: int, cards: list[dict], workspace: str | None) -> str:
    lines = " ".join(f"({n}) approval #{c['id']}: {c['summary']}." for n, c in enumerate(cards, 1))
    return (f"Approval batch #{batch_id} granted by the owner. Bot-Office resumed your task so the approved steps run "
            f"now: {lines} First check each is still needed (it may have been done another way since, or the state "
            "may have changed); run each one still needed exactly as written, once, as its own command (each grant "
            "covers only that command, once, within 24 hours). "
            f"{resume_where(workspace, ' '.join(c['summary'] for c in cards))} Then carry the task forward to the end.")


def batch_deny_prompt(batch_id: int, cards: list[dict], note: str | None) -> str:
    said = f" The owner's note: {note.strip()}" if note and note.strip() else ""
    lines = " ".join(f"#{c['id']}: {c['summary']}." for c in cards)
    return (f"Approval batch #{batch_id} was denied by the owner: {lines}{said} Do not run or ask for those exact "
            f"commands again in this turn (they are refused without a card). {KEEP_GOING} {STOP_LINE}")


def _decided(store, batch_id: int, batch: dict) -> dict:
    return {**(get(store, batch_id) or batch), "already_decided": True}


def _enqueue(rules, batch: dict, assignments, text: str, bind) -> str:
    """The batch's one follow-up turn (resume or deny), bound in the enqueue transaction by *bind(db, job_id)*."""
    store = rules.store
    bot = store.get_bot(batch["bot_id"])
    if bot is None:
        raise LookupError("bot not found")
    origin = store.get(batch["job_id"])
    if origin is not None and origin.assignment_id and assignments is not None:
        current = assignments.get(origin.assignment_id)
        if current is not None and current.status not in ("done", "dropped"):
            job_id = assignments.reply(origin.assignment_id, text, hook=bind)
            if job_id is not None:
                return job_id
    _, job = store.enqueue_message(bot, text, text, origin.reason if origin else None,
                                   (origin.source if origin else None) or "chat", None, None, None, priority=1,
                                   hook=lambda db, queued: bind(db, str(queued.id)))
    return str(job.id)


def approve(rules, batch_id: int, assignments=None, seen: int | None = None) -> dict:
    """Approve every open card of the batch once: one grant each (24 h), all bound to one resume turn."""
    store = rules.store
    batch = get(store, batch_id)
    if batch is None:
        raise LookupError("approval batch not found")
    if batch["status"] != "pending" or (seen is not None and int(batch["decisions"]) != int(seen)):
        return _decided(store, batch_id, batch)
    with closing(store._connect()) as db:
        cards = _open_cards(db, batch_id)
    if not cards:
        return _decided(store, batch_id, batch)
    decisions = int(batch["decisions"])
    workspace = str(rules.workspaces / batch["job_id"]) if rules.workspaces is not None else None
    text = batch_resume_prompt(batch_id, cards, workspace)
    stamp = now()
    at, grant = stamp.isoformat(), (stamp + timedelta(hours=GRANT_HOURS)).isoformat()

    def bind(db: sqlite3.Connection, resume_job_id: str) -> None:
        if not db.execute("UPDATE approval_batches SET status='approved', decided_at=?, resume_job_id=?, "
                          "decisions=decisions+1 WHERE id=? AND status='pending' AND decisions=?",
                          (at, resume_job_id, batch_id, decisions)).rowcount:
            raise AlreadyDecided("the batch was decided meanwhile")
        granted = 0
        for card in cards:
            other = db.execute(rules._IN_FLIGHT, (card["bot_id"], card["input_hash"], card.get("task_key") or "", at,
                                                resume_job_id)).fetchone()
            if other is not None and int(other["id"]) != card["id"]:
                continue   # the same step is already approved and runs in its own resume turn
            if db.execute("UPDATE approvals SET status='approved', decided_at=?, grant_expires_at=?, resume_job_id=?, "
                          "job_id=?, decisions=decisions+1 WHERE id=? AND batch_id=? AND status IN ('pending','expired') "
                          "AND resume_job_id IS NULL", (at, grant, resume_job_id, batch["job_id"], card["id"],
                                                         batch_id)).rowcount:
                granted += 1
                store.policy_audit_insert(db, bot_id=card["bot_id"], job_id=batch["job_id"], source="owner",
                                          tool="approval approve", summary=f"#{card['id']} {card['summary']}",
                                          policy=f"approved by the owner in batch #{batch_id}: one-time grant, "
                                                 "resume turn queued", legacy=card.get("preset") or "")
        if not granted:
            raise RuleError("nothing in this batch could be approved (decided or approved meanwhile)")
        db.execute("UPDATE jobs SET origin_job_id=? WHERE id=?", (batch["job_id"], resume_job_id))
        db.execute("UPDATE messages SET hidden=1 WHERE job_id=? AND role='user'", (resume_job_id,))

    try:
        _enqueue(rules, batch, assignments, text, bind)
    except AlreadyDecided:
        return _decided(store, batch_id, batch)
    store.add_message(batch["bot_id"], "system", f"Approval batch #{batch_id} approved: "
                      + ", ".join(f"#{c['id']}" for c in cards) + " run once each in the resume turn.", source="chat")
    return get(store, batch_id) or batch


def deny(rules, batch_id: int, assignments=None, note: str | None = None, follow_up: bool = True,
         seen: int | None = None) -> dict:
    """Deny every open card of the batch (final, like a single deny) and wake the bot once to carry on."""
    store = rules.store
    note = (note or "").strip()[:500] or None
    batch = get(store, batch_id)
    if batch is None:
        raise LookupError("approval batch not found")
    if batch["status"] != "pending" or (seen is not None and int(batch["decisions"]) != int(seen)):
        return _decided(store, batch_id, batch)
    with closing(store._connect()) as db:
        cards = _open_cards(db, batch_id)
    decisions = int(batch["decisions"])
    at = now().isoformat()

    def decide(db: sqlite3.Connection, followup: str | None = None) -> None:
        if not db.execute("UPDATE approval_batches SET status='denied', decided_at=?, owner_note=?, "
                          "decisions=decisions+1 WHERE id=? AND status='pending' AND decisions=?",
                          (at, note, batch_id, decisions)).rowcount:
            raise AlreadyDecided("the batch was decided meanwhile")
        for card in cards:
            if db.execute("UPDATE approvals SET status='denied', decided_at=?, owner_note=?, job_id=?, "
                          "followup_job_id=COALESCE(?, followup_job_id), decisions=decisions+1 WHERE id=? AND "
                          "batch_id=? AND status IN ('pending','expired') AND resume_job_id IS NULL",
                          (at, note, batch["job_id"], followup, card["id"], batch_id)).rowcount:
                store.policy_audit_insert(db, bot_id=card["bot_id"], job_id=batch["job_id"], source="owner",
                                          tool="approval deny", summary=f"#{card['id']} {card['summary']}",
                                          policy=f"denied by the owner in batch #{batch_id}"
                                                 + (f": {note}" if note else ""), legacy=card.get("preset") or "")
        if followup:
            db.execute("UPDATE messages SET hidden=1 WHERE job_id=? AND role='user'", (followup,))

    woken = False
    try:
        if follow_up and cards and rules._follow_up_due({**cards[0], "job_id": batch["job_id"],
                                                         "assignment_id": None}, assignments):
            _enqueue(rules, batch, assignments, batch_deny_prompt(batch_id, cards, note),
                     lambda db, job_id: decide(db, job_id))
            woken = True
        else:
            with closing(store._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    decide(db)
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
    except AlreadyDecided:
        return _decided(store, batch_id, batch)
    store.add_message(batch["bot_id"], "system", f"Approval batch #{batch_id} denied: "
                      + ", ".join(f"#{c['id']}" for c in cards) + (". The bot carries on without them." if woken
                                                                    else ". Not run."), source="chat")
    return get(store, batch_id) or batch


def needs_you_items(db: sqlite3.Connection, bots: dict, store=None) -> list[dict]:
    """One Needs-you item per open batch (the commands listed), newest ask first."""
    from .store import approval_card
    items = []
    for batch in db.execute("SELECT * FROM approval_batches WHERE status='pending' "
                            "ORDER BY COALESCE(reasked_at, created_at) DESC LIMIT 20").fetchall():
        bot = bots.get(batch["bot_id"])
        if bot is None:
            continue
        cards = _open_cards(db, batch["id"])
        if not cards:
            continue
        commands = [{"approval_id": c["id"], "command": c["summary"], "state": c["status"],
                     "class": approval_card(store, c)["label"] if store is not None else c["preset"]} for c in cards]
        note = batch["reask_note"] or batch["note"]
        items.append({
            "id": f"pb:{batch['id']}:pending:{batch['decisions']}:{batch['reasks']}", "kind": "approval_batch",
            "state": "pending", "bot_id": batch["bot_id"], "bot_name": bot["name"], "notify": bool(bot["notify"]),
            "batch_id": batch["id"], "decisions": int(batch["decisions"] or 0), "job_id": batch["job_id"],
            "approval_ids": [c["id"] for c in cards], "title": f"Approval batch #{batch['id']}",
            "ask": (f"{bot['name']} asks to run {len(cards)} commands (batch #{batch['id']}, one click approves each "
                    "once)" + (f": {note}" if note else "") + (" — asked again" if batch["reasks"] else "")),
            "commands": commands, "command": "\n\n".join(f"#{c['approval_id']} {c['command']}" for c in commands),
            "reasked": bool(batch["reasks"]), "at": batch["reasked_at"] or batch["created_at"],
            "actions": ["approve_batch", "deny_batch"],
        })
    return items


"""0.12.72 (owner, Nov 30): batch approval cards and re-asking a card.

Batch: a bot (not in YOLO) that needs several carded steps asks once. ``bot-task approvals batch`` names its own
pending or timed-out cards (ids) or several shell commands (each judged by the gate now). The whole batch is refused,
with nothing carded or changed, when any step (each reading of a named card's own whole command) is a never rule, a
step the owner denied, sudo, a merge or other protected git step (presets system / git-guard, review or auto-merge
effects), a non-shell tool or push plan, a card decided once, or a card of another task; a step the policy already
allows is left out. Raising a timed-out card again counts as its re-ask (once per REASK_EVERY). The cards join one
approval_batches row, re-pointed at the asking turn (same task), and Needs you shows one item listing each command.
Approving grants each card once, exactly as a single card's approve does, but only while it is pending, unexpired,
never decided and unchanged (job_id, input_hash, decisions); a card that timed out or was decided meanwhile is
skipped, never granted from the batch, and shows on its own needing a Re-run. One resume turn names the asking turn,
so it can consume every grant, each once. Denying denies each card (final) and wakes the bot once to carry on
without them.

Re-ask: ``bot-task approvals reask N [--note]`` raises the bot's own pending or timed-out card again (new expiry,
the note shown, top of Needs you, a new notification); the card keeps its job, assignment, source and task. A denied
card is final. At most once per card per REASK_EVERY, so a bot cannot nag.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from . import git_guard, policy, script_files, sudo_review, yolo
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
SHELL_TOOLS = frozenset({"bash", "shell", "exec_command", "run_shell_command"})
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


def grantable(card: dict, batch: dict, at: str) -> bool:
    """A batch's "Approve all once" grants a card only while it is pending, unexpired, never decided and still
    the batch's (same asking turn). A timed-out or once-decided card needs its own Re-run (single approve)."""
    expires = card.get("expires_at")
    return (card.get("status") == "pending" and not card.get("resume_job_id") and (not expires or str(expires) > at)
            and int(card.get("decisions") or 0) == 0 and str(card.get("job_id")) == str(batch["job_id"])
            and card.get("batch_id") == batch["id"])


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
        refused = _refusal(rules, job, action, effect, preset, why)
        if refused:
            raise BatchError(f"{_short(command, 80)!r} {refused}")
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
        if item["status"] == "expired":
            _reask_due(item, stamp)   # a timed-out card raised again counts as a re-ask (once an hour)
    with closing(store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            members = []
            task = rules._task_key(db, job)
            for item in rechecks:
                row = dict(db.execute("SELECT * FROM approvals WHERE id=?", (item["id"],)).fetchone())
                _check_open(db, row)
                if (row["task_key"] or "") != (task or ""):
                    # a card stays with its own task (its grant and resume turn belong there): re-ask it instead
                    raise BatchError(f"approval #{row['id']} belongs to another task; re-ask it with bot-task "
                                     f"approvals reask {row['id']} instead of batching it here")
                if (row["status"], row["input_hash"], int(row["decisions"] or 0), row["reasked_at"]) != \
                        (item["status"], item["input_hash"], int(item["decisions"] or 0), item["reasked_at"]):
                    raise BatchError(f"approval #{row['id']} changed meanwhile; check it and ask again")
                members.append(int(row["id"]))
            reopened = {int(item["id"]) for item in rechecks if item["status"] == "expired"}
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
                                  "decided_at=NULL, expires_at=?, reasked_at=CASE WHEN ? THEN ? ELSE reasked_at END "
                                  "WHERE id=? AND status IN ('pending','expired') AND resume_job_id IS NULL AND "
                                  "decisions=0",
                                  (batch_id, str(job.id), assignment, job.source or "api", expires,
                                   int(approval in reopened), at, approval)).rowcount:
                    raise BatchError(f"approval #{approval} was decided meanwhile (or was decided once before); "
                                     "it cannot be in a batch")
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


def _refusal(rules, job, action, effect: str, preset: str | None, why: str) -> str | None:
    """Why a step cannot be in a batch (it is refused, or it has its own review), or None. Checked for every
    command and for every reading of every named card; one refusal refuses the whole batch."""
    refused = rules._github_merge_refused(action) if effect != "never" else None
    if effect == "never" or refused:
        return f"is never allowed ({refused or why}); it cannot be in a batch"
    if effect in ("review", "auto-merge"):
        return "has its own review (sudo or merge); run it on its own"
    if preset in ("system", git_guard.PRESET):
        return "is a sudo or protected git step (push, merge, branch delete ...) with its own card; run it on its own"
    command = action.command or ""
    if command and sudo_review.is_sudo(command) and policy.runs_sudo(command):
        return "runs sudo, which has its own review; run it on its own"
    if rules._owner_denied(job, action) is not None:
        return "was denied by the owner; a denied step cannot be asked again"
    return None


def _check_card(rules, job, item: dict) -> None:
    """A card named for a batch: open, never decided, a plain shell command, not in another open batch, and
    each reading of its own whole command still something an ordinary card may grant (no never rule, sudo,
    merge or protected git step, no owner denial)."""
    ident = f"approval #{item['id']}"
    if item["status"] == "denied":
        raise BatchError(f"{ident} was denied by the owner; a denied card is final")
    if item["status"] not in OPEN or item["resume_job_id"]:
        raise BatchError(f"{ident} is {item['status']}; only pending or timed-out cards can be batched")
    if int(item.get("decisions") or 0) > 0:
        raise BatchError(f"{ident} was already decided once; the owner re-runs it on its own card")
    if item.get("preset") in ("system", git_guard.PRESET):
        raise BatchError(f"{ident} is a sudo or protected git step (push, merge ...) with its own card; it cannot "
                         "be in a batch")
    if str(item.get("tool") or "").lower() not in SHELL_TOOLS or item.get("push_plan"):
        raise BatchError(f"{ident} is a {item.get('tool') or 'non-shell'} call, not a shell command; it cannot be "
                         "in a batch")
    readings = rules._remote_commands(item)
    if not readings:
        raise BatchError(f"{ident} could not be read as a shell command; it cannot be in a batch")
    for command, cwd in readings:
        action = parse_event({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                              "tool_input": {"command": command}, "cwd": cwd})
        if rules.workspaces is not None:
            action.workspace = str(rules.workspaces / str(job.id))
        effect, preset, why = rules.evaluate(job, action)
        refused = _refusal(rules, job, action, effect, preset, why)
        if refused:
            raise BatchError(f"{ident} {refused}")


def _reask_due(item: dict, stamp: datetime) -> None:
    """At most one re-ask per card per REASK_EVERY (429 otherwise)."""
    if not item.get("reasked_at"):
        return
    last = datetime.fromisoformat(item["reasked_at"])
    if stamp - last < REASK_EVERY:
        again = (last + REASK_EVERY).isoformat(timespec="minutes")
        raise BatchError(f"approval #{item['id']} was re-asked at {item['reasked_at'][:16]} UTC; a card can be "
                         f"re-asked once an hour (next after {again[:16]} UTC). Keep working meanwhile.", 429)


def _check_open(db: sqlite3.Connection, item: dict) -> None:
    if item.get("source") == "machine":
        # a computer card is decided only by the owner in its own flow (machines.py), never batched
        raise BatchError(f"approval #{item['id']} asks for your computer; it cannot be in a batch")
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
    if item.get("source") == "machine":
        raise BatchError(f"approval #{approval_id} asks for the owner's computer; `machine request` asks again")
    if item["status"] == "denied":
        raise BatchError(f"approval #{approval_id} was denied by the owner; a denied card is final and cannot be "
                         "re-asked. Carry on without it.")
    if item["status"] not in OPEN or item["resume_job_id"]:
        raise BatchError(f"approval #{approval_id} is {item['status']}; only a pending or timed-out card can be re-asked")
    stamp = now()
    _reask_due(item, stamp)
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
            # a re-ask refreshes only the card's place, note, expiry and notification: it stays with its own
            # job, assignment, source and task (approving it resumes the turn that first asked)
            job_id = item["job_id"]
            changed = db.execute(
                "UPDATE approvals SET status='pending', decided_at=NULL, expires_at=?, reask_note=?, reasked_at=?, "
                "reasks=reasks+1 WHERE id=? AND bot_id=? AND status IN ('pending','expired') AND "
                "resume_job_id IS NULL AND COALESCE(reasked_at,'')=? AND job_id=? AND input_hash=? AND "
                "decisions=?",
                (expires, note, at, approval_id, bot, item.get("reasked_at") or "", item["job_id"],
                 item["input_hash"], int(item.get("decisions") or 0))).rowcount
            if not changed:
                raise BatchError(f"approval #{approval_id} changed meanwhile; check it with bot-task approvals {approval_id}")
            if batched:
                db.execute("UPDATE approval_batches SET reasked_at=?, reask_note=COALESCE(?, reask_note), "
                           "reasks=reasks+1 WHERE id=?", (at, note, batched))
                reasks = db.execute("SELECT reasks FROM approval_batches WHERE id=?", (batched,)).fetchone()[0]
            else:
                reasks = db.execute("SELECT reasks FROM approvals WHERE id=?", (approval_id,)).fetchone()[0]
            key = f"pb:{batched}:pending:r{reasks}" if batched else f"p:{approval_id}:pending:r{reasks}"
            db.execute("INSERT OR IGNORE INTO notify_events (key, cls, bot_id, ref, kind, created_at) "
                       "VALUES (?,?,?,?,?,?)", (key, "needs_you", bot, job_id, "approval_pending", at))
            db.execute("INSERT INTO messages (bot_id,role,source,text,created_at,approval_id) VALUES (?,?,?,?,?,?)",
                       (bot, "system", "chat", f"Approval #{approval_id} asked again"
                        + (f" (batch #{batched})" if batched else "") + (f": {note}" if note else "")
                        + f" — {_short(item['summary'])}", at, approval_id))
            store.policy_audit_insert(db, bot_id=bot, job_id=job_id, source=job.source or "api",
                                      tool="approval reask", summary=f"#{approval_id} {item['summary']}",
                                      policy="asked again by the bot" + (f": {note}" if note else ""),
                                      legacy=item.get("preset") or "")
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return {**(rules.get(approval_id) or item), "batch_id": batched}


SKIP_EVERY = timedelta(hours=1)


def skip(rules, job, approval_id: int, note: str | None = None) -> dict:
    """0.12.73: one grant, one resume turn. The resume turn holding approval #N's grant declines the step
    (``bot-task approvals skip N --note WHY``): the card closes for good ('settled', skipped_at set) and is
    never offered to the owner again. Only an explicit skip closes it: a resume turn that just ends without the
    step (out of turns, blocked on something else, an empty reply) leaves the card for the owner's Re-run, so an
    approved step is never lost silently. At most one skip of the same step (bot, fingerprint, task) per
    SKIP_EVERY: a second one within the hour is refused (429) and the card goes back to the owner instead, so a
    bot cannot loop ask, approve, skip, ask."""
    store, bot = rules.store, str(job.bot_id)
    item = rules.get(approval_id)
    if item is None or item["bot_id"] != bot:
        raise BatchError(f"approval #{approval_id} is not one of your cards", 404)
    if item["status"] != "approved" or item["resume_job_id"] != str(job.id):
        state = "already ran" if item["status"] == "consumed" else item["status"]
        raise BatchError(f"approval #{approval_id} is {state}; only the approved card whose grant this resume turn "
                         "holds can be skipped")
    note = _note(note)
    stamp = now()
    at = stamp.isoformat()
    with closing(store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            earlier = db.execute("SELECT id, skipped_at FROM approvals WHERE bot_id=? AND input_hash=? AND "
                                 "COALESCE(task_key,'')=? AND skipped_at IS NOT NULL AND skipped_at>? AND id<>? "
                                 "ORDER BY skipped_at DESC LIMIT 1",
                                 (bot, item["input_hash"], item.get("task_key") or "",
                                  (stamp - SKIP_EVERY).isoformat(), approval_id)).fetchone()
            if earlier is not None:
                raise BatchError(f"you skipped approval #{earlier['id']} for this exact step at "
                                 f"{earlier['skipped_at'][:16]} UTC and asked for it again since; a step can be "
                                 "skipped once an hour. Run it now if it is needed; if not, say why in your reply "
                                 f"and end the turn: approval #{approval_id} then goes back to the owner.", 429)
            if not db.execute("UPDATE approvals SET status='settled', decided_at=?, grant_expires_at=NULL, "
                              "skipped_at=?, skip_note=? WHERE id=? AND bot_id=? AND status='approved' AND "
                              "resume_job_id=?", (at, at, note, approval_id, bot, str(job.id))).rowcount:
                raise BatchError(f"approval #{approval_id} changed meanwhile; check it with bot-task approvals "
                                 f"{approval_id}")
            db.execute("INSERT INTO messages (bot_id,role,source,text,created_at,approval_id) VALUES (?,?,?,?,?,?)",
                       (bot, "system", "chat", f"Approval #{approval_id} closed: the bot skipped the approved step "
                        f"({_short(item['summary'])})" + (f": {note}" if note else "; its reply says why")
                        + ". Not run. If it is needed later, the bot asks again.", at, approval_id))
            store.policy_audit_insert(db, bot_id=bot, job_id=str(job.id), source="resume", tool="approval skipped",
                                      summary=f"#{approval_id} {item['summary']}",
                                      policy="approved, but the resume turn declined it; card closed (one grant, "
                                             "one resume turn)" + (f": {note}" if note else ""),
                                      legacy=item.get("preset") or "")
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return rules.get(approval_id) or item


# ---- the owner decides ----

def batch_resume_prompt(batch_id: int, cards: list[dict], workspace: str | None) -> str:
    lines = " ".join(f"({n}) approval #{c['id']}: {script_files.command_part(c['summary'])}." for n, c in enumerate(cards, 1))
    return (f"Approval batch #{batch_id} granted by the owner. Bot-Office resumed your task so the approved steps run "
            f"now: {lines} First check each is still needed (it may have been done another way since, or the state "
            "may have changed); run each one still needed exactly as written, once, as its own command (each grant "
            "covers only that command, once, within 24 hours). For each one no longer needed, do not run it: run "
            "`bot-task approvals skip N --note WHY` with its approval number and say why (its card then closes and is "
            "not offered to the owner again). "
            f"{resume_where(workspace, ' '.join(script_files.command_part(c['summary']) for c in cards))} Then carry the task forward to the end.")


def batch_deny_prompt(batch_id: int, cards: list[dict], note: str | None) -> str:
    said = f" The owner's note: {note.strip()}" if note and note.strip() else ""
    lines = " ".join(f"#{c['id']}: {script_files.command_part(c['summary'])}." for c in cards)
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
    """Approve every grantable card of the batch once: one grant each (24 h), all bound to one resume turn.

    Each card is granted exactly as a single card's approve: only while it is pending, unexpired, never decided
    (decisions unchanged at 0), on the batch's turn and holding the action read here (job_id, input_hash), in
    one conditional UPDATE per card inside the resume turn's transaction. A card that timed out or was decided
    once is skipped (never granted from the batch): it shows on its own with Re-run. When no card can be
    granted the batch closes as expired and nothing is granted."""
    store = rules.store
    batch = get(store, batch_id)
    if batch is None:
        raise LookupError("approval batch not found")
    if batch["status"] != "pending" or (seen is not None and int(batch["decisions"]) != int(seen)):
        return _decided(store, batch_id, batch)
    stamp = now()
    at, grant = stamp.isoformat(), (stamp + timedelta(hours=GRANT_HOURS)).isoformat()
    with closing(store._connect()) as db:
        opened = _open_cards(db, batch_id)
    if not opened:
        return _decided(store, batch_id, batch)
    cards = [card for card in opened if grantable(card, batch, at)]
    skipped = [card for card in opened if card not in cards]
    decisions = int(batch["decisions"])
    if not cards:
        with closing(store._connect()) as db:
            changed = db.execute("UPDATE approval_batches SET status='expired', decided_at=? WHERE id=? AND "
                                 "status='pending' AND decisions=?", (at, batch_id, decisions)).rowcount
            db.commit()
        if changed:
            store.add_message(batch["bot_id"], "system", f"Approval batch #{batch_id}: nothing granted; "
                              + ", ".join(f"#{c['id']}" for c in skipped) + " timed out or were decided before, so "
                              "each needs its own Re-run.", source="chat")
        return {**(get(store, batch_id) or batch), "granted": [], "needs_rerun": [c["id"] for c in skipped]}
    workspace = str(rules.workspaces / batch["job_id"]) if rules.workspaces is not None else None
    text = batch_resume_prompt(batch_id, cards, workspace)
    granted: list[int] = []

    def bind(db: sqlite3.Connection, resume_job_id: str) -> None:
        granted.clear()
        if not db.execute("UPDATE approval_batches SET status='approved', decided_at=?, resume_job_id=?, "
                          "decisions=decisions+1 WHERE id=? AND status='pending' AND decisions=?",
                          (at, resume_job_id, batch_id, decisions)).rowcount:
            raise AlreadyDecided("the batch was decided meanwhile")
        for card in cards:
            other = db.execute(rules._IN_FLIGHT, (card["bot_id"], card["input_hash"], card.get("task_key") or "", at,
                                                resume_job_id)).fetchone()
            if other is not None and int(other["id"]) != card["id"]:
                continue   # the same step is already approved and runs in its own resume turn
            if db.execute("UPDATE approvals SET status='approved', decided_at=?, grant_expires_at=?, resume_job_id=?, "
                          "decisions=decisions+1 WHERE id=? AND batch_id=? AND status='pending' AND "
                          "(expires_at IS NULL OR expires_at>?) AND resume_job_id IS NULL AND decisions=? AND "
                          "job_id=? AND input_hash=?",
                          (at, grant, resume_job_id, card["id"], batch_id, at, int(card.get("decisions") or 0),
                           batch["job_id"], card["input_hash"])).rowcount:
                granted.append(int(card["id"]))
                store.policy_audit_insert(db, bot_id=card["bot_id"], job_id=batch["job_id"], source="owner",
                                          tool="approval approve", summary=f"#{card['id']} {card['summary']}",
                                          policy=f"approved by the owner in batch #{batch_id}: one-time grant, "
                                                 "resume turn queued", legacy=card.get("preset") or "")
        if not granted:
            raise RuleError("nothing in this batch could be approved (timed out, decided or approved meanwhile); "
                            "Re-run each card on its own")
        db.execute("UPDATE jobs SET origin_job_id=? WHERE id=?", (batch["job_id"], resume_job_id))
        db.execute("UPDATE messages SET hidden=1 WHERE job_id=? AND role='user'", (resume_job_id,))

    try:
        _enqueue(rules, batch, assignments, text, bind)
    except AlreadyDecided:
        return _decided(store, batch_id, batch)
    rest = [c["id"] for c in opened if c["id"] not in granted]
    store.add_message(batch["bot_id"], "system", f"Approval batch #{batch_id} approved: "
                      + ", ".join(f"#{a}" for a in granted) + " run once each in the resume turn."
                      + (" Not granted (timed out or decided before; each needs its own Re-run): "
                         + ", ".join(f"#{a}" for a in rest) + "." if rest else ""), source="chat")
    return {**(get(store, batch_id) or batch), "granted": granted, "needs_rerun": rest}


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
        at = now().isoformat()
        cards = [c for c in _open_cards(db, batch["id"]) if grantable(c, dict(batch), at)]
        if not cards:
            continue   # its timed-out cards show on their own, with Re-run
        commands = [{"approval_id": c["id"], "command": c["summary"], "state": c["status"],
                     "class": approval_card(store, c)["label"] if store is not None else c["preset"]} for c in cards]
        note = batch["reask_note"] or batch["note"]
        items.append({
            # the same id as the batch's notify_events key (pb:N:pending, :rK once re-asked): routing and digest
            "id": f"pb:{batch['id']}:pending" + (f":r{batch['reasks']}" if batch["reasks"] else ""),
            "kind": "approval_batch",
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


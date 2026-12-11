"""0.10.0 Needs-you: what is waiting on Joshua, computed from the database (no model calls).

Items: assignments that ask for him (waiting on him, blocked, stalled, past due), failed
unattended turns and bots that failed the same way three times in a row. Each item id names its
state, so a resolved item disappears and a new state (or a new failure) comes back as a new id.
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from . import approval_batch, continuation, git_guard, machine_consent, msg_guard, owner_asks, pacing, script_files
from .assignments import utc_time
from .catalog import ENGINE_LABELS
from .cron import to_cron_time
from .store import PARKED_SQL, JobStore, approval_card, now

FAILED_WINDOW = timedelta(hours=72)
REPEAT_FAILURES = 3
# failures Joshua must act on wherever they happen; other failures only of turns he did not start
ACTION_KINDS = ("auth", "usage_limit", "gate", "budget")
UNATTENDED = ("routine", "wakeup", "inbox", "api", "trigger")
# 0.12.15: turns nobody watches that end badly (blocked, waiting on the owner, failed, no status line) stay
# listed for a week, one item per bot, routine/assignment/watcher and reason, until a later run of the same
# one succeeds or the owner dismisses it. Assignment turns that end blocked or waiting already have their
# assignment item; routine, wake-up and watcher turns must end with a status line, bot replies need not.
UNATTENDED_WINDOW = timedelta(days=7)
BAD_END_SOURCES = ("routine", "wakeup", "inbox", "trigger")
NO_STATUS_SOURCES = BAD_END_SOURCES
NO_STATUS_REASON = "the turn ended without a BOT-OFFICE-STATUS line"
NO_EVIDENCE_REASON = "it said done without saying what it checked or how"
END_WORDS = {"blocked": "ended blocked", "waiting_on_user": "is waiting on you", "failed": "failed",
             "no_status": "ended without a status line", "no_evidence": "finished with nothing to show it was checked"}
ASSIGNMENT_ACTIONS = ["reply", "start", "done", "dismiss"]
# #10: a job parked on a usage limit for longer than this gets one notice per attempt
PARK_NOTICE_AFTER = timedelta(minutes=10)
NOTICE_TZ = "America/New_York"


def _assignment_state(row: sqlite3.Row, stamp: datetime) -> str | None:
    if row["stalled_at"]:
        return "stalled"
    status, escalate = row["status"], row["escalate"]
    if status == "waiting_on_user":
        return status
    if status == "blocked" and escalate != "never":
        return status
    if status == "waiting_on_bot" and escalate == "always":
        return status
    if row["due_at"] and utc_time(row["due_at"]) < stamp:
        return "overdue"
    return None


def _assignment_ask(row: sqlite3.Row, state: str, bot: str) -> str:
    note = row["status_note"] or ""
    title = row["title"]
    return {
        "waiting_on_user": f'{bot} needs you on "{title}": {note or "see the chat"}',
        "blocked": f'{bot} is blocked on "{title}": {note or "see the chat"}',
        "waiting_on_bot": f'{bot} is waiting on another bot for "{title}"' + (f": {note}" if note else ""),
        "stalled": f'No progress on "{title}" for a while; nudge, reply or stop it',
        "overdue": f'"{title}" is past its due time',
    }[state]


def needs_you(store: JobStore, *, with_cleared: bool = False) -> list[dict]:
    stamp = now()
    items: list[dict] = []
    with closing(store._connect()) as db:
        bots = {row["id"]: row for row in db.execute("SELECT id, name, notify FROM bots")}
        withdrawn = owner_asks._bot_cleared(db)  # 1.1.20: task asks a bot withdrew itself
        for row in db.execute("SELECT * FROM questions WHERE status='open'"):
            bot = bots.get(row["bot_id"])
            if bot:
                steps = json.loads(row["payload"])["steps"]
                prompt = steps[0]["prompt"]
                items.append({"id": f"q:{row['id']}:open", "kind": "question", "state": "open",
                              "bot_id": row["bot_id"], "bot_name": bot["name"],
                              "notify": bool(bot["notify"]), "question_id": row["id"],
                              "title": "Question", "ask": f"{bot['name']} asks: {prompt[:120]}",
                              # 1.1.20: what the red badge panel shows: each question with its options
                              "steps": [{"prompt": step["prompt"], "options": [o["label"] for o in step.get("options", [])]}
                                        for step in steps],
                              "message_id": row["message_id"],
                              # one single-choice step: its options can be answered right from the red badge list
                              "answer_options": ([{"label": o["label"], "value": o["value"]} for o in steps[0].get("options", [])]
                                                 if len(steps) == 1 and not steps[0].get("multiSelect") else []),
                              "at": row["created_at"], "actions": ["answer", "skip"]})
        for row in db.execute("SELECT * FROM assignments WHERE status NOT IN ('done','dropped') "
                              "AND dismissed_at IS NULL ORDER BY updated_at DESC"):
            bot = bots.get(row["bot_id"])
            state = _assignment_state(row, stamp)
            if bot is None or state is None:
                continue
            if state in ("waiting_on_user", "blocked") and \
                    withdrawn.get((str(row["bot_id"]), "task", str(row["id"]))) == row["updated_at"]:
                continue
            # the newest evidence the bot gave (stale or too short ones too), so the owner can judge it
            given = db.execute("SELECT note FROM assignment_events WHERE assignment_id=? AND kind='evidence' "
                               "ORDER BY id DESC LIMIT 1", (row["id"],)).fetchone()
            ask = _assignment_ask(row, state, bot["name"])
            if given and state == "waiting_on_user":
                ask += f' (last evidence given: "{given["note"][:200]}")'
            items.append({
                "id": f"a:{row['id']}:{state}:{row['stalled_at'] or row['updated_at']}",
                "kind": "assignment", "state": state, "bot_id": row["bot_id"], "bot_name": bot["name"],
                "notify": bool(bot["notify"]), "assignment_id": row["id"], "title": row["title"],
                "ask": ask, "at": row["stalled_at"] or row["updated_at"], "status_note": row["status_note"] or "",
                "evidence": given["note"] if given else None, "actions": ASSIGNMENT_ACTIONS,
            })
        # 0.11.4: a task the owner created that its bot dropped, until the owner dismisses it
        for row in db.execute("SELECT * FROM assignments WHERE status='dropped' AND created_by='user' "
                              "AND updated_by LIKE 'bot:%' AND dismissed_at IS NULL AND closed_at>=? "
                              "ORDER BY closed_at DESC LIMIT 50", ((stamp - FAILED_WINDOW).isoformat(),)):
            bot = bots.get(row["bot_id"])
            if bot is None:
                continue
            items.append({
                "id": f"a:{row['id']}:dropped_by_bot:{row['closed_at']}", "kind": "assignment",
                "state": "dropped_by_bot", "bot_id": row["bot_id"], "bot_name": bot["name"],
                "notify": bool(bot["notify"]), "assignment_id": row["id"], "title": row["title"],
                "ask": f'{bot["name"]} dropped your task "{row["title"]}": {row["status_note"] or "no note"}',
                "at": row["closed_at"], "actions": ["dismiss"],
            })
        _unattended(db, bots, items, stamp)
        for bot_id, bot in bots.items():
            last = db.execute(
                "SELECT id, status, failure_kind, dismissed_at FROM jobs WHERE bot_id=? AND status NOT IN "
                "('queued','running','cancelled') ORDER BY finished_at DESC LIMIT ?",
                (bot_id, REPEAT_FAILURES)).fetchall()
            kinds = {row["failure_kind"] for row in last if row["status"] == "failed"}
            if len(last) == REPEAT_FAILURES and len(kinds) == 1 and None not in kinds \
                    and all(row["status"] == "failed" for row in last) and not last[0]["dismissed_at"]:
                kind = kinds.pop()
                items.append({
                    "id": f"r:{bot_id}:{kind}:{last[0]['id']}", "kind": "repeat", "state": "failing",
                    "bot_id": bot_id, "bot_name": bot["name"], "notify": bool(bot["notify"]),
                    "job_id": last[0]["id"], "title": f"{kind} three times",
                    "ask": f"{bot['name']} failed {REPEAT_FAILURES} times in a row ({kind})", "at": None,
                    "actions": ["dismiss"],
                })
        _approvals(db, bots, items, store)
        items.extend(machine_consent.needs_you_items(db, bots))  # 1.1.21: laptop requests (answered in chat)
        _refused_without_bot(db, items)
        for row in db.execute(
                f"SELECT n.*, j.not_before FROM usage_notices n JOIN jobs j ON j.id=n.job_id "
                f"WHERE {PARKED_SQL} AND n.attempt=j.attempts AND n.dismissed_at IS NULL ORDER BY n.created_at DESC"):
            bot = bots.get(row["bot_id"])
            if bot is None:
                continue
            items.append({
                "id": f"u:{row['job_id']}:{row['attempt']}", "kind": "usage_limit", "state": "parked",
                "bot_id": row["bot_id"], "bot_name": bot["name"], "notify": bool(bot["notify"]),
                "job_id": row["job_id"], "provider": row["provider"], "title": "Waiting on a usage limit",
                "ask": _usage_text(bot["name"], row["provider"], row["not_before"], stamp),
                # "switch" becomes one "Retry on <provider>" button per provider in "options" (the API
                # fills it with the enabled, signed-in, different providers)
                "at": row["created_at"], "actions": ["switch", "keep"], "options": [],
            })
        # 1.0.14: no daily budget, so no "Daily budget used" item and no "Allow +N today" any more
        # automatic turns that wait: 1.0.14 pacing (the bot made no progress) or the office-wide hourly ceiling.
        # Nothing is dropped; the item is gone once they run. (kind "auto_cap" kept for older clients)
        for row in db.execute("SELECT bot_id, COUNT(*) AS held, MIN(error) AS why, MIN(not_before) AS until, "
                              "MIN(created_at) AS at FROM jobs WHERE status='queued' AND failure_kind=? "
                              "GROUP BY bot_id", (continuation.HELD,)).fetchall():
            bot = bots.get(row["bot_id"])
            if bot is None:
                continue
            until = datetime.fromisoformat(row["until"]) if row["until"] else stamp
            # the episode anchor is pacing's own notion of progress (its newest progress turn, or the owner turning to
            # the bot), so a new no-progress episode gets a new id and releasing held turns does not move it
            anchor = pacing.state(db, row["bot_id"], stamp).anchor
            why = (row["why"] or "").removeprefix("held: ")
            paced = why.startswith("paced: ")
            items.append({
                "id": f"c:{row['bot_id']}:{anchor or 'start'}", "kind": "auto_cap", "state": "paced" if paced else "held",
                "bot_id": row["bot_id"], "bot_name": bot["name"], "notify": bool(bot["notify"]),
                "title": "Paced: no progress" if paced else "Office pacing",
                "ask": f"{bot['name']}'s automatic work is slowed, not stopped: {why.removeprefix('paced: ')}; "
                       f"{row['held']} turn(s) wait until {to_cron_time(until).strftime('%-I:%M %p')} ET. "
                       + ("A turn with progress or your reply brings it back to full speed."
                          if paced else "You can raise the hourly ceiling in Settings (Auto-continue), or reply to it."),
                "at": row["at"], "actions": ["settings"],
            })
        # 0.12.77: one item per bot exchange held or past the usage warning line, until the owner allows it
        items.extend(msg_guard.items(db, bots, stamp))
        for row in db.execute("SELECT * FROM watchers WHERE enabled=0 AND paused_reason IS NOT NULL"):
            bot = bots.get(row["bot_id"])
            if bot is None:
                continue
            items.append({
                "id": f"w:{row['id']}:{row['last_fired_at']}", "kind": "watcher", "state": "paused",
                "bot_id": row["bot_id"], "bot_name": bot["name"], "notify": bool(bot["notify"]),
                "watcher_id": row["id"], "title": f"Watcher {row['name']} paused",
                "ask": f"{bot['name']}'s watcher \"{row['name']}\" was paused: {row['paused_reason']}",
                "at": row["last_fired_at"], "actions": ["resume"],
            })
    return _without_cleared(store, items, with_cleared)


# 0.12.34: "Clear" hides an item until it changes (its id carries its state and time, so a new
# failure, a new stall or a new card shows again). 1.1.20: every kind can be cleared, "Clear all" clears all of
# them. Clearing a pending approval card, an approval batch or an open question only hides it here: it is not
# approved, denied or answered, it stays answerable in the bot's chat and in the red badge's list, and it shows
# here again if it is asked again (new id) or changes.
# A cleared id is kept while its item is still on the list (however long), and dropped once the
# item has changed or gone, since that id can never show again.


def clearable(item: dict) -> bool:
    return True


def _cleared_table(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS needs_cleared (item_id TEXT PRIMARY KEY, cleared_at TEXT NOT NULL)")


def _card_key(item_id: str) -> str | None:
    """'p:7' for the ids of approval card 7 (p:7:pending, p:7:expired:r1 ...), else None."""
    hit = re.match(r"p:(\d+):", item_id)
    return hit.group(0)[:-1] if hit else None


def _card_tail(item_id: str) -> str:
    """The re-ask / re-open suffix of a card id: '' for p:7:pending, ':r1' for p:7:pending:r1, ':o1' ..."""
    parts = item_id.split(":", 3)
    return ":" + parts[3] if len(parts) == 4 else ""


def _covered(item_id: str, hidden: set[str], cards: set[str]) -> bool:
    # a card the owner cleared while pending stays cleared when it then times out: the same card with the same
    # suffix (nothing new). A re-ask (higher :rK) or a re-open of the timed-out card (:oM) has a new suffix and shows
    if item_id in hidden:
        return True
    key = _card_key(item_id)
    return key is not None and ":expired" in item_id and f"{key}:pending{_card_tail(item_id)}" in hidden


def _without_cleared(store: JobStore, items: list[dict], with_cleared: bool = False) -> list[dict]:
    with closing(store._connect()) as db:
        _cleared_table(db)
        hidden = {row[0] for row in db.execute("SELECT item_id FROM needs_cleared")}
    cards = {key for key in map(_card_key, hidden) if key}
    kept = items if with_cleared else [item for item in items if not (clearable(item) and _covered(item["id"], hidden, cards))]
    for item in kept:
        item["clearable"] = clearable(item)
    return kept


def clear(store: JobStore, item_ids: list[str]) -> int:
    """Hide these Needs-you items (only ones on the list now and clearable); returns how many."""
    listed = needs_you(store, with_cleared=True)
    current = {item["id"] for item in listed if item["clearable"]}
    chosen = [item_id for item_id in dict.fromkeys(item_ids) if item_id in current]
    stamp = now()
    with closing(store._connect()) as db:
        _cleared_table(db)
        alive = {item["id"] for item in listed}
        alive_cards = {key for key in map(_card_key, alive) if key}  # p:7:pending cleared, p:7:expired now listed
        gone = [(row[0],) for row in db.execute("SELECT item_id FROM needs_cleared")
                if row[0] not in alive and _card_key(row[0]) not in alive_cards]
        db.executemany("DELETE FROM needs_cleared WHERE item_id=?", gone)
        db.executemany("INSERT OR REPLACE INTO needs_cleared (item_id, cleared_at) VALUES (?, ?)",
                       [(item_id, stamp.isoformat()) for item_id in chosen])
    return len(chosen)


def _usage_text(bot: str, provider: str, not_before: str, stamp: datetime) -> str:
    from zoneinfo import ZoneInfo

    back = utc_time(not_before)
    minutes = max(0, round((back - stamp).total_seconds() / 60))
    clock = back.astimezone(ZoneInfo(NOTICE_TZ)).strftime("%H:%M")
    return (f"{bot} is waiting for {ENGINE_LABELS.get(provider, provider)}'s usage limit to reset "
            f"(back about {clock}, {minutes} min).")


def parked_on_usage(store: JobStore) -> list[sqlite3.Row]:
    """Read helper: bot jobs parked on a usage limit, with *parked_at* (their last attempt's end)."""
    with closing(store._connect()) as db:
        return db.execute(
            "SELECT j.id, j.bot_id, j.provider, j.attempts, j.not_before, "
            "(SELECT MAX(a.finished_at) FROM job_attempts a WHERE a.job_id=j.id) AS parked_at "
            f"FROM jobs j WHERE {PARKED_SQL} AND j.bot_id IS NOT NULL").fetchall()


def post_usage_notices(store: JobStore, stamp: datetime | None = None) -> int:
    """#10 watchdog check (scheduler, once a minute, model-free): ONE notice per job and attempt
    for a job parked on a usage limit for more than PARK_NOTICE_AFTER: a system line in the bot's
    chat plus the Needs-you item. Both disappear when the job starts, switches or is cancelled
    (they are shown only while the job is still parked at that attempt). Never switches anything."""
    stamp = stamp or now()
    posted = 0
    for row in parked_on_usage(store):
        if not row["parked_at"]:
            continue
        back, parked = utc_time(row["not_before"]), utc_time(row["parked_at"])
        if back - parked <= PARK_NOTICE_AFTER or back <= stamp:
            continue
        bot = store.get_bot(row["bot_id"])
        if bot is None:
            continue
        with closing(store._connect()) as db:
            fresh = db.execute(
                "INSERT OR IGNORE INTO usage_notices (job_id,attempt,bot_id,provider,back_at,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (row["id"], row["attempts"], row["bot_id"], row["provider"], row["not_before"],
                 stamp.isoformat())).rowcount
        if not fresh:
            continue  # this attempt already has its notice
        message = store.add_message(bot.id, "system", _usage_text(bot.name, row["provider"], row["not_before"], stamp),
                                    source="api")
        with closing(store._connect()) as db:
            db.execute("UPDATE usage_notices SET message_id=? WHERE job_id=? AND attempt=?",
                       (message.id, row["id"], row["attempts"]))
        posted += 1
    return posted


def _preview(text: str, limit: int = 160) -> str:
    """A one-line preview for the card title and notifications; the card shows the whole text."""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[:limit] + "…"


def _push_update(row) -> str:
    """fix3 #3: the exact update a push card covers (approving passes only that one)."""
    pushes = row["tool"] == git_guard.PUSH_TOOL or git_guard.push_commands(script_files.command_part(row["summary"]).partition(": ")[2])
    if row["preset"] != git_guard.PRESET or not pushes:
        return ""
    try:
        plan = json.loads(row["push_plan"] or "null")
    except ValueError:
        plan = None
    if not plan:
        return " — the exact update is not known yet; git's push check asks again with it"
    return f" — exact update: {git_guard.describe_plan(plan)}"


def _approvals(db, bots: dict, items: list[dict], store: JobStore | None = None) -> None:
    """0.11.0: approval cards (Approve once / Deny; Re-run once expired) and tripwire alerts."""
    since = (now() - FAILED_WINDOW).isoformat()
    first = len(items)
    # 0.12.72: a batch is one item listing its cards (approval_batch); a card the bot re-asked comes first, with
    # its note, and its id changes so it notifies again
    batches = approval_batch.needs_you_items(db, bots, store)
    for row in db.execute("SELECT a.* FROM approvals a LEFT JOIN approval_batches b ON b.id=a.batch_id WHERE "
                          # an expired machine approval (E6-1) was a deny: no Re-run
                          "(a.status='pending' OR (a.status='expired' AND a.resume_job_id IS NULL AND a.source<>'machine' AND "
                          "COALESCE(a.reasked_at, a.created_at)>=?)) AND (b.id IS NULL OR b.status<>'pending' OR "
                          # a card its open batch cannot grant (timed out, decided once) shows on its own: Re-run
                          "a.status<>'pending' OR a.decisions>0 OR a.job_id<>b.job_id OR "
                          "(a.expires_at IS NOT NULL AND a.expires_at<=?)) "
                          "ORDER BY COALESCE(a.reasked_at, a.created_at) DESC, a.id DESC LIMIT 50",
                          (since, now().isoformat())):
        bot = bots.get(row["bot_id"])
        if bot is None:
            continue
        # 0.12.73: a card decided once and asked again (pending, decisions > 0) is granted only by an explicit
        # Re-run (approve with rerun + seen); a plain Approve would be a no-op and leave the bot parked
        expired = row["status"] == "expired"
        # a timed-out card whose bot has finished a turn since is stale (it moved on); Re-run stays in its chat card
        # (only a card that was never approved: an approved grant that went unused or lapsed keeps its Re-run, and
        # only turns that finished after it expired count)
        # (a "moved on" turn is another finished turn that did not end blocked / waiting on the owner; the card's own
        # turn parking on the owner is not moving on)
        if expired and not row["decisions"] and not row["grant_expires_at"] and db.execute(
                "SELECT 1 FROM jobs WHERE bot_id=? AND id<>? AND status IN ('succeeded','incomplete') "
                "AND COALESCE(outcome,'') NOT LIKE 'blocked%' AND COALESCE(outcome,'') NOT LIKE 'waiting_on_user%' "
                "AND finished_at>COALESCE(?, ?) LIMIT 1",
                (row["bot_id"], row["job_id"], row["expires_at"], row["created_at"])).fetchone():
            continue
        if row["source"] == "machine":  # 1.1.21: one delete/overwrite action on the owner's computer
            items.append({
                "id": f"p:{row['id']}:{row['status']}", "kind": "approval", "state": row["status"],
                "bot_id": row["bot_id"], "bot_name": bot["name"], "notify": bool(bot["notify"]),
                "approval_id": row["id"], "job_id": row["job_id"], "title": f"Approval #{row['id']}",
                "class": "Controlling a computer", "ask": row["summary"], "command": row["summary"],
                "fingerprint": row["input_hash"], "length": len(row["summary"]), "at": row["created_at"], "reasked": False,
                "actions": ["approve", "deny"],
            })
            continue
        rerun = expired or int(row["decisions"] or 0) > 0
        reasks = int(row["reasks"] or 0)
        items.append({
            "id": f"p:{row['id']}:{row['status']}" + (f":r{reasks}" if reasks else "")
                  + (f":o{row['reopens']}" if row["reopens"] else ""), "kind": "approval",
            "state": row["status"], "reasked": bool(reasks), "note": row["reask_note"],
            "bot_id": row["bot_id"], "bot_name": bot["name"], "notify": bool(bot["notify"]),
            "approval_id": row["id"], "decisions": int(row["decisions"] or 0), "job_id": row["job_id"],
            "title": f"Approval #{row['id']}",
            "class": (approval_card(store, dict(row))["label"] if store is not None else row["preset"]),
            "ask": (f"{bot['name']} asks{' again' if reasks else ''} to run ({row['source']}, {row['preset'] or 'rule'})"
                    + (f" — {row['reask_note']}" if reasks and row["reask_note"] else "")
                    + f": {_preview(row['summary'])} "
                    f"({len(row['summary'])} characters, fingerprint {row['input_hash'][:12]}; the whole command is below)"
                    + _push_update(row) + (" — expired; Re-run approves it now" if expired else
                                           " — approved once before; Re-run approves it now" if rerun else "")),
            # the whole action as approved (Sec 5): the grant covers exactly this text
            "command": row["summary"], "fingerprint": row["input_hash"], "length": len(row["summary"]),
            "at": row["reasked_at"] or row["created_at"], "actions": ["rerun", "deny"] if rerun else ["approve", "deny"],
        })
    cards = items[first:] + batches
    cards.sort(key=lambda item: item["at"] or "", reverse=True)
    # re-asked cards and batches lead the whole list (the bot asked again, with a reason)
    items[first:] = [item for item in cards if not item.get("reasked")]
    items[0:0] = [item for item in cards if item.get("reasked")]
    _approval_digest(db, bots, items)
    for row in db.execute("SELECT * FROM gate_log WHERE preset='secrets' AND effect='never' AND dismissed_at IS NULL "
                          "AND created_at>=? ORDER BY id DESC LIMIT 20", (since,)):
        bot = bots.get(row["bot_id"])
        if bot is None:
            continue
        items.append({
            "id": f"g:{row['id']}", "kind": "alert", "state": "tripwire", "bot_id": row["bot_id"],
            "bot_name": bot["name"], "notify": bool(bot["notify"]), "alert_id": row["id"], "job_id": row["job_id"],
            "title": "Protected file", "ask": f"{bot['name']} tried to touch a protected file (blocked): {row['summary']}",
            "at": row["created_at"], "actions": ["dismiss"],
        })


DIGEST_AFTER = timedelta(hours=6)


def _approval_digest(db, bots: dict, items: list[dict]) -> None:
    """0.12.45: once a day, one line for the cards still waiting after DIGEST_AFTER (cards now wait a
    day, so they do not die unseen overnight); clearing it hides it until the next day."""
    stamp = now()
    rows = db.execute("SELECT id, bot_id, preset, created_at FROM approvals WHERE status='pending' AND created_at<=? "
                      "ORDER BY id", ((stamp - DIGEST_AFTER).isoformat(),)).fetchall()
    rows = [row for row in rows if row["bot_id"] in bots]
    if not rows:
        return
    oldest = rows[0]
    try:
        hours = int((stamp - datetime.fromisoformat(oldest["created_at"])).total_seconds() // 3600)
    except (TypeError, ValueError):
        hours = 0
    names = sorted({bots[row["bot_id"]]["name"] for row in rows})
    items.append({
        "id": f"d:approvals:{stamp.date().isoformat()}", "kind": "digest", "state": "waiting", "bot_id": oldest["bot_id"],
        "bot_name": bots[oldest["bot_id"]]["name"], "notify": False, "title": "Cards still waiting",
        "ask": (f"{len(rows)} approval card{'s' if len(rows) != 1 else ''} waiting over {int(DIGEST_AFTER.total_seconds() // 3600)} h "
                f"(oldest #{oldest['id']}, {hours} h): " + ", ".join(f"#{row['id']} {row['preset'] or 'rule'}" for row in rows[:12])
                + (" …" if len(rows) > 12 else "") + f" — from {', '.join(names[:6])}"),
        "approval_ids": [row["id"] for row in rows], "at": oldest["created_at"], "actions": ["clear"],
    })


def _refused_without_bot(db, items: list[dict]) -> None:
    """fix3 #4: a job with no bot cannot wait for an approval card and continue (it has no bot
    session to resume, and running it again would repeat its earlier steps), so a protected or
    sending action is refused there; this notice tells the owner what and why (Dismiss)."""
    since = (now() - FAILED_WINDOW).isoformat()
    for row in db.execute("SELECT * FROM gate_log WHERE bot_id IS NULL AND effect='never' AND preset IN (?, ?) "
                          "AND dismissed_at IS NULL AND created_at>=? ORDER BY id DESC LIMIT 20",
                          ("git-guard", "send", since)):
        what = row["summary"].removeprefix("refused: ")
        items.append({
            "id": f"g:{row['id']}", "kind": "alert", "state": "refused", "bot_id": None,
            "bot_name": "Job without a bot", "notify": True, "alert_id": row["id"], "job_id": row["job_id"],
            "title": "Refused: needs your approval",
            "ask": (f"A job with no bot (job {str(row['job_id'])[:8]}) tried: {what}. It was refused. A job "
                    "without a bot cannot wait for an Approve card and then continue: it has no bot session "
                    "to resume, and running it again would repeat its earlier steps. To do this with an "
                    "Approve card, give the task to a bot."),
            "at": row["created_at"], "actions": ["dismiss"],
        })


def dismiss_job(store: JobStore, job_id: str) -> bool:
    """Dismiss a finished job and every other open bad end in the same grouped Needs-you item."""
    stamp = now()
    with closing(store._connect()) as db:
        row = db.execute("SELECT * FROM jobs WHERE id=? AND status NOT IN ('queued','running')", (job_id,)).fetchone()
        if row is None:
            return False
        ids = [job_id]
        end = _bad_end(row)
        if end is not None and row["bot_id"] is not None and row["dismissed_at"] is None:  # a repeated click is a no-op
            key = (row["bot_id"], _stream(row), _reason_key(*end))
            ids += [other["id"] for other, category, reason in _bad_ends(db, stamp)
                    if (other["bot_id"], _stream(other), _reason_key(category, reason)) == key]
        db.execute(f"UPDATE jobs SET dismissed_at=? WHERE id IN ({','.join('?' * len(ids))})", (stamp.isoformat(), *ids))
    return True


def dismiss_own_waiting(store: JobStore, bot_id: str) -> list[str]:
    """1.1.20: the bot says it no longer needs the owner: dismiss ITS OWN open unattended "blocked" / "waiting on you"
    ends (never approval or question cards). Returns the ids of the turns dismissed."""
    stamp = now()
    with closing(store._connect()) as db:
        ids = [row["id"] for row, category, _ in _bad_ends(db, stamp)
               if str(row["bot_id"]) == str(bot_id) and category in ("blocked", "waiting_on_user")]
        if ids:
            db.execute(f"UPDATE jobs SET dismissed_at=? WHERE id IN ({','.join('?' * len(ids))})", (stamp.isoformat(), *ids))
    return ids


def last_desk_job(store: JobStore, desktop: str) -> str | None:
    """The latest bot turn that ran on *desktop* (for "Hand back")."""
    with closing(store._connect()) as db:
        row = db.execute("SELECT id FROM jobs WHERE slot=? AND bot_id IS NOT NULL "
                         "ORDER BY COALESCE(started_at, created_at) DESC LIMIT 1", (desktop,)).fetchone()
    return row["id"] if row else None


def _stream(job: sqlite3.Row) -> tuple[str, str]:
    """The run series a job belongs to: a later success of the same series clears an earlier bad end."""
    for column in ("routine_id", "assignment_id", "watcher_id"):
        if job[column]:
            return column, job[column]
    return "source", job["source"]


def _bad_end(job: sqlite3.Row) -> tuple[str, str] | None:
    """(category, reason) when *job* ended in a way the owner should hear about, else None."""
    status, assignment = job["status"], job["assignment_id"]
    if status in ("failed", "needs_login"):
        if status == "failed" and not (assignment or job["failure_kind"] in ACTION_KINDS or job["source"] in UNATTENDED):
            return None
        kind = "needs_login" if status == "needs_login" else job["failure_kind"]
        return "failed", (job["error"] or kind or "failed").splitlines()[0][:200]
    if assignment or job["source"] not in BAD_END_SOURCES:
        return None
    state, _, reason = (job["outcome"] or "").partition(":")
    if status == "incomplete" and state in ("blocked", "waiting_on_user"):
        return state, reason.strip()[:200] or "no reason given"
    if status == "succeeded" and job["outcome"] == "unverified" and job["source"] in NO_STATUS_SOURCES:
        return "no_status", NO_STATUS_REASON
    if status == "succeeded" and job["outcome"] == "done" and job["verified"] == 0:
        return "no_evidence", NO_EVIDENCE_REASON  # 0.12.16: a done is not a check
    return None


def _reason_key(category: str, reason: str) -> str:
    return category + ":" + re.sub(r"\d{4,}", "#", " ".join(reason.lower().split()))


def _name(job: sqlite3.Row) -> str:
    if job["routine_id"]:
        label = job["routine_name"] or (job["routine_prompt"] or "").strip()[:40]
        return f'routine "{label}"' if label else "a deleted routine"
    if job["assignment_id"]:
        return f'assignment "{job["assignment_title"]}"' if job["assignment_title"] else "an assignment"
    if job["watcher_id"]:
        return f'watcher "{job["watcher_name"]}"' if job["watcher_name"] else "a watcher"
    return {"inbox": "a bot message", "wakeup": "a wake-up", "api": "an API message",
            "trigger": "a watcher event"}.get(job["source"], f"a {job['source']} turn")


def _bad_ends(db: sqlite3.Connection, stamp: datetime) -> list[tuple[sqlite3.Row, str, str]]:
    """Unattended bad ends still open (no later success of their series, not dismissed), oldest first."""
    since = (stamp - UNATTENDED_WINDOW).isoformat()
    kinds, sources = ",".join("?" * len(ACTION_KINDS)), ",".join("?" * len(UNATTENDED))
    rows = db.execute(
        "SELECT j.*, r.name AS routine_name, r.prompt AS routine_prompt, a.title AS assignment_title, "
        "a.status AS assignment_status, w.name AS watcher_name FROM jobs j "
        "LEFT JOIN routines r ON r.id=j.routine_id LEFT JOIN assignments a ON a.id=j.assignment_id "
        "LEFT JOIN watchers w ON w.id=j.watcher_id "
        "WHERE j.bot_id IS NOT NULL AND j.finished_at>=? AND j.dismissed_at IS NULL "
        "AND j.status IN ('failed','needs_login','incomplete','succeeded') "
        "AND (j.status='needs_login' OR j.assignment_id IS NOT NULL "
        f"OR (j.status='failed' AND (j.failure_kind IN ({kinds}) OR j.source IN ({sources}))) "
        "OR (j.status IN ('incomplete','succeeded') AND j.source IN ('routine','wakeup','inbox','trigger'))) "
        "ORDER BY j.finished_at, j.rowid", (since, *ACTION_KINDS, *UNATTENDED)).fetchall()
    bad = [(row, *end) for row in rows if (end := _bad_end(row)) is not None
           and row["assignment_status"] not in ("done", "dropped")]
    if not bad:
        return []
    wins = db.execute(
        "SELECT bot_id, source, routine_id, assignment_id, watcher_id, outcome, verified, finished_at FROM jobs "
        "WHERE status='succeeded' AND finished_at>=? AND bot_id IS NOT NULL ORDER BY finished_at",
        (min(row["finished_at"] for row, _, _ in bad),)).fetchall()
    # 1.1.20: the newest turn per bot that ended in any state but blocked / waiting_on_user (done, not_done, continue ...):
    # the bot moved on, so a "waiting on you" end before it is stale
    moved = db.execute(
        "SELECT bot_id, MAX(finished_at) AS at FROM jobs WHERE status IN ('succeeded','incomplete') AND finished_at>=? "
        "AND bot_id IS NOT NULL AND COALESCE(outcome,'') NOT LIKE 'blocked%' AND COALESCE(outcome,'') NOT LIKE 'waiting_on_user%' "
        "GROUP BY bot_id", (min(row["finished_at"] for row, _, _ in bad),)).fetchall()
    moved_on = {row["bot_id"]: row["at"] for row in moved}
    # newest success per bot, per series and per series with a status line (one pass, no pairwise compare)
    by_bot: dict[str, str] = {}
    by_series: dict[tuple, str] = {}
    by_series_stated: dict[tuple, str] = {}
    by_series_checked: dict[tuple, str] = {}
    for win in wins:
        by_bot[win["bot_id"]] = win["finished_at"]
        by_series[(win["bot_id"], _stream(win))] = win["finished_at"]
        if win["outcome"] != "unverified":
            by_series_stated[(win["bot_id"], _stream(win))] = win["finished_at"]
            if win["verified"] != 0:
                by_series_checked[(win["bot_id"], _stream(win))] = win["finished_at"]
    open_ends = []
    for row, category, reason in bad:
        key = (row["bot_id"], _stream(row))
        # a failure of no particular routine, assignment or watcher (key[1][0] == "source") is cleared by any
        # later success of the bot, as before 0.12.15
        login = row["status"] == "needs_login" or (category == "failed" and (
            row["failure_kind"] in ACTION_KINDS or key[1][0] == "source"))
        # a login or usage problem is fixed for the whole bot; the rest only by the same series running
        # well again (a missing status line only by a run that has one). 1.1.20: "waiting on you" also ends when
        # the bot's next turn (done, not_done ...) is not waiting any more; "blocked" stays per series
        newest = by_bot if login else {"no_status": by_series_stated, "no_evidence": by_series_checked}.get(category, by_series)
        if category == "waiting_on_user":
            if moved_on.get(row["bot_id"], "") <= row["finished_at"]:
                open_ends.append((row, category, reason))
            continue
        if newest.get(row["bot_id"] if login else key, "") <= row["finished_at"]:
            open_ends.append((row, category, reason))
    return open_ends


def _unattended(db: sqlite3.Connection, bots: dict, items: list[dict], stamp: datetime) -> None:
    """Needs-you items for unattended turns that ended badly, grouped by bot, series and reason."""
    groups: dict[tuple, list[tuple[sqlite3.Row, str, str]]] = {}
    for row, category, reason in _bad_ends(db, stamp):
        groups.setdefault((row["bot_id"], _stream(row), _reason_key(category, reason)), []).append((row, category, reason))
    for group in sorted(groups.values(), key=lambda g: g[-1][0]["finished_at"], reverse=True)[:50]:
        bot = bots.get(group[0][0]["bot_id"])
        if bot is None:
            continue
        (first, category, _), (job, _, reason) = group[0], group[-1]
        count = len(group)
        what = _name(job)
        repeat = f" ({count} times since {to_cron_time(datetime.fromisoformat(first['finished_at'])).strftime('%b %-d, %-I:%M %p')} ET)" if count > 1 else ""
        item = {"bot_id": job["bot_id"], "bot_name": bot["name"], "notify": bool(bot["notify"]), "job_id": job["id"],
                "job_ids": [row["id"] for row, _, _ in group], "count": count, "reason": reason,
                "name": what, "first_at": first["finished_at"], "at": job["finished_at"]}
        if category == "failed":
            kind = "needs_login" if job["status"] == "needs_login" else job["failure_kind"]
            items.append({**item, "id": f"j:{first['id']}:{first['attempts']}", "kind": "job", "state": "failed", "failure_kind": kind,
                          "title": f"{job['source'] or 'turn'} failed",
                          "ask": f"{bot['name']}'s {what} failed: {reason or kind}{repeat}",
                          "actions": ["retry", "dismiss"]})
        else:
            # the id names the group's first run, so a growing repeat count never notifies again (failed groups too)
            items.append({**item, "id": f"x:{first['id']}:{category}", "kind": "unattended", "state": category,
                          "title": f"{what} {END_WORDS[category]}",
                          "ask": f"{bot['name']}'s {what} {END_WORDS[category]}: {reason}{repeat}",
                          "actions": ["dismiss"]})

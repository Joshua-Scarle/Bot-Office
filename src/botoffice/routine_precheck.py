"""Usage fixes (owner, Dec 2 2026, item 2): a model-free pre-check before a check routine's turn.

A routine opted in with its ``precheck`` setting (``bot-task routine add|edit --precheck``, or ``precheck`` in
the routine API) is a progress or subordinate check: its turn starts only when something changed since the
routine's last run (when that run started). Otherwise the run is skipped with no model call
(``store.skip_routine_run``: counted in ``precheck_skips`` / ``last_skip_at``, and logged).

What counts as a change, for the bot and for its subordinates (the bots whose section lead it is, by the stall
sweep's ``lead_of``):

* a new message to the bot: the owner's chat, a bot message that started or steered a turn, a reply from a bot
  (not the routine's own prompt, not the bot's own outgoing messages, not an acknowledgement queued as context);
* a task (assignment) event: a status change, progress, a stall flag, a new task;
* a question or approval card opened, answered or decided;
* a wake-up or background watch that fired (a watched process or unit finished);
* a subordinate's turn that ended failed or incomplete.

New commits are not checked (out of scope). A run that has been skipped for ``MAX_SKIP_HOURS`` runs anyway, so a
check never goes silent for good. Only an explicit opt-in applies: the routine's text is never guessed from.
"""
from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timedelta

log = logging.getLogger(__name__)

MAX_SKIP_HOURS = 6  # a pre-checked routine runs at least this often, changes or not
MIGRATION_KEY = "usage_fixes:routine_precheck_migrated"
# the one-time migration opts in existing routines only by their *name*, and only these exact check names
MIGRATION_NAMES = re.compile(r"^\s*(?:hourly\s+)?(?:progress|subordinate)s?\s+check\s*$|^\s*hourly\s+check\s*$",
                             re.IGNORECASE)


def subordinates(db: sqlite3.Connection, bot_id: str) -> list[str]:
    """The bots whose section lead (stall_sweep.lead_of: the leads map, "<prefix> Lead (BO)", the default
    lead) is *bot_id*. The app-admin fallback is left out: it would make every bot a subordinate."""
    from . import stall_sweep

    cfg = stall_sweep._config_db(db)
    out = []
    for row in db.execute("SELECT * FROM bots WHERE id!=?", (bot_id,)).fetchall():
        lead = cfg["leads"].get(row["id"])
        if lead is None:
            prefix = (row["name"].split() or [""])[0]
            named = db.execute("SELECT id FROM bots WHERE name=?", (f"{prefix} Lead (BO)",)).fetchone() \
                if prefix and not row["name"].startswith(f"{prefix} Lead") else None
            lead = named["id"] if named else cfg["leads"].get("*")
        if lead == bot_id:
            out.append(row["id"])
    return out


def changes(db: sqlite3.Connection, bot_id: str, since: str) -> list[str]:
    """What changed for *bot_id* (and its subordinates) after *since* (ISO time); empty: nothing."""
    found: list[str] = []
    team = [bot_id, *subordinates(db, bot_id)]
    marks = ",".join("?" for _ in team)

    def any_row(why: str, sql: str, args: tuple) -> None:
        if db.execute(sql + " LIMIT 1", args).fetchone() is not None:
            found.append(why)

    # messages to the bot itself: the owner's, a bot's (one that started or steered a turn; an acknowledgement
    # queued as context has neither), and replies from other bots
    any_row("a new message", "SELECT 1 FROM messages WHERE bot_id=? AND created_at>? AND archived_at IS NULL AND ("
            "(role='user' AND source!='routine' AND COALESCE(sender,'') NOT LIKE 'to %' AND "
            "(job_id IS NOT NULL OR steer_job_id IS NOT NULL)) OR (role='assistant' AND source='inbox' AND "
            "COALESCE(sender,'') LIKE 'from %'))", (bot_id, since))
    any_row("a task changed", f"SELECT 1 FROM assignment_events e JOIN assignments a ON a.id=e.assignment_id "
            f"WHERE a.bot_id IN ({marks}) AND e.created_at>?", (*team, since))
    any_row("a question card changed", f"SELECT 1 FROM questions WHERE bot_id IN ({marks}) AND "
            "(created_at>? OR answered_at>?)", (*team, since, since))
    any_row("an approval card changed", f"SELECT 1 FROM approvals WHERE bot_id IN ({marks}) AND "
            "(created_at>? OR decided_at>?)", (*team, since, since))
    any_row("a wake-up or watch fired", f"SELECT 1 FROM wakeups WHERE bot_id IN ({marks}) AND fired_at>?",
            (*team, since))
    if len(team) > 1:
        others = team[1:]
        any_row("a subordinate's turn failed or ended unfinished",
                f"SELECT 1 FROM jobs WHERE bot_id IN ({','.join('?' for _ in others)}) AND finished_at>? AND "
                "status IN ('failed','incomplete')", (*others, since))
    return found


def decide(db: sqlite3.Connection, bot_id: str, last_start: datetime | None, current: datetime) -> tuple[bool, str]:
    """(run, why) for a pre-checked routine whose previous run started at *last_start*."""
    if last_start is None:
        return True, "first run"
    if current - last_start >= timedelta(hours=MAX_SKIP_HOURS):
        return True, f"no run for {MAX_SKIP_HOURS} h"
    found = changes(db, bot_id, last_start.isoformat())
    return (True, ", ".join(found)) if found else (False, "nothing changed since the last run")


def migrate(db: sqlite3.Connection) -> list[str]:
    """One time: opt in the existing check routines, identified by their name only (MIGRATION_NAMES: "Progress
    check", "Hourly check", "Subordinate check" ...). Returns the ids opted in; never runs twice."""
    if db.execute("SELECT 1 FROM meta WHERE key=?", (MIGRATION_KEY,)).fetchone():
        return []
    ids = [row["id"] for row in db.execute("SELECT id, name FROM routines WHERE precheck=0").fetchall()
           if row["name"] and MIGRATION_NAMES.match(row["name"])]
    for routine_id in ids:
        db.execute("UPDATE routines SET precheck=1, version=version+1 WHERE id=?", (routine_id,))
    db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (MIGRATION_KEY, ",".join(ids) or "-"))
    if ids:
        log.info("routine pre-check turned on for existing check routines: %s", ", ".join(ids))
    return ids

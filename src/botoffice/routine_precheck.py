"""Usage fixes (owner, Dec 2 2026, item 2): a model-free pre-check before a check routine's turn.

A routine opted in with its ``precheck`` setting (``bot-task routine add|edit --precheck``, or ``precheck`` in
the routine API) is a progress or subordinate check: its turn starts only when something changed since the
routine's last run (when that run started). Otherwise the run is skipped with no model call
(``store.skip_routine_run``: counted in ``precheck_skips`` / ``last_skip_at``, and logged).

What counts as a change, for the bot and its team: the bots whose section lead it is (by the stall sweep's
``lead_of``) and the bots the routine's prompt names (a bot's full name, its name without "(BO)", or its id;
whole words, any case). A check owned by a bot that is not the workers' lead must name them in its prompt to
see them; a bot it neither leads nor names is not looked at.

* a new message to the bot: the owner's chat, a bot message that started or steered a turn, a reply from a bot
  (not the routine's own prompt, not the bot's own outgoing messages, not an acknowledgement queued as context);
* a task (assignment) event: a status change, progress, a stall flag, a new task;
* a question or approval card opened, answered or decided;
* a wake-up or background watch that fired (a watched process or unit finished);
* a subordinate's turn that ended (succeeded, failed or incomplete) since the last run;
* an idle worker: an active task of the team whose newest event, and its bot's newest turn, are older than
  ``IDLE_MINUTES`` (and the bot has no turn queued or running). This is the case a check exists to catch, so it
  runs the check every time until the worker moves again.

New commits are not checked (out of scope). A run that has been skipped for ``MAX_SKIP_HOURS`` runs anyway, so a
check never goes silent for long. Only an explicit opt-in applies: whether a routine is a check is never guessed
from its name or text (the one-time migration only logs candidates, see ``migrate``).
"""
from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timedelta

log = logging.getLogger(__name__)

MAX_SKIP_HOURS = 2  # a pre-checked routine runs at least this often, changes or not
IDLE_MINUTES = 45  # an active task with no event and no turn of its bot for this long: an idle worker
MIGRATION_KEY = "usage_fixes:routine_precheck_migrated"
# the one-time migration *logs* existing routines with these exact check names as candidates (never opts them in)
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


def named_bots(db: sqlite3.Connection, bot_id: str, text: str) -> list[str]:
    """The bots (other than *bot_id*) that *text* names: full name, name without "(BO)", or id (whole words)."""
    if not text:
        return []
    lowered = text.lower()
    out = []
    for row in db.execute("SELECT id, name FROM bots WHERE id!=?", (bot_id,)).fetchall():
        name = (row["name"] or "").strip()
        short = re.sub(r"\s*\(\s*bo\s*\)\s*$", "", name, flags=re.IGNORECASE).strip()
        keys = {key.lower() for key in (name, short, row["id"]) if len(key) >= 3}
        if any(re.search(rf"(?<![\w-]){re.escape(key)}(?![\w-])", lowered) for key in keys):
            out.append(row["id"])
    return out


def changes(db: sqlite3.Connection, bot_id: str, since: str, current: datetime | None = None,
            prompt: str = "") -> list[str]:
    """What changed for *bot_id* and its team (subordinates, bots *prompt* names) after *since* (ISO time), and
    whether a team member sits idle on an active task at *current*; empty: nothing."""
    found: list[str] = []
    team = [bot_id]
    for other in (*subordinates(db, bot_id), *named_bots(db, bot_id, prompt)):
        if other not in team:
            team.append(other)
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
        any_row("a subordinate's turn ended",
                f"SELECT 1 FROM jobs WHERE bot_id IN ({','.join('?' for _ in others)}) AND finished_at>? AND "
                "status IN ('succeeded','failed','incomplete')", (*others, since))
    if current is not None:
        idle_since = (current - timedelta(minutes=IDLE_MINUTES)).isoformat()
        # an active task whose newest event is older than IDLE_MINUTES, of a bot whose newest turn is older
        # too and that has nothing queued or running
        any_row(f"a task has had no event or turn for {IDLE_MINUTES} min",
                f"SELECT 1 FROM assignments a WHERE a.bot_id IN ({marks}) AND a.status='active' "
                "AND COALESCE((SELECT MAX(e.created_at) FROM assignment_events e WHERE e.assignment_id=a.id), "
                "a.updated_at, a.created_at)<? "
                "AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.bot_id=a.bot_id AND (j.status IN ('queued','running') "
                "OR COALESCE(j.finished_at, j.started_at, j.created_at)>=?))",
                (*team, idle_since, idle_since))
    return found


def decide(db: sqlite3.Connection, bot_id: str, last_start: datetime | None, current: datetime,
           prompt: str = "") -> tuple[bool, str]:
    """(run, why) for a pre-checked routine (its *prompt* may name more bots) whose previous run started at
    *last_start*."""
    if last_start is None:
        return True, "first run"
    if current - last_start >= timedelta(hours=MAX_SKIP_HOURS):
        return True, f"no run for {MAX_SKIP_HOURS} h"
    found = changes(db, bot_id, last_start.isoformat(), current, prompt)
    return (True, ", ".join(found)) if found else (False, "nothing changed since the last run")


def migrate(db: sqlite3.Connection) -> list[str]:
    """One time: *log* (INFO) the existing routines whose name is exactly a check name (MIGRATION_NAMES: "Progress
    check", "Hourly check", "Subordinate check" ...) as pre-check candidates. They stay opted out: a name says
    nothing certain about what a routine does, so the owner or the bot's lead opts each one in with
    ``bot-task routine edit <id> --precheck``. Returns the candidate ids; never runs twice."""
    if db.execute("SELECT 1 FROM meta WHERE key=?", (MIGRATION_KEY,)).fetchone():
        return []
    ids = [row["id"] for row in db.execute("SELECT id, name FROM routines WHERE precheck=0").fetchall()
           if row["name"] and MIGRATION_NAMES.match(row["name"])]
    db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (MIGRATION_KEY, ",".join(ids) or "-"))
    if ids:
        log.info("routine pre-check candidates (left off; opt in with `bot-task routine edit <id> --precheck`): %s",
                 ", ".join(ids))
    return ids

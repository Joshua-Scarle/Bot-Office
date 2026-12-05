"""0.11.10: the one continuation system (docs/CONTINUATION.md).

Two places continue a bot without the owner: the chat auto-continue (a turn ended ``not_done``;
``scheduler._auto_continue``) and the task loop (an assignment turn ended ``continue``, or a done
turn gets its check or evidence turn; ``assignments._settle``). Both describe the finished turn as a
``Turn`` and act on ``decide``; neither keeps stop rules or counters of its own. The settings live in
the 0.11.10 ``auto_continue`` meta row. 1.0.14 (smart limits): no per-bot count or time cap is left. When a
job is claimed (in the claim transaction) ``pacing.gate`` paces the automatic turns of a bot that makes no
progress, and ``cap_gate`` paces all bots together at the office-wide hourly ceiling ``per_hour``; either way a
held turn waits (``not_before``) and is never dropped for having waited.

Text heuristics (blocked / needs-you phrases, no progress) are ``autocontinue``'s.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from . import autocontinue, failures, usage
from .cron import to_cron_time

KEY = "auto_continue"
CAP_RAISE_MIGRATION = "auto_continue.cap-raise-1.0.4"  # meta key: the 1.0.4 cap raise ran
OLD_CAP, NEW_CAP = 20, 80  # 1.0.4: a cap saved at the old default is raised with it
# meta key: the 1.0.6 one-time resume of tasks paused only by the retired "consecutive" guard ran
NO_CONSECUTIVE_MIGRATION = "auto_continue.no-consecutive-1.0.6"
log = logging.getLogger("botoffice.continuation")
# jobs.auto_kind: the automatic turns the caps count (owner chat, Start/Reply, routines and bot
# messages are not automatic)
AUTO_KINDS = ("chat", "loop", "verify", "evidence", "wakeup")
HELD = "auto_cap"  # jobs.failure_kind of a turn a cap holds until its window slides
CONTINUE_STATES = ("continue", "not_done")
# task statuses the loop does not continue: the owner's reply or Start resumes them; 1.0.13: the
# assigned bot may also resume its own blocked task (bot-task start) while the owner has no card open
PAUSED_STATES = ("waiting_on_user", "blocked")
DEFAULTS: dict[str, object] = {
    "enabled": True,
    "no_progress": autocontinue.NO_PROGRESS_LIMIT,
    # all bots together, as pacing only: over it an automatic turn waits for the hour to slide, never dropped.
    # 1.0.14: raised from 80 (smart limits). None = no ceiling
    "per_hour": 240,
    "evidence": True,  # a task counts as done only with evidence of how it was verified
    "evidence_min": 12,  # the shortest evidence text (characters) that counts
}
# settings that are no longer used. A saved value (or an old client sending one) is accepted and ignored, and
# so are their env variables. 1.0.6: "consecutive" paused automatic turns after N in a row without a reply
# from the owner (removed at his request, Dec 2 2026). 1.0.14 (smart limits, owner Dec 3 2026: "any sort of
# hard cap is too restrictive"): "max" stopped a chat after 10 continuations in a row and a bot-to-bot reply
# chain after 10 reply wake-ups, "per_bot_day" held a bot after 80 automatic turns a day, and "hold_hours"
# dropped a turn held longer than 12 hours. pacing.py replaces them.
RETIRED = ("consecutive", "max", "per_bot_day", "hold_hours")
ENV = {"no_progress": "BOT_OFFICE_AUTO_NO_PROGRESS", "per_hour": "BOT_OFFICE_AUTO_TURNS_PER_HOUR",
       "evidence": "BOT_OFFICE_DONE_NEEDS_EVIDENCE", "evidence_min": "BOT_OFFICE_DONE_EVIDENCE_MIN_CHARS"}
BOUNDS = {"no_progress": (1, 100), "per_hour": (1, 100_000), "evidence_min": (1, 1000)}
CAPS = ("per_hour",)
WINDOWS = {"per_hour": timedelta(hours=1)}
UNLIMITED = "unlimited"


def _check(key: str, value: object) -> object:
    """The stored form of *value* for *key*; ValueError if it is not one."""
    if key in ("enabled", "evidence"):
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false")
        return value
    if key in CAPS and (value is None or value == UNLIMITED):
        return None
    low, high = BOUNDS[key]
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        extra = ' or "unlimited"' if key in CAPS else ""
        raise ValueError(f"{key} must be a whole number from {low} to {high}{extra}")
    return value


def defaults() -> dict[str, object]:
    """DEFAULTS with the env defaults applied (read per call; a bad value keeps the default)."""
    out = dict(DEFAULTS)
    for key, name in ENV.items():
        raw = os.environ.get(name, "").strip().lower()
        if not raw:
            continue
        value: object = raw
        if key == "evidence":
            value = {"on": True, "off": False}.get(raw, raw)
        elif raw != UNLIMITED:
            try:
                value = int(raw)
            except ValueError:
                continue
        try:
            out[key] = _check(key, value)
        except ValueError:
            continue
    return out


def load(raw: str | None) -> dict[str, object]:
    """Settings from the meta JSON: a saved key wins over the default; a bad one is ignored."""
    settings = defaults()
    try:
        saved = json.loads(raw) if raw else {}
    except ValueError:
        saved = {}
    if isinstance(saved, dict):
        for key, value in saved.items():
            if key in DEFAULTS:
                try:
                    settings[key] = _check(key, value)
                except ValueError:
                    pass
    return settings


def read(db: sqlite3.Connection) -> dict[str, object]:
    row = db.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    return load(row[0] if row else None)


def get(store) -> dict[str, object]:
    return load(store.get_meta(KEY))


def update(store, changes: dict[str, object]) -> dict[str, object]:
    """Save the given keys (others keep their saved value or default); ValueError names a bad one.
    A retired key (``RETIRED``) is accepted and ignored, and dropped from the saved row.
    Held turns are released for a re-check, so a raised cap applies at once."""
    checked = {key: _check(key, value) for key, value in changes.items() if key in DEFAULTS}
    try:
        saved = json.loads(store.get_meta(KEY) or "{}")
    except ValueError:
        saved = {}
    saved = {key: value for key, value in (saved if isinstance(saved, dict) else {}).items() if key in DEFAULTS}
    saved.update(checked)
    store.set_meta(KEY, json.dumps(saved))
    if any(key in CAPS for key in checked):
        release_held(store)
    return get(store)


# --- the decision ---

@dataclass
class Turn:
    """A finished turn, as far as continuing it matters."""
    path: str  # "chat" | "task"
    state: str = "continue"  # what the turn reported (continue, not_done, done, ...); a wake-up: its task's status
    kind: str = "continue"  # what would run next: continue | verify | evidence | wakeup
    # (reply, status reason) of the turns in a row since the owner last spoke that reported
    # continue / not_done, oldest first, the finished turn last (the owner's own turn included)
    run: list[tuple[str, str]] = field(default_factory=list)
    automatic: int = 0  # automatic turns since the owner last spoke; the next one is automatic + 1
    chat_only: bool = False
    question_open: bool = False
    approval_pending: bool = False
    owner_waiting: bool = False
    budget_used: str | None = None  # task: why its own turn/minute budget is used up
    # 0.12.74 review: something will resume the task without the owner (a pending run watch or wake-up of
    # the task, or another bot's reply to a message this turn sent); a claimed external wait needs it
    wait_evidence: bool = False


@dataclass(frozen=True)
class Decision:
    go: bool
    code: str  # continue | chat_only | off | status | budget | question | approval | owner | needs_user |
    #            no_progress | external (0.12.74: the task waits on a job or bot)
    #            (retired, older jobs may still carry them as auto_decision: "consecutive" 1.0.6, "chain_max" 1.0.14)
    why: str = ""


def decide(settings: dict[str, object], turn: Turn) -> Decision:
    """Whether Bot-Office queues the next automatic turn, and if not, why (shown to the owner)."""
    def stop(code: str, why: str) -> Decision:
        return Decision(False, code, why)

    if turn.chat_only:
        return stop("chat_only", "this bot is chat-only, so it does not continue by itself")
    if not settings["enabled"]:
        return stop("off", "auto-continue is off (Settings, Auto-continue)")
    if turn.kind == "continue" and turn.state not in CONTINUE_STATES:
        return stop("status", f"it reported {turn.state.replace('_', ' ')}")
    # a wake-up never revives a paused task: the owner's reply resumes it
    if turn.kind == "wakeup" and turn.state in PAUSED_STATES:
        return stop("status", f"its task is {turn.state.replace('_', ' ')}; your reply resumes it")
    if turn.budget_used:
        return stop("budget", turn.budget_used)
    if turn.question_open:
        return stop("question", "a question to you is still open")
    if turn.approval_pending:
        return stop("approval", "an approval is waiting for you")
    # the task loop yields instead: its next turn queues behind the owner's (claim order)
    if turn.owner_waiting and turn.path == "chat":
        return stop("owner", "your new message comes first")
    if turn.kind == "continue" and turn.run:
        reply, reason = turn.run[-1]
        task = turn.path == "task"
        # 0.12.74 (task loop): a wait on an external job or another bot is not the owner's to resume
        waits = autocontinue.external_wait(reason, reply) if task else None
        if phrase := autocontinue.needs_user_phrase(reply, reason, owner_only=task):
            return stop("needs_user", f'the reply says it is blocked or needs you ("{phrase}")')
        # 0.12.74 review: only a wait something will resume (a watch, a wake-up, a bot's reply) leaves the
        # owner out; a claimed wait with nothing behind it still pauses on the owner, saying so
        unbacked = (f'; it says it waits on an external job or another bot ("{waits}") but set no watch, '
                    "wake-up or bot message that would resume it") if waits and not turn.wait_evidence else ""
        if phrase := autocontinue.blocked_phrase(reply, reason):
            if waits and turn.wait_evidence and autocontinue.blocked_only_on_external(reply, reason):
                # blocked on a job or bot: its watch, a wake-up or the reply resumes it
                return stop("external", f'it waits on an external job or another bot ("{waits}")')
            return stop("needs_user", f'the reply says it is blocked or needs you ("{phrase}"){unbacked}')
        stalled = autocontinue.no_progress_run(turn.run)
        if stalled >= int(settings["no_progress"]):
            if waits and turn.wait_evidence:
                return stop("external", f'{stalled} turns in a row with no progress while it waits on an external '
                                        f'job or another bot ("{waits}")')
            return stop("no_progress", f"{stalled} turns in a row with no progress{unbacked}")
    # 1.0.6 / 1.0.14: no stop after N automatic turns in a row (retired "consecutive" and the chat limit
    # "max"); no_progress, needs_user and the task budget above still stop the loop, and pacing.gate slows a
    # bot whose turns make no progress
    return Decision(True, "continue")


def chat_stop_line(decision: Decision) -> str:
    if decision.code == "owner":
        return "Not continuing automatically: your new message comes first."
    return f"Stopped continuing automatically: {decision.why}. Reply to keep it going."


def task_pause_note(decision: Decision) -> str:
    return f"paused, not blocked: {decision.why}. Reply to resume."


# --- the office-wide hourly ceiling on automatic turns, checked at claim (pacing only) ---

def cap_gate(db: sqlite3.Connection, job_id: str, stamp: datetime) -> tuple[str, datetime] | None:
    """(why, until) when the automatic job *job_id* is over the all-bots hourly ceiling, else None. Counts
    the automatic turns that started in the last hour; *until* is when the window slides past the oldest.
    The job waits till then (``hold``); it is never dropped."""
    job = db.execute("SELECT bot_id, auto_kind FROM jobs WHERE id=?", (job_id,)).fetchone()
    if job is None or not job["auto_kind"]:
        return None
    settings = read(db)
    for key in CAPS:
        cap = settings[key]
        if cap is None:
            continue
        window = WINDOWS[key]
        rows = db.execute("SELECT started_at FROM jobs WHERE auto_kind IS NOT NULL AND started_at>=? AND id!=? "
                          "ORDER BY started_at DESC LIMIT ?",
                          ((stamp - window).isoformat(), job_id, int(cap))).fetchall()
        if len(rows) >= int(cap):
            until = datetime.fromisoformat(rows[-1]["started_at"]) + window + timedelta(seconds=1)
            return f"office pacing: all bots together started {cap} automatic turns in the last hour", until
    return None


CEILING_NOTICE_KEY = "ceiling.notice."  # + bot id -> the New York day its office-pacing line was posted


def cap_line(why: str, until: datetime) -> str:
    return (f"Automatic work slowed: {why}. Nothing is dropped: the next automatic turn waits until "
            f"{to_cron_time(until).strftime('%-d %b %-I:%M %p')} ET. You can raise the ceiling in Settings "
            "(Auto-continue), or reply to give it a turn now.")


# 1.0.1: how a held turn reads wherever a queued job or task is shown (task API, board, bot card,
# bot-task, team status): never just "queued", and not a usage-limit park
HELD_ACTIVITY = "held_cap"


# every queued job a hold keeps waiting (failures.BUDGET: only jobs held before 1.0.14, released at start)
HOLD_KINDS = (HELD, failures.BUDGET, failures.USAGE_LIMIT)


def _held_when(not_before: str | None, fallback: str) -> str:
    if not not_before:
        return fallback
    try:
        return to_cron_time(datetime.fromisoformat(not_before)).strftime("%-d %b %-I:%M %p") + " ET"
    except ValueError:
        return fallback


def held_view(not_before: str | None, error: str | None, kind: str | None = HELD) -> dict[str, str | None]:
    """held_until / held_reason / held_cap / held_kind / held_label of a queued job a hold keeps waiting: pacing
    (``pacing.hold``: its bot made no progress), the office-wide hourly ceiling (``hold``), a usage-limit park, or
    a daily-budget hold made before 1.0.14 (released at start). held_kind is paced | cap | usage_limit | budget;
    held_cap names the pacing (no progress | office hourly) for a HELD job only. Nothing here is a hard cap: the
    held turn runs when its time comes."""
    if kind == failures.BUDGET:
        why = (error or "").removeprefix("held: ").strip() or "an old daily-budget hold"
        label = "waiting on a daily-budget hold made before 1.0.14 (there is no daily budget now; it runs at the next start)"
        return {"held_until": not_before, "held_reason": why, "held_cap": None, "held_kind": "budget",
                "held_label": label}
    if kind == failures.USAGE_LIMIT:
        why = (error or "").strip() or "usage limit"
        label = f"parked: usage limit until {_held_when(not_before, 'the limit resets')}"
        return {"held_until": not_before, "held_reason": why, "held_cap": None, "held_kind": "usage_limit",
                "held_label": label}
    why = (error or "").removeprefix("held: ").strip()
    # no not_before: release_held cleared it; the next claim checks again
    when = _held_when(not_before, "the next claim checks again" if not not_before else "its wait ends")
    if why.startswith("paced: "):
        why = why.removeprefix("paced: ")
        label = (f"Paced until {when}: {why}. Not dropped: it runs then, and a turn with progress or your "
                 "message brings the bot back to full speed.")
        return {"held_until": not_before, "held_reason": why, "held_cap": "no progress", "held_kind": "paced",
                "held_label": label}
    why = why or "office pacing: the all-bots hourly ceiling is reached"
    label = (f"Office pacing until {when}: {why}. Not dropped: it runs when the hour slides. The ceiling is in "
             "Settings > Auto-continue; or reply on the task to give it a turn now.")
    return {"held_until": not_before, "held_reason": why, "held_cap": "office hourly", "held_kind": "cap",
            "held_label": label}


def is_held(failure_kind: str | None, not_before: str | None, stamp: datetime | None = None) -> bool:
    """Is a queued job with this failure_kind/not_before waiting on a hold? A cap hold always (1.0.1); a budget
    hold or a usage-limit park only while its not_before is still ahead (then the claim takes it)."""
    if failure_kind == HELD:
        return True
    if failure_kind in (failures.BUDGET, failures.USAGE_LIMIT) and not_before:
        stamp = stamp or datetime.now(UTC)
        try:  # 1.1.2: compare instants (an older row may hold a -05:00 not_before)
            moment = datetime.fromisoformat(not_before)
        except ValueError:
            return not_before > stamp.isoformat()
        moment = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment
        return moment > (stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp)
    return False


def held_bots(db: sqlite3.Connection, bot_id: str | None = None) -> dict[str, dict[str, str | None]]:
    """{bot_id: held_view} for the bots whose queued work is all held (pacing, the office ceiling, a usage-limit
    park; nothing running, no other queued turn): the earliest-freed held job speaks for the bot."""
    scope, args = ("AND bot_id=?", (str(bot_id),)) if bot_id else ("", ())
    stamp = datetime.now(UTC).isoformat()
    kinds = ",".join("?" * len(HOLD_KINDS))
    # held: a cap hold, or a budget/usage-limit hold whose not_before is still ahead (is_held, in SQL)
    held_sql = (f"(COALESCE({{t}}.failure_kind,'')=? OR (COALESCE({{t}}.failure_kind,'') IN ({kinds}) "
                f"AND julianday({{t}}.not_before) > julianday(?)))")
    held_args = (HELD, *HOLD_KINDS, stamp)
    out: dict[str, dict[str, str | None]] = {}
    for row in db.execute(f"SELECT bot_id, not_before, error, failure_kind FROM jobs j WHERE status='queued' "
                          f"AND {held_sql.format(t='j')} {scope} "
                          "AND bot_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM jobs o WHERE o.bot_id=j.bot_id AND "
                          f"(o.status='running' OR (o.status='queued' AND NOT {held_sql.format(t='o')}))) "
                          "ORDER BY COALESCE(not_before,''), created_at", (*held_args, *args, *held_args)):
        out.setdefault(row["bot_id"], held_view(row["not_before"], row["error"], row["failure_kind"]))
    return out


def hold(db: sqlite3.Connection, job_id: str, why: str, until: datetime, stamp: datetime) -> None:
    """Defer the job to *until* (claim skips it till then). The job's own failure_kind is kept in
    ``held_kind`` (``unhold`` puts it back) and no attempt or retry is counted: a hold is not a run.
    1.0.14: the chat line is posted once per bot per New York day (``meta`` key ``ceiling.notice.<bot id>``),
    like the pacing notice, not once per held job."""
    row = db.execute("SELECT bot_id, source, failure_kind FROM jobs WHERE id=?", (job_id,)).fetchone()
    db.execute("UPDATE jobs SET not_before=?, held_kind=CASE WHEN failure_kind=? THEN held_kind ELSE failure_kind END, "
               "failure_kind=?, error=?, held_at=COALESCE(held_at, ?) WHERE id=?",
               (until.isoformat(), HELD, HELD, f"held: {why}", stamp.isoformat(), job_id))
    if row["failure_kind"] == HELD or not db.execute("SELECT 1 FROM bots WHERE id=?", (row["bot_id"],)).fetchone():
        return
    day, key = usage.day_key(stamp), CEILING_NOTICE_KEY + str(row["bot_id"])
    seen = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if seen and seen[0] == day:
        return
    db.execute("INSERT INTO meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, day))
    db.execute("INSERT INTO messages (bot_id,role,source,text,job_id,created_at,attachments) VALUES (?,?,?,?,?,?,'[]')",
               (row["bot_id"], "system", row["source"], cap_line(why, until), job_id, stamp.isoformat()))


def unhold(db: sqlite3.Connection, job_id: str) -> None:
    """A held job is claimed: its own failure_kind (if any) is back."""
    db.execute("UPDATE jobs SET failure_kind=held_kind, held_kind=NULL WHERE id=? AND failure_kind=?", (job_id, HELD))


def owner_spoke_since(db: sqlite3.Connection, bot_id: str | None, since: str | None) -> bool:
    """The owner wrote to *bot_id* (a chat or API message of theirs) after *since*."""
    if not bot_id or not since:
        return False
    return db.execute("SELECT 1 FROM messages WHERE bot_id=? AND role='user' AND sender IS NULL AND "
                      "source IN ('chat','api') AND created_at>? LIMIT 1", (bot_id, since)).fetchone() is not None


def stale_hold(db: sqlite3.Connection, job_id: str, stamp: datetime) -> str | None:
    """Why a queued automatic turn should not run now, else None. No automatic turn runs while
    auto-continue is off or its bot is chat-only (switched since it was queued). A held turn (pacing or the
    office ceiling) was decided before it waited: what else changed meanwhile is checked again (the owner
    wrote to the bot since, its task is no longer active). 1.0.14: a held wake-up (a bot's reply, a watch's
    result, a scheduled wake-up) carries news the owner's message does not replace, so it is not dropped
    because the owner wrote; and no turn is dropped for how long it waited (the retired ``hold_hours``)."""
    job = db.execute("SELECT j.held_at, j.bot_id, j.assignment_id, j.auto_kind, j.failure_kind, b.chat_only FROM jobs j "
                     "LEFT JOIN bots b ON b.id=j.bot_id WHERE j.id=?", (job_id,)).fetchone()
    if job is None or not job["auto_kind"]:
        return None
    settings = read(db)
    if not settings["enabled"]:
        return "auto-continue is now off"
    if job["chat_only"]:
        return "the bot is now chat-only"
    if job["failure_kind"] != HELD:
        return None
    # decided before the owner's newer message: that message comes first (a chat continuation is
    # superseded when it is posted; this covers the task loop and anything that slipped past)
    if job["auto_kind"] != "wakeup" and owner_spoke_since(db, job["bot_id"], job["held_at"]):
        return "you wrote since it was held, and your message comes first"
    if job["assignment_id"]:
        task = db.execute("SELECT status FROM assignments WHERE id=?", (job["assignment_id"],)).fetchone()
        if task is None or task["status"] != "active":
            return "its task is no longer active"
    return None


def release_held(store) -> int:
    """Let every held turn be checked again at the next claim (after the owner changed the ceiling or pacing)."""
    with closing(store._connect()) as db:
        return _release_held(db)


def _release_held(db: sqlite3.Connection) -> int:
    return db.execute("UPDATE jobs SET not_before=NULL WHERE status='queued' AND failure_kind=?", (HELD,)).rowcount


def migrate_cap_raise(db: sqlite3.Connection) -> None:
    """1.0.4, one time (CAP_RAISE_MIGRATION): a cap saved at exactly the old default 20 is raised to
    80 with the default; any other saved value (35, unlimited, ...) is kept. Held turns are then
    released for a re-check, as ``update`` does."""
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM meta WHERE key=?", (CAP_RAISE_MIGRATION,)).fetchone():
            db.rollback()
            return
        row = db.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
        try:
            saved = json.loads(row[0]) if row and row[0] else {}
        except ValueError:
            saved = {}
        raised = []
        if isinstance(saved, dict):
            for key in CAPS:
                value = saved.get(key)
                if value == OLD_CAP and not isinstance(value, bool):
                    saved[key] = NEW_CAP
                    raised.append(key)
        released = 0
        if raised:
            db.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(saved), KEY))
            released = _release_held(db)
        db.execute("INSERT INTO meta (key, value) VALUES (?,?)", (CAP_RAISE_MIGRATION, datetime.now().astimezone().isoformat()))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    log.info("auto-continue cap raise (1.0.4): defaults per_bot_day/per_hour %d -> %d; saved %s; %d held turn(s) released",
             OLD_CAP, NEW_CAP, f"{', '.join(raised)} raised {OLD_CAP} -> {NEW_CAP}" if raised else "caps unchanged", released)


SMART_LIMITS_MIGRATION = "auto_continue.smart-limits-1.0.14"  # meta key: the 1.0.14 one-time step ran


def migrate_smart_limits(db: sqlite3.Connection) -> None:
    """1.0.14, one time (SMART_LIMITS_MIGRATION): the hard caps are gone, so nothing they held keeps
    waiting. A per_hour saved at exactly the old default 80 follows the new default (240; any other saved
    value is kept), retired keys are dropped from the saved row, every turn a cap held is released for a
    re-check (pacing then decides), and every turn the daily budget held until midnight is released at once."""
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM meta WHERE key=?", (SMART_LIMITS_MIGRATION,)).fetchone():
            db.rollback()
            return
        row = db.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
        try:
            saved = json.loads(row[0]) if row and row[0] else {}
        except ValueError:
            saved = {}
        if isinstance(saved, dict) and saved:
            if saved.get("per_hour") == NEW_CAP and not isinstance(saved.get("per_hour"), bool):
                saved.pop("per_hour")
            saved = {key: value for key, value in saved.items() if key in DEFAULTS}
            db.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(saved), KEY))
        released = _release_held(db)
        budget = db.execute("UPDATE jobs SET not_before=NULL, failure_kind=NULL, error=NULL WHERE status='queued' "
                            "AND failure_kind=?", (failures.BUDGET,)).rowcount
        db.execute("INSERT INTO meta (key, value) VALUES (?,?)", (SMART_LIMITS_MIGRATION, datetime.now().astimezone().isoformat()))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    log.info("smart limits (1.0.14): %d capped turn(s) released for pacing, %d daily-budget hold(s) released",
             released, budget)

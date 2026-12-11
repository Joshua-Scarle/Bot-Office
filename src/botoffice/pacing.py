"""1.0.14 smart limits: automatic turns are paced only when a bot makes no progress (docs/CONTINUATION.md).

The owner, Dec 3 2026: "No, I don't want a hard cap as that hurts productivity" (the 24 wake-ups a day) and
"Remove the hard cap and instead use some kind of smarter limit" (the daily unattended budget). This replaces
the per-bot count and time caps (24 wake-ups a day, 80 automatic turns a day, 40 unattended turns or 120
minutes a day held until midnight, 10 chat continuations or reply wake-ups in a row, and dropping a turn
held longer than 12 hours).

How it works (model-free and deterministic; checked in the claim transaction, ``store.claim``):

* Automatic turns and bot-origin inbox turns are paced. The owner's chat, Start, Reply, routines,
  watcher runs and human-origin inbox messages are never paced.
* Each of the bot's recent finished automatic turns (since the owner last wrote to it, at most
  ``lookback_hours`` back) is judged ``progress`` or not (``judge``). Progress is any of: a file edit or
  write, a git commit/push/merge, a task event of its own (checkpoint, status, evidence, a new task), or a
  reply with something new. No progress is: an empty turn (no tool use and next to no reply, however fast or
  slow), a reply near-identical to one of the last few, the same specific status reason again, or the same
  wake-up prompt again. Turns that fail, are cancelled or are still running are not judged.
* 1.0.20.3 (Bot-Office#11): a turn that answered a wake-up or another bot's message with a quiet status-only
  line (``done`` with no reply text, or ``done — nothing new`` with next to none) did what it was asked: it is
  left out of the streak (it neither counts nor ends it). The same wake-up firing again is still judged.
  1.0.20.4: only an answer to another bot (an inbox turn, a reply wake-up) is left out; a quiet answer to a
  wake-up the bot scheduled itself counts as usual, and "the same wake-up" ignores the time it was scheduled.
* ``streak`` = the newest turns in a row without progress. Below ``stuck_after`` nothing is slowed. From
  ``stuck_after`` on, the next automatic turn waits ``base_minutes`` after the last one finished: a flat wait
  that never grows (1.0.20.3, the owner on Dec 5: no exponential backoff; it used to double up to
  ``max_minutes``, a setting still accepted but no longer used). The turn waits (``not_before``); it is never
  cancelled, so wake-ups and replies are deferred, not dropped.
* It recovers by itself: one turn with progress (or a message from the owner, or the owner's Start or Reply
  on a task) ends the streak, and the next automatic turn runs at once.
* The owner gets one chat line per bot per New York day the first time the bot is paced, saying why.

Stop, auto-continue off, chat-only and task states are unchanged (``continuation.decide`` and
``continuation.stale_hold`` still apply first). The office-wide ceiling ``auto_continue.per_hour`` stays as
pacing only (held, never dropped). Settings: the ``pacing`` meta row, env ``BOT_OFFICE_PACING_*``.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import autocontinue, usage
from .quiet import REPLY_WAKE_HEAD, nothing_new
from .cron import to_cron_time

KEY = "pacing"
NOTICE_KEY = "pacing.notice."  # + bot id -> the New York day its pacing notice was posted
DEFAULTS: dict[str, object] = {
    "enabled": True,
    "stuck_after": 3,  # turns in a row without progress before pacing starts
    "base_minutes": 5,  # the wait after the last turn of a stuck bot (flat, 1.0.20.3: never doubles)
    "max_minutes": 120,  # 1.0.20.3: unused (the wait no longer grows); kept so saved settings still load
    "lookback_hours": 12,  # older turns are not judged
}
ENV = {key: f"BOT_OFFICE_PACING_{key.upper()}" for key in DEFAULTS}
BOUNDS = {"stuck_after": (1, 100), "base_minutes": (1, 240), "max_minutes": (1, 1440), "lookback_hours": (1, 168)}
LOOK_BACK_TURNS = 16  # the most turns judged
# 1.2.4: rows read so quiet (excluded) answers do not use up the look-back: up to this many finished turns. Each
# row read costs one judge() call (excluded ones are cheap); only pacing checks read them.
LOOK_BACK_ROWS = 120
RECENT = 3  # a reply is compared with this many earlier ones
SHORT_REPLY = 20  # characters of prose: shorter is an empty reply ("ok", "Nothing new.") when it used no tool
PREFIX = "paced: "  # jobs.error of a pacing hold is "held: paced: <why>"

# a tool call that changes files or history (Claude, Codex, Cursor, Gemini/antigravity, opencode names)
_WRITE_TOOLS = re.compile(r"^(?:edit|multiedit|write|notebookedit|apply_patch|patch|file_change|create_file|"
                          r"write_file|edit_file|replace|str_replace\w*|create|delete_file|file_edit|filechange)$",
                          re.IGNORECASE)
_GIT_WRITE = re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?(?:commit|push|merge|cherry-pick|rebase|tag)\b")
# task events that are not progress by themselves (Bot-Office's own bookkeeping)
_BOOKKEEPING = ("turn", "wakeup", "stalled", "queued", "guard", "evidence_asked", "steer", "reordered")


def _check(key: str, value: object) -> object:
    if key == "enabled":
        if not isinstance(value, bool):
            raise ValueError("enabled must be true or false")
        return value
    low, high = BOUNDS[key]
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ValueError(f"{key} must be a whole number from {low} to {high}")
    return value


def defaults() -> dict[str, object]:
    """DEFAULTS with env overrides (read per call; a bad value keeps the default)."""
    out = dict(DEFAULTS)
    for key, name in ENV.items():
        raw = os.environ.get(name, "").strip().lower()
        if not raw:
            continue
        value: object = {"on": True, "off": False, "true": True, "false": False}.get(raw, raw) if key == "enabled" else raw
        if key != "enabled":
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
    settings = defaults()
    try:
        saved = json.loads(raw) if raw else {}
    except ValueError:
        saved = {}
    for key, value in (saved if isinstance(saved, dict) else {}).items():
        if key in DEFAULTS:
            try:
                settings[key] = _check(key, value)
            except ValueError:
                pass
    settings["max_minutes"] = max(settings["max_minutes"], settings["base_minutes"])
    return settings


def read(db: sqlite3.Connection) -> dict[str, object]:
    row = db.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    return load(row[0] if row else None)


def get(store) -> dict[str, object]:
    return load(store.get_meta(KEY))


def update(store, changes: dict[str, object]) -> dict[str, object]:
    """Save the given keys; ValueError names a bad one. Paced turns are re-checked at the next claim."""
    checked = {key: _check(key, value) for key, value in changes.items() if key in DEFAULTS}
    try:
        saved = json.loads(store.get_meta(KEY) or "{}")
    except ValueError:
        saved = {}
    saved = {key: value for key, value in (saved if isinstance(saved, dict) else {}).items() if key in DEFAULTS}
    saved.update(checked)
    store.set_meta(KEY, json.dumps(saved))
    from . import continuation  # late: continuation does not import pacing
    continuation.release_held(store)
    return get(store)


# --- judging turns ---

@dataclass(frozen=True)
class Verdict:
    progress: bool
    why: str = ""  # for a turn without progress: what it looked like
    excluded: bool = False  # 1.0.20.3: a quiet answer to a wake-up or a bot's reply: not part of the streak


def _tools(db: sqlite3.Connection, job_id: str) -> list[tuple[str, str]]:
    out = []
    for row in db.execute("SELECT data FROM job_events WHERE job_id=? AND kind='tool'", (job_id,)):
        try:
            data = json.loads(row["data"])
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append((str(data.get("name") or ""), str(data.get("summary") or "")))
    return out


def _task_progress(db: sqlite3.Connection, job_id: str) -> bool:
    marks = ",".join("?" * len(_BOOKKEEPING))
    return db.execute(f"SELECT 1 FROM assignment_events WHERE job_id=? AND kind NOT IN ({marks}) LIMIT 1",
                      (job_id, *_BOOKKEEPING)).fetchone() is not None


def _reason(outcome: str | None) -> str:
    return (outcome or "").partition(": ")[2].strip().lower()


ANSWER_SOURCES = ("wakeup", "inbox")  # turns that answer a wake-up or another bot's message
# 1.0.20.4 (review #1): a self-scheduled wake-up's prompt starts with the minute it was made ("You scheduled this
# wake-up at 5 Dec 3:04 PM ET: <note>", assignments._fire); compared without it, a bot that keeps rescheduling the
# same note is "the same wake-up firing again"
_SCHEDULED_AT = re.compile(r"^You scheduled this wake-up at [^\n]*? [AP]M ET: ")


def _wake_key(prompt: str | None) -> str:
    """A wake-up prompt with the self-scheduled wake-up's creation time taken out."""
    return _SCHEDULED_AT.sub("You scheduled this wake-up: ", prompt or "", count=1)


def _answers_someone(row: sqlite3.Row) -> bool:
    """1.0.20.4 (review #1): the turn answers another bot: its message (an inbox turn or its continuation) or
    its reply (a reply wake-up, ``quiet.REPLY_WAKE_HEAD`` in the prompt). A wake-up the bot scheduled itself
    (or a watch or stall wake-up) is not: a quiet answer to it still counts, so a bot that keeps scheduling
    wake-ups and answering "done, nothing new" is paced."""
    source = row["source"] if "source" in row.keys() else None
    if source == "inbox":
        return True
    return row["auto_kind"] == "wakeup" and source in ANSWER_SOURCES and REPLY_WAKE_HEAD in (row["prompt"] or "")


def _quiet_answer(row: sqlite3.Row, prose: str) -> bool:
    """1.0.20.3 (Bot-Office#11): the turn answered another bot's message or reply (``_answers_someone``; 1.0.20.4:
    not a wake-up it scheduled itself) with a quiet status-only line: it ended ``done`` with no reply text, or
    ``done — nothing new`` with next to no text. That is the right answer when nothing is left to do, not a sign
    of a stuck bot."""
    if not _answers_someone(row):
        return False
    if (row["outcome"] or "") != "done":  # a done keeps no reason in outcome; any other state is not quiet
        return False
    if not prose or prose == "(no reply)":
        return True
    evidence = (row["evidence"] if "evidence" in row.keys() else None) or ""
    return len(prose) < SHORT_REPLY and nothing_new(evidence)


def judge(db: sqlite3.Connection, row: sqlite3.Row, earlier: list[sqlite3.Row]) -> Verdict:
    """Did the finished automatic turn *row* make progress? *earlier*: the bot's automatic turns before it,
    newest first (only the first RECENT are compared). A quiet answer to a wake-up or another bot's message
    (``_quiet_answer``) is ``excluded``: neither progress nor a turn without it, unless it is the same wake-up
    firing again."""
    tools = _tools(db, row["id"])
    if any(_WRITE_TOOLS.match(name.strip()) for name, _ in tools):
        return Verdict(True)
    if any(_GIT_WRITE.search(summary) or _GIT_WRITE.search(name) for name, summary in tools):
        return Verdict(True)
    if _task_progress(db, row["id"]):
        return Verdict(True)
    reply = row["reply_text"] or ""
    prose = " ".join(autocontinue.prose(reply).split())
    recent = earlier[:RECENT]
    same_wake = row["auto_kind"] == "wakeup" and bool(recent) and recent[0]["auto_kind"] == "wakeup" \
        and _wake_key(row["prompt"]) == _wake_key(recent[0]["prompt"])
    if not same_wake and _quiet_answer(row, prose):
        return Verdict(False, excluded=True)
    if not tools and len(prose) < SHORT_REPLY:
        return Verdict(False, "empty turns (no tool use, next to no reply)")
    if any(autocontinue.similarity(reply, old["reply_text"] or "") >= autocontinue.REPEAT_SIMILARITY for old in recent):
        return Verdict(False, "near-identical replies")
    # the same specific status reason again ("waiting for CI to finish"); a generic one ("next") says nothing.
    # Only for a turn that did nothing new either: no tool use, or the very same tool calls as the turn before
    # (polling). A bot running a new experiment batch per turn under one standing reason is not slowed.
    reason = _reason(row["outcome"])
    if recent and len(autocontinue._tokens(reason)) >= 3 and reason == _reason(recent[0]["outcome"]) \
            and (not tools or tools == _tools(db, recent[0]["id"])):
        return Verdict(False, f'the same status reason again ("{reason[:80]}")')
    if same_wake:
        return Verdict(False, "the same wake-up firing again")
    return Verdict(True)


def _owner_last(db: sqlite3.Connection, bot_id: str) -> str:
    """When the owner last turned to *bot_id*: a chat or API message, or a task Start or Reply (an
    owner-priority task turn: source 'assignment', not automatic, USER_PRIORITY)."""
    from .assignments import USER_PRIORITY  # late: assignments imports the store, which imports pacing
    said = db.execute("SELECT MAX(created_at) FROM messages WHERE bot_id=? AND role='user' AND sender IS NULL "
                      "AND source IN ('chat','api')", (bot_id,)).fetchone()[0] or ""
    task = db.execute("SELECT MAX(created_at) FROM jobs WHERE bot_id=? AND source='assignment' AND auto_kind IS NULL "
                      "AND priority=?", (bot_id, USER_PRIORITY)).fetchone()[0] or ""
    return max(said, task)


def release_after_owner(db: sqlite3.Connection) -> None:
    """Recheck paced work when owner activity has reset its bot's streak."""
    bots = db.execute("SELECT DISTINCT bot_id FROM jobs WHERE status='queued' AND bot_id IS NOT NULL "
                      "AND failure_kind='auto_cap' AND error LIKE 'held: paced: %' AND held_at IS NOT NULL").fetchall()
    for bot in bots:
        last = _owner_last(db, bot["bot_id"])
        if last:
            db.execute("UPDATE jobs SET not_before=NULL WHERE bot_id=? AND status='queued' AND failure_kind='auto_cap' "
                       "AND error LIKE 'held: paced: %' AND held_at<?", (bot["bot_id"], last))


@dataclass(frozen=True)
class State:
    streak: int  # the newest finished automatic turns in a row without progress
    why: str  # the newest one's verdict reason
    last_finished: datetime | None
    anchor: str = ""  # when the current no-progress episode began: the newest progress turn or owner message


# An inbox turn from another bot can carry a coalesced reply wake-up. Treat it as
# automatic both when counting past turns and when deciding whether to hold it.
_AUTOMATIC = "(j.auto_kind IS NOT NULL OR (j.source='inbox' AND EXISTS (" \
             "SELECT 1 FROM messages m WHERE m.job_id=j.id AND m.role='user' " \
             "AND m.source='inbox' AND m.sender LIKE 'bot %')))"


def state(db: sqlite3.Connection, bot_id: str, stamp: datetime, settings: dict[str, object] | None = None) -> State:
    """How stuck *bot_id* is now: its automatic turns since the owner last wrote, at most lookback_hours back."""
    settings = settings or read(db)
    since = max((stamp - timedelta(hours=int(settings["lookback_hours"]))).isoformat(), _owner_last(db, bot_id))
    rows = db.execute("SELECT j.id, j.status, j.prompt, j.reply_text, j.outcome, j.auto_kind, j.source, j.evidence, j.finished_at "
                      f"FROM jobs j WHERE j.bot_id=? AND {_AUTOMATIC} AND j.status IN ('succeeded','incomplete') "
                      "AND j.finished_at IS NOT NULL AND j.finished_at>? ORDER BY j.finished_at DESC LIMIT ?",
                      (str(bot_id), since, LOOK_BACK_ROWS)).fetchall()
    streak, why, anchor, judged = 0, "", "", 0
    for i, row in enumerate(rows):
        if judged >= LOOK_BACK_TURNS:
            break
        verdict = judge(db, row, rows[i + 1:])
        if verdict.excluded:
            continue  # 1.0.20.3: a quiet answer neither counts nor ends the streak, nor uses up the look-back
        judged += 1
        if verdict.progress:
            anchor = row["finished_at"]
            break
        streak += 1
        why = why or verdict.why
    last = datetime.fromisoformat(rows[0]["finished_at"]) if rows else None
    return State(streak, why, last, max(anchor, _owner_last(db, bot_id)))


def delay(settings: dict[str, object], streak: int) -> timedelta:
    """The wait before the next automatic turn after *streak* turns without progress: 0 below stuck_after,
    then a flat base_minutes after the last turn (1.0.20.3: it never doubles; max_minutes is not used)."""
    if streak < int(settings["stuck_after"]):
        return timedelta(0)
    return timedelta(minutes=int(settings["base_minutes"]))


def gate(db: sqlite3.Connection, job_id: str, stamp: datetime) -> tuple[str, datetime, int] | None:
    """(why, until, streak) when the automatic job *job_id* must wait because its bot makes no progress,
    else None. Claim-time, inside the claim transaction."""
    job = db.execute(f"SELECT j.bot_id FROM jobs j WHERE j.id=? AND {_AUTOMATIC}", (job_id,)).fetchone()
    if job is None or not job["bot_id"]:
        return None
    settings = read(db)
    if not settings["enabled"]:
        return None
    now_state = state(db, job["bot_id"], stamp, settings)
    wait = delay(settings, now_state.streak)
    if not wait or now_state.last_finished is None:
        return None
    until = now_state.last_finished + wait
    if until <= stamp:
        return None
    why = f"{now_state.streak} automatic turns in a row with no progress ({now_state.why})"
    return why, until, now_state.streak


def notice_line(name: str, why: str, until: datetime) -> str:
    return (f"Pacing {name}: {why}. Nothing is dropped: its next automatic turn (a continuation, wake-up or "
            f"reply) waits until {to_cron_time(until).strftime('%-I:%M %p')} ET, and each further one waits the same "
            "few minutes after the turn before (a flat wait, it never grows) while its turns make no progress. It is back to full speed as soon as a turn "
            "makes progress (edits, commits, task updates, a new reply) or you write to it. Stop and the "
            "auto-continue switch work as usual. (Shown once a day per bot.)")


def hold(db: sqlite3.Connection, job_id: str, why: str, until: datetime, stamp: datetime) -> None:
    """Pace the job: it waits until *until* (claim skips it), counted as a hold, not a run. Its own
    failure_kind is kept in held_kind (continuation.unhold puts it back). One chat line per bot per day."""
    from . import continuation  # late: continuation does not import pacing
    row = db.execute("SELECT bot_id, source, failure_kind FROM jobs WHERE id=?", (job_id,)).fetchone()
    db.execute("UPDATE jobs SET not_before=?, held_kind=CASE WHEN failure_kind=? THEN held_kind ELSE failure_kind END, "
               "held_at=CASE WHEN failure_kind=? THEN COALESCE(held_at, ?) ELSE ? END, failure_kind=?, error=? WHERE id=?",
               (until.isoformat(), continuation.HELD, continuation.HELD, stamp.isoformat(), stamp.isoformat(),
                continuation.HELD, f"held: {PREFIX}{why}",
                job_id))
    bot = db.execute("SELECT name FROM bots WHERE id=?", (row["bot_id"],)).fetchone()
    if bot is None:
        return
    day, key = usage.day_key(stamp), NOTICE_KEY + str(row["bot_id"])
    seen = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if seen and seen[0] == day:
        return
    db.execute("INSERT INTO meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, day))
    db.execute("INSERT INTO messages (bot_id,role,source,text,job_id,created_at,attachments) VALUES (?,?,?,?,?,?,'[]')",
               (row["bot_id"], "system", row["source"] or "chat", notice_line(bot["name"], why, until), job_id, stamp.isoformat()))


def is_paced(error: str | None) -> bool:
    return (error or "").removeprefix("held: ").startswith(PREFIX)

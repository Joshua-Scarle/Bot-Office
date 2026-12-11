"""0.12.50: what Bot Office emails, and when (the owner's decision of Nov 28, 2026).

One digest a day, plus an immediate mail only for urgent problems or where the owner asked for one.

Every event in ``notify_events`` (logged by the SQL triggers, see store._init_notify_triggers) is ROUTED
once, before anything is pushed to the watchdog Worker:

- ``push``: mailed now. Urgent problems (below) and events an owner preference says to mail at once.
  Preference mails are rate limited (IMMEDIATE_PER_BOT_HOUR, IMMEDIATE_PER_DAY) and de-duplicated (the
  same job, question or approval at most once per DEDUP_WINDOW); what is over a limit goes to the digest.
- ``digest``: held here and summed up in the next daily digest.
- ``off``: never mailed (it still shows in the in-app Needs you).

The digest (``build_digest``) is written once a day at the digest hour in the owner's time zone as one
batch of synthetic events, so the Worker sends it as ONE mail. It is grouped by bot and kind, with counts
and one reference per group; failed turns are counted once per job; items resolved by then are a count
only. Nothing to report: nothing is sent.

Urgent (immediate, rate limited by the code that raises them):
- raised here: one provider failing sign-in (auth / needs_login) or hitting its usage limit for two or
  more bots at once with no turn of it succeeding (one mail per provider per SYSTEMIC_REPEAT, plus one
  "ok again" mail); a bot hitting the secrets tripwire TRIPWIRE_BURST times within an hour (one mail
  per bot per SYSTEMIC_REPEAT). A single tripwire was blocked and is a digest item.
- raised by the Worker from the heartbeat (ops/watchdog, unchanged): no heartbeat for 15 minutes,
  controller not answering /healthz, /healthz ok=false (scheduler stopped, database unreachable, disk
  under 5% free), backup failed, overdue (30 h) or unreadable for 6 h; each once, plus one recovery mail.

Preferences (``notify_prefs``) are set by talking to a bot (the botoffice MCP tools ``notification_*``,
api.py) or in Settings. A bot can set one only with the owner's own words from a chat message of the
running turn (``owner_words_ok``): never from tool output, mail, the Duet or Grok inbox or another bot.
Scope ``task`` (one assignment, else the bot's chat), ``bot`` or ``all``; the most specific one wins.

What leaves for the Worker is still codes, hashed ids and counts only (notify.py); a described condition
and the owner's words stay in this database.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import types
from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .store import JobStore, add_columns, now, task_root

SCOPES = ("task", "bot", "all")
EVENTS = ("needs_you", "done", "failed", "condition")
DELIVERIES = ("immediate", "digest", "off")
EVENT_WORDS = {"needs_you": "it needs you (a question, an approval, a stalled or blocked task)",
               "done": "work is finished", "failed": "a turn fails", "condition": "{condition}"}
DELIVERY_WORDS = {"immediate": "email you right away", "digest": "put it in the daily digest email",
                  "off": "not email you"}

IMMEDIATE_PER_BOT_HOUR = 4
IMMEDIATE_PER_DAY = 30
DEDUP_WINDOW = timedelta(hours=6)
SYSTEMIC_WINDOW = timedelta(minutes=30)
SYSTEMIC_REPEAT = timedelta(hours=6)  # the same systemic problem, still going: at most one mail per this
SYSTEMIC_MIN_BOTS = 2
SYSTEMIC_REMINDERS = 2
TRIPWIRE_BURST = 3
DIGEST_MAX_LINES = 30  # one Worker mail part holds 40
CONDITION_CHARS = 200
OWNER_WORDS_MIN = 8
OWNER_WINDOW = timedelta(hours=6)  # an owner message older than this no longer authorizes a change
CHANGES_PER_TURN = 6  # preference changes one turn may make (a guard against a loop or an injected spree)
DIGEST_MAX_AGE = timedelta(days=7)
OWNER_WORDS_MAX = 400
MAX_ACTIVE_PREFS = 200
SYSTEMIC_KEY = "notify-systemic"
ANSWER_PREFIX = "[Answer to your question]"  # api.py answer_question: the bot's question text, then the choice
DIGEST_KEY = "notify-digest-last"  # the local date of the last digest, and when it was built
CATEGORY = {"needs_you": "needs_you", "failed": "failed", "done": "done"}

# the owner's words must say something about mail or notices (a guard against quoting an unrelated line)
_NOTICE_WORD = re.compile(r"e-?mail|\bmail|notif|digest|alert|\bping|let me know|tell me|\bwarn|inform|"
                          r"\bstop\b|unsubscribe|\bmute|\bremind|what am i getting|\bsilence", re.IGNORECASE)
_SPACE = re.compile(r"\s+")
_CLAUSE = re.compile(r"[.;!?\n]|\bbut\b|\band\b|\bthen\b")
# the owner's words must also say what is asked: off, all bots, and the kind of event
_OFF_WORDS = re.compile(r"\bstop|\bdon'?t\b|\bdo not\b|\bno more\b|\bno longer\b|\bnever\b|\boff\b|unsubscribe|"
                        r"\bmute|\bsilence|\bquit|\bwithout\b|\bremove|\bcancel|\bnot\b", re.IGNORECASE)
_DIGEST_WORDS = re.compile(r"digest|daily|summary|summar|once a day|each day|every day|every morning|batch", re.IGNORECASE)
_ANY_WORDS = re.compile(r"everything|anything|\ball (?:the )?(?:e-?)?mails?\b|\bany (?:e-?)?mails?\b|at all|"
                        r"\ball (?:of )?(?:these|those|them|it)\b|\bentirely|altogether", re.IGNORECASE)
_BOT_WORDS = re.compile(r"from now on|\balways\b|whenever|any ?time|every time|in general|in (?:the )?future|"
                        r"going forward|from here on|for good|any task|all (?:of )?your|\banything\b|everything", re.IGNORECASE)
_ALL_WORDS = re.compile(r"\ball (?:the |of the |my |your )?(?:bots|agents)\b|\bevery (?:bot|agent)\b|\beveryone\b|"
                        r"\ball of you\b|\bany bot|\beach bot|\bwhole (?:team|office)", re.IGNORECASE)
_TASK_WORDS = re.compile(r"\bthis (?:task|job|assignment|one|work|project)\b|\b(?:on|for|about) this\b|\bhere\b", re.IGNORECASE)
_EVENT_WORDS = {
    "needs_you": re.compile(r"\bneed|question|approv|\bask|stuck|block|stall|waiting|input|decision|\bhelp", re.IGNORECASE),
    "done": re.compile(r"\bdone\b|finish|complet|\bready\b|wrap|\bend", re.IGNORECASE),
    "failed": re.compile(r"\bfail|error|\bbreak|broke|crash|go(?:es)? wrong|went wrong|problem", re.IGNORECASE),
}
_NUMBERS = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
            "sixteen seventeen eighteen nineteen").split()
_TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty", 6: "sixty", 7: "seventy", 8: "eighty", 9: "ninety"}


class PrefError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def init_schema(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS notify_prefs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, bot_id TEXT, task_key TEXT, task_label TEXT,
        event TEXT NOT NULL, condition TEXT, delivery TEXT NOT NULL, owner_words TEXT NOT NULL DEFAULT '',
        set_by TEXT NOT NULL, job_id TEXT, created_at TEXT NOT NULL, removed_at TEXT, removed_by TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS notify_prefs_active ON notify_prefs(removed_at, event)")
    # what was handed to the Worker for mailing: one row per push of a digest, an urgent or a preference mail
    db.execute("""CREATE TABLE IF NOT EXISTS notify_sends (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL, lines INTEGER NOT NULL,
        detail TEXT NOT NULL DEFAULT '')""")
    # route: NULL (not decided yet), push, digest, off, sent (pushed by an earlier version); note: why
    add_columns(db, "notify_events", (("route", "TEXT"), ("route_note", "TEXT"), ("routed_at", "TEXT")))
    db.execute("CREATE INDEX IF NOT EXISTS notify_events_route ON notify_events(route, routed_at)")
    # a task that is finished (an assignment closed as done): the "task done" event a preference can ask for
    db.execute("""CREATE TRIGGER IF NOT EXISTS notify_asg_done AFTER UPDATE OF status ON assignments
        WHEN NEW.status='done' AND OLD.status IS NOT 'done'
        BEGIN INSERT OR IGNORE INTO notify_events (key, cls, bot_id, ref, kind, created_at)
        VALUES ('a:' || NEW.id || ':done:' || COALESCE(NEW.closed_at, NEW.updated_at), 'done', NEW.bot_id, NULL,
                'assignment_done', strftime('%Y-%m-%dT%H:%M:%SZ','now')); END""")


def _iso(stamp: datetime) -> str:
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def spell(n: int) -> str:
    """A count in words (the Worker carries letters and underscores only): 3 -> three, 42 -> forty_two."""
    if n < 20:
        return _NUMBERS[max(0, n)]
    if n < 100:
        tens, ones = divmod(n, 10)
        return _TENS[tens] + (f"_{_NUMBERS[ones]}" if ones else "")
    return "over_ninety_nine"


# ---- preferences --------------------------------------------------------------------------------------

def _row(row: sqlite3.Row, names: dict[str, str] | None = None) -> dict:
    item = {key: row[key] for key in ("id", "scope", "bot_id", "task_key", "task_label", "event", "condition",
                                      "delivery", "set_by", "created_at")}
    if names is not None:
        item["bot_name"] = names.get(row["bot_id"]) if row["bot_id"] else None
    item["summary"] = describe(item)
    return item


def describe(pref: dict) -> str:
    """One plain sentence: what this preference does."""
    who = ("all bots" if pref["scope"] == "all" else
           f"{pref.get('bot_name') or 'this bot'}" if pref["scope"] == "bot" else
           f"{pref.get('bot_name') or 'this bot'} on {pref.get('task_label') or 'this task'}")
    event = EVENT_WORDS[pref["event"]].format(condition=pref.get("condition") or "the condition you described")
    return f"When {event}, {who} will {DELIVERY_WORDS[pref['delivery']]}."


def list_prefs(store: JobStore, bot_id: str | None = None) -> list[dict]:
    """Active preferences; with *bot_id* only those that apply to that bot (its own, its tasks', all bots')."""
    with closing(store._connect()) as db:
        names = {row["id"]: row["name"] for row in db.execute("SELECT id, name FROM bots")}
        rows = db.execute("SELECT * FROM notify_prefs WHERE removed_at IS NULL ORDER BY id").fetchall()
    return [_row(row, names) for row in rows if bot_id is None or row["scope"] == "all" or row["bot_id"] == bot_id]


def _positions(text: str, part: str) -> list[int]:
    found, at = [], text.find(part)
    while at >= 0:
        found.append(at)
        at = text.find(part, at + 1)
    return found


def _norm(text: str) -> str:
    return _SPACE.sub(" ", (text or "").replace("\u2019", "'")).strip().lower()


def owner_messages(db: sqlite3.Connection, job) -> list[str]:
    """The owner's own chat messages that belong to the running turn *job* (or the turn its resume chain
    started from): role user, source chat or (the owner's Reply on a task) assignment, no sender (bridges,
    bots and Bot-Office post with a sender or another source), not hidden or withdrawn."""
    ids = [str(job.id)]
    root = db.execute("SELECT origin_job_id FROM jobs WHERE id=?", (str(job.id),)).fetchone()
    seen = set(ids)
    while root is not None and root[0] and root[0] not in seen and len(ids) < 20:
        ids.append(root[0])
        seen.add(root[0])
        root = db.execute("SELECT origin_job_id FROM jobs WHERE id=?", (root[0],)).fetchone()
    marks = ",".join("?" * len(ids))
    # source chat: a chat post or steer; source assignment with no sender: the owner's Reply on a task
    # (Bot-Office's own assignment turns carry the sender "Bot-Office", another bot's hand-over its name)
    rows = db.execute(f"SELECT text FROM messages WHERE bot_id=? AND role='user' AND source IN ('chat','assignment') AND sender IS NULL "
                      f"AND COALESCE(hidden,0)=0 AND archived_at IS NULL AND (job_id IN ({marks}) OR steer_job_id IN ({marks})) "
                      f"AND created_at>=?", (str(job.bot_id), *ids, *ids, (now() - OWNER_WINDOW).isoformat())).fetchall()
    # an answer to a bot's question repeats the bot's own question text: not the owner's words; nor is what
    # the owner quotes or pastes ("...", a > line, a code block): that is someone else's text shown to the bot
    return [_unquoted(row[0]) for row in rows if not row[0].lstrip().startswith(ANSWER_PREFIX)]


_QUOTED = re.compile(r"```.*?```|`[^`\n]*`|\"[^\"]*\"|\u201c[^\u201d]*\u201d|\u2018[^\u2019\n]*\u2019|^\s*>.*$|"
                     r"(?:(?<=^)|(?<=[\s:(\[]))'[^'\n]{3,}'(?=$|[\s.,;:!?)\]])", re.DOTALL | re.MULTILINE)


def _unquoted(text: str) -> str:
    return _QUOTED.sub(" \u2026 ", text)


def owner_words_ok(db: sqlite3.Connection, job, words: object, *, scope: str | None = None, event: str | None = None,
                   delivery: str | None = None, condition: str | None = None, removing: list | None = None,
                   task_named: str | None = None) -> str:
    """*words* quoted from the owner's own recent message of this turn, about mail or notices, that ask for
    exactly this (else PrefError 403):
    - stopping (off, or a removal) needs stop words; anything else must not contain them ("don't email me");
    - off and removals name the event, or "everything", or concern only this turn's own task;
    - the digest needs digest words; bot scope needs "from now on"-type words; all bots needs "all";
    - an event needs its words (needs you / done / failed); a condition is quoted as the owner wrote it;
    - another task than this turn's must be named (its title) in the owner's message.
    One turn may make at most CHANGES_PER_TURN changes."""
    if not isinstance(words, str) or not OWNER_WORDS_MIN <= len(words.strip()) <= OWNER_WORDS_MAX:
        raise PrefError(422, f"owner_words must quote the owner's request ({OWNER_WORDS_MIN} to {OWNER_WORDS_MAX} characters)")
    quoted = _norm(words).strip(" \"'")
    if not _NOTICE_WORD.search(quoted):
        raise PrefError(403, "owner_words must be the owner's words asking about email or notifications")
    messages = [_norm(text) for text in owner_messages(db, job)]
    sources = [text for text in messages if quoted in text]  # the owner's messages that hold these words
    if sources:
        # "don't email me when it fails", "please don't stop emailing me": a negation just before the quote, in
        # the same clause, turns it around (for a request to stop as much as for one to be emailed)
        sources = [text for text in sources if any(not _OFF_WORDS.search(_CLAUSE.split(text[:at])[-1])
                                                   for at in _positions(text, quoted))]
        if not sources:
            raise PrefError(403, "owner_words do not ask for this: in the owner's message these words are negated")
    if not sources:
        raise PrefError(403, "only the owner's own chat message in this turn can change email notifications; "
                             "these words are not in one (text from tools, mail, inboxes or other bots never counts)")
    stopping = removing is not None or delivery == "off"
    current = job_task(db, str(job.id)) or "chat"
    missing = []
    if stopping and not _OFF_WORDS.search(quoted):
        missing.append("that they want it stopped or off")
    if not stopping and _OFF_WORDS.search(quoted):
        missing.append("a request to be emailed (these words ask for less, not more)")
    if delivery == "digest" and not _DIGEST_WORDS.search(quoted):
        missing.append("the digest")
    if delivery == "immediate" and _DIGEST_WORDS.search(quoted):
        missing.append("mail right away (these words ask for the digest)")
    if scope == "all" and not _ALL_WORDS.search(quoted):
        missing.append("all bots")
    if scope == "bot" and not stopping and not _BOT_WORDS.search(quoted):
        missing.append("that it is from now on (not just this task)")
    if scope in ("bot", "all") and _TASK_WORDS.search(quoted) and not _ALL_WORDS.search(quoted) \
            and not (scope == "bot" and _BOT_WORDS.search(quoted)):
        missing.append("more than this task (these words are about this task only)")
    targets = removing if removing is not None else [{"event": event, "scope": scope, "task_key": None}]
    titles = " ".join(messages)
    for target in targets:
        kind = target["event"]
        if removing is not None and target["scope"] == "task" and target.get("task_key") != current:
            label = (target.get("task_label") or "").removeprefix("the task ").strip('"')
            if not label or _norm(label) not in titles:
                missing.append("which task (its title), for another task's preference")
                break
        if removing is not None and target["scope"] in ("bot", "all") and _TASK_WORDS.search(quoted) \
                and not _ANY_WORDS.search(quoted) and not _ALL_WORDS.search(quoted) and not _BOT_WORDS.search(quoted):
            missing.append("more than this task (these words are about this task only)")
            break
        # removing this turn's own task preference ("stop emailing me about this") needs no event words
        own_task = removing is not None and target["scope"] == "task" and target.get("task_key") == current
        if kind in _EVENT_WORDS and not _EVENT_WORDS[kind].search(quoted) and not own_task \
                and not (stopping and _ANY_WORDS.search(quoted)):
            missing.append({"needs_you": "when you need them", "done": "finished work", "failed": "failures"}[kind])
            break
        if kind == "condition" and stopping and not own_task and not _ANY_WORDS.search(quoted) \
                and not (target.get("condition") and any(_norm(target["condition"]) in text for text in sources)):
            missing.append("which notice to stop")
            break
    if event == "condition" and condition and not any(_norm(condition) in text for text in sources):
        missing.append("the condition itself, as they wrote it")
    if task_named is not None and not any(_norm(task_named) in text for text in sources):
        missing.append("which task (its title)")
    if missing:
        raise PrefError(403, "owner_words do not ask for this: quote the part of the owner's message that says "
                             + " and ".join(missing))
    changes = db.execute("SELECT (SELECT COUNT(*) FROM notify_prefs WHERE job_id=?) + "
                         "(SELECT COUNT(*) FROM notify_prefs WHERE removed_by=?)", (str(job.id), f"bot:{job.bot_id}:{job.id}")).fetchone()[0]
    if changes >= CHANGES_PER_TURN:
        raise PrefError(429, "too many email preference changes in one turn")
    return words.strip()[:OWNER_WORDS_MAX]


def job_task(db: sqlite3.Connection, job_id: str | None) -> str | None:
    """rules.task_key of a job's task (its resume chain's root): assignment:<id>, chat, or routine/watcher."""
    if not job_id:
        return None
    root = task_root(db, job_id)
    if root is None:
        return None
    from .rules import task_key  # rules imports store, which imports nothing of this module
    return task_key(types.SimpleNamespace(**root))


def _resolve_task(db: sqlite3.Connection, job, task: object) -> tuple[str, str, str | None]:
    """(task_key, label, title to find in the owner's words or None) for the tool's *task*: empty = the turn's
    own task; else one open assignment of this bot by id or exact title (named by the owner unless current)."""
    if task is None or (isinstance(task, str) and not task.strip()) or task == "current":
        key = job_task(db, str(job.id)) or "chat"
    else:
        if not isinstance(task, str):
            raise PrefError(422, "task must be an assignment id or title")
        rows = db.execute("SELECT id FROM assignments WHERE bot_id=? AND (id=? OR lower(title)=lower(?)) "
                          "AND status NOT IN ('done','dropped')", (str(job.bot_id), task.strip(), task.strip())).fetchall()
        if len(rows) != 1:
            raise PrefError(404, "no single open task of yours has that id or title")
        key = f"assignment:{rows[0][0]}"
    named = None
    if key.startswith("assignment:"):
        row = db.execute("SELECT title FROM assignments WHERE id=?", (key.split(":", 1)[1],)).fetchone()
        title = (row[0] if row else "")
        if key != (job_task(db, str(job.id)) or "chat"):
            named = title
        return key, f'the task "{title[:80]}"', named
    return key, "your chat with it" if key == "chat" else "this routine", None


def set_pref(store: JobStore, job, *, scope: str, event: str, delivery: str, owner_words: object,
             task: object = None, condition: object = None) -> dict:
    """Record (or replace) one preference for the bot of the running turn *job*."""
    if scope not in SCOPES or event not in EVENTS or delivery not in DELIVERIES:
        raise PrefError(422, f"scope is one of {SCOPES}, event one of {EVENTS}, delivery one of {DELIVERIES}")
    text = None
    if event == "condition":
        if not isinstance(condition, str) or not condition.strip():
            raise PrefError(422, "a condition preference needs the condition, in a few words")
        text = _SPACE.sub(" ", condition).strip()[:CONDITION_CHARS]
    with closing(store._connect()) as db:
        task_key, label, named = _resolve_task(db, job, task) if scope == "task" else (None, None, None)
        words = owner_words_ok(db, job, owner_words, scope=scope, event=event, delivery=delivery, condition=text,
                               task_named=named)
        bot_id = None if scope == "all" else str(job.bot_id)
        stamp = _iso(now())
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("SELECT COUNT(*) FROM notify_prefs WHERE removed_at IS NULL").fetchone()[0] >= MAX_ACTIVE_PREFS:
                raise PrefError(409, "too many email preferences; remove some first")
            # the same scope, target and event: the new one replaces it
            db.execute("UPDATE notify_prefs SET removed_at=?, removed_by=? WHERE removed_at IS NULL AND scope=? "
                       "AND bot_id IS ? AND task_key IS ? AND event=? AND COALESCE(condition,'')=COALESCE(?,'')",
                       (stamp, f"replaced:{job.id}", scope, bot_id, task_key, event, text))
            cur = db.execute("INSERT INTO notify_prefs (scope, bot_id, task_key, task_label, event, condition, delivery, "
                             "owner_words, set_by, job_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                             (scope, bot_id, task_key, label, event, text, delivery, words, f"bot:{job.bot_id}",
                              str(job.id), stamp))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        row = db.execute("SELECT * FROM notify_prefs WHERE id=?", (cur.lastrowid,)).fetchone()
        names = {r["id"]: r["name"] for r in db.execute("SELECT id, name FROM bots")}
    return _row(row, names)


def remove_prefs(store: JobStore, ids: list[int], *, by: str, job=None, owner_words: object = None) -> list[dict]:
    """Remove active preferences by id, all or none. A bot (with *job*) needs the owner's words asking to stop
    (and "all" in them for an all-bots preference) and may remove only those that apply to it; the owner
    (Settings, master token) any."""
    with closing(store._connect()) as db:
        names = {r["id"]: r["name"] for r in db.execute("SELECT id, name FROM bots")}
        db.execute("BEGIN IMMEDIATE")
        try:
            rows = []
            for pref_id in dict.fromkeys(int(i) for i in ids):
                row = db.execute("SELECT * FROM notify_prefs WHERE id=? AND removed_at IS NULL", (pref_id,)).fetchone()
                if row is None:
                    raise PrefError(404, f"no active email preference #{pref_id}")
                if job is not None and row["scope"] != "all" and row["bot_id"] != str(job.bot_id):
                    raise PrefError(403, f"email preference #{pref_id} belongs to another bot; the owner can remove it in Settings")
                rows.append(row)
            if job is not None:
                owner_words_ok(db, job, owner_words, removing=[dict(row) for row in rows],
                               scope="all" if any(row["scope"] == "all" for row in rows) else None)
                by = f"bot:{job.bot_id}:{job.id}"
            for row in rows:
                db.execute("UPDATE notify_prefs SET removed_at=?, removed_by=? WHERE id=?", (_iso(now()), by, row["id"]))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    return [_row(row, names) for row in rows]


def delivery_for(prefs: list[sqlite3.Row], event: str, bot_id: str | None, task_key: str | None,
                 default: str) -> tuple[str, int | None]:
    """(delivery, preference id): the most specific active preference for this event, else *default*."""
    best, rank = None, -1
    for pref in prefs:
        if pref["event"] != event:
            continue
        if pref["scope"] == "task" and pref["bot_id"] == bot_id and task_key and pref["task_key"] == task_key:
            level = 2
        elif pref["scope"] == "bot" and pref["bot_id"] == bot_id:
            level = 1
        elif pref["scope"] == "all":
            level = 0
        else:
            continue
        if level > rank or (level == rank and pref["id"] > best["id"]):
            best, rank = pref, level
    return (best["delivery"], best["id"]) if best is not None else (default, None)


def condition_met(store: JobStore, job, pref_id: object) -> dict:
    """A bot reports that the owner's described condition happened: one event, routed by that preference,
    at most once an hour per preference and bot (checked and written under one write lock)."""
    if isinstance(pref_id, bool) or not isinstance(pref_id, int):
        raise PrefError(422, "pref_id must be the number of a condition preference")
    stamp = now()
    with closing(store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")  # read the preference and write the report under one lock
        try:
            row = db.execute("SELECT * FROM notify_prefs WHERE id=? AND removed_at IS NULL AND event='condition'",
                             (pref_id,)).fetchone()
            if row is None or (row["scope"] != "all" and row["bot_id"] != str(job.bot_id)):
                raise PrefError(404, "no active condition preference with that number applies to you")
            if row["scope"] == "task" and job_task(db, str(job.id)) != row["task_key"]:
                raise PrefError(409, "that preference is for another task")
            recent = row["delivery"] == "off" or db.execute(
                "SELECT 1 FROM notify_events WHERE key LIKE ? AND created_at>=? LIMIT 1",
                (f"c:{pref_id}:{job.bot_id}:%", _iso(stamp - timedelta(hours=1)))).fetchone()
            if not recent:
                db.execute("INSERT OR IGNORE INTO notify_events (key, cls, bot_id, ref, kind, created_at) VALUES (?,?,?,?,?,?)",
                           (f"c:{pref_id}:{job.bot_id}:{stamp.isoformat()}", "needs_you", str(job.bot_id), str(job.id),
                            "owner_condition_met", _iso(stamp)))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    if row["delivery"] == "off":
        return {"status": "off", "note": "The owner turned this notice off."}
    if recent:
        return {"status": "duplicate", "note": "Already reported within the last hour; not sent again."}
    return {"status": "queued", "delivery": row["delivery"],
            "note": "Sent now." if row["delivery"] == "immediate" else "It goes in the daily digest."}


# ---- routing ------------------------------------------------------------------------------------------

def event_task(db: sqlite3.Connection, key: str, ref: str | None) -> str | None:
    """The task (rules.task_key) an event belongs to, from its key: q:, p:, pb:, a:, j:/d:/u: and c: events."""
    parts = key.split(":")
    try:
        if parts[0] == "q":
            row = db.execute("SELECT assignment_id, job_id FROM questions WHERE id=?", (parts[1],)).fetchone()
            if row is None:
                return None
            return f"assignment:{row[0]}" if row[0] else job_task(db, row[1])
        if parts[0] == "p":
            row = db.execute("SELECT task_key, job_id FROM approvals WHERE id=?", (parts[1],)).fetchone()
            return (row[0] or job_task(db, row[1])) if row else None
        if parts[0] == "pb":  # 0.12.72: an approval batch belongs to the task of the turn that asked
            row = db.execute("SELECT job_id FROM approval_batches WHERE id=?", (parts[1],)).fetchone()
            return job_task(db, row[0]) if row else None
        if parts[0] == "a":
            return f"assignment:{parts[1]}"
        if parts[0] in ("j", "d", "u", "c", "g", "h"):
            return job_task(db, ref)
    except (IndexError, sqlite3.Error):
        return None
    return None


def item_base(key: str) -> str:
    """What makes two events the same item for de-duplication: a job, question, approval or assignment."""
    parts = key.split(":")
    if parts[0] == "c":  # a condition report: the same preference and bot, whenever reported
        return ":".join(parts[:3])
    return ":".join(parts[:2]) if parts[0] in ("j", "d", "u", "q", "p", "pb", "a") else key


def _defaults(settings: dict) -> dict[str, str]:
    return {cls: ("digest" if settings.get(cls) else "off") for cls in CATEGORY}


_lock = threading.RLock()  # routing and digest building: the push thread and a forced digest from the API


def route_pending(store: JobStore, settings: dict, stamp: datetime | None = None) -> int:
    """Decide push / digest / off for every event not routed yet, oldest first, ROUTE_BATCH at a time.
    Returns how many."""
    with _lock:
        return _route(store, settings, stamp or now())


ROUTE_BATCH = 500


def route_all(store: JobStore, settings: dict, stamp: datetime | None = None, rounds: int = 40) -> None:
    """Route everything pending (up to *rounds* batches)."""
    for _ in range(rounds):
        if route_pending(store, settings, stamp) < ROUTE_BATCH:
            return


def _route(store: JobStore, settings: dict, stamp: datetime) -> int:
    defaults = _defaults(settings)
    done = 0
    with closing(store._connect()) as db:
        rows = db.execute("SELECT seq, key, cls, bot_id, ref, kind FROM notify_events WHERE route IS NULL "
                          "ORDER BY seq LIMIT ?", (ROUTE_BATCH,)).fetchall()
        if not rows:
            return 0
        prefs = db.execute("SELECT * FROM notify_prefs WHERE removed_at IS NULL").fetchall()
        for row in rows:
            route, note = _decide(db, row, prefs, defaults, settings, stamp)
            db.execute("UPDATE notify_events SET route=?, route_note=?, routed_at=? WHERE seq=? AND route IS NULL",
                       (route, note, _iso(stamp), row["seq"]))
            done += 1
    return done


def _decide(db, row, prefs, defaults, settings, stamp) -> tuple[str, str | None]:
    key, cls, kind = row["key"], row["cls"], row["kind"] or ""
    if key.startswith("sys:"):  # urgent, raised by detect_urgent (rate limited there)
        return ("push", "urgent") if settings.get("urgent", True) else ("off", "urgent off")
    if key.startswith("dg:"):
        return "push", "digest"
    if kind == "alert_tripwire" and settings.get("urgent", True) and _tripwire_burst(db, row, stamp):
        return "push", "urgent:security"
    if key.startswith("c:"):
        pref_id = int(key.split(":")[1]) if key.split(":")[1].isdigit() else None
        pref = next((p for p in prefs if p["id"] == pref_id), None)
        if pref is None:
            old = db.execute("SELECT * FROM notify_prefs WHERE id=?", (pref_id,)).fetchone() if pref_id else None
            if old is not None and (old["removed_by"] or "").startswith("replaced:"):
                # changed since the bot reported it: the newer preference for the same thing decides
                pref = next((p for p in prefs if (p["scope"], p["bot_id"], p["task_key"], p["event"],
                                                   p["condition"] or "") == (old["scope"], old["bot_id"], old["task_key"],
                                                                             old["event"], old["condition"] or "")), None)
            if pref is None:  # removed since the bot reported it: the owner stopped it
                return "off", "condition stopped"
            pref_id = pref["id"]
        delivery, pid = pref["delivery"], pref["id"]
    else:
        event = CATEGORY.get(cls)
        if event is None:
            return "off", "unknown class"
        delivery, pid = delivery_for(prefs, event, row["bot_id"], event_task(db, key, row["ref"]), defaults[event])
    if delivery != "immediate":
        return delivery, f"pref:{pid}" if pid else None
    # immediate, within limits: the same item once per DEDUP_WINDOW, a few per bot an hour, a cap a day
    base = item_base(key)
    pushed = "route='push' AND route_note LIKE 'pref:%'"
    if db.execute(f"SELECT 1 FROM notify_events WHERE {pushed} AND seq<>? AND routed_at>=? AND (key=? OR key LIKE ?) LIMIT 1",
                  (row["seq"], _iso(stamp - DEDUP_WINDOW), base, base + ":%")).fetchone():
        return "digest", f"pref:{pid}:duplicate"
    per_bot = db.execute(f"SELECT COUNT(*) FROM notify_events WHERE {pushed} AND bot_id IS ? AND routed_at>=?",
                         (row["bot_id"], _iso(stamp - timedelta(hours=1)))).fetchone()[0]
    per_day = db.execute(f"SELECT COUNT(*) FROM notify_events WHERE {pushed} AND routed_at>=?",
                         (_iso(stamp - timedelta(days=1)),)).fetchone()[0]
    if per_bot >= IMMEDIATE_PER_BOT_HOUR or per_day >= IMMEDIATE_PER_DAY:
        return "digest", f"pref:{pid}:rate_limited"
    return "push", f"pref:{pid}"


def _tripwire_burst(db, row, stamp) -> bool:
    """TRIPWIRE_BURST secrets tripwires of one bot within an hour, and no such mail for it in SYSTEMIC_REPEAT."""
    hour = _iso(stamp - timedelta(hours=1))
    count = db.execute("SELECT COUNT(*) FROM notify_events WHERE kind='alert_tripwire' AND bot_id IS ? AND created_at>=? "
                       "AND created_at<=?", (row["bot_id"], hour, _iso(stamp))).fetchone()[0]
    if count < TRIPWIRE_BURST:
        return False
    return not db.execute("SELECT 1 FROM notify_events WHERE route_note='urgent:security' AND bot_id IS ? AND routed_at>=? "
                          "LIMIT 1", (row["bot_id"], _iso(stamp - SYSTEMIC_REPEAT))).fetchone()


def detect_urgent(store: JobStore, stamp: datetime | None = None) -> list[str]:
    """Systemic provider trouble: SYSTEMIC_MIN_BOTS or more bots of one provider failing sign-in (or parked
    on its usage limit) within SYSTEMIC_WINDOW, with no turn of that provider succeeding since the first
    failure. One urgent event per provider and problem per SYSTEMIC_REPEAT, and one "ok again" when a turn of
    that provider succeeds. Returns the keys logged."""
    stamp = stamp or now()
    since = (stamp - SYSTEMIC_WINDOW).isoformat()
    logged: list[str] = []
    with closing(store._connect()) as db:
        try:
            state = json.loads(store.get_meta(SYSTEMIC_KEY) or "{}")
        except ValueError:
            state = {}
        state = state if isinstance(state, dict) else {}
        bad = {}
        for problem, where in (("login", "(status='needs_login' OR failure_kind='auth')"),
                               ("usage", "failure_kind='usage_limit'")):
            for row in db.execute(f"SELECT provider, COUNT(DISTINCT bot_id) n, MIN(finished_at) first FROM jobs "
                                  f"WHERE bot_id IS NOT NULL AND finished_at>=? AND {where} GROUP BY provider", (since,)):
                bad[(row["provider"], problem)] = (row["n"], row["first"])
        for (provider, problem), (count, first) in bad.items():
            ok = db.execute("SELECT 1 FROM jobs WHERE provider=? AND status='succeeded' AND finished_at>? LIMIT 1",
                            (provider, first)).fetchone()
            name = f"{provider}:{problem}"
            entry = state.get(name) if isinstance(state.get(name), dict) else None
            if count < SYSTEMIC_MIN_BOTS or ok:
                continue
            last = entry.get("mailed_at") if entry else None
            if entry and entry.get("open") and last and last > _iso(stamp - SYSTEMIC_REPEAT):
                continue  # still the same trouble, mailed recently: wait for SYSTEMIC_REPEAT
            if entry and entry.get("open") and entry.get("mailed", True) and entry.get("reminders", 0) >= SYSTEMIC_REMINDERS:
                continue  # reminded enough: quiet until it is fixed
            if not (entry and entry.get("open")) and last and last > _iso(stamp - SYSTEMIC_REPEAT):
                # the same trouble again within the repeat window: tracked, not mailed (nor its recovery)
                state[name] = {**entry, "open": True, "since": first, "mailed": False}
                continue
            key = f"sys:{name}:{_iso(stamp)}"
            kind = _code(f"{provider}_{'login_failing' if problem == 'login' else 'usage_limit'}_many_bots")
            any_bot = db.execute("SELECT bot_id FROM jobs WHERE provider=? AND finished_at>=? AND bot_id IS NOT NULL "
                                 "ORDER BY finished_at DESC LIMIT 1", (provider, since)).fetchone()
            db.execute("INSERT OR IGNORE INTO notify_events (key, cls, bot_id, ref, kind, created_at) VALUES (?,?,?,?,?,?)",
                       (key, "needs_you", any_bot[0] if any_bot else None, None, kind, _iso(stamp)))
            ongoing = bool(entry and entry.get("open") and entry.get("mailed", True) and entry.get("mailed_at"))
            since_first = entry.get("since") if ongoing and entry.get("since") else first
            state[name] = {"open": True, "mailed_at": _iso(stamp), "since": since_first, "mailed": True,
                           "reminders": (entry.get("reminders", 0) + 1) if ongoing else 0}
            logged.append(key)
        for name, entry in list(state.items()):
            if not isinstance(entry, dict) or not entry.get("open"):
                continue
            provider, problem = name.split(":", 1)
            ok = db.execute("SELECT bot_id FROM jobs WHERE provider=? AND status='succeeded' AND finished_at>? LIMIT 1",
                            (provider, entry.get("since") or since)).fetchone()
            if not ok:
                # still down with the bots parked (no new failures): a reminder after SYSTEMIC_REPEAT, at most
                # SYSTEMIC_REMINDERS times, then quiet until it is fixed
                last = entry.get("mailed_at")
                if (name not in {f"{p}:{q}" for p, q in bad} and entry.get("mailed", True) and last
                        and last <= _iso(stamp - SYSTEMIC_REPEAT) and entry.get("reminders", 0) < SYSTEMIC_REMINDERS):
                    key = f"sys:{name}:still:{_iso(stamp)}"
                    db.execute("INSERT OR IGNORE INTO notify_events (key, cls, bot_id, ref, kind, created_at) "
                               "VALUES (?,?,?,?,?,?)", (key, "needs_you", None, None, _code(
                                   f"{provider}_{'login_failing' if problem == 'login' else 'usage_limit'}_many_bots"),
                                   _iso(stamp)))
                    state[name] = {**entry, "mailed_at": _iso(stamp), "reminders": entry.get("reminders", 0) + 1}
                    logged.append(key)
                continue
            state[name] = {**entry, "open": False}
            if entry.get("mailed", True) and entry.get("mailed_at"):
                key = f"sys:{name}:ok:{_iso(stamp)}"
                db.execute("INSERT OR IGNORE INTO notify_events (key, cls, bot_id, ref, kind, created_at) VALUES (?,?,?,?,?,?)",
                           (key, "needs_you", ok[0], None, _code(f"{provider}_{problem}_ok_again"), _iso(stamp)))
                logged.append(key)
    store.set_meta(SYSTEMIC_KEY, json.dumps(state))
    return logged


def _code(text: str) -> str:
    """A Worker kind code: lowercase letters and underscores, at most 32."""
    code = re.sub(r"[^a-z_]+", "_", text.lower()).strip("_")[:32].rstrip("_")
    return code if code and code[0].isalpha() else "other"


# ---- the daily digest ---------------------------------------------------------------------------------

NOUNS = {  # needs-you item (kind, state) -> (singular, plural); at most 19 characters so a count fits in 32
    ("question", "open"): ("open_question", "open_questions"),
    ("approval", "pending"): ("approval_waiting", "approvals_waiting"),
    ("approval", "expired"): ("expired_approval", "expired_approvals"),
    ("approval_batch", "pending"): ("approval_batch", "approval_batches"),  # 0.12.72: one item per batch
    ("laptop", "pending"): ("approval_waiting", "approvals_waiting"),  # 1.1.21: a laptop request (answered in chat)
    ("assignment", "waiting_on_user"): ("task_waiting_on_you", "tasks_waiting_on_you"),
    ("assignment", "waiting_on_bot"): ("task_on_another_bot", "tasks_on_other_bots"),
    ("assignment", "blocked"): ("blocked_task", "blocked_tasks"),
    ("assignment", "stalled"): ("stalled_task", "stalled_tasks"),
    ("assignment", "overdue"): ("overdue_task", "overdue_tasks"),
    ("assignment", "dropped_by_bot"): ("dropped_task", "dropped_tasks"),
    ("repeat", "failing"): ("repeated_failure", "repeated_failures"),
    ("usage_limit", "parked"): ("usage_limit_hold", "usage_limit_holds"),
    ("budget", "held"): ("budget_hold", "budget_holds"),
    ("auto_cap", "held"): ("auto_continue_cap", "auto_continue_caps"),
    ("watcher", "paused"): ("paused_watcher", "paused_watchers"),
    ("alert", "tripwire"): ("blocked_secret_read", "blocked_secret_reads"),
    ("alert", "refused"): ("refused_action", "refused_actions"),
}
FAILED_NOUN = ("failed_turn", "failed_turns")
DONE_NOUN = ("finished_turn", "finished_turns")
RESOLVED_NOUN = ("resolved_already", "resolved_already")
ORDER = [*NOUNS.values(), FAILED_NOUN, DONE_NOUN, RESOLVED_NOUN]


def _ref(item: dict) -> str | None:
    for key in ("job_id",):  # the payload carries job ids, nothing else
        value = item.get(key)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,40}", value):
            return value
    return None


def digest_lines(store: JobStore, settings: dict, since: datetime, stamp: datetime | None = None,
                 after_seq: int | None = None, upto_seq: int | None = None) -> list[dict]:
    """The digest as lines {bot_id, kind, ref, count}: open Needs-you items now (minus those a preference
    turned off), turns that failed since *since* (once per job), finished turns if the owner wants them, and
    how many items since *since* were resolved before the digest (a count). Empty: nothing to report."""
    from . import needs_you  # needs_you imports store and others; late to keep this module light

    stamp = stamp or now()
    defaults = _defaults(settings)
    items = needs_you.needs_you(store)
    open_ids = {item["id"] for item in items}
    groups: dict[tuple[str, tuple[str, str]], dict] = {}

    def add(bot_id, noun, ref, item_key):
        group = groups.setdefault((bot_id or "", noun), {"keys": set(), "ref": None})
        group["keys"].add(item_key)
        group["ref"] = group["ref"] or ref

    with closing(store._connect()) as db:
        prefs = db.execute("SELECT * FROM notify_prefs WHERE removed_at IS NULL").fetchall()
        seen_jobs: set[str] = set()
        routed = {row["key"]: (row["route"], row["seq"]) for row in db.execute(
            "SELECT key, route, seq FROM notify_events WHERE created_at>=?", (_iso(stamp - timedelta(days=14)),))}
        for item in items:
            route, seq = routed.get(item["id"], ("", 0))
            if route is None or route == "off":
                continue  # not decided yet (the next digest has it), or turned off when it happened
            if route in ("push", "sent") and (after_seq is None or seq > after_seq):
                continue  # already mailed since the last digest; still open by the next one, it is listed then
            noun = NOUNS.get((item["kind"], item["state"]))
            if item["kind"] == "job" or item["kind"] == "unattended":
                noun = FAILED_NOUN
            if noun is None:
                continue
            delivery, _ = delivery_for(prefs, "needs_you" if noun is not FAILED_NOUN else "failed", item.get("bot_id"),
                                       event_task(db, item["id"], item.get("job_id")),
                                       defaults["needs_you" if noun is not FAILED_NOUN else "failed"])
            if delivery == "off":
                continue
            key = item["id"]
            if noun is FAILED_NOUN and item.get("job_id"):
                seen_jobs.add(item["job_id"])
                key = f"job:{item['job_id']}"  # one failed job counts once, however many items name it
            add(item.get("bot_id"), noun, _ref(item), key)
        if after_seq is not None and upto_seq is not None:
            # by sequence: an event logged while this digest is built is in the next one, never in neither
            # (no age cap: after a long stop the first digest sums up all of it, grouped and capped in lines)
            window = db.execute("SELECT key, cls, bot_id, ref, route, route_note FROM notify_events WHERE seq>? AND seq<=? "
                                "AND key NOT LIKE 'dg:%' AND key NOT LIKE 'sys:%'", (after_seq, upto_seq)).fetchall()
        else:
            window = db.execute("SELECT key, cls, bot_id, ref, route, route_note FROM notify_events WHERE created_at>=? AND created_at<=? "
                                "AND key NOT LIKE 'dg:%' AND key NOT LIKE 'sys:%'",
                                (_iso(since), _iso(stamp))).fetchall()
        resolved: dict[str, set[str]] = {}
        for row in window:
            # what was routed to the digest; mailed at once (push) or off it is not repeated here
            if row["route"] != "digest":
                continue
            if (row["route_note"] or "").endswith(":duplicate"):
                continue  # the same item, already mailed at once
            if row["cls"] == "failed" and row["ref"] and row["ref"] not in seen_jobs:
                seen_jobs.add(row["ref"])
                add(row["bot_id"], FAILED_NOUN, row["ref"], f"job:{row['ref']}")
            elif row["cls"] == "done":
                add(row["bot_id"], DONE_NOUN, row["ref"] if row["ref"] and not row["key"].startswith("a:") else None,
                    item_base(row["key"]))
            elif row["key"].startswith("c:"):
                add(row["bot_id"], ("condition_reported", "conditions_reported"), None, row["key"])
            elif row["cls"] == "needs_you" and row["key"] not in open_ids and not (row["route_note"] or "").endswith(":duplicate"):
                resolved.setdefault(row["bot_id"] or "", set()).add(item_base(row["key"]))
    if not groups:
        # nothing to act on (no open item, failure, finished work or condition): no mail. Items that came and
        # were resolved before the digest are shown only as a count next to something worth sending.
        return []
    for bot_id, keys in resolved.items():
        groups[(bot_id, RESOLVED_NOUN)] = {"keys": keys, "ref": None}
    rank = {noun: index for index, noun in enumerate(ORDER)}
    lines = []
    for (bot_id, noun), group in sorted(groups.items(), key=lambda kv: (kv[0][0], rank.get(kv[0][1], 99))):
        count = len(group["keys"])
        lines.append({"bot_id": bot_id or None, "kind": _code(f"{spell(count)}_{noun[0] if count == 1 else noun[1]}"),
                      "ref": group["ref"], "count": count})
    if len(lines) > DIGEST_MAX_LINES:
        rest = sum(line["count"] for line in lines[DIGEST_MAX_LINES - 1:])
        lines = lines[:DIGEST_MAX_LINES - 1] + [{"bot_id": None, "kind": _code(f"{spell(rest)}_more_in_bot_office"),
                                                  "ref": None, "count": rest}]
    return lines


def default_tz() -> str:
    """BOT_OFFICE_TZ when it is a valid zone, else America/New_York (the zone Bot Office's cron, budgets and
    context already use)."""
    import os

    value = (os.environ.get("BOT_OFFICE_TZ") or "").strip()
    try:
        ZoneInfo(value)
        return value
    except (ZoneInfoNotFoundError, ValueError):
        return "America/New_York"


def local_tz(settings: dict) -> ZoneInfo:
    try:
        return ZoneInfo(settings.get("timezone") or default_tz())
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("America/New_York")


def digest_due(store: JobStore, settings: dict, stamp: datetime | None = None) -> bool:
    """At or after the digest hour in the owner's time zone, and not built yet on that local day."""
    if not settings.get("digest", True):
        return False
    local = (stamp or now()).astimezone(local_tz(settings))
    if local.hour < int(settings.get("digest_hour", 8)):
        return False
    return _last_digest(store).get("day") != local.date().isoformat()


def _last_digest(store: JobStore) -> dict:
    try:
        last = json.loads(store.get_meta(DIGEST_KEY) or "{}")
    except ValueError:
        last = {}
    return last if isinstance(last, dict) else {}


def build_digest(store: JobStore, settings: dict, stamp: datetime | None = None, *, force: bool = False) -> int:
    """Write today's digest as synthetic events (contiguous, pushed in one batch: build_batch never splits
    them, so the Worker sends one mail) and log the send. Marks the local day done even when there is
    nothing to report. Returns the number of lines (0: none)."""
    with _lock:
        return _build_digest(store, settings, stamp or now(), force)


def _build_digest(store: JobStore, settings: dict, stamp: datetime, force: bool) -> int:
    if not force and not digest_due(store, settings, stamp):
        return 0
    from . import notify  # late: notify imports this module

    notify.record_needs_you(store)  # time-driven items (overdue) are logged first, so they are routed like the rest
    route_all(store, settings, stamp)  # nothing still undecided may fall behind the window it moves past
    last = _last_digest(store)
    try:
        since = datetime.fromisoformat(last["at"]) if last.get("at") else stamp - timedelta(days=1)
    except (TypeError, ValueError):
        since = stamp - timedelta(days=1)
    since = max(since, stamp - DIGEST_MAX_AGE)
    with closing(store._connect()) as db:
        top = db.execute("SELECT COALESCE(MIN(seq) - 1, (SELECT COALESCE(MAX(seq), 0) FROM notify_events)) "
                         "FROM notify_events WHERE route IS NULL").fetchone()[0]
    after = last.get("seq") if isinstance(last.get("seq"), int) and not isinstance(last.get("seq"), bool) else None
    lines = digest_lines(store, settings, since, stamp, after, top if after is not None else None)
    day = stamp.astimezone(local_tz(settings)).date().isoformat()
    with closing(store._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            for index, line in enumerate(lines):
                db.execute("INSERT INTO notify_events (key, cls, bot_id, ref, kind, created_at, route, route_note, "
                           "routed_at) VALUES (?,?,?,?,?,?,?,?,?)",
                           (f"dg:{stamp.isoformat()}:{index}", "needs_you", line["bot_id"] or "bot-office", line["ref"],
                            line["kind"], _iso(stamp), "push", "digest", _iso(stamp)))
            if lines:
                db.execute("INSERT INTO notify_sends (at, kind, lines, detail) VALUES (?,?,?,?)",
                           (_iso(stamp), "digest", len(lines), json.dumps(
                               {"items": sum(line["count"] for line in lines), "forced": force, "day": day})))
            db.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (DIGEST_KEY, json.dumps({"day": day, "at": stamp.isoformat(), "lines": len(lines), "seq": top})))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
    return len(lines)


def start_digest_clock(db: sqlite3.Connection) -> None:
    """A new install or an upgrade from before 0.12.50: the first digest is the next one at the digest hour,
    covering from now (not one at once, the moment the service starts after the hour)."""
    row = db.execute("SELECT value FROM meta WHERE key='notify-email'").fetchone()
    try:
        stored = json.loads(row[0]) if row else {}
    except ValueError:
        stored = {}
    stored = stored if isinstance(stored, dict) else {}
    tz = local_tz(stored)
    stamp = now()
    local = stamp.astimezone(tz)
    hour = stored.get("digest_hour") if isinstance(stored.get("digest_hour"), int) else 8
    # past today's digest hour: the first digest is tomorrow's; before it: today's still goes out
    day = local.date() if local.hour >= hour else local.date() - timedelta(days=1)
    # from what the Worker already took (an earlier version mailed it); an unacknowledged backlog is digested
    cursor = db.execute("SELECT value FROM meta WHERE key='notify-cursor'").fetchone()
    try:
        top = max(0, int(cursor[0])) if cursor else 0
    except ValueError:
        top = 0
    db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (DIGEST_KEY, json.dumps(
        {"day": day.isoformat(), "at": stamp.isoformat(), "lines": 0, "baseline": True, "seq": top})))


def mail_class(cls: str, kind: str, route_note: str | None) -> tuple[str, str]:
    """(class, kind) as the Worker sees an event: an immediate preference mail of a failed or finished turn
    travels as needs_you, so every immediate notice is one stream the Worker merges (10 minutes apart)."""
    if cls in ("failed", "done") and (route_note or "").startswith("pref:"):
        return "needs_you", _code(("turn_failed_" + (kind or "other")) if cls == "failed" else
                                  ("task_done" if kind == "assignment_done" else "turn_done"))
    return cls, kind


def log_pushed(store: JobStore, rows: list[sqlite3.Row], stamp: datetime | None = None) -> None:
    """One send-log row per kind of mail the Worker just acknowledged (urgent, preference); digests are
    logged when built."""
    kinds: dict[str, int] = {}
    for row in rows:
        note = row["route_note"] or ""
        if note == "digest":
            continue
        kind = "urgent" if note.startswith("urgent") else "immediate" if note.startswith("pref:") else "other"
        kinds[kind] = kinds.get(kind, 0) + 1
    if not kinds:
        return
    with closing(store._connect()) as db:
        for kind, count in kinds.items():
            db.execute("INSERT INTO notify_sends (at, kind, lines, detail) VALUES (?,?,?,?)",
                       (_iso(stamp or now()), kind, count, ""))


def digest_floor(db: sqlite3.Connection) -> int:
    """The sequence the last digest covered: rows routed to the digest above it are still owed to one."""
    row = db.execute("SELECT value FROM meta WHERE key=?", (DIGEST_KEY,)).fetchone()
    try:
        seq = json.loads(row[0]).get("seq") if row else None
    except (ValueError, AttributeError):
        seq = None
    return seq if isinstance(seq, int) and not isinstance(seq, bool) else 0


def recent_sends(store: JobStore, limit: int = 20) -> list[dict]:
    with closing(store._connect()) as db:
        return [dict(row) for row in db.execute("SELECT at, kind, lines, detail FROM notify_sends ORDER BY id DESC LIMIT ?",
                                                (limit,))]

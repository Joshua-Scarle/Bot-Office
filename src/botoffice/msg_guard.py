"""0.12.77 bot-to-bot message safeguards (they replace the fixed 3-hop cap; the owner, Dec 1 2026: "not
strictly limit messages ... smarter safe guards to not impede on work but still prevent huge runaway usage").

Checked inside the send transaction (store.enqueue_agent_message), model-free, for every bot-to-bot path
(bot-msg, desk message, the message-agent API, team_message/team_ask). An *exchange* is a bot pair, either
direction.

* Loop detection (held). Messages are compared as a template (numbers, hex/uuid ids and paths taken out)
  plus that data: a message whose numbers, ids or paths differ carries new data and is never a repeat, so
  templated results ("Job 12 finished", "Job 13 finished") pass. Held:
  - an echo: the message repeats the other bot's recent message and at least *repeats* recent messages of
    the pair in all;
  - the sender's own last *same_repeats* messages to this bot are all repeats of it (same direction);
  - circulating text: it repeats *circulate* or more of the sender's recent messages to or from any bot,
    at least one received, across two or more other bots (a loop through 3+ bots; a broadcast of one
    announcement to many bots is never "received", so it passes);
  - an acknowledgement-only message ("thanks", "ok", "got it", "👍") answering an acknowledgement-only
    message. Only pure thanks/acknowledgement tokens count; any other word (confirm, update, do, yes, no...),
    a question, a number, a path or a link is content.
* Usage budget: messages per pair, messages per sender, turns the sender's messages woke and tokens those
  turns used for the pair (from jobs.usage_json) over a rolling window, plus the message's hop in its thread
  (hops are stored; this catches a slow or reworded loop). Past the soft line the message goes through with a
  warning in the sender's reply; past the hard line it is held.
* Escalation: an exchange that is held or crosses the soft line gets ONE Needs-you item (its id carries the
  state, so a warning that becomes a hold replaces it). A held item notifies; a warning shows without
  notifying. The owner can Dismiss it (hidden until the exchange gets worse or a new episode starts; nothing
  is lifted) or "Allow this exchange" (owner only, the same ``auth`` as the approval routes plus an owner-role
  check for remote sessions): for *allow_hours* the loop and acknowledgement holds are skipped and every
  hard line is *allow_factor* times higher; warnings are still recorded (the item stays hidden while allowed
  unless the exchange is held again).

A held message is not delivered: the sender gets a 429 with the reason (and a "not sent" line in its chat, at
most once a minute per pair). A held attempt counts in the 10 s pair spacing like a delivered message.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from difflib import SequenceMatcher

from .usage import tokens as usage_tokens


@dataclass(frozen=True)
class Limits:
    window_minutes: int = 60          # rolling budget window
    pair_soft: int = 30               # messages per pair (both directions) per window: warn
    pair_hard: int = 80               # ... hold
    sender_soft: int = 40             # messages per sender (to any bot) per window: warn
    sender_hard: int = 120            # ... hold
    turns_soft: int = 25              # turns the sender's messages woke per window: warn
    turns_hard: int = 60              # ... hold
    tokens_soft: int = 3_000_000      # tokens the pair's woken turns used per window: warn
    tokens_hard: int = 10_000_000     # ... hold
    thread_soft: int = 30             # the message's hop (a round trip: an answer takes its ask's hop) in one thread: warn
    thread_hard: int = 60             # ... hold
    loop_minutes: int = 30            # how far back loop detection looks
    similarity: float = 0.9           # normalised-template ratio counted as "near-identical"
    repeats: int = 2                  # repeats in the pair (one from the other bot) that make an echo loop
    same_repeats: int = 4             # the sender's own consecutive repeats to one bot that make a loop
    circulate: int = 3                # repeats among the sender's messages with any bot (3+ bot loop)
    allow_hours: float = 6.0          # how long the owner's "allow this exchange" lasts
    allow_factor: int = 3             # while allowed, every hard line is this many times higher


DEFAULT = Limits()
LOOP_RECENT = 8                       # recent pair messages compared
SENDER_RECENT = 20                    # recent messages to or from the sender (any bot) compared
COMPARE_CHARS = 1500                  # similarity looks at this much normalised text
ITEM_DAYS = 1                         # a Needs-you item stays this long after the exchange's last check
NOTICE_SECONDS = 60                   # one "not sent" chat line per pair per minute

# pure thanks/acknowledgement tokens (and a few common non-English ones); phrases first, then single words
ACK_PHRASES = ("thank you", "got it", "youre welcome", "you re welcome", "no problem", "no worries",
               "sounds good", "copy that", "much appreciated", "all good", "de nada", "vielen dank",
               "merci beaucoup", "muchas gracias", "danke schön", "danke schon")
ACK_WORDS = frozenset(["thanks", "thx", "ty", "tysm", "ok", "okay", "k", "kk", "noted", "ack", "acked",
                       "acknowledged", "understood", "roger", "cheers", "received", "appreciated", "great",
                       "perfect", "cool", "nice", "awesome", "welcome", "np", "anytime", "likewise", "again",
                       "too", "very", "much", "so", "lots", "a", "lot", "gracias", "merci", "danke", "grazie",
                       "obrigado", "obrigada", "prego"])
ACK_MARKS = frozenset("👍🙏✅👌🙌️")
_ACK_PHRASE = re.compile(r"\b(?:" + "|".join(map(re.escape, ACK_PHRASES)) + r")\b")
_NEW_CONTENT = re.compile(r"[?\d/\\`=<>@#]|https?:|\w+\.\w{1,5}\b")
# the data in a message: paths and links, uuids, hex ids (with a digit), numbers
_DATA = re.compile(r"\S*[/\\]\S+|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
                   r"|\b(?=[0-9a-f]*\d)[0-9a-f]{6,}\b|\d+(?:[.,:]\d+)*", re.IGNORECASE)


class MessageHeld(ValueError):
    """The safeguards held this message (not delivered). The hold is already recorded."""


@dataclass
class Verdict:
    held: str | None = None
    warning: str | None = None


def normalise(text: str) -> str:
    text = re.sub(r"[^\w\s]", " ", text.lower())
    return " ".join(text.split())[:COMPARE_CHARS]


def shape(text: str) -> tuple[str, tuple[str, ...]]:
    """(template, data): the normalised text with numbers, ids and paths replaced, and those values."""
    data = tuple(match.lower().rstrip(".,;:!)") for match in _DATA.findall(text))
    return normalise(_DATA.sub(" _ ", text)), data


def is_ack(text: str) -> bool:
    """Acknowledgement only: short, no question, number, path or link, only thanks/acknowledgement tokens."""
    raw = text.strip()
    if not raw or len(raw) > 80 or _NEW_CONTENT.search(raw):
        return False
    words = _ACK_PHRASE.sub(" ", normalise(raw.replace("'", "").replace("’", ""))).split()
    rest = [ch for ch in raw if not (ch.isalnum() or ch.isspace() or ch in ".,!'’-:;()")]
    return len(raw.split()) <= 10 and bool(normalise(raw) or rest) and all(word in ACK_WORDS for word in words) \
        and all(ch in ACK_MARKS for ch in rest)


# usage fixes (item 5): FYI-only messages. Explicitly marked FYI / no action, with no question, no request or problem
# word and no data (number, id, path, link, code): those go to the bot's next turn as context instead of waking it
_STATUS_LINE = re.compile(r"^\s*BOT-OFFICE-STATUS:.*$", re.MULTILINE | re.IGNORECASE)
_FYI_START = re.compile(r"^\W*(?:fyi|for your information|heads[- ]up|just so you know|for the record)\b", re.IGNORECASE)
_NO_ACTION = re.compile(
    r"\b(?:no (?:action|reply|response|answer)s? (?:is )?(?:needed|required|necessary)"
    r"|no need to (?:reply|respond|answer|act)"
    r"|nothing(?:'s| is)? (?:left |else |more )?(?:for (?:me|you) )?to (?:do|act on)(?: for (?:me|you))?"
    r"|nothing(?:'s| is)? (?:left|else|more) for (?:me|you)|nothing for (?:me|you))\b", re.IGNORECASE)
_REQUEST = re.compile(
    r"\b(?:please|pls|plz|can you|could you|would you|will you|can u|needs? you|you (?:should|must|need|have to)"
    r"|make sure|let me know|lmk|tell me|send me|ask|check|review|approve|decide|confirm|urgent|asap"
    r"|block(?:ed|er|ing)?|todo|action item|must|should|wait(?:ing)? (?:on|for) you|errors?|fail(?:ed|ing|ure)?"
    r"|broken?|bugs?|issues?|problems?|wrong|help|instead|but|however|except|unless)\b", re.IGNORECASE)
# an outcome or verdict is news the receiver may act on, so a message naming one is never queued as context
_OUTCOME = re.compile(
    r"\b(?:done|finished|ready|approved|rejected|declined|merged|deployed|shipped|complete|completed|failed|blocked"
    r"|fixed|live)\b", re.IGNORECASE)
CONTEXT_MAX_CHARS = 400
ASK_WAIT_HOURS = 24  # how long an unanswered question of a bot to another counts as waiting on it


def is_context_only(text: str) -> bool:
    """Usage fixes: a bot-to-bot message (or reply) that needs no turn of its own: acknowledgement/thanks only
    (``is_ack``), or explicitly FYI / no action needed with no question, request or problem word and no data.
    Conservative: anything else wakes the bot as before."""
    raw = _STATUS_LINE.sub("", text.replace("’", "'")).strip()
    if not raw:
        return False
    if is_ack(raw):
        return True
    if len(raw) > CONTEXT_MAX_CHARS or "?" in raw or _NEW_CONTENT.search(raw):
        return False
    if not (_FYI_START.search(raw) or _NO_ACTION.search(raw)):
        return False
    rest = _NO_ACTION.sub(" ", raw)
    return not (_REQUEST.search(rest) or _OUTCOME.search(rest))


def is_empty_reply(text: str) -> bool:
    """A reply with nothing in it but the status line (the quiet "nothing new" answer) or the "(no reply)" stand-in."""
    raw = _STATUS_LINE.sub("", (text or "").replace("’", "'")).strip()
    return not raw or raw == "(no reply)"


def is_ask(text: str) -> bool:
    """A question or a request (not an acknowledgement or FYI): its answer is something the asker waits for."""
    raw = _STATUS_LINE.sub("", text.replace("’", "'")).strip()
    return bool(raw) and not is_context_only(raw) and ("?" in raw or _REQUEST.search(raw) is not None)


def waits_on(db: sqlite3.Connection, target: str, sender: str, stamp: datetime) -> str | None:
    """Usage fixes: why *target* is waiting on *sender* (None: it is not), so a message from *sender* must wake
    it even if it reads like an acknowledgement or FYI: an open task of *target* that sent *sender* a message,
    or a question or request *target* sent *sender* in the last ASK_WAIT_HOURS that *sender* has not answered
    yet (no later message back, and no finished turn of its own that answered it)."""
    from .domain import CLOSED_STATUSES

    closed = ",".join("?" for _ in CLOSED_STATUSES)
    with_task = db.execute(
        "SELECT 1 FROM agent_messages m JOIN agent_message_origin o ON o.message_id=m.id "
        "JOIN jobs j ON j.id=o.origin_job JOIN assignments a ON a.id=j.assignment_id "
        f"WHERE m.from_bot=? AND m.to_bot=? AND a.status NOT IN ({closed}) LIMIT 1",
        (target, sender, *CLOSED_STATUSES)).fetchone()
    if with_task is not None:
        return "an open task waits on this bot"
    since = (stamp - timedelta(hours=ASK_WAIT_HOURS)).isoformat()
    for row in db.execute("SELECT m.body, m.created_at, j.status FROM agent_messages m LEFT JOIN jobs j ON j.id=m.job_id "
                          "WHERE m.from_bot=? AND m.to_bot=? AND m.created_at>? ORDER BY m.created_at DESC LIMIT 5",
                          (target, sender, since)).fetchall():
        if not is_ask(row["body"]):
            continue
        if row["status"] in ("succeeded", "failed", "incomplete", "cancelled"):
            continue  # a turn of its own answered it (that reply wakes through wake_for_replies)
        if db.execute("SELECT 1 FROM agent_messages WHERE from_bot=? AND to_bot=? AND created_at>? LIMIT 1",
                      (sender, target, row["created_at"])).fetchone() is None:
            return "it asked this bot something not answered yet"
    return None


def similar(a: str, b: str, threshold: float) -> bool:
    if not a or not b:
        return a == b
    if min(len(a), len(b)) / max(len(a), len(b)) < threshold:
        return False
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    return matcher.real_quick_ratio() >= threshold and matcher.quick_ratio() >= threshold \
        and matcher.ratio() >= threshold


def repeats(mine: tuple[str, tuple[str, ...]], other: str, threshold: float) -> bool:
    """*other* repeats *mine*: the same data (numbers, ids, paths) and a near-identical template."""
    theirs = shape(other)
    return mine[1] == theirs[1] and similar(mine[0], theirs[0], threshold)


def pair_key(a: str, b: str) -> str:
    return ":".join(sorted((str(a), str(b))))


def init(db: sqlite3.Connection) -> None:
    """Store migration (JobStore.initialize): the per-exchange hold/warning state."""
    db.execute("CREATE TABLE IF NOT EXISTS message_holds (pair TEXT PRIMARY KEY, bot_a TEXT NOT NULL, "
               "bot_b TEXT NOT NULL, state TEXT NOT NULL, reason TEXT, held INTEGER NOT NULL DEFAULT 0, "
               "messages INTEGER NOT NULL DEFAULT 0, since TEXT NOT NULL, last_at TEXT NOT NULL, "
               "allowed_until TEXT, allowed_by TEXT)")
    have = {row[1] for row in db.execute("PRAGMA table_info(message_holds)")}
    for name in ("dismissed", "held_from", "held_at"):  # dismissed: "<state>|<since>" the owner dismissed
        if name not in have:
            db.execute(f"ALTER TABLE message_holds ADD COLUMN {name} TEXT")


def _allowed(row: sqlite3.Row | None, stamp: datetime) -> bool:
    return bool(row and row["allowed_until"] and datetime.fromisoformat(row["allowed_until"]) > stamp)


def _loop(db: sqlite3.Connection, sender: str, target: str, text: str, stamp: datetime,
          limits: Limits) -> str | None:
    since = (stamp - timedelta(minutes=limits.loop_minutes)).isoformat()
    recent = db.execute("SELECT from_bot, to_bot, body FROM agent_messages WHERE ((from_bot=? AND to_bot=?) OR "
                        "(from_bot=? AND to_bot=?)) AND created_at>=? ORDER BY created_at DESC LIMIT ?",
                        (sender, target, target, sender, since, LOOP_RECENT)).fetchall()
    if recent and is_ack(text) and recent[0]["from_bot"] == target and is_ack(recent[0]["body"]):
        return ("acknowledgement ping-pong: this only acknowledges an acknowledgement, so it was not sent. "
                "Nothing needs answering; carry on with your work")
    mine = shape(text)
    same = [repeats(mine, row["body"], limits.similarity) for row in recent]
    echo = any(hit and row["from_bot"] == target for hit, row in zip(same, recent, strict=True))
    if echo and sum(same) >= limits.repeats:
        return (f"message loop: this repeats {sum(same)} recent messages in this exchange almost word for word, "
                "so it was not sent. Change approach, add what is new, or ask the owner")
    run = 0
    for hit, row in zip(same, recent, strict=True):
        if row["from_bot"] != sender:
            continue
        if not hit:
            break
        run += 1
    if run >= limits.same_repeats:
        return (f"message loop: your last {run} messages to this bot said the same thing, so it was not sent. "
                "Change approach, add what is new, or ask the owner")
    around = db.execute("SELECT from_bot, to_bot, body FROM agent_messages WHERE (from_bot=? OR to_bot=?) "
                        "AND created_at>=? ORDER BY created_at DESC LIMIT ?",
                        (sender, sender, since, SENDER_RECENT)).fetchall()
    hits = [row for row in around if repeats(mine, row["body"], limits.similarity)]
    others = {row["to_bot"] if row["from_bot"] == sender else row["from_bot"] for row in hits} | {target}
    if len(hits) >= limits.circulate and any(row["to_bot"] == sender for row in hits) and len(others) >= 2:
        return (f"message loop: this text is going round several bots ({len(hits)} near-identical messages "
                "sent or received by you recently), so it was not sent. Change approach or ask the owner")
    return None


def check(db: sqlite3.Connection, sender: str, target: str, text: str, stamp: datetime,
          limits: Limits = DEFAULT, hop: int = 1) -> Verdict:
    """The verdict for *sender* -> *target* sending *text* (hop *hop* of its thread) now, inside the
    caller's transaction."""
    pair = pair_key(sender, target)
    row = db.execute("SELECT * FROM message_holds WHERE pair=?", (pair,)).fetchone()
    allowed = _allowed(row, stamp)
    if not allowed:
        held = _loop(db, sender, target, text, stamp, limits)
        if held:
            return Verdict(held=held)
    factor = limits.allow_factor if allowed else 1
    # --- usage budget (rolling window; counts include this message) ---
    both = "((from_bot=? AND to_bot=?) OR (from_bot=? AND to_bot=?))"
    args = (sender, target, target, sender)
    since = (stamp - timedelta(minutes=limits.window_minutes)).isoformat()
    window = f"the last {limits.window_minutes} minutes"
    pair_count = db.execute(f"SELECT count(*) FROM agent_messages WHERE {both} AND created_at>=?",
                            (*args, since)).fetchone()[0] + 1
    sender_count = db.execute("SELECT count(*) FROM agent_messages WHERE from_bot=? AND created_at>=?",
                              (sender, since)).fetchone()[0] + 1
    woke = db.execute("SELECT count(*) FROM agent_messages WHERE from_bot=? AND created_at>=? "
                      "AND job_id NOT LIKE 'steer:%'", (sender, since)).fetchone()[0] + 1
    # 1.0.16: an auto-continued inbox turn's continuations (continued_from = the message's turn) are the same
    # exchange's work, so their tokens count too (a continuation sends no message, so the counts above do not move)
    used = sum(usage_tokens(_usage(r[0])) or 0 for r in db.execute(
        "SELECT j.usage_json FROM agent_messages a JOIN jobs j ON (j.id=a.job_id OR (j.continued_from=a.job_id "
        "AND j.source='inbox')) WHERE "
        "((a.from_bot=? AND a.to_bot=?) OR (a.from_bot=? AND a.to_bot=?)) AND a.created_at>=? "
        "AND j.usage_json IS NOT NULL", (*args, since)))
    measures = (
        (pair_count, limits.pair_soft, limits.pair_hard, f"{pair_count} messages between these two bots in {window}"),
        (sender_count, limits.sender_soft, limits.sender_hard, f"{sender_count} messages from you in {window}"),
        (woke, limits.turns_soft, limits.turns_hard, f"{woke} turns woken by your messages in {window}"),
        (used, limits.tokens_soft, limits.tokens_hard, f"{used:,} tokens used by this exchange's turns in {window}"),
        (hop, limits.thread_soft, limits.thread_hard, f"this would be hop {hop} (round trips) of one bot-to-bot thread"),
    )
    for value, _, hard, what in measures:
        if value > hard * factor:
            return Verdict(held=f"runaway usage hold: {what} (hold line {hard * factor:,}), so it was not sent. The "
                                "owner has been asked; carry on without this message or record the work in a task")
    for value, soft, hard, what in measures:
        if value > soft:
            return Verdict(warning=f"usage warning: {what} (warning line {soft:,}, hold at {hard * factor:,}). Keep "
                                   "messages to what moves the work; the owner has been told")
    return Verdict()


def _usage(raw: str | None) -> dict | None:
    try:
        value = json.loads(raw) if raw else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def record(db: sqlite3.Connection, sender: str, target: str, verdict: Verdict, stamp: datetime,
           limits: Limits = DEFAULT) -> None:
    """Note a hold or a warning on the exchange (one Needs-you item per exchange and episode)."""
    if not (verdict.held or verdict.warning):
        return
    pair = pair_key(sender, target)
    a, b = sorted((sender, target))
    row = db.execute("SELECT * FROM message_holds WHERE pair=?", (pair,)).fetchone()
    state = "held" if verdict.held else "warned"
    reason = verdict.held or verdict.warning
    held_from, held_at = (sender, stamp.isoformat()) if verdict.held else (None, None)
    fresh = (row is None or row["state"] == "clear"
             or datetime.fromisoformat(row["last_at"]) < stamp - timedelta(minutes=limits.window_minutes))
    if fresh:
        db.execute("INSERT INTO message_holds (pair,bot_a,bot_b,state,reason,held,messages,since,last_at,held_from,"
                   "held_at) VALUES (?,?,?,?,?,?,1,?,?,?,?) ON CONFLICT(pair) DO UPDATE SET state=excluded.state, "
                   "reason=excluded.reason, held=excluded.held, messages=1, since=excluded.since, "
                   "last_at=excluded.last_at, dismissed=NULL, held_from=excluded.held_from, "
                   "held_at=excluded.held_at", (pair, a, b, state, reason, int(state == "held"), stamp.isoformat(),
                                                stamp.isoformat(), held_from, held_at))
        return
    if row["state"] == "held" and state == "warned":
        state, reason = "held", row["reason"]  # never downgrade an open hold
    db.execute("UPDATE message_holds SET state=?, reason=?, held=held+?, messages=messages+1, last_at=?, "
               "since=CASE WHEN state!=? THEN ? ELSE since END, held_from=coalesce(?, held_from), "
               "held_at=coalesce(?, held_at) WHERE pair=?",
               (state, reason, int(bool(verdict.held)), stamp.isoformat(), state, stamp.isoformat(), held_from,
                held_at, pair))


def held_recently(db: sqlite3.Connection, sender: str, target: str, since: str) -> bool:
    """A held attempt from *sender* to *target* after *since* (it counts in the pair spacing)."""
    return db.execute("SELECT 1 FROM message_holds WHERE pair=? AND held_from=? AND held_at>?",
                      (pair_key(sender, target), sender, since)).fetchone() is not None


def allow(db: sqlite3.Connection, pair: str, stamp: datetime, limits: Limits = DEFAULT,
          by: str = "owner") -> bool:
    """The owner's "allow this exchange": clear the hold, skip loop holds and raise the hard lines a while."""
    until = (stamp + timedelta(hours=limits.allow_hours)).isoformat()
    cursor = db.execute("UPDATE message_holds SET state='clear', allowed_until=?, allowed_by=?, dismissed=NULL "
                        "WHERE pair=?", (until, by, pair))
    return cursor.rowcount > 0


def dismiss(db: sqlite3.Connection, pair: str) -> bool:
    """The owner's Dismiss: hide the item (nothing is lifted). It shows again if the exchange gets worse
    (a warning becomes a hold) or a new episode starts."""
    cursor = db.execute("UPDATE message_holds SET dismissed=state || '|' || since WHERE pair=? AND "
                        "state IN ('held','warned')", (pair,))
    return cursor.rowcount > 0


def items(db: sqlite3.Connection, bots: dict, stamp: datetime) -> list[dict]:
    """Needs-you items: exchanges held or warned in the last day, not dismissed and not allowed since (a
    warning while allowed stays hidden; a hold over the raised lines shows)."""
    out = []
    for row in db.execute("SELECT * FROM message_holds WHERE state IN ('held','warned') AND last_at>=? "
                          "ORDER BY last_at DESC", ((stamp - timedelta(days=ITEM_DAYS)).isoformat(),)):
        a, b = bots.get(row["bot_a"]), bots.get(row["bot_b"])
        held = row["state"] == "held"
        if a is None or b is None or row["dismissed"] == f"{row['state']}|{row['since']}" \
                or (not held and _allowed(row, stamp)):
            continue
        names = f"{a['name']} and {b['name']}"
        ask = (f"Bot messages between {names} were held ({row['held']} not delivered, {row['messages']} flagged): "
               if held else f"Bot messages between {names} crossed the usage warning line ({row['messages']} flagged): ")
        out.append({
            "id": f"mh:{row['pair']}:{row['state']}:{row['since']}", "kind": "message_hold", "state": row["state"],
            "bot_id": row["bot_a"], "bot_name": a["name"], "other_bot_id": row["bot_b"], "other_bot_name": b["name"],
            # a hold notifies; a warning (soft line) only shows
            "notify": held and bool(a["notify"] or b["notify"]), "pair": row["pair"], "held": row["held"],
            "count": row["messages"], "title": "Bot messages held" if held else "Bot message usage warning",
            "ask": ask + (row["reason"] or "")[:240], "at": row["last_at"],
            "actions": ["allow_exchange", "dismiss_exchange"],
        })
    return out

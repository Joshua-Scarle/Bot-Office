"""0.12.77 bot-to-bot message safeguards (they replace the fixed 3-hop cap; the owner, Dec 1 2026: "not
strictly limit messages ... smarter safe guards to not impede on work but still prevent huge runaway usage").

Checked inside the send transaction (store.enqueue_agent_message), model-free, for every bot-to-bot path
(bot-msg, desk message, the message-agent API, team_message/team_ask). An *exchange* is a bot pair, either
direction. Hop numbers are still stored (telemetry), never a limit.

* Loop detection (held): a message near-identical to two or more of the pair's recent messages (normalised
  text similarity), or an acknowledgement-only message ("thanks", "ok", "got it") answering an
  acknowledgement-only message. A message with new content (a question, a number, a path, a link, any word
  that is not an acknowledgement) is never an acknowledgement.
* Usage budget over a rolling window: messages per pair, messages per sender, turns the sender's messages
  woke, and tokens those turns used for the pair (from jobs.usage_json, when the engine reported it). Past
  the soft line the message goes through with a warning in the sender's reply; past the hard line it is held.
* Escalation: an exchange that is held or crosses the soft line gets ONE Needs-you item (its id carries the
  state, so a warning that becomes a hold replaces it). "Allow this exchange" (owner only, master token or
  the owner's own remote session; never a bot's job token or a remote client) lifts every check for that
  pair for *allow_hours*.

A held message is not delivered: the sender gets a 429 with the reason (and a line in its chat).
"""
from __future__ import annotations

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
    loop_minutes: int = 30            # how far back loop detection looks
    similarity: float = 0.9           # normalised-text ratio counted as "near-identical"
    repeats: int = 2                  # near-identical earlier messages that make a loop
    allow_hours: float = 6.0          # how long the owner's "allow this exchange" lasts


DEFAULT = Limits()
LOOP_RECENT = 8                       # recent pair messages compared
COMPARE_CHARS = 1500                  # similarity looks at this much normalised text
ITEM_DAYS = 1                         # a Needs-you item stays this long after the exchange's last check

ACK_WORDS = frozenset(["thanks", "thank", "thx", "ty", "you", "u", "very", "much", "so", "lots", "many", "again", "ok", "okay", "k", "kk", "got", "it", "noted", "ack", "acked", "acknowledged", "understood", "roger", "copy", "that", "great", "perfect", "cool", "nice", "awesome", "sounds", "good", "will", "do", "welcome", "youre", "your", "no", "problem", "np", "anytime", "likewise", "cheers", "received", "appreciated", "appreciate", "the", "all", "sure", "yes", "yep", "yup", "alright", "right", "same", "here", "as", "well", "too", "and", "same", "back", "at", "for", "update", "confirmed", "confirm", "👍", "🙏", "✅", "glad", "help", "helps", "helped", "happy", "to"])
_NEW_CONTENT = re.compile(r"[?\d/\\`=<>@#]|https?:|\w+\.\w{1,5}\b")


class MessageHeld(ValueError):
    """The safeguards held this message (not delivered). The hold is already recorded."""


@dataclass
class Verdict:
    held: str | None = None
    warning: str | None = None


def normalise(text: str) -> str:
    text = re.sub(r"[^\w\s]", " ", text.lower())
    return " ".join(text.split())[:COMPARE_CHARS]


def is_ack(text: str) -> bool:
    """Acknowledgement only: short, no question, number, path or link, every word an acknowledgement word."""
    raw = text.strip()
    if not raw or len(raw) > 80 or _NEW_CONTENT.search(raw):
        return False
    words = normalise(raw.replace("'", "")).split()
    rest = [ch for ch in raw if not (ch.isalnum() or ch.isspace() or ch in ".,!'-:;()")]
    return len(words) <= 10 and all(word in ACK_WORDS for word in words) and all(ch in ACK_WORDS for ch in rest)


def similar(a: str, b: str, threshold: float) -> bool:
    if not a or not b:
        return a == b
    if min(len(a), len(b)) / max(len(a), len(b)) < threshold:
        return False
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    return matcher.real_quick_ratio() >= threshold and matcher.quick_ratio() >= threshold \
        and matcher.ratio() >= threshold


def pair_key(a: str, b: str) -> str:
    return ":".join(sorted((str(a), str(b))))


def ensure(db: sqlite3.Connection) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS message_holds (pair TEXT PRIMARY KEY, bot_a TEXT NOT NULL, "
               "bot_b TEXT NOT NULL, state TEXT NOT NULL, reason TEXT, held INTEGER NOT NULL DEFAULT 0, "
               "messages INTEGER NOT NULL DEFAULT 0, since TEXT NOT NULL, last_at TEXT NOT NULL, "
               "allowed_until TEXT, allowed_by TEXT)")


def _allowed(row: sqlite3.Row | None, stamp: datetime) -> bool:
    return bool(row and row["allowed_until"] and datetime.fromisoformat(row["allowed_until"]) > stamp)


def check(db: sqlite3.Connection, sender: str, target: str, text: str, stamp: datetime,
          limits: Limits = DEFAULT) -> Verdict:
    """The verdict for *sender* -> *target* sending *text* now (inside the caller's transaction)."""
    ensure(db)
    pair = pair_key(sender, target)
    row = db.execute("SELECT * FROM message_holds WHERE pair=?", (pair,)).fetchone()
    if _allowed(row, stamp):
        return Verdict()
    both = "((from_bot=? AND to_bot=?) OR (from_bot=? AND to_bot=?))"
    args = (sender, target, target, sender)
    # --- loop detection ---
    recent = db.execute(f"SELECT from_bot, body FROM agent_messages WHERE {both} AND created_at>=? "
                        "ORDER BY created_at DESC LIMIT ?",
                        (*args, (stamp - timedelta(minutes=limits.loop_minutes)).isoformat(), LOOP_RECENT)).fetchall()
    if recent and is_ack(text) and recent[0]["from_bot"] == target and is_ack(recent[0]["body"]):
        return Verdict(held="acknowledgement ping-pong: this only acknowledges an acknowledgement, so it was not "
                            "sent. Nothing needs answering; carry on with your work")
    mine = normalise(text)
    repeats = sum(1 for item in recent if similar(mine, normalise(item["body"]), limits.similarity))
    if repeats >= limits.repeats:
        return Verdict(held=f"message loop: this repeats {repeats} recent messages in this exchange almost word for "
                            "word, so it was not sent. Change approach, add what is new, or ask the owner")
    # --- usage budget (rolling window; counts include this message) ---
    since = (stamp - timedelta(minutes=limits.window_minutes)).isoformat()
    window = f"the last {limits.window_minutes} minutes"
    pair_count = db.execute(f"SELECT count(*) FROM agent_messages WHERE {both} AND created_at>=?",
                            (*args, since)).fetchone()[0] + 1
    sender_count = db.execute("SELECT count(*) FROM agent_messages WHERE from_bot=? AND created_at>=?",
                              (sender, since)).fetchone()[0] + 1
    woke = db.execute("SELECT count(*) FROM agent_messages WHERE from_bot=? AND created_at>=? "
                      "AND job_id NOT LIKE 'steer:%'", (sender, since)).fetchone()[0] + 1
    used = sum(usage_tokens(_usage(r[0])) or 0 for r in db.execute(
        "SELECT j.usage_json FROM agent_messages a JOIN jobs j ON j.id=a.job_id WHERE "
        "((a.from_bot=? AND a.to_bot=?) OR (a.from_bot=? AND a.to_bot=?)) AND a.created_at>=? "
        "AND j.usage_json IS NOT NULL", (*args, since)))
    measures = (
        (pair_count, limits.pair_soft, limits.pair_hard, f"{pair_count} messages between these two bots in {window}"),
        (sender_count, limits.sender_soft, limits.sender_hard, f"{sender_count} messages from you in {window}"),
        (woke, limits.turns_soft, limits.turns_hard, f"{woke} turns woken by your messages in {window}"),
        (used, limits.tokens_soft, limits.tokens_hard, f"{used:,} tokens used by this exchange's turns in {window}"),
    )
    for value, _, hard, what in measures:
        if value > hard:
            return Verdict(held=f"runaway usage hold: {what} (hold line {hard:,}), so it was not sent. The owner "
                                "has been asked; carry on without this message or record the work in a task")
    for value, soft, hard, what in measures:
        if value > soft:
            return Verdict(warning=f"usage warning: {what} (warning line {soft:,}, hold at {hard:,}). Keep messages "
                                   "to what moves the work; the owner has been told")
    return Verdict()


def _usage(raw: str | None) -> dict | None:
    import json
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
    ensure(db)
    pair = pair_key(sender, target)
    a, b = sorted((sender, target))
    row = db.execute("SELECT * FROM message_holds WHERE pair=?", (pair,)).fetchone()
    state = "held" if verdict.held else "warned"
    reason = verdict.held or verdict.warning
    fresh = (row is None or row["state"] == "clear"
             or datetime.fromisoformat(row["last_at"]) < stamp - timedelta(minutes=limits.window_minutes))
    if fresh:
        db.execute("INSERT INTO message_holds (pair,bot_a,bot_b,state,reason,held,messages,since,last_at) "
                   "VALUES (?,?,?,?,?,?,1,?,?) ON CONFLICT(pair) DO UPDATE SET state=excluded.state, "
                   "reason=excluded.reason, held=excluded.held, messages=1, since=excluded.since, "
                   "last_at=excluded.last_at", (pair, a, b, state, reason, int(state == "held"),
                                                stamp.isoformat(), stamp.isoformat()))
        return
    if row["state"] == "held" and state == "warned":
        state, reason = "held", row["reason"]  # never downgrade an open hold
    db.execute("UPDATE message_holds SET state=?, reason=?, held=held+?, messages=messages+1, last_at=?, "
               "since=CASE WHEN state!=? THEN ? ELSE since END WHERE pair=?",
               (state, reason, int(bool(verdict.held)), stamp.isoformat(), state, stamp.isoformat(), pair))


def allow(db: sqlite3.Connection, pair: str, stamp: datetime, limits: Limits = DEFAULT,
          by: str = "owner") -> bool:
    """The owner's "allow this exchange": clear the hold and lift the checks for the pair for a while."""
    ensure(db)
    until = (stamp + timedelta(hours=limits.allow_hours)).isoformat()
    cursor = db.execute("UPDATE message_holds SET state='clear', allowed_until=?, allowed_by=? WHERE pair=?",
                        (until, by, pair))
    return cursor.rowcount > 0


def items(db: sqlite3.Connection, bots: dict, stamp: datetime) -> list[dict]:
    """Needs-you items: exchanges held or warned in the last day and not allowed since."""
    ensure(db)
    out = []
    for row in db.execute("SELECT * FROM message_holds WHERE state IN ('held','warned') AND last_at>=? "
                          "ORDER BY last_at DESC", ((stamp - timedelta(days=ITEM_DAYS)).isoformat(),)):
        a, b = bots.get(row["bot_a"]), bots.get(row["bot_b"])
        if a is None or b is None:
            continue
        held = row["state"] == "held"
        names = f"{a['name']} and {b['name']}"
        ask = (f"Bot messages between {names} were held ({row['held']} not delivered, {row['messages']} flagged): "
               if held else f"Bot messages between {names} crossed the usage warning line ({row['messages']} flagged): ")
        out.append({
            "id": f"mh:{row['pair']}:{row['state']}:{row['since']}", "kind": "message_hold", "state": row["state"],
            "bot_id": row["bot_a"], "bot_name": a["name"], "other_bot_id": row["bot_b"], "other_bot_name": b["name"],
            "notify": bool(a["notify"] or b["notify"]), "pair": row["pair"], "held": row["held"],
            "count": row["messages"], "title": "Bot messages held" if held else "Bot message usage warning",
            "ask": ask + (row["reason"] or "")[:240], "at": row["last_at"], "actions": ["allow_exchange"],
        })
    return out

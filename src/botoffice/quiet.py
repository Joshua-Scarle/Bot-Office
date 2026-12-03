"""Quiet updates: fewer needless chat updates to the owner (owner request, Dec 3).

A turn the owner did not start (a routine, a wake-up, a watch trigger, another bot's message, an
assignment step the loop queued, a Bot-Office machinery turn) often ends with nothing for the owner:
"W1 and W2 moving", "D69 logged". These rules decide how such a turn's final chat line is posted:

- ``hide``: a status-only reply (only the BOT-OFFICE-STATUS line, ``done`` / ``continue`` / ``not_done``)
  posts no chat line at all (it is stored hidden, like other Bot-Office machinery). The job keeps the
  reply (Activity), and history search still finds the row.
- ``quiet``: a short ``done`` reply that asks nothing and reports no problem is shown in the chat but does
  not count as unread (no badge, no tab-title count). Not a task's closing report (an assignment turn).
- ``fold``: a ``waiting_on_user`` whose reason is the same (whitespace normalised) as the bot's previous
  ask the owner has not answered yet is stored hidden: the earlier ask already says it.
- ``show``: everything else, exactly as before.

Never hidden or quieted: an owner-started turn (a chat/API message of the owner, the owner's Start/Reply
on a task, a turn the owner steered into, and the automatic continuations of the owner's own chat
request, whose final line is the owner's answer); a ``waiting_on_user`` or ``blocked`` line (unless it is
an exact repeat of the open ask); any failure; a reply with an ask card, a pending approval, an open
question, images or files; a reply that asks anything or says it is stuck.

Office-wide off switch, no UI: create the file ``QUIET_UPDATES_OFF`` in the data directory.
"""
from __future__ import annotations

import re
from contextlib import closing
from pathlib import Path

from . import autocontinue

OFF_FILE = "QUIET_UPDATES_OFF"
# a turn of these sources is never started by the owner
NON_OWNER_SOURCES = ("routine", "wakeup", "inbox", "trigger")
MACHINERY_SENDER = "Bot-Office"  # the sender of a chat line Bot-Office posted itself (continuations, steps)
# a "done" reply up to this size (and lines) can be routine progress; anything longer is a report
QUIET_MAX_CHARS = 600
QUIET_MAX_LINES = 8
# words that report a problem or something the owner should look at: such a reply is never quieted
_ATTENTION_RE = re.compile(
    r"\b(?:fail\w*|error\w*|broke\w*|broken|crash\w*|exception|could ?n[o']t|can ?n[o']t|can't|cannot|unable|"
    r"blocked|stuck|urgent|warning|alert|security|leak\w*|revert\w*|rollback|rolled back|lost|missing|denied|"
    r"refused|timed? ?out|outage|down|regress\w*|decision|decide|approv\w*|your (?:call|input|review|ok)|"
    r"heads[- ]up|important|attention|action (?:needed|required)|needs? you|for you)\b",
    re.IGNORECASE)


def enabled(data_dir: Path | str | None) -> bool:
    return not (data_dir and (Path(data_dir) / OFF_FILE).exists())


def owner_started(store, job) -> bool:
    """True when the owner started *job* (or took part in it): those turns post as before."""
    if store.delivered_steers(job.id):
        return True  # the owner steered a message into it
    if job.source in NON_OWNER_SOURCES:
        return False
    if job.auto_kind == "chat" and job.source in ("chat", "api"):
        return True  # an automatic continuation of the owner's own chat request: its final line answers them
    if job.auto_kind:
        return False  # assignment loop, verify, evidence, wake-up turns
    if job.source in ("chat", "api") and job.bot_id:
        line = store.job_message(job.bot_id, job.id)
        if line is not None and line.sender == MACHINERY_SENDER:
            return False
    return True


def routine_progress(text: str, reason: str = "") -> bool:
    """A short ``done`` reply that asks nothing and reports no problem (deterministic, conservative)."""
    text = (text or "").strip()
    if not text or len(text) > QUIET_MAX_CHARS or text.count("\n") >= QUIET_MAX_LINES:
        return False
    own = autocontinue.prose(text)
    if "?" in own or "?" in reason:
        return False
    if autocontinue.needs_user_phrase(text, reason) is not None:
        return False
    return not _ATTENTION_RE.search(f"{own}\n{reason}")


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def repeated_wait(store, bot_id, job_id, reason: str) -> bool:
    """The bot's previous waiting_on_user ask still shown in the chat has the same reason and the owner
    has not written to this bot since it."""
    want = _norm(reason)
    if not want:
        return False
    with closing(store._connect()) as db:
        row = db.execute(
            "SELECT m.id, j.outcome FROM messages m JOIN jobs j ON j.id=m.job_id WHERE m.bot_id=? AND j.id!=? "
            "AND m.role IN ('assistant','system') AND m.hidden=0 AND m.archived_at IS NULL "
            "AND j.outcome LIKE 'waiting_on_user%' ORDER BY m.id DESC LIMIT 1",
            (str(bot_id), str(job_id))).fetchone()
        if row is None:
            return False
        state, _, previous = (row["outcome"] or "").partition(": ")
        if state != "waiting_on_user" or _norm(previous) != want:
            return False
        answered = db.execute(
            "SELECT 1 FROM messages WHERE bot_id=? AND role='user' AND sender IS NULL AND archived_at IS NULL "
            "AND source IN ('chat','api') AND id>? LIMIT 1", (str(bot_id), row["id"])).fetchone()
    return answered is None


def decide(store, job, *, data_dir, state: str, reason: str, from_reply: bool, text: str,
           has_card: bool, has_files: bool) -> str:
    """'show', 'quiet', 'hide' or 'fold' for the final chat line of a finished (or incomplete) turn."""
    if not job.bot_id or not enabled(data_dir) or owner_started(store, job):
        return "show"
    if has_card or has_files or store.pending_approval(job.id) or store.has_open_question(job.id):
        return "show"
    if state == "waiting_on_user":
        return "fold" if repeated_wait(store, job.bot_id, job.id, reason) else "show"
    if not from_reply:
        return "hide" if state in ("done", "continue", "not_done") else "show"
    if state == "done" and not job.assignment_id and routine_progress(text, reason):
        return "quiet"  # (a task's closing report is its result: never quieted)
    return "show"

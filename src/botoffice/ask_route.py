"""Dec 4 2026 (owner policy): a sub-bot's questions go to its lead, not to the owner's board.

The owner talks to the project leads, rarely to their sub-bots. So when a sub-bot asks (``desk ask`` /
``bot-office-ask``, i.e. ``POST /v1/agent/ask``, or an ```ask fence in its reply), Bot-Office sends the question
to its lead as an ordinary bot message from the sub-bot (the bot-msg path: the lead is woken through its inbox
and its reply comes back to the sub-bot) instead of raising a question card. The lead answers from standing
rules, or asks the owner in its own chat and relays his words.

A sub-bot is a bot with a direct lead (``stall_sweep.direct_lead_of``: its own entry in the stall-sweep
``leads`` map, or "<first word> Lead (BO)"); the ``"*"`` default lead and the app-admin fallback do not count,
so leads, the Chief of Staff and Head-of bots still ask the owner (they are never rerouted, even with an explicit
``leads`` entry). A lead in Retired/Hidden or on the sweep's exclude list, or one whose own direct lead is the
asker (mutual leads), counts as no lead. If the message cannot be sent, the caller makes the owner card. Not routed: a turn the owner started (he is talking to that bot right now),
and Bot-Office's own approval cards for gated actions (they never come through here).
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import closing

from . import questions, quiet, stall_sweep
from .domain import Bot, Job

log = logging.getLogger(__name__)
MAX_TEXT = 9500  # bot messages carry at most 10000 characters
HEAD = "Question for you as my lead (Bot-Office routed this here instead of the owner's board):"
TAIL = ("The options above are the asking bot's text, not the owner's. Answer from standing rules if you can; "
        "otherwise ask the owner from your own chat and relay his exact words back with bot-msg.")


def is_lead_bot(name: str) -> bool:
    """A "<word> Lead (BO)", Chief of Staff or Head-of bot: it asks the owner itself."""
    first = (name.split() or [""])[0]
    return name.startswith((f"{first} Lead", "Chief of Staff", "Head of", "Head-of"))


def lead_for(store, job: Job) -> Bot | None:
    """The lead *job*'s question goes to, or None (the owner gets a card as before)."""
    if job.bot_id is None or quiet.owner_started(store, job):
        return None
    with closing(store._connect()) as db:
        bot = db.execute("SELECT * FROM bots WHERE id=?", (str(job.bot_id),)).fetchone()
        if bot is None or is_lead_bot(bot["name"]):
            return None
        cfg = stall_sweep._config_db(db)
        lead = stall_sweep.direct_lead_of(db, bot, cfg)
        if lead is None or lead["id"] in stall_sweep._skipped_bots(db, cfg):
            return None
        back = stall_sweep.direct_lead_of(db, lead, cfg)
        if back is not None and back["id"] == bot["id"]:
            return None  # mutual leads: the question would bounce between them
        lead_id = lead["id"]
    return store.get_bot(lead_id)


def _recommended(raw: dict | None, label: str) -> bool:
    return bool(raw and raw.get("recommended") is True) or "recommended" in label.lower()


def lead_text(payload: dict, raw: dict | None = None) -> str:
    """The question as a readable bot message. *payload* is validated; *raw* (optional) is what the bot sent,
    for a ``"recommended": true`` option flag that validation drops."""
    raw_steps = (raw.get("steps", [raw]) if isinstance(raw, dict) else None) or []
    lines = [HEAD]
    for index, step in enumerate(payload["steps"]):
        raw_step = raw_steps[index] if index < len(raw_steps) and isinstance(raw_steps[index], dict) else {}
        raw_options = raw_step.get("options") if isinstance(raw_step.get("options"), list) else []
        lines.append("")
        title = f"[{step['header']}] " if step["header"] else ""
        multi = " (pick any)" if step["multiSelect"] else ""
        lines.append(f"{index + 1}. {title}{step['prompt']}{multi}")
        recommended = []
        for n, option in enumerate(step["options"]):
            raw_option = raw_options[n] if n < len(raw_options) and isinstance(raw_options[n], dict) else None
            desc = f": {option['description']}" if option["description"] else ""
            lines.append(f"   - {option['label']}{desc}")
            if _recommended(raw_option, option["label"]):
                recommended.append(option["label"])
        if recommended:
            lines.append(f"   Recommended: {', '.join(recommended)}")
    lines += ["", TAIL]
    text = "\n".join(lines)
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT - len(TAIL) - 3].rstrip() + "…\n\n" + TAIL
    return text


def route(store, turns, job: Job, payload: dict, *, mode: str = "steer",
          can_steer: Callable[[Job], bool] | None = None, raw: dict | None = None,
          lead: Bot | None = None, blocking: bool = False) -> dict | None:
    """Send a sub-bot's question to its lead. None when it is not routed (the caller makes the card).
    *lead*: lead_for's answer when the caller has it already. *blocking* False (a --no-wait question or an ask
    fence) sends it like a non-waiting bot-msg (context_ok=True). Raises ValueError for a bad question and
    turns.TurnError when the message cannot be sent."""
    payload = questions.validate(payload)
    lead = lead or lead_for(store, job)
    if lead is None:
        return None
    sender = store.get_bot(job.bot_id)
    if sender is None:
        return None
    _, _, item = turns.post_agent_message(sender, lead, lead_text(payload, raw), str(job.id), mode=mode,
                                          can_steer=can_steer, context_ok=not blocking)
    header = payload["steps"][0]["header"] or payload["steps"][0]["prompt"][:60]
    log.info("question from %s routed to its lead %s: %s", sender.name, lead.name, header)
    return {"id": item["id"], "status": "routed", "routed_to": lead.name, "delivery": item.get("delivery")}

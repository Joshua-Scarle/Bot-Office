"""When the quiet unattended rule applies to a turn (and when it must not).

UNATTENDED_RULE is for routine, wake-up, trigger, and casual inbox checks that
found nothing. Inbox handoffs that are tasks (kind=task, or a TASK/HANDOFF
prompt) are real work: they must not be told nobody is watching, and must not
end as "done — nothing new" just because the owner is not in the chat.
"""
from __future__ import annotations

import re

# Keep in sync with workspace.UNATTENDED_SOURCES (the sources that *may* get the rule).
UNATTENDED_SOURCES = ("routine", "wakeup", "trigger", "inbox")

# [Grok handoff from X; kind=task; ...] or "kind: task" in a header
_KIND_TASK = re.compile(r"(?i)(?:^|[\s;,[])kind\s*[:=]\s*task\b")
# A heading that marks the prompt as a task or handoff of work
_TASK_OR_HANDOFF_HEADING = re.compile(r"(?im)^\s*(?:#+\s*)?(?:TASK|HANDOFF)\b")


def is_task_or_handoff_prompt(prompt: str | None) -> bool:
    """True for an inbox task handoff: kind=task, or a TASK / HANDOFF prompt heading."""
    text = prompt or ""
    return bool(_KIND_TASK.search(text) or _TASK_OR_HANDOFF_HEADING.search(text))


def unattended_rule_applies(job) -> bool:
    """Whether UNATTENDED_RULE should be appended to this turn's reply instructions."""
    source = getattr(job, "source", None) or ""
    if source not in UNATTENDED_SOURCES:
        return False
    if source == "inbox" and is_task_or_handoff_prompt(getattr(job, "prompt", None) or ""):
        return False
    return True

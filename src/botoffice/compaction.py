"""Keep/drop policy for provider-native context compaction and the bot's WORKING.md."""
from __future__ import annotations

import os

WORKING_FILE = "WORKING.md"
WORKING_LIMIT = 6000  # characters; hard cap enforced by Bot-Office after every turn
WORKING_TRUNCATED = "\n\n[Bot-Office truncated this file: keep WORKING.md under 6000 characters and prune finished items]\n"
RECENT_MESSAGES = 6  # injected into the prompt only when a fresh session starts


# 0.12.54: the hard auto-compact limit (Joshua, Nov 29 2026: "400k is the hard(er) stop"). Claude's
# --autocompact accepts 100k..1M; Codex's model_auto_compact_token_limit takes any number.
HARD_DEFAULT = 400_000
HARD_FLOOR = 100_000
HARD_CEILING = 1_000_000
# a model whose window is smaller than the limit compacts at this share of its window
SAFE_FRACTION = 0.9
# windows used until a turn reports the real one (Claude: result.modelUsage.contextWindow; Codex: the
# rollout's model_context_window, already Codex's usable share of the raw window). Every Claude model in the
# catalog reports 1M; for Codex only gpt-6.1-terra is known (475k). An unknown model gets the plain limit on
# its first turn: a smaller window is then still safe, because Codex clamps the limit to its own share of the
# window (verified, see hard_limit), and later turns use the window that turn reported.
KNOWN_WINDOWS = {"claude": 1_000_000, "codex": 475_000}
KNOWN_MODEL_WINDOWS = {("codex", "gpt-6.1-terra"): 475_000}


def compact_token_limit() -> int:
    """The configured hard limit: BOT_OFFICE_COMPACT_TOKENS (default 400000), kept within 100k..1M."""
    try:
        value = int(os.environ.get("BOT_OFFICE_COMPACT_TOKENS", str(HARD_DEFAULT)))
    except ValueError:
        return HARD_DEFAULT
    return min(HARD_CEILING, max(HARD_FLOOR, value))


def hard_limit(window: int | None = None) -> int:
    """The limit a session really compacts at: the configured one, or SAFE_FRACTION of a smaller window.
    Both CLIs clamp a larger limit themselves (verified on Claude Code 2.1.319: the window is clamped to the
    model's; Codex 0.167.0 with window 34,200 and limit 400,000 compacted at ~33k), so this only makes
    the number Bot Office shows and plans with match what the CLI does."""
    limit = compact_token_limit()
    if isinstance(window, int) and not isinstance(window, bool) and window > 0:
        limit = min(limit, int(window * SAFE_FRACTION))
    return limit


def window_for(engine: str, observed: int | None = None, model: str | None = None) -> int | None:
    if isinstance(observed, int) and observed > 0:
        return observed
    if engine == "codex" and model:
        return KNOWN_MODEL_WINDOWS.get((engine, model))
    return KNOWN_WINDOWS.get(engine)


def cli_limit(engine: str, window: int | None = None, model: str | None = None) -> int:
    """What is passed to the CLI (Claude refuses less than 100k; it clamps to the model window itself)."""
    limit = hard_limit(window_for(engine, window, model))
    return max(HARD_FLOOR, limit) if engine == "claude" else limit


COMPACT_POLICY = """You are compacting the conversation of a persistent Bot-Office bot. The summary replaces the \
history, so keep only what the bot needs for its current work and its long-horizon work:
- The task list is kept by Bot-Office and re-sent every turn; keep the task ids you are working on.
- Active tasks and their exact current state (what is done, what is next, blockers).
- Upcoming or scheduled tasks and precisely how to do them when the time comes (commands, paths, \
people, conditions, safety rules).
- Key decisions with a one-line reason, standing rules and constraints from the user.
- Open questions still waiting on someone.
- The last user request and whether it has been answered.
- Date every state you keep ("as of <date time ET>"): the summary is a snapshot that will age.
Drop finished tasks and their details, directory listings, file contents, long command or test \
output, superseded plans, greetings and small talk. Do not write a lifetime history or a diary; \
a finished item only stays if a later task depends on it. Keep exact commands, ids, paths and \
error strings only where they are still needed. The bot also keeps WORKING.md (bounded working \
state) in its job directory; stay consistent with it."""


def cap_working(text: str) -> str:
    if len(text) <= WORKING_LIMIT:
        return text
    return text[: WORKING_LIMIT - len(WORKING_TRUNCATED)] + WORKING_TRUNCATED

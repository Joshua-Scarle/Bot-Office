"""Keep/drop policy for provider-native context compaction and the bot's WORKING.md."""
from __future__ import annotations

import math
import os
import re
from pathlib import Path

WORKING_FILE = "WORKING.md"
# 1.1.15 (owner, Dec 10 2026: memory files never lose words that carry meaning): the one
# definition of the writing style that rules 2 and 3, the compaction prompt and the WORKING.md error note share
COMPACT_STYLE = ("compact style: drop articles, filler, hedging, pleasantries and repeated context; keep negations "
                 "(not, never), modals (must, may), conditions (if, unless, until), prepositions, conjunctions, "
                 "numbers, dates, and the owner's words verbatim")
WORKING_LIMIT_TOKENS = 6_000  # over this the bot is told (error note in every prompt) to shrink WORKING.md; never trimmed
CHARS_PER_TOKEN = 4  # about 4 characters per token


def estimate_tokens(text: str) -> int:
    """Token estimate for a text: about 4 characters per token (ceil(len / 4))."""
    return math.ceil(len(text) / CHARS_PER_TOKEN)


WORKING_LIMIT = WORKING_LIMIT_TOKENS * CHARS_PER_TOKEN  # 24,000 characters
WORKING_HARD_LIMIT = 100_000  # characters; runaway backstop: only a file past this is cut by Bot-Office
WORKING_HEAD = 1500  # most characters of the file's first section kept when it is cut
WORKING_CUT_MARK = "[Bot-Office cut "  # start of the marker line cap_working leaves where it cut
WORKING_CUT_RE = re.compile(r"(?m)^\[Bot-Office cut \d+ older characters here to keep WORKING\.md under \d+; prune finished items\]$")
RECENT_MESSAGES = 6  # injected into the prompt only when a fresh session starts


# 0.12.54: the hard auto-compact limit (Joshua, Nov 29 2026: "400k is the hard(er) stop"). Claude's
# --autocompact accepts 100k..1M; Codex's model_auto_compact_token_limit takes any number.
HARD_DEFAULT = 400_000
HARD_FLOOR = 100_000
HARD_CEILING = 1_000_000
# 1.1.3: Antigravity role-based compaction constants (Neon = 512k, 400k hard cap, +50k defer steps).
HARD_CAP_TOKENS = 400_000
MIN_COMPACT_TOKENS = 40_000
FIRST_NUDGE_TOKENS = 150_000
DEFER_STEP_TOKENS = 50_000
LEAD_COMPACT_RATIO = 0.75
WORKER_COMPACT_RATIO = 0.35
WORKER_COMPACT_RATIO_MIN = 0.20
WORKER_COMPACT_RATIO_MAX = 0.75
# a model whose window is smaller than the limit compacts at this share of its window
SAFE_FRACTION = 0.9
# windows used until a turn reports the real one (Claude: result.modelUsage.contextWindow; Codex: the
# rollout's model_context_window, already Codex's usable share of the raw window). Every Claude model in the
# catalog reports 1M; for Codex only gpt-6.1-terra is known (475k). An unknown model gets the plain limit on
# its first turn: a smaller window is then still safe, because Codex clamps the limit to its own share of the
# window (verified, see hard_limit), and later turns use the window that turn reported.
KNOWN_WINDOWS = {"claude": 1_000_000, "codex": 475_000, "antigravity": 512_000}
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


def window_for_model(engine: str, model: str | None) -> int | None:
    """Default context window for *engine* and *model* when no live window was observed yet."""
    if engine == "antigravity":
        text = (model or "").strip().lower()
        base = text.rsplit("/", 1)[-1]
        if text.startswith("claude") or "/claude-" in text or base.startswith("claude"):
            return 1_000_000
        return KNOWN_WINDOWS["antigravity"]
    if engine == "codex" and model:
        return KNOWN_MODEL_WINDOWS.get((engine, model))
    return KNOWN_WINDOWS.get(engine)


def window_for(engine: str, observed: int | None = None, model: str | None = None) -> int | None:
    if isinstance(observed, int) and not isinstance(observed, bool) and observed > 0:
        return observed
    return window_for_model(engine, model)


def worker_compact_ratio() -> float:
    """Worker compaction share of the window (BOT_OFFICE_WORKER_COMPACT_PCT, clamped to 0.20..0.75)."""
    raw = os.environ.get("BOT_OFFICE_WORKER_COMPACT_PCT", "").strip()
    if not raw:
        return WORKER_COMPACT_RATIO
    try:
        value = float(raw)
    except ValueError:
        return WORKER_COMPACT_RATIO
    if not math.isfinite(value):
        return WORKER_COMPACT_RATIO
    if value > 1.0:
        value /= 100.0
    return min(WORKER_COMPACT_RATIO_MAX, max(WORKER_COMPACT_RATIO_MIN, value))


def is_long_context_bot(bot_or_name=None, *, app_admin: bool = False) -> bool:
    """True for leads, heads, Chief of Staff, and app_admin bots; False for workers (and Lead Generator)."""
    if bot_or_name is not None and not isinstance(bot_or_name, str):
        name = getattr(bot_or_name, "name", "") or ""
        admin = bool(app_admin or getattr(bot_or_name, "app_admin", False))
    else:
        name = bot_or_name or ""
        admin = bool(app_admin)
    if admin:
        return True
    norm = " ".join(str(name).strip().lower().split())
    if not norm:
        return False
    if norm == "chief of staff" or norm.startswith("head of "):
        return True
    if "lead" in norm and "lead generator" not in norm and "lead-generator" not in norm:
        return True
    return False


def first_threshold(
    engine: str,
    model: str | None = None,
    *,
    observed_window: int | None = None,
) -> int:
    """Unified first compaction nudge threshold (150k tokens for all roles/engines, clamped to 90% of smaller windows)."""
    base = FIRST_NUDGE_TOKENS
    raw = os.environ.get("BOT_OFFICE_FIRST_COMPACT_TOKENS", "").strip()
    if raw:
        try:
            parsed = int(raw)
        except ValueError:
            parsed = FIRST_NUDGE_TOKENS
        base = min(compact_token_limit(), max(MIN_COMPACT_TOKENS, parsed))
    window = window_for(engine, observed_window, model)
    cap = hard_limit(window)
    if cap <= MIN_COMPACT_TOKENS:
        return max(1, cap)
    return min(cap, max(MIN_COMPACT_TOKENS, base))


def role_soft_limit(
    engine: str,
    model: str | None,
    *,
    bot=None,
    bot_name: str | None = None,
    app_admin: bool = False,
    observed_window: int | None = None,
) -> int:
    """1.1.5: unified 150k first threshold for all roles and engines (replaces 1.1.3 role percentages)."""
    return first_threshold(engine, model, observed_window=observed_window)


def effective_agy_compact_limit(
    bot_dir: Path | None,
    model: str | None,
    *,
    bot=None,
    bot_name: str | None = None,
    app_admin: bool = False,
    observed_window: int | None = None,
    defer_until: int | None = None,
) -> int:
    """Effective Antigravity auto-compact limit (unified 150k first threshold raised by any active +50k deferral)."""
    cap = hard_limit(window_for("antigravity", observed_window, model))
    limit = first_threshold("antigravity", model, observed_window=observed_window)
    if isinstance(defer_until, int) and not isinstance(defer_until, bool) and defer_until > limit:
        limit = min(cap, defer_until)
    if cap <= MIN_COMPACT_TOKENS:
        return max(1, cap)
    return min(cap, max(MIN_COMPACT_TOKENS, limit))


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
- Open questions still waiting on someone, above all questions the bot put to the owner and every owner \
message not yet fully acted on (keep their substance and the owner's own words where they matter).
- The ids, paths, URLs and branch or commit names the work above refers to.
- The last user request and whether it has been answered.
- Date every state you keep ("as of <date time ET>"): the summary is a snapshot that will age.
Drop finished tasks and their details, directory listings, file contents, long command or test \
output, superseded plans, greetings and small talk. Do not write a lifetime history or a diary; \
a finished item only stays if a later task depends on it. Keep exact commands, ids, paths and \
error strings only where they are still needed. Write the summary in @@STYLE@@ (point to files for depth). \
The bot also keeps WORKING.md (a short index of current work, \
in the same style, linking other files) in its job directory; stay consistent with it."""
COMPACT_POLICY = COMPACT_POLICY.replace("@@STYLE@@", COMPACT_STYLE)


def _cut_line(cut: int, limit: int = WORKING_HARD_LIMIT) -> str:
    return f"{WORKING_CUT_MARK}{cut} older characters here to keep WORKING.md under {limit}; prune finished items]"


def cap_working(text: str, limit: int = WORKING_HARD_LIMIT) -> str:
    """Bound WORKING.md to `limit` characters (default: the runaway backstop WORKING_HARD_LIMIT). Bots append notes, so the newest state is at the
    end: keep the head (the first section, at most WORKING_HEAD characters) and as much of the newest
    tail as fits, cut on line boundaries, with one marker line in between saying how much was cut."""
    if len(text) <= limit:
        return text
    # an earlier cut's marker would only mislead once the file is cut again
    text = "".join(line for line in text.splitlines(keepends=True) if not WORKING_CUT_RE.fullmatch(line.rstrip("\n")))
    if len(text) <= limit:
        return text
    sections = [m.start() for m in re.finditer(r"(?m)^## ", text)]
    head = text[: min(WORKING_HEAD, sections[1]) if len(sections) >= 2 else WORKING_HEAD]
    if not head.endswith("\n") and "\n" in head:
        head = head[: head.rindex("\n") + 1]  # end the head on a line boundary when there is one
    # the count in the marker never has more digits than the text's length
    budget = limit - len(head) - len(_cut_line(len(text), limit)) - 4
    tail = text[len(text) - budget:] if budget > 0 else ""
    if tail and text[len(text) - len(tail) - 1] != "\n" and "\n" in tail:
        rest = tail[tail.index("\n") + 1:]
        if rest.strip():  # a newest line longer than the budget is still kept, cut mid-line
            tail = rest
    cut = len(text) - len(head) - len(tail)
    sep = "\n" if head.endswith("\n") else "\n\n"  # blank lines keep the marker its own note
    return head + sep + _cut_line(cut, limit) + "\n\n" + tail


def working_over_limit_note(text: str) -> str:
    """The error note for a bot whose stored WORKING.md is over WORKING_LIMIT_TOKENS ("" when it is not)."""
    if len(text) <= WORKING_LIMIT:
        return ""
    return (f"\nERROR: your WORKING.md is about {estimate_tokens(text):,} tokens ({len(text):,} characters), over the "
            f"{WORKING_LIMIT_TOKENS:,}-token limit. Before other work this turn, shrink it: write in " + COMPACT_STYLE + "; delete "
            "finished or stale items, move detail into other files and link them, durable facts to memory.md. "
            "Bot-Office does not trim it for you "
            f"(only a runaway file past {WORKING_HARD_LIMIT:,} characters is cut).\n")

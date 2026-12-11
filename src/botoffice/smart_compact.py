"""0.12.54 smart early compaction and the per-bot context meter.

The hard limit (``compaction.hard_limit``, 400k by default) is what each CLI auto-compacts at by itself,
mid-turn if need be. Smart compaction lets a bot compact *earlier*, but only where it cannot hurt its
work: after a turn has finished, with its context above a soft threshold (``soft_pct`` of the hard
limit, 38% by default: about 150k of 400k) and the bot at a natural break (``store.compaction_blockers`` is empty: no other
turn queued or running, no pending steer, no open question or approval card, no task in progress).
A bot may also ask for it (``desk compact``) when it judges it is at a good break; that request is
carried out after the turn that made it ends, unless a question or approval is open.

Bot Office performs the compaction as a turn of its own, between turns, never inside one: Claude Code's
``/compact`` (the PreCompact hook adds the keep/drop policy), and for Codex a one-line checkpoint turn
whose ``model_auto_compact_token_limit`` is set below the current context so Codex's own pre-turn
compaction runs with ``compact_prompt`` (verified on Codex 0.167.0; ``codex exec`` has no /compact).
Such a turn takes no steer (it is a slash turn), so a message sent meanwhile becomes the next turn.
Cursor, Antigravity and OpenCode keep their native behaviour: nothing here applies to them.

0.12.56 compaction decision: once a bot's context is past the soft threshold, every turn's prompt asks it to
decide (``nudge_note``): compacting at the next break is the default (``desk compact``); only if compacting
would meaningfully hurt its current work does it say why in one line (``desk compact --defer "<reason>"``).
Saying nothing counts as compact. The decision and its outcome go to ``<data>/compaction-decisions.jsonl``
and the latest is shown with the meter. Because the bot itself judged that compacting does not hurt its work,
neither a task in progress nor the turn's own automatic continuation holds such a compaction back (it is queued
ahead of the continuation); another queued turn, a steer, an open question or an approval still do. A deferral also holds back the smart compaction after that turn. The bot is asked again
every turn until it compacts (the context drops below the threshold) or the CLI compacts at the hard limit.

Usage fixes (owner, Dec 2 2026): a *requested* compaction (``desk compact``, or the default-compact answer to the
nudge) runs before the bot's next queued turn: queued turns, open question or approval cards and tasks in
progress no longer hold it back, only a turn still running does (``store.compaction_blockers(requested=True)``).
If a turn is running, the request stays pending in the state and is carried out when that turn ends. A wake
(wake-up, routine, watch, bot message) after more than ``IDLE_WAKE_SECONDS`` idle with the context over
``IDLE_WAKE_TOKENS`` compacts first (trigger "idle"): the idle gap means the cache is cold anyway, so the wake
would re-write the whole context; the compaction turn is queued ahead of the wake.

State: ``<state dir>/context.json`` per bot (last reported usage, window, the last compaction and a
pending bot request); every compaction is appended to ``<data>/compactions.jsonl`` (0600). Settings
live in the ``compaction`` meta row (``GET/PUT /v1/settings``).
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import isolation, safefs
from .compaction import (
    DEFER_STEP_TOKENS,
    FIRST_NUDGE_TOKENS,
    HARD_CAP_TOKENS,
    compact_token_limit,
    first_threshold,
    hard_limit,
    window_for,
)

ENGINES = ("claude", "codex", "antigravity")  # the CLIs Bot Office can compact headless
TRIGGERS = ("hard", "smart", "bot", "manual", "idle", "cache")
TRIGGER_LABELS = {"hard": "auto at the hard limit", "smart": "smart", "bot": "asked by the bot", "manual": "manual",
                  "idle": "on a wake after an idle hour", "cache": "to save cache cost"}
KEY = "compaction"
DEFAULTS: dict[str, Any] = {
    "smart": True,  # compact early at a natural break
    "soft_pct": 38,  # ... once context use reaches this share of the hard limit (about 150k of 400k)
    "bot_requests": True,  # `desk compact` is honoured
    "cooldown_min": 10,  # no smart compaction this soon after the last compaction of the bot
    "nudge": True,  # 0.12.56: above the threshold, each turn asks the bot to compact or say why not
    # 1.2.5: an idle Claude bot is compacted shortly before its prompt cache expires (see cache_due)
    "idle_cache": True,
    "idle_cache_min_tokens": 40_000,  # a smaller context is not worth a compaction turn (break-even is about 23k)
    "idle_cache_margin_min": 5,  # compact this long before the cache expires (the cache lives CACHE_TTL_SECONDS)
    "idle_cache_per_hour": 6,  # at most this many cache-expiry compactions queued per hour, all bots together
}
BOOLS = ("smart", "bot_requests", "nudge", "idle_cache")
BOUNDS = {"soft_pct": (1, 95), "cooldown_min": (0, 1440), "idle_cache_min_tokens": (5_000, 1_000_000),
          "idle_cache_margin_min": (4, 30), "idle_cache_per_hour": (1, 100)}
ENV = {"smart": "BOT_OFFICE_SMART_COMPACT", "soft_pct": "BOT_OFFICE_SMART_COMPACT_PCT",
       "bot_requests": "BOT_OFFICE_BOT_COMPACT", "cooldown_min": "BOT_OFFICE_SMART_COMPACT_COOLDOWN_MIN",
       "nudge": "BOT_OFFICE_COMPACT_NUDGE", "idle_cache": "BOT_OFFICE_IDLE_CACHE_COMPACT",
       "idle_cache_min_tokens": "BOT_OFFICE_IDLE_CACHE_MIN_TOKENS",
       "idle_cache_margin_min": "BOT_OFFICE_IDLE_CACHE_MARGIN_MIN",
       "idle_cache_per_hour": "BOT_OFFICE_IDLE_CACHE_PER_HOUR"}
BOT_COOLDOWN_SECONDS = 120  # a bot cannot have its session compacted more often than this
STATE_FILE = "context.json"
LOG_FILE = "compactions.jsonl"
DECISIONS_FILE = "compaction-decisions.jsonl"  # 0.12.56: one line per asked turn
CODEX_PROMPT = ("Bot-Office context checkpoint: your conversation is being compacted between turns. "
                "Do no work and use no tools. Reply with only: OK")
CODEX_LIMIT_FLOOR = 1_000
IDLE_WAKE_SECONDS = 3600  # a wake after this long idle ...
IDLE_WAKE_TOKENS = 100_000  # ... with more context than this compacts first
WAKE_SOURCES = ("wakeup", "routine", "trigger", "inbox")  # turns that wake an idle bot (not the owner's chat)
PENDING_MAX_SECONDS = 24 * 3600  # a requested compaction still pending after this long is dropped
# 1.2.5: how a cache-expiry compaction's stored slash reads (slash.encode_slash, json.dumps default separators);
# the scheduler and the claim gate match it, test_idle_cache_compact pins it
CACHE_SLASH_MARK = '"trigger": "cache"'
CACHE_ENGINES = ("claude",)  # the engines that charge for cache writes (Codex, Cursor and Antigravity report none)
CACHE_TTL_SECONDS = 3600  # Claude Code's extended prompt cache, measured: turns after a gap over 3600 s re-write the context
CACHE_LAST_CALL_SECONDS = 120  # a compaction started with less than this left would miss the cache
MIN_TOKENS = 2 * CODEX_LIMIT_FLOOR  # less than this is not worth a compaction turn
_lock = threading.Lock()


def _check(key: str, value: object) -> object:
    if key in BOOLS:
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false")
        return value
    low, high = BOUNDS[key]
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ValueError(f"{key} must be a whole number from {low} to {high}")
    return value


def defaults() -> dict[str, Any]:
    out = dict(DEFAULTS)
    for key, name in ENV.items():
        raw = os.environ.get(name, "").strip().lower()
        if not raw:
            continue
        value: object = {"on": True, "1": True, "true": True, "off": False, "0": False, "false": False}.get(raw, raw) \
            if key in BOOLS else raw
        if key not in BOOLS:
            try:
                value = int(raw)
            except ValueError:
                continue
        with contextlib.suppress(ValueError):
            out[key] = _check(key, value)
    return out


def get(store) -> dict[str, Any]:
    settings = defaults()
    try:
        saved = json.loads(store.get_meta(KEY) or "{}")
    except ValueError:
        saved = {}
    for key, value in (saved if isinstance(saved, dict) else {}).items():
        if key in DEFAULTS:
            with contextlib.suppress(ValueError):
                settings[key] = _check(key, value)
    return settings


def update(store, changes: dict[str, Any]) -> dict[str, Any]:
    checked = {key: _check(key, value) for key, value in changes.items() if key in DEFAULTS and value is not None}
    try:
        saved = json.loads(store.get_meta(KEY) or "{}")
    except ValueError:
        saved = {}
    saved = {k: v for k, v in (saved if isinstance(saved, dict) else {}).items() if k in DEFAULTS}
    saved.update(checked)
    store.set_meta(KEY, json.dumps(saved))
    return get(store)


def view(store) -> dict[str, Any]:
    """Settings plus the read-only hard limit (BOT_OFFICE_COMPACT_TOKENS) for GET /v1/settings."""
    return {**get(store), "hard_tokens": compact_token_limit(), "defaults": defaults()}


# ---- per-bot context state ----
def _state_path(bot_dir: Path) -> Path:
    return isolation.state_dir(bot_dir) / STATE_FILE


def read_state(bot_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads(safefs.read_text(_state_path(bot_dir), limit=64 * 1024))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(bot_dir: Path, data: dict[str, Any]) -> None:
    safefs.write_text(_state_path(bot_dir), json.dumps(data), 0o600, dir_mode=isolation.dir_mode())


def _change_state(bot_dir: Path, change) -> dict[str, Any]:
    with _lock:
        data = read_state(bot_dir)
        change(data)
        with contextlib.suppress(OSError):
            _write_state(bot_dir, data)
        return data


def _now() -> str:
    return datetime.now(UTC).isoformat()


def record_usage(bot_dir: Path, *, engine: str, model: str | None, session: str | None,
                 tokens: int | None, window: int | None) -> dict[str, Any]:
    """What the last turn reported. A new session or engine forgets the old numbers."""
    def change(data: dict) -> None:
        if data.get("engine") != engine or (session and data.get("session") and data.get("session") != session):
            for key in ("tokens", "window", "at", "defer_until_tokens"):
                data.pop(key, None)
        elif data.get("model") != model:
            data.pop("window", None)  # another model's window
        data.update(engine=engine, model=model)
        if session:
            data["session"] = session
        if isinstance(tokens, int) and tokens >= 0:
            data["tokens"], data["at"] = tokens, _now()
        if isinstance(window, int) and window > 0:
            data["window"] = window
    return _change_state(bot_dir, change)


def record_assignment(bot_dir: Path, assignment_id: str | None) -> dict[str, Any]:
    """Remember the current assignment id in context.json without disturbing other state."""
    if not assignment_id:
        return read_state(bot_dir)
    return _change_state(bot_dir, lambda data: data.update(last_assignment_id=str(assignment_id)))


def forget_session(bot_dir: Path) -> None:
    """Reset session: the meter starts again (the last compaction and a request are dropped too)."""
    _change_state(bot_dir, lambda data: data.clear())


def request(bot_dir: Path, job_id: str, reason: str, *, defer: bool = False,
            engine: str | None = None, soft: int | None = None) -> dict[str, Any]:
    """``desk compact`` (or, 0.12.56, ``desk compact --defer``): the bot's answer for turn *job_id*."""
    def change(data: dict) -> None:
        data["request"] = {"job_id": job_id, "reason": " ".join(reason.split())[:300], "at": _now()}
        if defer:
            data["request"]["defer"] = True
            eng = engine or data.get("engine") or "claude"
            tokens = data.get("tokens") if isinstance(data.get("tokens"), int) else None
            asked = data.get("nudge") if isinstance(data.get("nudge"), dict) else {}
            if isinstance(soft, int) and not isinstance(soft, bool) and soft > 0:
                base_soft = soft
            elif isinstance(asked.get("soft"), int) and not isinstance(asked.get("soft"), bool):
                base_soft = asked["soft"]
            else:
                base_soft = first_threshold(eng, data.get("model"), observed_window=data.get("window"))
            if isinstance(asked.get("hard"), int) and not isinstance(asked.get("hard"), bool) and asked["hard"] > 0:
                hard_cap = asked["hard"]
            else:
                win = window_for(eng, data.get("window"), data.get("model"))
                hard_cap = min(HARD_CAP_TOKENS, hard_limit(win)) if eng == "antigravity" else hard_limit(win)
            existing = data.get("defer_until_tokens")
            existing_int = existing if isinstance(existing, int) and not isinstance(existing, bool) else 0
            effective_soft = max(base_soft, existing_int)
            if tokens is None or tokens < effective_soft + DEFER_STEP_TOKENS:
                next_rung = min(hard_cap, effective_soft + DEFER_STEP_TOKENS)
            else:
                next_rung = min(hard_cap, tokens + DEFER_STEP_TOKENS)
            data["defer_until_tokens"] = next_rung
    return _change_state(bot_dir, change)


def take_request(bot_dir: Path, job_id: str) -> dict[str, Any] | None:
    """The bot's request made in turn *job_id* (removed); a request of another turn is dropped too."""
    taken: list[dict] = []

    def change(data: dict) -> None:
        req = data.pop("request", None)
        if isinstance(req, dict) and req.get("job_id") == job_id:
            taken.append(req)
    if "request" not in read_state(bot_dir):
        return None
    _change_state(bot_dir, change)
    return taken[0] if taken else None


def set_pending(bot_dir: Path, reason: str) -> None:
    """A requested compaction a running turn held back: carried out when that turn ends."""
    _change_state(bot_dir, lambda data: data.update(pending={"reason": " ".join(reason.split())[:300], "at": _now()}))


def pending(bot_dir: Path, now: datetime | None = None) -> dict[str, Any] | None:
    """The requested compaction still owed (None, also once it is older than PENDING_MAX_SECONDS)."""
    item = read_state(bot_dir).get("pending")
    if not isinstance(item, dict) or not isinstance(item.get("at"), str):
        return None
    with contextlib.suppress(ValueError):
        if ((now or datetime.now(UTC)) - datetime.fromisoformat(item["at"])).total_seconds() <= PENDING_MAX_SECONDS:
            return item
    return None


def clear_pending(bot_dir: Path) -> None:
    if "pending" in read_state(bot_dir):
        _change_state(bot_dir, lambda data: data.pop("pending", None))


def idle_wake_due(tokens: int | None, idle_seconds: float | None) -> bool:
    """A wake after more than an hour idle with more than 100k of context compacts first."""
    return (isinstance(tokens, int) and tokens > IDLE_WAKE_TOKENS and idle_seconds is not None
            and idle_seconds > IDLE_WAKE_SECONDS)


# ---- 0.12.56: the per-turn compaction decision ----
def _append(path: Path, entry: dict[str, Any]) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")


def _thrashing(tokens: int, soft: int, hard: int, last: dict[str, Any] | None) -> bool:
    """The last compaction could not bring the context under the threshold: another one would not either."""
    after = last.get("after") if isinstance(last, dict) else None
    return isinstance(after, int) and after >= soft * 0.9 and tokens < after + hard // 4


def limits(store, bot, data: dict[str, Any] | None = None) -> tuple[int, int]:
    """(hard limit, soft threshold) for *bot*, from its last reported window (*data*: its context state)."""
    data = data or {}
    engine = bot.default_provider
    same = data.get("engine") == engine
    observed = data.get("window") if same and data.get("model") == bot.model else None
    window = window_for(engine, observed, bot.model)
    hard = min(HARD_CAP_TOKENS, hard_limit(window)) if engine == "antigravity" else hard_limit(window)
    settings = get(store)
    if settings["soft_pct"] != DEFAULTS["soft_pct"]:
        soft = int(hard * settings["soft_pct"] / 100)
    else:
        soft = first_threshold(engine, bot.model, observed_window=observed)
    defer_until = data.get("defer_until_tokens") if same else None
    if isinstance(defer_until, int) and not isinstance(defer_until, bool):
        soft = max(soft, min(hard, defer_until))
    return hard, min(hard, soft)


def nudge(store, bot, bot_dir: Path, job) -> dict[str, Any] | None:
    """Whether turn *job* must ask the bot to decide about compacting: its context, as the last turn reported
    it, is at or past the soft threshold and under the hard limit, and Bot Office could compact it (the
    bot's own engine with full CLI access). Recorded in the state, so the turn's end knows it was asked."""
    settings = get(store)
    if not (settings["smart"] and settings["nudge"] and settings["bot_requests"]):
        return None
    if bot.default_provider not in ENGINES or job.provider != bot.default_provider or bot.cli_access != "full":
        return None
    data = read_state(bot_dir)
    tokens = data.get("tokens") if data.get("engine") == bot.default_provider else None
    if not isinstance(tokens, int):
        return None
    hard, soft = limits(store, bot, data)
    if not soft <= tokens < hard:  # asked every turn, also when a compaction left it high (the bot decides)
        return None
    asked = {"job_id": str(job.id), "tokens": tokens, "soft": soft, "hard": hard, "at": _now()}
    _change_state(bot_dir, lambda state: state.update(nudge=asked))
    return asked


def _next_rung(asked: dict[str, Any]) -> int:
    soft = asked.get("soft") if isinstance(asked.get("soft"), int) else FIRST_NUDGE_TOKENS
    hard = asked.get("hard") if isinstance(asked.get("hard"), int) else HARD_CAP_TOKENS
    tokens = asked.get("tokens") if isinstance(asked.get("tokens"), int) else None
    if tokens is None or tokens < soft + DEFER_STEP_TOKENS:
        return min(hard, soft + DEFER_STEP_TOKENS)
    return min(hard, tokens + DEFER_STEP_TOKENS)


def nudge_note(asked: dict[str, Any]) -> str:
    """The reminder (kept short: it is in every resumed turn's prompt while the context stays high)."""
    nxt = _next_rung(asked)
    hard = asked.get("hard") if isinstance(asked.get("hard"), int) else HARD_CAP_TOKENS
    defer_info = (f"deferring buys 50k more, to {tokens_label(nxt)}; you'll be asked again there."
                  if nxt < hard else f"deferring pushes to the {tokens_label(hard)} hard limit.")
    return (f"\nContext: {tokens_label(asked['tokens'])} of {tokens_label(asked['hard'])} tokens, past the "
            f"{tokens_label(asked['soft'])} early-compaction threshold. Decide this turn: by default compact at the "
            "next break (run `desk compact` before you finish; WORKING.md and memory.md survive). Only if that would "
            f"meaningfully hurt your current work, run `desk compact --defer \"<one-line reason>\"` instead ({defer_info}) "
            "Saying nothing counts as compact.\n")


def take_nudge(bot_dir: Path, job_id: str) -> dict[str, Any] | None:
    """Whether turn *job_id* was asked (removed; an older turn's leftover is dropped too)."""
    taken: list[dict] = []

    def change(data: dict) -> None:
        asked = data.pop("nudge", None)
        if isinstance(asked, dict) and asked.get("job_id") == job_id:
            taken.append(asked)
    if "nudge" not in read_state(bot_dir):
        return None
    _change_state(bot_dir, change)
    return taken[0] if taken else None


def log_decision(data_dir: Path, bot_dir: Path, *, bot_id: str, job_id: str, asked: dict[str, Any],
                 decision: str, by: str, reason: str, outcome: str) -> dict[str, Any]:
    """One asked turn: *decision* compact|defer, *by* bot|default, the one-line *reason* and what happened."""
    entry = {"at": _now(), "bot_id": bot_id, "job_id": job_id, "tokens": asked.get("tokens"),
             "soft": asked.get("soft"), "hard": asked.get("hard"), "decision": decision, "by": by,
             "reason": " ".join(str(reason).split())[:300], "outcome": " ".join(str(outcome).split())[:300]}
    with _lock:
        _append(data_dir / DECISIONS_FILE, entry)
    _change_state(bot_dir, lambda data: data.update(decision={k: v for k, v in entry.items() if k != "bot_id"}))
    return entry


def tokens_label(value: int | None) -> str:
    if not isinstance(value, int):
        return "?"
    if value >= 1000:
        return f"{value / 1000:.1f}k".replace(".0k", "k")
    return str(value)


def status_line(trigger: str, before: int | None, after: int | None, duration_ms: float | None = None,
                *, ran: bool = True, unknown: bool = False) -> str:
    """The one chat line: ``Conversation compacted (smart: 250k → 20k tokens, 41.2s)``."""
    label = TRIGGER_LABELS.get(trigger, trigger)
    if trigger == "cache" and ran and not unknown:  # 1.2.5: "Compacted to save cache cost (108k → 6k tokens, 31.0s)"
        details = [f"{tokens_label(before)} → {tokens_label(after)} tokens"] \
            if isinstance(before, int) and isinstance(after, int) else []
        if isinstance(duration_ms, int | float) and not isinstance(duration_ms, bool) and duration_ms > 0:
            details.append(f"{duration_ms / 1000:.1f}s")
        return "Compacted to save cache cost" + (f" ({', '.join(details)})" if details else "")
    if unknown:
        return f"Compaction turn finished ({label}); the CLI did not report whether it compacted."
    if not ran:
        return f"Compaction did not run ({label}): the CLI kept the conversation as it was."
    details = [label]
    if isinstance(before, int) and isinstance(after, int):
        details.append(f"{tokens_label(before)} → {tokens_label(after)} tokens")
    if isinstance(duration_ms, int | float) and not isinstance(duration_ms, bool) and duration_ms > 0:
        details.append(f"{duration_ms / 1000:.1f}s")
    return f"Conversation compacted ({', '.join(details)})"


def log_compaction(data_dir: Path, bot_dir: Path, *, bot_id: str, engine: str, model: str | None, trigger: str,
                   before: int | None, after: int | None, job_id: str, ran: bool = True,
                   duration_ms: float | None = None, unknown: bool = False) -> dict[str, Any]:
    entry = {"at": _now(), "bot_id": bot_id, "engine": engine, "model": model, "trigger": trigger,
             "before": before, "after": after, "job_id": job_id, "ran": None if unknown else ran}
    if isinstance(duration_ms, int | float) and not isinstance(duration_ms, bool):
        entry["duration_ms"] = int(duration_ms)
    with _lock:
        _append(data_dir / LOG_FILE, entry)

    def change(data: dict) -> None:
        if ran:
            data["last"] = {k: entry[k] for k in ("at", "trigger", "before", "after", "job_id")}
            data.pop("pending", None)  # a requested compaction still owed is done too
            data.pop("defer_until_tokens", None)
            if isinstance(after, int):
                data["tokens"], data["at"] = after, entry["at"]
    _change_state(bot_dir, change)
    return entry


def recent(data_dir: Path, bot_id: str, limit: int = 5, name: str = LOG_FILE) -> list[dict[str, Any]]:
    path = data_dir / name
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 512 * 1024))
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in reversed(lines):
        with contextlib.suppress(ValueError):
            item = json.loads(line)
            if isinstance(item, dict) and item.get("bot_id") == bot_id:
                out.append(item)
                if len(out) >= limit:
                    break
    return out


def meter(store, bot, bot_dir: Path) -> dict[str, Any]:
    """The bot's context meter (GET /v1/bots/{id}/context)."""
    data = read_state(bot_dir)
    engine = bot.default_provider
    same = data.get("engine") == engine
    window = window_for(engine, data.get("window") if same and data.get("model") == bot.model else None, bot.model)
    hard, soft = limits(store, bot, data)
    settings = get(store)
    decision = data.get("decision") if isinstance(data.get("decision"), dict) else None
    tokens = data.get("tokens") if same else None
    supported = engine in ENGINES
    return {
        "engine": engine, "supported": supported, "tokens": tokens if isinstance(tokens, int) else None,
        "window": window, "hard_limit": hard if supported else None,
        "soft_limit": soft if supported and settings["smart"] else None,
        "percent": round(100 * tokens / hard, 1) if supported and isinstance(tokens, int) and hard else None,
        "updated_at": data.get("at") if same else None, "last_compaction": data.get("last"),
        "requested": bool(data.get("request")) and not (data.get("request") or {}).get("defer"),
        "smart": settings["smart"], "soft_pct": settings["soft_pct"], "nudge": settings["nudge"],
        "decision": decision,
        "note": None if supported else "This engine compacts on its own; Bot Office does not track its context.",
    }


def decide(trigger: str, *, tokens: int | None, hard: int, settings: dict[str, Any], blockers: list[str],
           last: dict[str, Any] | None, now: datetime, soft: int | None = None) -> tuple[bool, str]:
    """Whether to compact now, and why (or why not). Pure; the scheduler gathers the inputs."""
    if blockers:
        return False, "not at a natural break: " + ", ".join(blockers)
    since = None
    if isinstance(last, dict) and isinstance(last.get("at"), str):
        with contextlib.suppress(ValueError):
            since = (now - datetime.fromisoformat(last["at"])).total_seconds()
    if trigger == "idle":
        if not settings["smart"]:
            return False, "smart compaction is off"
        if isinstance(tokens, int) and tokens < MIN_TOKENS:
            return False, "the context is too small to compact"
        if since is not None and since < settings["cooldown_min"] * 60:
            return False, "compacted recently"
        return True, "a wake after more than an hour idle"
    if trigger == "cache":
        if not settings["idle_cache"]:
            return False, "cache-expiry compaction is off"
        if not isinstance(tokens, int) or tokens < settings["idle_cache_min_tokens"]:
            return False, "the context is too small for a compaction to pay"
        if since is not None and since < settings["cooldown_min"] * 60:
            return False, "compacted recently"
        return True, "the prompt cache is about to expire on an idle bot"
    if trigger == "bot":
        if not settings["bot_requests"]:
            return False, "bot requests are turned off"
        if isinstance(tokens, int) and tokens < MIN_TOKENS:
            return False, "the context is too small to compact"
        if since is not None and since < BOT_COOLDOWN_SECONDS:
            return False, "compacted less than two minutes ago"
        return True, "asked by the bot"
    if not settings["smart"]:
        return False, "smart compaction is off"
    if not isinstance(tokens, int):
        return False, "context use unknown"
    soft_limit = (
        soft if isinstance(soft, int) and not isinstance(soft, bool) and soft > 0
        else (int(hard * settings["soft_pct"] / 100)
              if settings["soft_pct"] != DEFAULTS["soft_pct"]
              else min(hard, FIRST_NUDGE_TOKENS))
    )
    if tokens < soft_limit:
        return False, f"{tokens_label(tokens)} is below the soft threshold {tokens_label(soft_limit)}"
    if since is not None and since < settings["cooldown_min"] * 60:
        return False, "compacted recently"
    if _thrashing(tokens, soft_limit, hard, last):
        return False, "the last compaction left the context near the threshold"
    return True, f"{tokens_label(tokens)} ≥ soft threshold {tokens_label(soft_limit)}"


def cache_warm(idle_seconds: float) -> bool:
    """The prompt cache is still alive (with CACHE_LAST_CALL_SECONDS to spare) *idle_seconds* after the last call."""
    return idle_seconds <= CACHE_TTL_SECONDS - CACHE_LAST_CALL_SECONDS


def cache_due(idle_seconds: float | None, settings: dict[str, Any]) -> bool:
    """An idle bot's prompt cache (measured from its last model call) is in the compaction window: from
    ``idle_cache_margin_min`` before it expires until CACHE_LAST_CALL_SECONDS before, after which the compaction
    would start on a cache that is gone (and pay the full write it was meant to avoid)."""
    if idle_seconds is None:
        return False
    return CACHE_TTL_SECONDS - settings["idle_cache_margin_min"] * 60 <= idle_seconds \
        <= CACHE_TTL_SECONDS - CACHE_LAST_CALL_SECONDS


def codex_limit(tokens: int | None) -> int:
    """The per-run limit that makes Codex compact before a checkpoint turn: half the current context (Codex
    compacts before a turn whose context is at or over the limit). The checkpoint asks for no tools, so the
    turn makes a single model call and the low limit cannot make Codex compact again inside it."""
    return max(CODEX_LIMIT_FLOOR, (tokens or 0) // 2)

"""0.12.54 smart early compaction and the per-bot context meter.

The hard limit (``compaction.hard_limit``, 400k by default) is what each CLI auto-compacts at by itself,
mid-turn if need be. Smart compaction lets a bot compact *earlier*, but only where it cannot hurt its
work: after a turn has finished, with its context above a soft threshold (``soft_pct`` of the hard
limit, 60% by default) and the bot at a natural break (``store.compaction_blockers`` is empty: no other
turn queued or running, no pending steer, no open question or approval card, no task in progress).
A bot may also ask for it (``desk compact``) when it judges it is at a good break; that request is
carried out after the turn that made it ends, unless a question or approval is open.

Bot Office performs the compaction as a turn of its own, between turns, never inside one: Claude Code's
``/compact`` (the PreCompact hook adds the keep/drop policy), and for Codex a one-line checkpoint turn
whose ``model_auto_compact_token_limit`` is set below the current context so Codex's own pre-turn
compaction runs with ``compact_prompt`` (verified on Codex 0.167.0; ``codex exec`` has no /compact).
Such a turn takes no steer (it is a slash turn), so a message sent meanwhile becomes the next turn.
Cursor, Antigravity and OpenCode keep their native behaviour: nothing here applies to them.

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
from .compaction import compact_token_limit, hard_limit, window_for

ENGINES = ("claude", "codex")  # the CLIs Bot Office can compact headless
TRIGGERS = ("hard", "smart", "bot", "manual")
TRIGGER_LABELS = {"hard": "auto at the hard limit", "smart": "smart", "bot": "asked by the bot", "manual": "manual"}
KEY = "compaction"
DEFAULTS: dict[str, Any] = {
    "smart": True,  # compact early at a natural break
    "soft_pct": 60,  # ... once context use reaches this share of the hard limit
    "bot_requests": True,  # `desk compact` is honoured
    "cooldown_min": 10,  # no smart compaction this soon after the last compaction of the bot
}
BOUNDS = {"soft_pct": (1, 95), "cooldown_min": (0, 1440)}
ENV = {"smart": "BOT_OFFICE_SMART_COMPACT", "soft_pct": "BOT_OFFICE_SMART_COMPACT_PCT",
       "bot_requests": "BOT_OFFICE_BOT_COMPACT", "cooldown_min": "BOT_OFFICE_SMART_COMPACT_COOLDOWN_MIN"}
BOT_COOLDOWN_SECONDS = 120  # a bot cannot have its session compacted more often than this
STATE_FILE = "context.json"
LOG_FILE = "compactions.jsonl"
CODEX_PROMPT = ("Bot-Office context checkpoint: your conversation is being compacted between turns. "
                "Do no work and use no tools. Reply with only: OK")
CODEX_LIMIT_FLOOR = 1_000
MIN_TOKENS = 2 * CODEX_LIMIT_FLOOR  # less than this is not worth a compaction turn
_lock = threading.Lock()


def _check(key: str, value: object) -> object:
    if key in ("smart", "bot_requests"):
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
            if key in ("smart", "bot_requests") else raw
        if key not in ("smart", "bot_requests"):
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
            for key in ("tokens", "window", "at"):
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


def forget_session(bot_dir: Path) -> None:
    """Reset session: the meter starts again (the last compaction and a request are dropped too)."""
    _change_state(bot_dir, lambda data: data.clear())


def request(bot_dir: Path, job_id: str, reason: str) -> dict[str, Any]:
    def change(data: dict) -> None:
        data["request"] = {"job_id": job_id, "reason": " ".join(reason.split())[:300], "at": _now()}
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
    path = data_dir / LOG_FILE
    with _lock:
        with contextlib.suppress(OSError):
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")

    def change(data: dict) -> None:
        if ran:
            data["last"] = {k: entry[k] for k in ("at", "trigger", "before", "after", "job_id")}
            if isinstance(after, int):
                data["tokens"], data["at"] = after, entry["at"]
    _change_state(bot_dir, change)
    return entry


def recent(data_dir: Path, bot_id: str, limit: int = 5) -> list[dict[str, Any]]:
    path = data_dir / LOG_FILE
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
    hard = hard_limit(window)
    settings = get(store)
    tokens = data.get("tokens") if same else None
    supported = engine in ENGINES
    return {
        "engine": engine, "supported": supported, "tokens": tokens if isinstance(tokens, int) else None,
        "window": window, "hard_limit": hard if supported else None,
        "soft_limit": int(hard * settings["soft_pct"] / 100) if supported and settings["smart"] else None,
        "percent": round(100 * tokens / hard, 1) if supported and isinstance(tokens, int) and hard else None,
        "updated_at": data.get("at") if same else None, "last_compaction": data.get("last"),
        "requested": bool(data.get("request")), "smart": settings["smart"], "soft_pct": settings["soft_pct"],
        "note": None if supported else "This engine compacts on its own; Bot Office does not track its context.",
    }


def decide(trigger: str, *, tokens: int | None, hard: int, settings: dict[str, Any], blockers: list[str],
           last: dict[str, Any] | None, now: datetime) -> tuple[bool, str]:
    """Whether to compact now, and why (or why not). Pure; the scheduler gathers the inputs."""
    if blockers:
        return False, "not at a natural break: " + ", ".join(blockers)
    since = None
    if isinstance(last, dict) and isinstance(last.get("at"), str):
        with contextlib.suppress(ValueError):
            since = (now - datetime.fromisoformat(last["at"])).total_seconds()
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
    soft = int(hard * settings["soft_pct"] / 100)
    if tokens < soft:
        return False, f"{tokens_label(tokens)} is below the soft threshold {tokens_label(soft)}"
    if since is not None and since < settings["cooldown_min"] * 60:
        return False, "compacted recently"
    after = last.get("after") if isinstance(last, dict) else None
    if isinstance(after, int) and after >= soft * 0.9 and tokens < after + hard // 4:
        # the last compaction could not bring it under the threshold: another one would not either
        return False, "the last compaction left the context near the threshold"
    return True, f"{tokens_label(tokens)} ≥ soft threshold {tokens_label(soft)}"


def codex_limit(tokens: int | None) -> int:
    """The per-run limit that makes Codex compact before a checkpoint turn: half the current context (Codex
    compacts before a turn whose context is at or over the limit). The checkpoint asks for no tools, so the
    turn makes a single model call and the low limit cannot make Codex compact again inside it."""
    return max(CODEX_LIMIT_FLOOR, (tokens or 0) // 2)

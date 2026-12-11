"""1.1.5 weekly quota pacing (shadow-first): measure API-equivalent spend & quota units, pause non-exempt
background work when ``pct_per_day * day_index_since_reset <= pct_of_weekly_quota_used``.

1.1.6 subscription-aware: only providers with a weekly subscription quota (Claude and
Antigravity by default; overridable per provider in settings) can ever be held. OpenCode
has no subscription — it is free/provider-rate-limited — so it is exempt and its usage
never calibrates or trips pacing, however it is configured.
"""
from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
from typing import Any

from . import usage
from .cron import to_cron_time
from .slash import decode_slash

log = logging.getLogger("botoffice.weekly_pacing")

KEY = "weekly_pacing"
NOTICE_KEY = "weekly_pacing.notice."  # + provider -> NY day notice was posted
GUARD_NOTICE_KEY = "weekly_pacing.guard_notice."  # + provider -> NY day guard warning was logged
PREFIX = "weekly-paced: "
WEEKLY_HIT_MIN_SECONDS = 12 * 3600  # resets > 12h away indicate a weekly (not 5h) quota hit
WEEK_SECONDS = 7 * 86400

DEFAULT_PRICES: dict[str, dict[str, float]] = {
    "neon": {"fresh_input": 2.0, "cache_read": 0.5, "cache_write": 2.5, "output": 12.0},
    "hydrogen": {"fresh_input": 0.5, "cache_read": 0.125, "cache_write": 0.625, "output": 3.0},
    "carbon": {"fresh_input": 2.0, "cache_read": 0.5, "cache_write": 2.5, "output": 12.0},
    "opus": {"fresh_input": 15.0, "cache_read": 1.5, "cache_write": 18.75, "output": 75.0},
    "sonnet": {"fresh_input": 3.0, "cache_read": 0.3, "cache_write": 3.75, "output": 15.0},
    "haiku": {"fresh_input": 1.0, "cache_read": 0.1, "cache_write": 1.25, "output": 5.0},
    "fable": {"fresh_input": 15.0, "cache_read": 1.5, "cache_write": 18.75, "output": 75.0},
    "default": {"fresh_input": 2.0, "cache_read": 0.5, "cache_write": 2.5, "output": 12.0},
}

DEFAULT_WEIGHTS: dict[str, Any] = {
    "fresh_input": 1.0,
    "cache_read": 0.25,
    "cache_write": 1.25,
    "output": 8.0,
    "model_multiplier": {
        "hydrogen": 0.25,
        "neon": 1.0,
        "carbon": 1.0,
        "opus": 1.67,
        "sonnet": 1.0,
        "haiku": 0.33,
        "fable": 4.0,
        "default": 1.0,
    },
}

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "mode": "shadow",  # "shadow" or "enforce"; ships in shadow mode
    "pct_per_day": 20.0,
    "unknown_usage_max_pct": 20.0,
    "prices": copy.deepcopy(DEFAULT_PRICES),
    "weights": copy.deepcopy(DEFAULT_WEIGHTS),
    "providers": {},
}

MODES = ("shadow", "enforce")
BOUNDS = {"pct_per_day": (1.0, 100.0), "unknown_usage_max_pct": (0.0, 100.0)}

# Providers whose weekly quota pacing may hold work. OpenCode is deliberately absent:
# it has no subscription (free, rate-limited by the provider), so it is never paced here.
DEFAULT_SUBSCRIPTION_PROVIDERS = frozenset({"claude", "antigravity"})


def is_subscription_provider(provider: str | None, settings: dict[str, Any] | None = None) -> bool:
    """True only for providers with a weekly subscription quota that pacing may enforce.

    A per-provider ``subscription`` flag in settings overrides the default allowlist, so a
    future subscription provider can opt in (or Claude/Antigravity opt out) without code.
    """
    if not provider:
        return False
    if settings:
        prov_cfg = (settings.get("providers") or {}).get(provider) or {}
        flag = prov_cfg.get("subscription") if isinstance(prov_cfg, dict) else None
        if isinstance(flag, bool):
            return flag
    return str(provider).lower() in DEFAULT_SUBSCRIPTION_PROVIDERS


def _is_num(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _check_scalar(key: str, value: object) -> object:
    if key == "enabled":
        if not isinstance(value, bool):
            raise ValueError("enabled must be true or false")
        return value
    if key == "mode":
        if value not in MODES:
            raise ValueError("mode must be 'shadow' or 'enforce'")
        return value
    low, high = BOUNDS[key]
    if not _is_num(value) or not low <= float(value) <= high:
        raise ValueError(f"{key} must be a number from {low} to {high}")
    return float(value)


def _merge_prices(base: dict[str, dict[str, float]], raw: object) -> dict[str, dict[str, float]]:
    out = copy.deepcopy(base)
    if not isinstance(raw, dict):
        return out
    for fam, entry in raw.items():
        if not isinstance(fam, str) or not isinstance(entry, dict):
            continue
        target = out.setdefault(fam, dict(DEFAULT_PRICES["default"]))
        for k in ("fresh_input", "cache_read", "cache_write", "output"):
            val = entry.get(k)
            if _is_num(val) and float(val) >= 0:
                target[k] = float(val)
    return out


def _merge_weights(base: dict[str, Any], raw: object) -> dict[str, Any]:
    out = copy.deepcopy(base)
    if not isinstance(raw, dict):
        return out
    for k in ("fresh_input", "cache_read", "cache_write", "output"):
        val = raw.get(k)
        if _is_num(val) and float(val) >= 0:
            out[k] = float(val)
    mults = raw.get("model_multiplier")
    if isinstance(mults, dict):
        for fam, val in mults.items():
            if isinstance(fam, str) and _is_num(val) and float(val) >= 0:
                out["model_multiplier"][fam] = float(val)
    return out


def _merge_providers(raw: object) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return out
    for prov, entry in raw.items():
        if not isinstance(prov, str) or not isinstance(entry, dict):
            continue
        clean: dict[str, Any] = {}
        anchor = entry.get("reset_anchor")
        if isinstance(anchor, str) and anchor.strip():
            with contextlib.suppress(ValueError):
                dt = datetime.fromisoformat(anchor.strip())
                clean["reset_anchor"] = (dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)).isoformat()
        for num_key in ("calibrated_weekly_usd", "calibrated_weekly_units"):
            val = entry.get(num_key)
            if _is_num(val) and float(val) > 0:
                clean[num_key] = float(val)
        hit = entry.get("last_hit_at")
        if isinstance(hit, str) and hit.strip():
            clean["last_hit_at"] = hit.strip()
        sub = entry.get("subscription")
        if isinstance(sub, bool):
            clean["subscription"] = sub
        if clean:
            out[prov] = clean
    return out


def defaults() -> dict[str, Any]:
    out = copy.deepcopy(DEFAULTS)
    raw_mode = os.environ.get("BOT_OFFICE_WEEKLY_PACING_MODE", "").strip().lower()
    if raw_mode in MODES:
        out["mode"] = raw_mode
    raw_pct = os.environ.get("BOT_OFFICE_WEEKLY_PACING_PCT_PER_DAY", "").strip()
    if raw_pct:
        with contextlib.suppress(ValueError):
            out["pct_per_day"] = _check_scalar("pct_per_day", float(raw_pct))
    return out


def load(raw: str | None) -> dict[str, Any]:
    settings = defaults()
    try:
        saved = json.loads(raw) if raw else {}
    except ValueError:
        saved = {}
    if not isinstance(saved, dict):
        return settings
    for key in ("enabled", "mode", "pct_per_day", "unknown_usage_max_pct"):
        if key in saved:
            with contextlib.suppress(ValueError):
                settings[key] = _check_scalar(key, saved[key])
    if "prices" in saved:
        settings["prices"] = _merge_prices(settings["prices"], saved["prices"])
    if "weights" in saved:
        settings["weights"] = _merge_weights(settings["weights"], saved["weights"])
    if "providers" in saved:
        settings["providers"] = _merge_providers(saved["providers"])
    return settings


def read(db: sqlite3.Connection) -> dict[str, Any]:
    row = db.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    return load(row[0] if row else None)


def get(store) -> dict[str, Any]:
    return load(store.get_meta(KEY))


def update(store, changes: dict[str, Any]) -> dict[str, Any]:
    current = get(store)
    for key in ("enabled", "mode", "pct_per_day", "unknown_usage_max_pct"):
        if key in changes and changes[key] is not None:
            current[key] = _check_scalar(key, changes[key])
    if "prices" in changes and changes["prices"] is not None:
        current["prices"] = _merge_prices(current["prices"], changes["prices"])
    if "weights" in changes and changes["weights"] is not None:
        current["weights"] = _merge_weights(current["weights"], changes["weights"])
    if "providers" in changes and changes["providers"] is not None:
        merged = dict(current["providers"])
        for prov, entry in _merge_providers(changes["providers"]).items():
            merged[prov] = {**merged.get(prov, {}), **entry}
        current["providers"] = merged
    store.set_meta(KEY, json.dumps(current))
    release_held(store)
    return get(store)


def model_family(model: str | None) -> str:
    text = (model or "").strip().lower()
    for fam in ("hydrogen", "neon", "carbon", "opus", "sonnet", "haiku", "fable"):
        if fam in text:
            return fam
    return "default"


def _int_val(usage_dict: dict[str, Any], *keys: str) -> int:
    for k in keys:
        val = usage_dict.get(k)
        if _is_num(val) and float(val) >= 0:
            return int(val)
    return 0


def run_cost(
    provider: str | None,
    model: str | None,
    usage_dict: dict[str, Any] | None,
    prices: dict[str, dict[str, float]],
    weights: dict[str, Any],
) -> tuple[float, float] | None:
    """Return (api_equivalent_usd, quota_units) for one run, or None when usage is unknown."""
    if not isinstance(usage_dict, dict) or not usage_dict:
        return None
    has_tokens = any(
        _is_num(usage_dict.get(k))
        for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    )
    reported_cost = usage_dict.get("cost_usd")
    has_cost = _is_num(reported_cost) and float(reported_cost) > 0
    if not has_tokens and not has_cost:
        return None

    fam = model_family(model)
    price = prices.get(fam) or prices.get("default") or DEFAULT_PRICES["default"]
    mults = weights.get("model_multiplier") if isinstance(weights.get("model_multiplier"), dict) else {}
    mult = float(mults.get(fam, mults.get("default", 1.0)))

    raw_input = _int_val(usage_dict, "input_tokens")
    cache_read = _int_val(usage_dict, "cache_read_input_tokens", "cache_read_tokens")
    cache_write = _int_val(usage_dict, "cache_creation_input_tokens", "cache_write_tokens")
    output = _int_val(usage_dict, "output_tokens") + _int_val(usage_dict, "reasoning_tokens")

    if (provider or "").lower() == "antigravity":
        # Antigravity's input_tokens already includes cache_read_tokens
        fresh_input = max(0, raw_input - cache_read)
    else:
        fresh_input = raw_input

    api_usd = (
        fresh_input * price.get("fresh_input", 0.0)
        + cache_read * price.get("cache_read", 0.0)
        + cache_write * price.get("cache_write", 0.0)
        + output * price.get("output", 0.0)
    ) / 1_000_000.0
    if api_usd == 0.0 and has_cost:
        api_usd = float(reported_cost)

    quota_units = mult * (
        fresh_input * float(weights.get("fresh_input", 1.0))
        + cache_read * float(weights.get("cache_read", 0.25))
        + cache_write * float(weights.get("cache_write", 1.25))
        + output * float(weights.get("output", 8.0))
    )
    return api_usd, quota_units


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    with contextlib.suppress(ValueError):
        dt = datetime.fromisoformat(raw)
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return None


def window_bounds(anchor_iso: str | None, stamp: datetime) -> tuple[datetime, datetime, int, datetime]:
    """Return (window_start, window_end, day_index 1..7, next_rollover) in UTC."""
    now_utc = stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)
    anchor = _parse_iso(anchor_iso)
    if anchor is None:
        local = now_utc.astimezone(usage.DAY_TZ)
        monday = local.date() - timedelta(days=local.weekday())
        anchor = datetime.combine(monday, time(0), usage.DAY_TZ).astimezone(UTC)
    delta_secs = (now_utc - anchor).total_seconds()
    week_offset = int(delta_secs // WEEK_SECONDS)
    start = anchor + timedelta(days=7 * week_offset)
    end = start + timedelta(days=7)
    elapsed_days = max(0, int((now_utc - start).total_seconds() // 86400))
    day_index = min(7, elapsed_days + 1)
    next_rollover = min(end, start + timedelta(days=day_index))
    return start, end, day_index, next_rollover


def summarize_provider(
    db: sqlite3.Connection,
    provider: str,
    stamp: datetime,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    settings = settings or read(db)
    prov_cfg = (settings.get("providers") or {}).get(provider) or {}
    start, end, day_index, next_rollover = window_bounds(prov_cfg.get("reset_anchor"), stamp)
    now_utc = stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)

    all_runs = usage.runs(db, start, now_utc, skip_gate=True)
    items = [r for r in all_runs if (r.get("provider") or "") == provider]
    turns = len(items)
    unknown_runs = 0
    api_usd = 0.0
    quota_units = 0.0
    for item in items:
        cost = run_cost(provider, item.get("model"), item.get("usage"), settings["prices"], settings["weights"])
        if cost is None:
            unknown_runs += 1
        else:
            api_usd += cost[0]
            quota_units += cost[1]

    unknown_pct = round(100.0 * unknown_runs / turns, 2) if turns else 0.0
    allowance_pct = min(100.0, float(settings["pct_per_day"]) * day_index)

    cal_usd = prov_cfg.get("calibrated_weekly_usd")
    cal_units = prov_cfg.get("calibrated_weekly_units")
    pct_usd = round(100.0 * api_usd / cal_usd, 2) if _is_num(cal_usd) and float(cal_usd) > 0 else None
    pct_units = round(100.0 * quota_units / cal_units, 2) if _is_num(cal_units) and float(cal_units) > 0 else None

    pcts = [p for p in (pct_usd, pct_units) if p is not None]
    pct_used = max(pcts) if pcts else None
    calibrated = pct_used is not None
    guard_tripped = turns > 0 and unknown_pct > float(settings["unknown_usage_max_pct"])
    over_allowance = calibrated and pct_used >= allowance_pct

    subscription = is_subscription_provider(provider, settings)
    configured_mode = settings["mode"]
    effective_mode = (
        "exempt"
        if not subscription
        else "enforce"
        if settings["enabled"] and configured_mode == "enforce" and calibrated and not guard_tripped
        else "shadow"
    )
    return {
        "provider": provider,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "day_index": day_index,
        "next_rollover": next_rollover.isoformat(),
        "allowance_pct": round(allowance_pct, 2),
        "turns": turns,
        "unknown_runs": unknown_runs,
        "unknown_pct": unknown_pct,
        "api_usd": round(api_usd, 4),
        "quota_units": round(quota_units, 1),
        "calibrated_weekly_usd": cal_usd,
        "calibrated_weekly_units": cal_units,
        "pct_usd": pct_usd,
        "pct_units": pct_units,
        "pct_used": pct_used,
        "calibrated": calibrated,
        "guard_tripped": guard_tripped,
        "over_allowance": over_allowance,
        "configured_mode": configured_mode,
        "effective_mode": effective_mode,
        "subscription": subscription,
        "enforceable": subscription,
        "exempt_reason": None if subscription else "no subscription (free/provider-limited)",
    }


def is_exempt(db: sqlite3.Connection, job_row: sqlite3.Row) -> bool:
    """Owner chat/steer/Start/Reply, owner-priority tasks, urgent tasks, and compaction turns are never held."""
    slash = decode_slash(job_row["slash"]) if "slash" in job_row.keys() else None
    if isinstance(slash, dict) and slash.get("trigger"):
        return True
    source = job_row["source"] or ""
    auto_kind = job_row["auto_kind"]
    if source in ("chat", "api") and not auto_kind:
        return True
    if source == "assignment" and not auto_kind:
        from .assignments import USER_PRIORITY
        if (job_row["priority"] or 0) >= USER_PRIORITY:
            return True
    assignment_id = job_row["assignment_id"]
    if assignment_id:
        row = db.execute("SELECT priority FROM assignments WHERE id=?", (assignment_id,)).fetchone()
        if row is not None and (row["priority"] or "").lower() == "urgent":
            return True
    return False


def gate(db: sqlite3.Connection, job_id: str, stamp: datetime) -> tuple[str, datetime] | None:
    """Return (why, until) if non-exempt job *job_id* must be held by weekly pacing; else None."""
    settings = read(db)
    if not settings["enabled"]:
        return None
    job = db.execute(
        "SELECT id, bot_id, provider, source, auto_kind, priority, assignment_id, slash FROM jobs WHERE id=?",
        (job_id,),
    ).fetchone()
    if job is None or not job["provider"] or is_exempt(db, job):
        return None
    if not is_subscription_provider(job["provider"], settings):
        return None  # no subscription quota to pace (e.g. free OpenCode): never held
    summary = summarize_provider(db, job["provider"], stamp, settings)
    if summary["guard_tripped"] and settings["mode"] == "enforce":
        day = usage.day_key(stamp)
        key = GUARD_NOTICE_KEY + str(job["provider"])
        seen = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if not seen or seen[0] != day:
            db.execute("INSERT INTO meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, day))
            log.warning("weekly pacing stayed in shadow for %s: %.1f%% unknown usage (> %.1f%%)",
                        job["provider"], summary["unknown_pct"], settings["unknown_usage_max_pct"])
        return None
    if not summary["over_allowance"]:
        return None
    why = (f"{job['provider']} weekly spend {summary['pct_used']:.1f}% reached day-{summary['day_index']} "
           f"allowance {summary['allowance_pct']:.1f}% (${summary['api_usd']:.2f})")
    if summary["effective_mode"] != "enforce":
        log.info("weekly pacing [shadow] would hold %s (%s): %s", job_id, job["source"], why)
        return None
    until = _parse_iso(summary["next_rollover"]) or (stamp + timedelta(days=1))
    return why, until


def notice_line(provider: str, why: str, until: datetime) -> str:
    return (f"Weekly pacing ({provider}): {why}. Non-urgent background work waits until "
            f"{to_cron_time(until).strftime('%a %-I:%M %p')} ET (owner chat and urgent tasks still run). "
            "(Shown once a day per provider.)")


def hold(db: sqlite3.Connection, job_id: str, why: str, until: datetime, stamp: datetime) -> None:
    """Hold *job_id* until *until* without dropping it; post one chat notice per provider per New York day."""
    from . import continuation
    row = db.execute("SELECT bot_id, provider, source, failure_kind FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return
    db.execute(
        "UPDATE jobs SET not_before=?, held_kind=CASE WHEN failure_kind=? THEN held_kind ELSE failure_kind END, "
        "failure_kind=?, error=?, held_at=COALESCE(held_at, ?) WHERE id=?",
        (until.isoformat(), continuation.HELD, continuation.HELD, f"held: {PREFIX}{why}", stamp.isoformat(), job_id),
    )
    if not row["bot_id"] or not db.execute("SELECT 1 FROM bots WHERE id=?", (row["bot_id"],)).fetchone():
        return
    provider = row["provider"] or "unknown"
    day, key = usage.day_key(stamp), NOTICE_KEY + provider
    seen = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if seen and seen[0] == day:
        return
    db.execute("INSERT INTO meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, day))
    db.execute(
        "INSERT INTO messages (bot_id,role,source,text,job_id,created_at,attachments) VALUES (?,?,?,?,?,?,'[]')",
        (row["bot_id"], "system", row["source"] or "chat", notice_line(provider, why, until), job_id, stamp.isoformat()),
    )


def is_weekly_paced(error: str | None) -> bool:
    return (error or "").removeprefix("held: ").startswith(PREFIX)


def release_held(store, provider: str | None = None) -> int:
    """Release weekly-paced queued jobs (after a reset, rollover, or settings update) so claim re-checks them."""
    from . import continuation
    like_pat = f"held: {PREFIX}%"
    with closing(store._connect()) as db:
        if provider:
            count = db.execute(
                "UPDATE jobs SET not_before=NULL WHERE status='queued' AND failure_kind=? AND error LIKE ? AND provider=?",
                (continuation.HELD, like_pat, provider),
            ).rowcount
        else:
            count = db.execute(
                "UPDATE jobs SET not_before=NULL WHERE status='queued' AND failure_kind=? AND error LIKE ?",
                (continuation.HELD, like_pat),
            ).rowcount
        db.commit()
        return count


def record_usage_hit(store, provider: str | None, reset_at: datetime | None, stamp: datetime | None = None) -> bool:
    """Record a weekly reset anchor & calibration estimate when *reset_at* is > 12h away."""
    if not provider or reset_at is None:
        return False
    if not is_subscription_provider(provider, get(store)):
        return False  # free/no-subscription providers (e.g. OpenCode) never calibrate pacing
    now_utc = (stamp or datetime.now(UTC))
    now_utc = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
    reset_utc = reset_at.replace(tzinfo=UTC) if reset_at.tzinfo is None else reset_at.astimezone(UTC)
    if (reset_utc - now_utc).total_seconds() <= WEEKLY_HIT_MIN_SECONDS:
        return False

    settings = get(store)
    with closing(store._connect()) as db:
        summary = summarize_provider(db, provider, now_utc, settings)
    entry: dict[str, Any] = {
        "reset_anchor": reset_utc.isoformat(),
        "last_hit_at": now_utc.isoformat(),
    }
    if summary["api_usd"] > 0:
        entry["calibrated_weekly_usd"] = round(summary["api_usd"], 4)
    if summary["quota_units"] > 0:
        entry["calibrated_weekly_units"] = round(summary["quota_units"], 1)
    update(store, {"providers": {provider: entry}})
    return True


def meter(store, stamp: datetime | None = None) -> dict[str, Any]:
    now_utc = (stamp or datetime.now(UTC))
    now_utc = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
    settings = get(store)
    with closing(store._connect()) as db:
        rows = db.execute("SELECT DISTINCT provider FROM jobs WHERE provider IS NOT NULL AND provider != ''").fetchall()
        seen = {r[0] for r in rows}
    providers = sorted(seen | set((settings.get("providers") or {}).keys()) | {"antigravity", "claude", "opencode"})
    with closing(store._connect()) as db:
        items = {prov: summarize_provider(db, prov, now_utc, settings) for prov in providers}
    return {
        "enabled": settings["enabled"],
        "mode": settings["mode"],
        "pct_per_day": settings["pct_per_day"],
        "unknown_usage_max_pct": settings["unknown_usage_max_pct"],
        "providers": items,
    }


def view(store) -> dict[str, Any]:
    return {**get(store), "defaults": defaults()}

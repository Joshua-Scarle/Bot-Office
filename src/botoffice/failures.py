"""Provider failure classification, reset-time parsing and the retry policy (pure functions).

A failed turn is classified into one *kind*; the kind decides the chat line and whether
the scheduler retries the same job row later (see ``retry_at``).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

USAGE_LIMIT = "usage_limit"
AUTH = "auth"
TIMEOUT = "timeout"
PROVIDER_ERROR = "provider_error"
TOOL_DENIED = "tool_denied"
INTERRUPTED = "interrupted"
LAUNCH = "launch"
INCOMPLETE = "incomplete"
# 0.11.0: an unattended run refused before launch (no proven action gate; before 1.0.14 also the daily budget)
GATE = "gate"
BUDGET = "budget"
KINDS = (USAGE_LIMIT, AUTH, TIMEOUT, PROVIDER_ERROR, TOOL_DENIED, INTERRUPTED, LAUNCH, GATE, BUDGET)

DISPLAY_TZ = ZoneInfo("America/New_York")
ERROR_TEXT_LIMIT = 300

USAGE_TERMS = (
    "usage limit", "hit your limit", "hit your 5-hour limit", "5-hour limit", "weekly limit",
    "rate limit", "rate_limit", "too many requests", "quota", "out of credits", "limit reached",
    "limit exceeded", "resource_exhausted", "insufficient credits",
)
AUTH_TERMS = (
    "not logged in", "signed out", "unauthorized", "not authenticated", "authentication",
    "invalid api key", "invalid_api_key", "api key", "please log in", "please login", "login required",
    "oauth token", "credentials",
)
DENIED_TERMS = ("permission denied by", "tool use was denied", "denied by policy", "not permitted to use")
TRANSIENT_TERMS = (
    "overloaded", "network", "connection", "econnreset", "etimedout", "timed out", "temporarily",
    "503", "502", "500", "504", "529", "internal server error", "bad gateway", "service unavailable",
    "socket", "fetch failed",
)

# Retry policy: kind -> delays before each automatic retry (len = max retries).
PROVIDER_DELAYS = (timedelta(minutes=2), timedelta(minutes=10))
TIMEOUT_DELAYS = (timedelta(seconds=0),)
USAGE_MAX_RETRIES = 2  # retries of a usage-limit park whose reset time the provider stated
USAGE_FALLBACK = timedelta(minutes=30)  # kept for callers; the no-reset schedule is USAGE_FALLBACK_DELAYS
# 1.1.2: a usage limit with no stated reset retries on a longer schedule (7 retries over 5h45m) that
# outlasts a 5-hour subscription window instead of giving up after 1 hour
USAGE_FALLBACK_DELAYS = (timedelta(minutes=15), timedelta(minutes=30), timedelta(minutes=60), timedelta(minutes=60),
                         timedelta(minutes=60), timedelta(minutes=60), timedelta(minutes=60))
# 1.1.2: usage-limit parks have their own rolling-hour bucket (store.requeue), so a provider-wide quota
# outage that parks every bot at once never exhausts max_retries_per_hour for the other retry kinds
USAGE_PARK_MAX_PER_HOUR = 500  # all jobs together
USAGE_GRACE = timedelta(minutes=2)
USAGE_MAX_WAIT = timedelta(days=7)
# 1.0.2: a job whose login-status probe got no answer (a busy host) is re-queued on its own budget:
# job_attempts rows with kind LOGIN_PROBE and jobs.probe_attempts, not jobs.attempts (usage-limit parking
# and provider-error retries) and not the shared hourly automatic-retry cap (max_retries_per_hour)
LOGIN_PROBE = "login_probe"
LOGIN_PROBE_DELAYS = (timedelta(minutes=2), timedelta(minutes=5), timedelta(minutes=10))
LOGIN_PROBE_MAX_PER_HOUR = 30  # all jobs together
NEVER_RETRIED = (AUTH, "needs_login", TOOL_DENIED, LAUNCH, INCOMPLETE, "cancelled", INTERRUPTED, GATE, BUDGET)


STATUS_LINE = re.compile(r"\s*BOT-OFFICE-STATUS:\s*(done|not_done|continue|blocked|waiting_on_user|waiting_on_bot)\b\s*(?:[-\u2013\u2014:]+\s*)?(.*)",
                         re.IGNORECASE)
NOT_DONE_LABELS = {"not_done": "Not done", "blocked": "Not done (blocked)", "waiting_on_user": "Not done (waiting on you)",
                   # 0.10.0 (assignments): another step follows / another bot has to answer first
                   "continue": "Not done (continuing)", "waiting_on_bot": "Not done (waiting on another bot)"}


def split_status(reply: str) -> tuple[str, str, str]:
    """Strip a final ``BOT-OFFICE-STATUS: <state> — <reason>`` line from *reply*.

    Returns (reply without the line, state, reason); state is "unverified" without a line."""
    lines = reply.rstrip().split("\n")
    match = STATUS_LINE.fullmatch(lines[-1].strip().strip("*`")) if lines else None
    if not match:
        return reply, "unverified", ""
    return "\n".join(lines[:-1]).rstrip(), match.group(1).lower(), match.group(2).strip().strip("*`").strip()


# 0.12.16: a "done" counts as verified only when its status line says what was checked and how
NO_OP_DONE = re.compile(r"(?:nothing|no)\s+(?:new|to report|changed|to do|found)\b", re.IGNORECASE)
MIN_EVIDENCE_WORDS = 3


def judge_evidence(state: str, reason: str) -> tuple[int | None, str]:
    """(verified, evidence) for a finished turn that ended with *state*. verified is None for states
    that claim nothing (not_done, blocked, no status line: that one is "unverified" already); 1 for a
    done whose reason says what was checked (three words or more, or a quiet "nothing new"); 0 for a
    bare done. evidence is the text shown with it."""
    if state != "done":
        return None, ""
    reason = reason.strip()
    if len(reason.split()) >= MIN_EVIDENCE_WORDS or NO_OP_DONE.match(re.sub(r"^[\W_]+", "", reason)):
        return 1, reason
    return 0, ""


REDACTED = "[redacted]"
_BEARER = re.compile(r"(?i)\b(bearer\s+)[^\s\"',;]{6,}")
_KEY_VALUE = re.compile(r"(?i)\b((?:x-)?api[_-]?key|access[_-]?token|auth[_-]?token|token|secret|password|passwd|"
                        r"authorization|client[_-]?secret)(\s*[:=]\s*[\"']?)([^\s\"',;]{6,})")
_PREFIXED = re.compile(r"\b(?:sk|pk|rk|xai|ghp|gho|ghs|github_pat|glpat|hf)[-_][A-Za-z0-9_-]{8,}|\bAKIA[0-9A-Z]{16}\b")
_LONG = re.compile(r"[A-Za-z0-9+/=_.-]{32,}")


def _long_token(match: re.Match[str]) -> str:
    word = match.group(0)
    if all(len(part) < 32 for part in word.split("/")):
        return word  # a path, not a token
    if any(c.isdigit() for c in word) and any(c.isalpha() for c in word):
        return REDACTED
    return word


def redact(text: str | None) -> str:
    """*text* with obvious secrets (bearer tokens, key=value credentials, sk-/ghp_-style keys,
    long hex or base64 runs) replaced by ``[redacted]``. Failure text reaches chat and the DB."""
    text = _BEARER.sub(lambda m: m.group(1) + REDACTED, text or "")
    text = _KEY_VALUE.sub(lambda m: m.group(1) + m.group(2) + REDACTED, text)
    text = _PREFIXED.sub(REDACTED, text)
    return _LONG.sub(_long_token, text)


def clip(text: str | None, limit: int = ERROR_TEXT_LIMIT) -> str:
    """One line of at most *limit* characters with secrets redacted."""
    text = redact(" ".join((text or "").split()))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def classify(text: str | None, exit_code: int | None, api_status: int | None = None) -> str:
    """The failure kind of a run that did not succeed."""
    lowered = (text or "").lower()
    if api_status == 429 or any(term in lowered for term in USAGE_TERMS):
        return USAGE_LIMIT
    if api_status in (401, 403) or any(term in lowered for term in AUTH_TERMS):
        return AUTH
    if exit_code == 124 or "job timed out" in lowered:
        return TIMEOUT
    if any(term in lowered for term in DENIED_TERMS):
        return TOOL_DENIED
    if exit_code is None and ("launch failed" in lowered or "executable not found" in lowered):
        return LAUNCH
    return PROVIDER_ERROR


def is_transient(text: str | None, exit_code: int | None, api_status: int | None = None) -> bool:
    """A provider error worth repeating as-is (network, 5xx, overloaded, killed by a signal)."""
    if exit_code is not None and exit_code < 0:
        return True
    if api_status is not None and api_status >= 500:
        return True
    lowered = (text or "").lower()
    return any(term in lowered for term in TRANSIENT_TERMS)


_ZONE = r"(?:\s*\(([A-Za-z_]+(?:/[A-Za-z_+\-0-9]+)*)\))?"
_TIME = r"(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?"
_MONTHS = {name[:3]: number for number, name in enumerate(
    ("january february march april may june july august september october november december").split(), 1)}
_DATE = r"(?:(\d{4})-(\d{2})-(\d{2})|([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?)"
RE_IN = re.compile(r"(?:try again|retry|resets?)\s+in\s+(\d+(?:\.\d+)?)\s*(second|sec|minute|min|hour|hr|day)s?", re.I)
# 1.1.2: compact and compound durations ("Resets in 2h37m9s.", "1d 2h 3m", "2 hours and 15 minutes",
# "available in about 2h 5m"); RE_IN stays exported for older callers
_RE_IN_START = re.compile(r"(?:try again|retry|resets?|available)\s+in\s+(?:about\s+)?", re.I)
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-zA-Z])",
                            re.I)
_DURATION_SEP = re.compile(r"\s*,?\s*(?:and\b\s*)?", re.I)
_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}
RE_AFTER = re.compile(r"retry[-_ ]after[\"']?\s*[:=]\s*(\d+)", re.I)
RE_DATE_AT = re.compile(r"(?:resets?|try again|available)\s+(?:on\s+|at\s+)?" + _DATE + r"(?:,|\s+at)?\s+" + _TIME + _ZONE, re.I)
RE_AT = re.compile(r"(?:resets?|try again)\s+(?:at\s+)?" + _TIME + _ZONE, re.I)


def _zone(name: str | None) -> ZoneInfo:
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return DISPLAY_TZ


def _hour(hour: str, minute: str | None, meridiem: str | None) -> tuple[int, int] | None:
    h, m = int(hour), int(minute or 0)
    if meridiem:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if meridiem.lower().startswith("p") else 0)
    elif minute is None:
        return None  # a bare number is not a time
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h, m


def _duration_after(text: str, pos: int) -> float | None:
    """Seconds of the chained duration tokens starting at *pos* ("2h37m9s", "2 hours and 15 minutes");
    None when there is none or it adds up to zero."""
    total, found = 0.0, False
    while True:
        part = _DURATION_PART.match(text, pos)
        if not part:
            break
        found = True
        total += float(part.group(1)) * _UNIT_SECONDS[part.group(2)[0].lower()]
        pos = part.end()
        sep = _DURATION_SEP.match(text, pos)
        pos = sep.end() if sep else pos
    return total if found and total > 0 else None


def parse_reset(text: str | None, now: datetime) -> datetime | None:
    """When a usage limit lifts, from the provider's own message; None if not stated.

    Times are read in the zone the message names, else America/New_York; a time of day
    already past rolls over to the next day.
    """
    if not text:
        return None
    if match := RE_AFTER.search(text):
        return now + timedelta(seconds=int(match.group(1)))
    for match in _RE_IN_START.finditer(text):
        seconds = _duration_after(text, match.end())
        if seconds is not None:
            return now + timedelta(seconds=seconds)
    if match := RE_DATE_AT.search(text):
        y, mo, d, month_name, day, year2, hour, minute, meridiem, zone_name = match.groups()
        clock = _hour(hour, minute, meridiem)
        zone = _zone(zone_name)
        local_now = now.astimezone(zone)
        if clock:
            try:
                if y:
                    date = datetime(int(y), int(mo), int(d), *clock, tzinfo=zone)
                else:
                    month = _MONTHS.get(month_name[:3].lower())
                    if month is None:
                        raise ValueError
                    date = datetime(int(year2 or local_now.year), month, int(day), *clock, tzinfo=zone)
                    if not year2 and date < local_now - timedelta(days=1):
                        date = date.replace(year=date.year + 1)
                return date
            except ValueError:
                pass
    if match := RE_AT.search(text):
        hour, minute, meridiem, zone_name = match.groups()
        clock = _hour(hour, minute, meridiem)
        if clock:
            zone = _zone(zone_name)
            local_now = now.astimezone(zone)
            moment = local_now.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
            if moment <= local_now:
                moment += timedelta(days=1)
            return moment
    return None


def show_time(moment: datetime, now: datetime | None = None) -> str:
    """``6:10 PM ET`` (with the weekday/date when it is not today)."""
    local = moment.astimezone(DISPLAY_TZ)
    text = local.strftime("%I:%M %p").lstrip("0") + " ET"
    if now is not None and local.date() != now.astimezone(DISPLAY_TZ).date():
        text = local.strftime("%a %b ") + str(local.day) + ", " + text
    return text


def retry_at(kind: str, retries_done: int, reset: datetime | None, now: datetime) -> datetime | None:
    """When to retry automatically after a failure of *kind*; None means do not retry.

    1.1.2: the answer is always in UTC (not_before is compared as UTC text in places); a usage limit
    without a stated reset follows USAGE_FALLBACK_DELAYS, one with a reset keeps USAGE_MAX_RETRIES."""
    now = _aware(now)
    if kind == USAGE_LIMIT:
        if reset is None:
            if retries_done < len(USAGE_FALLBACK_DELAYS):
                return now + USAGE_FALLBACK_DELAYS[retries_done]
            return None
        if retries_done >= USAGE_MAX_RETRIES:
            return None
        reset = _aware(reset)
        if reset - now > USAGE_MAX_WAIT:
            return None
        return (max(reset, now) + USAGE_GRACE).astimezone(UTC)
    if kind == PROVIDER_ERROR and retries_done < len(PROVIDER_DELAYS):
        return now + PROVIDER_DELAYS[retries_done]
    if kind == TIMEOUT and retries_done < len(TIMEOUT_DELAYS):
        return now + TIMEOUT_DELAYS[retries_done]
    return None


def _aware(moment: datetime) -> datetime:
    """*moment* in UTC; a naive one is taken as UTC."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def login_probe_retry_at(probes_done: int, now: datetime) -> datetime | None:
    """When to re-queue a job whose login probe got no answer; None past LOGIN_PROBE_DELAYS."""
    return now + LOGIN_PROBE_DELAYS[probes_done] if probes_done < len(LOGIN_PROBE_DELAYS) else None


def login_probe_gave_up(tries: int) -> str:
    """The ending of a job that stops re-queuing for an unanswered login probe."""
    return (f"; gave up after {tries} attempt{'s' if tries != 1 else ''} of this job (the host may be overloaded). "
            "The login itself was not reported as signed out; retry the job when the host is less busy")


KIND_LABELS = {
    USAGE_LIMIT: "usage limit",
    AUTH: "sign-in problem",
    TIMEOUT: "timed out",
    PROVIDER_ERROR: "provider error",
    LOGIN_PROBE: "login status not read",
    TOOL_DENIED: "tool denied",
    INTERRUPTED: "interrupted",
    LAUNCH: "could not start",
    GATE: "action gate not proven",
    BUDGET: "daily budget hold (before 1.0.14)",
}


def failure_line(engine: str, kind: str | None, error: str | None, reset: datetime | None,
                 next_try: datetime | None, now: datetime) -> str:
    """The one system line a failed attempt posts in the bot's chat."""
    if kind == USAGE_LIMIT:
        line = f"{engine} usage limit reached"
        if reset is not None:
            line += f"; resets {show_time(reset, now)}"
        line += "."
    else:
        detail = clip(error) or "no details reported"
        line = f"Job failed ({KIND_LABELS.get(kind or '', kind or 'error')}): {detail}"
    if next_try is not None:
        line += (" Will retry then." if kind == USAGE_LIMIT and reset is not None
                 else f" Will retry at {show_time(next_try, now)}.")
    if kind == USAGE_LIMIT and (said := clip(error)):
        line += f" {engine} said: \u201c{said}\u201d"  # the provider's own words, kept
    return line

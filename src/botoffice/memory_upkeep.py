"""1.1.16: keeping memories current at low cost.

Deterministic first (no model): a nightly stale check over every bot's topic files and the group files, fact keys
(a newer value for a key marks every other memory with that key stale), a pointer lint, and a one-line prompt when
a task a topic rests on closes. An optional nightly Haiku pass (off unless ``memory_upkeep_model`` is set) catches
what the checks miss; it auto-applies only stale marks, link fixes and exact duplicates, and never touches a line
that holds the owner's words in quotes.

A topic's frontmatter carries ``verified: YYYY-MM-DD`` and ``source:`` (paths, task ids or message ids), and may
declare ``facts:`` (dotted key -> value). Bot-Office adds ``stale: <reason>``; it shows as "(stale: <reason>)" in the
topic index. Re-verifying (a new ``verified`` date, or deleting the line) clears the mark.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import threading
from contextlib import closing, suppress
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import isolation, safefs, topics as topics_mod
from .compaction import estimate_tokens

log = logging.getLogger("botoffice.memory_upkeep")

ET = ZoneInfo("America/New_York")
META_KEY = "memory_upkeep"
NOTES_FILE = "memory-notes.txt"  # controller state: one-line notes for the bot's next prompt
CLOSED_FILE = "memory-task-closed.txt"  # controller state: "slug task" pairs already told about
MAX_NOTES = 12
KEEP_NIGHTS = 60
HAIKU_INPUT_TOKENS = 20_000
HAIKU_TIMEOUT = 240
SUPERSEDED = "superseded by "
_LOCK = threading.Lock()

_UNTIL_ISO = re.compile(r"\buntil\s+(\d{4})-(\d{2})-(\d{2})\b", re.IGNORECASE)
_UNTIL_TEXT = re.compile(r"\buntil\s+([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b", re.IGNORECASE)
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_TASK_ID = re.compile(r"[0-9a-fA-F][0-9a-fA-F-]{6,}[0-9a-fA-F]")
_RULE_ID = re.compile(r"\[?rule:([A-Za-z0-9][\w.-]{0,63})\]?")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_PATH_TOKEN = re.compile(r"(?:~|\.{0,2})/[\w.\-]+|\b[\w\-]+\.(?:md|py|csv|tsv|json|txt|parquet|ipynb|yaml|yml|log|sh)\b")
_FACT_LINE = re.compile(r"^\s*[a-z0-9_-]+(?:\.[a-z0-9_-]+)+\s*:")
_VOLATILE = re.compile(r"\b(?:best|current(?:ly)?|latest|now)\b[^\n]{0,40}?\d|\d[^\n]{0,40}?\b(?:best|current(?:ly)?|latest|now)\b",
                       re.IGNORECASE)


def today_et(moment: datetime | None = None) -> str:
    return (moment or datetime.now(UTC)).astimezone(ET).date().isoformat()


# ------------------------------------------------------------------ frontmatter edits

def _frontmatter_end(lines: list[str]) -> int | None:
    if not lines or lines[0].strip() != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return i
    return None


def set_stale(text: str, reason: str | None) -> str:
    """*text* with its ``stale:`` frontmatter line set to *reason* (one line), or removed when *reason* is None."""
    lines = text.split("\n")
    end = _frontmatter_end(lines)
    if end is None:
        if reason is None:
            return text
        return f"---\nstale: {' '.join(reason.split())[:240]}\n---\n{text}"
    kept = [line for line in lines[1:end] if line.split(":", 1)[0].strip().lower() != "stale" or ":" not in line]
    if reason is not None:
        kept.append(f"stale: {' '.join(reason.split())[:240]}")
    return "\n".join([lines[0], *kept, *lines[end:]])



# ------------------------------------------------------------------ deterministic stale check

class Context:
    """What a check needs: the clock, the home dir paths must sit under, a task-status lookup and the expired rules."""

    def __init__(self, now: datetime | None = None, home: Path | None = None, task_status=None,
                 expired_ids: set[str] | None = None, expired_lines: list[str] | None = None):
        self.now = now or datetime.now(UTC)
        self.today = self.now.astimezone(ET).date()
        self.home = Path(home) if home is not None else Path.home()
        self.task_status = task_status or (lambda prefix: None)
        self.expired_ids = expired_ids or set()
        self.expired_lines = expired_lines or []


def expired_rules(shared_text: str) -> tuple[set[str], list[str]]:
    """(rule ids, line texts) of the owner rules marked EXPIRED in shared memory: lines under a heading that says
    EXPIRED (until the next heading of the same or a higher level) and any single line that says EXPIRED."""
    ids: set[str] = set()
    texts: list[str] = []
    level = 0
    for raw in shared_text.splitlines():
        heading = re.match(r"^(#+)\s", raw)
        if heading:
            depth = len(heading.group(1))
            if level and depth <= level:
                level = 0
            if "EXPIRED" in raw and not level:
                level = depth
                continue
        if not (level or "EXPIRED" in raw):
            continue
        ids.update(_RULE_ID.findall(raw))
        text = re.sub(r"^\s*[-*]\s*", "", raw).strip()
        if _RULE_ID.search(text):
            text = text[_RULE_ID.search(text).end():].strip()
        if len(text) >= 40:
            texts.append(text)
    return ids, texts


def _path_of(item: str, home: Path) -> Path | None:
    """The file a source names, when it is a path under *home* (anything else is never stat'ed)."""
    item = re.split(r"[#:](?!/)", item.strip(), maxsplit=1)[0].strip()
    if not item or not (item.startswith(("/", "~")) or "/" in item):
        return None
    path = Path(item).expanduser()
    if not path.is_absolute():
        return None
    try:
        path.resolve(strict=False).relative_to(home.resolve())
    except (ValueError, OSError):
        return None
    return path


def _until_dates(text: str, today: date) -> list[date]:
    found = []
    for y, m, d in _UNTIL_ISO.findall(text):
        with suppress(ValueError):
            found.append(date(int(y), int(m), int(d)))
    for month, d, y in _UNTIL_TEXT.findall(text):
        number = _MONTHS.get(month[:3].lower())
        if number:
            with suppress(ValueError):
                found.append(date(int(y) if y else today.year, number, int(d)))
    return found


def stale_reason(text: str, ctx: Context, slug: str = "") -> str | None:
    """Why *text* (a topic or group file) looks out of date, or None. No model. Order: a source that is gone, a
    source changed after `verified`, a source task done or dropped, an "until <date>" that has passed, an owner
    rule marked EXPIRED."""
    topic = topics_mod.parse(slug or "x", text)
    verified_end = None
    if topic.verified:
        with suppress(ValueError):
            verified_end = datetime.fromisoformat(topic.verified).replace(tzinfo=ET) + timedelta(days=1)
    for item in topic.source:
        path = _path_of(item, ctx.home)
        if path is not None:
            info = _lstat(path)
            if info is None:
                return f"source {item} is gone"
            if verified_end is not None and datetime.fromtimestamp(info.st_mtime, UTC) >= verified_end:
                changed = datetime.fromtimestamp(info.st_mtime, UTC).astimezone(ET).date().isoformat()
                return f"source {item} changed {changed}, after verified {topic.verified}"
            continue
        if _TASK_ID.fullmatch(item):
            status = ctx.task_status(item)
            if status in ("done", "dropped"):
                return f"source task {item[:8]} is {status}"
    for until in _until_dates(topic.body, ctx.today):
        if until < ctx.today:
            return f"'until {until.isoformat()}' has passed"
    for rule_id in sorted(ctx.expired_ids):
        if re.search(rf"rule:{re.escape(rule_id)}(?![\w.-])", topic.body):
            return f"quotes owner rule {rule_id}, marked EXPIRED in shared memory"
    for line in ctx.expired_lines:
        if line in topic.body:
            return "quotes an owner rule marked EXPIRED in shared memory"
    return None


def _lstat(path: Path):
    try:
        return os.lstat(path)
    except OSError:
        return None


def check_text(text: str, ctx: Context, slug: str = "") -> tuple[str, str | None]:
    """(new text, action) for one file: action is "marked", "changed" (mark reason updated), "cleared" or None."""
    topic = topics_mod.parse(slug or "x", text)
    reason = stale_reason(text, ctx, slug)
    if reason:
        if topic.stale == reason:
            return text, None
        return set_stale(text, reason), ("changed" if topic.stale else "marked")
    if topic.stale and not topic.stale.startswith(SUPERSEDED) and not topic.stale.startswith("haiku:"):
        return set_stale(text, None), "cleared"
    return text, None


def bot_dirs(memory) -> list[Path]:
    root = memory.data_dir / "bots"
    return [root / n for n in safefs.names(root, "*", regular=False) if re.fullmatch(r"[0-9a-fA-F-]{36}", n)]


def task_status(store):
    """A lookup: task id prefix (8+ hex characters, dashes ignored) -> its status, None when there is no such task,
    the prefix is ambiguous, or it is not an id at all (a message id, say)."""
    def lookup(prefix: str) -> str | None:
        prefix = prefix.lower().replace("-", "")
        if len(prefix) < 8 or not all(c in "0123456789abcdef" for c in prefix):
            return None
        with closing(store._connect()) as db:
            rows = db.execute("SELECT status FROM assignments WHERE REPLACE(id,'-','') LIKE ? LIMIT 2",
                              (prefix + "%",)).fetchall()
        return rows[0]["status"] if len(rows) == 1 else None
    return lookup


def make_context(store, memory, now: datetime | None = None, home: Path | None = None) -> Context:
    ids, lines = expired_rules(memory.read_shared())
    return Context(now=now, home=home, task_status=task_status(store), expired_ids=ids, expired_lines=lines)


def check_bot(memory, bot_id: str, ctx: Context) -> dict:
    counts = {"topics": 0, "marked": 0, "cleared": 0}
    for slug in sorted(memory.read_topics(bot_id)):
        counts["topics"] += 1
        outcome = []

        def change(current: str, slug=slug, outcome=outcome) -> str:
            new, action = check_text(current, ctx, slug)
            outcome.append(action)
            return new
        if memory.update_topic(bot_id, slug, change):
            action = outcome[-1]
            if action in ("marked", "changed"):
                counts["marked"] += 1
            elif action == "cleared":
                counts["cleared"] += 1
    return counts


def check_groups(memory, ctx: Context) -> dict:
    counts = {"topics": 0, "marked": 0, "cleared": 0}
    for slug in memory.groups.slugs():
        counts["topics"] += 1
        with memory.groups._lock(slug):
            current = memory.groups.read(slug)
            new, action = check_text(current, ctx)
            if new != current:
                memory.groups.write_text(slug, new, "Bot-Office")
                counts["marked" if action in ("marked", "changed") else "cleared"] += 1
    return counts


def check_all(store, memory, only_bot: str | None = None, now: datetime | None = None,
              home: Path | None = None) -> dict:
    """The stale check for every bot (and the group files), or for *only_bot* alone. Returns the counts."""
    ctx = make_context(store, memory, now, home)
    total = {"topics": 0, "marked": 0, "cleared": 0}
    if only_bot:
        parts = [check_bot(memory, only_bot, ctx)]
    else:
        parts = [check_bot(memory, d.name, ctx) for d in bot_dirs(memory)] + [check_groups(memory, ctx)]
    for part in parts:
        for key in total:
            total[key] += part[key]
    return total


# ------------------------------------------------------------------ notes to the bot (next prompt)

def add_note(bot_dir: Path, line: str) -> None:
    path = isolation.state_dir(bot_dir) / NOTES_FILE
    lines = safefs.read_text(path).splitlines()
    line = " ".join(line.split())[:400]
    if line in lines:
        return
    safefs.write_text(path, "\n".join([*lines, line][-MAX_NOTES:]) + "\n", isolation.file_mode(),
                      dir_mode=isolation.dir_mode())


def take_notes(bot_dir: Path) -> str:
    """The pending one-line notes ("" when none), then cleared."""
    path = isolation.state_dir(bot_dir) / NOTES_FILE
    text = safefs.read_text(path)
    if not text.strip():
        return ""
    safefs.unlink(path)
    return "\n" + "\n".join(f"NOTE (memory upkeep): {line}" for line in text.splitlines() if line.strip()) + "\n"


# ------------------------------------------------------------------ fact keys

def _all_files(memory) -> list[tuple[str, str, str, str]]:
    """(kind, owner, slug, text): every bot's topics ('topic', bot id) and every group file ('group', slug)."""
    out = []
    for directory in bot_dirs(memory):
        for slug, text in memory.read_topics(directory.name).items():
            out.append(("topic", directory.name, slug, text))
    for slug in memory.groups.slugs():
        out.append(("group", slug, slug, memory.groups.read(slug)))
    return out


def supersede(memory, store, writer: str, base: str, ours: str, written: tuple[str, str, str],
              now: datetime | None = None) -> int:
    """After *writer* saved ``ours`` (a topic or group file, ``written`` = (kind, owner, slug)): every other file
    holding a fact key the writer set to another value gets ``stale: superseded by <writer> <date>``, and its
    owner (a group: its members) gets a one-line note. Returns how many files were marked. No model."""
    before = topics_mod.parse("x", base).facts
    now_facts = topics_mod.parse("x", ours).facts
    changed = {k: v for k, v in now_facts.items() if before.get(k) != v}
    if not changed:
        return 0
    day = today_et(now)
    reason = f"{SUPERSEDED}{writer} {day}"
    marked = 0
    for kind, owner, slug, text in _all_files(memory):
        if (kind, owner, slug) == written:
            continue
        theirs = topics_mod.parse("x", text).facts
        keys = [k for k, v in changed.items() if k in theirs and theirs[k] != v]
        if not keys:
            continue
        if kind == "topic":
            if memory.update_topic(owner, slug, lambda cur: set_stale(cur, reason)):
                marked += 1
                add_note(memory.bot_dir(owner), f"memory/{slug}.md is stale: {writer} set {', '.join(keys)} to "
                         f"\"{changed[keys[0]][:80]}\" on {day}. Re-check it, then update `verified` (or retire it).")
        else:
            with memory.groups._lock(slug):
                cur = memory.groups.read(slug)
                new = set_stale(cur, reason)
                if new != cur:
                    memory.groups.write_text(slug, new, "Bot-Office")
                    marked += 1
                    for member in memory.groups.members(slug):
                        add_note(memory.bot_dir(member), f"groups/{slug}.md is stale: {writer} set {', '.join(keys)} "
                                 f"to \"{changed[keys[0]][:80]}\" on {day}. Re-check it, then update `verified`.")
    if marked:
        bump(store, "superseded", marked)
    return marked


def clear_if_reverified(memory, written: tuple[str, str, str], base: str, ours: str) -> bool:
    """A bot that set a new `verified` date has re-checked the topic: drop the stale mark (the merge may have kept
    one that was added while its turn ran). The nightly check puts it back if the cause is still there."""
    kind, owner, slug = written
    now_t, was = topics_mod.parse(slug, ours), topics_mod.parse(slug, base)
    if kind != "topic" or not now_t.verified or now_t.verified == was.verified:
        return False
    return memory.update_topic(owner, slug, lambda cur: set_stale(cur, None)
                               if topics_mod.parse(slug, cur).stale else cur)


# ------------------------------------------------------------------ pointer lint

def lint_lines(base: str, ours: str) -> list[str]:
    """The new lines of *ours* that put a number next to best/current/latest/now without a path or a fact key."""
    known = set(base.splitlines())
    hits = []
    for line in ours.splitlines():
        if line in known or not line.strip() or _FACT_LINE.match(line):
            continue
        bare = _DATE.sub("", line)
        bare = re.sub(r"\b\d{1,2}:\d{2}\b", "", bare)
        if _VOLATILE.search(bare) and not _PATH_TOKEN.search(line):
            hits.append(line.strip())
    return hits


def lint_note(hits: list[tuple[str, str]]) -> str:
    """One line: the count and the first example, from (file name, line) pairs ("" when none)."""
    if not hits:
        return ""
    name, line = hits[0]
    return (f"Pointer lint: {len(hits)} new line(s) put a number next to best/current/latest/now with no path or fact "
            f"key; first, in {name}: \"{line[:100]}\". Store a volatile value as a pointer to the file that owns it, "
            "or as a `facts:` key.")


# ------------------------------------------------------------------ task close

def closed_task_note(memory, bot_id: str, parsed: list, ctx_status) -> str:
    """A line for the next prompt naming the topics whose `source` is a task that is now done or dropped
    ("" when none, or already told). Zero extra calls: it rides on the prompt the bot gets anyway."""
    state = safefs.read_text(isolation.state_dir(memory.bot_dir(bot_id)) / CLOSED_FILE)
    told = set(state.splitlines())
    names, new = [], []
    for topic in parsed:
        for item in topic.source:
            if not _TASK_ID.fullmatch(item) or ctx_status(item) not in ("done", "dropped"):
                continue
            key = f"{topic.slug} {item[:8].lower()}"
            if key not in told:
                names.append(f"memory/{topic.slug}.md")
                new.append(key)
    if not new:
        return ""
    safefs.write_text(isolation.state_dir(memory.bot_dir(bot_id)) / CLOSED_FILE,
                      "\n".join(sorted(told | set(new))[-200:]) + "\n", isolation.file_mode(), dir_mode=isolation.dir_mode())
    return "\nA task your topic memories rest on has closed: update or retire linked topics: " + ", ".join(dict.fromkeys(names)) + "\n"


# ------------------------------------------------------------------ measurement

def _state(store) -> dict:
    try:
        saved = json.loads(store.get_meta(META_KEY) or "{}")
    except ValueError:
        saved = {}
    return saved if isinstance(saved, dict) else {}


def _night(state: dict, day: str) -> dict:
    nights = state.setdefault("nights", [])
    for entry in nights:
        if entry.get("day") == day:
            return entry
    entry = {"day": day, "bots": 0, "topics": 0, "marked": 0, "cleared": 0, "superseded": 0, "haiku_runs": 0,
             "haiku_tokens": 0}
    nights.append(entry)
    del nights[:-KEEP_NIGHTS]
    return entry


def bump(store, field: str, n: int = 1, day: str | None = None) -> None:
    with _LOCK:
        state = _state(store)
        entry = _night(state, day or today_et())
        entry[field] = entry.get(field, 0) + n
        store.set_meta(META_KEY, json.dumps(state))


def due(store, moment: datetime | None = None) -> bool:
    return _state(store).get("last_day") != today_et(moment)


def stats(store, last: int = 7) -> dict:
    state = _state(store)
    return {"last_day": state.get("last_day"), "nights": state.get("nights", [])[-last:]}


# ------------------------------------------------------------------ optional Haiku pass

def run_claude(prompt: str, model: str, timeout: float = HAIKU_TIMEOUT) -> str | None:
    """`claude -p --model <model>` with no tools, no MCP, no settings or hooks, in an empty dir (like the sudo
    reviewer)."""
    with tempfile.TemporaryDirectory(prefix="bo-memory-upkeep-") as cwd:
        try:
            done = subprocess.run(
                ["claude", "-p", "--model", model, "--tools", "", "--strict-mcp-config", "--setting-sources", "",
                 "--no-session-persistence", "--output-format", "text"],
                input=prompt.encode(), capture_output=True, timeout=timeout, cwd=cwd, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
    return done.stdout.decode(errors="replace") if done.returncode == 0 else None


HAIKU_INSTRUCTIONS = (
    "You check a bot's memory topic files for out-of-date content. Reply with JSON only: "
    '{"actions":[{"type":"stale","topic":"<slug>","reason":"<short>"},'
    '{"type":"duplicate","topic":"<slug>","of":"<slug>"},'
    '{"type":"link","topic":"<slug>","old":"<path>","new":"<path>"},'
    '{"type":"review","topic":"<slug>","note":"<one sentence>"}]}. '
    "stale = it states a number or a 'current/best/latest' claim that a newer topic or today's result contradicts. "
    "duplicate = the same text as another topic. link = a path that moved. review = anything else worth the bot's "
    "attention. Never propose changes to quoted words of the owner. Empty list when nothing is wrong.")


def is_owner_quote(line: str) -> bool:
    """A line holding the owner's words in quotes: never rewritten by the upkeep pass."""
    return bool(re.search(r"[\"“][^\"”]{8,}[\"”]", line)) or line.lstrip().startswith(">")


def active_bots_today(store, day: str) -> set[str]:
    start = datetime.fromisoformat(day).replace(tzinfo=ET).astimezone(UTC).isoformat()
    with closing(store._connect()) as db:
        rows = db.execute("SELECT DISTINCT bot_id FROM jobs WHERE bot_id IS NOT NULL AND created_at >= ?",
                          (start,)).fetchall()
    return {r["bot_id"] for r in rows}


def _changed_today(memory, bot_id: str, slug: str, day: str) -> bool:
    info = safefs.lstat(memory.topic_path(bot_id, slug))
    return info is not None and datetime.fromtimestamp(info.st_mtime, UTC).astimezone(ET).date().isoformat() == day


def haiku_pass(store, memory, model: str, runner=None, now: datetime | None = None) -> dict:
    """The optional nightly pass: only bots active today with topics that changed today or carry a stale mark; input
    capped at about HAIKU_INPUT_TOKENS per bot. Auto-applies stale marks, link fixes (the new path exists, the old one
    does not) and exact duplicates (moved to topics-removed/, never deleted); anything else becomes a review note.
    Returns {"bots", "tokens", "applied", "notes"}."""
    runner = runner or (lambda prompt: run_claude(prompt, model))
    day = today_et(now)
    summary = {"bots": 0, "tokens": 0, "applied": 0, "notes": 0}
    for bot_id in sorted(active_bots_today(store, day)):
        files = memory.read_topics(bot_id)
        parsed = {slug: topics_mod.parse(slug, text) for slug, text in files.items()}
        picked = [s for s in sorted(parsed) if parsed[s].stale or _changed_today(memory, bot_id, s, day)]
        if not picked:
            continue
        body, used = [], 0
        for slug in picked:
            cost = estimate_tokens(files[slug])
            if used + cost > HAIKU_INPUT_TOKENS:
                break
            used += cost
            body.append(f"=== topic {slug} ===\n{files[slug]}")
        prompt = HAIKU_INSTRUCTIONS + "\n\n" + "\n".join(body)
        answer = runner(prompt)
        summary["bots"] += 1
        tokens = estimate_tokens(prompt) + estimate_tokens(answer or "")
        summary["tokens"] += tokens
        bump(store, "haiku_runs", 1, day)
        bump(store, "haiku_tokens", tokens, day)
        log.info("memory upkeep haiku: bot %s, %d topics, about %d tokens", bot_id, len(body), tokens)
        for action in _actions(answer):
            outcome = _apply(memory, bot_id, files, parsed, action)
            summary["applied" if outcome == "applied" else "notes"] += 1 if outcome else 0
    return summary


def _actions(answer: str | None) -> list[dict]:
    if not answer:
        return []
    match = re.search(r"\{.*\}", answer, re.DOTALL)
    try:
        data = json.loads(match.group(0)) if match else {}
    except ValueError:
        return []
    items = data.get("actions") if isinstance(data, dict) else None
    return [a for a in items[:30] if isinstance(a, dict)] if isinstance(items, list) else []


def _apply(memory, bot_id: str, files: dict[str, str], parsed: dict, action: dict) -> str | None:
    kind, slug = str(action.get("type", "")), str(action.get("topic", ""))
    if slug not in files:
        return None
    bot_dir = memory.bot_dir(bot_id)
    if kind == "stale":
        reason = " ".join(str(action.get("reason", "")).split())[:160] or "may be out of date"
        memory.update_topic(bot_id, slug, lambda cur: set_stale(cur, f"haiku: {reason}"))
        return "applied"
    if kind == "duplicate":
        other = str(action.get("of", ""))
        if other in files and other != slug and parsed[slug].body.strip() == parsed[other].body.strip() \
                and parsed[slug].description == parsed[other].description:
            archive = bot_dir / "topics-removed"
            safefs.mkdir(archive, isolation.dir_mode())
            stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
            safefs.write_text(archive / f"{slug}-{stamp}.md", files[slug], isolation.file_mode())
            if memory.delete_topic(bot_id, slug, files[slug]):
                add_note(bot_dir, f"memory/{slug}.md was an exact duplicate of memory/{other}.md; removed "
                         f"(a copy is in topics-removed/).")
                return "applied"
        return None
    if kind == "link":
        old, new = str(action.get("old", "")), str(action.get("new", ""))
        if old and new and old != new and not Path(old).expanduser().exists() and Path(new).expanduser().exists():
            def fix(cur: str) -> str:
                return "\n".join(line if is_owner_quote(line) else line.replace(old, new) for line in cur.split("\n"))
            if memory.update_topic(bot_id, slug, fix):
                return "applied"
        return None
    if kind == "review":
        note = " ".join(str(action.get("note", "")).split())[:240]
        if note:
            add_note(bot_dir, f"Review (Haiku, nightly) of memory/{slug}.md: {note}")
            return "note"
    return None


# ------------------------------------------------------------------ the nightly run

def nightly(store, memory, model: str = "", runner=None, now: datetime | None = None,
            home: Path | None = None) -> dict:
    """Once a day: the deterministic check over every bot and the group files, then (only when *model* is set) the
    Haiku pass. Records the night's counts for `desk memory check --stats`."""
    day = today_et(now)
    counts = check_all(store, memory, now=now, home=home)
    with _LOCK:
        state = _state(store)
        entry = _night(state, day)
        entry["topics"] = counts["topics"]
        entry["bots"] = len(bot_dirs(memory))
        entry["marked"] += counts["marked"]
        entry["cleared"] += counts["cleared"]
        state["last_day"] = day
        store.set_meta(META_KEY, json.dumps(state))
    if model:
        counts["haiku"] = haiku_pass(store, memory, model, runner, now)
    return counts

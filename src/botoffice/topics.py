"""1.1.14: per-bot topic memories (data/bots/<id>/topics/<slug>.md, shown to the bot as memory/<slug>.md).

A topic file starts with frontmatter (description required; tasks and status optional). Bot-Office builds an
index from the frontmatter for every prompt, inlines the topics linked to the current assignment, and lints
size and missing descriptions as error notes (never a silent trim).
"""
from __future__ import annotations

import hashlib
import logging
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from . import isolation, safefs
from .compaction import estimate_tokens

log = logging.getLogger("botoffice.topics")

TOPICS_DIR = "topics"  # under data/bots/<id>/
JOB_DIR = "memory"  # under the job workspace
SLUG_RE = re.compile(r"[a-z0-9-]{1,60}")
MAX_TOPIC_BYTES = 64 * 1024
MAX_TOPICS = 200
TOPIC_TOKEN_LIMIT = 3_000
INDEX_TOKEN_LIMIT = 2_000
LINKED_BUDGET_TOKENS = 4_000
INDEX_HEADER = "Your topic memories (memory/; open one when the work needs it):"
INDEX_SNAPSHOT = "topic-index.txt"  # controller state: the index a session last saw
LINKED_SNAPSHOT = "topic-linked.txt"  # controller state: hash of the linked block a session last saw
REJECTS_FILE = "topic-rejects.txt"  # controller state: bot-written topics refused at save-back
SLUG_RULE = "slug: lowercase a-z, 0-9, -"
_TASK_RE = re.compile(r"[0-9a-fA-F-]{8,}")


@dataclass
class Topic:
    slug: str
    text: str
    description: str = ""
    tasks: list[str] = field(default_factory=list)
    status: str = "unconfirmed"
    body: str = ""
    verified: str = ""  # 1.1.16: YYYY-MM-DD the bot last checked the topic against its source ("" = unverified)
    source: list[str] = field(default_factory=list)  # 1.1.16: paths, task ids or message ids it rests on
    stale: str = ""  # 1.1.16: why Bot-Office thinks it may be out of date ("" = no mark)
    facts: dict[str, str] = field(default_factory=dict)  # 1.1.16: dotted key -> the value this topic states


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_FACT_KEY = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*")
_FACT_PAIR = re.compile(r"""([A-Za-z0-9_.-]+)\s*:\s*("(?:[^"\\]|\\.)*"|'[^']*'|[^,}]*)""")


def _unquote(text: str) -> str:
    text = " ".join(text.strip().split())
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    return text.replace('\\"', '"')


def _source_list(parts: list[str]) -> list[str]:
    items: list[str] = []
    for part in parts:
        part = part.strip()
        if part.startswith("- "):
            items.append(_unquote(part[2:]))
        else:
            items += [_unquote(x) for x in part.strip("[]").split(",")]
    return [x for x in items if x][:20]


def _facts(parts: list[str]) -> dict[str, str]:
    """`facts:` as an inline map ({a.b: "v", c: d}) or a block of `key: value` lines (YAML-ish; values may be quoted)."""
    out: dict[str, str] = {}
    pairs: list[tuple[str, str]] = []
    inline = parts[0].strip() if parts else ""
    if inline.startswith("{"):
        pairs += _FACT_PAIR.findall(inline.strip("{} "))
    for line in parts[1:]:
        name, _, value = line.partition(":")
        pairs.append((name, value))
    for name, value in pairs:
        key = name.strip().strip("\"'").lower()
        if _FACT_KEY.fullmatch(key) and "." in key:
            out[key] = _unquote(value)
    return out


def slug_of(name: str) -> str | None:
    """The slug of a topic file name (``<slug>.md``), or None when the name is not valid."""
    if not name.endswith(".md"):
        return None
    slug = name[:-3]
    return slug if SLUG_RE.fullmatch(slug) else None


def parse(slug: str, text: str) -> Topic:
    topic = Topic(slug=slug, text=text, body=text)
    if not text.startswith("---"):
        return topic
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return topic
    for end in range(1, len(lines)):
        if lines[end].strip() == "---":
            break
    else:
        return topic
    fields: dict[str, list[str]] = {}
    key = ""
    for line in lines[1:end]:
        if key and (line[:1] in (" ", "\t") or line.lstrip().startswith("- ")):
            fields[key].append(line.strip())  # a block value (a list or a map) continues the last key
            continue
        name, _, value = line.partition(":")
        key = name.strip().lower()
        fields[key] = [value.strip()]
    value = fields.get("description", [""])[0]
    topic.description = " ".join(value.split())
    topic.tasks = [m.lower().replace("-", "") for m in _TASK_RE.findall(" ".join(fields.get("tasks", [])))
                   if len(m.replace("-", "")) >= 8]
    if fields.get("status", [""])[0].lower() in ("confirmed", "unconfirmed"):
        topic.status = fields["status"][0].lower()
    found = _DATE_RE.search(fields.get("verified", [""])[0])
    topic.verified = found.group(0) if found else ""
    topic.source = _source_list(fields.get("source", []))
    topic.stale = " ".join(fields.get("stale", [""])[0].split())[:240]
    topic.facts = _facts(fields.get("facts", []))
    topic.body = "\n".join(lines[end + 1:]).strip("\n")
    return topic


def read_dir(directory: Path, rejects: list[tuple[str, str]] | None = None) -> dict[str, str]:
    """slug -> text of the valid topic files in *directory*. Skipped with a log line, never a crash: names
    that are not valid slugs, non-.md files, links and other non-regular files, files over 64 KB, and
    everything past the first 200 valid files. A link is never followed. Each refusal is also appended to
    *rejects* as (name, reason) when given."""
    found: dict[str, str] = {}

    def reject(name: str, reason: str) -> None:
        if rejects is not None:
            rejects.append((name, reason))
    for name in safefs.names(directory, "*", regular=False):
        if name.startswith("."):
            continue  # a temp file of an atomic write
        slug = slug_of(name)
        if slug is None:
            log.warning("topic memory %s/%s skipped: not a valid <slug>.md name", directory, name)
            reject(name, f"not a valid <slug>.md name ({SLUG_RULE}, up to 60 characters, then .md)")
            continue
        info = safefs.lstat(directory / name)
        if info is None or not stat.S_ISREG(info.st_mode):
            log.warning("topic memory %s/%s skipped: a link or not a regular file", directory, name)
            reject(name, "a link or not a regular file")
            continue
        if info.st_size > MAX_TOPIC_BYTES:
            log.warning("topic memory %s/%s skipped: over %d bytes", directory, name, MAX_TOPIC_BYTES)
            reject(name, f"over {MAX_TOPIC_BYTES // 1024} KB ({info.st_size:,} bytes): split or cut it")
            continue
        if len(found) >= MAX_TOPICS:
            log.warning("topic memory %s/%s skipped: more than %d topic files", directory, name, MAX_TOPICS)
            reject(name, f"more than {MAX_TOPICS} topic files: merge topics")
            continue
        try:
            data = safefs.read_bytes(directory / name, MAX_TOPIC_BYTES + 1)
        except OSError:
            log.warning("topic memory %s/%s skipped: unreadable", directory, name)
            reject(name, "unreadable")
            continue
        if len(data) > MAX_TOPIC_BYTES:
            log.warning("topic memory %s/%s skipped: over %d bytes", directory, name, MAX_TOPIC_BYTES)
            reject(name, f"over {MAX_TOPIC_BYTES // 1024} KB: split or cut it")
            continue
        found[slug] = data.decode("utf-8", errors="replace")
    return found


def invalid_names(directory: Path) -> set[str]:
    """Slugs present in *directory* as an entry that read_dir rejected (so a rejected file is never read as
    'the bot deleted it')."""
    valid = set(read_dir(directory))
    return {s for n in safefs.names(directory, "*", regular=False) if (s := slug_of(n)) and s not in valid}


def copy_to_job(topics: dict[str, str], workspace: Path) -> None:
    """Put *topics* into <workspace>/memory/ (replacing what a retried job left there)."""
    target = workspace / JOB_DIR
    info = safefs.lstat(target)
    if info is not None and not stat.S_ISDIR(info.st_mode):
        safefs.unlink(target)  # a link or file the bot left: replaced, never followed
        info = None
    if not topics and info is None:
        return
    safefs.mkdir(target, isolation.dir_mode())
    for name in safefs.names(target, "*", regular=False):
        if slug_of(name) in topics:
            continue
        child = safefs.lstat(target / name)
        if child is not None and (stat.S_ISREG(child.st_mode) or stat.S_ISLNK(child.st_mode)):
            safefs.unlink(target / name)  # a subdirectory or other non-file the bot made is left alone
    for slug, text in topics.items():
        child = safefs.lstat(target / f"{slug}.md")
        if child is not None and not (stat.S_ISREG(child.st_mode) or stat.S_ISLNK(child.st_mode)):
            continue  # a directory the bot made at that name: left alone so a retried job does not crash
        safefs.write_text(target / f"{slug}.md", text, isolation.file_mode())


def index_line(topic: Topic) -> str:
    line = f"- memory/{topic.slug}.md — {topic.description or '(no description: add one)'}"
    line += f" [tasks: {', '.join(topic.tasks)}]" if topic.tasks else ""
    if topic.stale:  # the full reason stays in the frontmatter; the index shows at most ~60 characters of it
        reason = topic.stale if len(topic.stale) <= 60 else topic.stale[:59].rstrip() + "…"
        return line + f" (stale: {reason})"
    return line + ("" if topic.verified else " (unverified)")


def parse_all(topics: dict[str, str]) -> list[Topic]:
    return [parse(slug, topics[slug]) for slug in sorted(topics)]


def index_block(parsed: list[Topic]) -> str:
    """The generated index ("" when there are no topics)."""
    if not parsed:
        return ""
    return "\n" + INDEX_HEADER + "\n" + "\n".join(index_line(t) for t in parsed) + "\n"


def lint_note(parsed: list[Topic], block: str, oversize: list[tuple[str, int]] | None = None) -> str:
    """Error notes (never a trim): a topic without a description, a topic over its token limit, an index
    over its token limit."""
    notes = []
    for name, size in oversize or []:
        notes.append(f"ERROR: memory/{name} is {size:,} bytes, over the {MAX_TOPIC_BYTES // 1024} KB limit, so it is "
                     "hidden from the index and not copied to you: it was probably grown by merged edits; ask the "
                     "owner to cut it (Bot-Office does not trim it for you).")
    for topic in parsed:
        if not topic.description:
            notes.append(f"ERROR: memory/{topic.slug}.md has no description: start it with a frontmatter block "
                         "(---, description: <one line: what it covers and when it is needed>, ---).")
        tokens = estimate_tokens(topic.text)
        if tokens > TOPIC_TOKEN_LIMIT:
            notes.append(f"ERROR: memory/{topic.slug}.md is about {tokens:,} tokens, over the {TOPIC_TOKEN_LIMIT:,}-token "
                         "limit: split it into smaller topics or cut it (Bot-Office does not trim it for you).")
    tokens = estimate_tokens(block)
    if tokens > INDEX_TOKEN_LIMIT:
        notes.append(f"ERROR: your topic index is about {tokens:,} tokens, over the {INDEX_TOKEN_LIMIT:,}-token limit "
                     "(too many topics): merge related topics.")
    return "\n" + "\n".join(notes) + "\n" if notes else ""


def linked_block(parsed: list[Topic], task_id: object) -> str:
    """Bodies of the topics whose tasks match *task_id* (a prefix of 8+ hex characters), within
    LINKED_BUDGET_TOKENS in all; the rest are listed as pointers."""
    task = str(task_id or "").lower().replace("-", "")
    if not task:
        return ""
    linked = [t for t in parsed if any(task.startswith(p.replace("-", "")) for p in t.tasks)]
    if not linked:
        return ""
    used, inline, pointers = 0, [], []
    for topic in linked:
        cost = estimate_tokens(topic.body)
        if used + cost <= LINKED_BUDGET_TOKENS:
            used += cost
            inline.append(f"--- memory/{topic.slug}.md ({topic.status}) ---\n{topic.body.strip()}")
        else:
            pointers.append(f"- memory/{topic.slug}.md (about {cost:,} tokens; over the inline budget, open it)")
    out = "\nTopic memories linked to this task:\n" + "\n".join(inline) + "\n"
    if pointers:
        out += "Linked too, not inlined:\n" + "\n".join(pointers) + "\n"
    return out


def read_snapshot(bot_dir: Path) -> str:
    return safefs.read_text(isolation.state_dir(bot_dir) / INDEX_SNAPSHOT)


def save_snapshot(bot_dir: Path, block: str) -> None:
    safefs.write_text(isolation.state_dir(bot_dir) / INDEX_SNAPSHOT, block, isolation.file_mode(),
                      dir_mode=isolation.dir_mode())


def oversize_files(directory: Path) -> list[tuple[str, int]]:
    """(name, size) of valid-named topic files over MAX_TOPIC_BYTES in *directory* (read_dir hides them)."""
    found = []
    for name in safefs.names(directory, "*", regular=False):
        if name.startswith(".") or slug_of(name) is None:
            continue
        info = safefs.lstat(directory / name)
        if info is not None and stat.S_ISREG(info.st_mode) and info.st_size > MAX_TOPIC_BYTES:
            found.append((name, info.st_size))
    return sorted(found)


def linked_hash(block: str, task_id: object) -> str:
    return hashlib.sha256(f"{task_id}\n{block}".encode()).hexdigest() if block else ""


def read_linked_snapshot(bot_dir: Path) -> str:
    return safefs.read_text(isolation.state_dir(bot_dir) / LINKED_SNAPSHOT)


def save_linked_snapshot(bot_dir: Path, digest: str) -> None:
    safefs.write_text(isolation.state_dir(bot_dir) / LINKED_SNAPSHOT, digest, isolation.file_mode(),
                      dir_mode=isolation.dir_mode())


def save_rejects(bot_dir: Path, rejects: list[tuple[str, str]]) -> None:
    """Record the topics refused at save-back (name + reason) for the next prompt's error note."""
    if not rejects:
        return
    text = "".join(f"{name.replace(chr(10), ' ')}\t{reason}\n" for name, reason in rejects[:50])
    safefs.write_text(isolation.state_dir(bot_dir) / REJECTS_FILE, text, isolation.file_mode(),
                      dir_mode=isolation.dir_mode())


def take_rejects_note(bot_dir: Path) -> str:
    """The error note for topics refused at the last save-back ("" if none); the record is cleared once read."""
    path = isolation.state_dir(bot_dir) / REJECTS_FILE
    text = safefs.read_text(path)
    if not text:
        return ""
    safefs.unlink(path)
    lines = [line.partition("\t") for line in text.splitlines() if line.strip()]
    items = "; ".join(f"memory/{name} ({reason})" for name, _, reason in lines)
    return (f"\nERROR: these topic memory files were NOT saved: {items}. They are gone from your next workspace: "
            f"write them again ({SLUG_RULE}; up to 60 characters; at most {MAX_TOPIC_BYTES // 1024} KB).\n")

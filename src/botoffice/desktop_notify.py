"""Desktop notifications for the owner's laptop (1.1.18): a read-only feed of "a bot needs something from you".

A small notifier on the laptop (scripts/bo-notifier.py) connects over SSH with a key that is restricted in
``authorized_keys`` to the single forced command ``python -m botoffice.desktop_notify serve``. That is the whole
credential: it can run nothing else, forward nothing and read nothing but this feed. Nothing new is exposed on
the public hostname, and the owner token never leaves the server.

What counts (and only this; ordinary progress, finished turns, usage holds and digests never do):

* an approval card is waiting          (notify_events kind ``approval_pending``)
* a bot asked a question               (``question_open``)
* a task is waiting on the owner       (``assignment_waiting_on_user``)
* a task is blocked on the owner       (``assignment_blocked``)
* a turn failed on a sign-in only the owner can fix (class ``failed``, kind ``auth`` / ``needs_login``)

The source is the durable ``notify_events`` log the email path already fills (SQL triggers write a row the moment
the card or question appears), read here read-only with its own cursor kept by the client. Before an event is
sent it is checked against its source row, so a card that was answered, or a question that was closed, in the
meantime is not announced. Events of one bot and kind found in the same pass collapse into one ("3 approvals").
After an absence (laptop asleep) a backlog of more than ``CATCH_UP_LIMIT`` collapses into one summary and
anything older than ``MAX_AGE`` is dropped.

One notification per event: while a laptop notifier is connected and answering (it writes a byte to this
process's stdin every 15 s), the file ``desktop-feed-alive`` in the data dir is touched, and ``/v1/needs-you``
then marks the items this feed covers (``covers``) as ``notify: false`` so the browser tab does not announce the
same thing. When the notifier stops answering the file goes stale within seconds and the tab announces again.
A bot whose notifications are switched off (``bots.notify``) is announced by neither.

Protocol: JSON lines on stdout. ``hello`` first (carries the newest sequence number), then ``event`` /
``summary`` lines and a ``beat`` every ``HEARTBEAT`` seconds; every line carries ``seq``, the scanned-through
position, so the client can store its cursor. The client's SSH command may only be ``after=<n>``, ``after=now``
or ``test`` (seen by the server in SSH_ORIGINAL_COMMAND); anything else is treated as ``now``.
"""
from __future__ import annotations

import json
import os
import re
import select
import sqlite3
import sys
import time
from collections import OrderedDict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, TextIO

POLL_SECONDS = 2.0
HEARTBEAT = 30.0
BATCH = 200
MAX_AGE = timedelta(hours=24)
CATCH_UP_LIMIT = 5
TEXT_LIMIT = 140
ALIVE_FILE = "desktop-feed-alive"
ALIVE_WINDOW = 10.0   # seconds: the file counts as fresh this long after its last touch
CLIENT_SILENCE = 45.0  # the notifier pings every 15 s; this long without one and it is treated as gone

# notify_events (cls, kind) pairs that announce "this needs you", mapped to the kind shown to the client
WATCHED: dict[tuple[str, str], str] = {
    ("needs_you", "approval_pending"): "approval",
    ("needs_you", "question_open"): "question",
    ("needs_you", "assignment_waiting_on_user"): "waiting",
    ("needs_you", "assignment_blocked"): "blocked",
    ("failed", "auth"): "login",
    ("failed", "needs_login"): "login",
}
_ORIGINAL = re.compile(r"^\s*(after=(\d{1,12}|now)|test)\s*$")


def _clip(text: object, limit: int = TEXT_LIMIT) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def data_dir() -> Path:
    for name in ("BOT_OFFICE_DATA_DIR", "AGENTDESK_DATA_DIR"):
        if os.environ.get(name):
            return Path(os.environ[name])
    return Path(__file__).resolve().parents[2] / "data"


def _connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def max_seq(db: sqlite3.Connection) -> int:
    return int(db.execute("SELECT COALESCE(MAX(seq), 0) FROM notify_events").fetchone()[0])


def _still_open(db: sqlite3.Connection, row: sqlite3.Row) -> dict | None:
    """The source row of an event, if what it announced is still waiting on the owner; else None.
    Returns {"text": detail}. An event whose source cannot be found is announced (it was real)."""
    key, kind = row["key"], row["kind"]
    parts = key.split(":")
    if kind == "approval_pending":
        if parts[0] == "lc" and len(parts) > 1:  # 1.1.21: a laptop access request (machine_consents), not a card
            hit = db.execute("SELECT status, reason FROM machine_consents WHERE id=?", (parts[1],)).fetchone()
            if hit is None:
                return {"text": ""}
            return {"text": _clip("Laptop access: " + (hit["reason"] or ""))} if hit["status"] == "pending" else None
        if parts[0] == "pb" and len(parts) > 1:
            hit = db.execute("SELECT status FROM approval_batches WHERE id=?", (parts[1],)).fetchone()
            return {"text": ""} if hit is None or hit["status"] == "pending" else None
        hit = db.execute("SELECT status, tool FROM approvals WHERE id=?", (parts[1] if len(parts) > 1 else -1,)).fetchone()
        if hit is None:
            return {"text": ""}
        return {"text": _clip(hit["tool"], 40)} if hit["status"] == "pending" else None
    if kind == "question_open":
        hit = db.execute("SELECT status, payload FROM questions WHERE id=?", (parts[1] if len(parts) > 1 else "",)).fetchone()
        if hit is None:
            return {"text": ""}
        if hit["status"] != "open":
            return None
        text = ""
        try:
            data = json.loads(hit["payload"] or "{}")
            steps = data.get("steps") if isinstance(data, dict) else None
            if isinstance(steps, list) and steps and isinstance(steps[0], dict):
                text = str(steps[0].get("prompt") or "")
        except (ValueError, TypeError):
            text = ""
        return {"text": _clip(text)}
    if kind in ("assignment_waiting_on_user", "assignment_blocked"):
        hit = db.execute("SELECT status, escalate, dismissed_at, title FROM assignments WHERE id=?",
                         (parts[1] if len(parts) > 1 else "",)).fetchone()
        if hit is None:
            return {"text": ""}
        want = "waiting_on_user" if kind == "assignment_waiting_on_user" else "blocked"
        if hit["status"] != want or hit["dismissed_at"] or (want == "blocked" and hit["escalate"] == "never"):
            return None
        return {"text": _clip(hit["title"], 100)}
    if kind in ("auth", "needs_login"):
        hit = db.execute("SELECT status FROM jobs WHERE id=?", (row["ref"] or "",)).fetchone()
        if hit is not None and hit["status"] not in ("failed", "needs_login"):
            return None
        return {"text": ""}
    return None


def _age_ok(created_at: str, clock: datetime) -> bool:
    try:
        stamp = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return True
    return clock - stamp <= MAX_AGE


TITLES = {"approval": "Approval needed", "question": "Question for you", "waiting": "Waiting on you",
          "blocked": "Blocked on you", "login": "Sign-in needed"}
PLURAL = {"approval": "approvals", "question": "questions", "waiting": "tasks waiting on you",
          "blocked": "tasks blocked on you", "login": "sign-ins needed"}


def covers(item: dict) -> bool:
    """Whether this /v1/needs-you item is one the desktop feed announces (so the tab need not)."""
    kind, state = item.get("kind"), item.get("state")
    if kind == "question":
        return True
    if kind == "approval":
        return state == "pending"
    if kind == "laptop":
        return state == "pending"
    if kind == "assignment":
        return state in ("waiting_on_user", "blocked")
    if kind == "job":
        return item.get("failure_kind") in ("auth", "needs_login")
    return False


def feed_alive(data: Path, clock: Callable[[], float] = time.time) -> bool:
    try:
        return clock() - (data / ALIVE_FILE).stat().st_mtime <= ALIVE_WINDOW
    except OSError:
        return False


def _touch(data: Path) -> None:
    try:
        (data / ALIVE_FILE).touch()
    except OSError:
        pass


def _listen_stdin(timeout: float) -> bool | None:
    """Wait up to ``timeout`` for the client: True a ping arrived, False the client closed the pipe, None nothing."""
    try:
        ready, _, _ = select.select([0], [], [], timeout)
        if not ready:
            return None
        return bool(os.read(0, 4096))
    except (OSError, ValueError):
        return False


def scan(db: sqlite3.Connection, after: int, clock: datetime | None = None) -> tuple[int, list[dict]]:
    """(scanned-through seq, announcements) for the events after ``after``. One announcement per (bot, kind)."""
    clock = clock or datetime.now(timezone.utc)
    rows = db.execute(
        "SELECT e.seq, e.key, e.cls, e.bot_id, e.ref, e.kind, e.created_at, b.name AS bot_name, b.notify AS bot_notify "
        "FROM notify_events e LEFT JOIN bots b ON b.id = e.bot_id WHERE e.seq > ? ORDER BY e.seq LIMIT ?",
        (after, BATCH)).fetchall()
    through = after
    groups: OrderedDict[tuple[str, str], dict] = OrderedDict()
    for row in rows:
        through = row["seq"]
        shown = WATCHED.get((row["cls"], row["kind"]))
        if shown is None or not _age_ok(row["created_at"], clock) or not row["bot_notify"]:
            continue
        info = _still_open(db, row)
        if info is None:
            continue
        key = (row["bot_id"] or "", shown)
        group = groups.get(key)
        if group is None:
            groups[key] = {"type": "event", "seq": row["seq"], "kind": shown, "bot_id": row["bot_id"] or "",
                           "bot": row["bot_name"] or "A bot", "count": 1, "text": info["text"]}
        else:
            group["count"] += 1
            group["seq"] = row["seq"]
            group["text"] = info["text"] or group["text"]
    events = list(groups.values())
    for event in events:
        n, who = event["count"], event["bot"]
        event["title"] = f"{TITLES[event['kind']]}: {who}" if n == 1 else f"{n} {PLURAL[event['kind']]}: {who}"
        event["body"] = event["text"] or ("Open Bot Office to answer." if n == 1 else "Open Bot Office to see them.")
        event["hash"] = f"#bot={event['bot_id']}" if event["bot_id"] else "#needs"
    return through, events


def summarize(events: list[dict], through: int) -> dict:
    total = sum(e["count"] for e in events)
    return {"type": "summary", "seq": through, "count": total, "title": f"{total} things are waiting on you",
            "body": "Open Bot Office to see them.", "hash": "#needs"}


def _emit(out: TextIO, line: dict) -> None:
    out.write(json.dumps(line, separators=(",", ":")) + "\n")
    out.flush()


def serve(path: Path, after: int | None, out: TextIO, *, sleep: Callable[[float], None] = time.sleep,
          monotonic: Callable[[], float] = time.monotonic, polls: int | None = None,
          clock: Callable[[], datetime] | None = None,
          listen: Callable[[float], bool | None] | None = None, data: Path | None = None) -> None:
    """Stream until the client goes away (BrokenPipeError, or its stdin closes). ``after`` None means "from now";
    ``polls`` bounds the loop for tests. ``listen`` waits for a client ping (default: stdin of this process); with
    it the loop sleeps in ``listen`` instead of ``sleep``."""
    data = data or path.parent
    with closing(_connect(path)) as db:
        newest = max_seq(db)
    cursor = newest if after is None or after > newest else after
    _emit(out, {"type": "hello", "seq": cursor, "newest": newest})
    first, last_beat, done = True, monotonic(), 0
    last_ping: float | None = None
    while polls is None or done < polls:
        done += 1
        with closing(_connect(path)) as db:
            through, events = scan(db, cursor, clock() if clock else None)
            while first and through < max_seq(db):  # catching up: read the whole backlog before announcing anything
                through, more = scan(db, through, clock() if clock else None)
                events += more
        cursor = through
        if first and sum(e["count"] for e in events) > CATCH_UP_LIMIT:
            _emit(out, summarize(events, through))
        else:
            for event in events:
                _emit(out, event)
        if events:
            last_beat = monotonic()
        first = False
        if monotonic() - last_beat >= HEARTBEAT:
            _emit(out, {"type": "beat", "seq": cursor})
            last_beat = monotonic()
        if last_ping is not None and monotonic() - last_ping < CLIENT_SILENCE:
            _touch(data)
        if polls is None or done < polls:
            if listen is None:
                sleep(POLL_SECONDS)
            else:
                heard = listen(POLL_SECONDS)
                if heard is False:
                    return
                if heard:
                    last_ping = monotonic()


def parse_original(raw: str | None) -> tuple[bool, int | None]:
    """(test, after) from the client's SSH command. Anything unexpected is "from now"."""
    match = _ORIGINAL.match(raw or "")
    if not match:
        return False, None
    if match.group(1) == "test":
        return True, None
    value = match.group(2)
    return False, None if value == "now" else int(value)


def main(argv: list[str] | None = None, out: TextIO | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    out = out or sys.stdout
    db_path = data_dir() / "agentdesk.sqlite3"
    if "--db" in args:
        db_path = Path(args[args.index("--db") + 1])
    mode = args[0] if args else "serve"
    if mode != "serve":
        sys.stderr.write("usage: python -m botoffice.desktop_notify serve [--db PATH]\n")
        return 2
    test, after = parse_original(os.environ.get("SSH_ORIGINAL_COMMAND"))
    if test:
        with closing(_connect(db_path)) as db:
            newest = max_seq(db)
        _emit(out, {"type": "hello", "seq": newest, "newest": newest})
        _emit(out, {"type": "event", "seq": newest, "kind": "test", "bot_id": "", "bot": "Bot Office", "count": 1,
                    "text": "", "title": "Bot Office test notification",
                    "body": "Desktop notifications are working. Click to open Bot Office.", "hash": "#needs"})
        return 0
    try:
        serve(db_path, after, out, listen=_listen_stdin)
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    except sqlite3.Error as exc:
        sys.stderr.write(f"desktop_notify: database error: {type(exc).__name__}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

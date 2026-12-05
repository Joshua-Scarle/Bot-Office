"""Persistent, model-free watches for work started during a bot turn.

Review fixes (0.12.61):
- poll runs off the scheduler tick (scheduler starts it in its own thread) and never runs a bot's
  regex in this process: new log bytes (at most READ_CAP per poll, from a stored offset) are
  matched in a short-lived child process with a time limit, so a slow regex or a huge file
  cannot stall other bots. Manual watches are capped per bot (MAX_MANUAL).
- a watch wakes the bot through the normal wake-up rules (owner stop, paused task, chat-only,
  auto-continue off); the owner's Stop (task, bot, or cancelling the running turn) cancels the
  pending watches it covers.
- auto_watch adds one watch per turn covering all its leftover processes; it fires once, when all
  have exited. An auto watch that reaches its deadline (a daemon, a dev server) expires with a
  chat line instead of a turn. Watches that fire in the same poll for the same bot and task share
  one turn.
- a manual PID watch only accepts processes owned by the user bots run as.
- after a restart, pending PID watches whose processes are gone (the restart stops them) end with
  a chat line instead of waking every bot at once.

1.0.12 (Dec 3 watch misses):
- every path that ends a watch records how (end_reason, end_detail, ended_at), and why the wake-up was
  skipped when ``Assignments._fire`` drops it; ``bot-task admin watches BOT`` shows them (``admin_listing``).
- a watch that fires while its bot has had MAX_WAKEUPS_PER_DAY wake-ups in the last 24 hours is deferred,
  not dropped: it stays pending with its result kept, says so once in the chat, and wakes the bot as soon as
  the rolling window has room (before, the wake-up was cancelled and the bot never heard of it).
- after a restart, a bot whose manual PID watches ended gets one normal wake-up turn listing them (at most
  one per bot per restart, through the usual wake-up rules), not only a chat line; auto watches get the chat
  line only, as before. At the daily limit that wake-up is deferred like a watch: the manual watches stay
  pending (result RESTART_RESULT) and poll sends the one wake-up once there is room.
- review: before deferring, ``Assignments.wake_skip_reason`` runs ``_fire``'s other checks (task closed,
  blocked or waiting on the owner, auto-continue off, Stop, budget), so a wake-up that could never fire ends
  at once with its reason instead of a "waits until the limit allows one" line. Skip reasons are cut to
  WHY_CAP characters.

1.0.14 (smart limits): the daily wake-up limit is gone, so a watch is never deferred any more: it fires its
wake-up at once, and the wake-up's turn waits only if ``pacing.gate`` paces the bot for making no progress.
Watches deferred by an older version (deferred_at set) still fire at the next poll with their kept result.

1.0.20.5 (Dec 5 usage audit: `launch.log` regex watches woke a 200k-context bot every 30-60 s):
- same-watch cooldown: a manual file or regex watch whose (bot, path, pattern) already fired within the last
  WATCH_COALESCE_MINUTES is held, not fired: its result is kept (``result``, ``held_until``) so the match is never
  lost, and it fires at the first poll after the cooldown ends. PID watches, auto watches and other paths or
  patterns fire at once as before.
- queued watch wake-up merge: when the bot already has a queued, never-started watch wake-up on the same task
  (prompt starting "Background watch "), a new fire is appended to that turn's prompt (capped at
  WATCH_WAKE_MAX_CHARS: past it log lines are dropped, then only a one-line mention is added; once even that
  does not fit, the fire gets a turn of its own) instead of queuing a second turn.
"""
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import json
import os
import pwd
import re
import stat
import subprocess
import sys

from . import attachments
from uuid import uuid4

from . import isolation, priority, procs
from .assignments import AssignmentError, now

MAX_AUTO = 10  # pending auto watches per bot (one per turn)
MAX_MANUAL = 10  # pending manual watches per bot
WHY_CAP = 120  # characters of a skip reason kept in end_detail and shown by admin watches
READ_CAP = 4 * 1024 * 1024  # bytes of new log text matched per poll; further behind skips to the tail
LINE_CAP = 65536  # characters of one line given to the regex
REGEX_SECONDS = 5.0
REGEX_CPU_SECONDS = 10  # 0.12.79: hard CPU cap for the matcher child
WATCH_COALESCE_MINUTES = 5  # 1.0.20.5: a file/regex watch on the same (bot, path, pattern) fires at most this often
WATCH_WAKE_PREFIX = 'Background watch '  # how a watch wake-up's prompt starts (merge finds it by this)
WATCH_WAKE_MAX_CHARS = 60_000  # a merged watch wake-up prompt stops growing here

# runs in a child process (python -I -S): a catastrophic regex is killed by the timeout
_MATCHER = (
    "import re,sys\n"
    "p=re.compile(sys.argv[1]);n=int(sys.argv[2])\n"
    "for l in sys.stdin.buffer.read().decode(errors='replace').splitlines():\n"
    "    if p.search(l[:n]):\n"
    "        print('match');break\n"
)


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS run_watches (
        id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, assignment_id TEXT, job_id TEXT,
        pid INTEGER, pid_start INTEGER, path TEXT, pattern TEXT, log_path TEXT,
        note TEXT NOT NULL, created_at TEXT NOT NULL, deadline TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', auto INTEGER NOT NULL DEFAULT 0,
        wakeup_id TEXT, pids TEXT, offset INTEGER NOT NULL DEFAULT 0)""")
    have = {row[1] for row in db.execute("PRAGMA table_info(run_watches)")}
    if "pids" not in have:
        db.execute("ALTER TABLE run_watches ADD COLUMN pids TEXT")
    if "offset" not in have:
        db.execute("ALTER TABLE run_watches ADD COLUMN offset INTEGER NOT NULL DEFAULT 0")
    # 1.0.12: how a watch ended (see END_LABELS), and a fire held back by the daily wake-up limit (gone in 1.0.14)
    # 1.0.20.5: held_until = a fire held by the same-watch cooldown (result kept) fires at or after this time
    for column in ("ended_at", "end_reason", "end_detail", "result", "deferred_at", "held_until"):
        if column not in have:
            db.execute(f"ALTER TABLE run_watches ADD COLUMN {column} TEXT")


# end_reason values (1.0.12); rows ended before then have none and are inferred by admin_listing
END_LABELS = {
    'fired': 'fired',
    'expired': 'expired (auto watch still running at its deadline)',
    'wake_skipped': 'fired, but the wake-up was skipped',
    'not_woken': 'fired, but no wake-up was made',
    'restart': 'cancelled by restart',
    'bot': 'cancelled by the bot',
    'owner': "cancelled by the owner's Stop",
    'bot_deleted': 'cancelled: bot deleted',
}


def _end(db, ids, status, reason, detail=None, wakeup_id=None):
    """Mark pending watches *ids* ended, recording how (in the caller's transaction)."""
    ids = list(ids)
    if not ids:
        return 0
    return db.execute(f"UPDATE run_watches SET status=?, end_reason=?, end_detail=?, ended_at=?, "
                      f"wakeup_id=coalesce(?, wakeup_id) WHERE status='pending' AND id IN ({','.join('?' * len(ids))})",
                      (status, reason, detail, now().isoformat(), wakeup_id, *ids)).rowcount


def _runner_uid():
    """The uid bot processes run as: the isolation user, else this service's own."""
    launcher = isolation.active()
    if launcher is not None:
        try:
            return pwd.getpwnam(launcher.user).pw_uid
        except (KeyError, AttributeError):
            return None
    return os.getuid()


def _bots_process(pid):
    uid = _runner_uid()
    try:
        return uid is not None and os.stat(f'/proc/{pid}').st_uid == uid
    except OSError:
        return False


def add(assignments, bot_id, job_id=None, assignment_id=None, *, pid=None, path=None, pattern=None,
        log_path=None, note='', max_wait=10800, auto=False, pid_start=None, pids=None):
    if not (pid or path or pids):
        raise AssignmentError(400, 'give a PID or a file condition')
    if pid is not None and pid <= 0:
        raise AssignmentError(400, 'PID must be positive')
    if pattern and not path:
        raise AssignmentError(400, 'a regex needs a file')
    try:
        if pattern:
            re.compile(pattern)
    except re.error as exc:
        raise AssignmentError(400, f'invalid regex: {exc}') from exc
    if not note.strip() or not 0 < max_wait <= 86400:
        raise AssignmentError(400, 'give a note and a max wait between 1 second and 24 hours')
    if pid and not auto and not _bots_process(pid):
        # never another user's process: whether it exists or when it exits is not the bot's to learn
        raise AssignmentError(403, 'not a process the bots run')
    if path and not pattern and not auto and _file_ready(assignments, job_id, path):
        # `cmd > out.md &` creates out.md when cmd starts, so a plain file watch would fire at once
        # and nothing would wake the bot when cmd finishes
        raise AssignmentError(400, (
            f'{path} already exists, so a --file watch without --regex would fire right away. '
            'A shell redirect (cmd > file) creates the file when the command starts, not when it finishes. '
            'To wait for a background command, use --pid PID (fires when that process exits; $! after `cmd &`), '
            'or --regex PATTERN with --file (fires on a line that only the finished output writes).'))
    stamp = now()
    watch_id = str(uuid4())
    with closing(assignments._tx()) as db:
        if assignment_id:
            row = assignments._assignee_row(db, assignment_id, bot_id)
            if row['status'] in ('done', 'dropped'):
                raise AssignmentError(409, 'task is closed')
            assignment_id = row['id']
        count = db.execute("SELECT count(*) FROM run_watches WHERE bot_id=? AND status='pending' AND auto=?",
                           (str(bot_id), int(auto))).fetchone()[0]
        if auto and count >= MAX_AUTO:
            db.rollback()
            return None
        if not auto and count >= MAX_MANUAL:
            db.rollback()
            raise AssignmentError(409, f'at most {MAX_MANUAL} pending watches; remove one first')
        if auto and job_id and db.execute("SELECT 1 FROM run_watches WHERE job_id=? AND auto=1 AND status='pending'",
                                          (str(job_id),)).fetchone():
            db.rollback()
            return None
        if pid and pid_start is None:
            pid_start = procs._starttime(pid) or -1
        db.execute("INSERT INTO run_watches (id,bot_id,assignment_id,job_id,pid,pid_start,path,pattern,log_path,note,"
                   "created_at,deadline,auto,pids) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (watch_id, str(bot_id), str(assignment_id) if assignment_id else None, str(job_id) if job_id else None,
                    pid, pid_start if pid else None, path, pattern,
                    log_path, note.strip()[:2000], stamp.isoformat(), (stamp + timedelta(seconds=max_wait)).isoformat(),
                    int(auto), json.dumps([list(p) for p in pids]) if pids else None))
        db.commit()
    return watch_id


def listing(assignments, bot_id):
    with closing(assignments.store._connect()) as db:
        return [dict(r) for r in db.execute("SELECT * FROM run_watches WHERE bot_id=? AND status='pending' ORDER BY created_at", (str(bot_id),))]


def remove(assignments, bot_id, ref):
    with closing(assignments._tx()) as db:
        rows = db.execute("SELECT id FROM run_watches WHERE bot_id=? AND status='pending' AND id LIKE ?", (str(bot_id), ref + '%')).fetchall()
        if len(ref) < 8 or len(rows) != 1:
            raise AssignmentError(404, 'watch not found or ambiguous')
        _end(db, [rows[0][0]], 'cancelled', 'bot', 'bot-task unwatch')
        db.commit()


def cancel_pending(db, *, assignment_ids=(), bot_id=None, job_id=None, reason='owner'):
    """The owner stopped something (or deleted the bot: *reason* 'bot_deleted'): its pending watches never
    fire (runs in the caller's transaction). Returns how many were cancelled."""
    try:
        detail = 'bot deleted' if reason == 'bot_deleted' else None
        cancelled = 0
        if assignment_ids:
            ids = list(assignment_ids)
            found = [r[0] for r in db.execute(f"SELECT id FROM run_watches WHERE status='pending' AND "
                                              f"assignment_id IN ({','.join('?' * len(ids))})", ids)]
            cancelled += _end(db, found, 'cancelled', reason, detail or 'task stopped')
        if bot_id is not None:
            found = [r[0] for r in db.execute("SELECT id FROM run_watches WHERE status='pending' AND bot_id=?",
                                              (str(bot_id),))]
            cancelled += _end(db, found, 'cancelled', reason, detail or 'bot stopped')
        if job_id is not None:
            found = [r[0] for r in db.execute("SELECT id FROM run_watches WHERE status='pending' AND job_id=?",
                                              (str(job_id),))]
            cancelled += _end(db, found, 'cancelled', reason, detail or 'turn cancelled')
        return cancelled
    except Exception as exc:  # an old database without the table: nothing to cancel
        if 'no such table' in str(exc):
            return 0
        raise


def _open_file(assignments, row, name):
    """Open a regular, unprotected file; check the actual descriptor against link swaps."""
    path = Path(name)
    data_dir = assignments.store.path.resolve().parent
    own = data_dir / 'workspaces' / str(row['job_id']) if row['job_id'] else None
    dirs, files = attachments.denylist(data_dir, getattr(assignments, 'watch_private_dir', None))
    def allowed(candidate):
        candidate = Path(candidate)
        in_own = own and (candidate == own or own in candidate.parents)
        if in_own:
            return not attachments._name_denied(candidate)
        return not attachments.is_denied(candidate, dirs, files)
    lexical = Path(os.path.abspath(path))
    real = Path(os.path.realpath(path))
    if not allowed(lexical) or not allowed(real):
        raise OSError('protected path')
    fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        actual = Path(os.readlink(f'/proc/self/fd/{fd}'))
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not allowed(actual):
            raise OSError('not an allowed regular file')
        return os.fdopen(fd, 'rb')
    except BaseException:
        os.close(fd)
        raise


def _regex_matches(pattern, data):
    """True/False, or None when the regex ran out of time (killed with its child process)."""
    try:
        done = priority.run_bounded([sys.executable, '-I', '-S', '-c', _MATCHER, pattern, str(LINE_CAP)],
                                    input=data, timeout=REGEX_SECONDS, cpu_seconds=REGEX_CPU_SECONDS)
    except subprocess.TimeoutExpired:
        return None
    return b'match' in done.stdout


def _scan_new(assignments, row, path):
    """Match the pattern against the bytes added since the last poll. Returns (result, new offset)."""
    with _open_file(assignments, row, path) as f:
        size = os.fstat(f.fileno()).st_size
        offset = row['offset'] or 0
        if size < offset:  # truncated or replaced: start again
            offset = 0
        if size - offset > READ_CAP:  # far behind (a huge file): only its tail is read
            offset = size - READ_CAP
        if size == offset:
            return None, offset
        f.seek(offset)
        data = f.read(READ_CAP)
    matched = _regex_matches(row['pattern'], data)
    if matched is None:
        return (f'the regex took over {REGEX_SECONDS:g} s to check {path}, so the watch stopped; '
                'register it again with a simpler pattern'), offset
    if matched:
        return f'pattern matched in {path}', offset
    # a trailing partial line is read again next time, complete
    # (a full chunk with no line end is consumed: one over-long line is not read forever)
    cut = data.rfind(b'\n') + 1
    return None, offset + (len(data) if len(data) >= READ_CAP else cut)


def _gone(pid, start):
    now_start = procs._starttime(pid)
    return now_start is None or procs._zombie(pid) or (start is not None and now_start != start)


def _group(row):
    return [tuple(p) for p in json.loads(row['pids'])] if row['pids'] else []


def _processes_gone(row):
    """True when every watched process has exited (or no process is watched: None)."""
    if row['pids']:
        return all(_gone(pid, start) for pid, start in _group(row))
    if row['pid']:
        return _gone(row['pid'], row['pid_start'])
    return None


def _result(assignments, row, updates):
    """Why *row* fires now, 'expired' for an auto watch past its deadline, else None.
    *updates* collects column changes (the regex offset) to save if it does not fire."""
    if now() >= datetime.fromisoformat(row['deadline']):
        return 'expired' if row['auto'] else 'timed out'
    if row['pids']:
        pids = _group(row)
        if _processes_gone(row):
            return f"the {len(pids)} background process{'es' if len(pids) != 1 else ''} of that turn exited"
        return None
    if row['pid']:
        pid = row['pid']
        if _gone(pid, row['pid_start']):
            detail = 'exit status unavailable'
            try:
                info = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                if info is not None:
                    detail = (f'exit status {info.si_status}' if info.si_code == os.CLD_EXITED
                              else f'terminated by signal {info.si_status}')
            except (ChildProcessError, OSError):
                pass
            return f'PID {pid} exited ({detail})'
    if row['path']:
        try:
            path = Path(row['path'])
            if row['pattern']:
                result, offset = _scan_new(assignments, row, path)
                if offset != (row['offset'] or 0):
                    updates['offset'] = offset
                return result
            with _open_file(assignments, row, path):
                return f'{path} appeared'
        except OSError:
            pass
    return None


def _file_ready(assignments, job_id, path):
    """True when a plain file watch on *path* would fire on the next poll. Checked through the same
    allowed-path rules as the poll, so a refusal never reveals whether a protected file exists."""
    try:
        with _open_file(assignments, {'job_id': job_id}, path):
            return True
    except OSError:
        return False


def _log_tail(assignments, row):
    if not row['log_path']:
        return ''
    try:
        with _open_file(assignments, row, row['log_path']) as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 16384))
            return '\n'.join(f.read().decode(errors='replace').splitlines()[-20:])
    except OSError:
        return ''


def poll(assignments):
    """Check every pending watch; fire one turn per (bot, task) for those that are due.
    Slow work (file reads, the bot's regex in a child process) happens outside any transaction."""
    with closing(assignments.store._connect()) as db:
        rows = db.execute("SELECT * FROM run_watches WHERE status='pending' ORDER BY created_at").fetchall()
    due = {}
    restarted = {}
    due_keys = {}  # 1.0.20.5: (bot, path, pattern) -> the (bot, task) group firing it in this poll
    for row in rows:
        if row['deferred_at'] and row['result'] == RESTART_RESULT:
            restarted.setdefault(row['bot_id'], []).append(row)  # one restart wake-up per bot, when there is room
            continue
        updates = {}
        held = _held_until(row)
        if held is not None and row['result']:
            if now() < held:
                continue  # 1.0.20.5: held by the same-watch cooldown; its kept result fires once it ends
            result = row['result']
        else:
            try:
                # a watch deferred by the daily wake-up limit (before 1.0.14) already fired: keep its first result
                result = row['result'] if row['deferred_at'] and row['result'] else _result(assignments, row, updates)
            except Exception:
                continue
            if updates and not result:
                with closing(assignments.store._connect()) as db:
                    db.execute("UPDATE run_watches SET offset=? WHERE id=? AND status='pending'", (updates['offset'], row['id']))
                    db.commit()
        if result and _coalesced(row):
            # 1.0.20.5: the same (bot, path, pattern) fired recently, or fires in this poll for another task
            group = (row['bot_id'], row['assignment_id'])
            key = _coalesce_key(row)
            until = _cooldown_until(assignments, row)
            if until is None and due_keys.get(key, group) != group:
                until = now() + timedelta(minutes=WATCH_COALESCE_MINUTES)
            if until is not None and now() < until:
                _hold(assignments, row, result, until)
                continue
            due_keys.setdefault(key, group)
        if result:
            due.setdefault((row['bot_id'], row['assignment_id']), []).append((row, result, _log_tail(assignments, row)))
    fired = 0
    for (bot_id, assignment_id), items in due.items():
        fired += _fire_group(assignments, bot_id, assignment_id, items)
    for bot_id, items in restarted.items():
        fired += _restart_wake(assignments, bot_id, items)
    return fired


def _coalesced(row):
    """1.0.20.5: a watch the same-watch cooldown applies to: a manual file or regex watch (not a PID watch)."""
    return bool(row['path']) and not row['auto'] and not row['pid'] and not row['pids']


def _coalesce_key(row):
    return (row['bot_id'], row['path'], row['pattern'] or '')


def _held_until(row):
    try:
        value = row['held_until']
    except (IndexError, KeyError):
        return None
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def _cooldown_until(assignments, row):
    """When the same-watch cooldown for *row* ends: WATCH_COALESCE_MINUTES after the last time another watch of
    the same bot on the same path and pattern fired (woke the bot or was merged into its wake-up); None when
    none fired that recently."""
    since = (now() - timedelta(minutes=WATCH_COALESCE_MINUTES)).isoformat()
    with closing(assignments.store._connect()) as db:
        last = db.execute("SELECT max(ended_at) FROM run_watches WHERE bot_id=? AND path=? AND coalesce(pattern,'')=? "
                          "AND id!=? AND end_reason='fired' AND ended_at>=?",
                          (row['bot_id'], row['path'], row['pattern'] or '', row['id'], since)).fetchone()[0]
    if not last:
        return None
    return datetime.fromisoformat(last) + timedelta(minutes=WATCH_COALESCE_MINUTES)


def _hold(assignments, row, result, until):
    """Keep *row* pending with its fire *result* until *until* (the match is not lost if the log moves on)."""
    with closing(assignments.store._connect()) as db:
        db.execute("UPDATE run_watches SET result=?, held_until=? WHERE id=? AND status='pending'",
                   (result[:500], until.isoformat(), row['id']))
        db.commit()


def _queued_watch_wake(db, bot_id, assignment_id):
    """1.0.20.5: *bot_id*'s queued watch wake-up turn on the same task (None: a chat one) that never started,
    if any (the oldest); on a task only while that task is active."""
    return db.execute(
        "SELECT j.id, j.prompt FROM jobs j WHERE j.bot_id=? AND j.status='queued' AND j.source='wakeup' "
        "AND j.auto_kind='wakeup' AND j.started_at IS NULL AND j.first_started_at IS NULL "
        "AND substr(j.prompt, 1, ?)=? AND j.assignment_id IS ? AND (j.assignment_id IS NULL OR EXISTS "
        "(SELECT 1 FROM assignments a WHERE a.id=j.assignment_id AND a.status='active')) "
        "ORDER BY j.created_at, j.id LIMIT 1",
        (bot_id, len(WATCH_WAKE_PREFIX), WATCH_WAKE_PREFIX, assignment_id)).fetchone()


def _merge_watch_wake(db, bot_id, assignment_id, queued, parts, live, note):
    """Append the fired watches (*parts*, one per watch in *live*) to the queued watch wake-up *queued*. Past
    WATCH_WAKE_MAX_CHARS a watch's log lines are dropped, then it gets only a one-line mention. Records a fired
    wakeups row on that job, like a merged reply wake-up. Returns the wakeups row id, or None (nothing changed)
    when even a one-line mention no longer fits: the fire then gets a turn of its own."""
    prompt = (queued['prompt'] or '').rstrip()
    for (row, result, _log), part in zip(live, parts):
        room = WATCH_WAKE_MAX_CHARS - len(prompt) - 2
        if len(part) > room:
            part = f"{WATCH_WAKE_PREFIX}{row['id']} fired: {result}.\nNext: {row['note'][:500]}"
        if len(part) > room:
            part = f"{WATCH_WAKE_PREFIX}{row['id']} fired as well: {result[:200]} (too long to add here)."
        if len(part) > room:
            return None  # full: a turn of its own, never a silently dropped fire
        prompt = f"{prompt}\n\n{part}"
    db.execute("UPDATE jobs SET prompt=? WHERE id=?", (prompt, queued['id']))
    line = db.execute("SELECT id, text FROM messages WHERE job_id=? AND role='user' ORDER BY id LIMIT 1",
                      (queued['id'],)).fetchone()
    if line is not None and len(line['text'] or '') < 500:
        db.execute("UPDATE messages SET text=? WHERE id=?", (f"{line['text']}; {note[:120]}", line['id']))
    stamp = now().isoformat()
    wake_id = str(uuid4())
    db.execute("INSERT INTO wakeups (id,bot_id,assignment_id,note,status,created_at,fired_at,job_id) "
               "VALUES (?,?,?,?,'fired',?,?,?)", (wake_id, bot_id, assignment_id, note[:2000], stamp, stamp, queued['id']))
    return wake_id


def _fire_group(assignments, bot_id, assignment_id, items):
    with closing(assignments._tx()) as db:
        try:
            live = []
            for row, result, log in items:
                if db.execute("SELECT 1 FROM run_watches WHERE id=? AND status='pending'", (row['id'],)).fetchone():
                    live.append((row, result, log))
            expired = [row for row, result, _ in live if result == 'expired']
            live = [item for item in live if item[1] != 'expired']
            _end(db, [row['id'] for row in expired], 'expired', 'expired')
            if expired:
                assignments._system_line(db, bot_id, "Stopped watching background work still running after its "
                                         f"time limit (no wake-up): {'; '.join(r['note'][:80] for r in expired)}.")
            if not live:
                db.commit()
                return 0
            ids = [row['id'] for row, _, _ in live]
            marks = ','.join('?' * len(ids))
            bot = db.execute("SELECT * FROM bots WHERE id=?", (bot_id,)).fetchone()
            task = db.execute("SELECT status FROM assignments WHERE id=?", (assignment_id,)).fetchone() if assignment_id else None
            retired = db.execute("SELECT 1 FROM bot_section_members m JOIN bot_sections s ON s.id=m.section_id WHERE m.bot_id=? AND lower(s.name) IN ('retired','hidden')", (bot_id,)).fetchone()
            if not bot or bot['chat_only'] or retired or (assignment_id and (not task or task['status'] in ('done', 'dropped'))):
                detail = ('bot gone' if not bot else 'chat-only bot' if bot['chat_only'] else 'retired or hidden bot'
                          if retired else 'task closed')
                _end(db, ids, 'cancelled', 'not_woken', detail)
                db.commit()
                return 0
            note = live[0][0]['note'] if len(live) == 1 else f"{len(live)} background watches fired"
            parts = []
            for row, result, log in live:
                part = f"{WATCH_WAKE_PREFIX}{row['id']} fired: {result}.\nNext: {row['note']}"
                held = _held_until(row)
                if held is not None:
                    part += (f"\n(Held until {held.isoformat()[:19].replace('T', ' ')} UTC: this watch's file and "
                             f"pattern had fired within the last {WATCH_COALESCE_MINUTES} minutes.)")
                if row['deferred_at']:
                    part += (f"\n(It fired at {row['deferred_at'][:19].replace('T', ' ')} UTC; the wake-up waited for "
                             "the daily wake-up limit of an older Bot-Office version.)")
                if log:
                    part += f"\nLast lines of {row['log_path']}:\n{log}"
                parts.append(part)
            for row, result, _ in live:
                db.execute("UPDATE run_watches SET result=? WHERE id=?", (result[:500], row['id']))
            queued = _queued_watch_wake(db, bot_id, assignment_id)
            # 1.0.20.5: one queued watch turn reads every fire, instead of a turn per fire
            merged = _merge_watch_wake(db, bot_id, assignment_id, queued, parts, live, note) if queued else None
            if merged is not None:
                _end(db, ids, 'fired', 'fired', 'merged into the queued watch wake-up', merged)
                db.commit()
                return 0
            prompt = '\n\n'.join(parts)
            wake_id = str(uuid4())
            db.execute("INSERT INTO wakeups (id,bot_id,assignment_id,note,status,created_at) VALUES (?,?,?,?,'pending',?)",
                       (wake_id, bot_id, assignment_id, note[:2000], now().isoformat()))
            wake = db.execute('SELECT * FROM wakeups WHERE id=?', (wake_id,)).fetchone()
            # the normal wake-up rules apply: an owner-stopped or paused task, chat-only, auto-continue off
            why = []
            fired = assignments._fire(db, wake, custom=(prompt, f"Background watch: {note}"), why=why)
            if fired:
                _end(db, ids, 'fired', 'fired', None, wake_id)
            else:
                _end(db, ids, 'cancelled', 'wake_skipped', (why[0] if why else 'wake-up not queued')[:WHY_CAP], wake_id)
            db.commit()
            return fired
        except BaseException:
            db.rollback()
            raise


RESTART_NOTE = 'Bot-Office restarted; watched background processes are gone'
RESTART_RESULT = 'process gone after a Bot-Office restart'  # marks a manual watch waiting for its restart wake-up


def after_restart(assignments):
    """At startup: a restart stops the processes bots started in a turn with `cmd &`, nohup or setsid
    (they live in the controller's cgroup; systemd-run --user units survive), so pending PID watches whose
    processes are gone end, with a chat line. 1.0.12: a bot whose *manual* PID watches ended also gets one
    normal wake-up turn listing them (auto watches: the chat line only). A watch an older version deferred
    is left alone (poll wakes it)."""
    with closing(assignments.store._connect()) as db:
        rows = db.execute("SELECT * FROM run_watches WHERE status='pending' AND deferred_at IS NULL "
                          "AND (pid IS NOT NULL OR pids IS NOT NULL)").fetchall()
    ended = {}
    for row in rows:
        if _processes_gone(row):
            ended.setdefault(row['bot_id'], []).append(row)
    for bot_id, items in ended.items():
        _restart_wake(assignments, bot_id, items)
    return sum(len(items) for items in ended.values())


def _restart_wake(assignments, bot_id, items):
    """End *bot_id*'s restart-stopped watches *items* and send at most one wake-up for its manual ones.
    Called by after_restart, and by poll for manual watches whose restart wake-up an older version deferred
    at its daily wake-up limit (deferred_at, result RESTART_RESULT); since 1.0.14 nothing defers it."""
    with closing(assignments._tx()) as db:
        try:
            items = [r for r in items if db.execute("SELECT 1 FROM run_watches WHERE id=? AND status='pending'",
                                                    (r['id'],)).fetchone()]
            if not items:
                db.commit()
                return 0
            fresh = [r for r in items if not r['deferred_at']]  # not yet announced in the chat
            manual = [r for r in items if not r['auto']]
            auto = [r for r in items if r['auto']]
            if fresh:
                assignments._system_line(db, bot_id, "Bot-Office restarted and the background processes it was "
                                         "watching are gone, so these watches ended: "
                                         f"{'; '.join(r['note'][:80] for r in fresh)}.")
            _end(db, [r['id'] for r in auto], 'cancelled', 'restart', 'auto watch: chat line only')
            if not manual:
                db.commit()
                return 0
            ids = [r['id'] for r in manual]
            # one wake-up per bot: on the task when every watch was on the same open task, else a chat turn
            tasks = {r['assignment_id'] for r in manual}
            task_id = tasks.pop() if len(tasks) == 1 else None
            if task_id and not db.execute("SELECT 1 FROM assignments WHERE id=? AND status NOT IN ('done','dropped')",
                                          (task_id,)).fetchone():
                task_id = None
            lines = []
            for r in manual:
                what = f"PID {r['pid']}" if r['pid'] else f"{len(_group(r))} processes"
                lines.append(f"- watch {r['id'][:8]} ({what}, set {r['created_at'][:16].replace('T', ' ')} UTC): {r['note']}")
            prompt = ("Bot-Office restarted, and the processes these background watches waited for are gone, so the "
                      "watches ended without firing:\n" + '\n'.join(lines) + "\n\nA restart stops processes a turn "
                      "started with `cmd &`, nohup or setsid. Check each one's output or log: it may have finished "
                      "before the restart, or been stopped by it. Re-run what was stopped (a `systemd-run --user` "
                      "unit survives restarts) and set a new watch if you still need one. If nothing needs doing, "
                      "say so briefly.")
            waited = sorted(r['deferred_at'] for r in manual if r['deferred_at'])
            if waited:
                prompt += (f"\n\n(The restart was at about {waited[0][:19].replace('T', ' ')} UTC; this wake-up waited "
                           "for the daily wake-up limit of an older Bot-Office version.)")
            wake_id = str(uuid4())
            db.execute("INSERT INTO wakeups (id,bot_id,assignment_id,note,status,created_at) VALUES (?,?,?,?,'pending',?)",
                       (wake_id, bot_id, task_id, RESTART_NOTE, now().isoformat()))
            wake = db.execute('SELECT * FROM wakeups WHERE id=?', (wake_id,)).fetchone()
            why = []
            fired = assignments._fire(db, wake, custom=(prompt, f"Background watch: {RESTART_NOTE}"), why=why)
            detail = 'woken once after the restart' if fired else f"restart wake-up skipped: {why[0] if why else 'not queued'}"
            _end(db, ids, 'cancelled', 'restart', detail[:WHY_CAP], wake_id)
            db.commit()
            return fired
        except BaseException:
            db.rollback()
            raise


def _result_label(result):
    """The fire result without file paths (a regex or file watch names its file)."""
    if not result:
        return None
    if result.startswith('pattern matched'):
        return 'pattern matched'
    if result.endswith(' appeared'):
        return 'file appeared'
    if result.startswith('the regex took over'):
        return 'regex too slow; the watch stopped'
    return result[:200]


def _kind(row):
    if row['pids']:
        return 'pids'
    if row['pid']:
        return 'pid'
    return 'regex' if row['pattern'] else 'file'


def admin_listing(assignments, bot_id, since=None, limit=200):
    """bot-task admin watches, read-only: the bot's watches (newest first, created at or after *since*) and
    how each ended. Never the regex, paths or prompts; the note is cut to 80 characters. Rows ended
    before 1.0.12 recorded no end_reason: theirs is inferred from the status and the wake-up row."""
    sql = ("SELECT w.*, k.status AS wake_status, k.job_id AS wake_job, k.fired_at AS wake_fired_at "
           "FROM run_watches w LEFT JOIN wakeups k ON k.id = w.wakeup_id WHERE w.bot_id=?")
    args = [str(bot_id)]
    if since is not None:
        sql += " AND w.created_at >= ?"
        args.append(since)
    sql += " ORDER BY w.created_at DESC LIMIT ?"
    args.append(int(limit))
    with closing(assignments.store._connect()) as db:
        rows = db.execute(sql, args).fetchall()
    out = []
    for r in rows:
        reason, detail, ended = r['end_reason'], r['end_detail'], r['ended_at']
        held = _held_until(r)
        if r['status'] == 'pending' and held is not None and r['result']:
            how = (f'pending, held by the {WATCH_COALESCE_MINUTES}-minute same-watch cooldown '
                   f'(fires after {held.isoformat()})')
        elif r['status'] == 'pending':
            how = ('pending, restart wake-up deferred (pre-1.0.14 daily wake-up limit; fires at the next poll)'
                   if r['deferred_at'] and r['result'] == RESTART_RESULT
                   else 'pending, deferred (pre-1.0.14 daily wake-up limit; fires at the next poll)'
                   if r['deferred_at'] else 'pending')
        elif reason:
            how = END_LABELS.get(reason, reason)
        else:  # ended before 1.0.12: inferred
            ended = r['wake_fired_at']
            if r['status'] in ('fired', 'expired'):
                how = END_LABELS[r['status']]
            elif r['wakeup_id'] and r['wake_status'] == 'cancelled':
                how, detail = END_LABELS['wake_skipped'], "inferred; the reason is in the bot's chat (not recorded then)"
            else:
                how, detail = 'cancelled', ('inferred; not recorded then: a restart (process gone), a Stop, the bot, '
                                            'or a closed task')
        out.append({
            'id': r['id'], 'created_at': r['created_at'], 'kind': _kind(r), 'auto': bool(r['auto']),
            'status': r['status'], 'ended_at': ended, 'how_ended': how, 'detail': (detail or '')[:WHY_CAP] or None,
            'deferred_at': r['deferred_at'], 'held_until': held.isoformat() if held else None, 'result': _result_label(r['result']), 'deadline': r['deadline'],
            'assignment_id': r['assignment_id'], 'job_id': r['job_id'],
            'wakeup': ({'id': r['wakeup_id'], 'status': r['wake_status'], 'job_id': r['wake_job']}
                       if r['wakeup_id'] else None),
            'note': (r['note'] or '')[:80],
        })
    return out


def auto_watch(assignments, job, note):
    """One watch for all the turn's leftover processes: it fires once, when every one has exited."""
    if not job.bot_id:
        return
    launcher = isolation.active()
    found = launcher.scan_job(str(job.id)) if launcher else procs.scan(str(job.id)).found
    alive = sorted({(pid, start) for pid, start in found if not procs._zombie(pid)})
    if not alive:
        return
    try:
        return add(assignments, job.bot_id, job.id, job.assignment_id, pids=alive,
                   note=note or 'Background work from the previous turn finished; check its result.', auto=True)
    except AssignmentError:
        return None

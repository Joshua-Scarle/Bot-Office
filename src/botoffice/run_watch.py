"""Persistent, model-free watches for work started during a bot turn."""
from contextlib import closing
from datetime import timedelta
from pathlib import Path
import os
import re
import stat

from . import attachments
from uuid import uuid4

from . import isolation, procs
from .assignments import AssignmentError, now


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS run_watches (
        id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, assignment_id TEXT, job_id TEXT,
        pid INTEGER, pid_start INTEGER, path TEXT, pattern TEXT, log_path TEXT,
        note TEXT NOT NULL, created_at TEXT NOT NULL, deadline TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', auto INTEGER NOT NULL DEFAULT 0,
        wakeup_id TEXT)""")


def add(assignments, bot_id, job_id=None, assignment_id=None, *, pid=None, path=None, pattern=None,
        log_path=None, note='', max_wait=10800, auto=False, pid_start=None):
    if not (pid or path):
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
    stamp = now()
    watch_id = str(uuid4())
    with closing(assignments._tx()) as db:
        if assignment_id:
            row = assignments._assignee_row(db, assignment_id, bot_id)
            if row['status'] in ('done', 'dropped'):
                raise AssignmentError(409, 'task is closed')
            assignment_id = row['id']
        if auto and db.execute("SELECT count(*) FROM run_watches WHERE bot_id=? AND status='pending' AND auto=1", (str(bot_id),)).fetchone()[0] >= 10:
            db.rollback()
            return None
        if auto and db.execute("SELECT 1 FROM run_watches WHERE bot_id=? AND pid=? AND pid_start IS ? AND status='pending'", (str(bot_id), pid, pid_start)).fetchone():
            db.rollback()
            return None
        db.execute("INSERT INTO run_watches (id,bot_id,assignment_id,job_id,pid,pid_start,path,pattern,log_path,note,created_at,deadline,auto) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (watch_id, str(bot_id), str(assignment_id) if assignment_id else None, str(job_id) if job_id else None,
                    pid, pid_start if pid_start is not None else ((procs._starttime(pid) or -1) if pid else None), path, pattern,
                    log_path, note.strip()[:2000], stamp.isoformat(), (stamp + timedelta(seconds=max_wait)).isoformat(), int(auto)))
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
        db.execute("UPDATE run_watches SET status='cancelled' WHERE id=?", (rows[0][0],))
        db.commit()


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


def _result(assignments, row):
    from datetime import datetime
    if now() >= datetime.fromisoformat(row['deadline']):
        return 'timed out'
    if row['pid']:
        pid = row['pid']
        start = procs._starttime(pid)
        if start is None or procs._zombie(pid) or (row['pid_start'] is not None and start != row['pid_start']):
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
                with _open_file(assignments, row, path) as f:
                    if any(re.search(row['pattern'], line.decode(errors="replace")) for line in f):
                        return f"pattern matched in {path}"
            else:
                with _open_file(assignments, row, path):
                    return f'{path} appeared'
        except OSError:
            pass
    return None


def poll(assignments):
    with closing(assignments.store._connect()) as db:
        rows = db.execute("SELECT * FROM run_watches WHERE status='pending'").fetchall()
    fired = 0
    for row in rows:
        result = _result(assignments, row)
        if not result:
            continue
        log = ''
        if row['log_path']:
            try:
                with _open_file(assignments, row, row['log_path']) as f:
                    f.seek(0, os.SEEK_END)
                    f.seek(max(0, f.tell() - 16384))
                    log = '\n'.join(f.read().decode(errors='replace').splitlines()[-20:])
            except OSError:
                pass
        prompt = f"Background watch {row['id']} fired: {result}.\nNext: {row['note']}"
        if log:
            prompt += f"\nLast lines of {row['log_path']}:\n{log}"
        with closing(assignments._tx()) as db:
            current = db.execute("SELECT * FROM run_watches WHERE id=? AND status='pending'", (row['id'],)).fetchone()
            if current is None:
                db.rollback()
                continue
            bot = db.execute("SELECT * FROM bots WHERE id=?", (row['bot_id'],)).fetchone()
            task = db.execute("SELECT status FROM assignments WHERE id=?", (row['assignment_id'],)).fetchone() if row['assignment_id'] else None
            retired = db.execute("SELECT 1 FROM bot_section_members m JOIN bot_sections s ON s.id=m.section_id WHERE m.bot_id=? AND lower(s.name) IN ('retired','hidden')", (row['bot_id'],)).fetchone()
            if not bot or bot['chat_only'] or retired or (row['assignment_id'] and (not task or task['status'] in ('done', 'dropped'))):
                db.execute("UPDATE run_watches SET status='cancelled' WHERE id=?", (row['id'],))
                db.commit()
                continue
            wake_id = str(uuid4())
            db.execute("INSERT INTO wakeups (id,bot_id,assignment_id,note,status,created_at) VALUES (?,?,?,?,'pending',?)", (wake_id, row['bot_id'], row['assignment_id'], row['note'], now().isoformat()))
            wake = db.execute('SELECT * FROM wakeups WHERE id=?', (wake_id,)).fetchone()
            fired += assignments._fire(db, wake, custom=(prompt, f"Background watch: {row['note']}"), watch=True)
            db.execute("UPDATE run_watches SET status='fired', wakeup_id=? WHERE id=?", (wake_id, row['id']))
            db.commit()
    return fired


def auto_watch(assignments, job, note):
    if not job.bot_id:
        return
    launcher = isolation.active()
    found = launcher.scan_job(str(job.id)) if launcher else procs.scan(str(job.id)).found
    for pid, start in found:
        if not procs._zombie(pid):
            try:
                add(assignments, job.bot_id, job.id, job.assignment_id, pid=pid, pid_start=start,
                    note=note or 'Background work from the previous turn finished; check its result.', auto=True)
            except AssignmentError:
                pass

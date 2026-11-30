"""Background work watches survive turns and fire exactly once."""
from contextlib import closing
from datetime import timedelta
import json
import os
import threading
import time
from unittest.mock import ANY
import subprocess
from types import SimpleNamespace

import pytest
from botoffice import run_watch
from botoffice.assignments import Assignments, now
from uuid import uuid4

from test_assignments import H, client_for, make, jobs_of


@pytest.fixture(autouse=True)
def _no_auto_start(monkeypatch):
    """0.12.63 auto-starts idle bots' waiting tasks from the scheduler; these tests count only watch turns."""
    monkeypatch.setattr(Assignments, 'auto_start', lambda self: None)


def test_pid_exit_restart_and_no_duplicate(settings):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        proc = subprocess.Popen(['sleep', '30'])
        try:
            wid = run_watch.add(a, bot['id'], assignment_id=task['id'], pid=proc.pid, note='check result')
            assert run_watch.poll(a) == 0
            proc.terminate()
            proc.wait()
            a = Assignments(client.app.state.store)  # recreated controller
            assert run_watch.poll(a) == 1
            assert run_watch.poll(a) == 0
            jobs = jobs_of(a.store, task['id'])
            assert len(jobs) == 1 and wid in jobs[0].prompt and 'exit status unavailable' in jobs[0].prompt
        finally:
            if proc.poll() is None:
                proc.terminate(); proc.wait()


@pytest.mark.parametrize('regex', [None, 'FINISHED'])
def test_file_and_regex(settings, tmp_path, regex):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        path = tmp_path / 'output'
        run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(path), pattern=regex, log_path=str(path), note='read it')
        assert run_watch.poll(a) == 0
        path.write_text('FINISHED\nresult\n')
        assert run_watch.poll(a) == 1
        assert 'result' in jobs_of(a.store, task['id'])[0].prompt


def test_timeout(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        wid = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(tmp_path / 'never'), note='retry')
        with closing(a.store._connect()) as db:
            db.execute('UPDATE run_watches SET deadline=? WHERE id=?', ((now() - timedelta(seconds=1)).isoformat(), wid))
        assert run_watch.poll(a) == 1
        assert 'timed out' in jobs_of(a.store, task['id'])[0].prompt


@pytest.mark.parametrize('state', ['waiting_on_user', 'blocked'])
def test_paused_task_is_not_revived(settings, tmp_path, state):
    """Review fix (High): a watch obeys continuation.decide like any wake-up."""
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        path = tmp_path / 'done'
        path.touch()
        run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(path), note='retry')
        with closing(a.store._connect()) as db:
            db.execute('UPDATE assignments SET status=? WHERE id=?', (state, task['id']))
        assert run_watch.poll(a) == 0
        assert not jobs_of(a.store, task['id'])
        assert not run_watch.listing(a, bot['id'])


@pytest.mark.parametrize('status', ['done', 'dropped'])
def test_closed_task_never_fires(settings, tmp_path, status):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        path = tmp_path / 'done'
        path.touch()
        run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(path), note='check')
        with closing(a.store._connect()) as db:
            db.execute('UPDATE assignments SET status=? WHERE id=?', (status, task['id']))
        assert run_watch.poll(a) == 0
        assert not jobs_of(a.store, task['id'])


def test_paused_bot_never_fires(settings, tmp_path):
    with client_for(settings) as client:
        bot, _ = make(client)
        a = Assignments(client.app.state.store)
        path = tmp_path / 'done'
        path.touch()
        run_watch.add(a, bot['id'], path=str(path), note='check')
        with closing(a.store._connect()) as db:
            db.execute('UPDATE bots SET chat_only=1 WHERE id=?', (bot['id'],))
        assert run_watch.poll(a) == 0


def test_auto_watch_marked_process(settings):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        job = SimpleNamespace(id='test-job', bot_id=bot['id'], assignment_id=task['id'])
        proc = subprocess.Popen(['sleep', '30'], env={**os.environ, 'BOT_OFFICE_JOB_ID': job.id})
        try:
            run_watch.auto_watch(a, job, 'final status')
            assert any([proc.pid, ANY] in json.loads(w['pids']) for w in run_watch.listing(a, bot['id']))
            proc.terminate(); proc.wait()
            assert run_watch.poll(a) == 1
            assert 'final status' in jobs_of(a.store, task['id'])[0].prompt
        finally:
            if proc.poll() is None:
                proc.terminate(); proc.wait()


def test_retired_bot_never_fires(settings, tmp_path):
    with client_for(settings) as client:
        bot, _ = make(client)
        a = Assignments(client.app.state.store)
        path = tmp_path / 'done'
        path.touch()
        run_watch.add(a, bot['id'], path=str(path), note='check')
        with closing(a.store._connect()) as db:
            db.execute("INSERT INTO bot_sections (id,name,position,created_at) VALUES ('retired-test','Retired',0,?)", (now().isoformat(),))
            db.execute("INSERT OR REPLACE INTO bot_section_members (bot_id,section_id,position) VALUES (?,'retired-test',0)", (bot['id'],))
        assert run_watch.poll(a) == 0


# --- review fixes (review-1130c, section 4) ---

def _due_file(tmp_path, name='done'):
    path = tmp_path / name
    path.touch()
    return path


def test_slow_regex_is_killed_not_run_in_process(settings, tmp_path, monkeypatch):
    """High: a catastrophic regex runs in a child process with a time limit, then the watch stops."""
    monkeypatch.setattr(run_watch, 'REGEX_SECONDS', 1.0)
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        path = tmp_path / 'log'
        path.write_text('a' * 60 + 'b\n')
        run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(path), pattern='(a+)+$', note='check')
        started = time.monotonic()
        assert run_watch.poll(a) == 1
        assert time.monotonic() - started < 10
        # the >1 s check gives 0.12.63 self-start time to queue the task's own first turn; look at all of them
        assert any('took over 1 s' in job.prompt for job in jobs_of(a.store, task['id']))
        assert not run_watch.listing(a, bot['id'])


def test_regex_reads_only_new_bytes_and_a_bounded_tail(settings, tmp_path, monkeypatch):
    """High: a huge file is not scanned whole each poll; lines are read once, from a stored offset."""
    monkeypatch.setattr(run_watch, 'READ_CAP', 64)
    seen = []
    real = run_watch._regex_matches
    monkeypatch.setattr(run_watch, '_regex_matches', lambda p, data: seen.append(data) or real(p, data))
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        path = tmp_path / 'log'
        path.write_text('FINISHED early\n' + 'x' * 500 + '\nwaiting\n')
        run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(path), pattern='FINISHED', note='check')
        assert run_watch.poll(a) == 0  # the old head is skipped: only the last READ_CAP bytes
        assert len(seen[-1]) <= 64
        assert run_watch.poll(a) == 0 and len(seen) == 1  # nothing new: nothing read
        with path.open('a') as f:
            f.write('FINI')
        assert run_watch.poll(a) == 0 and seen[-1] == b'FINI'
        with path.open('a') as f:
            f.write('SHED\n')
        assert run_watch.poll(a) == 1 and seen[-1] == b'FINISHED\n'  # the partial line is read again, complete


def test_poll_runs_off_the_tick_thread(monkeypatch):
    """High: the scheduler starts poll in its own thread and never a second one at the same time."""
    from botoffice.scheduler import Scheduler
    gate, calls = threading.Event(), []
    monkeypatch.setattr(run_watch, 'poll', lambda assignments: calls.append(1) or gate.wait(5))
    fake = SimpleNamespace(_run_watch_thread=None, assignments=None)
    first = Scheduler._start_run_watch_poll(fake)
    assert first is not None and first is not threading.current_thread()
    assert Scheduler._start_run_watch_poll(fake) is None  # still running: not started twice
    gate.set()
    first.join(5)
    assert calls == [1]


def test_manual_watches_capped_per_bot(settings, tmp_path):
    with client_for(settings) as client:
        bot, _ = make(client)
        a = Assignments(client.app.state.store)
        for n in range(run_watch.MAX_MANUAL):
            run_watch.add(a, bot['id'], path=str(tmp_path / f'f{n}'), note='x')
        with pytest.raises(run_watch.AssignmentError) as err:
            run_watch.add(a, bot['id'], path=str(tmp_path / 'more'), note='x')
        assert err.value.status == 409


def test_task_stop_cancels_watches(settings, tmp_path):
    """High: the owner's Stop on a task cancels its pending watches."""
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(_due_file(tmp_path)), note='check')
        assert client.post(f"/v1/tasks/{task['id']}/stop", headers=H).status_code == 200
        assert not run_watch.listing(a, bot['id'])
        assert run_watch.poll(a) == 0 and not jobs_of(a.store, task['id'])


def test_owner_stopped_task_never_fires(settings, tmp_path):
    """High: a watch added after the owner stopped the task still does not revive it."""
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        client.post(f"/v1/tasks/{task['id']}/start", headers=H)
        client.post(f"/v1/tasks/{task['id']}/stop", headers=H)
        run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(_due_file(tmp_path)), note='check')
        before = len(jobs_of(a.store, task['id']))
        assert run_watch.poll(a) == 0
        assert len(jobs_of(a.store, task['id'])) == before


def test_bot_stop_and_job_cancel_cancel_watches(settings, tmp_path):
    with client_for(settings) as client:
        bot, _ = make(client)
        a = Assignments(client.app.state.store)
        run_watch.add(a, bot['id'], path=str(_due_file(tmp_path)), note='chat watch')
        a.stop_for_bot(bot['id'])
        assert not run_watch.listing(a, bot['id'])


def test_job_cancel_endpoint_cancels_that_turns_watches(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        client.post(f"/v1/tasks/{task['id']}/start", headers=H)
        job_id = str(jobs_of(a.store, task['id'])[0].id)
        run_watch.add(a, bot['id'], job_id, path=str(_due_file(tmp_path)), note='from that turn')
        other = run_watch.add(a, bot['id'], 'another-job', path=str(_due_file(tmp_path, 'b')), note='other turn')
        assert client.post(f"/v1/jobs/{uuid4()}/cancel", headers=H).status_code == 404
        assert len(run_watch.listing(a, bot['id'])) == 2
        assert client.post(f"/v1/jobs/{job_id}/cancel", headers=H).status_code == 200
        assert [w['id'] for w in run_watch.listing(a, bot['id'])] == [other]


def test_auto_continue_off_never_fires(settings, tmp_path):
    from botoffice import continuation
    with client_for(settings) as client:
        bot, _ = make(client)
        a = Assignments(client.app.state.store)
        continuation.update(a.store, {'enabled': False})
        run_watch.add(a, bot['id'], path=str(_due_file(tmp_path)), note='check')
        assert run_watch.poll(a) == 0


def test_auto_watch_one_turn_for_many_processes(settings):
    """Medium: one watch per turn; it fires once, after every process has exited."""
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        job = SimpleNamespace(id='multi-job', bot_id=bot['id'], assignment_id=task['id'])
        env = {**os.environ, 'BOT_OFFICE_JOB_ID': job.id}
        procs_ = [subprocess.Popen(['sleep', '30'], env=env) for _ in range(3)]
        try:
            run_watch.auto_watch(a, job, 'all done')
            run_watch.auto_watch(a, job, 'all done')  # a second scan of the same turn adds nothing
            watches = run_watch.listing(a, bot['id'])
            assert len(watches) == 1 and len(json.loads(watches[0]['pids'])) == 3
            procs_[0].terminate(); procs_[0].wait()
            assert run_watch.poll(a) == 0
            for p in procs_[1:]:
                p.terminate(); p.wait()
            assert run_watch.poll(a) == 1
            assert run_watch.poll(a) == 0
            assert len(jobs_of(a.store, task['id'])) == 1
        finally:
            for p in procs_:
                if p.poll() is None:
                    p.terminate(); p.wait()


def test_auto_watch_expires_without_a_turn(settings):
    """Medium: a daemon still running at the deadline ends with a chat line, not a wake-up."""
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        job = SimpleNamespace(id='daemon-job', bot_id=bot['id'], assignment_id=task['id'])
        proc = subprocess.Popen(['sleep', '30'], env={**os.environ, 'BOT_OFFICE_JOB_ID': job.id})
        try:
            wid = run_watch.auto_watch(a, job, 'dev server')
            with closing(a.store._connect()) as db:
                db.execute('UPDATE run_watches SET deadline=? WHERE id=?', ((now() - timedelta(seconds=1)).isoformat(), wid))
            assert run_watch.poll(a) == 0
            assert not jobs_of(a.store, task['id'])
            with closing(a.store._connect()) as db:
                assert db.execute('SELECT status FROM run_watches WHERE id=?', (wid,)).fetchone()[0] == 'expired'
                assert db.execute("SELECT 1 FROM messages WHERE bot_id=? AND role='system' AND text LIKE 'Stopped watching%'",
                                  (bot['id'],)).fetchone()
        finally:
            proc.terminate(); proc.wait()


def test_watches_firing_together_share_one_turn(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        w1 = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(_due_file(tmp_path, 'a')), note='one')
        w2 = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(_due_file(tmp_path, 'b')), note='two')
        assert run_watch.poll(a) == 1
        jobs = jobs_of(a.store, task['id'])
        assert len(jobs) == 1 and w1 in jobs[0].prompt and w2 in jobs[0].prompt


def test_pid_of_another_user_refused(settings):
    """Low: a manual watch only takes a process the bots run."""
    if os.getuid() == 0:
        pytest.skip('root owns PID 1')
    with client_for(settings) as client:
        bot, _ = make(client)
        a = Assignments(client.app.state.store)
        with pytest.raises(run_watch.AssignmentError) as err:
            run_watch.add(a, bot['id'], pid=1, note='spy')
        assert err.value.status == 403
        with pytest.raises(run_watch.AssignmentError):
            run_watch.add(a, bot['id'], pid=4_000_000, note='no such process')


def test_restart_ends_gone_pid_watches_without_turns(settings):
    """Low: after a restart, watches whose processes are gone end with a chat line, no turn storm."""
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        procs_ = [subprocess.Popen(['sleep', '30']) for _ in range(2)]
        try:
            for p in procs_:
                run_watch.add(a, bot['id'], assignment_id=task['id'], pid=p.pid, note=f'build {p.pid}')
            for p in procs_:
                p.terminate(); p.wait()
            assert run_watch.after_restart(a) == 2
            assert run_watch.poll(a) == 0 and not jobs_of(a.store, task['id'])
            with closing(a.store._connect()) as db:
                lines = db.execute("SELECT text FROM messages WHERE bot_id=? AND text LIKE 'Bot-Office restarted%'",
                                   (bot['id'],)).fetchall()
            assert len(lines) == 1
        finally:
            for p in procs_:
                if p.poll() is None:
                    p.terminate(); p.wait()


def test_old_table_gets_new_columns(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / 'old.db')
    db.execute("CREATE TABLE run_watches (id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, assignment_id TEXT, job_id TEXT, "
               "pid INTEGER, pid_start INTEGER, path TEXT, pattern TEXT, log_path TEXT, note TEXT NOT NULL, "
               "created_at TEXT NOT NULL, deadline TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', "
               "auto INTEGER NOT NULL DEFAULT 0, wakeup_id TEXT)")
    run_watch.init(db)
    run_watch.init(db)
    cols = {r[1] for r in db.execute('PRAGMA table_info(run_watches)')}
    assert {'pids', 'offset'} <= cols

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
        run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(path), note='retry')
        path.touch()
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
        run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(path), note='check')
        path.touch()
        with closing(a.store._connect()) as db:
            db.execute('UPDATE assignments SET status=? WHERE id=?', (status, task['id']))
        assert run_watch.poll(a) == 0
        assert not jobs_of(a.store, task['id'])


def test_paused_bot_never_fires(settings, tmp_path):
    with client_for(settings) as client:
        bot, _ = make(client)
        a = Assignments(client.app.state.store)
        path = tmp_path / 'done'
        run_watch.add(a, bot['id'], path=str(path), note='check')
        path.touch()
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
        run_watch.add(a, bot['id'], path=str(path), note='check')
        path.touch()
        with closing(a.store._connect()) as db:
            db.execute("INSERT INTO bot_sections (id,name,position,created_at) VALUES ('retired-test','Retired',0,?)", (now().isoformat(),))
            db.execute("INSERT OR REPLACE INTO bot_section_members (bot_id,section_id,position) VALUES (?,'retired-test',0)", (bot['id'],))
        assert run_watch.poll(a) == 0


# --- review fixes (review-1130c, section 4) ---

def _add_due(a, *args, path, **kwargs):
    """A plain file watch that is due: registered before its file appears (an existing file is refused)."""
    watch_id = run_watch.add(a, *args, path=str(path), **kwargs)
    path.touch()
    return watch_id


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
        _add_due(a, bot['id'], assignment_id=task['id'], path=tmp_path / 'done', note='check')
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
        _add_due(a, bot['id'], assignment_id=task['id'], path=tmp_path / 'done', note='check')
        before = len(jobs_of(a.store, task['id']))
        assert run_watch.poll(a) == 0
        assert len(jobs_of(a.store, task['id'])) == before


def test_bot_stop_and_job_cancel_cancel_watches(settings, tmp_path):
    with client_for(settings) as client:
        bot, _ = make(client)
        a = Assignments(client.app.state.store)
        _add_due(a, bot['id'], path=tmp_path / 'done', note='chat watch')
        a.stop_for_bot(bot['id'])
        assert not run_watch.listing(a, bot['id'])


def test_job_cancel_endpoint_cancels_that_turns_watches(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        client.post(f"/v1/tasks/{task['id']}/start", headers=H)
        job_id = str(jobs_of(a.store, task['id'])[0].id)
        _add_due(a, bot['id'], job_id, path=tmp_path / 'done', note='from that turn')
        other = _add_due(a, bot['id'], 'another-job', path=tmp_path / 'b', note='other turn')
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
        _add_due(a, bot['id'], path=tmp_path / 'done', note='check')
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
        w1 = _add_due(a, bot['id'], assignment_id=task['id'], path=tmp_path / 'a', note='one')
        w2 = _add_due(a, bot['id'], assignment_id=task['id'], path=tmp_path / 'b', note='two')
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


def test_restart_wakes_each_bot_once_for_its_ended_watches(settings):
    """1.0.12 (was: chat line only): after a restart, watches whose processes are gone end, and their bot gets
    one normal wake-up turn listing them (not one per watch), plus the chat line."""
    with client_for(settings) as client:
        bot, task = make(client)
        other, _ = make(client, name='Bea')
        a = Assignments(client.app.state.store)
        procs_ = [subprocess.Popen(['sleep', '30']) for _ in range(3)]
        try:
            ids = [run_watch.add(a, bot['id'], assignment_id=task['id'], pid=p.pid, note=f'build {p.pid}') for p in procs_[:2]]
            ids.append(run_watch.add(a, other['id'], pid=procs_[2].pid, note='review'))
            for p in procs_:
                p.terminate(); p.wait()
            assert run_watch.after_restart(a) == 3
            jobs = jobs_of(a.store, task['id'])
            assert len(jobs) == 1
            assert all(i[:8] in jobs[0].prompt for i in ids[:2]) and 'Bot-Office restarted' in jobs[0].prompt
            assert len([j for j in a.store.list() if j.bot_id and str(j.bot_id) == other['id']]) == 1  # a chat turn
            assert run_watch.poll(a) == 0 and run_watch.after_restart(a) == 0  # ended: never again
            with closing(a.store._connect()) as db:
                lines = db.execute("SELECT text FROM messages WHERE bot_id=? AND text LIKE 'Bot-Office restarted%'",
                                   (bot['id'],)).fetchall()
                rows = db.execute(f"SELECT status, end_reason, wakeup_id, ended_at FROM run_watches WHERE id IN "
                                  f"({','.join('?' * 3)})", ids).fetchall()
            assert len(lines) == 1
            assert {(r[0], r[1]) for r in rows} == {('cancelled', 'restart')} and all(r[2] and r[3] for r in rows)
            listed = run_watch.admin_listing(a, bot['id'])
            assert {w['how_ended'] for w in listed} == {'cancelled by restart'}
            assert listed[0]['wakeup']['status'] == 'fired' and listed[0]['wakeup']['job_id'] == str(jobs[0].id)
        finally:
            for p in procs_:
                if p.poll() is None:
                    p.terminate(); p.wait()


def test_restart_wake_follows_the_wake_up_rules(settings):
    """The restart wake-up is a normal wake-up: auto-continue off skips it (recorded on the watch)."""
    from botoffice import continuation
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        proc = subprocess.Popen(['sleep', '30'])
        wid = run_watch.add(a, bot['id'], assignment_id=task['id'], pid=proc.pid, note='build')
        proc.terminate(); proc.wait()
        continuation.update(a.store, {'enabled': False})
        assert run_watch.after_restart(a) == 1
        assert not jobs_of(a.store, task['id'])
        item = run_watch.admin_listing(a, bot['id'])[0]
        assert item['id'] == wid and item['how_ended'] == 'cancelled by restart'
        assert item['detail'].startswith('restart wake-up skipped: auto-continue is off')


def _fill_wake_limit(a, bot_id, hours_ago=1):
    from botoffice.assignments import MAX_WAKEUPS_PER_DAY
    stamp = (now() - timedelta(hours=hours_ago)).isoformat()
    with closing(a.store._connect()) as db:
        db.executemany("INSERT INTO wakeups (id,bot_id,note,status,created_at,fired_at) VALUES (?,?,'old','fired',?,?)",
                       [(str(uuid4()), bot_id, stamp, stamp) for _ in range(MAX_WAKEUPS_PER_DAY)])
        db.commit()


def test_watch_at_the_daily_wake_limit_is_deferred_not_dropped(settings, tmp_path):
    """Dec 3 (MS Worker 1, MS Lead): a watch that fired while the bot had 24 wake-ups in 24 hours was cancelled
    and the bot never woke. Now it stays pending with its result, says so once, and fires when there is room."""
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        _fill_wake_limit(a, bot['id'])
        proc = subprocess.Popen(['sleep', '30'])
        wid = run_watch.add(a, bot['id'], assignment_id=task['id'], pid=proc.pid, note='apply the review')
        proc.terminate(); proc.wait()
        assert run_watch.poll(a) == 0 and run_watch.poll(a) == 0
        assert not jobs_of(a.store, task['id'])
        with closing(a.store._connect()) as db:
            row = db.execute('SELECT * FROM run_watches WHERE id=?', (wid,)).fetchone()
            lines = db.execute("SELECT text FROM messages WHERE bot_id=? AND text LIKE 'Background work finished%'",
                               (bot['id'],)).fetchall()
            # past its deadline it still fires with its first result, not "timed out"
            db.execute('UPDATE run_watches SET deadline=? WHERE id=?', ((now() - timedelta(seconds=1)).isoformat(), wid))
            db.commit()
        assert row['status'] == 'pending' and row['deferred_at'] and row['result'].startswith(f'PID {proc.pid} exited')
        assert len(lines) == 1 and 'apply the review' in lines[0][0]  # one chat line, not one per poll
        item = run_watch.admin_listing(a, bot['id'])[0]
        assert item['how_ended'] == 'pending, deferred by the daily wake-up limit'
        assert run_watch.after_restart(a) == 0  # a deferred watch already fired: a restart leaves it alone
        with closing(a.store._connect()) as db:  # the window rolls on
            db.execute("UPDATE wakeups SET fired_at=? WHERE bot_id=? AND note='old'",
                       ((now() - timedelta(hours=25)).isoformat(), bot['id']))
            db.commit()
        assert run_watch.poll(a) == 1
        jobs = jobs_of(a.store, task['id'])
        assert len(jobs) == 1 and f'PID {proc.pid} exited' in jobs[0].prompt and 'timed out' not in jobs[0].prompt
        assert 'waited for the daily wake-up limit' in jobs[0].prompt
        item = run_watch.admin_listing(a, bot['id'])[0]
        assert (item['status'], item['how_ended'], item['wakeup']['job_id']) == ('fired', 'fired', str(jobs[0].id))
        assert run_watch.poll(a) == 0


def _roll_window(a, bot_id):
    with closing(a.store._connect()) as db:
        db.execute("UPDATE wakeups SET fired_at=? WHERE bot_id=? AND note='old'",
                   ((now() - timedelta(hours=25)).isoformat(), bot_id))
        db.commit()


@pytest.mark.parametrize('state', ['waiting_on_user', 'blocked'])
def test_watch_at_the_limit_that_could_never_fire_ends_now(settings, tmp_path, state):
    """Review P3: at the limit, a wake-up _fire would cancel anyway (blocked, waiting on the owner) ends at once
    with its reason, not a "waits until the limit allows one" line."""
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        _fill_wake_limit(a, bot['id'])
        wid = _add_due(a, bot['id'], assignment_id=task['id'], path=tmp_path / 'done', note='check it')
        with closing(a.store._connect()) as db:
            db.execute('UPDATE assignments SET status=? WHERE id=?', (state, task['id']))
            db.commit()
        assert run_watch.poll(a) == 0
        with closing(a.store._connect()) as db:
            waits = db.execute("SELECT 1 FROM messages WHERE bot_id=? AND text LIKE 'Background work finished%'",
                               (bot['id'],)).fetchall()
            skipped = db.execute("SELECT text FROM messages WHERE bot_id=? AND text LIKE 'Wake-up (\"check it\") skipped:%'",
                                 (bot['id'],)).fetchall()
        assert not waits and len(skipped) == 1
        item = run_watch.admin_listing(a, bot['id'])[0]
        assert (item['id'], item['status'], item['how_ended']) == (wid, 'cancelled', 'fired, but the wake-up was skipped')
        assert item['detail'] and not item['deferred_at'] and item['result'] == 'file appeared'
        assert not run_watch.listing(a, bot['id'])


def test_watch_at_the_limit_skip_reason_cut_to_120(settings, tmp_path):
    """Review P3: the skip reason (here naming a long task title) is cut to 120 characters."""
    with client_for(settings) as client:
        bot, task = make(client, title='T' * 200)
        a = Assignments(client.app.state.store)
        _fill_wake_limit(a, bot['id'])
        _add_due(a, bot['id'], assignment_id=task['id'], path=tmp_path / 'done', note='check')
        with closing(a.store._connect()) as db:
            db.execute('UPDATE assignments SET turns_used=budget_turns WHERE id=?', (task['id'],))
            db.commit()
        assert run_watch.poll(a) == 0
        item = run_watch.admin_listing(a, bot['id'])[0]
        assert item['detail'].startswith('the budget of') and len(item['detail']) == run_watch.WHY_CAP == 120
        with closing(a.store._connect()) as db:
            assert len(db.execute('SELECT end_detail FROM run_watches').fetchone()[0]) == 120


def test_restart_auto_watches_get_the_chat_line_only(settings):
    """Review P2: only manual PID watches trigger the restart wake-up; an auto watch ends with the chat line."""
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        job = SimpleNamespace(id='restart-auto-job', bot_id=bot['id'], assignment_id=task['id'])
        proc = subprocess.Popen(['sleep', '30'], env={**os.environ, 'BOT_OFFICE_JOB_ID': job.id})
        wid = run_watch.auto_watch(a, job, 'leftovers')
        proc.terminate(); proc.wait()
        assert wid and run_watch.after_restart(a) == 1
        assert not [j for j in a.store.list() if j.bot_id and str(j.bot_id) == bot['id']]
        with closing(a.store._connect()) as db:
            assert db.execute("SELECT 1 FROM messages WHERE bot_id=? AND text LIKE 'Bot-Office restarted%leftovers%'",
                              (bot['id'],)).fetchone()
            assert not db.execute("SELECT 1 FROM wakeups WHERE bot_id=?", (bot['id'],)).fetchone()
        item = run_watch.admin_listing(a, bot['id'])[0]
        assert (item['how_ended'], item['detail'], item['wakeup']) == ('cancelled by restart', 'auto watch: chat line only', None)


def test_restart_wake_at_the_limit_waits_for_room(settings):
    """Review P2: at the daily limit the restart wake-up is deferred like a watch, not dropped: the manual watches
    stay pending, a second restart adds nothing, and one wake-up (counted as one) fires once there is room."""
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        # a second task of the same bot: the watches span two tasks, still one wake-up
        second = client.post(f"/v1/bots/{bot['id']}/assignments", headers=H,
                             json={"title": "Other", "goal": "g", "done_when": "d"}).json()
        _fill_wake_limit(a, bot['id'])
        procs_ = [subprocess.Popen(['sleep', '30']) for _ in range(2)]
        ids = [run_watch.add(a, bot['id'], assignment_id=t, pid=p.pid, note=f'run {i}')
               for i, (t, p) in enumerate(zip((task['id'], second['id']), procs_))]
        for p in procs_:
            p.terminate(); p.wait()
        assert run_watch.after_restart(a) == 2
        assert run_watch.after_restart(a) == 0  # deferred: a second restart leaves them alone
        assert run_watch.poll(a) == 0  # still at the limit
        assert len(run_watch.listing(a, bot['id'])) == 2  # pending, counted toward MAX_MANUAL
        with closing(a.store._connect()) as db:
            assert not db.execute("SELECT 1 FROM wakeups WHERE bot_id=? AND note!='old'", (bot['id'],)).fetchone()
            waits = db.execute("SELECT text FROM messages WHERE bot_id=? AND text LIKE '%waits until the limit allows one%'",
                               (bot['id'],)).fetchall()
            restarted = db.execute("SELECT 1 FROM messages WHERE bot_id=? AND text LIKE 'Bot-Office restarted%'",
                                   (bot['id'],)).fetchall()
        assert len(waits) == 1 and len(restarted) == 1
        assert {w['how_ended'] for w in run_watch.admin_listing(a, bot['id'])} == {
            'pending, restart wake-up deferred by the daily wake-up limit'}
        _roll_window(a, bot['id'])
        assert run_watch.poll(a) == 1
        mine = [j for j in a.store.list() if j.bot_id and str(j.bot_id) == bot['id']]
        assert len(mine) == 1 and all(i[:8] in mine[0].prompt for i in ids)
        assert 'waited for the daily wake-up limit' in mine[0].prompt
        with closing(a.store._connect()) as db:
            fired = db.execute("SELECT id FROM wakeups WHERE bot_id=? AND note!='old' AND status='fired'",
                               (bot['id'],)).fetchall()
        assert len(fired) == 1  # counts as one wake-up
        listed = run_watch.admin_listing(a, bot['id'])
        assert {(w['status'], w['how_ended'], w['detail']) for w in listed} == {
            ('cancelled', 'cancelled by restart', 'woken once after the restart')}
        assert {w['wakeup']['id'] for w in listed} == {fired[0][0]}
        assert run_watch.poll(a) == 0 and not run_watch.listing(a, bot['id'])


def test_restart_wake_at_the_limit_that_could_never_fire_ends_now(settings):
    """Review P3 for the restart wake-up: auto-continue off at the limit ends the watches at once, not deferred."""
    from botoffice import continuation
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        _fill_wake_limit(a, bot['id'])
        proc = subprocess.Popen(['sleep', '30'])
        run_watch.add(a, bot['id'], assignment_id=task['id'], pid=proc.pid, note='build')
        proc.terminate(); proc.wait()
        continuation.update(a.store, {'enabled': False})
        assert run_watch.after_restart(a) == 1
        item = run_watch.admin_listing(a, bot['id'])[0]
        assert (item['status'], item['how_ended']) == ('cancelled', 'cancelled by restart')
        assert item['detail'].startswith('restart wake-up skipped: auto-continue is off') and not item['deferred_at']
        with closing(a.store._connect()) as db:
            assert not db.execute("SELECT 1 FROM messages WHERE bot_id=? AND text LIKE '%waits until the limit%'",
                                  (bot['id'],)).fetchone()


def test_every_ending_is_recorded(settings, tmp_path):
    """bot-task admin watches can say how each watch ended: the bot, the owner's Stop, a skipped wake-up (and
    why), a chat-only bot, an expired auto watch."""
    from botoffice import continuation
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        by_bot = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(tmp_path / 'x'), note='mine')
        run_watch.remove(a, bot['id'], by_bot[:8])
        continuation.update(a.store, {'enabled': False})
        skipped = _add_due(a, bot['id'], path=tmp_path / 'done', note='n' * 200)
        assert run_watch.poll(a) == 0
        continuation.update(a.store, {'enabled': True})
        stopped = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(tmp_path / 'y'), note='stop me')
        a.stop(task['id'])
        listed = {w['id']: w for w in run_watch.admin_listing(a, bot['id'])}
        assert listed[by_bot]['how_ended'] == 'cancelled by the bot' and listed[by_bot]['ended_at']
        assert listed[skipped]['how_ended'] == 'fired, but the wake-up was skipped'
        assert listed[skipped]['detail'].startswith('auto-continue is off')
        assert listed[skipped]['wakeup']['status'] == 'cancelled' and listed[skipped]['result'] == 'file appeared'
        assert listed[skipped]['note'] == 'n' * 80 and listed[skipped]['kind'] == 'file'
        assert listed[stopped]['how_ended'] == "cancelled by the owner's Stop"
        for item in listed.values():  # never a path or a prompt
            assert str(tmp_path) not in json.dumps(item)
        assert run_watch.admin_listing(a, bot['id'], since=(now() + timedelta(minutes=1)).isoformat()) == []

        other, _ = make(client, name='Chatty')
        chat = _add_due(a, other['id'], path=tmp_path / 'c', pattern=None, note='chat')
        with closing(a.store._connect()) as db:
            db.execute('UPDATE bots SET chat_only=1 WHERE id=?', (other['id'],))
            db.commit()
        assert run_watch.poll(a) == 0
        item = run_watch.admin_listing(a, other['id'])[0]
        assert (item['id'], item['how_ended'], item['detail']) == (chat, 'fired, but no wake-up was made', 'chat-only bot')


def test_listing_infers_endings_recorded_before_1_0_12(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        ids = [run_watch.add(a, bot['id'], path=str(tmp_path / n), note=n) for n in ('a', 'b', 'c')]
        stamp = now().isoformat()
        with closing(a.store._connect()) as db:
            db.execute("INSERT INTO wakeups (id,bot_id,note,status,created_at,fired_at) VALUES ('w1',?,'x','cancelled',?,?)",
                       (bot['id'], stamp, stamp))
            db.execute("UPDATE run_watches SET status='cancelled', wakeup_id='w1' WHERE id=?", (ids[0],))
            db.execute("UPDATE run_watches SET status='cancelled' WHERE id=?", (ids[1],))
            db.execute("UPDATE run_watches SET status='expired' WHERE id=?", (ids[2],))
            db.commit()
        listed = {w['id']: w for w in run_watch.admin_listing(a, bot['id'])}
        assert listed[ids[0]]['how_ended'] == 'fired, but the wake-up was skipped' and listed[ids[0]]['ended_at'] == stamp
        assert listed[ids[1]]['how_ended'] == 'cancelled' and 'not recorded' in listed[ids[1]]['detail']
        assert listed[ids[2]]['how_ended'].startswith('expired')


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
    assert {'pids', 'offset', 'ended_at', 'end_reason', 'end_detail', 'result', 'deferred_at'} <= cols


# --- a plain file watch on a file that already exists (Dec 3: `claude -p ... > review.md` + --file review.md) ---

def test_plain_file_watch_on_existing_file_refused(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        path = tmp_path / 'review.md'
        path.touch()  # what `claude -p ... > review.md &` leaves behind at once
        with pytest.raises(run_watch.AssignmentError) as err:
            run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(path), note='read the review')
        assert err.value.status == 400
        assert 'already exists' in err.value.detail and '--pid PID' in err.value.detail
        assert '--regex PATTERN' in err.value.detail
        assert not run_watch.listing(a, bot['id'])
        # the two alternatives the message names are accepted
        assert run_watch.add(a, bot['id'], path=str(path), pattern='^## Verdict', note='read the review')
        proc = subprocess.Popen(['sleep', '30'])
        try:
            assert run_watch.add(a, bot['id'], pid=proc.pid, note='read the review')
        finally:
            proc.terminate(); proc.wait()


def test_plain_file_watch_refused_through_the_agent_api(settings):
    """Every caller gets the check: `bot-task watch --file review.md` posts a workspace-relative path."""
    from uuid import UUID
    with client_for(settings) as client:
        store = client.app.state.store
        bot = client.post('/v1/bots', headers=H, json={'name': 'Rev'}).json()
        store.create('review it', 'codex', bot_id=UUID(bot['id']), source='chat')
        job = store.claim(['desktop-1'], {'codex'})
        assert job and str(job.bot_id) == bot['id']
        token = {'Authorization': 'Bearer ' + store.issue_agent_token(job)}
        workspace = settings.data_dir / 'workspaces' / str(job.id)
        workspace.mkdir(parents=True, exist_ok=True)
        body = {'path': 'review.md', 'note': 'read it'}
        assert client.post('/v1/agent/watches', headers=token, json=body).status_code == 201  # not there yet
        (workspace / 'out.md').touch()
        response = client.post('/v1/agent/watches', headers=token, json={**body, 'path': 'out.md'})
        assert response.status_code == 400
        detail = response.json()['detail']
        assert 'already exists' in detail and '--pid PID' in detail and '--regex PATTERN' in detail


def test_plain_file_watch_on_missing_file_fires_once_it_appears(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        path = tmp_path / 'review.md'
        wid = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(path), note='read the review')
        assert run_watch.poll(a) == 0
        path.write_text('done\n')
        assert run_watch.poll(a) == 1
        assert run_watch.poll(a) == 0
        jobs = jobs_of(a.store, task['id'])
        assert len(jobs) == 1 and wid in jobs[0].prompt and 'appeared' in jobs[0].prompt

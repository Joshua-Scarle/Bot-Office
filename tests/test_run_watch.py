"""Background work watches survive turns and fire exactly once."""
from contextlib import closing
from datetime import timedelta
import os
import subprocess
from types import SimpleNamespace

import pytest
from botoffice import run_watch
from botoffice.assignments import Assignments, now
from test_assignments import client_for, make, jobs_of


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


def test_timeout_and_waiting(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        wid = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(tmp_path / 'never'), note='retry')
        with closing(a.store._connect()) as db:
            db.execute("UPDATE assignments SET status='waiting_on_user' WHERE id=?", (task['id'],))
            db.execute('UPDATE run_watches SET deadline=? WHERE id=?', ((now() - timedelta(seconds=1)).isoformat(), wid))
        assert run_watch.poll(a) == 1
        assert 'timed out' in jobs_of(a.store, task['id'])[0].prompt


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
            assert any(w['pid'] == proc.pid for w in run_watch.listing(a, bot['id']))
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

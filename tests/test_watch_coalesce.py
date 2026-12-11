"""1.0.20.5 (Dec 5 usage audit): repeated watch fires are coalesced.

`launch.log` regex watches, re-added after every fire, woke a 200k-context bot every 30-60 s. Now a manual file
or regex watch on the same (bot, path, pattern) as one that fired within WATCH_COALESCE_MINUTES is held (its
result kept) until the cooldown ends, and a fire while the bot already has a queued, never-started watch wake-up
on the same task is merged into that turn's prompt. PID watches and other paths or patterns fire at once."""
from contextlib import closing
from datetime import datetime, timedelta
import subprocess

import pytest
from botoffice import run_watch
from botoffice.assignments import Assignments, now

from test_assignments import H, client_for, make, jobs_of


@pytest.fixture(autouse=True)
def _no_auto_start(monkeypatch):
    monkeypatch.setattr(Assignments, 'auto_start', lambda self: None)


def _row(a, watch_id):
    with closing(a.store._connect()) as db:
        return dict(db.execute('SELECT * FROM run_watches WHERE id=?', (watch_id,)).fetchone())


def _age_fire(a, watch_id, minutes):
    """Pretend *watch_id* fired *minutes* ago."""
    with closing(a.store._connect()) as db:
        db.execute('UPDATE run_watches SET ended_at=? WHERE id=?',
                   ((now() - timedelta(minutes=minutes)).isoformat(), watch_id))
        db.commit()


def _start(a, job):
    """The queued turn starts (it can no longer take a merge)."""
    with closing(a.store._connect()) as db:
        db.execute("UPDATE jobs SET status='running', started_at=?, first_started_at=? WHERE id=?",
                   (now().isoformat(), now().isoformat(), str(job.id)))
        db.commit()


def _due_file(a, bot_id, path, **kwargs):
    watch_id = run_watch.add(a, bot_id, path=str(path), **kwargs)
    path.touch()
    return watch_id


# --- a: queued watch wake-up merge ---

def test_a_second_fire_merges_into_the_queued_watch_wake_up(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        first = _due_file(a, bot['id'], tmp_path / 'one', assignment_id=task['id'], note='read one')
        assert run_watch.poll(a) == 1
        second = _due_file(a, bot['id'], tmp_path / 'two', assignment_id=task['id'], note='read two')
        assert run_watch.poll(a) == 0  # merged, no new turn
        [job] = jobs_of(a.store, task['id'])
        assert job.prompt.startswith(run_watch.WATCH_WAKE_PREFIX)
        assert first in job.prompt and second in job.prompt and 'read two' in job.prompt
        assert job.prompt.index(first) < job.prompt.index(second)
        row = _row(a, second)
        assert (row['status'], row['end_reason'], row['end_detail']) == (
            'fired', 'fired', 'merged into the queued watch wake-up')
        with closing(a.store._connect()) as db:
            wake = db.execute('SELECT status, job_id FROM wakeups WHERE id=?', (row['wakeup_id'],)).fetchone()
        assert (wake['status'], wake['job_id']) == ('fired', str(job.id))


def test_no_merge_into_a_started_turn_or_another_task(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        _due_file(a, bot['id'], tmp_path / 'one', assignment_id=task['id'], note='read one')
        assert run_watch.poll(a) == 1
        [job] = jobs_of(a.store, task['id'])
        _start(a, job)
        _due_file(a, bot['id'], tmp_path / 'two', assignment_id=task['id'], note='read two')
        assert run_watch.poll(a) == 1  # the queued one already started: a turn of its own
        assert len(jobs_of(a.store, task['id'])) == 2
        # a chat watch (no task) never merges into a task's queued watch turn
        _due_file(a, bot['id'], tmp_path / 'three', note='read three')
        assert run_watch.poll(a) == 1


def test_merge_is_capped(settings, tmp_path, monkeypatch):
    monkeypatch.setattr(run_watch, 'WATCH_WAKE_MAX_CHARS', 400)
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        _due_file(a, bot['id'], tmp_path / 'one', assignment_id=task['id'], note='read one')
        assert run_watch.poll(a) == 1
        _due_file(a, bot['id'], tmp_path / 'two', assignment_id=task['id'], note='x' * 1500)
        assert run_watch.poll(a) == 0
        [job] = jobs_of(a.store, task['id'])
        assert len(job.prompt) <= 400 and 'x' * 1500 not in job.prompt


def test_a_full_queued_prompt_gets_a_turn_of_its_own(settings, tmp_path, monkeypatch):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        _due_file(a, bot['id'], tmp_path / 'one', assignment_id=task['id'], note='read one')
        assert run_watch.poll(a) == 1
        monkeypatch.setattr(run_watch, 'WATCH_WAKE_MAX_CHARS', 50)  # even a one-line mention no longer fits
        second = _due_file(a, bot['id'], tmp_path / 'two', assignment_id=task['id'], note='read two')
        assert run_watch.poll(a) == 1  # never silently dropped
        assert len(jobs_of(a.store, task['id'])) == 2
        assert _row(a, second)['end_detail'] is None


# --- b: same-watch cooldown ---

def test_same_regex_watch_is_held_until_the_cooldown_ends(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        log = tmp_path / 'launch.log'
        log.write_text('')
        first = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(log), pattern='ERROR', note='check')
        log.write_text('ERROR one\n')
        assert run_watch.poll(a) == 1
        [job] = jobs_of(a.store, task['id'])
        _start(a, job)
        # the bot re-adds the same watch; a new match comes 30 s later
        again = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(log), pattern='ERROR', note='check')
        with open(log, 'a') as handle:
            handle.write('ERROR two\n')
        assert run_watch.poll(a) == 0
        row = _row(a, again)
        assert row['status'] == 'pending' and row['result'] == f'pattern matched in {log}'
        held = datetime.fromisoformat(row['held_until'])
        assert timedelta(minutes=4) < held - now() <= timedelta(minutes=run_watch.WATCH_COALESCE_MINUTES)
        listed = {w['id']: w for w in run_watch.admin_listing(a, bot['id'])}
        assert listed[again]['how_ended'].startswith('pending, held')
        # 1.0.20.6 review: the listing carries held_until and names the time instead of a missing field
        assert listed[again]['held_until'] == held.isoformat()
        assert held.isoformat() in listed[again]['how_ended'] and 'held_until' not in listed[again]['how_ended']
        assert listed[first]['held_until'] is None
        assert run_watch.poll(a) == 0  # still held
        # the cooldown ends: it fires with its kept result, even if the log has moved on
        log.write_text('')
        _age_fire(a, first, run_watch.WATCH_COALESCE_MINUTES + 1)
        with closing(a.store._connect()) as db:
            db.execute('UPDATE run_watches SET held_until=? WHERE id=?',
                       ((now() - timedelta(seconds=1)).isoformat(), again))
            db.commit()
        assert run_watch.poll(a) == 1
        [newest] = [j for j in jobs_of(a.store, task['id']) if again in j.prompt]
        assert first not in newest.prompt and 'pattern matched' in newest.prompt and 'Held until' in newest.prompt
        assert _row(a, again)['status'] == 'fired'


def test_after_the_cooldown_the_same_watch_fires_at_once(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        log = tmp_path / 'launch.log'
        log.write_text('')
        first = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(log), pattern='DONE', note='check')
        log.write_text('DONE\n')
        assert run_watch.poll(a) == 1
        _start(a, jobs_of(a.store, task['id'])[0])
        _age_fire(a, first, run_watch.WATCH_COALESCE_MINUTES + 1)
        again = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(log), pattern='DONE', note='check')
        assert run_watch.poll(a) == 1
        assert _row(a, again)['held_until'] is None


def test_pid_watches_and_other_paths_or_patterns_fire_promptly(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        a = Assignments(client.app.state.store)
        log = tmp_path / 'launch.log'
        log.write_text('')
        run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(log), pattern='ERROR', note='check')
        log.write_text('ERROR\nDONE\n')
        assert run_watch.poll(a) == 1
        other_pattern = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(log), pattern='DONE', note='p')
        other_path = _due_file(a, bot['id'], tmp_path / 'other.log', assignment_id=task['id'], note='q')
        proc = subprocess.Popen(['sleep', '30'])
        try:
            pid_watch = run_watch.add(a, bot['id'], assignment_id=task['id'], pid=proc.pid, note='r')
            proc.terminate(); proc.wait()
            run_watch.poll(a)
        finally:
            if proc.poll() is None:
                proc.terminate(); proc.wait()
        for watch_id in (other_pattern, other_path, pid_watch):
            row = _row(a, watch_id)
            assert row['status'] == 'fired' and row['held_until'] is None


def test_another_bots_same_watch_is_not_held(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        other, other_task = make(client, name='Bea')
        a = Assignments(client.app.state.store)
        log = tmp_path / 'launch.log'
        log.write_text('')
        run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(log), pattern='ERROR', note='check')
        log.write_text('ERROR\n')
        assert run_watch.poll(a) == 1
        theirs = run_watch.add(a, other['id'], assignment_id=other_task['id'], path=str(log), pattern='ERROR', note='c')
        assert run_watch.poll(a) == 1
        assert _row(a, theirs)['status'] == 'fired'


def test_same_watch_on_two_tasks_in_one_poll_fires_once(settings, tmp_path):
    with client_for(settings) as client:
        bot, task = make(client)
        second = client.post(f"/v1/bots/{bot['id']}/assignments", headers=H,
                             json={'title': 'Other', 'goal': 'g', 'done_when': 'd'})
        assert second.status_code == 201, second.text
        a = Assignments(client.app.state.store)
        log = tmp_path / 'launch.log'
        log.write_text('')
        w1 = run_watch.add(a, bot['id'], assignment_id=task['id'], path=str(log), pattern='ERROR', note='one')
        w2 = run_watch.add(a, bot['id'], assignment_id=second.json()['id'], path=str(log), pattern='ERROR', note='two')
        log.write_text('ERROR\n')
        assert run_watch.poll(a) == 1
        rows = [_row(a, w1), _row(a, w2)]
        assert sorted(r['status'] for r in rows) == ['fired', 'pending']
        assert [r for r in rows if r['status'] == 'pending'][0]['held_until']


def test_old_table_gets_held_until(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / 'old.db')
    db.execute("CREATE TABLE run_watches (id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, assignment_id TEXT, job_id TEXT, "
               "pid INTEGER, pid_start INTEGER, path TEXT, pattern TEXT, log_path TEXT, note TEXT NOT NULL, "
               "created_at TEXT NOT NULL, deadline TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', "
               "auto INTEGER NOT NULL DEFAULT 0, wakeup_id TEXT)")
    run_watch.init(db)
    assert 'held_until' in {r[1] for r in db.execute('PRAGMA table_info(run_watches)')}

from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from botoffice.api import create_app
from botoffice.assignments import AssignmentError, Assignments
from botoffice.providers.fake import FakeAdapter
from botoffice.store import JobStore


def test_auto_start_priority_idle_and_owner_setting(tmp_path):
    store = JobStore(tmp_path / 'db.sqlite')
    bot = store.create_bot('Ada', '', 'codex', None)
    tasks = Assignments(store)
    low = tasks.create(bot.id, {'title': 'low', 'priority': 'low'})
    high = tasks.create(bot.id, {'title': 'high', 'priority': 'high'})
    store.update_bot(bot.id, auto_start_tasks=0)
    tasks.auto_start()
    assert tasks.get(high.id).status == 'open'
    store.update_bot(bot.id, auto_start_tasks=1)
    tasks.auto_start()
    tasks.auto_start()
    assert tasks.get(high.id).status == 'active'
    assert tasks.get(low.id).status == 'open'
    assert any('auto-started' in event['note'] for event in tasks.events(high.id))
    with closing(store._connect()) as db:
        assert db.execute("SELECT count(*) FROM jobs WHERE status='queued'").fetchone()[0] == 1
        db.execute("UPDATE jobs SET status='done', assignment_settled=1 WHERE assignment_id=?", (str(high.id),))
        db.execute("UPDATE assignments SET status='waiting_on_user' WHERE id=?", (str(high.id),))
    tasks.auto_start()
    assert tasks.get(low.id).status == 'active'


def test_agent_start_own_only_and_closed_or_stopped(tmp_path):
    store = JobStore(tmp_path / 'db.sqlite')
    ada = store.create_bot('Ada', '', 'codex', None)
    bea = store.create_bot('Bea', '', 'codex', None)
    tasks = Assignments(store)
    own = tasks.create(ada.id, {'title': 'owner task'})
    other = tasks.create(bea.id, {'title': 'other'})
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(other.id, ada.id, 'job')
    assert error.value.status == 403
    assert tasks.agent_start(own.id, ada.id, 'job').status == 'active'
    tasks.stop(own.id)
    tasks.auto_start()
    assert tasks.get(own.id).status == 'open'
    # review 1130c #2: the owner's stop is not undone by the bot
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(own.id, ada.id, 'job')
    assert error.value.status == 409 and 'owner stopped' in str(error.value)
    assert tasks.start(own.id).status == 'active'
    tasks.update(other.id, {'status': 'done'})
    with pytest.raises(AssignmentError):
        tasks.agent_start(other.id, bea.id, 'job')


def test_owner_setting_api(settings):
    with TestClient(create_app(settings, {'codex': FakeAdapter(enabled=False)})) as client:
        headers = {'Authorization': 'Bearer test-token'}
        bot = client.post('/v1/bots', headers=headers, json={'name': 'Ada'}).json()
        assert bot['auto_start_tasks'] is True
        result = client.patch('/v1/bots/' + bot['id'], headers=headers, json={'auto_start_tasks': False})
        assert result.status_code == 200 and result.json()['auto_start_tasks'] is False


def test_agent_route_start_and_create_defaults(settings):
    with TestClient(create_app(settings, {'codex': FakeAdapter(enabled=False)})) as client:
        store = client.app.state.store
        ada = store.create_bot('Ada', '', 'codex', None)
        bea = store.create_bot('Bea', '', 'codex', None)
        store.create('work', 'codex', bot_id=ada.id, source='chat')
        job = store.claim(['desktop-1'], {'codex'})
        headers = {'Authorization': 'Bearer ' + store.issue_agent_token(job)}
        tasks = Assignments(store)
        own = tasks.create(ada.id, {'title': 'owner task'})
        other = tasks.create(bea.id, {'title': 'other'})
        assert client.post(f'/v1/agent/tasks/{other.id}/start', headers=headers).status_code == 403
        response = client.post(f'/v1/agent/tasks/{own.id}/start', headers=headers)
        assert response.status_code == 200 and response.json()['stage'] == 'in_progress'
        assert client.post(f'/v1/agent/tasks/{own.id}/start', headers=headers).status_code == 409
        response = client.post('/v1/agent/tasks', headers=headers, json={'title': 'new', 'start': True})
        assert response.status_code == 201 and response.json()['stage'] == 'in_progress'
        response = client.post('/v1/agent/tasks', headers=headers, json={'title': 'later', 'start': False})
        assert response.status_code == 201 and response.json()['stage'] == 'not_started'


def test_auto_start_retired_and_chat_only(tmp_path, monkeypatch):
    store = JobStore(tmp_path / 'db.sqlite')
    bot = store.create_bot('Ada', '', 'codex', None)
    tasks = Assignments(store)
    item = tasks.create(bot.id, {'title': 'work'})
    store.update_bot(bot.id, chat_only=1)
    tasks.auto_start()
    assert tasks.get(item.id).status == 'open'
    store.update_bot(bot.id, chat_only=0)
    from botoffice.grouping import retire_bot
    retire_bot(store, bot.id)
    tasks.auto_start()
    assert tasks.get(item.id).status == 'open'
    with closing(store._connect()) as db:
        db.execute('DELETE FROM bot_section_members WHERE bot_id=?', (str(bot.id),))
    monkeypatch.setenv('BOT_OFFICE_BOT_TURNS_PER_DAY', '20')
    tasks.agent_create(bot.id, {'title': 'budget', 'start': False})
    tasks.auto_start()
    assert tasks.get(item.id).status == 'active'
    tasks.agent_create(bot.id, {'title': 'over', 'start': False})


def test_bot_task_cli_start_and_add(monkeypatch, capsys):
    import runpy
    import sys
    from pathlib import Path
    from unittest.mock import patch

    helper = Path(__file__).resolve().parents[1] / 'bin' / 'bot-task'
    calls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return b'{"id":"12345678", "title":"T", "stage":"not_started", "status":"open", "turns_used":0, "budget_turns":20, "minutes_used":0, "budget_minutes":120}'

    def urlopen(request, timeout):
        import json
        calls.append((request.full_url, json.loads(request.data)))
        return Response()

    monkeypatch.setenv('BOT_OFFICE_API_URL', 'http://localhost')
    monkeypatch.setenv('BOT_OFFICE_AGENT_TOKEN', 'token')
    with patch('urllib.request.urlopen', urlopen):
        for args in (['start', 'abc'], ['add', 'T'], ['add', 'later', '--no-start'], ['add', 'delegated', '--for', 'Bea']):
            monkeypatch.setattr(sys, 'argv', [str(helper), *args])
            with pytest.raises(SystemExit) as result:
                runpy.run_path(str(helper), run_name='__main__')
            assert result.value.code == 0
    assert calls[0] == ('http://localhost/v1/agent/tasks/abc/start', {})
    assert calls[1][1]['start'] is True
    assert calls[2][1]['start'] is False
    assert calls[3][1]['start'] is False


def _settle(store, assignment_id):
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='done', assignment_settled=1 WHERE assignment_id=?", (str(assignment_id),))


def test_bot_stop_holds_existing_open_tasks(tmp_path):
    """review 1130c #1: Bot Stop is not overridden by auto-start a tick later."""
    store = JobStore(tmp_path / 'db.sqlite')
    bot = store.create_bot('Ada', '', 'codex', None)
    tasks = Assignments(store)
    first = tasks.create(bot.id, {'title': 'first', 'priority': 'high'})
    parked = tasks.create(bot.id, {'title': 'parked'})
    tasks.auto_start()
    assert tasks.get(first.id).status == 'active'
    tasks.stop_for_bot(bot.id)
    _settle(store, first.id)
    for _ in range(3):
        tasks.auto_start()
    assert tasks.get(first.id).status == 'open' and tasks.get(parked.id).status == 'open'
    # a task added after the stop may start; the owner's own Start still works for the held ones
    later = tasks.create(bot.id, {'title': 'later'})
    tasks.auto_start()
    assert tasks.get(later.id).status == 'active' and tasks.get(parked.id).status == 'open'
    assert tasks.start(parked.id).status == 'active'


def test_owner_cancel_holds_auto_start(settings):
    """review 1130c #1: the chat Stop (cancel the bot's job) holds its list the same way."""
    with TestClient(create_app(settings, {'codex': FakeAdapter(enabled=False)})) as client:
        store = client.app.state.store
        tasks = client.app.state.scheduler.assignments
        bot = store.create_bot('Ada', '', 'codex', None)
        item = tasks.create(bot.id, {'title': 'parked'})
        job = store.create('work', 'codex', bot_id=bot.id, source='chat')
        headers = {'Authorization': 'Bearer test-token'}
        assert client.post(f'/v1/jobs/{job.id}/cancel', headers=headers).status_code == 200
        tasks.auto_start()
        assert tasks.get(item.id).status == 'open'


def test_agent_start_refuses_started_chat_only_and_retired(tmp_path):
    """review 1130c #2 and #4: only never-started tasks, and never for chat-only or retired bots."""
    store = JobStore(tmp_path / 'db.sqlite')
    bot = store.create_bot('Ada', '', 'codex', None)
    store.update_bot(bot.id, auto_start_tasks=0)
    tasks = Assignments(store)
    ran = tasks.create(bot.id, {'title': 'ran before'})
    with closing(store._connect()) as db:
        db.execute("UPDATE assignments SET next_turn=2 WHERE id=?", (str(ran.id),))
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(ran.id, bot.id, 'job')
    assert error.value.status == 409
    item = tasks.create(bot.id, {'title': 'new'})
    store.update_bot(bot.id, chat_only=1)
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(item.id, bot.id, 'job')
    assert error.value.status == 409 and 'chat-only' in str(error.value)
    store.update_bot(bot.id, chat_only=0)
    from botoffice.grouping import retire_bot
    retire_bot(store, bot.id)
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(item.id, bot.id, 'job')
    assert error.value.status == 409 and 'retired' in str(error.value)
    assert tasks.get(item.id).status == 'open'


def test_auto_start_waits_while_a_task_is_in_progress(tmp_path):
    """review 1130c #4: between turns the bot is not idle. (Waiting on another bot kept it busy too until
    0.12.74; now the next task starts beside it: tests/test_stall_fixes.py.)"""
    store = JobStore(tmp_path / 'db.sqlite')
    bot = store.create_bot('Ada', '', 'codex', None)
    tasks = Assignments(store)
    first = tasks.create(bot.id, {'title': 'first', 'priority': 'high'})
    second = tasks.create(bot.id, {'title': 'second'})
    tasks.auto_start()
    _settle(store, first.id)  # active, no job: between turns
    tasks.auto_start()
    assert tasks.get(second.id).status == 'open'
    with closing(store._connect()) as db:
        db.execute("UPDATE assignments SET status='blocked' WHERE id=?", (str(first.id),))
    tasks.auto_start()
    assert tasks.get(second.id).status == 'active'


def test_migration_leaves_existing_bots_off(tmp_path):
    """review 1130c #3: deploying 0.12.63 does not opt existing bots in; new bots are on."""
    path = tmp_path / 'db.sqlite'
    store = JobStore(path)
    old = store.create_bot('Old', '', 'codex', None)
    with closing(store._connect()) as db:
        db.execute('ALTER TABLE bots DROP COLUMN auto_start_after')
        db.execute('ALTER TABLE bots DROP COLUMN auto_start_tasks')
    store = JobStore(path)
    tasks = Assignments(store)
    parked = tasks.create(old.id, {'title': 'parked'})
    assert store.get_bot(old.id).auto_start_tasks is False
    tasks.auto_start()
    assert tasks.get(parked.id).status == 'open'
    assert store.create_bot('New', '', 'codex', None).auto_start_tasks is True
    assert store.get_bot(store.find_bot('New').id).auto_start_tasks is True


# --- 1.0.13: a bot resumes its own blocked or waiting_on_bot task ---

def _paused(store, tasks, bot, status, note):
    """A task of *bot* that ran one turn and is now *status* (its turn settled, nothing queued)."""
    item = tasks.create(bot.id, {'title': f'was {status}', 'start': False})
    tasks.start(item.id)
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='done', started_at=created_at, finished_at=created_at, "
                   "assignment_settled=1 WHERE assignment_id=?", (str(item.id),))
        db.execute("UPDATE assignments SET status=?, status_note=?, turns_used=1 WHERE id=?",
                   (status, note, str(item.id)))
    return item


def _queued(store, item):
    with closing(store._connect()) as db:
        return db.execute("SELECT id, auto_kind, priority FROM jobs WHERE assignment_id=? AND status='queued'",
                          (str(item.id),)).fetchall()


@pytest.mark.parametrize('status, was', [('blocked', 'blocked'), ('waiting_on_bot', 'waiting on bot')])
def test_bot_resumes_its_own_paused_task(tmp_path, status, was):
    store = JobStore(tmp_path / 'db.sqlite')
    bot = store.create_bot('Ada', '', 'codex', None)
    store.update_bot(bot.id, auto_start_tasks=0)
    tasks = Assignments(store)
    item = _paused(store, tasks, bot, status, 'controller down')
    assert tasks.agent_start(item.id, bot.id, 'job').status == 'active'
    queued = _queued(store, item)
    # one automatic loop turn: pacing and the office ceiling apply at claim
    assert len(queued) == 1 and queued[0]['auto_kind'] == 'loop'
    note = f'resumed by the bot (was {was}: controller down)'
    assert any(e['kind'] == 'status' and e['note'] == f'active: {note}' and e['actor'] == f'bot:{bot.id}'
               for e in tasks.events(item.id))
    # a second start on the now-active task is refused and queues nothing more
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(item.id, bot.id, 'job')
    assert error.value.status == 409 and 'already active' in str(error.value)
    assert len(_queued(store, item)) == 1


def test_resumed_turn_is_held_by_the_office_ceiling_and_paced(tmp_path):
    """1.0.14 smart limits: the per-bot daily cap is gone; the resumed turn is an automatic turn, so the
    office ceiling (pacing only, never dropped) and no-progress pacing apply to it at claim."""
    import json
    from datetime import datetime, timezone
    from botoffice import continuation, pacing
    store = JobStore(tmp_path / 'db.sqlite')
    bot = store.create_bot('Ada', '', 'codex', None)
    store.update_bot(bot.id, auto_start_tasks=0)
    tasks = Assignments(store)
    item = _paused(store, tasks, bot, 'blocked', 'outage')
    with closing(store._connect()) as db:
        db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                   (continuation.KEY, json.dumps({'per_hour': 1})))
        db.execute("UPDATE jobs SET auto_kind='loop', started_at=? WHERE assignment_id=?",
                   (datetime.now(timezone.utc).isoformat(), str(item.id)))
        db.commit()
    tasks.agent_start(item.id, bot.id, 'job')
    job_id = _queued(store, item)[0]['id']
    with closing(store._connect()) as db:
        held = continuation.cap_gate(db, job_id, datetime.now(timezone.utc))
        assert held is not None and held[0].startswith('office pacing')
        assert pacing.gate(db, job_id, datetime.now(timezone.utc)) is None  # no turns without progress yet
    assert store.claim(['desktop-1'], {'codex'}) is None
    with closing(store._connect()) as db:
        row = db.execute("SELECT status, failure_kind FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert (row['status'], row['failure_kind']) == ('queued', continuation.HELD)  # waits, not dropped


def test_bot_resume_still_refused(tmp_path):
    """waiting on the owner, stopped by the owner, budget used up, another bot's task: all refused."""
    store = JobStore(tmp_path / 'db.sqlite')
    ada = store.create_bot('Ada', '', 'codex', None)
    bea = store.create_bot('Bea', '', 'codex', None)
    for bot in (ada, bea):
        store.update_bot(bot.id, auto_start_tasks=0)
    tasks = Assignments(store)

    asking = _paused(store, tasks, ada, 'waiting_on_user', 'which file?')
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(asking.id, ada.id, 'job')
    assert error.value.status == 409 and "owner's answer" in str(error.value)
    assert tasks.get(asking.id).status == 'waiting_on_user' and not _queued(store, asking)

    stopped = _paused(store, tasks, ada, 'blocked', 'outage')
    tasks.stop(stopped.id)
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(stopped.id, ada.id, 'job')
    assert error.value.status == 409 and 'owner stopped' in str(error.value)
    assert tasks.get(stopped.id).status == 'open' and not _queued(store, stopped)

    spent = _paused(store, tasks, ada, 'blocked', 'outage')
    with closing(store._connect()) as db:
        db.execute("UPDATE assignments SET turns_used=budget_turns WHERE id=?", (str(spent.id),))
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(spent.id, ada.id, 'job')
    assert error.value.status == 409 and 'budget' in str(error.value)
    assert tasks.get(spent.id).status == 'blocked' and not _queued(store, spent)

    theirs = _paused(store, tasks, bea, 'waiting_on_bot', 'asked Ada')
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(theirs.id, ada.id, 'job')
    assert error.value.status == 403
    assert tasks.get(theirs.id).status == 'waiting_on_bot' and not _queued(store, theirs)


def test_bot_resume_refused_for_chat_only_and_retired(tmp_path):
    store = JobStore(tmp_path / 'db.sqlite')
    bot = store.create_bot('Ada', '', 'codex', None)
    store.update_bot(bot.id, auto_start_tasks=0)
    tasks = Assignments(store)
    item = _paused(store, tasks, bot, 'blocked', 'outage')
    store.update_bot(bot.id, chat_only=1)
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(item.id, bot.id, 'job')
    assert error.value.status == 409 and 'chat-only' in str(error.value)
    store.update_bot(bot.id, chat_only=0)
    from botoffice.grouping import retire_bot
    retire_bot(store, bot.id)
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(item.id, bot.id, 'job')
    assert error.value.status == 409 and 'retired' in str(error.value)
    assert tasks.get(item.id).status == 'blocked' and not _queued(store, item)


# --- 1.0.13 review fixes ---

@pytest.mark.parametrize('card', ['approval', 'question'])
def test_bot_resume_refused_while_the_owner_has_a_card_open(tmp_path, card):
    """review P2: a block the bot reported for the owner's help stays the owner's while the card is open."""
    store = JobStore(tmp_path / 'db.sqlite')
    bot = store.create_bot('Ada', '', 'codex', None)
    store.update_bot(bot.id, auto_start_tasks=0)
    tasks = Assignments(store)
    item = _paused(store, tasks, bot, 'blocked', 'need the credentials')
    with closing(store._connect()) as db:
        job_id = db.execute("SELECT id FROM jobs WHERE assignment_id=?", (str(item.id),)).fetchone()[0]
        if card == 'approval':
            db.execute("INSERT INTO approvals (bot_id, job_id, assignment_id, tool, summary, input_hash, scope, "
                       "source, status, created_at) VALUES (?,?,?,'Bash','sudo x','h','once','assignment',"
                       "'pending',datetime('now'))", (str(bot.id), job_id, str(item.id)))
        else:
            db.execute("INSERT INTO questions (id, bot_id, job_id, assignment_id, message_id, payload, status, "
                       "blocking, created_at) VALUES ('q1',?,?,?,1,'{}','open',1,datetime('now'))",
                       (str(bot.id), job_id, str(item.id)))
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(item.id, bot.id, 'job')
    assert error.value.status == 409 and f'{card} card' in str(error.value)
    assert tasks.get(item.id).status == 'blocked' and not _queued(store, item)
    # once the owner settles the card, the bot may resume it (an outage-style block)
    with closing(store._connect()) as db:
        db.execute("UPDATE approvals SET status='denied'")
        db.execute("UPDATE questions SET status='answered'")
    assert tasks.agent_start(item.id, bot.id, 'job').status == 'active'
    assert len(_queued(store, item)) == 1
    with closing(store._connect()) as db:
        lines = [r[0] for r in db.execute("SELECT text FROM messages WHERE bot_id=? AND role='system'",
                                          (str(bot.id),))]
    assert 'Ada resumed its blocked task "was blocked"' in lines


def test_bot_resume_from_inside_the_tasks_own_running_turn(tmp_path):
    """review P3: start inside the task's own running turn sets it active, queues nothing more and says it
    continues after this turn; that turn's status line then decides the next step."""
    from botoffice.domain import JobStatus
    store = JobStore(tmp_path / 'db.sqlite')
    bot = store.create_bot('Ada', '', 'codex', None)
    store.update_bot(bot.id, auto_start_tasks=0)
    tasks = Assignments(store)
    item = tasks.create(bot.id, {'title': 'in turn', 'start': True})
    running = store.claim(['desktop-1'], {'codex'})
    assert running.assignment_id == item.id
    with closing(store._connect()) as db:
        db.execute("UPDATE assignments SET status='blocked', status_note='outage' WHERE id=?", (str(item.id),))
    assert tasks.agent_start(item.id, bot.id, running.id).status == 'active'
    assert not _queued(store, item)
    assert any(e['note'] == 'active: resumed by the bot (was blocked: outage); it continues after the current turn'
               for e in tasks.events(item.id))
    store.finish(running.id, JobStatus.INCOMPLETE, outcome='continue')
    tasks.settle(running.id)
    assert tasks.get(item.id).status == 'active' and len(_queued(store, item)) == 1


def test_bot_resumes_a_task_its_guard_paused(tmp_path):
    """1.1.9: a waiting_on_user set by Bot-Office's own guard (nobody asked the owner) is the bot's to resume;
    an open owner card still keeps it with the owner, and a real ask stays refused."""
    store = JobStore(tmp_path / 'db.sqlite')
    ada = store.create_bot('Ada', '', 'codex', None)
    store.update_bot(ada.id, auto_start_tasks=0)
    tasks = Assignments(store)
    note = ("paused, not blocked: it says it waits on an external job or another bot but set no watch, "
            "wake-up or bot message that would resume it. Reply to resume.")
    guarded = _paused(store, tasks, ada, 'waiting_on_user', note)
    assert tasks.agent_start(guarded.id, ada.id, 'job').status == 'active'
    assert len(_queued(store, guarded)) == 1
    assert any('resumed by the bot (was waiting on user' in event['note'] for event in tasks.events(guarded.id))

    carded = _paused(store, tasks, ada, 'waiting_on_user', note)
    with closing(store._connect()) as db:
        db.execute("INSERT INTO questions (id, bot_id, assignment_id, message_id, payload, status, blocking, "
                   "created_at) VALUES ('q1', ?, ?, 0, '{}', 'open', 1, '2026-12-09T00:00:00+00:00')",
                   (str(ada.id), str(carded.id)))
    with pytest.raises(AssignmentError) as error:
        tasks.agent_start(carded.id, ada.id, 'job')
    assert error.value.status == 409 and 'question card' in str(error.value)

    asking = _paused(store, tasks, ada, 'waiting_on_user', 'which file?')
    with pytest.raises(AssignmentError):
        tasks.agent_start(asking.id, ada.id, 'job')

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
    """review 1130c #4: between turns or waiting on another bot, the bot is not idle."""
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
        db.execute("UPDATE assignments SET status='waiting_on_bot' WHERE id=?", (str(first.id),))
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

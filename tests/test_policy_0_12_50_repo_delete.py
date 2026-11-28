"""Repository destruction is a never decision, with no approval reservation."""
from contextlib import closing

import pytest

from botoffice import policy
from test_policy_0_12_49_deploy_allow import github, home, office, run  # shared gate fixtures


COMMANDS = [
    'gh repo delete o/r --yes',
    'gh -R o/r repo delete --yes',
    'gh --repo=o/r repo archive o/r',
    '~/.local/bin/gh repo archive o/r',
    '~/.local/lib/gh-real/gh repo delete o/r',
    'bin/gh repo delete o/r',
    'env A=1 sudo command exec gh repo delete o/r',
    'bash -c "gh repo delete o/r"',
    "sh -c 'gh repo archive o/r'",
    'echo ok | gh repo delete o/r',
    'true && gh repo delete o/r; echo done',
    'gh api -X DELETE repos/o/r',
    'gh api --method delete /repos/o/r/',
    'gh api -XDELETE https://api.github.com/repos/o/r?foo=1',
    'gh api --method=DELETE repositories/123',
    'gh api -X POST repos/o/r/transfer -f new_owner=x',
    'gh api -X PATCH repos/o/r -f archived=true',
    'gh api -X PATCH repos/o/r -F archived=true',
    "gh api -X PATCH repos/o/r --input /tmp/none -f 'archived=true'",
    "gh api graphql -f query='mutation { deleteRepository(input: {}) { clientMutationId } }'",
    "gh api graphql -f query='mutation { archiveRepository(input: {}) { clientMutationId } }'",
    "gh api graphql -f query='mutation { transferRepository(input: {}) { clientMutationId } }'",
    'curl -X DELETE https://api.github.com/repos/o/r',
    'curl --request DELETE https://api.github.com/repositories/42/',
    'wget --method=DELETE https://api.github.com/repos/o/r?x=1',
    'http DELETE https://api.github.com/repos/o/r',
    'https DELETE api.github.com/repositories/42',
    'xh --method=DELETE https://api.github.com/repos/o/r',
    'curl -X POST https://api.github.com/repos/o/r/transfer',
    'curl -X PATCH https://api.github.com/repos/o/r -d "{\\"archived\\":true}"',
    "curl -X POST https://api.github.com/graphql -d 'mutation { deleteRepository(input:{}) { clientMutationId } }'",
]


def count(office):
    with closing(office['gate'].store._connect()) as db:
        return db.execute('SELECT count(*) FROM approvals').fetchone()[0]


def assert_denied(office, tool, data):
    job, workspace = office['jobs']['other']
    before = count(office)
    result = office['gate'].decide(job, {'tool_name': tool, 'tool_input': data, 'cwd': workspace})
    assert (result.decision, result.effect, result.preset, result.approval_id) == ('deny', 'never', 'repo-delete', None)
    assert 'repository deletion is never allowed; stop and report to your lead' in result.reason
    assert count(office) == before


@pytest.mark.parametrize('command', COMMANDS)
def test_shell_routes_have_no_card(office, command):
    assert_denied(office, 'Bash', {'command': command})


@pytest.mark.parametrize('tool,data', [
    ('mcp__github__delete_repository', {'owner': 'o', 'repo': 'r'}),
    ('mcp__github__archiveRepository', {'owner': 'o', 'repo': 'r'}),
    ('mcp__github__transfer_repository', {'owner': 'o', 'repo': 'r'}),
    ('mcp__connector__call', {'operation': 'delete_repository', 'owner': 'o', 'repo': 'r'}),
    ('mcp__github__repository', {'action': 'archive', 'repository': 'o/r'}),
])
def test_connector_routes_have_no_card(office, tool, data):
    assert_denied(office, tool, data)


@pytest.mark.parametrize('command,effect', [
    ('gh repo view o/r', 'allow'),
    ('gh repo list o', 'allow'),
    ('gh api repos/o/r', 'allow'),
    ('gh api -X DELETE repos/o/r/git/refs/heads/x', 'ask'),
    ('gh api -X DELETE repos/o/r/issues/comments/1', 'ask'),
    ('gh issue comment 5 -R acme/office --body ok', 'ask'),
    ('echo "gh repo delete"', 'allow'),
    ('grep -n deleteRepository file', 'allow'),
])
def test_other_actions_keep_verdict(office, command, effect):
    assert run(office, 'other', command)[0] == effect


def test_version():
    assert policy.VERSION == policy.describe()['version'] == '0.12.67'


def test_never_precedes_saved_allow_for_all_sources(office):
    from botoffice.rules import Action

    gate = office['gate']
    job, workspace = office['jobs']['other']
    gate.add_rule(bot_id=None, effect='allow', kind='shell', pattern='.*', scope='all')
    command = 'gh repo delete o/r --yes'
    action = Action(tool='Bash', command=command, cwd=workspace, data={'command': command})
    before = count(office)
    for source in ('chat', 'api', 'trigger', 'routine', 'assignment', 'inbox', 'wakeup'):
        effect, preset, _ = gate.evaluate(job.model_copy(update={'source': source}), action)
        assert (effect, preset) == ('never', 'repo-delete')
        result = gate.decide(job.model_copy(update={'source': source}), {'tool_name': 'Bash', 'tool_input': {'command': command}})
        assert (result.decision, result.effect, result.approval_id) == ('deny', 'never', None)
    assert count(office) == before


def test_inline_body_file(office, tmp_path):
    payload = tmp_path / 'body.json'
    payload.write_text('{"archived": true}')
    assert_denied(office, 'Bash', {'command': f'gh api --method PATCH repos/o/r --input {payload}'})


def test_piped_inline_json(office):
    command = "echo '{\"archived\":true}' | gh api -X PATCH repos/o/r --input -"
    assert_denied(office, 'Bash', {'command': command})


@pytest.mark.parametrize('command', [
    'http PATCH https://api.github.com/repos/o/r archived:=true',
    '''gh api -X PATCH repos/o/r --input - <<'EOF'
{"archived":true}
EOF''',
    '''curl -X PATCH https://api.github.com/repos/o/r -d @- <<'EOF'
{"archived":true}
EOF''',
    '''python3 -c "import os; os.system('gh repo delete o/r --yes')"''',
    '''node -e "require('child_process').execSync('gh repo archive o/r')"''',
    '''perl -e "system('gh repo transfer o/r')"''',
    '''ruby -e "system('curl -X DELETE https://api.github.com/repos/o/r')"''',
])
def test_review_shell_bypasses(office, command):
    assert_denied(office, 'Bash', {'command': command})


def test_review_cat_pipeline(office, tmp_path):
    payload = tmp_path / 'payload.json'
    payload.write_text('{"archived":true}')
    assert_denied(office, 'Bash', {'command': f'cat {payload} | gh api -X PATCH repos/o/r --input -'})


@pytest.mark.parametrize('data', [
    {'method': 'DELETE', 'path': '/repos/o/r'},
    {'method': 'PATCH', 'path': '/repos/o/r', 'body': {'archived': True}},
    {'method': 'POST', 'path': '/repos/o/r/transfer'},
])
def test_review_generic_connector(office, data):
    assert_denied(office, 'mcp__github__request', data)


def test_review_read_only_data(office):
    command = "gh api graphql -f query='query { deleteRepository: viewer { login } }'"
    assert run(office, 'other', command)[0] != 'never'
    from botoffice import repo_delete
    assert repo_delete.detect('mcp__github__search_code', '', {'query': 'delete_repository'}, policy.Scope()) is None
    assert run(office, 'other', "cat <<'EOF'\ngh repo delete o/r\nEOF")[0] == 'allow'


def test_inline_print_is_data():
    from botoffice import repo_delete
    command = "python3 -c \"print('gh repo delete o/r')\""
    assert repo_delete.detect('Bash', command, {'command': command}, policy.Scope()) is None

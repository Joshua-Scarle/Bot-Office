"""Hard stop for GitHub repository deletion, archival and transfer (0.12.55)."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from . import git_guard, policy

REASON = "repository deletion is never allowed; stop and report to your lead"
_MUTATION = re.compile(r"\bmutation\b[\s\S]*?\b(?:deleteRepository|archiveRepository|transferRepository)\b\s*(?=[({])", re.I)
_OPERATION = re.compile(r"(?:delete|archive|transfer)[_\W]*(?:repository|repo)\b|(?:repository|repo)[_\W]*(?:delete|archive|transfer)\b", re.I)
_ARCHIVED = re.compile(r'''(?:["']?archived["']?\s*(?::=|=|:)\s*["']?true\b)''', re.I)


def _path(value: str, *, gh: bool) -> str | None:
    if value.startswith(('https://', 'http://')):
        parsed = urlsplit(value)
        if parsed.hostname != 'api.github.com':
            return None
        return parsed.path.strip('/')
    if not gh:
        if value.startswith('api.github.com/'):
            return value.split('?', 1)[0].strip('/').removeprefix('api.github.com/')
        return None
    return value.split('?', 1)[0].strip('/')


def _target(path: str | None) -> tuple[bool, bool]:
    if path is None:
        return False, False
    repo = r'(?:repos/[^/]+/[^/]+|repositories/\d+)'
    return bool(re.fullmatch(repo, path, re.I)), bool(re.fullmatch(repo + '/transfer', path, re.I))


def _method(args: list[str]) -> str:
    method = ''
    for i, arg in enumerate(args):
        if arg in ('-X', '--method', '--request') and i + 1 < len(args):
            method = args[i + 1]
        elif arg.startswith(('--method=', '--request=')):
            method = arg.split('=', 1)[1]
        elif arg.startswith('-X') and len(arg) > 2:
            method = arg[2:].lstrip('=')
    return method.upper()


def _gh_positionals(args: list[str]) -> list[str]:
    values = {'-R', '--repo', '--hostname', '-X', '--method', '-H', '--header', '-f', '-F',
              '--field', '--raw-field', '--input', '-q', '--jq', '-t', '--template', '--cache'}
    out = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in values:
            skip = True
        elif not arg.startswith('-'):
            out.append(arg)
    return out


def _body(args: list[str], cmd: policy.Cmd, scope: policy.Scope) -> str:
    parts = list(args)
    for index, arg in enumerate(args):
        path = None
        if arg in ('--input', '--data', '--data-binary', '-d', '--json', '--body-data', '--post-data') and index + 1 < len(args):
            value = args[index + 1]
            path = value if arg == '--input' else (value[1:] if value.startswith('@') else None)
        elif arg.startswith('--input='):
            path = arg.split('=', 1)[1]
        elif '=@' in arg:
            path = arg.split('=@', 1)[1]
        if path:
            parts.append(policy._read_text(cmd, scope, path) or '')
    return ' '.join(parts)


def _command(cmd: policy.Cmd, scope: policy.Scope, supplied: str = "") -> bool:
    program = git_guard._base(cmd.words[0])
    args = cmd.words[1:]
    if program == 'gh':
        pos = _gh_positionals(args)
        if len(pos) >= 2 and pos[0].lower() == 'repo' and pos[1].lower() in ('delete', 'archive', 'transfer'):
            return True
        if len(pos) < 2 or pos[0].lower() != 'api':
            return False
        endpoint = pos[1]
        body = _body(args, cmd, scope) + ' ' + supplied
        if endpoint.lower().strip('/') == 'graphql':
            return bool(_MUTATION.search(body))
        root, transfer = _target(_path(endpoint, gh=True))
        method = _method(args)
        if not method and any(a in ('-f', '-F', '--field', '--raw-field', '--input') or a.startswith(('-f', '-F', '--field=', '--raw-field=', '--input=')) for a in args):
            method = 'POST'
        return (method == 'DELETE' and root or method == 'POST' and transfer or
                method == 'PATCH' and root and bool(_ARCHIVED.search(body)))
    if program not in git_guard.HTTP_PROGRAMS:
        return False
    method = _method(args)
    if not method and program in ('http', 'https', 'xh', 'xhs', 'httpie'):
        method = next((a.upper() for a in args if a.upper() in ('GET', 'POST', 'PATCH', 'DELETE', 'PUT')), '')
    body = _body(args, cmd, scope) + ' ' + supplied
    for arg in args:
        path = _path(arg, gh=False)
        root, transfer = _target(path)
        if (method == 'DELETE' and root or method == 'POST' and transfer or
                method == 'PATCH' and root and _ARCHIVED.search(body) or
                path and path.lower().strip('/') == 'graphql' and _MUTATION.search(body)):
            return True
    return False


def _connector(tool: str, data: dict) -> bool:
    # Only operation identifiers are inspected, never search terms or other prose.
    name = re.sub(r'([a-z])([A-Z])', r'\1_\2', tool).lower()
    operation = name.split('__')[-1]
    if _OPERATION.fullmatch(operation):
        return True
    for key in ('operation', 'action') if operation in ('call', 'request', 'execute', 'repository', 'repo') else ():
        value = data.get(key)
        if isinstance(value, str):
            normalized = re.sub(r'([a-z])([A-Z])', r'\1_\2', value)
            if _OPERATION.fullmatch(normalized):
                return True
            if operation in ('repository', 'repo') and value.lower() in ('delete', 'archive', 'transfer'):
                return True
    method, path = data.get('method'), data.get('path', data.get('url'))
    if operation in ('request', 'call', 'execute') and isinstance(method, str) and isinstance(path, str):
        root, transfer = _target(_path(path, gh=True))
        body = data.get('body', data.get('data', {}))
        archived = isinstance(body, dict) and body.get('archived') is True
        if isinstance(body, str):
            archived = bool(_ARCHIVED.search(body))
        return bool(method.upper() == 'DELETE' and root or method.upper() == 'POST' and transfer or
                    method.upper() == 'PATCH' and root and archived)
    return False


def detect(tool: str, command: str, data: dict, scope: policy.Scope) -> str | None:
    if command:
        parsed = policy.parse(command, scope)
        commands = parsed.commands
        for index, cmd in enumerate(commands):
            if cmd.words and _command(cmd, scope):
                return REASON
            if (index and '|' in command and cmd.words and commands[index - 1].words and
                    any(word in ('-', '@-', '--input=-', '--data=@-', '--data-binary=@-') for word in cmd.words)):
                source = commands[index - 1]
                program = git_guard._base(source.words[0])
                supplied = ' '.join(source.words[1:]) if program in ('echo', 'printf', 'jq') else ''
                if program == 'cat':
                    supplied += ' '.join(policy._read_text(source, scope, path) or '' for path in source.words[1:])
                if supplied and _command(cmd, scope, supplied):
                    return REASON
        # A heredoc is request data only for the command on its own header.
        if '<<' in command:
            for header, body in git_guard._heredocs(command)[1]:
                for cmd in policy.parse(header, scope).commands:
                    if cmd.words and _command(cmd, scope, body):
                        return REASON
        for code in parsed.code:
            # Literal strings in a print or a comment are data, not a launched command.
            if not re.search(r'\b(?:system|popen|run|call|check_call|check_output|Popen|exec|execSync|spawn|spawnSync|execFile|execFileSync|`)[\s(]', code):
                continue
            for literal in git_guard._literals(code):
                for cmd in policy.parse(literal, scope, depth=3).commands:
                    if cmd.words and _command(cmd, scope):
                        return REASON
    if (not command or tool.lower().startswith(('mcp', 'connector'))) and _connector(tool, data):
        return REASON
    return None

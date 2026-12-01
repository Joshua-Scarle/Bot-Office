"""Owner-controlled approval mode and its append-only audit."""
import json
import re
from pathlib import Path

from . import failures, git_guard
from .store import now

# 0.12.72 (owner, Nov 30): the office Permissions setting is YOLO until the owner sets it; an explicit
# "normal" stays normal. Never rules, the secrets tripwire, sudo-review stops and hard stops still apply.
DEFAULT_MODE = "yolo"


def office_mode(store) -> str:
    """The office-wide Permissions setting (meta approval_mode): "normal" or "yolo" (DEFAULT_MODE if never set)."""
    value = store.get_meta("approval_mode")
    return value if value in ("normal", "yolo") else DEFAULT_MODE


def bot_mode(store, bot_id) -> str:
    """A bot's own Permissions: "inherit" (the office setting, the default), "normal" or "yolo"."""
    bot = store.get_bot(bot_id)
    mode = getattr(bot, "approval_mode", None) if bot is not None else None
    return mode if mode in ("normal", "yolo") else "inherit"


def enabled(store, bot_id=None):
    """YOLO applies only to a bot's job: a job with no bot cannot be YOLO even when the office-wide mode is on.
    0.12.72: a bot's explicit choice wins over the office setting either way (normal: its commands still ask,
    even with the office in YOLO; yolo: even with the office normal); "inherit" follows the office."""
    if not bot_id:
        return False
    if store.get_bot(bot_id) is None:
        return False
    mode = bot_mode(store, bot_id)
    if mode != "inherit":
        return mode == "yolo"
    return office_mode(store) == "yolo"


_QUOTED = r"(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)"
# credentials given as command-line options (--password x, sshpass -p x, mysql -px, curl -u user:pass, ...)
_SECRET_ARGS = (
    re.compile(r"(?i)(--?(?:password|passwd|passphrase|pass|pwd|token|secret|api[-_]?key|access[-_]?token|"
               r"auth[-_]?token|client[-_]?secret|private[-_]?key)(?:=|\s+))" + _QUOTED),
    re.compile(r"(?i)(\bsshpass\b(?:\s+-[a-oq-z]\S*)*\s+-p\s*)" + _QUOTED),
    re.compile(r"(?i)(\b(?:mysql|mariadb)[\w-]*\b[^;&|]*?\s-p)(?=\S)" + _QUOTED),
    re.compile(r"(?i)((?:\s-u|\s--user)(?:=|\s+))(?:\"[^\"]*:[^\"]*\"|'[^']*:[^']*'|[^\s:;&|]*:[^\s;&|]+)"),
    re.compile(r"(?i)(authorization:\s*)(?:(?:bearer|basic|token)\s+)?[^\s\"']+"),
    re.compile(r"(://[^/\s:@]+:)[^@\s/]+(?=@)"),
)


def redact_command(command):
    """*command* with credentials in assignments and options replaced by [redacted]."""
    for pattern in _SECRET_ARGS:
        command = pattern.sub(lambda m: m.group(1) + "[redacted]", command)
    return re.sub(r'\b([A-Za-z_][A-Za-z_0-9]*)=(?:"[^"]*"|\'[^\']*\'|[^\s;]+)', r'\1=[redacted]', command)


def audit(store, job, action, preset, reason):
    # Tool payloads may contain file contents, messages, or environment values. Only shell
    # command text is eligible; here-documents and assignments are never copied verbatim.
    command = action.command if action.tool.lower() in ("bash", "shell", "exec_command", "run_shell_command") else ""
    if "<<" in command or "\n" in command:
        command = "[command omitted: multiline or here-document]"
    command = redact_command(command)
    row = {"time": now().isoformat(), "bot": str(job.bot_id) if job.bot_id else None,
           "job": str(job.id), "tool": failures.redact(action.tool)[:80],
           "command": failures.redact(command)[:200], "ask_class": failures.redact(preset or "")[:80],
           "reason": failures.redact(reason)[:200]}
    with getattr(store, "yolo_audit_path", Path(store.path).parent / "yolo-audit.jsonl").open("a", encoding="utf-8") as output:
        output.write(json.dumps(row, ensure_ascii=False) + "\n")


def count(store):
    path = getattr(store, "yolo_audit_path", Path(store.path).parent / "yolo-audit.jsonl")
    try:
        with path.open(encoding="utf-8") as source:
            return sum(1 for _ in source)
    except FileNotFoundError:
        return 0


_ADMIN = "GitHub repository administration or secrets"
# a repository path in a URL or a `gh api` endpoint, with or without the leading slash
_REPO = r'(?:^|[^\w.-])/?repos/[^\s/]+/'
_ADMIN_PATH = re.compile(_REPO + r'[^\s/]+/(?:actions/secrets|dependabot/secrets|codespaces/secrets|'
                         r'environments/[^\s/]+/secrets|rulesets|branches/[^\s/]+/protection|hooks|keys|'
                         r'collaborators|transfer)')
_ADMIN_GRAPHQL = re.compile(r'(?:delete|archive|transfer|update)repository|repositoryruleset|branchprotectionrule')
_BARE_REPO = re.compile(_REPO + r'[^\s/?#]+/?(?=$|[\s?#;&|)])')
# a write method anywhere in the command (curl -X DELETE, --method=patch, requests.delete(...), http PUT ...),
# or a request body (which makes gh api and curl send a POST, and GitHub takes POST for the repo PATCH)
_WRITE = re.compile(r'(?:^|[^\w-])(?:delete|patch|put|post)(?![\w-])|-x(?:delete|patch|put|post)\b|'
                    r'(?:^|\s)(?:--data[\w-]*|--json|--input|--field|--raw-field)(?=[\s=]|$)|(?:^|\s)-d|'
                    r'\bgh\b.*\bapi\b.*(?:^|\s)-f')
_GH_KNOWN = git_guard.GH_GROUPS | {"co", "ext"}   # gh's built-in shorthands
_GH_VALUE_OPTS = {"-r", "--repo", "--hostname"}
_WRAPPERS = {"sudo", "doas", "env", "command", "exec", "time", "nohup", "nice", "ionice", "timeout", "stdbuf",
             "xargs", "builtin"}
_PROTECTED = re.compile(r'^(?:refs/heads/)?(?:master|main|release(?:[/-][\w.-]+)?)$')


def _programs(text, depth=0):
    """(program, arguments) for each simple command in shell *text*, through $( ), backticks, sh -c and eval.
    A program is the first word, or a word after wrappers (sudo, env, timeout 5, ...) and their options."""
    if depth > git_guard.MAX_DEPTH:
        yield "", ["$too-deep"]
        return
    commands, nested = git_guard.split_words(text)
    for snippet in nested:
        yield from _programs(snippet, depth + 1)
    for words in commands:
        index, after_option = 0, False
        while index < len(words):
            word = words[index]
            program = git_guard._base(word)
            leading = (git_guard._ASSIGN.match(word) or program in _WRAPPERS or word.startswith("-")
                       or re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", word) or after_option)
            if not leading or index == len(words) - 1:
                rest = words[index + 1:]
                if program == "eval":
                    yield from _programs(" ".join(rest), depth + 1)
                elif program in git_guard.SHELLS:
                    for position, option in enumerate(rest):
                        if option.startswith("-") and not option.startswith("--") and "c" in option[1:]:
                            if position + 1 < len(rest):
                                yield from _programs(rest[position + 1], depth + 1)
                            break
                yield program, rest
                break
            after_option = word.startswith("-") and "=" not in word and program not in _WRAPPERS and len(word) == 2
            index += 1


def _gh_stop(args):
    positional, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg.lower() in _GH_VALUE_OPTS:
            skip = True
        elif not arg.startswith("-"):
            positional.append(arg.lower())
    if not positional:
        return None
    group, action = positional[0], positional[1] if len(positional) > 1 else ""
    if group == "$too-deep" or "$" in group or "`" in group:
        return "a gh command that is not known until it runs"
    if group == "alias" and action in ("set", "import"):
        return "changing gh aliases (an alias can hide repository administration)"
    if group not in _GH_KNOWN:
        return f"gh {group}: not a built-in gh command (an alias or extension can hide repository administration)"
    if group == "repo" and action in ("delete", "edit", "rename", "archive", "unarchive", "transfer"):
        return _ADMIN
    if group == "secret" and action in ("set", "delete", "remove"):
        return _ADMIN
    return None


def _force_push(args):
    """A forced `git push` whose refspec names master, main or a release branch (not main-fix and the like)."""
    words = [a.lower() for a in args]
    if "push" not in words:
        return False
    rest = words[words.index("push") + 1:]
    force = any(w.startswith("--force") or (w.startswith("-") and not w.startswith("--") and "f" in w[1:])
                for w in rest)
    refspecs = [w for w in rest if not w.startswith("-")][1:]
    force = force or any(r.startswith("+") for r in refspecs)
    return force and any(_PROTECTED.match(r.lstrip("+").rsplit(":", 1)[-1]) for r in refspecs)


def hard_stop(action):
    """Keep the particularly sensitive GitHub operations closed in YOLO."""
    command = action.command or ""
    words = set(re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", action.tool).lower()))
    if words & {"github", "gitlab", "git"}:
        if (words & {"secret", "secrets", "administration", "settings", "ruleset", "protection"} or
                (words & {"repository", "repo"} and words & {"delete", "remove", "destroy", "archive", "transfer", "edit"})):
            return _ADMIN
    # quotes and escapes removed, so -X "DELETE" and re\pos read as bash runs them
    flat = re.sub(r"[\"'\\]", "", command.lower())
    if re.search(r'\bgh\s+(?:repo\s+(?:delete|edit|rename|archive|unarchive|transfer)|secret\s+(?:set|delete|remove))\b', flat):
        return _ADMIN
    if _ADMIN_PATH.search(flat) or _ADMIN_GRAPHQL.search(flat):
        return _ADMIN
    if _BARE_REPO.search(flat) and _WRITE.search(flat):
        return "GitHub repository deletion or settings change"
    if command:
        for program, args in _programs(command):
            if program == "gh":
                stop = _gh_stop(args)
                if stop:
                    return stop
            elif program == "git" and _force_push(args):
                return "force-push to a protected branch"
            elif args == ["$too-deep"]:
                return "a command nested too deeply to check"
    data = action.data if isinstance(action.data, dict) else {}
    if action.tool == "GitPush":
        for update in data.get("updates", []):
            if isinstance(update, dict):
                ref = str(update.get("remote_ref", "")).lower()
                remote = str(update.get("remote_sha", ""))
                if (ref in ("refs/heads/master", "refs/heads/main") or ref.startswith("refs/heads/release")) and \
                        remote and set(remote) != {"0"} and update.get("fast_forward") is not True:
                    return "force-push to a protected branch"
    return None

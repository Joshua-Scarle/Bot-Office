"""0.12.45 the approval policy (Grok-Bot style): one place that says what waits for the owner's card.

The owner, Nov 26 2026: "I only ask for approval for things like send emails or irreversible outbound
actions that are risky ... or other costly or highly risky actions ... commit should never be
blocked". Bots keep full CLI access; this module judges what they do, by the commands that would run
(never the prose around them: here-document bodies written to files, echo/printf text, grep
patterns, commit messages, report text and bot-to-bot messages are data).

0.12.67: GitHub repository deletion, archival and transfer are never allowed and never raise a card.
aws-exp (Dec 3 2026): experiments run on AWS EC2 Spot through `aws-exp` (docs/aws-experiments.md). Its
day-to-day commands run without a card (its own guards cap time, cost and running jobs); `aws-exp setup`,
`aws-exp killswitch reset`, `aws-exp line reset`, `--allow-cost` and `--allow-secret-env` ask, and so does any raw `aws` call
that is not a read.

Order in rules.Rules.evaluate (strictest first): the secrets tripwire (never) > repo deletion (never) > an agent CLI
on a banned model (never, 1.0.20.5: ``banned_model_launch``) > never rules > the git
guard (git_guard.py: default-branch pushes, merges, force-push, deletes outside the bot's scope, repo
settings, and since 0.12.45 any push to a public or unverified GitHub repo) > the send class (email,
texts, DMs) > THIS POLICY (``judge``) > the owner's own ask rules > the sudo auto-review > allow rules
> approval classes > the strict profile (watcher runs).

ASK (``ASK_CLASSES``): GitHub posts people read (issue and PR comments, issues and edits on public or
other people's repos; 0.12.48: issue lock/delete/transfer and the status:ready-to-deploy label anywhere), messages to people through Grok (`desk grok send`
other than a result/FYI report), HTTP writes to other hosts, remote shells (ssh/scp/rsync to a host),
publishing packages/images/releases/gists, deploys and service control (unless a saved allow rule
covers that exact command), desktop and printer control, connector (MCP) writes, deleting or moving
credentials, writes outside the bot's scope (the Bot-Office live checkout, other bots' work dirs,
shell profiles, ~/.ssh, systemd, /etc), git state changes in the live checkout, system administration
(shutdown, user accounts; sudo goes to the sudo review), and nested agent CLIs run outside the work
roots.

ALLOW: everything else, notably reads of any kind (gh list/view/api GET, git fetch/pull/clone, curl
GET), local edits, git commit/merge/rebase/cherry-pick in worktrees, feature pushes to private repos,
PR workflow writes and (0.12.48) issue comments/edits on the owner's own private repos,
`deploy_prod.py --dry-run`, (0.12.49, Grok rules A17/A19/A20) Head of DevOps's live deploy_prod.py and
railway redeploy for a verified status:ready-to-deploy PR from its own work root, and any bot's runner-service
create and variables in the PrintPilot runner projects, nested claude -p / codex exec runs in work dirs,
build-artefact cleanup and bot-to-bot messages. When one of those would have asked under the old E8
rules (``legacy_asks``), rules.py writes it to the append-only ``policy_audit`` table (GET
/v1/policy/audit), so the owner can see what Bot-Office now does on its own.

A tripwire, not a sandbox (a bot with full CLI access, as the same Unix user, can get around it).
"""
from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass, field

from . import git_guard

VERSION = "0.12.67"

# key -> (label, what it covers); every key is also the card's preset
ASK_CLASSES: dict[str, tuple[str, str]] = {
    "post": ("Posting on GitHub", "issue and PR comments, new issues and edits on public or other people's repos "
                                  "(0.12.48: the owner's private repos need no card, except lock/delete/transfer and "
                                  "adding the status:ready-to-deploy label); releases, gists, labels, new repos"),
    "message": ("Messaging people", "desk grok send other than a result/FYI report (questions and blockers to the owner)"),
    "http-write": ("Web writes", "curl/wget/httpie POST, PUT, PATCH, DELETE or uploads to a host other than this one"),
    "remote": ("Other computers", "ssh, scp, sftp and rsync to another machine"),
    "publish": ("Publishing", "npm/pypi/cargo/gem publish, docker/podman push, GitHub releases and gists"),
    "deploy": ("Deploys and services", "deploy scripts, railway up, kubectl apply, terraform apply, gh workflow run, "
                                       "systemctl start/stop/restart, systemd-run, crontab edits, aws-exp setup, "
                                       "killswitch reset and --allow-*, raw aws writes (a saved allow rule "
                                       "for the exact command lets a routine deploy run)"),
    "devices": ("Desktop and printers", ("typing what may be a secret or password with desk type, desk input on a "
                                         "shared pool desktop (--slot), and 3D printer control")),
    "connector": ("Connector writes", "an MCP tool that changes something (reads never ask)"),
    "credentials": ("Credentials", "deleting, moving or overwriting a credential or key file"),
    "scope": ("Outside the bot's scope", "writes to the Bot-Office live checkout, another bot's work dir, ~/.ssh, "
                                         "shell profiles, systemd units or /etc"),
    "live-checkout": ("Live checkout", "git commands that change the Bot-Office live checkout"),
    "system": ("System administration", "shutdown, reboot, user accounts, disks"),
    "nested-agent": ("Nested agent outside work dirs", "claude -p / codex exec with permission checks off, run "
                                                       "outside the bot's workspace and the work roots"),
}
# the owner's own allow rules (master token only; a bot cannot write one) may let these run: the owner's routine
# deploy rules, a review run he allowed. Never the Bot-Office safeguards: credentials, scope, the live checkout.
LOCKED_CLASSES = frozenset({"credentials", "scope", "live-checkout"})
OVERRIDABLE = frozenset(ASK_CLASSES) - LOCKED_CLASSES
# a sudo command in these classes goes to the sudo auto-review (sudo_review.py) instead of a policy card
SUDO_ROUTED = frozenset({"deploy", "system"})

# the GitHub owners whose private repos count as the owner's own (PR workflow writes need no card)
# the GitHub owners whose private repos count as the owner's own: the controller token's login (owner_lookup,
# set by the API at start-up) plus BOT_OFFICE_OWN_GITHUB_OWNERS="a,b"
OWN_OWNERS_DEFAULT: tuple[str, ...] = ()
owner_lookup = None  # () -> the GitHub login of the controller's token, or None


def own_owners() -> tuple[str, ...]:
    named = [item.strip() for item in os.environ.get("BOT_OFFICE_OWN_GITHUB_OWNERS", "").split(",") if item.strip()]
    try:
        login = owner_lookup() if owner_lookup is not None else None
    except Exception:  # noqa: BLE001
        login = None
    return tuple(dict.fromkeys([*OWN_OWNERS_DEFAULT, *named, *([login] if isinstance(login, str) and login else [])]))
# shared work roots: a bot may write and clean up there (other bots' named dirs excepted)
WORK_ROOTS_DEFAULT = ("~/bo-work", "~/bot-office-work", "~/bot-office-reports", "/tmp")
# per-bot dirs inside these roots: one bot's dir is out of another bot's scope
BOT_DIR_ROOTS = ("~/bot-office-work", "~/bot-office-reports")
_GUARDED_HOME = (".ssh", ".gnupg", ".aws", ".bashrc", ".bash_profile", ".profile", ".zshrc", ".zprofile",
                 ".bash_logout", ".gitconfig", ".config/systemd", ".config/bot-office", ".config/gh",
                 ".config/git", ".local/bin", ".grok/bin")
_GUARDED_SYSTEM = ("/etc", "/usr", "/boot", "/opt", "/var/lib", "/var/spool", "/root")

LOOPBACK = ("localhost", "127.0.0.1", "[::1]", "::1", "0.0.0.0")
HTTP_PROGRAMS = git_guard.HTTP_PROGRAMS | {"httpie"}
AGENT_CLIS = frozenset({"claude", "codex", "opencode", "gemini", "cursor-agent", "aider", "grok", "qwen", "goose"})
RM_LIKE = git_guard.RM_PROGRAMS | {"truncate"}
_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_VAR = re.compile(r"^\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_CRED_NAME = re.compile(r"(?i)(?:^|[._-])(?:creds?|credentials?|secrets?|tokens?|passw(?:or)?d|apikey|api[_-]key)"
                        r"(?:$|[._-])|\.(?:pem|key|p12|pfx|cred|kdbx)$|^id_(?:rsa|dsa|ecdsa|ed25519)|^\.netrc$|^\.pgpass$"
                        r"|^auth\.json$|^\.git-credentials$|^hosts\.yml$")
_CRED_DIRS = ("/.ssh/", "/.gnupg/", "/.aws/", "/.config/gh/", "/.docker/", "/.kube/")
_CACHE_ARTEFACTS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis",
                              ".coverage", "htmlcov", "node_modules", "dist", "build", ".tox", ".nox", ".eggs",
                              ".cache", ".parcel-cache", ".next", ".turbo"})


# --- context ----------------------------------------------------------------------------------------

@dataclass
class Scope:
    """Who acts and where: the job's workspace, the CLI's directory, the bot, and the roots it may
    write in. ``own_dir(path)`` says whether a data/workspaces/<job> directory is this bot's (rules.py
    asks the DB); ``bot_dirs`` maps another bot's dir names in BOT_DIR_ROOTS (they stay out of scope)."""

    workspace: str = ""
    cwd: str | None = None
    bot_id: str | None = None
    bot_name: str = ""
    live_root: str = ""
    other_bot_names: tuple[str, ...] = ()
    work_roots: tuple[str, ...] = WORK_ROOTS_DEFAULT
    own_owners: tuple[str, ...] = OWN_OWNERS_DEFAULT
    own_job_dir: object = None  # callable(job_id: str) -> bool, or None (only the current workspace is own)
    home: str = field(default_factory=lambda: os.path.expanduser("~"))
    gh_env: bool = False  # 0.12.48: the command names GH_REPO/GH_HOST (gh may act on another repo or host)

    def expand(self, path: str) -> str:
        if path == "~" or path.startswith("~/"):
            return self.home + path[1:]
        return path

    @property
    def roots(self) -> tuple[str, ...]:
        """Directories the bot may write in (the job workspace first)."""
        roots = [self.workspace] if self.workspace else []
        roots += [posixpath.normpath(self.expand(root)) for root in self.work_roots]
        return tuple(root for root in roots if root)

    def own_slugs(self) -> set[str]:
        return slugs(self.bot_name)

    def excluded(self) -> tuple[str, ...]:
        """Other bots' named dirs under BOT_DIR_ROOTS (a dir both could claim stays the bot's own)."""
        mine = self.own_slugs()
        theirs = set().union(*(slugs(name) for name in self.other_bot_names)) - mine if self.other_bot_names else set()
        out = []
        for root in BOT_DIR_ROOTS:
            base = self.expand(root)
            for name in sorted(theirs):
                out.append(posixpath.join(base, name))
        return tuple(out)


def slugs(name: str) -> set[str]:
    """Dir names a bot's work and report dirs go by: "MPG Data Pipeline Engineer (BO)" ->
    mpg-data-pipeline-engineer-bo, mpg-data-pipeline-engineer, mpg-dpe."""
    if not name:
        return set()
    words = re.findall(r"[a-z0-9]+", name.lower())
    if not words:
        return set()
    out = {"-".join(words)}
    core = words[:-1] if words[-1] == "bo" and len(words) > 1 else words
    out.add("-".join(core))
    if len(core) > 2:
        out.add(core[0] + "-" + "".join(word[0] for word in core[1:]))
    return out


# --- reading a command as the commands that would run --------------------------------------------

@dataclass
class Cmd:
    words: list[str]
    cwd: str | None  # where it runs (None: not known)
    fed: bool = False  # 0.12.47: run by xargs/parallel, which add or substitute arguments at run time


@dataclass
class Parsed:
    commands: list[Cmd]
    code: list[str]  # inline interpreter code (python -c, a here-document fed to python ...)
    unreadable: bool = False
    # `> file` targets (outside quotes): (target, the directory its command runs in, known?)
    redirects: list[tuple[str, str | None, bool]] = field(default_factory=list)
    cwds: list[str | None] = field(default_factory=list)  # every directory a part runs in
    sudo: bool = False  # a part runs through sudo / doas / pkexec


_RUNNER_VALUE_OPTS = {
    "timeout": {"-s", "--signal", "-k", "--kill-after"}, "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p"}, "stdbuf": {"-i", "-o", "-e"}, "xargs": {"-I", "-n", "-P", "-d", "-L", "-s", "-E", "-a"},
    "sudo": {"-u", "-g", "-C", "-h", "-p", "-U", "-D"}, "flock": {"-w", "-E"}, "exec": {"-a"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S"}, "setsid": set(), "nohup": set(), "time": set(),
    "command": set(), "chronic": set(), "caffeinate": set(), "doas": {"-u"}, "runuser": {"-u", "-g"},
}
def redirect_targets(text: str) -> tuple[list[tuple[int, str]], int]:
    """The operands of `>`, `>>`, `>|`, `&>` and `N>` outside quotes, dequoted (`> "$HOME/x"` is
    $HOME/x), each with the number of the simple command it belongs to (commands split where
    git_guard.split_words splits them: ; & | newline ( ), not inside $( )), and how many non-empty
    commands there are. Not `>&N` (a descriptor), not `>(...)` (process substitution)."""
    out: list[tuple[int, str]] = []
    i, n, quote, depth = 0, len(text), "", 0
    segment, content = 0, False
    while i < n:
        c = text[i]
        if quote:
            if c == "\\" and quote == '"':
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if c in "'\"":
            quote, content = c, True
            i += 1
            continue
        if c == "\\":
            content = True
            i += 2
            continue
        if text.startswith("$(", i):
            depth, content = depth + 1, True
            i += 2
            continue
        if c == ")" and depth:
            depth -= 1
            i += 1
            continue
        if depth:
            i += 1
            continue
        if c in ";&|\n()":
            if content:
                segment += 1
            content = False
            i += 1
            continue
        if c != ">":
            if c not in " \t\r":
                content = True
            i += 1
            continue
        content = True
        i += 1
        if i < n and text[i] in ">|":
            i += 1
        while i < n and text[i] in " \t":
            i += 1
        if i < n and text[i] in "&(":
            i += 1
            continue
        word: list[str] = []
        while i < n and text[i] not in " \t\n;&|<>()":
            c = text[i]
            if c in "'\"":
                stop = text.find(c, i + 1)
                stop = n if stop < 0 else stop
                word.append(text[i + 1:stop])
                i = stop + 1
            elif c == "\\" and i + 1 < n:
                word.append(text[i + 1])
                i += 2
            else:
                word.append(c)
                i += 1
        if word:
            out.append((segment, "".join(word)))
    return out, segment + (1 if content else 0)


def _expand(word: str, variables: dict[str, str], scope: Scope) -> str:
    found = _VAR.match(word)
    if found:
        name = found.group(1) or found.group(2)
        if name in variables:
            word = variables[name] + word[found.end():]
        elif name in ("HOME",):
            word = scope.home + word[found.end():]
        elif name in ("PWD",) and variables.get("\0cwd"):
            word = variables["\0cwd"] + word[found.end():]
    return scope.expand(word)


def parse(command: str, scope: Scope, depth: int = 0) -> Parsed:
    """The simple commands *command* runs, with runners (timeout, nohup, env, xargs, sudo ...) and
    `sh -c '...'` unwrapped, literal variables (`J=/x; rm $J/y`) and `~` expanded, and `cd` followed.
    Here-document bodies are data unless fed to a shell (then they are commands) or an interpreter
    (then they are code)."""
    out = Parsed([], [])
    if depth > 4 or len(command) > git_guard.SCAN_LIMIT:
        out.unreadable = True
        return out
    pending: list[str] = []
    shell_bodies: list[str] = []
    try:
        text, documents = git_guard._heredocs(command) if "<<" in command else (command, [])
        if "<<" in text:
            for line in text.split("\n"):
                # every here-document opener must be one the reader recognises, whole (`<<EOF"X"` is the
                # delimiter EOFX in bash): else its body may be attributed to another delimiter, and the
                # command is not judged part by part (it asks). A trailing # comment is not looked at.
                line = _without_comment(line)
                openers = re.findall(r"(?<!<)<<(?!<)", line)
                whole = [m for m in git_guard._HEREDOC.finditer(line)
                         if m.end() == len(line) or line[m.end()] in " \t;&|<>()"]
                if len(openers) != len(whole):
                    out.unreadable = True
                    return out
        for header, body in documents:
            bases = [git_guard._base(w) for part in git_guard.split_words(header)[0] for w in part]
            joined = body.replace("\\\n", "")  # bash joins backslash-newlines first
            if any(not found.group(2) for found in git_guard._HEREDOC.finditer(header)) and (
                    "$(" in joined or "`" in joined):
                # an unquoted delimiter (any on the line): the shell runs the body's $( ) and backticks
                # while writing it; judged below in every directory the command visits
                snippets = _substitutions(joined)
                if snippets is None:
                    out.unreadable = True
                    return out
                pending += snippets
            if any(b in git_guard.SHELLS for b in bases):
                shell_bodies.append(body)  # commands: judged below in every directory the command visits
            elif any(git_guard.INTERPRETERS.match(b) for b in bases):
                out.code.append(body)
        found_redirects, segments = redirect_targets(text)
        commands, nested = git_guard.split_words(text)
    except (RecursionError, ValueError, IndexError):
        out.unreadable = True
        return out
    for snippet in nested:
        _merge(out, parse(snippet, scope, depth + 1))
    variables: dict[str, str] = {}
    cwd = scope.cwd
    out.cwds.append(cwd)
    matched = segments == len(commands)  # else a redirect is judged against every directory seen
    if not matched:
        out.redirects += [(target, None, False) for _seg, target in found_redirects]
    for index, words in enumerate(commands):
        variables["\0cwd"] = cwd or ""
        if matched:
            out.redirects += [(_expand(t, variables, scope) if "$" in t or t.startswith("~") else t, cwd, True)
                              for seg, t in found_redirects if seg == index]
        # a line of only assignments sets shell variables (a prefix assignment does not change $X in its own line)
        if words and all(_ASSIGN.match(w) for w in words):
            for word in words:
                name, value = _ASSIGN.match(word).groups()
                if "$" in value or "`" in value:
                    variables.pop(name, None)
                    expanded = _expand(value, variables, scope)
                    if "$" not in expanded and "`" not in expanded:
                        variables[name] = expanded
                else:
                    variables[name] = scope.expand(value)
            continue
        words = [_expand(w, variables, scope) if "$" in w or w.startswith("~") else w for w in words]
        cwd = _unwrap(words, cwd, scope, out, depth)
        out.cwds.append(cwd)
    for snippet in [*pending, *shell_bodies]:
        for place in dict.fromkeys(out.cwds or [scope.cwd]):
            _merge(out, parse(snippet, Scope(**{**scope.__dict__, "cwd": place}), depth + 1))
    return out


def _without_comment(line: str) -> str:
    """*line* up to an unquoted `#` that starts a word."""
    quote = ""
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1] in " \t;&|("):
            return line[:index]
    return line


SUBSTITUTION_LIMIT = 64  # more $( ) in one here-document than this: not judged part by part (it asks)


def _substitutions(body: str) -> list[str] | None:
    """The $( ) and `...` commands in an unquoted here-document body (quotes mean nothing there)."""
    found, i = [], 0
    while i < len(body):
        if body.startswith("$(", i):
            stop = git_guard._balanced(body, i + 2, "(", ")")
            found.append(body[i + 2:stop - 1])
            i = stop
        elif body[i] == "`":
            stop = body.find("`", i + 1)
            stop = len(body) if stop < 0 else stop
            found.append(body[i + 1:stop])
            i = stop + 1
        elif body[i] == "\\":
            i += 2
        else:
            i += 1
    return found if len(found) <= SUBSTITUTION_LIMIT else None


def _merge(out: Parsed, inner: Parsed) -> None:
    out.commands += inner.commands
    out.code += inner.code
    out.redirects += inner.redirects
    out.cwds += inner.cwds
    out.unreadable |= inner.unreadable
    out.sudo |= inner.sudo


def _unwrap(words: list[str], cwd: str | None, scope: Scope, out: Parsed, depth: int) -> str | None:
    i = 0
    while i < len(words) and _ASSIGN.match(words[i]):
        i += 1
    words = words[i:]
    fed = False
    while words:
        program = git_guard._base(words[0])
        if program in _RUNNER_VALUE_OPTS:
            fed = fed or program == "xargs"
            if program in ("sudo", "doas"):
                out.sudo = True
            values = _RUNNER_VALUE_OPTS[program]
            j = 1
            while j < len(words) and (words[j].startswith("-") or (program == "env" and _ASSIGN.match(words[j]))):
                if program == "env" and words[j] in ("-C", "--chdir") and j + 1 < len(words):
                    cwd = _join(cwd, words[j + 1])
                split = None
                if program == "env" and words[j] in ("-S", "--split-string") and j + 1 < len(words):
                    split, skip = words[j + 1], 2
                elif program == "env" and words[j].startswith("--split-string="):
                    split, skip = words[j].split("=", 1)[1], 1
                elif program == "env" and words[j].startswith("-S") and len(words[j]) > 2:
                    split, skip = words[j][2:], 1
                if split is not None:  # env -S "cmd args": the string is the command (env splits it)
                    try:
                        inner = git_guard.split_words(split)[0]
                    except (RecursionError, ValueError, IndexError):
                        out.unreadable = True
                        return cwd
                    words = [*(inner[0] if inner else []), *words[j + skip:]]
                    break
                j += 2 if words[j] in values else 1
            else:
                if program == "timeout" and j < len(words):
                    j += 1  # the duration
                if program == "flock" and j < len(words):
                    j += 1  # the lock file
                words = words[j:]
            continue
        break
    if not words:
        return cwd
    program = git_guard._base(words[0])
    if program in ("pkexec", "su", "run0"):
        out.sudo = True
    if program in ("cd", "pushd", "chdir"):
        target = next((w for w in words[1:] if not w.startswith("-")), "")
        if not target:
            return scope.home
        if "$" in target or "`" in target:
            return None
        return _join(cwd, target)
    if program in git_guard.SHELLS and len(words) > 1:
        for position, word in enumerate(words[1:], 1):
            if word.startswith("-") and not word.startswith("--") and "c" in word[1:]:
                if position + 1 < len(words):
                    _merge(out, parse(words[position + 1], Scope(**{**scope.__dict__, "cwd": cwd}), depth + 1))
                return cwd
            if not word.startswith("-"):
                break
    if program == "eval":
        _merge(out, parse(" ".join(words[1:]), Scope(**{**scope.__dict__, "cwd": cwd}), depth + 1))
        return cwd
    if git_guard.INTERPRETERS.match(program):
        out.code += git_guard.inline_code(program, words[1:])
    out.commands.append(Cmd(words, cwd, fed))
    return cwd


def _join(cwd: str | None, target: str) -> str | None:
    if "$" in target or "`" in target:
        return None
    if posixpath.isabs(target):
        return posixpath.normpath(target)
    return posixpath.normpath(posixpath.join(cwd, target)) if cwd else None


def _path(cmd_cwd: str | None, path: str, scope: Scope) -> str | None:
    """*path* as an absolute, normalised path, or None when it is not known (a variable, a substitution)."""
    path = scope.expand(path)
    if not path or "$" in path or "`" in path:
        return None
    if not posixpath.isabs(path):
        if not cmd_cwd:
            return None
        path = posixpath.join(cmd_cwd, path)
    return posixpath.normpath(path)


def _within(path: str, root: str) -> bool:
    root = root.rstrip("/") or "/"
    return path == root or path.startswith(root + "/")


def _real(path: str) -> str:
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return path


# --- verdicts ---------------------------------------------------------------------------------------

@dataclass
class Verdict:
    effect: str  # "ask" | "allow"
    key: str  # an ASK_CLASSES key, or the allow reason's key
    reason: str
    keys: frozenset = frozenset()  # every class a part of the action hit (ask)
    locked: bool = False  # 0.12.48: a tripwire inside its class that no saved allow rule opens

    @property
    def all_keys(self) -> frozenset:
        return self.keys or frozenset({self.key})

    @property
    def overridable(self) -> bool:
        """An allow rule may open it only when every class it hit may be opened."""
        return self.effect == "ask" and not self.locked and self.all_keys <= OVERRIDABLE


def _ask(key: str, reason: str, locked: bool = False) -> Verdict:
    return Verdict("ask", key, reason, locked=locked)


def judge(tool: str, command: str, paths: list[str], data: dict, scope: Scope, first_party: bool = False) -> Verdict:
    """The policy's verdict for one tool call (rules.py has already applied secrets, never rules, the
    git guard and the send class)."""
    lowered = tool.lower()
    if lowered.startswith("mcp") and not first_party:
        found = _connector(tool, data, scope)
        if found:
            return found
    if lowered in WRITE_TOOLS:
        for path in paths:
            found = _write_target(scope.cwd, path, scope, f"{tool} {path}")
            if found:
                return found
    if not command:
        return Verdict("allow", "no-command", "")
    if re.search(r"GH_(?:REPO|HOST|ENTERPRISE_TOKEN)", command):
        scope = Scope(**{**scope.__dict__, "gh_env": True})
    parsed = parse(command, scope)
    if parsed.unreadable:
        return _ask("scope", "a command too long or too nested to check")
    allow_notes: list[str] = []
    findings: list[Verdict] = []
    for target, where, known in dict.fromkeys(parsed.redirects):
        for place in ([where] if known else dict.fromkeys(parsed.cwds or [scope.cwd])):
            found = _write_target(place, target, scope, f"writing {target}")
            if found:
                findings.append(found)
    for cmd in parsed.commands:
        found = _command(cmd, scope, allow_notes)
        if found:
            findings.append(found)
    for code in parsed.code:
        found = _code(code, scope)
        if found:
            findings.append(found)
    bypass = _nested_agent(command, parsed, scope)
    if bypass:
        findings.append(bypass)
    if findings:
        # every part is judged; the strictest finding names the card: a locked class (no allow rule opens
        # it) before one no rule may open, before the rest, so a harmless-looking first part cannot mask it
        findings.sort(key=lambda v: (v.key not in LOCKED_CLASSES, v.key in OVERRIDABLE and not v.locked))
        first = findings[0]
        return Verdict("ask", first.key, first.reason, keys=frozenset(v.key for v in findings),
                       locked=any(v.locked for v in findings))
    return Verdict("allow", allow_notes[0] if allow_notes else "ordinary", "; ".join(dict.fromkeys(allow_notes)))


_SECRET_VAR = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)")
_SECRET_VAR_NAME = re.compile(r"(?i)token|secret|passw|api_?key|private_?key|credential|cookie|session|auth")
_ENV_DUMPERS = frozenset({"env", "printenv", "set", "declare", "export", "compgen", "typeset"})


def credential_reference(command: str, scope: Scope) -> str | None:
    """0.12.62: why *command* may read or send a secret (a credential file or dir, a secret-looking
    variable, an environment dump, inline interpreter code that cannot be judged), or None. Used where
    the owner is not looking at the command (a remote approval): it errs towards a hit."""
    parsed = parse(command, scope)
    if parsed.unreadable:
        return "a command too long or too nested to check"
    if parsed.code:
        return "inline interpreter code"
    try:
        raw, _ = git_guard.split_words(command)
    except Exception:  # noqa: BLE001
        return "a command that could not be read"
    for words in raw:
        bare = [git_guard._base(word) for word in words if not _ASSIGN.match(word)]
        for index, program in enumerate(bare):
            rest = bare[index + 1:]
            if program in ("env", "printenv") and not [w for w in rest if not w.startswith("-")]:
                return f"{program} prints the environment"
    targets = [(target, where) for target, where, _known in parsed.redirects]
    for cmd in parsed.commands:
        if not cmd.words:
            continue
        program = git_guard._base(cmd.words[0])
        if program in _ENV_DUMPERS and (program not in ("export", "declare", "set", "typeset") or
                                        len(cmd.words) == 1 or cmd.words[1] in ("-p", "-x")):
            return f"{program} prints the environment"
        for word in cmd.words:
            for name in _SECRET_VAR.findall(word):
                if _SECRET_VAR_NAME.search(name):
                    return f"the variable ${name}"
            value = word.split("=", 1)[1] if word.startswith("-") and "=" in word else word
            targets.append((value.lstrip("@<"), cmd.cwd))
    for target, where in targets:
        for candidate in {target, target.split(":", 1)[-1]}:
            full = _path(where or scope.cwd, candidate, scope) if candidate else None
            if not full:
                continue
            if _CRED_NAME.search(posixpath.basename(full.rstrip("/"))) or any(d in full + "/" for d in _CRED_DIRS):
                return f"a credential path ({candidate})"
            if posixpath.basename(full) in (".env", ".envrc") or posixpath.basename(full).startswith(".env."):
                return f"an environment file ({candidate})"
    return None


WRITE_TOOLS = frozenset({"write", "edit", "multiedit", "notebookedit", "str_replace_editor", "apply_patch",
                         "create_file", "write_file", "edit_file", "replace"})


def _command(cmd: Cmd, scope: Scope, notes: list[str]) -> Verdict | None:
    words = cmd.words
    program = git_guard._base(words[0])
    args = words[1:]
    if program in ("echo", "printf", "true", ":", "test", "["):
        return None
    if program in ("bot-msg", "bot-task", "bot-office-say", "bot-office-attach"):
        notes.append("bot-to-bot")
        return None
    if program == "desk" or (git_guard.INTERPRETERS.match(program) and args and git_guard._base(args[0]) == "desk"):
        return _desk(args[1:] if program != "desk" else args, notes, fed=cmd.fed)
    for index, word in enumerate(args if program in ("find", "parallel", "watch", "unbuffer", "script") else ()):
        # desk run by another program (find -exec, parallel, watch ...): its words may be filled in at run time
        if git_guard._base(word) == "desk" and index + 1 < len(args):
            found = _desk(args[index + 1:], notes, fed=True)
            if found:
                return found
    if program == "git":
        return _git(args, cmd, scope, notes)
    if program == "gh":
        return _gh(args, cmd, scope, notes)
    if program in HTTP_PROGRAMS:
        for target in _http_outputs(program, args):
            found = _write_target(cmd.cwd, target, scope, f"{program} writing {target}")
            if found:
                return found
        return _http(program, args, notes)
    if program in ("ssh", "scp", "sftp", "mosh", "sshpass", "telnet"):
        return _ask("remote", f"{program} to another machine")
    if program in ("nc", "ncat", "netcat", "socat"):
        hosts = [a for a in args if not a.startswith("-") and not a.isdigit()]
        if any(h.split(":")[0].lower() not in LOOPBACK and not h.startswith(("STDIO", "STDIN", "-")) for h in hosts):
            return _ask("remote", f"{program} to another machine")
    if program == "rsync":
        if any(re.match(r"^[^/\s]*[^/\s:]:", a) or a.startswith("rsync://") for a in args if not a.startswith("-")):
            return _ask("remote", "rsync to another machine")
    allowed = grok_allow(cmd, scope)  # 0.12.49
    if allowed:
        notes.append(allowed)
        return None
    found = _publish(program, args) or _deploy(program, args) or _aws_cli(program, args) or _system(program, args)
    if found:
        return found
    if deploy_dry_run(program, args):
        notes.append("deploy_prod.py --dry-run")
    if program in ("prusa-link", "prusalink", "octoprint", "octoprint-cli", "octocmd"):
        return _ask("devices", f"{program} (3D printer control)")
    if program in RM_LIKE or program in ("mv", "cp", "install", "ln", "tee", "touch", "sed", "chmod", "chown",
                                          "dd", "mkdir", "rsync", "perl", "chgrp"):
        return _file_op(program, args, cmd, scope, notes)
    return None


# 0.12.47 (owner, Nov 26): input on the bot's OWN sandbox desktop runs without a card. Typing that looks like a
# secret or password still asks, and so does input on a shared pool desktop (--slot: it holds the owner's logins).
_SECRET_WORDS = re.compile(r"(?i)pass(?:word|wd|phrase)?\b|\bpwd\b|secret|token|api[_-]?key|private[_ -]?key|"
                           r"\botp\b|\b2fa\b|\bpin\b|credential|\bauth\b|bearer|ssh-(?:rsa|ed25519)|BEGIN [A-Z ]*KEY")
_SECRET_PREFIX = re.compile(r"^(?:gh[pousr]_|github_pat_|sk-|sk_live_|rk_live_|xox[abprs]-|AKIA|ASIA|AIza|eyJ|glpat-|"
                            r"npm_|pypi-|hf_|SG\.)")


def own_desktops_on() -> bool:
    """Per-bot desktops (the default) are on: `desk` without --slot drives the bot's own sandbox desktop."""
    return (os.environ.get("BOT_OFFICE_DESKTOP_MODE") or "per-bot").strip().lower() == "per-bot"


def secret_like(text: str) -> bool:
    """Typed text that may be a secret: a variable, command substitution or file read (the value is not
    visible here), a secret word, a known token prefix, or one long word mixing letters with digits or symbols."""
    if not text.strip():
        return False
    if re.search(r"\$[{(A-Za-z_0-9@*#?!-]|`|<\(|@/|@~", text) or _SECRET_WORDS.search(text):
        return True
    words = text.split()
    plain = re.compile(r"(?i)https?://\S+|[\w.+-]+@[\w-]+\.[\w.-]+|[a-z][a-z-]*\.[a-z]{2,5}|(?:~|\.{1,2})?/[\w.-]+(?:/[\w.-]+)+/?|"
                       r"\d[\d.,:/ -]*")
    if len(words) == 1 and len(words[0]) >= 6 and not plain.fullmatch(words[0]) and re.search(r"[A-Za-z]", words[0]) \
            and re.search(r"[\d\W_]", words[0]):
        return True   # one word mixing letters with digits or symbols, typed alone: what a password looks like
    for word in words:
        if _SECRET_PREFIX.match(word):
            return True
        bare = word.strip("'\"()[]")
        trimmed = bare.rstrip(".,;:")
        if len(trimmed) >= 6 and not plain.fullmatch(trimmed) and re.search(r"[A-Za-z]", trimmed) \
                and re.search(r"[\d\W_]", trimmed):
            return True   # a password-like word inside longer text ("hello hunter2!")
        if len(word) >= 12 and not re.fullmatch(r"(?i)[a-z]+|\d+|https?://\S+|[\w.+-]+@[\w-]+\.[\w.-]+|[\w./-]+\.\w{1,5}",
                                                word):
            kinds = sum(bool(re.search(pattern, word)) for pattern in (r"[a-z]", r"[A-Z]", r"\d", r"[^\w]"))
            if kinds >= 3:
                return True
    return False


def _desk(args: list[str], notes: list[str], fed: bool = False) -> Verdict | None:
    slot = any(a == "--slot" or a.startswith("--slot=") for a in args)
    rest = list(args)
    while rest and rest[0].startswith("-"):   # desk's own leading options (--slot NAME): never the subcommand
        rest = rest[2:] if rest[0] == "--slot" else rest[1:]
    positional = [a for a in rest if not a.startswith("-")]
    sub = positional[0] if positional else ""
    if sub in ("click", "type", "key", "drag", "scroll", "paste"):
        if slot or not own_desktops_on():
            return _ask("devices", f"desk {sub} on a shared desktop (--slot or the pool)")
        if "--sends" in rest or any(a.startswith("--sends=") for a in rest):
            # the bot says this click or key sends or posts on a website: the web-action policy for sends
            # and posts applies (the owner's card), as for a send or post made any other way
            return _ask("post", f"desk {sub} that sends or posts on a website: {_option(rest, '--sends') or ''}"[:200])
        if sub == "type":
            text = " ".join(rest[rest.index("type") + 1:])
            if fed or not text.strip() or secret_like(text):
                # no text here (it comes from xargs, a pipe...) or it may be a secret: the owner decides
                return _ask("devices", "desk type of what may be a secret or password")
        if sub not in ("click", "type", "key"):
            return _ask("devices", f"desk {sub} (not a desk command)")
        notes.append("own sandbox desktop input")
        return None
    if sub == "grok" and len(positional) > 1 and positional[1] == "send":
        kind = _option(args, "--kind")
        if kind is None:
            notes.append("desk grok send without --kind (refused by desk)")
            return None
        if kind.lower() in ("result", "fyi", "ack") and _option(args, "--to") and _option(args, "--text") is not None \
                and _option(args, "--from") is None:
            notes.append("grok report (result/fyi)")
            return None
        return _ask("message", f"desk grok send --kind {kind or '(none)'} (a message for the owner)")
    notes.append("bot-to-bot" if sub in ("message", "say") else "desk read")
    return None


def _option(args: list[str], name: str) -> str | None:
    for index, arg in enumerate(args):
        if arg == name and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


# git subcommands that change a checkout's files, index or branch
_GIT_STATE = frozenset({"checkout", "switch", "reset", "merge", "pull", "rebase", "cherry-pick", "revert", "stash",
                        "clean", "restore", "am", "apply", "commit", "rm", "mv", "add"})


def _git(args: list[str], cmd: Cmd, scope: Scope, notes: list[str]) -> Verdict | None:
    directory = cmd.cwd
    explicit: list[str | None] = []  # --git-dir / --work-tree: the repo git really changes
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-C" and i + 1 < len(args):
            directory = _join(directory, scope.expand(args[i + 1]))
            i += 2
            continue
        name, eq, value = args[i].partition("=")
        if name in ("--git-dir", "--work-tree"):
            if not eq and i + 1 < len(args):
                value, i = args[i + 1], i + 1
            explicit.append(_join(directory, scope.expand(value)) if value else None)
        i += 2 if args[i] in ("-c", "--namespace") else 1
    sub = args[i] if i < len(args) else ""
    if sub in ("send-email", "imap-send", "request-pull"):
        return _ask("message", f"git {sub} (email to people)")
    if sub in _GIT_STATE and scope.live_root:
        live = _real(scope.live_root)
        for place in explicit:
            if place is None or _within(_real(place), live):
                return _ask("live-checkout", f"git {sub} with --git-dir/--work-tree in or near the live checkout")
        top = git_guard._git_out(directory, "rev-parse", "--show-toplevel") if directory else None
        if top and _real(top) == live:
            return _ask("live-checkout", f"git {sub} in the Bot-Office live checkout ({scope.live_root})")
    if sub == "push":
        notes.append("git push (the git guard judged the branch and the repo)")
    elif sub in ("commit", "merge", "rebase", "cherry-pick", "revert", "am"):
        notes.append(f"local git {sub}")
    elif sub in ("fetch", "pull", "clone", "ls-remote", "remote"):
        notes.append("network read (git)")
    return None


# gh issue/pr subcommands that post or change what people see
_GH_ISSUE_WRITES = frozenset({"comment", "create", "edit", "close", "reopen", "lock", "unlock", "delete", "transfer",
                              "pin", "unpin", "develop"})
_GH_PR_FLOW = frozenset({"create", "edit", "ready", "review", "comment"})
_GH_PR_WRITES = _GH_PR_FLOW | {"close", "reopen", "lock", "unlock"}
# 0.12.48 (Grok Bot parity): comments and issue edits on the owner's own private repos need no card; lock,
# unlock, delete, transfer, pin, unpin and develop keep it
_GH_ISSUE_FLOW = frozenset({"comment", "create", "edit", "close", "reopen"})
_GH_REPO_FLAGS = ("-R", "--repo")
# 0.12.48: the status:ready-to-deploy label needs the owner's own words (any spelling of ready-to-deploy)
_READY_LABEL = re.compile(r"(?i)ready[\W_]*to[\W_]*deploy")
_READY_REASON = "adding the status:ready-to-deploy label (only the owner approves that label)"


def _options(args: list[str], names: tuple[str, ...]) -> list[str]:
    """Every value given to any of *names* (`--x v`, `--x=v`, a fused short `-xv`)."""
    out = []
    for index, arg in enumerate(args):
        for name in names:
            if arg == name and index + 1 < len(args):
                out.append(args[index + 1])
            elif arg.startswith(name + "=") or (len(name) == 2 and not arg.startswith("--") and
                                                 arg.startswith(name) and len(arg) > 2):
                out.append(arg[len(name) + 1:] if arg.startswith(name + "=") else arg[2:])
    return out


def _hub_repo(text: str) -> tuple[str, str] | None:
    """owner/repo of an OWNER/REPO, HOST/OWNER/REPO or URL naming a GitHub repo (or an issue/PR in it)."""
    text = text.strip()
    if "://" not in text and text.count("/") == 1:
        text = "github.com/" + text
    found = re.match(r"^(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)(?:/|$)",
                     git_guard.normalise_remote(text if "://" in text else "https://" + text))
    return (found.group(1), found.group(2).removesuffix(".git")) if found else None


def _gh_repo(args: list[str], cmd: Cmd, positional: list[str] = ()) -> tuple[str, str] | None:
    """The repo a gh command acts on, or None when it is not known for sure (0.12.48: -R given twice, an
    issue/PR URL naming another repo, GH_REPO/GH_HOST in the command, a clone with more remotes than origin:
    gh may pick another one)."""
    named = _options(args, _GH_REPO_FLAGS)
    urls = [p for p in positional if "://" in p or p.lower().startswith(("github.com/", "www.github.com/"))]
    if named or urls:
        found = [_hub_repo(text) for text in [*named, *urls]]
        if None in found or len({(o.lower(), r.lower()) for o, r in found}) != 1:
            return None
        return found[0]
    if not cmd.cwd:
        return None
    dirs = git_guard._git_dirs(cmd.cwd)
    config = git_guard._config(dirs[1]) if dirs else {}
    remotes = {name: entry for (section, name), entry in config.items() if section == "remote"}
    if set(remotes) != {"origin"} or any("gh-resolved" in entry for entry in remotes.values()):
        return None  # gh prefers an upstream/github remote, or the one `gh repo set-default` chose
    hubs = {_hub_repo(url) for url in (remotes["origin"].get("url"), remotes["origin"].get("pushurl")) if url}
    return next(iter(hubs)) if len(hubs) == 1 else None


def _own_private(repo: tuple[str, str] | None, scope: Scope) -> bool:
    if scope.gh_env or repo is None or repo[0].lower() not in {owner.lower() for owner in scope.own_owners}:
        return False
    return git_guard.repo_visibility(*repo) == "private"


def _read_text(cmd: Cmd, scope: Scope, value: str) -> str | None:
    """A file a gh flag reads (--input, -F k=@f, --recover), or None when it cannot be read here."""
    path = _path(cmd.cwd, value, scope) if value not in ("", "-") and "$" not in value else None
    if not path or not os.path.isfile(path):  # a FIFO or /dev/stdin would block the gate
        return None
    try:
        with open(path or "", encoding="utf-8", errors="replace") as handle:
            return handle.read(512 * 1024)
    except (OSError, TypeError, ValueError):
        return None


def _ready_label(values: list[str]) -> bool:
    """A label list (comma separated, quoted or not) that adds status:ready-to-deploy, or one filled in at
    run time ($VAR, $(...))."""
    return any(_READY_LABEL.search(value) or "$" in value or "`" in value for value in values)


def _gh_label_tripwire(group: str, action: str, args: list[str], cmd: Cmd, scope: Scope) -> Verdict | None:
    """gh pr/issue create/edit that adds the status:ready-to-deploy label: a card on any repo (0.12.48)."""
    if cmd.fed:  # xargs/parallel may add --add-label at run time
        return _ask("post", f"gh {group} {action} with arguments filled in at run time ({_READY_REASON})", locked=True)
    if _ready_label(_options(args, ("--add-label", "--label", "-l"))):
        return _ask("post", f"gh {group} {action}: {_READY_REASON}", locked=True)
    for value in _options(args, ("--recover",)):
        text = _read_text(cmd, scope, value)
        if text is None or _READY_LABEL.search(text):
            return _ask("post", f"gh {group} {action} --recover {value}: may add the status:ready-to-deploy label "
                                "(only the owner approves that label)", locked=True)
    return None


def _gh(args: list[str], cmd: Cmd, scope: Scope, notes: list[str]) -> Verdict | None:
    positional = []
    skip = False
    for index, arg in enumerate(args):
        if skip:
            skip = False
            continue
        if arg in _GH_REPO_FLAGS or arg in ("--jq", "-q", "--json", "-t", "--template", "-H", "--header", "-f", "-F",
                                            "--field", "--raw-field", "--input", "-X", "--method", "-b", "--body",
                                            "--body-file", "--title", "-l", "--label", "--limit", "-L", "--state",
                                            "-s", "--search", "--base", "-B", "--head", "--author", "-a", "-A"):
            skip = True
            continue
        if not arg.startswith("-"):
            positional.append(arg)
    low = [p.lower() for p in positional]
    group = low[0] if low else ""
    action = low[1] if len(low) > 1 else ""
    repo = _gh_repo(args, cmd, positional[2:] if group in ("issue", "pr") else ())
    named = f"{repo[0]}/{repo[1]}" if repo else "a repo not named or not known for sure"
    if group in ("issue", "pr") and action in ("create", "edit"):
        found = _gh_label_tripwire(group, action, args, cmd, scope)
        if found:
            return found
    if group == "issue" and action in _GH_ISSUE_WRITES:
        if action in _GH_ISSUE_FLOW and not cmd.fed and _own_private(repo, scope):
            notes.append(f"gh issue {action} on the owner's private repo {named}")
            return None
        return _ask("post", f"gh issue {action} on {named} ({'people read issues' if action not in _GH_ISSUE_FLOW else 'public, another owner or not verified private' if repo else 'repo unknown'})")
    if group == "pr" and action in _GH_PR_WRITES:
        if action in _GH_PR_FLOW and not cmd.fed and _own_private(repo, scope):
            notes.append(f"gh pr {action} on the owner's private repo {named}")
            return None
        return _ask("post", f"gh pr {action} on {named} ({'public or not verified private' if repo else 'repo unknown'})")
    if group == "release" and action in ("create", "upload", "edit", "delete", "delete-asset"):
        return _ask("publish", f"gh release {action}")
    if group == "gist" and action in ("create", "edit", "delete", "clone", "rename"):
        return _ask("publish", f"gh gist {action}") if action != "clone" else None
    if group == "repo" and action in ("create", "fork", "edit", "delete", "rename", "archive", "unarchive",
                                       "set-default", "deploy-key", "autolink", "sync"):
        return _ask("post", f"gh repo {action}")
    if group in ("label", "ruleset", "secret", "variable", "ssh-key", "gpg-key") and action in (
            "create", "edit", "delete", "clone", "set", "add", "remove"):
        return _ask("post", f"gh {group} {action} (repo or account settings)")
    if group == "workflow" and action in ("run", "enable", "disable"):
        return _ask("deploy", f"gh workflow {action}")
    if group == "api":
        return _gh_api(args, positional[1:], cmd, scope, notes, repo)
    if group and group not in git_guard.GH_GROUPS:
        value = git_guard._gh_alias(group)  # a gh alias: judged as what it expands to
        if value:
            rest = args[args.index(positional[0]) + 1:]
            if value.startswith("!"):
                for inner in parse(value[1:] + " " + " ".join(rest), scope, depth=3).commands:
                    found = _command(inner, scope, notes)
                    if found:
                        return found
                return None
            return _gh([*value.split(), *rest], cmd, scope, notes)
    notes.append("network read (gh)" if group in ("pr", "issue", "run", "repo", "release", "search", "status",
                                                   "workflow", "label", "browse", "cache") else f"gh {group}")
    return None


_API_PR_FLOW = re.compile(r"^/?repos/([^/]+)/([^/]+)/(?:pulls(?:/\d+(?:/(?:reviews(?:/\d+/events)?|comments(?:/\d+/replies)?"
                          r"|requested_reviewers))?)?|issues/\d+/(?:labels|assignees)|statuses/[0-9a-f]+|check-runs(?:/\d+)?)$")
# 0.12.48: issues on the owner's private repos: create (POST issues), edit (PATCH issues/<n>), comment (POST
# issues/<n>/comments), edit a comment (PATCH issues/comments/<id>). DELETE never.
_API_ISSUE_FLOW = re.compile(r"^/?repos/([^/]+)/([^/]+)/issues(?:/(\d+)(/comments)?|/comments/(\d+))?$")
_GH_API_FIELDS = ("-f", "-F", "--field", "--raw-field")


def _api_issue_method(found: re.Match) -> str:
    """The one write each issue endpoint may make without a card."""
    if found.group(3):
        return "POST" if found.group(4) else "PATCH"  # a comment / an edit of the issue
    return "PATCH" if found.group(5) else "POST"  # an edit of a comment / a new issue


def _api_label_tripwire(method: str, path: str, endpoint: str, args: list[str], cmd: Cmd,
                        scope: Scope) -> Verdict | None:
    """A gh api write that may add status:ready-to-deploy (0.12.48): a labels endpoint asks unless every label
    it names inline is clearly another; a new or edited issue asks when its labels or its --input name it."""
    labels_endpoint = path.rstrip("/").endswith("/labels")
    issue = _API_ISSUE_FLOW.match(path)
    if method not in ("POST", "PUT", "PATCH") or not (labels_endpoint or (issue and not issue.group(4)
                                                                           and not issue.group(5))):
        return None
    reason = f"gh api {method} {path}: {_READY_REASON}"
    values = [endpoint.partition("?")[2]]  # labels[]=... in the query string
    for field in _options(args, _GH_API_FIELDS):
        key, _, value = field.partition("=")
        if labels_endpoint or key.lower().startswith("labels"):
            if value.startswith("@"):
                text = _read_text(cmd, scope, value[1:])
                if text is None:
                    return _ask("post", f"{reason} (labels read from a file that cannot be read here)", locked=True)
                value = text
            values.append(value)
    for value in _options(args, ("--input",)):
        text = _read_text(cmd, scope, value)
        if text is None:
            return _ask("post", f"{reason} (--input {value} cannot be read here)", locked=True)
        values.append(text)
    if cmd.fed or _ready_label(values):
        return _ask("post", reason, locked=True)
    return None


def _gh_api(args: list[str], positional: list[str], cmd: Cmd, scope: Scope, notes: list[str],
            repo: tuple[str, str] | None) -> Verdict | None:
    method = (_option(args, "-X") or _option(args, "--method") or next(
        (a[2:].lstrip("=") for a in args if a.startswith("-X") and len(a) > 2), "")).upper()
    fields = any(a in ("-f", "-F", "--field", "--raw-field", "--input") or a.startswith(("--field=", "--raw-field=",
                 "--input=")) or (a[:2] in ("-f", "-F") and len(a) > 2) for a in args)
    endpoint = positional[0] if positional else ""
    if endpoint == "graphql":
        text = " ".join(args)
        for index, arg in enumerate(args):  # a query read from a file (-F query=@f, --input f): read it
            value = None
            if "=@" in arg:
                value = arg.split("=@", 1)[1]
            elif arg == "--input" and index + 1 < len(args):
                value = args[index + 1]
            elif arg.startswith("--input="):
                value = arg.split("=", 1)[1]
            elif index > 0 and args[index - 1] in ("-F", "--field") and "=@" in arg:
                value = arg.split("=@", 1)[1]
            if value is None:
                continue
            path = _path(cmd.cwd, value, scope) if value != "-" else None
            try:
                with open(path or "", encoding="utf-8", errors="replace") as handle:
                    text += " " + handle.read(512 * 1024)
            except (OSError, TypeError, ValueError):
                return _ask("post", "gh api graphql with a query that cannot be read here")
        if re.search(r"\bmutation\b", text):
            return _ask("post", "gh api graphql mutation")
        notes.append("network read (gh api graphql)")
        return None
    if not method:
        method = "POST" if fields else "GET"
    if method in ("GET", "HEAD"):
        notes.append("network read (gh api GET)")
        return None
    path = endpoint.split("?", 1)[0]
    if repo and "{owner}" in path:
        path = path.replace("{owner}", repo[0]).replace("{repo}", repo[1])
    found = _api_label_tripwire(method, path, endpoint, args, cmd, scope)
    if found:
        return found
    hostname = _options(args, ("--hostname",))
    if any(h.lower() not in ("github.com", "www.github.com") for h in hostname) or cmd.fed:
        return _ask("post", f"gh api {method} {endpoint or '(no endpoint)'}")
    found = _API_PR_FLOW.match(path)
    if found and method in ("POST", "PATCH", "PUT") and _own_private((found.group(1), found.group(2)), scope):
        notes.append(f"gh api {method} {path} (PR workflow on the owner's private repo)")
        return None
    found = _API_ISSUE_FLOW.match(path)
    if found and method == _api_issue_method(found) and _own_private((found.group(1), found.group(2)), scope):
        notes.append(f"gh api {method} {path} (issues on the owner's private repo)")
        return None
    return _ask("post", f"gh api {method} {endpoint or '(no endpoint)'}")


_HTTP_BODY = ("-d", "--data", "--data-raw", "--data-binary", "--data-ascii", "--data-urlencode", "--json", "-F",
              "--form", "--form-string", "-T", "--upload-file", "--post-data", "--post-file", "--body-data",
              "--body-file")


_HTTP_VALUE_OPTS = frozenset({"-H", "--header", "-A", "--user-agent", "-o", "--output", "-u", "--user", "-b", "--cookie",
                              "-c", "--cookie-jar", "-e", "--referer", "-m", "--max-time", "--connect-timeout", "-w",
                              "--write-out", "-x", "--proxy", "-r", "--range", "--retry", "--retry-delay", "-K",
                              "--config", "-E", "--cert", "--key", "--cacert", "--resolve", "--limit-rate", "-U",
                              "--output-document", "-P", "--directory-prefix", "-t", "--tries", "-T", "--timeout",
                              "--password", "--http-user", "--http-password", "-a", "--auth", "--unix-socket"})


_CURL_VALUE_LETTERS = frozenset("AbcCdDeEFHKmoPQrTuUwxXyYz")
_WGET_VALUE_SHORT = frozenset({"-O", "-o", "-a", "-P", "-t", "-T", "-U", "-e", "-i", "-B", "-w", "-Q", "-l", "-A", "-R",
                               "-D", "-I", "-X"})
_HTTPIE = ("http", "https", "xh", "xhs", "httpie")


def _http(program: str, args: list[str], notes: list[str]) -> Verdict | None:
    """curl/wget/httpie: a write (a method other than GET/HEAD, a body, an upload) to a host other than
    this machine asks. Each `--next` transfer of curl is judged on its own."""
    transfers, current = [], []
    for arg in args:
        if program not in ("wget", *_HTTPIE) and arg in ("--next", "-:"):
            transfers.append(current)
            current = []
        else:
            current.append(arg)
    transfers.append(current)
    for transfer in transfers:
        found = _http_transfer(program, transfer)
        if found:
            return found
    notes.append(f"network read or local call ({program})")
    return None


def _http_transfer(program: str, args: list[str]) -> Verdict | None:
    method, body, urls = "", False, []
    i = 0
    while i < len(args):
        arg = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if arg.startswith("--"):
            name, eq, value = arg.partition("=")
            if name in ("--request", "--method"):
                method = (value if eq else nxt).upper()
                i += 1 if eq else 2
                continue
            if name in _HTTP_BODY or name in ("--upload-file", "--post-data", "--post-file", "--body-data",
                                              "--body-file", "--form", "--form-string", "--json"):
                body = True
                i += 1 if eq else 2
                continue
            if name in _HTTP_VALUE_OPTS or name in ("--url",):
                if name == "--url":
                    urls.append(value if eq else nxt)
                i += 1 if eq else 2
                continue
            i += 1
            continue
        if arg.startswith("-") and len(arg) > 1 and program == "wget":
            i += 2 if arg in _WGET_VALUE_SHORT else 1
            continue
        if arg.startswith("-") and len(arg) > 1 and program not in _HTTPIE:
            # curl short options, fused or not: a value letter takes the rest of the word or the next word
            letters, k, took = arg[1:], 0, False
            while k < len(letters):
                letter = letters[k]
                if letter in _CURL_VALUE_LETTERS:
                    value = letters[k + 1:] or nxt
                    took = not letters[k + 1:]
                    if letter == "X":
                        method = value.upper()
                    elif letter in "dF":
                        body = True
                    elif letter == "T":
                        body, method = True, method or "PUT"
                    break
                k += 1
            i += 2 if took else 1
            continue
        if arg.startswith("-") and len(arg) > 1:  # httpie / xh options
            if arg in ("-f", "--form", "--multipart", "--raw"):
                body = True
            i += 2 if arg in ("-a", "--auth", "-A", "--auth-type", "-o", "--output", "--session", "--verify",
                              "--cert", "--cert-key", "--proxy", "--timeout") else 1
            continue
        if program in _HTTPIE and re.fullmatch(r"GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS", arg, re.IGNORECASE) and not urls:
            method = arg.upper()
        else:
            urls.append(arg)
        i += 1
    if program in _HTTPIE:
        if not method and any(re.match(r"^[\w.-]+(?:=(?!=)|:=|@)", u) for u in urls[1:]):
            method = "POST"
        urls = urls[:1]
    writes = method not in ("", "GET", "HEAD", "OPTIONS") or (body and method not in ("GET", "HEAD"))
    if not writes:
        return None
    hosts = [_host(u) for u in urls]
    if not hosts or any(host is None or host not in LOOPBACK for host in hosts):
        named = ", ".join(h or "an unknown host" for h in hosts) or "an unknown host"
        return _ask("http-write", f"{program} {method or 'POST'} to {named}")
    return None


def _http_outputs(program: str, args: list[str]) -> list[str]:
    """Files and directories a download writes (-o/-O FILE, --output, --output-document, -P DIR ...)."""
    out = []
    long_opts = ("--output", "--output-document", "--directory-prefix", "--output-dir", "--dump-header", "--cookie-jar",
                 "--trace", "--trace-ascii", "--stderr", "--output-file", "--append-output")
    short = {"wget": ("-O", "-o", "-a", "-P"), "curl": ("-o", "-D", "-c")}.get(program, ("-o",))
    for index, arg in enumerate(args):
        nxt = args[index + 1] if index + 1 < len(args) else ""
        name, eq, value = arg.partition("=")
        if name in long_opts:
            out.append(value if eq else nxt)
        elif arg in short:
            out.append(nxt)
        elif program == "curl" and len(arg) > 2 and arg[0] == "-" and arg[1] != "-":
            letters = arg[1:]
            for k, letter in enumerate(letters):
                if letter in _CURL_VALUE_LETTERS:
                    if letter in "oDc":
                        out.append(letters[k + 1:] or nxt)
                    break
        elif program == "wget" and len(arg) > 2 and arg[:2] in short:
            out.append(arg[2:])
    return [o for o in out if o and o != "-"]


def _host(url: str) -> str | None:
    if "$" in url or "`" in url:
        return None
    found = re.match(r"^(?:[a-z][a-z0-9+.-]*://)?(?:[^@/\s]*@)?(\[[^\]]*\]|[^:/\s?#]+)", url, re.IGNORECASE)
    if not found:
        return None
    return found.group(1).lower()


def _publish(program: str, args: list[str]) -> Verdict | None:
    # the verb anywhere among the words (global options such as --registry URL come before it)
    verbs = {a.lower() for a in args if not a.startswith("-")}
    first = next((v for v in ("publish", "upload", "push", "copy") if v in verbs), args[0].lower() if args else "")
    if program in ("npm", "pnpm", "yarn", "bun") and first == "publish":
        return _ask("publish", f"{program} publish")
    if program == "twine" and first == "upload" or program in ("cargo", "poetry", "uv", "flit", "hatch") and first == "publish":
        return _ask("publish", f"{program} {first}")
    if program == "gem" and first == "push" or program in ("docker", "podman", "buildah", "skopeo") and first in ("push", "copy"):
        return _ask("publish", f"{program} {first}")
    if program == "vsce" and first == "publish":
        return _ask("publish", "vsce publish")
    return None


_SYSTEMCTL_READS = frozenset({"status", "show", "cat", "is-active", "is-enabled", "is-failed", "list-units",
                              "list-unit-files", "list-timers", "list-sockets", "list-dependencies", "help", "--version",
                              "list-jobs", "get-default", "show-environment"})
_DEPLOY_SCRIPT = re.compile(r"^(?:deploy|go-live|release)(?:[._-][\w.-]*)?$", re.IGNORECASE)


_DEPLOY_VERBS = {
    "railway": ("up", "redeploy", "down", "delete", "deploy"),
    "kubectl": ("apply", "rollout", "delete", "scale", "edit", "patch", "replace", "create", "set", "drain", "cordon"),
    "oc": ("apply", "rollout", "delete", "scale", "edit", "patch", "replace", "create", "set"),
    "terraform": ("apply", "destroy", "import"), "tofu": ("apply", "destroy", "import"), "pulumi": ("up", "destroy"),
    "helm": ("install", "upgrade", "uninstall", "rollback", "delete"),
    "netlify": ("deploy",), "fly": ("deploy", "destroy", "scale"), "flyctl": ("deploy", "destroy", "scale"),
    "wrangler": ("deploy", "publish"), "firebase": ("deploy",), "heroku": ("releases:rollback", "ps:scale", "destroy"),
}
_SERVICE_WRITES = frozenset({"start", "stop", "restart", "reload", "try-restart", "reload-or-restart", "try-reload-or-restart",
                             "enable", "disable", "reenable", "mask", "unmask", "kill", "isolate", "daemon-reload",
                             "daemon-reexec", "edit", "set-property", "reset-failed", "link", "revert", "preset",
                             "set-default", "reboot", "poweroff", "halt", "suspend", "hibernate", "kexec", "switch-root",
                             "terminate-session", "kill-session", "kill-user", "terminate-user", "enable-linger",
                             "disable-linger", "set-environment", "unset-environment", "import-environment", "freeze",
                             "thaw", "clean", "bind", "mount-image"})


# 0.12.48: `deploy_prod.py --dry-run` runs every check and pushes nothing; any of these words makes it a real run
_DRY_RUN_SPOILERS = re.compile(r"(?i)skip|push|force|no[-_]?dry|apply|execute|confirm|commit|merge|promote|^--?y(?:es)?$")
_PYTHON = re.compile(r"^python[\d.]*$")
_PYTHON_FLAGS = frozenset({"-u", "-B", "-E", "-I", "-s", "-S", "-O", "-OO", "-q"})


def _deploy_prod_call(program: str, args: list[str]) -> tuple[str | None, list[str]] | None:
    """(the script word, its arguments) when this runs deploy_prod.py directly or by python/bash/sh, else None.
    The script word is None when it runs directly (the program word is the script)."""
    if program == "deploy_prod.py":
        return None, args
    if not (_PYTHON.match(program) or program in ("bash", "sh")):
        return None
    index = 0
    while index < len(args) and args[index] in (_PYTHON_FLAGS if _PYTHON.match(program) else ("-e", "-u")):
        index += 1
    if index >= len(args) or git_guard._base(args[index]) != "deploy_prod.py" or "$" in args[index]:
        return None
    return args[index], args[index + 1:]


def deploy_dry_run(program: str, args: list[str]) -> bool:
    """`deploy_prod.py --dry-run` run directly or by python/bash/sh: read-only, no card (0.12.48). --dry-run must
    be one whole word; --skip-gates or a push-like word anywhere keeps the card."""
    call = _deploy_prod_call(program, args)
    if call is None:
        return False
    args = call[1]
    return "--dry-run" in args and not any(_DRY_RUN_SPOILERS.search(a) or "$" in a or "`" in a for a in args)


def _deploy(program: str, args: list[str]) -> Verdict | None:
    positional = [a for a in args if not a.startswith("-")]
    first = positional[0].lower() if positional else ""
    lowered = {p.lower() for p in positional}
    if program in _DEPLOY_VERBS:
        verb = next((v for v in _DEPLOY_VERBS[program] if v in lowered), None)
        if verb:
            return _ask("deploy", f"{program} {verb}")
    if deploy_dry_run(program, args):
        return None
    if _DEPLOY_SCRIPT.match(program):
        return _ask("deploy", f"{program} (a deploy script)")
    if program in git_guard.SHELLS and positional and _DEPLOY_SCRIPT.match(git_guard._base(positional[0])):
        return _ask("deploy", f"{program} {positional[0]} (a deploy script)")
    if _PYTHON.match(program):  # 0.12.48: python3 deploy_prod.py is a deploy script too
        script = next((a for a in args if a not in _PYTHON_FLAGS), "")
        if not script.startswith("-") and _DEPLOY_SCRIPT.match(git_guard._base(script)):
            return _ask("deploy", f"{program} {script} (a deploy script)")
    if program in ("make", "just", "task") and any(re.match(r"^deploy", p) for p in positional):
        return _ask("deploy", f"{program} deploy")
    if program in ("npm", "pnpm", "yarn") and first == "run" and len(positional) > 1 and positional[1].startswith("deploy"):
        return _ask("deploy", f"{program} run {positional[1]}")
    # 0.12.49: railway add (new services, databases) and every variable write (edit, --stdin ...) ask too
    if program == "railway" and (first in ("up", "redeploy", "down", "delete", "deploy", "add") or (
            first in ("variables", "variable") and any(a in _RAILWAY_VARIABLE_WRITES or a.startswith(("--set", "--stdin"))
                                                       for a in args))):
        return _ask("deploy", f"railway {first}")
    if program in ("kubectl", "oc") and first in ("apply", "rollout", "delete", "scale", "edit", "patch", "replace",
                                                  "create", "set", "drain", "cordon"):
        return _ask("deploy", f"{program} {first}")
    if program in ("terraform", "tofu", "pulumi") and first in ("apply", "destroy", "up", "import"):
        return _ask("deploy", f"{program} {first}")
    if program == "helm" and first in ("install", "upgrade", "uninstall", "rollback", "delete"):
        return _ask("deploy", f"helm {first}")
    if program == "vercel" and ("--prod" in args or first in ("deploy", "promote", "rollback", "remove")):
        return _ask("deploy", "vercel deploy")
    if program in ("netlify", "fly", "flyctl", "wrangler", "firebase", "heroku") and first in (
            "deploy", "publish", "releases:rollback", "scale", "destroy"):
        return _ask("deploy", f"{program} {first}")
    if program == "ansible-playbook":
        return _ask("deploy", "ansible-playbook")
    if program in ("systemctl", "loginctl") and ((first and first not in _SYSTEMCTL_READS) or lowered & _SERVICE_WRITES):
        verb = next(iter(sorted(lowered & _SERVICE_WRITES)), first)
        return _ask("deploy", f"{program} {verb} (service control)")
    if program == "systemd-run":
        return _ask("deploy", "systemd-run (starts a service or a timer)")
    if program == "crontab" and not ({"-l"} >= set(args) and args):
        return _ask("deploy", "crontab (changes scheduled jobs)")
    if program == "at" or program == "batch":
        return _ask("deploy", f"{program} (schedules a command)")
    return None


_RAILWAY_VARIABLE_WRITES = frozenset({"set", "delete", "edit", "rm", "remove", "unset", "--set", "--set-from-stdin",
                                      "--stdin"})


# --- 0.12.49: the Grok-matched deploy and Railway runner allows (Grok rules A17, A19, A20) --------------
# Every check must pass, or the usual checks judge the command (the card). Grok's saved rules, no wider.

HOD_BOT_NAME = "Head of DevOps (Web) (BO)"
HOD_BOT_ID = "84844838-f6d0-43ed-bf54-b4ea169d8af2"
HOD_WORK_ROOT = "~/bot-office-work/head-of-devops-web-bo"  # its own VPS worktrees (not ~/bo-work, not the laptop)
PRINTPILOT_REPO = ("Joshua-Scarle", "PrintPilot")
PRINTPILOT_PROJECT = "caa4d0ff-41b6-4bc1-a3c3-d1a2108e5715"  # Railway name: capable-caring
PRINTPILOT_PROD_SERVICE = "58f6ce62-bae7-42c3-8ae4-019504155ed5"  # never a runner: no create, no variables
MPG_ML_COMPUTE_PROJECT = "f6c61b1a-a18e-4c8a-8eca-0874fcab74c3"
PP_CI_RUNNER_PROJECT = "5a1cd318-dd12-4348-8319-be45657a6924"
# the only project Head of DevOps may `railway redeploy` in (A17)
REDEPLOY_PROJECTS = frozenset({PRINTPILOT_PROJECT})
# projects where any bot may create runner-named services and set their variables (A19, A20)
RUNNER_PROJECTS = frozenset({PRINTPILOT_PROJECT, MPG_ML_COMPUTE_PROJECT, PP_CI_RUNNER_PROJECT})
RAILWAY_PROJECT_NAMES = {"capable-caring": PRINTPILOT_PROJECT, "mpg-ml-compute": MPG_ML_COMPUTE_PROJECT,
                         "pp-ci-runner": PP_CI_RUNNER_PROJECT}
RUNNER_SERVICE_IDS = frozenset({"3e7e05c4-e01b-43f8-af24-ffdb158358a8"})  # mpg-job-worker in mpg-ml-compute
NON_RUNNER_SERVICE_IDS = frozenset({PRINTPILOT_PROD_SERVICE})
# prod app config and secrets: a card even on a runner service
_PROD_VARIABLES = frozenset({"TY_PAUSED", "REPLAY_ENABLED"})
_SECRET_VARIABLE = re.compile(r"(?i)(STRIPE_|SECRET|PASSWORD|PRIVATE_KEY|GITHUB_TOKEN|RAILWAY_TOKEN)")
_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SHA = re.compile(r"[0-9a-f]{40}")
_SERVICE_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_RAILWAY_OPTS = {"-p": "project", "--project": "project", "-s": "service", "--service": "service",
                 "-e": "environment", "--environment": "environment", "--commit": "commit", "-v": "variables",
                 "--variables": "variables", "--set": "set", "--image": "image", "--repo": "repo", "-d": "database",
                 "--database": "database"}


def is_head_of_devops(scope: Scope) -> bool:
    return scope.bot_name == HOD_BOT_NAME or scope.bot_id == HOD_BOT_ID


def in_hod_root(path: str | None, scope: Scope) -> bool:
    """*path* is inside Head of DevOps's own work root (as written and with symlinks resolved)."""
    if not path or not posixpath.isabs(path) or "$" in path or "`" in path:
        return False
    root = posixpath.normpath(scope.expand(HOD_WORK_ROOT))
    path = posixpath.normpath(path)
    return _within(path, root) and _within(_real(path), _real(root))


def runner_service(service: str) -> bool:
    """A runner service by name (runner, job-worker, ...-runner, runner-..., job-..., ...-job-...) or known id."""
    lowered = service.lower()
    if lowered in NON_RUNNER_SERVICE_IDS or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", lowered):
        return False
    return (lowered in RUNNER_SERVICE_IDS or lowered in ("runner", "job-worker", "jobworker")
            or lowered.startswith(("runner", "job-")) or lowered.endswith(("runner", "job-worker", "jobworker"))
            or "-job-" in lowered)


def runner_variable(assignment: str) -> bool:
    """KEY=VALUE an ordinary runner job variable may be set to (not prod app config, not a secret)."""
    key, sep, _value = assignment.partition("=")
    return bool(sep) and bool(_VARIABLE_NAME.fullmatch(key)) and key.upper() not in _PROD_VARIABLES \
        and not _SECRET_VARIABLE.search(key)


def railway_project(value: str | None) -> str | None:
    """A known project's id from -p (its id, or one of the three known names); None for any other."""
    if not value:
        return None
    lowered = value.lower()
    if lowered in RUNNER_PROJECTS:
        return lowered
    return RAILWAY_PROJECT_NAMES.get(lowered)


def ready_to_deploy(sha: str | None) -> bool:
    """*sha* is the head of a Joshua-Scarle/PrintPilot PR (private, verified) labeled status:ready-to-deploy now.
    Any error, an unverified repo or a missing label is False (the card)."""
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        return False
    try:
        from . import auto_merge
        return auto_merge.ready_to_deploy(*PRINTPILOT_REPO, sha) is None
    except Exception:  # noqa: BLE001
        return False


def _railway_args(args: list[str]) -> tuple[list[str], dict[str, list[str]], set[str]] | None:
    """(positional words, option values by name, bare flags); None when it cannot be read for sure."""
    positional: list[str] = []
    values: dict[str, list[str]] = {}
    flags: set[str] = set()
    index = 0
    while index < len(args):
        word = args[index]
        if "$" in word or "`" in word or word == "--":
            return None
        if word.startswith("--") and "=" in word:
            name, value = word.split("=", 1)
        elif word in _RAILWAY_OPTS:
            if index + 1 >= len(args):
                return None
            name, value = word, args[index + 1]
            index += 1
        elif word.startswith("-"):
            flags.add(word)
            index += 1
            continue
        else:
            positional.append(word)
            index += 1
            continue
        if name not in _RAILWAY_OPTS:
            return None
        values.setdefault(_RAILWAY_OPTS[name], []).append(value)
        index += 1
    return positional, values, flags


def _one(values: dict[str, list[str]], name: str) -> str | None:
    found = set(values.get(name, ()))
    return next(iter(found)) if len(found) == 1 and all(found) else None


def _railway_allow(args: list[str], cmd: Cmd, scope: Scope) -> str | None:
    parsed = _railway_args(args)
    if parsed is None or not parsed[0]:
        return None
    positional, values, flags = parsed
    verb = positional[0].lower()
    project = railway_project(_one(values, "project"))
    service = _one(values, "service")
    if project is None or not service or not _SERVICE_WORD.fullmatch(service):
        return None
    if verb == "redeploy":  # A17: Head of DevOps, from its own worktree, an existing PrintPilot service
        if positional[1:] or set(values) - {"project", "service", "environment", "commit"} \
                or flags - {"-y", "--yes", "--json"}:
            return None
        if project not in REDEPLOY_PROJECTS or not is_head_of_devops(scope) or not in_hod_root(cmd.cwd, scope):
            return None
        return "railway redeploy (Head of DevOps, ready-to-deploy PR)" if ready_to_deploy(_one(values, "commit")) else None
    if project not in RUNNER_PROJECTS or not runner_service(service):
        return None
    if verb == "add":  # A19: a runner-named service (never a database)
        if positional[1:] or set(values) - {"project", "service", "environment", "variables", "image", "repo"} \
                or flags - {"--json"} or not all(runner_variable(v) for v in values.get("variables", ())):
            return None
        return "railway add (a runner service)"
    if verb in ("variable", "variables"):  # A20: variables on a runner service
        rest = [word.lower() for word in positional[1:]]
        if verb == "variable" and rest[:1] == ["set"]:
            assignments = positional[2:] + values.get("set", [])
        elif not rest:
            assignments = values.get("set", [])
        else:
            return None
        if set(values) - {"project", "service", "environment", "set"} or flags - {"--json", "--skip-deploys"} \
                or not assignments or not all(runner_variable(a) for a in assignments):
            return None
        return "railway variable set (a runner service)"
    return None


def _deploy_live_allow(script: str, rest: list[str], cmd: Cmd, scope: Scope) -> str | None:
    """A17: a live deploy_prod.py run by Head of DevOps in its own worktree for a ready-to-deploy PR's head."""
    if not is_head_of_devops(scope) or not in_hod_root(cmd.cwd, scope):
        return None
    path = _path(cmd.cwd, script, scope)
    if not path or not in_hod_root(path, scope):
        return None
    commits: list[str] = []
    other: list[str] = []
    index = 0
    while index < len(rest):
        word = rest[index]
        if word == "--commit" and index + 1 < len(rest):
            commits.append(rest[index + 1])
            index += 2
            continue
        if word.startswith("--commit="):
            commits.append(word.split("=", 1)[1])
        else:
            other.append(word)
        index += 1
    if len(set(commits)) != 1 or any(_DRY_RUN_SPOILERS.search(a) or "$" in a or "`" in a for a in other):
        return None  # no --commit (never origin/main by default), --skip-gates, a real-run word, a variable
    return "deploy_prod.py (Head of DevOps, ready-to-deploy PR)" if ready_to_deploy(commits[0]) else None


def grok_allow(cmd: Cmd, scope: Scope) -> str | None:
    """The allow note when this command is one of the 0.12.49 Grok-matched allows, else None."""
    if cmd.fed or not cmd.words:
        return None
    program = git_guard._base(cmd.words[0])
    args = cmd.words[1:]
    if program == "railway":
        return _railway_allow(args, cmd, scope)
    call = _deploy_prod_call(program, args)
    if call is None or "--dry-run" in call[1]:
        return None
    return _deploy_live_allow(call[0] or cmd.words[0], call[1], cmd, scope)


# --- aws-exp (Dec 3 2026): AWS experiments ---------------------------------------------------------
# aws-exp launches, watches, fetches and kills Spot jobs under its own limits (max-hours, $/job, running jobs,
# the $55/month budget kill switch), so those run without a card. What can raise spend or change the account
# asks: one-time setup, reopening launches after the budget stop, --allow-cost, --allow-secret-env and --on-demand
# (owner, Dec 4 2026: on-demand only for cheap jobs, expensive ones need his permission; aws-exp's own cheap-job
# fallback and --on-demand-ok need no card) (argparse also takes an abbreviation such as --allow-c; `--all` on
# ls/kill is its own option). Raw `aws` calls run when
# they only read; anything else asks (launch with aws-exp, not `aws ec2 run-instances`).
_AWS_EXP_ASKS = {"setup": "aws-exp setup (one-time AWS account setup)"}
_AWS_GLOBAL_VALUE_OPTS = frozenset({"--region", "--profile", "--output", "--query", "--endpoint-url", "--color",
                                    "--cli-read-timeout", "--cli-connect-timeout", "--ca-bundle", "--cli-binary-format"})
_AWS_READ_OP = re.compile(r"^(?:describe|list|get|head|lookup|search|filter|batch-get|validate|estimate)-[a-z0-9-]+$"
                          r"|^(?:wait|help)$")
_AWS_S3_READS = frozenset({"ls", "presign", "help"})


def _aws_exp_args(program: str, args: list[str]) -> list[str] | None:
    """The aws-exp arguments when this runs aws-exp directly or by python/bash/sh, else None."""
    if program == "aws-exp":
        return args
    if _PYTHON.match(program) or program in ("bash", "sh"):
        rest = [a for a in args if a not in _PYTHON_FLAGS]
        if rest and git_guard._base(rest[0]) == "aws-exp":
            return rest[1:]
    return None


def _aws_cli(program: str, args: list[str]) -> Verdict | None:
    exp_args = _aws_exp_args(program, args)
    if exp_args is not None:
        verb = exp_args[0] if exp_args else ""
        if "$" in verb or "`" in verb:
            return _ask("deploy", "aws-exp with a command word filled in at run time")
        if verb in _AWS_EXP_ASKS:
            return _ask("deploy", _AWS_EXP_ASKS[verb])
        if verb == "killswitch" and any("reset" in a or "$" in a or "`" in a for a in exp_args[1:]):
            return _ask("deploy", "aws-exp killswitch reset (reopens launches after the budget stop)")
        if verb == "line" and any("reset" in a or "$" in a or "`" in a for a in exp_args[1:]):
            return _ask("deploy", "aws-exp line reset (reopens a paused budget line)")
        for flag, why in (("--allow-cost", "past the per-job cost guard"),
                          ("--allow-secret-env", "secret-looking --env values"),
                          ("--on-demand", "on-demand instead of Spot: the owner's permission (Dec 4 2026)")):
            if any(len(w) >= 6 and flag.startswith(w) for w in (a.split("=", 1)[0] for a in exp_args)):
                return _ask("deploy", f"aws-exp {flag} ({why})")
        if any("$" in a or "`" in a for a in exp_args):  # also FOO=x$FLAGS: it could add --allow-secret-env
            return _ask("deploy", "aws-exp with an argument filled in at run time")
        return None
    if program != "aws":
        return None
    if any(a.startswith("--") and "=" in a and ("$" in a or "`" in a) for a in args):
        return _ask("deploy", "aws with a global option value filled in at run time")
    words: list[str] = []
    index = 0
    while index < len(args):
        word = args[index]
        if word.startswith("--") and "=" not in word and word in _AWS_GLOBAL_VALUE_OPTS:
            if index + 1 < len(args) and ("$" in args[index + 1] or "`" in args[index + 1]):
                return _ask("deploy", "aws with a global option value filled in at run time")
            index += 2
            continue
        if not word.startswith("-"):
            words.append(word)
        index += 1
    if any("$" in w or "`" in w for w in words[:2]):
        return _ask("deploy", "aws with a command word filled in at run time")
    if words and words[0].lower() == "configure" and len(words) == 1:
        return _ask("credentials", "aws configure (an interactive wizard that writes the AWS credentials)")
    if len(words) < 2:
        return None  # aws --version, aws help
    service, op = words[0].lower(), words[1].lower()
    if "$" in service + op or "`" in service + op:
        return _ask("deploy", "aws with a command word filled in at run time")
    if service == "configure":
        if op in ("list", "get", "list-profiles", "help"):
            return None
        return _ask("credentials", f"aws configure {op} (writes the AWS credentials)")
    if service == "s3":
        if op in _AWS_S3_READS:
            return None
        # a download: the source is in S3 and no later word is (option values such as --exclude PATTERN follow)
        if op in ("cp", "sync") and len(words) >= 4 and words[2].lower().startswith("s3://") \
                and not any(w.lower().startswith("s3://") or "$" in w or "`" in w for w in words[3:]):
            return None
        return _ask("deploy", f"aws s3 {op} (an S3 write)")
    if _AWS_READ_OP.match(op):
        return None
    return _ask("deploy", f"aws {service} {op} (an AWS change; run experiments with aws-exp)")


def _system(program: str, args: list[str]) -> Verdict | None:
    if program in ("shutdown", "reboot", "poweroff", "halt", "visudo", "useradd", "userdel", "usermod", "groupadd",
                   "groupdel", "passwd", "chsh", "chpasswd", "fdisk", "parted", "wipefs") \
            or program.startswith("mkfs"):
        return _ask("system", f"{program} (system administration)")
    return None


def _file_op(program: str, args: list[str], cmd: Cmd, scope: Scope, notes: list[str]) -> Verdict | None:
    explicit: list[str] = []
    positional = []
    only = False
    skip = False
    for index, arg in enumerate(args):
        if skip:
            skip = False
            continue
        if only or not arg.startswith("-") or arg == "-":
            positional.append(arg)
        elif arg == "--":
            only = True
        elif program in ("cp", "mv", "install", "ln") and arg in ("-t", "--target-directory"):
            if index + 1 < len(args):
                explicit.append(args[index + 1])
            skip = True
        elif program in ("cp", "mv", "install", "ln") and arg.startswith("--target-directory="):
            explicit.append(arg.split("=", 1)[1])
        elif program in ("cp", "mv", "install", "ln") and arg.startswith("-t") and len(arg) > 2:
            explicit.append(arg[2:])
        elif program == "sed" and arg in ("-e", "-f", "--expression", "--file"):
            skip = True
    if program == "sed":
        if not any(a == "-i" or a.startswith(("-i", "--in-place")) for a in args):
            return None
        if not any(a in ("-e", "-f", "--expression", "--file") or a.startswith(("--expression=", "-e")) for a in args):
            positional = positional[1:]  # the script
    if program == "dd":
        positional = [a[3:] for a in args if a.startswith("of=")]
    if program == "perl":
        if not any(a.startswith("-i") or (a.startswith("-") and "i" in a[1:] and not a.startswith("--")) for a in args):
            return None
        positional = [a for a in positional[1:]]
    if program in ("chmod", "chown", "chgrp"):
        positional = positional[1:]
    targets = positional
    if program in ("cp", "install", "ln", "rsync") and len(positional) > 1:
        targets = positional[-1:]
    if explicit:  # -t DIR: every positional is a source, DIR the destination (wherever the option is)
        targets = [*explicit, *(positional if program == "mv" else [])]
    if program == "mkdir":
        targets = positional
    for target in targets:
        if program in RM_LIKE or program == "mv":
            full = _path(cmd.cwd, target, scope)
            if full and _CRED_NAME.search(posixpath.basename(full.rstrip("/"))) or full and any(
                    d in full + "/" for d in _CRED_DIRS):
                return _ask("credentials", f"{program} {target} (a credential or key file)")
            if program in RM_LIKE and full and posixpath.basename(full.rstrip("/")) in _CACHE_ARTEFACTS:
                notes.append("build-artefact cleanup")
        found = _write_target(cmd.cwd, target, scope, f"{program} {target}")
        if found:
            return found
    if program == "mv":  # moving a file away from a guarded place changes it too
        for source in positional[:-1]:
            found = _write_target(cmd.cwd, source, scope, f"mv {source}")
            if found:
                return found
    return None


def _write_target(cwd: str | None, target: str, scope: Scope, what: str) -> Verdict | None:
    """A write to *target*: ask when it is outside the bot's scope (see the module doc)."""
    if not target or target in ("/dev/null", "/dev/stdout", "/dev/stderr", "-") or target.startswith("/dev/fd/"):
        return None
    full = _path(cwd, target, scope)
    if full is None:
        return None  # not known here; deletes of unknown paths are the git guard's (it asks)
    for candidate in dict.fromkeys((full, _real(full))):
        reason = _guarded(candidate, scope)
        if reason:
            return _ask("scope", f"{what}: {reason}")
    return None


def _guarded(path: str, scope: Scope) -> str | None:
    if scope.workspace and _within(path, scope.workspace):
        return None
    home = scope.home.rstrip("/")
    for name in _GUARDED_HOME:
        if _within(path, f"{home}/{name}"):
            return f"~/{name} is outside the bot's scope"
    if scope.live_root:
        live = posixpath.normpath(scope.live_root)
        if _within(path, live):
            workspaces = posixpath.join(live, "data", "workspaces")
            if _within(path, workspaces):
                rest = path[len(workspaces) + 1:].split("/", 1)[0]
                if rest and callable(scope.own_job_dir) and scope.own_job_dir(rest):
                    return None
                return "another job's workspace (data/workspaces) is outside the bot's scope"
            return "the Bot-Office live checkout is outside the bot's scope (use a worktree in ~/bo-work)"
    for excluded in scope.excluded():
        if _within(path, excluded):
            return f"{excluded.replace(home, '~', 1)} is another bot's dir"
    for name in _GUARDED_SYSTEM:
        if _within(path, name):
            return f"{name} is outside the bot's scope"
    return None


_CODE_HTTP_WRITE = re.compile(r"\brequests\.(?:post|put|patch|delete)\s*\(|\bhttpx\.(?:post|put|patch|delete)\s*\(|"
                              r"method\s*=\s*['\"](?:POST|PUT|PATCH|DELETE)['\"]|\bfetch\s*\([^)]*method\s*:\s*['\"]"
                              r"(?:POST|PUT|PATCH|DELETE)|\.(?:post|put|patch|delete)\s*\(\s*['\"]https?://", re.I)
_CODE_URL = re.compile(r"https?://([^/\s'\"`:]+)", re.I)


# urllib with a body (urlopen(url, data) / Request(..., data=...)), http.client requests with a write method
_CODE_HTTP_WRITE_2 = re.compile(r"\burlopen\s*\([^)]*?,|\bRequest\s*\([^)]*\b(?:data|method)\s*=|\.request\s*\(\s*['\"]"
                                r"(?:POST|PUT|PATCH|DELETE)|\bsocket\b|\bsmtplib\b|\bftplib\b|\bparamiko\b", re.I)
# inline code that names a guarded place and writes, moves or deletes files
_CODE_GUARDED = re.compile(r"\.ssh\b|\.gnupg|\.bashrc|\.bash_profile|\.profile\b|\.zshrc|\.gitconfig|\.config/(?:systemd|gh|git|"
                           r"bot-office)|['\"]/etc/|['\"]/usr/|['\"]/boot/|authorized_keys|crontab")
_CODE_FILE_WRITE = re.compile(r"write_text|write_bytes|\.write\s*\(|open\s*\([^)]*['\"][wax+]|\bshutil\.|\bos\.(?:remove|unlink|"
                              r"rename|replace|rmdir|chmod|symlink|link)|\.unlink\s*\(|\.rename\s*\(|\.replace\s*\(|"
                              r"\.touch\s*\(|writeFile|appendFile|rmSync|unlinkSync|File\.write|IO\.write")


def _code(code: str, scope: Scope) -> Verdict | None:
    """Inline interpreter code: an HTTP write to another host asks, writing to a guarded place asks,
    and so do the shell commands it spells out as literals (subprocess.run(["gh", "issue", ...]))."""
    text = code[:git_guard.SCAN_LIMIT]
    if _CODE_GUARDED.search(text) and _CODE_FILE_WRITE.search(text):
        return _ask("scope", "inline code that writes to a guarded place (~/.ssh, profiles, /etc ...)")
    if _CODE_HTTP_WRITE.search(text) or _CODE_HTTP_WRITE_2.search(text):
        hosts = [h.lower() for h in _CODE_URL.findall(text)]
        if not hosts or any(h not in LOOPBACK for h in hosts):
            return _ask("http-write", "inline code that sends an HTTP write")
    for literal in git_guard._literals(text):
        parsed = parse(literal, scope, depth=3)
        for cmd in parsed.commands:
            found = _command(cmd, scope, [])
            if found and found.key in ("post", "message", "http-write", "remote", "publish", "deploy", "credentials",
                                       "devices"):
                return found
    return None


def _nested_agent(command: str, parsed: Parsed, scope: Scope) -> Verdict | None:
    """An agent CLI with its permission checks off: allowed in the workspace and the work roots (where
    its own work stays), asked anywhere else (the live checkout, a directory not known here)."""
    from . import nested_agents
    found = nested_agents.bypass_launch(command, scope.cwd)
    if not found:
        return None
    places: list[str | None] = []
    for cmd in parsed.commands:
        program = git_guard._base(cmd.words[0])
        family = program in AGENT_CLIS or git_guard.SHELLS.__contains__(program) or program.endswith(".sh")
        if not family:
            continue
        places.append(cmd.cwd)
        for flag in ("-C", "--cd", "--cwd", "--add-dir", "--workdir"):
            value = _option(cmd.words, flag)
            if value is not None:
                places.append(_path(cmd.cwd, value, scope))
        if program.endswith(".sh") or program in git_guard.SHELLS:
            script = next((w for w in cmd.words[1:] if not w.startswith("-")), None) if program in git_guard.SHELLS else cmd.words[0]
            if script:
                places.append(_path(cmd.cwd, script, scope))
    if not places:
        places = [scope.cwd]
    for place in places:
        if place is None:
            return _ask("nested-agent", f"{found}, in a directory not known here")
        if _guarded(place, scope) or not any(_within(place, root) for root in scope.roots):
            return _ask("nested-agent", f"{found}, run in {place} (outside the workspace and the work roots)")
    return None


# --- 1.0.20.5: banned / outdated models (a never rule, like repository deletion) -------------------

# agent CLIs whose --model / -m is checked against catalog.banned_model (Antigravity's CLI is `agy`)
BANNED_MODEL_CLIS = frozenset({"claude", "opencode", "agy", "antigravity", "gemini"})
_MODEL_FLAGS = ("--model", "-m")
_BANNED_MODEL_TEXT = re.compile(r"\b(?:claude-fable-5-1(?![0-9])|gemini-4-carbon\b|gemini-pro-orchestrator(?:-carbon)?(?![\w-]))",
                                re.I)
_AGENT_WORD = re.compile(r"\b(?:claude|opencode|agy|antigravity|gemini)\b(?!-)")
# 1.0.20.6 review: inline code only launches a CLI through a process call (as in repo_delete.py)
_EXEC_CALL = re.compile(r"\b(?:system|popen|run|call|check_call|check_output|Popen|exec[lv]?p?e?|execSync|spawn|spawnSync|"
                        r"execFile|execFileSync|create_subprocess_exec|create_subprocess_shell)[\s(]|`")
# `NAME=value`, also after export / local / readonly / declare / typeset (shell scripts set models this way)
_SHELL_ASSIGN = re.compile(r"(?:^|[\s;&|(])(?:(?:export|local|readonly|declare|typeset)(?:\s+-\w+)*\s+)?"
                           r"([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s;&|)]*)")
_SHELL_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)[^}]*\}|\$([A-Za-z_][A-Za-z0-9_]*)")
# shell options that take a value (`bash -o pipefail run.sh`): the value is not the script
_SHELL_VALUE_OPTS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
SCRIPT_READ_LIMIT = 4 * 1024 * 1024  # a script read for the banned-model check (parse() judges SCAN_LIMIT)
_BANNED_REFUSAL = "; launching an agent CLI on it is never allowed"


def _model_values(args: list[str]) -> list[str]:
    values = []
    for index, arg in enumerate(args):
        if arg in _MODEL_FLAGS and index + 1 < len(args):
            values.append(args[index + 1])
        elif arg.startswith("--model="):
            values.append(arg.split("=", 1)[1])
        elif arg.startswith("-m") and not arg.startswith("--") and len(arg) > 2:
            values.append(arg[2:].lstrip("="))
    return values


# programs that start the command after their own options (not unwrapped by parse)
_LAUNCHERS = frozenset({"systemd-run", "tmux", "screen", "dtach", "unbuffer", "script", "npx", "bunx", "uvx"})


def _launch(words: list[str]) -> list[list[str]]:
    """The commands *words* may start: itself, or for a launcher (`systemd-run --user -u x bash r.sh`) every
    slice from an agent CLI, shell or .sh script after its options, so an option value that happens to be
    `claude` (`--unit claude`, `tmux new -s claude`) does not shadow the real command; a launcher word with
    spaces (`tmux new 'bash r.sh'`) is a shell command of its own. Never a word inside echo/cat/grep text."""
    if not words or git_guard._base(words[0]) not in _LAUNCHERS:
        return [words] if words else []
    found: list[list[str]] = []
    for index, word in enumerate(words[1:], 1):
        base = git_guard._base(word)
        if any(c.isspace() for c in word):
            found.append(["sh", "-c", word])
        elif base in BANNED_MODEL_CLIS:
            found.append(words[index:])
        elif base in git_guard.SHELLS or word.endswith(".sh"):
            found.append(words[index:])
            break  # the rest are that shell's / script's own arguments
    return found


def _read_script(cmd: Cmd, scope: Scope, value: str) -> str | None:
    """A script a command runs, read whole up to SCRIPT_READ_LIMIT (None when it cannot be read here)."""
    path = _path(cmd.cwd, value, scope) if value not in ("", "-") and "$" not in value else None
    if not path or not os.path.isfile(path):  # a FIFO or /dev/stdin would block the gate
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read(SCRIPT_READ_LIMIT)
    except (OSError, TypeError, ValueError):
        return None


def _assignments(text: str) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for name, value in _SHELL_ASSIGN.findall(text):
        found.setdefault(name, set()).add(value.strip("\"'"))
    return found


def _banned_value(value: str, variables: dict[str, set[str]], text: str) -> str | None:
    """Why a --model *value* is banned. `$NAME` / `${NAME}` anywhere in it is filled in with every value
    the script (or a caller) assigns NAME; a name assigned nowhere fails closed when the text names a
    banned model."""
    from .catalog import banned_model
    candidates = {value}
    for _ in range(3):  # nested references (A=$B)
        expanded: set[str] = set()
        for candidate in candidates:
            refs = list(_SHELL_REF.finditer(candidate))
            if not refs:
                expanded.add(candidate)
                continue
            options = [""]
            last = 0
            for ref in refs:
                name = ref.group(1) or ref.group(2)
                values = variables.get(name) or {ref.group(0)}
                options = [o + candidate[last:ref.start()] + v for o in options for v in values][:64]
                last = ref.end()
            expanded.update(o + candidate[last:] for o in options)
        candidates = expanded
    for candidate in candidates:
        if why := banned_model(candidate.strip("\"'")):
            return why
        if found := _BANNED_MODEL_TEXT.search(candidate):  # ${MODEL:-claude-fable-5-1}, quoted pieces
            return banned_model(found.group(0)) or f"{found.group(0)} is banned"
    if any(("$" in c or "`" in c) for c in candidates) and (found := _BANNED_MODEL_TEXT.search(text)):
        return f"{banned_model(found.group(0)) or found.group(0)} (named in the script; --model {value} is set at run time)"
    return None


def banned_model_launch(command: str, scope: Scope, depth: int = 0,
                        variables: dict[str, set[str]] | None = None) -> str | None:
    """Why *command* is refused because it starts an agent CLI on a banned model (None if it does not).

    Checks every simple command (runners, `sh -c`, launchers such as `systemd-run`/`tmux` and shell
    variables, also `export X=` and `--model=$X`) and the shell scripts it runs (read from disk, two levels
    deep, whether or not the outer script names the model), so a delegated script such as run-r9.sh cannot
    launch `claude --model claude-fable-5-1`. Fails closed: text that names a banned model but cannot be
    read part by part (too long, unbalanced here-document) is refused. Prose (echo text, commit messages,
    here-documents written to files, `cat run-r9.sh`, print() in inline code) is data and is never matched."""
    from .catalog import banned_model
    if not command or depth > 2:
        return None
    variables = {k: set(v) for k, v in (variables or {}).items()}
    for name, values in _assignments(command).items():
        variables.setdefault(name, set()).update(values)
    parsed = parse(command, scope)
    if parsed.unreadable and _AGENT_WORD.search(command) and (found := _BANNED_MODEL_TEXT.search(command)):
        return (f"{banned_model(found.group(0)) or found.group(0)}; a command or script that names it could not be "
                f"read part by part, and launching an agent CLI on it is never allowed")
    for cmd in parsed.commands:
        for words in _launch(cmd.words):
            program = git_guard._base(words[0])
            nested: str | None = None  # a command string or script text to judge in turn
            where = ""
            if program in BANNED_MODEL_CLIS:
                for value in _model_values(words[1:]):
                    if why := _banned_value(value, variables, command):
                        return f"{why}{_BANNED_REFUSAL}"
                continue
            if words[0].endswith(".sh"):
                where = words[0]
            elif program in git_guard.SHELLS or program in ("source", "."):
                skip = False
                for position, word in enumerate(words[1:], 1):
                    if skip:
                        skip = False
                        continue
                    if word in _SHELL_VALUE_OPTS:
                        skip = True
                        continue
                    if word.startswith("-") and not word.startswith("--") and "c" in word[1:]:
                        nested = words[position + 1] if position + 1 < len(words) else None
                        break
                    if not word.startswith(("-", "+")):
                        where = word
                        break
            if where:
                nested = _read_script(cmd, scope, where)
            if nested:
                inner = banned_model_launch(nested, Scope(**{**scope.__dict__, "cwd": cmd.cwd}), depth + 1, variables)
                if inner:
                    return f"{inner} (in {where})" if where else inner
    for code in parsed.code:
        # inline code that runs a process, names an agent CLI and a banned model id (subprocess.run([...]));
        # print('claude ... claude-fable-5-1') or a read-only audit one-liner is data
        if _EXEC_CALL.search(code) and _AGENT_WORD.search(code) and (found := _BANNED_MODEL_TEXT.search(code)):
            if why := banned_model(found.group(0)):
                return f"{why}{_BANNED_REFUSAL}"
    return None


# --- word-level checks for the approval classes (approval_classes.py) -----------------------------

def programs(command: str) -> list[list[str]]:
    """The simple commands *command* runs (runners and `sh -c` unwrapped, here-document text set aside),
    for checks that must not match prose. A command that cannot be read: [["\0unreadable"]]."""
    parsed = parse(command, Scope(work_roots=()))
    if parsed.unreadable:
        return [["\0unreadable"]]
    return [cmd.words for cmd in parsed.commands]


def runs_sudo(command: str) -> bool:
    """A part of *command* runs through sudo, doas, pkexec or su (not the word in prose); a command
    that cannot be read counts."""
    parsed = parse(command, Scope(work_roots=()))
    return parsed.unreadable or parsed.sudo


def system_command(command: str) -> bool:
    """sudo, service control, scheduled jobs, accounts, shutdown, disks: as commands that run."""
    if runs_sudo(command):
        return True
    for words in programs(command):
        program = git_guard._base(words[0])
        if program == "\0unreadable":
            return True
        if _deploy(program, words[1:]) is not None and program in ("systemctl", "loginctl", "systemd-run", "crontab",
                                                                    "at", "batch"):
            return True
        if _system(program, words[1:]) is not None or program in ("pkexec", "doas"):
            return True
        if program == "su" and "-" in words[1:2]:
            return True
        if program == "podman" and (words[1:3] == ["system", "prune"] or words[1:3] == ["volume", "rm"]):
            return True
    return False


def release_command(command: str) -> bool:
    """Merging a PR, publishing a release or package, force or default-branch pushes: as commands."""
    for words in programs(command):
        program = git_guard._base(words[0])
        positional = [w for w in words[1:] if not w.startswith("-")]
        if program == "\0unreadable":
            return True
        if program == "gh" and positional[:2] in (["pr", "merge"], ["release", "create"], ["release", "upload"],
                                                   ["release", "edit"], ["release", "delete"]):
            return True
        if _publish(program, words[1:]) is not None:
            return True
        if program == "git" and "push" in positional[:1] + positional[1:2]:
            rest = words[words.index("push") + 1:] if "push" in words else []
            if any(w in ("-f", "--force", "--force-with-lease") or w.startswith("--force") or w.startswith("+")
                   or w.split(":")[-1] in ("main", "master") for w in rest):
                return True
    return False


def delete_outside(command: str) -> bool:
    """The "delete" approval class, as commands (never prose): deleting, moving away or overwriting
    (rm, shred, mv, dd of=, a `>` redirect) system files, shell profiles, ~/.ssh and the like, or a
    credential file. Deletes elsewhere outside the bot's scope are the git guard's (it knows the scope)."""
    scope = Scope(work_roots=())
    parsed = parse(command, scope)
    if parsed.unreadable:
        return True
    targets = [target for target, _where, _known in parsed.redirects]
    for cmd in parsed.commands:
        program = git_guard._base(cmd.words[0])
        if program == "dd":
            targets += [w[3:] for w in cmd.words[1:] if w.startswith("of=")]
        elif program in RM_LIKE or program in ("mv", "tee", "truncate"):
            targets += [w for w in cmd.words[1:] if not w.startswith("-")]
    for target in targets:
        full = _path(None, target, scope)
        if not full:
            continue
        if _CRED_NAME.search(posixpath.basename(full.rstrip("/"))) or any(d in full + "/" for d in _CRED_DIRS):
            return True
        home = scope.home.rstrip("/")
        if any(_within(full, f"{home}/{name}") for name in _GUARDED_HOME) or any(
                _within(full, name) for name in _GUARDED_SYSTEM):
            return True
    return False




# --- connectors -------------------------------------------------------------------------------------

_READ_WORDS = frozenset({"get", "list", "read", "search", "fetch", "query", "find", "view", "show", "download",
                         "describe", "lookup", "whoami", "status", "metrics", "logs", "inspect", "check", "guide",
                         "docs", "count", "export", "preview", "diff", "stat", "info", "resolve"})
_WRITE_WORDS = frozenset({"create", "update", "delete", "set", "send", "post", "put", "patch", "write", "upload",
                          "deploy", "apply", "remove", "trash", "untrash", "move", "copy", "share", "label", "unlabel",
                          "mark", "add", "edit", "rename", "run", "execute", "trigger", "restart", "redeploy", "accept",
                          "cancel", "request", "reply", "forward", "archive", "publish", "merge", "close", "batch",
                          "modify", "insert", "replace", "approve", "invite", "pay", "purchase", "order", "book"})


# 0.12.49: Railway MCP tools judged by their arguments like the CLI (A17, A19, A20); any other tool or
# argument shape keeps the card. The remote server's tool names are not in the repo: the obvious spellings.
_MCP_CREATE_SERVICE = frozenset({"create_service", "service_create"})
_MCP_SET_VARIABLES = frozenset({"set_variables", "set_variable", "variable_set", "variables_set", "upsert_variables"})
_MCP_REDEPLOY = frozenset({"redeploy", "redeploy_service", "service_redeploy"})
_MCP_PROJECT = ("projectId", "project_id", "project")
_MCP_SERVICE = ("serviceId", "service_id", "service", "serviceName", "service_name", "name")
_MCP_COMMIT = ("commitSha", "commit_sha", "commit", "sha")
_MCP_COMMON = frozenset({*_MCP_PROJECT, *_MCP_SERVICE, "environmentId", "environment_id", "environment"})


def _mcp_value(data: dict, names: tuple[str, ...]) -> str | None:
    """The one string the call gives under any of *names*; None when absent, not a string or two disagree."""
    found = {data[name] for name in names if name in data}
    if len(found) != 1:
        return None
    value = next(iter(found))
    return value if isinstance(value, str) and value and "$" not in value else None


def _mcp_assignments(value) -> list[str] | None:
    """KEY=VALUE strings from {"KEY": "v"}, [{"name"/"key": .., "value": ..}] or ["KEY=v"]; None if unreadable."""
    if isinstance(value, dict):
        items = list(value.items())
    elif isinstance(value, list):
        items = []
        for item in value:
            if isinstance(item, str) and "=" in item:
                items.append(tuple(item.split("=", 1)))
            elif isinstance(item, dict) and set(item) <= {"name", "key", "value"} and "value" in item:
                items.append((item.get("name", item.get("key")), item["value"]))
            else:
                return None
    else:
        return None
    if not all(isinstance(k, str) and isinstance(v, (str, int, float, bool)) for k, v in items):
        return None
    return [f"{key}={val}" for key, val in items]


def railway_tool_allow(action: str, data: dict, scope: Scope) -> bool:
    """A Railway MCP create-service / set-variables / redeploy call that matches a 0.12.49 allow exactly."""
    if not isinstance(data, dict):
        return False
    project = railway_project(_mcp_value(data, _MCP_PROJECT))
    service = _mcp_value(data, _MCP_SERVICE)
    if project is None or not service or not _SERVICE_WORD.fullmatch(service):
        return False
    if action in _MCP_REDEPLOY:
        return (not set(data) - _MCP_COMMON - set(_MCP_COMMIT) and project in REDEPLOY_PROJECTS
                and is_head_of_devops(scope) and in_hod_root(scope.cwd, scope)
                and ready_to_deploy(_mcp_value(data, _MCP_COMMIT)))
    if project not in RUNNER_PROJECTS or not runner_service(service):
        return False
    if action in _MCP_CREATE_SERVICE:
        if set(data) - _MCP_COMMON - {"image", "repo", "source", "variables"}:
            return False
        if "source" in data and not isinstance(data["source"], (str, dict)):
            return False
        assignments = _mcp_assignments(data["variables"]) if "variables" in data else []
        return assignments is not None and all(runner_variable(a) for a in assignments)
    if action in _MCP_SET_VARIABLES:
        if set(data) - _MCP_COMMON - {"variables", "skipDeploys", "skip_deploys"}:
            return False
        assignments = _mcp_assignments(data.get("variables"))
        return bool(assignments) and all(runner_variable(a) for a in assignments)
    return False


def _connector(tool: str, data: dict | None = None, scope: Scope | None = None) -> Verdict | None:
    action = tool.split("__")[-1] if "__" in tool else re.sub(r"^mcp[_\-.:/]*", "", tool, flags=re.IGNORECASE)
    words = [w.lower() for w in re.split(r"[^A-Za-z0-9]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", action)) if w]
    server = tool.split("__")[1].lower() if tool.count("__") >= 2 else ""
    if "railway" in server and scope is not None and railway_tool_allow("_".join(words), data or {}, scope):
        return None
    if set(words) & {"variable", "variables", "secret", "secrets", "token", "tokens", "credential", "credentials",
                     "password", "passwords", "env"}:
        return _ask("connector", f"connector tool {tool} reads or changes secrets")
    if set(words) & {"draft", "drafts"} and set(words) & {"create", "update", "save", "new"} and not set(words) & {
            "send", "delete", "trash"}:
        return None  # a draft is not sent: nothing leaves, and it can be thrown away
    if words and not set(words) & _WRITE_WORDS and (words[0] in _READ_WORDS or set(words) & {"status", "metrics",
                                                                                              "logs", "whoami"}):
        return None
    return _ask("connector", f"connector tool {tool} may change something")


# --- what the old E8 rules asked for (the audit and the replay) -------------------------------------

LEGACY_E8_SHELL = (
    ("E8 http-write", r"(?i)\b(curl|wget|http|https|httpie|xh)\b.*(-X\s*['\"]?(POST|PUT|PATCH|DELETE)|--data|--json|"
                      r"--post|--upload|--form|\s-[dFT]\s)"),
    ("E8 mail/send", r"(?i)\b(mail|mailx|sendmail|msmtp|mutt|swaks)\b|\b(slack|telegram|twilio)\b.*\b(send|post|message)\b"),
    ("E8 git push", r"\bgit\s+(-\S+\s+)*push\b"),
    ("E8 merge", r"\bgh\s+pr\s+merge\b|\bgit\s+(-\S+\s+)*merge\b|\bgh\s+api\b.*\bmerge"),
    ("E8 deploy word", r"(?i)\bdeploy(?!(?<=[a-z] deploy)(?<!run deploy)(?<!make deploy)(?<!just deploy)(?<!task deploy)"
                       r"(?:ments?|ed|ing) [^\s-])|\brailway\s+up\b|\bkubectl\s+(apply|rollout|delete)\b|\bterraform\s+apply\b"
                       r"|\bvercel\b.*--prod|\bnetlify\s+deploy|\bfly(ctl)?\s+deploy|\bsystemctl\s+(restart|reload|start)\b"
                       r"|\bansible-playbook\b"),
    ("system class word", r"\bsudo\b|\bpkexec\b|\bsu\s+-|\b(?:systemctl|loginctl|crontab|shutdown|reboot|mkfs\S*|visudo|"
                          r"useradd|userdel|usermod)\b"),
)
_LEGACY_RE = tuple((name, re.compile(pattern)) for name, pattern in LEGACY_E8_SHELL)
E8_NOTE_PREFIXES = ("E8 safety gate", "Nov 26 interim")


def legacy_asks(command: str, hits: list[str]) -> list[str]:
    """Why the pre-0.12.45 standard rules (E8 per-bot ask rules, the outbound preset ask, the regex
    approval classes) would have carded this action."""
    found = [f"preset {hit}" for hit in hits if hit in ("outbound", "nested-agent")]
    if command:
        text = command[:32 * 1024]
        found += [name for name, pattern in _LEGACY_RE if pattern.search(text)]
    return found


def describe() -> dict:
    """The policy as data (GET /v1/policy)."""
    return {"version": VERSION, "ask": {key: {"label": label, "covers": covers, "saved_rule_can_allow": key in OVERRIDABLE}
                                        for key, (label, covers) in ASK_CLASSES.items()},
            "always_ask_before_policy": ["secrets (never)", "never rules", "git guard: default-branch push, merge, "
                                         "force-push, branch/tag/repo deletes, deletes outside the bot's scope, repo "
                                         "settings, pushes to public or unverified GitHub repos",
                                         "send class: email, texts, DMs, chat to people"],
            "allow": ["reads of any kind (gh list/view/status/checks, gh api GET, git fetch/pull/clone/ls-remote, curl GET)",
                      "local edits in the workspace and work roots", "here-document text, echo text, grep patterns, "
                      "commit messages", "git commit, local merge/rebase/cherry-pick in worktrees",
                      "feature-branch pushes to private repos", "PR create/edit/review/comment on the owner's private repos",
                      "PR merges that pass the auto-merge check",
                      "Head of DevOps (Web) (BO): live deploy_prod.py --commit <sha> and railway redeploy of a "
                      "PrintPilot service for a verified status:ready-to-deploy PR, from its own work root (0.12.49)",
                      "railway add of a runner service and runner variables in the PrintPilot runner projects (0.12.49)",
                      "nested claude -p / codex exec in work roots",
                      "build-artefact cleanup (__pycache__, .pytest_cache, node_modules, dist ...)",
                      "bot-to-bot messages (bot-msg, desk message, desk grok send --kind result|fyi)",
                      "connector reads"],
            "work_roots": list(WORK_ROOTS_DEFAULT), "own_github_owners": list(own_owners())}

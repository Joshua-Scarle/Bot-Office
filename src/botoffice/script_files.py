"""C3 (security audit 2026-12-10): an approval covers the script a shell command runs, not just the command line.

"python run.py" approved today must not run a different run.py tomorrow. When a shell command runs a script file
(an interpreter or shell followed by a file, ``source file``, or the file itself), the file's sha256 becomes part
of the action fingerprint (rules.Action.fingerprint) and the approval card shows the hash and the script text
(bounded). A grant is therefore used only while the file still has the bytes that were approved.

Residual risk, by design: only the TOP-LEVEL file is hashed, not files it sources, imports or execs (a changed
``lib.py`` imported by an approved ``run.py`` is not noticed); and the file is read when the action is judged,
so a change between that check and the execution is not noticed either (check-to-execute window).
"""
from __future__ import annotations

import hashlib
import os
import posixpath
import re
import stat as stat_mod
from dataclasses import dataclass, field

from . import git_guard

MAX_FILES = 4                       # script files hashed per command
HASH_LIMIT = 16 * 1024 * 1024       # hard cap, hashed in chunks; a larger file is "not checked" (see Found.marker)
SHOW_LIMIT = 3000                   # characters of script text on the card
TEXT_MARK = "\n--- script text ---\n"   # the card's script text starts here; bot-facing views cut it off
_WRAPPERS = frozenset({"env", "nohup", "time", "exec", "command", "setsid", "sudo", "nice", "stdbuf", "builtin",
                       "timeout", "ionice", "chrt", "taskset"})
# options of a wrapper that take a value (the next word), so that value is not mistaken for the program
_WRAPPER_VALUE = frozenset({"-u", "-g", "-n", "-s", "-k", "-C", "-c", "-p", "-h", "-o", "-e", "-i", "-r", "-t",
                            "--user", "--group", "--signal", "--kill-after", "--adjustment", "--chdir"})
# options of an interpreter or shell that take a value: that value is not the script
_INTERP_VALUE = frozenset({"-W", "-X", "-Q", "-o", "+o", "-O", "+O", "-r", "-I", "-v", "-F", "-M", "-m",
                           "--rcfile", "--init-file", "--require", "--loader", "--import", "--eval-file"})
_INLINE = frozenset({"-c", "-e", "-m", "-p", "-E", "--eval", "--command", "--print"})
_ASSIGN = git_guard._ASSIGN
_DURATION = re.compile(r"^[0-9]+(\.[0-9]+)?[smhd]?$")
_SCRIPT_SUFFIX = (".sh", ".bash", ".zsh", ".py", ".pl", ".rb", ".js", ".mjs", ".php", ".lua", ".awk")
_UNKNOWN_DIR = "\0unknown-dir"     # the directory a relative script resolves against is not known (after an odd cd)
_ELF = b"\x7fELF"
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


@dataclass
class Found:
    sha256: str = ""                 # one file: its hash; several: the hash of their hashes in command order
    files: list[tuple[str, str]] = field(default_factory=list)   # (path, sha256) as hashed
    text: str = ""                   # the first file's text, bounded, control characters removed (empty: binary)
    text_real: str = ""              # that file's realpath: the card shows the text only inside the workspace
    issue: str = ""                  # why a script could not be checked (unreadable, too large)
    marker: str = ""                 # path:size:mtime of an unchecked file (keeps its fingerprint specific)
    missing: list[str] = field(default_factory=list)   # script paths the command runs that do not exist yet


def _skip_wrapper(words: list[str], i: int) -> int:
    """Index of the program after a wrapper word at *i* and its options (timeout 5, nice -n 3, sudo -u bob ...)."""
    name = posixpath.basename(words[i])
    i += 1
    while i < len(words):
        word = words[i]
        if word == "--":
            i += 1
            break
        if word.startswith("-") and len(word) > 1:
            i += 2 if (word in _WRAPPER_VALUE and "=" not in word) else 1
        elif name == "timeout" and _DURATION.match(word):
            i += 1
            break
        elif name == "env" and _ASSIGN.match(word):
            i += 1
        else:
            break
    return i


def _candidates(command: str, cwd: str | None) -> tuple[list[tuple[str, bool, str | None]], bool]:
    """(file word, only-if-it-has-a-#! line, directory it is relative to): a program path counts as a script only
    when it starts with #!, so /usr/bin/git and other binaries are never hashed (their fingerprints stay as
    before). A `cd <dir>` earlier in the command moves the directory later words are resolved against."""
    try:
        commands, _nested = git_guard.split_words(command)
    except (RecursionError, ValueError, IndexError):
        return [], False
    out: list[tuple[str, bool, str | None]] = []
    here = cwd
    for words in commands:
        i = 0
        while i < len(words):
            word = words[i]
            if _ASSIGN.match(word):
                i += 1
            elif posixpath.basename(word) in _WRAPPERS:
                i = _skip_wrapper(words, i)
            else:
                break
        if i >= len(words):
            continue
        program, rest = words[i], words[i + 1:]
        if program == "cd":
            target = rest[0] if len(rest) == 1 else (rest[1] if len(rest) == 2 and rest[0] == "--" else "")
            if target and not any(ch in target for ch in "$`*?[{~") and target != "-":
                if posixpath.isabs(target):
                    here = posixpath.normpath(target)
                else:
                    here = (posixpath.normpath(posixpath.join(here, target))
                            if here and here != _UNKNOWN_DIR else (_UNKNOWN_DIR if here else None))
            else:
                here = _UNKNOWN_DIR              # cd somewhere unknown: later relative paths cannot be resolved
            continue
        base = posixpath.basename(program).lower()
        found, shebang = None, False
        if base in git_guard.SHELLS or git_guard.INTERPRETERS.match(base):
            j = 0
            while j < len(rest):
                arg = rest[j]
                if arg == "-f" and j + 1 < len(rest):    # awk -f file
                    found = rest[j + 1]
                    break
                if arg in _INLINE or (arg.startswith("-") and len(arg) > 2 and arg[1] != "-" and "c" in arg[1:]
                                      and base in git_guard.SHELLS):
                    break                                # inline code, no file
                if arg in _INTERP_VALUE:
                    j += 2
                    continue
                if arg.startswith(("-", "+")):
                    j += 1
                    continue
                found = arg
                break
        elif base in ("source", ".") and rest:
            found = rest[0]
        elif "/" in program:
            found, shebang = program, True
        if found:
            out.append((found, shebang, here))
    unique = list(dict.fromkeys(out))
    return unique[:MAX_FILES], len(unique) > MAX_FILES


def command_part(summary: str) -> str:
    """The card's summary without the script text (everything from TEXT_MARK): the command, and the hash lines.
    Every consumer that parses a summary as a command, or shows it to the bot, uses this."""
    return str(summary or "").split(TEXT_MARK)[0]


def _quote_text(text: str) -> str:
    """The script text as it goes on the card: the marker neutralised and every line indented, so the text cannot
    forge a card line or the marker."""
    text = text.replace("--- script text ---", "--- script text (quoted) ---")
    return "\n".join("    | " + line for line in text.split("\n"))


@dataclass
class Opened:
    sha: str = ""
    text: str = ""
    real: str = ""
    too_large: bool = False
    not_script: bool = False         # a program path that is an ELF binary


def _read(path: str, shebang: bool) -> Opened:
    """Open *path* ONCE and take the hash, the shown text and the real path from that one descriptor. The directory
    part is resolved first; the last component is opened with O_NOFOLLOW|O_NONBLOCK (a FIFO cannot block), must be a
    regular file, and at most HASH_LIMIT+1 bytes are read whatever stat says (a growing file cannot balloon).
    OSError: could not be opened or read; IsADirectoryError: not a regular file (skipped by the caller)."""
    resolved = os.path.realpath(path)
    fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if stat_mod.S_ISDIR(info.st_mode):
            raise IsADirectoryError(resolved)
        if not stat_mod.S_ISREG(info.st_mode):
            raise OSError(f"not a regular file ({stat_mod.S_IFMT(info.st_mode):o})")
        out = Opened(real=os.readlink(f"/proc/self/fd/{fd}"))
        # a program path: a binary is not a script (skipped); any other regular file is hashed, with or without a
        # "#!" line, because the shell runs a file without one as a script itself (ENOEXEC)
        if shebang and os.pread(fd, 4, 0).startswith(_ELF):
            out.not_script = True
            return out
        digest, head, total = hashlib.sha256(), b"", 0
        while total <= HASH_LIMIT:
            chunk = os.read(fd, min(1 << 20, HASH_LIMIT + 1 - total))
            if not chunk:
                break
            if not head:
                head = chunk[:SHOW_LIMIT * 4]
            digest.update(chunk)
            total += len(chunk)
        if total > HASH_LIMIT:
            out.too_large = True
            return out
        out.sha = digest.hexdigest()
        text = head.decode("utf-8", errors="replace") if b"\0" not in head else ""
        out.text = _CONTROL.sub("", text.replace("\r", ""))
        return out
    finally:
        os.close(fd)


def scan(command: str, cwd: str | None) -> Found | None:
    """The script files *command* runs (resolved against *cwd*, or the directory of a `cd` before them), hashed;
    None when it runs none. The user's home is never expanded here: ``~`` is the shell's, not the controller's.
    A file that cannot be opened, read or hashed never silently passes: the fingerprint gets a deterministic marker
    (path and reason), so the same request reuses its card, and the card says the contents were not checked.
    Approvals are one-shot grants, so an approval of such a request runs it once and a later identical command asks
    again."""
    if not command or len(command) > 64 * 1024:
        return None
    found = Found()
    first = True
    candidates, overflow = _candidates(command, cwd)
    if overflow:
        found.issue = f"the command runs more than {MAX_FILES} script files; the rest were not checked"
        found.marker += f"overflow:{MAX_FILES};"
    for raw, shebang, where in candidates:
        if any(ch in raw for ch in "$`*?[{~") or not raw:
            continue
        path = raw
        if not os.path.isabs(path):
            if where == _UNKNOWN_DIR:
                found.issue = f"the script {raw} follows a cd the check cannot follow, so it was not checked"
                found.marker += f"{raw}:unresolved-cd;"
                continue
            if not where:
                continue
            path = os.path.join(where, path)
        path = os.path.normpath(path)
        try:
            opened = _read(path, shebang)
        except IsADirectoryError:
            continue
        except (FileNotFoundError, NotADirectoryError):
            # a script path that does not exist yet: the grant must not cover whatever is put there later
            found.missing.append(path)
            continue
        except OSError as exc:
            found.issue = f"the script {path} could not be read ({type(exc).__name__})"
            found.marker += f"{os.path.realpath(path)}:unreadable;"
            continue
        if opened.not_script:
            continue
        if opened.too_large:
            found.issue = f"the script {path} is over {HASH_LIMIT} bytes and was not checked"
            found.marker += f"{os.path.realpath(path)}:too-large;"
            continue
        found.files.append((path, opened.sha))
        if first:
            shown = opened.text
            found.text = shown[:SHOW_LIMIT] + ("\n... (cut: the card shows the first part only)" if len(shown) > SHOW_LIMIT else "")
            found.text_real = opened.real
            first = False
    if not found.files and not found.issue and not found.missing:
        return None
    if len(found.files) == 1:
        found.sha256 = found.files[0][1]
    elif found.files:
        found.sha256 = hashlib.sha256("\n".join(h for _, h in found.files).encode()).hexdigest()
    return found


def inside(real: str, roots: list[str]) -> bool:
    """Whether the realpath *real* lies inside one of *roots* (each resolved too)."""
    for root in roots:
        if not root:
            continue
        top = os.path.realpath(root)
        if real == top or real.startswith(top.rstrip("/") + "/"):
            return True
    return False

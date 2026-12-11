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
HASH_LIMIT = 8 * 1024 * 1024        # a larger file is not hashed (treated like an unreadable one): the card says so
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


def _candidates(command: str, cwd: str | None) -> list[tuple[str, bool, str | None]]:
    """(file word, only-if-it-has-a-#! line, directory it is relative to): a program path counts as a script only
    when it starts with #!, so /usr/bin/git and other binaries are never hashed (their fingerprints stay as
    before). A `cd <dir>` earlier in the command moves the directory later words are resolved against."""
    try:
        commands, _nested = git_guard.split_words(command)
    except (RecursionError, ValueError, IndexError):
        return []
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
                    here = posixpath.normpath(posixpath.join(here, target)) if here else None
            else:
                here = None                      # cd somewhere unknown: later relative paths cannot be resolved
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
    return list(dict.fromkeys(out))[:MAX_FILES]


def _hash(path: str, size: int) -> tuple[str, str]:
    digest, head = hashlib.sha256(), b""
    with open(path, "rb") as stream:
        while chunk := stream.read(1 << 20):
            if not head:
                head = chunk[:SHOW_LIMIT * 4]
            digest.update(chunk)
    text = head.decode("utf-8", errors="replace") if b"\0" not in head else ""
    return digest.hexdigest(), _CONTROL.sub("", text.replace("\r", ""))


def scan(command: str, cwd: str | None) -> Found | None:
    """The script files *command* runs (resolved against *cwd*, or the directory of a `cd` before them), hashed;
    None when it runs none. The user's home is never expanded here: ``~`` is the shell's, not the controller's."""
    if not command or len(command) > 64 * 1024:
        return None
    found = Found()
    first = True
    for raw, shebang, where in _candidates(command, cwd):
        if any(ch in raw for ch in "$`*?[{~") or not raw:
            continue
        path = raw
        if not os.path.isabs(path):
            if not where:
                continue
            path = os.path.join(where, path)
        path = os.path.normpath(path)
        try:
            info = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            # a script path that does not exist yet: the grant must not cover whatever is put there later
            if not shebang or path.lower().endswith(_SCRIPT_SUFFIX):
                found.missing.append(path)
            continue
        except OSError as exc:
            found.issue = f"the script {path} could not be read ({type(exc).__name__})"
            found.marker += f"{path}:unreadable;"
            continue
        if not stat_mod.S_ISREG(info.st_mode):
            continue
        if shebang:
            try:
                with open(path, "rb") as stream:
                    if stream.read(2) != b"#!":
                        continue
            except OSError:
                continue
        if info.st_size > HASH_LIMIT:
            found.issue = f"the script {path} is too large to check ({info.st_size} bytes)"
            found.marker += f"{path}:{info.st_size}:{info.st_mtime_ns};"
            continue
        try:
            sha, text = _hash(path, info.st_size)
        except OSError as exc:
            found.issue = f"the script {path} could not be read ({type(exc).__name__})"
            found.marker += f"{path}:{info.st_size}:{info.st_mtime_ns};"
            continue
        found.files.append((path, sha))
        if first:
            found.text = text[:SHOW_LIMIT] + ("\n... (cut: the card shows the first part only)" if len(text) > SHOW_LIMIT else "")
            found.text_real = os.path.realpath(path)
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

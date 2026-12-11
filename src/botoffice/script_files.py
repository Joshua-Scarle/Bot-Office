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
import stat as stat_mod
from dataclasses import dataclass, field

from . import git_guard

MAX_FILES = 4                       # script files hashed per command
HASH_LIMIT = 256 * 1024 * 1024      # a larger file is not checked: the card says so
SHOW_LIMIT = 3000                   # characters of script text on the card
_WRAPPERS = frozenset({"env", "nohup", "time", "exec", "command", "setsid", "sudo", "nice", "stdbuf", "builtin"})
_INLINE = frozenset({"-c", "-e", "-m", "-p", "-E", "--eval", "--command", "--print"})
_ASSIGN = git_guard._ASSIGN


@dataclass
class Found:
    sha256: str = ""                 # one file: its hash; several: the hash of their hashes in command order
    files: list[tuple[str, str]] = field(default_factory=list)   # (path, sha256) as hashed
    text: str = ""                   # the first file's text, bounded (empty for a binary file)
    issue: str = ""                  # why a script could not be checked (unreadable, too large)
    marker: str = ""                 # path:size:mtime of an unchecked file (keeps its fingerprint specific)


def _candidates(command: str) -> list[tuple[str, bool]]:
    """(file word, only-if-it-has-a-#! line): a program path counts as a script only when it starts with #!, so
    /usr/bin/git and other binaries are never hashed (their fingerprints stay as before)."""
    try:
        commands, _nested = git_guard.split_words(command)
    except (RecursionError, ValueError, IndexError):
        return []
    out: list[tuple[str, bool]] = []
    for words in commands:
        i = 0
        while i < len(words):
            word = words[i]
            if (
                _ASSIGN.match(word)
                or word in ("--",)
                or (i and word.startswith("-"))
                or posixpath.basename(word) in _WRAPPERS
            ):
                i += 1
            else:
                break
        if i >= len(words):
            continue
        program, rest = words[i], words[i + 1:]
        base = posixpath.basename(program).lower()
        found, shebang = None, False
        if base in git_guard.SHELLS or git_guard.INTERPRETERS.match(base):
            for j, arg in enumerate(rest):
                if arg == "-f" and j + 1 < len(rest):    # awk -f file
                    found = rest[j + 1]
                    break
                if arg in _INLINE or (arg.startswith("-") and len(arg) > 2 and arg[1] != "-" and "c" in arg[1:]
                                      and base in git_guard.SHELLS):
                    break                                # inline code, no file
                if arg.startswith("-"):
                    continue
                found = arg
                break
        elif base in ("source", ".") and rest:
            found = rest[0]
        elif "/" in program:
            found, shebang = program, True
        if found:
            out.append((found, shebang))
    return list(dict.fromkeys(out))[:MAX_FILES]


def _hash(path: str, size: int) -> tuple[str, str]:
    digest, head = hashlib.sha256(), b""
    with open(path, "rb") as stream:
        while chunk := stream.read(1 << 20):
            if not head:
                head = chunk[:SHOW_LIMIT * 4]
            digest.update(chunk)
    return digest.hexdigest(), head.decode("utf-8", errors="replace") if b"\0" not in head else ""


def scan(command: str, cwd: str | None) -> Found | None:
    """The script files *command* runs (resolved against *cwd*), hashed; None when it runs none."""
    if not command or len(command) > 64 * 1024:
        return None
    found = Found()
    first = True
    for raw, shebang in _candidates(command):
        if any(ch in raw for ch in "$`*?[{") or not raw:
            continue
        path = os.path.expanduser(raw)
        if not os.path.isabs(path):
            if not cwd:
                continue
            path = os.path.normpath(os.path.join(cwd, path))
        try:
            info = os.stat(path)
        except OSError:
            continue                                    # not a file here: nothing to hash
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
            first = False
    if not found.files and not found.issue:
        return None
    if len(found.files) == 1:
        found.sha256 = found.files[0][1]
    elif found.files:
        found.sha256 = hashlib.sha256("\n".join(h for _, h in found.files).encode()).hexdigest()
    return found

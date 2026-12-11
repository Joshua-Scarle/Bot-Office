"""Parse AWS / review watch status so a failed or unfinished gate is never success.

Watch scripts used to treat a line like ``REVIEW_DONE`` as success even when
``rc=1``, or when no ``rc=`` was recorded. Success requires an explicit ``rc=0``.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

WatchState = Literal["success", "failure", "in_progress"]

# AWS_DONE rc=0 2026-12-06T13:08:12Z   REVIEW_DONE rc=1
# REVIEW_DONE with no rc is not success. The rc must be a complete integer token: "rc=0.1" or "rc=0oops"
# is not a return code, so the line counts as having none (failure). A plain full stop or comma after it is fine.
# 1.2.3: only a line that starts with the marker counts (optionally after a "[time]" tag), so prose or usage text
# that mentions AWS_DONE is not a result line.
_DONE = re.compile(r"^[ \t]*(?:\[[^\]\n]*\][ \t]*)?((?:AWS|REVIEW)_DONE)\b(?:[ \t]+rc=([+-]?\d+)(?!\w|\.\d))?",
                   re.IGNORECASE | re.MULTILINE)
_SHA = re.compile(r"[0-9a-f]{7,40}", re.IGNORECASE)
# the whole value must be a version ("1.2.2", "v1.2.2"): "9abcdef" is not version 9
_VER = re.compile(r"v?(\d+(?:\.\d+)*)", re.IGNORECASE)
_STATUS_NAME = re.compile(r"(?i)^(AWS|REVIEW)-?STATUS")
# 1.2.3: the workspace walk is bounded (it runs when a turn ends): depth, entries looked at, bytes read per file
MAX_DEPTH = 4
MAX_ENTRIES = 5000
MAX_READ_BYTES = 64 * 1024


def parse_watch_text(text: str | None) -> WatchState:
    """Classify a status log.

    ``AWS_DONE rc=0`` / ``REVIEW_DONE rc=0`` is success. A ``_DONE`` line with a missing rc or ``rc!=0`` is
    failure. 1.2.3: the LAST result line of each gate (AWS, review) is its verdict, so a retry that ended
    ``rc=0`` after an ``rc=1`` is success; any gate whose last line failed makes the file a failure. No
    ``_DONE`` line means the gate is still in progress (or has not started writing results).
    """
    last: dict[str, bool] = {}
    for match in _DONE.finditer(text or ""):
        rc = match.group(2)
        last[match.group(1).upper()] = rc is not None and int(rc) == 0
    if not last:
        return "in_progress"
    return "success" if all(last.values()) else "failure"


def parse_status_file(path: Path | str) -> WatchState:
    """The verdict of one status file; only its last MAX_READ_BYTES are read (the newest lines)."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - MAX_READ_BYTES))
            text = handle.read(MAX_READ_BYTES).decode(errors="replace")
    except OSError:
        return "in_progress"
    return parse_watch_text(text)


def live_behind_candidate(live: str | None, candidate: str | None) -> bool:
    """True when *live* is still behind *candidate* (version or unequal SHA)."""
    if not live or not candidate:
        return False
    live, candidate = live.strip(), candidate.strip()
    if not live or not candidate or live == candidate:
        return False
    # a SHA pair first: "9abcdef" vs "1abcdef" are two commits, not versions 9 and 1
    if _is_sha(live) and _is_sha(candidate):
        return live.lower() != candidate.lower()
    live_ver, cand_ver = _version_tuple(live), _version_tuple(candidate)
    if live_ver is not None and cand_ver is not None:
        return live_ver < cand_ver
    return live != candidate


def _is_sha(value: str) -> bool:
    # all digits is more likely a number than an abbreviated SHA
    return bool(_SHA.fullmatch(value)) and not value.isdigit()


def _version_tuple(value: str) -> tuple[int, ...] | None:
    match = _VER.fullmatch(value)
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".tox"}


def _status_files(root: Path) -> list[Path]:
    """Regular status files under *root*: at most MAX_DEPTH levels down and MAX_ENTRIES entries looked at; links,
    FIFOs and devices are skipped (never followed or opened)."""
    found: list[Path] = []
    seen = 0
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        folder, depth = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            seen += 1
            if seen > MAX_ENTRIES:
                return found
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in _SKIP_DIRS and depth < MAX_DEPTH:
                        stack.append((Path(entry.path), depth + 1))
                elif entry.is_file(follow_symlinks=False) and _STATUS_NAME.match(entry.name) \
                        and Path(entry.name).suffix in (".log", ".txt", ""):
                    found.append(Path(entry.path))
            except OSError:
                continue
    return found


def blocking_reason(
    workspace: Path | str | None,
    *,
    live: str | None = None,
    candidate: str | None = None,
) -> str | None:
    """Why a quiet "nothing new" end is refused: a started AWS/review gate failed or is still running (the status
    file is named), or live is behind the candidate. None when nothing blocks.

    *live* / *candidate* may be passed in, or read from ``LIVE`` / ``CANDIDATE`` (or ``LIVE_SHA`` /
    ``CANDIDATE_SHA``, ``LIVE_VERSION`` / ``CANDIDATE_VERSION``) files in *workspace* when those exist.
    A status file with no result line yet counts as still running.
    """
    root = Path(workspace) if workspace else None
    if live is None and root is not None:
        live = _read_optional(root, ("LIVE", "LIVE_SHA", "LIVE_VERSION"))
    if candidate is None and root is not None:
        candidate = _read_optional(root, ("CANDIDATE", "CANDIDATE_SHA", "CANDIDATE_VERSION"))
    if live_behind_candidate(live, candidate):
        return f"live {live} is still behind the candidate {candidate}"
    if root is None or not root.is_dir():
        return None
    for path in sorted(_status_files(root)):
        state = parse_status_file(path)
        if state == "failure":
            return f"{path.relative_to(root)} shows a failed gate"
        if state == "in_progress":
            return f"{path.relative_to(root)} shows a gate still in progress"
    return None


def workspace_blocks_nothing_new(
    workspace: Path | str | None,
    *,
    live: str | None = None,
    candidate: str | None = None,
) -> bool:
    """True if a started AWS/review gate failed or is still running, or live is behind the candidate."""
    return blocking_reason(workspace, live=live, candidate=candidate) is not None


def _read_optional(root: Path, names: tuple[str, ...]) -> str | None:
    for name in names:
        path = root / name
        try:
            text = path.read_text().strip()
        except OSError:
            continue
        if text:
            return text.splitlines()[0].strip()
    return None

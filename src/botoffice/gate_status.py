"""Parse AWS / review watch status so a failed or unfinished gate is never success.

Watch scripts used to treat a line like ``REVIEW_DONE`` as success even when
``rc=1``, or when no ``rc=`` was recorded. Success requires an explicit ``rc=0``.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

WatchState = Literal["success", "failure", "in_progress"]

# AWS_DONE rc=0 2026-12-06T13:08:12Z   REVIEW_DONE rc=1
# REVIEW_DONE with no rc is not success. The rc must be a complete integer token: "rc=0.1" or "rc=0oops"
# is not a return code, so the line counts as having none (failure). A plain full stop or comma after it is fine.
_DONE = re.compile(r"\b((?:AWS|REVIEW)_DONE)(?:\s+rc=([+-]?\d+)(?!\w|\.\d))?", re.IGNORECASE)
_SHA = re.compile(r"[0-9a-f]{7,40}", re.IGNORECASE)
# the whole value must be a version ("1.2.2", "v1.2.2"): "9abcdef" is not version 9
_VER = re.compile(r"v?(\d+(?:\.\d+)*)", re.IGNORECASE)
_STATUS_NAME = re.compile(r"(?i)^(AWS|REVIEW)-?STATUS")


def parse_watch_text(text: str | None) -> WatchState:
    """Classify a status log.

    ``AWS_DONE rc=0`` / ``REVIEW_DONE rc=0`` is success. Any ``_DONE`` line
    with a missing rc or ``rc!=0`` is failure. No ``_DONE`` line means the
    gate is still in progress (or has not started writing results).
    """
    failed = False
    succeeded = False
    for match in _DONE.finditer(text or ""):
        rc = match.group(2)
        if rc is None or int(rc) != 0:
            failed = True
        else:
            succeeded = True
    if failed:
        return "failure"
    if succeeded:
        return "success"
    return "in_progress"


def parse_status_file(path: Path | str) -> WatchState:
    try:
        text = Path(path).read_text(errors="replace")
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
    found: list[Path] = []
    try:
        for dirpath, dirnames, filenames in root.walk():
            dirnames[:] = [name for name in dirnames if name not in _SKIP_DIRS]
            for name in filenames:
                if not (_STATUS_NAME.match(name) and Path(name).suffix in (".log", ".txt", "")):
                    continue
                found.append(dirpath / name)
    except AttributeError:
        # Path.walk is 3.12+; this project already requires 3.12, but keep a fallback
        try:
            for path in root.rglob("*"):
                if any(part in _SKIP_DIRS for part in path.parts):
                    continue
                if path.is_file() and _STATUS_NAME.match(path.name) and path.suffix in (".log", ".txt", ""):
                    found.append(path)
        except OSError:
            return []
    except OSError:
        return []
    return found


def workspace_blocks_nothing_new(
    workspace: Path | str | None,
    *,
    live: str | None = None,
    candidate: str | None = None,
) -> bool:
    """True if a started AWS/review gate failed or is still running, or live is behind the candidate.

    *live* / *candidate* may be passed in, or read from ``LIVE`` / ``CANDIDATE``
    (or ``LIVE_SHA`` / ``CANDIDATE_SHA``, ``LIVE_VERSION`` / ``CANDIDATE_VERSION``)
    files in *workspace* when those exist.
    """
    root = Path(workspace) if workspace else None
    if live is None and root is not None:
        live = _read_optional(root, ("LIVE", "LIVE_SHA", "LIVE_VERSION"))
    if candidate is None and root is not None:
        candidate = _read_optional(root, ("CANDIDATE", "CANDIDATE_SHA", "CANDIDATE_VERSION"))
    if live_behind_candidate(live, candidate):
        return True
    if root is None or not root.is_dir():
        return False
    for path in _status_files(root):
        if parse_status_file(path) in ("failure", "in_progress"):
            return True
    return False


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

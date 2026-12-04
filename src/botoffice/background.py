"""Usage fixes (owner, Dec 2 2026, item 7): is a bot's background job still running? Model-free, cheap.

The stall sweep asks this before it wakes a bot (or its lead) about a stall: a bot with a live background job
(a test pass under ``systemd-run --user``, a Railway job it follows, a long build) is waiting on it, not stalled.

Signals, each best effort (one that cannot be read says nothing):

* processes: a live process (not a zombie, started in the last ``MAX_AGE_HOURS``) that carries the bot's
  marker ``BOT_OFFICE_BOT_ID=<bot id>`` (every process a bot's turn starts inherits it, also ``nohup``/``setsid``
  children and ``railway`` CLI runs), or whose working directory is in the bot's own directory or in the
  workspace of one of its recent turns;
* systemd ``--user`` units: a running service or scope, active for at most ``MAX_AGE_HOURS`` (by
  ``ActiveEnterTimestamp``; an unreadable time counts as recent), whose name or description names the bot (its
  id, the first 8 characters of it, or its name as a dash-separated slug such as ``mpg-worker-1``), or whose
  working directory is in the bot's directory or one of its turn workspaces (one ``systemctl --user`` list and
  one ``show`` per sweep pass, 5 s limit each).

Whatever this sees, the stall sweep wakes the bot anyway once the same stall has been skipped for a live
background job for ``stall_sweep.BACKGROUND_SKIP_HOURS`` (24 h): a long-lived unit or a hung process never hides
a stall for good.

Pending background watches (``bot-task watch``) are checked by the sweep itself, in the database: such a watch
wakes the bot when its job ends. There are no Railway lock or status files Bot-Office could read: a Railway job
counts when a process of the bot follows it (``railway logs``/``railway run`` ...) or a watch waits on it.
"""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path

PROC = Path("/proc")
MAX_AGE_HOURS = 24  # an older process (a dev server left running) does not hide a stall forever
SYSTEMCTL_SECONDS = 5


def slug(name: str) -> str:
    """"MPG Worker 1 (BO)" -> "mpg-worker-1" (the "(BO)" tag dropped)."""
    name = re.sub(r"\(\s*bo\s*\)", " ", name, flags=re.IGNORECASE)
    return "-".join(re.findall(r"[a-z0-9]+", name.lower()))


def _names_bot(text: str, bot_id: str, bot_name: str) -> bool:
    lowered = text.lower()
    if bot_id.lower() in lowered or re.search(rf"(?<![0-9a-f]){re.escape(bot_id[:8].lower())}(?![0-9a-f])", lowered):
        return True
    tag = slug(bot_name)
    if not tag:
        return False
    flat = "-".join(re.findall(r"[a-z0-9]+", lowered))
    return re.search(rf"(?:^|-){re.escape(tag)}(?:-|$)", flat) is not None


def _in_dirs(path: str, dirs: Iterable[Path]) -> bool:
    path = os.path.normpath(path)
    return any(path == os.path.normpath(d) or path.startswith(os.path.normpath(d) + "/") for d in dirs)


def _boot_time(proc: Path) -> float | None:
    with contextlib.suppress(OSError, ValueError):
        for line in (proc / "stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    return None


def _process_age_ok(pid: str, proc: Path, boot: float | None, now: float) -> bool:
    """Alive (not a zombie) and started within MAX_AGE_HOURS (unknown start time: counted)."""
    try:
        stat = (proc / pid / "stat").read_text()
    except OSError:
        return False
    fields = stat[stat.rfind(")") + 2:].split()
    if not fields or fields[0] in ("Z", "X"):
        return False
    if boot is None:
        return True
    with contextlib.suppress(IndexError, ValueError):
        started = boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")
        return now - started <= MAX_AGE_HOURS * 3600
    return True


def processes(bot_id: str, dirs: list[Path], proc: Path = PROC, now: float | None = None) -> list[str]:
    """Live processes of the bot: "<command> (pid N)" each."""
    marker = f"BOT_OFFICE_BOT_ID={bot_id}".encode()
    boot, stamp, found = _boot_time(proc), now or time.time(), []
    try:
        entries = [entry.name for entry in proc.iterdir() if entry.name.isdigit()]
    except OSError:
        return []
    for pid in entries:
        if int(pid) == os.getpid():
            continue
        ours = False
        with contextlib.suppress(OSError):
            ours = marker in (proc / pid / "environ").read_bytes().split(b"\0")
        if not ours and dirs:
            with contextlib.suppress(OSError):
                ours = _in_dirs(os.readlink(proc / pid / "cwd"), dirs)
        if ours and _process_age_ok(pid, proc, boot, stamp):
            command = ""
            with contextlib.suppress(OSError):
                command = (proc / pid / "comm").read_text().strip()
            found.append(f"{command or 'process'} (pid {pid})")
    return found


def _systemctl(*args: str) -> str:
    tool = shutil.which("systemctl")
    if tool is None:
        return ""
    try:
        done = subprocess.run([tool, "--user", "--no-pager", *args], capture_output=True, text=True,
                              timeout=SYSTEMCTL_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


_MONTHS = {name: i for i, name in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                               "nov", "dec"), 1)}


def _unit_started(value: str) -> float | None:
    """``ActiveEnterTimestamp`` ("Thu 2026-12-03 04:46:58 CET", or "@1764733618" with ``--timestamp=unix``) as epoch
    seconds; None if empty or unreadable. The zone name is not resolved: systemctl prints the host's local zone,
    which is the zone this process uses too."""
    value = value.strip()
    if not value or value == "n/a":
        return None
    if value.startswith("@"):
        with contextlib.suppress(ValueError):
            return float(value[1:])
        return None
    match = re.search(r"(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})", value)
    if match is None:
        return None
    with contextlib.suppress(ValueError, OverflowError):
        return time.mktime(tuple(int(part) for part in match.groups()) + (0, 0, -1))
    return None


def running_units(run=None) -> list[dict[str, str]]:
    """Running ``systemd --user`` services and scopes: {"id", "description", "cwd", "started"} each ([] if
    unreadable; "started": epoch seconds as text, "" if unknown)."""
    run = run or _systemctl
    listing = run("list-units", "--type=service", "--type=scope", "--state=running", "--plain", "--no-legend")
    units: dict[str, dict[str, str]] = {}
    for line in listing.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 4 and parts[0].endswith((".service", ".scope")):
            units[parts[0]] = {"id": parts[0], "description": parts[4] if len(parts) > 4 else "", "cwd": "",
                               "started": ""}
    if units:
        current: dict[str, str] = {}
        for line in (run("show", "-p", "Id", "-p", "WorkingDirectory", "-p", "ActiveEnterTimestamp", *units)
                     + "\n").splitlines():
            key, _, value = line.partition("=")
            if key == "Id":
                current = units.get(value, {})
            elif key == "WorkingDirectory" and current:
                current["cwd"] = value.lstrip("!-")
            elif key == "ActiveEnterTimestamp" and current:
                started = _unit_started(value)
                current["started"] = "" if started is None else repr(started)
    return list(units.values())


def _unit_age_ok(unit: dict[str, str], now: float) -> bool:
    """Active for at most MAX_AGE_HOURS (an unknown start time: counted)."""
    try:
        started = float(unit.get("started") or "")
    except ValueError:
        return True
    return now - started <= MAX_AGE_HOURS * 3600


def units_of(bot_id: str, bot_name: str, dirs: list[Path], units: list[dict[str, str]],
             now: float | None = None) -> list[str]:
    stamp = time.time() if now is None else now
    return [f"unit {unit['id']}" for unit in units
            if _unit_age_ok(unit, stamp)
            and (_names_bot(unit["id"], bot_id, bot_name) or _names_bot(unit.get("description", ""), bot_id, bot_name)
                 or (unit.get("cwd") and _in_dirs(unit["cwd"], dirs)))]


class Probe:
    """One sweep pass: the unit list is read once (lazily, only if a bot is asked about)."""

    def __init__(self, data_dir: Path | None = None, proc: Path = PROC, run=None):
        self.data_dir, self.proc, self.run = data_dir, proc, run
        self._units: list[dict[str, str]] | None = None

    def dirs(self, bot_id: str, job_ids: Iterable[str]) -> list[Path]:
        if self.data_dir is None:
            return []
        return [self.data_dir / "bots" / bot_id, *(self.data_dir / "workspaces" / job for job in job_ids)]

    def live(self, bot_id: str, bot_name: str, job_ids: Iterable[str] = ()) -> list[str]:
        """What of the bot is running in the background (empty: nothing seen)."""
        dirs = self.dirs(bot_id, job_ids)
        found = processes(bot_id, dirs, self.proc)
        if self._units is None:
            self._units = running_units(self.run)
        return found + units_of(bot_id, bot_name, dirs, self._units)

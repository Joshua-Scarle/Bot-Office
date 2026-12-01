"""0.12.79: bot work runs at a lower CPU and I/O priority than the controller.

Dec 1 2026: /healthz and the permission gate timed out for ~36 minutes because bot jobs (a pytest on
~4 cores, two training scripts) and an orphaned regex self-test child starved the controller of
CPU. Bot jobs share the controller's systemd cgroup, so unit-level CPUWeight cannot tell them
apart; instead every child the controller starts for bot work gets, before exec:

- ``nice`` raised by BOT_OFFICE_JOB_NICE steps (default 10, clamped to 19) above the controller's
  own, inherited by everything the bot runs;
- I/O priority best-effort, lowest level (ionice -c2 -n7) where the kernel supports it;

and bounded helper children (the regex self-tests) additionally get their own session, a hard
RLIMIT_CPU and PR_SET_PDEATHSIG, so they can neither outlive the controller nor spin for days.
Nothing here needs root; every step that the platform refuses is skipped silently.
"""
from __future__ import annotations

import contextlib
import ctypes
import os
import platform
import resource
import signal
import subprocess
from collections.abc import Callable, Sequence

ENV = "BOT_OFFICE_JOB_NICE"
JOB_NICE_DEFAULT = 10
NICE_MAX = 19

_IOPRIO_CLASS_BE = 2
_IOPRIO_LEVEL_LOW = 7
_IOPRIO_WHO_PROCESS = 1
_IOPRIO_CLASS_SHIFT = 13
_SYS_IOPRIO_SET = {"x86_64": 251, "aarch64": 30, "i686": 289, "i386": 289}.get(platform.machine())
_PR_SET_PDEATHSIG = 1

# resolved once in the controller: the child after fork() must not import or look anything up
try:
    _LIBC = ctypes.CDLL(None, use_errno=True)
    _syscall = _LIBC.syscall
    _prctl = _LIBC.prctl
except (OSError, AttributeError):  # pragma: no cover - non-glibc platforms
    _syscall = _prctl = None


def job_nice(environ: dict[str, str] | None = None) -> int:
    """How many nice steps bot work runs below the controller (BOT_OFFICE_JOB_NICE, 0..19);
    anything unparsable or out of range falls back to the default."""
    raw = (os.environ if environ is None else environ).get(ENV)
    if raw is None or not raw.strip():
        return JOB_NICE_DEFAULT
    try:
        value = int(raw.strip())
    except ValueError:
        return JOB_NICE_DEFAULT
    return value if 0 <= value <= NICE_MAX else JOB_NICE_DEFAULT


def target_nice(increment: int | None = None) -> int:
    """The absolute nice a job child gets: the controller's own plus the increment, at most 19."""
    step = job_nice() if increment is None else increment
    return min(NICE_MAX, os.getpriority(os.PRIO_PROCESS, 0) + step)


def _lower_io() -> None:
    if _syscall is None or _SYS_IOPRIO_SET is None:
        return
    value = (_IOPRIO_CLASS_BE << _IOPRIO_CLASS_SHIFT) | _IOPRIO_LEVEL_LOW
    _syscall(_SYS_IOPRIO_SET, _IOPRIO_WHO_PROCESS, 0, value)  # failure ignored: best effort


def _apply(nice: int) -> None:
    with contextlib.suppress(OSError):
        if os.getpriority(os.PRIO_PROCESS, 0) < nice:
            os.setpriority(os.PRIO_PROCESS, 0, nice)
    _lower_io()


def job_preexec(increment: int | None = None) -> Callable[[], None]:
    """A preexec_fn for a bot job child: lower CPU and I/O priority. The target is computed here,
    in the controller, so the forked child only makes two system calls."""
    nice = target_nice(increment)
    return lambda: _apply(nice)


def bounded_preexec(cpu_seconds: int, increment: int | None = None) -> Callable[[], None]:
    """job_preexec plus a hard CPU limit (SIGXCPU at *cpu_seconds*, SIGKILL a second later) and
    SIGKILL when the parent dies, for short helper children whose work is bounded."""
    nice = target_nice(increment)
    limit = max(1, int(cpu_seconds))

    def setup() -> None:
        _apply(nice)
        with contextlib.suppress(OSError, ValueError):
            resource.setrlimit(resource.RLIMIT_CPU, (limit, limit + 1))
        if _prctl is not None:
            _prctl(_PR_SET_PDEATHSIG, int(signal.SIGKILL), 0, 0, 0)
    return setup


def run_bounded(argv: Sequence[str], *, timeout: float, cpu_seconds: int, input: bytes | None = None,
                check: bool = False, **options) -> subprocess.CompletedProcess:
    """subprocess.run for a bounded helper: own session, lower priority, CPU rlimit, dies with its
    parent; on timeout the whole process group is killed before TimeoutExpired is re-raised."""
    proc = subprocess.Popen(list(argv), stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                            preexec_fn=bounded_preexec(cpu_seconds), **options)  # noqa: PLW1509 - syscalls only
    try:
        stdout, stderr = proc.communicate(input, timeout=timeout)
    except BaseException:
        kill_group(proc)
        raise
    done = subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
    if check:
        done.check_returncode()
    return done


def kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL the child's process group (it leads its own session) and reap the child."""
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    proc.communicate()

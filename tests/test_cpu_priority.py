"""0.12.79: bot jobs run below the controller's CPU priority; regex self-test children are bounded."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from botoffice import approval_classes, priority
from botoffice.domain import Job, JobStatus
from botoffice.providers.codex import CodexAdapter

FAKE_CLI = textwrap.dedent(f"""\
    #!{sys.executable}
    import json, os, subprocess, sys
    child = subprocess.run([sys.executable, "-c", "import os; print(os.getpriority(os.PRIO_PROCESS, 0))"],
                           capture_output=True, text=True, check=True).stdout.strip()
    print(json.dumps({{"nice": os.getpriority(os.PRIO_PROCESS, 0), "child": int(child)}}), flush=True)
""")


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def _fake_cli(tmp_path: Path) -> Path:
    path = tmp_path / "fake-cli"
    path.write_text(FAKE_CLI)
    path.chmod(0o755)
    return path


def _nices(stdout: bytes) -> dict:
    return json.loads(stdout.decode().strip().splitlines()[-1])


def test_job_process_gets_configured_nice_and_child_inherits(monkeypatch, tmp_path):
    monkeypatch.setenv(priority.ENV, "3")
    own = os.getpriority(os.PRIO_PROCESS, 0)
    adapter = CodexAdapter(executable=str(_fake_cli(tmp_path)))
    job = Job(id=uuid4(), prompt="p", status=JobStatus.RUNNING, created_at=datetime.now())
    code, stdout, _ = asyncio.run(adapter._exec([], tmp_path, 30, job))
    assert code == 0
    got = _nices(stdout)
    expected = min(19, own + 3)
    assert got == {"nice": expected, "child": expected}
    assert os.getpriority(os.PRIO_PROCESS, 0) == own  # the controller keeps its priority


def test_short_cli_commands_run_at_job_nice_too(monkeypatch, tmp_path):
    monkeypatch.setenv(priority.ENV, "2")
    own = os.getpriority(os.PRIO_PROCESS, 0)
    got = asyncio.run(CodexAdapter(executable=str(_fake_cli(tmp_path))).capture_bytes(()))
    assert got is not None and got[0] == 0
    assert _nices(got[1])["nice"] == min(19, own + 2)
    assert os.getpriority(os.PRIO_PROCESS, 0) == own


def test_io_priority_lowered_where_supported(tmp_path):
    done = subprocess.run(["cat", "/proc/self/io"], capture_output=True, check=False,
                          preexec_fn=priority.job_preexec(1))
    assert done.returncode in (0, 1)  # smoke: the preexec never breaks a spawn
    if sys.platform.startswith("linux") and priority._SYS_IOPRIO_SET is not None:
        probe = textwrap.dedent("""
            import ctypes, platform
            nr = {"x86_64": 252, "aarch64": 31}.get(platform.machine())
            print(ctypes.CDLL(None).syscall(nr, 1, 0) if nr else -1)""")
        out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False,
                             preexec_fn=priority.job_preexec(1)).stdout.strip()
        if out != "-1":
            assert int(out) == (2 << 13) | 7


@pytest.mark.parametrize("raw", ["abc", "-5", "20", "99", "", " ", "1.5"])
def test_bad_job_nice_falls_back_to_default(raw):
    assert priority.job_nice({priority.ENV: raw}) == priority.JOB_NICE_DEFAULT


def test_job_nice_parses_valid_values():
    assert priority.job_nice({}) == 10
    assert priority.job_nice({priority.ENV: " 0 "}) == 0
    assert priority.job_nice({priority.ENV: "19"}) == 19


def test_bounded_child_dies_under_cpu_rlimit():
    spin = [sys.executable, "-I", "-c", "while True: pass"]
    started = time.monotonic()
    done = priority.run_bounded(spin, timeout=60, cpu_seconds=1)
    assert done.returncode in (-signal.SIGXCPU, -signal.SIGKILL)
    assert time.monotonic() - started < 30


def test_self_test_child_runs_at_job_nice_with_rlimit(monkeypatch):
    seen = {}
    real = priority.run_bounded

    def spy(argv, **kwargs):
        seen.update(kwargs)
        return real(argv, **kwargs)

    monkeypatch.setattr(priority, "run_bounded", spy)
    approval_classes._self_test("abc", 0)
    assert seen["cpu_seconds"] == approval_classes.SELF_TEST_CPU_SECONDS <= 10
    with pytest.raises(approval_classes.ApprovalClassError, match="too slow"):
        approval_classes._self_test(r"^(\s*)*$", 0)


def test_self_test_timeout_kills_whole_group(monkeypatch):
    pids = []
    real_popen = subprocess.Popen

    class Recording(real_popen):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            pids.append(self.pid)

    monkeypatch.setattr(priority.subprocess, "Popen", Recording)
    with pytest.raises(approval_classes.ApprovalClassError):
        approval_classes._self_test(r"^(\s*)*$", 0)
    assert pids and not _alive(pids[0])
    with pytest.raises(ProcessLookupError):
        os.killpg(pids[0], 0)


def test_self_test_child_not_left_running_when_parent_killed(tmp_path):
    pid_file = tmp_path / "child.pid"
    parent = textwrap.dedent(f"""
        import subprocess, sys
        sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / "src")!r})
        from botoffice import approval_classes, priority
        approval_classes.SELF_TEST_SECONDS = 120
        approval_classes.SELF_TEST_CPU_SECONDS = 120
        real = subprocess.Popen
        class Recording(real):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                open({str(pid_file)!r}, "w").write(str(self.pid))
        priority.subprocess.Popen = Recording
        approval_classes._self_test(r"^(\\s*)*$", 0)
    """)
    proc = subprocess.Popen([sys.executable, "-c", parent], start_new_session=True)
    try:
        deadline = time.monotonic() + 60
        while not (pid_file.exists() and pid_file.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        child = int(pid_file.read_text())
        assert _alive(child)
        assert os.getpgid(child) == child  # its own session / process group
    finally:
        proc.kill()
        proc.wait()
    deadline = time.monotonic() + 10
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(child)

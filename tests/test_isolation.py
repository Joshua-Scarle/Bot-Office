"""0.12.48: the suite never touches the live desk, even when a bot job runs it (live_isolation.py)."""
import os
import socket
import subprocess
from pathlib import Path

import pytest

import live_isolation
from botoffice.config import Settings



def _live_data() -> Path:
    """The main checkout's data dir (a worktree's git common dir sits in the main checkout)."""
    here = Path(__file__).resolve().parent.parent
    try:
        common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=here,
                                capture_output=True, text=True, check=True).stdout.strip()
        return (Path(common).parent / "data").resolve()
    except (OSError, subprocess.CalledProcessError):
        return (here / "data").resolve()


LIVE_DATA = _live_data()
SUITE_KNOBS = ("BOT_OFFICE_VOICE_FAKE", "BOT_OFFICE_DONE_NEEDS_EVIDENCE", "BOT_OFFICE_MIN_FREE_GB")


def test_no_job_environment_reaches_the_tests():
    allowed = set(live_isolation.SET_BY_ISOLATION) | set(SUITE_KNOBS) | {"GIT_CONFIG_NOSYSTEM"}
    leaked = [name for name in os.environ
              if (name.startswith(live_isolation.STRIP_PREFIXES) or name in live_isolation.STRIP_NAMES)
              and not name.startswith(live_isolation.KEEP_PREFIXES) and name not in allowed]
    assert leaked == []
    for name in ("BOT_OFFICE_AGENT_TOKEN", "BOT_OFFICE_API_URL", "BOT_OFFICE_GATE_FILE", "BOT_OFFICE_JOB_ID",
                 "CLAUDE_CODE_MESSAGING_TOKEN", "GIT_CONFIG_COUNT"):
        assert name not in os.environ


def test_scrub_drops_a_bot_jobs_environment(tmp_path):
    shims = tmp_path / "bin"
    shims.mkdir()
    (shims / live_isolation.SHIM).write_text("")
    job = {"BOT_OFFICE_AGENT_TOKEN": "x", "BOT_OFFICE_API_URL": "http://127.0.0.1:9911", "AGENTDESK_BOT_ID": "b",
           "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hookspath", "GIT_CONFIG_VALUE_0": "/live/hooks",
           "CLAUDE_CODE_MESSAGING_TOKEN": "y", "BOT_OFFICE_TEST_HOST_CGROUP": "scope",
           "PATH": os.pathsep.join([str(shims), "/usr/bin"])}
    live_isolation.scrub_environment(job)
    assert job.pop("PATH") == "/usr/bin"
    assert job.pop("BOT_OFFICE_TEST_HOST_CGROUP") == "scope"
    assert set(job) == set(live_isolation.SET_BY_ISOLATION) | {"GIT_CONFIG_NOSYSTEM"}
    assert 9911 in live_isolation.LIVE_PORTS


def test_settings_point_at_a_throwaway_data_dir():
    settings = Settings.from_env()
    assert settings.token == "test-token" and settings.private_dir is None
    for path in (settings.data_dir, settings.control_dir):
        assert not str(path.resolve()).startswith(str(LIVE_DATA))


def test_no_guard_shim_on_path():
    for entry in os.environ["PATH"].split(os.pathsep):
        assert not (Path(entry) / live_isolation.SHIM).exists(), entry


def test_spawned_git_sees_no_live_hooks(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    hooks = subprocess.run(["git", "config", "--get", "core.hookspath"], cwd=tmp_path,
                           capture_output=True, text=True, check=False)
    assert hooks.stdout.strip() == ""


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_the_live_api_port_is_refused(host):
    with socket.socket() as sock, pytest.raises(ConnectionRefusedError):
        sock.connect((host, 8787))
    with socket.socket() as sock:
        assert sock.connect_ex((host, 8787)) != 0

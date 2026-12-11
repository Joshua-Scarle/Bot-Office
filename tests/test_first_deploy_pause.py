"""Safety checks for the first-deploy restart gate."""
import os
from pathlib import Path
import sqlite3
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "first_deploy_pause.sh"


@pytest.mark.parametrize("status,kind,deadline,allowed", [
    ("running", "auto_cap", "2099-01-01T00:00:00+00:00", False),
    ("queued", None, None, False),
    ("queued", None, "2000-01-01T00:00:00+00:00", False),
    ("queued", None, "2099-01-01T00:00:00+00:00", True),
    ("queued", "auto_cap", "2000-01-01T00:00:00+00:00", True),
    ("queued", "auto_cap", None, True),
    ("queued", "usage_limit", "2000-01-01T00:00:00+00:00", False),
    ("queued", "usage_limit", "2099-01-01T00:00:00+00:00", True),
    ("completed", None, None, True),
])
def test_restart_gate(tmp_path, status, kind, deadline, allowed):
    run_gate(tmp_path, status, kind, deadline, True, allowed)


def test_restart_requires_scheduler_acknowledgement(tmp_path):
    run_gate(tmp_path, "queued", "auto_cap", None, False, False)


def run_gate(tmp_path, status, kind, deadline, acknowledged, allowed):
    db = sqlite3.connect(tmp_path / "agentdesk.sqlite3")
    db.execute("CREATE TABLE jobs (status TEXT, failure_kind TEXT, not_before TEXT)")
    db.execute("INSERT INTO jobs VALUES (?, ?, ?)", (status, kind, deadline))
    db.commit()
    db.close()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls"
    systemctl = bindir / "systemctl"
    systemctl.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{calls}"\n')
    systemctl.chmod(0o755)
    curl = bindir / "curl"
    paused = "true" if acknowledged else "false"
    curl.write_text('#!/bin/sh\nprintf \'%s\\n\' \'{"ok":true,"pause_requested":true,"paused":' + paused + '}\'\n')
    curl.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
           "BOT_OFFICE_DATA_DIR": str(tmp_path), "BOT_OFFICE_QUIESCE_SECONDS": "0",
           "BOT_OFFICE_RECHECK_SECONDS": "0"}
    result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=10)
    assert (result.returncode == 0) is allowed, result.stderr
    assert (tmp_path / "PAUSE").exists() is allowed
    assert calls.read_text().splitlines() == ["--user stop bot-office", "--user start bot-office"] if allowed else not calls.exists()


def test_existing_pause_is_preserved(tmp_path):
    db = sqlite3.connect(tmp_path / "agentdesk.sqlite3")
    db.execute("CREATE TABLE jobs (status TEXT, failure_kind TEXT, not_before TEXT)")
    db.close()
    pause = tmp_path / "PAUSE"
    pause.write_text("existing")
    result = subprocess.run(["bash", str(SCRIPT)], env={**os.environ, "BOT_OFFICE_DATA_DIR": str(tmp_path)}, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert pause.read_text() == "existing"

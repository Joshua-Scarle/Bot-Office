"""Unit tests for aws-exp with a fake AWS CLI layer: no AWS call, no AWS credentials or profiles are read.

Shared helpers live in awsexp_testlib.py (import them from there, never `from conftest`)."""
import os
import subprocess

import pytest
# awsexp_testlib first: it puts ops/aws-exp on sys.path for `aws_exp`
from awsexp_testlib import TEMPLATE, FakeAws, _no_subprocess

from aws_exp import alerts, approvals, cli


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Never reach the real account, credentials, Bot-Office or the real approval dir."""
    monkeypatch.setenv("AWS_PROFILE", "aws-exp-unit-test-no-such-profile")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent/aws-exp-test-config")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent/aws-exp-test-credentials")
    monkeypatch.setenv("AWS_EXP_AWS_BIN", "/nonexistent/aws")
    alerts.set_state_dir_for_tests(tmp_path / "state")  # the only way to move the fixed state dir
    monkeypatch.setattr(alerts, "STATE_DIR", tmp_path / "no-such-real-state")  # belt and braces
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_EXP_OWNER",
              "BOT_OFFICE_AGENT_TOKEN", "BOT_OFFICE_BOT_NAME", "BOT_OFFICE_API_URL"):
        monkeypatch.delenv(k, raising=False)
    top = tmp_path / "trust"
    adir = top / "etc" / "bot-office" / "aws-exp" / "approvals"
    adir.mkdir(parents=True)
    for d in (top, *adir.relative_to(top).parents, adir.relative_to(top)):
        os.chmod(top / d, 0o755)
    monkeypatch.setattr(approvals, "TRUST_TOP", top)
    monkeypatch.setattr(approvals, "APPROVAL_DIR", adir)
    monkeypatch.setattr(approvals, "TRUSTED_UID", os.getuid())
    monkeypatch.setattr(alerts, "_post", lambda *a, **k: pytest.fail("unexpected Bot-Office call"))
    monkeypatch.setattr(subprocess, "run", _no_subprocess(subprocess.run))
    # sudo posture: a user without sudo unless a test says otherwise (tests never run real sudo)
    monkeypatch.setattr(approvals, "_sudo_list", lambda: (1, "Sorry, user test may not run sudo on host.\n"))
    # a launch with no free Spot slot exits at once in tests unless a test sets a wait (and never sleeps long)
    monkeypatch.setattr(cli, "DEFAULT_QUOTA_WAIT_MIN", 0)
    monkeypatch.setattr(cli, "QUOTA_POLL_SECS", 0.01)
    # Most tests exercise approvals as they work after bots move to their own Unix user without sudo (the flag
    # flipped, posture "no sudo" above). Tests of today's fail-closed default set it back to False.
    monkeypatch.setattr(approvals, "REQUIRE_SUDO_SEPARATION", True)
    yield
    alerts.set_state_dir_for_tests(None)


@pytest.fixture
def cfg_text():
    return TEMPLATE.replace('account_id = ""', 'account_id = "123456789012"').replace(
        'bucket = ""', 'bucket = "printpilot-exp-test"')


@pytest.fixture
def fake(monkeypatch, tmp_path, cfg_text):
    f = FakeAws()
    path = tmp_path / "config.toml"
    path.write_text(cfg_text)
    monkeypatch.setenv("AWS_EXP_CONFIG", str(path))
    monkeypatch.setattr(cli, "Aws", lambda profile=None: f)
    f.config_path = path
    return f


@pytest.fixture
def run_cli(capsys):
    def run(*argv):
        rc = cli.main([str(a) for a in argv])
        cap = capsys.readouterr()
        return rc, cap.out, cap.err
    return run


@pytest.fixture
def job_dir(tmp_path):
    d = tmp_path / "job"
    d.mkdir()
    (d / "run_job.sh").write_text("echo hi > $OUT_DIR/x\n")
    return d


import os
from pathlib import Path

import pytest

import live_isolation

live_isolation.isolate()  # first, before any test module or subprocess (see live_isolation.py)

from botoffice.config import Settings  # noqa: E402


@pytest.fixture(autouse=True)
def _allow_fake_voice(monkeypatch):
    # the worker's fake voice engine refuses to run unless the tests opt in
    monkeypatch.setenv("BOT_OFFICE_VOICE_FAKE", "1")


@pytest.fixture(autouse=True)
def _no_disk_floor(monkeypatch):
    # 1.1.17: uploads refuse when free space would drop under 3 GB; a runner with less must not fail every upload test
    # (tests of the guard itself set BOT_OFFICE_MIN_FREE_GB and fake shutil.disk_usage)
    monkeypatch.setenv("BOT_OFFICE_MIN_FREE_GB", "0")


@pytest.fixture(autouse=True)
def _quick_opencode_help(monkeypatch, tmp_path):
    # 1.2.15: OpenCode reads `opencode run --help` before a run; the fake scripts never answer it,
    # so the tests wait 1 s for it instead of 15 (a fake that answers --help gets the 2.x flags)
    from botoffice.providers.opencode import OpenCodeAdapter
    monkeypatch.setattr(OpenCodeAdapter, "run_help_timeout", 1.0)
    # the --help probe runs in the current folder, and some fakes write files there
    monkeypatch.chdir(tmp_path)


def pytest_configure(config):
    config.addinivalue_line("markers", "continuation_defaults: run with the shipped evidence default (on)")


@pytest.fixture(autouse=True)
def _done_without_evidence(request, monkeypatch):
    """0.11.10 makes a task's done need evidence by default. Tests written before it exercise the loop,
    verify turns and status lines, not the evidence gate, so they run with it off; tests/test_continuation.py
    (marked continuation_defaults) runs with the shipped default."""
    if request.node.get_closest_marker("continuation_defaults") is None:
        monkeypatch.setenv("BOT_OFFICE_DONE_NEEDS_EVIDENCE", "off")


@pytest.fixture
def normal_permissions(monkeypatch):
    """0.12.72: the office Permissions setting is YOLO until the owner sets it. Tests of approval cards set it
    to "normal" explicitly, as the owner does in Settings: every store they open gets approval_mode=normal
    when it has none (use with pytestmark = pytest.mark.usefixtures("normal_permissions"))."""
    from botoffice.store import JobStore
    original = JobStore._init_db

    def init_db(self):
        original(self)
        if self.get_meta("approval_mode") is None:
            self.set_meta("approval_mode", "normal")

    monkeypatch.setattr(JobStore, "_init_db", init_db)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data", token="test-token", job_timeout=2)


@pytest.fixture(autouse=True)
def _fake_host_cgroup(monkeypatch, tmp_path_factory):
    """BOT_OFFICE_TEST_HOST_CGROUP=scope|dirty-service makes the host's own cgroup look like an
    SSH session scope or a service cgroup with foreign processes, to prove the suite does not
    depend on where it runs. Tests that pass their own fake /proc are unaffected."""
    mode = os.environ.get("BOT_OFFICE_TEST_HOST_CGROUP")
    if not mode:
        return
    from botoffice import procs

    real = procs.own_cgroup
    fake = None
    if mode == "dirty-service":
        fake = tmp_path_factory.mktemp("cg") / "bot-office.service"
        fake.mkdir()
        (fake / "cgroup.procs").write_text(f"{os.getpid()}\n1\n")

    def own_cgroup(proc=procs.PROC, root=procs.CGROUP_ROOT):
        return fake if proc == procs.PROC else real(proc, root)

    monkeypatch.setattr(procs, "own_cgroup", own_cgroup)


@pytest.fixture(autouse=True)
def _no_real_sudo_review(monkeypatch):
    """0.12.28: tests never start a real `claude -p` reviewer; no answer falls back to the card."""
    from botoffice import sudo_review
    monkeypatch.setattr(sudo_review, "run_claude", lambda prompt, timeout=sudo_review.TIMEOUT: None)


@pytest.fixture(autouse=True)
def _github_repos_are_private(monkeypatch):
    """0.12.45: a push to a public GitHub repo (or one whose visibility is not verified) asks. Tests never
    ask GitHub: every repo reads as private;
    tests about visibility set their own lookup."""
    from botoffice import git_guard, github_access
    monkeypatch.setattr(github_access, "_fetch_visibility", lambda api, owner, repo, token: "private")
    monkeypatch.setattr(git_guard, "visibility_lookup", lambda owner, repo: "private")
    monkeypatch.setattr(github_access.Login, "__call__", lambda self: None)  # no GET /user from tests
    monkeypatch.setattr(github_access, "gh_cli_get", lambda endpoint, jq: None)  # nor the host's gh login


@pytest.fixture
def github_private(monkeypatch):
    """GitHub reports every named repository private, so a named GitHub merge reaches its card (the
    noreply-merge refusal is tested on its own in test_auto_merge.py)."""
    from botoffice import auto_merge
    monkeypatch.setattr(auto_merge.Checker, "private", lambda self, owner, repo: True)


@pytest.fixture(autouse=True)
def _sudo_secure_path(monkeypatch):
    """The sudo review trusts bare program names only under a root-only secure_path; tests assume one
    (test_sudo_review covers the check itself)."""
    from botoffice import sudo_review
    monkeypatch.setattr(sudo_review, "secure_path_ok", lambda: True)


@pytest.fixture(autouse=True)
def _no_public_host(monkeypatch):
    """0.12.52: the host's own BOT_OFFICE_PUBLIC_HOST (passkey sign-in) never leaks into a test."""
    monkeypatch.delenv("BOT_OFFICE_PUBLIC_HOST", raising=False)

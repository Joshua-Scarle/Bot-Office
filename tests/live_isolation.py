"""Isolation from the live desk (0.12.48), applied by conftest.py at import, before any test module or
subprocess.

A bot job runs pytest with the controller's environment: its agent token and API URL, the gate file,
core.hooksPath (GIT_CONFIG_*) and the guard shims first on PATH. Anything the suite spawned (git above
all) inherited that, so a test's `git push` went through the LIVE push guard and raised real approval
cards. `isolate()` drops the job's environment, points the data dir and token at a throwaway dir and
refuses connections to the live API port. Test-only: the live guard and gates are unchanged;
tests/test_isolation.py proves it holds."""
import os
import socket
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

LIVE_PORTS = {8787}
KEEP_PREFIXES = ("BOT_OFFICE_TEST_",)  # the suite's own knobs
STRIP_PREFIXES = ("BOT_OFFICE_", "AGENTDESK_", "GIT_CONFIG_")
STRIP_NAMES = ("CLAUDE_CODE_MESSAGING_TOKEN", "GIT_EDITOR", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS",
               "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
SET_BY_ISOLATION = ("BOT_OFFICE_DATA_DIR", "BOT_OFFICE_TOKEN", "BOT_OFFICE_RULES_SYNC_DIR",
                    "BOT_OFFICE_BACKUP_STATUS")
SHIM = "bot-office-guard-shim"


def _port(url):
    try:
        return urlsplit(url).port
    except ValueError:
        return None


def scrub_environment(environ=os.environ):
    port = _port(environ.get("BOT_OFFICE_API_URL", ""))
    if port:
        LIVE_PORTS.add(port)
    for name in list(environ):
        if name.startswith(KEEP_PREFIXES):
            continue
        if name.startswith(STRIP_PREFIXES) or name in STRIP_NAMES:
            del environ[name]
    # the guard shims (bin/git, bin/gh ... next to bot-office-guard-shim) come off PATH; tests that
    # need them put their own checkout's bin/ in the environment they build
    environ["PATH"] = os.pathsep.join(
        entry for entry in environ.get("PATH", "").split(os.pathsep)
        if entry and not os.path.exists(os.path.join(entry, SHIM)))
    root = Path(tempfile.mkdtemp(prefix="bo-tests-"))
    environ["BOT_OFFICE_DATA_DIR"] = str(root / "data")
    environ["BOT_OFFICE_TOKEN"] = "test-token"
    environ["BOT_OFFICE_RULES_SYNC_DIR"] = str(root / "rules-sync")
    environ["BOT_OFFICE_BACKUP_STATUS"] = str(root / "backup-status.json")
    environ["GIT_CONFIG_NOSYSTEM"] = "1"
    return root


def to_live_api(address):
    return (isinstance(address, tuple) and len(address) >= 2 and address[1] in LIVE_PORTS
            and str(address[0]) in ("127.0.0.1", "localhost", "::1", "0.0.0.0"))


_real_connect, _real_connect_ex = socket.socket.connect, socket.socket.connect_ex


def _guarded_connect(self, address):
    if to_live_api(address):
        raise ConnectionRefusedError(f"tests never talk to the live desk ({address[0]}:{address[1]})")
    return _real_connect(self, address)


def _guarded_connect_ex(self, address):
    if to_live_api(address):
        return 111  # ECONNREFUSED
    return _real_connect_ex(self, address)


def block_live_api():
    socket.socket.connect = _guarded_connect
    socket.socket.connect_ex = _guarded_connect_ex


def isolate():
    root = scrub_environment()
    block_live_api()
    return root

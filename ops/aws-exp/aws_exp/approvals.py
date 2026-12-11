"""Owner approvals for the two actions a bot must never take on its own: a job above the per-job cost cap
(`launch --approval ID`) and reopening launches after the budget stop (`killswitch reset --approval ID`).

An approval is a small JSON file that only root can write:

    /etc/bot-office/aws-exp/approvals/<ID>.json
    {"action": "launch", "max_usd": 12, "max_hours": 10, "expires": "2026-12-05T18:00:00Z"}
    {"action": "killswitch-reset", "expires": "2026-12-05T18:00:00Z"}

Why this and not the Bot-Office API: bots run as the same Unix user as aws-exp, so anything aws-exp could read
to ask the API (the master token) a bot can read too, and an approval row does not record that the owner (not
YOLO, a relay or a batch) decided it. A root-owned file is different: a bot can only write it with sudo, and
Bot-Office treats every sudo command that names a `bot-office` path as a hard stop, which always goes to the
owner's approval card, YOLO or not (rules.py: a sudo hard stop keeps the owner's card). So the owner's card
on the exact `sudo tee` line (whose JSON the owner reads on the card) is the approval, and aws-exp only
trusts the file when the file and every directory above it are root-owned and not group/world-writable,
the file is not a symlink, it names this action, it has not expired, and S3 has no record of it being used.

Limits (README "Owner approvals and sudo"):
- The gate assumes the bot's Unix user has no passwordless sudo. Checked Dec 4 2026 on the VPS: the user every
  bot, the controller and aws-exp run as has `NOPASSWD: ALL`, so any process of that user, e.g. a script
  that runs `sudo tee` without the literal command in a bot's Bash line, can write a root-owned approval.
  So approvals are OFF (fail closed): while REQUIRE_SUDO_SEPARATION is False, read() refuses every approval and
  aws-exp refuses over-cap jobs and the approval-gated kill switch reset (DISABLED_MSG). After bots run as a
  separate Unix user without sudo, set REQUIRE_SUDO_SEPARATION = True: read() then accepts valid approvals, and
  still refuses them all if this user ever has passwordless sudo for everything again (`sudo_posture()`).
- A bot running as the same user can still edit aws-exp's own code. This gate closes the flag path
  (`--allow-cost`, `killswitch reset`), not a bot that rewrites the runner.
The fix for both is the root-owned helper `sbin/aws-exp-approve` with a narrowed sudoers file (README).
"""
import datetime as dt
import json
import os
import re
import shlex
import stat
import subprocess
import time
import uuid
from pathlib import Path

APPROVAL_DIR = Path("/etc/bot-office/aws-exp/approvals")
TRUSTED_UID = 0                 # root; tests point this, TRUST_TOP and APPROVAL_DIR elsewhere
TRUST_TOP = Path("/")           # every directory from here down to APPROVAL_DIR must be root-owned
MAX_VALID_DAYS = 14             # an approval with a later expiry is refused (no standing approvals)
MAX_USD = 46.75                 # 85% of the $55 month: a job above the kill switch line could never launch anyway
MAX_HOURS = 24.0                # cli.CEILINGS hard_max_hours
# False (today) = bots share this Unix user, which has passwordless sudo, so any bot can forge an approval file:
# every approval is refused (fail closed) and over-cap jobs and the kill switch reset are off.
# True = only after bots run as a separate Unix user without sudo (README step 1): approvals work again, and are
# still refused whenever this user has passwordless sudo for everything.
REQUIRE_SUDO_SEPARATION = False
DISABLED_MSG = ("over-cap jobs and killswitch reset are off until bots run as a separate Unix user without sudo; "
                "ask the owner")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{3,63}$")
ACTIONS = ("launch", "killswitch-reset", "line-reset")


class ApprovalError(Exception):
    pass


def enabled():
    """True when owner approvals can be trusted at all (bots no longer share this user's sudo)."""
    return bool(REQUIRE_SUDO_SEPARATION)


def new_id(prefix):
    slug = re.sub(r"[^a-z0-9]+", "-", prefix.lower()).strip("-")[:40] or "ok"
    return f"{slug}-{uuid.uuid4().hex[:6]}"


def owner_command(approval_id, body):
    """The exact line a bot runs to ask the owner (sudo + a bot-office path = the owner's card)."""
    path = APPROVAL_DIR / f"{approval_id}.json"
    text = json.dumps(body, separators=(",", ":"), sort_keys=True)
    return (f"sudo install -d -m 0755 {APPROVAL_DIR} && printf '%s\\n' {shlex.quote(text)} "
            f"| sudo tee {path} >/dev/null")


def _iso(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def request_body(action, hours_valid=24, **fields):
    return {"action": action, **{k: v for k, v in fields.items() if v is not None},
            "expires": _iso(time.time() + hours_valid * 3600)}


def _trusted(st, what):
    if st.st_uid != TRUSTED_UID:
        raise ApprovalError(f"{what} is not owned by root (uid {st.st_uid}); only an approval the owner wrote "
                            "with sudo counts")
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise ApprovalError(f"{what} is group- or world-writable; refusing")


def _check_dirs(path):
    top = Path(TRUST_TOP)
    rel = path.relative_to(top)  # ValueError if APPROVAL_DIR is not under TRUST_TOP: a setup bug
    cur = top
    for part in ("", *rel.parts):
        cur = cur / part if part else cur
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            raise ApprovalError(f"no owner approval directory {path} (nothing has been approved yet)")
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ApprovalError(f"{cur} is not a plain directory; refusing")
        _trusted(st, str(cur))


def read(approval_id, action, now=None, line=None):
    """The approval dict for *approval_id* if it is a valid, unexpired owner approval of *action* (a line-reset
    approval names its budget line and counts for that line only)."""
    if action not in ACTIONS:
        raise ValueError(action)
    if not enabled():  # fail closed: an approval file proves nothing while any bot can become root
        raise ApprovalError(DISABLED_MSG)
    if not ID_RE.match(approval_id or ""):
        raise ApprovalError(f"bad approval id {approval_id!r} (lowercase letters, digits and dashes)")
    _check_dirs(APPROVAL_DIR)
    path = APPROVAL_DIR / f"{approval_id}.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise ApprovalError(f"no owner approval {approval_id} ({path} does not exist)")
    except OSError as e:
        raise ApprovalError(f"cannot open {path}: {e.strerror} (a symlink is refused)")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 4096:
            raise ApprovalError(f"{path} is not a small plain file; refusing")
        _trusted(st, str(path))
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ApprovalError(f"{path} is not valid JSON")
    if not isinstance(body, dict) or body.get("action") != action:
        raise ApprovalError(f"approval {approval_id} is for {body.get('action') if isinstance(body, dict) else '?'!r}, "
                            f"not {action!r}")
    now = time.time() if now is None else now
    try:
        expires = dt.datetime.fromisoformat(str(body.get("expires", "")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        raise ApprovalError(f"approval {approval_id} has no valid expires time")
    if expires <= now:
        raise ApprovalError(f"approval {approval_id} expired at {body['expires']}")
    if expires > now + MAX_VALID_DAYS * 86400:
        raise ApprovalError(f"approval {approval_id} is valid for more than {MAX_VALID_DAYS} days; refusing")
    if action == "line-reset" and body.get("line") != line:
        raise ApprovalError(f"approval {approval_id} is for budget line {body.get('line')!r}, not {line!r}")
    if action == "launch":
        for key, top in (("max_usd", MAX_USD), ("max_hours", MAX_HOURS)):
            v = body.get(key)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0:
                raise ApprovalError(f"approval {approval_id} has no positive {key}")
            if v > top:
                raise ApprovalError(f"approval {approval_id} {key} {v:g} is above the {top:g} limit; refusing")
    if REQUIRE_SUDO_SEPARATION and sudo_posture()[0] == "nopasswd-all":
        raise ApprovalError("this user has passwordless sudo for every command, so approval files can be forged; "
                            "refusing until sudoers is narrowed (README: Owner approvals and sudo)")
    return body


_NOPASSWD_ALL = re.compile(r"^\s*\((?:ALL|root)(?:\s*:\s*\w+)?\)\s+(?:\w+:\s*)*NOPASSWD:\s*(?:\w+:\s*)*ALL\s*$",
                           re.MULTILINE)


def _sudo_list():
    """`sudo -n -l`: the sudo rules for this user (never prompts; reads no secret). (returncode, text)."""
    try:
        p = subprocess.run(["sudo", "-n", "-l"], capture_output=True, text=True, timeout=10, check=False,
                           env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError) as e:
        return None, str(e)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def sudo_posture():
    """(state, detail). state: "nopasswd-all" (any process of this user can become root and forge an approval),
    "password-required", "restricted" (sudo rules exist but none is passwordless for everything), "no-sudo" or
    "unknown"."""
    rc, text = _sudo_list()
    if rc is None:
        return "unknown", f"sudo not runnable ({text.strip()[:120]})"
    if _NOPASSWD_ALL.search(text):
        return "nopasswd-all", "passwordless sudo for every command (sudo -n -l: NOPASSWD: ALL)"
    low = text.lower()
    if "password is required" in low:
        return "password-required", "sudo needs a password"
    if "not allowed" in low or "may not run sudo" in low:
        return "no-sudo", "no sudo rights"
    if rc == 0:
        return "restricted", "sudo limited to listed commands"
    return "unknown", text.strip()[:120]


def trust_warning():
    """One line for an approval's user when approval files are forgeable on this machine, else ''."""
    state, detail = sudo_posture()
    if state != "nopasswd-all":
        return ""
    return (f"approval trust: this Unix user has {detail}; any process of it can write an approval file, so the "
            "owner gate is a deterrent with an audit trail here, not a hard stop (README: Owner approvals and sudo)")

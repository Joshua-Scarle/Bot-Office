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

Limit: a bot running as the same user can still edit aws-exp's own code. This gate closes the flag path
(`--allow-cost`, `killswitch reset`), not a bot that rewrites the runner.
"""
import datetime as dt
import json
import os
import re
import shlex
import stat
import time
import uuid
from pathlib import Path

APPROVAL_DIR = Path("/etc/bot-office/aws-exp/approvals")
TRUSTED_UID = 0                 # root; tests point this, TRUST_TOP and APPROVAL_DIR elsewhere
TRUST_TOP = Path("/")           # every directory from here down to APPROVAL_DIR must be root-owned
MAX_VALID_DAYS = 14             # an approval with a later expiry is refused (no standing approvals)
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{3,63}$")
ACTIONS = ("launch", "killswitch-reset")


class ApprovalError(Exception):
    pass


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


def read(approval_id, action, now=None):
    """The approval dict for *approval_id* if it is a valid, unexpired owner approval of *action*."""
    if action not in ACTIONS:
        raise ValueError(action)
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
    if action == "launch":
        for key in ("max_usd", "max_hours"):
            v = body.get(key)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0:
                raise ApprovalError(f"approval {approval_id} has no positive {key}")
    return body

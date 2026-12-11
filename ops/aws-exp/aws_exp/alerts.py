"""Reap-failure alerts: one Bot-Office chat line to the bots whose jobs may still be running and to the
Head of DevOps bot, through the agent message API (POST /v1/bots/{sender}/message-agent).

Credentials, in order: inside a bot turn the turn's own BOT_OFFICE_AGENT_TOKEN / BOT_OFFICE_BOT_NAME /
BOT_OFFICE_API_URL; from cron, config `notify_token_file` (a 0600 file holding a Bot-Office API token) with
`notify_from` (the bot the line is sent as) and `notify_api_url` (default http://127.0.0.1:8787). With neither,
nothing is sent and the reap log says so.

One line per failure streak and recipient: state in <state dir>/reap-alert.json; a recipient whose send failed
is retried on the next failing reap, one that got the line is not. A successful reap clears it and writes
<state dir>/reap-heartbeat.json, which `aws-exp reap-heartbeat` checks (no good reap for too long = an alert).
The state dir is fixed: ~/.local/state/aws-exp of the Unix user running aws-exp, from the passwd entry, never
from $HOME or another environment variable, so every process of that user shares the launch lock and records
(two bots with different HOME values must not get two locks). Only tests move it (set_state_dir_for_tests).
Launches are recorded in <state dir>/jobs.json (job -> owner bot, deadline) so the alert still knows whose jobs
may be running when AWS itself cannot be read (expired key, IAM change).
"""
import json
import os
import pwd
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def _fixed_state_dir():
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state" / "aws-exp"


STATE_DIR = _fixed_state_dir()
_test_state_dir = None


def set_state_dir_for_tests(path):
    """Test hook only: point the state dir (launch lock, jobs.json, alert state) at *path*; None restores it."""
    global _test_state_dir
    _test_state_dir = Path(path) if path is not None else None


def state_dir():
    return _test_state_dir or STATE_DIR


def _load(name):
    try:
        data = json.loads((state_dir() / name).read_text())
    except (OSError, ValueError):  # missing, unreadable, not JSON or not UTF-8
        return {}
    return data if isinstance(data, dict) else {}


def _save(name, data):
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=f".{name}.", suffix=".tmp")  # one temp file per writer
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data, indent=1))
        os.replace(tmp, d / name)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def record_launch(job_id, owner_bot, deadline_epoch, keep_secs=86400, itype=""):
    """Called under cli.launch_lock, so read-modify-write here does not race another launch."""
    jobs = {k: v for k, v in _load("jobs.json").items()
            if float(v.get("deadline", 0)) + keep_secs > time.time()}
    jobs[job_id] = {"owner": owner_bot or "", "deadline": float(deadline_epoch), "launched": time.time(),
                    "type": itype or ""}
    _save("jobs.json", jobs)


def recent_launches(since_epoch):
    """{job_id: record} for launches recorded on this machine at or after *since_epoch*."""
    return {k: v for k, v in _load("jobs.json").items()
            if isinstance(v, dict) and float(v.get("launched", 0)) >= since_epoch}


def recent_owners(pad_secs=1800):
    now = time.time()
    return sorted({v["owner"] for v in _load("jobs.json").values()
                   if v.get("owner") and float(v.get("deadline", 0)) + pad_secs > now})


def _credentials(cfg):
    env = os.environ
    if env.get("BOT_OFFICE_AGENT_TOKEN") and env.get("BOT_OFFICE_BOT_NAME") and env.get("BOT_OFFICE_API_URL"):
        return env["BOT_OFFICE_API_URL"], env["BOT_OFFICE_AGENT_TOKEN"], env["BOT_OFFICE_BOT_NAME"]
    path, sender = cfg.get("notify_token_file"), cfg.get("notify_from")
    if not path or not sender:
        return None
    p = Path(path).expanduser()
    st = p.stat()
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise OSError(f"{p} must be mode 0600")
    return cfg.get("notify_api_url") or "http://127.0.0.1:8787", p.read_text().strip(), sender


def send(cfg, recipients, text, post=None):
    """Send *text* to each recipient once; returns {name: "sent" | error}. Never raises."""
    try:
        creds = _credentials(cfg)
    except (OSError, ValueError) as e:  # ValueError covers a token file that is not UTF-8
        return {"*": f"not sent: notify_token_file unusable ({e})"}
    if not creds:
        return {"*": "not sent: no Bot-Office credentials (set notify_token_file and notify_from in config)"}
    url, token, sender = creds
    post = post or _post
    res, seen = {}, set()
    for name in recipients:
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        if name.lower() == sender.lower():
            res[name] = "skipped: same bot as the sender"
            continue
        try:
            post(url.rstrip("/") + "/v1/bots/" + urllib.parse.quote(sender, safe="") + "/message-agent", token,
                 {"to": name, "body": text, "mode": "steer"})
            res[name] = "sent"
        except (OSError, urllib.error.URLError, ValueError) as e:
            res[name] = f"failed: {e}"
    return res


def _post(url, token, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        r.read()


def reap_failed(cfg, failure, extra_owners=(), post=None):
    """Alert once per failure streak and recipient: a recipient who got the line ("sent", or skipped as the
    sender) is not sent it again until a good reap clears the streak; one whose send failed is retried on the
    next failing reap. Returns the send result, or None when every recipient already has the line."""
    st = _load("reap-alert.json")
    hod = cfg.get("notify_hod", "Head of DevOps (Web)")
    owners = [*recent_owners(), *extra_owners]
    delivered = {str(n).lower() for n in st.get("delivered") or []}
    pending = [n for n in dict.fromkeys([*owners, hod]) if n and n.lower() not in delivered]
    if not pending:
        _save("reap-alert.json", {**st, "last_failure": failure})
        return None
    text = (f"aws-exp reap FAILED ({time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}): {failure[:300]}. "
            "Overdue Spot instances may keep running and the budget kill switch may not act until it works again. "
            "Check `aws-exp doctor` and the reap log; `aws-exp kill JOB` stops a job by hand.")
    res = send(cfg, pending, text, post=post)
    got = sorted({*(st.get("delivered") or []),
                  *(n for n, v in res.items() if n != "*" and (v == "sent" or v.startswith("skipped")))})
    _save("reap-alert.json", {"failing_since": st.get("failing_since") or time.time(), "last_failure": failure,
                              "sent": {**(st.get("sent") or {}), **res}, "delivered": got,
                              "alerted": any(v == "sent" for v in res.values()) or bool(st.get("alerted"))})
    return res


def line_paused(cfg, name, text, post=None):
    """Alert that budget line *name* paused: the bots whose jobs ran recently and the Head of DevOps bot. Once per
    pause, from <state dir>/line-alert.json (not per marker write, so a failed marker write does not repeat it on
    every reap): a recipient who got the line is not sent it again until `line reset` clears it; one whose send
    failed is retried next time. Returns the send result, or None when everyone already has it."""
    st = _load("line-alert.json")
    got = {str(n).lower() for n in (st.get(name) or {}).get("delivered") or []}
    hod = cfg.get("notify_hod", "Head of DevOps (Web)")
    pending = [n for n in dict.fromkeys([*recent_owners(), hod]) if n and n.lower() not in got]
    if not pending:
        return None
    res = send(cfg, pending, text, post=post)
    done = sorted({*(st.get(name) or {}).get("delivered", []),
                   *(n for n, v in res.items() if n != "*" and (v == "sent" or v.startswith("skipped")))})
    _save("line-alert.json", {**st, name: {"delivered": done, "ts": time.time()}})
    return res


def line_alert_clear(name):
    """The owner reopened line *name*: its next pause alerts again. Never raises."""
    try:
        st = _load("line-alert.json")
        if name in st:
            st.pop(name)
            _save("line-alert.json", st)
    except OSError:
        pass


def reap_ok(now=None):
    """A good reap: end the failure streak and write the heartbeat."""
    if _load("reap-alert.json"):
        _save("reap-alert.json", {})
    _save("reap-heartbeat.json", {"ok_at": time.time() if now is None else now})


def last_reap_ok():
    """Epoch of the last good reap on this machine, or None."""
    try:
        return float(_load("reap-heartbeat.json")["ok_at"])
    except (KeyError, TypeError, ValueError):
        return None

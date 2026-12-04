"""Reap-failure alerts: one Bot-Office chat line to the bots whose jobs may still be running and to the
Head of DevOps bot, through the agent message API (POST /v1/bots/{sender}/message-agent).

Credentials, in order: inside a bot turn the turn's own BOT_OFFICE_AGENT_TOKEN / BOT_OFFICE_BOT_NAME /
BOT_OFFICE_API_URL; from cron, config `notify_token_file` (a 0600 file holding a Bot-Office API token) with
`notify_from` (the bot the line is sent as) and `notify_api_url` (default http://127.0.0.1:8787). With neither,
nothing is sent and the reap log says so.

One line per failure streak: state in <state dir>/reap-alert.json; a successful reap clears it.
Launches are recorded in <state dir>/jobs.json (job -> owner bot, deadline) so the alert still knows whose jobs
may be running when AWS itself cannot be read (expired key, IAM change).
"""
import json
import os
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def state_dir():
    return Path(os.environ.get("AWS_EXP_STATE_DIR") or Path.home() / ".local/state/aws-exp")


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
    """Alert once per failure streak (retried until one line is delivered). Returns the send result, or None
    when this streak was already alerted."""
    st = _load("reap-alert.json")
    if st.get("alerted"):
        st["last_failure"] = failure
        _save("reap-alert.json", st)
        return None
    hod = cfg.get("notify_hod", "Head of DevOps (Web)")
    owners = [*recent_owners(), *extra_owners]
    text = (f"aws-exp reap FAILED ({time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}): {failure[:300]}. "
            "Overdue Spot instances may keep running and the budget kill switch may not act until it works again. "
            "Check `aws-exp doctor` and the reap log; `aws-exp kill JOB` stops a job by hand.")
    res = send(cfg, [*owners, hod], text, post=post)
    # alerted only when someone got the line; otherwise the next failing reap tries again
    _save("reap-alert.json", {"failing_since": st.get("failing_since") or time.time(), "last_failure": failure,
                              "sent": res, "alerted": any(v == "sent" for v in res.values())})
    return res


def reap_ok():
    if _load("reap-alert.json"):
        _save("reap-alert.json", {})

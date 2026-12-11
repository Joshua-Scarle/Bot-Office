"""1.1.21: job-scoped laptop leases from the owner's own chat reply (no approval card).

Owner (Joshua, Dec 10 2026): bots may use his laptop, but each job needs a reason and his *verbal*
approval in chat, not a card per action.

Flow:
1. The bot runs ``machine ask --reason "..."`` (POST /v1/agent/machines/consent). ``ask`` records a
   pending row in ``machine_consents`` and posts ONE message from the bot in its chat (REQUEST_TEXT).
   Needs-you lists it (kind "laptop") so notifications pick it up. There is no Allow button.
2. Only an owner chat post (api.post_message; never a bot, an inbox post, a bridge, a routine, an agent
   token or text inside another message) is looked at by ``on_owner_message``, and a yes or a no counts
   only when the route proved an *interactive* owner session (``interactive=True``: the owner's own
   browser sign-in, Access JWT or passkey/password session). The master bearer token, service tokens,
   remote clients and automation never answer; any owner-authenticated post may still say stop (the safe
   direction). A clear yes (``classify``) answers only when it is the owner's FIRST message in that chat
   after the request, or replies (reply_to) to the request message, while it is pending (2 h); it opens
   a *lease*: a ``machine_grants`` row of kind "lease", scope shell, bound to one job. A clear no denies
   it; the bot cannot ask again in that job.
3. Job binding: the requesting job if it is still running (or queued); otherwise the job the owner's
   reply starts (or is steered into); that job's prompt gets LEASE_PROMPT_LINE when it has not started.
4. The lease ends with its job (any terminal state), when the owner says stop in that chat
   (``is_stop``), at End grant / Revoke / Stop all, or at the grant cap.

Word lists live here, in one place (YES_PHRASES, NEGATIONS, NO_STARTS, STOP_*).
"""
from __future__ import annotations

import json
import posixpath
import re
import shlex
import sqlite3
from contextlib import closing
from datetime import timedelta

from .store import JobStore, now

OWNER_NAME = "Joshua"
REASON_MIN, REASON_MAX = 15, 500
PENDING_TTL = timedelta(hours=2)
ASKS_PER_DAY = 6  # machine ask: new requests per bot per day (repeat asks in a job never re-notify)
APPROVAL_TEXT_MAX = 500
LEASE_KIND = "lease"
LEASE_SCOPE = "shell"  # full access, like Grok Bot's laptop access; the hard guards still apply

REQUEST_TEXT = ("Laptop access request: I need your laptop ({machine}) for this job. Reason: {reason}\n"
                "Reply yes to allow it for this job only, or no to refuse. It ends when the job ends, or when you say stop.")
LEASE_PROMPT_LINE = OWNER_NAME + " approved laptop access for this job. Reason: {reason}"
FAILED_TEXT = "Couldn't process your laptop yes/no/stop; use End in Settings > Computers"
NO_LEASE = ('No laptop access for this job. Ask ' + OWNER_NAME + ' in chat first: machine ask --reason "..."')

# --- the word lists (case- and punctuation-insensitive; matched on whole words) ---
# a reply approves when it BEGINS with one of these and has none of NEGATIONS (and is not a question)
YES_PHRASES = ("yes", "yep", "yeah", "y", "approve", "approved", "allow", "allowed", "go ahead", "ok", "okay",
               "sure", "do it", "you may", "granted")
# any of these anywhere in the reply: never an approval
NEGATIONS = ("no", "not", "don't", "dont", "deny", "refuse", "stop", "wait", "never", "cancel", "hold",
             # conservative extras: other negations and refusals
             "nope", "denied", "refused", "cannot", "can't", "cant", "won't", "wont", "shouldn't", "later")
# a reply that BEGINS with one of these denies the request
NO_STARTS = ("no", "nope", "deny", "denied", "don't", "dont", "refuse", "refused")
# ends a live lease: the whole reply is one of STOP_EXACT, or it has a STOP_VERBS word and a STOP_OBJECTS word
STOP_EXACT = ("stop", "revoke", "stop it", "revoke it", "no more laptop", "end laptop access", "stop laptop")
STOP_VERBS = ("stop", "revoke", "end", "no more")
STOP_OBJECTS = ("laptop", "computer", "access", "machine")

_PLACEHOLDERS = {"reason", "because", "todo", "tbd", "n/a", "na", "none", "test", "...", "xxx", "placeholder",
                 "need it", "for the job", "for this job", "i need it", "needed"}


class ConsentError(Exception):
    def __init__(self, detail: str, status: int = 409):
        super().__init__(detail)
        self.detail = detail
        self.status = status


def _words(text: str) -> list[str]:
    value = (text or "").lower().replace("’", "'").replace("‘", "'")
    return re.findall(r"[a-z0-9]+(?:'[a-z]+)?", value)


def _starts_with(words: list[str], phrases: tuple[str, ...]) -> bool:
    for phrase in phrases:
        parts = phrase.split()
        if words[:len(parts)] == parts:
            return True
    return False


def _has(words: list[str], phrases: tuple[str, ...]) -> bool:
    joined = " " + " ".join(words) + " "
    return any(" " + phrase + " " in joined for phrase in phrases)


def classify(text: str) -> str | None:
    """"yes", "no" or None (neither: the request stays pending and this is just a message)."""
    words = _words(text)
    if not words or not re.match(r"\s*[^\W\d_]", text or ""):
        return None  # must begin with a word: "> yes" (a quote) or "- yes" is not his answer
    if _starts_with(words, NO_STARTS):
        return "no"
    if "?" in (text or ""):
        return None  # "ok, why do you need it?" is a question, not a yes
    if words[0] == "y" and len(words) > 1:
        return None  # a bare "y" only as the whole message ("y u need it" is not a yes)
    if _starts_with(words, YES_PHRASES) and not _has(words, NEGATIONS) and not any(w.endswith("n't") for w in words):
        return "yes"
    return None


def is_stop(text: str) -> bool:
    words = _words(text)
    if not words:
        return False
    if " ".join(words) in STOP_EXACT:
        return True
    return _has(words, STOP_VERBS) and _has(words, STOP_OBJECTS)


def check_reason(raw: object) -> str:
    if not isinstance(raw, str):
        raise ConsentError("--reason is required: say why this job needs the laptop", 400)
    reason = " ".join("".join(c for c in raw if c.isprintable()).split())
    if len(reason) < REASON_MIN:
        raise ConsentError(f"the reason must be at least {REASON_MIN} characters: say what this job needs from the laptop", 400)
    if len(reason) > REASON_MAX:
        raise ConsentError(f"the reason is at most {REASON_MAX} characters", 400)
    letters = [c for c in reason.lower() if c.isalpha()]  # Unicode letters: a reason need not be in English
    if (reason.lower().strip(" .!") in _PLACEHOLDERS or len(set(letters)) < 5
            or len({word.lower() for word in reason.split()}) < 3):
        raise ConsentError("that reason is a placeholder: say what this job needs from the laptop and why", 400)
    return reason


# --- rows ---

def init_tables(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS machine_consents (
            id INTEGER PRIMARY KEY AUTOINCREMENT, machine_id TEXT NOT NULL, bot_id TEXT NOT NULL, job_id TEXT NOT NULL,
            reason TEXT NOT NULL, request_message_id INTEGER, status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL, expires_at TEXT NOT NULL, decided_at TEXT, decision_message_id INTEGER,
            decision_job_id TEXT, decision_text TEXT, grant_id INTEGER
        )""")
    db.execute("CREATE INDEX IF NOT EXISTS machine_consents_bot ON machine_consents(bot_id, status)")


def _stamp() -> str:
    return now().isoformat()


def _expire(db: sqlite3.Connection) -> None:
    from . import machines
    for row in db.execute("SELECT * FROM machine_consents WHERE status='pending' AND expires_at<=?",
                          (_stamp(),)).fetchall():
        if db.execute("UPDATE machine_consents SET status='expired', decided_at=? WHERE id=? AND status='pending'",
                      (_stamp(), row["id"])).rowcount:
            machines.audit(db, "consent_expired", machine_id=row["machine_id"], bot_id=row["bot_id"],
                           job_id=row["job_id"], detail=json.dumps({"consent": row["id"]}))


def live_lease(db: sqlite3.Connection, machine_id: str, bot_id: str, job_id: str) -> dict | None:
    row = db.execute("SELECT * FROM machine_grants WHERE machine_id=? AND bot_id=? AND job_id=? AND kind=? "
                     "AND ended_at IS NULL AND expires_at>? ORDER BY id DESC LIMIT 1",
                     (machine_id, bot_id, job_id, LEASE_KIND, _stamp())).fetchone()
    return dict(row) if row else None


def _denied_in_job(db: sqlite3.Connection, bot_id: str, job_id: str) -> bool:
    return db.execute("SELECT 1 FROM machine_consents WHERE bot_id=? AND status IN ('denied','stopped') "
                      "AND (job_id=? OR decision_job_id=?) LIMIT 1", (bot_id, job_id, job_id)).fetchone() is not None


def _stopped_in_job(db: sqlite3.Connection, bot_id: str, job_id: str) -> bool:
    """A lease of this job (or ended by a stop message that went to this job) the owner ended by saying stop:
    a no for the rest of the job."""
    return db.execute("SELECT 1 FROM machine_grants g LEFT JOIN messages m ON m.id=g.end_message_id WHERE g.bot_id=? "
                      "AND g.kind=? AND g.end_reason=? AND (g.job_id=? OR m.job_id=?) LIMIT 1",
                      (bot_id, LEASE_KIND, STOP_REASON, job_id, job_id)).fetchone() is not None


STOP_REASON = OWNER_NAME + " said stop"


def ask(store: JobStore, job, machine: dict, raw_reason: object) -> dict:
    """``machine ask``: one pending request per bot and job, one chat message from the bot."""
    from . import machines
    reason = check_reason(raw_reason)
    bot_id, job_id = str(job.bot_id), str(job.id)
    stamp = now()
    with machines._tx(store) as db:
        _expire(db)
        row = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None or row["status"] != "running":
            raise ConsentError("the bot's job is not running", 409)
        lease = live_lease(db, machine["id"], bot_id, job_id)
        if lease is not None:
            return {"status": "active", "grant_id": lease["id"], "consent_id": lease.get("consent_id")}
        refused = _denied_in_job(db, bot_id, job_id) or _stopped_in_job(db, bot_id, job_id)
        capped = False
        if not refused and db.execute("SELECT 1 FROM machine_consents WHERE bot_id=? AND job_id=? AND status='pending'",
                                      (bot_id, job_id)).fetchone() is None:
            since = (stamp - timedelta(days=1)).isoformat()
            asked = db.execute("SELECT COUNT(*) FROM machine_consents WHERE bot_id=? AND created_at>?",
                               (bot_id, since)).fetchone()[0]
            if asked >= ASKS_PER_DAY:
                capped = True
                machines.audit(db, "consent_refused", machine_id=machine["id"], bot_id=bot_id, job_id=job_id,
                               detail=f"over {ASKS_PER_DAY} laptop requests in 24 h")
        if refused or capped:
            machines.audit(db, "consent_refused", machine_id=machine["id"], bot_id=bot_id, job_id=job_id,
                           detail="asked again after a no in the same job")
            out = None
        else:
            out = _ask_open(db, store, job, machine, reason, stamp)
    if capped:  # raised after the commit, so the audit row stays
        raise ConsentError(f"this bot already asked for the laptop {ASKS_PER_DAY} times in the last 24 hours: "
                           "carry on without it, or leave a note for " + OWNER_NAME, 429)
    if refused:
        raise ConsentError(f"{OWNER_NAME} said no (or stop) to laptop access in this job: do not ask again in "
                           "this job; carry on without the laptop", 403)
    return out


def _ask_open(db: sqlite3.Connection, store: JobStore, job, machine: dict, reason: str, stamp) -> dict:
    from . import machines
    bot_id, job_id = str(job.bot_id), str(job.id)
    same = db.execute("SELECT * FROM machine_consents WHERE bot_id=? AND job_id=? AND status='pending'",
                      (bot_id, job_id)).fetchone()
    if same is not None:
        return {"status": "pending", "consent_id": same["id"], "already_asked": True,
                "expires_at": same["expires_at"]}
    # one open request per bot: an older one (another, finished job) is withdrawn
    for old in db.execute("SELECT id, machine_id, job_id FROM machine_consents WHERE bot_id=? AND status='pending'",
                          (bot_id,)).fetchall():
        db.execute("UPDATE machine_consents SET status='superseded', decided_at=? WHERE id=?", (stamp.isoformat(), old["id"]))
        machines.audit(db, "consent_superseded", machine_id=old["machine_id"], bot_id=bot_id, job_id=old["job_id"],
                       detail=json.dumps({"consent": old["id"]}))
    text = REQUEST_TEXT.format(machine=machine["name"], reason=reason)
    source = db.execute("SELECT source FROM jobs WHERE id=?", (job_id,)).fetchone()["source"] or "chat"
    message_id = int(db.execute(
        "INSERT INTO messages (bot_id,role,source,text,job_id,created_at,kind) VALUES (?,?,?,?,?,?,'say')",
        (bot_id, "assistant", source, text, job_id, stamp.isoformat())).lastrowid)
    cursor = db.execute(
        "INSERT INTO machine_consents (machine_id,bot_id,job_id,reason,request_message_id,status,created_at,expires_at) "
        "VALUES (?,?,?,?,?,'pending',?,?)",
        (machine["id"], bot_id, job_id, reason, message_id, stamp.isoformat(), (stamp + PENDING_TTL).isoformat()))
    consent_id = int(cursor.lastrowid)
    # the notify path (push / digest) picks it up like any approval waiting on the owner; same key as the
    # Needs-you item, and the Worker's known "approval_pending" kind (it cannot be redeployed from here)
    db.execute("INSERT OR IGNORE INTO notify_events (key, cls, bot_id, ref, kind, created_at) VALUES (?,?,?,?,?,?)",
               (f"lc:{consent_id}:pending", "needs_you", bot_id, job_id, "approval_pending",
                stamp.strftime("%Y-%m-%dT%H:%M:%SZ")))
    machines.audit(db, "consent_requested", machine_id=machine["id"], bot_id=bot_id, job_id=job_id,
                   detail=json.dumps({"consent": consent_id, "reason": reason, "message": message_id}))
    return {"status": "pending", "consent_id": consent_id, "message_id": message_id,
            "expires_at": (stamp + PENDING_TTL).isoformat()}


def state(store: JobStore, job, machine_id: str | None = None) -> dict:
    """``machine status`` / the CLI's wait: this job's lease, open request, or a no."""
    bot_id, job_id = str(job.bot_id), str(job.id)
    with closing(store._connect()) as db:
        lease = db.execute("SELECT * FROM machine_grants WHERE bot_id=? AND job_id=? AND kind=? AND ended_at IS NULL "
                           "AND expires_at>? AND (? IS NULL OR machine_id=?) ORDER BY id DESC LIMIT 1",
                           (bot_id, job_id, LEASE_KIND, _stamp(), machine_id, machine_id)).fetchone()
        if lease is not None:
            return {"status": "active", "grant_id": lease["id"], "machine_id": lease["machine_id"],
                    "expires_at": lease["expires_at"]}
        if _denied_in_job(db, bot_id, job_id) or _stopped_in_job(db, bot_id, job_id):
            return {"status": "denied"}
        row = db.execute("SELECT * FROM machine_consents WHERE bot_id=? AND job_id=? ORDER BY id DESC LIMIT 1",
                         (bot_id, job_id)).fetchone()
    if row is None:
        return {"status": "none"}
    if row["status"] == "pending" and row["expires_at"] <= _stamp():
        return {"status": "expired", "consent_id": row["id"]}
    if row["status"] == "approved":
        return {"status": "approved_other_job", "consent_id": row["id"]}  # the lease is on the job his reply started
    return {"status": row["status"], "consent_id": row["id"]}


def pending(store: JobStore) -> list[dict]:
    """Open requests (Settings > Computers and Needs you)."""
    with closing(store._connect()) as db:
        rows = db.execute("SELECT c.*, b.name AS bot_name, m.name AS machine_name FROM machine_consents c "
                          "LEFT JOIN bots b ON b.id=c.bot_id LEFT JOIN machines m ON m.id=c.machine_id "
                          "WHERE c.status='pending' AND c.expires_at>? ORDER BY c.id DESC", (_stamp(),)).fetchall()
    return [{key: row[key] for key in ("id", "machine_id", "machine_name", "bot_id", "bot_name", "job_id", "reason",
                                        "request_message_id", "created_at", "expires_at")} for row in rows]


def _open_lease(db: sqlite3.Connection, store: JobStore, consent: sqlite3.Row, job_id: str, message_id: int,
                text: str) -> int:
    from . import machines
    stamp = now()
    expires = stamp + timedelta(minutes=machines.grant_cap_minutes(store))
    cursor = db.execute(
        "INSERT INTO machine_grants (machine_id,bot_id,job_id,scope,kind,source,created_at,expires_at,reason,consent_id,"
        "request_message_id,approval_message_id,approval_text,approved_at) VALUES (?,?,?,?,?,'chat',?,?,?,?,?,?,?,?)",
        (consent["machine_id"], consent["bot_id"], job_id, LEASE_SCOPE, LEASE_KIND, stamp.isoformat(), expires.isoformat(),
         consent["reason"], consent["id"], consent["request_message_id"], message_id, text[:APPROVAL_TEXT_MAX],
         stamp.isoformat()))
    return int(cursor.lastrowid)


# (after this post, a bare yes is no longer his first message since the request, so it says to use Reply)
NOT_COUNTED_TEXT = ("A yes from this connection doesn't count; reply from the public page, using Reply on the "
                    "laptop access request.")


def on_owner_message(store: JobStore, bot_id: str, message_id: int, text: str, message_job_id: str | None, *,
                     interactive: bool = False, reply_to: int | None = None) -> dict | None:
    """Called ONLY from the owner's chat post (api.post_message, after it is stored). Ends live leases
    (stop: from any owner-authenticated post, the safe direction) and, only when *interactive* (the route saw
    the owner's own signed-in browser session, never the bearer token, a service token, a remote client or
    automation), decides a pending request (yes / no). A yes or no answers only as the owner's first message
    in this chat after the request, or as a reply (*reply_to*) to the request message. Returns what
    happened, or None."""
    from . import machines
    bot_id = str(bot_id)
    said = classify(text)
    verdict = said if interactive else None
    stop = is_stop(text)
    if said is None and not stop:
        return None
    stamp = _stamp()
    ended: list[int] = []
    out: dict | None = None
    with machines._tx(store) as db:
        _expire(db)
        msg = db.execute("SELECT * FROM messages WHERE id=? AND bot_id=?", (message_id, bot_id)).fetchone()
        if msg is None or msg["role"] != "user" or msg["sender"] is not None:
            return None  # only the owner's own post in this bot's chat
        if stop:
            for lease in db.execute("SELECT * FROM machine_grants WHERE bot_id=? AND kind=? AND ended_at IS NULL",
                                    (bot_id, LEASE_KIND)).fetchall():
                if db.execute("UPDATE machine_grants SET ended_at=?, end_reason=?, end_message_id=? WHERE id=? "
                              "AND ended_at IS NULL", (stamp, STOP_REASON, message_id, lease["id"])).rowcount:
                    ended.append(int(lease["id"]))
                    machines.audit(db, "lease_ended", machine_id=lease["machine_id"], bot_id=bot_id,
                                   job_id=lease["job_id"], grant_id=lease["id"],
                                   detail=json.dumps({"reason": STOP_REASON, "message": message_id}))
                    machines._drop_approved(db, "the lease was ended", grant_id=lease["id"])
                    machines._drop_action_cards(db, lease["id"], "the lease was ended")
            out = {"stopped": ended}
        consent = db.execute("SELECT * FROM machine_consents WHERE bot_id=? AND status='pending' AND expires_at>? "
                             "ORDER BY id DESC LIMIT 1", (bot_id, stamp)).fetchone()
        if consent is not None and (msg["id"] <= (consent["request_message_id"] or 0) or msg["created_at"] < consent["created_at"]):
            consent = None  # written before the request: never an answer to it
        if consent is not None and verdict is not None and not stop and not _answers(db, consent, msg, reply_to):
            consent = None  # not his first message since the request, and not a reply to it: left pending
        if consent is not None and said is not None and verdict is None and not stop and _answers(db, consent, msg, reply_to):
            # 1.1.21 (review item 11): a yes/no from a connection that cannot answer (the local page or tunnel, a
            # bearer client) is ignored, but never silently: the route posts NOT_COUNTED_TEXT
            return {"not_counted": consent["id"], "ended": ended}
        if consent is not None and (stop or verdict == "no"):
            status = "stopped" if stop and verdict != "no" else "denied"
            db.execute("UPDATE machine_consents SET status=?, decided_at=?, decision_message_id=?, decision_job_id=?, "
                       "decision_text=? WHERE id=? AND status='pending'",
                       (status, stamp, message_id, message_job_id, text[:APPROVAL_TEXT_MAX], consent["id"]))
            machines.audit(db, "consent_denied", machine_id=consent["machine_id"], bot_id=bot_id, job_id=consent["job_id"],
                           detail=json.dumps({"consent": consent["id"], "message": message_id, "text": text[:200]}))
            out = {**(out or {}), "denied": consent["id"]}
        elif consent is not None and verdict == "yes" and not stop:
            machine = db.execute("SELECT status FROM machines WHERE id=?", (consent["machine_id"],)).fetchone()
            if machine is None or machine["status"] != "active" or not machines.class_enabled(store):
                return out  # the computer is gone or computer access is stopped: nothing to open
            requesting = db.execute("SELECT status FROM jobs WHERE id=?", (consent["job_id"],)).fetchone()
            if requesting is not None and requesting["status"] in ("running", "queued"):
                job_id = consent["job_id"]
            elif message_job_id:
                job_id = str(message_job_id)
            else:
                return out
            grant_id = _open_lease(db, store, consent, job_id, message_id, text)
            db.execute("UPDATE machine_consents SET status='approved', decided_at=?, decision_message_id=?, "
                       "decision_job_id=?, decision_text=?, grant_id=? WHERE id=?",
                       (stamp, message_id, message_job_id, text[:APPROVAL_TEXT_MAX], grant_id, consent["id"]))
            if job_id != consent["job_id"]:
                line = LEASE_PROMPT_LINE.format(reason=consent["reason"])
                db.execute("UPDATE jobs SET prompt=prompt || ? WHERE id=? AND status='queued'", ("\n\n" + line, job_id))
            machines.audit(db, "consent_approved", machine_id=consent["machine_id"], bot_id=bot_id, job_id=job_id,
                           grant_id=grant_id, detail=json.dumps({"consent": consent["id"], "message": message_id,
                                                                 "requested_in": consent["job_id"], "text": text[:200]}))
            out = {**(out or {}), "approved": consent["id"], "grant_id": grant_id, "job_id": job_id,
                   "reason": consent["reason"]}
    return {**out, "ended": ended} if out is not None else None


def _answers(db: sqlite3.Connection, consent: sqlite3.Row, msg: sqlite3.Row, reply_to: int | None) -> bool:
    """A yes/no answers the request only as an explicit reply to the request message, or as the first owner
    message in that chat after it (any owner message in between, even one that is not a yes/no, means a
    later bare yes is about something else)."""
    request_id = consent["request_message_id"] or 0
    if reply_to is not None and int(reply_to) == request_id:
        return True
    between = db.execute("SELECT 1 FROM messages WHERE bot_id=? AND role='user' AND id>? AND id<? LIMIT 1",
                         (msg["bot_id"], request_id, msg["id"])).fetchone()
    return between is None


def needs_you_items(db: sqlite3.Connection, bots: dict) -> list[dict]:
    rows = db.execute("SELECT c.*, m.name AS machine_name FROM machine_consents c LEFT JOIN machines m ON m.id=c.machine_id "
                      "WHERE c.status='pending' AND c.expires_at>? ORDER BY c.id DESC LIMIT 20", (_stamp(),)).fetchall()
    items = []
    for row in rows:
        bot = bots.get(row["bot_id"])
        if bot is None:
            continue
        items.append({"id": f"lc:{row['id']}:pending", "kind": "laptop", "state": "pending", "bot_id": row["bot_id"],
                      "bot_name": bot["name"], "notify": bool(bot["notify"]), "consent_id": row["id"],
                      "job_id": row["job_id"], "title": "Laptop access request", "mid": row["request_message_id"],
                      "ask": (f"{bot['name']} asks for your laptop ({row['machine_name'] or 'computer'}) for this job: "
                              f"{row['reason'][:200]} Reply yes or no in its chat."),
                      "at": row["created_at"], "actions": ["open"]})
    return items


# --- hard guards (with or without a lease, any approval mode) ---

_CRED_PARTS = {".ssh", ".gnupg", "keyrings", ".aws", ".netrc", ".password-store", ".kube", ".mozilla",
               "google-chrome", "chromium", "bravesoftware", "microsoft edge", "firefox", "keychains", ".docker",
               ".azure", ".npmrc", ".pypirc", ".bash_history", ".zsh_history", ".python_history", "login data",
               ".git-credentials", "botoffice-agent", ".bot-office", "bot-office-agent"}
_CRED_JOINED = (".config/gcloud", ".docker/config.json", ".config/gh", ".config/rclone", ".config/bot-office",
                ".config/botoffice", ".local/share/keyrings")
_CRED_NAME = re.compile(r"(\.pem$|id_rsa|id_ed25519|id_ecdsa|id_dsa|\.key$|token|credential|secret|^\.env$|^\.env\.|"
                        r"\.p12$|\.pfx$|\.keystore$|\.kdbx$|^\.git-credentials$|^\.pgpass$|cookies|_history$)")
# bare words a `run` may mention without naming a file ("grep token src/"): only checked as a path when they
# look like one
_GENERIC_WORDS = re.compile(r"[a-z_-]*(token|tokens|secret|secrets|credential|credentials|cookies)[a-z_-]*")


def credential_path(*paths: object) -> bool:
    """A path that looks like it holds secrets (read, pull and run refuse it, on top of the laptop's deny-list)."""
    for path in paths:
        if not isinstance(path, str) or not path:
            continue
        parts = [part for part in re.split(r"[\\/]+", path.lower()) if part]
        if any(part in _CRED_PARTS for part in parts):
            return True
        if "user data" in parts or ("application support" in parts and any(p in ("google", "firefox", "chrome") for p in parts)):
            return True
        joined = "/" + "/".join(parts) + "/"
        if any("/" + item + "/" in joined for item in _CRED_JOINED):
            return True
        if any(_CRED_NAME.search(part) for part in parts):
            return True
    return False


def _command_words(argv: list[str] | None, sh: str | None) -> list[str]:
    if sh is None:
        words = [str(word) for word in (argv or [])]
    else:
        try:
            words = shlex.split(sh, comments=False, posix=True)
        except ValueError:
            words = sh.split()
    out: list[str] = []
    for word in words:
        # an argv word may itself be a shell string (bash -c "cat ~/.npmrc"); split on shell punctuation and =
        for piece in re.split(r"[\s;&|<>()`=,'\"]+", word):
            piece = piece.strip()
            if piece:
                out.append(piece)
    return out


def credential_command(argv: list[str] | None, sh: str | None, cwd: str | None = None) -> str | None:
    """The first word of a ``run`` that names a credential-looking path (refused like read/pull), else None."""
    if cwd and credential_path(cwd):
        return cwd
    text = " ".join([sh or ""] + [str(word) for word in (argv or [])]).lower()
    spaced = re.search(r"login data|user data|application support/(google|firefox|chrome)|microsoft edge", text)
    if spaced:
        return spaced.group(0)  # names with a space are split apart below
    for word in _command_words(argv, sh):
        if _GENERIC_WORDS.fullmatch(word.lower()):
            continue  # a bare word like "token" in `grep token src/` is not a path
        if credential_path(word):
            return word
    return None


_DELETE_WORDS = re.compile(r"(?<![\w.-])(rm|rmdir|unlink|shred|truncate|srm|wipe|mv|cp|tee|rsync|rename|"
                           r"chmod|chown|unzip|ln|"
                           r"remove-item|move-item|copy-item|clear-content|set-content|out-file)(?![\w.-])",
                           re.IGNORECASE)
_DESTRUCTIVE = (
    re.compile(r"(?<![\w-])-delete\b"),                        # find ... -delete
    re.compile(r"\bgit\b[^;&|\n]*\bclean\b"),                  # git clean
    re.compile(r"\bgit\b[^;&|\n]*\breset\b[^;&|\n]*--hard"),   # git reset --hard
    re.compile(r"\bgit\b[^;&|\n]*\b(checkout|restore)\b[^;&|\n]*(\s--\s|\s-f\b|--force|\s\.(\s|$))"),
    # git stash / pull / merge / rebase / switch, and checkout of a branch (anything but `checkout -b new`)
    re.compile(r"\bgit\b[^;&|\n]*\b(stash|pull|merge|rebase|switch|cherry-pick|revert)\b"),
    re.compile(r"\bgit\b[^;&|\n]*\bcheckout\b(?![^;&|\n]*\s-b\s)"),
    re.compile(r"\bsed\b[^;&|\n]*\s-[a-z]*i"),                 # sed -i
    re.compile(r"\bperl\b[^;&|\n]*\s-[a-z]*i"),                # perl -pi
    re.compile(r"\bdd\b[^;&|\n]*\bof="),
    re.compile(r"--delete"),                                   # rsync --delete*
    re.compile(r"\bcurl\b[^;&|\n]*(\s-[a-zA-Z]*[oO]\b|\s-[a-zA-Z]*[oO]\S|--output\b|--remote-name)"),  # curl -o/-O
    re.compile(r"\bwget\b"),                                   # wget writes a file unless -O - / -qO-
    re.compile(r"\btar\b[^;&|\n]*(\s-[a-zA-Z]*x[a-zA-Z]*(\s|$)|--extract|--get)"),  # tar -x / -xzf
    re.compile(r"\btar\s+[a-zA-Z]*x[a-zA-Z]*(\s|$)"),                               # tar xzf
    re.compile(r"(^|[;&|(`]\s*|\bsudo\s+|\bxargs\s+|\bexec\s+)install\s"),        # coreutils install (not pip/npm install)
    re.compile(r"\bsort\b[^;&|\n]*(\s-[a-zA-Z]*o|--output)"),  # sort -o
    re.compile(r"\b(gunzip|bunzip2|unxz|7z|unrar)\b"),
    re.compile(r"(os\.(remove|unlink|rmdir|removedirs|replace|rename)|shutil\.(rmtree|move|copy)|\.unlink\(|\.rmdir\(|"
               r"rmtree|fs\.(rm|unlink|writeFile|rename)|File\.Delete|write_text|write_bytes|open\([^)]*['\"][wa])"),
)
_SAFE_REDIRECT = re.compile(r"^(/dev/(null|stdout|stderr|tty)$|/tmp/|\$TMPDIR/|\$\{TMPDIR\}/|~/botoffice-scratch/|"
                            r"\$HOME/botoffice-scratch/)")


def _safe_target(target: str) -> bool:
    """A redirect target the bot may write without a card: /dev/null and friends, /tmp, $TMPDIR or the
    bot's scratch dir; never with .. (or // tricks) in it, whatever its prefix."""
    if not target or ".." in target or "//" in target or "/./" in target or target.endswith("/."):
        return False
    normal = posixpath.normpath(target)
    if normal != target.rstrip("/") and not (target.endswith("/") and normal == target[:-1]):
        return False
    return bool(_SAFE_REDIRECT.match(target))


SCRATCH_HINT = "~/botoffice-scratch/ or /tmp/"


def destructive_command(argv: list[str] | None, sh: str | None) -> str | None:
    """Why a ``run`` may delete or overwrite the owner's files (a per-action card), else None. Deliberately
    broad: a false positive only costs one card."""
    text = sh if sh is not None else " ".join(argv or [])
    found = _DELETE_WORDS.search(text)
    if found:
        return f"it runs {found.group(1)}"
    for pattern in _DESTRUCTIVE:
        if pattern.search(text):
            return "it can delete or overwrite files"
    for match in re.finditer(r"(&>>|>>|>\||&>|>&|>)\s*([^\s;&|<>()]*)", text):
        op, target = match.group(1), match.group(2)
        if op == ">&" and re.fullmatch(r"\d+|-", target or ""):
            continue  # 2>&1
        if _safe_target(target.strip("'\"")):
            continue
        verb = "appends to" if ">>" in op else "writes over"
        return f"it {verb} a file with {op}" + (f" ({target})" if target else "")
    return None

"""Passkey (WebAuthn) login for the owner on a public hostname (0.12.52).

When ``BOT_OFFICE_PUBLIC_HOST`` names the public hostname (a reverse proxy such as Caddy terminates HTTPS
there and forwards to 127.0.0.1:8787), the owner signs in to the full GUI with a passkey instead of a
bearer token or Cloudflare Access. This module is the state behind that:

* **Enrollment codes.** Made only on the host by ``deploy/remote-access/passkey.py enroll``: random, single
  use, short expiry (at most 7 days). Only their SHA-256 is stored. There is no open self-registration.
* **Credentials.** One row per passkey (phone, laptop, ...): the public key, the sign counter, a name.
  Listed and revoked by the CLI or in Settings. Revoking a passkey ends its sessions.
* **Sessions.** A random cookie value (only its SHA-256 is stored), a CSRF token, an idle expiry that
  slides (``SESSION_IDLE_SECONDS``) and an absolute one (``SESSION_MAX_SECONDS``). Revocable server-side
  (logout, Settings, CLI); a revocation made by another process is seen within ``CACHE_SECONDS``.
* **The owner password (0.12.53, the main way in).** One argon2id hash (owner_password.py), set or reset
  only through a one-time host-made link of kind ``password``; sessions it opens have credential
  ``"password"``. Setting it with a link ends every session; changing it in Settings ends the others.
* **Rate limits and the security log.** Per client IP, in memory; failures and lockouts go to a JSON lines
  file and, in bursts only, to the urgent e-mail path (an ``alert`` callback set by the app).

The WebAuthn ceremonies themselves use py_webauthn (``webauthn`` on PyPI), imported lazily, so the store,
the CLI and their tests import without it. No hostnames, codes or keys live in code.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

log = logging.getLogger("botoffice.passkey")

HOST_ENV = "BOT_OFFICE_PUBLIC_HOST"
DB_NAME = "passkeys.sqlite3"
SECURITY_LOG_NAME = "remote-security.jsonl"
SECURITY_LOG_MAX_BYTES = 5 * 1024 * 1024

SESSION_COOKIE = "__Host-bo_session"
SESSION_IDLE_SECONDS = 30 * 86400      # sliding: every use pushes the end out again
SESSION_MAX_SECONDS = 90 * 86400       # absolute: sign in again after this, however active
SESSION_TOUCH_SECONDS = 600            # last_seen / idle expiry written at most this often
CACHE_SECONDS = 5.0                    # a revocation from another process (the CLI) is seen within this
ENROLL_MAX_DAYS = 7.0
CEREMONY_SECONDS = 300.0               # a WebAuthn challenge is good for this long, once
MAX_CEREMONIES = 4096                  # ~200 bytes each; when full, new ones are refused (never others' evicted)
CEREMONIES_PER_IP = 8                  # one IP holds at most this many; its own oldest goes first
MAX_PASSKEYS = 20
NAME_MAX = 60
USER_AGENT_MAX = 160

# rate limits (per client IP unless noted)
AUTH_WINDOW = 300.0
AUTH_PER_IP = 30                       # /auth/* POSTs per IP per window (no global cap: a small pool of IPs
                                       # could otherwise use it up and lock the owner out; codex review r2)
FAIL_WINDOW = 900.0
FAILS_BEFORE_LOCKOUT = 5
LOCKOUT_SECONDS = 900.0
BURST_WINDOW = 600.0
BURST_FAILURES = 20                    # this many failures from anywhere within BURST_WINDOW is a burst
ALERT_REPEAT_SECONDS = 6 * 3600.0      # at most one urgent mail per kind of burst per this
LOG_PER_MINUTE = 120                   # security log lines (file + journal) per minute; the rest are counted
MAX_TRACKED_IPS = 10000                # per-IP tables are cleared past this (a flood from many addresses)

_DNS_NAME = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_B64URL = re.compile(r"^[A-Za-z0-9_-]{16,1400}$")
_PUBLIC_ID = re.compile(r"^(?:pk|s)_[0-9a-f]{12}$")
CODE_KINDS = ("passkey", "password")
PASSWORD_CREDENTIAL = "password"       # sessions.credential of a session opened with the owner password
# a session is live only while what opened it is: an unrevoked passkey on the same host, or a set password
_LIVE_CREDENTIAL = ("((c.id IS NOT NULL AND c.revoked_at IS NULL AND c.rp_id=s.rp_id) OR "
                    "(s.credential='password' AND EXISTS (SELECT 1 FROM owner_password WHERE id=1)))")


class RateLimitedLog(logging.Filter):
    """At most *per_minute* records a minute pass (then one note of how many were dropped): unauthenticated
    traffic from the internet can never turn into unbounded journal or disk I/O (codex review r2)."""

    def __init__(self, per_minute: int = 300, clock: Callable[[], float] = time.monotonic):
        super().__init__()
        self.per_minute, self.clock = per_minute, clock
        self._minute, self._count, self._dropped = -1, 0, 0
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        minute = int(self.clock() // 60)
        with self._lock:
            if minute != self._minute:
                dropped, self._minute, self._count, self._dropped = self._dropped, minute, 0, 0
                if dropped:
                    record.msg = f"[{dropped} similar log lines dropped in the last busy minute] " + str(record.msg)
            if self._count >= self.per_minute:
                self._dropped += 1
                return False
            self._count += 1
            return True


log.addFilter(RateLimitedLog())


class PasskeyError(Exception):
    """A ceremony or code failed. The message is for the log only; clients get a generic answer."""


class PasskeyBusy(Exception):
    """Too much going on at once (a flood): refused with 503, never at someone else's expense."""


def public_host() -> str | None:
    """The configured public hostname (lowercase DNS name, no scheme or port), or None when unset.
    Raises ValueError when it is set but malformed, so a typo fails closed."""
    raw = os.environ.get(HOST_ENV, "").strip().lower().rstrip(".")
    if not raw:
        return None
    if not _DNS_NAME.match(raw):
        raise ValueError(f"{HOST_ENV} must be a DNS name such as office.example.test")
    return raw


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64url(text: str) -> bytes:
    if not isinstance(text, str) or not _B64URL.match(text):
        raise PasskeyError("bad base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def clean_name(value: Any, default: str) -> str:
    text = value if isinstance(value, str) else ""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()[:NAME_MAX]
    return text or default


@dataclass(frozen=True)
class Session:
    id: str
    credential: str
    credential_name: str
    csrf: str
    idle_expires: float
    absolute_expires: float
    rp_id: str

    @property
    def expires_at(self) -> float:
        return min(self.idle_expires, self.absolute_expires)


# ---------------------------------------------------------------------------------------------
# the store
# ---------------------------------------------------------------------------------------------
class PasskeyStore:
    """SQLite in the controller's private directory. Every method opens its own short connection, so the
    CLI (another process) and the app can use it at the same time."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.clock = clock
        self._ready = False
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, Session | None]] = {}
        self._touched: dict[str, float] = {}

    # -- plumbing
    def _connect(self) -> sqlite3.Connection:
        if not self._ready:
            self.initialize()
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=10000")
        return db

    def initialize(self) -> None:
        with self._lock:
            if self._ready:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fresh = not self.path.exists()
            if fresh:
                # created 0600 before SQLite writes anything into it
                os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
            with closing(sqlite3.connect(self.path, timeout=10, isolation_level=None)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript("""
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS enroll_codes (
                    digest TEXT PRIMARY KEY, name TEXT NOT NULL, rp_id TEXT NOT NULL,
                    created_at REAL NOT NULL, expires_at REAL NOT NULL, used_at REAL, used_by TEXT);
                CREATE TABLE IF NOT EXISTS credentials (
                    id TEXT PRIMARY KEY, credential_id TEXT NOT NULL UNIQUE, public_key BLOB NOT NULL,
                    sign_count INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL, rp_id TEXT NOT NULL,
                    transports TEXT, aaguid TEXT, created_at REAL NOT NULL, last_used_at REAL, revoked_at REAL);
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE, csrf TEXT NOT NULL,
                    credential TEXT NOT NULL, rp_id TEXT NOT NULL, created_at REAL NOT NULL,
                    last_seen REAL NOT NULL, idle_expires REAL NOT NULL, absolute_expires REAL NOT NULL,
                    revoked_at REAL, ip TEXT, user_agent TEXT);
                CREATE TABLE IF NOT EXISTS owner_password (
                    id INTEGER PRIMARY KEY CHECK (id = 1), hash TEXT NOT NULL, set_at REAL NOT NULL,
                    set_by TEXT NOT NULL);
                """)
                columns = {r[1] for r in db.execute("PRAGMA table_info(enroll_codes)")}
                if "kind" not in columns:   # 0.12.53: a link either adds a passkey or sets the password
                    db.execute("ALTER TABLE enroll_codes ADD COLUMN kind TEXT NOT NULL DEFAULT 'passkey'")
            with contextlib.suppress(OSError):   # a file another account owns is not fatal
                os.chmod(self.path, 0o600)
            self._ready = True

    def user_handle(self) -> bytes:
        """The one WebAuthn user (the owner): a random 32-byte handle made once."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT value FROM meta WHERE key='user_handle'").fetchone()
            if row:
                return unb64url(row["value"])
            handle = secrets.token_bytes(32)
            db.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('user_handle', ?)", (b64url(handle),))
            row = db.execute("SELECT value FROM meta WHERE key='user_handle'").fetchone()
            return unb64url(row["value"])

    # -- enrollment codes
    def new_enroll_code(self, rp_id: str, days: float, name: str = "passkey", kind: str = "passkey") -> tuple[str, float]:
        """A one-time link code. kind "passkey" adds a passkey; kind "password" sets (or resets) the owner
        password, and a new one expires every older unused password link."""
        if not 0 < days <= ENROLL_MAX_DAYS:
            raise ValueError(f"--days must be more than 0 and at most {ENROLL_MAX_DAYS:g}")
        if kind not in CODE_KINDS:
            raise ValueError("unknown link kind")
        code = secrets.token_urlsafe(32)   # 256 bits
        now = self.clock()
        expires = now + days * 86400
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if kind == "password":
                    db.execute("UPDATE enroll_codes SET expires_at=? WHERE kind='password' AND used_at IS NULL "
                               "AND expires_at>?", (now, now))
                db.execute("INSERT INTO enroll_codes (digest, name, rp_id, created_at, expires_at, kind) "
                           "VALUES (?,?,?,?,?,?)", (digest(code), clean_name(name, kind), rp_id, now, expires, kind))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return code, expires

    def check_enroll_code(self, code: str, rp_id: str, kind: str = "passkey") -> str:
        """The code's suggested passkey name when it is usable (unused, unexpired, this host, this kind).
        Not consumed."""
        if not isinstance(code, str) or not 20 <= len(code) <= 100:
            raise PasskeyError("malformed enrollment code")
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM enroll_codes WHERE digest=?", (digest(code),)).fetchone()
        if row is None:
            raise PasskeyError("unknown enrollment code")
        if row["used_at"] is not None:
            raise PasskeyError("enrollment code already used")
        if self.clock() >= row["expires_at"]:
            raise PasskeyError("enrollment code expired")
        if row["rp_id"] != rp_id:
            raise PasskeyError("enrollment code is for another host")
        if row["kind"] != kind:
            raise PasskeyError(f"link is for a {row['kind']}, not a {kind}")
        return row["name"]

    def list_enroll_codes(self) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT substr(digest,1,12) AS ref, kind, name, rp_id, created_at, expires_at, used_at "
                              "FROM enroll_codes ORDER BY created_at DESC LIMIT 50").fetchall()
        return [dict(r) for r in rows]

    def cancel_enroll_codes(self) -> int:
        """Expire every unused code at once."""
        now = self.clock()
        with closing(self._connect()) as db:
            return db.execute("UPDATE enroll_codes SET expires_at=? WHERE used_at IS NULL AND expires_at>?",
                              (now, now)).rowcount

    # -- credentials
    def add_credential(self, code: str, rp_id: str, credential_id: bytes, public_key: bytes, sign_count: int,
                       name: str, transports: list[str] | None = None, aaguid: str | None = None) -> str:
        """Consume the enrollment code and store the passkey in ONE transaction: a code makes one passkey."""
        now = self.clock()
        cid = "pk_" + secrets.token_hex(6)
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                used = db.execute("UPDATE enroll_codes SET used_at=?, used_by=? WHERE digest=? AND used_at IS NULL "
                                  "AND expires_at>? AND rp_id=? AND kind='passkey'",
                                  (now, cid, digest(code), now, rp_id)).rowcount
                if used != 1:
                    raise PasskeyError("enrollment code already used or expired")
                active = db.execute("SELECT COUNT(*) FROM credentials WHERE revoked_at IS NULL").fetchone()[0]
                if active >= MAX_PASSKEYS:
                    raise PasskeyError("too many passkeys; revoke one first")
                db.execute("INSERT INTO credentials (id, credential_id, public_key, sign_count, name, rp_id, transports, "
                           "aaguid, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                           (cid, b64url(credential_id), public_key, int(sign_count), clean_name(name, "passkey"), rp_id,
                            json.dumps(transports or []), aaguid, now))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return cid

    def credential_by_raw_id(self, raw_id: str, rp_id: str) -> sqlite3.Row | None:
        with closing(self._connect()) as db:
            return db.execute("SELECT * FROM credentials WHERE credential_id=? AND rp_id=? AND revoked_at IS NULL",
                              (raw_id, rp_id)).fetchone()

    def active_credential_ids(self, rp_id: str) -> list[str]:
        with closing(self._connect()) as db:
            return [r[0] for r in db.execute("SELECT credential_id FROM credentials WHERE rp_id=? AND revoked_at IS NULL",
                                             (rp_id,))]

    def update_sign_count(self, cid: str, old: int, new: int) -> bool:
        """Compare-and-set, so two logins racing with the same signature cannot both pass."""
        with closing(self._connect()) as db:
            return db.execute("UPDATE credentials SET sign_count=?, last_used_at=? WHERE id=? AND sign_count=? "
                              "AND revoked_at IS NULL", (int(new), self.clock(), cid, int(old))).rowcount == 1

    def list_credentials(self, include_revoked: bool = False) -> list[dict]:
        where = "" if include_revoked else "WHERE revoked_at IS NULL"
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT id, name, rp_id, created_at, last_used_at, revoked_at, "
                              f"(SELECT COUNT(*) FROM sessions s WHERE s.credential=c.id AND s.revoked_at IS NULL "
                              f"AND s.idle_expires>:now AND s.absolute_expires>:now) AS sessions "
                              f"FROM credentials c {where} ORDER BY created_at", {"now": self.clock()}).fetchall()
        return [dict(r) for r in rows]

    def revoke_credential(self, cid: str) -> bool:
        if not _PUBLIC_ID.match(cid or ""):
            return False
        now = self.clock()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE credentials SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (now, cid)).rowcount
            db.execute("UPDATE sessions SET revoked_at=? WHERE credential=? AND revoked_at IS NULL", (now, cid))
            self._bump(db)
            db.execute("COMMIT")
        self._forget()
        return changed == 1

    # -- the owner password (0.12.53)
    @staticmethod
    def _epoch(db: sqlite3.Connection) -> int:
        row = db.execute("SELECT value FROM meta WHERE key='auth_epoch'").fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def _bump(db: sqlite3.Connection, devices: bool = False) -> None:
        """Inside a revoking transaction: a sign-in that started before it can no longer open a session
        (new_session checks the epoch it read), and with *devices* every remembered-device cookie ends."""
        db.execute("INSERT INTO meta (key, value) VALUES ('auth_epoch', '1') ON CONFLICT(key) DO UPDATE SET "
                   "value=CAST(CAST(value AS INTEGER) + 1 AS TEXT)")
        if devices:
            db.execute("DELETE FROM meta WHERE key='device_key'")

    def auth_epoch(self) -> int:
        with closing(self._connect()) as db:
            return self._epoch(db)

    def password_state(self) -> tuple[str | None, int]:
        """(the hash or None, the auth epoch), read together: a sign-in passes the epoch to new_session."""
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            try:
                row = db.execute("SELECT hash FROM owner_password WHERE id=1").fetchone()
                return (row[0] if row else None), self._epoch(db)
            finally:
                db.execute("COMMIT")

    def password_hash(self) -> str | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT hash FROM owner_password WHERE id=1").fetchone()
        return row[0] if row else None

    def password_info(self) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT set_at, set_by FROM owner_password WHERE id=1").fetchone()
        return dict(row) if row else None

    def set_password_with_code(self, code: str, rp_id: str, new_hash: str) -> tuple[int, int]:
        """Consume a password link and store the new hash in ONE transaction (a link sets one password), and
        end every session and remembered device (a reset means the old password may be known). Returns
        (sessions ended, the new auth epoch for this browser's own session)."""
        now = self.clock()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                used = db.execute("UPDATE enroll_codes SET used_at=?, used_by='password' WHERE digest=? AND "
                                  "used_at IS NULL AND expires_at>? AND rp_id=? AND kind='password'",
                                  (now, digest(code), now, rp_id)).rowcount
                if used != 1:
                    raise PasskeyError("password link already used or expired")
                self._store_password(db, new_hash, now, "link")
                ended = db.execute("UPDATE sessions SET revoked_at=? WHERE revoked_at IS NULL", (now,)).rowcount
                self._bump(db, devices=True)
                epoch = self._epoch(db)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        self._forget()
        return ended, epoch

    def change_password(self, old_hash: str, new_hash: str, keep_session: str | None) -> tuple[int, int]:
        """Replace the password whose hash is still *old_hash* (compare-and-set: two changes racing cannot
        both pass) and end every session except *keep_session*. Returns (sessions ended, new auth epoch)."""
        now = self.clock()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if db.execute("UPDATE owner_password SET hash=?, set_at=?, set_by='settings' WHERE id=1 AND hash=?",
                              (new_hash, now, old_hash)).rowcount != 1:
                    raise PasskeyError("the password changed meanwhile")
                ended = db.execute("UPDATE sessions SET revoked_at=? WHERE revoked_at IS NULL AND id IS NOT ?",
                                   (now, keep_session)).rowcount
                self._bump(db, devices=True)
                epoch = self._epoch(db)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        self._forget()
        return ended, epoch

    def rehash_password(self, old_hash: str, new_hash: str) -> None:
        """Same password, stronger parameters (argon2 check_needs_rehash): compare-and-set, sessions kept."""
        with closing(self._connect()) as db:
            db.execute("UPDATE owner_password SET hash=? WHERE id=1 AND hash=?", (new_hash, old_hash))

    def clear_password(self) -> bool:
        """Remove the password (CLI): password sign-in is off and its sessions end."""
        now = self.clock()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            gone = db.execute("DELETE FROM owner_password WHERE id=1").rowcount
            db.execute("UPDATE sessions SET revoked_at=? WHERE credential=? AND revoked_at IS NULL",
                       (now, PASSWORD_CREDENTIAL))
            self._bump(db, devices=True)
            db.execute("COMMIT")
        self._forget()
        return gone == 1

    @staticmethod
    def _store_password(db: sqlite3.Connection, new_hash: str, now: float, how: str) -> None:
        db.execute("INSERT INTO owner_password (id, hash, set_at, set_by) VALUES (1,?,?,?) ON CONFLICT(id) DO "
                   "UPDATE SET hash=excluded.hash, set_at=excluded.set_at, set_by=excluded.set_by",
                   (new_hash, now, how))

    def device_key(self, epoch: int | None = None) -> bytes | None:
        """The HMAC key for remembered-device cookies (never leaves the database). Deleted, so every
        such cookie ends, when the password is reset, changed or cleared; a new one is made on next use.
        With *epoch*: None unless the auth epoch is still that one (read in the same transaction)."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if epoch is not None and self._epoch(db) != epoch:
                    return None
                row = db.execute("SELECT value FROM meta WHERE key='device_key'").fetchone()
                if row is None:
                    db.execute("INSERT INTO meta (key, value) VALUES ('device_key', ?)", (b64url(secrets.token_bytes(32)),))
                    row = db.execute("SELECT value FROM meta WHERE key='device_key'").fetchone()
                return unb64url(row[0])
            finally:
                db.execute("COMMIT")

    # -- sessions
    def new_session(self, cid: str, rp_id: str, ip: str = "", user_agent: str = "",
                    epoch: int | None = None) -> tuple[str, Session]:
        """A session for *cid*. With *epoch* (the auth epoch read before the credential was checked) it is
        refused when a reset, password change or revocation committed meanwhile (codex review r1)."""
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        now = self.clock()
        sid = "s_" + secrets.token_hex(6)
        idle, absolute = now + SESSION_IDLE_SECONDS, now + SESSION_MAX_SECONDS
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if epoch is not None and self._epoch(db) != epoch:
                    raise PasskeyError("sign-in raced a reset, password change or revocation")
                db.execute("INSERT INTO sessions (id, digest, csrf, credential, rp_id, created_at, last_seen, "
                           "idle_expires, absolute_expires, ip, user_agent) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (sid, digest(token), csrf, cid, rp_id, now, now, idle, absolute, ip[:64],
                            clean_name(user_agent, "")[:USER_AGENT_MAX]))
                name = (PASSWORD_CREDENTIAL,) if cid == PASSWORD_CREDENTIAL else \
                    db.execute("SELECT name FROM credentials WHERE id=?", (cid,)).fetchone()
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return token, Session(sid, cid, name[0] if name else "passkey", csrf, idle, absolute, rp_id)

    def session(self, token: str, rp_id: str) -> Session | None:
        """The live session for this cookie value on this host, or None. Cached for CACHE_SECONDS."""
        if not isinstance(token, str) or not 20 <= len(token) <= 100:
            return None
        key = digest(token)
        now = self.clock()
        cached = self._cache.get(key)
        if cached and now - cached[0] < CACHE_SECONDS:
            found = cached[1]
        else:
            found = self._load_session(key)
            if len(self._cache) > 1024:
                self._cache.clear()
            self._cache[key] = (now, found)
        if found is None or found.rp_id != rp_id or now >= found.expires_at:
            return None
        if self._touch(found, now):
            found = replace(found, idle_expires=min(now + SESSION_IDLE_SECONDS, found.absolute_expires))
            self._cache[key] = (now, found)
        return found

    def is_cached(self, token: str) -> bool:
        """True when session(token) answers from memory (no database read)."""
        cached = self._cache.get(digest(token)) if isinstance(token, str) and 20 <= len(token) <= 100 else None
        now = self.clock()
        if cached is None or now - cached[0] >= CACHE_SECONDS:
            return False
        # a session due for its idle-expiry write is not "cached": that write runs off the event loop too
        return cached[1] is None or now - self._touched.get(cached[1].id, 0.0) < SESSION_TOUCH_SECONDS

    def session_by_id(self, sid: str) -> Session | None:
        """Re-check of a session already in use (streams, websockets): cached like session()."""
        now = self.clock()
        cached = self._cache.get("id:" + sid)
        if cached and now - cached[0] < CACHE_SECONDS:
            found = cached[1]
        else:
            with closing(self._connect()) as db:
                row = db.execute("SELECT digest FROM sessions WHERE id=?", (sid,)).fetchone()
            found = self._load_session(row[0]) if row else None
            self._cache["id:" + sid] = (now, found)
        if found is None or now >= found.expires_at:
            return None
        return found

    def _load_session(self, key: str) -> Session | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT s.*, COALESCE(c.name, s.credential) AS cname FROM sessions s "
                             "LEFT JOIN credentials c ON c.id=s.credential WHERE s.digest=? AND s.revoked_at IS NULL "
                             "AND " + _LIVE_CREDENTIAL, (key,)).fetchone()
        if row is None:
            return None
        return Session(row["id"], row["credential"], row["cname"], row["csrf"], row["idle_expires"],
                       row["absolute_expires"], row["rp_id"])

    def _touch(self, found: Session, now: float) -> bool:
        """Slide the idle expiry (written at most every SESSION_TOUCH_SECONDS). True when it was written."""
        if now - self._touched.get(found.id, 0.0) < SESSION_TOUCH_SECONDS:
            return False
        self._touched[found.id] = now
        if len(self._touched) > 4096:
            self._touched.clear()
        try:
            with closing(self._connect()) as db:
                db.execute("UPDATE sessions SET last_seen=?, idle_expires=MIN(?, absolute_expires) WHERE id=? "
                           "AND revoked_at IS NULL", (now, now + SESSION_IDLE_SECONDS, found.id))
        except sqlite3.Error as exc:   # a busy database never breaks a request; the next touch retries
            log.warning("could not extend a passkey session (%s)", type(exc).__name__)
            self._touched.pop(found.id, None)
            return False
        self._cache.pop("id:" + found.id, None)
        return True

    def revoke_session(self, sid: str) -> bool:
        if not _PUBLIC_ID.match(sid or ""):
            return False
        with closing(self._connect()) as db:
            changed = db.execute("UPDATE sessions SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                                 (self.clock(), sid)).rowcount
        self._forget()
        return changed == 1

    def revoke_all_sessions(self) -> int:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE sessions SET revoked_at=? WHERE revoked_at IS NULL", (self.clock(),)).rowcount
            self._bump(db)   # a sign-in already under way cannot slip in after this
            db.execute("COMMIT")
        self._forget()
        return changed

    def list_sessions(self) -> list[dict]:
        now = self.clock()
        with closing(self._connect()) as db:
            rows = db.execute("SELECT s.id, s.credential, COALESCE(c.name, s.credential) AS passkey, s.created_at, "
                              "s.last_seen, MIN(s.idle_expires, s.absolute_expires) AS expires_at, s.ip, s.user_agent "
                              "FROM sessions s LEFT JOIN credentials c ON c.id=s.credential WHERE s.revoked_at IS NULL "
                              "AND " + _LIVE_CREDENTIAL + " AND s.idle_expires>:now AND s.absolute_expires>:now "
                              "ORDER BY s.last_seen DESC", {"now": now}).fetchall()
        return [dict(r) for r in rows]

    def _forget(self) -> None:
        self._cache.clear()


# ---------------------------------------------------------------------------------------------
# rate limits, lockouts and the security log
# ---------------------------------------------------------------------------------------------
class RateLimiter:
    """Thread-safe: failures are counted in worker threads (0.12.53)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._mutex = threading.RLock()
        self._hits: dict[str, deque] = {}
        self._fails: dict[str, deque] = {}
        self._locked: dict[str, float] = {}

    def _prune(self, q: deque, window: float, now: float) -> None:
        while q and now - q[0] >= window:
            q.popleft()

    def _prune_locks(self, now: float) -> None:
        if len(self._locked) > 1000:
            self._locked = {ip: until for ip, until in self._locked.items() if until > now}
            if len(self._locked) > MAX_TRACKED_IPS:
                self._locked.clear()

    def _locked_for(self, ip: str) -> float:
        until = self._locked.get(ip, 0.0)
        left = until - self.clock()
        if left <= 0:
            self._locked.pop(ip, None)
            return 0.0
        return left

    def _hit(self, ip: str) -> float:
        """Count one auth request; seconds to wait when over a limit (or locked out), else 0."""
        now = self.clock()
        locked = self.locked_for(ip)
        if locked:
            return locked
        if len(self._hits) > MAX_TRACKED_IPS:
            self._hits.clear()
        self._prune_locks(now)
        q = self._hits.setdefault(ip, deque())
        self._prune(q, AUTH_WINDOW, now)
        if len(q) >= AUTH_PER_IP:
            return AUTH_WINDOW - (now - q[0])
        q.append(now)
        return 0.0

    def _fail(self, ip: str) -> bool:
        """Count one failed attempt; True when this one locked the IP out."""
        now = self.clock()
        if len(self._fails) > MAX_TRACKED_IPS:
            self._fails.clear()
        q = self._fails.setdefault(ip, deque())
        self._prune(q, FAIL_WINDOW, now)
        q.append(now)
        if len(q) >= FAILS_BEFORE_LOCKOUT and not self.locked_for(ip):
            self._locked[ip] = now + LOCKOUT_SECONDS
            q.clear()
            return True
        return False

    def locked_for(self, ip: str) -> float:
        with self._mutex:
            return self._locked_for(ip)

    def hit(self, ip: str) -> float:
        """Count one auth request; seconds to wait when over a limit (or locked out), else 0."""
        with self._mutex:
            return self._hit(ip)

    def fail(self, ip: str) -> bool:
        """Count one failed attempt; True when this one locked the IP out."""
        with self._mutex:
            return self._fail(ip)


class SecurityLog:
    """Remote-auth events: a JSON lines file (never a secret, only kinds, IPs and short reasons), the log,
    and the urgent mail path for bursts only (a lockout, or BURST_FAILURES failures within BURST_WINDOW)."""

    def __init__(self, path: Path | None, alert: Callable[[str], None] | None = None,
                 clock: Callable[[], float] = time.time):
        self.path = path
        self.alert = alert
        self.clock = clock
        self._failures: deque = deque(maxlen=BURST_FAILURES)   # only the newest few matter: bounded
        self._alerted: dict[str, float] = {}
        self._lock = threading.Lock()
        self._minute = (0, 0, 0)   # (minute, lines written, lines dropped)
        # file writes and the alert run on one background thread, never on the event loop (codex review r5);
        # the queue is bounded, so a stalled disk drops lines instead of growing memory
        self._queue: queue.Queue = queue.Queue(maxsize=1000)
        self._writer: threading.Thread | None = None

    def record(self, kind: str, ip: str, reason: str = "", failure: bool = False) -> None:
        now = self.clock()
        entry = {"ts": round(now, 3), "kind": kind, "ip": ip[:64], "reason": reason[:200]}
        if self._may_log(now):
            (log.warning if failure or kind == "lockout" else log.info)("remote auth %s from %s %s", kind, ip[:64],
                                                                        reason[:200])
            self._write(entry)
        burst = None
        with self._lock:
            if failure:
                self._failures.append(now)
                if len(self._failures) >= BURST_FAILURES and now - self._failures[0] < BURST_WINDOW:
                    burst = "remote_login_failure_burst"
            if kind == "lockout":
                burst = "remote_login_lockout"
            if burst and now - self._alerted.get(burst, -1e18) >= ALERT_REPEAT_SECONDS:
                self._alerted[burst] = now
            else:
                burst = None
        if burst:
            self._write({"ts": round(now, 3), "kind": "alert", "ip": "", "reason": burst})
            if self.alert:
                self._enqueue(("alert", burst))

    def _enqueue(self, item: tuple) -> None:
        with self._lock:
            if self._writer is None or not self._writer.is_alive():
                self._writer = threading.Thread(target=self._drain, name="botoffice-security-log", daemon=True)
                self._writer.start()
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            pass   # a stalled disk: drop, never block a request

    def _drain(self) -> None:
        while True:
            kind, value = self._queue.get()
            try:
                if kind == "alert":
                    try:
                        self.alert(value)
                    except Exception as exc:   # noqa: BLE001  the mail path never breaks a login
                        log.warning("security alert could not be queued (%s)", type(exc).__name__)
                else:
                    self._write_now(value)
            finally:
                self._queue.task_done()

    def flush(self) -> None:
        """Wait until everything queued is written (tests, shutdown)."""
        self._queue.join()

    def _may_log(self, now: float) -> bool:
        """At most LOG_PER_MINUTE lines a minute: a flood cannot turn into unbounded disk or journal I/O.
        The first line of the next minute says how many were dropped."""
        minute = int(now // 60)
        with self._lock:
            current, written, dropped = self._minute
            if minute != current:
                if dropped:
                    log.warning("remote auth: %d security log lines dropped in the last busy minute", dropped)
                self._minute = (minute, 1, 0)
                return True
            if written >= LOG_PER_MINUTE:
                self._minute = (current, written, dropped + 1)
                return False
            self._minute = (current, written + 1, dropped)
            return True

    def _write(self, entry: dict) -> None:
        if self.path is not None:
            self._enqueue(("line", entry))

    def _write_now(self, entry: dict) -> None:
        try:   # only the writer thread gets here: no lock, so a slow disk never holds up record()
            if self.path.exists() and self.path.stat().st_size > SECURITY_LOG_MAX_BYTES:
                os.replace(self.path, self.path.with_suffix(".jsonl.1"))
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")
        except OSError as exc:
            log.warning("security log not written (%s)", type(exc).__name__)


# ---------------------------------------------------------------------------------------------
# WebAuthn ceremonies (py_webauthn)
# ---------------------------------------------------------------------------------------------
class Ceremonies:
    """Pending challenges, in memory, single use, CEREMONY_SECONDS each, at most MAX_CEREMONIES."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._items: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()

    def put(self, data: dict, ip: str = "") -> str:
        """A new challenge for *ip*. Over CEREMONIES_PER_IP its own oldest is dropped; when the table is full
        the new one is refused (PasskeyBusy), so a flood can never evict another client's live challenge."""
        now = self.clock()
        with self._lock:
            for key in [k for k, (t, _) in self._items.items() if now - t >= CEREMONY_SECONDS]:
                del self._items[key]
            mine = sorted((t, k) for k, (t, d) in self._items.items() if d.get("_ip") == ip)
            while len(mine) >= CEREMONIES_PER_IP:
                del self._items[mine.pop(0)[1]]
            if len(self._items) >= MAX_CEREMONIES:
                raise PasskeyBusy("too many sign-ins in progress")
            key = secrets.token_urlsafe(24)
            self._items[key] = (now, {**data, "_ip": ip})
            return key

    def take(self, key: Any, kind: str) -> dict:
        if not isinstance(key, str) or len(key) > 64:
            raise PasskeyError("no such ceremony")
        with self._lock:
            item = self._items.pop(key, None)
        if item is None or self.clock() - item[0] >= CEREMONY_SECONDS or item[1].get("kind") != kind:
            raise PasskeyError("ceremony unknown, used or expired")
        return item[1]


def registration_options(store: PasskeyStore, rp_id: str, name: str) -> tuple[str, bytes]:
    """(options JSON, challenge)."""
    from webauthn import generate_registration_options, options_to_json
    from webauthn.helpers.structs import (
        AuthenticatorSelectionCriteria,
        PublicKeyCredentialDescriptor,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )
    options = generate_registration_options(
        rp_id=rp_id, rp_name="Bot Office", user_id=store.user_handle(), user_name="owner",
        user_display_name=f"Bot Office owner ({name})",
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=unb64url(c)) for c in store.active_credential_ids(rp_id)],
        timeout=int(CEREMONY_SECONDS * 1000))
    return options_to_json(options), options.challenge


def verify_registration(credential: Any, challenge: bytes, rp_id: str, origin: str):
    from webauthn import verify_registration_response
    try:
        return verify_registration_response(credential=credential, expected_challenge=challenge, expected_rp_id=rp_id,
                                            expected_origin=origin, require_user_verification=True)
    except Exception as exc:
        raise PasskeyError(f"registration refused: {type(exc).__name__}") from exc


def authentication_options(rp_id: str) -> tuple[str, bytes]:
    from webauthn import generate_authentication_options, options_to_json
    from webauthn.helpers.structs import UserVerificationRequirement
    options = generate_authentication_options(rp_id=rp_id, user_verification=UserVerificationRequirement.REQUIRED,
                                              timeout=int(CEREMONY_SECONDS * 1000))
    return options_to_json(options), options.challenge


def verify_authentication(store: PasskeyStore, credential: Any, challenge: bytes, rp_id: str, origin: str) -> str:
    """The passkey id (pk_...) that signed the challenge; raises PasskeyError otherwise."""
    from webauthn import verify_authentication_response
    if not isinstance(credential, dict):
        raise PasskeyError("credential is not an object")
    raw_id = credential.get("rawId") or credential.get("id")
    if not isinstance(raw_id, str) or not _B64URL.match(raw_id):
        raise PasskeyError("credential has no id")
    row = store.credential_by_raw_id(raw_id, rp_id)
    if row is None:
        raise PasskeyError("unknown or revoked passkey")
    user_handle = (credential.get("response") or {}).get("userHandle") if isinstance(credential.get("response"), dict) else None
    if user_handle and not hmac.compare_digest(str(user_handle), b64url(store.user_handle())):
        raise PasskeyError("passkey belongs to another user")
    try:
        verified = verify_authentication_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=rp_id, expected_origin=origin,
            credential_public_key=row["public_key"], credential_current_sign_count=row["sign_count"],
            require_user_verification=True)
    except Exception as exc:
        raise PasskeyError(f"login refused: {type(exc).__name__}") from exc
    if not store.update_sign_count(row["id"], row["sign_count"], verified.new_sign_count):
        raise PasskeyError("sign counter changed meanwhile (replayed or cloned passkey)")
    return row["id"]


def store_path(control_dir: Path) -> Path:
    return Path(control_dir) / DB_NAME

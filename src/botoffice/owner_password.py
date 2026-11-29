"""The owner password for sign-in on the public hostname (0.12.53).

The owner chose passwords over passkeys as the main way in (Nov 29 2026). This module holds the parts that
are not storage (passkey.PasskeyStore keeps the hash, the one-time links and the sessions):

* **Policy.** At least ``MIN_LENGTH`` characters (at most ``MAX_LENGTH``), not on the bundled common-password
  list (SecLists, MIT: every entry of at least 12 characters from its top-1M lists, lowercased), not one or
  two characters repeated. Unicode is NFC-normalized first, so the same password typed on another device
  matches.
* **Hashing.** argon2id through argon2-cffi (RFC 9106 low-memory profile: t=3, m=64 MiB, p=4). The library
  compares in constant time. At most ``MAX_HASHING`` hashes run at once (64 MiB each). When no password
  is set, a dummy hash is still checked, so a wrong guess takes the same time either way.
* **Global backoff.** Per-IP limits and lockouts (passkey.RateLimiter) stop one address; this stops many.
  After ``FREE_FAILURES`` failed passwords from anywhere within ``FAIL_WINDOW``, each further attempt must
  wait ``2**n`` seconds after the previous one (n = failures past the free ones), at most ``MAX_DELAY``.
  So guessing from a botnet is slowed to about one try a minute, and the owner is never locked out for
  good: the wait is capped, it fades with the window, and a browser that signed in before (a signed
  "remembered device" cookie) skips the global wait altogether unless it fails itself.
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import secrets
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

MIN_LENGTH = 12
MAX_LENGTH = 256
COMMON_LIST = Path(__file__).with_name("common-passwords.txt.gz")
MAX_HASHING = 2

FAIL_WINDOW = 3600.0       # failures older than this no longer count toward the global backoff
FREE_FAILURES = 10         # failures from anywhere before the global backoff starts
MAX_DELAY = 60.0           # the longest global wait between two attempts (the cap)
MAX_FAILURES_TRACKED = 1000

DEVICE_COOKIE = "__Host-bo_device"
DEVICE_SECONDS = 400 * 86400       # browsers cap cookie lifetimes at 400 days
DEVICE_FAILS = 5                   # a remembered device that fails this often (in FAIL_WINDOW) loses its pass


class PasswordRejected(ValueError):
    """The new password does not meet the policy; the message is shown to the owner."""


def normalize(password: str) -> str:
    return unicodedata.normalize("NFC", password)


@lru_cache(maxsize=1)
def _common() -> frozenset[str]:
    with gzip.open(COMMON_LIST, "rt", encoding="utf-8") as handle:
        return frozenset(line.rstrip("\n") for line in handle if line.strip())


def check_policy(password: object) -> str:
    """The normalized password when it is acceptable; raises PasswordRejected with a reason otherwise."""
    if not isinstance(password, str):
        raise PasswordRejected("Enter a password.")
    password = normalize(password)
    if len(password) < MIN_LENGTH:
        raise PasswordRejected(f"Use at least {MIN_LENGTH} characters.")
    if len(password) > MAX_LENGTH:
        raise PasswordRejected(f"Use at most {MAX_LENGTH} characters.")
    if any(unicodedata.category(ch) == "Cc" for ch in password):
        raise PasswordRejected("The password has a control character in it.")
    if len(set(password)) <= 2:
        raise PasswordRejected("That password is too simple. Use more different characters.")
    lowered = password.lower()
    if lowered in _common() or lowered.strip() in _common():
        raise PasswordRejected("That password is on a list of common passwords. Choose another one.")
    if lowered.replace(" ", "") in {"botofficeowner", "botofficepassword", "botofficeadmin", "botofficelogin"}:
        raise PasswordRejected("That password is too easy to guess. Choose another one.")
    return password


# ---------------------------------------------------------------------------------------------
# hashing
# ---------------------------------------------------------------------------------------------
_slots = threading.BoundedSemaphore(MAX_HASHING)


def _hasher():
    from argon2 import PasswordHasher  # argon2-cffi, a project dependency since 0.12.53
    return PasswordHasher()   # RFC 9106 low-memory profile, argon2id


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return _hasher().hash(secrets.token_urlsafe(24))


def hash_password(password: str) -> str:
    with _slots:
        return _hasher().hash(normalize(password))


def verify(stored: str | None, password: object) -> tuple[bool, str | None]:
    """(matches, a stronger hash to store when the parameters changed, else None). Constant time in the
    library; a missing password checks a dummy hash so the answer takes as long."""
    from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
    if not isinstance(password, str) or not password or len(password) > MAX_LENGTH * 4:
        return False, None
    hasher = _hasher()
    candidate = normalize(password)
    with _slots:
        try:
            hasher.verify(stored or _dummy_hash(), candidate)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False, None
        if stored is None:
            return False, None
        try:
            return True, hasher.hash(candidate) if hasher.check_needs_rehash(stored) else None
        except Exception:   # noqa: BLE001  a rehash is optional
            return True, None


# ---------------------------------------------------------------------------------------------
# the global backoff and remembered devices
# ---------------------------------------------------------------------------------------------
class GlobalBackoff:
    """Failed passwords from anywhere: an exponential, capped wait between attempts once there are many."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._fails: deque = deque(maxlen=MAX_FAILURES_TRACKED)
        self._next = 0.0
        self._lock = threading.Lock()

    def _excess(self, now: float) -> int:
        while self._fails and now - self._fails[0] >= FAIL_WINDOW:
            self._fails.popleft()
        return max(0, len(self._fails) - FREE_FAILURES + 1)

    def delay(self, now: float | None = None) -> float:
        """The wait between two attempts right now (0 while there are few failures)."""
        with self._lock:
            excess = self._excess(self.clock() if now is None else now)
        return 0.0 if excess <= 0 else min(MAX_DELAY, 2.0 ** (excess - 1))

    def admit(self) -> float:
        """0 when an attempt may go ahead now (and reserves the slot: the next one waits a full delay),
        else the seconds to wait."""
        now = self.clock()
        with self._lock:
            excess = self._excess(now)
            if excess <= 0:
                return 0.0
            if now < self._next:
                return self._next - now
            self._next = now + min(MAX_DELAY, 2.0 ** (excess - 1))
            return 0.0

    def fail(self) -> bool:
        """Count one failed password; True when this one started (or raised) the global backoff."""
        now = self.clock()
        with self._lock:
            self._fails.append(now)
            excess = self._excess(now)
            if excess > 0:
                self._next = max(self._next, now + min(MAX_DELAY, 2.0 ** (excess - 1)))
            return excess > 0

    def success(self) -> None:
        with self._lock:
            self._fails.clear()
            self._next = 0.0


class Devices:
    """Browsers that signed in with the password before: a random id and the time it was issued, with an
    HMAC (the key is in the passkey database and is replaced on every reset, change or clear, which ends
    all such cookies). It is not a credential (the password is still needed); it only skips the global
    backoff, so an attack from elsewhere never slows the owner's own browser. It ends after DEVICE_SECONDS
    (checked here, not only by the browser), and a device that fails DEVICE_FAILS times within FAIL_WINDOW
    loses its pass until the window passes. Call valid() off the event loop: it reads the key."""

    def __init__(self, key: Callable[..., bytes | None], clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time):
        self._key = key
        self.clock = clock
        self.wall = wall
        self._fails: dict[str, deque] = {}
        self._lock = threading.Lock()

    def _sign(self, body: str, key: bytes) -> str:
        return hmac.new(key, body.encode("ascii"), hashlib.sha256).hexdigest()[:32]

    def new(self, epoch: int | None = None) -> str | None:
        """A new cookie value; None when *epoch* is given and the auth epoch moved on (the key loader
        checks both in one transaction, so a cookie is never signed with a key made after a reset)."""
        key = self._key(epoch) if epoch is not None else self._key()
        if key is None:
            return None
        body = f"{secrets.token_hex(12)}.{int(self.wall()):x}"
        return f"{body}.{self._sign(body, key)}"

    def valid(self, value: str | None) -> str | None:
        """The device id of a genuine, unexpired cookie value, else None."""
        if not isinstance(value, str) or not 60 <= len(value) <= 80 or value.count(".") != 2:
            return None
        device_id, issued, mac = value.split(".")
        if len(device_id) != 24 or len(mac) != 32 or not 1 <= len(issued) <= 12 or \
                not all(c in "0123456789abcdef" for c in device_id + issued + mac):
            return None
        age = self.wall() - int(issued, 16)
        if not -300 <= age <= DEVICE_SECONDS:
            return None
        return device_id if hmac.compare_digest(mac, self._sign(f"{device_id}.{issued}", self._key())) else None
    def trusted(self, device_id: str | None) -> bool:
        if not device_id:
            return False
        now = self.clock()
        with self._lock:
            q = self._fails.get(device_id)
            while q and now - q[0] >= FAIL_WINDOW:
                q.popleft()
            return not q or len(q) < DEVICE_FAILS

    def fail(self, device_id: str | None) -> None:
        if not device_id:
            return
        with self._lock:
            if len(self._fails) > 10000:
                self._fails.clear()
            self._fails.setdefault(device_id, deque(maxlen=DEVICE_FAILS)).append(self.clock())

    def success(self, device_id: str | None) -> None:
        if device_id:
            with self._lock:
                self._fails.pop(device_id, None)

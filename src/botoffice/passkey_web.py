"""The public ``/auth/*`` endpoints for owner sign-in on the public hostname (passkeys 0.12.52, password 0.12.53).

Only RemoteAccessMiddleware calls this, and only for requests to the configured public host
(``BOT_OFFICE_PUBLIC_HOST``). Everything here is reachable without a session, so every endpoint is small,
rate limited per client IP, same-origin only for POSTs, and answers failures with one generic message.

GET  /auth/login, /auth/set-password,  the sign-in, set-password and passkey enrollment page (one static
     /auth/enroll                      page, strict CSP)
GET  /auth/static/login.js, login.css  its script and style
POST /auth/password/login              the owner password -> session cookie (0.12.53, the main way in)
POST /auth/password/link               is this one-time set-password link still usable? (nothing consumed)
POST /auth/password/set                choose the password with a one-time link made on the host -> session
POST /auth/login/options, /verify       a WebAuthn assertion against a stored passkey -> session cookie
POST /auth/enroll/options, /verify      a new passkey with a one-time code made on the host -> session cookie
POST /auth/logout                      ends this browser's session (server-side) and clears the cookie
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

from . import owner_password, passkey
from .owner_password import PasswordRejected
from .passkey import PasskeyBusy, PasskeyError, PasskeyStore

log = logging.getLogger("botoffice.passkey")

STATIC = Path(__file__).parent / "static"
PAGES = {"/auth/login": "login.html", "/auth/enroll": "login.html", "/auth/set-password": "login.html"}
POST_PATHS = ("/auth/login/options", "/auth/login/verify", "/auth/enroll/options", "/auth/enroll/verify",
              "/auth/password/login", "/auth/password/link", "/auth/password/set", "/auth/logout")
ASSETS = {"/auth/static/login.js": ("login.js", b"text/javascript; charset=utf-8"),
          "/auth/static/login.css": ("login.css", b"text/css; charset=utf-8")}
MAX_BODY = 64 * 1024
PAGE_CSP = (b"default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
            b"base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
COMMON_HEADERS = [
    (b"cache-control", b"no-store"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (b"cross-origin-opener-policy", b"same-origin"),
]
MAX_PENDING = 16   # database / WebAuthn work waiting off the event loop at once; more get 503 at once
MAX_LOGOUT_PENDING = 8
# own small pools (never the default executor the app uses): auth work, and capacity reserved for logout
_AUTH_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="botoffice-passkey")
_LOGOUT_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="botoffice-logout")
GENERIC_FAIL = "That did not work. Try again, or ask for a new enrollment link."
WRONG_PASSWORD = "Wrong password."
LINK_FAIL = "This link does not work any more (it was used, it expired, or it is incomplete). Ask for a new one."


class Backoff(Exception):
    """The global failed-password backoff says wait (0.12.53)."""

    def __init__(self, wait: float):
        super().__init__(f"wait {wait:.0f}s")
        self.wait = wait


def session_token(headers: dict[bytes, list[bytes]], name: str = passkey.SESSION_COOKIE) -> str | None:
    """The session cookie's value (or another named cookie's), or None. Two cookies of that name are
    refused (cookie tossing)."""
    found: list[str] = []
    for raw in headers.get(b"cookie", []):
        jar = SimpleCookie()
        try:
            jar.load(raw.decode("latin-1"))
        except Exception:   # noqa: BLE001  a malformed Cookie header is just no session
            continue
        if name in jar:
            found.append(jar[name].value)
        # SimpleCookie keeps only the last of repeated names: count them in the raw header too
        if raw.count(name.encode() + b"=") > 1:
            return None
    return found[0] if len(found) == 1 else None


def set_cookie(token: str) -> bytes:
    return (f"{passkey.SESSION_COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Strict; "
            f"Max-Age={passkey.SESSION_MAX_SECONDS}").encode("ascii")


def device_cookie(value: str) -> bytes:
    return (f"{owner_password.DEVICE_COOKIE}={value}; Path=/; Secure; HttpOnly; SameSite=Strict; "
            f"Max-Age={owner_password.DEVICE_SECONDS}").encode("ascii")


def clear_cookie() -> bytes:
    return f"{passkey.SESSION_COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0".encode("ascii")


class PasskeyGate:
    def __init__(self, store: PasskeyStore, security: passkey.SecurityLog,
                 limiter: passkey.RateLimiter | None = None, ceremonies: passkey.Ceremonies | None = None):
        self.store = store
        self.security = security
        self.limiter = limiter or passkey.RateLimiter()
        self.ceremonies = ceremonies or passkey.Ceremonies()
        self.backoff = owner_password.GlobalBackoff()
        self.devices = owner_password.Devices(store.device_key)
        self._pending = 0          # touched only on the event loop
        self._logout_pending = 0

    async def off_loop(self, fn, *args):
        """Run blocking work (SQLite, signature checks) in a worker thread, at most MAX_PENDING at once, so
        no flood of unauthenticated requests can stall the event loop (codex review r3)."""
        if self._pending >= MAX_PENDING:
            raise PasskeyBusy("auth work queue full")
        return await self._submit(_AUTH_POOL, "_pending", fn, *args)

    async def _submit(self, pool, counter: str, fn, *args):
        """The slot is released when the worker is really done, not when the request goes away: a client
        that disconnects can never pile up work behind the cap (codex review r5)."""
        loop = asyncio.get_running_loop()
        setattr(self, counter, getattr(self, counter) + 1)
        try:
            work = pool.submit(fn, *args)
        except BaseException:
            setattr(self, counter, getattr(self, counter) - 1)
            raise
        work.add_done_callback(lambda _f: loop.call_soon_threadsafe(
            lambda: setattr(self, counter, getattr(self, counter) - 1)))
        return await asyncio.wrap_future(work)

    async def identify_async(self, token: str | None, host: str):
        """identify(), answered from memory when the session is cached and no write (touch) is due, else
        off the event loop."""
        if token and self.store.is_cached(token):
            return self.identify(token, host)
        return await self.off_loop(self.identify, token, host)

    # -- used by the middleware
    def identify(self, token: str | None, host: str):
        """A RemoteIdentity for a live session cookie on *host*, else None."""
        from .remote_access import ROLE_OWNER, RemoteIdentity
        if not token:
            return None
        found = self.store.session(token, host)
        if found is None:
            return None
        return RemoteIdentity("user", "owner", f"owner ({found.credential_name})", ROLE_OWNER, found.expires_at,
                              via="passkey", binding=(found.id, found.csrf, found.credential), host=host)

    def still_valid(self, identity) -> bool:
        if not identity.binding:
            return False
        found = self.store.session_by_id(identity.binding[0])
        return found is not None and found.rp_id == identity.host

    # -- the endpoints
    async def handle(self, scope, receive, send, host: str, ip: str, headers: dict[bytes, list[bytes]]) -> None:
        method = scope.get("method", "GET").upper()
        path = scope.get("path", "")
        if method in ("GET", "HEAD"):
            if path in PAGES:
                await self._file(send, PAGES[path], b"text/html; charset=utf-8", method)
                return
            if path in ASSETS:
                name, ctype = ASSETS[path]
                await self._file(send, name, ctype, method)
                return
            await self._json(send, 404, {"detail": "not found"})
            return
        if method != "POST" or path not in POST_PATHS:
            await self._json(send, 405 if path.startswith("/auth/") else 404, {"detail": "not allowed"})
            return
        origin = (headers.get(b"origin") or [b""])[0].decode("latin-1")
        if path == "/auth/logout":
            # never throttled (a signed-in owner must always be able to end the session), same-origin only
            if origin != f"https://{host}":
                await self._json(send, 403, {"detail": "cross-site request refused"})
                return
            await self._logout(send, host, ip, headers)
            return
        wait = self.limiter.hit(ip)   # before anything is logged: a flood is bounded here first
        if wait:
            self.security.record("rate_limited", ip, path)
            await self._json(send, 429, {"detail": "Too many attempts. Wait a few minutes and try again."},
                             extra=[(b"retry-after", str(int(wait) + 1).encode())])
            return
        if origin != f"https://{host}":
            self.security.record("cross_site", ip, path, failure=True)
            await self._json(send, 403, {"detail": "cross-site request refused"})
            return
        ctype = (headers.get(b"content-type") or [b""])[0].split(b";")[0].strip().lower()
        if ctype != b"application/json":
            await self._json(send, 415, {"detail": "send JSON"})
            return
        body = await self._body(receive)
        try:
            data = json.loads(body) if body is not None else None
        except ValueError:
            data = None
        if not isinstance(data, dict):
            await self._json(send, 400, {"detail": "bad request"})
            return
        try:
            status, payload, extra = await self.off_loop(self._attempt, path, data, host, ip, headers)
        except PasskeyBusy:
            status, payload, extra = 503, {"detail": "Busy. Try again in a minute."}, [(b"retry-after", b"30")]
        await self._json(send, status, payload, extra=extra)

    def _attempt(self, path: str, data: dict, host: str, ip: str, headers) -> tuple[int, Any, list]:
        """One auth POST in the worker thread, failure accounting included: a client that disconnects
        while its password is checked is still counted toward the lockout and the backoff (codex r2)."""
        attempt: dict = {}   # the password login's remembered device, filled in by _work
        try:
            return self._work(path, data, host, ip, headers, attempt)
        except Backoff as exc:
            wait = int(exc.wait) + 1
            self.security.record("password_backoff", ip, f"{wait}s")
            return 429, {"detail": f"Too many wrong passwords recently. Wait {wait} seconds and try again.",
                         "retry_after": wait}, [(b"retry-after", str(wait).encode())]
        except PasswordRejected as exc:   # a usable link, a password that is too weak: not a failed attempt
            return 400, {"detail": str(exc), "weak": True}, []
        except PasskeyError as exc:
            locked = self.limiter.fail(ip)
            self.security.record("auth_failed", ip, f"{path} {exc}", failure=True)
            if locked:
                self.security.record("lockout", ip, f"{passkey.FAILS_BEFORE_LOCKOUT} failures")
            if path == "/auth/password/login":
                self.devices.fail(attempt.get("device"))
                if self.backoff.fail():
                    self.security.record("password_backoff", ip, f"global wait {self.backoff.delay():.0f}s")
                return 401, {"detail": WRONG_PASSWORD}, []
            return 400, {"detail": LINK_FAIL if path.startswith("/auth/password/") else GENERIC_FAIL}, []

    def _work(self, path: str, data: dict, host: str, ip: str, headers, attempt: dict) -> tuple[int, Any, list]:
        """The blocking part of one auth POST (runs in a worker thread): (status, payload, extra headers)."""
        if path == "/auth/password/login":
            # the global backoff (many failures from many addresses); a remembered device skips it. Checked
            # here, off the event loop: a device cookie's check reads its key from the database (codex r1)
            device = attempt["device"] = self.devices.valid(session_token(headers, owner_password.DEVICE_COOKIE))
            if not self.devices.trusted(device):
                wait = self.backoff.admit()
                if wait:
                    raise Backoff(wait)
            stored, epoch = self.store.password_state()
            ok, rehashed = owner_password.verify(stored, data.get("password"))
            if not ok:
                raise PasskeyError("wrong password" if stored else "wrong password (none is set)")
            if rehashed:
                self.store.rehash_password(stored, rehashed)
            status, payload, extra = self._signed_in(passkey.PASSWORD_CREDENTIAL, host, ip, headers, "password", epoch)
            self.backoff.success()
            self.devices.success(device)
            return status, payload, extra + ([] if device else self._device_cookie(epoch))
        if path == "/auth/password/link":
            self.store.check_enroll_code(data.get("code"), host, kind="password")
            return 200, {"ok": True, "replaces": self.store.password_hash() is not None}, []
        if path == "/auth/password/set":
            code = data.get("code")
            self.store.check_enroll_code(code, host, kind="password")
            password = owner_password.check_policy(data.get("password"))   # PasswordRejected: try again
            if not isinstance(data.get("confirm"), str) or owner_password.normalize(data["confirm"]) != password:
                raise PasswordRejected("The two passwords are not the same.")
            ended, epoch = self.store.set_password_with_code(code, host, owner_password.hash_password(password))
            self.security.record("password_set", ip, f"by link, {ended} session(s) ended")
            self.backoff.success()
            status, payload, extra = self._signed_in(passkey.PASSWORD_CREDENTIAL, host, ip, headers, "password-link",
                                                     epoch)
            return status, payload, extra + self._device_cookie(epoch)
        if path == "/auth/login/options":
            options, challenge = passkey.authentication_options(host)
            ceremony = self.ceremonies.put({"kind": "login", "challenge": challenge}, ip)
            return 200, {"ceremony": ceremony, "options": json.loads(options)}, []
        if path == "/auth/login/verify":
            cer = self.ceremonies.take(data.get("ceremony"), "login")
            epoch = self.store.auth_epoch()
            cid = passkey.verify_authentication(self.store, data.get("credential"), cer["challenge"], host,
                                                f"https://{host}")
            return self._signed_in(cid, host, ip, headers, "login", epoch)
        if path == "/auth/enroll/options":
            code = data.get("code")
            suggested = self.store.check_enroll_code(code, host)
            name = passkey.clean_name(data.get("name"), suggested)
            options, challenge = passkey.registration_options(self.store, host, name)
            ceremony = self.ceremonies.put({"kind": "enroll", "challenge": challenge, "code": code, "name": name}, ip)
            return 200, {"ceremony": ceremony, "options": json.loads(options), "name": name}, []
        cer = self.ceremonies.take(data.get("ceremony"), "enroll")
        epoch = self.store.auth_epoch()
        verified = passkey.verify_registration(data.get("credential"), cer["challenge"], host, f"https://{host}")
        response = (data.get("credential") or {}).get("response") if isinstance(data.get("credential"), dict) else None
        transports = response.get("transports") if isinstance(response, dict) else None
        transports = [t for t in transports if isinstance(t, str)][:8] if isinstance(transports, list) else []
        cid = self.store.add_credential(cer["code"], host, verified.credential_id, verified.credential_public_key,
                                        verified.sign_count, cer["name"], transports, str(verified.aaguid or ""))
        self.security.record("enrolled", ip, f"{cid} {cer['name']}")
        return self._signed_in(cid, host, ip, headers, "enroll", epoch)

    def _device_cookie(self, epoch: int) -> list:
        """A remembered-device cookie, signed only while the auth epoch is still *epoch*: a reset or change
        that committed meanwhile (and replaced the key) gets none (codex r2)."""
        value = self.devices.new(epoch)
        return [(b"set-cookie", device_cookie(value))] if value else []

    def _signed_in(self, cid: str, host: str, ip: str, headers, how: str, epoch: int | None) -> tuple[int, Any, list]:
        agent = (headers.get(b"user-agent") or [b""])[0].decode("latin-1")
        token, found = self.store.new_session(cid, host, ip, agent, epoch=epoch)
        self.security.record("signed_in", ip, f"{how} {cid} {found.id}")
        return 200, {"ok": True, "redirect": "/"}, [(b"set-cookie", set_cookie(token))]

    def _end_session(self, token: str, host: str, ip: str) -> None:
        found = self.store.session(token, host)
        if found is not None:
            self.store.revoke_session(found.id)
            self.security.record("signed_out", ip, found.id)

    async def _logout(self, send, host: str, ip: str, headers) -> None:
        # its own reserved, bounded capacity (not off_loop's): a login flood never stops the owner from
        # ending a session, and a logout flood is bounded too. No plausible cookie: nothing to look up.
        token = session_token(headers) or ""
        if 20 <= len(token) <= 100:
            if self._logout_pending >= MAX_LOGOUT_PENDING:
                await self._json(send, 503, {"detail": "Busy. Try again in a minute."}, extra=[(b"retry-after", b"5")])
                return
            await self._submit(_LOGOUT_POOL, "_logout_pending", self._end_session, token, host, ip)
        await self._json(send, 200, {"ok": True}, extra=[(b"set-cookie", clear_cookie())])

    # -- plumbing
    @staticmethod
    async def _body(receive) -> bytes | None:
        chunks, size = [], 0
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                return None
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > MAX_BODY:
                return None
            chunks.append(chunk)
            if not message.get("more_body"):
                return b"".join(chunks)

    @staticmethod
    async def _file(send, name: str, ctype: bytes, method: str) -> None:
        body = (STATIC / name).read_bytes()
        headers = [(b"content-type", ctype), (b"content-length", str(len(body)).encode()),
                   (b"content-security-policy", PAGE_CSP), *COMMON_HEADERS]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"" if method == "HEAD" else body})

    @staticmethod
    async def _json(send, status: int, payload: Any, extra: list | None = None) -> None:
        body = json.dumps(payload).encode()
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                   *COMMON_HEADERS, *(extra or [])]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

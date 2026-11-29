"""The public ``/auth/*`` endpoints for passkey login on the public hostname (0.12.52).

Only RemoteAccessMiddleware calls this, and only for requests to the configured public host
(``BOT_OFFICE_PUBLIC_HOST``). Everything here is reachable without a session, so every endpoint is small,
rate limited per client IP, same-origin only for POSTs, and answers failures with one generic message.

GET  /auth/login, /auth/enroll         the sign-in / enrollment page (one static page, strict CSP)
GET  /auth/static/login.js, login.css  its script and style
POST /auth/login/options, /verify       a WebAuthn assertion against a stored passkey -> session cookie
POST /auth/enroll/options, /verify      a new passkey with a one-time code made on the host -> session cookie
POST /auth/logout                      ends this browser's session (server-side) and clears the cookie
"""
from __future__ import annotations

import json
import logging
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

from . import passkey
from .passkey import PasskeyError, PasskeyStore

log = logging.getLogger("botoffice.passkey")

STATIC = Path(__file__).parent / "static"
PAGES = {"/auth/login": "login.html", "/auth/enroll": "login.html"}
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
GENERIC_FAIL = "That did not work. Try again, or ask for a new enrollment link."


def session_token(headers: dict[bytes, list[bytes]]) -> str | None:
    """The session cookie's value, or None. Two cookies of that name are refused (cookie tossing)."""
    found: list[str] = []
    for raw in headers.get(b"cookie", []):
        jar = SimpleCookie()
        try:
            jar.load(raw.decode("latin-1"))
        except Exception:   # noqa: BLE001  a malformed Cookie header is just no session
            continue
        if passkey.SESSION_COOKIE in jar:
            found.append(jar[passkey.SESSION_COOKIE].value)
        # SimpleCookie keeps only the last of repeated names: count them in the raw header too
        if raw.count(passkey.SESSION_COOKIE.encode() + b"=") > 1:
            return None
    return found[0] if len(found) == 1 else None


def set_cookie(token: str) -> bytes:
    return (f"{passkey.SESSION_COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Strict; "
            f"Max-Age={passkey.SESSION_MAX_SECONDS}").encode("ascii")


def clear_cookie() -> bytes:
    return f"{passkey.SESSION_COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0".encode("ascii")


class PasskeyGate:
    def __init__(self, store: PasskeyStore, security: passkey.SecurityLog,
                 limiter: passkey.RateLimiter | None = None, ceremonies: passkey.Ceremonies | None = None):
        self.store = store
        self.security = security
        self.limiter = limiter or passkey.RateLimiter()
        self.ceremonies = ceremonies or passkey.Ceremonies()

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
                              via="passkey", binding=(found.id, found.csrf), host=host)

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
        if method != "POST" or path not in ("/auth/login/options", "/auth/login/verify", "/auth/enroll/options",
                                            "/auth/enroll/verify", "/auth/logout"):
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
            if path == "/auth/login/options":
                options, challenge = passkey.authentication_options(host)
                ceremony = self.ceremonies.put({"kind": "login", "challenge": challenge})
                await self._json(send, 200, {"ceremony": ceremony, "options": json.loads(options)})
            elif path == "/auth/login/verify":
                cer = self.ceremonies.take(data.get("ceremony"), "login")
                cid = passkey.verify_authentication(self.store, data.get("credential"), cer["challenge"], host,
                                                    f"https://{host}")
                await self._signed_in(send, cid, host, ip, headers, "login")
            elif path == "/auth/enroll/options":
                code = data.get("code")
                suggested = self.store.check_enroll_code(code, host)
                name = passkey.clean_name(data.get("name"), suggested)
                options, challenge = passkey.registration_options(self.store, host, name)
                ceremony = self.ceremonies.put({"kind": "enroll", "challenge": challenge, "code": code, "name": name})
                await self._json(send, 200, {"ceremony": ceremony, "options": json.loads(options), "name": name})
            else:
                cer = self.ceremonies.take(data.get("ceremony"), "enroll")
                verified = passkey.verify_registration(data.get("credential"), cer["challenge"], host, f"https://{host}")
                transports = (data.get("credential") or {}).get("response", {}).get("transports") \
                    if isinstance((data.get("credential") or {}).get("response"), dict) else None
                transports = [t for t in transports if isinstance(t, str)][:8] if isinstance(transports, list) else []
                cid = self.store.add_credential(cer["code"], host, verified.credential_id, verified.credential_public_key,
                                                verified.sign_count, cer["name"], transports, str(verified.aaguid or ""))
                self.security.record("enrolled", ip, f"{cid} {cer['name']}")
                await self._signed_in(send, cid, host, ip, headers, "enroll")
        except PasskeyError as exc:
            locked = self.limiter.fail(ip)
            self.security.record("auth_failed", ip, f"{path} {exc}", failure=True)
            if locked:
                self.security.record("lockout", ip, f"{passkey.FAILS_BEFORE_LOCKOUT} failures")
            await self._json(send, 400, {"detail": GENERIC_FAIL})

    async def _signed_in(self, send, cid: str, host: str, ip: str, headers, how: str) -> None:
        agent = (headers.get(b"user-agent") or [b""])[0].decode("latin-1")
        token, found = self.store.new_session(cid, host, ip, agent)
        self.security.record("signed_in", ip, f"{how} {cid} {found.id}")
        await self._json(send, 200, {"ok": True, "redirect": "/"}, extra=[(b"set-cookie", set_cookie(token))])

    async def _logout(self, send, host: str, ip: str, headers) -> None:
        found = self.store.session(session_token(headers) or "", host)
        if found is not None:
            self.store.revoke_session(found.id)
            self.security.record("signed_out", ip, found.id)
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

"""0.12.52: passkey sign-in on the public hostname (passkey.py, passkey_web.py, remote_access.py).

The store, rate limiter and security log are tested directly; the gating, ceremonies, CSRF and revocation
go through the real app with a small software authenticator (P-256, "none" attestation) so py_webauthn
verifies real signatures. No key material is committed: keys are made per test.
"""
import hashlib
import json
import os
import stat
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from botoffice import passkey, passkey_web
from botoffice import remote_access as ra

HOST = "office.example.test"
ORIGIN = f"https://{HOST}"


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def make_store(tmp_path, clock=None):
    return passkey.PasskeyStore(tmp_path / "passkeys.sqlite3", clock=clock or Clock())


def add_passkey(store, host=HOST, name="phone"):
    code, _ = store.new_enroll_code(host, 1)
    return store.add_credential(code, host, os.urandom(16), b"pk", 0, name)


# ---------------------------------------------------------------- enrollment codes
def test_enroll_code_is_single_use(tmp_path):
    store = make_store(tmp_path)
    code, _ = store.new_enroll_code(HOST, 1, "phone")
    assert store.check_enroll_code(code, HOST) == "phone"
    store.add_credential(code, HOST, b"c" * 16, b"pk", 0, "phone")
    with pytest.raises(passkey.PasskeyError):
        store.check_enroll_code(code, HOST)
    with pytest.raises(passkey.PasskeyError):
        store.add_credential(code, HOST, b"d" * 16, b"pk", 0, "again")
    assert len(store.list_credentials()) == 1


def test_enroll_code_expires(tmp_path):
    clock = Clock()
    store = make_store(tmp_path, clock)
    code, expires = store.new_enroll_code(HOST, 0.5)
    assert expires == clock.t + 43200
    clock.t += 43201
    with pytest.raises(passkey.PasskeyError, match="expired"):
        store.check_enroll_code(code, HOST)
    with pytest.raises(passkey.PasskeyError):
        store.add_credential(code, HOST, b"c" * 16, b"pk", 0, "late")


def test_enroll_code_limits_and_host(tmp_path):
    store = make_store(tmp_path)
    for days in (0, -1, 7.5, 30):
        with pytest.raises(ValueError):
            store.new_enroll_code(HOST, days)
    code, _ = store.new_enroll_code(HOST, 1)
    with pytest.raises(passkey.PasskeyError, match="another host"):
        store.check_enroll_code(code, "other.example.test")
    with pytest.raises(passkey.PasskeyError):
        store.check_enroll_code("x" * 43, HOST)
    assert store.cancel_enroll_codes() == 1
    with pytest.raises(passkey.PasskeyError):
        store.check_enroll_code(code, HOST)


def test_only_digests_are_stored(tmp_path):
    store = make_store(tmp_path)
    code, _ = store.new_enroll_code(HOST, 1)
    cid = store.add_credential(code, HOST, b"c" * 16, b"pk", 0, "phone")
    token, _ = store.new_session(cid, HOST)
    raw = (tmp_path / "passkeys.sqlite3").read_bytes()
    assert code.encode() not in raw and token.encode() not in raw
    assert stat.S_IMODE((tmp_path / "passkeys.sqlite3").stat().st_mode) == 0o600


# ---------------------------------------------------------------- sessions
def test_session_lifecycle_and_revocation(tmp_path):
    clock = Clock()
    store = make_store(tmp_path, clock)
    cid = add_passkey(store)
    token, sess = store.new_session(cid, HOST, "203.0.113.5", "UA")
    assert store.session(token, HOST).id == sess.id
    assert store.session(token, "other.example.test") is None
    assert store.session("nope" * 10, HOST) is None
    assert store.revoke_session(sess.id)
    assert store.session(token, HOST) is None
    # revoking the passkey ends all of its sessions
    t2, s2 = store.new_session(cid, HOST)
    assert store.session(t2, HOST)
    assert store.revoke_credential(cid)
    assert store.session(t2, HOST) is None and store.session_by_id(s2.id) is None


def test_session_idle_expiry_slides_but_absolute_holds(tmp_path):
    clock = Clock()
    store = make_store(tmp_path, clock)
    cid = add_passkey(store)
    token, _ = store.new_session(cid, HOST)
    for _ in range(3):   # used every 25 days (75 > 30 idle): the idle expiry keeps moving
        clock.t += 25 * 86400
        assert store.session(token, HOST) is not None
    clock.t = store._load_session(passkey.digest(token)).absolute_expires + 1
    assert store.session(token, HOST) is None      # 90 days after sign-in: over, however active


def test_session_idle_expiry(tmp_path):
    clock = Clock()
    store = make_store(tmp_path, clock)
    token, _ = store.new_session(add_passkey(store), HOST)
    clock.t += passkey.SESSION_IDLE_SECONDS + 1
    assert store.session(token, HOST) is None


def test_revocation_by_another_process_seen_within_cache(tmp_path):
    clock = Clock()
    app_store = make_store(tmp_path, clock)
    cli_store = make_store(tmp_path, clock)
    token, sess = app_store.new_session(add_passkey(app_store), HOST)
    assert app_store.session(token, HOST)
    cli_store.revoke_session(sess.id)
    clock.t += passkey.CACHE_SECONDS + 0.1
    assert app_store.session(token, HOST) is None


# ---------------------------------------------------------------- rate limits and the security log
def test_rate_limit_per_ip():
    clock = Clock(0.0)
    rl = passkey.RateLimiter(clock)
    for _ in range(passkey.AUTH_PER_IP):
        assert rl.hit("198.51.100.1") == 0
    assert rl.hit("198.51.100.1") > 0
    assert rl.hit("198.51.100.2") == 0          # another IP is not affected
    clock.t += passkey.AUTH_WINDOW
    assert rl.hit("198.51.100.1") == 0


def test_lockout_after_failures():
    clock = Clock(0.0)
    rl = passkey.RateLimiter(clock)
    assert not any(rl.fail("198.51.100.1") for _ in range(passkey.FAILS_BEFORE_LOCKOUT - 1))
    assert rl.fail("198.51.100.1") is True
    assert rl.hit("198.51.100.1") > 0
    clock.t += passkey.LOCKOUT_SECONDS
    assert rl.hit("198.51.100.1") == 0


def test_security_log_alerts_on_bursts_only(tmp_path):
    clock = Clock()
    alerts = []
    sec = passkey.SecurityLog(tmp_path / "sec.jsonl", alerts.append, clock)
    for _ in range(passkey.BURST_FAILURES - 1):
        sec.record("auth_failed", "198.51.100.1", "x", failure=True)
    sec.record("signed_in", "198.51.100.1")
    assert alerts == []
    sec.record("auth_failed", "198.51.100.1", "x", failure=True)
    assert alerts == ["remote_login_failure_burst"]
    sec.record("auth_failed", "198.51.100.1", "x", failure=True)
    assert alerts == ["remote_login_failure_burst"]      # once per ALERT_REPEAT_SECONDS
    sec.record("lockout", "198.51.100.1")
    assert alerts[-1] == "remote_login_lockout"
    lines = (tmp_path / "sec.jsonl").read_text().splitlines()
    assert all(json.loads(line)["kind"] for line in lines)
    assert stat.S_IMODE((tmp_path / "sec.jsonl").stat().st_mode) == 0o600


def test_session_cookie_parsing():
    name = passkey.SESSION_COOKIE
    assert passkey_web.session_token({b"cookie": [f"a=1; {name}=abc; b=2".encode()]}) == "abc"
    assert passkey_web.session_token({b"cookie": [f"{name}=abc; {name}=def".encode()]}) is None
    assert passkey_web.session_token({b"cookie": [f"{name}=abc".encode(), f"{name}=def".encode()]}) is None
    assert passkey_web.session_token({}) is None
    cookie = passkey_web.set_cookie("tok").decode()
    for part in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
        assert part in cookie
    assert "Domain" not in cookie and cookie.startswith("__Host-")


def test_session_cookie_never_reaches_the_app():
    scope = {"headers": [(b"cookie", f"a=1; {passkey.SESSION_COOKIE}=secret; b=2".encode()), (b"host", b"h")]}
    out = dict(ra._without_credentials(scope)["headers"])
    assert b"secret" not in out[b"cookie"] and b"a=1" in out[b"cookie"]


def test_public_host_validation(monkeypatch):
    monkeypatch.delenv(passkey.HOST_ENV, raising=False)
    assert passkey.public_host() is None
    monkeypatch.setenv(passkey.HOST_ENV, "Office.Example.Test.")
    assert passkey.public_host() == HOST
    for bad in ("https://x.test", "x.test:443", "localhost", "a b.test"):
        monkeypatch.setenv(passkey.HOST_ENV, bad)
        with pytest.raises(ValueError):
            passkey.public_host()


def test_client_ip_prefers_last_forwarded_hop():
    assert ra.client_ip({"client": ("127.0.0.1", 1)}, {b"x-forwarded-for": [b"1.2.3.4, 203.0.113.9"]}) == "203.0.113.9"
    assert ra.client_ip({"client": ("127.0.0.1", 1)}, {}) == "127.0.0.1"
    assert ra.client_ip({"client": ("127.0.0.1", 1)}, {b"x-forwarded-for": [b"<script>"]}) == "127.0.0.1"


# ---------------------------------------------------------------- a software authenticator
cryptography = pytest.importorskip("cryptography")
cbor2 = pytest.importorskip("cbor2")
pytest.importorskip("webauthn")
from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402


def b64(data: bytes) -> str:
    return passkey.b64url(data)


class SoftAuthenticator:
    def __init__(self, rp_id=HOST, origin=ORIGIN):
        self.rp_id, self.origin = rp_id, origin
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)
        self.count = 0
        self.user = b""

    def _client_data(self, kind, challenge):
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin, "crossOrigin": False}).encode()

    def create(self, options):
        self.user = passkey.unb64url(options["user"]["id"])
        nums = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})
        auth = (hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x45]) + struct.pack(">I", self.count)
                + b"\0" * 16 + struct.pack(">H", len(self.cred_id)) + self.cred_id + cose)
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(self._client_data("webauthn.create", options["challenge"])),
                             "attestationObject": b64(att), "transports": ["internal"]},
                "clientExtensionResults": {}}

    def get(self, options, uv=True):
        self.count += 1
        auth = hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x05 if uv else 0x01]) + struct.pack(">I", self.count)
        cdj = self._client_data("webauthn.get", options["challenge"])
        sig = self.key.sign(auth + hashlib.sha256(cdj).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(cdj), "authenticatorData": b64(auth), "signature": b64(sig),
                             "userHandle": b64(self.user)}, "clientExtensionResults": {}}


# ---------------------------------------------------------------- through the real app
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from botoffice.api import create_app  # noqa: E402

KEY = "test-key-not-a-secret-" + "y" * 30


def remote(ip="203.0.113.7", **extra):
    return {"host": HOST, "x-forwarded-for": ip, **extra}


def post_headers(ip="203.0.113.7", **extra):
    return remote(ip, origin=ORIGIN, **extra)


@pytest.fixture
def app_client(settings, tmp_path, monkeypatch):
    monkeypatch.setenv(passkey.HOST_ENV, HOST)
    cfg = tmp_path / "remote_access.json"
    monkeypatch.setenv(ra.CONFIG_ENV, str(cfg))
    cfg.write_text(json.dumps({"enabled": True, "hostnames": [HOST], "shared_keys": {
        hashlib.sha256(KEY.encode()).hexdigest(): {"name": "claude-cloud", "expires_at": "2099-01-01T00:00:00Z"}}}))
    app = create_app(settings=settings)
    with TestClient(app) as c:
        c.app_state = app.state
        yield c


def cookie_of(response):
    raw = response.headers.get("set-cookie", "")
    assert raw.startswith(passkey.SESSION_COOKIE + "=")
    for part in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
        assert part in raw
    return raw.split(";")[0].split("=", 1)[1]


def jar(token):
    return {"cookie": f"{passkey.SESSION_COOKIE}={token}"}


def enroll(client, auth, ip="203.0.113.7", days=1):
    code, _ = client.app_state.passkey_gate.store.new_enroll_code(HOST, days, "phone")
    start = client.post("/auth/enroll/options", headers=post_headers(ip), json={"code": code, "name": "my phone"})
    assert start.status_code == 200, start.text
    done = client.post("/auth/enroll/verify", headers=post_headers(ip),
                       json={"ceremony": start.json()["ceremony"], "credential": auth.create(start.json()["options"])})
    client.cookies.clear()
    return code, done


def login(client, auth, ip="203.0.113.7", **kw):
    start = client.post("/auth/login/options", headers=post_headers(ip), json={})
    assert start.status_code == 200, start.text
    done = client.post("/auth/login/verify", headers=post_headers(ip),
                       json={"ceremony": start.json()["ceremony"], "credential": auth.get(start.json()["options"], **kw)})
    client.cookies.clear()
    return done


def test_unauthenticated_requests_are_gated(app_client):
    c = app_client
    r = c.get("/", headers=remote(), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/auth/login"
    r = c.get("/v1/bots/x/attachments/y", headers=remote(accept="text/html"), follow_redirects=False)
    assert r.status_code == 303
    for method, path in [("GET", "/v1/bots"), ("GET", "/v1/settings"), ("GET", "/v1/remote/whoami"),
                         ("GET", "/static/vendor/novnc/vnc.html"), ("POST", "/v1/jobs"), ("GET", "/v1/passkeys"),
                         ("GET", "/v1/agent/tasks"), ("POST", "/v1/slots/desktop-1/exec"), ("GET", "/mcp"),
                         ("DELETE", "/v1/passkeys/pk_000000000000"), ("GET", "/v1/needs-you")]:
        r = c.request(method, path, headers=remote())
        assert r.status_code == 401, (method, path, r.status_code)
        assert r.json() == {"detail": "sign in required"}
    r = c.get("/v1/bots", headers=remote(**jar("forged-session-value-forged-session")))
    assert r.status_code == 401


def test_public_healthz_is_minimal(app_client):
    r = app_client.get("/healthz", headers=remote())
    assert set(r.json()) == {"ok"}
    local = app_client.get("/healthz")
    assert len(local.json()) > 1 and "version" in local.json()


def test_local_access_unchanged(app_client):
    assert app_client.get("/v1/bots").status_code == 401
    assert app_client.get("/v1/bots", headers={"authorization": "Bearer test-token"}).status_code == 200
    assert app_client.get("/v1/remote/whoami").json() == {"remote": False}


def test_proxy_headers_make_a_request_remote(app_client):
    # through the proxy with some other Host: never treated as local, even with the bearer token
    r = app_client.get("/v1/bots", headers={"x-forwarded-for": "203.0.113.7", "authorization": "Bearer test-token"})
    assert r.status_code == 403


def test_login_page_is_public_with_strict_csp(app_client):
    for path in ("/auth/login", "/auth/enroll"):
        r = app_client.get(path, headers=remote())
        assert r.status_code == 200 and "text/html" in r.headers["content-type"]
        csp = r.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp
    assert app_client.get("/auth/static/login.js", headers=remote()).status_code == 200
    assert app_client.get("/auth/nothing", headers=remote()).status_code == 404
    # the auth endpoints only exist on the public host, not locally
    assert app_client.get("/auth/login").status_code == 404


def test_enroll_login_logout_and_revocation(app_client):
    c = app_client
    auth = SoftAuthenticator()
    code, done = enroll(c, auth)
    assert done.status_code == 200, done.text
    token = cookie_of(done)
    who = c.get("/v1/remote/whoami", headers=remote(**jar(token))).json()
    assert who["role"] == "owner" and who["via"] == "passkey" and len(who["csrf"]) >= 40
    assert c.get("/v1/bots", headers=remote(**jar(token))).status_code == 200
    assert c.get("/", headers=remote(**jar(token))).status_code == 200
    # the code made one passkey; it cannot make another
    again = c.post("/auth/enroll/options", headers=post_headers(), json={"code": code})
    assert again.status_code == 400
    # a fresh login with the same passkey gives a second session
    second = login(c, auth)
    assert second.status_code == 200, second.text
    token2 = cookie_of(second)
    listed = c.get("/v1/passkeys", headers=remote(**jar(token2))).json()
    assert len(listed["passkeys"]) == 1 and len(listed["sessions"]) == 2
    assert sum(s["current"] for s in listed["sessions"]) == 1
    # logout ends that session server-side
    out = c.post("/auth/logout", headers=post_headers(**jar(token2)))
    assert out.status_code == 200 and "Max-Age=0" in out.headers["set-cookie"]
    assert c.get("/v1/bots", headers=remote(**jar(token2))).status_code == 401
    # revoking a session from Settings (here: the local GUI) ends it at once
    first_id = c.get("/v1/remote/whoami", headers=remote(**jar(token))).json()["session"]
    r = c.delete(f"/v1/passkeys/sessions/{first_id}", headers={"authorization": "Bearer test-token"})
    assert r.status_code == 200
    assert c.get("/v1/bots", headers=remote(**jar(token))).status_code == 401


def test_revoked_passkey_cannot_sign_in(app_client):
    c = app_client
    auth = SoftAuthenticator()
    _, done = enroll(c, auth)
    pk = c.app_state.passkey_gate.store.list_credentials()[0]["id"]
    assert c.delete(f"/v1/passkeys/{pk}", headers={"authorization": "Bearer test-token"}).status_code == 200
    assert c.get("/v1/bots", headers=remote(**jar(cookie_of(done)))).status_code == 401
    assert login(c, auth).status_code == 400


def test_login_needs_user_verification_and_right_origin(app_client):
    c = app_client
    auth = SoftAuthenticator()
    enroll(c, auth)
    assert login(c, auth, uv=False).status_code == 400
    phish = SoftAuthenticator(origin="https://evil.example.test")
    phish.key, phish.cred_id, phish.user, phish.count = auth.key, auth.cred_id, auth.user, auth.count + 5
    assert login(c, phish).status_code == 400
    assert login(c, auth).status_code == 200


def test_ceremony_is_single_use(app_client):
    c = app_client
    auth = SoftAuthenticator()
    enroll(c, auth)
    start = c.post("/auth/login/options", headers=post_headers(), json={}).json()
    cred = auth.get(start["options"])
    first = c.post("/auth/login/verify", headers=post_headers(), json={"ceremony": start["ceremony"], "credential": cred})
    replay = c.post("/auth/login/verify", headers=post_headers(), json={"ceremony": start["ceremony"], "credential": cred})
    c.cookies.clear()
    assert first.status_code == 200 and replay.status_code == 400


def test_expired_enroll_link_refused(app_client, monkeypatch):
    c = app_client
    store = c.app_state.passkey_gate.store
    code, _ = store.new_enroll_code(HOST, 0.001)   # ~86 s
    monkeypatch.setattr(store, "clock", lambda: __import__("time").time() + 200)
    r = c.post("/auth/enroll/options", headers=post_headers(), json={"code": code})
    assert r.status_code == 400 and "enrollment link" in r.json()["detail"]


def test_csrf_and_origin_for_owner_session(app_client):
    c = app_client
    _, done = enroll(c, SoftAuthenticator())
    token = cookie_of(done)
    csrf = c.get("/v1/remote/whoami", headers=remote(**jar(token))).json()["csrf"]
    target = "/v1/passkeys/sessions/s_000000000000"     # 404 = through every check; 403 = refused
    assert c.delete(target, headers=post_headers(**jar(token))).status_code == 403                       # no token
    assert c.delete(target, headers=post_headers(**jar(token), **{"x-bot-office-csrf": "x" * 43})).status_code == 403
    assert c.delete(target, headers=remote(**jar(token), **{"x-bot-office-csrf": csrf})).status_code == 403  # no Origin
    bad_origin = remote(**jar(token), origin="https://evil.example.test", **{"x-bot-office-csrf": csrf})
    assert c.delete(target, headers=bad_origin).status_code == 403
    assert c.delete(target, headers=post_headers(**jar(token), **{"x-bot-office-csrf": csrf})).status_code == 404
    # the auth endpoints refuse a cross-site POST too
    assert c.post("/auth/login/options", headers=remote(), json={}).status_code == 403
    assert c.post("/auth/login/options", headers=remote(origin="https://evil.example.test"), json={}).status_code == 403


def test_auth_rate_limit_and_lockout(app_client):
    c = app_client
    for i in range(passkey.FAILS_BEFORE_LOCKOUT):
        r = c.post("/auth/enroll/options", headers=post_headers("198.51.100.9"), json={"code": "z" * 43})
        assert r.status_code == 400
    r = c.post("/auth/enroll/options", headers=post_headers("198.51.100.9"), json={"code": "z" * 43})
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    # another client is not locked out
    assert c.post("/auth/login/options", headers=post_headers("198.51.100.10"), json={}).status_code == 200
    # the lockout queued one urgent security mail (0.12.50 path: a sys: event routed push)
    from contextlib import closing
    with closing(c.app_state.store._connect()) as db:
        rows = db.execute("SELECT key, kind FROM notify_events WHERE key LIKE 'sys:security:%'").fetchall()
    assert [r["kind"] for r in rows] == ["remote_login_lockout"]
    for _ in range(passkey.AUTH_PER_IP):
        c.post("/auth/login/options", headers=post_headers("198.51.100.11"), json={})
    assert c.post("/auth/login/options", headers=post_headers("198.51.100.11"), json={}).status_code == 429


def test_shared_key_keeps_working_on_public_host(app_client):
    c = app_client
    key = remote(**{"x-bot-office-key": KEY})
    assert c.get("/v1/bots", headers=key).status_code == 200
    assert c.get("/v1/settings", headers=key).status_code == 403
    assert c.get("/v1/passkeys", headers=key).status_code == 403
    assert c.get("/", headers=key).status_code == 403
    assert c.get("/v1/bots", headers=remote(**{"x-bot-office-key": "w" * 43})).status_code == 403


def test_websocket_refused_without_session(app_client):
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with app_client.websocket_connect("/v1/desktops/desktop-1/vnc", headers=remote(origin=ORIGIN)) as ws:
            ws.receive_text()


def test_kill_switch_ends_passkey_access(app_client, tmp_path):
    c = app_client
    _, done = enroll(c, SoftAuthenticator())
    token = cookie_of(done)
    cfg = Path(os.environ[ra.CONFIG_ENV])
    cfg.write_text(json.dumps({"enabled": False}))
    os.utime(cfg, (1, 1))
    import time as _t
    _t.sleep(ra.CONFIG_RECHECK_SECONDS + 0.2)
    assert c.get("/v1/bots", headers=remote(**jar(token))).status_code == 403


# ---------------------------------------------------------------- the CLI
def test_cli_enroll_list_revoke(tmp_path):
    script = Path(__file__).resolve().parents[1] / "deploy" / "remote-access" / "passkey.py"
    out = tmp_path / "link.txt"
    env = {**os.environ, "PYTHONPATH": ""}
    base = [sys.executable, str(script), "--data-dir", str(tmp_path), "--host", HOST]
    r = subprocess.run(base[:2] + ["enroll", *base[2:], "--days", "1", "--out", str(out)], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    link = out.read_text().strip()
    assert link.startswith(f"https://{HOST}/auth/enroll#code=") and link not in r.stdout
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    r = subprocess.run(base[:2] + ["enroll", *base[2:], "--days", "8"], capture_output=True, text=True, env=env)
    assert r.returncode == 2
    store = passkey.PasskeyStore(tmp_path / passkey.DB_NAME)
    code = link.split("#code=", 1)[1]
    cid = store.add_credential(code, HOST, b"c" * 16, b"pk", 0, "phone")
    _, sess = store.new_session(cid, HOST)
    r = subprocess.run(base[:2] + ["list", *base[2:]], capture_output=True, text=True, env=env)
    assert cid in r.stdout and sess.id in r.stdout and code not in r.stdout
    r = subprocess.run(base[:2] + ["logout", sess.id, *base[2:]], capture_output=True, text=True, env=env)
    assert "ended" in r.stdout
    r = subprocess.run(base[:2] + ["revoke", cid, *base[2:]], capture_output=True, text=True, env=env)
    assert "revoked" in r.stdout and store.list_credentials() == []


def test_logout_works_while_rate_limited(app_client):
    c = app_client
    _, done = enroll(c, SoftAuthenticator(), ip="198.51.100.20")
    token = cookie_of(done)
    for _ in range(passkey.AUTH_PER_IP + 2):
        c.post("/auth/login/options", headers=post_headers("198.51.100.20"), json={})
    assert c.post("/auth/login/options", headers=post_headers("198.51.100.20"), json={}).status_code == 429
    out = c.post("/auth/logout", headers=post_headers("198.51.100.20", **jar(token)))
    assert out.status_code == 200
    assert c.get("/v1/bots", headers=remote("198.51.100.20", **jar(token))).status_code == 401
    assert c.post("/auth/logout", headers=remote("198.51.100.20", **jar(token))).status_code == 403  # no Origin


def test_security_log_is_bounded_under_flood(tmp_path):
    clock = Clock()
    alerts = []
    sec = passkey.SecurityLog(tmp_path / "sec.jsonl", alerts.append, clock)
    for i in range(5000):
        sec.record("bad_key", f"198.51.{i % 250}.{i % 200}", "x", failure=True)
    assert len(sec._failures) == passkey.BURST_FAILURES
    assert len((tmp_path / "sec.jsonl").read_text().splitlines()) <= passkey.LOG_PER_MINUTE + 1
    assert alerts == ["remote_login_failure_burst"]
    rl = passkey.RateLimiter(clock)
    for i in range(3000):
        for _ in range(passkey.FAILS_BEFORE_LOCKOUT):
            rl.fail(f"10.0.{i // 250}.{i % 250}")
    clock.t += passkey.LOCKOUT_SECONDS + 1
    rl.hit("192.0.2.1")
    assert len(rl._locked) <= 1000

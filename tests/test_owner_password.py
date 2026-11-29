"""0.12.53: the owner password on the public hostname (set by one-time link, sign-in, backoff, Settings change).

Uses the real app, the real argon2id hasher and the same fixtures as the passkey tests.
"""
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from botoffice import owner_password, passkey
from botoffice import remote_access as ra
from botoffice.api import create_app

HOST = "office.example.test"
ORIGIN = f"https://{HOST}"
GOOD = "correct horse battery staple 42"
OTHER = "violet tram under the bridge 7"
STATIC = Path(__file__).resolve().parents[1] / "src" / "botoffice" / "static"


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def remote(ip="203.0.113.7", **extra):
    return {"host": HOST, "x-forwarded-for": ip, **extra}


def post_headers(ip="203.0.113.7", **extra):
    return remote(ip, origin=ORIGIN, **extra)


@pytest.fixture
def app_client(settings, tmp_path, monkeypatch):
    monkeypatch.setenv(passkey.HOST_ENV, HOST)
    cfg = tmp_path / "remote_access.json"
    monkeypatch.setenv(ra.CONFIG_ENV, str(cfg))
    cfg.write_text(json.dumps({"enabled": True, "hostnames": [HOST]}))
    app = create_app(settings=settings)
    with TestClient(app) as c:
        c.app_state = app.state
        yield c


def cookies_of(response):
    out = {}
    for raw in response.headers.get_list("set-cookie"):
        for part in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
            assert part in raw
        name, value = raw.split(";")[0].split("=", 1)
        out[name] = value
    return out


def jar(**cookies):
    return {"cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())}


def store_of(c):
    return c.app_state.passkey_gate.store


def password_link(c, days=1.0):
    code, _ = store_of(c).new_enroll_code(HOST, days, kind="password")
    return code


def set_password(c, code, password=GOOD, confirm=None, ip="203.0.113.7"):
    r = c.post("/auth/password/set", headers=post_headers(ip),
               json={"code": code, "password": password, "confirm": password if confirm is None else confirm})
    c.cookies.clear()
    return r


def sign_in(c, password=GOOD, ip="203.0.113.7", **extra):
    r = c.post("/auth/password/login", headers=post_headers(ip, **extra), json={"password": password})
    c.cookies.clear()
    return r


def whoami(c, token):
    return c.get("/v1/remote/whoami", headers=remote(**jar(**{passkey.SESSION_COOKIE: token}))).json()


# ---------------------------------------------------------------- policy and hashing


def test_policy():
    for bad in ["short", "a" * 11, "aaaaaaaaaaaaaaaa", "abababababababab", "password1234", "123456789012",
                "QWERTYUIOPAS", 12345678901234, None, "x" * 300, "ok but\x00 a control char"]:
        with pytest.raises(owner_password.PasswordRejected):
            owner_password.check_policy(bad)
    assert owner_password.check_policy(GOOD) == GOOD
    # the same password typed in another Unicode form is the same password
    assert owner_password.check_policy("café au lait mornings") == owner_password.normalize("café au lait mornings")
    assert len(owner_password._common()) > 10000


def test_hash_is_argon2id_and_verifies_in_constant_time_library():
    h = owner_password.hash_password(GOOD)
    assert h.startswith("$argon2id$") and GOOD not in h
    assert owner_password.verify(h, GOOD) == (True, None)
    assert owner_password.verify(h, OTHER)[0] is False
    assert owner_password.verify(None, GOOD)[0] is False          # no password set: a dummy is checked
    assert owner_password.verify(h, "")[0] is False
    assert owner_password.verify(h, None)[0] is False
    assert owner_password.verify("not a hash", GOOD)[0] is False


def test_global_backoff_is_exponential_capped_and_fades():
    clock = Clock(1000.0)
    b = owner_password.GlobalBackoff(clock)
    for _ in range(owner_password.FREE_FAILURES - 1):
        assert b.admit() == 0 and b.fail() is False
    assert b.admit() == 0 and b.fail() is True                 # the 10th failure starts it: 1 s
    assert 0 < b.admit() <= 1
    delays = []
    for _ in range(12):
        clock.t += 120
        assert b.admit() == 0                                  # after the wait, one attempt goes ahead ...
        assert b.admit() > 0                                   # ... and only one (the slot is reserved)
        b.fail()
        delays.append(b.delay())
    assert delays == sorted(delays) and delays[-1] == owner_password.MAX_DELAY    # capped
    assert all(b.admit() <= owner_password.MAX_DELAY for _ in range(3))
    clock.t += owner_password.FAIL_WINDOW + 1                  # the failures fade: no wait at all
    assert b.delay() == 0 and b.admit() == 0
    b.fail()
    b.success()
    assert b.delay() == 0


def test_device_cookie():
    clock, wall = Clock(5.0), Clock(1_800_000_000.0)
    key = [b"k" * 32]
    d = owner_password.Devices(lambda: key[0], clock, wall)
    value = d.new()
    dev = d.valid(value)
    assert dev and d.trusted(dev)
    assert d.valid(value[:-1] + ("0" if value[-1] != "0" else "1")) is None
    assert owner_password.Devices(lambda: b"j" * 32, clock, wall).valid(value) is None   # another key
    assert d.valid("garbage") is None and d.valid(None) is None
    for _ in range(owner_password.DEVICE_FAILS):
        d.fail(dev)
    assert not d.trusted(dev)                                  # a guessing "device" loses its pass
    clock.t += owner_password.FAIL_WINDOW + 1
    assert d.trusted(dev)
    wall.t += owner_password.DEVICE_SECONDS + 1                # expiry is checked on the server too
    assert d.valid(value) is None
    wall.t -= owner_password.DEVICE_SECONDS + 1
    key[0] = b"n" * 32                                         # a new key (reset / change) ends every cookie
    assert d.valid(value) is None


def test_password_link_kinds_and_single_live_link(tmp_path):
    store = passkey.PasskeyStore(tmp_path / "pk.sqlite3", clock=Clock())
    first, _ = store.new_enroll_code(HOST, 1, kind="password")
    second, _ = store.new_enroll_code(HOST, 1, kind="password")
    with pytest.raises(passkey.PasskeyError):
        store.check_enroll_code(first, HOST, kind="password")      # a new link expires the older one
    store.check_enroll_code(second, HOST, kind="password")
    with pytest.raises(passkey.PasskeyError):
        store.check_enroll_code(second, HOST)                      # a password link cannot add a passkey
    with pytest.raises(passkey.PasskeyError):
        store.add_credential(second, HOST, b"c" * 16, b"pk", 0, "x")
    pk_code, _ = store.new_enroll_code(HOST, 1)
    with pytest.raises(passkey.PasskeyError):
        store.set_password_with_code(pk_code, HOST, "h")           # and a passkey link cannot set a password
    with pytest.raises(ValueError):
        store.new_enroll_code(HOST, 1, kind="other")


def test_old_database_gets_the_kind_column(tmp_path):
    import sqlite3
    path = tmp_path / "pk.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE enroll_codes (digest TEXT PRIMARY KEY, name TEXT NOT NULL, rp_id TEXT NOT NULL, "
                     "created_at REAL NOT NULL, expires_at REAL NOT NULL, used_at REAL, used_by TEXT);"
                     "INSERT INTO enroll_codes VALUES ('d', 'phone', 'h', 1, 2e9, NULL, NULL);")
    db.close()
    store = passkey.PasskeyStore(path)
    assert store.list_enroll_codes()[0]["kind"] == "passkey"


# ---------------------------------------------------------------- through the real app


def test_set_password_via_link_then_sign_in_and_out(app_client):
    c = app_client
    code = password_link(c)
    assert c.post("/auth/password/link", headers=post_headers(), json={"code": code}).json() == {"ok": True, "replaces": False}
    r = set_password(c, code)
    assert r.status_code == 200, r.text
    cookies = cookies_of(r)
    token = cookies[passkey.SESSION_COOKIE]
    assert owner_password.DEVICE_COOKIE in cookies
    who = whoami(c, token)
    assert who["via"] == "passkey" and who["method"] == "password" and who["role"] == "owner"
    assert store_of(c).password_hash().startswith("$argon2id$")
    # the page itself now loads
    assert c.get("/", headers=remote(**jar(**{passkey.SESSION_COOKIE: token}))).status_code == 200
    # sign out ends it on the server
    assert c.post("/auth/logout", headers=post_headers(**jar(**{passkey.SESSION_COOKIE: token}))).status_code == 200
    assert whoami(c, token).get("detail") == "sign in required"
    # sign in again with the password
    r = sign_in(c)
    assert r.status_code == 200, r.text
    assert whoami(c, cookies_of(r)[passkey.SESSION_COOKIE])["method"] == "password"


def test_link_is_single_use_and_expires(app_client):
    c = app_client
    code = password_link(c)
    assert set_password(c, code).status_code == 200
    r = set_password(c, code, OTHER)
    assert r.status_code == 400 and "does not work" in r.json()["detail"]
    assert c.post("/auth/password/link", headers=post_headers(), json={"code": code}).status_code == 400
    assert owner_password.verify(store_of(c).password_hash(), GOOD)[0]     # the reuse changed nothing
    # expiry
    import time
    old = password_link(c, days=0.01)
    real = store_of(c).clock
    store_of(c).clock = lambda: time.time() + 3600
    try:
        assert set_password(c, old, OTHER).status_code == 400
    finally:
        store_of(c).clock = real
    # incomplete / made-up codes
    for bad in ["", "x" * 43, None, 5]:
        assert set_password(c, bad, OTHER, ip="198.51.100.9").status_code == 400


def test_weak_or_mismatched_password_keeps_the_link(app_client):
    c = app_client
    code = password_link(c)
    r = set_password(c, code, "password1234")
    assert r.status_code == 400 and "common" in r.json()["detail"] and r.json()["weak"]
    r = set_password(c, code, "short pw")
    assert r.status_code == 400 and "12" in r.json()["detail"]
    r = set_password(c, code, GOOD, confirm=OTHER)
    assert r.status_code == 400 and "not the same" in r.json()["detail"]
    assert store_of(c).password_hash() is None
    assert set_password(c, code).status_code == 200                       # still usable after those


def test_reset_by_link_ends_every_session(app_client):
    c = app_client
    first = cookies_of(set_password(c, password_link(c)))[passkey.SESSION_COOKIE]
    second = cookies_of(sign_in(c))[passkey.SESSION_COOKIE]
    code = password_link(c)
    assert c.post("/auth/password/link", headers=post_headers(), json={"code": code}).json()["replaces"] is True
    r = set_password(c, code, OTHER)
    assert r.status_code == 200
    for old in (first, second):
        assert whoami(c, old).get("detail") == "sign in required"
    assert sign_in(c, GOOD, ip="198.51.100.30").status_code == 401
    assert sign_in(c, OTHER).status_code == 200


def test_wrong_password_and_per_ip_lockout(app_client):
    c = app_client
    set_password(c, password_link(c))
    ip = "198.51.100.40"
    for _ in range(passkey.FAILS_BEFORE_LOCKOUT):
        r = sign_in(c, "wrong password here", ip=ip)
        assert r.status_code == 401 and r.json()["detail"] == "Wrong password." and "set-cookie" not in r.headers
    r = sign_in(c, GOOD, ip=ip)                          # locked out: even the right password waits
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    assert sign_in(c, GOOD, ip="198.51.100.41").status_code == 200   # another address is not affected
    c.app_state.passkey_gate.security.flush()
    log = (Path(c.app_state.settings.control_dir) / passkey.SECURITY_LOG_NAME).read_text()
    assert '"lockout"' in log and "wrong password" in log and GOOD not in log and "wrong password here" not in log


def test_no_password_set_is_just_a_wrong_password(app_client):
    r = sign_in(app_client, GOOD)
    assert r.status_code == 401 and r.json()["detail"] == "Wrong password."


def test_global_backoff_spares_a_remembered_device(app_client):
    c = app_client
    device = cookies_of(set_password(c, password_link(c)))[owner_password.DEVICE_COOKIE]
    # a guessing botnet: many addresses, a few tries each
    status = []
    for i in range(owner_password.FREE_FAILURES + 3):
        status.append(sign_in(c, f"guess number {i} here", ip=f"192.0.2.{i + 1}").status_code)
    assert status[:owner_password.FREE_FAILURES] == [401] * owner_password.FREE_FAILURES
    assert 429 in status[owner_password.FREE_FAILURES:]
    r = sign_in(c, GOOD, ip="198.51.100.50")             # a new browser waits (capped) ...
    assert r.status_code == 429 and 0 < int(r.headers["retry-after"]) <= owner_password.MAX_DELAY + 1
    r = sign_in(c, GOOD, ip="198.51.100.51", **jar(**{owner_password.DEVICE_COOKIE: device}))
    assert r.status_code == 200                          # ... the owner's own browser does not
    assert owner_password.DEVICE_COOKIE not in cookies_of(r)   # it keeps its cookie
    # a forged device cookie is no pass: with the backoff on again, it waits like a new browser
    for i in range(owner_password.FREE_FAILURES + 1):
        sign_in(c, f"guess again {i} here", ip=f"192.0.2.{i + 100}")
    forged = device[:-1] + ("0" if device[-1] != "0" else "1")
    assert sign_in(c, GOOD, ip="198.51.100.52", **jar(**{owner_password.DEVICE_COOKIE: forged})).status_code == 429


def test_change_password_in_settings_ends_other_sessions(app_client):
    c = app_client
    mine = cookies_of(set_password(c, password_link(c)))[passkey.SESSION_COOKIE]
    other = cookies_of(sign_in(c, ip="198.51.100.60"))[passkey.SESSION_COOKIE]
    csrf = whoami(c, mine)["csrf"]
    h = post_headers(**jar(**{passkey.SESSION_COOKIE: mine}), **{"x-bot-office-csrf": csrf})
    r = c.post("/v1/owner-password", headers=h, json={"current": "not it at all", "new": OTHER, "confirm": OTHER})
    assert r.status_code == 403
    r = c.post("/v1/owner-password", headers=h, json={"current": GOOD, "new": "password1234", "confirm": "password1234"})
    assert r.status_code == 400
    r = c.post("/v1/owner-password", headers=h, json={"current": GOOD, "new": OTHER, "confirm": GOOD})
    assert r.status_code == 400
    # no CSRF token: refused before the app
    no_csrf = post_headers(**jar(**{passkey.SESSION_COOKIE: mine}))
    assert c.post("/v1/owner-password", headers=no_csrf, json={"current": GOOD, "new": OTHER, "confirm": OTHER}).status_code == 403
    r = c.post("/v1/owner-password", headers=h, json={"current": GOOD, "new": OTHER, "confirm": OTHER})
    assert r.status_code == 200 and r.json() == {"changed": True, "sessions_ended": 1}
    assert whoami(c, mine)["method"] == "password"                  # this browser stays signed in
    assert whoami(c, other).get("detail") == "sign in required"      # the other one is out
    assert sign_in(c, GOOD, ip="198.51.100.61").status_code == 401
    assert sign_in(c, OTHER, ip="198.51.100.62").status_code == 200
    listed = c.get("/v1/passkeys", headers=remote(**jar(**{passkey.SESSION_COOKIE: mine}))).json()
    assert listed["password"]["set"] is True
    assert any(s["credential"] == "password" and s["current"] for s in listed["sessions"])


def test_change_password_locks_after_repeated_wrong_current(app_client):
    c = app_client
    mine = cookies_of(set_password(c, password_link(c)))[passkey.SESSION_COOKIE]
    csrf = whoami(c, mine)["csrf"]
    h = post_headers(**jar(**{passkey.SESSION_COOKIE: mine}), **{"x-bot-office-csrf": csrf})
    for _ in range(passkey.FAILS_BEFORE_LOCKOUT):
        assert c.post("/v1/owner-password", headers=h, json={"current": "nope nope nope", "new": OTHER,
                                                               "confirm": OTHER}).status_code == 403
    r = c.post("/v1/owner-password", headers=h, json={"current": GOOD, "new": OTHER, "confirm": OTHER})
    assert r.status_code == 429


def test_local_owner_can_change_and_passkey_routes_still_work(app_client):
    c = app_client
    set_password(c, password_link(c))
    local = {"authorization": "Bearer test-token"}
    r = c.post("/v1/owner-password", headers=local, json={"current": GOOD, "new": OTHER, "confirm": OTHER})
    assert r.status_code == 200 and r.json()["sessions_ended"] == 1     # local: every session ends
    assert c.get("/v1/passkeys", headers=local).json()["password"]["set"] is True
    # the passkey ceremony endpoints are still there (only on request in the page)
    assert c.post("/auth/login/options", headers=post_headers(), json={}).status_code == 200


def test_password_endpoints_are_same_origin_json_only(app_client):
    c = app_client
    set_password(c, password_link(c))
    assert c.post("/auth/password/login", headers=remote(), json={"password": GOOD}).status_code == 403
    assert c.post("/auth/password/login", headers=remote(origin="https://evil.example.test"),
                  json={"password": GOOD}).status_code == 403
    assert c.post("/auth/password/login", headers=post_headers(), content=f"password={GOOD}",
                  ).status_code == 415
    assert c.get("/auth/password/login", headers=remote()).status_code == 404
    # localhost is unchanged: no /auth there, the bearer token works as before
    assert c.get("/v1/bots", headers={"authorization": "Bearer test-token"}).status_code == 200


def test_device_cookie_never_reaches_the_app():
    raw = f"a=1; {owner_password.DEVICE_COOKIE}=x.y; {passkey.SESSION_COOKIE}=z".encode()
    assert ra._strip_access_cookie(raw) == b"a=1"


def test_set_password_page_and_csp(app_client):
    c = app_client
    r = c.get("/auth/set-password", headers=remote())
    assert r.status_code == 200 and "script-src 'self'" in r.headers["content-security-policy"]
    assert "form-action 'none'" in r.headers["content-security-policy"]
    assert 'id="new-password"' in r.text and 'autocomplete="new-password"' in r.text


def test_login_page_never_starts_webauthn_by_itself():
    """No passkey prompt fires on the login page: WebAuthn is only called from the passkey button's click
    handler (and the enrollment button), never at load, and there is no conditional (autofill) mediation."""
    html = (STATIC / "login.html").read_text()
    js = (STATIC / "login.js").read_text()
    assert 'id="password"' in html and 'type="password"' in html and "<script>" not in html
    assert "mediation" not in js and 'autocomplete="webauthn"' not in html
    calls = [m.start() for m in re.finditer(r"navigator\.credentials\.(get|create)\(", js)]
    assert len(calls) == 2
    fn = {m.group(1): m.start() for m in re.finditer(r"async function (\w+)\(", js)}
    owners = [max((pos, name) for name, pos in fn.items() if pos < call)[1] for call in calls]
    assert sorted(owners) == ["enroll", "passkeyLogin"]
    # those functions are only wired to clicks
    assert '$("passkey-btn").addEventListener("click", passkeyLogin)' in js
    assert '$("enroll-btn").addEventListener("click", enroll)' in js
    assert re.search(r"(?<!function )passkeyLogin\(\)", js) is None and re.search(r"(?<!function)[^.\w]enroll\(\)", js) is None
    # the passkey button is tucked in a closed <details>, below the password form
    assert html.index('id="password"') < html.index('id="passkey-btn"')
    assert "<details id=\"passkey-other\" class=\"other\">" in html


def test_cli_password_link_and_clear(tmp_path):
    script = Path(__file__).resolve().parents[1] / "deploy" / "remote-access" / "passkey.py"
    out = tmp_path / "link.txt"
    env = {**os.environ, "PYTHONPATH": ""}
    base = [sys.executable, str(script)]
    tail = ["--data-dir", str(tmp_path), "--host", HOST]
    r = subprocess.run(check=False, args=base + ["password-link", *tail, "--days", "1", "--out", str(out)], capture_output=True,
                       text=True, env=env)
    assert r.returncode == 0, r.stderr
    link = out.read_text().strip()
    assert link.startswith(f"https://{HOST}/auth/set-password#code=") and link not in r.stdout + r.stderr
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert subprocess.run(check=False, args=base + ["password-link", *tail, "--days", "8"], capture_output=True, env=env).returncode == 2
    store = passkey.PasskeyStore(tmp_path / passkey.DB_NAME)
    code = link.split("#code=", 1)[1]
    store.set_password_with_code(code, HOST, owner_password.hash_password(GOOD))
    _, sess = store.new_session(passkey.PASSWORD_CREDENTIAL, HOST)
    r = subprocess.run(check=False, args=base + ["list", *tail], capture_output=True, text=True, env=env)
    assert "password: set" in r.stdout and sess.id in r.stdout and code not in r.stdout and "password  used" in r.stdout
    assert "$argon2" not in r.stdout
    r = subprocess.run(check=False, args=base + ["logout", "--all", *tail], capture_output=True, text=True, env=env)
    assert "1 session(s) ended" in r.stdout
    _, sess = store.new_session(passkey.PASSWORD_CREDENTIAL, HOST)
    r = subprocess.run(check=False, args=base + ["password-clear", *tail], capture_output=True, text=True, env=env)
    assert "removed" in r.stdout and store.password_hash() is None
    assert store.session_by_id(sess.id) is None
    # a new link expires the previous unused one; cancel-codes expires both kinds
    r1 = subprocess.run(check=False, args=base + ["password-link", *tail], capture_output=True, text=True, env=env)
    code1 = r1.stdout.split("#code=", 1)[1].split()[0]
    subprocess.run(check=False, args=base + ["cancel-codes", *tail], capture_output=True, env=env)
    with pytest.raises(passkey.PasskeyError):
        store.check_enroll_code(code1, HOST, kind="password")


def test_shared_key_unchanged(settings, tmp_path, monkeypatch):
    key = "test-key-not-a-secret-" + "y" * 30
    monkeypatch.setenv(passkey.HOST_ENV, HOST)
    cfg = tmp_path / "remote_access.json"
    monkeypatch.setenv(ra.CONFIG_ENV, str(cfg))
    cfg.write_text(json.dumps({"enabled": True, "hostnames": [HOST], "shared_keys": {
        hashlib.sha256(key.encode()).hexdigest(): {"name": "claude-cloud", "expires_at": "2099-01-01T00:00:00Z"}}}))
    with TestClient(create_app(settings=settings)) as c:
        assert c.get("/v1/bots", headers=remote(**{"x-bot-office-key": key})).status_code == 200
        assert c.post("/v1/owner-password", headers=post_headers(**{"x-bot-office-key": key}),
                      json={"current": GOOD, "new": OTHER, "confirm": OTHER}).status_code == 403


def test_a_sign_in_racing_a_reset_or_revocation_opens_no_session(tmp_path):
    """codex r1: the auth epoch read before the password / passkey check must still hold when the session
    is made; a reset, a change, a clear, a passkey revocation or logout --all in between refuses it."""
    store = passkey.PasskeyStore(tmp_path / "pk.sqlite3")
    code, _ = store.new_enroll_code(HOST, 1, kind="password")
    store.set_password_with_code(code, HOST, owner_password.hash_password(GOOD))
    for revoke in (
        lambda: store.change_password(store.password_hash(), owner_password.hash_password(OTHER), None),
        lambda: store.set_password_with_code(store.new_enroll_code(HOST, 1, kind="password")[0], HOST, "h2"),
        store.revoke_all_sessions,
        lambda: store.revoke_credential("pk_000000000000"),
    ):
        _, epoch = store.password_state()
        revoke()
        with pytest.raises(passkey.PasskeyError):
            store.new_session(passkey.PASSWORD_CREDENTIAL, HOST, epoch=epoch)
    _, epoch = store.password_state()
    store.new_session(passkey.PASSWORD_CREDENTIAL, HOST, epoch=epoch)      # nothing in between: fine
    assert len(store.list_sessions()) == 1


def test_device_cookies_end_on_reset_change_and_clear(app_client):
    c = app_client
    first = cookies_of(set_password(c, password_link(c)))
    devices = c.app_state.passkey_gate.devices
    old_device = first[owner_password.DEVICE_COOKIE]
    assert devices.valid(old_device)
    # change in Settings: old device cookies end; this browser gets a new one
    csrf = whoami(c, first[passkey.SESSION_COOKIE])["csrf"]
    h = post_headers(**jar(**{passkey.SESSION_COOKIE: first[passkey.SESSION_COOKIE]}), **{"x-bot-office-csrf": csrf})
    r = c.post("/v1/owner-password", headers=h, json={"current": GOOD, "new": OTHER, "confirm": OTHER})
    assert r.status_code == 200
    fresh = cookies_of(r)[owner_password.DEVICE_COOKIE]
    assert devices.valid(old_device) is None and devices.valid(fresh)
    # reset by link: that one ends too
    newer = cookies_of(set_password(c, password_link(c), GOOD))[owner_password.DEVICE_COOKIE]
    assert devices.valid(fresh) is None and devices.valid(newer)
    store_of(c).clear_password()
    assert devices.valid(newer) is None


def test_set_password_link_is_the_recovery_path_under_backoff(app_client):
    """A distributed attack can keep a new browser waiting (capped); the host-made link still works then:
    it is not subject to the global backoff, only to the per-IP limit."""
    c = app_client
    set_password(c, password_link(c))
    for i in range(owner_password.FREE_FAILURES + 6):
        sign_in(c, f"guess number {i} here", ip=f"192.0.2.{i + 1}")
    assert sign_in(c, GOOD, ip="198.51.100.70").status_code == 429
    r = set_password(c, password_link(c), OTHER, ip="198.51.100.70")
    assert r.status_code == 200 and passkey.SESSION_COOKIE in cookies_of(r)


def test_no_device_cookie_is_signed_after_a_raced_reset(tmp_path):
    """codex r2: a login that read epoch e must not get a cookie signed with the key a later reset made."""
    store = passkey.PasskeyStore(tmp_path / "pk.sqlite3")
    devices = owner_password.Devices(store.device_key)
    code, _ = store.new_enroll_code(HOST, 1, kind="password")
    _, epoch = store.set_password_with_code(code, HOST, owner_password.hash_password(GOOD))
    assert devices.valid(devices.new(epoch))
    store.set_password_with_code(store.new_enroll_code(HOST, 1, kind="password")[0], HOST, "h2")   # the race
    assert devices.new(epoch) is None
    _, now = store.password_state()
    assert devices.valid(devices.new(now))


def test_failures_are_counted_in_the_worker_even_without_a_client(app_client):
    """codex r2: the accounting happens in the worker thread (_attempt), so a client that disconnects while
    its password is checked is still counted toward the per-IP lockout and the global backoff."""
    c = app_client
    set_password(c, password_link(c))
    gate = c.app_state.passkey_gate
    ip = "198.51.100.80"
    for _ in range(passkey.FAILS_BEFORE_LOCKOUT):
        status, _payload, _ = gate._attempt("/auth/password/login", {"password": "nope nope nope"}, HOST, ip, {})
        assert status == 401
    assert gate.limiter.locked_for(ip) > 0
    assert len(gate.backoff._fails) >= passkey.FAILS_BEFORE_LOCKOUT

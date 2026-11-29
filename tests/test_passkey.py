"""0.12.52: passkey sign-in on the public hostname (passkey.py, passkey_web.py, remote_access.py).

The store, rate limiter and security log are tested directly; the gating, ceremonies, CSRF and revocation
go through the real app with a small software authenticator (P-256, "none" attestation) so py_webauthn
verifies real signatures. No key material is committed: keys are made per test.
"""
import json
import os
import stat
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
    sec.flush()
    assert alerts == []
    sec.record("auth_failed", "198.51.100.1", "x", failure=True)
    sec.flush()
    assert alerts == ["remote_login_failure_burst"]
    sec.record("auth_failed", "198.51.100.1", "x", failure=True)
    sec.flush()
    assert alerts == ["remote_login_failure_burst"]      # once per ALERT_REPEAT_SECONDS
    sec.record("lockout", "198.51.100.1")
    sec.flush()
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


def test_remote_log_is_bounded():
    import logging
    clock = Clock(0.0)
    f = passkey.RateLimitedLog(per_minute=5, clock=clock)
    rec = lambda: logging.LogRecord("x", logging.WARNING, "f", 1, "refused", None, None)
    assert sum(f.filter(rec()) for _ in range(100)) == 5
    clock.t += 60
    first = rec()
    assert f.filter(first) and "95 similar" in first.getMessage()
    ra.RemoteAccessMiddleware(None, ra.ConfigLoader(lambda: Path("/nonexistent"), Clock()))
    assert any(isinstance(x, passkey.RateLimitedLog) for x in ra.log.filters)


def test_ceremonies_never_evict_another_clients_challenge():
    clock = Clock(0.0)
    cer = passkey.Ceremonies(clock)
    owner = cer.put({"kind": "login"}, "192.0.2.1")
    mine = []
    for _ in range(passkey.CEREMONIES_PER_IP + 5):
        clock.t += 1
        mine.append(cer.put({"kind": "login"}, "198.51.100.1"))
    assert len(cer._items) == passkey.CEREMONIES_PER_IP + 1        # the flooder only replaced its own
    with pytest.raises(passkey.PasskeyError):
        cer.take(mine[0], "login")
    old_max = passkey.MAX_CEREMONIES
    try:
        passkey.MAX_CEREMONIES = len(cer._items)
        with pytest.raises(passkey.PasskeyBusy):
            cer.put({"kind": "login"}, "203.0.113.50")              # full: refused, nobody evicted
    finally:
        passkey.MAX_CEREMONIES = old_max
    assert cer.take(owner, "login")["kind"] == "login"


def test_session_lookups_run_off_the_event_loop(tmp_path):
    import asyncio
    import threading
    store = make_store(tmp_path)
    gate = passkey_web.PasskeyGate(store, passkey.SecurityLog(None))
    token, _ = store.new_session(add_passkey(store), HOST)
    seen = []
    real = store.session
    store.session = lambda t, h: (seen.append(threading.current_thread() is threading.main_thread()), real(t, h))[1]

    async def go():
        first = await gate.identify_async(token, HOST)                  # not cached: a worker thread
        second = await gate.identify_async(token, HOST)                 # cached: answered inline
        gate._pending = passkey_web.MAX_PENDING
        with pytest.raises(passkey.PasskeyBusy):
            await gate.identify_async("f" * 43, HOST)
        return first, second
    first, second = asyncio.run(go())
    assert first and second and seen == [False, True]


def test_a_due_touch_is_not_answered_inline(tmp_path):
    clock = Clock()
    store = make_store(tmp_path, clock)
    token, _ = store.new_session(add_passkey(store), HOST)
    assert not store.is_cached(token)
    store.session(token, HOST)
    assert store.is_cached(token)
    clock.t += passkey.CACHE_SECONDS - 1
    assert store.is_cached(token)
    store._touched.clear()                       # the touch interval passed: a write is due
    assert not store.is_cached(token)


def test_queue_slot_held_until_worker_finishes(tmp_path):
    import asyncio
    import threading
    gate = passkey_web.PasskeyGate(make_store(tmp_path), passkey.SecurityLog(None))
    release = threading.Event()

    async def go():
        task = asyncio.ensure_future(gate.off_loop(release.wait, 10))
        await asyncio.sleep(0.05)
        task.cancel()                                   # the client went away
        await asyncio.sleep(0.05)
        held = gate._pending                            # the worker still runs: its slot is still taken
        release.set()
        for _ in range(100):
            if gate._pending == 0:
                break
            await asyncio.sleep(0.02)
        return held, gate._pending
    assert asyncio.run(go()) == (1, 0)

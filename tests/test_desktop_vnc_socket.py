"""C1 (security audit 2026-12-10): per-bot desktops serve VNC on a unix socket, with no host TCP port.
Transport is chosen per container by the label bot-office.vnc=unix; unlabelled (legacy) containers stay on
loopback TCP until they are recreated on their next start."""
import asyncio
import os
import stat
from pathlib import Path

import pytest
from test_bot_desktops import BOT_A, BOT_B, make, run

from botoffice import bot_desktops as bd
from botoffice import isolation, vnc
from botoffice.config import Settings

LEGACY = {bd.LABEL_KIND: "per-bot", bd.LABEL_BOT: BOT_A}


@pytest.fixture(autouse=True)
def _no_launcher(monkeypatch):
    monkeypatch.setattr(isolation, "_active", None)
    monkeypatch.setattr(isolation, "_shared", False)


def isolate(monkeypatch):
    monkeypatch.setattr(isolation, "_active", FakeLauncher(Path("/usr/local/libexec/bot-office-run"), "bots"))
    monkeypatch.setattr(isolation, "_shared", True)


def test_legacy_app_desktop_is_recreated_as_socket_only_on_next_start(tmp_path):
    manager, podman, *_ = make(tmp_path)
    podman.add("desktop-10", running=False, labels=dict(LEGACY))
    manager.registry.allocate(BOT_A, {})
    old = podman.containers["desktop-10"]["id"]
    assert run(manager.ensure(BOT_A)) == "desktop-10"
    assert ["rm", old] in podman.calls
    argv = [a for a in podman.calls if a[0] == "run"][-1]
    assert "--publish" not in argv and "bot-office.vnc=unix" in argv
    assert f"{bd.vnc_dir(manager.settings, 'desktop-10')}:/run/bo-vnc" in argv
    assert f"{bd.volume_name(BOT_A)}:/root" in argv          # the home volume is kept
    assert podman.containers["desktop-10"]["labels"][bd.LABEL_VNC] == "unix"


def test_running_legacy_desktop_is_not_recreated_under_the_user(tmp_path):
    manager, podman, *_ = make(tmp_path)
    podman.add("desktop-10", running=True, labels=dict(LEGACY))
    manager.registry.allocate(BOT_A, {})
    seen = []

    async def ready(endpoint):
        seen.append(endpoint)
        return True
    manager.ready = ready
    assert run(manager.ensure(BOT_A)) == "desktop-10"
    assert not any(a[0] in ("rm", "run") for a in podman.calls)
    assert seen[0].kind == "tcp" and seen[0].port == 5910


def test_ready_uses_the_transport_of_each_container(tmp_path):
    manager, podman, *_ = make(tmp_path)
    seen = []

    async def ready(endpoint):
        seen.append(endpoint)
        return True
    manager.ready = ready
    run(manager.ensure(BOT_A))                                   # new: unix
    podman.add("desktop-11", running=True, labels={bd.LABEL_KIND: "per-bot", bd.LABEL_BOT: BOT_B})   # legacy
    manager.registry.allocate(BOT_B, {})
    run(manager.ensure(BOT_B))
    assert (seen[0].kind, str(seen[0].path)) == ("unix", str(bd.vnc_socket(manager.settings, "desktop-10")))
    assert (seen[1].kind, seen[1].port) == ("tcp", 5911)


def test_container_the_app_did_not_create_is_left_alone(tmp_path):
    manager, podman, *_ = make(tmp_path)
    podman.add("desktop-10", running=False)                      # hand-made: no labels
    run(manager.ensure(BOT_A))
    assert not any(a[0] == "rm" and a[-1] == podman.containers["desktop-10"]["id"] for a in podman.calls)
    foreign = podman.containers["desktop-10"]
    assert foreign["ports"] and not foreign["running"]
    # and one labelled for another bot is never touched either
    podman.add("desktop-11", running=False, labels={bd.LABEL_KIND: "per-bot", bd.LABEL_BOT: BOT_B})
    run(manager.ensure(BOT_A))
    assert not any(a[0] in ("rm", "start", "stop") and a[-1] == podman.containers["desktop-11"]["id"]
                   for a in podman.calls)


def test_legacy_recreate_that_fails_after_removal_creates_it_on_the_next_start(tmp_path):
    manager, podman, *_ = make(tmp_path)
    podman.add("desktop-10", running=False, labels=dict(LEGACY))
    manager.registry.allocate(BOT_A, {})
    podman.fail.add("run")
    with pytest.raises(bd.DesktopError):
        run(manager.ensure(BOT_A))
    assert "desktop-10" not in podman.containers                 # removed, new one failed
    podman.fail.discard("run")
    assert run(manager.ensure(BOT_A)) == "desktop-10"
    assert podman.containers["desktop-10"]["labels"][bd.LABEL_VNC] == "unix"


def test_legacy_desktop_that_cannot_be_removed_is_started_as_before(tmp_path):
    manager, podman, *_ = make(tmp_path)
    podman.add("desktop-10", running=False, labels=dict(LEGACY))
    manager.registry.allocate(BOT_A, {})
    podman.fail.add("rm")
    old = podman.containers["desktop-10"]["id"]
    assert run(manager.ensure(BOT_A)) == "desktop-10"
    assert podman.calls[-1] == ["start", old] and not any(a[0] == "run" for a in podman.calls)


def test_a_desktop_without_a_published_port_is_healthy(tmp_path):
    manager, podman, *_ = make(tmp_path)
    run(manager.ensure(BOT_A))
    c = podman.containers["desktop-10"]
    assert c["ports"] == []
    parsed = run(manager.containers())["desktop-10"]
    assert parsed.publish_ok and parsed.unix
    podman.containers["desktop-10"]["running"] = False
    assert run(manager.ensure(BOT_A)) == "desktop-10"            # starts, not refused


def test_socket_path_too_long_is_refused(tmp_path):
    long = tmp_path / ("d" * 100)
    settings = Settings(data_dir=long, token="t")
    with pytest.raises(bd.DesktopError, match="too long"):
        bd.vnc_socket(settings, "desktop-10", check=True)


# ---- layouts

def test_single_user_dir_is_private(tmp_path):
    manager, _podman, *_ = make(tmp_path)
    run(manager.ensure(BOT_A))
    parent = manager.settings.data_dir / "desktop-vnc"
    child = parent / "desktop-10"
    for d in (parent, child):
        info = d.stat()
        assert stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.geteuid(), d
    assert not (stat.S_IMODE(child.stat().st_mode) & 0o077)


class FakeLauncher(isolation.Launcher):
    def which(self, name, search_path=None):
        return "/usr/bin/" + name


def test_isolated_dir_is_made_as_the_bots_user_through_the_launcher(tmp_path, monkeypatch):
    manager, podman, *_ = make(tmp_path)
    isolate(monkeypatch)
    shared = []
    monkeypatch.setattr(isolation, "share", lambda path: shared.append(path))
    spawned = []

    async def fake_exec(argv, timeout):
        spawned.append(argv)
        return 0, b"", b""
    manager.exec = fake_exec
    run(manager.ensure(BOT_A))
    parent = manager.settings.data_dir / "desktop-vnc"
    child = parent / "desktop-10"
    assert shared == [parent] and parent.is_dir()
    assert len(spawned) == 1
    argv = spawned[0]
    assert argv[:5] == ["/usr/bin/sudo", "-n", "-u", "bots", "/usr/local/libexec/bot-office-run"]
    assert argv[argv.index("--") + 1:] == ["/usr/bin/install", "-d", "-m", "2750", "-g", isolation.SHARE_GROUP,
                                           str(child)]
    run_argv = [a for a in podman.calls if a[0] == "run"][-1]
    assert "--publish" not in run_argv and f"{child}:/run/bo-vnc" in run_argv


def test_isolated_dir_failure_stops_before_the_container_is_made(tmp_path, monkeypatch):
    manager, podman, *_ = make(tmp_path)
    isolate(monkeypatch)
    monkeypatch.setattr(isolation, "share", lambda path: None)

    async def fake_exec(argv, timeout):
        return 1, b"", b"nope"
    manager.exec = fake_exec
    with pytest.raises(bd.DesktopError, match="socket directory"):
        run(manager.ensure(BOT_A))
    assert not any(a[0] == "run" for a in podman.calls)


# ---- relay / listing

def test_listing_marks_the_unix_transport_from_the_label(monkeypatch):
    import json

    class Process:
        returncode = 0

        async def communicate(self):
            return json.dumps([
                {"Names": ["desktop-10"], "State": "running",
                 "Labels": {bd.LABEL_KIND: "per-bot", bd.LABEL_BOT: BOT_A, bd.LABEL_VNC: "unix"}},
                {"Names": ["desktop-11"], "State": "running",
                 "Labels": {bd.LABEL_KIND: "per-bot", bd.LABEL_BOT: BOT_B}},
                {"Names": ["desktop-12"], "State": "running", "Labels": {bd.LABEL_VNC: "unix"}},   # not ours
                {"Names": ["desktop-1"], "State": "running"}]).encode(), b""

    async def launch(*args, **kwargs):
        return Process()
    monkeypatch.setattr(vnc.asyncio, "create_subprocess_exec", launch)
    got = {item["name"]: item["transport"] for item in asyncio.run(vnc.desktops())}
    assert got == {"desktop-10": "unix", "desktop-11": "tcp", "desktop-12": "tcp", "desktop-1": "tcp"}


def test_relay_connects_to_the_unix_socket_for_a_labelled_desktop(settings, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from botoffice.api import create_app
    from botoffice.providers.fake import FakeAdapter
    sock_path = bd.vnc_socket(settings, "desktop-12")
    sock_path.parent.mkdir(parents=True, mode=0o700)
    import socket
    import threading
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(sock_path))
    server.listen(1)
    server.settimeout(5)

    def serve():
        try:
            conn, _ = server.accept()
            with conn:
                conn.sendall(b"RFB 003.008\n")
                conn.settimeout(2)
                try:
                    conn.recv(64)
                except OSError:
                    pass
        finally:
            server.close()
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    async def desktops():
        return [{"name": "desktop-12", "port": 5912, "status": "running", "transport": "unix"}]
    monkeypatch.setattr(vnc, "desktops", desktops)
    H = {"Authorization": "Bearer test-token"}
    with TestClient(create_app(settings, {"codex": FakeAdapter()})) as client:
        ticket = client.post("/v1/desktops/desktop-12/ticket", headers=H).json()["ticket"]
        with client.websocket_connect("/v1/desktops/desktop-12/vnc", headers={"origin": "http://testserver"},
                                      subprotocols=["binary", "bo-ticket." + ticket]) as ws:
            assert ws.receive_bytes() == b"RFB 003.008\n"
    thread.join(5)


def test_rfb_ready_reads_the_banner_over_a_unix_socket(tmp_path):
    import socket
    import threading
    path = tmp_path / "s"
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    server.listen(1)

    def serve():
        conn, _ = server.accept()
        conn.sendall(b"RFB 003.008\n")
        conn.close()
        server.close()
    threading.Thread(target=serve, daemon=True).start()
    assert asyncio.run(bd._rfb_ready(bd.Endpoint("unix", path=path))) is True
    assert asyncio.run(bd._rfb_ready(bd.Endpoint("unix", path=tmp_path / "missing"))) is False


# ---- review fixes: the socket is validated (no link following) before EVERY connect ----

import socket as _socket
import tempfile
import threading


@pytest.fixture
def vnc_tree():
    """<short>/desktop-vnc/desktop-12/rfb.sock served by a thread that says RFB; yields (sock path, tmp root)."""
    with tempfile.TemporaryDirectory(prefix="bo") as root:
        parent = Path(root) / "desktop-vnc"
        parent.mkdir(mode=0o700)
        child = parent / "desktop-12"
        child.mkdir(mode=0o700)
        sock = child / "rfb.sock"
        server = _socket.socket(_socket.AF_UNIX)
        server.bind(str(sock))
        server.listen(5)
        server.settimeout(0.3)
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                try:
                    conn, _ = server.accept()
                except OSError:
                    continue
                with conn:
                    conn.sendall(b"RFB 003.008\n")
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        yield sock, Path(root)
        stop.set()
        thread.join(2)
        server.close()


def banner(sock):
    return asyncio.run(bd._rfb_ready(bd.Endpoint("unix", path=sock)))


def test_the_normal_case_connects_through_the_checked_directory(vnc_tree):
    sock, _ = vnc_tree
    assert banner(sock) is True

    async def go():
        reader, writer = await bd.connect_unix(sock)
        data = await reader.readexactly(12)
        writer.close()
        return data
    assert asyncio.run(go()) == b"RFB 003.008\n"


def test_a_symlinked_child_is_refused(vnc_tree):
    sock, root = vnc_tree
    other = root / "other"
    other.mkdir()
    (other / "rfb.sock").symlink_to(sock)
    link = root / "desktop-vnc" / "desktop-13"
    link.symlink_to(other)
    with pytest.raises(bd.DesktopError, match="not a real directory"):
        bd.open_vnc_dir(link / "rfb.sock")
    assert asyncio.run(bd._rfb_ready(bd.Endpoint("unix", path=link / "rfb.sock"))) is False


def test_a_symlinked_socket_is_refused(vnc_tree):
    sock, root = vnc_tree
    child = root / "desktop-vnc" / "desktop-14"
    child.mkdir(mode=0o700)
    (child / "rfb.sock").symlink_to(sock)
    with pytest.raises(bd.DesktopError, match="not a socket"):
        bd.open_vnc_dir(child / "rfb.sock")
    assert asyncio.run(bd._rfb_ready(bd.Endpoint("unix", path=child / "rfb.sock"))) is False


def test_a_regular_file_instead_of_a_socket_is_refused(vnc_tree):
    _, root = vnc_tree
    child = root / "desktop-vnc" / "desktop-15"
    child.mkdir(mode=0o700)
    (child / "rfb.sock").write_text("x")
    with pytest.raises(bd.DesktopError, match="not a socket"):
        bd.open_vnc_dir(child / "rfb.sock")
    assert asyncio.run(bd._rfb_ready(bd.Endpoint("unix", path=child / "rfb.sock"))) is False


def test_a_wrong_owner_is_refused(vnc_tree, monkeypatch):
    sock, _ = vnc_tree
    monkeypatch.setattr(bd, "_child_uid", lambda: os.geteuid() + 1)
    with pytest.raises(bd.DesktopError, match="unexpected owner"):
        bd.open_vnc_dir(sock)
    monkeypatch.undo()
    monkeypatch.setattr(bd, "_controller_uid", lambda: os.geteuid() + 1)
    with pytest.raises(bd.DesktopError, match="controller owns"):
        bd.open_vnc_dir(sock)
    assert banner(sock) is False      # the readiness poll returns False; it does not raise


def test_a_socket_owned_by_someone_else_is_refused(vnc_tree, monkeypatch):
    sock, _ = vnc_tree
    real = os.stat

    def fake(path, *a, **kw):
        info = real(path, *a, **kw)
        if path == "rfb.sock":
            return os.stat_result((info.st_mode, info.st_ino, info.st_dev, info.st_nlink, info.st_uid + 1,
                                   *tuple(info)[5:]))
        return info
    monkeypatch.setattr(os, "stat", fake)
    with pytest.raises(bd.DesktopError, match="unexpected owner"):
        bd.open_vnc_dir(sock)


def test_a_missing_socket_is_just_not_ready_and_a_refusal_never_falls_back_to_tcp(vnc_tree, monkeypatch):
    sock, root = vnc_tree
    assert banner(root / "desktop-vnc" / "desktop-12" / "nothing.sock") is False
    called = []

    async def no_tcp(*args, **kw):
        called.append(args)
        raise AssertionError("TCP must not be tried")
    monkeypatch.setattr(asyncio, "open_connection", no_tcp)
    link = root / "desktop-vnc" / "desktop-16"
    link.symlink_to(sock.parent)
    with pytest.raises(bd.DesktopError):
        bd.open_vnc_dir(link / "rfb.sock")
    assert banner(link / "rfb.sock") is False
    assert not called


def test_the_relay_refuses_a_swapped_socket(settings, monkeypatch, vnc_tree):
    """the relay closes the websocket (1011) when the directory is a link; it never connects elsewhere"""
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from botoffice.api import create_app
    from botoffice.providers.fake import FakeAdapter
    _, root = vnc_tree
    real_dir = root / "desktop-vnc" / "desktop-12"
    settings.ensure_dirs()
    (settings.data_dir / bd.VNC_PARENT).symlink_to(root / "desktop-vnc")      # the parent is a link to a real tree

    async def desktops():
        return [{"name": "desktop-12", "port": 5912, "status": "running", "transport": "unix"}]
    monkeypatch.setattr(vnc, "desktops", desktops)
    # the checked path's parent is a link: lstat of it says symlink, not a directory the controller owns
    with TestClient(create_app(settings, {"codex": FakeAdapter()})) as client:
        H = {"Authorization": "Bearer test-token"}
        ticket = client.post("/v1/desktops/desktop-12/ticket", headers=H).json()["ticket"]
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(
                "/v1/desktops/desktop-12/vnc", headers={"origin": "http://testserver"},
                subprotocols=["binary", "bo-ticket." + ticket]):
            pass
    assert real_dir.exists()


def test_a_data_dir_with_a_colon_or_comma_is_refused_in_run_argv(tmp_path):
    for bad in ("a:b", "a,b"):
        settings = Settings(data_dir=tmp_path / bad)
        with pytest.raises(bd.DesktopError, match="bind-mount"):
            bd.run_argv("desktop-12", BOT_A, settings)


def test_run_argv_never_publishes_or_uses_host_networking(tmp_path):
    argv = bd.run_argv("desktop-12", BOT_A, Settings(data_dir=tmp_path / "d"))
    joined = " ".join(argv)
    assert "--publish" not in argv and "-p" not in argv and "--net=host" not in argv
    assert "--network host" not in joined and "--network=host" not in joined and "--net host" not in joined
    assert "--publish-all" not in argv and "-P" not in argv


def test_the_isolated_parent_is_sticky_shared(tmp_path, monkeypatch):
    manager, _, *_ = make(tmp_path)
    isolate(monkeypatch)
    monkeypatch.setattr(isolation, "share", lambda path: path.chmod(0o2770))
    seen = []

    async def fake_exec(argv, timeout):
        seen.append(argv)
        return 0, b"", b""
    manager.exec = fake_exec
    monkeypatch.setattr(isolation, "wrap", lambda argv, **kw: argv)
    asyncio.run(manager._prepare_vnc_dir("desktop-12"))
    parent = manager.settings.data_dir / bd.VNC_PARENT
    assert stat.S_IMODE(parent.stat().st_mode) == isolation.shared_dir_mode() & 0o7777


def test_a_peer_running_as_another_user_is_refused(vnc_tree, monkeypatch):
    sock, _ = vnc_tree
    monkeypatch.setattr(bd, "_peer_uid", lambda writer: os.geteuid() + 1)
    with pytest.raises(bd.DesktopError, match="not the expected user"):
        asyncio.run(bd.connect_unix(sock))
    assert banner(sock) is False


def test_the_peer_uid_is_read_from_the_connection(vnc_tree):
    sock, _ = vnc_tree

    async def go():
        _reader, writer = await bd.connect_unix(sock)
        uid = bd._peer_uid(writer)
        writer.close()
        return uid
    assert asyncio.run(go()) == os.geteuid()


def test_a_socket_swapped_during_the_connect_is_refused(vnc_tree, monkeypatch):
    sock, _ = vnc_tree
    real = asyncio.open_unix_connection

    async def swap_then_connect(path, *a, **kw):
        replacement = _socket.socket(_socket.AF_UNIX)
        os.unlink(sock)
        replacement.bind(str(sock))
        replacement.listen(1)
        try:
            return await real(path, *a, **kw)
        finally:
            replacement.close()
    monkeypatch.setattr(asyncio, "open_unix_connection", swap_then_connect)
    with pytest.raises(bd.DesktopError, match="replaced while connecting"):
        asyncio.run(bd.connect_unix(sock))


def test_the_relay_never_tries_tcp_when_the_listing_fails(settings, monkeypatch):
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from botoffice.api import create_app
    from botoffice.providers.fake import FakeAdapter
    calls = []

    async def no_tcp(*args, **kw):
        calls.append(args)
        raise AssertionError("TCP must not be tried")
    states = iter([[{"name": "desktop-12", "port": 5912, "status": "running", "transport": "unix"}]])

    async def desktops():
        return next(states, [])           # the ticket check sees it; the relay's own listing fails
    monkeypatch.setattr(vnc, "desktops", desktops)
    monkeypatch.setattr(asyncio, "open_connection", no_tcp)
    with TestClient(create_app(settings, {"codex": FakeAdapter()})) as client:
        H = {"Authorization": "Bearer test-token"}
        ticket = client.post("/v1/desktops/desktop-12/ticket", headers=H).json()["ticket"]
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(
                "/v1/desktops/desktop-12/vnc", headers={"origin": "http://testserver"},
                subprotocols=["binary", "bo-ticket." + ticket]):
            pass
    assert not calls

"""1.0.5: image uploads failed on the public site because the controller's event loop was starved.

Each running turn polls its pending steers every 50 ms on the event loop, and that query scanned the whole
messages table; GET /v1/bots (polled every few seconds by each open page) read and parsed every job ever run.
An upload is read chunk by chunk on the same loop, so a few MB took longer than the page's 30 s deadline
and the browser aborted it (ClientDisconnect). These tests pin the fixes."""
import asyncio
import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from botoffice.api import create_app
from botoffice.domain import JobStatus
from botoffice.providers.fake import FakeAdapter
from botoffice.store import JobStore

H = {"Authorization": "Bearer test-token"}
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200_000
PAGE = Path(__file__).resolve().parents[1] / "src" / "botoffice" / "static" / "bot-office.html"
STEER_SQL = ("SELECT * FROM messages WHERE steer_job_id=? AND steer_status='pending' "
             "AND archived_at IS NULL ORDER BY source='inbox', id")
LATEST_SQL = ("SELECT j.* FROM bots b JOIN jobs j ON j.id = (SELECT id FROM jobs WHERE bot_id=b.id "
              "ORDER BY created_at DESC, id DESC LIMIT 1)")


def _plan(db: sqlite3.Connection, sql: str, args=()) -> str:
    return " | ".join(row[-1] for row in db.execute("EXPLAIN QUERY PLAN " + sql, args).fetchall())


@pytest.fixture
def client_bot(settings):
    with TestClient(create_app(settings, {"codex": FakeAdapter()})) as client:
        bot = client.post("/v1/bots", headers=H, json={"name": "loop"}).json()["id"]
        yield client, bot, client.app.state.store


def test_pending_steer_poll_uses_an_index_not_a_table_scan(client_bot):
    _client, _bot, store = client_bot
    with closing(store._connect()) as db:
        plan = _plan(db, STEER_SQL, ("job",))
    assert "messages_steer" in plan and "SCAN messages" not in plan, plan


def test_pending_steers_poll_reuses_one_connection_and_still_sees_new_steers(client_bot, monkeypatch):
    _client, bot, store = client_bot
    job = store.create("work", "codex", bot_id=bot)
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(job.id),))
    assert store.pending_steers(job.id, poll=True) == []
    opened = []
    real = sqlite3.connect
    with monkeypatch.context() as m:
        m.setattr(sqlite3, "connect", lambda *a, **k: opened.append(1) or real(*a, **k))
        for _ in range(20):
            assert store.pending_steers(job.id, poll=True) == []
    assert opened == []  # the poll does not open (and parse the schema of) a new connection each time
    # a steer written through another connection is seen by the very next poll (no stale read transaction)
    assert store.post_steer(bot, "owner steer", []) is not None
    with closing(store._connect()) as db:
        db.execute("INSERT INTO messages (bot_id,role,source,text,created_at,attachments,steer_job_id,steer_status) "
                   "VALUES (?,'user','inbox','bot steer','2000-01-01T00:00:00+00:00','[]',?,'pending')", (bot, str(job.id)))
    assert [m.text for m in store.pending_steers(job.id, poll=True)] == ["owner steer", "bot steer"]  # owner first
    assert [m.text for m in store.pending_steers(job.id)] == ["owner steer", "bot steer"]  # same answer off the poll


def test_pending_steers_poll_drops_a_broken_connection(client_bot):
    _client, _bot, store = client_bot
    store.pending_steers("x", poll=True)
    store._poll_local.db.close()
    with pytest.raises(sqlite3.Error):
        store.pending_steers("x", poll=True)
    assert store.pending_steers("x", poll=True) == []  # reconnected


def test_pending_steers_poll_does_not_freeze_behind_a_writer(client_bot):
    """The poll runs on the event loop: it answers while a writer holds its transaction (WAL), and should the
    database ever be locked it waits at most ~0.1 s (then skips the tick) instead of the usual 10 s."""
    import time as clock
    _client, _bot, store = client_bot
    store.pending_steers("x", poll=True)
    assert store._poll_local.db.execute("PRAGMA busy_timeout").fetchone()[0] == 100
    writer = store._connect()
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE bots SET name=name")
        started = clock.monotonic()
        assert store.pending_steers("x", poll=True) == []
        assert clock.monotonic() - started < 1
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_running_turn_polls_with_the_cheap_path():
    source = (Path(__file__).resolve().parents[1] / "src" / "botoffice" / "providers" / "cli.py").read_text()
    assert "sink.store.pending_steers(job.id, poll=True)" in source


def test_latest_jobs_matches_reading_every_job(tmp_path):
    store = JobStore(tmp_path / "db.sqlite3")
    bots = [store.create_bot(f"b{i}", "", "codex", None) for i in range(3)]
    stamp = "2026-12-02T10:00:00+00:00"
    with closing(store._connect()) as db:
        for i, bot in enumerate(bots[:2]):
            for n in range(4):
                job = store.create(f"p{n}", "codex", bot_id=bot.id)
                db.execute("UPDATE jobs SET created_at=?, status=? WHERE id=?",
                           (stamp if n >= 2 else f"2026-12-01T0{n}:00:00+00:00",   # a created_at tie: id decides
                            JobStatus.FAILED.value if (n + i) % 2 else JobStatus.SUCCEEDED.value, str(job.id)))
        store.create("orphan", "codex")  # no bot
        assert "jobs_bot_latest" in _plan(db, LATEST_SQL)
    old = {job.bot_id: job for job in store.list() if job.bot_id}
    assert store.latest_jobs() == old
    assert bots[2].id not in store.latest_jobs()


def test_bot_list_never_reads_every_job(client_bot, monkeypatch):
    client, bot, store = client_bot
    client.post("/v1/bots", headers=H, json={"name": "second"})  # two bots: the list path, not the one-bot path
    older = store.create("old", "codex", bot_id=bot)
    newer = store.create("new", "codex", bot_id=bot)
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='succeeded', created_at='2026-12-01T00:00:00+00:00' WHERE id=?", (str(older.id),))
        db.execute("UPDATE jobs SET status='failed', created_at='2026-12-02T00:00:00+00:00' WHERE id=?", (str(newer.id),))
    monkeypatch.setattr(store, "list", lambda: pytest.fail("GET /v1/bots read every job"))
    assert {b["id"]: b["status"] for b in client.get("/v1/bots", headers=H).json()}[bot] == "error"
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET created_at='2026-12-03T00:00:00+00:00' WHERE id=?", (str(older.id),))
    assert {b["id"]: b["status"] for b in client.get("/v1/bots", headers=H).json()}[bot] == "idle"


def test_client_disconnect_mid_upload_is_one_log_line(settings, caplog):
    async def scenario():
        app = create_app(settings, {"codex": FakeAdapter()})
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                bot = (await client.post("/v1/bots", headers=H, json={"name": "gone"})).json()["id"]
            sent = []
            messages = [{"type": "http.request", "body": PNG[:1000], "more_body": True}, {"type": "http.disconnect"}]

            async def receive():
                return messages.pop(0) if messages else {"type": "http.disconnect"}

            async def send(message):
                sent.append(message)
            scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                     "scheme": "http", "path": f"/v1/bots/{bot}/attachments", "raw_path": f"/v1/bots/{bot}/attachments".encode(),
                     "query_string": b"", "root_path": "", "client": ("127.0.0.1", 5000), "server": ("test", 80),
                     "headers": [(b"host", b"test"), (b"authorization", b"Bearer test-token"),
                                 (b"content-type", b"image/png"), (b"content-length", str(len(PNG)).encode())]}
            await app(scope, receive, send)   # no ClientDisconnect escapes (it used to log a full traceback)
            return bot, sent
    with caplog.at_level(logging.WARNING, logger="botoffice.api"):
        bot, sent = asyncio.run(scenario())
    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 499
    lines = [r.getMessage() for r in caplog.records if r.name == "botoffice.api"]
    assert any(re.search(r"upload cancelled by the client after 1000 of \d+ bytes", line) for line in lines), lines
    assert not any(r.exc_info for r in caplog.records)
    folder = settings.data_dir / "bots" / bot / "attachments"
    assert not folder.exists() or not [p for p in folder.iterdir() if p.name != "INDEX.md"]


def test_page_gives_image_uploads_no_30_second_deadline_and_x_cancels():
    page = PAGE.read_text()
    assert re.search(r"const UPLOAD_TIMEOUT_MS = 0;", page)
    # 1.2.3: images and files share one XHR upload (for its progress) with no client deadline
    send = page[page.index("function sendUpload(item, url)"):page.index("function retryPause(")]
    assert "xhr.send(item.blob)" in send and "timeout" not in send.replace("no client deadline", "").lower()
    assert "item.abort = new AbortController();" in page
    assert "if (!item.id && item.uploading && item.abort) item.abort.abort();" in page  # × on a chip still uploading (a queued one just drops, 1.1.17)
    assert 'signal.addEventListener("abort", () => ctrl.abort(), {once: true})' in page
    assert 'item.abort.signal.addEventListener("abort", () => xhr.abort(), {once: true});' in page


def test_stalled_upload_ends_with_408_and_frees_its_slot(settings, monkeypatch, caplog):
    from botoffice import api as api_mod
    monkeypatch.setattr(api_mod, "UPLOAD_IDLE_SECONDS", 0.3)

    async def scenario():
        app = create_app(settings, {"codex": FakeAdapter()})
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                bot = (await client.post("/v1/bots", headers=H, json={"name": "stall"})).json()["id"]
                url = f"/v1/bots/{bot}/attachments"
                hang = asyncio.Event()

                async def stalled():
                    yield PNG[:1000]
                    await hang.wait()   # the uplink goes quiet without closing
                    yield b""
                results = await asyncio.gather(*(client.post(url, headers=H, content=stalled()) for _ in range(4)))
                assert [r.status_code for r in results] == [408] * 4
                hang.set()
                ok = await client.post(url, headers=H, content=PNG)   # all 4 slots are free again
                assert ok.status_code == 201, ok.text
    with caplog.at_level(logging.WARNING, logger="botoffice.api"):
        asyncio.run(scenario())
    assert any("upload stalled" in r.getMessage() for r in caplog.records)


def test_slow_but_steady_upload_is_not_cut(settings, monkeypatch):
    from botoffice import api as api_mod
    monkeypatch.setattr(api_mod, "UPLOAD_IDLE_SECONDS", 0.3)

    async def scenario():
        app = create_app(settings, {"codex": FakeAdapter()})
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                bot = (await client.post("/v1/bots", headers=H, json={"name": "slow"})).json()["id"]

                async def trickle():   # 1.2 s in total, never 0.3 s without a byte
                    for i in range(0, 12_000, 1000):
                        yield PNG[i:i + 1000]
                        await asyncio.sleep(0.1)
                return (await client.post(f"/v1/bots/{bot}/attachments", headers=H, content=trickle())).status_code
    assert asyncio.run(scenario()) == 201

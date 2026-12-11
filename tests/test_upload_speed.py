"""1.2.3: uploads stream to a partial file, lock only their own bot, prune in the background and say when to retry."""
import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
import uuid

import httpx
import pytest

from botoffice import api as api_mod
from botoffice import attachments
from botoffice.api import create_app
from botoffice.providers.fake import FakeAdapter

from test_attachments import H, IMAGES, client_bot  # noqa: F401
from test_upload_event_loop import PAGE

PDF = b"%PDF-1.4\n" + b"x" * 5000


def _run(settings, scenario, name="speed"):
    async def go():
        app = create_app(settings, {"codex": FakeAdapter()})
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                bot = (await client.post("/v1/bots", headers=H, json={"name": name})).json()["id"]
                return await scenario(app, client, bot)
    return asyncio.run(go())


def _folder(settings, bot, kind="uploads"):
    return settings.data_dir / "bots" / bot / kind


def _no_partials(settings, bot):
    for kind in ("uploads", "attachments"):
        folder = _folder(settings, bot, kind)
        if folder.exists():
            assert not [p.name for p in folder.iterdir() if attachments.PARTIAL_RE.fullmatch(p.name)]


def test_six_files_at_once_all_succeed(settings):
    async def scenario(app, client, bot):
        posts = [client.post(f"/v1/bots/{bot}/attachments?name=doc{i}.pdf", headers=H, content=PDF + bytes([i]))
                 for i in range(6)]
        return bot, await asyncio.gather(*posts)
    bot, results = _run(settings, scenario)
    assert [r.status_code for r in results] == [201] * 6
    assert len({r.json()["id"] for r in results}) == 6
    _no_partials(settings, bot)


def test_upload_never_reads_the_message_table(settings, monkeypatch):
    """A new upload cannot be referenced yet: no scan of every message on the upload path (none is due)."""
    from botoffice.store import JobStore

    def boom(self, *a, **k):
        raise AssertionError("upload path scanned message attachments")

    async def scenario(app, client, bot):
        monkeypatch.setattr(attachments, "prune_due", lambda data_dir: False)
        monkeypatch.setattr(JobStore, "attachment_references", boom)
        monkeypatch.setattr(JobStore, "bot_attachment_references", boom)
        file = await client.post(f"/v1/bots/{bot}/attachments?name=a.pdf", headers=H, content=PDF)
        image = await client.post(f"/v1/bots/{bot}/attachments", headers=H, content=IMAGES[0])
        return file, image
    file, image = _run(settings, scenario)
    assert (file.status_code, image.status_code) == (201, 201)


def test_body_is_streamed_to_a_partial_file_then_renamed(settings, monkeypatch):
    seen = []
    original = attachments.Upload.write

    def spy(self, data):
        seen.append((self.path.name, len(data),
                     sorted(p.name for p in self.folder.iterdir() if attachments.FILE_ID_RE.fullmatch(p.name))))
        return original(self, data)
    monkeypatch.setattr(attachments.Upload, "write", spy)
    monkeypatch.setattr(api_mod, "UPLOAD_WRITE_BYTES", 1000)
    body = os.urandom(5000)

    async def scenario(app, client, bot):
        async def chunks():
            for i in range(0, len(body), 700):
                yield body[i:i + 700]
        return bot, await client.post(f"/v1/bots/{bot}/attachments?name=big.bin", headers=H, content=chunks())
    bot, response = _run(settings, scenario)
    assert response.status_code == 201 and response.json()["size"] == 5000
    assert len(seen) >= 4 and all(attachments.PARTIAL_RE.fullmatch(name) and ids == [] for name, _, ids in seen)
    assert max(n for _, n, _ in seen) < 2000  # written in pieces, never as one 5000-byte buffer
    stored = response.json()["id"]
    assert (_folder(settings, bot) / stored).read_bytes() == body
    assert oct((_folder(settings, bot) / stored).stat().st_mode & 0o777) in ("0o400", "0o440")
    assert [p.name for p in _folder(settings, bot).iterdir()] == [stored]  # no partial file left


def test_a_file_from_a_folder_keeps_its_folder_and_a_named_image_is_stored_as_an_image(settings):
    async def scenario(app, client, bot):
        file = await client.post(f"/v1/bots/{bot}/attachments", params={"name": "x.csv", "path": "data/run1"},
                                 headers=H, content=b"a,b\n1,2\n")
        image = await client.post(f"/v1/bots/{bot}/attachments", params={"name": "photo.png"}, headers=H,
                                  content=IMAGES[0])
        return bot, file, image
    bot, file, image = _run(settings, scenario)
    assert file.status_code == 201 and file.json()["name"] == "data__run1__x.csv"
    assert image.status_code == 201 and image.json()["kind"] == "image"
    assert (_folder(settings, bot, "attachments") / image.json()["id"]).read_bytes() == IMAGES[0]
    _no_partials(settings, bot)


@pytest.mark.parametrize("case", ["too_big", "empty", "bad_image", "overflow", "stalled", "cancelled", "disk_full"])
def test_failed_upload_leaves_no_partial_file_and_no_reservation(settings, monkeypatch, case):
    monkeypatch.setenv("BOT_OFFICE_MAX_UPLOAD_MB", "0.01")  # 10 KiB
    monkeypatch.setattr(api_mod, "UPLOAD_IDLE_SECONDS", 0.3)
    monkeypatch.setattr(api_mod, "UPLOAD_WRITE_BYTES", 100)
    monkeypatch.setattr(attachments, "_reserved", 0)
    if case == "overflow":
        monkeypatch.setattr(attachments, "FILE_MAX_COUNT", 0)

    async def scenario(app, client, bot):
        url = f"/v1/bots/{bot}/attachments"
        if case == "too_big":
            async def big():
                for _ in range(30):
                    yield b"y" * 1000
            return bot, (await client.post(url + "?name=b.bin", headers=H, content=big())).status_code
        if case == "empty":
            return bot, (await client.post(url + "?name=e.bin", headers=H, content=b"")).status_code
        if case == "bad_image":
            return bot, (await client.post(url, headers=H, content=b"not an image" * 20)).status_code
        if case == "overflow":
            return bot, (await client.post(url + "?name=o.bin", headers=H, content=b"data")).status_code
        if case == "disk_full":
            # no Content-Length: the bytes are reserved as they arrive, and the floor is hit part way
            monkeypatch.setattr(attachments, "reserve_disk", lambda data_dir, n: n <= 0)

            async def body():
                for _ in range(5):
                    yield b"d" * 300
            return bot, (await client.post(url + "?name=d.bin", headers=H, content=body())).status_code
        if case == "stalled":
            async def stall():
                yield b"z" * 500
                await asyncio.sleep(5)
                yield b"z"
            return bot, (await client.post(url + "?name=s.bin", headers=H, content=stall())).status_code

        async def gone():  # cancelled: the client goes away mid-body
            yield b"q" * 500
            raise httpx.ReadError("client went away")
        with pytest.raises(Exception):
            await client.post(url + "?name=c.bin", headers=H, content=gone())
        await asyncio.sleep(0.2)
        return bot, None
    bot, status = _run(settings, scenario)
    expected = {"too_big": 413, "empty": 400, "bad_image": 415, "overflow": 507, "stalled": 408, "cancelled": None,
                "disk_full": 507}[case]
    assert status == expected
    for kind in ("uploads", "attachments"):
        folder = _folder(settings, bot, kind)
        assert not folder.exists() or [p.name for p in folder.iterdir() if p.name != "INDEX.md"] == []
    if case != "disk_full":
        assert attachments._reserved == 0


def test_uploads_to_different_bots_do_not_wait_for_each_other(settings, monkeypatch):
    """The global lock is gone from the upload path: a slow store for one bot does not hold up another bot."""
    original = attachments.finish_file
    release, entered = threading.Event(), threading.Event()
    first = {"done": False}

    def slow(upload, name):
        if not first["done"]:
            first["done"] = True
            entered.set()
            release.wait(5)
        return original(upload, name)
    monkeypatch.setattr(attachments, "finish_file", slow)

    async def scenario(app, client, bot):
        other = (await client.post("/v1/bots", headers=H, json={"name": "other"})).json()["id"]
        slow_post = asyncio.create_task(client.post(f"/v1/bots/{bot}/attachments?name=slow.pdf", headers=H, content=PDF))
        await asyncio.to_thread(entered.wait, 5)
        t = time.monotonic()
        fast = await asyncio.wait_for(
            client.post(f"/v1/bots/{other}/attachments?name=fast.pdf", headers=H, content=PDF), 3)
        elapsed = time.monotonic() - t
        release.set()
        return fast.status_code, elapsed, (await slow_post).status_code
    fast, elapsed, slow_status = _run(settings, scenario)
    assert (fast, slow_status) == (201, 201) and elapsed < 2


def test_prune_runs_in_the_background_and_is_throttled(settings, monkeypatch):
    calls = []
    original = attachments.prune
    monkeypatch.setattr(attachments, "prune", lambda *a: (calls.append(a), original(*a))[1])
    monkeypatch.setattr(attachments, "PRUNE_INTERVAL_SECONDS", 0.0)
    attachments._prune_at.pop(str(settings.data_dir), None)

    async def scenario(app, client, bot):
        calls.clear()  # the startup pass is not an upload's
        old = settings.data_dir / "bots" / bot / "uploads"
        first = await client.post(f"/v1/bots/{bot}/attachments?name=keep.pdf", headers=H, content=PDF)
        await asyncio.sleep(0.3)  # the pass the first upload started has finished
        stale_name = "2020-01-01-" + "a" * 32 + "-old.pdf"
        old.mkdir(parents=True, exist_ok=True)
        (old / stale_name).write_bytes(b"old")
        os.utime(old / stale_name, (1, 1))
        partial = old / (".upload-" + "b" * 32 + ".part")
        partial.write_bytes(b"half")
        os.utime(partial, (1, 1))
        await client.post(f"/v1/bots/{bot}/attachments?name=two.pdf", headers=H, content=PDF)
        for _ in range(50):
            if not (old / stale_name).exists():
                break
            await asyncio.sleep(0.05)
        return (old / stale_name).exists(), partial.exists(), (old / first.json()["id"]).exists()
    stale, partial, fresh = _run(settings, scenario)
    assert calls and not stale and not partial and fresh

    calls.clear()
    monkeypatch.setattr(attachments, "PRUNE_INTERVAL_SECONDS", 3600.0)
    attachments._prune_at.pop(str(settings.data_dir), None)

    async def many(app, client, bot):
        calls.clear()  # the startup pass is not an upload's
        for i in range(3):
            await client.post(f"/v1/bots/{bot}/attachments?name=n{i}.pdf", headers=H, content=PDF)
        await asyncio.sleep(0.2)
    _run(settings, many, "speed2")
    assert len(calls) == 1  # the first upload's pass; the uploads within the interval start no more


def test_a_full_bot_is_pruned_at_once_then_the_upload_retried(client_bot, monkeypatch):
    client, bot, settings = client_bot
    folder = settings.data_dir / "bots" / bot / "uploads"
    folder.mkdir(parents=True, exist_ok=True)
    stale = folder / ("2020-01-01-" + "c" * 32 + "-old.pdf")
    stale.write_bytes(b"old")
    os.utime(stale, (1, 1))
    monkeypatch.setattr(attachments, "FILE_MAX_COUNT", 1)
    monkeypatch.setattr(attachments, "prune_due", lambda data_dir: False)  # only the full-storage path prunes
    response = client.post(f"/v1/bots/{bot}/attachments?name=new.pdf", headers=H, content=PDF)
    assert response.status_code == 201 and not stale.exists()


def test_delete_keeps_the_referenced_check_per_bot(client_bot):
    client, bot, settings = client_bot
    sent = client.post(f"/v1/bots/{bot}/attachments?name=sent.pdf", headers=H, content=PDF).json()["id"]
    unsent = client.post(f"/v1/bots/{bot}/attachments?name=unsent.pdf", headers=H, content=PDF).json()["id"]
    assert client.post(f"/v1/bots/{bot}/messages", headers=H, json={"text": "see file", "attachments": [sent]}).status_code == 201
    assert client.delete(f"/v1/bots/{bot}/attachments/{sent}", headers=H).status_code == 409
    assert client.delete(f"/v1/bots/{bot}/attachments/{unsent}", headers=H).status_code == 204
    other = client.post("/v1/bots", headers=H, json={"name": "second"}).json()["id"]
    assert client.delete(f"/v1/bots/{other}/attachments/{sent}", headers=H).status_code == 404  # not its file


def test_rate_limit_answer_says_when_to_retry(client_bot, monkeypatch):
    client, bot, _ = client_bot
    monkeypatch.setenv("BOT_OFFICE_UPLOADS_PER_MINUTE", "2")
    url = f"/v1/bots/{bot}/attachments"
    for _ in range(2):
        assert client.post(url, headers=H, content=b"nope").status_code == 415
    limited = client.post(url, headers=H, content=IMAGES[0])
    assert limited.status_code == 429 and 1 <= int(limited.headers["Retry-After"]) <= 61


def test_busy_server_answer_says_when_to_retry(settings, monkeypatch):
    monkeypatch.setattr(api_mod, "UPLOAD_SLOT_WAIT_SECONDS", 0.2)

    async def scenario(app, client, bot):
        url = f"/v1/bots/{bot}/attachments"
        started, ready, release = 0, asyncio.Event(), asyncio.Event()

        async def held():
            nonlocal started
            started += 1
            if started == 4:
                ready.set()
            await release.wait()
            yield IMAGES[0]
        tasks = [asyncio.create_task(client.post(url, headers=H, content=held())) for _ in range(4)]
        await asyncio.wait_for(ready.wait(), 5)
        late = await client.post(url, headers=H, content=IMAGES[0])
        release.set()
        await asyncio.gather(*tasks)
        return late
    late = _run(settings, scenario)
    assert late.status_code == 429 and late.headers["Retry-After"] == str(api_mod.UPLOAD_BUSY_RETRY_SECONDS)


def test_global_image_quota_ignores_partial_files_and_cancel_removes_a_committed_upload(settings, monkeypatch):
    bot = uuid.uuid4()
    part = attachments.Upload(settings.data_dir, bot, False)
    part.write(IMAGES[0])
    attachments._usage.clear()
    monkeypatch.setattr(attachments, "GLOBAL_MAX_TOTAL", len(IMAGES[0]))  # room for exactly this one image
    stored = attachments.finish_image(part, "image/png")  # its own partial (same size) must not count
    final = settings.data_dir / "bots" / str(bot) / "attachments" / stored
    assert final.exists()
    part.discard()  # a request cancelled after the rename: the stored file goes too (the client never got its id)
    assert not final.exists()
    attachments._usage.clear()


def test_a_live_partial_is_not_pruned_but_a_day_old_one_is(settings):
    bot = uuid.uuid4()
    part = attachments.Upload(settings.data_dir, bot, True)
    part.write(b"x")
    os.utime(part.path, (time.time() - 7200, time.time() - 7200))
    attachments.prune(settings.data_dir, {})
    assert part.path.exists()
    os.utime(part.path, (1, 1))
    attachments.prune(settings.data_dir, {})
    assert not part.path.exists()
    part.discard()


def test_a_slow_trickle_is_written_out_so_its_partial_stays_fresh(settings, monkeypatch):
    writes = []
    original = attachments.Upload.write
    monkeypatch.setattr(attachments.Upload, "write", lambda self, data: (writes.append(len(data)), original(self, data))[1])
    monkeypatch.setattr(api_mod, "UPLOAD_FLUSH_SECONDS", 0.05)

    async def scenario(app, client, bot):
        async def trickle():
            for _ in range(6):
                yield b"t" * 100
                await asyncio.sleep(0.06)
        return await client.post(f"/v1/bots/{bot}/attachments?name=slow.bin", headers=H, content=trickle())
    response = _run(settings, scenario)
    assert response.status_code == 201 and response.json()["size"] == 600
    assert len(writes) >= 3 and sum(writes) == 600  # far smaller than the 1 MiB write size, on a timer


def test_outgoing_save_and_streamed_commit_share_the_quota_lock(settings, monkeypatch):
    bot = uuid.uuid4()
    held = []
    real = attachments._QUOTA

    class Spy:
        def __enter__(self):
            held.append(1)
            return real.__enter__()

        def __exit__(self, *a):
            return real.__exit__(*a)
    monkeypatch.setattr(attachments, "_QUOTA", Spy())
    attachments.save(settings.data_dir, bot, IMAGES[0], "image/png")
    attachments.save_file(settings.data_dir, bot, b"abc", "a.txt")
    part = attachments.Upload(settings.data_dir, bot, True)
    part.write(b"x")
    attachments.finish_file(part, "b.txt")
    part = attachments.Upload(settings.data_dir, bot, False)
    part.write(IMAGES[0])
    attachments.finish_image(part, "image/png")
    assert len(held) == 4


def test_write_reaches_the_file_at_once(settings):
    part = attachments.Upload(settings.data_dir, uuid.uuid4(), True)
    part.write(b"abc")
    assert part.path.stat().st_size == 3  # not held in the Python buffer (size and mtime show a live upload)
    part.discard()


def test_page_shows_progress_and_retries_a_busy_answer_with_an_abortable_pause():
    page = PAGE.read_text()
    assert "xhr.upload.onprogress" in page and '"Uploading " + item.percent + "%"' in page
    assert "error.status === 429 || error.status === 503" in page and "Server busy, retrying…" in page
    assert 'xhr.getResponseHeader("Retry-After")' in page
    assert 'item.abort.signal.addEventListener("abort", () => { clearTimeout(timer); done(); }, {once: true});' in page
    # 1.1.17's queue, Retry and Retry failed stay
    assert "const UPLOAD_PARALLEL = 3;" in page and '"Retry failed"' in page


def test_page_upload_queue_runs_three_at_a_time_and_retries_a_busy_answer():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    out = subprocess.run([node, os.path.join(os.path.dirname(__file__), "js", "upload_queue_harness.js"), str(PAGE)],
                         capture_output=True, text=True, timeout=60, check=True).stdout
    result = json.loads(out.strip().splitlines()[-1])
    assert 2 <= result["maxActive"] <= 3
    assert all(result["ids"][:7]) and not any(result["errors"][:7])  # all seven finish; the 429 was retried
    assert result["requests"] == 8  # seven uploads + one retry; the cancelled one never started
    assert result["ids"][7] is None and result["percentSeen"] and result["retryAfterSeen"] == ["1"]

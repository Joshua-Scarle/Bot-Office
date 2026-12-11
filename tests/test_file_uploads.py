"""0.11.13: chat uploads of any file type (stored in uploads/, never executed, served as downloads)."""
import os
import time

import pytest
from fastapi.testclient import TestClient

from botoffice import attachments
from botoffice.api import create_app
from botoffice.providers.fake import FakeAdapter

H = {"Authorization": "Bearer test-token"}
PNG = b"\x89PNG\r\n\x1a\nimage"


@pytest.fixture
def client_bot(settings):
    with TestClient(create_app(settings, {"codex": FakeAdapter()})) as client:
        bot = client.post("/v1/bots", headers=H, json={"name": "files"}).json()["id"]
        yield client, bot, settings


def up(client, bot, name, data, **kw):
    return client.post(f"/v1/bots/{bot}/attachments", params={"name": name}, headers=H, content=data, **kw)


@pytest.mark.parametrize("name,data", [
    ("report.pdf", b"%PDF-1.7 body"), ("data.csv", b"a,b\n1,2\n"), ("part.stl", b"solid x\nendsolid"),
    ("part.step", b"ISO-10303-21;"), ("print.gcode", b"M104 S200\n; sliced"), ("bundle.zip", b"PK\x03\x04zip"),
    ("run.sh", b"#!/bin/sh\nrm -rf /\n"), ("x.svg", b"<svg onload=alert(1)>"),
])
def test_any_file_is_stored_safely_and_served_as_a_download(client_bot, name, data):
    client, bot, settings = client_bot
    response = up(client, bot, name, data)
    assert response.status_code == 201
    info = response.json()
    assert info["kind"] == "file" and info["size"] == len(data) and info["name"] == name
    path = settings.data_dir / "bots" / bot / "uploads" / info["id"]
    assert path.read_bytes() == data
    assert path.stat().st_mode & 0o777 == 0o400          # no exec bit, no write
    assert path.parent.stat().st_mode & 0o777 == 0o700
    got = client.get(info["url"], headers=H, params={"download": 1})  # 0.12.4: a PDF or text may preview inline otherwise
    assert got.content == data
    assert got.headers["content-type"] == "application/octet-stream"
    assert got.headers["content-disposition"].startswith("attachment;")
    assert got.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in got.headers["content-security-policy"]
    message = client.post(f"/v1/bots/{bot}/messages", headers=H, json={"text": "see file", "attachments": [info["id"]]})
    assert message.status_code == 201
    assert client.get(f"/v1/bots/{bot}/messages", headers=H).json()[0]["attachments"] == [info["id"]]


@pytest.mark.parametrize("raw", ["../../etc/passwd", "..\\..\\evil.sh", "/abs/path/x.txt", "a/b/c.txt", "..", ".", "",
                                 ".hidden", "nul\x00.txt", "sp ace & $(rm).txt", "é漢字.txt", "x" * 400 + ".pdf"])
def test_names_are_sanitized_and_cannot_traverse(client_bot, raw):
    client, bot, settings = client_bot
    response = up(client, bot, raw or "x", b"data") if raw else client.post(
        f"/v1/bots/{bot}/attachments", params={"name": ""}, headers=H, content=b"data")
    if response.status_code == 415:  # an empty name is the image-only form
        return
    assert response.status_code == 201
    stored = response.json()["id"]
    assert attachments.FILE_ID_RE.fullmatch(stored) and "/" not in stored and ".." not in stored.replace("...", "")
    folder = settings.data_dir / "bots" / bot / "uploads"
    assert [p.name for p in folder.iterdir()] == [stored]
    assert not (settings.data_dir / "etc").exists()


def test_same_name_twice_never_overwrites(client_bot):
    client, bot, settings = client_bot
    a = up(client, bot, "same.txt", b"one").json()["id"]
    b = up(client, bot, "same.txt", b"two").json()["id"]
    assert a != b
    folder = settings.data_dir / "bots" / bot / "uploads"
    assert (folder / a).read_bytes() == b"one" and (folder / b).read_bytes() == b"two"


def test_oversize_is_refused_with_a_clear_error(client_bot, monkeypatch):
    client, bot, settings = client_bot
    monkeypatch.setenv("BOT_OFFICE_MAX_UPLOAD_MB", "1")
    big = b"x" * (1024 * 1024 + 1)
    response = up(client, bot, "big.bin", big)
    assert response.status_code == 413 and "1 MB" in response.json()["detail"]
    declared = client.post(f"/v1/bots/{bot}/attachments", params={"name": "big.bin"},
                           headers={**H, "Content-Length": str(len(big))}, content=b"")
    assert declared.status_code == 413
    assert not (settings.data_dir / "bots" / bot / "uploads").exists() or not list((settings.data_dir / "bots" / bot / "uploads").iterdir())
    assert up(client, bot, "ok.bin", b"x" * 1024 * 1024).status_code == 201


def test_default_limit_is_50_mb_and_images_keep_their_own_10_mib(monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_MAX_UPLOAD_MB", raising=False)
    assert attachments.max_file_bytes() == 50 * 1024 * 1024 and attachments.MAX_BYTES == 10 * 1024 * 1024


def test_images_still_work_with_and_without_a_name(client_bot):
    client, bot, settings = client_bot
    plain = client.post(f"/v1/bots/{bot}/attachments", headers=H, content=PNG).json()
    named = up(client, bot, "photo.png", PNG).json()
    for info in (plain, named):
        assert info["mime"] == "image/png" and info["id"].endswith(".png")
        assert (settings.data_dir / "bots" / bot / "attachments" / info["id"]).exists()
        assert client.get(info["url"], headers=H).headers["content-disposition"] == "inline"
    assert client.post(f"/v1/bots/{bot}/attachments", headers=H, content=b"%PDF-1.0").status_code == 415  # no name: images only
    assert client.post(f"/v1/bots/{bot}/attachments", headers=H, content=b"").status_code == 400
    assert up(client, bot, "empty.txt", b"").status_code == 400


def test_file_ids_cannot_be_forged_or_crossed_between_bots(client_bot):
    client, bot, settings = client_bot
    other = client.post("/v1/bots", headers=H, json={"name": "other"}).json()["id"]
    info = up(client, bot, "a.txt", b"secret").json()
    assert client.post(f"/v1/bots/{other}/messages", headers=H, json={"text": "x", "attachments": [info["id"]]}).status_code == 400
    assert client.get(f"/v1/bots/{other}/attachments/{info['id']}", headers=H).status_code == 404
    for bad in ("2026-01-01-" + "0" * 32 + "-..%2F..%2Fx", "2026-01-01-" + "0" * 32 + "-.sh", "../uploads"):
        assert client.get(f"/v1/bots/{bot}/attachments/{bad}", headers=H).status_code in (404, 422)
    assert client.post(f"/v1/bots/{bot}/messages", headers=H, json={"text": "x", "attachments": ["../../etc/passwd"]}).status_code == 400


def test_unsent_upload_can_be_deleted_but_a_sent_one_cannot(client_bot):
    client, bot, settings = client_bot
    a = up(client, bot, "a.txt", b"1").json()["id"]
    b = up(client, bot, "b.txt", b"2").json()["id"]
    client.post(f"/v1/bots/{bot}/messages", headers=H, json={"text": "x", "attachments": [b]})
    assert client.delete(f"/v1/bots/{bot}/attachments/{a}", headers=H).status_code == 204
    assert client.delete(f"/v1/bots/{bot}/attachments/{b}", headers=H).status_code == 409


def test_prompt_names_the_file_path_but_gives_it_to_no_image_input(client_bot):
    from botoffice import workspace
    client, bot, settings = client_bot
    info = up(client, bot, "part.stl", b"solid").json()
    path = str((settings.data_dir / "bots" / bot / "uploads" / info["id"]).resolve())
    line = workspace._history_line(type("M", (), {"text": "hi", "role": "user", "sender": None, "steer_job_id": None,
                                                  "created_at": __import__("datetime").datetime(2026, 1, 1)})(), [path])
    assert "attached files" in line and path in line and "attached images" not in line


def test_uploads_are_never_made_executable_or_extracted(client_bot):
    client, bot, settings = client_bot
    info = up(client, bot, "tool.sh", b"#!/bin/sh\n").json()
    path = settings.data_dir / "bots" / bot / "uploads" / info["id"]
    assert not os.access(path, os.X_OK)


def test_steer_prompt_names_files_in_uploads_and_never_as_images(client_bot):
    from types import SimpleNamespace
    from botoffice.providers.cli import _steer_prompt
    client, bot, settings = client_bot
    img = client.post(f"/v1/bots/{bot}/attachments", headers=H, content=PNG).json()["id"]
    doc = up(client, bot, "report.pdf", b"%PDF").json()["id"]
    message = SimpleNamespace(text="look", bot_id=bot, attachments=[img, doc], sender=None, source="chat")
    prompt = _steer_prompt(message, settings.data_dir / "bots" / bot / "workspace")
    assert f"/bots/{bot}/attachments/{img}" in prompt
    assert f"/bots/{bot}/uploads/{doc}" in prompt and f"/attachments/{doc}" not in prompt
    assert "never to run" in prompt


def test_files_do_not_count_against_the_seed_image_caps(client_bot):
    """Many files (and big ones) never make rewind_seed refuse; only images count against its caps."""
    from botoffice import store as store_mod
    client, bot, settings = client_bot
    ids = [up(client, bot, f"f{i}.bin", b"x" * 1024).json()["id"] for i in range(store_mod.SEED_MAX_IMAGES + 6)]
    for start in range(0, len(ids), 6):
        client.post(f"/v1/bots/{bot}/messages", headers=H, json={"text": "files", "attachments": ids[start:start + 6]})
    store = client.app.state.store
    last = store.list_messages(bot)[-1].id
    seed = store.rewind_seed(bot, last + 1)
    assert len(seed.images) == len(ids)  # named in the seed, none refused


def test_lowering_the_limit_does_not_hide_files_already_sent(client_bot, monkeypatch):
    client, bot, settings = client_bot
    monkeypatch.setenv("BOT_OFFICE_MAX_UPLOAD_MB", "2")
    info = up(client, bot, "keep.bin", b"x" * (1024 * 1024 + 10)).json()
    monkeypatch.setenv("BOT_OFFICE_MAX_UPLOAD_MB", "1")
    assert client.get(info["url"], headers=H).status_code == 200
    assert client.get(info["url"] + "/info", headers=H).json()["size"] == 1024 * 1024 + 10


def test_unsent_uploads_are_pruned_even_for_a_bot_with_no_images(client_bot):
    client, bot, settings = client_bot
    # A sent file is indexed under attachments/ when its job starts. Keep the
    # job queued so this exercises pruning when that directory is absent.
    (settings.data_dir / "PAUSE").write_text("tests\n")
    deadline = time.monotonic() + 5
    while not client.app.state.scheduler.pause_acknowledged() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert client.app.state.scheduler.pause_acknowledged()
    old = up(client, bot, "old.bin", b"1").json()["id"]
    sent = up(client, bot, "sent.bin", b"2").json()["id"]
    client.post(f"/v1/bots/{bot}/messages", headers=H, json={"text": "x", "attachments": [sent]})
    folder = settings.data_dir / "bots" / bot / "uploads"
    assert not (settings.data_dir / "bots" / bot / "attachments").exists()  # no image folder at all
    for name in (old, sent):
        os.utime(folder / name, (1, 1))
    attachments.prune(settings.data_dir, client.app.state.store.attachment_references())
    assert not (folder / old).exists() and (folder / sent).exists()


def test_claude_is_granted_the_uploads_folder():
    import inspect
    from botoffice.providers import claude
    assert '"uploads"' in inspect.getsource(claude) and '"--add-dir"' in inspect.getsource(claude)


class ReadsUploads(FakeAdapter):
    """Stands in for a CLI that opens the file path the prompt names, as the real ones do (0.11.15 live check)."""

    def __init__(self):
        super().__init__()
        self.paths: list[str] = []

    async def run(self, job, workspace, log_path, timeout):
        import re
        from botoffice.providers.base import RunResult
        found = re.findall(r"^- (/\S+/uploads/\S+)$", (workspace / "prompt.txt").read_text(), re.M)
        self.paths += found
        text = " ".join(open(p).read().strip() for p in found) if found else "no file named"
        log_path.write_text("ran\n", encoding="utf-8")
        return RunResult("succeeded", exit_code=0, final_text=f"The file says: {text}")


def test_a_turn_can_read_an_uploaded_file_and_quotes_its_token(settings):
    """Upload through the API, send, and the CLI-side reply quotes the unique token from the named path."""
    import time
    token = "UPLOADTOKEN-8f3a91c2"
    reader = ReadsUploads()
    with TestClient(create_app(settings, {"codex": reader})) as client:
        bot = client.post("/v1/bots", headers=H, json={"name": "reader"}).json()["id"]
        info = up(client, bot, "note.txt", f"The secret code is {token}.\n".encode()).json()
        sent = client.post(f"/v1/bots/{bot}/messages", headers=H, json={"text": "quote the code in the file", "attachments": [info["id"]]})
        assert sent.status_code == 201
        end = time.monotonic() + 10
        reply = ""
        while time.monotonic() < end and token not in reply:
            time.sleep(0.05)
            reply = " ".join(m["text"] for m in client.get(f"/v1/bots/{bot}/messages", headers=H).json() if m["role"] != "user")
        assert token in reply, reply
        assert reader.paths and reader.paths[0].endswith(info["id"])


# ---- 1.1.17: far more files at once ----
import shutil  # noqa: E402
from collections import namedtuple  # noqa: E402

from botoffice.domain import MessageCreate  # noqa: E402


def test_attachment_limit_default_200_refuses_201_and_env_override(monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_MAX_ATTACHMENTS", raising=False)
    ids = [f"2026-12-10-{i:032x}-a.txt" for i in range(201)]
    assert attachments.max_attachments() == 200
    assert len(MessageCreate(text="x", attachments=ids[:200]).attachments) == 200
    with pytest.raises(ValueError):
        MessageCreate(text="x", attachments=ids)
    monkeypatch.setenv("BOT_OFFICE_MAX_ATTACHMENTS", "3")
    assert attachments.max_attachments() == 3
    with pytest.raises(ValueError):
        MessageCreate(text="x", attachments=ids[:4])
    monkeypatch.setenv("BOT_OFFICE_MAX_ATTACHMENTS", "junk")
    assert attachments.max_attachments() == 200


def test_owner_send_accepts_200_attachments_and_refuses_201(client_bot, monkeypatch):
    client, bot, settings = client_bot
    monkeypatch.delenv("BOT_OFFICE_MAX_ATTACHMENTS", raising=False)
    ids = [up(client, bot, f"f{i}.txt", b"x").json()["id"] for i in range(201)]
    too_many = client.post(f"/v1/bots/{bot}/messages", headers=H, json={"text": "all", "attachments": ids})
    assert too_many.status_code == 422
    sent = client.post(f"/v1/bots/{bot}/messages", headers=H, json={"text": "all", "attachments": ids[:200]})
    assert sent.status_code == 201 and len(sent.json()["message"]["attachments"]) == 200


def test_settings_serve_the_limit(client_bot, monkeypatch):
    client, bot, settings = client_bot
    monkeypatch.setenv("BOT_OFFICE_MAX_ATTACHMENTS", "42")
    assert client.get("/v1/settings", headers=H).json()["max_attachments"] == 42


def test_relative_path_names_never_traverse():
    assert attachments.safe_relpath("a/b", "c.txt") == "a__b__c.txt"
    assert attachments.safe_relpath("../../etc", "passwd") == "etc__passwd"
    assert attachments.safe_relpath("/abs\\win/..", "x.csv") == "abs__win__x.csv"
    assert attachments.safe_relpath("", "../../x.txt") == "x.txt"
    long = attachments.safe_relpath("d" * 80 + "/" + "e" * 80, "file.txt")
    assert len(long) <= 100 and long.endswith("file.txt") and "/" not in long
    assert attachments.FILE_ID_RE.fullmatch("2026-12-10-" + "a" * 32 + "-" + long)


def test_upload_keeps_the_subfolder_in_the_stored_name(client_bot):
    client, bot, settings = client_bot
    response = client.post(f"/v1/bots/{bot}/attachments", params={"name": "m.csv", "path": "run1/../sub"},
                           headers=H, content=b"a,b\n")
    assert response.status_code == 201 and response.json()["name"] == "run1__sub__m.csv"


def test_junk_names():
    assert attachments.is_junk(".DS_Store") and attachments.is_junk("x/Thumbs.db") and attachments.is_junk("desktop.ini")
    assert not attachments.is_junk("notes.txt")


def test_disk_guard_refuses_when_free_space_would_drop_below_3gb(client_bot, monkeypatch):
    client, bot, settings = client_bot
    monkeypatch.setenv("BOT_OFFICE_MIN_FREE_GB", "3")  # the suite runs with no floor (conftest); this test is about it
    usage = namedtuple("usage", "total used free")
    gb = 1024 ** 3
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(100 * gb, 98 * gb, 2 * gb))
    response = up(client, bot, "a.txt", b"hello")
    assert response.status_code == 507 and "nearly full" in response.json()["detail"]
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(100 * gb, 90 * gb, 10 * gb))
    assert up(client, bot, "a.txt", b"hello").status_code == 201
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(100 * gb, 90 * gb, 3 * gb + 500))
    assert attachments.disk_too_full(settings.data_dir, 100) is False   # 3 GB + 400 left: still above the floor
    assert attachments.disk_too_full(settings.data_dir, 1000) is True


def test_owner_rate_limit_is_600_a_minute_and_configurable(client_bot, monkeypatch):
    client, bot, settings = client_bot
    monkeypatch.setenv("BOT_OFFICE_UPLOADS_PER_MINUTE", "2")
    assert up(client, bot, "1.txt", b"1").status_code == 201
    assert up(client, bot, "2.txt", b"2").status_code == 201
    assert up(client, bot, "3.txt", b"3").status_code == 429
    monkeypatch.delenv("BOT_OFFICE_UPLOADS_PER_MINUTE")
    # the old limit was 30 a minute: a 31st upload now still passes
    for i in range(31):
        assert up(client, bot, f"f{i}.txt", b"x").status_code == 201


def test_busy_upload_slots_are_waited_for_not_refused(settings):
    """Four uploads hold every slot (their bodies are still arriving); a fifth must wait, not get an instant 429."""
    import asyncio
    import httpx

    async def scenario():
        app = create_app(settings, {"codex": FakeAdapter()})
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                bot = (await client.post("/v1/bots", headers=H, json={"name": "slots"})).json()["id"]
                url = f"/v1/bots/{bot}/attachments"
                started, ready, release = 0, asyncio.Event(), asyncio.Event()

                async def held():
                    nonlocal started
                    started += 1
                    if started == 4:
                        ready.set()
                    await release.wait()
                    yield b"held"

                tasks = [asyncio.create_task(client.post(url, params={"name": f"h{i}.txt"}, headers=H, content=held()))
                         for i in range(4)]
                await asyncio.wait_for(ready.wait(), 5)
                waiter = asyncio.create_task(client.post(url, params={"name": "w.txt"}, headers=H, content=b"waits"))
                await asyncio.sleep(0.5)
                assert not waiter.done()  # waiting for a slot: neither stored nor refused
                release.set()
                results = await asyncio.gather(*tasks, waiter)
                assert [r.status_code for r in results] == [201] * 5
    asyncio.run(scenario())


def test_manifest_for_more_than_20_files(tmp_path):
    from botoffice import workspace
    paths = []
    folder = tmp_path / "uploads"
    folder.mkdir()
    for i in range(25):
        f = folder / f"2026-12-10-{i:032x}-f{i}.txt"
        f.write_text("x" * i)
        paths.append(str(f))
    job_workspace = tmp_path / "data" / "workspaces" / "job1"   # where the bot works
    manifest = workspace.attachment_manifest(job_workspace, paths)
    assert manifest == str(job_workspace / "ATTACHMENTS.tsv")
    lines = open(manifest).read().splitlines()
    assert len(lines) == 26 and lines[0].startswith("#")
    name, size, where = lines[6].split("\t")
    assert name == "f5.txt" and size == "5" and where == paths[5]
    assert workspace.MANIFEST_OVER == 20 and workspace.MANIFEST_NAMES == 10


# ---- 1.1.17 fix round ----
def test_images_past_ten_go_to_the_manifest_not_the_engine(client_bot):
    """A turn with 12 images and 25 files: only 10 images reach the provider; the other 2 are in the manifest,
    which is written in the job's own workspace (not under the controller-only directory)."""
    from botoffice import workspace as ws
    from botoffice.memory import Memory
    from botoffice.providers.codex import CodexAdapter
    from botoffice.store import JobStore
    client, bot, settings = client_bot
    ids = [client.post(f"/v1/bots/{bot}/attachments", headers=H, content=PNG).json()["id"] for _ in range(12)]
    ids += [up(client, bot, f"f{i}.txt", b"x" * i or b"x").json()["id"] for i in range(25)]
    posted = client.post(f"/v1/bots/{bot}/messages", headers=H, json={"text": "all", "attachments": ids}).json()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    job = store.get(posted["job"]["id"])
    work = settings.data_dir / "workspaces" / str(job.id)
    work.mkdir(parents=True, exist_ok=True)
    prompt, _, _ = ws.prepare_bot_workspace(store, Memory(settings.data_dir), store.get_bot(bot), job, work)
    assert ws.MAX_PROVIDER_IMAGES == 10 and len(job.attachment_paths) == 10
    args = CodexAdapter()._exec_args(work, job)
    assert len([a for a in args if a.startswith("--image=")]) == 10
    assert prompt.count("Attached images:") == 1
    rows = (work / "ATTACHMENTS.tsv").read_text().splitlines()
    assert len(rows) == 1 + 25 + 2 and f"{work}/ATTACHMENTS.tsv" in prompt
    listed = {r.split("\t")[2] for r in rows[1:]}
    assert not listed & set(job.attachment_paths) and len(listed) == 27   # the 2 extra images are named, not sent


def test_history_lines_collapse_images_past_ten_like_files():
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from botoffice import workspace as ws
    message = SimpleNamespace(text="look", role="user", created_at=datetime(2026, 12, 10, tzinfo=UTC), steer_job_id=None,
                              sender=None)
    images = [f"/d/bots/b/attachments/2026-12-10-{i:032x}.png" for i in range(40)]
    line = ws._history_line(message, images)
    shown = line.split("(attached images: ")[1].split(")")[0].split(", ")
    assert shown == images[:10]
    assert "(30 attached files" in line and "/d/bots/b/attachments" in line
    few = ws._history_line(message, images[:10])
    assert "attached files" not in few and few.count(".png") == 10


def test_the_guard_covers_bot_written_attachments(client_bot, monkeypatch):
    """save and save_file themselves refuse on a full disk, so a bot's reply files are covered too."""
    client, bot, settings = client_bot
    monkeypatch.setenv("BOT_OFFICE_MIN_FREE_GB", "3")
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(100, 100, 1024 ** 3))
    with pytest.raises(attachments.DiskFull):
        attachments.save_file(settings.data_dir, bot, b"data", "a.txt", {})
    with pytest.raises(attachments.DiskFull):
        attachments.save(settings.data_dir, bot, PNG, "image/png", {})
    assert issubclass(attachments.DiskFull, OverflowError)
    folder = settings.data_dir / "bots" / bot / "uploads"
    assert not folder.exists() or not list(folder.iterdir())


def test_concurrent_uploads_reserve_the_disk_space(settings, monkeypatch):
    monkeypatch.setenv("BOT_OFFICE_MIN_FREE_GB", "3")
    monkeypatch.setattr(attachments, "_reserved", 0)
    usage = namedtuple("usage", "total used free")
    gb = 1024 ** 3
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(100 * gb, 0, 3 * gb + 100))
    assert attachments.reserve_disk(settings.data_dir, 60) is True
    assert attachments.reserve_disk(settings.data_dir, 60) is False   # each fits alone, not together
    attachments.release_disk(60)
    assert attachments.reserve_disk(settings.data_dir, 60) is True
    attachments.release_disk(60)
    assert attachments._reserved == 0


def test_drop_lands_on_the_bot_it_was_dropped_on_and_folder_walk_reports():
    from pathlib import Path
    page = (Path(__file__).parent.parent / "src" / "botoffice" / "static" / "bot-office.html").read_text()
    assert "async function addImages(files, forBot)" in page and "forBot !== bot.id" in page
    assert "const botId = currentBot()?.id;" in page and "addImages(files, botId)" in page   # taken at drop time
    assert "Reading folder… " in page and "out.truncated = true" in page   # progress, and it stops at the limit


def test_retry_failed_and_remove_failed_actions():
    from pathlib import Path
    page = (Path(__file__).parent.parent / "src" / "botoffice" / "static" / "bot-office.html").read_text()
    assert '"Retry failed"' in page and '"Remove failed"' in page and "function retryFailed()" in page
    assert "Nothing to send: every attachment failed" in page   # no silent Send
    assert "!pendingImages.some((item) => !item.error)" in page   # failed chips do not block a slash command


def test_flattened_folder_names_stay_unique():
    a = attachments.safe_relpath("a b", "x.csv")
    b = attachments.safe_relpath("a_b", "x.csv")
    assert a != b and b == "a_b__x.csv" and a.endswith("a_b__x.csv")
    deep1 = attachments.safe_relpath("p" * 90 + "/one", "f.txt")
    deep2 = attachments.safe_relpath("q" * 90 + "/one", "f.txt")
    assert deep1 != deep2 and len(deep1) <= 100 and len(deep2) <= 100
    for name in (a, b, deep1, deep2):
        assert attachments.FILE_ID_RE.fullmatch("2026-12-10-" + "a" * 32 + "-" + name)
    assert attachments.safe_relpath("run1/../sub", "m.csv") == "run1__sub__m.csv"   # a plain path is unchanged
    assert attachments.safe_relpath("../../etc", "passwd") == "etc__passwd"


def test_a_send_sniffs_only_the_first_bytes_of_an_image(client_bot, monkeypatch):
    client, bot, settings = client_bot
    image = client.post(f"/v1/bots/{bot}/attachments", headers=H, content=PNG).json()["id"]
    monkeypatch.setattr(attachments, "read", lambda *a, **k: pytest.fail("the whole image was read"))
    assert client.post(f"/v1/bots/{bot}/messages", headers=H, json={"text": "see", "attachments": [image]}).status_code == 201
    assert attachments.read_head(settings.data_dir, bot, image, 4) == PNG[:4]


def test_prune_runs_at_most_once_a_minute_and_never_without_the_reference_set(settings):
    data = settings.data_dir
    (data / "bots").mkdir(parents=True)
    attachments._prune_at.pop(str(data), None)
    assert attachments.prune_due(data)
    attachments.prune_if_due(data, None)          # no reference set: nothing pruned, and the clock is not reset
    assert attachments.prune_due(data)
    attachments.prune_if_due(data, {})
    assert not attachments.prune_due(data)


def test_non_owner_identity_keeps_the_old_30_a_minute(monkeypatch):
    from types import SimpleNamespace
    from botoffice import api as api_mod, remote_access
    monkeypatch.delenv("BOT_OFFICE_UPLOADS_PER_MINUTE", raising=False)
    assert api_mod.upload_rate_limit() == 600
    token = remote_access.current_remote_identity.set(SimpleNamespace(role="client"))
    try:
        assert api_mod.upload_rate_limit() == 30 == api_mod.NON_OWNER_UPLOADS_PER_MINUTE
        monkeypatch.setenv("BOT_OFFICE_UPLOADS_PER_MINUTE", "5000")
        assert api_mod.upload_rate_limit() == 30   # the owner's setting does not raise it
    finally:
        remote_access.current_remote_identity.reset(token)
    token = remote_access.current_remote_identity.set(SimpleNamespace(role=remote_access.ROLE_OWNER))
    try:
        assert api_mod.upload_rate_limit() == 5000
    finally:
        remote_access.current_remote_identity.reset(token)


def test_shipped_free_disk_floor_is_three_gb(monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_MIN_FREE_GB", raising=False)
    assert attachments.min_free_bytes() == 3 * 1024 ** 3


def test_manifest_is_written_without_following_a_planted_link(tmp_path):
    from botoffice.workspace import attachment_manifest
    target = tmp_path / "victim.txt"
    target.write_text("keep")
    work = tmp_path / "ws"
    work.mkdir()
    (work / "ATTACHMENTS.tsv").symlink_to(target)
    path = attachment_manifest(work, [str(tmp_path / "a.csv")])
    assert path and target.read_text() == "keep" and not (work / "ATTACHMENTS.tsv").is_symlink()


def test_reservation_is_synchronous_so_a_cancel_cannot_leak_it():
    from pathlib import Path
    api = (Path(__file__).parent.parent / "src" / "botoffice" / "api.py").read_text()
    assert "to_thread(attachments.reserve_disk" not in api and "to_thread(attachments.release_disk" not in api


def test_reservation_released_after_refused_uploads(client_bot, monkeypatch):
    client, bot, settings = client_bot
    monkeypatch.setattr(attachments, "_reserved", 0)
    assert client.post(f"/v1/bots/{bot}/attachments", headers=H, content=b"not an image").status_code == 415
    assert up(client, bot, "empty.txt", b"").status_code == 400
    assert attachments._reserved == 0


def test_steer_of_40_images_is_collapsed_and_restart_prompt_stays_small(client_bot):
    from types import SimpleNamespace
    from botoffice.providers.cli import RESTART_PROMPT_LIMIT, _restart_suffix, _steer_prompt
    client, bot, settings = client_bot
    ids = [client.post(f"/v1/bots/{bot}/attachments", headers=H, content=PNG + bytes([i])).json()["id"] for i in range(40)]
    message = SimpleNamespace(text="look", bot_id=bot, attachments=ids, sender=None, source="chat")
    work = settings.data_dir / "bots" / bot / "workspace"
    prompt = _steer_prompt(message, work)
    assert prompt.count("/attachments/") == 10 and "30 attached files" in prompt
    big = SimpleNamespace(text="x" * 300_000, bot_id=bot, attachments=ids, sender=None, source="chat")
    base = "b" * 50_000
    assert len((base + _restart_suffix(["step"], [big], work, base)).encode()) <= RESTART_PROMPT_LIMIT

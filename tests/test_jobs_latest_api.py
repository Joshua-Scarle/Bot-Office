"""GET /v1/jobs/latest (each bot's newest job, for the Sheets bridge's Bots tab) and the optional
?limit/?bot_id/?since filters on GET /v1/jobs. Dec 3: the unpaged /v1/jobs grew past the bridge's 8 MB read cap."""
import json
import time
import uuid
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_remote_access import CONFIG, HOST, KEY, KEY_CONFIG, Fetcher, jwk, service_claims, sign

from botoffice import remote_access as ra
from botoffice.api import create_app
from botoffice.providers.fake import FakeAdapter

H = {"Authorization": "Bearer test-token"}
T0 = datetime(2026, 12, 1, tzinfo=UTC)
HIDDEN = ("prompt", "reply_text", "draft_text")


def _client(settings):
    client = TestClient(create_app(settings, {"codex": FakeAdapter(enabled=False)}))
    client.__enter__()
    return client, client.app.state.store


def _job(store, bot, minutes, *, job_id=None, status="succeeded", outcome="done", prompt="secret prompt"):
    job_id = job_id or str(uuid.uuid4())
    with closing(store._connect()) as db, db:
        db.execute("INSERT INTO jobs (id,prompt,status,provider,created_at,finished_at,bot_id,source,outcome,"
                   "reply_text,draft_text) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (job_id, prompt, status, "codex", (T0 + timedelta(minutes=minutes)).isoformat(),
                    (T0 + timedelta(minutes=minutes, seconds=30)).isoformat(), str(bot.id) if bot else None,
                    "chat", outcome, "secret reply", "secret draft"))
    return job_id


@pytest.fixture
def desk(settings):
    client, store = _client(settings)
    try:
        yield client, store
    finally:
        client.__exit__(None, None, None)


def test_latest_is_newest_job_per_bot(desk):
    client, store = desk
    a, b, c = (store.create_bot(name, "", "codex", None) for name in ("A", "B", "C"))
    _job(store, a, 1)
    _job(store, a, 5, outcome="not_done: tests fail")
    a_new = _job(store, a, 9, status="queued", outcome=None)  # newest by created_at, though not finished
    _job(store, b, 2)
    # same created_at: the higher id wins, like store.latest_jobs and the jobs_bot_latest index
    b_low = _job(store, b, 7, job_id="00000000-0000-0000-0000-00000000000b")
    b_high = _job(store, b, 7, job_id="ffffffff-0000-0000-0000-00000000000b", outcome="blocked: no key")
    _job(store, None, 30)  # a job with no bot is never listed

    response = client.get("/v1/jobs/latest", headers=H)
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list)
    by_bot = {item["bot_id"]: item for item in body}
    assert set(by_bot) == {str(a.id), str(b.id)}  # C has no job: absent
    assert str(c.id) not in by_bot
    assert by_bot[str(a.id)]["id"] == a_new and by_bot[str(a.id)]["status"] == "queued"
    assert by_bot[str(b.id)]["id"] == b_high != b_low
    assert by_bot[str(b.id)]["outcome"] == "blocked: no key"
    assert by_bot[str(b.id)]["finished_at"].startswith("2026-12-01T00:07:30")
    for item in body:
        for field in HIDDEN:
            assert field not in item
    assert "secret" not in response.text


def test_latest_route_is_not_taken_for_a_job_id(desk):
    client, _ = desk
    # /v1/jobs/{job_id} (a UUID) must not swallow "latest" (that would be a 422)
    assert client.get("/v1/jobs/latest", headers=H).json() == []


def test_latest_auth_matches_jobs(desk):
    client, _ = desk
    for path in ("/v1/jobs", "/v1/jobs/latest"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get(path, headers={"Authorization": "Basic dGVzdC10b2tlbg=="}).status_code == 401
        assert client.get(path, headers=H).status_code == 200


def test_latest_is_on_the_remote_client_allowlist_like_jobs():
    for path in ("/v1/jobs", "/v1/jobs/latest"):
        assert ra.route_allowed("GET", path)
    assert not ra.route_allowed("POST", "/v1/jobs/latest")
    assert not ra.route_allowed("DELETE", "/v1/jobs/latest")
    assert not ra.route_allowed("GET", "/v1/jobs/latest/x")


@pytest.fixture
def remote(settings, tmp_path, monkeypatch):
    monkeypatch.setenv(ra.CONFIG_ENV, str(tmp_path / "remote_access.json"))
    (tmp_path / "remote_access.json").write_text(json.dumps(dict(CONFIG, shared_keys=KEY_CONFIG["shared_keys"])))
    monkeypatch.setattr(ra, "default_fetcher", Fetcher(keys=[jwk("k1")]))
    with TestClient(create_app(settings, {"codex": FakeAdapter(enabled=False)})) as client:
        store = client.app.state.store
        bot = store.create_bot("R", "", "codex", None)
        _job(store, bot, 1)
        yield client


def test_remote_client_reads_latest_like_jobs(remote):
    t = time.time()
    service = {"host": HOST, "cf-access-jwt-assertion": sign(service_claims(exp=t + 600, iat=t - 5))}
    shared_key = {"host": HOST, "cf-ray": "1", "x-bot-office-key": KEY}
    for headers in (service, shared_key):
        jobs = remote.get("/v1/jobs", headers=headers)
        latest = remote.get("/v1/jobs/latest", headers=headers)
        assert jobs.status_code == latest.status_code == 200
        assert len(latest.json()) == 1 and "prompt" not in latest.json()[0]
    for path in ("/v1/jobs", "/v1/jobs/latest"):
        assert remote.get(path, headers={"host": HOST}).status_code == 403
        assert remote.get(path, headers=dict(shared_key, **{"x-bot-office-key": KEY + "z"})).status_code == 403


def test_latest_size_follows_bots_not_jobs(desk):
    client, store = desk
    bots = [store.create_bot(f"P{i}", "", "codex", None) for i in range(4)]
    for bot in bots:
        _job(store, bot, 0)
    small = len(client.get("/v1/jobs/latest", headers=H).content)
    rows = [(str(uuid.uuid4()), "x" * 200, "succeeded", "codex", (T0 + timedelta(seconds=i + 1)).isoformat(),
             str(bots[i % 4].id), "chat") for i in range(20_000)]
    with closing(store._connect()) as db, db:
        db.executemany("INSERT INTO jobs (id,prompt,status,provider,created_at,bot_id,source) VALUES (?,?,?,?,?,?,?)",
                       rows)
    big = client.get("/v1/jobs/latest", headers=H)
    assert len(big.json()) == 4
    assert len(big.content) < small * 1.5  # four jobs either way, not 20,004
    assert len(big.content) < 10_000


# ---------------------------------------------------------------- GET /v1/jobs filters


def _ids(response):
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()]


def test_jobs_without_params_is_unchanged(desk):
    client, store = desk
    a, b = (store.create_bot(name, "", "codex", None) for name in ("A", "B"))
    ids = [_job(store, a if i % 2 else b, i) for i in range(6)] + [_job(store, None, 99)]
    body = client.get("/v1/jobs", headers=H).json()
    assert [item["id"] for item in body] == ids  # every job, oldest first, bot-less ones included
    expected = [job.model_dump(mode="json", exclude={"reply_text", "draft_text"}) for job in store.list()]
    assert body == expected
    assert all(item["prompt"] == "secret prompt" for item in body)  # unchanged: the prompt is still there
    assert all("reply_text" not in item and "draft_text" not in item for item in body)


def test_jobs_filters(desk):
    client, store = desk
    a, b = (store.create_bot(name, "", "codex", None) for name in ("A", "B"))
    a_ids = [_job(store, a, i * 10) for i in range(5)]  # minutes 0, 10, 20, 30, 40
    b_ids = [_job(store, b, i * 10 + 5) for i in range(5)]  # minutes 5, 15, ...
    every = _ids(client.get("/v1/jobs", headers=H))
    assert len(every) == 10

    assert _ids(client.get("/v1/jobs", headers=H, params={"limit": 3})) == every[-3:]  # newest 3, oldest first
    assert _ids(client.get("/v1/jobs", headers=H, params={"limit": 100})) == every
    assert _ids(client.get("/v1/jobs", headers=H, params={"bot_id": str(a.id)})) == a_ids
    assert _ids(client.get("/v1/jobs", headers=H, params={"bot_id": str(b.id), "limit": 2})) == b_ids[-2:]
    assert _ids(client.get("/v1/jobs", headers=H, params={"bot_id": str(uuid.uuid4())})) == []

    since = (T0 + timedelta(minutes=20)).isoformat()  # inclusive
    assert _ids(client.get("/v1/jobs", headers=H, params={"since": since})) == every[4:]
    assert _ids(client.get("/v1/jobs", headers=H, params={"since": "2026-12-01T00:20:00Z"})) == every[4:]
    # another offset is the same instant
    assert _ids(client.get("/v1/jobs", headers=H, params={"since": "2026-11-30T19:20:00-05:00"})) == every[4:]
    assert _ids(client.get("/v1/jobs", headers=H, params={"since": since, "bot_id": str(a.id)})) == a_ids[2:]
    assert _ids(client.get("/v1/jobs", headers=H,
                           params={"since": since, "bot_id": str(a.id), "limit": 1})) == a_ids[-1:]
    body = client.get("/v1/jobs", headers=H, params={"limit": 1}).json()
    assert "reply_text" not in body[0] and "draft_text" not in body[0]


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": -1}, {"limit": "x"}, {"limit": 10_001},
                                    {"bot_id": "not-a-uuid"}, {"since": "yesterday"}])
def test_jobs_bad_filters_are_422(desk, params):
    client, _ = desk
    assert client.get("/v1/jobs", headers=H, params=params).status_code == 422


def test_jobs_filters_still_need_auth(desk):
    client, _ = desk
    assert client.get("/v1/jobs", params={"limit": 200}).status_code == 401

"""1.0.2: a slow login-status probe under load retries instead of failing the job.

Dec 1 2026: at load ~17 on 6 cores `claude auth status` did not answer within the probe's 15 s, the
status read "error" and jobs failed for good. A recent "ok" is now reused, an unanswered probe is
asked once more with a longer timeout, and a job whose probe still gets no answer is re-queued
quietly (provider-error backoff) until the retry limit, which ends with a clear failure."""

import asyncio
import os
import sys
import textwrap
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from botoffice import failures, needs_you, priority
from botoffice.config import Settings
from botoffice.domain import Job, JobStatus, Slot
from botoffice.providers import cli
from botoffice.providers.claude import ClaudeAdapter
from botoffice.scheduler import Scheduler
from botoffice.store import JobStore

LOGGED_IN = b'{"loggedIn": true, "authMethod": "claude.ai"}'
LOGGED_OUT = b'{"loggedIn": false}'


def _job(**extra):
    base = dict(id=uuid4(), prompt="p", resume_prompt="p", status=JobStatus.RUNNING,
                created_at=datetime.now(UTC), bot_id=uuid4())
    base.update(extra)
    return Job(**base)


class Probe:
    """Stands in for the status command: each call takes the next scripted answer (the last repeats);
    None is "no answer" (timed out / could not run)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[dict] = []

    async def __call__(self, args, timeout=15, cwd=None, job_priority=True):
        self.calls.append({"args": args, "timeout": timeout, "job_priority": job_priority})
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return None if answer is None else (0, answer, b"")


def _adapter(probe: Probe, runs: list | None = None, run_code: int = 0, run_stderr: bytes = b""):
    adapter = ClaudeAdapter(executable="claude")
    adapter.capture_bytes = probe

    async def fake_exec(args, workspace, timeout, job, parser=None):
        if runs is not None:
            runs.append(job.id)
        if run_code == 0:
            parser.final_text = "done"
            (workspace / "reply.txt").write_text("done")
        return run_code, b"", run_stderr

    adapter._exec = fake_exec
    return adapter


def _run(adapter, tmp_path, job=None, timeout=60):
    ws = tmp_path / "data" / "workspaces" / "j"
    ws.mkdir(parents=True, exist_ok=True)
    return asyncio.run(adapter.run(job or _job(), ws, tmp_path / "j.log", timeout))


def test_cached_ok_skips_the_probe(tmp_path):
    probe, runs = Probe(LOGGED_IN), []
    adapter = _adapter(probe, runs)
    assert _run(adapter, tmp_path).status == "succeeded"
    assert _run(adapter, tmp_path).status == "succeeded"
    assert _run(adapter, tmp_path).status == "succeeded"
    assert len(probe.calls) == 1 and len(runs) == 3  # one probe for three jobs
    # once the remembered "ok" is older than LOGIN_OK_SECONDS the next job asks again
    adapter._login_ok_at = time.monotonic() - cli.LOGIN_OK_SECONDS - 1
    assert _run(adapter, tmp_path).status == "succeeded"
    assert len(probe.calls) == 2


def test_timed_out_probe_is_asked_again_with_a_longer_timeout(tmp_path):
    probe, runs = Probe(None, LOGGED_IN), []
    adapter = _adapter(probe, runs)
    result = _run(adapter, tmp_path)
    assert result.status == "succeeded" and len(runs) == 1
    assert [c["timeout"] for c in probe.calls] == [cli.LOGIN_PROBE_TIMEOUT, cli.LOGIN_RETRY_TIMEOUT]
    assert adapter._login_cached()


def test_retry_stays_inside_the_job_deadline(tmp_path):
    probe = Probe(None)
    _run(_adapter(probe), tmp_path, timeout=5)
    assert len(probe.calls) == 2 and all(c["timeout"] <= 5 for c in probe.calls)


def test_unanswered_probe_is_a_quiet_retryable_provider_error(tmp_path):
    probe, runs = Probe(None), []
    result = _run(_adapter(probe, runs), tmp_path)
    assert runs == [] and len(probe.calls) == 2
    assert result.status == "failed" and result.failure_kind == failures.PROVIDER_ERROR
    assert result.quiet_retry is True
    assert "login status could not be read" in result.error


def test_needs_login_is_unchanged_and_resets_the_cache(tmp_path):
    probe, runs = Probe(LOGGED_IN, LOGGED_OUT), []
    adapter = _adapter(probe, runs)
    assert _run(adapter, tmp_path).status == "succeeded" and adapter._login_cached()
    # e.g. the providers panel asks (login_status always probes) and the account is signed out now
    assert asyncio.run(adapter.login_status()) == "needs_login"
    assert not adapter._login_cached()
    result = _run(adapter, tmp_path)
    assert result.status == "needs_login" and result.error == "Claude login required"
    assert len(runs) == 1 and len(probe.calls) == 3  # asked again, not served from the cache, never retried


def test_needs_login_from_the_probe_is_never_retried(tmp_path):
    probe = Probe(LOGGED_OUT)
    result = _run(_adapter(probe), tmp_path)
    assert result.status == "needs_login" and len(probe.calls) == 1 and not result.quiet_retry


def test_auth_failure_from_a_run_resets_the_cache(tmp_path):
    probe = Probe(LOGGED_IN)
    adapter = _adapter(probe, run_code=1, run_stderr=b"Error: invalid api key")
    result = _run(adapter, tmp_path)
    assert result.failure_kind == failures.AUTH
    assert not adapter._login_cached()
    _run(adapter, tmp_path)
    assert len(probe.calls) == 2


def test_an_answer_that_is_neither_ok_nor_needs_login_still_fails_at_once(tmp_path):
    probe = Probe(b"???")
    result = _run(_adapter(probe), tmp_path)
    assert result.status == "failed" and result.failure_kind is None and len(probe.calls) == 1
    assert result.error == "Claude login status: error"


def test_probe_runs_at_controller_priority_other_short_commands_at_job_nice(monkeypatch, tmp_path):
    monkeypatch.setenv(priority.ENV, "4")
    script = tmp_path / "claude"
    script.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import os
        print("logged in nice=%d" % os.getpriority(os.PRIO_PROCESS, 0))
    """))
    script.chmod(0o755)
    own = os.getpriority(os.PRIO_PROCESS, 0)
    adapter = ClaudeAdapter(executable=str(script))
    got = asyncio.run(adapter._capture(adapter.status_args, timeout=30, job_priority=False))
    assert got is not None and f"nice={own}" in got[1]
    seen = []
    real = adapter.capture_bytes

    async def spy(args, timeout=15, cwd=None, job_priority=True):
        seen.append(job_priority)
        return await real(args, timeout=timeout, cwd=cwd, job_priority=job_priority)

    adapter.capture_bytes = spy
    assert asyncio.run(adapter.login_status()) == "ok" and seen == [False]
    other = asyncio.run(real(("models",), timeout=30))
    assert other is not None and f"nice={min(19, own + 4)}".encode() in other[1]


# --- through the scheduler: re-queue, no chat line, no Needs-you, retry limit ---

def _scheduler(settings, adapter):
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    scheduler = Scheduler(store, settings, {"claude": adapter})
    bot = store.create_bot("Ada", "", "claude", "testing")
    return store, scheduler, bot


def _run_next(store, scheduler):
    claimed = store.claim(Slot.DESKTOP_1, {"claude"})
    assert claimed is not None
    asyncio.run(scheduler._execute(Slot.DESKTOP_1, claimed))


def _make_due(store, job_id):
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET not_before=? WHERE id=?",
                   ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), str(job_id)))


def _system_lines(store, bot):
    return [m.text for m in store.list_messages(bot.id) if m.role == "system"]


def _items_for(store, job_id):
    return [i for i in needs_you.needs_you(store) if i.get("job_id") == str(job_id)]


def test_timed_out_probe_requeues_the_job_as_transient_not_failed(settings):
    probe, runs = Probe(None, None, LOGGED_IN), []
    store, scheduler, bot = _scheduler(settings, _adapter(probe, runs))
    _, job = scheduler.turns.post_message(bot, "do it")
    _run_next(store, scheduler)
    queued = store.get(job.id)
    assert queued.status == JobStatus.QUEUED and queued.probe_attempts == 1 and queued.attempts == 0
    assert queued.failure_kind == failures.PROVIDER_ERROR
    assert timedelta(minutes=1, seconds=50) < queued.not_before - datetime.now(UTC) <= timedelta(minutes=2)
    assert len(probe.calls) == 2  # asked once more (both capped by the short test job deadline)
    assert all(c["timeout"] <= settings.job_timeout and c["job_priority"] is False for c in probe.calls)
    assert _system_lines(store, bot) == []          # no failure line in the chat
    assert _items_for(store, job.id) == []          # no Needs-you item
    assert runs == []
    # the retry finds the CLI answering again and the job runs normally
    _make_due(store, job.id)
    _run_next(store, scheduler)
    done = store.get(job.id)
    assert done.status == JobStatus.SUCCEEDED and runs == [job.id]
    assert not any("Job failed" in line for line in _system_lines(store, bot))


def test_repeated_unanswered_probes_stop_at_the_retry_limit_with_a_clear_failure(settings):
    probe, runs = Probe(None), []
    store, scheduler, bot = _scheduler(settings, _adapter(probe, runs))
    _, job = scheduler.turns.post_message(bot, "do it")
    for _ in range(len(failures.LOGIN_PROBE_DELAYS)):
        _run_next(store, scheduler)
        assert store.get(job.id).status == JobStatus.QUEUED
        assert _system_lines(store, bot) == [] and _items_for(store, job.id) == []
        _make_due(store, job.id)
    _run_next(store, scheduler)
    final = store.get(job.id)
    assert final.status == JobStatus.FAILED and final.failure_kind == failures.PROVIDER_ERROR
    assert final.probe_attempts == len(failures.LOGIN_PROBE_DELAYS) and final.attempts == 0 and runs == []
    attempts = len(failures.LOGIN_PROBE_DELAYS) + 1
    assert f"gave up after {attempts} attempts" in final.error
    assert "not reported as signed out" in final.error
    lines = _system_lines(store, bot)
    assert len(lines) == 1  # only the final failure is posted
    assert lines[0].startswith("Job failed (provider error): Claude login status could not be read")
    assert "Will retry" not in lines[0]


# --- 1.0.2 review fixes ---

def _probe_rows(store, job_id=None):
    with closing(store._connect()) as db:
        return db.execute("SELECT kind, automatic FROM job_attempts" + (" WHERE job_id=?" if job_id else ""),
                          (str(job_id),) if job_id else ()).fetchall()


def _fill_attempts(store, count, kind):
    stamp = datetime.now(UTC).isoformat()
    with closing(store._connect()) as db:
        for _ in range(count):
            db.execute("INSERT INTO job_attempts (job_id,attempt,kind,finished_at,automatic) VALUES (?,0,?,?,1)",
                       (str(uuid4()), kind, stamp))
        db.commit()


def test_probe_requeues_ignore_an_exhausted_shared_hourly_retry_cap(settings):
    settings = Settings(data_dir=settings.data_dir, token="t", job_timeout=settings.job_timeout, max_retries_per_hour=1)
    probe, runs = Probe(None, None, LOGGED_IN), []
    store, scheduler, bot = _scheduler(settings, _adapter(probe, runs))
    _fill_attempts(store, 1, failures.PROVIDER_ERROR)  # the shared budget is used up
    _, job = scheduler.turns.post_message(bot, "do it")
    _run_next(store, scheduler)
    queued = store.get(job.id)
    assert queued.status == JobStatus.QUEUED and queued.probe_attempts == 1 and queued.attempts == 0
    assert _system_lines(store, bot) == [] and _items_for(store, job.id) == []
    assert [tuple(r) for r in _probe_rows(store, job.id)] == [(failures.LOGIN_PROBE, 1)]
    # and the probe re-queue did not use the shared budget: a usage-limit park elsewhere is not blocked
    # by it (the only shared-cap row is the one filled above)
    with closing(store._connect()) as db:
        shared = db.execute("SELECT COUNT(*) FROM job_attempts WHERE automatic=1 AND kind!=?",
                            (failures.LOGIN_PROBE,)).fetchone()[0]
    assert shared == 1
    _make_due(store, job.id)
    _run_next(store, scheduler)
    assert store.get(job.id).status == JobStatus.SUCCEEDED and runs == [job.id]


def test_probe_cap_blocked_requeue_fails_with_the_last_attempt_wording(settings):
    probe = Probe(None)
    store, scheduler, bot = _scheduler(settings, _adapter(probe))
    _fill_attempts(store, failures.LOGIN_PROBE_MAX_PER_HOUR, failures.LOGIN_PROBE)
    _, job = scheduler.turns.post_message(bot, "do it")
    _run_next(store, scheduler)
    final = store.get(job.id)
    assert final.status == JobStatus.FAILED and final.probe_attempts == 0
    assert "gave up after 1 attempt of this job" in final.error and "not reported as signed out" in final.error
    assert f"limit of {failures.LOGIN_PROBE_MAX_PER_HOUR} login-status re-queues per hour" in final.error
    assert len(_system_lines(store, bot)) == 1


def test_a_job_requeued_for_the_probe_still_parks_on_a_later_usage_limit(settings):
    answers = [None, None] * len(failures.LOGIN_PROBE_DELAYS) + [LOGGED_IN]
    probe, runs = Probe(*answers), []
    adapter = _adapter(probe, runs, run_code=1, run_stderr=b"Error: usage limit reached")
    store, scheduler, bot = _scheduler(settings, adapter)
    _, job = scheduler.turns.post_message(bot, "do it")
    for _ in range(len(failures.LOGIN_PROBE_DELAYS)):
        _run_next(store, scheduler)
        assert store.get(job.id).status == JobStatus.QUEUED
        _make_due(store, job.id)
    _run_next(store, scheduler)  # the probe answers, the run hits a usage limit
    parked = store.get(job.id)
    assert runs == [job.id]
    assert parked.status == JobStatus.QUEUED and parked.failure_kind == failures.USAGE_LIMIT
    assert parked.attempts == 1 and parked.probe_attempts == len(failures.LOGIN_PROBE_DELAYS)
    assert parked.execution == len(failures.LOGIN_PROBE_DELAYS) + 1


def test_one_probe_per_adapter_for_a_burst_of_jobs(tmp_path):
    calls = []

    async def slow(args, timeout=15, cwd=None, job_priority=True):
        calls.append(timeout)
        await asyncio.sleep(0.2)
        return 0, LOGGED_IN, b""

    adapter = ClaudeAdapter(executable="claude")
    adapter.capture_bytes = slow

    async def burst():
        deadline = time.monotonic() + 30
        return await asyncio.gather(*(adapter._job_login_status(deadline) for _ in range(6)))

    got = asyncio.run(burst())
    assert len(calls) == 1 and all(status == "ok" for status, _ in got)
    assert sorted(n for _, n in got) == [0, 0, 0, 0, 0, 1]


def test_a_burst_shares_an_unanswered_round_instead_of_queuing_probes(tmp_path):
    calls = []

    async def silent(args, timeout=15, cwd=None, job_priority=True):
        calls.append(timeout)
        await asyncio.sleep(0.05)
        return None

    adapter = ClaudeAdapter(executable="claude")
    adapter.capture_bytes = silent

    async def burst():
        deadline = time.monotonic() + 30
        return await asyncio.gather(*(adapter._job_login_status(deadline) for _ in range(4)))

    got = asyncio.run(burst())
    assert len(calls) == 2  # one round: the first ask and the longer one
    assert all(status == cli.LOGIN_NO_ANSWER for status, _ in got)


def test_no_time_left_for_the_second_probe_is_a_timeout_not_a_requeue():
    adapter = ClaudeAdapter(executable="claude")
    adapter.capture_bytes = Probe(None)
    try:
        asyncio.run(adapter._job_login_status(time.monotonic() - 1))
    except TimeoutError:
        pass
    else:
        raise AssertionError("expected TimeoutError")
    assert adapter._login_round == 0  # an unfinished round is not shared with other jobs


def test_auth_failure_inside_the_ok_window_raises_the_sign_in_handling(settings):
    probe, runs = Probe(LOGGED_IN), []
    adapter = _adapter(probe, runs)
    store, scheduler, bot = _scheduler(settings, adapter)
    signed_out = []
    scheduler.on_needs_login = lambda: signed_out.append(1)
    _, first = scheduler.turns.post_message(bot, "one")
    _run_next(store, scheduler)
    assert store.get(first.id).status == JobStatus.SUCCEEDED and adapter._login_cached()
    # the sign-in lapses inside LOGIN_OK_SECONDS: the next job is not probed and fails signed out

    async def signed_out_run(args, workspace, timeout, job, parser=None):
        return 1, b"", b"Error: not logged in"

    adapter._exec = signed_out_run
    _, second = scheduler.turns.post_message(bot, "two")
    _run_next(store, scheduler)
    failed = store.get(second.id)
    assert failed.status == JobStatus.FAILED and failed.failure_kind == failures.AUTH
    assert len(probe.calls) == 1 and signed_out == [1] and not adapter._login_cached()

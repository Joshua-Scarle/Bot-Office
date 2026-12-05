"""1.0.20.6: dedicated owner lanes and the immediate run-loop wake (kick).

Background turns (wake-up, inbox, task loop, routine) fill the general run lanes; the owner's own turns
(chat, edits, API jobs, priority messages, task start/reply) also get owner lanes that nothing else may use."""
import asyncio
import threading
import time
from contextlib import closing
from dataclasses import replace

import pytest

from botoffice.config import Settings
from botoffice.domain import JobStatus
from botoffice.providers.fake import FakeAdapter
from botoffice.scheduler import OWNER_LANE_MAX_PRIORITY, Scheduler
from botoffice.store import JobStore

DESKTOPS = ("desktop-1", "desktop-2")
ENABLED = {"codex"}
BACKGROUND = ("wakeup", "inbox", "routine", "assignment", "trigger")


def make(settings, adapter=None):
    settings.ensure_dirs()
    store = JobStore(settings.data_dir / "agentdesk.sqlite3")
    return store, Scheduler(store, settings, {"codex": adapter or FakeAdapter()})


class Gated(FakeAdapter):
    """Background turns ("bg ..." prompts) block until released; every other turn finishes at once."""

    def __init__(self):
        super().__init__()
        self.release: asyncio.Event | None = None

    async def run(self, job, workspace, log_path, timeout):
        if job.prompt.startswith("bg") and self.release is not None:
            await self.release.wait()
        return await super().run(job, workspace, log_path, timeout)


async def wait_for(predicate, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


def test_settings_default_and_validate_owner_lanes(monkeypatch):
    monkeypatch.delenv("BOT_OFFICE_RUN_LANES", raising=False)
    monkeypatch.delenv("BOT_OFFICE_OWNER_LANES", raising=False)
    defaults = Settings.from_env()
    assert defaults.run_lanes == 4 and defaults.owner_lanes == 2
    monkeypatch.setenv("BOT_OFFICE_OWNER_LANES", "0")
    assert Settings.from_env().owner_lanes == 0
    monkeypatch.setenv("BOT_OFFICE_OWNER_LANES", "8")
    assert Settings.from_env().owner_lanes == 8
    for bad in (-1, 9):
        with pytest.raises(ValueError, match="BOT_OFFICE_OWNER_LANES"):
            Settings(owner_lanes=bad)


def test_owner_lane_claim_never_takes_background_turns(settings):
    store, _ = make(settings)
    bots = {source: store.create_bot(source.title(), "", "codex", None) for source in BACKGROUND}
    for source, bot in bots.items():
        store.create(f"bg {source}", "codex", bot_id=bot.id, source=source)
    assert store.claim(DESKTOPS, ENABLED, max_priority=OWNER_LANE_MAX_PRIORITY) is None
    assert store.claim(DESKTOPS, ENABLED, max_priority=0) is None
    assert all(job.status == JobStatus.QUEUED for job in store.list())  # nothing was touched
    # the owner's chat (0), an owner task turn (USER_PRIORITY 1) and a priority message (-1) are taken
    owner = store.create_bot("Owner", "", "codex", None)
    task_bot = store.create_bot("TaskBot", "", "codex", None)
    urgent_bot = store.create_bot("Urgent", "", "codex", None)
    chat = store.create("owner asks", "codex", bot_id=owner.id, source="chat")
    task_turn = store.create("owner task reply", "codex", bot_id=task_bot.id, source="assignment")
    urgent = store.create("priority message", "codex", bot_id=urgent_bot.id, source="inbox")
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET priority=1 WHERE id=?", (str(task_turn.id),))
        db.execute("UPDATE jobs SET priority=-1 WHERE id=?", (str(urgent.id),))
        db.commit()
    claimed = {store.claim(DESKTOPS, ENABLED, max_priority=OWNER_LANE_MAX_PRIORITY).id for _ in range(3)}
    assert claimed == {chat.id, task_turn.id, urgent.id}
    assert store.claim(DESKTOPS, ENABLED, max_priority=OWNER_LANE_MAX_PRIORITY) is None
    # a general lane (no ceiling) still takes background work, as before
    assert store.claim(DESKTOPS, ENABLED).prompt.startswith("bg ")


def test_owner_lane_keeps_one_job_per_bot(settings):
    store, _ = make(settings)
    busy, other = store.create_bot("Busy", "", "codex", None), store.create_bot("Other", "", "codex", None)
    store.create("bg wake", "codex", bot_id=busy.id, source="wakeup")
    assert store.claim(DESKTOPS, ENABLED).prompt == "bg wake"  # Busy runs on a general lane
    same = store.create("owner to Busy", "codex", bot_id=busy.id, source="chat")
    assert store.claim(DESKTOPS, ENABLED, max_priority=OWNER_LANE_MAX_PRIORITY) is None  # waits for its bot
    fresh = store.create("owner to Other", "codex", bot_id=other.id, source="chat")
    assert store.claim(DESKTOPS, ENABLED, max_priority=OWNER_LANE_MAX_PRIORITY).id == fresh.id
    assert store.get(same.id).status == JobStatus.QUEUED


def test_owner_turn_starts_on_an_owner_lane_while_background_fills_the_general_lanes(settings):
    lanes = replace(settings, run_lanes=2, owner_lanes=1, job_timeout=30)
    adapter = Gated()
    store, scheduler = make(lanes, adapter)
    a, b, c, d = (store.create_bot(name, "", "codex", None) for name in ("A", "B", "C", "D"))

    async def scenario():
        adapter.release = asyncio.Event()
        bg = [store.create(f"bg {source}", "codex", bot_id=bot.id, source=source)
              for bot, source in ((a, "wakeup"), (b, "inbox"), (c, "routine"))]
        await scheduler.start()
        try:
            assert await wait_for(lambda: sum(store.get(job.id).status == JobStatus.RUNNING for job in bg) == 2)
            waiting = next(job for job in bg if store.get(job.id).status == JobStatus.QUEUED)
            # the owner writes to D: it starts at once on the owner lane, though both general lanes are busy
            _, owner_job = scheduler.turns.post_message(d, "owner asks D")
            # the same bot as a running background turn: its owner job waits for that bot
            running_bot = next(job.bot_id for job in bg if store.get(job.id).status == JobStatus.RUNNING)
            same_bot = store.create("owner asks a busy bot", "codex", bot_id=running_bot, source="chat")
            assert await wait_for(lambda: store.get(owner_job.id).status == JobStatus.SUCCEEDED, 3)
            await asyncio.sleep(0.3)  # many loop passes: the free owner lane still never takes background work
            assert store.get(waiting.id).status == JobStatus.QUEUED
            assert store.get(same_bot.id).status == JobStatus.QUEUED
            view = await scheduler.claim_view(d.id)
            assert view["lanes"] == {"total": 2, "busy": 2, "owner_total": 1, "owner_busy": 0,
                                     "running_rows": 2}
            adapter.release.set()
            jobs = [*bg, same_bot]
            assert await wait_for(lambda: all(store.get(job.id).status == JobStatus.SUCCEEDED for job in jobs))
        finally:
            adapter.release.set()
            await scheduler.stop()

    asyncio.run(scenario())


def test_claim_view_counts_owner_lanes_apart(settings):
    store, scheduler = make(replace(settings, run_lanes=2, owner_lanes=2))
    bot = store.create_bot("Eng", "", "codex", None)
    job = store.create("owner asks", "codex", bot_id=bot.id, source="chat")
    assert store.claim(DESKTOPS, ENABLED, max_priority=0).id == job.id

    async def scenario():
        gate = asyncio.Event()
        lane = asyncio.get_running_loop().create_task(gate.wait())
        scheduler._tasks[2], scheduler._job_ids[2] = lane, str(job.id)  # lane 2 = the first owner lane
        try:
            return await scheduler.claim_view(bot.id), scheduler.lane_occupancy()
        finally:
            gate.set()
            await lane

    view, occupancy = asyncio.run(scenario())
    assert view["lanes"] == {"total": 2, "busy": 0, "owner_total": 2, "owner_busy": 1, "running_rows": 1}
    assert occupancy == {"total": 2, "busy": 0, "owner_total": 2, "owner_busy": 1}
    assert {item["id"]: item["lane"] for item in view["jobs"]}[str(job.id)] == 2


def test_kick_wakes_a_sleeping_pass_promptly_from_the_loop_and_other_threads(settings):
    _, scheduler = make(settings)
    scheduler.kick()  # not running: a no-op, never an error

    async def scenario():
        scheduler._loop, scheduler._wake = asyncio.get_running_loop(), asyncio.Event()
        for kick in (scheduler.kick, lambda: threading.Thread(target=scheduler.kick).start()):
            started = time.monotonic()
            nap = asyncio.create_task(scheduler._nap(30))
            await asyncio.sleep(0.05)
            kick()
            await asyncio.wait_for(nap, 2)
            assert time.monotonic() - started < 2
        # a kick before the pause ends the next pause at once, and is used up by it
        scheduler.kick()
        started = time.monotonic()
        await scheduler._nap(30)
        assert time.monotonic() - started < 1 and not scheduler._wake.is_set()
        await asyncio.wait_for(scheduler._nap(0.05), 2)  # without a kick the pause just runs out

    asyncio.run(scenario())
    scheduler._loop = None
    scheduler.kick()


def test_kick_on_a_closed_loop_is_harmless(settings):
    _, scheduler = make(settings)
    loop = asyncio.new_event_loop()
    scheduler._loop, scheduler._wake = loop, asyncio.Event()
    loop.close()
    scheduler.kick()


def test_owner_turns_kick_the_run_loop_and_background_turns_do_not(settings):
    store, scheduler = make(settings)
    kicks = []
    scheduler.turns.on_owner_turn = lambda: kicks.append(1)
    owner, bot = store.create_bot("Owner", "", "codex", None), store.create_bot("Bg", "", "codex", None)
    scheduler.turns.post_message(owner, "owner asks")
    assert len(kicks) == 1
    scheduler.turns.create_job("api job", "codex")
    assert len(kicks) == 2
    scheduler.turns.post_message(bot, "routine work", source="routine")
    scheduler.turns.post_message(bot, "from a bot", source="inbox")
    assert len(kicks) == 2


def test_scheduler_wires_owner_turns_to_kick(settings):
    _, scheduler = make(settings)
    assert scheduler.turns.on_owner_turn == scheduler.kick

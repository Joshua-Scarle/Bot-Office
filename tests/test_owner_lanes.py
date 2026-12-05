"""1.1.0: dedicated owner lanes and the immediate run-loop wake (kick).

Background turns (wake-up, inbox, task loop, routine) fill the general run lanes; the owner's own turns
(chat, edits, API jobs, priority messages, task start/reply) also get owner lanes that nothing else may use."""
import asyncio
import threading
import time
from contextlib import closing
from dataclasses import replace

import pytest

from botoffice import slash as slash_mod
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
    """Background turns (a BACKGROUND source) block until released; every other turn finishes at once.
    (Gated on the source, not the prompt: a bot turn's prompt is wrapped by prepare_bot_workspace.)"""

    def __init__(self):
        super().__init__()
        self.release: asyncio.Event | None = None

    async def run(self, job, workspace, log_path, timeout):
        if job.source in BACKGROUND and self.release is not None:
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


def _auto_compaction(store, bot, trigger):
    """A queued Bot Office compaction turn as Scheduler._queue_compaction / _idle_wake_compact leave it: a chat
    turn (priority 0) with a "trigger" slash."""
    job = store.create("/compact", "codex", bot_id=bot.id, source="chat")
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET slash=? WHERE id=?",
                   (slash_mod.encode_slash("compact", "", "raw", trigger=trigger), str(job.id)))
        db.commit()
    return store.get(job.id)


def test_owner_lane_claim_never_takes_an_automatic_compaction(settings):
    store, _ = make(settings)
    bots = [store.create_bot(name, "", "codex", None) for name in ("S", "B", "I")]
    compactions = [_auto_compaction(store, bot, trigger) for bot, trigger in zip(bots, ("smart", "bot", "idle"))]
    with closing(store._connect()) as db:  # an owner priority (chat, 0), yet excluded
        assert {row[0] for row in db.execute("SELECT priority FROM jobs")} == {0}
    assert store.claim(DESKTOPS, ENABLED, max_priority=OWNER_LANE_MAX_PRIORITY) is None
    # the owner's own /compact (no trigger) is an owner turn and may use an owner lane
    owner = store.create_bot("Owner", "", "codex", None)
    typed = store.create("/compact", "codex", bot_id=owner.id, source="chat")
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET slash=? WHERE id=?", (slash_mod.encode_slash("compact", "", "raw"), str(typed.id)))
        db.commit()
    assert store.claim(DESKTOPS, ENABLED, max_priority=OWNER_LANE_MAX_PRIORITY).id == typed.id
    # a general lane still runs them
    claimed = {store.claim(DESKTOPS, ENABLED).id for _ in compactions}
    assert claimed == {job.id for job in compactions}


def test_auto_compact_does_not_steal_an_owner_lane_while_background_fills_the_general_lanes(settings):
    lanes = replace(settings, run_lanes=1, owner_lanes=1, job_timeout=30)
    adapter = Gated()
    store, scheduler = make(lanes, adapter)
    kicks = []
    scheduler.turns.on_owner_turn = lambda: (kicks.append(1), scheduler.kick())
    a, c, d = (store.create_bot(name, "", "codex", None) for name in ("A", "C", "D"))

    async def scenario():
        adapter.release = asyncio.Event()
        bg = store.create("bg wakeup", "codex", bot_id=a.id, source="wakeup")
        await scheduler.start()
        try:
            assert await wait_for(lambda: store.get(bg.id).status == JobStatus.RUNNING)
            assert scheduler._job_ids.get(0) == str(bg.id)  # the general lane; the owner lane never takes it
            # Bot Office queues an automatic compaction for C while the general lane is busy
            def mark(db, new_job):
                db.execute("UPDATE jobs SET slash=? WHERE id=?",
                           (slash_mod.encode_slash("compact", "", "raw", trigger="smart"), str(new_job.id)))
            _, compaction = scheduler.turns.post_message(c, "/compact", source="chat", sender="Bot-Office",
                                                         prompt="/compact", hook=mark, kick=False)
            assert kicks == []  # an automatic compaction does not wake the run loop for an owner lane
            await asyncio.sleep(0.3)  # many loop passes: the free owner lane never takes the compaction
            assert store.get(compaction.id).status == JobStatus.QUEUED
            assert scheduler.lane_occupancy()["owner_busy"] == 0
            # the owner's own turn still starts at once on the owner lane
            _, owner_job = scheduler.turns.post_message(d, "owner asks D")
            assert kicks == [1]
            assert await wait_for(lambda: store.get(owner_job.id).status == JobStatus.SUCCEEDED, 3)
            assert store.get(compaction.id).status == JobStatus.QUEUED
            adapter.release.set()  # the general lane frees up and runs the compaction there
            assert await wait_for(lambda: store.get(compaction.id).status != JobStatus.QUEUED)
            assert store.get(compaction.id).started_at is not None
        finally:
            adapter.release.set()
            await scheduler.stop()

    asyncio.run(scenario())


def test_owner_turns_take_the_owner_lanes_first(settings):
    lanes = replace(settings, run_lanes=2, owner_lanes=2, job_timeout=30)
    store, scheduler = make(lanes, Gated())
    bots = [store.create_bot(name, "", "codex", None) for name in ("A", "B")]

    async def scenario():
        gate = asyncio.Event()

        async def slow(job, workspace, log_path, timeout):
            await gate.wait()
            return await FakeAdapter.run(scheduler.providers["codex"], job, workspace, log_path, timeout)
        scheduler.providers["codex"].run = slow
        jobs = [scheduler.turns.post_message(bot, "owner asks")[1] for bot in bots]
        await scheduler.start()
        try:
            assert await wait_for(lambda: all(store.get(job.id).status == JobStatus.RUNNING for job in jobs))
            # both owner turns sit on the owner lanes (2, 3); the general lanes stay free for background work
            assert sorted(int(lane) for lane, job_id in scheduler._job_ids.items()
                          if job_id in {str(job.id) for job in jobs}) == [2, 3]
            assert scheduler.lane_occupancy() == {"total": 2, "busy": 0, "owner_total": 2, "owner_busy": 2}
        finally:
            gate.set()
            await scheduler.stop()

    asyncio.run(scenario())

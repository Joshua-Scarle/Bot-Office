from __future__ import annotations

import asyncio
import contextlib
import difflib
import json
import logging
import math
import os
import re
import shutil
import signal
import sqlite3
import stat
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from . import attachments, autocontinue, baseline, continuation, failures, git_guard, isolation, needs_you, procs
from . import freshness, house_style, quiet, rules_sync, safefs, shared_work, smart_compact, stall_sweep
from . import groups as groups_mod
from . import memory_upkeep
from . import topics as topics_mod
from . import slash as slash_mod
from . import usage as budgets
from . import weekly_pacing
from .assignments import BOT_ROUTINE_MIN_GAP, Assignments
from .catalog import ENGINE_LABELS
from .compaction import WORKING_FILE, cap_working
from .config import Settings
from .cron import cron_matches, to_cron_time
from .domain import Bot, Job, JobStatus, Routine
from .memory import MAX_MEMORY_BYTES, Memory, Merge
from .providers.base import ProviderAdapter, RunResult
from .providers.cli import REPO_BIN, SESSION_ENGINES, CliAdapter, archive_session
from .rules import Rules, gate_state, github_token, github_token_path, helpers_reachable
from .store import SOURCE_PRIORITY, VIEW_QUEUED_LIMIT, JobStore, RoutineChanged, cache_hold, last_model_call, now
from .streaming import EventSink
from .turns import InboxLimitError, MessageHeldError, TurnError, Turns
from .watchers import Watchers
from .workspace import (
    JOB_ATTACHMENTS_DIR,
    _image_index,
    model_switch,
    prepare_bot_workspace,
    save_rules_snapshot,
    save_settings_snapshot,
)

SIGNAL_GRACE_SECONDS = 0.5
PAUSE_FILE = "PAUSE"
PAUSE_ACK_FRESH_SECONDS = 5.0  # a loop that has not passed for this long cannot vouch for the pause
TICK_SECONDS = 1.0
WATCHDOG_SECONDS = 60.0
SWEEP_SECONDS = 300.0
# a running turn this long past its timeout did not stop by itself (wait_for) and is cancelled
HUNG_GRACE_SECONDS = 60
# draft: a RUNNING row no lane task runs (an orphan) is finished or requeued by the watchdog after this long
ORPHAN_GRACE_SECONDS = 120
ORPHAN_FINISH_DELAYS = (0.5, 1.0, 2.0, 4.0)  # _reap_tasks retries failing an orphan while the database is locked
# 1.1.0: owner lanes only claim jobs at or below this priority: the owner's chat, edits and API jobs and priority
# messages (<= 0), and the owner's task start/reply and approval resume turns (assignments.USER_PRIORITY, 1).
# Inbox, wake-up, task-loop (2), routine and trigger (3) turns never run on them.
OWNER_LANE_MAX_PRIORITY = 1
CLAIM_ERROR_SLEEP = 1.0  # a claim that raised: the run loop logs it, waits this long and goes on
MAX_INBOX_BYTES = 200_000
MAX_INBOX_PER_TICK = 20
INBOX_TEMP_MAX_AGE = 10 * 60
INBOX_TEMP_NAME = re.compile(r"\.[0-9a-f]{32}\.json\.tmp")
REPLY_LIMIT = 20_000
LOG_FALLBACK_LIMIT = 4_000
# a due routine run up to this old fires as usual; older ones are "missed" (catch-up policy)
ROUTINE_ON_TIME = timedelta(minutes=2)
log = logging.getLogger("botoffice.scheduler")


def _file_mark(path: Path) -> tuple[int, int] | None:
    """(mtime_ns, size) of a regular file (never through a link), else None: tells a rewrite apart."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size) if stat.S_ISREG(info.st_mode) else None


def _mark_handoff_pending(bot_dir: Path) -> None:
    """Durable marker in the bot's state dir (private when isolated), never through a link."""
    directory = isolation.state_dir(bot_dir)
    safefs.mkdir(directory, isolation.dir_mode())
    safefs.touch(directory / ".handoff-pending", fsync=True)


# 0.11.10 auto-continue: turns of these sources that end not_done are continued (assignment turns have
# their own loop; watcher runs have their own quotas). The continuation keeps the source, so it runs under the
# same attended/unattended rules as the turn it continues. 1.0.16: "inbox" too (another bot's message, how most
# lead work arrives). Its reply routing is unchanged (the not_done reply goes back to the sender as always);
# each continuation's reply is copied back as well (_copy_continued_reply).
AUTO_CONTINUE_SOURCES = ("chat", "api", "routine", "wakeup", "inbox")
AUTO_CONTINUE_FAILED = "Could not continue automatically. Reply to keep it going."
AUTO_CONTINUE_LINE = "Continuing automatically ({n})"
AUTO_CONTINUE_PROMPT = (
    "Automatic continuation {n}: your previous turn ended not_done, so carry on with the same task "
    "from where you stopped (WORKING.md and your last reply have the state). Keep going until it is done, you "
    "are stuck and need the user, or a rule or instruction tells you to stop. Do not start work beyond that "
    "task. If it is still unfinished when you stop, end with the BOT-OFFICE-STATUS line. The owner did not see "
    "your previous reply: your final reply reports the whole task.")
# 1.0.16: an inbox turn's not_done reply already went back to the bot that asked (and the owner saw it)
AUTO_CONTINUE_INBOX_PROMPT = (
    "Automatic continuation {n}: your previous turn, answering another bot's message, ended not_done, so carry "
    "on with the same task from where you stopped (WORKING.md and your last reply have the state). Keep going "
    "until it is done, you are stuck and need the user, or a rule or instruction tells you to stop. Do not start "
    "work beyond that task. If it is still unfinished when you stop, end with the BOT-OFFICE-STATUS line. Your "
    "previous reply already went back to that bot; your final reply goes back to it too, so report what is new "
    "since then and the result.")


class _NotABreak(Exception):
    """0.12.54: the natural break ended while a compaction turn was being queued (rolled back)."""


CACHE_SCAN_SECONDS = 20.0  # 1.2.5: how often the loop looks for idle bots whose prompt cache is about to expire


def _queue_ahead(db, bot_id: str, new_job_id: str, floor: datetime | None) -> None:
    """Usage fixes: date the compaction turn *new_job_id* just before the oldest queued turn of the bot (and *floor*,
    the turn that asked for it), so the claim (oldest first among equal priorities) takes it before them."""
    row = db.execute("SELECT MIN(created_at) FROM jobs WHERE bot_id=? AND status='queued' AND id!=?",
                     (bot_id, new_job_id)).fetchone()
    stamps = [datetime.fromisoformat(value) for value in (row[0] if row else None,) if value]
    if floor is not None:
        stamps.append(floor if floor.tzinfo else floor.replace(tzinfo=UTC))
    if stamps:
        first = min(stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC) for stamp in stamps)
        db.execute("UPDATE jobs SET created_at=? WHERE id=?",
                   ((first - timedelta(microseconds=1)).isoformat(), new_job_id))



def _used_tokens(result: RunResult | None) -> bool:
    """1.0.20.2: the run reported a model call (some ``*tokens`` count above 0 in RunResult.usage)."""
    usage = result.usage if result else None
    if not isinstance(usage, dict):
        return False
    return any(key.endswith("tokens") and isinstance(value, int | float) and not isinstance(value, bool) and value > 0
               for key, value in usage.items())

class Scheduler:
    def __init__(
        self,
        store: JobStore,
        settings: Settings,
        providers: dict[str, ProviderAdapter],
        clock: Callable[[], datetime] = now,
    ):
        self.store = store
        self.settings = settings
        self.providers = providers
        self.clock = clock
        self.on_needs_login: Callable[[], None] | None = None  # 0.12.8: the engine sign-in cache hooks in here
        self.memory = Memory(settings.data_dir)
        self.turns = Turns(store, settings, providers)
        self.turns.on_owner_turn = self.kick  # 1.1.0: an owner turn wakes the run loop at once
        self.assignments = Assignments(store)
        self._upkeep_running = False
        self.assignments.watch_private_dir = settings.private_dir
        self.assignments.cancel_running = self._cancel_dropped
        self.rules = Rules(store, settings.approval_ttl_min, self.protected_paths(),
                           workspaces=settings.data_dir / "workspaces")
        self.watchers = Watchers(store, settings, self.turns, self.rules)
        self._snapshots: dict[str, tuple[str, str]] = {}
        self._prepared: dict[str, list[tuple[Path, str, str, tuple[str, Merge] | None]]] = {}
        self._topic_bases: dict[str, dict[str, str]] = {}  # 1.1.14: the topic files a turn started from
        self._group_bases: dict[str, dict[str, str]] = {}  # 1.1.15: the group memory files a turn started from
        self._reply_marks: dict[str, tuple[int, int]] = {}  # 0.12.76: reply.txt as last posted mid-turn
        self._early_replies: dict[str, list[str]] = {}  # 0.12.76: replies posted mid-turn, by job id
        self._sinks: dict[str, EventSink] = {}
        self._steer_deferrals: dict[str, int] = {}
        self._compact_lines: dict[str, str] = {}  # 0.12.54: a compaction turn's chat line, by job id
        self._cache_checked_at = 0.0  # 1.2.5: monotonic time of the last cache-expiry compaction scan
        self._idle_checked: set[str] = set()  # usage fixes: queued wake turns already checked for an idle compaction
        self._last_tick = 0.0
        self._last_watchdog = 0.0
        self._last_run_watch = 0.0
        self._last_reply_requeue = 0.0  # 1.0.20.4: replies of reply wake-ups cancelled before they started
        self._run_watch_thread: threading.Thread | None = None
        self._last_sweep = 0.0  # 0.12.39 stall sweep and the daily rules sync (every SWEEP_SECONDS)
        self._pause_seen = False
        self._pause_seen_at = 0.0
        self._cancel_reasons: dict[str, str] = {}
        # run lanes (Settings.run_lanes general lanes 0 .. run_lanes-1, then Settings.owner_lanes owner lanes that
        # only claim the owner's turns, OWNER_LANE_MAX_PRIORITY) -> running job task / job id; desktops are leased by claim
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._job_ids: dict[int, str] = {}
        self._loop_task: asyncio.Task[None] | None = None
        self._stopping = False
        # draft: jobs whose lane task ended with the row still RUNNING. _finishing: _finish_orphan is on it;
        # _orphans: it could not, so the next watchdog pass recovers them (no grace period)
        self._finishing: set[str] = set()
        self._orphans: set[str] = set()  # changed on the loop thread only (see _discard_orphan)
        self._loop: asyncio.AbstractEventLoop | None = None  # the loop start() runs on
        self._wake: asyncio.Event | None = None  # 1.1.0: set by kick(), ends the run loop's pause between passes
        self._orphan_tasks: set[asyncio.Task[None]] = set()
        self._orphan_thread: threading.Thread | None = None
        self.orphan_runner: Callable[[Callable[[], None]], None] = self._orphan_thread_runner

    async def start(self) -> None:
        self.settings.ensure_dirs()
        self.store.initialize()
        # leftovers of jobs that were running when the controller stopped must be proven gone
        # before anything is replayed (procs.recovery_proof); without proof a job is not retried
        running = self.store.running_job_ids()
        proven = await asyncio.to_thread(procs.recovery_proof, running) if running else set()
        steered: list[int] = []
        self.store.recover_interrupted(set(running) - proven, steered)
        self.store.fail_stale_decisions(AUTO_CONTINUE_FAILED)  # left "deciding" by a crash
        for message_id in steered:
            self._log_steer_turn(message_id)  # a steer queued here is a Claude turn like any other
        self._cleanup_stale_attachments()
        for bot_id in self.store.bots_with_session_reset():
            with contextlib.suppress(OSError):
                self.reconcile_session(bot_id)  # retried before the bot's next job otherwise
        self.memory.ensure_shared()
        with contextlib.suppress(Exception):
            self.assignments.settle_pending()  # turns that finished just before a crash
        try:
            self.assignments.resume_consecutive_paused()  # 1.0.6, one time
        except Exception:
            log.exception("1.0.6 resume of tasks paused by the retired consecutive guard failed; retried next start")
        with contextlib.suppress(Exception):
            from . import run_watch
            run_watch.after_restart(self.assignments)  # the restart stopped the watched processes
        self._stopping = False
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._loop_task = asyncio.create_task(self._run_loop(), name="botoffice-scheduler")

    def _cleanup_stale_attachments(self) -> None:
        root = self.settings.data_dir / "workspaces"
        for job in self.store.list():
            if job.status in {JobStatus.RUNNING, JobStatus.QUEUED}:
                continue
            workspace = root / str(job.id)
            if not workspace.is_symlink():
                shutil.rmtree(workspace / JOB_ATTACHMENTS_DIR, ignore_errors=True)

    def begin_shutdown(self) -> None:
        """SIGTERM/SIGINT reached the controller. systemd signals the whole service cgroup at once, so a
        CLI can die before stop() runs; from now on a turn that did not succeed is an interruption (the
        row stays RUNNING for recover_interrupted), not a provider error to retry later."""
        self._stopping = True

    async def stop(self) -> None:
        self._stopping = True
        if self._loop_task:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
        for task in self._tasks.values():
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    def liveness(self) -> dict:
        """For /healthz: is the run loop alive, and how long since its last tick (None: never)."""
        task = self._loop_task
        age = round(time.monotonic() - self._last_tick, 1) if self._last_tick else None
        return {"alive": bool(task and not task.done()), "last_tick_age_seconds": age}

    def kick(self) -> None:
        """1.1.0: wake the run loop now (an owner turn was queued) instead of after its pause between passes.
        Safe from any thread, and a no-op while the scheduler is not running (unit tests, before start)."""
        loop, wake = self._loop, self._wake
        if loop is None or wake is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        try:
            if running is loop:
                wake.set()
            else:
                loop.call_soon_threadsafe(wake.set)
        except RuntimeError:
            pass  # the loop closed meanwhile

    async def _nap(self, seconds: float) -> None:
        """The run loop's pause between passes; kick() ends it early."""
        wake = self._wake
        if wake is None:
            await asyncio.sleep(seconds)
            return
        if not wake.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(wake.wait(), seconds)
        wake.clear()

    def lane_count(self) -> int:
        """General run lanes plus the owner lanes (1.1.0)."""
        return self.settings.run_lanes + self.settings.owner_lanes

    def is_owner_lane(self, lane: int) -> bool:
        return lane >= self.settings.run_lanes

    def lane_occupancy(self, live: dict[str, int] | None = None) -> dict[str, int]:
        """1.1.0, for /healthz and bot-task admin jobs: general lanes (``total``/``busy``) and owner lanes
        (``owner_total``/``owner_busy``) with a lane task still running. *live*: job id -> lane, if already read.
        Safe off the loop thread (a copy of the lane map is read)."""
        if live is None:
            tasks = dict(self._tasks)
            live = {job_id: lane for lane, job_id in list(self._job_ids.items())
                    if (task := tasks.get(lane)) is not None and not task.done()}
        owner = sum(self.is_owner_lane(lane) for lane in live.values())
        return {"total": self.settings.run_lanes, "busy": len(live) - owner,
                "owner_total": self.settings.owner_lanes, "owner_busy": owner}

    async def _run_loop(self) -> None:
        while not self._stopping:
            claim_failed = False
            # the pause is read once per pass, before any claim: what this pass saw is what it acts on, and
            # the acknowledgement (see pause_acknowledged) is only given for a pass that claims nothing
            self._pause_seen = self.paused()
            self._pause_seen_at = time.monotonic()
            try:
                self._reap_tasks()
            except Exception:
                # review P3: reaping reads the database and starts finishers; an error there must not end the loop
                log.exception("reaping finished run tasks failed; the next pass retries")
            if not self._pause_seen:
                try:  # 1.2.5: an idle bot is compacted shortly before its prompt cache expires
                    await self._cache_expiry_scan()
                except Exception:
                    log.exception("cache-expiry compaction check failed")
            # 1.1.0: the owner lanes first (they only take the owner's turns, OWNER_LANE_MAX_PRIORITY, never an
            # automatic /compact), then the general lanes (any turn, the owner's first). Owner turns use the owner
            # lanes before they spill onto general lanes, which stay free for background work; and the owner never
            # waits behind background work that fills the general lanes.
            general_free_seen = False
            for owner_pass, lanes in ((True, range(self.settings.run_lanes, self.lane_count())),
                                      (False, range(self.settings.run_lanes))):
                for lane in lanes:
                    task = self._tasks.get(lane)
                    if task and not task.done():
                        continue
                    if self._stopping or self._pause_seen:
                        break
                    if not owner_pass and not general_free_seen:
                        general_free_seen = True
                        # usage fixes: before a claim, a wake after an idle hour compacts first. 1.1.0: only with a
                        # general lane free, the only lanes such a background compaction turn may run on
                        try:
                            self._idle_wake_compactions()
                        except Exception:
                            log.exception("idle-wake compaction check failed")
                    try:
                        job = self.store.claim(self.settings.desktops, self._enabled_providers(),
                                               max_priority=OWNER_LANE_MAX_PRIORITY if owner_pass else None)
                    except Exception:
                        # draft: a claim error (e.g. "database is locked") must never end the run loop
                        log.exception("claim failed; the run loop retries in %s s", CLAIM_ERROR_SLEEP)
                        claim_failed = True
                        break
                    if not job:
                        break  # no owner turn left: on to the general lanes; none at all: this pass is done
                    task = asyncio.create_task(self._execute(lane, job), name=f"job-{job.id}")
                    self._tasks[lane] = task
                    self._job_ids[lane] = str(job.id)
                if claim_failed or self._stopping or self._pause_seen:
                    break
            if time.monotonic() - self._last_tick >= TICK_SECONDS:
                self._last_tick = time.monotonic()
                try:
                    self.tick()
                except Exception:
                    log.exception("scheduler tick failed")
            await self._nap(CLAIM_ERROR_SLEEP if claim_failed else 0.05)

    def paused(self) -> bool:
        """Maintenance pause: while the file <data_dir>/PAUSE exists nothing new starts and nothing fires
        (no claim, routine, inbox, wake-up or watcher). Running turns finish; queued work waits for the
        file to go. Checked on every pass, so it needs no restart: create it, wait for running_jobs 0
        in /healthz, restart, remove it."""
        try:
            return (self.settings.data_dir / PAUSE_FILE).exists()
        except OSError:
            return False

    def pause_acknowledged(self) -> bool:
        """True only once the run loop itself has seen the pause on a recent pass: it is not in the middle of a
        claim and starts nothing more. Only then is the running count final. (PAUSE merely existing is not
        enough: a claim may already be under way.)"""
        return bool(self._pause_seen and time.monotonic() - self._pause_seen_at <= PAUSE_ACK_FRESH_SECONDS)

    def tick(self) -> None:
        if not self.paused():
            self._fire_routines()
            self._read_inboxes()
            self.assignments.fire_due()
            if time.monotonic() - self._last_reply_requeue >= 60:
                self._last_reply_requeue = time.monotonic()
                self._requeue_cancelled_replies()
            if time.monotonic() - self._last_run_watch >= 60:
                self._last_run_watch = time.monotonic()
                self._start_run_watch_poll()
            self.assignments.auto_start()
            self.watchers.tick(lambda fn: threading.Thread(target=fn, name="botoffice-poll", daemon=True).start())
            if time.monotonic() - self._last_sweep >= SWEEP_SECONDS:
                self._last_sweep = time.monotonic()
                self.sweep()
        if time.monotonic() - self._last_watchdog >= WATCHDOG_SECONDS:
            self._last_watchdog = time.monotonic()
            self.watchdog()

    def _start_run_watch_poll(self) -> threading.Thread | None:
        """Background-work watches are checked in their own thread (file reads, a bot's regex in a
        child process), never on the tick; a poll still running is not started twice."""
        running = self._run_watch_thread
        if running is not None and running.is_alive():
            return None

        def run() -> None:
            from . import run_watch
            try:
                run_watch.poll(self.assignments)
            except Exception:
                log.exception("background watch poll failed")

        self._run_watch_thread = threading.Thread(target=run, name="botoffice-run-watch", daemon=True)
        self._run_watch_thread.start()
        return self._run_watch_thread

    def sweep(self) -> None:
        """0.12.39, every SWEEP_SECONDS while not paused: the stall sweep (stall_sweep.py) and, once a day,
        the rules sync from the drop folder (rules_sync.py). Each is model-free; a failure is logged only."""
        try:
            stall_sweep.sweep(self.store, self.assignments, self.settings.stall_sweep_hours,
                              per_hour=self.settings.stall_sweep_per_hour, blocking=False, paused=self.paused,
                              data_dir=self.settings.data_dir)
        except Exception:
            log.exception("stall sweep failed")
        try:
            if self.settings.rules_sync_dir is not None and rules_sync.due(self.store) and not rules_sync.busy():
                # off the loop: a large drop folder must not hold up claims or the watchdog
                threading.Thread(target=self._rules_sync, name="botoffice-rules-sync", daemon=True).start()
        except Exception:
            log.exception("rules sync failed")
        try:
            if memory_upkeep.due(self.store) and not self._upkeep_running:
                self._upkeep_running = True  # off the loop: a big memory tree (and the optional Haiku call) takes a while
                threading.Thread(target=self._memory_upkeep, name="botoffice-memory-upkeep", daemon=True).start()
        except Exception:
            self._upkeep_running = False
            log.exception("memory upkeep failed to start")
        try:
            if shared_work.due(self.settings.data_dir, self.settings.shared_work_dir, self.settings.shared_work_minutes):
                # 1.0.11: off the loop (copy, gitleaks, push can take minutes)
                threading.Thread(target=self._shared_work_sync, name="botoffice-shared-work", daemon=True).start()
        except Exception:
            log.exception("shared work sync failed to start")

    def _memory_upkeep(self) -> None:
        try:
            memory_upkeep.nightly(self.store, self.memory, self.settings.memory_upkeep_model)
        except Exception:
            log.exception("memory upkeep failed")
        finally:
            self._upkeep_running = False

    def _shared_work_sync(self) -> None:
        try:
            shared_work.sync(self.settings.shared_work_dir, self.settings.data_dir)
        except Exception:
            log.exception("shared work sync failed")

    def _rules_sync(self) -> None:
        try:
            rules_sync.run(self.store, self.memory, self.settings.rules_sync_dir, log_dir=self.settings.data_dir / "logs")
        except Exception:
            log.exception("rules sync failed")

    def watchdog(self) -> None:
        """Once a minute, model-free: settle turns the loop missed, flag stalled assignments and
        cancel turns that hang past their timeout."""
        self.assignments.settle_pending()
        self.assignments.mark_stalled(self.settings.stall_hours)
        self.rules.expire()
        try:
            # #10: one notice per job parked on a usage limit > 10 min; it never switches provider
            needs_you.post_usage_notices(self.store)
        except Exception:
            log.exception("usage-limit notices failed")
        try:
            self.post_digest()
        except Exception:
            log.exception("daily digest failed")
        try:
            # draft: a RUNNING row no lane task runs would otherwise block its bot until a restart
            if not self._stopping and (orphans := self.orphaned_jobs()):
                log.error("watchdog: %d running job(s) with no lane task: %s", len(orphans), ", ".join(orphans))

                def recover(ids: list[str] = orphans) -> None:
                    try:
                        self.recover_orphans(ids)
                    except Exception:
                        log.exception("watchdog: recovering orphaned jobs failed; the next pass retries")

                self.orphan_runner(recover)
        except Exception:
            log.exception("watchdog: orphan check failed")
        stamp = time.time()
        for lane, job_id in list(self._job_ids.items()):
            task, job = self._tasks.get(lane), self.store.get(job_id)
            if not task or task.done() or not job or job.status != JobStatus.RUNNING or not job.started_at:
                continue
            limit = self.turn_timeout(self.store.get_bot(job.bot_id) if job.bot_id else None) + HUNG_GRACE_SECONDS
            if stamp - job.started_at.timestamp() > limit:
                self._cancel_reasons[job_id] = f"watchdog: still running {limit} s after it started; cancelled"
                if job.bot_id:
                    self.store.add_message(job.bot_id, "system", "A turn hung past its time limit and was cancelled.",
                                           source=job.source or "chat")
                task.cancel()

    def post_digest(self) -> bool:
        """Once a day after BOT_OFFICE_DIGEST_HOUR (New York): yesterday's runs, failures, usage,
        assignment changes and open Needs-you items as a system line in each opted-in bot's chat.
        Built from the database only: no model call."""
        stamp = self.clock()
        if stamp.astimezone(budgets.DAY_TZ).hour < self.settings.digest_hour:
            return False
        day = budgets.day_key(stamp)
        if self.store.get_meta("digest:last") == day:
            return False
        self.store.set_meta("digest:last", day)
        chosen = [bot for bot in self.store.list_bots() if bot.digest]
        if not chosen:
            return False
        with contextlib.closing(self.store._connect()) as db:
            text = budgets.digest(db, stamp, needs_you.needs_you(self.store))
        for bot in chosen:
            self.store.add_message(bot.id, "system", text, source="api")
        return True

    def protected_paths(self) -> tuple[str, ...]:
        """Controller-only files the action gate refuses to touch (tripwire, not a boundary)."""
        control = self.settings.control_dir
        paths = [self.settings.data_dir / "token", self.settings.data_dir / "agentdesk.sqlite3",
                 self.settings.data_dir / "grok_webhook.json", control / "token", control / "agentdesk.sqlite3",
                 control / "grok_webhook.json", self.store.path]
        if self.settings.token_file:
            paths.append(self.settings.token_file)
        paths.append(github_token_path(self.settings))
        if self.settings.private_dir:
            paths.append(self.settings.private_dir)
        return tuple(dict.fromkeys(str(path) for path in paths))

    def gate_refusal(self, job: Job, bot: Bot) -> str | None:
        """Why a strict-profile run (trigger; scheduled turns of a "gated" bot) may not start: its
        provider's action gate is not proven on this host (scripts/probe_gate.sh). Fake and test
        adapters run no tools and are exempt."""
        adapter = self.providers.get(job.provider)
        if not job.bot_id or not self.rules.unattended(job, bot.scheduled_runs) or not isinstance(adapter, CliAdapter):
            return None
        if gate_state(self.settings.control_dir, job.provider) != "enforced":
            return (f"not run: unattended {job.source} turns need a proven action gate for {job.provider} "
                    f"(operator: scripts/probe_gate.sh {job.provider})")
        if job.provider == "codex" and bot.cli_access == "restricted":
            # review C2 #9: restricted Codex runs with --approve-for-me exactly as on master, which
            # wires no gate hook; a probe in full mode says nothing about such a run
            return ("not run: unattended Codex turns need full CLI access for this bot so the action gate "
                    "is wired (restricted Codex has no gate hook)")
        if (job.provider == "codex" and not self.rules.network_allowed(bot.id, True)
                and not helpers_reachable(self.settings.control_dir, "codex")):
            # gen 2: Codex's strict sandbox has no network, so bot-task/bot-msg/desk could not reach
            # Bot-Office; refuse (Needs-you) rather than run a turn that cannot report back
            return ("not run: a strict-profile Codex turn has no network, so bot-task and bot-msg cannot reach "
                    "Bot-Office (operator: re-run scripts/probe_gate.sh codex to check the helpers, or add a "
                    "'preset network allow' rule for this bot)")
        return None

    def gate_fields(self, job: Job, bot: Bot, workspace: Path) -> dict:
        """Per-run gate settings, decided here (never from the job's text) and also written to
        the job workspace for the gate script (.bot-office-gate.json)."""
        unattended = self.rules.unattended(job, bot.scheduled_runs)
        fields = {
            "unattended": unattended,
            "gate_command": f"{REPO_BIN / 'bot-office-gate'} {job.provider} --mode "
                            f"{'unattended' if unattended else 'attended'}",
            "secret_paths": list(self.protected_paths()),
            "allow_network": self.rules.network_allowed(bot.id, unattended),
            "allow_sudo": bot.allow_sudo,
            "github_credential": github_token(self.settings) is not None,
        }
        # isolated: readable, not writable, by the bot; a retried job's workspace may hold a link
        # the bot planted, which the atomic write replaces instead of following
        safefs.write_text(workspace / ".bot-office-gate.json",
                          json.dumps({"mode": "unattended" if unattended else "attended",
                                      "job_id": str(job.id), "provider": job.provider}),
                          isolation.locked_file_mode())
        return fields

    def turn_timeout(self, bot: Bot | None) -> int:
        """The bot's own turn timeout (60 s .. BOT_OFFICE_MAX_TURN_TIMEOUT), else the service default."""
        if bot is None or not bot.job_timeout:
            return self.settings.job_timeout
        return max(60, min(bot.job_timeout, self.settings.max_turn_timeout))

    def _settle(self, job: Job) -> None:
        """The run-until-done loop: charge the assignment and queue its next step (atomic)."""
        if job.assignment_id:
            try:
                self.assignments.settle(job.id)
            except Exception:
                log.exception("assignment turn %s could not be settled; the watchdog retries", job.id)

    def _post_turn(self, bot_ref: str | UUID, text: str, source: str, **kwargs: object) -> None:
        bot = self.store.find_bot(str(bot_ref))
        if not bot:
            return
        try:
            self.turns.post_message(bot, text, source=source, **kwargs)
        except InboxLimitError as exc:
            # dropped without a chat line, so a flood of inbox files cannot flood the chat either
            log.warning("inbox file for bot %s dropped: %s", bot.id, exc)
        except TurnError as exc:
            self.store.add_message(bot.id, "system", f"Could not start turn: {exc}", source=source)

    def _fire_routines(self) -> None:
        current = self.clock().astimezone(UTC).replace(second=0, microsecond=0)
        for routine in self.store.list_routines():
            if not routine.enabled:
                continue
            try:
                self._fire_routine(routine, current)
            except Exception:
                log.exception("routine %s failed to fire", routine.id)

    def _fire_routine(self, routine: Routine, current: datetime) -> None:
        """Scan the minutes since the routine's cursor: due runs up to two minutes old fire as
        usual; older ones were missed while Bot-Office was down and follow the catch-up policy
        (one run now, or none), with one chat notice either way."""
        # a routine without a cursor (pre-0.9.0) starts at the current minute: no invented misses
        cursor = routine.scan_cursor or current - timedelta(minutes=1)
        cursor = cursor.astimezone(UTC).replace(second=0, microsecond=0)
        if cursor == current and routine.pending_run is None:
            return
        if cursor > current:
            # the clock went back: look at the current minute only (last_run_at prevents repeats)
            cursor = current - timedelta(minutes=1)
        first = cursor + timedelta(minutes=1)
        oldest = current - timedelta(hours=self.settings.catchup_hours)
        unscanned = first < oldest
        last = to_cron_time(routine.last_run_at) if routine.last_run_at else None
        seen = {last.replace(tzinfo=None)} if last else set()
        due: list[datetime] = []
        minute = max(first, oldest)
        while minute <= current:
            # cron fields are America/New_York wall-clock time, whatever the host zone is
            local = to_cron_time(minute)
            # skip what already ran, and the repeated wall-clock hour when DST ends (1:30 happens twice)
            if (last is None or local > last) and local.replace(tzinfo=None) not in seen and cron_matches(routine.cron, local):
                seen.add(local.replace(tzinfo=None))
                due.append(local)
            minute += timedelta(minutes=1)
        bot = self.store.find_bot(str(routine.bot_id))
        if not bot:
            self.store.advance_routine(routine, current, pending=routine.pending_run)
            return
        if self.store.routine_active(routine.id):
            # runs never stack, and none is dropped silently: the latest due run is owed until
            # the previous run finishes (catch-up "once"), with one notice when it first comes due
            if not due:
                self.store.advance_routine(routine, current, pending=routine.pending_run)
                return
            notice = None
            if routine.pending_run is None:
                later = ("it will run once when that run finishes" if routine.catch_up == "once"
                         else "skipped (catch-up is off)")
                notice = (f"Routine {self._routine_label(routine)} came due at "
                          f"{failures.show_time(due[-1], self.clock())} while its previous run was still going; {later}.")
            self.store.advance_routine(routine, current, bot.id, notice, pending=due[-1])
            return
        owed = routine.pending_run if routine.catch_up == "once" else None
        if routine.created_by == "bot" and (due or owed) and self._too_soon(routine, due, current):
            # a bot's routine never fires more often than every 15 min, whatever its cron says or
            # however late the previous run started: the run is deferred (catch-up "once") or skipped
            later = (due[-1] if due else to_cron_time(owed)) if routine.catch_up == "once" else None
            self.store.advance_routine(routine, current, pending=later)
            return
        if not due and not unscanned and owed is None:
            self.store.advance_routine(routine, current)
            return
        on_time = [moment for moment in due if current - moment <= ROUTINE_ON_TIME]
        missed = [moment for moment in due if moment not in on_time]
        run = on_time[-1] if on_time else missed[-1] if missed and routine.catch_up == "once" else None
        run = run or (to_cron_time(owed) if owed else None)
        notice = self._missed_notice(routine, missed, unscanned, run is not None) if missed or unscanned else None
        if run is None:
            self.store.advance_routine(routine, current, bot.id, notice)
            return
        if routine.precheck and self._precheck_skips(routine, bot, current, run, notice):
            return
        try:
            self.turns.post_message(bot, routine.prompt, source="routine", routine_id=routine.id,
                                    routine_scan=(routine, current, run), notice=notice)
        except RoutineChanged:
            return  # edited, disabled or deleted meanwhile: the next tick scans the new version
        except TurnError as exc:
            failed = f"Routine {self._routine_label(routine)} could not start: {exc}"
            self.store.advance_routine(routine, current, bot.id, f"{notice}\n{failed}" if notice else failed)

    def _precheck_skips(self, routine: Routine, bot: Bot, current: datetime, run: datetime, notice: str | None) -> bool:
        """Usage fixes: a pre-checked routine (routine_precheck.py) whose bot saw no change since the routine's last
        run is skipped with no model call (counted on the routine). True when skipped. A pre-check that fails
        fails open: the routine runs, with a warning in the log."""
        from . import routine_precheck

        try:
            with contextlib.closing(self.store._connect()) as db:
                go, why = routine_precheck.decide(db, str(bot.id), self.store.routine_last_start(routine.id),
                                                  self.clock().astimezone(UTC), routine.prompt)
        except Exception as exc:  # a broken pre-check must never stop the check itself
            log.warning("routine %s pre-check failed, so it runs: %s", routine.id, exc, exc_info=True)
            return False
        if go:
            log.info("routine %s pre-check: runs (%s)", routine.id, why)
            return False
        if self.store.skip_routine_run(routine, current, run, bot.id, notice):
            log.info("routine %s pre-check: skipped, no model call (%s)", routine.id, why)
        return True  # (changed meanwhile: the next tick scans the new version)

    def _too_soon(self, routine: Routine, due: list[datetime], current: datetime) -> bool:
        """Whether a run now would follow the previous one by less than the bot minimum gap,
        judged by when that run actually started, not when it was scheduled."""
        if due and routine.last_run_at and due[-1] - to_cron_time(routine.last_run_at) < BOT_ROUTINE_MIN_GAP:
            return True
        started = self.store.routine_last_start(routine.id)
        return started is not None and current - started < BOT_ROUTINE_MIN_GAP

    @staticmethod
    def _routine_label(routine: Routine) -> str:
        return f'"{routine.name}"' if routine.name else f"({routine.cron})"

    def _missed_notice(self, routine: Routine, missed: list[datetime], unscanned: bool, running: bool) -> str:
        hours = self.settings.catchup_hours
        if missed:
            count = f"{len(missed)}{'+' if unscanned else ''} run{'s' if len(missed) > 1 or unscanned else ''}"
            head = (f"Missed {count} of {self._routine_label(routine)} "
                    f"(last due {failures.show_time(missed[-1], self.clock())}) while Bot-Office was not running")
        else:
            head = (f"Runs of {self._routine_label(routine)} may have been missed while Bot-Office was not running "
                    f"(only the last {hours} hours were checked)")
        return f"{head}; {'running once now' if running else 'skipped'}."

    def _read_inboxes(self) -> None:
        root = self.settings.data_dir / "inboxes"
        handled = 0
        # real dirs only (a link to elsewhere is skipped); files are read without following links
        directories = [root / name for name in safefs.names(root, regular=False) if safefs.is_dir(root / name)]
        cutoff = time.time() - INBOX_TEMP_MAX_AGE
        for directory in directories:
            for name in safefs.names(directory, ".*.json.tmp", regular=False):
                path = directory / name
                if INBOX_TEMP_NAME.fullmatch(name):
                    info = safefs.lstat(path)
                    if info is not None and info.st_mtime < cutoff:
                        with contextlib.suppress(OSError):
                            safefs.unlink(path)
        for directory in directories:
            for path in (directory / name for name in safefs.names(directory, "*.json", regular=False)):
                if handled >= MAX_INBOX_PER_TICK:
                    return
                handled += 1
                try:
                    self._handle_inbox_file(path)
                except Exception:
                    log.exception("inbox file %s could not be handled", path.name)

    def _handle_inbox_file(self, path: Path) -> None:
        try:
            try:
                raw = safefs.read_bytes(path, MAX_INBOX_BYTES + 1)  # a link or a FIFO is refused
            finally:
                safefs.unlink(path)
            if len(raw) > MAX_INBOX_BYTES:
                raise ValueError("too large")
            data = json.loads(raw.decode("utf-8"))
            to, text = data["to"], data["text"]
            sender_ref = data.get("from_bot_id")
            if not isinstance(to, str) or not isinstance(text, str) or not text.strip():
                raise ValueError("invalid fields")
        except (OSError, ValueError, KeyError, TypeError):
            with contextlib.suppress(OSError):
                safefs.unlink(path)
            return
        if "from_bot_id" not in data:
            self._post_turn(to, text, "inbox")
            return
        sender = self.store.find_bot(sender_ref) if isinstance(sender_ref, str) else None
        target = self.store.find_bot(to)
        if sender and target:
            try:
                job_id, token = data.get("job_id"), data.pop("agent_token", None)
                if not isinstance(job_id, str) or not isinstance(token, str) or not self.store.valid_desk_agent_token(job_id, sender.id, token):
                    raise TurnError("invalid originating job token")
                _, _, item = self.turns.post_agent_message(sender, target, text, data["job_id"])
                if item.get("warning"):
                    self.store.add_message(sender.id, "system", f"Message to {target.name} sent, but: "
                                           f"{item['warning']}.", source="inbox")
            except (InboxLimitError, MessageHeldError) as exc:
                log.warning("inbox file from bot %s dropped: %s", sender.id, exc)
                # 0.12.39: a refused send is visible to its sender (a flood only fills the sender's own chat)
                self.store.add_send_refusal(sender.id, target.name, str(exc))
            except TurnError as exc:
                self.store.add_message(sender.id, "system", f"Could not send message: {exc}", source="inbox")
        # Claimed bot senders require a valid bot and job binding.

    def _enabled_providers(self) -> frozenset[str]:
        return frozenset(
            name
            for name, adapter in self.providers.items()
            if adapter.enabled and name in self.settings.enabled_providers
        )

    def reconcile_session(self, bot_id: UUID | str, *, seeding: bool = False) -> None:
        """Finish a pending provider-session reset after an edit (idempotent, crash-safe).

        The edit commits the reset marker in SQLite; the filesystem side happens here and
        before every job of the bot, so no job can resume the pre-edit session. Every
        engine's saved session pointer (0.7.3 resume, see providers/cli.py) is renamed to
        ``<engine>-session.edit-<n>`` (kept for audit), never deleted; all engines are
        reset because a bot can switch engines. WORKING.md is rolled back to its state
        before the first archived turn that changed it. *seeding* (a turn that carries the
        rewind seed) also archives any pointer saved since, so the seed always starts a
        fresh session.
        """
        generation = self.store.pending_session_reset(bot_id)
        if generation is None and not seeding:
            return
        directory = isolation.state_dir(self.settings.data_dir / "bots" / str(bot_id))
        owed = generation if generation is not None else self.store.pending_rewind_seed(bot_id)
        tag = f"edit-{owed}" if owed is not None else None  # None: archive_session's reset-<epoch>
        changed = False
        for engine in sorted({*SESSION_ENGINES, *self.providers}):
            pointer = directory / f"{engine}-session"
            info = safefs.lstat(pointer)
            if info is not None and stat.S_ISLNK(info.st_mode):
                safefs.unlink(pointer)
                changed = True
            else:
                changed = archive_session(directory, engine, tag) or changed
        if changed:
            safefs.fsync_dir(directory)
        if generation is None:
            return
        restore = self.store.pending_working_restore(bot_id)
        if restore is not None and self.store.get_bot(bot_id):
            self.memory.write_working(bot_id, restore, who="")  # restored: a known note keeps its date
        self.store.complete_session_reset(bot_id, generation)

    def _reap_tasks(self) -> None:
        """Free the lanes whose task ended. draft: a task that raised is logged at ERROR, and a job whose row
        is still RUNNING (its runner failed outside _execute's handlers, or the cancel path could not record
        the end) is failed with a clear error (_finish_orphan), so nothing is left that only a restart clears."""
        for lane, task in list(self._tasks.items()):
            if not task.done():
                continue
            self._tasks.pop(lane, None)
            job_id = self._job_ids.pop(lane, None)
            error = None
            if task.cancelled():
                error = "the turn was cancelled but its end could not be recorded"
            elif (exc := task.exception()) is not None:
                log.error("job %s: its run task failed outside its own error handling", job_id,
                          exc_info=(type(exc), exc, exc.__traceback__))
                error = f"the turn's runner failed ({type(exc).__name__}: {failures.clip(str(exc), 200)})"
            if self._stopping or not job_id:
                continue  # shutting down: the row stays RUNNING for recover_interrupted at the next start
            try:
                row = self.store.get(job_id)
            except Exception:
                log.exception("job %s: could not read its row after its run task ended; the watchdog checks it",
                              job_id)
                self._orphans.add(job_id)
                continue
            if row is None or row.status != JobStatus.RUNNING:
                continue
            error = f"Bot-Office internal error: {error or 'the turn ended without recording its result'}"
            log.error("job %s: its run task ended but the job is still running; failing it: %s", job_id, error)
            self._finishing.add(job_id)
            finisher = asyncio.get_running_loop().create_task(self._finish_orphan(job_id, error),
                                                              name=f"orphan-{job_id}")
            self._orphan_tasks.add(finisher)
            finisher.add_done_callback(self._orphan_tasks.discard)

    async def _finish_orphan(self, job_id: str, error: str) -> None:
        """Fail a RUNNING job its lane task left behind, retrying with backoff while the database is
        locked; if that never works, mark it for the watchdog (self._orphans).
        Review P2: leftover processes of the job are stopped first (as the watchdog's recovery_proof does), so
        the bot's next job cannot start in the same workspace and session while the old CLI still runs. A job
        whose processes could not be proven stopped is still failed (nothing replays it); that is logged."""
        try:
            try:
                stopped = await asyncio.to_thread(procs.stop_job_processes, job_id)
            except Exception:
                log.exception("job %s: stopping the orphaned job's processes failed", job_id)
                stopped = False
            if not stopped:
                log.error("job %s: the orphaned job's processes could not be proven stopped", job_id)
            for delay in (*ORPHAN_FINISH_DELAYS, None):
                try:
                    if await asyncio.to_thread(self.store.fail_orphan, job_id, error):
                        job = self.store.get(job_id)
                        if job is not None:
                            self._settle(job)
                    self._orphans.discard(job_id)
                    return
                except sqlite3.OperationalError as exc:
                    if delay is None or not any(word in str(exc).lower() for word in ("locked", "busy")):
                        log.error("job %s: could not fail the orphaned job (%s); the watchdog retries", job_id, exc)
                        break
                    log.warning("job %s: database busy while failing the orphaned job; retry in %s s", job_id, delay)
                    await asyncio.sleep(delay)
                except Exception:
                    log.exception("job %s: could not fail the orphaned job; the watchdog retries", job_id)
                    break
            self._orphans.add(job_id)
        finally:
            self._finishing.discard(job_id)

    def orphaned_jobs(self) -> list[str]:
        """RUNNING rows that no live lane task runs: marked by _reap_tasks, or started more than
        ORPHAN_GRACE_SECONDS ago (claim and lane registration happen in one loop step, so a fresh claim
        is never one)."""
        live = {job_id for lane, job_id in self._job_ids.items()
                if (task := self._tasks.get(lane)) is not None and not task.done()}
        cutoff = self.clock().timestamp() - ORPHAN_GRACE_SECONDS
        found = []
        running = self.store.list_running()
        self._orphans &= {str(job.id) for job in running}  # a marked job finished some other way
        for job in running:
            key = str(job.id)
            if key in live or key in self._finishing:
                continue
            if key in self._orphans or (job.started_at is not None and job.started_at.timestamp() < cutoff):
                found.append(key)
        return found

    def recover_orphans(self, job_ids: list[str]) -> list[dict]:
        """Finish or requeue orphaned RUNNING jobs the way a restart does (recover_interrupted): replayed
        once if their processes are proven gone, else failed. Blocking (it may stop leftover processes)."""
        proven = procs.recovery_proof(job_ids)
        steered: list[int] = []
        affected = self.store.recover_interrupted(set(job_ids) - proven, steered, only=set(job_ids), cause="orphan")
        for message_id in steered:
            self._log_steer_turn(message_id)
        for item in affected:
            log.error("job %s: orphaned running job (no lane task) %s by the watchdog", item["id"], item["outcome"])
            self._discard_orphan(item["id"])
        with contextlib.suppress(Exception):
            self.assignments.settle_pending()
        return affected

    def _discard_orphan(self, job_id: str) -> None:
        """Review P3: self._orphans is only changed on the loop thread. recover_orphans runs on a worker thread,
        so from there the discard is handed to the loop (call_soon_threadsafe); with no running loop (tests,
        after stop) it is done inline."""
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                on_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                on_loop = False
            if not on_loop:
                with contextlib.suppress(RuntimeError):  # the loop closed meanwhile: the set is gone with it
                    loop.call_soon_threadsafe(lambda: self._orphans.discard(job_id))  # late-bound: orphaned_jobs rebinds the set
                return
        self._orphans.discard(job_id)

    def _orphan_thread_runner(self, fn: Callable[[], None]) -> None:
        running = self._orphan_thread
        if running is not None and running.is_alive():
            return  # the last recovery is still stopping processes; the next pass looks again
        self._orphan_thread = threading.Thread(target=fn, name="botoffice-orphans", daemon=True)
        self._orphan_thread.start()

    async def _execute(self, lane: int | str, job: Job) -> None:
        log_path = self.settings.data_dir / "logs" / f"{job.id}.log"
        workspace = self.settings.data_dir / "workspaces" / str(job.id)
        sink = EventSink(self.store, job.id, self.settings.data_dir / "logs" / f"{job.id}.events.jsonl",
                         attempt=job.execution)
        self._sinks[str(job.id)] = sink
        if job.bot_id:
            # 0.12.76: a reply a steer supersedes inside this turn is posted at once (see _post_steered_reply)
            sink.on_reply = lambda text: self._post_steered_reply(job, workspace, text)
        token = sink.install()
        seed_generation: int | None = None
        turn_slash = slash_mod.decode_slash(job.slash)
        slash_turn = bool(turn_slash and turn_slash["mode"] in ("raw", "command"))  # 0.11.14: the CLI's own command line
        # 0.12.54: a compaction turn (smart_compact): Claude's /compact, or Codex's checkpoint turn
        compact_trigger = (turn_slash or {}).get("trigger") if job.provider in smart_compact.ENGINES else None
        try:
            sink.emit("start", provider=job.provider, model=job.model, effort=job.effort, slot=job.slot)
            workspace.mkdir(parents=True, exist_ok=True, mode=isolation.workspace_mode())
            workspace.chmod(isolation.workspace_mode())  # isolated: sticky, the gate files stay
            run_job = job
            adapter = self.providers[job.provider]
            bot = self.store.get_bot(job.bot_id) if job.bot_id else None
            timeout = self.turn_timeout(bot)
            if job.assignment_id:
                # an assignment turn never outruns the minutes left in its budget (checked at claim)
                left = self.assignments.seconds_left(job.assignment_id)
                if left is not None:
                    timeout = max(1, min(timeout, math.ceil(left)))
            refused = isolation.layout_error()
            if refused:  # fail closed (Sec 6): never run a bot outside the layout that was installed
                refused = f"not run: the isolation layout is incomplete ({refused})"
                log_path.write_text(f"Bot-Office: {refused}\n", encoding="utf-8")
                self._finish(job, workspace, JobStatus.FAILED, log_path=log_path, error=refused,
                             result=RunResult("failed", error=refused, failure_kind=failures.LAUNCH),
                             retryable=False)
                return
            refused = self.gate_refusal(job, bot) if bot else None
            if refused:
                log_path.write_text(f"Bot-Office: {refused}\n", encoding="utf-8")
                self._finish(job, workspace, JobStatus.FAILED, log_path=log_path, error=refused,
                             result=RunResult("failed", error=refused, failure_kind=failures.GATE), retryable=False)
                return
            if bot:
                bot_dir = self.memory.bot_dir(bot.id)
                state = isolation.state_dir(bot_dir)  # pointers, marker, snapshots
                marker = state / ".handoff-pending"
                effective_job = job.model_copy(update={"cli_access": bot.cli_access, "bot_name": bot.name,
                                                       "app_admin": bot.app_admin})
                can_resume = getattr(adapter, "_can_resume", lambda job: True)(effective_job)
                current = self.store.job_message(bot.id, job.id)
                # the edit whose seed this turn carries (see prepare_bot_workspace)
                seed_generation = self.store.pending_rewind_seed(bot.id) if current else None
                # reconciliation may archive the pointer; model_switch still needs to know it existed
                had_session = bool(safefs.names(state, "*-session"))
                # never start (or resume) a provider session from before an edit; a seeded
                # turn always starts a fresh one
                self.reconcile_session(bot.id, seeding=bool(current and (current.edit_of is not None
                                                                         or seed_generation is not None)))
                if not compact_trigger and hasattr(adapter, "_prepare_session"):
                    adapter._prepare_session(workspace, effective_job)
                # also on a seeded turn: the seed prompt names the switch, and a pending seed that
                # outgrew its limits falls back to the handoff instead of a plain fresh start
                saved_session = getattr(adapter, "_saved_session", lambda workspace, job: None)
                handoff, resume_switch = model_switch(
                    job, bot_dir, can_resume, safefs.exists(marker), bool(saved_session(workspace, effective_job)),
                    had_session,
                )
                # Persist before launching: a crash or a snapshot failure must force the
                # next turn to rebuild context, even after an in-session model switch.
                if handoff or not can_resume or seed_generation is not None or (current and current.edit_of is not None):
                    _mark_handoff_pending(bot_dir)
                if ((handoff and not resume_switch) or not can_resume) and not (
                    compact_trigger and job.provider == "antigravity"
                ):
                    archive_error = None
                    try:
                        archive_session(bot_dir, job.provider, f"handoff-{int(time.time())}")
                    except OSError as exc:
                        archive_error = exc
                    pointer = state / f"{job.provider}-session"
                    if safefs.exists(pointer):
                        raise OSError(f"Could not archive {job.provider} session pointer: {pointer} still exists"
                                      f"{f' ({archive_error})' if archive_error else ''}") from archive_error
                # messages sent while this turn was queued or parked: claimed atomically (the provider's
                # steer loop never sees them) and part of every attempt's prompt, also a retry's. Known
                # trade-off: a retry in a resumed provider session may show such a steer a second time.
                # (not on a compaction turn: Claude only sees "/compact", so the steer would be marked delivered
                # and lost; it stays pending for the owner's next turn)
                parked, claimed = ([], []) if compact_trigger else self.store.take_pending_steers(job.id)
                for message_id, stamp in claimed:  # right away: a failing prompt build must not hide them
                    sink.emit("steer", message_id=message_id, status="delivered", delivered_at=stamp)
                prompt, bot_memory, shared = prepare_bot_workspace(
                    self.store, self.memory, bot, job, workspace, timeout, handoff, steers=parked, moment=self.clock(),
                    own_desktop=self.settings.desktop_mode == "per-bot",
                )
                self._snapshots[str(job.id)] = (bot_memory, shared)
                self._topic_bases[str(job.id)] = topics_mod.read_dir(workspace / topics_mod.JOB_DIR)
                self._group_bases[str(job.id)] = dict(job.group_texts or {})
                run_job = job.model_copy(update={"prompt": prompt, "bot_name": bot.name,
                    "app_admin": bot.app_admin,
                    "api_url": f"http://127.0.0.1:{self.settings.port}",
                    "agent_token": self.store.issue_agent_token(job),
                    "cli_access": bot.cli_access, "resume_prompt": job.resume_prompt,
                    **self.gate_fields(job, bot, workspace)})
                if turn_slash and slash_turn:
                    # a slash command turn is the CLI's own command line, not the wrapped Bot Office prompt
                    line = (slash_mod.slash_job_text(turn_slash["name"], turn_slash["args"]) if turn_slash["mode"] == "raw"
                            else turn_slash["args"])
                    if compact_trigger and job.provider == "codex":
                        line = smart_compact.CODEX_PROMPT
                        known = smart_compact.read_state(bot_dir)
                        run_job = run_job.model_copy(update={"compact_limit": smart_compact.codex_limit(
                            known.get("tokens") if known.get("engine") == "codex" else None)})
                    run_job = run_job.model_copy(update={"prompt": line, "resume_prompt": line})
            else:
                safefs.write_text(workspace / "prompt.txt", job.prompt, isolation.file_mode())
                # A16: a job with no bot (POST /v1/jobs) has no agent token and no chat for an approval
                # card, so the hook runs in "local" mode: the git guard and sending to people are refused
                # outright (never run unchecked), and so is a guarded push at the pre-push check
                safefs.write_text(workspace / ".bot-office-gate.json",
                                  json.dumps({"mode": "local", "job_id": str(job.id), "provider": job.provider}),
                                  isolation.locked_file_mode())
                run_job = job.model_copy(update={
                    "gate_command": f"{REPO_BIN / 'bot-office-gate'} {job.provider} --mode local",
                    "unattended": False})
            agy_compact_line = None
            if bot and compact_trigger and job.provider == "antigravity":
                result, agy_compact_line = self._run_antigravity_compaction(
                    adapter, bot, bot_dir, job, compact_trigger, log_path
                )
            else:
                result = await asyncio.wait_for(
                    adapter.run(run_job, workspace, log_path, timeout),
                    timeout=timeout + 10,
                )
            if result.status != "succeeded" and not self._stopping and (result.exit_code or 0) < 0:
                # killed by a signal: the service's SIGTERM may reach this process a moment after the child
                await asyncio.sleep(SIGNAL_GRACE_SECONDS)
            if self._stopping and result.status != "succeeded":
                raise asyncio.CancelledError  # the CLI died with the service: see begin_shutdown
            if seed_generation is not None and result.exit_code is not None and not slash_turn:
                # the provider process ran with the seed, so the fresh session has it; a
                # cancellation or a failure before launch keeps it for the next turn
                self.store.complete_rewind_seed(bot.id, seed_generation)
            status = JobStatus(result.status)
            if status not in {JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.NEEDS_LOGIN}:
                status = JobStatus.FAILED
            if bot:
                if agy_compact_line is not None:
                    line = agy_compact_line
                else:
                    try:
                        line = self._record_context(job, bot, result, compact_trigger)
                    except Exception:
                        log.exception("could not record the context use of job %s", job.id)
                        line = None
                if line and status == JobStatus.SUCCEEDED:
                    self._compact_lines[str(job.id)] = line
                    result.final_text = sink.final_text = line
            if result.final_text and sink.final_text is None and not sink.was_posted(result.final_text):
                # 0.12.76: a reply already posted mid-turn (a steer superseded it) is never posted again
                sink.final_text = result.final_text
            if bot and status == JobStatus.SUCCEEDED:
                # A failed snapshot write must leave the handoff pending for the next turn.
                try:
                    save_settings_snapshot(bot, self.memory.bot_dir(bot.id), job, extra=job.self_extra)
                except OSError:
                    _mark_handoff_pending(bot_dir)
                    log.warning("Could not save settings snapshot for bot %s", bot.id, exc_info=True)
                else:
                    if can_resume and not slash_turn:  # a slash turn did not carry the handoff: the next turn still must
                        safefs.unlink(marker)
                try:
                    save_rules_snapshot(shared, self.memory.bot_dir(bot.id))
                    seen_topics = topics_mod.parse_all(self._topic_bases.get(str(job.id), {}))
                    topics_mod.save_snapshot(self.memory.bot_dir(bot.id), topics_mod.index_block(seen_topics))
                    topics_mod.save_linked_snapshot(self.memory.bot_dir(bot.id), topics_mod.linked_hash(
                        topics_mod.linked_block(seen_topics, job.assignment_id), job.assignment_id))
                except OSError:
                    log.warning("Could not save rules snapshot for bot %s", bot.id, exc_info=True)
                for layer in baseline.LAYERS:
                    if job.layer_texts and layer.key in job.layer_texts:
                        try:
                            layer.save_snapshot(job.layer_texts[layer.key], self.memory.bot_dir(bot.id))
                        except OSError:
                            log.warning("Could not save %s snapshot for bot %s", layer.key, bot.id, exc_info=True)
                await asyncio.to_thread(self._prepare_memory, job, workspace)
            # only failures the adapter classified itself are retried automatically
            retryable = bool(result.failure_kind)
            if status == JobStatus.NEEDS_LOGIN:
                result.failure_kind = failures.AUTH
                if self.on_needs_login is not None:
                    self.on_needs_login()
            elif status == JobStatus.FAILED and not result.failure_kind:
                result.failure_kind = failures.classify(result.error, result.exit_code)
            if status == JobStatus.FAILED and result.failure_kind == failures.AUTH and self.on_needs_login is not None:
                # 1.0.2: a run that fails signed out (e.g. inside the adapter's reused-"ok" window) gets
                # the same sign-in handling as a probe that says needs_login
                self.on_needs_login()
            self._finish(
                job, workspace, status, exit_code=result.exit_code, log_path=log_path, error=result.error,
                result=result, retryable=retryable,
            )
        except asyncio.CancelledError:
            if self._stopping:
                # controller shutdown, not a user cancel: the row stays RUNNING so the next
                # start re-queues it once (recover_interrupted) with a chat notice
                raise
            reason = self._cancel_reasons.pop(str(job.id), "cancelled")
            with contextlib.suppress(Exception):
                self._queue_pending_steers(job.id, sink)  # before the terminal state a client may poll
                self.store.finish(
                    job.id,
                    JobStatus.CANCELLED,
                    log_path=str(log_path),
                    error=reason,
                    reply_text=sink.assembled or None,
                )
                self._queue_pending_steers(job.id, sink)
                sink.emit("done", status="cancelled", exit_code=None, error=reason)
            self._settle(job)
            raise
        except TimeoutError:
            if self._stopping:
                raise asyncio.CancelledError from None
            self._finish(
                job, workspace, JobStatus.FAILED, exit_code=124, log_path=log_path, error="job timed out",
                result=RunResult("failed", exit_code=124, failure_kind=failures.TIMEOUT),
            )
        except Exception as exc:
            if self._stopping:
                raise asyncio.CancelledError from exc  # failed because the service is going down
            if not log_path.exists():
                log_path.write_text(f"Bot-Office adapter error: {exc}\n", encoding="utf-8")
            self._finish(job, workspace, JobStatus.FAILED, log_path=log_path, error=str(exc),
                         result=RunResult("failed", failure_kind=failures.LAUNCH))
        finally:
            if not self._stopping:
                self._queue_pending_steers(job.id, sink)
            self._compact_lines.pop(str(job.id), None)
            self.store.revoke_agent_token(job.id)
            self.rules.forget_job(str(job.id))
            if not job.bot_id:
                self._record_refusals(job)
            self._snapshots.pop(str(job.id), None)
            self._topic_bases.pop(str(job.id), None)
            self._group_bases.pop(str(job.id), None)
            self._prepared.pop(str(job.id), None)
            self._reply_marks.pop(str(job.id), None)
            self._early_replies.pop(str(job.id), None)
            sink.close()
            self._sinks.pop(str(job.id), None)
            sink.uninstall(token)

    # ---- 0.12.54: context meter and smart early compaction (smart_compact) ----
    def _run_antigravity_compaction(
        self,
        adapter: ProviderAdapter,
        bot: Bot,
        bot_dir: Path,
        job: Job,
        trigger: str,
        log_path: Path,
    ) -> tuple[RunResult, str]:
        """Headless Antigravity compaction: archive the session and reset context to 0 tokens."""
        before_state = smart_compact.read_state(bot_dir)
        before_tokens = (
            before_state.get("tokens")
            if before_state.get("engine") == job.provider and isinstance(before_state.get("tokens"), int)
            else None
        )
        window = before_state.get("window") if before_state.get("engine") == job.provider else None
        archive_error: OSError | None = None
        try:
            if hasattr(adapter, "reset_session"):
                adapter.reset_session(bot_dir, tag=f"compact-{trigger}")
            else:
                archive_session(bot_dir, job.provider, f"compact-{trigger}")
        except OSError as exc:
            archive_error = exc
        pointer = isolation.state_dir(bot_dir) / f"{job.provider}-session"
        if safefs.exists(pointer):
            smart_compact.log_compaction(
                self.settings.data_dir,
                bot_dir,
                bot_id=str(bot.id),
                engine=job.provider,
                model=job.model,
                trigger=trigger,
                before=before_tokens,
                after=before_tokens,
                job_id=str(job.id),
                ran=False,
                duration_ms=0,
            )
            detail = f"Could not archive {job.provider} session pointer: {pointer} still exists{f' ({archive_error})' if archive_error else ''}"
            log_path.write_text(f"Bot-Office: {detail}\n", encoding="utf-8")
            with contextlib.suppress(OSError):
                log_path.chmod(0o600)
            line = smart_compact.status_line(trigger, before_tokens, None, ran=False)
            return RunResult("failed", exit_code=1, error=detail), line
        smart_compact.forget_session(bot_dir)
        smart_compact.record_usage(
            bot_dir,
            engine=job.provider,
            model=job.model,
            session=None,
            tokens=0,
            window=window,
        )
        smart_compact.log_compaction(
            self.settings.data_dir,
            bot_dir,
            bot_id=str(bot.id),
            engine=job.provider,
            model=job.model,
            trigger=trigger,
            before=before_tokens,
            after=0,
            job_id=str(job.id),
            ran=True,
            duration_ms=0,
        )
        log_path.write_text(
            f"Bot-Office: archived Antigravity session for {trigger} compaction (before={before_tokens}, after=0)\n",
            encoding="utf-8",
        )
        with contextlib.suppress(OSError):
            log_path.chmod(0o600)
        line = smart_compact.status_line(trigger, before_tokens, 0, 0)
        return RunResult("succeeded", exit_code=0, final_text=line), line

    def _record_context(self, job: Job, bot: Bot, result: RunResult, trigger: str | None) -> str | None:
        """Save what the turn reported about its context and log its compactions. A compaction turn gets
        its chat line back; a compaction the CLI did by itself inside a turn (the hard limit) gets one too."""
        context = result.context
        if job.provider not in smart_compact.ENGINES or not isinstance(context, dict):
            if trigger and result.status == "succeeded" and job.provider in smart_compact.ENGINES:
                # a compaction turn whose CLI reported nothing (e.g. an unreadable Codex rollout): logged as unknown
                bot_dir = self.memory.bot_dir(bot.id)
                smart_compact.log_compaction(self.settings.data_dir, bot_dir, bot_id=str(bot.id), engine=job.provider,
                                             model=job.model, trigger=trigger, before=None, after=None,
                                             job_id=str(job.id), ran=False, unknown=True)
                return smart_compact.status_line(trigger, None, None, ran=False, unknown=True)
            return None
        bot_dir = self.memory.bot_dir(bot.id)
        before_state = smart_compact.read_state(bot_dir)
        compactions = [c for c in context.get("compactions") or [] if isinstance(c, dict)]
        line = None
        for index, item in enumerate(compactions):
            kind = trigger or (item.get("trigger") if item.get("trigger") in smart_compact.TRIGGERS else "hard")
            before = item.get("before")
            if before is None and index == 0 and before_state.get("engine") == job.provider:
                before = before_state.get("tokens")
            smart_compact.log_compaction(self.settings.data_dir, bot_dir, bot_id=str(bot.id), engine=job.provider,
                                         model=job.model, trigger=kind, before=before, after=item.get("after"),
                                         job_id=str(job.id), duration_ms=item.get("duration_ms"))
            text = smart_compact.status_line(kind, before, item.get("after"), item.get("duration_ms"))
            if trigger:
                line = text
            else:  # the CLI compacted inside the turn (also when the turn then failed)
                with contextlib.suppress(Exception):
                    self.store.add_message(bot.id, "system", text, source=job.source, job_id=job.id)
        if trigger and not compactions:
            smart_compact.log_compaction(self.settings.data_dir, bot_dir, bot_id=str(bot.id), engine=job.provider,
                                         model=job.model, trigger=trigger, before=before_state.get("tokens"),
                                         after=None, job_id=str(job.id), ran=False)
            line = smart_compact.status_line(trigger, None, None, ran=False)
        smart_compact.record_usage(bot_dir, engine=job.provider, model=job.model, session=context.get("session"),
                                   tokens=context.get("tokens"), window=context.get("window"))
        return line if result.status == "succeeded" else None

    def _maybe_compact(self, job: Job, status: JobStatus) -> str:
        """After a finished turn: queue a compaction turn if the bot asked for one (``desk compact``) or its
        context passed the soft threshold, and only at a natural break (smart_compact.decide). Returns why.

        0.12.56: a turn whose prompt asked the bot to decide (smart_compact.nudge) logs its decision: the bot's
        ``desk compact`` / ``desk compact --defer`` answer, or compact by default when it said nothing."""
        assert job.bot_id
        bot = self.store.get_bot(job.bot_id)
        if bot is None:
            return "no bot"
        bot_dir = self.memory.bot_dir(bot.id)
        asked = smart_compact.take_request(bot_dir, str(job.id))
        nudged = smart_compact.take_nudge(bot_dir, str(job.id))
        if (slash_mod.decode_slash(job.slash) or {}).get("trigger"):
            return "a compaction turn"
        if not nudged:
            owed = None if asked else smart_compact.pending(bot_dir)
            if owed:  # usage fixes: a requested compaction a running turn held back runs now
                return self._queue_compaction(job, status, bot, owed, owed=True)
            return self._queue_compaction(job, status, bot, asked)
        if asked and asked.get("defer"):
            decision, by, reason = "defer", "bot", asked.get("reason") or ""
            outcome = "deferred: no early compaction after this turn"
        else:
            decision, by = "compact", "bot" if asked else "default"
            reason = asked.get("reason") if asked else "no answer this turn: compacting is the default"
            outcome = self._queue_compaction(job, status, bot, asked, nudged=True)
        with contextlib.suppress(Exception):
            smart_compact.log_decision(self.settings.data_dir, bot_dir, bot_id=str(bot.id), job_id=str(job.id),
                                       asked=nudged, decision=decision, by=by, reason=reason or "", outcome=outcome)
        log.info("compaction decision of bot %s in job %s: %s by %s (%s): %s", bot.id, job.id, decision, by,
                 reason, outcome)
        return outcome

    def _queue_compaction(self, job: Job, status: JobStatus, bot: Bot, asked: dict | None,
                          nudged: bool = False, owed: bool = False) -> str:
        """Queue the compaction turn (or say why not). *nudged*: the bot was asked this turn and chose (or by
        default got) compact. A refusal is logged with the decision instead of a chat line each turn.

        Usage fixes: a *requested* compaction (the bot asked, or chose or defaulted to compact when nudged) is held
        back only by another turn running: it is queued ahead of every queued turn of the bot, and open question
        or approval cards and tasks in progress do not hold it back. When a turn is running it stays pending
        (smart_compact.set_pending) and runs when that turn ends (*owed*: this is that pending request)."""
        bot_dir = self.memory.bot_dir(bot.id)
        trigger = "bot" if asked else "smart"
        requested = bool(asked) or nudged

        def skipped(why: str) -> str:
            if asked and not nudged and not owed:  # the bot asked: say why it did not happen
                with contextlib.suppress(Exception):
                    self.store.add_message(bot.id, "system", f"Compaction asked by the bot not run: {why}.",
                                           source=job.source)
            return why

        if bot.default_provider not in smart_compact.ENGINES or job.provider != bot.default_provider:
            return skipped("this engine compacts on its own")
        if not owed and (status not in (JobStatus.SUCCEEDED, JobStatus.INCOMPLETE)
                         or (status == JobStatus.INCOMPLETE and not requested)):
            return skipped("the turn did not finish")
        if self._stopping or self.paused():
            return skipped("Bot Office is pausing")
        adapter = self.providers.get(bot.default_provider)
        effective = job.model_copy(update={"cli_access": bot.cli_access, "bot_name": bot.name,
                                           "app_admin": bot.app_admin})
        workspace = self.settings.data_dir / "workspaces" / str(job.id)
        if bot.cli_access != "full" or adapter is None or not getattr(adapter, "_can_resume", lambda j: False)(effective):
            return skipped("the bot has no resumable session (full CLI access only)")
        if not getattr(adapter, "_saved_session", lambda w, j: None)(workspace, effective):
            return skipped("there is no saved session to compact")
        state = smart_compact.read_state(bot_dir)
        same = state.get("engine") == bot.default_provider
        hard, soft = smart_compact.limits(self.store, bot, state)
        # a requested compaction (the bot's or the default) follows the bot-request rules: no smart cooldown or
        # thrash guard, only the two-minute guard and a minimum size
        go, why = smart_compact.decide(
            "bot" if requested else trigger, tokens=state.get("tokens") if same else None, hard=hard,
            settings=smart_compact.get(self.store),
            blockers=self.store.compaction_blockers(bot.id, job.id, requested=requested), last=state.get("last"),
            now=datetime.now(UTC), soft=soft)
        if not go:
            log.info("no early compaction for bot %s after job %s: %s", bot.id, job.id, why)
            return self._compaction_held(bot, job, why, asked, nudged, owed) if requested else skipped(why)
        encoded = slash_mod.encode_slash("compact", "", "raw", trigger=trigger)

        def mark(db, new_job: Job) -> None:
            # checked again inside the enqueue transaction (BEGIN IMMEDIATE): a turn (or, for a smart compaction,
            # a question or task) that arrived since the check above cancels it
            late = self.store.compaction_blockers(bot.id, new_job.id, db=db, requested=requested)
            if late:
                raise _NotABreak(", ".join(late))
            if requested:  # claimed before every queued turn of the bot
                _queue_ahead(db, str(bot.id), str(new_job.id), job.created_at)
            db.execute("UPDATE jobs SET slash=? WHERE id=?", (encoded, str(new_job.id)))
            new_job.slash = encoded
            # the chat shows the result line, not a "/compact" the owner never typed
            db.execute("UPDATE messages SET hidden=1 WHERE job_id=? AND role='user'", (str(new_job.id),))

        try:
            self.turns.post_message(bot, "/compact", source="chat", sender="Bot-Office", prompt="/compact", hook=mark,
                                    kick=False)
        except _NotABreak as exc:
            why = f"not at a natural break: {exc}"
            return self._compaction_held(bot, job, why, asked, nudged, owed) if requested else skipped(why)
        except (TurnError, InboxLimitError) as exc:
            return skipped(f"could not queue it ({exc})")
        if requested:
            smart_compact.clear_pending(bot_dir)
        log.info("queued a %s compaction for bot %s after job %s: %s", trigger, bot.id, job.id, why)
        return "queued"

    def _compaction_held(self, bot: Bot, job: Job, why: str, asked: dict | None, nudged: bool, owed: bool) -> str:
        """Usage fixes: a requested compaction a running turn holds back stays pending and runs when that turn
        ends (one chat line when the bot itself asked); any other refusal (too small, compacted two minutes ago)
        drops it."""
        bot_dir = self.memory.bot_dir(bot.id)
        if not why.startswith("not at a natural break"):
            smart_compact.clear_pending(bot_dir)
            if asked and not nudged and not owed:
                with contextlib.suppress(Exception):
                    self.store.add_message(bot.id, "system", f"Compaction asked by the bot not run: {why}.",
                                           source=job.source)
            return why
        smart_compact.set_pending(bot_dir, (asked or {}).get("reason") or "compact by default (nudge)")
        if asked and not nudged and not owed:
            with contextlib.suppress(Exception):
                self.store.add_message(bot.id, "system", "Compaction asked by the bot waits: another turn is running; "
                                                         "it runs when that turn ends, before any queued turn.",
                                       source=job.source)
        return f"pending ({why})"

    # ---- usage fixes: compact before a wake that follows an idle hour ----
    def _idle_wake_compactions(self) -> None:
        """Before a claim: each queued wake turn (wake-up, routine, watch, bot message) is checked once; if its bot
        has been idle for more than an hour with more than 100k of context (smart_compact.idle_wake_due), a
        compaction turn is queued ahead of it. The cache is cold after an hour, so the wake would re-write the
        whole context; compacting first re-writes a summary instead."""
        marks = ",".join("?" for _ in smart_compact.WAKE_SOURCES)
        with contextlib.closing(self.store._connect()) as db:
            rows = db.execute(f"SELECT id, bot_id, provider, created_at FROM jobs WHERE status='queued' AND "
                              f"bot_id IS NOT NULL AND slash IS NULL AND source IN ({marks})",
                              smart_compact.WAKE_SOURCES).fetchall()
        current = {row["id"] for row in rows}
        self._idle_checked &= current
        for row in rows:
            if row["id"] in self._idle_checked:
                continue
            self._idle_checked.add(row["id"])
            try:
                self._idle_wake_compact(row["id"], row["bot_id"], row["provider"])
            except Exception:
                log.exception("idle-wake compaction check failed for job %s", row["id"])

    def _idle_wake_compact(self, job_id: str, bot_id: str, provider: str) -> str:
        bot = self.store.get_bot(bot_id)
        if bot is None or bot.default_provider not in smart_compact.ENGINES or provider != bot.default_provider:
            return "not an engine Bot Office compacts"
        settings = smart_compact.get(self.store)
        if not settings["smart"]:
            return "smart compaction is off"
        with contextlib.closing(self.store._connect()) as db:
            if db.execute("SELECT 1 FROM jobs WHERE bot_id=? AND (status='running' OR (status='queued' AND slash LIKE "
                          "'%\"trigger\"%')) LIMIT 1", (bot_id,)).fetchone():
                return "busy or already compacting"
            row = db.execute("SELECT MAX(finished_at) AS last FROM jobs WHERE bot_id=? AND started_at IS NOT NULL",
                             (bot_id,)).fetchone()
        if not row or not row["last"]:
            return "no earlier turn"
        idle = (self.clock().astimezone(UTC) - datetime.fromisoformat(row["last"])).total_seconds()
        bot_dir = self.memory.bot_dir(bot.id)
        state = smart_compact.read_state(bot_dir)
        tokens = state.get("tokens") if state.get("engine") == bot.default_provider else None
        if not smart_compact.idle_wake_due(tokens, idle):
            return "not idle long enough or the context is small"
        adapter = self.providers.get(bot.default_provider)
        probe = Job(id=UUID(job_id), prompt="", status=JobStatus.QUEUED, created_at=now(), bot_id=bot.id,
                    provider=bot.default_provider, cli_access=bot.cli_access, bot_name=bot.name,
                    app_admin=bot.app_admin)
        workspace = self.settings.data_dir / "workspaces" / job_id
        if bot.cli_access != "full" or adapter is None or not getattr(adapter, "_can_resume", lambda j: False)(probe) \
                or not getattr(adapter, "_saved_session", lambda w, j: None)(workspace, probe):
            return "no resumable session"
        hard, soft = smart_compact.limits(self.store, bot, state)
        go, why = smart_compact.decide("idle", tokens=tokens, hard=hard, settings=settings, blockers=[],
                                       last=state.get("last"), now=datetime.now(UTC), soft=soft)
        if not go:
            return why
        encoded = slash_mod.encode_slash("compact", "", "raw", trigger="idle")

        def mark(db, new_job: Job) -> None:
            if db.execute("SELECT 1 FROM jobs WHERE bot_id=? AND status='running' LIMIT 1", (bot_id,)).fetchone() \
                    or not db.execute("SELECT 1 FROM jobs WHERE id=? AND status='queued'", (job_id,)).fetchone():
                raise _NotABreak("the wake already started")
            _queue_ahead(db, bot_id, str(new_job.id), None)
            # 1.1.0: background work at the priority of the wake turn it runs ahead of (not the chat 0 it was
            # queued with); like every automatic compaction it never runs on an owner lane (store.claim)
            db.execute("UPDATE jobs SET slash=?, priority=(SELECT priority FROM jobs WHERE id=?) WHERE id=?",
                       (encoded, job_id, str(new_job.id)))
            new_job.slash = encoded
            db.execute("UPDATE messages SET hidden=1 WHERE job_id=? AND role='user'", (str(new_job.id),))

        try:
            self.turns.post_message(bot, "/compact", source="chat", sender="Bot-Office", prompt="/compact", hook=mark,
                                    kick=False)
        except (_NotABreak, TurnError, InboxLimitError) as exc:
            return f"not queued ({exc})"
        log.info("queued an idle-wake compaction for bot %s before job %s (%.0f s idle, %s tokens)", bot_id, job_id,
                 idle, tokens)
        return "queued"

    # ---- 1.2.5: compact an idle bot just before its prompt cache expires ----
    async def _cache_expiry_scan(self) -> list[str]:
        """The run loop's call: the throttle is kept on the loop side, the scan itself (its own database connections)
        runs in a worker thread so it never blocks claiming turns or the owner lanes."""
        if time.monotonic() - self._cache_checked_at < CACHE_SCAN_SECONDS:
            return []
        self._cache_checked_at = time.monotonic()
        return await asyncio.to_thread(self._cache_expiry_compactions, force=True)

    def _cache_expiry_compactions(self, *, force: bool = False) -> list[str]:
        """Once every CACHE_SCAN_SECONDS: each Claude bot whose last model call was 55 minutes ago (the 1-hour prompt
        cache expires at 60; idle_cache_margin_min) gets one compaction turn while the cache is still warm. The
        compaction then reads the context at the cache-read price and writes only a summary, where the next wake
        would have re-written the whole context at the 2x write price (or compacted it on a cold cache, which
        costs the same write). Returns the bots queued (for tests)."""
        if not force and time.monotonic() - self._cache_checked_at < CACHE_SCAN_SECONDS:
            return []
        self._cache_checked_at = time.monotonic()
        started = time.monotonic()
        try:
            return self._cache_scan_body()
        finally:
            took = time.monotonic() - started
            if took > 0.25:
                log.warning("the idle cache-expiry scan took %.0f ms", took * 1000)

    def _cache_scan_body(self) -> list[str]:
        settings = smart_compact.get(self.store)
        if not settings["idle_cache"]:
            return []
        current = self.clock().astimezone(UTC)
        low = (current - timedelta(seconds=smart_compact.CACHE_TTL_SECONDS)).isoformat()  # last_model_call is never later than the end
        with contextlib.closing(self.store._connect()) as db:
            bot_ids = [row["bot_id"] for row in db.execute(
                "SELECT bot_id FROM jobs WHERE bot_id IS NOT NULL AND started_at IS NOT NULL "
                "AND COALESCE(finished_at, started_at)>=? GROUP BY bot_id "
                "HAVING MAX(CASE WHEN status='running' THEN 1 ELSE 0 END)=0",
                (low,)).fetchall()]
        queued: list[str] = []
        for bot_id in bot_ids:
            try:
                if self._cache_compact(bot_id, settings, current) == "queued":
                    queued.append(bot_id)
            except Exception:
                log.exception("cache-expiry compaction check failed for bot %s", bot_id)
        return queued

    def _cache_compact(self, bot_id: str, settings: dict, current: datetime) -> str:
        """Queue the compaction for *bot_id* if it is idle, its cache is in the window and it pays; why not otherwise."""
        bot = self.store.get_bot(bot_id)
        if bot is None or bot.default_provider not in smart_compact.CACHE_ENGINES or bot.cli_access != "full":
            return "not an engine that charges for cache writes"
        with contextlib.closing(self.store._connect()) as db:
            last = db.execute("SELECT provider FROM jobs WHERE bot_id=? AND started_at IS NOT NULL "
                              "ORDER BY COALESCE(finished_at, started_at) DESC LIMIT 1", (bot_id,)).fetchone()
            called = last_model_call(db, bot_id)
            if not last or called is None or last["provider"] != bot.default_provider:
                return "no earlier turn"
            idle = (current - called).total_seconds()
            if not smart_compact.cache_due(idle, settings):
                return "the cache is not about to expire"
            # one per idle period: a compaction (or a failed one) after the last real turn is the period's
            if db.execute("SELECT 1 FROM jobs WHERE bot_id=? AND slash LIKE '%\"trigger\"%' AND started_at IS NOT NULL "
                          "AND started_at>=COALESCE((SELECT MAX(COALESCE(finished_at, started_at)) FROM jobs WHERE bot_id=? "
                          "AND started_at IS NOT NULL AND (slash IS NULL OR slash NOT LIKE '%\"trigger\"%')), '') "
                          "LIMIT 1", (bot_id, bot_id)).fetchone():
                return "already compacted in this idle period"
            if db.execute("SELECT COUNT(*) FROM jobs WHERE slash LIKE ? AND created_at>=?",
                          (f"%{smart_compact.CACHE_SLASH_MARK}%", (current - timedelta(hours=1)).isoformat())).fetchone()[0] >= settings["idle_cache_per_hour"]:
                return "rate limit"
            horizon = (current + timedelta(seconds=smart_compact.CACHE_TTL_SECONDS)).isoformat()
            if db.execute("SELECT 1 FROM jobs WHERE bot_id=? AND (status='running' OR (status='queued' AND "
                          "(not_before IS NULL OR not_before<=? OR failure_kind='usage_limit'))) LIMIT 1",
                          (bot_id, horizon)).fetchone():
                return "a turn is running, queued (or parked on a usage limit) or due within the hour"
        if self._routine_due(bot_id, current, smart_compact.CACHE_TTL_SECONDS):
            return "a routine is due within the hour"
        # queued turns were judged above (only ones due after the cache is gone remain); an open question or approval
        # card stays in the database and the compaction summary keeps it (COMPACT_POLICY); a pending steer, or a
        # task in progress (mid-task), does hold it back
        blockers = [why for why in self.store.compaction_blockers(bot_id)
                    if why not in ("a question is open", "an approval is pending", "another turn is queued or running")]
        bot_dir = self.memory.bot_dir(bot.id)
        state = smart_compact.read_state(bot_dir)
        same = state.get("engine") == bot.default_provider
        tokens = state.get("tokens") if same else None
        # 1.2.5: live's compaction ladder (1.1.5) wins where they meet: a bot that chose to keep its context to a
        # later rung (+50k deferral) is not compacted behind its back
        deferred = state.get("defer_until_tokens") if same else None
        if isinstance(deferred, int) and not isinstance(deferred, bool) and deferred > 0:
            return "the bot deferred its compaction to a later rung"
        go, why = smart_compact.decide("cache", tokens=tokens, hard=0, settings=settings, blockers=blockers,
                                       last=state.get("last"), now=current)
        if not go:
            return why
        adapter = self.providers.get(bot.default_provider)
        probe = Job(id=uuid4(), prompt="", status=JobStatus.QUEUED, created_at=now(), bot_id=bot.id,
                    provider=bot.default_provider, cli_access=bot.cli_access)
        if adapter is None or not getattr(adapter, "_can_resume", lambda j: False)(probe) \
                or not getattr(adapter, "_saved_session", lambda w, j: None)(
                    self.settings.data_dir / "workspaces" / str(probe.id), probe):
            return "no resumable session"
        encoded = slash_mod.encode_slash("compact", "", "raw", trigger="cache")

        def mark(db, new_job: Job) -> None:
            # inside the enqueue transaction: nothing may have been queued or started for the bot meanwhile, no
            # steer or task appeared, and the cache is still warm (store.cache_hold)
            held = cache_hold(db, bot_id, str(new_job.id), current)
            if held:
                raise _NotABreak(held)
            # 1.2.5: background work (a wake-up's priority, never the owner's chat 0); like every automatic compaction
            # it never runs on an owner lane (store.claim)
            db.execute("UPDATE jobs SET slash=?, priority=? WHERE id=?",
                       (encoded, SOURCE_PRIORITY["wakeup"], str(new_job.id)))
            new_job.slash = encoded
            db.execute("UPDATE messages SET hidden=1 WHERE job_id=? AND role='user'", (str(new_job.id),))

        try:
            # kick=False (1.1.0): an automatic compaction never wakes the run loop for an owner lane
            self.turns.post_message(bot, "/compact", source="chat", sender="Bot-Office", prompt="/compact", hook=mark,
                                    kick=False)
        except (_NotABreak, TurnError, InboxLimitError, MessageHeldError) as exc:
            return f"not queued ({exc})"
        log.info("queued a cache-expiry compaction for bot %s (%.0f s idle, %s tokens)", bot_id, idle, tokens)
        return "queued"

    def _routine_due(self, bot_id: str, current: datetime, seconds: int) -> bool:
        """An enabled routine of the bot fires within the next *seconds*."""
        routines = [r for r in self.store.list_routines(bot_id) if r.enabled]
        minute = current.replace(second=0, microsecond=0)
        for routine in routines:
            for ahead in range(1, seconds // 60 + 1):
                with contextlib.suppress(ValueError):
                    if cron_matches(routine.cron, to_cron_time(minute + timedelta(minutes=ahead))):
                        return True
        return False

    def _record_refusals(self, job: Job) -> None:
        """fix3 #4: what the gate, the shims and the pre-push check refused a job with no bot (it
        cannot wait for an approval), from <workspace>/.bot-office-refused.jsonl, as Needs-you notices."""
        path = self.settings.data_dir / "workspaces" / str(job.id) / git_guard.REFUSED_FILE
        text = safefs.read_text(path, default="", limit=64 * 1024)
        for line in text.splitlines()[:20]:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                self.rules.log_refusal(job, str(item.get("what") or ""), str(item.get("why") or ""),
                                       str(item.get("kind") or ""))
        if text:
            with contextlib.suppress(OSError):
                path.unlink()

    def _finish(
        self,
        job: Job,
        workspace: Path,
        status: JobStatus,
        *,
        exit_code: int | None = None,
        log_path: Path,
        error: str | None = None,
        result: RunResult | None = None,
        retryable: bool = True,
    ) -> None:
        reply = workspace / "reply.txt"
        kind = result.failure_kind if result and status != JobStatus.SUCCEEDED else None
        reset = result.retry_at if result else None
        sink = self._sinks.get(str(job.id))
        if sink is not None:
            with contextlib.suppress(Exception):
                sink.flush()  # before a re-queue clears the draft
        # full audit copy: the model's reply.txt, else the assembled stream text. A reply.txt already posted
        # with a reply a steer superseded (0.12.76) and not written since is not this reply
        posted_mark = self._reply_marks.get(str(job.id))
        stale = bool(result and result.reply_file_stale) or (
            posted_mark is not None and _file_mark(reply) == posted_mark)
        audit = self._read_text(reply, 10**9).strip() if job.bot_id and not stale else ""
        if not audit and sink is not None:
            audit = sink.assembled
        compact_line = self._compact_lines.get(str(job.id)) if status == JobStatus.SUCCEEDED else None
        if compact_line:
            audit = compact_line  # a compaction turn reports one line, never the checkpoint's "OK"
        with contextlib.suppress(OSError):
            log_path.chmod(0o600)
        # 1.0.20.2: the provider answered with a real model call (also when the bot then says not done); a
        # compaction turn or a run that reported no tokens proves nothing about the usage limit
        turn_slash = slash_mod.decode_slash(job.slash)
        compaction = bool(compact_line) or bool(
            job.provider in smart_compact.ENGINES and (turn_slash or {}).get("trigger"))
        ran = status == JobStatus.SUCCEEDED and not compaction and _used_tokens(result)
        outcome = None
        verified, evidence = None, ""  # 0.12.16: did a done say how it was checked (failures.judge_evidence)
        stated = ("", "")  # the status line the bot ended with, if any (state, reason)
        if status == JobStatus.SUCCEEDED:
            # a finished run is not a finished task: the bot says so on its last line
            audit, state, reason = failures.split_status(audit)
            state, reason = self._waiting_for_bot(job, audit, state, reason)
            # 1.2.2: a quiet "nothing new" is not a finished turn when a started gate failed or is still running
            if state == "done" and quiet.nothing_new(reason):
                from . import gate_status
                blocked = gate_status.blocking_reason(workspace)
                if blocked:  # 1.2.3: the reason names the file (or the live/candidate pair) that refused it
                    state, reason = "not_done", f"a started release or gate failed or is still in progress ({blocked})"
            if state != "unverified":
                stated = (state, reason)
            outcome = f"{state}: {reason}" if reason and state != "done" else state
            verified, evidence = failures.judge_evidence(state, reason)
            if state in failures.NOT_DONE_LABELS:
                status, kind = JobStatus.INCOMPLETE, failures.INCOMPLETE
                error = f"{failures.NOT_DONE_LABELS[state]}: {reason or 'no reason given'}"
        # 0.12.76: the audit copy and another bot's inbox copy hold every reply of the turn, also those
        # posted mid-turn (a steer superseded them); the turn's status is the last reply's own
        early = self._early_replies.get(str(job.id), [])
        full = "\n\n".join([*early, audit] if audit else early)
        probe = bool(result and result.login_probe) and status == JobStatus.FAILED
        usage_park = False
        if probe:  # 1.0.2: an unanswered login probe has its own budget, never a provider-error retry
            next_try = failures.login_probe_retry_at(job.probe_attempts, now())
            cap = failures.LOGIN_PROBE_MAX_PER_HOUR
        else:
            retries_done = job.attempts
            if kind == failures.USAGE_LIMIT and status == JobStatus.FAILED:
                # 1.0.20.2: each early release (store.release_usage_parked) refunds one usage-limit retry
                try:
                    retries_done = max(job.attempts - self.store.usage_releases(job.id), 0)
                except Exception:
                    log.exception("could not count the usage-limit releases of job %s", job.id)
            next_try = failures.retry_at(kind, retries_done, reset, now()) if status == JobStatus.FAILED and kind and retryable else None
            # 1.1.2: usage-limit parks have their own hourly bucket (store.requeue), never the shared one
            usage_park = kind == failures.USAGE_LIMIT and status == JobStatus.FAILED
            if usage_park and reset is not None:
                with contextlib.suppress(Exception):
                    weekly_pacing.record_usage_hit(self.store, job.provider, reset)
            cap = failures.USAGE_PARK_MAX_PER_HOUR if usage_park else self.settings.max_retries_per_hour
        if sink is not None:
            self._queue_pending_steers(job.id, sink)  # before the terminal state a client may poll
        if next_try is not None:
            # the re-queue and its retry event commit together (store.requeue)
            if self.store.requeue(job.id, next_try, kind, error=error, reply_text=full or None,
                                  max_per_hour=cap, login_probe=probe,
                                  event_error=failures.clip(error), usage=result.usage if result else None):
                if sink is not None:
                    sink.seq = self.store.last_event_seq(job.id)
                    self._queue_pending_steers(job.id, sink)
                # same row, same job_id: the chat placeholder stays; the stream switches attempts
                # (1.0.2: a quiet retry, e.g. an unanswered login probe, posts no failure line)
                if job.bot_id and not (result and result.quiet_retry):
                    with contextlib.suppress(Exception):
                        self._record_outcome(job, workspace, status, log_path, error, audit,
                                             kind=kind, reset=reset, next_try=next_try, stated=stated)
                return
            if probe:  # worded like the last attempt (cli._run), then why it stopped early
                error = (f"{error}{failures.login_probe_gave_up(job.execution + 1)} (not retried: limit of {cap} "
                         "login-status re-queues per hour reached)")
            elif usage_park:
                error = f"{error or kind} (not retried: limit of {cap} usage-limit re-queues per hour reached)"
            else:
                error = f"{error or kind} (not retried: limit of {cap} automatic retries per hour reached)"
        self.store.finish(
            job.id,
            status,
            exit_code=exit_code,
            log_path=str(log_path),
            error=error,
            reply_path=str(reply) if job.bot_id and reply.is_file() else None,
            reply_text=full or None,
            failure_kind=kind,
            usage=result.usage if result else None,
            outcome=outcome, verified=verified, evidence=evidence,
        )
        if ran and job.started_at is not None:
            self._release_usage_parked(job)
        if job.bot_id and status != JobStatus.CANCELLED:  # a turn the owner stopped leaves nothing to resume
            from . import run_watch
            with contextlib.suppress(Exception):
                run_watch.auto_watch(self.assignments, job, f"BOT-OFFICE-STATUS: {stated[0]} — {stated[1]}" if stated[0] else (outcome or str(status)))
        if sink is not None:
            self._queue_pending_steers(job.id, sink)
        if job.bot_id and self.store.get_bot(job.bot_id):
            with contextlib.suppress(Exception):
                self._log_work(job, status, audit or error or "")
        agent_message = self.store.agent_message_for_job(job.id)
        if agent_message and agent_message.get("reply_to"):
            # 0.11.10: this turn read another bot's answer to a steer; the answer needs no answer back
            agent_message = None
        if agent_message:
            self._reply_to_sender(agent_message, job, job.id, workspace, status, full, error, kind)
        elif job.bot_id and job.source == "inbox" and job.continued_from:
            try:
                self._copy_continued_reply(job, workspace, status, full, error, kind)
            except Exception:
                log.exception("could not copy the reply of inbox continuation %s to its sender", job.id)
        if job.bot_id:
            with contextlib.suppress(Exception):
                self._record_outcome(job, workspace, status, log_path, error, audit, kind=kind, reset=reset,
                                     stated=stated)
            if status == JobStatus.INCOMPLETE and stated[0] == "not_done":
                try:
                    self._auto_continue(job)
                except Exception:
                    log.exception("could not decide auto-continue for job %s", job.id)
                    with contextlib.suppress(Exception):
                        self.store.set_auto_decision(job.id, "error")
                        self.store.add_message(job.bot_id, "system", AUTO_CONTINUE_FAILED, source=job.source)
        self._settle(job)
        if job.bot_id and job.origin_job_id:
            with contextlib.suppress(Exception):
                self.rules.resume_ended(job)
        if job.bot_id:
            self._wake_for_replies(job.bot_id)
        if job.bot_id:
            try:
                self._maybe_compact(job, status)
            except Exception:
                log.exception("could not decide an early compaction after job %s", job.id)
        if sink is not None:
            sink.on_reply = None  # the turn is over: its closing final is a record, never a reply to post
            with contextlib.suppress(Exception):
                sink.emit("final", text=audit)
                sink.emit("done", status=status.value, exit_code=exit_code, error=error)

    def _release_usage_parked(self, job: Job) -> None:
        """1.0.20.2 (Bot-Office#13): *job* made a real model call on its provider and model, so that usage limit is
        back before the reset time the provider gave. Jobs parked on it before *job* started are released now
        (staggered; store.release_usage_parked). Never raises into _finish."""
        try:
            released = self.store.release_usage_parked(job.provider, job.model, started_at=job.started_at,
                                                       after_job=job.id)
        except Exception:
            log.exception("could not release jobs parked on the %s usage limit", job.provider)
            return
        if released:
            log.info("%s usage is back (a turn succeeded): released %d job(s) parked on its usage limit",
                     job.provider, released)
        with contextlib.suppress(Exception):
            weekly_pacing.release_held(self.store, provider=job.provider)

    def _reply_to_sender(self, agent_message: dict, job: Job, chat_job_id: UUID | str, workspace: Path,
                         status: JobStatus, full: str, error: str | None, kind: str | None) -> bool:
        """Copy the reply of *job*, which answered another bot's *agent_message*, into the sender's chat (under
        *chat_job_id*: the message's turn) and wake the sender. Returns whether both bots still exist.
        1.0.20.3 (Bot-Office#11): the copy is always posted, but a reply with no content (empty, "(no reply)", a
        quiet status-only line) wakes no one, and a further reply joins the sender's queued reply wake-up instead
        of adding one (both decided in ``assignments.wake_for_replies``)."""
        sender = self.store.get_bot(agent_message["from_bot"])
        target = self.store.get_bot(agent_message["to_bot"])
        if not (sender and target):
            return False
        if status == JobStatus.SUCCEEDED:
            text = full
        elif status == JobStatus.INCOMPLETE:
            text = f"Message {error[0].lower()}{error[1:]}" + (f"\n\n{full}" if full else "")
        else:
            # only the kind: the target's error text stays out of another bot's context
            text = f"Message failed ({failures.KIND_LABELS.get(kind or '', kind or status.value)})."
        ids: list[str] = []
        if status in (JobStatus.SUCCEEDED, JobStatus.INCOMPLETE) and text:
            # the reply's images travel with the copy, into the receiving bot's own store
            # (same limits and validation as a normal reply); attached markup is removed
            try:
                text, ids = attachments.collect_outgoing(
                    self.settings.data_dir, sender.id, workspace, full, text,
                    self.store.attachment_references(), source_bot_id=target.id,
                    private_dir=self.settings.private_dir)
            except Exception:
                log.exception("Could not collect images for the inbox copy of job %s", job.id)
        # dropped if the sender's ask ("to <target>" row of this job) was archived by an edit
        with self.store.chat_lock:
            if self.store.publish_outcome(sender.id, chat_job_id, "assistant", text or "(no reply)",
                                          sender=f"from {target.name}", source="inbox",
                                          attachments=ids) is not None and ids:
                with contextlib.suppress(Exception):
                    _image_index(self.store, sender)
        # the reply wakes the bot that asked (once; not while it is running: its turn end asks again; 1.0.20.3:
        # not for a reply with no content, and merged into a reply wake-up already queued)
        self._wake_for_replies(sender.id)
        return True

    def _copy_continued_reply(self, job: Job, workspace: Path, status: JobStatus, full: str, error: str | None,
                              kind: str | None) -> None:
        """1.0.16: a continuation of an inbox turn (another bot's message) that ended not_done. That turn's reply
        already went back to the sender as usual; this turn's reply goes back too, through the same routing (a
        "from <bot>" row under the message's turn, then a reply wake-up of the sender), found through the chain
        root (continued_from) and its agent message. Only a reply the bot wrote (succeeded / incomplete): a
        continuation that failed or was stopped adds nothing, the sender keeps the interim reply. Skipped when
        the root message is gone, and at most once per continuation (agent_message_followups)."""
        if status not in (JobStatus.SUCCEEDED, JobStatus.INCOMPLETE) or not job.continued_from:
            return
        agent_message = self._inbox_chain_message(job.continued_from)
        if not agent_message:
            return
        if not self.store.claim_reply_follow_up(job.id, agent_message["id"]):
            return
        self._reply_to_sender(agent_message, job, agent_message["job_id"], workspace, status, full, error, kind)

    def _inbox_chain_message(self, job_id: UUID | str) -> dict | None:
        """1.0.16: the other bot's message an inbox chain answers: *job_id*'s own, else that of the turn it
        continued, walking back. An owner steer restarts the chain at the steered continuation (its
        continued_from still names the turn before), so the walk finds the original message through it. None
        for a turn that is not answering a bot (bridge, API, inbox file) or that read an answer to a steer."""
        seen: set[str] = set()
        current: str | None = str(job_id)
        while current and current not in seen and len(seen) < 200:
            seen.add(current)
            message = self.store.agent_message_for_job(current)
            if message:
                return None if message.get("reply_to") else message
            turn = self.store.get(current)
            current = str(turn.continued_from) if turn and turn.continued_from else None
        return None

    # a reason that names the wait for another bot's reply (the bot's own words for it)
    _BOT_WAIT = re.compile(r"\b(?:repl(?:y|ies|ied)|asynchronous\w*|bot-msg|another bot|other bot|"
                           r"hear(?:ing)? back|comes? back|arrives?)\b", re.IGNORECASE)
    # a reason that addresses the owner is never rewritten
    _OWNER_WORDS = re.compile(r"\?|\b(?:you|your|owner|user|approv\w*|decid\w*|choos\w*|pick|confirm\w*)\b", re.IGNORECASE)

    def _waiting_for_bot(self, job: Job, reply: str, state: str, reason: str) -> tuple[str, str]:
        """0.11.12: a turn whose only outstanding item is another bot's reply is not blocked and does not
        need the owner. When the bot ends not_done / waiting_on_user / waiting_on_bot with a message to
        another bot still unanswered, a status that names that wait (or waiting_on_bot) and nothing for the
        owner (no phrase asking them, no question card, no approval), it is a normal finish: ``done`` for a
        chat turn, ``waiting_on_bot`` for a task turn. The reply then wakes the bot (``wake_for_replies``).
        Anything that asks the owner, and ``blocked``, are left as the bot said."""
        if state not in ("not_done", "waiting_on_user", "waiting_on_bot") or not job.bot_id:
            return state, reason
        names = self.store.outstanding_bot_replies(job.id)
        if not names or self.store.pending_approval(job.id) or "```ask" in reply \
                or self.store.has_open_question(job.id):
            return state, reason
        if state != "waiting_on_bot" and self._OWNER_WORDS.search(reason):
            return state, reason
        if autocontinue.needs_user_phrase(reply, reason):
            return state, reason
        named = any(name.lower() in reason.lower() for name in names)
        if state != "waiting_on_bot" and not (named or self._BOT_WAIT.search(reason)):
            return state, reason
        if job.assignment_id:
            return "waiting_on_bot", reason
        return "done", reason

    def _requeue_cancelled_replies(self) -> None:
        """1.0.20.4 (review #3): a reply wake-up cancelled before it started (task gate, stop, cleanup) does not
        lose its replies: they are made unwoken again and each bot concerned is asked to wake for them."""
        try:
            bots = self.assignments.requeue_cancelled_replies()
        except Exception:
            log.exception("could not requeue the replies of cancelled reply wake-ups")
            return
        for bot_id in bots:
            self._wake_for_replies(bot_id)

    def _wake_for_replies(self, bot_id: UUID | str) -> None:
        try:
            self.assignments.wake_for_replies(bot_id)
        except Exception:
            log.exception("could not wake bot %s for a bot reply", bot_id)

    def _auto_continue(self, job: Job) -> str:
        """0.11.10: a turn that ended ``not_done`` is continued in the same session when
        ``continuation.decide`` says so (the same rules as the task loop). Not for assignment turns (the
        loop decides those) or watcher turns, nor a turn whose chat line an edit withdrew.
        A message the owner steered into the turn starts a new chain. Decided once per job (a second
        call returns "already decided"). Returns the decision code.

        1.0.16, inbox turns that answer another bot's message (not bridge, API or inbox-file turns): continued
        like routine and wake-up turns (auto_kind 'chat', so pacing.py paces it at claim). The hourly inbox caps
        do not apply to continuations: they are not checked when one is queued, nor counted against later messages.
        The message is not delivered again (the continue prompt only) and no new bot message is created; the
        not_done reply went back to the sender as usual, and each continuation's reply follows it there
        (_copy_continued_reply, through the chain root's agent message)."""
        assert job.bot_id
        if job.assignment_id or job.source not in AUTO_CONTINUE_SOURCES:
            return "not eligible"
        if job.source == "inbox" and not self._inbox_chain_message(job.id):
            # only another bot's message: its reply goes back to that bot (bridge, API, inbox files: no one to copy to)
            return "not eligible"
        if not self.store.claim_auto_decision(job.id):
            return "already decided"
        bot = self.store.get_bot(job.bot_id)
        line = self.store.job_message(job.bot_id, job.id)
        if bot is None or line is None or line.archived_at is not None:
            self.store.set_auto_decision(job.id, "withdrawn")
            return "withdrawn"
        settings = continuation.get(self.store)
        steered = self.store.delivered_steers(job.id) > 0
        number = 1 if steered else job.continue_count + 1
        root = job.id if steered or not job.continued_from else job.continued_from
        finished = self.store.get(job.id) or job
        # the turns in a row since the owner last spoke: the chain from its root (the owner's turn)
        run = ([(finished.reply_text or "", (finished.outcome or "").partition(": ")[2])] if steered
               else self.store.chain_turns(root, finished.created_at))
        decision = continuation.decide(settings, continuation.Turn(
            path="chat", state="not_done", run=run, automatic=number - 1, chat_only=bot.chat_only,
            question_open=self.store.has_open_question(job.id), approval_pending=self.store.pending_approval(job.id),
            owner_waiting=self.store.user_turn_waiting(bot.id)))
        # the marker stays "deciding" until the stop line or the queued continuation is written, in
        # the same transaction, so a crash in between is recovered at start (fail_stale_decisions)
        if not decision.go:
            self.store.record_stop_decision(job.id, decision.code, bot.id, continuation.chat_stop_line(decision),
                                            source=job.source)
            return decision.code
        text = AUTO_CONTINUE_LINE.format(n=number)  # 1.0.14: no chat limit, so no "n of max"

        def mark(db, new_job: Job) -> None:
            db.execute("UPDATE jobs SET auto_decision=? WHERE id=?", (decision.code, str(job.id)))
            db.execute("UPDATE jobs SET continue_count=?, continued_from=?, auto_kind='chat' WHERE id=?",
                       (number, str(root), str(new_job.id)))
            # the owner sees the working bubble carry on ("continuing, turn n"), not these lines
            db.execute("UPDATE messages SET hidden=1 WHERE job_id=? AND role='user' AND sender='Bot-Office'",
                       (str(new_job.id),))
            db.execute("UPDATE messages SET hidden=1 WHERE job_id=? AND role='system' AND text LIKE 'Not done%'",
                       (str(job.id),))
            # 0.12.24: the not_done turn's reply is a step of the work, not a message to the owner: it
            # stays on the job (Activity), and the turn that finishes reports the whole task
            autocontinue.interim_reply(db, str(job.id))
            # 0.12.73 (review): a resume turn that ended not_done before it reached its approved step hands the
            # still-valid grant to the continuation, which is the same task in the same session: the step runs
            # there, not lost and not carded again. The continuation becomes a resume turn of the same origin.
            if job.origin_job_id and db.execute(
                    "UPDATE approvals SET resume_job_id=? WHERE resume_job_id=? AND status='approved' AND "
                    "grant_expires_at>?", (str(new_job.id), str(job.id), now().isoformat())).rowcount:
                db.execute("UPDATE jobs SET origin_job_id=? WHERE id=?", (str(job.origin_job_id), str(new_job.id)))

        try:
            # routine_id: a continuation of a routine run is still that routine's run (a strict routine stays strict)
            self.turns.post_message(bot, text, source=job.source, sender="Bot-Office",
                                    routine_id=self.store.job_routine_id(job),
                                    prompt=(AUTO_CONTINUE_INBOX_PROMPT if job.source == "inbox"
                                            else AUTO_CONTINUE_PROMPT).format(n=number), hook=mark,
                                    continuation=True)  # paced by pacing.py, not by the inbox caps
        except TurnError as exc:
            self.store.add_message(bot.id, "system", f"Could not continue automatically: {exc}", source=job.source)
            self.store.set_auto_decision(job.id, "error")
            return "error"
        return "continued"

    def _log_work(self, job: Job, status: JobStatus, result: str) -> None:
        assert job.bot_id
        moment = to_cron_time(self.clock()).strftime("%Y-%m-%d %H:%M ET")
        result, _, _ = failures.split_status(result)
        paragraphs = [p for p in re.split(r"\n\s*\n", result.strip()) if p.strip()]
        asked = " ".join(job.prompt.split())[:100]
        answered = " ".join(paragraphs[-1].split())[:500] if paragraphs else "(no reply)"
        events, count = self.store.job_assignment_events(job.id)
        summary = ", ".join(f"{(row['assignment_id'] or 'unknown')[:8]} {row['kind']}" for row in events)
        if count > len(events):
            summary += f", and {count - len(events)} more"
        self.memory.append_worklog(job.bot_id, f"{moment} · {status.value} · {job.source} · {asked} → {answered}"
                                   + (f" · tasks: {summary}" if summary else ""))

    def _post_steered_reply(self, job: Job, workspace: Path, text: str) -> bool:
        """0.12.76: post a reply the turn had finished when a steer reached it. Claude runs a steer that
        lands after its result as a further turn of the same process, and other engines resume or restart
        after one; either way only the turn's last reply used to be posted, so the earlier one (which the
        bot then refers to) never reached the chat. Posted as an ordinary reply of this job: in the chat,
        in history.md, never hidden as an interim step. Raises if it could not be posted (the reply then
        stays the turn's final text). Returns whether anything was shown (a status line alone is not)."""
        assert job.bot_id
        key = str(job.id)
        reply = workspace / "reply.txt"
        mark = _file_mark(reply)
        if mark is not None and mark != self._reply_marks.get(key):
            written = self._read_text(reply, 10**9).strip()  # the bot wrote the reply it wanted shown
            if written:
                text = written
        if mark is not None:
            self._reply_marks[key] = mark
        audit = failures.split_status(text)[0].strip()
        if not audit:
            return False  # only a status line: nothing for the owner to read
        cut = max(0, len(audit) - REPLY_LIMIT)
        shown = audit[:REPLY_LIMIT].strip()
        ids: list[str] = []
        try:
            shown, ids = attachments.collect_outgoing(
                self.settings.data_dir, job.bot_id, workspace, audit, shown,
                self.store.attachment_references(), private_dir=self.settings.private_dir,
            )
        except Exception:
            log.exception("Could not collect outgoing images for job %s", job.id)
        from . import questions
        shown, cards = questions.extract(shown)
        shown = house_style.tidy_reply(shown)
        with self.store.chat_lock:
            if self.store.publish_outcome(job.bot_id, job.id, "assistant", shown, source=job.source,
                                          attachments=ids, cut_chars=cut) is None:
                return False  # the turn was archived by an edit
            for card in cards[-1:]:
                self._ask_card(job, card)
        if ids:
            with contextlib.suppress(Exception):
                bot = self.store.get_bot(job.bot_id)
                if bot:
                    _image_index(self.store, bot)
        self._early_replies.setdefault(key, []).append(audit)
        log.info("posted the reply of job %s that a steer superseded", job.id)
        return True

    def _ask_card(self, job: Job, card: dict) -> None:
        """An ```ask fence's card; a sub-bot's goes to its lead instead (ask_route). If that message
        cannot be sent, the owner gets the card as before, so the question is never lost."""
        from . import ask_route, questions
        try:
            if ask_route.route(self.store, self.turns, job, card, mode="queue") is not None:
                return
        except (TurnError, ValueError) as exc:
            log.warning("could not route the question of job %s to its lead (%s); making a card", job.id, exc)
        questions.create(self.store, job.bot_id, job.id, card)

    @staticmethod
    def _read_text(path: Path, limit: int) -> str:
        """reply.txt, WORKING.md, the log: never through a link (a bot could point reply.txt at
        the token and have it posted in chat)."""
        try:
            return safefs.read_text(path, limit=limit)
        except OSError:
            return ""

    def _record_outcome(
        self,
        job: Job,
        workspace: Path,
        status: JobStatus,
        log_path: Path,
        error: str | None,
        audit: str = "",
        *,
        kind: str | None = None,
        reset: datetime | None = None,
        next_try: datetime | None = None,
        stated: tuple[str, str] = ("", ""),
    ) -> None:
        assert job.bot_id
        if not self.store.get_bot(job.bot_id):
            return  # bot was deleted while the job ran; do not recreate its data
        working = workspace / WORKING_FILE
        if safefs.is_file(working):
            # bounded working state survives compaction and session loss, even after a failed
            # turn; dropped if an edit archived the turn, and snapshotted so an edit can roll it back
            # the ⟦date · age · by⟧ tags shown in the workspace are never stored (freshness)
            with self.store.chat_lock:
                before = self.memory.read_working(job.bot_id)
                # read with room for the tags; only the runaway hard limit applies to the stripped text
                text = cap_working(freshness.strip(self._read_text(working, 2 * MAX_MEMORY_BYTES), before))
                if text != before and self.store.snapshot_working(job.bot_id, job.id, before):
                    bot = self.store.get_bot(job.bot_id)
                    self.memory.write_working(job.bot_id, text, who=bot.name if bot else "a bot")
        if status not in (JobStatus.SUCCEEDED, JobStatus.INCOMPLETE):
            if status in (JobStatus.CANCELLED, JobStatus.NEEDS_LOGIN):
                line = f"Job {status.value}: {failures.clip(error) or status.value}"
            else:
                engine = ENGINE_LABELS.get(job.provider, job.provider)
                line = failures.failure_line(engine, kind or failures.PROVIDER_ERROR, error, reset, next_try, self.clock())
            partial = audit[:REPLY_LIMIT].strip()
            if partial:
                # never drop the provider's own (partial or final) words
                line += f"\n\n---\n{partial}"
            self.store.publish_outcome(job.bot_id, job.id, "system", line, source=job.source,
                                       cut_chars=max(0, len(audit) - REPLY_LIMIT))
            return
        if status == JobStatus.SUCCEEDED and self._compact_lines.get(str(job.id)):
            # 0.12.54: a compaction turn is machinery: one system line (trigger, before -> after tokens)
            self.store.publish_outcome(job.bot_id, job.id, "system", self._compact_lines[str(job.id)], source=job.source)
            return
        # chat shows a truncated copy and says so (cut_chars); the job keeps it all (GET /v1/jobs/{id})
        cut = max(0, len(audit) - REPLY_LIMIT)
        text = audit[:REPLY_LIMIT].strip()
        from_reply = bool(text)  # the bot's own words (not a status-only line or the log tail)
        if not text and stated[0]:
            # a reply that was only a status line: say that, never the raw log tail
            state, reason = stated
            text = (f"Done — {reason}" if reason else "Done.") if state == "done" else (
                f"({state}: {reason})" if reason else f"({state})")
        sink = self._sinks.get(str(job.id))
        if not text and sink is not None and sink.streamed:
            # 0.12.24: a streaming engine's log is its step-by-step output, never a chat message
            text = "(no reply; the steps are in Activity)"
        if not text:
            log_text = self._read_text(log_path, 10**7).split("\n--- stderr ---\n")[0]
            text = log_text.strip()[-LOG_FALLBACK_LIMIT:] or "(no reply)"
            if len(log_text.strip()) > LOG_FALLBACK_LIMIT:
                text = (f"(no reply; only the last {LOG_FALLBACK_LIMIT:,} of {len(log_text.strip()):,} characters of "
                        f"the log are shown)\n{text}")
        # Image file work happens before the lock; if an edit archives the turn meanwhile the
        # new files stay unreferenced and the TTL prune removes them.
        ids: list[str] = []
        try:
            text, ids = attachments.collect_outgoing(
                self.settings.data_dir, job.bot_id, workspace, audit, text,
                self.store.attachment_references(), private_dir=self.settings.private_dir,
            )
        except Exception:
            log.exception("Could not collect outgoing images for job %s", job.id)
        from . import questions
        text, cards = questions.extract(text)
        if from_reply:
            # 0.12.37: the chat copy loses a leading header, bold labels and a filler closing (house_style);
            # the job keeps the reply as written
            text = house_style.tidy_reply(text)
        # quiet updates: on a turn the owner did not start, "done — nothing new" posts nothing (stored hidden;
        # the job keeps the reply), a status-only "done" or a repeat of the open ask is shown but not unread (quiet.py)
        try:
            loudness = quiet.decide(self.store, job, data_dir=self.settings.data_dir, state=stated[0],
                                    reason=stated[1], from_reply=from_reply, has_card=bool(cards),
                                    has_files=bool(ids), workspace_dir=workspace)
        except Exception:
            log.exception("could not decide how to post job %s; posting it as usual", job.id)
            loudness = "show"
        # The chat message and the memory write are published together under the chat
        # lock, so an edit either archived this turn first (both are skipped; the job
        # keeps the reply) or commits after both.
        with self.store.chat_lock:
            if self.store.publish_outcome(
                job.bot_id, job.id, "assistant", text, source=job.source, attachments=ids, cut_chars=cut,
                quiet=loudness in ("quiet", "fold"), hidden=loudness == "silent",
            ) is None:
                return
            # One card per reply: the last ```ask fence wins; earlier ones are dropped.
            for card in cards[-1:]:
                self._ask_card(job, card)
            if ids:
                with contextlib.suppress(Exception):
                    bot = self.store.get_bot(job.bot_id)
                    if bot:
                        _image_index(self.store, bot)
            if status == JobStatus.INCOMPLETE:
                # an assignment step that carries on is machinery: the next turn shows it (0.11.10)
                # waiting on an approval: the chat's Approve / Deny card already says so
                waiting_card = stated[0] == "waiting_on_user" and self.store.pending_approval(job.id)
                # quiet updates: the stop line of a repeated ask is shown but not counted as unread, like the ask
                self.store.publish_outcome(job.bot_id, job.id, "system", error or "Not done", source=job.source,
                                           hidden=(bool(job.assignment_id) and stated[0] == "continue") or waiting_card
                                           or loudness == "silent",
                                           quiet=loudness == "fold")
            self._write_memory(job, workspace)

    @staticmethod
    def _read_own_file(path: Path, limit: int) -> str | None:
        """A regular file the job wrote, never followed through a symlink (a bot could point
        memory.md at any file it can read and have it copied into shared memory)."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            return stream.read(limit * 4).decode("utf-8", errors="replace")[:limit]

    def _memory_edits(self, job: Job, workspace: Path) -> list[tuple[Path, str, str]]:
        """(target, base, the job's version) of each memory file the job changed."""
        assert job.bot_id
        old_memory, old_shared = self._snapshots.get(str(job.id), ("", ""))
        edits = []
        for name, target, base in (("memory.md", self.memory.bot_path(job.bot_id), old_memory),
                                   ("shared-memory.md", self.memory.shared_path, old_shared)):
            # room for the tags (an untouched tagged copy is at most MAX_MEMORY_BYTES); the limit applies
            # to the stripped text, so a bot's append near the limit is not cut short by the tags
            ours = self._read_own_file(workspace / name, 2 * MAX_MEMORY_BYTES)
            ours = freshness.strip(ours, base)[:MAX_MEMORY_BYTES] if ours is not None else None
            if ours is not None and ours != base:
                edits.append((target, base, ours))
        edits += self._group_edits(job, workspace)
        base_topics = self._topic_bases.get(str(job.id), {})
        rejects: list[tuple[str, str]] = []
        try:
            mine = topics_mod.read_dir(workspace / topics_mod.JOB_DIR, rejects)  # valid files only: never a link
        except OSError:
            log.warning("topic memory dir of job %s could not be listed", job.id, exc_info=True)
            return edits
        known = len(self.memory.read_topics(job.bot_id))
        for slug in sorted(mine):
            base = base_topics.get(slug, "")
            if mine[slug] == base:
                continue
            if slug not in base_topics:
                if known >= topics_mod.MAX_TOPICS:
                    log.warning("topic memory %s not saved: more than %d topic files", slug, topics_mod.MAX_TOPICS)
                    rejects.append((f"{slug}.md", f"more than {topics_mod.MAX_TOPICS} topic files: merge topics"))
                    continue
                known += 1
            edits.append((self.memory.topic_path(job.bot_id, slug), base, mine[slug]))
        if rejects:  # shown to the bot as an error note on its next prompt, then cleared
            with contextlib.suppress(OSError):
                topics_mod.save_rejects(self.memory.bot_dir(job.bot_id), rejects)
        return edits

    def _group_edits(self, job: Job, workspace: Path) -> list[tuple[Path, str, str]]:
        """(target, base, the job's version) of each group memory file the job changed. Only a bot that is still on
        the group's member list is saved (a bot that was removed meanwhile, or never was, changes nothing)."""
        assert job.bot_id
        directory = workspace / groups_mod.GROUPS_DIR
        info = safefs.lstat(directory)
        if info is None or not stat.S_ISDIR(info.st_mode):
            return []
        edits, rejects = [], []
        for slug, base in sorted(self._group_bases.get(str(job.id), {}).items()):
            ours = self._read_own_file(directory / f"{slug}.md", 2 * MAX_MEMORY_BYTES)
            ours = freshness.strip(ours, base)[:MAX_MEMORY_BYTES] if ours is not None else None
            if ours is None or ours == base:
                continue  # unchanged or deleted: nothing to save, nothing lost
            if not self.memory.groups.is_member(slug, job.bot_id):
                rejects.append((slug, f"you are not a member of {slug}"))
                continue
            edits.append((self.memory.groups.path(slug), base, ours))
        known = set(self._group_bases.get(str(job.id), {}))
        for name in safefs.names(directory, "*.md"):  # a group the bot is not in: it was never copied, so this is a stray file
            slug = name[:-3]
            if slug in known or not groups_mod.valid_slug(slug):
                continue
            if self._read_own_file(directory / name, 2 * MAX_MEMORY_BYTES) is None:
                continue
            exists = self.memory.groups.exists(slug)
            rejects.append((slug, f"you are not a member of {slug}" if exists else f"no such group {slug}"))
        if rejects:  # shown as an ERROR note on the bot's next prompt, once
            with contextlib.suppress(OSError):
                groups_mod.save_rejects(self.memory.bot_dir(job.bot_id), rejects)
        return edits

    def _topic_deletions(self, job: Job, workspace: Path) -> list[tuple[str, str]]:
        """(slug, base) of each topic the job deleted from its memory/ dir (a rejected file is not a deletion)."""
        directory = workspace / topics_mod.JOB_DIR
        info = safefs.lstat(directory)
        if info is None or not stat.S_ISDIR(info.st_mode):
            return []  # gone, or a link/file in its place: never read as 'delete every topic'
        try:
            mine = topics_mod.read_dir(directory)
            rejected = topics_mod.invalid_names(directory)
            os.listdir(directory)  # a directory that cannot be listed is not 'every topic deleted'
        except OSError:
            log.warning("topic memory dir %s could not be listed: no topic deleted", directory, exc_info=True)
            return []
        return [(slug, base) for slug, base in sorted(self._topic_bases.get(str(job.id), {}).items())
                if slug not in mine and slug not in rejected]

    def _upkeep_after_save(self, job: Job, who: str, target: Path, base: str, ours: str, is_topic: bool,
                           is_group: bool, lint_hits: list[tuple[str, str]]) -> None:
        """1.1.16 (memory_upkeep.py), no model, never blocks the save: a new fact value marks the other memories
        holding that key stale, a re-verified topic loses its stale mark, and new lines that put a number next to
        best/current/latest/now without a pointer are counted for one lint note."""
        try:
            if is_topic or is_group:
                written = ("topic", str(job.bot_id), target.stem) if is_topic else ("group", target.parent.name,
                                                                                   target.parent.name)
                memory_upkeep.clear_if_reverified(self.memory, written, base, ours)
                memory_upkeep.supersede(self.memory, self.store, who, base, ours, written, writer_id=str(job.bot_id))
                name = f"memory/{target.stem}.md" if is_topic else f"groups/{target.parent.name}.md"
            else:
                name = "memory.md"
            lint_hits += [(name, line) for line in memory_upkeep.lint_lines(base, ours)]
        except Exception:
            log.warning("memory upkeep after save failed for job %s", job.id, exc_info=True)

    def _prepare_memory(self, job: Job, workspace: Path) -> None:
        """Compute the memory merges ahead of _finish (called in a worker thread, so a large
        diff never blocks the event loop or holds the chat lock)."""
        self._prepared[str(job.id)] = [(target, base, ours, self.memory.prepare_merge(target, base, ours))
                                       for target, base, ours in self._memory_edits(job, workspace)]

    def _write_memory(self, job: Job, workspace: Path) -> None:
        assert job.bot_id
        prepared = self._prepared.pop(str(job.id), None)
        if prepared is None:
            prepared = [(*edit, None) for edit in self._memory_edits(job, workspace)]
        bot = self.store.get_bot(job.bot_id)
        who = bot.name if bot else "a bot"
        for slug, base in self._topic_deletions(job, workspace):
            # the bot removed it in its job dir; gone from the store too unless it changed there meanwhile
            if self.memory.delete_topic(job.bot_id, slug, base):
                data = {"file": "memory", "topic": slug, "diff": "(topic deleted)"}
                sink = self._sinks.get(str(job.id))
                with contextlib.suppress(Exception):
                    if sink is not None:
                        sink.emit("memory", **data)  # the sink numbers the job's events
                    else:
                        self.store.add_event(job.id, self.store.last_event_seq(job.id) + 1, "memory", data)
        # merged, not overwritten: other bots (shared) or the GUI may have saved meanwhile
        lint_hits: list[tuple[str, str]] = []
        for target, base, ours, merge in prepared:
            is_topic = target.parent.name == topics_mod.TOPICS_DIR
            is_group = target.parent.parent == self.memory.groups.root
            dropped = []

            def allow(target=target, is_group=is_group, dropped=dropped) -> bool:
                if is_group and not self.memory.groups.is_member(target.parent.name, job.bot_id):
                    dropped.append(target.parent.name)  # removed from the group after the check in _group_edits
                    return False
                return True
            _, conflict = self.memory.merge_write(target, base, ours, job.id, merge, who=who, dated=not is_topic,
                                                  allow=allow if is_group else None)
            if dropped:
                with contextlib.suppress(OSError):
                    groups_mod.save_rejects(self.memory.bot_dir(job.bot_id),
                                            [(dropped[0], f"you are not a member of {dropped[0]}")])
                continue
            if base != ours and target != self.memory.shared_path and conflict is None:  # only a save that landed
                self._upkeep_after_save(job, who, target, base, ours, is_topic, is_group, lint_hits)
            if base != ours:
                # 0.11.0: the edit as a job event, shown in timelines
                name = "shared" if target == self.memory.shared_path else "memory"
                if is_group:
                    name = "group"
                diff = "\n".join(list(difflib.unified_diff(base.splitlines(), ours.splitlines(), "before", "after",
                                                           n=0, lineterm=""))[2:])
                data = {"file": name, "diff": failures.redact(diff)[:2000]}
                if is_topic:
                    data["topic"] = target.stem
                if is_group:
                    data["group"] = target.parent.name
                sink = self._sinks.get(str(job.id))
                with contextlib.suppress(Exception):
                    if sink is not None:
                        sink.emit("memory", **data)  # the sink numbers the job's events
                    else:
                        self.store.add_event(job.id, self.store.last_event_seq(job.id) + 1, "memory", data)
            if conflict is not None:
                name = "shared memory" if target == self.memory.shared_path else "memory"
                if is_group:
                    name = f"group memory ({target.parent.name})"
                self.store.publish_outcome(
                    job.bot_id, job.id, "system",
                    f"This turn's {name} edit could not be merged; the current file is kept and "
                    f"this turn's version is saved as {conflict.name}.", source=job.source)
        with contextlib.suppress(Exception):  # 1.1.16: the notes this turn's prompt showed are done with
            memory_upkeep.finish_notes(self.memory.bot_dir(job.bot_id))
        if lint_hits:  # 1.1.16: one line for the whole turn, shown on the bot's next prompt
            with contextlib.suppress(Exception):
                memory_upkeep.add_note(self.memory.bot_dir(job.bot_id), memory_upkeep.lint_note(lint_hits))

    def _log_steer_turn(self, message_id: int) -> None:
        """Claude-use log entry (with the turn's reason) for the queued turn a steer became."""
        message = self.store.get_message(message_id)
        converted = self.store.get(message.job_id) if message and message.job_id else None
        if converted and converted.provider == "claude":
            with contextlib.suppress(OSError):
                self.turns._log_claude_use(converted)

    def _queue_pending_steers(self, job_id: UUID | str, sink: EventSink | None = None) -> None:
        key = str(job_id)
        if self._steer_deferrals.get(key):
            return
        for message_id in self.store.queue_steers(key):
            self._log_steer_turn(message_id)
            active = sink or self._sinks.get(key)
            queued = self.store.get_message(message_id)
            note = queued.steer_note if queued else None
            if active:
                active.emit("steer", message_id=message_id, status="queued", note=note)
            else:
                self.store.add_event(key, self.store.last_event_seq(key) + 1, "steer",
                                     {"message_id": message_id, "status": "queued", "note": note})

    @contextlib.contextmanager
    def defer_steers_for_edit(self, jobs: list[Job]):
        """Let rewind archive later steers before turning the remaining ones into jobs."""
        keys = [str(job.id) for job in jobs]  # running, or queued/parked with steers attached
        for key in keys:
            self._steer_deferrals[key] = self._steer_deferrals.get(key, 0) + 1
        try:
            yield
        finally:
            for key in keys:
                self._steer_deferrals[key] -= 1
                if not self._steer_deferrals[key]:
                    del self._steer_deferrals[key]
                    job = self.store.get(key)
                    if not job or job.status != JobStatus.RUNNING:  # else the adapter / job end handles them
                        self._queue_pending_steers(key)

    def _cancel_dropped(self, job_ids: list[str]) -> None:
        """A dropped task's running turns stop (they settle without queueing another)."""
        for job_id in job_ids:
            job = self.store.get(job_id)
            if job:
                self._cancel_reasons.setdefault(str(job.id), "its task was dropped")
                self.cancel(job)

    def cancel(self, job: Job, reason: str | None = None) -> None:
        """Stop a running job; *reason* (who and why) is what its cancelled row and chat show."""
        if job.status == JobStatus.RUNNING:
            lane = next((lane for lane, job_id in self._job_ids.items() if job_id == str(job.id)), None)
            task = self._tasks.get(lane) if lane is not None else None
            if task:
                if reason:
                    self._cancel_reasons.setdefault(str(job.id), reason)
                task.cancel()

    async def claim_view(self, bot_id: UUID | str) -> dict:
        """bot-task admin jobs, read-only: the bot's queued and running jobs with why claim skips
        each now (store.claim_blockers), plus the run lanes as this process sees them. ``busy`` counts lane
        tasks still running on the general lanes, ``owner_busy`` on the owner lanes (1.1.0: ``owner_total`` of
        them, which only take the owner's turns); ``running_rows`` counts RUNNING rows in the database (what
        /healthz shows, all lanes).
        A running job with ``lane`` None has no lane task here: nothing will finish it before a restart.
        ``queued``: only the VIEW_QUEUED_LIMIT newest queued jobs are listed; total says how many there are."""
        def live() -> dict[str, int]:
            return {job_id: lane for lane, job_id in self._job_ids.items()
                    if (task := self._tasks.get(lane)) is not None and not task.done()}

        # lanes are read on the loop, the database off it (claim_blockers may wait briefly for the write lock); read before
        # and after, so a job claimed or finished meanwhile is not mistaken for an orphan
        before = live()
        jobs, queued_total = await asyncio.to_thread(self.store.claim_blockers, bot_id, self._enabled_providers())
        lanes = live()
        for item in jobs:
            if item["status"] == JobStatus.RUNNING.value:
                item["lane"] = lanes.get(item["id"], before.get(item["id"]))
                if item["lane"] is None:
                    item["why"] = [("running row with no lane task: an orphan; it blocks this bot's queued jobs "
                                    f"until the watchdog finishes or requeues it (~{ORPHAN_GRACE_SECONDS} s after "
                                    "it started)")]
        return {"bot_id": str(bot_id), "paused": self.paused(), "loop_alive": self.liveness()["alive"],
                "lanes": {**self.lane_occupancy(lanes),
                          "running_rows": len(await asyncio.to_thread(self.store.running_job_ids))},
                "enabled_providers": sorted(self._enabled_providers()), "jobs": jobs,
                "queued": {"total": queued_total, "shown": sum(item["status"] == JobStatus.QUEUED.value for item in jobs),
                           "limit": VIEW_QUEUED_LIMIT}}

    def slots(self) -> list[dict[str, object]]:
        leased = {job.slot: job for job in self.store.list() if job.status == JobStatus.RUNNING and job.slot}
        result = []
        for name in self.settings.desktops:
            job = leased.get(name)
            result.append(
                {
                    "slot": name,
                    "status": "busy" if job and job.status == JobStatus.RUNNING else "idle",
                    "current_job": job,
                }
            )
        return result


def on_terminate(callback: Callable[[], None], signums: tuple[int, ...] = (signal.SIGTERM, signal.SIGINT)) -> bool:
    """Run ``callback`` when one of ``signums`` arrives, then the handler that was installed before
    (uvicorn's, which starts the graceful shutdown). Only the main thread can install handlers; anywhere
    else (the test client's portal thread) nothing is changed and False is returned."""
    if threading.current_thread() is not threading.main_thread():
        return False
    for signum in signums:
        previous = signal.getsignal(signum)

        def handler(number, frame, previous=previous):
            callback()
            if callable(previous):
                previous(number, frame)
            elif previous == signal.SIG_DFL:
                signal.signal(number, signal.SIG_DFL)
                os.kill(os.getpid(), number)

        signal.signal(signum, handler)
    return True

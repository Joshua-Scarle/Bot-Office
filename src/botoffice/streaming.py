"""Per-job event sink: stores stream events for audit and live replay.

Adapters call :func:`emit_event`; it is a no-op outside a running job. The
scheduler installs a sink for each job through a context variable, so adapter
``run`` signatures stay unchanged.

Every event is written to the ``job_events`` table and appended to
``data/logs/<job>.events.jsonl`` (mode 0600). Streamed text and thinking
deltas are coalesced (about 0.2 s) so a long answer is not one row per token.
Only normalized events are stored, never environment or credentials.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import Callable
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any
from uuid import UUID

from .store import JobStore, now

FLUSH_SECONDS = 0.2
MAX_EVENT_TEXT = 100_000
DELTA_KINDS = ("text", "thinking")

log = logging.getLogger(__name__)

_current: ContextVar[EventSink | None] = ContextVar("agentdesk_event_sink", default=None)


class EventSink:
    def __init__(self, store: JobStore, job_id: UUID | str, events_log: Path | None = None, attempt: int = 0):
        self.store = store
        self.job_id = str(job_id)
        # every event carries the attempt it belongs to (a retry re-runs the same job id)
        self.attempt = attempt
        self.events_log = events_log
        self.seq = store.last_event_seq(self.job_id)
        self.draft = ""
        # 0.12.24: the text since the last tool call or thinking block. Text before a tool call is the
        # CLI's step-by-step narration ("Now running the tests..."): it stays in the job log, and only
        # the last segment can be the reply when the stream reports no final one
        self.segment = ""
        self._boundary = False
        self._tool_last = False  # a tool call came after the last text
        self.streamed = False  # the engine streamed text or steps: its raw log is not a reply
        self.final_text: str | None = None
        # 0.12.76: a finished reply that a steer then superseded inside the same turn (Claude keeps its
        # stdin open and runs a steer that lands after its result as a further turn of the same process;
        # other engines resume or restart after one). The scheduler installs *on_reply* to post such a
        # reply to the chat at once, so the next reply never silently replaces it. It returns whether
        # anything was shown (a status line alone is not); it raises if the reply could not be posted.
        self.on_reply: Callable[[str], bool] | None = None
        self.replies_posted = 0
        self.posted_texts: list[str] = []  # the final texts shown that way: never posted again
        self._steered = False  # a steer reached this job (delivered): a further final is a further turn
        self._pending: tuple[str, str] | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._fd: int | None = None

    # --- context variable plumbing ---
    def install(self) -> Token:
        return _current.set(self)

    @staticmethod
    def uninstall(token: Token) -> None:
        _current.reset(token)

    @property
    def assembled(self) -> str:
        """Final reply if the stream reported one, else the last text segment (never the narration). Text
        followed by a tool call with no text after it was narration too: no reply then."""
        if self.final_text is not None:
            return self.final_text.strip()
        return "" if self._tool_last else self.segment.strip()

    def commit_reply(self) -> bool:
        """0.12.76: post the finished reply now (a steer is about to start more work in this turn), and
        start the next reply afresh. Returns True if a reply was shown. A reply that could not be posted
        (on_reply raised, or no on_reply) stays the turn's final text; one with nothing to show (a status
        line alone) is settled without being shown."""
        text = (self.final_text or "").strip()
        if not text or self.on_reply is None:
            return False
        self.flush()
        try:
            shown = bool(self.on_reply(text))
        except Exception:
            # the reply stays as the turn's final text: the turn's end posts it then
            log.exception("could not post the reply of job %s that a steer superseded", self.job_id)
            return False
        if shown:
            self.replies_posted += 1
            self.posted_texts.append(text)
        self.final_text = None
        self.draft = self.segment = ""
        self._boundary = self._tool_last = False
        with contextlib.suppress(Exception):
            self.store.set_draft(self.job_id, "")
        return shown

    def was_posted(self, text: str | None) -> bool:
        """The reply *text* was already shown mid-turn (commit_reply): it is not the turn's final reply."""
        return bool(text and text.strip() and text.strip() in self.posted_texts)

    # --- emitting ---
    def emit(self, kind: str, **data: Any) -> None:
        if kind == "steer" and data.get("status") == "delivered":
            self._steered = True
            if self.final_text is not None:
                # the turn had already given its reply when this steer reached it: that reply is complete
                # and must reach the chat before the work the steer starts replaces it
                self.commit_reply()
        if (kind == "final" and self._steered and self.on_reply is not None and self.final_text
                and self.final_text.strip() and self.final_text.strip() != str(data.get("text") or "").strip()):
            # a second reply in a steered turn: the earlier one is complete whatever order the steer's
            # echo came in (before the first result, or consumed unmatched); it is posted, never replaced
            earlier = self.final_text
            self.commit_reply()
            if self.final_text is not None:  # could not be posted: kept ahead of the new reply
                data = {**data, "text": earlier.rstrip() + "\n\n" + str(data.get("text") or "")}
        if kind in ("text", "thinking", "tool"):
            self.streamed = True
        if kind in DELTA_KINDS and not data.get("replace"):
            text = str(data.get("text") or "")
            if not text:
                return
            if kind == "text":
                self.draft += text
                self._add_segment(text)
            else:
                self._boundary = True
            if self._pending and self._pending[0] != kind:
                self.flush()
            self._pending = (kind, (self._pending[1] if self._pending else "") + text)
            self._schedule()
            return
        self.flush()
        if kind == "text":
            self.draft = str(data.get("text") or "")
            self.segment, self._boundary, self._tool_last = self.draft, False, False  # a whole-message replace is one segment
        elif kind in ("tool", "thinking"):
            self._boundary = True
            self._tool_last = self._tool_last or kind == "tool"
        elif kind == "final":
            self.final_text = str(data.get("text") or "")
        self._write(kind, data)
        if kind == "text":
            self.store.set_draft(self.job_id, self.draft)

    def _add_segment(self, text: str) -> None:
        if self._boundary:
            self.segment, self._boundary = "", False
        self._tool_last = False
        self.segment += text

    def _schedule(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.flush()
            return
        if self._timer is None:
            self._timer = loop.call_later(FLUSH_SECONDS, self._on_timer)

    def _on_timer(self) -> None:
        self._timer = None
        with contextlib.suppress(Exception):
            self.flush()

    def flush(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if not self._pending:
            return
        kind, text = self._pending
        self._pending = None
        self._write(kind, {"text": text[:MAX_EVENT_TEXT]})
        if kind == "text":
            self.store.set_draft(self.job_id, self.draft)

    def _write(self, kind: str, data: dict[str, Any]) -> None:
        self.seq += 1
        data = {"attempt": self.attempt, **data}
        if "text" in data:
            data = {**data, "text": str(data["text"])[:MAX_EVENT_TEXT]}
        self.store.add_event(self.job_id, self.seq, kind, data)
        if self.events_log is None:
            return
        line = json.dumps(
            {**data, "seq": self.seq, "kind": kind, "at": now().isoformat()}, ensure_ascii=False
        )
        with contextlib.suppress(OSError):
            if self._fd is None:
                self._fd = os.open(
                    self.events_log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600
                )
                os.fchmod(self._fd, 0o600)
            os.write(self._fd, (line + "\n").encode())

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.flush()
        if self._fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = None


def current_sink() -> EventSink | None:
    return _current.get()


def emit_event(kind: str, **data: Any) -> None:
    sink = _current.get()
    if sink is not None:
        sink.emit(kind, **data)

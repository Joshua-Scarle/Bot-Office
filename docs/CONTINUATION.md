# One continuation system (0.11.10)

Bot-Office continues a bot without the owner in two places:

- **chat**: a chat (or API, routine, wake-up, and since 1.0.16 inbox) turn ends `BOT-OFFICE-STATUS: not_done`. A hidden "continue" turn is posted in the same session. The working bubble shows "continuing, turn n".
- **task loop**: an assignment turn ends `continue` (or `not_done`). The next turn is queued at loop priority. A `done` on a task with `verify` set queues a check turn.

Both paths ask one function, `continuation.decide(settings, turn)`. `scheduler._auto_continue` and `assignments._settle` build a `Turn` (path, kind, the run of turns since the owner last spoke, open question/approval, owner message waiting, task budget, chat-only) and act on the returned `Decision`. Neither path keeps its own stop rules or counters. A bot's `bot-task start` or `bot-task status ID continue` counts only from the task's own current turn while the task is active (the loop then decides the next turn). From any other turn (a chat, routine or wake-up turn, or an old turn of the task), or on a task that is open, paused, blocked or waiting, a `continue` is refused with 409 and the task stays as it is. `bot-task start` starts a never-started task and (1.0.13) lets the assigned bot resume its own `blocked` or `waiting_on_bot` task: it goes back to active with a queued loop turn (an automatic turn, so the caps apply at claim; a used-up budget is refused). It is refused (409) while the owner has an approval or question card open for the bot or the task; the bot's chat gets a "<bot> resumed its blocked task" line, and a start from inside the task's own running turn queues nothing more (that turn's status line decides). Only the owner resumes a task that waits on the owner, an open task that ran before, or one the owner stopped. A wake-up is an automatic turn too: when it comes due, `assignments._fire` asks `decide` (kind `wakeup`). A bot cannot set a wake-up on its task while the task is `waiting_on_user` or `blocked`, or open because the owner stopped it (409). A wake-up on a chat-only bot, while auto-continue is off, on a task that is `waiting_on_user` or `blocked`, or on a task the owner stopped is cancelled with a `Wake-up ("<note>") skipped: ...` line in the bot's chat instead of reviving the task; the owner's reply or Start resumes it. A task that is active, open and never stopped, or waiting on another bot may still be woken. When the loop pauses or blocks a task, its pending wake-ups are cancelled with one line. The text heuristics (needs-you phrases, no-progress) live in `autocontinue.py`. `continuation.py` uses them.

## Stop rules (in order, both paths)

1. The bot is **chat-only** (`bots.chat_only`).
2. Auto-continue is **off** (Settings).
3. The turn reported something other than continue/not_done (`blocked`, `waiting_on_user`, ...). That status stands as before.
4. The task's own **turn/minute budget** is used. The task is blocked, as in 0.10.
5. A **blocking question card** is open, or an **approval** is pending.
6. An **owner message is waiting**. Chat: the owner's turn is the continuation. Task loop: the next step queues behind the owner's turn (claim order), so the owner always goes first.
7. The reply or its status reason **says it is blocked or needs the owner** (`needs_user_phrase`).
8. **No progress** in `no_progress` turns in a row (default 3, `made_progress`).

1.0.14: the former rule 9, "chat only: the chain exceeds `max` (default 10)", is removed with the other hard caps (see "Smart limits" below).

1.0.6: the former rule "consecutive automatic turns since the owner last spoke exceed `consecutive` (default 10)" is removed (owner's request, Dec 2 2026). Automatic turns are no longer paused for lack of an owner reply, on the task loop, chat wake-ups or bot-reply wakes. `no_progress`, the needs-you/blocked phrases, task budgets and the message guard still apply. (1.0.6 kept the chat limit `max` on bot-reply wakes; 1.0.14 removes it: pacing slows a reply ping-pong instead.)

A stop always leaves a visible line:
- Chat: "Stopped continuing automatically: <why>. Reply to keep it going."
- Task: the task goes `waiting_on_user` with "paused, not blocked: <why>. Reply to resume." It shows in Needs you, and the owner's reply resumes it.

Each finished job is decided once. Chat uses `jobs.auto_decision`, set with a compare-and-set. Tasks use the existing `assignment_settled`.

## Smart limits: pacing instead of caps (1.0.14)

The owner, Dec 3 2026: "No, I don't want a hard cap as that hurts productivity" and "Remove the hard cap and instead use some kind of smarter limit, but any sort of hard cap is too restrictive". So there is no per-bot count or time cap any more: not the 24 wake-ups a day (`MAX_WAKEUPS_PER_DAY`), not the daily unattended budget (40 turns or 120 minutes, held until midnight, with "Allow +N today"), not `per_bot_day` (80 automatic turns a day), not the chat limit `max` (10 continuations, and 10 reply wake-ups, in a row) and not `hold_hours` (a turn held over 12 hours was dropped).

Automatic turns are jobs with `jobs.auto_kind` set: `chat` (chat continuation), `loop` (task continue, or a bot's own `continue` report), `verify`, `evidence`, `wakeup` (scheduled, watch, bot-reply and restart wake-ups). Owner chat, owner Start/Reply, routines, watcher runs and bot messages are not automatic and are never paced.

Two checks run when a job is claimed (`store.claim`, in the claim transaction). Neither drops anything: a held job keeps `status='queued'` with `failure_kind='auto_cap'` and a `not_before`, and runs when that passes.

- **Pacing** (`pacing.gate`, `pacing.py`). The bot's finished automatic turns since the owner last wrote to it (at most `lookback_hours` back) are judged newest first. A turn made progress if it edited or wrote a file (a write tool event), ran `git commit/push/merge/rebase/cherry-pick/tag`, recorded a task event of its own (checkpoint, status, evidence, a new task...), or replied with something new. It made none if it was empty (no tool use and under 20 characters of prose), repeated one of the last 3 replies (`autocontinue.similarity` >= 0.6), repeated the previous turn's specific status reason (3+ meaningful words) with no tool use or the very same tool calls as that turn (a turn that runs something new under a standing reason is progress), or was the same wake-up prompt as the previous wake-up. 1.0.20.3 (Bot-Office#11): a turn that answered a wake-up or another bot's message (source `wakeup` or `inbox`, or a wake-up turn) with a quiet status-only `done` (no reply text, or "nothing new" with under 20 characters of prose) is left out: it neither counts nor ends the streak, unless it is the same wake-up prompt as the previous wake-up. 1.0.20.4: only a turn that answers another bot is left out (an `inbox` turn, or a reply wake-up: its prompt has `quiet.REPLY_WAKE_HEAD`); a quiet answer to a wake-up the bot scheduled itself counts as usual, and "the same wake-up prompt" ignores the minute a self-scheduled wake-up was made (`pacing._wake_key`). The newest turns in a row without progress are the *streak*. From `stuck_after` on, the next automatic turn waits `base_minutes` after the last one finished: a flat wait that never grows (1.0.20.3; it used to double up to `max_minutes`, which is still accepted but unused). One turn with progress, or a message from the owner (chat, API, or a task Start or Reply), ends the streak: the next turn runs at once. The error reads `held: paced: <why>`; `held_kind`/`held_label` say "Paced until ...".
- **Office pacing** (`continuation.cap_gate`): when all bots together started `per_hour` automatic turns in the last hour, the next one waits for the hour to slide. `null` turns it off.

The owner is told once per bot per New York day, in the bot's chat, the first time pacing holds one of its turns ("Pacing <bot>: <why>. Nothing is dropped..."; `meta` key `pacing.notice.<bot id>`). Office pacing posts its own line once per bot per New York day too (`meta` key `ceiling.notice.<bot id>`). Needs you lists held turns as "Paced: no progress" or "Office pacing".

While auto-continue is off (or the bot is chat-only), no queued automatic job runs: claim cancels it with the line "An automatic turn was not run: auto-continue is now off. Reply to keep it going.", and its task waits for the owner. A held job was decided before it waited, so when its hold ends it is checked again: if auto-continue was switched off, the bot was made chat-only, its task is no longer active, or (except for a wake-up, which carries news the owner's message does not replace) the owner has written to the bot since it was held ("your message comes first"), it is cancelled with a line. How long it waited never cancels it.

At start, a one-time step (`continuation.migrate_smart_limits`) releases every turn a cap held (pacing then decides), releases every turn the daily budget held until midnight, drops the retired keys from the saved settings and moves a `per_hour` saved at the old default 80 to the new default. Watches 1.0.12 deferred at its daily wake-up limit fire at the next poll.

The chat path stores its decision with what it leads to: the stop line, or the queued continuation, in the same transaction. Until then the finished job is marked `deciding`, and a start after a crash gives such a job `error` and one chat line. An assignment reply cancels its loop turns.

## Done needs evidence

`bot-task done [ID|current] --evidence "<how it was verified>"` (or `POST /v1/agent/tasks/{ref}/status {"state":"done","evidence":...}`) stores an `evidence` task event.

A bot's `done` (status line or call) on a task with no evidence event:
- The first time, the loop continues once with "say how you verified it (bot-task done --evidence ...)".
- The next time, the task goes `waiting_on_user` with "says it is done; no evidence".

Both count since the task last became active: after a reopen, rewind or resume, the first done without evidence gets its ask turn again. The same holds once the owner has written to the bot since the ask.

Only evidence given since the task last became active counts (a start, a reply that resumes it, a reopen or a rewind starts over), and only text at least `evidence_min` characters long (shorter evidence is refused with 400). The accepted evidence is added to the done note (`...; evidence: <text>`), and a task waiting on the owner shows the last evidence given in Needs-you (`evidence`).

Owner completion needs no evidence. Setting `evidence` (default on) turns the gate off. Peer review stays opt-in per task (`verify`, `reviewer`). Plain chat turns are untouched.

## Chat-only bots

`bots.chat_only` (default 0; create/PATCH `chat_only`; checkbox in the bot dialog). Such a bot never auto-continues and gets no loop, verify or wake-up turns:
- A task it is on pauses as `waiting_on_user`.
- Its own `bot-task start`/`continue` leaves the task as it is, with a 409.
- Its wake-ups are skipped with a line.

Its SELF.md says continuation is off. The owner's Start and Reply still run one turn each.

## Settings

`GET/PUT /v1/settings` under `auto_continue`. A value saved there beats the env default.

| key | default | env default |
|---|---|---|
| enabled | true | - |
| no_progress | 3 | BOT_OFFICE_AUTO_NO_PROGRESS |
| per_hour | 240, all bots, pacing only (or null = none) | BOT_OFFICE_AUTO_TURNS_PER_HOUR |
| evidence | true | BOT_OFFICE_DONE_NEEDS_EVIDENCE (on/off) |
| evidence_min | 12 (1..1000 characters) | BOT_OFFICE_DONE_EVIDENCE_MIN_CHARS |

And under `pacing` (1.0.14, `pacing.py`):

| key | default | env default |
|---|---|---|
| enabled | true | BOT_OFFICE_PACING_ENABLED (on/off) |
| stuck_after | 3 turns without progress (1..100) | BOT_OFFICE_PACING_STUCK_AFTER |
| base_minutes | 5 (1..240), the flat wait | BOT_OFFICE_PACING_BASE_MINUTES |
| max_minutes | 120 (1..1440), unused since 1.0.20.3 | BOT_OFFICE_PACING_MAX_MINUTES |
| lookback_hours | 12 (1..168) | BOT_OFFICE_PACING_LOOKBACK_HOURS |

Retired, accepted from older clients and ignored, no longer returned: `consecutive` (1.0.6, and `BOT_OFFICE_AUTO_CONSECUTIVE`); `max`, `per_bot_day`, `hold_hours` (1.0.14, and `BOT_OFFICE_AUTO_TURNS_PER_BOT_DAY`, `BOT_OFFICE_AUTO_HOLD_HOURS`). `auto_continue_chat_limit` and `auto_continue_max_limit` are gone from `GET /v1/settings`. A bot's `daily_budget` is still accepted on `PATCH /v1/bots/{id}` and always reads as no cap; `POST /v1/bots/{id}/budget/allow` only releases a hold an older version left.

Not built: quiet hours, a physical/irreversible done gate, and a pick-up loop that starts open tasks by itself.

## Migration and rollback

The migration is additive:
- `jobs.auto_kind`, `jobs.auto_decision`, `jobs.held_at`, `jobs.held_kind`, all TEXT NULL. Columns are added under one write lock (`store.add_columns`), so two processes starting at once do not both add one.
- `bots.chat_only` INTEGER DEFAULT 0.
- New keys in the existing `auto_continue` meta JSON.

Older code ignores all of these. To roll back, stop the service with no job running, then before starting the previous build:

- drain pending bot steers: `UPDATE messages SET steer_status='delivered' WHERE source='inbox' AND steer_status='pending'` (0.11.9 would re-queue them as owner chat turns);
- cancel held jobs: `UPDATE jobs SET status='cancelled', error='rollback' WHERE status='queued' AND failure_kind='auto_cap'` (0.11.9 would run them without the cap check);
- mark text a bot edited on an owner's task with a `[bot-edited] ` prefix (the statements are in the README): 0.11.9 does not read `assignments.bot_edited`, so it would quote that text to bots as the owner's own.

Bot-message links (steered into, reply to, chat rows) live in the side table `agent_message_links`, not in `agent_messages`, because 0.11.9 inserts into `agent_messages` positionally.

## Inbox turns continue too (1.0.16)

An inbox turn that answers another bot's message (one with an `agent_messages` row; bridge, API and inbox-file turns are not continued) that ends `not_done` is continued like a routine or wake-up turn (`scheduler.AUTO_CONTINUE_SOURCES`). Reply routing is unchanged: that turn's `not_done` reply goes back to the sender at once, with its wake, exactly as before (and `bot-msg --wait` returns it). The continuation is ordinary chat-continuation machinery:

- it keeps `source=inbox` (unattended rules) and has `auto_kind=chat`, so `continuation.decide`, pacing and the office ceiling apply as for every automatic turn (held when the bot makes no progress, never dropped); the owner's new message supersedes it like any other continuation;
- it gets the continue prompt (an inbox variant: "your previous reply already went back to that bot"); the message is not delivered again and no new bot message is created;
- the hourly inbox caps do not apply: they are not checked when it is queued (`turns.post_message(continuation=True)`), and continuations (`continued_from IS NOT NULL`) are not counted toward them (`store._inbox_limit`, both the overall and the per-sender count); pacing limits them instead.

Each continuation turn that finishes with a reply (succeeded or incomplete) also copies that reply to the sender (`Scheduler._copy_continued_reply`): it finds the agent message by walking back through `continued_from` (`Scheduler._inbox_chain_message`; an owner steer restarts the chain at the steered continuation, whose `continued_from` still leads back to the message's turn), then uses the same routing as a normal inbox reply (`_reply_to_sender`: a "from <bot>" row in the sender's chat under the message's turn, so an edit that archived the ask still drops it, then a reply wake-up). So the sender normally gets two replies and two wakes: the interim `not_done` one and the final one (one more per further continuation). A continuation that fails or is stopped copies nothing; one cancelled while queued never runs; in both cases the sender already has the interim reply. If the message cannot be found (deleted), the copy is skipped.

The copy and its wake are tracked in `agent_message_followups` (one row per continuation job: the claim that makes the copy at most once, and `woke_at`, the once-only wake claim, like `agent_message_origin.woke_at`). `store.unwoken_replies` returns these rows too, so a copy that arrives while the sender is running wakes it at its turn end, and `Assignments._wake_for_reply` applies the same rules (the asking turn must have ended done / unverified / waiting on a bot; an acknowledgement-only reply goes in as context; `_fire`, so `decide` and pacing). A continuation sends no message, so the message guard's message counts and hops do not move; its exchange token usage counts the continuations' tokens (`jobs.continued_from` = the message's turn, index `jobs_continued_from`). Ping-pong stays bounded: every message the woken sender sends back is counted and checked as before.

Rollback: older code ignores `agent_message_followups` and the index. A queued inbox continuation would still run there (it is a normal queued turn), but its reply would not be copied to the sender; cancel them first if that matters: `UPDATE jobs SET status='cancelled', error='rollback' WHERE status='queued' AND source='inbox' AND continued_from IS NOT NULL`.

## Waiting for another bot's reply (0.11.12)

A pending reply to a `bot-msg` is not a blocker. Three parts:

- **Rules.** The rules, the task brief and the `bot-msg` note tell the bot to finish the turn (`done`, on a task `waiting_on_bot`) and that the reply wakes it.
- **Classification** (`Scheduler._waiting_for_bot`). When a turn ends `not_done`, `waiting_on_user` or `waiting_on_bot` while a message it sent in that turn is still unanswered, and the status names the wait (or is `waiting_on_bot`), and nothing asks the owner (no needs-you phrase, no question card, no pending approval), it is a normal finish: `done` for a chat turn, `waiting_on_bot` for a task turn. It is then not incomplete and not in Needs you. `blocked`, a real question to the owner, and a `waiting_on_user` with nothing pending stay as the bot said.
- **The wake** (`Assignments.wake_for_replies`). When the other bot's turn finishes and its reply is copied back, and again when the asking bot's own turn ends (a reply that came while it was running), each reply wakes the asker once, if the asking turn ended done / unverified / waiting on a bot. It is a wake-up (`source=wakeup`, `auto_kind=wakeup`) fired through `_fire`, so `continuation.decide` applies (auto-continue off, chat-only bots, a task paused by the guard, the owner's stop) and, at claim, pacing and the office ceiling (1.0.14: no daily wake-up limit and no count of reply wakes; a bot-to-bot ping-pong that gets nowhere is paced, and the message guard still applies). The reply text is in the turn's prompt as untrusted data. Replies are tracked in `agent_message_origin` (the turn a message was sent from, and the once-only claim). Steered messages are answered by a message of the other bot, which reaches the asker as an inbox turn as before (hop and inbox limits).

## Loop guard fixes (0.11.12)

- A guard pause stays paused: status-change wake-ups, due wake-ups, reply wake-ups and a bot's out-of-turn `continue` all go through `decide` or are refused (409), so none resumes a task waiting on the owner. (Checked on 0.11.10; tests added.)
- The text checks read the bot's own prose only: fenced and inline code, quoted lines and double-quoted strings are ignored, and a sentence that says a failure is fixed ("Fixed the failed test") is not unresolved. A repeat or a "still failing" sentence still counts.
- A `bot-task status continue` report's note reaches the guard: the settled state and reason are passed to `decide`.


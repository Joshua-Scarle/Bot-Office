"""Guards for the run-until-done loop: when a "continue" turn must not queue another one.

A bot that ends a turn with ``BOT-OFFICE-STATUS: continue`` gets its next step queued automatically.
That is wrong when the reply itself says the bot is blocked or needs the user, and it is wasteful when
turn after turn reports the same unresolved problem. Both guards are provider-agnostic: they read only
the reply text and the status reason. Structured signals (an open question card, a non-"continue"
status) are handled by the caller and win over these text heuristics.

The text lists are deliberately short and conservative; a hit pauses the assignment as
``waiting_on_user`` (it shows in Needs-you and a reply resumes it), so a false positive costs one reply.
"""
import re

# Consecutive "continue" turns with no user message in between, whatever they say.
MAX_CONSECUTIVE_CONTINUES = 10
# Consecutive "continue" turns that made no progress (see ``made_progress``).
NO_PROGRESS_LIMIT = 3

# 0.12.74: phrases that only say the bot is stuck (on what, the sentence says) ...
_BLOCKED = [
    r"\b(?:i am|i'm|is|are|remains?|remained|still|currently) blocked\b",
    r"\bblocked (?:on|by|until|waiting)\b",
    r"\bcan(?:not|'t) (?:verify|confirm|proceed|continue|tell|determine|check)\b",
    r"\b(?:unable|not able) to (?:verify|confirm|proceed|continue|determine)\b",
]
# ... and phrases that ask the owner for something (a real owner question)
_ASKS_OWNER = [
    (r"\bneeds? (?:you|your|a|an|the|some|more|another)?\s*(?:\w+\s){0,3}?"
     r"(?:photos?|pictures?|images?|screenshots?|measurements?|decision|confirmation|approval|input|permission|credentials?)\b"),
    r"\bneed you to\b",
    (r"\bplease (?:send|provide|upload|confirm|share|tell|let me know|reply|answer|approve|choose|attach|take|check|"
     r"advise|clarify|decide)\b"),
    r"\b(?:waiting|awaiting|wait) (?:for|on) (?:you|your)\b",
    r"\b(?:would|do|should) you (?:like|prefer|want|rather)\b",
    r"\bwhich (?:one )?(?:do|would|should) you\b",
]
_BLOCKED_RE = [re.compile(p, re.IGNORECASE) for p in _BLOCKED]
_ASKS_OWNER_RE = [re.compile(p, re.IGNORECASE) for p in _ASKS_OWNER]
_NEEDS_INPUT_RE = _BLOCKED_RE + _ASKS_OWNER_RE

# 0.12.74: a wait on an external job or another bot (Railway, CI, a build/review/deploy, a watch, a bot's
# reply). A sentence counts when it has a wait word and a job word and does not name the owner.
_WAIT_WORDS = re.compile(r"\b(?:wait\w*|await\w*|pending|until|in progress|still running|queued|"
                         r"to (?:finish|complete|land|return|come back)|(?:finishes|completes|lands)|blocked (?:on|by))\b",
                         re.IGNORECASE)
_JOB_WORDS = re.compile(r"\b(?:railway|ci|github actions?|workflows?|pipelines?|builds?|deploy\w*|reviews?|reviewer|"
                        r"watch(?:es|ed|ing)?|jobs?|training|experiments?|another bot|other bot|bot-msg|bots?|"
                        r"\w+ lead|dpe)\b", re.IGNORECASE)
OWNER_WORDS = re.compile(r"\?|\b(?:you|your|owner|user|joshua|approv\w*|permission\w*|credential\w*|decid\w*|"
                         r"decision|confirm\w*|log ?in|sign ?in|password|token)\b", re.IGNORECASE)

# Weak signals that the work is stuck on something unresolved: not a stop on their own, but a turn that
# carries one and brings nothing new is not progress.
_UNRESOLVED = re.compile(
    r"\b(?:unresolved|unverified|not (?:yet )?(?:ready|verified|passed|confirmed|resolved|safe)|"
    r"(?:has|have|did|does|do) not (?:pass|passed|fit|work)|fail(?:s|ed|ing|ure|ures)?|"
    r"(?:still|remains?|remained) (?:\w+\s){0,3}?(?:need\w*|require\w*|unresolved|unclear|missing|open|overlap\w*|"
    r"fail\w*|blocked)|nothing was (?:saved|printed|sent|changed))\b", re.IGNORECASE)
_STOP = frozenset("a an the and or of to in on is are was were be been it its this that these those with for as at by "
                  "from not no but if then so than too very can will have has had do does did into out up down over "
                  "under again still now just also you your".split())
REPEAT_SIMILARITY = 0.6


def _clean(text: str) -> str:
    return (text or "").replace("’", "'").replace("‘", "'")


# Text that is not the bot's own words about its own state: fenced and inline code (test logs, source),
# quoted lines, and short double-quoted strings. Blanked (same length, newlines kept) before the phrase
# checks, so "FAILED tests/..." in a log or "please send a photo" in an error message it just wrote is ignored.
_QUOTED = [re.compile(p, flags) for p, flags in (
    (r"```.*?```", re.DOTALL), (r"~~~.*?~~~", re.DOTALL), (r"```.*\Z", re.DOTALL), (r"~~~.*\Z", re.DOTALL),
    (r"`[^`\n]+`", 0), (r"^[ \t]*>.*$", re.MULTILINE), (r'"[^"\n]{1,300}"', 0), (r"“[^”\n]{1,300}”", 0))]


def prose(text: str) -> str:
    """*text* with code, quoted lines and quoted strings blanked out, so only the bot's own prose is left."""
    text = text or ""
    for pattern in _QUOTED:
        text = pattern.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)
    return text


# A sentence that says the problem is fixed ("Fixed the failed test", "The earlier failure is resolved")
# and does not hedge ("but", "still", "not yet") does not report anything unresolved.
_FIXED = re.compile(r"\b(?:fix(?:ed|es)?|resolv(?:ed|es)|repair(?:ed|s)?|no longer|now (?:pass(?:es)?|work(?:s|ing)?)|"
                    r"(?:all )?(?:tests? )?(?:pass(?:es|ed)?|green)|passing)\b", re.IGNORECASE)
_HEDGED = re.compile(r"\b(?:but|however|yet|still|remain(?:s|ed|ing)?|unresolved|not|never)\b|\bfail(?:s|ed|ing)? to\b|n't", re.IGNORECASE)


def _unresolved_in(text: str) -> bool:
    """True when *text* (prose only) has a sentence that reports something unresolved."""
    for sentence in re.split(r"(?<=[.!?;])\s+|\n+", _clean(text)):
        if _UNRESOLVED.search(sentence) and not (_FIXED.search(sentence) and not _HEDGED.search(sentence)):
            return True
    return False


def interim_reply(db, job_id: str) -> list[int]:
    """0.12.24: hide the chat reply of *job_id*, a turn whose work carries on in a queued next turn: it is
    a step, not a message to the owner, and stays on the job (Activity). Kept in the chat: a reply that
    asks anything (a "?" in its own prose, or a question card), one with images or files, a desk say note
    and an inbox copy. *db* is the caller's open transaction. Returns the ids hidden."""
    if db.execute("SELECT 1 FROM questions WHERE job_id=? LIMIT 1", (job_id,)).fetchone():
        return []
    full = db.execute("SELECT reply_text FROM jobs WHERE id=?", (job_id,)).fetchone()
    if full and "?" in prose(full[0] or ""):  # the whole reply, also past the chat copy's cut
        return []
    # 0.12.76: only the reply posted at the turn's end; one posted while the turn still ran answered the owner
    # before a steer of theirs (scheduler._post_steered_reply) and stays
    ids = [row[0] for row in db.execute(
        "SELECT m.id, m.text FROM messages m JOIN jobs j ON j.id=m.job_id WHERE m.job_id=? AND m.role='assistant'"
        " AND m.kind='message' AND m.hidden=0 AND (m.source IS NULL OR m.source!='inbox')"
        " AND (m.attachments IS NULL OR m.attachments IN ('', '[]'))"
        " AND (j.finished_at IS NULL OR m.created_at>=j.finished_at)",
        (job_id,)).fetchall() if "?" not in prose(row[1] or "")]
    for message_id in ids:
        db.execute("UPDATE messages SET hidden=1 WHERE id=?", (message_id,))
    return ids


def needs_user_phrase(reply: str, reason: str = "", *, owner_only: bool = False) -> str | None:
    """The phrase that says the bot is blocked or needs the user, else None (reply body and status reason).
    Code, quotes and quoted strings in the reply do not count: they are not the bot asking. With
    *owner_only* (0.12.74) only a phrase that asks the owner for something counts, not "still blocked"."""
    text = _clean(f"{prose(reply)}\n{reason}")
    for pattern in (_ASKS_OWNER_RE if owner_only else _NEEDS_INPUT_RE):
        if match := pattern.search(text):
            return match.group(0).strip()
    last = next((line.strip() for line in reversed(text.splitlines()) if line.strip()), "")
    if last.endswith("?") and re.search(r"\b(?:you|your)\b", last, re.IGNORECASE):
        return last[-80:]  # the reply ends by asking the user something
    return None


def blocked_phrase(reply: str, reason: str = "") -> str | None:
    """0.12.74: the "blocked / can't proceed" phrase of *reply* or *reason* (it asks the owner nothing)."""
    text = _clean(f"{prose(reply)}\n{reason}")
    for pattern in _BLOCKED_RE:
        if match := pattern.search(text):
            return match.group(0).strip()
    return None


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?;])\s+|\n+", _clean(text)) if s.strip()]


def _is_wait_sentence(sentence: str) -> bool:
    return bool(_WAIT_WORDS.search(sentence) and _JOB_WORDS.search(sentence) and not OWNER_WORDS.search(sentence))


def blocked_only_on_external(reply: str, reason: str = "") -> bool:
    """0.12.74 review: every sentence (reason and reply prose) that says the bot is blocked or cannot go on
    itself names the external job or bot it waits on (and not the owner). "I'm blocked until the owner
    sends the credentials. The build is pending." is not: its blocked sentence is about the owner. True
    when no sentence says blocked."""
    blocked = [s for s in _sentences(reason) + _sentences(prose(reply)) if any(p.search(s) for p in _BLOCKED_RE)]
    return all(_is_wait_sentence(s) for s in blocked)


def external_wait(reason: str, reply: str = "") -> str | None:
    """0.12.74: the sentence that says the bot waits on an external job or another bot (Railway, CI, a
    build, review or deploy, a watch, a bot's reply), else None. A *reason* that names the owner (or asks
    anything) is never one; in the *reply* a sentence that names the owner does not count."""
    reason = _clean(reason)
    if OWNER_WORDS.search(reason):
        return None
    for text in (reason, prose(reply)):
        for sentence in _sentences(text):
            if _is_wait_sentence(sentence):
                return sentence.strip()[:200]
    return None


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", _clean(text).lower()) if len(w) > 2 and w not in _STOP}


def similarity(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    return len(ta & tb) / len(ta | tb) if ta or tb else 1.0


def made_progress(reply: str, earlier: list[str]) -> bool:
    """False when *reply* reports something still unresolved or repeats one of the *earlier* replies
    (same words after dropping case, punctuation and filler). Progress is a heuristic on the text: a
    turn that moved things forward says so without hedging, and a stuck one keeps saying "still ...".
    """
    if _unresolved_in(prose(reply)):
        return False
    return not any(similarity(reply, old) >= REPEAT_SIMILARITY for old in earlier)


def no_progress_run(replies: list[tuple[str, str]]) -> int:
    """How many of the newest *replies* in a row made no progress (``made_progress``)."""
    stalled = 0
    for i in range(len(replies) - 1, -1, -1):
        if made_progress(replies[i][0], [r for r, _ in replies[max(0, i - 3):i]]):
            break
        stalled += 1
    return stalled


def stop_reason(replies: list[tuple[str, str]]) -> str | None:
    """Why the loop should pause, from the run of "continue" turns since the user last spoke.

    *replies* is [(reply text, status reason)] oldest first, the turn that just ended last."""
    if not replies:
        return None
    reply, reason = replies[-1]
    if phrase := needs_user_phrase(reply, reason):
        return f"the reply says it is blocked or needs you (\"{phrase}\")"
    if len(replies) >= MAX_CONSECUTIVE_CONTINUES:
        return f"{len(replies)} continues in a row without a reply from you"
    stalled = no_progress_run(replies)
    if stalled >= NO_PROGRESS_LIMIT:
        return f"{stalled} continues in a row with no progress"
    return None

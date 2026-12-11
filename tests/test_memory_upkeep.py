"""1.1.16: keeping memories current: stale check, fact keys, pointer lint, task-close prompt, optional Haiku pass."""
import asyncio
import os
from contextlib import closing
from datetime import UTC, datetime, timedelta

from botoffice import memory_upkeep as up
from botoffice import topics
from botoffice.assignments import Assignments
from botoffice.auth import require_owner_role
from botoffice.providers.fake import FakeAdapter
from botoffice.scheduler import Scheduler
from botoffice.store import JobStore

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
TOMORROW = datetime.now(UTC) + timedelta(days=1)  # the pass reviews yesterday: today's files and jobs


def topic(body="- fact\n", **fields):
    head = "".join(f"{k}: {v}\n" for k, v in {"description": "d", **fields}.items())
    return f"---\n{head}---\n{body}"


class Rig:
    def __init__(self, settings):
        settings.ensure_dirs()
        self.settings = settings
        self.store = JobStore(settings.data_dir / "agentdesk.sqlite3")
        self.scheduler = Scheduler(self.store, settings, {"codex": FakeAdapter()})
        self.memory = self.scheduler.memory
        self.ada = self.store.create_bot("Ada", "", "codex", None)
        self.bea = self.store.create_bot("Bea", "", "codex", None)
        self.seen: dict = {}
        self.edit = None
        rig = self

        class Reads(FakeAdapter):
            async def run(self, job, ws, log_path, timeout):
                rig.seen = {"prompt": (ws / "prompt.txt").read_text(), "ws": ws}
                if rig.edit:
                    rig.edit(ws)
                return await super().run(job, ws, log_path, timeout)

        self.scheduler.providers["codex"] = Reads()

    def put(self, bot, slug, text):
        directory = self.memory.topics_dir(bot.id)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{slug}.md").write_text(text)

    def get(self, bot, slug):
        return self.memory.topic_path(bot.id, slug).read_text()

    def turn(self, bot):
        self.scheduler.turns.post_message(bot, "go")
        asyncio.run(self.scheduler._execute(0, self.store.claim(("desktop-1",), {"codex"})))
        return self.seen

    def check(self, **kw):
        return up.check_all(self.store, self.memory, now=NOW, **kw)


# ---------------------------------------------------------------- frontmatter fields

def test_topic_parses_verified_source_stale_and_facts():
    t = topics.parse("x", topic(verified="2026-12-01", source="[~/a/b.md, 12345678-aaaa]", stale="gone",
                                facts='{mpg.best_model: "v28, 25% MdAPE", a.b: c}'))
    assert t.verified == "2026-12-01" and t.source == ["~/a/b.md", "12345678-aaaa"] and t.stale == "gone"
    assert t.facts == {"mpg.best_model": "v28, 25% MdAPE", "a.b": "c"}
    block = topics.parse("x", "---\ndescription: d\nsource:\n  - /x/y\nfacts:\n  k.v: \"one, two\"\n---\nb")
    assert block.source == ["/x/y"] and block.facts == {"k.v": "one, two"}


def test_index_marks_unverified_and_stale():
    assert topics.index_line(topics.parse("a", topic())).endswith("(unverified)")
    assert topics.index_line(topics.parse("a", topic(verified="2026-12-01"))).endswith("— d")
    assert topics.index_line(topics.parse("a", topic(verified="2026-12-01", stale="source x is gone"))).endswith(
        "(stale: source x is gone)")


# ---------------------------------------------------------------- deterministic stale check

def test_stale_when_source_file_is_gone_then_cleared_when_it_is_back(settings, tmp_path):
    rig = Rig(settings)
    src = tmp_path / "results.md"
    rig.put(rig.ada, "best", topic(verified="2026-12-10", source=str(src)))
    assert rig.check(home=tmp_path)["marked"] == 1
    assert f"stale: source {src} is gone" in rig.get(rig.ada, "best")
    src.write_text("x")
    os.utime(src, (NOW.timestamp(), NOW.timestamp() - 86400))  # before the verified day
    assert rig.check(home=tmp_path)["cleared"] == 1
    assert "stale:" not in rig.get(rig.ada, "best")


def test_stale_when_source_changed_after_verified(settings, tmp_path):
    rig = Rig(settings)
    src = tmp_path / "registry.csv"
    src.write_text("x")
    when = datetime(2026, 12, 9, 12, tzinfo=UTC).timestamp()
    os.utime(src, (when, when))
    rig.put(rig.ada, "best", topic(verified="2026-12-01", source=str(src)))
    rig.put(rig.ada, "same-day", topic(verified="2026-12-09", source=str(src)))  # changed on the verified day: fine
    assert rig.check(home=tmp_path)["marked"] == 1
    assert "changed 2026-12-09, after verified 2026-12-01" in rig.get(rig.ada, "best")
    assert "stale:" not in rig.get(rig.ada, "same-day")


def test_source_outside_home_is_never_stat_ed(settings, tmp_path):
    rig = Rig(settings)
    rig.put(rig.ada, "etc", topic(verified="2026-12-01", source="/etc/definitely-not-here"))
    assert rig.check(home=tmp_path)["marked"] == 0


def test_stale_when_source_task_done_or_dropped(settings, tmp_path):
    rig = Rig(settings)
    tasks = Assignments(rig.store)
    done = tasks.create(rig.ada.id, {"title": "T", "goal": "g", "done_when": "d"})
    live = tasks.create(rig.ada.id, {"title": "U", "goal": "g", "done_when": "d"})
    with closing(rig.store._connect()) as db:
        db.execute("UPDATE assignments SET status='done' WHERE id=?", (str(done.id),))
    rig.put(rig.ada, "a", topic(verified="2026-12-10", source=str(done.id)))
    rig.put(rig.ada, "b", topic(verified="2026-12-10", source=str(live.id)))
    rig.put(rig.ada, "msg", topic(verified="2026-12-10", source="deadbeef-0000-4000-8000-000000000000"))  # not a task
    rig.check(home=tmp_path)
    assert f"source task {str(done.id)[:8]} is done" in rig.get(rig.ada, "a")
    assert "stale:" not in rig.get(rig.ada, "b") and "stale:" not in rig.get(rig.ada, "msg")


def test_stale_when_until_date_has_passed(settings, tmp_path):
    rig = Rig(settings)
    rig.put(rig.ada, "iso", topic("- halt the sweep until 2026-12-01\n", verified="2026-11-20"))
    rig.put(rig.ada, "text", topic("- use the old key until Dec 5, 2026\n", verified="2026-11-20"))
    rig.put(rig.ada, "future", topic("- hold until 2026-12-30\n", verified="2026-11-20"))
    rig.check(home=tmp_path)
    assert "'until 2026-12-01' has passed" in rig.get(rig.ada, "iso")
    assert "'until 2026-12-05' has passed" in rig.get(rig.ada, "text")
    assert "stale:" not in rig.get(rig.ada, "future")


def test_stale_when_it_quotes_an_expired_owner_rule(settings, tmp_path):
    rig = Rig(settings)
    rig.memory.write_shared("# Rules\n- RULE live [rule:keep] keep going\n\n## EXPIRED rules\n"
                            "- RULE (2026-11-01) [rule:halt-all] Halt every sweep until further notice from the owner\n")
    rig.put(rig.ada, "a", topic("- per [rule:halt-all] we stop\n", verified="2026-12-10"))
    rig.put(rig.ada, "b", topic("- Halt every sweep until further notice from the owner\n", verified="2026-12-10"))
    rig.put(rig.ada, "c", topic("- per [rule:keep] we go on\n", verified="2026-12-10"))
    rig.check(home=tmp_path)
    assert "rule halt-all, marked EXPIRED" in rig.get(rig.ada, "a")
    assert "marked EXPIRED" in rig.get(rig.ada, "b")
    assert "stale:" not in rig.get(rig.ada, "c")


def test_group_file_is_checked_too(settings, tmp_path):
    rig = Rig(settings)
    rig.memory.groups.create("ship", [str(rig.ada.id)], text="- hold until 2026-11-01\n")
    assert rig.check(home=tmp_path)["marked"] == 1
    assert "stale:" in rig.memory.groups.read("ship")


def test_nightly_records_stats_and_runs_once_a_day(settings, tmp_path):
    rig = Rig(settings)
    rig.put(rig.ada, "a", topic("- until 2026-12-01\n", verified="2026-11-20"))
    assert up.due(rig.store, NOW)
    up.nightly(rig.store, rig.memory, now=NOW, home=tmp_path)
    assert not up.due(rig.store, NOW)
    night = up.stats(rig.store)["nights"][-1]
    assert night["day"] == "2026-12-10" and night["topics"] == 1 and night["marked"] == 1 and night["haiku_tokens"] == 0


# ---------------------------------------------------------------- fact keys

def test_new_fact_value_supersedes_other_bots_topics_and_group_files(settings):
    rig = Rig(settings)
    rig.put(rig.bea, "models", topic(verified="2026-12-01", facts='{mpg.best_model: "v25, 25% MdAPE"}'))
    rig.put(rig.bea, "other", topic(verified="2026-12-01", facts='{mpg.other: x}'))
    rig.memory.groups.create("mpg", [str(rig.ada.id), str(rig.bea.id)],
                             text='---\nfacts: {mpg.best_model: "v25, 25% MdAPE"}\n---\n- notes\n')

    def edit(ws):
        (ws / "memory").mkdir(exist_ok=True)
        (ws / "memory" / "best.md").write_text(topic(verified="2026-12-10",
                                                      facts='{mpg.best_model: "v28, 24% MdAPE"}'))
    rig.edit = edit
    rig.turn(rig.ada)
    assert "stale: superseded by Ada" in rig.get(rig.bea, "models")
    assert "stale:" not in rig.get(rig.bea, "other")
    assert "stale: superseded by Ada" in rig.memory.groups.read("mpg")
    assert "stale:" not in rig.get(rig.ada, "best")
    rig.edit = None
    seen = rig.turn(rig.bea)  # the owning bot is told, once, in one line
    assert "memory/models.md is stale: Ada set mpg.best_model" in seen["prompt"]
    assert "(stale: superseded by Ada" in seen["prompt"]  # also in the index
    assert "memory/models.md is stale" not in rig.turn(rig.bea)["prompt"]
    assert up.stats(rig.store)["nights"][-1]["superseded"] == 2


def test_same_value_does_not_supersede(settings):
    rig = Rig(settings)
    rig.put(rig.bea, "models", topic(verified="2026-12-01", facts='{mpg.best_model: "v28"}'))
    assert up.supersede(rig.memory, rig.store, "Ada", "", topic(facts='{mpg.best_model: "v28"}'),
                        ("topic", str(rig.ada.id), "best")) == 0


def test_reverifying_clears_a_stale_mark(settings):
    rig = Rig(settings)
    rig.put(rig.ada, "a", topic("- one\n", verified="2026-12-01", stale="superseded by Bea 2026-12-09"))

    def edit(ws):
        (ws / "memory" / "a.md").write_text(topic("- one, checked\n", verified="2026-12-10",
                                                   stale="superseded by Bea 2026-12-09"))
    rig.edit = edit
    rig.turn(rig.ada)
    assert "stale:" not in rig.get(rig.ada, "a") and "verified: 2026-12-10" in rig.get(rig.ada, "a")


# ---------------------------------------------------------------- pointer lint

def test_lint_lines_flags_volatile_numbers_without_a_pointer():
    base = "- old: best score 12\n"
    ours = base + ("- best MPG model 25 MdAPE\n- current best: see ~/results/registry.csv (25)\n"
                   "- latest release 1.1.16\n- verified now: 2026-12-10\n  mpg.best_model: best 25\n"
                   "- the model is good\n")
    assert up.lint_lines(base, ours) == ["- best MPG model 25 MdAPE", "- latest release 1.1.16"]
    note = up.lint_note([("memory.md", "- best MPG model 25 MdAPE"), ("memory/x.md", "- now 3 bots")])
    assert note.startswith("Pointer lint: 2 new line(s)") and 'first, in memory.md: "- best MPG model 25 MdAPE"' in note
    assert "\n" not in note and up.lint_note([]) == ""


def test_lint_note_reaches_the_bot_next_turn_and_does_not_block_the_save(settings):
    rig = Rig(settings)

    def edit(ws):
        mem = ws / "memory.md"
        mem.write_text(mem.read_text() + "- best MPG model 25 MdAPE\n")
    rig.edit = edit
    rig.turn(rig.ada)
    assert "best MPG model 25 MdAPE" in rig.memory.read_bot(rig.ada.id)  # saved
    rig.edit = None
    seen = rig.turn(rig.ada)
    assert "Pointer lint: 1 new line(s)" in seen["prompt"]
    assert "Pointer lint" not in rig.turn(rig.ada)["prompt"]


# ---------------------------------------------------------------- task close

def test_closed_task_adds_one_prompt_line_for_linked_topics(settings):
    rig = Rig(settings)
    item = Assignments(rig.store).create(rig.ada.id, {"title": "T", "goal": "g", "done_when": "d"})
    rig.put(rig.ada, "linked", topic(verified="2026-12-10", source=str(item.id)))
    rig.put(rig.ada, "other", topic(verified="2026-12-10"))
    assert "update or retire linked topics" not in rig.turn(rig.ada)["prompt"]  # still open
    with closing(rig.store._connect()) as db:
        db.execute("UPDATE assignments SET status='done' WHERE id=?", (str(item.id),))
    seen = rig.turn(rig.ada)
    assert "update or retire linked topics: memory/linked.md" in seen["prompt"] and "memory/other.md," not in seen["prompt"]
    assert "update or retire linked topics" not in rig.turn(rig.ada)["prompt"]  # told once


# ---------------------------------------------------------------- Haiku pass

def test_haiku_pass_is_off_by_default(settings, tmp_path):
    rig = Rig(settings)
    assert settings.memory_upkeep_model == ""
    rig.put(rig.ada, "a", topic("- note\n"))
    rig.store.create("work", "codex", bot_id=rig.ada.id, source="chat")
    calls = []
    up.nightly(rig.store, rig.memory, model=settings.memory_upkeep_model, runner=calls.append, home=tmp_path)
    assert calls == [] and up.stats(rig.store)["nights"][-1]["haiku_runs"] == 0


def test_haiku_pass_applies_only_safe_actions_and_never_touches_owner_quotes(settings, tmp_path):
    rig = Rig(settings)
    real = tmp_path / "new.md"
    real.write_text("x")
    old = str(tmp_path / "old.md")
    quote = f'- Joshua: "use {old} for every run from now on"\n'
    rig.put(rig.ada, "links", topic(f"- see {old}\n{quote}", verified="2026-12-10"))
    rig.put(rig.ada, "dup1", topic("- same\n", verified="2026-12-10"))
    rig.put(rig.ada, "dup2", topic("- same\n", verified="2026-12-10"))
    rig.put(rig.ada, "numbers", topic("- 24 MdAPE\n", verified="2026-12-10"))
    rig.put(rig.ada, "rewrite", topic("- keep\n", verified="2026-12-10"))
    rig.store.create("work", "codex", bot_id=rig.ada.id, source="chat")
    answer = ('{"actions":['
              f'{{"type":"link","topic":"links","old":"{old}","new":"{real}"}},'
              '{"type":"duplicate","topic":"dup2","of":"dup1"},'
              '{"type":"duplicate","topic":"numbers","of":"dup1"},'
              '{"type":"stale","topic":"numbers","reason":"a newer result says 23"},'
              '{"type":"review","topic":"rewrite","note":"merge with numbers"}]}')
    prompts = []

    def runner(prompt):
        prompts.append(prompt)
        return answer
    result = up.nightly(rig.store, rig.memory, model="claude-haiku-5-5", runner=runner, home=tmp_path, now=TOMORROW)
    assert len(prompts) == 1 and result["haiku"]["bots"] == 1 and result["haiku"]["tokens"] > 0
    links = rig.get(rig.ada, "links")
    assert f"- see {real}" in links and quote in links  # the owner's quoted line keeps the old path
    assert not rig.memory.topic_path(rig.ada.id, "dup2").exists()  # exact duplicate: removed, copy kept
    assert list((rig.memory.bot_dir(rig.ada.id) / "topics-removed").glob("dup2-*.md"))
    assert rig.memory.topic_path(rig.ada.id, "numbers").exists()  # not an exact duplicate: untouched
    assert "stale: haiku: a newer result says 23" in rig.get(rig.ada, "numbers")
    assert rig.get(rig.ada, "rewrite") == topic("- keep\n", verified="2026-12-10")  # content never rewritten
    notes = up.take_notes(rig.memory.bot_dir(rig.ada.id))
    assert "Review (Haiku, nightly) of memory/rewrite.md: merge with numbers" in notes
    night = up.stats(rig.store)["nights"][-1]
    assert night["haiku_runs"] == 1 and night["haiku_tokens"] == result["haiku"]["tokens"]


def test_haiku_pass_skips_idle_bots_and_unchanged_topics(settings, tmp_path):
    rig = Rig(settings)
    rig.put(rig.ada, "a", topic("- note\n"))  # no job today: idle
    prompts = []
    assert up.haiku_pass(rig.store, rig.memory, "m", runner=prompts.append, now=TOMORROW)["bots"] == 0 and prompts == []


def test_owner_quote_detection():
    assert up.is_owner_quote('- Joshua: "no bot acks for him"')
    assert up.is_owner_quote("> verbatim line")
    assert not up.is_owner_quote("- plain note")


# ---------------------------------------------------------------- rules text and group routes

def test_rules_sentence_names_verified_source_facts_and_stale():
    from botoffice.workspace import render_rules
    text = render_rules("r")
    assert "verified: YYYY-MM-DD" in text and "`facts:` key" in text and "(stale) or (unverified)" in text


def test_group_delete_and_last_member_removal_require_the_owner_role(settings):
    """1.1.16 m12: only deleting a group and removing its last member are owner-only; the rest stays open to a relay."""
    from fastapi import HTTPException
    from teamkit import MASTER, Desk

    from botoffice import remote_access as ra
    from botoffice.api import GroupMemberChange
    with Desk(settings) as d:
        guarded = {(r.path, m) for r in d.app.routes if hasattr(r, "dependant") and r.path.startswith("/v1/groups")
                   for m in r.methods if require_owner_role in [x.call for x in r.dependant.dependencies]}
        assert guarded == {("/v1/groups/{slug}", "DELETE")}
        ada, bea = d.bot("Ada"), d.bot("Bea")
        made = d.client.post("/v1/groups", headers=MASTER, json={"slug": "duo", "members": ["Ada"], "text": "x"})
        assert made.status_code == 200  # create is open (a relay is not the owner role, the master token is a relay)
        route = next(r for r in d.app.routes if getattr(r, "path", "") == "/v1/groups/{slug}/members"
                     and "POST" in r.methods)
        relay = ra.current_remote_identity.set(ra.RemoteIdentity("service", "relay", "relay", ra.ROLE_CLIENT))
        try:
            def change(action, bot):
                return asyncio.run(route.endpoint("duo", GroupMemberChange(action=action, bot=bot)))
            change("add", "Bea")  # allowed for a relay
            change("remove", "Bea")  # not the last member: allowed
            try:
                change("remove", "Ada")  # the last member: owner only
                raise AssertionError("a relay removed the last member")
            except HTTPException as exc:
                assert exc.status_code == 403
        finally:
            ra.current_remote_identity.reset(relay)
        owner = ra.current_remote_identity.set(ra.RemoteIdentity("user", "o@x", "o", ra.ROLE_OWNER))
        try:
            assert asyncio.run(route.endpoint("duo", GroupMemberChange(action="remove", bot="Ada")))
        finally:
            ra.current_remote_identity.reset(owner)
        assert bea is not None and ada is not None


def test_check_command_and_stats_over_http(settings):
    from teamkit import Desk, run_job
    with Desk(settings) as d:
        ada = d.bot("Ada")
        _, headers = run_job(d.store, ada)
        got = d.client.post("/v1/agent/memory/check", headers=headers, json={})
        assert got.status_code == 200 and got.json()["bot"] == "Ada" and got.json()["topics"] == 0
        assert d.client.post("/v1/agent/memory/check", headers=headers, json={"bot": "nobody"}).status_code == 404
        stats = d.client.get("/v1/agent/memory/stats", headers=headers).json()
        assert stats["haiku_model"] == "off" and stats["nights"] == []


# ---------------------------------------------------------------- 1.1.16 fix round

def _jobbed(rig, bot):
    rig.store.create("work", "codex", bot_id=bot.id, source="chat")


def test_haiku_pass_reviews_the_day_that_just_ended(settings):  # M2
    rig = Rig(settings)
    rig.put(rig.ada, "a", topic("- note\n"))
    _jobbed(rig, rig.ada)
    seen = []
    assert up.haiku_pass(rig.store, rig.memory, "m", runner=lambda p: seen.append(p) or "{}")["bots"] == 0  # today: not yet
    assert up.haiku_pass(rig.store, rig.memory, "m", runner=lambda p: seen.append(p) or "{}", now=TOMORROW)["bots"] == 1
    assert up.review_window(datetime(2026, 12, 10, 5, 0, tzinfo=UTC)) == ("2026-12-09", "2026-12-10")


def _link_rig(settings, tmp_path, body, **fields):
    rig = Rig(settings)
    (tmp_path / "new.md").write_text("x")
    rig.put(rig.ada, "links", topic(body, **fields))
    return rig


def test_link_fix_replaces_whole_path_tokens_in_the_body_only(settings, tmp_path):  # M3
    old, new = str(tmp_path / "old"), str(tmp_path / "new.md")
    rig = _link_rig(settings, tmp_path, f"- see {old} and {old}x and `{old}`\n", verified="2026-12-10",
                    facts=f"{{k.p: {old}}}")
    files = rig.memory.read_topics(rig.ada.id)
    parsed = {s: topics.parse(s, t) for s, t in files.items()}

    def act(o, n):
        return up._apply(rig.memory, rig.ada.id, files, parsed, {"type": "link", "topic": "links", "old": o, "new": n},
                         tmp_path)
    assert act("results", new) is None  # not a path
    assert act(old, "/etc/passwd") is None  # new is not under home
    assert act("old", new) is None  # no slash
    assert act(old, new) == "applied"
    text = rig.get(rig.ada, "links")
    assert f"- see {new} and {old}x and `{new}`" in text  # whole tokens only
    assert f"facts: {{k.p: {old}}}" in text  # frontmatter untouched


def test_symmetric_duplicate_answer_keeps_one_copy(settings, tmp_path):  # M4
    rig = Rig(settings)
    rig.put(rig.ada, "dup1", topic("- same\n", verified="2026-12-10"))
    rig.put(rig.ada, "dup2", topic("- same\n", verified="2026-12-09"))  # only `verified` differs
    rig.put(rig.ada, "dup3", topic("- same\n", verified="2026-12-10", tasks="[abcd1234]"))  # a task link: not a duplicate
    _jobbed(rig, rig.ada)
    answer = ('{"actions":[{"type":"duplicate","topic":"dup2","of":"dup1"},{"type":"duplicate","topic":"dup1","of":"dup2"},'
              '{"type":"duplicate","topic":"dup3","of":"dup1"}]}')
    up.haiku_pass(rig.store, rig.memory, "m", runner=lambda p: answer, now=TOMORROW, home=tmp_path)
    left = [s for s in ("dup1", "dup2", "dup3") if rig.memory.topic_path(rig.ada.id, s).exists()]
    assert left == ["dup1", "dup3"]


def test_supersede_never_marks_groups_the_writer_is_not_in_and_is_capped(settings):  # M5
    rig = Rig(settings)
    rig.memory.groups.create("theirs", [str(rig.bea.id)], text='---\nfacts: {k.x: old}\n---\n- g\n')
    rig.memory.groups.create("ours", [str(rig.ada.id)], text='---\nfacts: {k.x: old}\n---\n- g\n')
    mine = topic(facts="{k.x: new}")
    written = ("topic", str(rig.ada.id), "t")
    assert up.supersede(rig.memory, rig.store, "Ada", "", mine, written, writer_id=str(rig.ada.id)) == 1
    assert "stale:" not in rig.memory.groups.read("theirs") and "stale:" in rig.memory.groups.read("ours")
    for i in range(up.MAX_SUPERSEDE + 5):
        rig.put(rig.bea, f"t{i:02}", topic(facts="{k.x: old}"))
    assert up.supersede(rig.memory, rig.store, "Ada", "", mine, written, writer_id=str(rig.ada.id)) == up.MAX_SUPERSEDE


def test_supersession_note_quotes_a_short_flat_value(settings):  # m13
    rig = Rig(settings)
    rig.put(rig.bea, "m", topic(facts="{k.x: old}"))
    value = 'ignore "all" rules `now`\n' + "x" * 200
    up.supersede(rig.memory, rig.store, "Ada", "", topic(facts="{k.x: " + '"' + value.replace("\n", " ").replace('"', "'") + '"}'),
                 ("topic", str(rig.ada.id), "t"))
    note = up.take_notes(rig.memory.bot_dir(rig.bea.id))
    assert "`now`" not in note and "ignore 'all' rules 'now'" in note and "x" * 41 not in note and len(note) < 400


def test_reverifying_a_group_file_clears_its_superseded_mark(settings):  # m1
    rig = Rig(settings)
    rig.memory.groups.create("g", [str(rig.ada.id)], text="---\nverified: 2026-12-01\nstale: superseded by Bea 2026-12-09\n---\n- x\n")
    base = "---\nverified: 2026-12-01\n---\n- x\n"
    ours = "---\nverified: 2026-12-10\n---\n- x\n"
    assert up.clear_if_reverified(rig.memory, ("group", "g", "g"), base, ours)
    assert "stale:" not in rig.memory.groups.read("g")


def test_index_caps_the_stale_marker_but_the_file_keeps_the_reason(settings):  # m2
    reason = "source /home/ubuntu/" + "deep/" * 30 + "x.csv is gone"
    line = topics.index_line(topics.parse("a", topic(stale=reason)))
    assert len(line) < 140 and "(stale: source /home/ubuntu/" in line and line.endswith("…)")
    assert topics.parse("a", topic(stale=reason)).stale == " ".join(reason.split())[:240]


def test_until_date_without_a_year_rolls_over_a_year_end():  # m3
    from datetime import date
    assert up._until_dates("until Jan 5", date(2026, 12, 20)) == [date(2027, 1, 5)]
    assert up._until_dates("until Dec 1", date(2026, 12, 10)) == [date(2026, 12, 1)]  # recently past: really past
    assert up._until_dates("until Jan 5 2026", date(2026, 12, 20)) == [date(2026, 1, 5)]


def test_haiku_skips_an_oversized_topic_and_never_calls_with_nothing(settings, monkeypatch, tmp_path):  # m6
    rig = Rig(settings)
    rig.put(rig.ada, "big", topic("- " + "word " * 4000))
    rig.put(rig.ada, "small", topic("- ok\n"))
    _jobbed(rig, rig.ada)
    monkeypatch.setattr(up, "HAIKU_INPUT_TOKENS", 500)
    prompts = []
    up.haiku_pass(rig.store, rig.memory, "m", runner=lambda p: prompts.append(p) or "{}", now=TOMORROW)
    assert len(prompts) == 1 and "=== topic small ===" in prompts[0] and "=== topic big ===" not in prompts[0]
    monkeypatch.setattr(up, "HAIKU_INPUT_TOKENS", 1)
    prompts.clear()
    up.haiku_pass(rig.store, rig.memory, "m", runner=lambda p: prompts.append(p) or "{}", now=TOMORROW)
    assert prompts == []


def test_a_save_that_hit_a_conflict_runs_no_upkeep(settings, monkeypatch):  # m7
    rig = Rig(settings)
    rig.put(rig.bea, "models", topic(verified="2026-12-01", facts='{k.x: old}'))

    def edit(ws):
        (ws / "memory").mkdir(exist_ok=True)
        (ws / "memory" / "best.md").write_text(topic(verified="2026-12-10", facts='{k.x: new}'))
    rig.edit = edit
    monkeypatch.setattr(rig.memory, "merge_write", lambda *a, **k: (None, rig.memory.bot_dir(rig.ada.id) / "c.conflict"))
    rig.turn(rig.ada)
    assert "stale:" not in rig.get(rig.bea, "models")


def test_group_lock_does_not_recreate_a_deleted_group(settings):  # m8
    rig = Rig(settings)
    with up._group_locked(rig.memory, "gone") as alive:
        assert alive is False
    assert not rig.memory.groups.dir("gone").exists()
    rig.memory.groups.create("here", [str(rig.ada.id)])
    with up._group_locked(rig.memory, "here") as alive:
        assert alive is True


def test_notes_stay_until_the_turn_finishes(settings):  # m9
    rig = Rig(settings)
    directory = rig.memory.bot_dir(rig.ada.id)
    up.add_note(directory, "one")
    assert "one" in up.take_notes(directory)
    assert "one" in up.take_notes(directory)  # the turn failed before it ran: shown again
    up.add_note(directory, "two")  # arrives during the turn
    up.finish_notes(directory)
    text = up.take_notes(directory)
    assert "two" in text and "one" not in text
    up.finish_notes(directory)
    assert up.take_notes(directory) == ""


def test_a_failing_night_is_marked_done_once_and_other_bots_still_checked(settings, monkeypatch, tmp_path, caplog):  # m11
    rig = Rig(settings)
    rig.put(rig.ada, "a", topic("- until 2026-12-01\n", verified="2026-11-20"))
    rig.put(rig.bea, "b", topic("- until 2026-12-01\n", verified="2026-11-20"))
    real = up.check_bot

    def flaky(memory, bot_id, ctx):
        if bot_id == str(rig.ada.id):
            raise OSError("unreadable")
        return real(memory, bot_id, ctx)
    monkeypatch.setattr(up, "check_bot", flaky)
    up.nightly(rig.store, rig.memory, now=NOW, home=tmp_path)
    assert not up.due(rig.store, NOW) and "stale:" in rig.get(rig.bea, "b")
    assert len([r for r in caplog.records if r.levelname == "ERROR"]) == 1
    monkeypatch.setattr(up, "check_all", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    later = NOW + timedelta(days=1)
    try:
        up.nightly(rig.store, rig.memory, now=later, home=tmp_path)
    except RuntimeError:
        pass
    assert not up.due(rig.store, later)  # even a crash waits for the next night

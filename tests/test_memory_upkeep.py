"""1.1.16: keeping memories current: stale check, fact keys, pointer lint, task-close prompt, optional Haiku pass."""
import asyncio
import os
from contextlib import closing
from datetime import UTC, datetime

from botoffice import memory_upkeep as up
from botoffice import topics
from botoffice.assignments import Assignments
from botoffice.auth import require_owner_role
from botoffice.providers.fake import FakeAdapter
from botoffice.scheduler import Scheduler
from botoffice.store import JobStore

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)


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
    result = up.nightly(rig.store, rig.memory, model="claude-haiku-5-5", runner=runner, home=tmp_path)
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
    assert up.haiku_pass(rig.store, rig.memory, "m", runner=prompts.append)["bots"] == 0 and prompts == []


def test_owner_quote_detection():
    assert up.is_owner_quote('- Joshua: "no bot acks for him"')
    assert up.is_owner_quote("> verbatim line")
    assert not up.is_owner_quote("- plain note")


# ---------------------------------------------------------------- rules text and group routes

def test_rules_sentence_names_verified_source_facts_and_stale():
    from botoffice.workspace import render_rules
    text = render_rules("r")
    assert "verified: YYYY-MM-DD" in text and "`facts:` key" in text and "(stale) or (unverified)" in text


def test_group_owner_actions_require_the_owner_role(settings):
    from fastapi import HTTPException

    from botoffice import remote_access as ra
    from botoffice.api import make_app
    app = make_app(settings)
    guarded = {(r.path, m) for r in app.routes if hasattr(r, "dependant") and r.path.startswith("/v1/groups")
               for m in r.methods if require_owner_role in [d.call for d in r.dependant.dependencies]}
    assert guarded == {("/v1/groups", "POST"), ("/v1/groups/{slug}/memory", "PUT"), ("/v1/groups/{slug}", "DELETE"),
                       ("/v1/groups/{slug}/members", "POST")}
    token = ra.current_remote_identity.set(ra.RemoteIdentity("service", "relay", "relay", ra.ROLE_CLIENT))
    try:
        try:
            asyncio.run(require_owner_role())
            raise AssertionError("a relay token passed")
        except HTTPException as exc:
            assert exc.status_code == 403
    finally:
        ra.current_remote_identity.reset(token)
    token = ra.current_remote_identity.set(ra.RemoteIdentity("user", "o@x", "o", ra.ROLE_OWNER))
    try:
        asyncio.run(require_owner_role())
    finally:
        ra.current_remote_identity.reset(token)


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

"""1.1.14: per-bot topic memories (memory/<slug>.md), the generated index, task-linked inlining, lint notes."""
import asyncio
import os

from botoffice.assignments import Assignments
from botoffice.compaction import estimate_tokens
from botoffice.providers.fake import FakeAdapter
from botoffice.scheduler import Scheduler
from botoffice.store import JobStore
from botoffice import topics

INDEX_HEADER = "Your topic memories (memory/; open one when the work needs it):"


def topic(description="how the printer is calibrated", body="- trap: warm up first\n", extra=""):
    head = f"description: {description}\n" if description else ""
    return f"---\n{head}{extra}---\n{body}"


class Rig:
    def __init__(self, settings):
        settings.ensure_dirs()
        self.store = JobStore(settings.data_dir / "agentdesk.sqlite3")
        self.scheduler = Scheduler(self.store, settings, {"codex": FakeAdapter()})
        self.bot = self.store.create_bot("Ada", "", "codex", None)
        self.memory = self.scheduler.memory
        self.seen: dict = {}
        self.edit = None
        rig = self

        class Reads(FakeAdapter):
            async def run(self, job, ws, log_path, timeout):
                rig.seen = {"prompt": (ws / "prompt.txt").read_text(), "resume": (ws / "prompt-resume.txt").read_text(),
                            "ws": ws, "files": sorted(p.name for p in (ws / "memory").glob("*")) if (ws / "memory").exists() else []}
                if rig.edit:
                    rig.edit(ws)
                return await super().run(job, ws, log_path, timeout)

        self.scheduler.providers["codex"] = Reads()

    def put(self, name, text):
        directory = self.memory.topics_dir(self.bot.id)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(text)

    def turn(self):
        self.scheduler.turns.post_message(self.bot, "go")
        asyncio.run(self.scheduler._execute(0, self.store.claim(("desktop-1",), {"codex"})))
        return self.seen


def test_topic_is_copied_into_the_job_dir_and_indexed_in_both_prompts(settings):
    rig = Rig(settings)
    rig.put("calibration.md", topic(extra="tasks: [abcd1234ef]\n"))
    seen = rig.turn()
    assert seen["files"] == ["calibration.md"]
    line = "- memory/calibration.md — how the printer is calibrated [tasks: abcd1234ef]"
    assert INDEX_HEADER in seen["prompt"] and line in seen["prompt"]
    assert INDEX_HEADER in seen["resume"] and line in seen["resume"]  # nothing saved yet: shown
    assert "memory/" in (seen["ws"] / "SELF.md").read_text()


def test_resume_prompt_shows_the_index_only_when_it_changed(settings):
    rig = Rig(settings)
    rig.put("calibration.md", topic())
    rig.turn()
    seen = rig.turn()
    assert INDEX_HEADER in seen["prompt"] and INDEX_HEADER not in seen["resume"]
    rig.put("calibration.md", topic("a new description"))
    seen = rig.turn()
    assert "a new description" in seen["resume"]


def test_no_block_without_topics(settings):
    seen = Rig(settings).turn()
    assert INDEX_HEADER not in seen["prompt"] and INDEX_HEADER not in seen["resume"]
    assert "memory" not in seen["files"]


def test_edit_add_and_delete_are_saved_back(settings):
    rig = Rig(settings)
    rig.put("keep.md", topic(body="one\ntwo\nthree\n"))
    rig.put("gone.md", topic("to delete"))

    def edit(ws):
        (ws / "memory" / "keep.md").write_text(topic(body="one\ntwo\nthree\nfour\n"))
        (ws / "memory" / "fresh.md").write_text(topic("brand new"))
        (ws / "memory" / "gone.md").unlink()

    rig.edit = edit
    rig.turn()
    saved = rig.memory.read_topics(rig.bot.id)
    assert sorted(saved) == ["fresh", "keep"] and saved["keep"].endswith("four\n")


def test_changed_file_is_three_way_merged_and_a_concurrent_edit_blocks_deletion(settings):
    rig = Rig(settings)
    rig.put("keep.md", topic(body="a\nb\nc\n"))
    rig.put("gone.md", topic("to delete"))

    def edit(ws):
        (ws / "memory" / "keep.md").write_text(topic(body="a\nb\nc\nours\n"))
        (ws / "memory" / "gone.md").unlink()
        # another writer changed both files in the store meanwhile
        rig.put("keep.md", topic(body="theirs\na\nb\nc\n"))
        rig.put("gone.md", topic("edited elsewhere"))

    rig.edit = edit
    rig.turn()
    saved = rig.memory.read_topics(rig.bot.id)
    assert "theirs" in saved["keep"] and "ours" in saved["keep"]
    assert "gone" in saved and "edited elsewhere" in saved["gone"]


def test_task_linked_topic_is_inlined_on_an_assignment_turn_only(settings):
    rig = Rig(settings)
    item = Assignments(rig.store).create(rig.bot.id, {"title": "T", "goal": "g", "done_when": "d"})
    rig.put("linked.md", topic("for the task", "SECRET-LINKED-BODY\n", f"tasks: [{str(item.id)[:8]}]\n"))
    rig.put("other.md", topic("other", "OTHER-BODY\n", "tasks: [deadbeef00]\n"))
    seen = rig.turn()
    assert "Topic memories linked to this task:" not in seen["prompt"] and "SECRET-LINKED-BODY" not in seen["prompt"]
    Assignments(rig.store).start(item.id)
    asyncio.run(rig.scheduler._execute(0, rig.store.claim(("desktop-1",), {"codex"})))
    assert "Topic memories linked to this task:" in rig.seen["prompt"]
    assert "SECRET-LINKED-BODY" in rig.seen["prompt"] and "SECRET-LINKED-BODY" in rig.seen["resume"]
    assert "OTHER-BODY" not in rig.seen["prompt"]


def test_linked_budget_overflow_lists_pointers():
    big = topic("big", "x" * 12_000 + "\n", "tasks: [abcd1234]\n")
    parsed = topics.parse_all({"a-first": big, "b-second": big, "c-third": big})
    out = topics.linked_block(parsed, "abcd1234-0000-0000-0000-000000000000")
    assert out.count("--- memory/") == 1 and "memory/a-first.md" in out.split("Linked too")[0]
    assert "memory/b-second.md (about" in out and "memory/c-third.md (about" in out
    assert estimate_tokens("x" * 12_000) <= topics.LINKED_BUDGET_TOKENS < 2 * estimate_tokens("x" * 12_000)


def test_invalid_names_links_and_oversize_files_are_skipped(settings, tmp_path):
    rig = Rig(settings)
    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET")
    directory = rig.memory.topics_dir(rig.bot.id)
    directory.mkdir(parents=True, exist_ok=True)
    rig.put("good.md", topic())
    rig.put("Bad_Name.md", topic())
    rig.put("notes.txt", "x")
    rig.put("huge.md", topic(body="x" * (topics.MAX_TOPIC_BYTES + 1)))
    os.symlink(outside, directory / "link.md")
    assert sorted(rig.memory.read_topics(rig.bot.id)) == ["good"]
    seen = rig.turn()
    assert seen["files"] == ["good.md"] and "SECRET" not in seen["prompt"]


def test_more_than_200_topics_are_capped(settings, tmp_path):
    for i in range(205):
        (tmp_path / f"t{i:03d}.md").write_text(topic())
    assert len(topics.read_dir(tmp_path)) == topics.MAX_TOPICS


def test_job_dir_link_and_invalid_names_are_not_saved_and_not_deletions(settings, tmp_path):
    rig = Rig(settings)
    rig.put("keep.md", topic())
    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET")

    def edit(ws):
        (ws / "memory" / "keep.md").unlink()
        os.symlink(outside, ws / "memory" / "keep.md")
        os.symlink(outside, ws / "memory" / "evil.md")
        (ws / "memory" / "Bad Name.md").write_text(topic())

    rig.edit = edit
    rig.turn()
    saved = rig.memory.read_topics(rig.bot.id)
    assert sorted(saved) == ["keep"] and "SECRET" not in saved["keep"]


def test_lint_notes_for_missing_description_oversize_topic_and_big_index(settings):
    rig = Rig(settings)
    rig.put("nodesc.md", topic(description=""))
    rig.put("huge.md", topic("huge", "word " * 3_500))
    seen = rig.turn()
    assert "ERROR: memory/nodesc.md has no description" in seen["prompt"]
    assert "ERROR: memory/nodesc.md has no description" in seen["resume"]
    assert "ERROR: memory/huge.md is about" in seen["prompt"] and "3,000-token limit" in seen["prompt"]
    parsed = topics.parse_all({f"t{i:03d}": topic("d" * 150) for i in range(60)})
    assert "topic index is about" in topics.lint_note(parsed, topics.index_block(parsed))


def test_parse_frontmatter():
    parsed = topics.parse("x", topic("d", "body\n", "tasks: [ABCD1234, short, 0123456789ab]\nstatus: confirmed\n"))
    assert parsed.description == "d" and parsed.tasks == ["abcd1234", "0123456789ab"]
    assert parsed.status == "confirmed" and parsed.body == "body"
    assert topics.parse("y", "no frontmatter").description == ""

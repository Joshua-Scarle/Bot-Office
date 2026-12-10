"""1.1.15: group shared memory (groups/<slug>.md), member editing, cross-bot memory read, compact-style wording."""
import asyncio

import pytest

from botoffice import groups as groups_mod
from botoffice.compaction import COMPACT_POLICY, COMPACT_STYLE, working_over_limit_note
from botoffice.memory import Memory
from botoffice.providers.fake import FakeAdapter
from botoffice.scheduler import Scheduler
from botoffice.store import JobStore
from botoffice.workspace import render_rules

from teamkit import MASTER, Desk, run_job, set_bot


class Rig:
    def __init__(self, settings):
        settings.ensure_dirs()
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
                gdir = ws / "groups"
                rig.seen = {"self": (ws / "SELF.md").read_text(),
                            "groups": {p.name: p.read_text() for p in gdir.glob("*")} if gdir.exists() else {}}
                if rig.edit:
                    rig.edit(ws)
                return await super().run(job, ws, log_path, timeout)

        self.scheduler.providers["codex"] = Reads()

    def turn(self, bot):
        self.scheduler.turns.post_message(bot, "go")
        asyncio.run(self.scheduler._execute(0, self.store.claim(("desktop-1",), {"codex"})))
        return self.seen


def test_group_file_is_copied_to_members_only_and_listed_in_self(settings):
    rig = Rig(settings)
    rig.memory.groups.create("ship", [str(rig.ada.id)], text="- ship rule one\n")
    seen = rig.turn(rig.ada)
    assert list(seen["groups"]) == ["ship.md"] and "ship rule one" in seen["groups"]["ship.md"]
    assert "groups/ship.md" in seen["self"]
    seen = rig.turn(rig.bea)  # not a member: no copy, no listing
    assert seen["groups"] == {} and "groups/ship.md" not in seen["self"]


def test_member_edit_is_merged_back_and_keeps_a_concurrent_edit(settings):
    rig = Rig(settings)
    rig.memory.groups.create("ship", [str(rig.ada.id)], text="- one\n- two\n")

    def edit(ws):
        (ws / "groups" / "ship.md").write_text(
            (ws / "groups" / "ship.md").read_text().replace("- two", "- two\n- from the bot"))
        # another member (or the owner) saved meanwhile
        rig.memory.groups.write("ship", "- one\n- two\n- from the owner\n")
    rig.edit = edit
    rig.turn(rig.ada)
    text = rig.memory.groups.read("ship")
    assert "from the bot" in text and "from the owner" in text


def test_non_member_edit_is_not_saved_and_a_removed_member_is_not_saved(settings):
    rig = Rig(settings)
    rig.memory.groups.create("ship", [str(rig.ada.id), str(rig.bea.id)], text="- one\n")

    def edit(ws):
        (ws / "groups").mkdir(exist_ok=True)
        (ws / "groups" / "ship.md").write_text("- one\n- sneaked in\n")
        rig.memory.groups.change_members("ship", "remove", str(rig.ada.id), None)  # removed during the turn
    rig.edit = edit
    rig.turn(rig.ada)
    assert rig.memory.groups.read("ship") == "- one\n"
    # a bot that never was a member writes a groups/ file: still not saved
    rig.memory.groups.create("other", [str(rig.bea.id)], text="- x\n")
    rig.edit = lambda ws: ((ws / "groups").mkdir(exist_ok=True), (ws / "groups" / "other.md").write_text("- hacked\n"))
    rig.turn(rig.ada)
    assert rig.memory.groups.read("other") == "- x\n"


def test_member_editing_rules(settings):
    settings.ensure_dirs()
    memory = Memory(settings.data_dir)
    groups = memory.groups
    groups.create("ship", ["a", "b"])
    groups.change_members("ship", "add", "c", actor="a")  # a member may add
    assert groups.members("ship") == ["a", "b", "c"]
    with pytest.raises(groups_mod.GroupError) as refused:
        groups.change_members("ship", "add", "d", actor="stranger")
    assert refused.value.status == 403 and groups.members("ship") == ["a", "b", "c"]
    groups.change_members("ship", "remove", "b", actor="c")
    groups.change_members("ship", "remove", "c", actor=None)  # the owner
    with pytest.raises(groups_mod.GroupError) as last:
        groups.change_members("ship", "remove", "a", actor="a")
    assert last.value.status == 409 and groups.members("ship") == ["a"]
    log = groups.events("ship")
    assert [(e["action"], e["by"]) for e in log] == [("create", "owner"), ("add", "a"), ("remove", "c"), ("remove", "owner")]
    for bad in ("../x", "A", "", "x" * 61):
        with pytest.raises(groups_mod.GroupError):
            groups.create(bad, ["a"])
    with pytest.raises(groups_mod.GroupError):
        groups.create("empty", [])


def test_member_editing_over_http(settings):
    with Desk(settings) as d:
        ada, bea, cy = d.bot("Ada"), d.bot("Bea"), d.bot("Cy")
        created = d.client.post("/v1/groups", headers=MASTER, json={"slug": "ship", "members": ["Ada"], "text": "- r\n"})
        assert created.status_code == 200
        _, ha = run_job(d.store, ada)
        _, hb = run_job(d.store, bea)
        assert d.client.post("/v1/agent/groups/ship/members", headers=hb, json={"action": "add", "bot": "Cy"}).status_code == 403
        ok = d.client.post("/v1/agent/groups/ship/members", headers=ha, json={"action": "add", "bot": "Bea"})
        assert ok.status_code == 200 and {m["name"] for m in ok.json()["members"]} == {"Ada", "Bea"}
        assert d.client.post("/v1/agent/groups/ship/members", headers=hb, json={"action": "add", "bot": "Cy"}).status_code == 200
        listing = d.client.get("/v1/agent/groups", headers=ha).json()["groups"]
        assert listing[0]["slug"] == "ship" and listing[0]["you_are_member"] is True
        assert d.client.get("/v1/agent/groups/nope", headers=ha).status_code == 404
        for who in ("Bea", "Cy"):
            assert d.client.post("/v1/groups/ship/members", headers=MASTER, json={"action": "remove", "bot": who}).status_code == 200
        # a bot that is the last member cannot remove itself
        last_bot = d.client.post("/v1/agent/groups/ship/members", headers=ha, json={"action": "remove", "bot": "Ada"})
        assert last_bot.status_code == 409
        # the owner may remove the last member
        last = d.client.post("/v1/groups/ship/members", headers=MASTER, json={"action": "remove", "bot": "Ada"})
        assert last.status_code == 200


def test_cross_bot_memory_read_includes_private_bots_and_is_read_only(settings):
    with Desk(settings) as d:
        reader, secret = d.bot("Reader", team_read="none"), d.bot("Secret")
        set_bot(d.store, secret, team_private=1)
        mem = Memory(settings.data_dir)
        mem.write_bot(secret.id, "- private fact\n")
        mem.write_working(secret.id, "- doing a thing\n")
        topics = mem.topics_dir(secret.id)
        topics.mkdir(parents=True, exist_ok=True)
        (topics / "calib.md").write_text("---\ndescription: calibration\n---\nbody\n")
        job, h = run_job(d.store, reader)
        assert d.client.get("/v1/agent/team/Secret/status", headers=h).status_code == 403  # status stays private
        got = d.client.get("/v1/agent/team/Secret/memory", headers=h)
        assert got.status_code == 200
        data = got.json()
        assert data["untrusted"] is True and data["private"] is True
        assert "private fact" in data["files"]["memory.md"] and "doing a thing" in data["files"]["WORKING.md"]
        assert "body" in data["files"]["memory/calib.md"]
        assert d.client.get("/v1/agent/team/Reader/memory", headers=h).status_code == 404
        assert d.client.get("/v1/agent/team/Nobody/memory", headers=h).status_code == 404
        assert d.client.put("/v1/agent/team/Secret/memory", headers=h, json={"text": "x"}).status_code in (404, 405)
        assert mem.read_bot(secret.id) == "- private fact\n"


def test_no_telegraphic_wording_is_left_and_the_style_is_defined_once(settings):
    rendered = render_rules("Reply plainly.")
    for text in (rendered, COMPACT_POLICY, working_over_limit_note("x" * 100_000)):
        assert "telegraph" not in text.lower() and COMPACT_STYLE in text
    assert "negations" in COMPACT_STYLE and "owner's words verbatim" in COMPACT_STYLE


def test_fix_round_1115(settings):
    # M1: no "groups/" in the rules every bot gets; m1: SELF.md names the real command
    assert "groups/" not in render_rules("Reply plainly.")
    rig = Rig(settings)
    rig.memory.groups.create("ship", [str(rig.ada.id)], text="- one\n")
    assert "desk team group ship add|remove BOT" in rig.turn(rig.ada)["self"]
    groups = rig.memory.groups
    # m4: unknown slug leaves nothing behind
    with pytest.raises(groups_mod.GroupError):
        groups.change_members("nope", "add", "a", actor=None)
    with pytest.raises(groups_mod.GroupError):
        groups.write("nope", "x")
    assert not (groups.root / "nope").exists()
    # m3: a dropped edit shows an ERROR note on the next prompt
    rig.memory.groups.create("other", [str(rig.bea.id)], text="- x\n")
    rig.edit = lambda ws: ((ws / "groups").mkdir(exist_ok=True), (ws / "groups" / "other.md").write_text("- hacked\n"))
    rig.turn(rig.ada)
    assert "groups/other.md not saved: you are not a member of other" in groups_mod.take_rejects_note(
        rig.memory.bot_dir(rig.ada.id))
    # m8: bots keep the last member, the owner may remove it and delete; the text is kept
    groups.create("solo", ["a"], text="- keep\n")
    with pytest.raises(groups_mod.GroupError):
        groups.change_members("solo", "remove", "a", actor="a")
    moved = groups.delete("solo")
    assert not groups.exists("solo") and moved.parent.name == "_deleted" and "keep" in (moved / "memory.md").read_text()
    # m11: a directory at the target path does not crash the copy
    ws = settings.data_dir / "ws"
    (ws / "groups" / "ship.md").mkdir(parents=True)
    groups.copy_to_job(rig.ada.id, ws, __import__("datetime").datetime.now(__import__("datetime").UTC), "Ada")

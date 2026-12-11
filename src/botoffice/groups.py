"""1.1.15: group shared memory. data/groups/<slug>/memory.md is read and edited by the bots on the group's
member list (members.json, same dir). shared-memory.md keeps only what every bot needs.

A member gets the file in its job dir as groups/<slug>.md; its edits are merged back with the same
three-way merge as shared-memory.md. A bot that is not a member gets no copy and its edits are not saved.
Members (and the owner) change the list; a bot cannot remove the last member (the owner can, and can delete a group: it is moved to _deleted/). Every change is appended to
events.jsonl in the group dir, with who made it.
"""
from __future__ import annotations

import json
import logging
import re
import stat
from datetime import UTC, datetime
from pathlib import Path

from . import freshness, isolation, safefs

log = logging.getLogger(__name__)
SLUG_RE = re.compile(r"[a-z0-9-]{1,60}")
GROUPS_DIR = "groups"  # under data/ and under the job workspace
MEMBERS_FILE = "members.json"
EVENTS_FILE = "events.jsonl"
OWNER = "owner"
DELETED_DIR = "_deleted"  # under data/groups: deleted groups, kept (never valid slugs: leading underscore)
MAX_MEMBERS = 500


class GroupError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def valid_slug(slug: str) -> bool:
    return bool(SLUG_RE.fullmatch(slug or ""))


def _check(slug: str) -> str:
    if not valid_slug(slug):
        raise GroupError(400, "group slug: lowercase a-z, 0-9, - (1 to 60 characters)")
    return slug


REJECTS_FILE = "group-rejects.tsv"


def save_rejects(bot_dir: Path, rejects: list[tuple[str, str]]) -> None:
    """Record the group edits dropped at save-back (slug + reason) for the bot's next prompt (like topics)."""
    if rejects:
        text = "".join(f"{slug}\t{reason}\n" for slug, reason in rejects[:50])
        safefs.write_text(isolation.state_dir(bot_dir) / REJECTS_FILE, text, isolation.file_mode(),
                          dir_mode=isolation.dir_mode())


def take_rejects_note(bot_dir: Path) -> str:
    """The ERROR note for dropped group edits ("" if none); the record is cleared once read."""
    path = isolation.state_dir(bot_dir) / REJECTS_FILE
    text = safefs.read_text(path)
    if not text:
        return ""
    safefs.unlink(path)
    return "".join(f"\nERROR: groups/{slug}.md not saved: {reason}\n"
                   for slug, _, reason in (line.partition("\t") for line in text.splitlines() if line.strip()))


class Groups:
    def __init__(self, memory):
        self.memory = memory
        self.root = memory.data_dir / GROUPS_DIR

    def dir(self, slug: str) -> Path:
        return self.root / _check(slug)

    def path(self, slug: str) -> Path:
        return self.dir(slug) / "memory.md"

    def _lock(self, slug: str):
        self._ensure_dirs(slug)
        return self.memory._lock(self.dir(slug))

    def _ensure_dirs(self, slug: str) -> None:
        """1.1.15 M2: data/groups and data/groups/<slug> are controller-written: bots may read, never write
        (isolated installs; on a same-uid install this is advisory)."""
        safefs.mkdir(self.root, isolation.locked_dir_mode())
        safefs.mkdir(self.dir(slug), isolation.locked_dir_mode())

    def slugs(self) -> list[str]:
        """Slugs of the groups that exist (a directory with a member list)."""
        found = []
        for name in safefs.names(self.root, "*", regular=False):
            if valid_slug(name) and safefs.is_file(self.root / name / MEMBERS_FILE):
                found.append(name)
        return sorted(found)

    def members(self, slug: str) -> list[str]:
        try:
            data = json.loads(safefs.read_text(self.dir(slug) / MEMBERS_FILE, "{}"))
        except ValueError:
            return []
        items = data.get("members") if isinstance(data, dict) else None
        return [str(item) for item in items] if isinstance(items, list) else []

    def exists(self, slug: str) -> bool:
        return valid_slug(slug) and safefs.is_file(self.dir(slug) / MEMBERS_FILE)

    def groups_of(self, bot_id: object) -> list[str]:
        return [slug for slug in self.slugs() if str(bot_id) in self.members(slug)]

    def is_member(self, slug: str, bot_id: object) -> bool:
        return self.exists(slug) and str(bot_id) in self.members(slug)

    def read(self, slug: str) -> str:
        return self.memory._read(self.path(slug))

    def write_text(self, slug: str, text: str, who: str) -> None:
        """Replace memory.md (caller holds the lock); mode 0o640 under isolation."""
        before, mtime = self.read(slug), freshness._mtime(self.path(slug))
        safefs.write_text(self.path(slug), text, isolation.locked_file_mode())
        freshness.record(self.path(slug), before, text, who, mtime)

    def _save_members(self, slug: str, members: list[str]) -> None:
        safefs.write_text(self.dir(slug) / MEMBERS_FILE, json.dumps({"members": members}, indent=1) + "\n",
                          isolation.locked_file_mode())

    def log(self, slug: str, action: str, who: str, **data: object) -> dict:
        entry = {"at": datetime.now(UTC).isoformat(), "group": slug, "action": action, "by": who, **data}
        safefs.append_text(self.dir(slug) / EVENTS_FILE, json.dumps(entry, ensure_ascii=False) + "\n",
                           isolation.locked_file_mode())
        return entry

    def events(self, slug: str, limit: int = 50) -> list[dict]:
        out = []
        for line in safefs.read_text(self.dir(slug) / EVENTS_FILE).splitlines()[-limit:]:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def create(self, slug: str, members: list[str], who: str = OWNER, text: str = "") -> dict:
        """A new group (owner, GUI or the migration helper) with at least one member."""
        _check(slug)
        members = list(dict.fromkeys(str(m) for m in members))
        if not members:
            raise GroupError(400, "a group needs at least one member")
        if len(members) > MAX_MEMBERS:
            raise GroupError(400, f"at most {MAX_MEMBERS} members")
        with self._lock(slug):
            if self.exists(slug):
                raise GroupError(409, "that group already exists")
            self._save_members(slug, members)
            if text:
                self.write_text(slug, text, who)
            return self.log(slug, "create", who, members=members)

    def change_members(self, slug: str, action: str, bot_id: str, actor: str | None) -> dict:
        """Add or remove *bot_id*. *actor* is the id of the bot making the change, or None for the owner/GUI.
        A bot that is not on the list may not change it; the last member is never removed."""
        if action not in ("add", "remove"):
            raise GroupError(400, "action is add or remove")
        _check(slug)
        if not self.exists(slug):
            raise GroupError(404, "no such group")
        with self._lock(slug):
            if not self.exists(slug):
                raise GroupError(404, "no such group")
            members = self.members(slug)
            if actor is not None and str(actor) not in members:
                raise GroupError(403, "only members of the group may change its member list")
            bot_id = str(bot_id)
            if action == "add":
                if bot_id in members:
                    raise GroupError(409, "already a member")
                if len(members) >= MAX_MEMBERS:
                    raise GroupError(400, f"at most {MAX_MEMBERS} members")
                members.append(bot_id)
            else:
                if bot_id not in members:
                    raise GroupError(404, "not a member")
                if len(members) == 1 and actor is not None:
                    raise GroupError(409, "refused: that is the last member of the group")
                members.remove(bot_id)
            self._save_members(slug, members)
            return self.log(slug, action, actor if actor is not None else OWNER, member=bot_id)

    def delete(self, slug: str, who: str = OWNER) -> Path:
        """Owner only: move the group (memory, members, events) to data/groups/_deleted/<slug>-<stamp>/.
        Never destroys text. Returns the new directory."""
        _check(slug)
        if not self.exists(slug):
            raise GroupError(404, "no such group")
        with self._lock(slug):
            if not self.exists(slug):
                raise GroupError(404, "no such group")
            self.log(slug, "delete", who, members=self.members(slug))
            trash = self.root / DELETED_DIR
            safefs.mkdir(trash, isolation.locked_dir_mode())
            stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
            dest = trash / f"{slug}-{stamp}"
            n = 1
            while safefs.lstat(dest) is not None:
                n += 1
                dest = trash / f"{slug}-{stamp}-{n}"
            self.dir(slug).rename(dest)
            return dest

    def write(self, slug: str, text: str, who: str = OWNER) -> None:
        """Replace the group's memory (owner/GUI)."""
        _check(slug)
        if not self.exists(slug):
            raise GroupError(404, "no such group")
        with self._lock(slug):
            if not self.exists(slug):
                raise GroupError(404, "no such group")
            self.write_text(slug, text, who)

    def copy_to_job(self, bot_id: object, workspace: Path, now: datetime, bot_name: str) -> dict[str, str]:
        """Put the memory of every group *bot_id* belongs to into <workspace>/groups/<slug>.md (tagged with note
        ages, like shared-memory.md); returns slug -> the stored text, the base for the save-back merge."""
        target = workspace / GROUPS_DIR
        info = safefs.lstat(target)
        if info is not None and not stat.S_ISDIR(info.st_mode):
            safefs.unlink(target)  # a link or file a bot left: replaced, never followed
            info = None
        texts = {slug: self.read(slug) for slug in self.groups_of(bot_id)}
        if not texts and info is None:
            return texts
        safefs.mkdir(target, isolation.dir_mode())
        for name in safefs.names(target, "*", regular=False):
            if name[:-3] not in texts or not name.endswith(".md"):  # a group the bot left, or a stale copy
                child = safefs.lstat(target / name)
                if child is not None and (stat.S_ISREG(child.st_mode) or stat.S_ISLNK(child.st_mode)):
                    safefs.unlink(target / name)
        for slug, text in texts.items():
            child = safefs.lstat(target / f"{slug}.md")
            if child is not None and not (stat.S_ISREG(child.st_mode) or stat.S_ISLNK(child.st_mode)):
                log.warning("group memory %s not copied: %s is not a file", slug, target / f"{slug}.md")
                continue  # a directory the bot made: left alone, the turn still runs
            safefs.write_text(target / f"{slug}.md", freshness.annotate(text, self.path(slug), now, bot_name),
                              isolation.file_mode())
        return texts

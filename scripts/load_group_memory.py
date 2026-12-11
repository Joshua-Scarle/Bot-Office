"""Load a split draft (groups.md + groups/*.md) into the group memory store (1.1.15). Dry run unless --apply.

Usage: python scripts/load_group_memory.py [--apply] [--draft DIR]   (default DIR: ~/bo-runs/memory-hierarchy/split-draft)
NOT to be run against live data until the owner has reviewed the content swap.
A group with unresolved bot names is not created (exit 1); a group that exists gets its missing members added.
"""
import argparse
import re
import sys
from pathlib import Path

from botoffice import freshness, groups as groups_mod
from botoffice.config import Settings
from botoffice.memory import Memory
from botoffice.store import JobStore

HEADING = re.compile(r"^##\s+([a-z0-9-]{1,60})\b")
ANY_HEADING = re.compile(r"^##\s+(\S+)")
BULLET = re.compile(r"^-\s+(.+?)\s*$")
DRAFT_COMMENT = re.compile(r"\A<!--[^\n]*-->\n+")


BAD_HEADINGS: list[str] = []


def parse_groups(text: str) -> dict[str, list[str]]:
    """slug -> member names, from the '## slug' sections and their bullets after a 'Members' line."""
    found: dict[str, list[str]] = {}
    slug, listing = None, False
    for line in text.splitlines():
        if (bad := ANY_HEADING.match(line)) and not groups_mod.valid_slug(bad.group(1)):
            BAD_HEADINGS.append(bad.group(1))  # reported by main: not a valid slug
            slug, listing = None, False
        elif match := HEADING.match(line):
            slug, listing = match.group(1), False
            found[slug] = []
        elif slug and line.lower().startswith("members"):
            listing = True
        elif slug and listing and (bullet := BULLET.match(line)):
            found[slug].append(bullet.group(1))
    return found


def clean(text: str) -> str:
    """The draft file without its draft comment and without note-age tags (the store never carries them)."""
    return freshness.strip(DRAFT_COMMENT.sub("", text)).lstrip("\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--draft", default=str(Path.home() / "bo-runs/memory-hierarchy/split-draft"))
    args = parser.parse_args(argv)
    draft = Path(args.draft)
    settings = Settings.from_env()
    store = JobStore(settings.db_path)
    memory = Memory(settings.data_dir)
    problems = 0
    for slug, names in parse_groups((draft / "groups.md").read_text()).items():
        file = draft / "groups" / f"{slug}.md"
        if not file.is_file():
            print(f"{slug}: no rule file {file.name}: skipped")
            continue
        ids, missing = [], []
        for name in names:
            bot = store.find_bot(name)
            if bot:
                ids.append(str(bot.id))
            else:
                print(f"{slug}: bot not found: {name}")
                missing.append(name)
        problems += len(missing)
        exists = memory.groups.exists(slug)
        if exists:
            new = [i for i in ids if i not in memory.groups.members(slug)]
            state = f"exists: {len(new)} member(s) to add"
        else:
            state = f"{len(ids)} member(s), {len(file.read_text())} chars" + ("; NOT created: unresolved names" if missing else "")
        print(f"{slug}: {state}")
        if not args.apply:
            continue
        if exists:
            for bot_id in new:
                memory.groups.change_members(slug, "add", bot_id, None)
        elif ids and not missing:
            memory.groups.create(slug, ids, who="migration", text=clean(file.read_text()))
    for heading in BAD_HEADINGS:
        print(f"heading '## {heading}' does not match the slug format [a-z0-9-]{{1,60}}: ignored")
        problems += 1
    if not args.apply:
        print("dry run: nothing written (use --apply)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

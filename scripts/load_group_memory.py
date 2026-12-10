"""Load a split draft (groups.md + groups/*.md) into the group memory store (1.1.15). Dry run unless --apply.

Usage: python scripts/load_group_memory.py [--apply] [--draft DIR]   (default DIR: ~/bo-runs/memory-hierarchy/split-draft)
NOT to be run against live data until the owner has reviewed the content swap. Existing groups are skipped.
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
BULLET = re.compile(r"^-\s+(.+?)\s*$")
DRAFT_COMMENT = re.compile(r"\A<!--[^\n]*-->\n+")


def parse_groups(text: str) -> dict[str, list[str]]:
    """slug -> member names, from the '## slug' sections and their bullets after a 'Members' line."""
    found: dict[str, list[str]] = {}
    slug, listing = None, False
    for line in text.splitlines():
        if match := HEADING.match(line):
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
        ids = []
        for name in names:
            bot = store.find_bot(name)
            if bot:
                ids.append(str(bot.id))
            else:
                print(f"{slug}: bot not found: {name}")
                problems += 1
        state = "exists: skipped" if memory.groups.exists(slug) else f"{len(ids)} member(s), {len(file.read_text())} chars"
        print(f"{slug}: {state}")
        if args.apply and ids and not memory.groups.exists(slug):
            memory.groups.create(slug, ids, who="migration", text=clean(file.read_text()))
    if not args.apply:
        print("dry run: nothing written (use --apply)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

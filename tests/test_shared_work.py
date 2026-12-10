"""1.0.11 shared work repo: filters, sync (gitleaks, batches, plain push), save, find, health and SELF.md."""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from botoffice import shared_work as sw

GIT = "/usr/bin/git"
needs_gitleaks = pytest.mark.skipif(sw._gitleaks() is None, reason="gitleaks not installed")


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run([GIT, "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=env).stdout


@pytest.fixture
def remote(tmp_path: Path) -> tuple[Path, Path]:
    """A bare 'GitHub' repo and an empty clone of it on branch main."""
    bare = tmp_path / "remote.git"
    subprocess.run([GIT, "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    clone = tmp_path / "clone"
    subprocess.run([GIT, "clone", "-q", str(bare), str(clone)], check=True, capture_output=True)
    git(clone, "checkout", "-q", "-B", "main")
    return bare, clone


def repo_of(bare: Path) -> str:
    """What _origin_matches compares a local bare remote's URL with."""
    return str(bare).lower().removesuffix(".git")


def fake_pat() -> str:
    return "ghp_" + secrets.token_hex(18)  # built at runtime: no token-shaped literal in this public file


def write(path: Path, text: str = "x\n", size: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if size is not None:
        path.write_bytes(b"a" * size)
    else:
        path.write_text(text)
    return path


def test_bot_folder_slug() -> None:
    assert sw.bot_folder("MS Lead (BO)") == "ms-lead"
    assert sw.bot_folder("ms-lead-bo") == "ms-lead"
    assert sw.bot_folder("ms-lead") == "ms-lead"
    assert sw.bot_folder("") == "unknown"


@pytest.mark.parametrize("name,verdict", [
    ("report.md", "copy"), ("results.csv", "copy"), ("fig.png", "copy"), ("notes.txt", "copy"),
    (".env", "skip"), ("prod.env", "skip"), ("github-token", "skip"), ("api_key.txt", "skip"),
    ("server.pem", "skip"), ("agentdesk.sqlite3", "skip"), ("run.log", "skip"), ("events.jsonl", "skip"),
    ("model.joblib", "skip"), ("passwords.csv", "skip"), ("transcript.md", "skip"),
])
def test_admit(tmp_path: Path, name: str, verdict: str) -> None:
    assert sw.admit(write(tmp_path / name)) == verdict


def test_mirror_skips_scripts_but_save_keeps_them(tmp_path: Path) -> None:
    script = write(tmp_path / "analysis.py", "print(1)\n")
    assert sw.admit(script) == "copy"
    assert sw.admit(script, code=False) == "skip"
    assert sw.admit(write(tmp_path / "summary.md"), code=False) == "copy"
    clone = tmp_path / "clone"
    copier = sw._Copier(clone, {})
    sw.mirror_sources(copier, [(tmp_path / "src", "work")])
    write(tmp_path / "src" / "bot" / "fit.py")
    write(tmp_path / "src" / "bot" / "run" / "requirements.txt")  # a job bundle / source tree
    write(tmp_path / "src" / "bot" / "run" / "out.md")
    write(tmp_path / "src" / "bot" / "note.md")
    sw.mirror_sources(copier, [(tmp_path / "src", "work")])
    assert sorted(p.name for p in clone.rglob("*") if p.is_file()) == ["note.md"]


def test_admit_size_cap_and_symlink(tmp_path: Path) -> None:
    big = write(tmp_path / "big.csv", size=sw.MAX_FILE_BYTES + 1)
    assert sw.admit(big) == "pointer"
    link = tmp_path / "link.md"
    link.symlink_to(write(tmp_path / "real.md"))
    assert sw.admit(link) == "skip"


def test_mirror_filters_code_trees_venvs_and_bulk(tmp_path: Path) -> None:
    src = tmp_path / "work"
    write(src / "ms-lead-bo" / "study" / "summary.md", "# result\n")
    write(src / "ms-lead-bo" / "wt-feature" / "x.md")  # worktree folder
    write(src / "ms-lead-bo" / "repo-copy" / "pyproject.toml")  # a source tree: code goes to its repo
    write(src / "ms-lead-bo" / "repo-copy" / "notes.md")
    (src / "ms-lead-bo" / "checkout" / ".git").mkdir(parents=True)
    write(src / "ms-lead-bo" / "checkout" / "README.md")
    write(src / "ms-lead-bo" / "venv-stats" / "lib.py")
    write(src / "ms-lead-bo" / "secrets" / ".env", "A=1\n")
    write(src / "ms-lead-bo" / "big.csv", size=sw.MAX_FILE_BYTES + 10)
    bulk = src / "mpg-dpe" / "raw"
    for i in range(sw.MAX_DIR_FILES + 1):
        write(bulk / f"r{i}.json", "{}")
    write(src / "loose.md")
    clone = tmp_path / "clone"
    copier = sw._Copier(clone, {})
    sw.mirror_sources(copier, [(src, "work")])
    files = sorted(p.relative_to(clone).as_posix() for p in clone.rglob("*") if p.is_file())
    assert files == [
        "bots/_shared/work/loose.md",
        "bots/mpg-dpe/work/raw/_BULK-POINTER.md",
        "bots/ms-lead/work/big.csv.pointer.md",
        "bots/ms-lead/work/study/summary.md",
    ]
    pointer = (clone / "bots/ms-lead/work/big.csv.pointer.md").read_text()
    assert str(src / "ms-lead-bo" / "big.csv") in pointer and "sha256" in pointer
    assert copier.large == [(src / "ms-lead-bo" / "big.csv", "bots/ms-lead/work/big.csv")]
    # a second pass copies nothing new
    again = sw._Copier(clone, {})
    sw.mirror_sources(again, [(src, "work")])
    assert again.copied == 0 and again.pointers == 0


@needs_gitleaks
def test_sync_commits_pushes_and_quarantines_secrets(tmp_path: Path, remote) -> None:
    bare, clone = remote
    data = tmp_path / "data"
    data.mkdir()
    src = tmp_path / "reports"
    write(src / "ms-lead" / "audit" / "findings.md", "# Findings\nheld-out gain 0.4 pt\n")
    write(src / "ms-lead" / "audit" / "oops.md", f"token = \"{fake_pat()}\"\n")
    result = sw.sync(clone, data, [(src, "reports")], check_private=lambda: True, drive=False, repo=repo_of(bare))
    assert result.state == "ok", result.detail
    assert result.pushed and result.commits >= 1 and result.quarantined == 1
    pushed = git(bare, "ls-tree", "-r", "--name-only", "main").split()
    assert "bots/ms-lead/reports/audit/findings.md" in pushed
    assert "bots/ms-lead/reports/audit/oops.md" not in pushed
    assert "README.md" in pushed and ".gitignore" in pushed
    assert not (clone / "bots/ms-lead/reports/audit/oops.md").exists()
    author = git(bare, "log", "-1", "--format=%an <%ae>", "main").strip()
    assert author == "Bot Office <bot-office@users.noreply.github.com>"
    readme = git(bare, "show", "main:README.md")
    assert "`ms-lead`" in readme and "bot-work save" in readme
    status = json.loads((data / sw.STATUS_FILE).read_text())
    assert status["state"] == "ok" and status["quarantined"] == 1
    assert "ghp_" not in (data / sw.STATUS_FILE).read_text() and "ghp_" not in (data / "logs/shared-work.log").read_text()
    commits = int(git(bare, "rev-list", "--count", "main"))
    idle = sw.sync(clone, data, [(src, "reports")], check_private=lambda: True, drive=False, repo=repo_of(bare))
    assert idle.state == "ok" and idle.commits == 0 and int(git(bare, "rev-list", "--count", "main")) == commits
    # the unchanged secret file is not copied (or flagged) again; a new clean file is
    write(src / "ms-lead" / "audit" / "next.md", "follow-up\n")
    again = sw.sync(clone, data, [(src, "reports")], check_private=lambda: True, drive=False, repo=repo_of(bare))
    assert again.state == "ok" and again.quarantined == 0 and again.pushed
    assert "bots/ms-lead/reports/audit/next.md" in git(bare, "ls-tree", "-r", "--name-only", "main").split()


@needs_gitleaks
def test_sync_refuses_unless_repo_verified_private(tmp_path: Path, remote) -> None:
    bare, clone = remote
    src = tmp_path / "work"
    write(src / "bot" / "a.md")
    for answer in (False, None):
        result = sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda a=answer: a, drive=False,
                         repo=repo_of(bare))
        assert result.state == "not_private"
        assert not (clone / "bots").exists()
    assert git(bare, "branch", "--list").strip() == ""


def _diverge(tmp_path: Path, bare: Path, clone: Path, theirs: str, ours: str) -> None:
    """Another writer pushes *theirs*; the clone has an unpushed commit of *ours* (both 'x.md'-style paths)."""
    other = tmp_path / "other"
    subprocess.run([GIT, "clone", "-q", str(bare), str(other)], check=True, capture_output=True)
    write(other / theirs, "theirs\n")
    git(other, "add", theirs)
    git(other, "commit", "-qm", "elsewhere")
    git(other, "push", "-q", "origin", "main")
    write(clone / ours, "ours\n")
    git(clone, "add", ours)
    git(clone, "commit", "-qm", "local")


@needs_gitleaks
def test_sync_rebases_onto_another_writer_without_forcing(tmp_path: Path, remote) -> None:
    bare, clone = remote
    src = tmp_path / "work"
    write(src / "bot" / "a.md")
    assert sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda: True, drive=False, repo=repo_of(bare)).state == "ok"
    _diverge(tmp_path, bare, clone, "grok-bots/x.md", "local.md")
    theirs = git(bare, "rev-parse", "main").strip()
    result = sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda: True, drive=False, repo=repo_of(bare))
    assert result.state == "ok" and result.pushed, result.detail
    assert any("rebased" in note for note in result.notes)
    head = git(bare, "rev-parse", "main").strip()
    assert git(bare, "merge-base", "--is-ancestor", theirs, head) == ""  # their commit kept: never forced
    assert git(bare, "show", "main:local.md") == "ours\n"


@needs_gitleaks
def test_sync_never_forces_on_conflicting_clone(tmp_path: Path, remote) -> None:
    bare, clone = remote
    src = tmp_path / "work"
    write(src / "bot" / "a.md")
    assert sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda: True, drive=False, repo=repo_of(bare)).state == "ok"
    _diverge(tmp_path, bare, clone, "same.md", "same.md")
    before = git(bare, "rev-parse", "main")
    local = git(clone, "rev-parse", "HEAD")
    result = sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda: True, drive=False, repo=repo_of(bare))
    assert result.state == "failed" and "diverged" in result.detail
    assert git(bare, "rev-parse", "main") == before
    assert git(clone, "rev-parse", "HEAD") == local  # the rebase was aborted, nothing lost
    assert not (clone / ".git" / "rebase-merge").exists()


@needs_gitleaks
def test_index_keeps_another_writers_marked_block(tmp_path: Path, remote) -> None:
    bare, clone = remote
    src = tmp_path / "work"
    write(src / "bot" / "a.md")
    assert sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda: True, drive=False, repo=repo_of(bare)).state == "ok"
    block = "<!-- grok-bots:start -->\n## Grok bots\n\nSee grok-bots/.\n<!-- grok-bots:end -->"
    other = tmp_path / "other"
    subprocess.run([GIT, "clone", "-q", str(bare), str(other)], check=True, capture_output=True)
    readme = other / "README.md"
    readme.write_text(readme.read_text() + "\n" + block + "\n")
    git(other, "commit", "-qam", "grok block")
    git(other, "push", "-q", "origin", "main")
    write(src / "bot" / "b.md")
    result = sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda: True, drive=False, repo=repo_of(bare))
    assert result.state == "ok", result.detail
    text = git(bare, "show", "main:README.md")
    assert block in text and "b.md" in text
    assert text.count("grok-bots:start") == 1


@needs_gitleaks
def test_sync_rebases_through_a_readme_only_conflict(tmp_path: Path, remote) -> None:
    bare, clone = remote
    src = tmp_path / "work"
    write(src / "bot" / "a.md")
    assert sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda: True, drive=False, repo=repo_of(bare)).state == "ok"
    block = "<!-- grok-bots:start -->\nG\n<!-- grok-bots:end -->"
    other = tmp_path / "other"
    subprocess.run([GIT, "clone", "-q", str(bare), str(other)], check=True, capture_output=True)
    (other / "README.md").write_text((other / "README.md").read_text() + "\n" + block + "\n")
    write(other / "grok-bots" / "g.md")
    git(other, "add", "-A")
    git(other, "commit", "-qm", "grok")
    git(other, "push", "-q", "origin", "main")
    (clone / "README.md").write_text((clone / "README.md").read_text() + "\nlocal tail\n")
    write(clone / "bots" / "bot" / "local.md")
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "local index + work")
    result = sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda: True, drive=False, repo=repo_of(bare))
    assert result.state == "ok" and result.pushed, result.detail
    text = git(bare, "show", "main:README.md")
    assert block in text and "local tail" not in text
    assert git(bare, "show", "main:bots/bot/local.md") == "x\n"
    assert git(bare, "show", "main:grok-bots/g.md")
    # a second pass changes nothing: the rebuilt index is stable with the block kept
    again = sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda: True, drive=False, repo=repo_of(bare))
    assert again.state == "ok" and again.commits == 0 and not again.pushed, again.detail
    assert git(bare, "show", "main:README.md") == text


@needs_gitleaks
def test_sync_aborts_when_readme_and_another_file_conflict(tmp_path: Path, remote) -> None:
    bare, clone = remote
    src = tmp_path / "work"
    write(src / "bot" / "a.md")
    assert sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda: True, drive=False, repo=repo_of(bare)).state == "ok"
    other = tmp_path / "other"
    subprocess.run([GIT, "clone", "-q", str(bare), str(other)], check=True, capture_output=True)
    (other / "README.md").write_text((other / "README.md").read_text() + "\ntheirs\n")
    write(other / "same.md", "theirs\n")
    git(other, "add", "-A")
    git(other, "commit", "-qm", "grok")
    git(other, "push", "-q", "origin", "main")
    (clone / "README.md").write_text((clone / "README.md").read_text() + "\nours\n")
    write(clone / "same.md", "ours\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "local")
    before, local = git(bare, "rev-parse", "main"), git(clone, "rev-parse", "HEAD")
    result = sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda: True, drive=False, repo=repo_of(bare))
    assert result.state == "failed" and "same.md" in result.detail
    assert git(bare, "rev-parse", "main") == before and git(clone, "rev-parse", "HEAD") == local
    assert not sw._rebasing(clone)
    assert git(clone, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"


def test_foreign_blocks() -> None:
    text = "x\n<!-- a:start -->1<!-- a:end -->\n<!--Grok_2.x:start-->\n2\n<!--Grok_2.x:end-->\n<!-- c:start -->open"
    assert sw.foreign_blocks(text) == ["<!-- a:start -->1<!-- a:end -->", "<!--Grok_2.x:start-->\n2\n<!--Grok_2.x:end-->"]
    assert sw.foreign_blocks("") == []
    assert sw.foreign_blocks("# index\n| a | b |\n") == []


@needs_gitleaks
def test_batches_split_large_syncs(tmp_path: Path, remote, monkeypatch) -> None:
    bare, clone = remote
    monkeypatch.setattr(sw, "BATCH_BYTES", 10)
    src = tmp_path / "work"
    for i in range(3):
        write(src / "bot" / f"f{i}.md", "0123456789\n")
    result = sw.sync(clone, tmp_path, [(src, "work")], check_private=lambda: True, drive=False, repo=repo_of(bare))
    assert result.state == "ok" and result.commits >= 3
    assert int(git(bare, "rev-list", "--count", "main")) == result.commits


def test_save_puts_files_under_the_bot_and_requests_a_sync(tmp_path: Path, remote) -> None:
    _, clone = remote
    data = tmp_path / "data"
    data.mkdir()
    ws = tmp_path / "ws"
    report = write(ws / "report.md", "# done\n")
    write(ws / "out" / "table.csv", "a,b\n")
    write(ws / "out" / ".env", "SECRET=1\n")
    outside = write(tmp_path / "elsewhere" / "x.md")
    out = sw.save(clone, "MPG Lead (BO)", [str(report), str(ws / "out"), str(outside), str(ws / "missing.md")],
                  "band coverage", data, allowed_roots=[ws])
    assert out["folder"] == "bots/mpg-lead/saved/band-coverage"
    assert (clone / "bots/mpg-lead/saved/band-coverage/report.md").read_text() == "# done\n"
    assert (clone / "bots/mpg-lead/saved/band-coverage/out/table.csv").exists()
    assert not (clone / "bots/mpg-lead/saved/band-coverage/out/.env").exists()
    assert out["results"][str(report)] == "saved"
    assert out["results"][str(outside)].startswith("refused")
    assert out["results"][str(ws / "missing.md")] == "not found"
    assert (data / sw.PENDING_FILE).exists()
    assert sw.save(clone, "MPG Lead (BO)", [str(report)], "band coverage", data,
                   allowed_roots=[ws])["results"][str(report)] == "already saved (unchanged)"


def test_save_and_mirror_refuse_bot_office_data_dirs(tmp_path: Path, remote) -> None:
    _, clone = remote
    data = tmp_path / "wt" / "data"
    write(data / "agentdesk.sqlite3", "")
    memory = write(data / "bots" / "other" / "memory.md", "private\n")
    own = write(data / "workspaces" / "job1" / "report.md", "mine\n")
    out = sw.save(clone, "bot", [str(memory), str(own), str(data)], "p", None, allowed_roots=[tmp_path],
                  workspace=data / "workspaces" / "job1")
    assert out["results"][str(memory)].startswith("refused")
    assert out["results"][str(data)].startswith("refused")
    assert out["results"][str(own)] == "saved"
    copier = sw._Copier(tmp_path / "mirror", {})
    sw.mirror_sources(copier, [(tmp_path, "work")])
    assert not any(p.name == "memory.md" for p in (tmp_path / "mirror").rglob("*"))


def test_save_refuses_hidden_paths(tmp_path: Path, remote) -> None:
    _, clone = remote
    hidden = write(tmp_path / ".config" / "notes.md")
    out = sw.save(clone, "bot", [str(hidden)], "p", None, allowed_roots=[tmp_path])
    assert out["results"][str(hidden)].startswith("refused")


def test_find_matches_path_and_text(tmp_path: Path, remote) -> None:
    _, clone = remote
    write(clone / "bots/ms-lead/saved/x/ranking-study.md", "tie-half accuracy\n")
    write(clone / "bots/mpg-dpe/reports/y/notes.md", "Ranking with tie-half\n")
    write(clone / "bots/mpg-dpe/reports/y/other.md", "nothing\n")
    hits = sw.find(clone, ["tie-half", "ranking"])
    assert sorted(hits) == ["bots/mpg-dpe/reports/y/notes.md", "bots/ms-lead/saved/x/ranking-study.md"]
    assert sw.find(clone, ["absent-word"]) == []


def test_bot_work_cli_find_and_where(tmp_path: Path, remote) -> None:
    _, clone = remote
    write(clone / "bots/ms-lead/saved/x/study.md", "variance decomposition\n")
    script = Path(__file__).resolve().parents[1] / "bin" / "bot-work"
    env = {**os.environ, "BOT_OFFICE_WORK_DIR": str(clone)}
    out = subprocess.run([str(script), "find", "variance"], capture_output=True, text=True, env=env, check=True)
    assert out.stdout.strip() == str(clone / "bots/ms-lead/saved/x/study.md")
    where = subprocess.run([str(script), "where"], capture_output=True, text=True, env=env, check=True).stdout
    assert f"clone: {clone}" in where and "remote" in where and "private" in where
    env.pop("BOT_OFFICE_AGENT_TOKEN", None)
    env.pop("BOT_OFFICE_API_URL", None)
    refused = subprocess.run([str(script), "save", "x.md"], capture_output=True, text=True, env=env, check=False)
    assert refused.returncode == 2


def test_due_and_health(tmp_path: Path, remote, monkeypatch) -> None:
    _, clone = remote
    monkeypatch.setattr(sw, "REPO", "owner/work")
    data = tmp_path / "data"
    data.mkdir()
    assert not sw.due(data, None, 30)
    assert not sw.due(data, clone, 0)
    assert sw.due(data, clone, 30)  # never synced
    assert sw.health(data, None, 30) == {"state": "off", "drive": "off"}
    assert sw.health(data, tmp_path / "nope", 30)["state"] == "not_set_up"
    assert sw.health(data, clone, 30)["state"] == "never_run"
    monkeypatch.setattr(sw, "REPO", "")
    assert sw.health(data, clone, 30)["state"] == "not_set_up" and not sw.due(data, clone, 30)
    monkeypatch.setattr(sw, "REPO", "owner/work")
    sw._write_json(data / sw.STATUS_FILE, {"state": "ok", "finished_epoch": __import__("time").time(),
                                           "drive": "not_configured"})
    assert not sw.due(data, clone, 30)
    sw.request(data, "task done")
    assert not sw.due(data, clone, 30)  # just synced: waits SOON_SECONDS
    health = sw.health(data, clone, 30)
    assert health["state"] == "ok" and health["drive"] == "not_configured" and health["stale"] is False
    assert set(health) == {"state", "age_minutes", "drive", "stale"}


def test_drive_off_without_remote(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: False)
    notes: list[str] = []
    assert sw._drive_mirror(tmp_path, [], notes) == "not_configured" and notes == []


def test_drive_mirror_uploads_committed_content_only(monkeypatch, tmp_path: Path, remote) -> None:
    _, clone = remote
    data = tmp_path / "data"
    data.mkdir()
    write(clone / "bots/b/saved/p/notes.md", "clean\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "c1")
    write(clone / "bots/b/saved/p/notes.md", "changed after the scan\n")  # a later save, not committed yet
    write(clone / "bots/b/saved/p/new.md", "not committed\n")
    uploads: list[dict[str, str]] = []
    calls: list[list[str]] = []
    real_run = subprocess.run
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: True)
    monkeypatch.setattr(sw, "_free_bytes", lambda path: 100 * 1024 ** 3)

    def fake_run(cmd, **kwargs):
        if str(cmd[0]).endswith("rclone"):
            calls.append(cmd)
            if cmd[1] == "copy":
                src = Path(cmd[2])
                uploads.append({p.relative_to(src).as_posix(): p.read_text() for p in src.rglob("*") if p.is_file()})
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if "gitleaks" in str(cmd[0]):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(sw.subprocess, "run", fake_run)
    big = write(tmp_path / "big.csv", size=10)
    assert sw._drive_mirror(clone, [(big, "bots/b/work/big.csv")], [], data) == "ok"
    assert uploads == [{"bots/b/saved/p/notes.md": "clean\n"}]
    assert calls[0][3] == f"{sw.DRIVE_REMOTE}:{sw.DRIVE_FOLDER}"
    assert any(c[1] == "dir" and c[-1] == str(big) for c in calls if "gitleaks" in c[0])  # scanned before upload
    assert any(c[1] == "copyto" and c[-1].endswith("/bots/b/work/big.csv") for c in calls)
    assert not any(part in ("sync", "delete", "purge") for cmd in calls for part in cmd)
    # nothing new committed: no second upload of the tree
    assert sw._drive_mirror(clone, [], [], data) == "ok" and len(uploads) == 1
    git(clone, "add", "bots/b/saved/p/new.md")
    git(clone, "commit", "-qm", "c2")
    assert sw._drive_mirror(clone, [], [], data) == "ok"
    assert uploads[-1] == {"bots/b/saved/p/new.md": "not committed\n"}  # only what changed


def _drive_repo(clone: Path, files: int) -> None:
    for n in range(files):
        write(clone / f"bots/b/saved/p/f{n:03d}.md", f"{n}\n" * 50)
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "many")


def test_drive_export_stages_in_bounded_pieces(monkeypatch, tmp_path: Path, remote) -> None:
    _, clone = remote
    data = tmp_path / "data"
    data.mkdir()
    _drive_repo(clone, 250)  # three archives of up to 100 files
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: True)
    monkeypatch.setattr(sw, "DRIVE_STAGE_BYTES", 1)  # flush after every archive
    monkeypatch.setattr(sw, "_free_bytes", lambda path: 100 * 1024 ** 3)
    uploads: list[set[str]] = []
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if str(cmd[0]).endswith("rclone"):
            src = Path(cmd[2])
            uploads.append({p.relative_to(src).as_posix() for p in src.rglob("*") if p.is_file()})
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(sw.subprocess, "run", fake_run)
    assert sw._drive_mirror(clone, [], [], data) == "ok"
    assert len(uploads) == 3 and max(len(u) for u in uploads) == 100  # never more than one piece staged
    assert set().union(*uploads) == {f"bots/b/saved/p/f{n:03d}.md" for n in range(250)}
    assert json.loads((data / sw.DRIVE_STATE).read_text())["sha"] == git(clone, "rev-parse", "HEAD").strip()


def test_drive_export_pauses_on_low_disk(monkeypatch, tmp_path: Path, remote) -> None:
    _, clone = remote
    data = tmp_path / "data"
    data.mkdir()
    _drive_repo(clone, 5)
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: True)
    monkeypatch.setattr(sw, "_free_bytes", lambda path: 1024 ** 3)  # 1 GiB free
    calls: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if str(cmd[0]).endswith("rclone") or cmd[:4] == [sw.GIT, "-C", str(clone), "archive"]:
            calls.append(cmd)
        if str(cmd[0]).endswith("rclone"):
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(sw.subprocess, "run", fake_run)
    notes: list[str] = []
    assert sw._drive_mirror(clone, [], notes, data) == "failed"
    assert calls == [] and any("under 3 GiB free" in n for n in notes)
    assert not (data / sw.DRIVE_STATE).exists()  # retried in full next pass


def test_drive_copy_failure_is_reported_and_not_recorded(monkeypatch, tmp_path: Path, remote) -> None:
    _, clone = remote
    data = tmp_path / "data"
    data.mkdir()
    _drive_repo(clone, 3)
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: True)
    monkeypatch.setattr(sw, "_free_bytes", lambda path: 100 * 1024 ** 3)
    real_run = subprocess.run
    monkeypatch.setattr(sw.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 5, "", "")
                        if str(cmd[0]).endswith("rclone") else real_run(cmd, **kw))
    notes: list[str] = []
    assert sw._drive_mirror(clone, [], notes, data) == "failed"
    assert any("rclone exit 5" in n for n in notes) and not (data / sw.DRIVE_STATE).exists()


def test_drive_partial_upload_then_low_disk_keeps_old_sha(monkeypatch, tmp_path: Path, remote) -> None:
    _, clone = remote
    data = tmp_path / "data"
    data.mkdir()
    _drive_repo(clone, 250)
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: True)
    monkeypatch.setattr(sw, "DRIVE_STAGE_BYTES", 1)
    free = iter([100 * 1024 ** 3, 1024 ** 3])  # room for the first piece, then the disk fills
    monkeypatch.setattr(sw, "_free_bytes", lambda path: next(free, 1024 ** 3))
    uploads: list[int] = []
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if str(cmd[0]).endswith("rclone"):
            uploads.append(sum(1 for p in Path(cmd[2]).rglob("*") if p.is_file()))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(sw.subprocess, "run", fake_run)
    notes: list[str] = []
    big = write(tmp_path / "big.csv", size=10)
    monkeypatch.setattr(sw, "_gitleaks", lambda: None)
    assert sw._drive_mirror(clone, [(big, "bots/b/work/big.csv")], notes, data) == "failed"
    assert uploads == [100] and not (data / sw.DRIVE_STATE).exists()
    assert any("large file not copied" in n for n in notes)  # large files are still tried while paused


def test_drive_export_is_pinned_to_one_commit(tmp_path: Path, remote) -> None:
    _, clone = remote
    _drive_repo(clone, 3)
    pinned = git(clone, "rev-parse", "HEAD").strip()
    git(clone, "rm", "-q", "bots/b/saved/p/f000.md")
    write(clone / "bots/b/saved/p/later.md")
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "later")  # HEAD moved on while the export was running
    dest = tmp_path / "out"
    dest.mkdir()
    assert sw._export_committed(clone, None, dest, rev=pinned) == 3
    assert sorted(p.name for p in dest.rglob("*.md")) == ["f000.md", "f001.md", "f002.md"]


def test_rclone_timeout_in_flush_is_reported(monkeypatch, tmp_path: Path, remote) -> None:
    _, clone = remote
    data = tmp_path / "data"
    data.mkdir()
    _drive_repo(clone, 2)
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: True)
    monkeypatch.setattr(sw, "_free_bytes", lambda path: 100 * 1024 ** 3)
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if str(cmd[0]).endswith("rclone"):
            raise subprocess.TimeoutExpired(cmd, 3600)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(sw.subprocess, "run", fake_run)
    notes: list[str] = []
    assert sw._drive_mirror(clone, [], notes, data) == "failed"
    assert any("rclone did not finish: TimeoutExpired" in n for n in notes)


def test_stale_drive_temp_dirs_are_removed(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sw.tempfile, "gettempdir", lambda: str(tmp_path))
    old, fresh, other = tmp_path / "bo-drive-old", tmp_path / "bo-drive-new", tmp_path / "keep-me"
    for d in (old, fresh, other):
        write(d / "x.md")
    past = time.time() - sw.DRIVE_STALE_TMP_SECONDS - 60
    os.utime(old, (past, past))
    os.utime(other, (past, past))
    notes: list[str] = []
    sw._clean_stale_drive_tmp(notes)
    assert not old.exists() and fresh.exists() and other.exists()
    assert notes == ["removed a stale Drive temp dir bo-drive-old"]


def test_drive_mirror_skips_a_large_file_the_scan_flags(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: True)

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1 if cmd[1:2] == ["dir"] else 0, "", "")  # git: empty, no HEAD

    monkeypatch.setattr(sw.subprocess, "run", fake_run)
    notes: list[str] = []
    big = write(tmp_path / "big.csv", size=10)
    sw._drive_mirror(tmp_path, [(big, "bots/b/work/big.csv")], notes)
    assert not any(c[1] == "copyto" for c in calls) and "not copied to Drive" in notes[0]


def test_self_md_carries_the_shared_work_rule(monkeypatch) -> None:
    from botoffice import workspace

    monkeypatch.setattr(sw, "REPO", "owner/work")
    line = workspace.shared_work_line()
    assert "put all your work in the shared work repo (or Drive) so other bots can access it; check it before " \
           "redoing work" in line and "owner/work" in line and "bot-work save" in line
    monkeypatch.setattr(sw, "REPO", "")
    assert "not set up" in workspace.shared_work_line()
    assert "- Shared work: {shared_work_line()}" in Path(workspace.__file__).read_text()


def test_hidden_dirs_and_cred_names_never_mirrored(tmp_path: Path) -> None:
    src = tmp_path / "work"
    write(src / "bot" / ".gemini" / "settings.json", "{}")
    write(src / "bot" / ".hidden-notes.md")
    write(src / "bot" / "oauth_state.json", "{}")
    write(src / "bot" / "my-creds.json", "{}")
    write(src / "bot" / "kubeconfig.yaml", "a: 1")
    write(src / "bot" / "ok.md")
    copier = sw._Copier(tmp_path / "clone", {})
    sw.mirror_sources(copier, [(src, "work")])
    assert [p.name for p in (tmp_path / "clone").rglob("*") if p.is_file()] == ["ok.md"]


def test_staged_scan_fails_closed_on_gitleaks_errors(tmp_path: Path, remote) -> None:
    _, clone = remote
    for body in ("exit 1", "exit 2", "echo '[{\"RuleID\": \"x\"}]' > \"$7\"; exit 1"):
        fake = tmp_path / "gl.sh"
        fake.write_text("#!/bin/sh\n" + body.replace("$7", "${11}") + "\n")
        fake.chmod(0o755)
        assert sw._scan_staged(clone, str(fake)) is None, body


@needs_gitleaks
def test_sync_refuses_a_push_url_elsewhere(tmp_path: Path, remote) -> None:
    bare, clone = remote
    git(clone, "remote", "set-url", "--push", "origin", str(tmp_path / "elsewhere.git"))
    write(tmp_path / "work" / "bot" / "a.md")
    result = sw.sync(clone, tmp_path, [(tmp_path / "work", "work")], check_private=lambda: True, drive=False,
                     repo=repo_of(bare))
    assert result.state == "failed" and "origin" in result.detail


@needs_gitleaks
def test_sync_refuses_a_clone_whose_origin_is_not_the_work_repo(tmp_path: Path, remote) -> None:
    bare, clone = remote
    write(tmp_path / "work" / "bot" / "a.md")
    result = sw.sync(clone, tmp_path, [(tmp_path / "work", "work")], check_private=lambda: True, drive=False,
                     repo="someone/else")
    assert result.state == "failed" and "origin" in result.detail
    assert not (clone / "bots").exists() and git(bare, "branch", "--list").strip() == ""


@needs_gitleaks
def test_two_findings_in_one_file_make_one_lasting_quarantine_entry(tmp_path: Path, remote) -> None:
    bare, clone = remote
    data = tmp_path / "data"
    data.mkdir()
    src = tmp_path / "reports"
    write(src / "bot" / "two.md", f"a = \"{fake_pat()}\"\nb = \"{fake_pat()}\"\n")
    write(src / "bot" / "fine.md")
    first = sw.sync(clone, data, [(src, "reports")], check_private=lambda: True, drive=False, repo=repo_of(bare))
    assert first.state == "ok" and first.quarantined == 1
    entry = json.loads((data / sw.QUARANTINE_FILE).read_text())["bots/bot/reports/two.md"]
    assert entry["size"] and entry["mtime"]
    again = sw.sync(clone, data, [(src, "reports")], check_private=lambda: True, drive=False, repo=repo_of(bare))
    assert again.state == "ok" and again.quarantined == 0


def test_save_refuses_protected_dirs_and_source_trees(tmp_path: Path, remote) -> None:
    _, clone = remote
    secret_dir = tmp_path / "private"
    note = write(secret_dir / "note.md")
    tree = tmp_path / "proj"
    write(tree / "pyproject.toml")
    write(tree / "README.md")
    out = sw.save(clone, "bot", [str(note), str(tree)], "p", None, allowed_roots=[tmp_path], protected=[secret_dir])
    assert out["results"][str(note)].startswith("refused") and out["results"][str(tree)].startswith("refused")


def test_settings_default_and_off(monkeypatch) -> None:
    from botoffice.config import Settings

    monkeypatch.delenv("BOT_OFFICE_WORK_DIR", raising=False)
    assert Settings.from_env().shared_work_dir == Path("~/printpilot-bot-work").expanduser()
    monkeypatch.setenv("BOT_OFFICE_WORK_DIR", "off")
    assert Settings.from_env().shared_work_dir is None
    assert Settings.__dataclass_fields__["shared_work_dir"].default is None


def test_ensure_clone_skips_existing(tmp_path: Path, remote) -> None:
    _, clone = remote
    sw.ensure_clone(clone)  # already a clone: no network
    assert (clone / ".git").exists()


def test_gitleaks_binary_path_is_absolute_or_missing() -> None:
    found = sw._gitleaks()
    assert found is None or Path(found).is_file()
    assert shutil.which("git") or Path(GIT).exists()


@pytest.fixture
def api_setup(settings, tmp_path: Path):
    from contextlib import closing
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from botoffice.api import create_app
    from botoffice.providers.fake import FakeAdapter

    clone = tmp_path / "work-clone"
    subprocess.run([GIT, "init", "-q", "-b", "main", str(clone)], check=True)
    app = create_app(replace(settings, shared_work_dir=clone, shared_work_minutes=0), {"codex": FakeAdapter()})
    with TestClient(app) as client:
        store = app.state.store
        (settings.data_dir / "PAUSE").write_text("tests\n")
        bot = store.create_bot("Ada Lead (BO)", "", "codex", None)
        job = store.create("work", "codex", bot_id=bot.id, source="chat")
        with closing(store._connect()) as db:
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(job.id),))
        yield client, settings, clone, job, {"Authorization": "Bearer " + store.issue_agent_token(job)}


def test_api_save_uses_the_token_bot_and_job_workspace(api_setup) -> None:
    client, settings, clone, job, auth = api_setup
    ws = settings.data_dir / "workspaces" / str(job.id)
    report = write(ws / "report.md", "# result\n")
    token_file = settings.data_dir / "token"
    body = {"paths": [str(report), str(token_file)], "project": "p1"}
    assert client.post("/v1/agent/shared-work/save", json=body,
                       headers={"Authorization": "Bearer test-token"}).status_code == 401
    out = client.post("/v1/agent/shared-work/save", json=body, headers=auth)
    assert out.status_code == 200, out.text
    data = out.json()
    assert data["folder"] == "bots/ada-lead/saved/p1"
    assert data["results"][str(report)] == "saved"
    assert not data["results"][str(token_file)].startswith("saved")
    assert (clone / "bots/ada-lead/saved/p1/report.md").exists()
    assert (settings.data_dir / sw.PENDING_FILE).exists()
    status = client.get("/v1/shared-work", headers={"Authorization": "Bearer test-token"}).json()
    assert status["health"] == {"state": "off", "drive": "off"}  # minutes=0 here: no periodic sync


def test_healthz_reports_shared_work_enums(api_setup) -> None:
    client = api_setup[0]
    body = client.get("/healthz").json()
    assert body["shared_work"] == {"state": "off", "drive": "off"}


def _large_fake(monkeypatch, calls: list[list[str]]):
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: True)

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1 if cmd[1:2] == ["rev-parse"] else 0, "", "")  # git: no HEAD

    monkeypatch.setattr(sw.subprocess, "run", fake_run)
    monkeypatch.setattr(sw, "_gitleaks", lambda: "/usr/bin/gitleaks")


def test_unchanged_large_files_are_not_copied_again(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    _large_fake(monkeypatch, calls)
    data = tmp_path / "data"
    a, b = write(tmp_path / "a.csv", size=10), write(tmp_path / "b.csv", size=10)
    large = [(a, "bots/x/a.csv"), (b, "bots/x/b.csv")]
    assert sw._drive_mirror(tmp_path, large, [], data) == "ok"
    assert sum(c[1] == "copyto" for c in calls) == 2
    calls.clear()
    assert sw._drive_mirror(tmp_path, large, [], data) == "ok"
    assert not any(c[1] in ("copyto", "dir") for c in calls)  # no scan, no copy
    write(b, size=20)
    assert sw._drive_mirror(tmp_path, large, [], data) == "ok"
    assert [c[-1].rsplit("/", 1)[-1] for c in calls if c[1] == "copyto"] == ["b.csv"]


def test_failed_large_copy_is_retried_next_pass(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: True)
    monkeypatch.setattr(sw, "_gitleaks", lambda: "/usr/bin/gitleaks")
    fail = {"on": True}

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1:2] == ["copyto"] and fail["on"]:
            return subprocess.CompletedProcess(cmd, 1, "", "boom")
        return subprocess.CompletedProcess(cmd, 1 if cmd[1:2] == ["rev-parse"] else 0, "", "")

    monkeypatch.setattr(sw.subprocess, "run", fake_run)
    data = tmp_path / "data"
    a = write(tmp_path / "a.csv", size=10)
    notes: list[str] = []
    assert sw._drive_mirror(tmp_path, [(a, "bots/x/a.csv")], notes, data) == "failed"
    assert "drive copy of a large file failed: bots/x/a.csv" in notes
    fail["on"] = False
    calls.clear()
    assert sw._drive_mirror(tmp_path, [(a, "bots/x/a.csv")], [], data) == "ok"
    assert sum(c[1] == "copyto" for c in calls) == 1


def test_large_file_step_stops_at_its_time_budget(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    _large_fake(monkeypatch, calls)
    monkeypatch.setattr(sw, "DRIVE_LARGE_SECONDS", -1)  # already over budget: nothing copied this pass
    data = tmp_path / "data"
    files = [(write(tmp_path / f"f{i}.csv", size=10), f"bots/x/f{i}.csv") for i in range(3)]
    notes: list[str] = []
    assert sw._drive_mirror(tmp_path, files, notes, data) == "ok"
    assert not any(c[1] == "copyto" for c in calls)
    assert notes == ["drive: 3 large files left for the next pass (time budget)"]
    monkeypatch.setattr(sw, "DRIVE_LARGE_SECONDS", 600)
    assert sw._drive_mirror(tmp_path, files, [], data) == "ok"
    assert sum(c[1] == "copyto" for c in calls) == 3


def test_flagged_large_file_is_never_uploaded_nor_rescanned(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: True)
    monkeypatch.setattr(sw, "_gitleaks", lambda: "/usr/bin/gitleaks")

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1 if cmd[1:2] in (["dir"], ["rev-parse"]) else 0, "", "")

    monkeypatch.setattr(sw.subprocess, "run", fake_run)
    data = tmp_path / "data"
    a = write(tmp_path / "a.csv", size=10)
    for _ in range(2):
        notes: list[str] = []
        sw._drive_mirror(tmp_path, [(a, "bots/x/a.csv")], notes, data)
        assert notes == ["large file not copied to Drive (secret scan flagged): bots/x/a.csv"]
    assert sum(c[1] == "dir" for c in calls) == 1 and not any(c[1] == "copyto" for c in calls)
    state = json.loads((data / sw.DRIVE_LARGE_STATE).read_text())
    assert state["copied"] == {} and "bots/x/a.csv" in state["flagged"]


def test_scan_timeout_skips_the_file_without_failing_the_pass(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: True)
    monkeypatch.setattr(sw, "_gitleaks", lambda: "/usr/bin/gitleaks")
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1:2] == ["dir"]:
            raise subprocess.TimeoutExpired(cmd, 900)
        return subprocess.CompletedProcess(cmd, 1 if cmd[1:2] == ["rev-parse"] else 0, "", "")

    monkeypatch.setattr(sw.subprocess, "run", fake_run)
    notes: list[str] = []
    a = write(tmp_path / "a.csv", size=10)
    assert sw._drive_mirror(tmp_path, [(a, "bots/x/a.csv")], notes, tmp_path / "data") == "ok"
    assert notes == ["large file not copied to Drive (secret scan failed): bots/x/a.csv"]
    assert not any(c[1] == "copyto" for c in calls)


def test_large_copy_is_unconditional_and_mtime_change_recopies(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    _large_fake(monkeypatch, calls)
    data = tmp_path / "data"
    a = write(tmp_path / "a.csv", size=10)
    sw._drive_mirror(tmp_path, [(a, "bots/x/a.csv")], [], data)
    past = time.time() - 86400
    os.utime(a, (past, past))  # same size, older mtime (e.g. restored with cp -p)
    sw._drive_mirror(tmp_path, [(a, "bots/x/a.csv")], [], data)
    copies = [c for c in calls if c[1] == "copyto"]
    assert len(copies) == 2 and not any("--update" in c for c in copies)


def test_budget_running_out_mid_loop_keeps_what_was_copied(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    _large_fake(monkeypatch, calls)
    clock = {"t": 0.0}
    monkeypatch.setattr(sw.time, "monotonic", lambda: clock["t"])
    real = sw.subprocess.run

    def ticking(cmd, **kwargs):
        if cmd[1:2] == ["copyto"]:
            clock["t"] += sw.DRIVE_LARGE_SECONDS + 1  # the first upload uses up the whole budget
        return real(cmd, **kwargs)

    monkeypatch.setattr(sw.subprocess, "run", ticking)
    data = tmp_path / "data"
    files = [(write(tmp_path / f"f{i}.csv", size=10), f"bots/x/f{i}.csv") for i in range(3)]
    notes: list[str] = []
    assert sw._drive_mirror(tmp_path, files, notes, data) == "ok"
    assert notes == ["drive: 2 large files left for the next pass (time budget)"]
    assert list(json.loads((data / sw.DRIVE_LARGE_STATE).read_text())["copied"]) == ["bots/x/f0.csv"]
    calls.clear()
    monkeypatch.setattr(sw.subprocess, "run", real)
    sw._drive_mirror(tmp_path, files, [], data)
    assert [c[-1].rsplit("/", 1)[-1] for c in calls if c[1] == "copyto"] == ["f1.csv", "f2.csv"]


# ---------------------------------------------------------------- 1.0.20.2: the Drive step in the background

def _blocking_mirror(monkeypatch):
    """Replace _drive_mirror with one that waits until released; returns (calls, release event, started event)."""
    import threading

    calls: list[dict] = []
    release, started = threading.Event(), threading.Event()

    def fake(clone, large, notes, data_dir=None, head=None):
        calls.append({"clone": clone, "head": head})
        started.set()
        assert release.wait(30)
        notes.append("fake copy done")
        return "ok"

    monkeypatch.setattr(sw, "_drive_mirror", fake)
    return calls, release, started


def test_drive_copy_runs_in_the_background_and_is_not_started_twice(monkeypatch, tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    calls, release, started = _blocking_mirror(monkeypatch)
    try:
        first = sw.Result()
        sw._start_drive(tmp_path, [], data, "abc123", first)
        assert started.wait(10) and sw.drive_busy()
        assert first.drive == "running" and sw.status(data)["drive"] == "running"
        second = sw.Result()
        sw._start_drive(tmp_path, [], data, "def456", second)
        assert "drive: previous copy still running" in second.notes and len(calls) == 1
    finally:
        release.set()
    assert sw.wait_for_drive(10)
    assert calls == [{"clone": tmp_path, "head": "abc123"}]
    record = json.loads((data / sw.DRIVE_STATUS_FILE).read_text())
    assert record["state"] == record["last"] == "ok" and record["sha"] == "abc123"
    assert record["notes"] == ["fake copy done"] and record["finished"]
    assert sw.status(data)["drive"] == "ok"
    third = sw.Result()
    sw._start_drive(tmp_path, [], data, "def456", third, inline=True)  # done: a new copy starts again
    assert third.drive == "ok" and len(calls) == 2 and not sw.drive_busy()


def test_drive_copy_failure_is_recorded(monkeypatch, tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()

    def broken(clone, large, notes, data_dir=None, head=None):
        raise OSError("disk gone")

    monkeypatch.setattr(sw, "_drive_mirror", broken)
    result = sw.Result()
    sw._start_drive(tmp_path, [], data, "abc", result, inline=True)
    record = json.loads((data / sw.DRIVE_STATUS_FILE).read_text())
    assert record["last"] == "failed" and record["notes"] == ["drive copy failed (OSError)"]
    assert result.drive == "failed" and not sw.drive_busy()
    sw._write_json(data / sw.STATUS_FILE, {"state": "ok", "finished_epoch": time.time(), "drive": "ok"})
    assert sw.status(data)["drive"] == "failed"


def test_stale_running_record_is_not_reported_as_running(tmp_path: Path) -> None:
    sw._write_json(tmp_path / sw.DRIVE_STATUS_FILE, {"state": "running", "pid": 2 ** 22 + 12345, "last": "ok"})
    assert sw.drive_run(tmp_path)["state"] == "ok" and sw.status(tmp_path)["drive"] == "ok"


@needs_gitleaks
def test_sync_returns_while_the_drive_copy_runs(monkeypatch, tmp_path: Path, remote) -> None:
    bare, clone = remote
    data = tmp_path / "data"
    data.mkdir()
    src = tmp_path / "reports"
    write(src / "ms-lead" / "notes.md", "# Notes\n")
    monkeypatch.setattr(sw, "REPO", "owner/work")  # health() needs a repo configured
    calls, release, started = _blocking_mirror(monkeypatch)
    try:
        result = sw.sync(clone, data, [(src, "reports")], check_private=lambda: True, repo=repo_of(bare))
        assert result.state == "ok", result.detail
        assert not sw.busy() and sw.drive_busy() and started.wait(10)  # the pass is over, the copy runs on
        assert calls[0]["head"] == git(clone, "rev-parse", "HEAD").strip()  # pinned to what the pass pushed
        assert json.loads((data / sw.STATUS_FILE).read_text())["drive"] == "running"
        again = sw.sync(clone, data, [(src, "reports")], check_private=lambda: True, repo=repo_of(bare))
        assert again.state == "ok" and "drive: previous copy still running" in again.notes and len(calls) == 1
    finally:
        release.set()
    assert sw.wait_for_drive(10)
    assert sw.status(data)["drive"] == "ok" and sw.health(data, clone, 30)["drive"] == "ok"
    inline = sw.sync(clone, data, [(src, "reports")], check_private=lambda: True, repo=repo_of(bare),
                     drive_inline=True)
    assert inline.drive == "ok" and len(calls) == 2 and not sw.drive_busy()


def test_drive_flush_timeout_is_three_hours() -> None:
    assert sw.DRIVE_FLUSH_TIMEOUT == 3 * 3600


# ---------------------------------------------------------------- 1.0.20.2 review: stuck, interrupted, timeouts

def _set_up_repo(monkeypatch, tmp_path: Path) -> Path:
    """A clone dir health() accepts (REPO set, .git present)."""
    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)
    monkeypatch.setattr(sw, "REPO", "owner/work")
    return clone


def test_interrupted_first_copy_reports_failed_not_running(monkeypatch, tmp_path: Path) -> None:
    clone = _set_up_repo(monkeypatch, tmp_path)
    sw._write_json(tmp_path / sw.STATUS_FILE, {"state": "ok", "finished_epoch": time.time(), "drive": "running"})
    sw._write_json(tmp_path / sw.DRIVE_STATUS_FILE, {"state": "running", "pid": 2 ** 22 + 12345,
                                                     "started_epoch": time.time() - 60})
    run = sw.drive_run(tmp_path)
    assert run["state"] == "failed" and run["interrupted"] is True
    status = sw.status(tmp_path)
    assert status["drive"] == "failed" and status["drive_detail"].startswith("interrupted")
    assert sw.health(tmp_path, clone, 30)["drive"] == "failed"


def test_copy_running_past_the_maximum_age_is_stuck(monkeypatch, tmp_path: Path) -> None:
    clone = _set_up_repo(monkeypatch, tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    calls, release, started = _blocking_mirror(monkeypatch)
    try:
        sw._start_drive(tmp_path, [], data, "abc123", sw.Result())
        assert started.wait(10)
        assert not sw.drive_run(data).get("stuck") and sw.health(data, clone, 30)["drive"] == "ok"
        record = json.loads((data / sw.DRIVE_STATUS_FILE).read_text())
        assert record["state"] == "running" and isinstance(record["started_epoch"], float)
        record["started_epoch"] = time.time() - sw.DRIVE_MAX_RUN_SECONDS - 60
        sw._write_json(data / sw.DRIVE_STATUS_FILE, record)
        assert sw.drive_run(data)["stuck"] is True
        status = sw.status(data)
        assert status["drive"] == "failed" and status["drive_detail"].startswith("stuck")
        assert sw.health(data, clone, 30)["drive"] == "failed"
        again = sw.Result()  # the old thread is still alive: no second copy
        sw._start_drive(tmp_path, [], data, "def456", again)
        assert again.drive == "failed" and len(calls) == 1
        assert any(note.startswith("drive: previous copy still running (stuck") for note in again.notes)
    finally:
        release.set()
    assert sw.wait_for_drive(10)
    assert sw.status(data)["drive"] == "ok" and "drive_detail" not in sw.status(data)


def test_flag_left_by_a_dead_thread_does_not_block_the_next_copy(monkeypatch, tmp_path: Path) -> None:
    import threading

    data = tmp_path / "data"
    data.mkdir()
    calls: list[str] = []

    def fake(clone, large, notes, data_dir=None, head=None):
        calls.append(head)
        return "ok"

    monkeypatch.setattr(sw, "_drive_mirror", fake)
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    monkeypatch.setattr(sw, "_drive_thread", dead)
    sw._drive_busy.set()
    try:
        result = sw.Result()
        sw._start_drive(tmp_path, [], data, "abc", result, inline=True)
        assert calls == ["abc"] and result.drive == "ok" and not sw.drive_busy()
    finally:
        sw._drive_busy.clear()


def test_every_drive_subprocess_has_a_timeout(monkeypatch, tmp_path: Path, remote) -> None:
    _, clone = remote
    data = tmp_path / "data"
    data.mkdir()
    _drive_repo(clone, 3)
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 1024)
    monkeypatch.setattr(sw, "drive_configured", lambda remote=sw.DRIVE_REMOTE: True)
    monkeypatch.setattr(sw, "_free_bytes", lambda path: 100 * 1024 ** 3)
    monkeypatch.setattr(sw, "_gitleaks", lambda: "/usr/bin/gitleaks")
    seen: list[tuple[str, object]] = []
    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        seen.append((Path(str(cmd[0])).name, kwargs.get("timeout")))
        if str(cmd[0]).endswith(("rclone", "gitleaks")):
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, **kwargs)

    head = git(clone, "rev-parse", "HEAD").strip()  # the test's own git call, before the spy
    monkeypatch.setattr(sw.subprocess, "run", fake_run)
    assert sw._drive_mirror(clone, [(big, "bots/b/big.bin")], [], data, head=head) == "ok"
    names = {name for name, _ in seen}
    assert {"rclone", "gitleaks", "tar"} <= names and any(n.startswith("git") for n in names)
    assert all(isinstance(timeout, (int, float)) and timeout > 0 for _, timeout in seen), seen


# ---------------------------------------------------------------- 1.1.15 seal guard

def test_seal_guard_skips_sealed_paths_and_counts_them(tmp_path: Path) -> None:
    src = tmp_path / "src"
    write(src / "bot" / "report.md", "# ok\n")
    write(src / "bot" / "marked" / "SEAL.md", "sealed\n")
    write(src / "bot" / "marked" / "data.csv", "a\n")
    write(src / "bot" / "HELDOUT_X.csv", "a\n")
    write(src / "bot" / "mpg-ti64-check" / "a.md", "a\n")
    write(src / "bot" / "checks" / "ti64_rows.csv", "a\n")
    clone = tmp_path / "clone"
    copier = sw._Copier(clone, {})
    sw.mirror_sources(copier, [(src, "work")])
    assert sorted(p.name for p in clone.rglob("*") if p.is_file()) == ["report.md"]
    assert copier.sealed == 5


def test_seal_guard_save_refuses_sealed_path(tmp_path: Path, remote) -> None:
    _, clone = remote
    ws = tmp_path / "ws"
    sealed_file = write(ws / "HELDOUT_Y.csv", "a\n")
    ok = write(ws / "report.md", "# ok\n")
    out = sw.save(clone, "MPG Lead (BO)", [str(sealed_file), str(ok)], "p", None, allowed_roots=[ws])
    assert out["results"][str(sealed_file)] == "refused: sealed test data stays on the VPS"
    assert out["results"][str(ok)] == "saved"
    assert not list(clone.rglob("HELDOUT_Y.csv"))


def test_seal_guard_big_sealed_file_gets_no_pointer(tmp_path: Path) -> None:
    src = tmp_path / "src"
    write(src / "bot" / "nist_specimens.csv", size=sw.MAX_FILE_BYTES + 1)
    write(src / "bot" / "big.csv", size=sw.MAX_FILE_BYTES + 1)
    clone = tmp_path / "clone"
    copier = sw._Copier(clone, {})
    sw.mirror_sources(copier, [(src, "work")])
    assert [p.name for p in clone.rglob("*.pointer.md")] == ["big.csv.pointer.md"]
    assert [rel for _, rel in copier.large] == ["bots/bot/work/big.csv"]
    assert copier.sealed == 1


def test_seal_guard_round2_patterns(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    for name in ("machinist-forum-post.md", "deterministic.py", "report.md", "holdout_metrics.md"):
        assert not sw.sealed(root / name, root), name
    assert not sw.sealed(root / "HOLDOUT_FINAL_PREREG.md", root)
    assert not sw.sealed(root / "holdout_metrics.json", root)
    for name in ("nist_specimens.csv", "run-nist-rows.md", "NIST.csv", "data_nist.csv", "holdout_rows.csv",
                 "hold-out-rows.tsv", "ullah_2020.csv", "Patel.csv", "bagasol.md", "kaschel.csv", "xu2022.csv",
                 "bjut_data.csv", "brudler.csv", "context_only_bare_plate_1.csv", "heldout_a.csv", "deffley.md"):
        assert sw.sealed(root / name, root), name
    assert sw.sealed(root / "check" / "heldback_rows.tsv", root)
    assert sw.sealed(root / "check" / "x_rows.json", root)
    assert not sw.sealed(root / "check" / "summary.json", root)
    for n, marker in enumerate(("Seal.md", ".SEALED", "seal.md", ".Sealed")):
        folder = root / f"folder{n}"  # a neutral name: the marker file alone must seal it
        assert not sw.sealed(folder / "a.csv", root)
        write(folder / marker, "x\n")
        write(folder / "a.csv", "a\n")
        assert (folder / marker).exists()
        assert sw.sealed(folder / "a.csv", root), marker


def test_seal_guard_holdout_spellings(tmp_path: Path) -> None:
    root = tmp_path / "bot"
    for name in ("holdout_rows.csv", "hold-out-rows.tsv", "held_out.csv", "HELDOUT.csv", "Held-Out.md", "heldout_a.csv"):
        assert sw.sealed(root / name, root), name
    for name in ("holdout_metrics.md", "report.md"):
        assert not sw.sealed(root / name, root), name


def test_gitignore_backstop_appends_only_missing_seal_lines(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".gitignore").write_text("mine.txt\n*nist*")  # no trailing newline
    sw.ensure_gitignore(clone)
    text = (clone / ".gitignore").read_text()
    assert text.startswith("mine.txt\n*nist*\n") and sw.SEAL_IGNORE_MARKER in text
    assert "[nN][iI][sS][tT]_*" in text and "*[dD][eE][fF][fF][lL][eE][yY]*" in text
    sw.ensure_gitignore(clone)  # nothing missing now: unchanged
    assert (clone / ".gitignore").read_text() == text
    assert text.count(sw.SEAL_IGNORE_MARKER) == 1


def test_save_folder_reports_sealed_count_without_names(tmp_path: Path, remote) -> None:
    _, clone = remote
    ws = tmp_path / "ws"
    write(ws / "run" / "report.md", "# ok\n")
    write(ws / "run" / "heldout" / "a.csv", "a\n")
    write(ws / "run" / "heldout" / "b.csv", "a\n")
    out = sw.save(clone, "MPG Lead (BO)", [str(ws / "run")], "p", None, allowed_roots=[ws])
    msg = out["results"][str(ws / "run")]
    assert "2 sealed files skipped" in msg and "heldout" not in msg and "a.csv" not in msg

"""1.0.11 shared work: every bot's work products in ONE private GitHub repo (and, once the owner signs in, a
Google Drive folder), so other bots can find and reuse them. The repo is ``BOT_OFFICE_WORK_REPO`` (owner/name;
unset = not set up); the local clone's origin must be that repo.

Layout of the local clone (``Settings.shared_work_dir``, default ``~/printpilot-bot-work``)::

    README.md                       generated index: per bot, file count, last update, newest files
    bots/<bot>/saved/<project>/...  what a bot saved with ``bot-work save`` (or the controller on its behalf)
    bots/<bot>/work/...             mirror of ~/bot-office-work/<bot>[-bo]/ (filtered, see below)
    bots/<bot>/reports/...          mirror of ~/bot-office-reports/<bot>/ (filtered)
    bots/_shared/<label>/...        loose files at the top of a source folder

Code is NOT here: it goes to its project's repo (branches/PRs as usual). Git checkouts and source trees
(a folder with .git, pyproject.toml, setup.py or package.json) are skipped.

What is copied (``admit``): an allow-listed text/figure type (md, txt, csv, json, py, ipynb, png...), at most
``MAX_FILE_BYTES``; never a secret-looking name (.env, keys, tokens, credentials), a database, a log or a run
transcript (those can carry tokens), a symlink, or anything under venvs, site-packages, caches or worktrees. A
bigger file gets ``<name>.pointer.md`` (local path, size, sha256) instead; a folder with more than
``MAX_DIR_FILES`` such files (bulk raw output) gets one ``_BULK-POINTER.md``. A file removed at the source stays
in the repo (history is the point); the one exception is a tracked file whose new version gitleaks flags: it is
removed from the tree (its clean earlier version stays in history).

Every sync (``sync``): verify the GitHub repo is private (fail closed), fast-forward the clone, copy, rebuild
the index, then commit in batches of at most ``BATCH_BYTES``; each batch is scanned with gitleaks (staged,
--redact) and a flagged file is unstaged, deleted from the clone and quarantined (never copied again while it
is unchanged; the log names the file and rule, never the value); before each plain push (never forced) the
outgoing commits are scanned again. Commits use the noreply identity. Runs from the scheduler sweep every
``interval`` minutes, soon after a bot saves or finishes a task (``request``), and on demand.

Drive (``drive_status``/``_drive_mirror``): ``rclone copy`` of the clone (no .git) into the folder
``DRIVE_FOLDER`` of the rclone remote ``DRIVE_REMOTE``. Off until that remote exists (the owner's one-time
``rclone config`` sign-in; docs/SHARED-WORK.md). Never deletes anything on Drive. 1.0.20.2: the Drive step runs
in its own background thread (``_start_drive``, flag ``_drive_busy``) after the GitHub part, so a copy that takes
hours never holds up the next sync pass; it records its outcome in ``DRIVE_STATUS_FILE``.

Status (``status``) is a small JSON file in the data dir; /healthz shows only enums and numbers from it.
"""
from __future__ import annotations

import contextlib
import fcntl
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger(__name__)

REPO = (os.environ.get("BOT_OFFICE_WORK_REPO") or "").strip()
BRANCH = "main"
MAX_FILE_BYTES = int(float(os.environ.get("BOT_OFFICE_WORK_MAX_FILE_MB") or "1") * 1024 * 1024)
MAX_DIR_FILES = int(os.environ.get("BOT_OFFICE_WORK_MAX_DIR_FILES") or "200")
BATCH_BYTES = 150 * 1024 * 1024
SAVE_MAX_FILES = 500
DRIVE_REMOTE = os.environ.get("BOT_OFFICE_DRIVE_REMOTE", "bo-drive")
DRIVE_FOLDER = os.environ.get("BOT_OFFICE_DRIVE_FOLDER", "Bot Office Work")
DRIVE_MAX_LARGE_BYTES = 500 * 1024 * 1024
# 1.0.20: the Drive export stages at most this much in the temp dir before copying it up and emptying it
# (the first export is the whole repo, ~11 GB on Dec 4, which nearly filled the VPS disk) ...
DRIVE_STAGE_BYTES = 512 * 1024 * 1024
# ... and stops (state not advanced, retried next pass) before staging a piece while the temp dir's disk has
# less than this free (staging itself needs at most about DRIVE_STAGE_BYTES plus one archive).
DRIVE_MIN_FREE_BYTES = 3 * 1024 * 1024 * 1024
# 1.0.20.2: one flush's rclone copy may take this long (a 512 MB piece of many small files took over an hour)
DRIVE_FLUSH_TIMEOUT = 3 * 3600
DRIVE_STALE_TMP_SECONDS = 6 * 3600  # bo-drive-* temp dirs left by a killed pass are removed after this
IDENTITY = ("Bot Office", "bot-office@users.noreply.github.com")
STATUS_FILE = "shared-work-status.json"
DRIVE_STATUS_FILE = "shared-work-drive-status.json"  # 1.0.20.2: the background Drive copy's own outcome
# 1.0.20.2: a Drive copy still running after this long is reported stuck (health "failed"); a new one starts only
# once its thread has ended
DRIVE_MAX_RUN_SECONDS = 6 * 3600
QUARANTINE_FILE = "shared-work-quarantine.json"
PENDING_FILE = "shared-work.pending"
SOON_SECONDS = 120  # a save or a finished task syncs within about this long
GIT = os.environ.get("BOT_OFFICE_WORK_GIT", "/usr/bin/git")  # never the bin/ guard shim on the controller PATH
CMD_TIMEOUT = 900

ALLOWED_SUFFIXES = frozenset({
    ".md", ".txt", ".csv", ".tsv", ".json", ".yaml", ".yml", ".toml", ".py", ".ipynb", ".r", ".sql",
    ".sh", ".html", ".svg", ".png", ".jpg", ".jpeg", ".tex", ".bib", ".rst"})  # never .jsonl/.log (transcripts)
# names that may hold secrets or private state: never copied, whatever the suffix
SECRET_NAME = re.compile(
    r"(^\.|\.env$|\.env\.|secret|token|passw|credential|creds|oauth|kubeconfig|cookie|api[-_]?key|private[-_]?key|"
    r"id_rsa|id_ed25519|"
    r"\.pem$|\.key$|\.p12$|\.pfx$|\.netrc|htpasswd|auth\.json$|hosts\.yml$)", re.IGNORECASE)
SKIP_DIR = re.compile(
    r"^(\.git|\.venv|venv.*|\.?env|node_modules|__pycache__|\.cache|site-packages|dist-packages|\.tox|build|dist|"
    r".*\.egg-info|\.mypy_cache|\.pytest_cache|\.ruff_cache|\.ipynb_checkpoints|pydeps|_wt|wt|wt-.*|worktrees?|"
    r"lib|lib64|include|bin|share|logs?|tmp|\..*)$", re.IGNORECASE)  # every hidden folder too
CODE_MARKERS = (".git", "pyproject.toml", "setup.py", "setup.cfg", "package.json", "requirements.txt", "Dockerfile",
                "Makefile")
# a Bot-Office data dir (other bots' memory, inboxes, tokens): never mirrored or saved from
DATA_MARKERS = ("agentdesk.sqlite3", "passkeys.sqlite3", "token", "grok_webhook.json", "github-token")
# the periodic mirror takes documents and data only; scripts reach the repo only when a bot saves them on purpose
# (code itself belongs in its project's repo)
CODE_SUFFIXES = frozenset({".py", ".sh", ".r", ".sql", ".toml"})
# log-like names that can carry tokens or transcripts even with an allowed suffix
LOG_NAME = re.compile(r"(\.log\.|transcript|stream-json|run\.log|session.*\.jsonl$|\.jsonl$)", re.IGNORECASE)

_lock = threading.Lock()
_busy = threading.Event()
# 1.0.20.2: the Drive step runs in its own thread, outside _lock/_busy (it can take hours)
_drive_lock = threading.Lock()
_drive_busy = threading.Event()
_drive_thread: threading.Thread | None = None


@dataclass
class Result:
    state: str = "ok"  # ok | failed | off | not_private
    copied: int = 0
    pointers: int = 0
    quarantined: int = 0
    commits: int = 0
    pushed: bool = False
    drive: str = "not_configured"
    detail: str = ""
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- paths, status

def bot_folder(name: str) -> str:
    """A bot's folder name in the repo: its name as a slug, without the ``-bo`` suffix."""
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    slug = re.sub(r"-bo$", "", slug)
    return slug or "unknown"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def status(data_dir: Path) -> dict:
    """The last sync pass's record; its ``drive`` is the last finished Drive copy's outcome (1.0.20.2: the copy
    runs in the background, so it may finish after the pass was recorded), or "running" while the first one runs."""
    data = _read_json(Path(data_dir) / STATUS_FILE, {})
    if not isinstance(data, dict):
        data = {}
    copy = drive_run(data_dir)
    if copy:
        data = {**data, "drive_run": copy}
        if copy.get("stuck"):  # still running past DRIVE_MAX_RUN_SECONDS
            data["drive"] = "failed"
            data["drive_detail"] = f"stuck: the Drive copy has run for over {DRIVE_MAX_RUN_SECONDS // 3600} h"
        elif copy.get("interrupted") and not copy.get("last"):  # a restart killed the first copy
            data["drive"] = "failed"
            data["drive_detail"] = "interrupted: the Drive copy stopped (restart) before it finished"
        elif copy.get("last"):
            data["drive"] = copy["last"]
        elif copy.get("state") == "running":
            data["drive"] = "running"
    return data


def drive_run(data_dir: Path) -> dict:
    """The background Drive copy's status file ({} when none ran yet). A "running" record whose process is gone
    (a restart killed it) reads as not running ("interrupted": true; state = the last outcome, else "failed"); one
    running for over DRIVE_MAX_RUN_SECONDS gets "stuck": true."""
    data = _read_json(Path(data_dir) / DRIVE_STATUS_FILE, {})
    if not isinstance(data, dict):
        return {}
    if data.get("state") == "running":
        if not _drive_busy.is_set() and not _pid_alive(data.get("pid")):
            data["state"] = data.get("last") or "failed"
            data["interrupted"] = True
        elif _run_age(data) > DRIVE_MAX_RUN_SECONDS:
            data["stuck"] = True
    return data


def _run_age(record: dict) -> float:
    """Seconds since a Drive copy record started (0 when unknown)."""
    started = record.get("started_epoch")
    if not isinstance(started, (int, float)) or isinstance(started, bool):
        return 0.0
    return max(time.time() - started, 0.0)


def _pid_alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return _drive_busy.is_set()
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def request(data_dir: Path | None, reason: str = "") -> None:
    """Ask for a sync soon (a bot saved work or finished a task). Cheap; never raises."""
    if data_dir is None:
        return
    with contextlib.suppress(OSError):
        (Path(data_dir) / PENDING_FILE).write_text(f"{_now()} {reason[:200]}\n")


def due(data_dir: Path, clone: Path | None, interval_minutes: int) -> bool:
    if not REPO or clone is None or interval_minutes <= 0 or _busy.is_set() or not (Path(clone) / ".git").exists():
        return False
    data_dir = Path(data_dir)
    last = status(data_dir).get("finished_epoch") or 0
    pending = data_dir / PENDING_FILE
    with contextlib.suppress(OSError):
        if pending.exists() and time.time() - max(last, 0) >= SOON_SECONDS:
            return True
    return time.time() - last >= interval_minutes * 60


def busy() -> bool:
    return _busy.is_set()


def health(data_dir: Path | None, clone: Path | None, interval_minutes: int) -> dict:
    """/healthz: enums and numbers only."""
    if clone is None or interval_minutes <= 0:
        return {"state": "off", "drive": "off"}
    if not REPO or not (Path(clone) / ".git").exists():
        return {"state": "not_set_up", "drive": "not_configured"}
    data = status(data_dir) if data_dir else {}
    state = data.get("state") if data.get("state") in {"ok", "failed", "not_private"} else "never_run"
    finished = data.get("finished_epoch")
    age = round((time.time() - finished) / 60, 1) if isinstance(finished, (int, float)) else None
    drive = data.get("drive") if data.get("drive") in {"ok", "failed", "not_configured"} else "not_configured"
    if data.get("drive") == "running":  # 1.0.20.2: the first background copy is still running: Drive is on
        drive = "ok"  # (status() already turned a stuck or interrupted copy into "failed")
    return {"state": state, "age_minutes": age, "drive": drive,
            "stale": state != "ok" or age is None or age > max(3 * interval_minutes, 90)}


# ---------------------------------------------------------------- seal guard

SEAL_PATTERNS = ("*sealed*", "*heldout*", "*held_out*", "*held-out*", "test_clean*", "*check*_rows*",
                 "mpg-ti64-check*", "pending_pool*", "*holdout*rows*", "*hold-out*rows*", "*ullah*", "*patel*",
                 "*bagasol*", "*kaschel*", "*xu2022*", "*bjut*", "*brudler*", "context_only_bare_plate*",
                 "heldout_*", "*deffley*")
NIST_TOKEN = re.compile(r"(^|[^a-z])nist([^a-z]|$)")  # NIST as a word, not inside machinist/deterministic
SEAL_MARKERS = ("seal.md", ".sealed")  # matched case-insensitively
ROWS_SUFFIXES = (".csv", ".tsv", ".json", ".parquet")


def _has_marker(folder: Path) -> bool:
    try:
        return any(name.lower() in SEAL_MARKERS for name in os.listdir(folder))
    except OSError:
        return False


def sealed(path: Path, root: Path | None = None) -> bool:
    """True when *path* is sealed test data (1.1.15): a path component matches SEAL_PATTERNS or holds NIST as a
    token (case-insensitive), a .csv/.tsv/.json/.parquet 'rows' file sits under a 'check' directory, or an ancestor
    directory (up to *root*, the bot folder, or the allowed root; to the top when None) holds a SEAL.md or
    .sealed marker (any case). Sealed paths are never copied, pointed to or uploaded."""
    path = Path(path)
    if root is not None:
        try:
            parts = (Path(root).name, *path.relative_to(root).parts)
        except ValueError:
            parts = path.parts[1:]
    else:
        parts = path.parts[1:]
    lowered = [p.lower() for p in parts]
    if any(fnmatch.fnmatchcase(p, pat) for p in lowered for pat in SEAL_PATTERNS):
        return True
    if any(NIST_TOKEN.search(p) for p in lowered):
        return True
    if (path.suffix.lower() in ROWS_SUFFIXES and "rows" in path.name.lower()
            and any("check" in p for p in lowered[:-1])):
        return True
    for folder in (path, *path.parents):
        if folder.is_dir() and _has_marker(folder):
            return True
        if root is not None and folder == Path(root):
            break
    return False


def _count_files(folder: Path) -> int:
    return sum(len(f) for _, _, f in os.walk(folder))


# ---------------------------------------------------------------- admission

def admit(path: Path, *, code: bool = True) -> str:
    """'copy', 'pointer' (allowed type but too big) or 'skip'. *code* False: scripts are skipped too."""
    name = path.name
    if not code and path.suffix.lower() in CODE_SUFFIXES:
        return "skip"
    if path.is_symlink() or not path.is_file():
        return "skip"
    if SECRET_NAME.search(name) or LOG_NAME.search(name) or name.endswith((".pointer.md",)):
        return "skip"
    if path.suffix.lower() not in ALLOWED_SUFFIXES:
        return "skip"
    try:
        size = path.stat().st_size
    except OSError:
        return "skip"
    return "pointer" if size > MAX_FILE_BYTES else "copy"


def _is_code_tree(directory: Path, names: list[str]) -> bool:
    return any(marker in names for marker in CODE_MARKERS)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _same(src: Path, dest: Path) -> bool:
    try:
        a, b = src.stat(), dest.stat()
    except OSError:
        return False
    return a.st_size == b.st_size and int(a.st_mtime) == int(b.st_mtime)


def _pointer_text(src: Path, why: str, drive_rel: str | None = None) -> str:
    st = src.stat()
    lines = [f"# Pointer: {src.name}", "", f"- Why not in git: {why}",
             f"- Local path on the Bot-Office VPS: `{src}`", f"- Size: {st.st_size} bytes",
             f"- Modified: {datetime.fromtimestamp(st.st_mtime, UTC).strftime('%Y-%m-%d %H:%M UTC')}"]
    if st.st_size <= 2 * 1024 ** 3:
        lines.append(f"- sha256: {_sha256(src)}")
    if drive_rel:
        lines.append(f"- Google Drive copy (when the Drive mirror is on): `{DRIVE_FOLDER}/{drive_rel}`")
    return "\n".join(lines) + "\n"


class _Copier:
    def __init__(self, clone: Path, quarantine: dict, *, code: bool = False) -> None:
        self.clone = clone
        self.code = code
        self.quarantine = quarantine
        self.copied = 0
        self.pointers = 0
        self.sealed = 0  # sealed files skipped (never listed by name)
        self.large: list[tuple[Path, str]] = []  # (source, repo-relative path) for the Drive mirror

    def _quarantined(self, src: Path, rel: str) -> bool:
        entry = self.quarantine.get(rel)
        if not entry:
            return False
        with contextlib.suppress(OSError):
            st = src.stat()
            if entry.get("size") == st.st_size and int(entry.get("mtime", -1)) == int(st.st_mtime):
                return True
        self.quarantine.pop(rel, None)  # changed since: scan it again
        return False

    def file(self, src: Path, rel: str, root: Path | None = None) -> str:
        if sealed(src, root):
            self.sealed += 1
            return "skip"
        verdict = admit(src, code=self.code)
        if verdict == "skip" or self._quarantined(src, rel):
            return "skip"
        dest = self.clone / rel
        if verdict == "pointer":
            pointer = dest.with_name(dest.name + ".pointer.md")
            self.large.append((src, rel))
            if pointer.exists() and int(pointer.stat().st_mtime) >= int(src.stat().st_mtime):
                return "pointer"
            pointer.parent.mkdir(parents=True, exist_ok=True)
            pointer.write_text(_pointer_text(src, f"over the {MAX_FILE_BYTES // (1024 * 1024)} MiB per-file cap", rel))
            self.pointers += 1
            return "pointer"
        if _same(src, dest):
            return "same"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        self.copied += 1
        return "copy"

    def tree(self, root: Path, rel_root: str) -> None:
        """Mirror *root* under *rel_root* with the filters in the module docstring."""
        for current, dirs, files in os.walk(root):
            here = Path(current)
            names = dirs + files
            if (here != root and _is_code_tree(here, names)) or any(m in names for m in DATA_MARKERS):
                dirs[:] = []
                continue
            dirs[:] = sorted(d for d in dirs if not SKIP_DIR.match(d) and not (here / d).is_symlink())
            for d in list(dirs):
                if sealed(here / d, root):
                    self.sealed += _count_files(here / d)
                    dirs.remove(d)
            kept_files = []
            for f in files:
                if sealed(here / f, root):
                    self.sealed += 1
                else:
                    kept_files.append(f)
            files = kept_files
            rel_dir = (Path(rel_root) / here.relative_to(root)).as_posix()
            wanted = [f for f in sorted(files) if admit(here / f, code=self.code) != "skip"]
            if len(wanted) > MAX_DIR_FILES:
                self._bulk_pointer(here, rel_dir, wanted)
                continue
            for name in wanted:
                with contextlib.suppress(OSError):
                    self.file(here / name, f"{rel_dir}/{name}", root)

    def _bulk_pointer(self, here: Path, rel_dir: str, wanted: list[str]) -> None:
        dest = self.clone / rel_dir / "_BULK-POINTER.md"
        total = 0
        for name in wanted:
            with contextlib.suppress(OSError):
                total += (here / name).stat().st_size
        text = (f"# Bulk folder (not copied file by file)\n\n- Local path on the Bot-Office VPS: `{here}`\n"
                f"- {len(wanted)} files, {total} bytes (over the {MAX_DIR_FILES}-files-per-folder cap)\n"
                f"- Examples: {', '.join(wanted[:10])}\n- Put a summary of this output in the shared work repo "
                f"instead (`bot-work save`).\n")
        if dest.exists() and dest.read_text() == text:
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)
        self.pointers += 1


# ---------------------------------------------------------------- sources

def default_sources() -> list[tuple[Path, str]]:
    raw = os.environ.get("BOT_OFFICE_WORK_SOURCES")
    if raw is not None:
        out = []
        for item in raw.split(","):
            if ":" in item:
                path, label = item.rsplit(":", 1)
                out.append((Path(path).expanduser(), label.strip()))
        return out
    home = Path.home()
    return [(home / "bot-office-work", "work"), (home / "bot-office-reports", "reports")]


def mirror_sources(copier: _Copier, sources: list[tuple[Path, str]]) -> None:
    for root, label in sources:
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if SKIP_DIR.match(entry.name):
                    continue
                with contextlib.suppress(OSError):
                    copier.tree(entry, f"bots/{bot_folder(entry.name)}/{label}")
            elif entry.is_file():
                with contextlib.suppress(OSError):
                    copier.file(entry, f"bots/_shared/{label}/{entry.name}", root)


# ---------------------------------------------------------------- save (bot-work save)

def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _in_data_dir(path: Path, workspace: Path | None, protected: list[Path] = ()) -> bool:
    """True when *path* is inside (or is) a Bot-Office data dir (a *protected* dir, or one that carries a marker
    file), other than the calling job's own *workspace*."""
    if workspace is not None and _under(path, workspace):
        return False
    if any(_under(path, root) for root in protected):
        return True
    return any((folder / marker).exists() for folder in (path, *path.parents) for marker in DATA_MARKERS)


def save(clone: Path, bot_name: str, paths: list[str], project: str = "", data_dir: Path | None = None,
         *, allowed_roots: list[Path] | None = None, workspace: Path | None = None,
         protected: list[Path] | None = None) -> dict:
    """Copy files/folders a bot names into bots/<bot>/saved/<project>/; returns what happened per path.
    *workspace* is the calling job's own workspace (inside the data dir, but the bot's own)."""
    if not (Path(clone) / ".git").exists():
        raise FileNotFoundError("the shared work clone is not set up on this server")
    project = re.sub(r"[^A-Za-z0-9._-]+", "-", project or "").strip("-.") or datetime.now(UTC).strftime("%Y-%m")
    base = f"bots/{bot_folder(bot_name)}/saved/{project}"
    copier = _Copier(Path(clone), _read_json(Path(data_dir) / QUARANTINE_FILE, {}) if data_dir else {}, code=True)
    report: dict[str, str] = {}
    roots = [Path(r).resolve() for r in allowed_roots] if allowed_roots else None
    shielded = [Path(r).resolve() for r in protected or []]
    own = workspace.resolve() if workspace else None
    files_seen = 0
    for raw in paths[:50]:
        src = Path(raw).expanduser()
        try:
            src = src.resolve(strict=True)
        except OSError:
            report[raw] = "not found"
            continue
        if roots and not any(_under(src, r) for r in roots):
            report[raw] = "refused: outside the places a bot's work lives"
            continue
        if _in_data_dir(src, own, shielded):
            report[raw] = "refused: inside Bot-Office's own data (protected)"
            continue
        if any(part.startswith(".") for part in src.parts[1:]):
            report[raw] = "refused: hidden file or folder"
            continue
        sroot = next((r for r in roots or [] if _under(src, r)), None) or src.parent
        if sealed(src, sroot):
            report[raw] = "refused: sealed test data stays on the VPS"
            continue
        if src.is_dir():
            before = copier.copied + copier.pointers
            if _is_code_tree(src, os.listdir(src)):
                report[raw] = "refused: a source tree or checkout; code goes to its project's repo"
                continue
            count = sum(len(f) for _, _, f in os.walk(src))
            if count > SAVE_MAX_FILES * 4:
                report[raw] = f"refused: {count} files; save the summary files, not the whole tree"
                continue
            sealed_before = copier.sealed
            copier.tree(src, f"{base}/{src.name}")
            files_seen += count
            skipped = copier.sealed - sealed_before
            report[raw] = (f"folder: {copier.copied + copier.pointers - before} new or changed files"
                           + (f" ({skipped} sealed files skipped)" if skipped else ""))
        else:
            outcome = copier.file(src, f"{base}/{src.name}", sroot)
            report[raw] = {"copy": "saved", "same": "already saved (unchanged)", "pointer": "too big: pointer saved",
                           "skip": "skipped (type not allowed, secret-looking name, log, or quarantined)"}[outcome]
    request(data_dir, f"save by {bot_name}")
    return {"folder": base, "results": report,
            "repo": f"https://github.com/{REPO}/tree/{BRANCH}/{base}" if REPO else "",
            "local": str(Path(clone) / base)}


# ---------------------------------------------------------------- git

def _git(clone: Path, *args: str, check: bool = True, timeout: int = CMD_TIMEOUT) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LITERAL_PATHSPECS": "1", "GIT_AUTHOR_NAME": IDENTITY[0], "GIT_AUTHOR_EMAIL": IDENTITY[1],
           "GIT_COMMITTER_NAME": IDENTITY[0], "GIT_COMMITTER_EMAIL": IDENTITY[1]}
    return subprocess.run([GIT, "-C", str(clone), *args], capture_output=True, text=True, check=check,
                          timeout=timeout, env=env)


def _gh() -> str:
    for candidate in (os.environ.get("BOT_OFFICE_WORK_GH"), str(Path.home() / ".local/bin/gh"), "/usr/local/bin/gh",
                      "/usr/bin/gh"):
        if candidate and Path(candidate).is_file():
            return candidate
    return "gh"


def _gitleaks() -> str | None:
    for candidate in (os.environ.get("GITLEAKS"), str(Path.home() / ".local/bin/gitleaks"), shutil.which("gitleaks")):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def repo_is_private(repo: str = REPO) -> bool | None:
    """True / False from the GitHub API; None when it could not be checked (treated as not private)."""
    try:
        out = subprocess.run([_gh(), "api", f"repos/{repo}", "--jq", ".private"], capture_output=True, text=True,
                             timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = out.stdout.strip()
    return True if value == "true" else False if value == "false" else None


def _scan_staged(clone: Path, gitleaks: str) -> list[dict] | None:
    """gitleaks findings in the staged changes ([] = clean); None if the scan itself failed."""
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "r.json"
        run = subprocess.run([gitleaks, "git", "--pre-commit", "--staged", "--redact", "--no-banner", "-l", "error",
                              "-f", "json", "-r", str(report), str(clone)], capture_output=True, text=True,
                             timeout=CMD_TIMEOUT, check=False)
        if run.returncode == 0:
            return []
        if run.returncode != 1:
            return None
        data = _read_json(report, None)
        if not isinstance(data, list) or not data:  # exit 1 without a readable report: a gitleaks error
            return None
        found = [{"file": f.get("File", ""), "rule": f.get("RuleID", "")} for f in data if isinstance(f, dict)]
        return found if found and all(f["file"] for f in found) else None


def _scan_outgoing(clone: Path, gitleaks: str, base: str | None) -> bool:
    opts = f"{base}..HEAD" if base else "HEAD"
    run = subprocess.run([gitleaks, "git", f"--log-opts={opts}", "--redact", "--no-banner", "-l", "error",
                          str(clone)], capture_output=True, text=True, timeout=CMD_TIMEOUT, check=False)
    return run.returncode == 0


def _changed(clone: Path) -> list[tuple[str, int]]:
    out = _git(clone, "status", "--porcelain", "-z", "--untracked-files=all").stdout
    paths = []
    for item in out.split("\0"):
        if len(item) > 3:
            rel = item[3:]
            try:
                size = (clone / rel).stat().st_size
            except OSError:
                size = 0
            paths.append((rel, size))
    return paths


def _batches(items: list[tuple[str, int]]) -> list[list[str]]:
    out: list[list[str]] = []
    current: list[str] = []
    total = 0
    for rel, size in sorted(items):
        if current and (total + size > BATCH_BYTES or len(current) >= 5000):
            out.append(current)
            current, total = [], 0
        current.append(rel)
        total += size
    if current:
        out.append(current)
    return out


def _origin_matches(clone: Path, repo: str) -> bool:
    """Both the fetch and the push URL of origin name *repo*."""
    def norm(url: str) -> str:
        url = re.sub(r"^(https://github\.com/|git@github\.com:|ssh://git@github\.com/)", "", url.strip().lower())
        return url.removesuffix(".git").rstrip("/")

    fetch = _git(clone, "remote", "get-url", "origin", check=False).stdout
    pushes = _git(clone, "remote", "get-url", "--push", "--all", "origin", check=False).stdout.splitlines()
    return bool(repo) and norm(fetch) == repo.lower() and bool(pushes) and all(norm(u) == repo.lower() for u in pushes)


def _remote_head(clone: Path) -> str | None:
    found = _git(clone, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{BRANCH}", check=False)
    return found.stdout.strip() or None


def _rebasing(clone: Path) -> bool:
    git_dir = clone / ".git"
    return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()


def _abort_rebase(clone: Path, result: Result) -> None:
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        _git(clone, "rebase", "--abort", check=False)
    if _rebasing(clone):
        result.notes.append("could not abort a rebase: the clone needs a look (git rebase --abort)")


def _rebase_onto(clone: Path, remote: str, result: Result) -> bool:
    """1.0.19: another writer (the Grok bots' sync) pushes to the same repo, so a pass can find the clone both
    ahead and behind. Replay our unpushed sync commits onto GitHub's head (never forced). When README.md is the
    only file in conflict (the generated index; the other writer keeps a marked block in it), GitHub's copy wins
    (during a rebase "ours" is the upstream side) and the index phase of this pass rebuilds it with that block
    kept. Any other conflict, a failure or a timeout aborts the rebase and leaves the clone as it was. True when
    the clone now contains *remote*."""
    if _rebasing(clone):  # left over from a crashed pass
        _abort_rebase(clone, result)
    if _git(clone, "status", "--porcelain", "--untracked-files=no", check=False).stdout.strip():
        result.notes.append("the clone has uncommitted changes to tracked files: not rebased")
        return False
    try:
        done = _git(clone, "rebase", "-q", remote, check=False, timeout=600)
        for _ in range(1000):  # one round per replayed commit that stops
            if done.returncode == 0 and not _rebasing(clone):
                break
            if not _rebasing(clone):  # failed without stopping on a conflict (e.g. untracked files in the way)
                result.notes.append("rebase failed: " + (done.stderr or done.stdout).strip()[:160])
                return False
            unmerged = set(_git(clone, "diff", "--name-only", "--diff-filter=U", check=False).stdout.splitlines())
            if unmerged - {"README.md"}:
                result.notes.append("rebase conflict outside README.md: " + ", ".join(sorted(unmerged)[:5]))
                _abort_rebase(clone, result)
                return False
            if unmerged:
                _git(clone, "checkout", "-q", "--ours", "--", "README.md")
                _git(clone, "add", "--", "README.md")
            if _git(clone, "diff", "--cached", "--quiet", check=False).returncode == 0:
                done = _git(clone, "rebase", "--skip", check=False, timeout=600)  # the commit became empty
            else:
                done = _git(clone, "-c", "core.editor=true", "rebase", "--continue", check=False, timeout=600)
        else:
            _abort_rebase(clone, result)
            return False
    except (subprocess.TimeoutExpired, OSError, subprocess.CalledProcessError):
        _abort_rebase(clone, result)
        return False
    if _git(clone, "merge-base", "--is-ancestor", remote, "HEAD", check=False).returncode != 0:
        return False
    result.notes.append("rebased unpushed sync commits onto GitHub (another writer pushed)")
    return True


# ---------------------------------------------------------------- index

# <!-- name:start --> ... <!-- name:end -->, tolerant of spacing and case
FOREIGN_BLOCK = re.compile(r"<!--\s*([\w.-]+):start\s*-->.*?<!--\s*\1:end\s*-->", re.DOTALL)
_BLOCK_START = re.compile(r"<!--\s*[\w.-]+:start\s*-->")


def foreign_blocks(text: str) -> list[str]:
    """Marked sections another writer keeps in README.md (``<!-- name:start -->`` ... ``<!-- name:end -->``,
    e.g. the Grok bots' ``grok-bots`` block): kept, in order, when the index is rebuilt."""
    return [m.group(0) for m in FOREIGN_BLOCK.finditer(text or "")]


def _md(text: str) -> str:
    """A file name safe inside a Markdown table cell and link text."""
    return re.sub(r"[|\[\]\r\n`]", "_", text)


def build_index(clone: Path) -> str:
    bots = clone / "bots"
    rows = []
    if bots.is_dir():
        for folder in sorted(p for p in bots.iterdir() if p.is_dir()):
            files = [p for p in folder.rglob("*") if p.is_file()]
            if not files:
                continue
            files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            newest = datetime.fromtimestamp(files[0].stat().st_mtime, UTC).strftime("%Y-%m-%d")
            kinds = sorted({p.relative_to(folder).parts[0] for p in files})
            recent = ", ".join(f"[{_md(p.name)}]({urllib.parse.quote(p.relative_to(clone).as_posix())})"
                               for p in files[:8])
            rows.append(f"| `{folder.name}` | {len(files)} | {newest} | {', '.join(kinds)} | {recent} |")
    return "\n".join([
        "# Bot Office shared work (private)",
        "",
        ("Every Bot-Office bot's work products: reports, research, plans, data summaries, experiment results and "
        "drafts. Code is not here: it lives in its project's repo. Generated by Bot-Office; do not edit this file "
        "by hand (it is rebuilt on every sync)."),
        "",
        ("**Before you redo work, search here.** On the Bot-Office VPS the clone is kept current at "
        "`~/printpilot-bot-work`: `bot-work find <words>` (or `grep -ril <words> ~/printpilot-bot-work/bots`)."),
        "**Save your work here** when you finish a task: `bot-work save <file-or-folder> --project <name>`.",
        "",
        ("Layout: `bots/<bot>/saved/<project>/` (saved by the bot), `bots/<bot>/work/` and `bots/<bot>/reports/` "
        "(mirrors of the bot's work folders on the VPS), `bots/_shared/`. A `*.pointer.md` or `_BULK-POINTER.md` "
        "stands in for a file or folder too big for git: it names the VPS path (and the Drive copy when the Drive "
        "mirror is on)."),
        "",
        "| Bot folder | Files | Last update (UTC) | Kinds | Newest files |",
        "|---|---|---|---|---|",
        *rows,
        "",
    ])


GITIGNORE = """# Bot-Office shared work: never commit these (the sync filters them too)
.env*
*.env
*.pem
*.key
*.sqlite*
*.db
*.log
*.jsonl
id_rsa*
id_ed25519*
__pycache__/
.venv/
venv*/
node_modules/
# sealed test data (1.1.15): never committed
[sS][eE][aA][lL].[mM][dD]
.[sS][eE][aA][lL][eE][dD]
*[sS][eE][aA][lL][eE][dD]*
*[hH][eE][lL][dD][oO][uU][tT]*
*[hH][eE][lL][dD]_[oO][uU][tT]*
*[hH][eE][lL][dD]-[oO][uU][tT]*
[tT][eE][sS][tT]_[cC][lL][eE][aA][nN]*
*[cC][hH][eE][cC][kK]*_[rR][oO][wW][sS]*
[mM][pP][gG]-[tT][iI]64-[cC][hH][eE][cC][kK]*/
[pP][eE][nN][dD][iI][nN][gG]_[pP][oO][oO][lL]*
*[hH][oO][lL][dD][oO][uU][tT]*[rR][oO][wW][sS]*
*[hH][oO][lL][dD]-[oO][uU][tT]*[rR][oO][wW][sS]*
*[uU][lL][lL][aA][hH]*
*[pP][aA][tT][eE][lL]*
*[bB][aA][gG][aA][sS][oO][lL]*
*[kK][aA][sS][cC][hH][eE][lL]*
*[xX][uU]2022*
*[bB][jJ][uU][tT]*
*[bB][rR][uU][dD][lL][eE][rR]*
[cC][oO][nN][tT][eE][xX][tT]_[oO][nN][lL][yY]_[bB][aA][rR][eE]_[pP][lL][aA][tT][eE]*
[hH][eE][lL][dD][oO][uU][tT]_*
*[dD][eE][fF][fF][lL][eE][yY]*
[nN][iI][sS][tT]_*
*_[nN][iI][sS][tT]*
*-[nN][iI][sS][tT]*
[nN][iI][sS][tT]-*
*[nN][iI][sS][tT].*
"""


SEAL_IGNORE_MARKER = "# sealed test data backstop (added by Bot-Office sync)"


def ensure_gitignore(clone: Path) -> None:
    """Write the .gitignore of a new clone; for an existing one append only the seal lines it lacks, under a marker
    comment (the user's own lines are never rewritten or removed)."""
    path = Path(clone) / ".gitignore"
    if not path.exists():
        path.write_text(GITIGNORE)
        return
    try:
        have = path.read_text()
    except OSError:
        return
    present = {line.strip() for line in have.splitlines()}
    block = GITIGNORE.split("# sealed test data (1.1.15): never committed\n", 1)[1]
    missing = [line for line in block.splitlines() if line.strip() and line.strip() not in present]
    if not missing:
        return
    head = "" if have.endswith("\n") or not have else "\n"
    marker = "" if SEAL_IGNORE_MARKER in present else SEAL_IGNORE_MARKER + "\n"
    with path.open("a") as f:
        f.write(head + marker + "\n".join(missing) + "\n")


# ---------------------------------------------------------------- drive

def drive_configured(remote: str = DRIVE_REMOTE) -> bool:
    rclone = shutil.which("rclone") or "/usr/bin/rclone"
    try:
        out = subprocess.run([rclone, "listremotes"], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return f"{remote}:" in out.stdout.split()


DRIVE_STATE = "shared-work-drive.json"
# 1.0.21: big originals behind pointer files (~470 on Dec 5) were scanned and copied one by one on every pass,
# which held the sync (and so every GitHub push) for hours. Now a file is copied only when its size or mtime
# changed since its last good copy, and the large-file step stops after DRIVE_LARGE_SECONDS; the rest waits
# for the next pass.
DRIVE_LARGE_STATE = "shared-work-drive-large.json"
DRIVE_LARGE_SECONDS = 600
DRIVE_LARGE_MIN_TIMEOUT = 900  # one big upload may get at least this long, even near the end of the budget


class LowDisk(Exception):
    """The Drive export stopped because the temp dir's disk is nearly full."""


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def _clean_stale_drive_tmp(notes: list[str]) -> None:
    """Remove bo-drive-* temp dirs a killed pass left behind (only our own, only old ones)."""
    base = Path(tempfile.gettempdir())
    for old in base.glob("bo-drive-*"):
        with contextlib.suppress(OSError):
            st = old.stat()
            if old.is_dir() and not old.is_symlink() and st.st_uid == os.getuid() \
                    and time.time() - st.st_mtime > DRIVE_STALE_TMP_SECONDS:
                shutil.rmtree(old, ignore_errors=True)
                notes.append(f"removed a stale Drive temp dir {old.name}" if not old.exists()
                             else f"could not remove a stale Drive temp dir {old.name}")


def _export_committed(clone: Path, since: str | None, dest: Path, flush=None, rev: str = "HEAD") -> int:
    """Write the HEAD version (committed, so scanned) of every file changed since *since* (all when None) into
    *dest*; never the working tree, which a later `bot-work save` may already have changed. 1.0.20: when *flush*
    is given, it is called (and must empty *dest*) each time about DRIVE_STAGE_BYTES are staged and at the end,
    so the temp dir never holds the whole repo; LowDisk is raised while the disk has under DRIVE_MIN_FREE_BYTES.
    *rev* pins the commit: the file list and every archive come from the same tree (a long export can outlive
    HEAD)."""
    if since and _git(clone, "cat-file", "-e", f"{since}^{{commit}}", check=False).returncode == 0:
        out = _git(clone, "diff", "-z", "--name-only", "--diff-filter=AMR", since, rev, check=False).stdout
    else:
        out = _git(clone, "ls-tree", "-r", "-z", "--name-only", rev, check=False).stdout
    paths = [p for p in out.split("\0") if p and p != ".gitignore"]
    staged = 0
    for i in range(0, len(paths), 100):  # bounded memory: at most 100 files of <= MAX_FILE_BYTES per archive
        if flush is not None and _free_bytes(dest) < DRIVE_MIN_FREE_BYTES:
            raise LowDisk
        chunk = paths[i:i + 100]
        archive = subprocess.run([GIT, "-C", str(clone), "archive", "--format=tar", rev, "--", *chunk],
                                 capture_output=True, timeout=CMD_TIMEOUT, check=True,
                                 env={**os.environ, "GIT_LITERAL_PATHSPECS": "1"})
        subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, capture_output=True,
                       timeout=CMD_TIMEOUT, check=True)
        staged += len(archive.stdout)
        if flush is not None and staged >= DRIVE_STAGE_BYTES:
            flush()
            staged = 0
    if flush is not None and staged:
        flush()
    return len(paths)


def _drive_mirror(clone: Path, large: list[tuple[Path, str]], notes: list[str], data_dir: Path | None = None,
                  head: str | None = None) -> str:
    """Copy what git committed (so gitleaks scanned it) to Drive, from HEAD (or the pinned commit *head*), only
    what changed since the last good copy; plus the big originals behind pointer files, each scanned with gitleaks
    first. Never deletes on Drive."""
    if not drive_configured():
        return "not_configured"
    rclone = shutil.which("rclone") or "/usr/bin/rclone"
    gitleaks = _gitleaks()
    target = f"{DRIVE_REMOTE}:{DRIVE_FOLDER}"
    state_file = Path(data_dir) / DRIVE_STATE if data_dir else None
    since = _read_json(state_file, {}).get("sha") if state_file else None
    if head is None:
        head = _git(clone, "rev-parse", "-q", "--verify", "HEAD", check=False).stdout.strip()
    _clean_stale_drive_tmp(notes)
    state = "ok"
    if head and head != since:
        with tempfile.TemporaryDirectory(prefix="bo-drive-") as tmp:
            def flush() -> None:  # copy what is staged up to Drive, then empty the temp dir
                try:
                    run = subprocess.run([rclone, "copy", tmp, target], capture_output=True, text=True,
                                         timeout=DRIVE_FLUSH_TIMEOUT, check=False)
                except (subprocess.TimeoutExpired, OSError) as exc:
                    raise RuntimeError(f"rclone did not finish: {type(exc).__name__}") from exc
                if run.returncode != 0:
                    last = (run.stderr or "").strip().splitlines()[-1:] or [""]
                    raise RuntimeError(f"rclone exit {run.returncode}: {last[0][:160]}".rstrip(": "))
                for child in Path(tmp).iterdir():
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
            try:
                _export_committed(clone, since, Path(tmp), flush, rev=head)
                exported = True
            except LowDisk:
                notes.append("drive export paused: under 3 GiB free on the temp disk (retried next pass)")
                exported = False
            except RuntimeError as exc:
                notes.append(f"drive copy failed ({exc})")
                exported = False
            except (subprocess.SubprocessError, OSError):
                notes.append("drive export of committed files failed")
                exported = False
        if not exported:
            state = "failed"  # the recorded sha stays: the next pass exports the same range again
        elif state_file:
            _write_json(state_file, {"sha": head, "at": _now()})
    large_file = Path(data_dir) / DRIVE_LARGE_STATE if data_dir else None
    saved = _read_json(large_file, {}) if large_file else {}
    if not isinstance(saved, dict):
        saved = {}
    copied = saved.get("copied") if isinstance(saved.get("copied"), dict) else {}
    flagged = saved.get("flagged") if isinstance(saved.get("flagged"), dict) else {}

    def save() -> None:  # after every change, so a killed pass keeps its progress
        if large_file:
            with contextlib.suppress(OSError):
                _write_json(large_file, {"copied": copied, "flagged": flagged})

    deadline = time.monotonic() + DRIVE_LARGE_SECONDS
    todo = []
    sealed_n = 0
    for src, rel in large:
        if sealed(src):  # defence in depth: the copier never queues these
            sealed_n += 1
            continue
        sig, size = _sig(src)
        if not sig or size > DRIVE_MAX_LARGE_BYTES or copied.get(rel) == sig:
            continue  # gone, too big, or unchanged since its last good copy
        if flagged.get(rel) == sig:  # the scan flagged this exact file before: never uploaded, not rescanned
            notes.append(f"large file not copied to Drive (secret scan flagged): {rel}")
            continue
        todo.append((src, rel, sig))
    if sealed_n:
        notes.append(f"{sealed_n} sealed files skipped")
    for i, (src, rel, sig) in enumerate(todo):
        left = deadline - time.monotonic()
        if left <= 0:
            notes.append(f"drive: {len(todo) - i} large files left for the next pass (time budget)")
            break
        if gitleaks is None:
            notes.append(f"large file not copied to Drive (secret scan unavailable): {rel}")
            continue
        try:
            scan = subprocess.run([gitleaks, "dir", "--redact", "--no-banner", "-l", "error", str(src)],
                                  capture_output=True, text=True, timeout=CMD_TIMEOUT, check=False).returncode
        except (subprocess.TimeoutExpired, OSError):
            scan = -1
        if scan != 0:
            notes.append(f"large file not copied to Drive (secret scan {'flagged' if scan == 1 else 'failed'}): {rel}")
            if scan == 1:
                flagged[rel] = sig
                save()
            continue
        # No --update: the state file decides what changed, and --update would skip (yet report success for) a
        # changed file whose mtime is older than Drive's copy. A slow upload may outlast the budget by at most
        # the larger of what is left and DRIVE_LARGE_MIN_TIMEOUT.
        try:
            ok = subprocess.run([rclone, "copyto", str(src), f"{target}/{rel}"], capture_output=True, text=True,
                                timeout=max(left, DRIVE_LARGE_MIN_TIMEOUT), check=False).returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            ok = False
        if not ok:
            state = "failed"
            notes.append(f"drive copy of a large file failed: {rel}")
            continue
        copied[rel] = sig
        flagged.pop(rel, None)
        save()
    return state


def _start_drive(clone: Path, large: list[tuple[Path, str]], data_dir: Path, head: str, result: Result,
                 *, inline: bool = False) -> None:
    """1.0.20.2: start the Drive copy of commit *head* in its own thread (or run it here when *inline*), unless one
    is still running (then a note, nothing started). *result.drive* gets the last finished Drive outcome, or
    "running" when none finished yet; the copy itself records its outcome in DRIVE_STATUS_FILE."""
    global _drive_thread
    with _drive_lock:
        if _drive_busy.is_set():
            old = _drive_thread
            if old is not None and old.ident is not None and not old.is_alive():
                # the thread is gone but its flag stayed (it never got to its finally): start a new copy
                log.warning("shared work: the previous Drive copy's thread ended without clearing its flag")
                _drive_busy.clear()
            else:
                current = drive_run(data_dir)
                stuck = bool(current.get("stuck"))
                result.notes.append("drive: previous copy still running" + (
                    f" (stuck: over {DRIVE_MAX_RUN_SECONDS // 3600} h)" if stuck else ""))
                result.drive = "failed" if stuck else (current.get("last") or "running")
                return
        _drive_busy.set()
    try:
        previous = drive_run(data_dir)
        result.drive = previous.get("last") or "running"
        args = (Path(clone), list(large), Path(data_dir), head)
        if inline:
            _drive_thread = None
            _run_drive(*args)
            result.drive = drive_run(data_dir).get("last") or result.drive
            return
        thread = threading.Thread(target=_run_drive, args=args, name="botoffice-shared-work-drive", daemon=True)
        _drive_thread = thread
        thread.start()
    except BaseException:
        _drive_busy.clear()
        raise


def _run_drive(clone: Path, large: list[tuple[Path, str]], data_dir: Path, head: str) -> None:
    """The Drive step's thread body (``_drive_busy`` is set by the starter and cleared here). Never raises."""
    path = data_dir / DRIVE_STATUS_FILE
    lock_file = None
    try:
        lock_file = open(data_dir / ".shared-work-drive.lock", "w")  # noqa: SIM115 - held for the whole copy
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log.info("shared work: a Drive copy of another process is running; this one skipped")
            return
        before = _read_json(path, {})
        before = before if isinstance(before, dict) else {}
        started = time.time()
        base = {k: before[k] for k in ("last", "finished", "finished_epoch") if k in before}
        with contextlib.suppress(OSError):
            _write_json(path, {**base, "state": "running", "started": _now(), "started_epoch": started, "sha": head,
                               "pid": os.getpid()})
        notes: list[str] = []
        try:
            outcome = _drive_mirror(clone, large, notes, data_dir, head=head or "")
        except Exception as exc:
            log.exception("shared work Drive copy failed")
            outcome = "failed"
            notes.append(f"drive copy failed ({type(exc).__name__})")
        record = {"state": outcome, "last": outcome,
                  "started": datetime.fromtimestamp(started, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "finished": _now(), "finished_epoch": time.time(), "seconds": round(time.time() - started, 1),
                  "sha": head, "notes": notes[-20:]}
        with contextlib.suppress(OSError):
            _write_json(path, record)
        with contextlib.suppress(OSError):
            (data_dir / "logs").mkdir(exist_ok=True)
            with (data_dir / "logs" / "shared-work.log").open("a") as handle:
                handle.write(json.dumps({"drive_copy": record}, sort_keys=True) + "\n")
    except Exception:
        log.exception("shared work Drive copy failed")
    finally:
        if lock_file:
            lock_file.close()
        _drive_busy.clear()


def drive_busy() -> bool:
    return _drive_busy.is_set()


def wait_for_drive(timeout: float | None = None) -> bool:
    """Wait for the background Drive copy (tests, the operator CLI). True when none is running afterwards."""
    thread = _drive_thread
    if thread is not None:
        thread.join(timeout)
    return not _drive_busy.is_set()


def _sig(src: Path) -> tuple[str, int]:
    """(signature, size) of a big file: its path, size, mtime and ctime (ctime cannot be set back by touch);
    ("", 0) if it is gone."""
    try:
        st = src.stat()
    except OSError:
        return "", 0
    return f"{src}|{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}", st.st_size


# ---------------------------------------------------------------- sync

def ensure_clone(clone: Path, repo: str = REPO) -> None:
    """Clone the repo (or start an empty one tracking it) at *clone* if it is not there yet."""
    if (clone / ".git").exists():
        return
    clone.parent.mkdir(parents=True, exist_ok=True)
    url = f"https://github.com/{repo}.git"
    run = subprocess.run([GIT, "clone", "-q", url, str(clone)], capture_output=True, text=True, timeout=CMD_TIMEOUT,
                         check=False)
    if run.returncode != 0:
        raise RuntimeError("clone failed")
    if not _git(clone, "rev-parse", "-q", "--verify", "HEAD", check=False).stdout.strip():
        _git(clone, "checkout", "-q", "-B", BRANCH)


def sync(clone: Path, data_dir: Path, sources: list[tuple[Path, str]] | None = None, *, push: bool = True,
         check_private=None, drive: bool = True, repo: str | None = None, drive_inline: bool = False) -> Result:
    """One sync pass (see the module docstring). Never raises; the outcome is in the status file. 1.0.20.2: the
    Drive step is started in its own thread and not waited for (*drive_inline*: run it in this call)."""
    clone, data_dir = Path(clone), Path(data_dir)
    result = Result()
    if not _lock.acquire(blocking=False):
        result.state, result.detail = "failed", "another sync is running"
        return result
    _busy.set()
    started = time.time()
    lock_file = None
    record_it = True
    repo = REPO if repo is None else repo
    try:
        lock_file = open(data_dir / ".shared-work.lock", "w")  # noqa: SIM115 - held for the whole pass
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            result.state, result.detail, record_it = "failed", "another sync process is running", False
            return result
        with contextlib.suppress(OSError):
            (data_dir / PENDING_FILE).unlink()
        _sync(clone, data_dir, sources if sources is not None else default_sources(), push,
              check_private or (lambda: repo_is_private(repo)), drive, result, repo, drive_inline)
    except Exception as exc:  # recorded, never raised into the scheduler
        log.exception("shared work sync failed")
        result.state, result.detail = "failed", type(exc).__name__
    finally:
        if lock_file:
            lock_file.close()
        _busy.clear()
        _lock.release()
    if record_it:
        record = {"state": result.state, "finished": _now(), "finished_epoch": time.time(),
                  "seconds": round(time.time() - started, 1), "copied": result.copied, "pointers": result.pointers,
                  "quarantined": result.quarantined, "commits": result.commits, "pushed": result.pushed,
                  "drive": result.drive, "detail": result.detail, "notes": result.notes[-20:], "repo": repo}
        with contextlib.suppress(OSError):
            _write_json(data_dir / STATUS_FILE, record)
        with contextlib.suppress(OSError):
            (data_dir / "logs").mkdir(exist_ok=True)
            with (data_dir / "logs" / "shared-work.log").open("a") as handle:
                handle.write(json.dumps(record, sort_keys=True) + "\n")
    return result


def _sync(clone: Path, data_dir: Path, sources, push: bool, check_private, drive: bool, result: Result,
          repo: str, drive_inline: bool = False) -> None:
    if not (clone / ".git").exists():
        result.state, result.detail = "failed", "clone missing"
        return
    if push and not _origin_matches(clone, repo):
        result.state, result.detail = "failed", "the clone's origin is not the configured work repo: nothing pushed"
        return
    if push and check_private() is not True:
        result.state, result.detail = "not_private", "the work repo is not verified private: nothing copied or pushed"
        return
    gitleaks = _gitleaks()
    if gitleaks is None:
        result.state, result.detail = "failed", "gitleaks not found: nothing committed"
        return
    lock = clone / ".git" / "index.lock"
    if lock.exists():  # we hold the sync lock, so no git command of ours is running: a crash leftover
        with contextlib.suppress(OSError):
            lock.unlink()
            result.notes.append("removed a stale .git/index.lock")
    _git(clone, "reset", "-q", check=False)  # nothing half-staged from an interrupted pass
    if push:
        if _git(clone, "fetch", "-q", "origin", check=False, timeout=600).returncode != 0:
            result.state, result.detail = "failed", "fetch from GitHub failed"
            return
        remote = _remote_head(clone)
        if remote:
            merged = _git(clone, "merge", "-q", "--ff-only", remote, check=False)
            if merged.returncode != 0 and not _rebase_onto(clone, remote, result):
                result.state, result.detail = "failed", "the clone has diverged from GitHub (not forced; needs a look)"
                if result.notes:
                    result.detail += f" ({result.notes[-1]})"
                return
    quarantine = _read_json(data_dir / QUARANTINE_FILE, {})
    copier = _Copier(clone, quarantine)
    mirror_sources(copier, sources)
    ensure_gitignore(clone)
    result.copied, result.pointers = copier.copied, copier.pointers
    if copier.sealed:
        result.notes.append(f"{copier.sealed} sealed files skipped")
    # the work first, then the index (built after quarantine, so it lists only what is really in the repo)
    for phase in ("work", "index"):
        if phase == "index":
            index = clone / "README.md"
            text = build_index(clone)
            current = index.read_text() if index.exists() else None
            kept = foreign_blocks(current or "")
            if len(_BLOCK_START.findall(current or "")) > len(kept):
                result.notes.append("README.md has an unterminated marked block: not kept")
            if kept:
                text = text.rstrip("\n") + "\n\n" + "\n\n".join(kept) + "\n"
            if current == text:
                break
            index.write_text(text)
        for batch in _batches(_changed(clone)):
            for i in range(0, len(batch), 500):
                _git(clone, "add", "-A", "--", *batch[i:i + 500])
            findings = _scan_staged(clone, gitleaks)
            if findings is None:
                _git(clone, "reset", "-q", check=False)
                _write_json(data_dir / QUARANTINE_FILE, quarantine)
                result.state, result.detail = "failed", "gitleaks scan failed: nothing committed"
                return
            for rel in sorted({f["file"] for f in findings}):
                rule = ", ".join(sorted({f["rule"] for f in findings if f["file"] == rel}))
                path = clone / rel
                _git(clone, "rm", "-q", "--cached", "--ignore-unmatch", "--", rel, check=False)
                src_stat = None
                with contextlib.suppress(OSError):
                    src_stat = path.stat()
                    path.unlink()
                quarantine[rel] = {"rule": rule, "at": _now(),
                                   "size": src_stat.st_size if src_stat else None,
                                   "mtime": int(src_stat.st_mtime) if src_stat else None}
                result.quarantined += 1
                result.notes.append(f"quarantined {rel} (gitleaks rule {rule})")
            _write_json(data_dir / QUARANTINE_FILE, quarantine)
            if findings and _scan_staged(clone, gitleaks) != []:
                _git(clone, "reset", "-q", check=False)
                result.state, result.detail = "failed", "gitleaks still flags staged files (or failed): nothing committed"
                return
            if not _git(clone, "diff", "--cached", "--quiet", check=False).returncode:
                continue
            _git(clone, "commit", "-q", "--no-verify", "-m", f"Bot Office work sync {_now()} ({len(batch)} paths)")
            result.commits += 1
            _write_json(data_dir / QUARANTINE_FILE, quarantine)
            if push and not _push(clone, gitleaks, result):
                return
    _write_json(data_dir / QUARANTINE_FILE, quarantine)
    if push and not _push(clone, gitleaks, result):  # commits left from an earlier pass that could not push
        return
    if drive:  # 1.0.20.2: in the background, pinned to the commit the GitHub part ended on
        head = _git(clone, "rev-parse", "-q", "--verify", "HEAD", check=False).stdout.strip()
        _start_drive(clone, copier.large, data_dir, head, result, inline=drive_inline)


def _push(clone: Path, gitleaks: str, result: Result) -> bool:
    """Scan the commits GitHub does not have yet, then a plain push (never forced). False = stop the pass."""
    if not _git(clone, "rev-parse", "-q", "--verify", "HEAD", check=False).stdout.strip():
        return True
    base = _remote_head(clone)
    ahead = _git(clone, "rev-list", "--count", f"{base}..HEAD" if base else "HEAD", check=False).stdout.strip()
    if not ahead or ahead == "0":
        return True
    if not _scan_outgoing(clone, gitleaks, base):
        result.state, result.detail = "failed", "gitleaks flags outgoing commits: not pushed"
        return False
    pushed = _git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}", check=False, timeout=3600)
    if pushed.returncode != 0:
        result.state, result.detail = "failed", "push failed (never forced)"
        return False
    result.pushed = True
    return True


def drive_status() -> str:
    return "ok" if drive_configured() else "not_configured"


# ---------------------------------------------------------------- find (bot-work find)

def find(clone: Path, words: list[str], limit: int = 40) -> list[str]:
    """Repo-relative paths under bots/ whose path or text contains every word (case-insensitive), newest first.
    Uses git grep (tracked and not-yet-synced files)."""
    words = [w.lower() for w in words if w.strip()]
    clone = Path(clone)
    if not words or not (clone / "bots").is_dir():
        return []
    listed = _git(clone, "ls-files", "--cached", "--others", "--exclude-standard", "--", "bots", check=False)
    in_text = {word: set(_git(clone, "grep", "-l", "-I", "-i", "-F", "--untracked", "-e", word, "--", "bots",
                              check=False, timeout=300).stdout.splitlines()) for word in words}
    found = {rel for rel in listed.stdout.splitlines()
             if all(w in rel.lower() or rel in in_text[w] for w in words)}
    dated = []
    for rel in found:
        with contextlib.suppress(OSError):
            dated.append(((clone / rel).stat().st_mtime, rel))
    dated.sort(reverse=True)
    return [rel for _, rel in dated[:limit]]


def main(argv: list[str] | None = None) -> int:
    """Operator CLI: python -m botoffice.shared_work sync|status|index [--no-push] [--no-drive]."""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m botoffice.shared_work")
    parser.add_argument("command", choices=["sync", "status", "drive-status"])
    parser.add_argument("--clone", default=os.environ.get("BOT_OFFICE_WORK_DIR") or str(Path.home() / "printpilot-bot-work"))
    parser.add_argument("--data-dir", default=os.environ.get("BOT_OFFICE_DATA_DIR") or
                        str(Path(__file__).resolve().parents[2] / "data"))
    parser.add_argument("--no-push", action="store_true")
    parser.add_argument("--no-drive", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "status":
        print(json.dumps(status(Path(args.data_dir)), indent=1))
        return 0
    if args.command == "drive-status":
        print(drive_status())
        return 0
    if not REPO:
        print("set BOT_OFFICE_WORK_REPO=owner/name first")
        return 2
    ensure_clone(Path(args.clone))
    out = sync(Path(args.clone), Path(args.data_dir), push=not args.no_push, drive=not args.no_drive,
               drive_inline=True)  # a CLI process would exit before a background copy finished
    print(json.dumps({k: v for k, v in out.__dict__.items()}, indent=1))
    return 0 if out.state == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())

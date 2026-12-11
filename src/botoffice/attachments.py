"""Private, per-bot image attachment storage."""
from __future__ import annotations

import os
import re
import hashlib
import shutil
import stat
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from . import isolation
from .outgoing_images import SIDECAR

MAX_BYTES = 10 * 1024 * 1024
MAX_COUNT = 10000  # 1.1.17: bulk uploads; the disk guard (min_free_bytes) is the real limit
MAX_OUTGOING = 6
MAX_SIDECAR_BYTES = 64 * 1024
MAX_CANDIDATES = 32
SNIFF_BYTES = 32
INDEX_FILE = "INDEX.md"
MAX_TOTAL = 4 * 1024 * 1024 * 1024
GLOBAL_MAX_TOTAL = 16 * 1024 * 1024 * 1024  # 1.1.17: raised with the disk guard
UNREFERENCED_TTL = 24 * 60 * 60
# 1.2.3: an upload is streamed to ".upload-<32 hex>.part" in the bot's folder, then renamed to its id. The name never
# matches an id; a partial left by a crash is removed by the prune once it is a day old (a live one is written to at
# least every UPLOAD_FLUSH_SECONDS, so its mtime stays fresh).
PARTIAL_RE = re.compile(r"\.upload-[0-9a-f]{32}\.part\Z")
PARTIAL_TTL = 24 * 60 * 60
# 1.2.3: a quota check and the store it allows are one step. Uploads now hold only their own bot's lock, and a bot's
# outgoing files are stored with no lock at all, so the per-bot and global quota checks share this one.
_QUOTA = threading.Lock()
ID_RE = re.compile(r"\d{4}-\d{2}-\d{2}-[0-9a-f]{32}\.(?:png|jpg|gif|webp)\Z")
EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}

# 0.11.13: files of any type. They are stored apart from the images, in data/bots/<id>/uploads/, under a
# unique, sanitized name: <date>-<32 hex>-<name>. Never executable, never extracted, never served inline.
UPLOADS_DIR = "uploads"
FILE_ID_RE = re.compile(r"\d{4}-\d{2}-\d{2}-[0-9a-f]{32}-[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
DEFAULT_MAX_FILE_MB = 50
FILE_MAX_COUNT = 10000  # 1.1.17: bulk uploads; the disk guard is the real limit
FILE_MAX_TOTAL = 20 * 1024 * 1024 * 1024

# 0.12.4: how a stored file is served. Chosen from the stored extension only, never from what the bytes claim:
# a PDF and plain text may be previewed; everything else (xml, scripts as pages, archives...) is a download.
# 0.12.7: HTML and SVG are shown too, but only inside a sandboxed frame (no allow-same-origin) and with a CSP
# ``sandbox`` header on the response itself; the chat page frames them, nothing else ever renders them.
TEXT_EXTENSIONS = frozenset(
    "txt md markdown csv tsv json jsonl log yaml yml toml ini cfg conf env diff patch py js ts sh sql rst tex".split())


# Response CSP of a stored HTML / SVG file: no allow-same-origin and no allow-scripts in ``sandbox`` (an opaque
# origin that may not run script), nothing fetched from anywhere but data: and inline style.
VIEW_CSP = "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:; form-action 'none'"
# 0.12.10: the opt-in "run scripts" view adds allow-scripts and inline script only: still an opaque origin (never
# allow-same-origin), no network (connect-src 'none'), no forms, popups or top navigation.
VIEW_CSP_SCRIPTS = ("sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; connect-src 'none'; img-src data:; "
                    "style-src 'unsafe-inline'; font-src data:; form-action 'none'; base-uri 'none'")


def serve_type(name: str) -> tuple[str, str | None]:
    """(Content-Type, preview kind) for a stored file id: ``pdf``, ``text``, ``html`` or ``svg`` may be shown
    inline (the last two only sandboxed), ``None`` never."""
    label = display_name(name)
    ext = label.rpartition(".")[2].lower() if "." in label else ""
    if ext == "pdf":
        return "application/pdf", "pdf"
    if ext in TEXT_EXTENSIONS:
        return "text/plain; charset=utf-8", "text"
    if ext in ("html", "htm"):
        return "text/html; charset=utf-8", "html"
    if ext == "svg":
        return "image/svg+xml", "svg"
    return "application/octet-stream", None


def max_file_bytes() -> int:
    """Per-file upload limit: BOT_OFFICE_MAX_UPLOAD_MB (default 50)."""
    try:
        mb = float(os.environ.get("BOT_OFFICE_MAX_UPLOAD_MB", DEFAULT_MAX_FILE_MB))
    except ValueError:
        mb = DEFAULT_MAX_FILE_MB
    return int(max(mb, 0.001) * 1024 * 1024)


DEFAULT_MAX_ATTACHMENTS = 200
DEFAULT_MIN_FREE_GB = 3.0
JUNK_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})


def max_attachments() -> int:
    """1.1.17: attachments per owner message: BOT_OFFICE_MAX_ATTACHMENTS (default 200)."""
    try:
        count = int(os.environ.get("BOT_OFFICE_MAX_ATTACHMENTS", DEFAULT_MAX_ATTACHMENTS))
    except ValueError:
        count = DEFAULT_MAX_ATTACHMENTS
    return max(count, 1)


def min_free_bytes() -> int:
    """1.1.17: an upload is refused when free space on the data volume would drop below this
    (BOT_OFFICE_MIN_FREE_GB, default 3)."""
    try:
        gb = float(os.environ.get("BOT_OFFICE_MIN_FREE_GB", DEFAULT_MIN_FREE_GB))
    except ValueError:
        gb = DEFAULT_MIN_FREE_GB
    return int(max(gb, 0.0) * 1024 * 1024 * 1024)


class DiskFull(OverflowError):
    """1.1.17: the data volume is too full to store this (a subclass of OverflowError: callers that already
    refuse a quota stay correct; the owner route answers 507 with this message)."""


DISK_FULL_TEXT = "server disk is nearly full: this upload was not stored"


def disk_too_full(data_dir: Path, incoming: int) -> bool:
    """True if storing *incoming* more bytes would leave less than the free-space floor on the data volume."""
    try:
        free = shutil.disk_usage(data_dir).free
    except OSError:
        return False  # cannot tell: the store itself fails clearly if the disk is really full
    return free - incoming < min_free_bytes()


# 1.1.17: concurrent uploads each pass a plain check against the same free space. An upload in flight reserves
# its size here (under a lock) so the next check sees it; released when the upload ends, stored or not.
_reserve_lock = threading.Lock()
_reserved = 0


def reserve_disk(data_dir: Path, nbytes: int) -> bool:
    """Reserve *nbytes* of the free space for an upload in flight; False (nothing reserved) if it would not fit."""
    global _reserved
    with _reserve_lock:
        if disk_too_full(data_dir, nbytes + _reserved):
            return False
        _reserved += max(nbytes, 0)
        return True


def release_disk(nbytes: int) -> None:
    global _reserved
    with _reserve_lock:
        _reserved = max(_reserved - max(nbytes, 0), 0)


def _guard_disk(data_dir: Path, nbytes: int) -> None:
    """1.1.17: every store goes through this (owner uploads and bot-written attachments alike)."""
    if disk_too_full(data_dir, nbytes):
        raise DiskFull(DISK_FULL_TEXT)


def is_junk(name: str) -> bool:
    return re.split(r"[\\/]", name)[-1].lower() in JUNK_NAMES


def safe_relpath(directory: str, raw_name: str) -> str:
    """1.1.17: a file name that keeps its folder, for the stored id (which has no slash): each part is reduced to
    plain characters (``.`` and ``..`` parts vanish, so no traversal) and joined with ``__``. Kept to 100
    characters, from the end, so the file's own name survives a deep path. When the cleaning changed a folder
    name (``a b`` and ``a_b`` would collide) or the path was cut, a short hash of the real folder is put in
    front, so two different folders never show the same name."""
    parts, lossy = [], False
    raw_parts = [p for p in re.split(r"[\\/]", directory.replace("\x00", "")) if p not in ("", ".", "..")]
    for part in raw_parts:
        clean = re.sub(r"[^A-Za-z0-9._-]+", "_", part).strip("._-")
        if clean != part or "__" in part:
            lossy = True
        if clean:
            parts.append(clean)
    leaf = safe_name(raw_name)
    if "__" in leaf:
        lossy = True  # a "__" in the file name could mimic a folder split
    if not parts:
        return leaf
    joined = "__".join([*parts, leaf])
    if len(joined) > 100:
        lossy = True
    if lossy:
        tag = hashlib.sha1("/".join(raw_parts).encode("utf-8", "replace")).hexdigest()[:6]
        joined = joined[-93:].lstrip("._-") or leaf
        return f"{tag}-{joined}"[:100]
    return joined


def manifest_text(items: list[tuple[str, int, str]]) -> str:
    """1.1.17: one line per attached file: name, size in bytes, absolute path (written with safefs by the caller)."""
    lines = [f"{name}\t{size}\t{where}" for name, size, where in items]
    return "# name<TAB>size in bytes<TAB>absolute path\n" + "\n".join(lines) + "\n"


def stored_limit(name: str) -> int:
    """The largest stored file that is still read. The upload limit applies when a file arrives; lowering it
    later must not make files already sent unreadable, so reads allow the larger of it and the default."""
    return max(max_file_bytes(), DEFAULT_MAX_FILE_MB * 1024 * 1024) if is_file_id(name) else MAX_BYTES


def safe_name(raw: str) -> str:
    """A file name that is safe on disk: no directory part, no path tricks, plain characters only."""
    name = re.split(r"[\\/]", raw.replace("\x00", ""))[-1]
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    if not name:
        return "file"
    if len(name) > 100:
        stem, dot, ext = name.rpartition(".")
        ext = ext[:12] if dot else ""
        name = (stem[: 99 - len(ext)] + "." + ext) if ext else name[:100]
        name = name[:100].strip("._-") or "file"
    return name


def display_name(name: str) -> str:
    """The file's own (sanitized) name inside a file id; an image id is returned as is."""
    return name[len("0000-00-00-") + 33:] if is_file_id(name) else name


def is_file_id(name: str) -> bool:
    return bool(FILE_ID_RE.fullmatch(name))


def is_valid_id(name: str) -> bool:
    return bool(ID_RE.fullmatch(name) or FILE_ID_RE.fullmatch(name))


def uploads_directory(data_dir: Path, bot_id, create: bool = False) -> Path:
    root = data_dir / "bots"
    workspace = root / str(bot_id)
    path = workspace / UPLOADS_DIR
    for part in (root, workspace, path):
        if create:
            part.mkdir(mode=isolation.dir_mode(), parents=True, exist_ok=True)
        try:
            info = part.lstat()
        except FileNotFoundError:
            if create:
                raise
            break
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("invalid upload directory")
    return path


def folder_for(data_dir: Path, bot_id, name: str, create: bool = False) -> Path:
    """The directory holding the stored image or file called *name*."""
    return uploads_directory(data_dir, bot_id, create) if is_file_id(name) else directory(data_dir, bot_id, create)


def save_file(data_dir: Path, bot_id, data: bytes, raw_name: str,
              referenced: dict[str, set[str]] | None = None) -> str:
    """Store an uploaded file of any type as uploads/<date>-<uuid>-<safe name>, mode 0400, never overwriting."""
    if len(data) > max_file_bytes():
        raise ValueError("file too large")
    _guard_disk(data_dir, len(data))  # 1.1.17: every caller, bot replies included
    prune_if_due(data_dir, referenced)
    with _QUOTA:
        return _store_file(data_dir, bot_id, data, raw_name)


def _store_file(data_dir: Path, bot_id, data: bytes, raw_name: str) -> str:
    path = uploads_directory(data_dir, bot_id, create=True)
    entries = [p for p in path.iterdir() if FILE_ID_RE.fullmatch(p.name)]
    if len(entries) >= FILE_MAX_COUNT or sum(p.lstat().st_size for p in entries) + len(data) > FILE_MAX_TOTAL:
        raise OverflowError(
            f"This bot's file storage is full ({FILE_MAX_COUNT} files or {FILE_MAX_TOTAL // (1024 * 1024)} MiB). "
            "Files sent in a message are kept; remove unsent uploads or ask for old files to be deleted."
        )
    name = f"{datetime.now(UTC):%Y-%m-%d}-{uuid4().hex}-{safe_name(raw_name)}"
    fd = os.open(path / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), 0o440 if isolation.active() else 0o400)  # readable, never executable
    except BaseException:
        (path / name).unlink(missing_ok=True)
        raise
    return name
IMAGE_SIGNATURES: tuple[tuple[str, bytes, int], ...] = (
    ("image/png", b"\x89PNG\r\n\x1a\n", 0),
    ("image/jpeg", b"\xff\xd8\xff", 0),
    ("image/gif", b"GIF87a", 0),
    ("image/gif", b"GIF89a", 0),
    ("image/webp", b"WEBP", 8),
)


def sniff_image(data: bytes) -> str | None:
    for mime, magic, offset in IMAGE_SIGNATURES:
        if data[offset : offset + len(magic)] == magic:
            if mime == "image/webp" and not data.startswith(b"RIFF"):
                continue
            return mime
    return None


# A destination may contain a single level of parentheses, or be enclosed in angle brackets.
IMAGE_MARKDOWN = re.compile(
    r'!\[([^\]\n]*)\]\(\s*(<[^>\n]+>|(?:[^\s()\\]|\\.|\([^()\n]*\))+)'
    r'(?:\s+"[^"\n]*")?\s*\)'
)


def _read_local(path: str, roots: list[Path], limit: int = MAX_BYTES, *,
                sniff: bool = False, truncate: bool = False) -> tuple[Path, bytes]:
    """Read a regular file beneath a trusted root without following any symlinks.

    ``sniff`` rejects a non-image after its first bytes, before the rest is read;
    ``truncate`` reads at most ``limit`` bytes of a larger file instead of refusing it."""
    if not path or urlsplit(path).scheme or path.startswith("//") or "\x00" in path:
        raise ValueError("not a local path")
    candidate = Path(os.path.abspath(roots[0] / path))
    for root in roots:
        root = root.resolve()
        try:
            parts = candidate.relative_to(root).parts
        except ValueError:
            continue
        if not parts or parts[-1] == INDEX_FILE:
            raise ValueError("invalid image path")
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts[:-1]:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            image_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(image_fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size:
                    raise ValueError("invalid image file")
                if info.st_size > limit and not truncate:
                    raise ValueError("invalid image file")
                head = stream.read(SNIFF_BYTES)
                if sniff and not sniff_image(head):
                    raise ValueError("not an image")
                data = head + stream.read(max(limit - len(head), 0) + (0 if truncate else 1))
                if not data or (len(data) > limit and not truncate):
                    raise ValueError("invalid image size")
                return candidate, data
        finally:
            os.close(fd)
    raise ValueError("image outside allowed roots")


def _is_remote(path: str) -> bool:
    return bool(urlsplit(path).scheme) or path.startswith("//")


def _inside(path: Path, roots: list[Path]) -> bool:
    return any(root == path or root in path.parents for root in roots)


# 0.12.7: a sidecar file may come from anywhere the service can read, except this hard denylist. The check runs on
# the lexical path (``..`` resolved) and on the real path (every symlink followed), and once more on the opened
# descriptor, so neither a link nor a ``../`` nor a swap after the check reaches a protected file.
DENY_HOME_DIRS = (".ssh", ".gnupg", ".aws", ".kube", ".docker", ".claude", ".codex", ".cursor", ".gemini", ".opencode",
                  ".config/rclone", ".config/gcloud", ".config/gh", ".config/opencode", ".config/Antigravity",
                  ".config/Cursor", ".local/share/opencode", ".local/share/keyrings")
DENY_HOME_FILES = (".claude.json", ".netrc", ".git-credentials", ".npmrc", ".pypirc", ".pgpass", ".bash_history")
DENY_SYSTEM = ("/workspace/secure", "/proc", "/sys", "/dev", "/etc/shadow", "/etc/gshadow", "/etc/ssh", "/etc/sudoers",
               "/etc/sudoers.d", "/root")
DENY_PARTS = frozenset((".ssh", ".gnupg", ".aws", ".kube"))
DENY_NAMES = frozenset((
    ".netrc", ".git-credentials", ".pgpass", ".pypirc", "rclone.conf", "credentials", "credentials.json",
    "auth.json", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "token"))
DENY_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".env")


class Denied(ValueError):
    """The path is on the hard denylist (an attachment from there is refused, whatever the bot says)."""


def _is_under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def denylist(data_dir: Path, private_dir: Path | None = None, home: Path | None = None) -> tuple[list[Path], list[Path]]:
    """(protected directories, protected files) for this install. Every entry is also kept in resolved form."""
    home = home or Path.home()
    dirs = [data_dir, *([private_dir] if private_dir else []), *(home / d for d in DENY_HOME_DIRS),
            *(Path(d) for d in DENY_SYSTEM)]
    files = [home / f for f in DENY_HOME_FILES]
    for base in (data_dir, private_dir):
        if base:
            files += [base / "token", base / "agentdesk.sqlite3"]
    both = lambda items: list(dict.fromkeys([*items, *(i.resolve() for i in items)]))  # noqa: E731
    return both(dirs), both(files)


def _name_denied(path: Path) -> bool:
    name = path.name.lower()
    return (name in DENY_NAMES or name.startswith(".env") or name.endswith(DENY_SUFFIXES)
            or any(part in DENY_PARTS for part in path.parts))


def is_denied(path: Path, dirs: list[Path], files: list[Path]) -> bool:
    return (any(_is_under(path, d) for d in dirs) or path in files or _name_denied(path))


def _read_outside(path: str, workspace: Path, limit: int, dirs: list[Path], files: list[Path],
                  own: list[Path]) -> tuple[Path, bytes]:
    """Read a regular file from anywhere that is not denylisted. Symlinks are resolved first and the denylist is
    applied to the lexical path and to the real one; the final open refuses a symlink and rechecks the real path of the
    descriptor, and refuses a file with several hard links. *own* (the job workspace and the bot's folders) are the
    places a link may start from: only where it leads is judged."""
    if not path or _is_remote(path) or "\x00" in path:
        raise ValueError("not a local path")
    joined = workspace / os.path.expanduser(path)
    lexical = Path(os.path.abspath(joined))
    real = Path(os.path.realpath(joined))
    if (not _inside(lexical, own) and is_denied(lexical, dirs, files)) or is_denied(real, dirs, files):
        raise Denied("protected location")
    fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            raise ValueError("invalid file")
        try:
            now = Path(os.readlink(f"/proc/self/fd/{fd}"))
        except OSError:
            now = real
        if now != real and is_denied(now, dirs, files):
            raise Denied("protected location")
        if info.st_nlink > 1:  # a hard link has another name but the same file: it may be a protected one
            raise Denied("protected location")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        if not data or len(data) > limit:
            raise ValueError("invalid file size")
        return real, data
    finally:
        os.close(fd)


def collect_outgoing(data_dir: Path, bot_id, workspace: Path, audit: str, text: str,
                     referenced: dict[str, set[str]], source_bot_id=None,
                     private_dir: Path | None = None) -> tuple[str, list[str]]:
    """Copy valid final-reply and sidecar attachments and remove successfully attached image markup.

    ``![](path)`` in the reply is image-only. A sidecar entry (``bot-office-attach``) may be any file: an image
    goes to the image store, anything else to the file store (0.12.4). The copies go into *bot_id*'s store.
    *source_bot_id* is the bot that wrote the reply when that is another bot (the bot-to-bot copy): its
    workspace and files are the readable roots. A sidecar file may lie anywhere the service can read (0.12.7:
    outside the workspace too) except the hard denylist (``denylist``: the data and controller dirs with the token,
    database, bot memory and session files, ~/.ssh, credential and rclone configs, .env files, /workspace/secure...).
    Inside the workspace and the bot's own attachments/ and uploads/ folders the old rules are unchanged (no symlinks)."""
    directory(data_dir, bot_id)  # validate the bot directory before trusting it as a root
    directory(data_dir, source_bot_id or bot_id)
    bot_root = data_dir / "bots" / str(source_bot_id or bot_id)
    roots = [workspace.resolve(), bot_root.resolve()]
    file_roots = [roots[0], (bot_root / "attachments").resolve(), (bot_root / UPLOADS_DIR).resolve()]
    matches = list(IMAGE_MARKDOWN.finditer(audit))
    # (path, from the sidecar): only a sidecar entry may be a non-image file
    paths: list[tuple[str, bool]] = [(m.group(2).removeprefix("<").removesuffix(">"), False) for m in matches]
    try:
        _, sidecar = _read_local(SIDECAR, roots, MAX_SIDECAR_BYTES, truncate=True)
        paths.extend((line, True) for line in sidecar.decode("utf-8", errors="replace").splitlines() if line.strip())
    except (OSError, ValueError):
        pass
    saved: set[Path] = set()
    ids: list[str] = []
    quota = {False: False, True: False}  # by origin: reply markup (images) / sidecar (files)
    skipped = {False: 0, True: 0}
    refused = 0  # sidecar files on the denylist
    disk_full = False
    deny_dirs, deny_files = denylist(data_dir, private_dir)
    # candidates past the cap are never opened; remote URLs stay as the bot wrote them
    for path, from_sidecar in paths[MAX_CANDIDATES:]:
        skipped[from_sidecar] += not _is_remote(path)
    paths = paths[:MAX_CANDIDATES]
    for position, (path, from_sidecar) in enumerate(paths):
        if len(ids) >= MAX_OUTGOING:
            for rest, rest_sidecar in paths[position:]:
                skipped[rest_sidecar] += not _is_remote(rest)
            break
        try:
            outside = False
            if from_sidecar:
                if path.startswith("~"):
                    path = os.path.expanduser(path)
                try:
                    resolved, data = _read_local(path, roots, max_file_bytes())
                except (OSError, ValueError):
                    # a plain path under the workspace or the bot's folders keeps the old rules (and the old refusal);
                    # anywhere else, or a symlink that leads out of them, is allowed unless it is on the denylist
                    joined = roots[0] / path
                    if _inside(Path(os.path.abspath(joined)), roots) and _inside(Path(os.path.realpath(joined)), roots):
                        raise
                    resolved, data = _read_outside(path, workspace, max_file_bytes(), deny_dirs, deny_files, roots)
                    outside = True
            else:
                resolved, data = _read_local(path, roots, sniff=True)
            if from_sidecar and _name_denied(resolved):
                raise Denied("protected name")  # .env, keys, credentials: refused wherever they lie, the workspace too
            if resolved in saved:
                continue
            mime = sniff_image(data)
            if mime and len(data) <= MAX_BYTES:
                name = save(data_dir, bot_id, data, mime, referenced)
            elif from_sidecar and (outside or _inside(resolved, file_roots)):
                name = save_file(data_dir, bot_id, data, resolved.name, referenced)
            elif from_sidecar:
                raise Denied("inside the bot directory")  # memory, session and other bots' files are never attachable
            else:
                raise ValueError("not an image")
            ids.append(name)
            referenced.setdefault(str(bot_id), set()).add(name)
            saved.add(resolved)
        except DiskFull:
            disk_full = True
        except OverflowError:
            quota[from_sidecar] = True
        except Denied:
            refused += 1
        except (OSError, ValueError):
            if not _is_remote(path):
                skipped[from_sidecar] += 1

    def replace(match: re.Match) -> str:
        path = match.group(2).removeprefix("<").removesuffix(">")
        candidate = Path(os.path.abspath(roots[0] / path))
        return match.group(1) if candidate in saved else match.group(0)

    text = IMAGE_MARKDOWN.sub(replace, text)
    if quota[False]:
        text += "\n\nAn image could not be attached because the image storage quota is full."
    if quota[True]:
        text += "\n\nA file could not be attached because the storage quota is full."
    if disk_full:
        text += "\n\nA file could not be attached because the server disk is nearly full."
    if refused:
        text += f"\n\n{refused} {'file was' if refused == 1 else 'files were'} not attached: a protected location."
    for from_sidecar, kind in ((False, "image"), (True, "file")):
        count = skipped[from_sidecar]
        if count:
            text += f"\n\n{count} {kind if count == 1 else kind + 's'} could not be attached."
    return text, ids


def directory(data_dir: Path, bot_id, create: bool = False) -> Path:
    root = data_dir / "bots"
    workspace = root / str(bot_id)
    path = workspace / "attachments"
    for part in (root, workspace, path):
        if create:
            part.mkdir(mode=isolation.dir_mode(), parents=True, exist_ok=True)
        try:
            info = part.lstat()
        except FileNotFoundError:
            if create:
                raise
            break
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("invalid attachment directory")
    return path


def _prune_folder(folder: Path, pattern: re.Pattern, kept: set[str], cutoff: float) -> None:
    if not folder.exists():
        return
    for entry in folder.iterdir():
        if PARTIAL_RE.fullmatch(entry.name):  # 1.2.3: a streamed upload that never finished (crash, power loss)
            info = entry.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_mtime < time.time() - PARTIAL_TTL:
                entry.unlink(missing_ok=True)
            continue
        if pattern.fullmatch(entry.name) and entry.name not in kept:
            info = entry.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                entry.unlink(missing_ok=True)
                _usage.clear()


def prune(data_dir: Path, referenced: dict[str, set[str]]) -> None:
    """Remove unsent uploads (images and files) older than a day; anything a message references stays."""
    root = data_dir / "bots"
    if not root.exists():
        return
    cutoff = time.time() - UNREFERENCED_TTL
    for bot in root.iterdir():
        kept = referenced.get(bot.name, set())
        for folder_of, pattern in ((directory, ID_RE), (uploads_directory, FILE_ID_RE)):
            try:  # a bot may have only one of the two folders
                _prune_folder(folder_of(data_dir, bot.name), pattern, kept, cutoff)
            except (OSError, ValueError):
                continue


# 1.1.17: a bulk upload stores hundreds of files; pruning every bot's folders (and reading every message for the
# reference set) on each one is what made a batch slow. A store prunes at most once per PRUNE_INTERVAL_SECONDS.
PRUNE_INTERVAL_SECONDS = 60.0
_prune_at: dict[str, float] = {}


def prune_due(data_dir: Path) -> bool:
    """True when a store should prune (and so needs the reference set); read-only."""
    return time.monotonic() - _prune_at.get(str(data_dir), float("-inf")) >= PRUNE_INTERVAL_SECONDS


def prune_if_due(data_dir: Path, referenced: dict[str, set[str]] | None) -> None:
    """Prune when due. ``referenced=None`` means the caller did not load the reference set: never prune then
    (an empty set would delete files a message still references)."""
    if referenced is None or not prune_due(data_dir):
        return
    _prune_at[str(data_dir)] = time.monotonic()
    prune(data_dir, referenced)


# 1.1.17: the total size of every bot's stored images (the global cap check) is a walk over all bots' folders;
# kept for USAGE_TTL_SECONDS and grown by each store; any delete or prune drops it.
USAGE_TTL_SECONDS = 30.0
_usage: dict[str, tuple[float, int]] = {}


def _images_total(data_dir: Path) -> int:
    key = str(data_dir)
    cached = _usage.get(key)
    if cached and time.monotonic() - cached[0] < USAGE_TTL_SECONDS:
        return cached[1]
    total = 0
    for bot in (data_dir / "bots").iterdir():
        try:
            other = directory(data_dir, bot.name)
            if other.exists():
                total += sum(p.lstat().st_size for p in other.iterdir()
                             if stat.S_ISREG(p.lstat().st_mode) and not PARTIAL_RE.fullmatch(p.name))
        except (OSError, ValueError):
            continue
    _usage[key] = (time.monotonic(), total)
    return total


def delete(data_dir: Path, bot_id, attachment_id: str) -> None:
    if not is_valid_id(attachment_id):
        raise ValueError("invalid attachment id")
    path = folder_for(data_dir, bot_id, attachment_id) / attachment_id
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("invalid attachment file")
    path.unlink()
    _usage.clear()


def size(data_dir: Path, bot_id, attachment_id: str) -> int:
    """Size of a stored attachment; raises ValueError/OSError if it is invalid or missing."""
    if not is_valid_id(attachment_id):
        raise ValueError("invalid attachment id")
    info = (folder_for(data_dir, bot_id, attachment_id) / attachment_id).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > stored_limit(attachment_id):
        raise ValueError("invalid attachment file")
    return info.st_size


def read(data_dir: Path, bot_id, attachment_id: str) -> bytes:
    if not is_valid_id(attachment_id):
        raise ValueError("invalid attachment id")
    path = folder_for(data_dir, bot_id, attachment_id) / attachment_id
    limit = stored_limit(attachment_id)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("invalid attachment file")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            return stream.read(limit + 1)
    finally:
        if fd != -1:
            os.close(fd)


def read_head(data_dir: Path, bot_id, attachment_id: str, count: int = SNIFF_BYTES) -> bytes:
    """1.1.17: the first *count* bytes of a stored attachment (enough to sniff an image type), after the same
    checks as ``read``; a 200-image send no longer reads every image in full."""
    if not is_valid_id(attachment_id):
        raise ValueError("invalid attachment id")
    path = folder_for(data_dir, bot_id, attachment_id) / attachment_id
    limit = stored_limit(attachment_id)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("invalid attachment file")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            return stream.read(count)
    finally:
        if fd != -1:
            os.close(fd)


def save(data_dir: Path, bot_id, data: bytes, mime: str, referenced: dict[str, set[str]] | None = None) -> str:
    _guard_disk(data_dir, len(data))  # 1.1.17: every caller, bot replies included
    prune_if_due(data_dir, referenced)
    with _QUOTA:
        return _store_image(data_dir, bot_id, data, mime)


def _store_image(data_dir: Path, bot_id, data: bytes, mime: str) -> str:
    path = directory(data_dir, bot_id, create=True)
    # only stored images count (INDEX.md does not); sent images are never deleted to make room
    entries = [p for p in path.iterdir() if ID_RE.fullmatch(p.name)]
    if len(entries) >= MAX_COUNT or sum(p.lstat().st_size for p in entries) + len(data) > MAX_TOTAL:
        raise OverflowError(
            f"This bot's image storage is full ({MAX_COUNT} images or {MAX_TOTAL // (1024 * 1024)} MiB). "
            "Sent images are kept permanently and are never deleted automatically, so this upload was refused. "
            "Remove unsent uploads, or delete images you no longer need, then try again."
        )
    total = _images_total(data_dir)
    if total + len(data) > GLOBAL_MAX_TOTAL:
        raise OverflowError(
            f"Bot-Office image storage is full ({GLOBAL_MAX_TOTAL // (1024 ** 3)} GiB across all bots). "
            "Sent images are never deleted automatically, so this upload was refused."
        )
    name = f"{datetime.now(UTC):%Y-%m-%d}-{uuid4().hex}.{EXTENSIONS[mime]}"
    fd = os.open(path / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), 0o440 if isolation.active() else 0o400)  # bots read it
    except BaseException:
        (path / name).unlink(missing_ok=True)
        raise
    cached = _usage.get(str(data_dir))
    if cached:
        _usage[str(data_dir)] = (cached[0], cached[1] + len(data))
    return name


class Upload:
    """1.2.3: an owner upload streamed to ``.upload-<uuid>.part`` in the bot's folder, then renamed to its final id
    (``finish_image`` / ``finish_file``), so a reader never sees half a file and the body is never held in memory."""

    def __init__(self, data_dir: Path, bot_id, is_file: bool):
        self.data_dir, self.bot_id, self.is_file = data_dir, bot_id, is_file
        self.folder = (uploads_directory if is_file else directory)(data_dir, bot_id, create=True)
        self.path = self.folder / f".upload-{uuid4().hex}.part"
        self.size = 0
        self.final: Path | None = None  # set once renamed into place
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        self._stream = os.fdopen(fd, "wb")

    def write(self, data: bytes) -> None:
        self._stream.write(data)
        self._stream.flush()  # to the file now, so its size and mtime show the upload is alive
        self.size += len(data)

    def discard(self) -> None:
        """Close and remove the partial file, and the stored one if it was already renamed (the request was cancelled
        before the client was told its id). Safe to call twice."""
        try:
            self._stream.close()
        finally:
            self.path.unlink(missing_ok=True)
            if self.final is not None:
                self.final.unlink(missing_ok=True)
                self.final = None
                _usage.clear()

    def _commit(self, name: str, folder: Path) -> str:
        self._stream.flush()
        os.fchmod(self._stream.fileno(), 0o440 if isolation.active() else 0o400)  # readable, never executable
        self._stream.close()
        target = folder / name
        if target.exists():
            raise FileExistsError(name)
        os.rename(self.path, target)  # same folder, same volume: atomic
        self.final = target
        return name


def finish_file(upload: Upload, raw_name: str) -> str:
    """Store a streamed file as uploads/<date>-<uuid>-<safe name>: the same limits as ``save_file``, no pruning.
    *raw_name* is already the cleaned name (``safe_relpath`` for a file from a folder). On any error the caller
    discards the partial file."""
    if upload.size > max_file_bytes():
        raise ValueError("file too large")
    with _QUOTA:
        folder = uploads_directory(upload.data_dir, upload.bot_id, create=True)
        entries = [p for p in folder.iterdir() if FILE_ID_RE.fullmatch(p.name)]
        if len(entries) >= FILE_MAX_COUNT or sum(p.lstat().st_size for p in entries) + upload.size > FILE_MAX_TOTAL:
            raise OverflowError(
                f"This bot's file storage is full ({FILE_MAX_COUNT} files or {FILE_MAX_TOTAL // (1024 * 1024)} MiB). "
                "Files sent in a message are kept; remove unsent uploads or ask for old files to be deleted."
            )
        return upload._commit(f"{datetime.now(UTC):%Y-%m-%d}-{uuid4().hex}-{safe_name(raw_name)}", folder)


def finish_image(upload: Upload, mime: str) -> str:
    """Store a streamed image as <date>-<uuid>.<ext>: the same limits as ``save``, no pruning. A named upload that
    sniffs as an image was streamed into uploads/; it is moved to the image folder (same volume)."""
    with _QUOTA:
        path = directory(upload.data_dir, upload.bot_id, create=True)
        entries = [p for p in path.iterdir() if ID_RE.fullmatch(p.name)]
        if len(entries) >= MAX_COUNT or sum(p.lstat().st_size for p in entries) + upload.size > MAX_TOTAL:
            raise OverflowError(
                f"This bot's image storage is full ({MAX_COUNT} images or {MAX_TOTAL // (1024 * 1024)} MiB). "
                "Sent images are kept permanently and are never deleted automatically, so this upload was refused. "
                "Remove unsent uploads, or delete images you no longer need, then try again."
            )
        if _images_total(upload.data_dir) + upload.size > GLOBAL_MAX_TOTAL:
            raise OverflowError(
                f"Bot-Office image storage is full ({GLOBAL_MAX_TOTAL // (1024 ** 3)} GiB across all bots). "
                "Sent images are never deleted automatically, so this upload was refused."
            )
        name = upload._commit(f"{datetime.now(UTC):%Y-%m-%d}-{uuid4().hex}.{EXTENSIONS[mime]}", path)
        cached = _usage.get(str(upload.data_dir))
        if cached:
            _usage[str(upload.data_dir)] = (cached[0], cached[1] + upload.size)
        return name


def write_index(data_dir: Path, bot_id, rows: list[tuple]) -> Path:
    """Write ``attachments/INDEX.md`` (date, message id, file, message excerpt) for the bot."""
    path = directory(data_dir, bot_id, create=True)
    lines = [
        "# Images and files sent to and from this bot",
        "",
        f"Every image is kept permanently in {path}/ and every other uploaded file in {path.parent / UPLOADS_DIR}/ . Open files from there, never from an old job directory.",
        "Newest last. Columns: date (UTC) | message id | direction | file | message text.",
        "",
    ]
    for row in rows:
        stamp, message_id, name, text = row[:4]
        direction = row[4] if len(row) > 4 else "from user"
        excerpt = " ".join(text.split())[:100].replace("|", "/")
        where = uploads_directory(data_dir, bot_id) if is_file_id(name) else path
        lines.append(f"- {stamp} | message {message_id} | {direction} | {where / name} | {excerpt}")
    target = path / INDEX_FILE
    tmp = path / f".{INDEX_FILE}.tmp"
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, isolation.locked_file_mode())  # the fd, not the name: a bot could swap the name
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")
    os.replace(tmp, target)
    return target

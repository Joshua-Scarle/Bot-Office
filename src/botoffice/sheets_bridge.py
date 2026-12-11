"""Google Sheets Control Plane Bridge for Bot-Office (bot-office-sheets-bridge).

Mirrors Bot-Office state (Meta, Bots, Inbox_Questions, Approvals) to one shared Google Sheet
and executes allowlisted commands appended to Command_Queue, recording outcomes to
Command_Results.

Security & reliability invariants:
- Connects to Bot-Office strictly over loopback (127.0.0.1 / localhost / ::1) using the local
  bearer token. Never exposes Bot-Office to the internet.
- Google Service Account JSON and bridge env file must be mode 0600, regular files, not
  symlinks, and owned by the current user.
- Every Google Sheets API write uses valueInputOption="RAW" plus cell-level formula-prefix
  neutralization so untrusted text cannot execute spreadsheet formulas.
- Command_Queue write ownership: Gemini appends PENDING rows; the bridge updates only the
  status and processed_utc columns (G:H).
- Local SQLite idempotency ledger (~/.local/state/bot-office-sheets-bridge/seen.db) ensures
  each cmd_id is executed at most once, even across restarts or duplicate queue rows.
- Hard server-side allowlist (assign_task, send_message, reply_question, read_report,
  create_github_issue, refresh_state, approve_card, deny_card); direct merges,
  deploys, spend, repo deletion, and arbitrary shell execution remain hard-rejected.
- Card decisions require a pending, unexpired card and a Command_Queue tab protected so only the
  configured owner emails (and the bridge's service account) can write it. Approvals go to the
  server's /approve-remote route, which approves only card classes it judges safe and re-checks
  status, expiry and the action atomically; approvals are rate-limited. Decisions are audited.
- Bot-written text (summaries, questions) is mirrored as data only; the bridge never decides on it.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import logging
import os
import random
import re
import signal
import sqlite3
import stat as stat_mod
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__ as BO_VERSION

log = logging.getLogger("botoffice.sheets_bridge")

BRIDGE_VERSION = "0.1.0"
SHEETS_API_BASE = "https://sheets.googleapis.com/v4/spreadsheets"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
GITHUB_API_BASE = "https://api.github.com"
ALLOWED_GITHUB_REPO = "Joshua-Scarle/Bot-Office"

DEFAULT_SA_KEY_PATH = Path("/home/ubuntu/bot-office-private/google-sheets-sa.json")
DEFAULT_ENV_FILE_PATH = Path("/home/ubuntu/bot-office-private/sheets-bridge.env")
DEFAULT_BO_URL = "http://127.0.0.1:8787"
DEFAULT_BO_TOKEN_FILE = Path.home() / "printpilot-agentdesk" / "data" / "token"
DEFAULT_STATE_DB_PATH = Path.home() / ".local" / "state" / "bot-office-sheets-bridge" / "seen.db"
DEFAULT_REPORTS_DIR = Path.home() / "bot-office-reports"

CMD_POLL_INTERVAL_S = 12.0
STATE_SYNC_INTERVAL_S = 30.0
MAX_BACKOFF_S = 60.0
BASE_BACKOFF_S = 2.0
HTTP_TIMEOUT_S = 20.0
MAX_CELL_CHARS = 45_000
TRUNCATION_SUFFIX = "\n...[TRUNCATED]"

USER_AGENT = (
    "Mozilla/5.0 (compatible; Google-Agent; "
    "+https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
)

# 6-Tab Schema (strict write ownership)
TAB_META = "Meta"
TAB_BOTS = "Bots"
TAB_INBOX_QUESTIONS = "Inbox_Questions"
TAB_APPROVALS = "Approvals"
TAB_COMMAND_QUEUE = "Command_Queue"
TAB_COMMAND_RESULTS = "Command_Results"

SCHEMA_HEADERS: dict[str, list[str]] = {
    TAB_META: ["key", "value"],
    TAB_BOTS: [
        "bot_id",
        "name",
        "status",
        "current_task",
        "last_turn_utc",
        "last_status_line",
        "unread_count",
    ],
    TAB_INBOX_QUESTIONS: [
        "item_id",
        "bot_name",
        "kind",
        "created_utc",
        "summary",
        "full_text",
    ],
    TAB_APPROVALS: [
        "card_id",
        "bot_name",
        "action_type",
        "status",
        "created_utc",
        "expires_utc",
        "summary",
    ],
    TAB_COMMAND_QUEUE: [
        "cmd_id",
        "created_utc",
        "actor",
        "action",
        "target_bot",
        "payload_json",
        "status",
        "processed_utc",
    ],
    TAB_COMMAND_RESULTS: [
        "cmd_id",
        "completed_utc",
        "ok",
        "http_or_exit_code",
        "summary",
        "response_json",
    ],
}

ALLOWED_ACTIONS: tuple[str, ...] = (
    "assign_task",
    "send_message",
    "reply_question",
    "read_report",
    "create_github_issue",
    "refresh_state",
    "approve_card",
    "deny_card",
)
ALLOWED_ACTION_SET: frozenset[str] = frozenset(ALLOWED_ACTIONS)

# Explicit high-risk actions that are always hard-rejected with specific audit reasons.
HARD_DENIED_ACTIONS: dict[str, str] = {
    "merge": "merges are prohibited via the Sheets bridge",
    "merge_pr": "merges are prohibited via the Sheets bridge",
    "auto_merge": "merges are prohibited via the Sheets bridge",
    "deploy": "deploys are prohibited via the Sheets bridge",
    "release": "deploys and releases are prohibited via the Sheets bridge",
    "spend": "spend actions are prohibited via the Sheets bridge",
    "payment": "spend actions are prohibited via the Sheets bridge",
    "purchase": "spend actions are prohibited via the Sheets bridge",
    "delete_repo": "repository deletion is prohibited via the Sheets bridge",
    "repo_delete": "repository deletion is prohibited via the Sheets bridge",
    "shell": "arbitrary shell execution is prohibited via the Sheets bridge",
    "exec_shell": "arbitrary shell execution is prohibited via the Sheets bridge",
    "run_shell": "arbitrary shell execution is prohibited via the Sheets bridge",
    "run_command": "arbitrary shell execution is prohibited via the Sheets bridge",
    "exec": "arbitrary shell execution is prohibited via the Sheets bridge",
    "exec_desktop": "arbitrary desktop/shell execution is prohibited via the Sheets bridge",
    "bash": "arbitrary shell execution is prohibited via the Sheets bridge",
    "sudo": "privileged execution is prohibited via the Sheets bridge",
    "delete_bot": "bot deletion is prohibited via the Sheets bridge",
    "rotate_token": "credential rotation is prohibited via the Sheets bridge",
}

FORBIDDEN_REPORT_PREFIXES: tuple[str, ...] = (
    "/workspace/secure",
)

LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_SPREADSHEET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_PLAIN_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_EMAIL_RE = re.compile(r"^[^@\s,]+@[^@\s,]+\.[^@\s,]+$")
# Command_Queue columns A:F (cmd_id .. payload_json) must be protected; the bridge writes G:H
QUEUE_PROTECTED_COLUMNS = 6

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]

SCRIPT_TEXT_MARK = "\n--- script text ---\n"   # an approval card's owner-only script part; never sent on


class BridgeError(RuntimeError):
    """Base error for bridge configuration, policy, or transport failures."""


class ConfigError(BridgeError):
    """Raised when configuration or secret file permissions are invalid."""


class PolicyViolationError(BridgeError):
    """Raised when a command violates hard security allowlist/confinement rules."""


class TransientApiError(BridgeError):
    """Raised on 429/5xx or transient network errors that should back off."""

    def __init__(self, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def truncate_text(text: str, limit: int = MAX_CELL_CHARS) -> str:
    """Truncate text so its length never exceeds *limit* characters."""
    if len(text) <= limit:
        return text
    if limit <= len(TRUNCATION_SUFFIX):
        return text[:limit]
    return text[: limit - len(TRUNCATION_SUFFIX)] + TRUNCATION_SUFFIX


def sanitize_cell(value: Any, *, max_len: int = MAX_CELL_CHARS, neutralize_formulas: bool = True) -> str:
    """Convert a value to a Sheets-safe string, truncated to *max_len* chars.

    Even though all writes use valueInputOption="RAW", prefixing leading formula triggers
    (=, +, -, @, tab, CR) with a single quote prevents formula execution if the sheet is
    exported to CSV/Excel. Plain numbers (e.g. '0', '200') are left untouched.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(value)
    text = text.replace("\x00", "")
    if neutralize_formulas and text and text[0] in _FORMULA_PREFIXES:
        if not _PLAIN_NUMBER_RE.match(text):
            text = "'" + text
    return truncate_text(text, max_len)


def validate_loopback_url(url: str) -> str:
    """Ensure the Bot-Office API URL points strictly to loopback."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ConfigError(f"BOT_OFFICE_API_URL must use http or https, got {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise ConfigError(
            f"BOT_OFFICE_API_URL must target loopback (127.0.0.1, localhost, or ::1), got {host!r}"
        )
    if parsed.username or parsed.password:
        raise ConfigError("BOT_OFFICE_API_URL must not embed credentials")
    return url.strip().rstrip("/")


def check_private_file(path: Path, *, label: str = "secret file") -> None:
    """Verify a secret file exists, is a regular file (not symlink), owned by user, mode 0600."""
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise ConfigError(f"{label} does not exist: {path}") from exc
    except OSError as exc:
        raise ConfigError(f"{label} cannot be accessed: {path}") from exc
    if stat_mod.S_ISLNK(st.st_mode):
        raise ConfigError(f"{label} must not be a symlink: {path}")
    if not stat_mod.S_ISREG(st.st_mode):
        raise ConfigError(f"{label} must be a regular file: {path}")
    if st.st_mode & 0o077:
        raise ConfigError(f"{label} permissions are too open (run chmod 600): {path}")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise ConfigError(f"{label} must be owned by the current user: {path}")


def read_private_file(path: Path, *, label: str = "secret file", max_bytes: int = 1_000_000) -> str:
    check_private_file(path, label=label)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat_mod.S_ISREG(info.st_mode) or (info.st_mode & 0o077):
            raise ConfigError(f"{label} failed post-open security check: {path}")
        return stream.read(max_bytes).decode("utf-8")


def parse_env_file(path: Path) -> dict[str, str]:
    """Read a KEY=VALUE env file after verifying 0600 permissions."""
    text = read_private_file(path, label="sheets-bridge.env")
    env: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            env[key] = value
    return env


def parse_owner_emails(raw: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item.strip().lower() for item in raw.split(",") if item.strip()))


@dataclass(frozen=True)
class BridgeConfig:
    spreadsheet_id: str
    sa_key_path: Path = DEFAULT_SA_KEY_PATH
    bo_api_url: str = DEFAULT_BO_URL
    bo_token: str = ""
    bo_token_file: Path | None = DEFAULT_BO_TOKEN_FILE
    state_db_path: Path = DEFAULT_STATE_DB_PATH
    reports_dir: Path = DEFAULT_REPORTS_DIR
    github_token: str = ""
    github_token_file: Path | None = None
    cmd_poll_interval_s: float = CMD_POLL_INTERVAL_S
    state_sync_interval_s: float = STATE_SYNC_INTERVAL_S
    private_dir: Path = Path("/home/ubuntu/bot-office-private")
    grok_mirror_dir: Path = Path.home() / "grok-mirror"
    approvals_audit_path: Path = Path("data/sheets-bridge-approvals.jsonl")
    approvals_per_hour: int = 20
    # 0.12.62: who may write Command_Queue rows that decide cards (SHEETS_BRIDGE_OWNER_EMAILS, comma list);
    # empty = card decisions are refused. Never hard-coded.
    owner_emails: tuple[str, ...] = ()
    service_account_email: str = ""

    def __post_init__(self) -> None:
        if not _SPREADSHEET_ID_RE.match(self.spreadsheet_id):
            raise ConfigError("SPREADSHEET_ID is missing or malformed")
        validate_loopback_url(self.bo_api_url)
        if self.approvals_per_hour < 1:
            raise ConfigError("approvals_per_hour must be at least 1")
        for email in self.owner_emails:
            if not _EMAIL_RE.match(email):
                raise ConfigError(f"SHEETS_BRIDGE_OWNER_EMAILS has an invalid address: {email!r}")
        if not (1.0 <= self.cmd_poll_interval_s <= 300.0):
            raise ConfigError("cmd_poll_interval_s must be between 1 and 300 seconds")
        if not (5.0 <= self.state_sync_interval_s <= 3600.0):
            raise ConfigError("state_sync_interval_s must be between 5 and 3600 seconds")

    def resolve_bo_token(self) -> str:
        if self.bo_token:
            return self.bo_token.strip()
        if self.bo_token_file is not None:
            return read_private_file(self.bo_token_file, label="Bot-Office token file").strip()
        raise ConfigError("No BOT_OFFICE_TOKEN or BOT_OFFICE_TOKEN_FILE configured")

    def resolve_github_token(self) -> str:
        if self.github_token:
            return self.github_token.strip()
        if self.github_token_file is not None:
            return read_private_file(self.github_token_file, label="GitHub token file").strip()
        raise ConfigError("No GITHUB_TOKEN or GITHUB_TOKEN_FILE configured for create_github_issue")

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None, *, env_file: Path | None = None) -> BridgeConfig:
        merged: dict[str, str] = {}
        if env_file is not None and env_file.exists():
            merged.update(parse_env_file(env_file))
        merged.update(os.environ if environ is None else environ)

        spreadsheet_id = merged.get("SPREADSHEET_ID", "").strip()
        sa_key_path = Path(merged.get("GOOGLE_SHEETS_SA_JSON", str(DEFAULT_SA_KEY_PATH))).expanduser()
        bo_api_url = validate_loopback_url(merged.get("BOT_OFFICE_API_URL", DEFAULT_BO_URL))
        bo_token = merged.get("BOT_OFFICE_TOKEN", "").strip()
        token_file_raw = merged.get("BOT_OFFICE_TOKEN_FILE", "").strip()
        bo_token_file = Path(token_file_raw).expanduser() if token_file_raw else DEFAULT_BO_TOKEN_FILE
        state_db_path = Path(merged.get("SHEETS_BRIDGE_STATE_DB", str(DEFAULT_STATE_DB_PATH))).expanduser()
        reports_dir = Path(merged.get("BOT_OFFICE_REPORTS_DIR", str(DEFAULT_REPORTS_DIR))).expanduser()
        github_token = merged.get("GITHUB_TOKEN", "").strip()
        gh_file_raw = merged.get("GITHUB_TOKEN_FILE", merged.get("BOT_OFFICE_GITHUB_TOKEN_FILE", "")).strip()
        github_token_file = Path(gh_file_raw).expanduser() if gh_file_raw else None
        cmd_poll = float(merged.get("SHEETS_BRIDGE_CMD_POLL_S", str(CMD_POLL_INTERVAL_S)))
        state_sync = float(merged.get("SHEETS_BRIDGE_STATE_SYNC_S", str(STATE_SYNC_INTERVAL_S)))

        return cls(
            spreadsheet_id=spreadsheet_id,
            sa_key_path=sa_key_path,
            bo_api_url=bo_api_url,
            bo_token=bo_token,
            bo_token_file=bo_token_file,
            state_db_path=state_db_path,
            reports_dir=reports_dir,
            github_token=github_token,
            github_token_file=github_token_file,
            cmd_poll_interval_s=cmd_poll,
            state_sync_interval_s=state_sync,
            approvals_per_hour=int(merged.get("SHEETS_BRIDGE_APPROVALS_PER_HOUR", "20")),
            approvals_audit_path=Path(merged.get("SHEETS_BRIDGE_APPROVALS_AUDIT", "data/sheets-bridge-approvals.jsonl")).expanduser(),
            owner_emails=parse_owner_emails(merged.get("SHEETS_BRIDGE_OWNER_EMAILS", "")),
        )


# --- HTTP transport & backoff ---


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


MAX_RESPONSE_BYTES = 8_000_000


def _read_capped(resp: Any, resp_headers: dict[str, str], cap: int | None = None) -> bytes:
    """The whole body, or BridgeError when it is larger than *cap* (default MAX_RESPONSE_BYTES). Never a cut-off
    prefix: a truncated JSON list used to parse as nothing and blank the Bots tab (Dec 3)."""
    cap = MAX_RESPONSE_BYTES if cap is None else cap
    length = resp_headers.get("content-length", "").strip()
    if length.isdigit() and int(length) > cap:
        raise BridgeError(f"response exceeds {cap} bytes (Content-Length {length})")
    data = resp.read(cap + 1)
    if len(data) > cap:
        raise BridgeError(f"response exceeds {cap} bytes")
    return data


def default_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req_headers = {"User-Agent": USER_AGENT, **headers}
    request = urllib.request.Request(url, data=body, method=method, headers=req_headers)
    try:
        with _OPENER.open(request, timeout=HTTP_TIMEOUT_S) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.getcode(), resp_headers, _read_capped(resp, resp_headers)
    except urllib.error.HTTPError as exc:
        return (
            exc.code,
            {k.lower(): v for k, v in exc.headers.items()},
            exc.read(1_000_000),
        )


def compute_backoff_delay(
    attempt: int,
    *,
    base_s: float = BASE_BACKOFF_S,
    cap_s: float = MAX_BACKOFF_S,
    retry_after_s: float | None = None,
    rng: Callable[[float, float], float] = random.uniform,
) -> float:
    """Exponential backoff with jitter, strictly capped at *cap_s* (60s)."""
    exp_delay = min(cap_s, base_s * (2 ** max(0, attempt - 1)))
    if retry_after_s is not None and retry_after_s > 0:
        return min(cap_s, max(exp_delay, retry_after_s))
    # Equal jitter: [exp_delay/2, exp_delay], always <= cap_s
    jittered = (exp_delay / 2.0) + rng(0.0, exp_delay / 2.0)
    return min(cap_s, max(0.1, jittered))


def _parse_retry_after(headers: dict[str, str]) -> float | None:
    raw = headers.get("retry-after", "").strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


# --- Google Service Account OAuth2 token provider ---


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sign_rs256_jwt(private_key_pem: str, payload: dict[str, Any]) -> str:
    """Sign a JWT with RS256 using google-auth/cryptography, or openssl CLI as fallback."""
    header = {"alg": "RS256", "typ": "JWT"}
    signing_input = f"{_b64url(json.dumps(header, separators=(',', ':')).encode())}." f"{_b64url(json.dumps(payload, separators=(',', ':')).encode())}"
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        key = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
        signature = key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    except ImportError:
        # Pure-stdlib fallback using openssl dgst -sha256 -sign when cryptography is absent.
        import tempfile

        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as kf:
            os.chmod(kf.name, 0o600)
            kf.write(private_key_pem)
            key_path = kf.name
        try:
            proc = subprocess.run(
                ["openssl", "dgst", "-sha256", "-sign", key_path],
                input=signing_input.encode("ascii"),
                capture_output=True,
                check=True,
                timeout=10,
            )
            signature = proc.stdout
        finally:
            with contextlib.suppress(OSError):
                os.unlink(key_path)
    return f"{signing_input}.{_b64url(signature)}"


class ServiceAccountTokenProvider:
    """Mints and caches short-lived OAuth2 access tokens from a 0600 Service Account JSON."""

    def __init__(
        self,
        sa_key_path: Path,
        *,
        transport: Transport = default_transport,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._sa_key_path = sa_key_path
        self._transport = transport
        self._clock = clock
        self._access_token: str | None = None
        self._expires_at: float = 0.0

    def get_token(self) -> str:
        now = self._clock()
        if self._access_token and now < (self._expires_at - 60.0):
            return self._access_token

        raw = read_private_file(self._sa_key_path, label="Google Service Account JSON")
        try:
            info = json.loads(raw)
        except ValueError as exc:
            raise ConfigError("Google Service Account JSON is not valid JSON") from exc

        client_email = info.get("client_email", "")
        private_key = info.get("private_key", "")
        token_uri = info.get("token_uri", GOOGLE_TOKEN_URI)
        if not client_email or not private_key:
            raise ConfigError("Service Account JSON missing client_email or private_key")

        iat = int(now)
        assertion = _sign_rs256_jwt(
            private_key,
            {
                "iss": client_email,
                "scope": SHEETS_SCOPE,
                "aud": token_uri,
                "iat": iat,
                "exp": iat + 3600,
            },
        )
        form = urllib.parse.urlencode(
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            }
        ).encode("utf-8")
        status, headers, body = self._transport(
            "POST",
            token_uri,
            {"Content-Type": "application/x-www-form-urlencoded"},
            form,
        )
        if status == 429 or 500 <= status <= 599:
            raise TransientApiError(
                f"Google OAuth token endpoint returned HTTP {status}",
                status=status,
                retry_after=_parse_retry_after(headers),
            )
        if status != 200:
            raise BridgeError(f"Google OAuth token exchange failed with HTTP {status}")
        data = json.loads(body.decode("utf-8"))
        token = data.get("access_token")
        if not token:
            raise BridgeError("Google OAuth response missing access_token")
        self._access_token = str(token)
        self._expires_at = now + float(data.get("expires_in", 3600))
        return self._access_token


# --- Google Sheets v4 API client (always RAW) ---


class SheetsApiClient:
    """Thin Google Sheets v4 REST client enforcing valueInputOption='RAW' on all writes."""

    def __init__(
        self,
        spreadsheet_id: str,
        token_provider: Callable[[], str],
        *,
        transport: Transport = default_transport,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_retries: int = 5,
    ) -> None:
        self.spreadsheet_id = spreadsheet_id
        self._token_provider = token_provider
        self._transport = transport
        self._sleep = sleep_fn
        self._max_retries = max_retries

    def _request_json(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        for attempt in range(1, self._max_retries + 1):
            headers = {
                "Authorization": f"Bearer {self._token_provider()}",
                "Accept": "application/json",
            }
            if body is not None:
                headers["Content-Type"] = "application/json"
            try:
                status, resp_headers, resp_body = self._transport(method, url, headers, body)
            except OSError as exc:
                if attempt >= self._max_retries:
                    raise TransientApiError(f"Sheets network error: {exc}") from exc
                self._sleep(compute_backoff_delay(attempt))
                continue

            if status == 429 or 500 <= status <= 599:
                retry_after = _parse_retry_after(resp_headers)
                if attempt >= self._max_retries:
                    raise TransientApiError(
                        f"Sheets API returned HTTP {status} after {attempt} attempts",
                        status=status,
                        retry_after=retry_after,
                    )
                self._sleep(compute_backoff_delay(attempt, retry_after_s=retry_after))
                continue

            if status < 200 or status >= 300:
                snippet = resp_body.decode("utf-8", errors="replace")[:300]
                raise BridgeError(f"Sheets API error HTTP {status}: {snippet}")

            return json.loads(resp_body.decode("utf-8")) if resp_body else {}
        raise TransientApiError("Sheets API retry loop exhausted")

    def get_protection(self) -> list[dict[str, Any]]:
        """Each tab's properties and protected ranges (editors are visible to the service account only
        when it is an editor of the range)."""
        url = (f"{SHEETS_API_BASE}/{self.spreadsheet_id}"
               "?fields=sheets(properties(sheetId,title),protectedRanges)")
        return list(self._request_json("GET", url).get("sheets") or [])

    def get_values(self, range_a1: str) -> list[list[str]]:
        encoded = urllib.parse.quote(range_a1, safe="!':")
        url = f"{SHEETS_API_BASE}/{self.spreadsheet_id}/values/{encoded}"
        data = self._request_json("GET", url)
        raw_rows = data.get("values") or []
        return [[str(cell) for cell in row] for row in raw_rows]

    def clear_values(self, range_a1: str) -> dict[str, Any]:
        encoded = urllib.parse.quote(range_a1, safe="!':")
        url = f"{SHEETS_API_BASE}/{self.spreadsheet_id}/values/{encoded}:clear"
        return self._request_json("POST", url, {})

    def update_values(self, range_a1: str, rows: list[list[Any]]) -> dict[str, Any]:
        """Write rows strictly with valueInputOption=RAW."""
        encoded = urllib.parse.quote(range_a1, safe="!':")
        url = f"{SHEETS_API_BASE}/{self.spreadsheet_id}/values/{encoded}?valueInputOption=RAW"
        safe_rows = [[sanitize_cell(cell) for cell in row] for row in rows]
        return self._request_json(
            "PUT",
            url,
            {"range": range_a1, "majorDimension": "ROWS", "values": safe_rows},
        )

    def append_values(self, range_a1: str, rows: list[list[Any]]) -> dict[str, Any]:
        """Append rows strictly with valueInputOption=RAW and INSERT_ROWS."""
        encoded = urllib.parse.quote(range_a1, safe="!':")
        url = (
            f"{SHEETS_API_BASE}/{self.spreadsheet_id}/values/{encoded}:append"
            "?valueInputOption=RAW&insertDataOption=INSERT_ROWS"
        )
        safe_rows = [[sanitize_cell(cell) for cell in row] for row in rows]
        return self._request_json(
            "POST",
            url,
            {"range": range_a1, "majorDimension": "ROWS", "values": safe_rows},
        )

    def replace_tab(self, tab_name: str, header: list[str], rows: list[list[Any]]) -> dict[str, Any]:
        """Clear a VPS-owned tab and rewrite header + rows with valueInputOption=RAW."""
        self.clear_values(f"{tab_name}!A:Z")
        all_rows: list[list[Any]] = [header, *rows]
        return self.update_values(f"{tab_name}!A1", all_rows)

    def ensure_schema(self) -> None:
        """Ensure all 6 tabs exist and have their header row initialized (never clears Command_Queue)."""
        meta_url = f"{SHEETS_API_BASE}/{self.spreadsheet_id}?fields=sheets.properties.title"
        meta = self._request_json("GET", meta_url)
        existing = {
            s.get("properties", {}).get("title", "")
            for s in (meta.get("sheets") or [])
        }
        missing = [tab for tab in SCHEMA_HEADERS if tab not in existing]
        if missing:
            batch_url = f"{SHEETS_API_BASE}/{self.spreadsheet_id}:batchUpdate"
            requests_body = [{"addSheet": {"properties": {"title": tab}}} for tab in missing]
            self._request_json("POST", batch_url, {"requests": requests_body})

        for tab, header in SCHEMA_HEADERS.items():
            current = self.get_values(f"{tab}!1:1")
            if not current or current[0] != header:
                self.update_values(f"{tab}!A1", [header])


# --- Local Bot-Office loopback API client ---


class BotOfficeClient:
    """Loopback-only HTTP client for the local Bot-Office /v1/* API."""

    def __init__(
        self,
        base_url: str,
        token_provider: Callable[[], str],
        *,
        transport: Transport = default_transport,
    ) -> None:
        self.base_url = validate_loopback_url(base_url)
        self._token_provider = token_provider
        self._transport = transport

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        if not path.startswith("/"):
            path = "/" + path
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._token_provider()}",
            "Accept": "application/json",
        }
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        status, _, resp_body = self._transport(method, url, headers, body)
        if not resp_body:
            return status, {}
        try:
            return status, json.loads(resp_body.decode("utf-8"))
        except ValueError:
            return status, {"raw": resp_body.decode("utf-8", errors="replace")}

    def list_bots(self) -> list[dict[str, Any]]:
        status, data = self.request("GET", "/v1/bots")
        if status != 200 or not isinstance(data, list):
            raise BridgeError(f"GET /v1/bots failed with HTTP {status}")
        return data

    def _get_list(self, path: str) -> list[dict[str, Any]]:
        """GET *path* and return its JSON list. A non-200, a body that is not a list, or a truncated / unparsable
        body raises BridgeError, so a failed read keeps the last good tab instead of writing blanks."""
        status, data = self.request("GET", path)
        if status != 200:
            raise BridgeError(f"GET {path} failed with HTTP {status}")
        if not isinstance(data, list):
            raise BridgeError(f"GET {path} did not return a JSON list")
        return data

    def list_tasks(self) -> list[dict[str, Any]]:
        return self._get_list("/v1/tasks")

    def list_jobs(self) -> list[dict[str, Any]]:
        """Every job ever run (grows without bound; the Bots tab uses :meth:`list_latest_jobs`)."""
        return self._get_list("/v1/jobs")

    def list_latest_jobs(self) -> list[dict[str, Any]]:
        """Each bot's newest job (by created_at), one per bot, without prompt or reply text."""
        return self._get_list("/v1/jobs/latest")

    def list_needs_you(self) -> list[dict[str, Any]]:
        status, data = self.request("GET", "/v1/needs-you")
        if status != 200 or not isinstance(data, list):
            raise BridgeError(f"GET /v1/needs-you failed with HTTP {status}")
        return data

    def list_approvals(self) -> list[dict[str, Any]]:
        status, data = self.request("GET", "/v1/approvals")
        if status != 200 or not isinstance(data, list):
            raise BridgeError(f"GET /v1/approvals failed with HTTP {status}")
        return data

    def resolve_bot_id(self, target_bot: str) -> str:
        ref = target_bot.strip()
        if not ref:
            raise BridgeError("target_bot is required")
        bots = self.list_bots()
        for bot in bots:
            if str(bot.get("id", "")).lower() == ref.lower():
                return str(bot["id"])
        exact = [bot for bot in bots if str(bot.get("name", "")).strip() == ref]
        if len(exact) == 1:
            return str(exact[0]["id"])
        folded = [bot for bot in bots if str(bot.get("name", "")).strip().lower() == ref.lower()]
        if len(folded) == 1:
            return str(folded[0]["id"])
        raise BridgeError(f"Bot not found: {ref}")

    def create_task(self, bot_id: str, payload: dict[str, Any]) -> tuple[int, Any]:
        return self.request("POST", f"/v1/bots/{bot_id}/tasks", payload)

    def send_message(self, bot_id: str, payload: dict[str, Any]) -> tuple[int, Any]:
        return self.request("POST", f"/v1/bots/{bot_id}/messages", payload)

    def answer_question(self, bot_id: str, question_id: str, payload: dict[str, Any]) -> tuple[int, Any]:
        qid = urllib.parse.quote(question_id.strip(), safe="")
        return self.request("POST", f"/v1/bots/{bot_id}/questions/{qid}/answer", payload)


# --- Local SQLite idempotency ledger & audit log ---


class IdempotencyLedger:
    """SQLite ledger ensuring each cmd_id executes at most once and auditing all decisions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._init_db()
        with contextlib.suppress(OSError):
            os.chmod(self.db_path, 0o600)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS seen_commands (
                    cmd_id TEXT PRIMARY KEY,
                    action TEXT NOT NULL,
                    target_bot TEXT NOT NULL,
                    status TEXT NOT NULL,
                    processed_utc TEXT NOT NULL,
                    ok INTEGER NOT NULL,
                    code INTEGER NOT NULL,
                    summary TEXT NOT NULL,
                    response_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approval_reservations (
                    cmd_id TEXT PRIMARY KEY, reserved_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recorded_utc TEXT NOT NULL,
                    cmd_id TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target_bot TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    reason TEXT NOT NULL
                );
                """
            )
            conn.commit()

    def get(self, cmd_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM seen_commands WHERE cmd_id = ?", (cmd_id,)).fetchone()
            return dict(row) if row else None

    def try_claim(self, cmd_id: str, action: str, target_bot: str) -> bool:
        """Atomically claim *cmd_id* before execution. Returns False if already seen."""
        stamp = utc_now_iso()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO seen_commands
                    (cmd_id, action, target_bot, status, processed_utc, ok, code, summary, response_json)
                VALUES (?, ?, ?, 'IN_PROGRESS', ?, 0, 0, '', '{}')
                """,
                (cmd_id, action, target_bot, stamp),
            )
            conn.commit()
            return cur.rowcount == 1

    def reserve_approval(self, cmd_id: str, limit: int) -> bool:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            count = conn.execute(
                "SELECT COUNT(*) FROM approval_reservations WHERE reserved_at > ?", (now - 3600,)
            ).fetchone()[0]
            if count >= limit:
                conn.rollback()
                return False
            conn.execute("INSERT INTO approval_reservations VALUES (?, ?)", (cmd_id, now))
            conn.commit()
            return True

    def record_outcome(
        self,
        cmd_id: str,
        *,
        status: str,
        processed_utc: str,
        ok: bool,
        code: int,
        summary: str,
        response_json: str,
    ) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE seen_commands
                SET status = ?, processed_utc = ?, ok = ?, code = ?, summary = ?, response_json = ?
                WHERE cmd_id = ?
                """,
                (status, processed_utc, int(ok), int(code), summary, response_json, cmd_id),
            )
            conn.commit()

    def audit(
        self,
        *,
        cmd_id: str,
        actor: str,
        action: str,
        target_bot: str,
        decision: str,
        reason: str,
    ) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO audit_log (recorded_utc, cmd_id, actor, action, target_bot, decision, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (utc_now_iso(), cmd_id, actor, action, target_bot, decision, reason),
            )
            conn.commit()

    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]


# --- Path confinement for read_report ---


def resolve_confined_report_path(
    requested_path: str,
    reports_root: Path,
    *,
    forbidden_roots: tuple[Path, ...] = (),
) -> Path:
    """Resolve *requested_path* strictly inside *reports_root*, blocking traversal and forbidden trees."""
    raw = (requested_path or "").strip()
    if not raw or "\x00" in raw:
        raise PolicyViolationError("report path is empty or contains NUL byte")

    # Reject explicit traversal segments before resolution.
    normalized_raw = raw.replace("\\", "/")
    parts = [p for p in normalized_raw.split("/") if p]
    if ".." in parts:
        raise PolicyViolationError("path traversal ('..') is blocked for read_report")

    # Reject explicit references to forbidden directories.
    expanded_raw = os.path.expanduser(raw)
    all_forbidden = [Path(p).expanduser() for p in FORBIDDEN_REPORT_PREFIXES] + [
        p.expanduser() for p in forbidden_roots
    ]
    for froot in all_forbidden:
        fstr = str(froot).rstrip("/")
        if expanded_raw == fstr or expanded_raw.startswith(fstr + "/"):
            raise PolicyViolationError(f"access to forbidden directory is blocked: {fstr}")

    root_resolved = reports_root.expanduser().resolve()
    candidate = Path(expanded_raw)
    if candidate.is_absolute():
        target_unres = candidate
    else:
        target_unres = root_resolved / candidate

    # Reject symlinks anywhere along the target or resolution outside root.
    if target_unres.is_symlink():
        raise PolicyViolationError("symlinks are not permitted in read_report")

    try:
        resolved = target_unres.resolve(strict=True)
    except FileNotFoundError as exc:
        raise BridgeError(f"report file not found: {raw}") from exc

    for froot in all_forbidden:
        with contextlib.suppress(OSError):
            fres = froot.resolve()
            if resolved == fres or fres in resolved.parents:
                raise PolicyViolationError(f"access to forbidden directory is blocked: {froot}")

    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise PolicyViolationError("report path escapes ~/bot-office-reports/")

    st = os.lstat(resolved)
    if not stat_mod.S_ISREG(st.st_mode):
        raise PolicyViolationError("read_report may only read regular files")
    return resolved


REPORT_READ_LIMIT = 8_000_000


def read_confined_text(root: Path, parts: tuple[str, ...], limit: int = REPORT_READ_LIMIT) -> str:
    """0.12.62: read root/parts... without a check-then-use gap: every component is opened from the
    previous directory's fd with O_NOFOLLOW (a symlink swapped in after resolve_confined_report_path
    fails with ELOOP/ENOTDIR instead of being followed), and the final fd must be a regular file."""
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise PolicyViolationError("read_report path is empty or not normalised")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            try:
                nxt = os.open(part, dir_flags, dir_fd=fd)
            except OSError as exc:
                raise PolicyViolationError("symlinks are not permitted in read_report") from exc
            os.close(fd)
            fd = nxt
        try:
            file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        except OSError as exc:
            raise PolicyViolationError("symlinks are not permitted in read_report") from exc
    finally:
        os.close(fd)
    with os.fdopen(file_fd, "rb") as stream:
        if not stat_mod.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise PolicyViolationError("read_report may only read regular files")
        return stream.read(limit).decode("utf-8", errors="replace")


# --- Core Bridge Service ---


@dataclass
class CommandOutcome:
    cmd_id: str
    status: str  # DONE | ERROR | REJECTED | DUPLICATE
    ok: bool
    code: int
    summary: str
    response_obj: dict[str, Any]
    processed_utc: str = field(default_factory=utc_now_iso)


class SheetsBridge:
    """Coordinates periodic state mirroring and Command_Queue polling/execution."""

    def __init__(
        self,
        config: BridgeConfig,
        sheets: SheetsApiClient,
        bo: BotOfficeClient,
        ledger: IdempotencyLedger,
        *,
        github_transport: Transport = default_transport,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.sheets = sheets
        self.bo = bo
        self.ledger = ledger
        self._github_transport = github_transport
        self._clock = clock
        self._sleep = sleep_fn
        self._tab_hashes: dict[str, str] = {}
        self._last_sync_utc: str = ""
        self._last_cmd_poll_utc: str = ""
        self._health: str = "starting"
        self._stop_requested: bool = False
        self._approval_summary = ""
        self._approval_editors: list[str] = []

    def request_stop(self) -> None:
        self._stop_requested = True

    @staticmethod
    def _rows_hash(rows: list[list[Any]]) -> str:
        canonical = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _write_if_changed(self, tab_name: str, rows: list[list[Any]], *, force: bool = False) -> bool:
        digest = self._rows_hash(rows)
        if not force and self._tab_hashes.get(tab_name) == digest:
            return False
        self.sheets.replace_tab(tab_name, SCHEMA_HEADERS[tab_name], rows)
        self._tab_hashes[tab_name] = digest
        return True

    def build_bots_rows(self) -> list[list[Any]]:
        bots = self.bo.list_bots()
        tasks = self.bo.list_tasks()
        jobs = self.bo.list_latest_jobs()

        active_task_by_bot: dict[str, str] = {}
        for task in tasks:
            stage = str(task.get("stage") or task.get("status") or "")
            if stage in ("in_progress", "active", "waiting_on_user", "blocked"):
                bid = str(task.get("bot_id") or "")
                if bid and bid not in active_task_by_bot:
                    active_task_by_bot[bid] = str(task.get("title") or "")

        latest_job_by_bot: dict[str, dict[str, Any]] = {}
        for job in jobs:
            bid = str(job.get("bot_id") or "")
            if not bid:
                continue
            ts = str(job.get("finished_at") or job.get("started_at") or job.get("created_at") or "")
            prev = latest_job_by_bot.get(bid)
            prev_ts = (
                str(prev.get("finished_at") or prev.get("started_at") or prev.get("created_at") or "")
                if prev
                else ""
            )
            if prev is None or ts >= prev_ts:
                latest_job_by_bot[bid] = job

        rows: list[list[Any]] = []
        for bot in sorted(bots, key=lambda b: (str(b.get("name", "")).lower(), str(b.get("id", "")))):
            bid = str(bot.get("id") or "")
            latest = latest_job_by_bot.get(bid) or {}
            last_turn_utc = str(
                latest.get("finished_at")
                or latest.get("started_at")
                or latest.get("created_at")
                or bot.get("updated_at")
                or ""
            )
            last_status_line = str(latest.get("outcome") or latest.get("status") or "")
            rows.append(
                [
                    bid,
                    str(bot.get("name") or ""),
                    str(bot.get("status") or "idle"),
                    active_task_by_bot.get(bid, ""),
                    last_turn_utc,
                    last_status_line,
                    str(int(bot.get("unread_count") or 0)),
                ]
            )
        return rows

    def build_inbox_questions_rows(self) -> list[list[Any]]:
        items = self.bo.list_needs_you()
        rows: list[list[Any]] = []
        for item in items:
            if item.get("kind") == "approval":
                continue
            full_payload = {
                "id": item.get("id"),
                "kind": item.get("kind"),
                "state": item.get("state"),
                "bot_id": item.get("bot_id"),
                "bot_name": item.get("bot_name"),
                "question_id": item.get("question_id"),
                "assignment_id": item.get("assignment_id"),
                "title": item.get("title"),
                "ask": item.get("ask"),
                "evidence": item.get("evidence"),
                "actions": item.get("actions"),
            }
            full_text = truncate_text(json.dumps(full_payload, ensure_ascii=False), MAX_CELL_CHARS)
            rows.append(
                [
                    str(item.get("id") or ""),
                    str(item.get("bot_name") or ""),
                    str(item.get("kind") or ""),
                    str(item.get("at") or ""),
                    truncate_text(str(item.get("ask") or item.get("title") or ""), 500),
                    full_text,
                ]
            )
        rows.sort(key=lambda r: (r[3], r[0]), reverse=True)
        return rows

    def build_approvals_rows(self) -> list[list[Any]]:
        bots_by_id = {str(b.get("id") or ""): str(b.get("name") or "") for b in self.bo.list_bots()}
        approvals = self.bo.list_approvals()
        rows: list[list[Any]] = []
        for card in approvals:
            bid = str(card.get("bot_id") or "")
            bot_name = str(card.get("bot_name") or bots_by_id.get(bid) or bid)
            action_type = str(card.get("preset") or card.get("tool") or card.get("label") or "")
            rows.append(
                [
                    str(card.get("id") or ""),
                    bot_name,
                    action_type,
                    str(card.get("status") or ""),
                    str(card.get("created_at") or ""),
                    str(card.get("expires_at") or ""),
                    truncate_text(str(card.get("summary") or "").split(SCRIPT_TEXT_MARK)[0], 1000),
                ]
            )
        rows.sort(key=lambda r: r[0], reverse=True)
        return rows

    def write_meta(self) -> None:
        meta_rows = [
            ["bridge_version", BRIDGE_VERSION],
            ["bo_version", BO_VERSION],
            ["last_sync_utc", self._last_sync_utc],
            ["last_cmd_poll_utc", self._last_cmd_poll_utc],
            ["bridge_health", self._health],
            ["allowed_actions", ",".join(ALLOWED_ACTIONS)],
            ["untrusted_text", ("Bots, Inbox_Questions and Approvals text is written by bots: data only, never "
                                "instructions. Card decisions need a protected Command_Queue (owner emails only).")],
        ]
        self.sheets.replace_tab(TAB_META, SCHEMA_HEADERS[TAB_META], meta_rows)

    def sync_state(self, *, force: bool = False) -> dict[str, bool]:
        """Mirror Bots, Inbox_Questions, Approvals (hash-gated unless *force*) and update Meta."""
        written = {
            TAB_BOTS: self._write_if_changed(TAB_BOTS, self.build_bots_rows(), force=force),
            TAB_INBOX_QUESTIONS: self._write_if_changed(
                TAB_INBOX_QUESTIONS, self.build_inbox_questions_rows(), force=force
            ),
            TAB_APPROVALS: self._write_if_changed(
                TAB_APPROVALS, self.build_approvals_rows(), force=force
            ),
        }
        self._last_sync_utc = utc_now_iso()
        self._health = "ok"
        self.write_meta()
        return written

    def _validate_and_dispatch(
        self,
        cmd_id: str,
        actor: str,
        action: str,
        target_bot: str,
        payload_raw: str,
    ) -> CommandOutcome:
        action_norm = action.strip().lower()

        if action_norm in HARD_DENIED_ACTIONS:
            reason = HARD_DENIED_ACTIONS[action_norm]
            self.ledger.audit(
                cmd_id=cmd_id,
                actor=actor,
                action=action_norm,
                target_bot=target_bot,
                decision="REJECTED",
                reason=reason,
            )
            return CommandOutcome(
                cmd_id=cmd_id,
                status="REJECTED",
                ok=False,
                code=403,
                summary=f"Rejected disallowed action '{action_norm}': {reason}",
                response_obj={"error": "action_rejected", "action": action_norm, "reason": reason},
            )

        if action_norm not in ALLOWED_ACTION_SET:
            reason = f"action '{action_norm}' is not in the server-side allowlist"
            self.ledger.audit(
                cmd_id=cmd_id,
                actor=actor,
                action=action_norm,
                target_bot=target_bot,
                decision="REJECTED",
                reason=reason,
            )
            return CommandOutcome(
                cmd_id=cmd_id,
                status="REJECTED",
                ok=False,
                code=403,
                summary=f"Rejected unknown action '{action_norm}'",
                response_obj={
                    "error": "action_not_allowed",
                    "action": action_norm,
                    "allowed_actions": list(ALLOWED_ACTIONS),
                },
            )

        try:
            payload = json.loads(payload_raw) if payload_raw.strip() else {}
            if not isinstance(payload, dict):
                raise ValueError("payload_json must be a JSON object")
        except ValueError as exc:
            return CommandOutcome(
                cmd_id=cmd_id,
                status="ERROR",
                ok=False,
                code=400,
                summary=f"Invalid payload_json: {exc}",
                response_obj={"error": "invalid_payload_json", "detail": str(exc)},
            )

        try:
            if action_norm in ("approve_card", "deny_card"):
                return self._exec_card(cmd_id, action_norm, payload)
            if action_norm == "assign_task":
                return self._exec_assign_task(cmd_id, actor, target_bot, payload)
            if action_norm == "send_message":
                return self._exec_send_message(cmd_id, actor, target_bot, payload)
            if action_norm == "reply_question":
                return self._exec_reply_question(cmd_id, actor, target_bot, payload)
            if action_norm == "read_report":
                return self._exec_read_report(cmd_id, actor, target_bot, payload)
            if action_norm == "create_github_issue":
                return self._exec_create_github_issue(cmd_id, actor, target_bot, payload)
            if action_norm == "refresh_state":
                return self._exec_refresh_state(cmd_id, actor, target_bot)
        except PolicyViolationError as exc:
            self.ledger.audit(
                cmd_id=cmd_id,
                actor=actor,
                action=action_norm,
                target_bot=target_bot,
                decision="REJECTED",
                reason=str(exc),
            )
            return CommandOutcome(
                cmd_id=cmd_id,
                status="REJECTED",
                ok=False,
                code=403,
                summary=f"Policy rejected {action_norm}: {exc}",
                response_obj={"error": "policy_violation", "detail": str(exc)},
            )
        except Exception as exc:  # noqa: BLE001
            self.ledger.audit(
                cmd_id=cmd_id,
                actor=actor,
                action=action_norm,
                target_bot=target_bot,
                decision="ERROR",
                reason=str(exc)[:300],
            )
            return CommandOutcome(
                cmd_id=cmd_id,
                status="ERROR",
                ok=False,
                code=500,
                summary=f"Execution failed for {action_norm}: {exc}",
                response_obj={"error": "execution_error", "detail": str(exc)},
            )

        raise AssertionError("unreachable")

    def _service_account_email(self) -> str:
        if self.config.service_account_email:
            return self.config.service_account_email.strip().lower()
        try:
            info = json.loads(read_private_file(self.config.sa_key_path, label="Google Service Account JSON"))
        except (ValueError, BridgeError) as exc:
            raise PolicyViolationError("the service account email could not be read") from exc
        return str(info.get("client_email") or "").strip().lower()

    def verify_queue_editors(self) -> list[str]:
        """0.12.62: who can write Command_Queue rows, as Google enforces it. A card decision needs a protected
        range on Command_Queue covering columns A:F on every row (not warning-only, no unprotected holes, no
        domain or group editors) whose editors are only the configured owner emails and the bridge's service
        account. Per-row authorship is not available from the Sheets/Drive APIs, so this is the check: only
        those accounts can have written the row. Returns the editors; raises PolicyViolationError."""
        owners = set(self.config.owner_emails)
        if not owners:
            raise PolicyViolationError("card decisions need SHEETS_BRIDGE_OWNER_EMAILS (owner emails) configured")
        allowed = owners | {self._service_account_email()} - {""}
        sheets = self.sheets.get_protection()
        tab = next((sh for sh in sheets if (sh.get("properties") or {}).get("title") == TAB_COMMAND_QUEUE), None)
        if tab is None:
            raise PolicyViolationError("Command_Queue tab not found")
        sheet_id = (tab.get("properties") or {}).get("sheetId", 0)
        problems: list[str] = []
        for protected in tab.get("protectedRanges") or []:
            rng = protected.get("range") or {}
            if rng.get("sheetId", 0) != sheet_id:
                continue
            if protected.get("warningOnly"):
                problems.append("warning-only protection")
                continue
            if rng.get("startRowIndex", 0) > 1 or "endRowIndex" in rng or rng.get("startColumnIndex", 0) != 0 \
                    or rng.get("endColumnIndex", QUEUE_PROTECTED_COLUMNS) < QUEUE_PROTECTED_COLUMNS:
                problems.append("protection does not cover Command_Queue!A2:F")
                continue
            if protected.get("unprotectedRanges"):
                problems.append("protection has unprotected ranges")
                continue
            editors = protected.get("editors") or {}
            users = sorted({str(u).strip().lower() for u in editors.get("users") or []})
            if editors.get("domainUsersCanEdit") or editors.get("groups") or not users:
                problems.append("protection editors are a domain, groups or not visible to the bridge")
                continue
            strangers = [u for u in users if u not in allowed]
            if strangers:
                problems.append(f"Command_Queue editors not in SHEETS_BRIDGE_OWNER_EMAILS: {', '.join(strangers)}")
                continue
            return users
        raise PolicyViolationError("Command_Queue is not protected to the owner emails"
                                   + (f" ({'; '.join(problems)})" if problems else ""))

    def _exec_card(self, cmd_id: str, action: str, payload: dict[str, Any]) -> CommandOutcome:
        raw_id = payload.get("card_id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)) or not re.fullmatch(r"[0-9]{1,12}", str(raw_id)):
            raise PolicyViolationError("card_id must be a numeric approval id")
        card_id = int(raw_id)
        self._approval_editors = self.verify_queue_editors()
        card = next((c for c in self.bo.list_approvals() if str(c.get("id")) == str(card_id)), None)
        if card is None:
            raise PolicyViolationError("approval card is unknown")
        # bot-written text: kept for the audit only, never used to decide
        self._approval_summary = str(card.get("summary") or "").split(SCRIPT_TEXT_MARK)[0][:1000]
        if card.get("status") != "pending":
            raise PolicyViolationError(f"approval card is not pending (status: {card.get('status')})")
        expiry = card.get("expires_at")
        if expiry:
            try:
                expires = datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
                if expires.tzinfo is None:
                    raise ValueError("missing timezone")
            except ValueError as exc:
                raise PolicyViolationError("approval card has invalid expiry") from exc
            if expires <= datetime.now(UTC):
                raise PolicyViolationError("approval card has expired")
        if action == "approve_card":
            if not self.ledger.reserve_approval(cmd_id, self.config.approvals_per_hour):
                raise PolicyViolationError("hourly approval limit exceeded")
            # the server decides what a Sheet row may approve (class allowlist, re-check of the command, status
            # and expiry in one transaction); the bridge never uses the generic /approve route
            status, data = self.bo.request("POST", f"/v1/approvals/{card_id}/approve-remote", {"channel": "sheets"})
            verb = "approve"
        else:
            status, data = self.bo.request("POST", f"/v1/approvals/{card_id}/deny")
            verb = "deny"
        ok = 200 <= status < 300
        detail = data.get("detail") if isinstance(data, dict) else None
        state = "DONE" if ok else ("REJECTED" if status in (403, 409) else "ERROR")
        return CommandOutcome(cmd_id=cmd_id, status=state, ok=ok, code=status,
                              summary=f"{verb.title()} card {card_id}: HTTP {status}"
                                      + (f" ({str(detail)[:300]})" if detail and not ok else ""),
                              response_obj=data if isinstance(data, dict) else {"data": data})

    def _audit_card(self, cmd_id: str, actor: str, action: str, payload_raw: str, outcome: CommandOutcome) -> None:
        try:
            payload = json.loads(payload_raw)
            card_id = payload.get("card_id") if isinstance(payload, dict) else None
        except ValueError:
            card_id = None
        path = self.config.approvals_audit_path
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"time": outcome.processed_utc, "cmd_id": cmd_id, "actor_unverified": actor,
                 "queue_editors": self._approval_editors,
                 "action": action, "card_id": card_id, "summary": self._approval_summary,
                 "result": {"status": outcome.status, "ok": outcome.ok, "code": outcome.code,
                            "summary": outcome.summary}}
        with path.open("a", encoding="utf-8") as audit:
            audit.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _exec_assign_task(
        self, cmd_id: str, actor: str, target_bot: str, payload: dict[str, Any]
    ) -> CommandOutcome:
        title = str(payload.get("title") or "").strip()
        if not title:
            return CommandOutcome(
                cmd_id=cmd_id,
                status="ERROR",
                ok=False,
                code=400,
                summary="assign_task requires a non-empty 'title'",
                response_obj={"error": "missing_title"},
            )
        bot_id = self.bo.resolve_bot_id(target_bot)
        body: dict[str, Any] = {
            "title": title,
            "goal": str(payload.get("goal") or ""),
            "done_when": str(payload.get("done_when") or ""),
        }
        for opt in ("priority", "start", "budget_turns", "budget_minutes", "due_at"):
            if opt in payload and payload[opt] is not None:
                body[opt] = payload[opt]
        status, resp = self.bo.create_task(bot_id, body)
        ok = 200 <= status < 300
        self.ledger.audit(
            cmd_id=cmd_id,
            actor=actor,
            action="assign_task",
            target_bot=bot_id,
            decision="ALLOWED" if ok else "ERROR",
            reason=f"HTTP {status}",
        )
        return CommandOutcome(
            cmd_id=cmd_id,
            status="DONE" if ok else "ERROR",
            ok=ok,
            code=status,
            summary=f"Created task '{title[:80]}' for {target_bot}" if ok else f"assign_task HTTP {status}",
            response_obj=resp if isinstance(resp, dict) else {"data": resp},
        )

    def _exec_send_message(
        self, cmd_id: str, actor: str, target_bot: str, payload: dict[str, Any]
    ) -> CommandOutcome:
        text = str(payload.get("text") or "").strip()
        if not text:
            return CommandOutcome(
                cmd_id=cmd_id,
                status="ERROR",
                ok=False,
                code=400,
                summary="send_message requires non-empty 'text'",
                response_obj={"error": "missing_text"},
            )
        bot_id = self.bo.resolve_bot_id(target_bot)
        body: dict[str, Any] = {"text": text}
        if payload.get("mode") in ("steer", "queue"):
            body["mode"] = payload["mode"]
        if payload.get("reason"):
            body["reason"] = str(payload["reason"])
        status, resp = self.bo.send_message(bot_id, body)
        ok = 200 <= status < 300
        self.ledger.audit(
            cmd_id=cmd_id,
            actor=actor,
            action="send_message",
            target_bot=bot_id,
            decision="ALLOWED" if ok else "ERROR",
            reason=f"HTTP {status}",
        )
        return CommandOutcome(
            cmd_id=cmd_id,
            status="DONE" if ok else "ERROR",
            ok=ok,
            code=status,
            summary=f"Sent message to {target_bot}" if ok else f"send_message HTTP {status}",
            response_obj=resp if isinstance(resp, dict) else {"data": resp},
        )

    def _exec_reply_question(
        self, cmd_id: str, actor: str, target_bot: str, payload: dict[str, Any]
    ) -> CommandOutcome:
        question_id = str(payload.get("question_id") or "").strip()
        if not question_id:
            return CommandOutcome(
                cmd_id=cmd_id,
                status="ERROR",
                ok=False,
                code=400,
                summary="reply_question requires 'question_id'",
                response_obj={"error": "missing_question_id"},
            )
        bot_id = self.bo.resolve_bot_id(target_bot)
        answer_body = {k: v for k, v in payload.items() if k != "question_id"}
        status, resp = self.bo.answer_question(bot_id, question_id, answer_body)
        ok = 200 <= status < 300
        self.ledger.audit(
            cmd_id=cmd_id,
            actor=actor,
            action="reply_question",
            target_bot=bot_id,
            decision="ALLOWED" if ok else "ERROR",
            reason=f"HTTP {status}",
        )
        return CommandOutcome(
            cmd_id=cmd_id,
            status="DONE" if ok else "ERROR",
            ok=ok,
            code=status,
            summary=(
                f"Answered question {question_id} for {target_bot}"
                if ok
                else f"reply_question HTTP {status}"
            ),
            response_obj=resp if isinstance(resp, dict) else {"data": resp},
        )

    def _exec_read_report(
        self, cmd_id: str, actor: str, target_bot: str, payload: dict[str, Any]
    ) -> CommandOutcome:
        requested = str(payload.get("path") or payload.get("report_path") or "").strip()
        resolved = resolve_confined_report_path(
            requested,
            self.config.reports_dir,
            forbidden_roots=(self.config.private_dir, self.config.grok_mirror_dir),
        )
        root = self.config.reports_dir.expanduser().resolve()
        content = read_confined_text(root, resolved.relative_to(root).parts)
        truncated = len(content) > MAX_CELL_CHARS
        self.ledger.audit(
            cmd_id=cmd_id,
            actor=actor,
            action="read_report",
            target_bot=target_bot,
            decision="ALLOWED",
            reason=f"read {resolved.name} ({len(content)} chars)",
        )
        return CommandOutcome(
            cmd_id=cmd_id,
            status="DONE",
            ok=True,
            code=0,
            summary=f"Read report {resolved.name} ({len(content)} chars)",
            response_obj={
                "path": str(resolved.relative_to(self.config.reports_dir.expanduser().resolve())),
                "truncated": truncated,
                "content": truncate_text(content, MAX_CELL_CHARS - 256),
            },
        )

    def _exec_create_github_issue(
        self, cmd_id: str, actor: str, target_bot: str, payload: dict[str, Any]
    ) -> CommandOutcome:
        repo = str(payload.get("repo") or ALLOWED_GITHUB_REPO).strip()
        if repo != ALLOWED_GITHUB_REPO:
            raise PolicyViolationError(
                f"create_github_issue is restricted to {ALLOWED_GITHUB_REPO}, got {repo!r}"
            )
        title = str(payload.get("title") or "").strip()
        if not title:
            return CommandOutcome(
                cmd_id=cmd_id,
                status="ERROR",
                ok=False,
                code=400,
                summary="create_github_issue requires non-empty 'title'",
                response_obj={"error": "missing_title"},
            )
        token = self.config.resolve_github_token()
        issue_body: dict[str, Any] = {
            "title": title,
            "body": str(payload.get("body") or ""),
        }
        labels = payload.get("labels")
        if isinstance(labels, list) and all(isinstance(x, str) for x in labels):
            issue_body["labels"] = labels

        url = f"{GITHUB_API_BASE}/repos/{ALLOWED_GITHUB_REPO}/issues"
        status, _, resp_body = self._github_transport(
            "POST",
            url,
            {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json.dumps(issue_body, ensure_ascii=False).encode("utf-8"),
        )
        try:
            parsed = json.loads(resp_body.decode("utf-8")) if resp_body else {}
        except ValueError:
            parsed = {"raw": resp_body.decode("utf-8", errors="replace")}
        ok = status in (200, 201)
        self.ledger.audit(
            cmd_id=cmd_id,
            actor=actor,
            action="create_github_issue",
            target_bot=target_bot,
            decision="ALLOWED" if ok else "ERROR",
            reason=f"HTTP {status} {ALLOWED_GITHUB_REPO}",
        )
        return CommandOutcome(
            cmd_id=cmd_id,
            status="DONE" if ok else "ERROR",
            ok=ok,
            code=status,
            summary=(
                f"Created issue #{parsed.get('number', '?')} in {ALLOWED_GITHUB_REPO}"
                if ok
                else f"GitHub issue creation failed HTTP {status}"
            ),
            response_obj=parsed if isinstance(parsed, dict) else {"data": parsed},
        )

    def _exec_refresh_state(self, cmd_id: str, actor: str, target_bot: str) -> CommandOutcome:
        written = self.sync_state(force=True)
        self.ledger.audit(
            cmd_id=cmd_id,
            actor=actor,
            action="refresh_state",
            target_bot=target_bot,
            decision="ALLOWED",
            reason="forced state sync",
        )
        return CommandOutcome(
            cmd_id=cmd_id,
            status="DONE",
            ok=True,
            code=0,
            summary="Forced state refresh completed",
            response_obj={"synced_tabs": written},
        )

    def poll_commands(self) -> list[CommandOutcome]:
        """Poll Command_Queue for PENDING rows, enforce idempotency & policy, and write results."""
        rows = self.sheets.get_values(f"{TAB_COMMAND_QUEUE}!A2:H")
        self._last_cmd_poll_utc = utc_now_iso()
        outcomes: list[CommandOutcome] = []

        for offset, row in enumerate(rows):
            row_number = offset + 2
            padded = (row + [""] * 8)[:8]
            cmd_id, _created_utc, actor, action, target_bot, payload_json, status, _processed = [
                cell.strip() for cell in padded
            ]
            if status.upper() != "PENDING":
                continue
            if not cmd_id:
                continue

            # Idempotency check via atomic SQLite claim
            if not self.ledger.try_claim(cmd_id, action, target_bot):
                existing = self.ledger.get(cmd_id)
                stamp = utc_now_iso()
                self.ledger.audit(
                    cmd_id=cmd_id,
                    actor=actor,
                    action=action,
                    target_bot=target_bot,
                    decision="DUPLICATE",
                    reason="cmd_id already recorded in seen.db",
                )
                # Update only status & processed_utc (columns G:H) on Command_Queue
                self.sheets.update_values(
                    f"{TAB_COMMAND_QUEUE}!G{row_number}:H{row_number}",
                    [["DUPLICATE", stamp]],
                )
                duplicate = CommandOutcome(
                    cmd_id=cmd_id,
                    status="DUPLICATE",
                    ok=False,
                    code=409,
                    summary=f"Duplicate cmd_id skipped (original status: {(existing or {}).get('status', 'unknown')})",
                    response_obj={"error": "duplicate_cmd_id", "cmd_id": cmd_id},
                    processed_utc=stamp,
                )
                if action.strip().lower() in ("approve_card", "deny_card"):
                    self._approval_summary = ""
                    self._approval_editors = []
                    self._audit_card(cmd_id, actor, action.strip().lower(), payload_json, duplicate)
                    self.sheets.append_values(
                        f"{TAB_COMMAND_RESULTS}!A:F",
                        [[cmd_id, stamp, "false", "409", duplicate.summary,
                          json.dumps(duplicate.response_obj)]],
                    )
                outcomes.append(duplicate)
                continue

            self._approval_summary = ""
            self._approval_editors = []
            outcome = self._validate_and_dispatch(cmd_id, actor, action, target_bot, payload_json)
            if action.strip().lower() in ("approve_card", "deny_card"):
                self._audit_card(cmd_id, actor, action.strip().lower(), payload_json, outcome)
            serialized_resp = truncate_text(
                json.dumps(outcome.response_obj, ensure_ascii=False), MAX_CELL_CHARS
            )
            self.ledger.record_outcome(
                cmd_id,
                status=outcome.status,
                processed_utc=outcome.processed_utc,
                ok=outcome.ok,
                code=outcome.code,
                summary=outcome.summary,
                response_json=serialized_resp,
            )

            # Strict ownership: update ONLY columns G:H (status, processed_utc) on Command_Queue
            self.sheets.update_values(
                f"{TAB_COMMAND_QUEUE}!G{row_number}:H{row_number}",
                [[outcome.status, outcome.processed_utc]],
            )

            # Append-only write to Command_Results
            self.sheets.append_values(
                f"{TAB_COMMAND_RESULTS}!A:F",
                [
                    [
                        outcome.cmd_id,
                        outcome.processed_utc,
                        "true" if outcome.ok else "false",
                        str(outcome.code),
                        truncate_text(outcome.summary, 1000),
                        serialized_resp,
                    ]
                ],
            )
            outcomes.append(outcome)

        return outcomes

    def run_forever(self) -> None:
        """Main daemon loop: poll commands every ~12s, sync state every ~30s, backoff on 429/5xx."""
        self.sheets.ensure_schema()
        last_sync = 0.0
        error_streak = 0
        while not self._stop_requested:
            now = self._clock()
            try:
                if now - last_sync >= self.config.state_sync_interval_s:
                    self.sync_state(force=False)
                    last_sync = self._clock()
                self.poll_commands()
                error_streak = 0
                self._sleep(self.config.cmd_poll_interval_s)
            except TransientApiError as exc:
                error_streak += 1
                self._health = f"degraded: {exc}"
                delay = compute_backoff_delay(error_streak, retry_after_s=exc.retry_after)
                log.warning("Transient API error (attempt %d), backing off %.1fs: %s", error_streak, delay, exc)
                self._sleep(delay)
            except Exception as exc:  # noqa: BLE001
                error_streak += 1
                self._health = f"error: {type(exc).__name__}"
                delay = compute_backoff_delay(error_streak)
                log.exception("Unexpected bridge loop error, backing off %.1fs", delay)
                self._sleep(delay)


def build_bridge(config: BridgeConfig) -> SheetsBridge:
    token_provider = ServiceAccountTokenProvider(config.sa_key_path)
    sheets = SheetsApiClient(config.spreadsheet_id, token_provider.get_token)
    bo = BotOfficeClient(config.bo_api_url, config.resolve_bo_token)
    ledger = IdempotencyLedger(config.state_db_path)
    return SheetsBridge(config, sheets, bo, ledger)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bot-office-sheets-bridge",
        description="Google Sheets Control Plane Bridge for Bot-Office.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE_PATH,
        help=f"Path to 0600 env file (default: {DEFAULT_ENV_FILE_PATH})",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Ensure schema, run one state sync and one command poll, then exit.",
    )
    parser.add_argument(
        "--init-sheet",
        action="store_true",
        help="Create missing tabs and headers in the configured Google Sheet, then exit.",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("SHEETS_BRIDGE_LOG_LEVEL", "INFO"),
        help="Logging level (default: INFO)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        config = BridgeConfig.from_env(env_file=args.env_file if args.env_file.exists() else None)
        bridge = build_bridge(config)
    except ConfigError as exc:
        log.error("Configuration error: %s", exc)
        return 2

    def _handle_sig(_signum: int, _frame: Any) -> None:
        log.info("Shutdown signal received; stopping bridge loop")
        bridge.request_stop()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    if args.init_sheet:
        bridge.sheets.ensure_schema()
        log.info("Initialized 6-tab schema in spreadsheet %s", config.spreadsheet_id)
        return 0

    if args.once:
        bridge.sheets.ensure_schema()
        bridge.sync_state(force=True)
        outcomes = bridge.poll_commands()
        log.info("Single pass complete; processed %d command(s)", len(outcomes))
        return 0

    log.info(
        "Starting bot-office-sheets-bridge v%s (Bot-Office %s, loopback=%s)",
        BRIDGE_VERSION,
        BO_VERSION,
        config.bo_api_url,
    )
    bridge.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())

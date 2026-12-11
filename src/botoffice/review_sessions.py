"""Persistent Antigravity Gemini 4 Neon reviewer and plan-hardening sessions (`bot-review`)."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import safefs
from .catalog import banned_model

EFFORT_MODELS: dict[str, str] = {
    "low": "gemini-4-neon-low",
    "medium": "gemini-4-neon-medium",
    "high": "gemini-4-neon-high",
}
VALID_KINDS: tuple[str, ...] = ("review", "plan")
DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "bot-office" / "review-sessions"
REVIEW_AUTO_COMPACT_TOKENS = 384_000
DEFAULT_TIMEOUT_SECONDS = 900
_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CONV_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{7,199}")


class ReviewSessionError(Exception):
    pass


def default_state_dir() -> Path:
    override = os.environ.get("BOT_OFFICE_REVIEW_STATE_DIR", "").strip()
    return Path(override).expanduser() if override else DEFAULT_STATE_DIR


def model_for_effort(effort: str) -> str:
    key = (effort or "medium").strip().lower()
    if key not in EFFORT_MODELS:
        raise ReviewSessionError(f"invalid effort {effort!r}; expected low, medium, or high")
    model = EFFORT_MODELS[key]
    lower = model.lower()
    if banned_model(model) or "carbon" in lower or "claude" in lower:
        raise ReviewSessionError(f"model {model!r} is not allowed")
    return model


def state_filename(kind: str, artifact: str) -> str:
    safe_kind = kind.strip().lower()
    if safe_kind not in VALID_KINDS:
        raise ReviewSessionError(f"invalid kind {kind!r}; expected review or plan")
    clean = artifact.strip()
    if not clean:
        raise ReviewSessionError("artifact must not be empty")
    digest = hashlib.sha1(clean.encode("utf-8")).hexdigest()[:10]
    slug = _SLUG_RE.sub("-", clean).strip(".-") or "artifact"
    slug = slug[:64].rstrip(".-") or "artifact"
    return f"{safe_kind}--{slug}-{digest}.json"


def state_file_for(artifact: str, kind: str = "review", state_dir: Path | None = None) -> Path:
    root = state_dir or default_state_dir()
    return root / state_filename(kind, artifact)


def load_state(path: Path) -> dict[str, Any]:
    if not safefs.is_file(path):
        return {}
    try:
        data = json.loads(safefs.read_text(path, limit=256 * 1024))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: Path, data: dict[str, Any]) -> None:
    safefs.write_text(path, json.dumps(data, indent=2) + "\n", 0o600, dir_mode=0o700)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _valid_conv(value: object) -> str | None:
    if isinstance(value, str) and _CONV_RE.fullmatch(value.strip()):
        return value.strip()
    return None


def _parse_agy_output(stdout: str) -> tuple[str | None, str, str | None]:
    """Extract ``(conversation_id, response_text, error_message)`` from ``agy --output-format json``."""
    raw = stdout.strip()
    if not raw:
        return None, "", "agy produced empty output"
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        result = parsed.get("result") if isinstance(parsed.get("result"), dict) else parsed
        conv = _valid_conv(result.get("conversation_id") or parsed.get("conversation_id"))
        status = str(result.get("status") or parsed.get("status") or "").upper()
        error = result.get("error") or parsed.get("error")
        if status == "ERROR" and not error:
            error = result.get("finished_reason") or "agy returned ERROR"
        response = result.get("response") or parsed.get("response") or result.get("text") or ""
        return conv, str(response), str(error) if error else None

    conv_id: str | None = None
    chunks: list[str] = []
    final_response: str | None = None
    error_msg: str | None = None
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        conv_id = conv_id or _valid_conv(obj.get("conversation_id"))
        step = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else None
        if step:
            conv_id = conv_id or _valid_conv(step.get("conversation_id"))
            if step.get("step_type") == "agent_response" and isinstance(step.get("text_delta"), str):
                chunks.append(step["text_delta"])
        res = obj.get("result") if isinstance(obj.get("result"), dict) else None
        if res:
            conv_id = conv_id or _valid_conv(res.get("conversation_id"))
            if str(res.get("status") or "").upper() == "ERROR":
                error_msg = str(res.get("error") or res.get("finished_reason") or "agy returned ERROR")
            if isinstance(res.get("response"), str):
                final_response = res["response"]
        elif isinstance(obj.get("response"), str):
            final_response = obj["response"]
        if isinstance(obj.get("error"), str) and obj["error"]:
            error_msg = obj["error"]
    text = final_response if final_response is not None else "".join(chunks)
    return conv_id, text, error_msg


def get_status(artifact: str, *, kind: str = "review", state_dir: Path | None = None) -> dict[str, Any]:
    path = state_file_for(artifact, kind=kind, state_dir=state_dir)
    data = load_state(path)
    if not data:
        return {"exists": False, "artifact": artifact, "kind": kind, "state_file": str(path)}
    return {**data, "exists": True, "state_file": str(path)}


def reset_state(artifact: str, *, kind: str = "review", state_dir: Path | None = None) -> dict[str, Any]:
    path = state_file_for(artifact, kind=kind, state_dir=state_dir)
    removed = False
    if safefs.is_file(path) or safefs.exists(path):
        safefs.unlink(path)
        removed = True
    return {"reset": True, "removed": removed, "artifact": artifact, "kind": kind, "state_file": str(path)}


def run_review(
    artifact: str,
    prompt: str,
    *,
    effort: str = "medium",
    kind: str = "review",
    cwd: Path | str | None = None,
    reset: bool = False,
    state_dir: Path | None = None,
    executable: str | None = None,
    runner=subprocess.run,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Run one round of a persistent Gemini 4 Neon review/plan-hardening session."""
    if not prompt or not prompt.strip():
        raise ReviewSessionError("prompt must not be empty")
    norm_effort = (effort or "medium").strip().lower() or "medium"
    model = model_for_effort(norm_effort)
    path = state_file_for(artifact, kind=kind, state_dir=state_dir)
    existing = {} if reset else load_state(path)
    existing_conv = _valid_conv(existing.get("conversation_id"))
    existing_round = existing.get("round") if isinstance(existing.get("round"), int) else 0

    if existing_conv:
        stored_cwd = existing.get("cwd")
        run_cwd = Path(stored_cwd) if isinstance(stored_cwd, str) and stored_cwd else Path(cwd or Path.cwd()).resolve()
    else:
        run_cwd = Path(cwd or Path.cwd()).resolve()

    agy_bin = executable or shutil.which("agy") or "agy"
    argv = [agy_bin, "-p", prompt]
    if existing_conv:
        argv += ["--conversation", existing_conv]
    argv += ["--model", model, "--output-format", "json", "--dangerously-skip-permissions"]

    env = dict(os.environ)
    env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] = str(REVIEW_AUTO_COMPACT_TOKENS)

    try:
        proc = runner(
            argv,
            cwd=str(run_cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReviewSessionError(f"failed to run agy: {exc}") from exc

    stdout_text = proc.stdout or ""
    conv_id, response, parse_error = _parse_agy_output(stdout_text)
    conv_id = conv_id or existing_conv
    if proc.returncode != 0 or parse_error or not conv_id:
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0 and not stdout_text.strip() and stderr:
            detail = stderr
        else:
            detail = parse_error or stderr or stdout_text.strip() or f"agy exited with status {proc.returncode}"
        raise ReviewSessionError(detail)

    round_num = existing_round + 1 if existing_conv else 1
    history = list(existing.get("history") or []) if existing_conv else []
    now = _now_iso()
    history.append({"round": round_num, "effort": norm_effort, "at": now, "ok": True})
    state = {
        "artifact": artifact,
        "kind": kind,
        "effort": norm_effort,
        "model": model,
        "conversation_id": conv_id,
        "round": round_num,
        "cwd": str(run_cwd),
        "updated_at": now,
        "history": history,
    }
    save_state(path, state)
    return {
        "ok": True,
        **state,
        "response": response,
        "state_file": str(path),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bot-review",
        description="Persistent Gemini 4 Neon reviewer and plan-hardening session manager.",
    )
    parser.add_argument("--artifact", required=True, help="Artifact identifier or path to scope the session.")
    parser.add_argument("--effort", default="medium", choices=("low", "medium", "high"), help="Gemini 4 Neon effort level.")
    parser.add_argument("--kind", default="review", choices=VALID_KINDS, help="Session kind: review or plan.")
    parser.add_argument("--cwd", default=None, help="Working directory for a new session (default: current directory).")
    parser.add_argument("--reset", action="store_true", help="Forget any saved conversation and start fresh at round 1.")
    parser.add_argument("--status", action="store_true", help="Print stored session state JSON without running agy.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print structured JSON output.")
    parser.add_argument("--state-dir", default=None, help="Override session state directory.")
    parser.add_argument("--prompt-file", default=None, help="Read prompt text from a file.")
    parser.add_argument("prompt", nargs="?", default=None, help="Review/hardening prompt (or pass via stdin/--prompt-file).")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    state_dir = Path(args.state_dir).expanduser() if args.state_dir else None

    try:
        if args.status:
            info = get_status(args.artifact, kind=args.kind, state_dir=state_dir)
            print(json.dumps(info, indent=2))
            return 0

        prompt_text = args.prompt
        if prompt_text is None and args.prompt_file:
            try:
                prompt_text = Path(args.prompt_file).read_text(encoding="utf-8")
            except OSError as exc:
                raise ReviewSessionError(f"could not read prompt file: {exc}") from exc
        if prompt_text is None and not sys.stdin.isatty():
            prompt_text = sys.stdin.read()

        if args.reset and (prompt_text is None or not prompt_text.strip()) and not args.prompt_file:
            info = reset_state(args.artifact, kind=args.kind, state_dir=state_dir)
            if args.as_json:
                print(json.dumps(info, indent=2))
            else:
                print(f"Reset {args.kind} session for {args.artifact}.")
            return 0

        if prompt_text is None or not prompt_text.strip():
            raise ReviewSessionError("prompt is required (pass positional PROMPT, --prompt-file, or stdin)")

        result = run_review(
            args.artifact,
            prompt_text,
            effort=args.effort,
            kind=args.kind,
            cwd=args.cwd,
            reset=args.reset,
            state_dir=state_dir,
        )
    except ReviewSessionError as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"bot-review: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        text = result.get("response") or ""
        print(text, end="" if text.endswith("\n") else "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

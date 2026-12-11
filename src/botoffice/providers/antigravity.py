from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path

from .. import compaction, isolation, safefs, smart_compact
from ..catalog import banned_model, effective_effort, valid_model_id
from ..domain import Job
from ..slash import decode_slash
from .cli import NEEDS_LOGIN_TERMS, CliAdapter, archive_session


_HUMAN_MODEL_RE = re.compile(r"^(.+?)\s*\((Low|Medium|High|XHigh|Max)\)$", re.I)
_SLUG_EFFORT_RE = re.compile(r"^(.+?)-(low|medium|high|xhigh|max)$", re.I)
_HUMAN_BASE_MAP = {
    "gemini-4-neon": "Gemini 4 Neon",
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
}


def _effort_label(effort: str | None) -> str:
    low = (effort or "").strip().lower()
    if low == "low":
        return "Low"
    if low in ("high", "xhigh", "max"):
        return "High"
    return "Medium"


def _slug_to_human_base(slug: str) -> str:
    key = slug.strip().lower()
    if key in _HUMAN_BASE_MAP:
        return _HUMAN_BASE_MAP[key]
    return " ".join(part if any(ch.isdigit() for ch in part) else part.capitalize() for part in slug.split("-"))


def _is_banned_value(value: str) -> bool:
    if banned_model(value):
        return True
    slug = re.sub(r"[\s.]+", "-", re.sub(r"[()]", "", value.strip().lower())).strip("-")
    return bool(slug and banned_model(slug))


def _normalize_orchestrator_member(
    raw: object,
    default_base: str,
    default_effort_label: str,
    effort_override: object = None,
) -> tuple[str, str, str]:
    """Return ``(human_label, base_name, effort_label)`` for an orchestrator planner/executor."""
    eff_override = _effort_label(effort_override) if isinstance(effort_override, str) and effort_override.strip() else None
    fallback_effort = eff_override or default_effort_label
    fallback = (f"{default_base} ({fallback_effort})", default_base, fallback_effort)
    if raw is None:
        return fallback
    if not isinstance(raw, str):
        return fallback
    text = raw.strip()
    if not text or text.startswith("-") or _is_banned_value(text):
        return fallback
    if match := _HUMAN_MODEL_RE.fullmatch(text):
        base_raw, eff_raw = match.group(1).strip(), match.group(2)
        if _is_banned_value(base_raw):
            return fallback
        base = _slug_to_human_base(base_raw) if "-" in base_raw and " " not in base_raw else base_raw
        effort = eff_override or _effort_label(eff_raw)
        return f"{base} ({effort})", base, effort
    if not valid_model_id(text):
        return fallback
    if match := _SLUG_EFFORT_RE.fullmatch(text):
        base_slug, eff_raw = match.group(1), match.group(2)
        if _is_banned_value(base_slug):
            return fallback
        base = _slug_to_human_base(base_slug)
        effort = eff_override or _effort_label(eff_raw)
        return f"{base} ({effort})", base, effort
    base = _slug_to_human_base(text)
    return f"{base} ({fallback_effort})", base, fallback_effort


class AntigravityAdapter(CliAdapter):
    name = "antigravity"
    label = "Antigravity"
    executables = ("agy",)
    status_args = ("models",)
    list_models_args = ("models",)
    confine_home = False

    def _status_from_output(self, output: str, returncode: int) -> str:
        if any(term in output for term in NEEDS_LOGIN_TERMS) or "please sign in" in output:
            return "needs_login"
        if returncode == 0 and output.strip():
            return "ok"
        return "error"

    supports_resume = True
    tracks_tools = True
    STABLE_MARKER = ".stable"
    ORCHESTRATOR_NEON_MODEL = "gemini-pro-orchestrator-neon"
    ORCHESTRATOR_NEON_LABEL = "Orchestrator (Neon)"
    DEFAULT_ORCHESTRATOR_PLANNER = "gemini-4-neon-medium"
    DEFAULT_ORCHESTRATOR_EXECUTOR = "gemini-4-hydrogen-medium"
    DEFAULT_ORCHESTRATOR_PLANNER_BASE = "Gemini 4 Neon"
    DEFAULT_ORCHESTRATOR_EXECUTOR_BASE = "Gemini 4 Hydrogen"
    ORCHESTRATOR_CONFIG_FILE = "antigravity-orchestrator.json"

    def _orchestrator_settings(self, workspace: Path, job: Job | None, model: str | None) -> str | None:
        if model != self.ORCHESTRATOR_NEON_MODEL:
            return None
        effort_label = _effort_label(self._job_effort(job))
        p_raw: object = None
        e_raw: object = None
        p_eff: object = None
        e_eff: object = None
        effort_by_base: dict[str, object] = {}
        if job is not None and job.bot_id is not None:
            raw = safefs.read_text(self._bot_dir(workspace, job) / self.ORCHESTRATOR_CONFIG_FILE, default="", limit=4096)
            if raw:
                with contextlib.suppress(ValueError):
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        orch = data.get("orchestrator") if isinstance(data.get("orchestrator"), dict) else data
                        p_raw = orch.get("planner", data.get("planner"))
                        e_raw = orch.get("executor", data.get("executor"))
                        p_eff = orch.get("planner_effort", data.get("planner_effort"))
                        e_eff = orch.get("executor_effort", data.get("executor_effort"))
                        raw_map = orch.get("effortByBase")
                        if isinstance(raw_map, dict):
                            effort_by_base = raw_map
        planner_label, planner_base, planner_effort = _normalize_orchestrator_member(
            p_raw,
            self.DEFAULT_ORCHESTRATOR_PLANNER_BASE,
            effort_label,
            p_eff if p_eff is not None else effort_by_base.get(self.DEFAULT_ORCHESTRATOR_PLANNER_BASE),
        )
        executor_label, executor_base, executor_effort = _normalize_orchestrator_member(
            e_raw,
            self.DEFAULT_ORCHESTRATOR_EXECUTOR_BASE,
            effort_label,
            e_eff if e_eff is not None else effort_by_base.get(self.DEFAULT_ORCHESTRATOR_EXECUTOR_BASE),
        )
        return json.dumps(
            {
                "model": self.ORCHESTRATOR_NEON_LABEL,
                "orchestrator": {
                    "planner": planner_label,
                    "executor": executor_label,
                    "effortByBase": {
                        planner_base: planner_effort,
                        executor_base: executor_effort,
                    },
                },
            },
            separators=(",", ":"),
        )

    def _tool_signal(self, obj):
        step = obj.get("step_update")
        if obj.get("event") != "step_update" or not isinstance(step, dict) or step.get("step_type") != "tool":
            return None
        key = str(step.get("step_id") or step.get("id") or step.get("tool_name") or "")
        return ("end" if step.get("state") == "DONE" else "start"), key

    def _can_resume(self, job) -> bool:
        # a conversation is bound to the directory it was created in, so resuming needs the stable
        # per-bot working directory; restricted bots keep the job workspace and start fresh each turn
        return super()._can_resume(job) and self._full_access(job)

    def _stable_dir(self, workspace: Path, job: Job | None) -> Path | None:
        if not self._can_resume(job):
            return None
        directory = self._bot_dir(workspace, job) / "antigravity-workspace"
        # shared tree: created and marked without following a planted link; isolated, it is sticky
        # like a job workspace, so the bot (the CLI's user) works in it but cannot swap .agents/hooks.json
        safefs.mkdir(directory, isolation.workspace_mode())
        marker = directory / self.STABLE_MARKER
        if not safefs.is_file(marker):
            safefs.unlink(marker)  # a planted link is removed, never followed
            safefs.touch(marker)
        return directory

    def _cwd(self, workspace: Path, job: Job | None = None) -> Path:
        return self._stable_dir(workspace, job) or workspace

    def _env(self, workspace: Path | None = None, job: Job | None = None) -> dict[str, str]:
        env = super()._env(workspace, job)
        if job is not None and job.provider == self.name:
            bot_dir = self._bot_dir(workspace, job) if workspace is not None and job.bot_id is not None else None
            defer_until = None
            if bot_dir is not None:
                state = smart_compact.read_state(bot_dir)
                if state.get("engine") == self.name:
                    defer_until = state.get("defer_until_tokens")
            observed = self._observed_window(workspace, job) if workspace is not None else None
            limit = compaction.effective_agy_compact_limit(
                bot_dir,
                self._job_model(job),
                bot_name=job.bot_name,
                app_admin=getattr(job, "app_admin", False),
                observed_window=observed,
                defer_until=defer_until,
            )
            env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] = str(limit)
        return env

    def _prepare_session(self, workspace: Path, job: Job) -> None:
        if not self._can_resume(job):
            return
        bot_dir = self._bot_dir(workspace, job)
        if not compaction.is_long_context_bot(job.bot_name, app_admin=getattr(job, "app_admin", False)):
            saved = self._saved_session(workspace, job)
            state = smart_compact.read_state(bot_dir)
            last_assignment_id = state.get("last_assignment_id")
            prompt_head = (job.prompt or "").lstrip()
            new_task_prompt = prompt_head.startswith(("Start assignment", "New assignment", "Work on assignment"))
            same_assignment = (
                job.assignment_id is not None
                and bool(last_assignment_id)
                and str(job.assignment_id) == str(last_assignment_id)
            )
            different_assignment = (
                job.assignment_id is not None
                and bool(last_assignment_id)
                and str(job.assignment_id) != str(last_assignment_id)
            )
            if saved and not same_assignment and (
                different_assignment
                or (job.assignment_id is not None and job.assignment_turn == 1)
                or (new_task_prompt and job.assignment_turn in (None, 1))
            ):
                with contextlib.suppress(OSError):
                    self.reset_session(bot_dir, tag="new-task")
                smart_compact.forget_session(bot_dir)
        if job.assignment_id is not None:
            smart_compact.record_assignment(bot_dir, str(job.assignment_id))

    def _saved_session(self, workspace: Path, job: Job) -> str | None:
        session = super()._saved_session(workspace, job)
        if session and not safefs.is_file(self._bot_dir(workspace, job) / "antigravity-workspace" / self.STABLE_MARKER):
            # saved before the stable directory existed: that conversation is bound to an old job
            # directory, so keep the pointer for audit and start a fresh conversation
            with contextlib.suppress(OSError):
                archive_session(self._bot_dir(workspace, job), self.name, "cwd-migrate")
            self._stable_dir(workspace, job)
            return None
        return session

    def _exec_args(self, workspace: Path, job: Job | None = None, session: str | None = None) -> list[str]:
        if job is not None and job.gate_command:
            # 0.11.0 action gate: PreToolUse hook in the job workspace (the CLI's cwd)
            # in the CLI's working directory (the stable per-bot dir for resumable bots, 0.10.6)
            self._write_json(self._cwd(workspace, job) / ".agents" / "hooks.json", {"hooks": {"PreToolUse": [
                {"matcher": "*", "hooks": [{"type": "command", "command": job.gate_command, "timeout": 30}]}]}})
        prompt = job.prompt if job is not None else ""
        if self._stable_dir(workspace, job) and not (job is not None and (decode_slash(job.slash) or {}).get("mode") == "raw"):
            prompt = (f"This turn's job directory is {workspace}. Read "
                      f"{workspace / ('prompt-resume.txt' if session else 'prompt.txt')} and follow it; reply.txt, "
                      "history.md and the other files it names are in that job directory. Where it says the "
                      f"current directory, use {workspace}: the shell starts in a different folder, so cd there "
                      "or use absolute paths.")
        args = [
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            *(["--dangerously-skip-permissions"] if self._full_access(job) else ["--mode", "accept-edits"]),
        ]
        if session:
            args += ["--conversation", session]
        model = self._job_model(job)
        settings_json = self._orchestrator_settings(workspace, job, model)
        if settings_json:
            args += ["--settings", settings_json]
        elif model:
            args += ["--model", model]
        effort = None if settings_json else effective_effort(self.name, model, self._job_effort(job))
        if effort:
            args += ["--effort", effort]
        return args

    def _stdin(self, job: Job) -> bytes | None:
        return None

    def _steer_exec_args(self, workspace: Path, job: Job, session: str | None) -> list[str]:
        args = self._exec_args(workspace, job, session)
        args[args.index("-p") + 1] = job.prompt  # the steering text itself, not the pointer
        return args

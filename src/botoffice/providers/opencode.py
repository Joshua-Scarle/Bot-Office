from __future__ import annotations

import os
import re
import time
from pathlib import Path

from .. import failures
from ..catalog import DEFAULT_MODELS, model_error, parse_model_listing
from ..domain import Job
from ..slash import decode_slash
from .base import RunResult
from .cli import EXIT_IDLE, CliAdapter

# 1.2.15: the long options `opencode run --help` lists (read once per installed binary)
_RUN_FLAG = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*")


class OpenCodeAdapter(CliAdapter):
    """Run the official OpenCode CLI; session IDs are not credentials."""

    name = "opencode"
    label = "OpenCode"
    executables = ("opencode",)
    status_args = ("auth", "list")
    # `opencode models` prints one provider/model id per line (no chat run)
    list_models_args = ("models",)
    confine_home = False
    # OpenCode 1.19.5 `run -s <session>` hangs without output (and a session stays bound to its
    # first directory), so every turn is a fresh session carrying the compact handoff context
    # (scheduler: engines that cannot resume). No session id is saved.
    supports_resume = False
    # A message sent while OpenCode works steers it by restart (0.11.7, CliAdapter.steering "restart"):
    # the run is interrupted and started again as the same job with the same flags, the job's prompt,
    # a note of the steps it had taken (text and tool calls from its stream) and the message. Because
    # `run -s` cannot be used, no session is resumed and the model keeps only that note, not its context.
    # a hung run prints nothing at all: stop it instead of waiting for the job timeout
    idle_timeout: float | None = 60.0
    # 1.2.15: OpenCode 2.x dropped `run --dir`, `--variant` and `--command` (they now fail with
    # "Unrecognized flag"). The flags of the installed `opencode run` are read from its --help
    # (cached per binary, read again when the binary changes) and the run is built for that version;
    # on 2.x the effort is not sent (see _exec_args).
    # No answer from --help keeps the 1.x flags, as before.
    _run_flags: tuple[object, frozenset[str]] | None = None
    run_help_timeout: float = 15.0
    _run_help_missed: tuple[object, float] | None = None  # no usable --help: asked again after 10 min

    def _remember_models(self, output: str) -> None:
        models = [(mid, label) for mid, label in parse_model_listing(output) if not model_error(self.name, mid)]
        if models:
            self._models_cache = (time.monotonic(), models)

    def _auth_env(self) -> dict[str, str]:
        # Pass provider API-key environment variables directly to the official CLI.
        return {key: value for key, value in os.environ.items() if key.endswith("_API_KEY")}

    async def login_status(self) -> str:
        if not self.enabled:
            return "disabled"
        if not self.executable:
            return "error"
        # Auth may also be supplied to the CLI by its provider environment.
        # A model run is the authoritative authentication check.
        return "ok"

    def _binary_stamp(self) -> object:
        try:
            info = os.stat(self.executable or "")
        except OSError:
            return None
        return (self.executable, info.st_mtime_ns, info.st_size)

    async def _load_run_flags(self) -> frozenset[str]:
        stamp = self._binary_stamp()
        if self._run_flags is not None and self._run_flags[0] == stamp:
            return self._run_flags[1]
        missed = self._run_help_missed
        if missed is not None and missed[0] == stamp and time.monotonic() - missed[1] < 600:
            return frozenset()
        got = await self.capture_bytes(("run", "--help"), timeout=self.run_help_timeout)
        flags: frozenset[str] = frozenset()
        if got is not None:
            _code, out, err = got
            flags = frozenset(_RUN_FLAG.findall((out + b"\n" + err).decode(errors="replace")))
        if "--format" in flags:  # a real help text: keep it for this binary
            self._run_flags = (stamp, flags)
            return flags
        self._run_help_missed = (stamp, time.monotonic())
        return frozenset()

    def _known_flags(self) -> frozenset[str]:
        return self._run_flags[1] if self._run_flags is not None else frozenset()

    def _env(self, workspace: Path | None = None, job: Job | None = None) -> dict[str, str]:
        env = super()._env(workspace, job)
        if workspace is not None:
            # OpenCode 2.x takes the project from the working directory (and reads PWD); without
            # --dir an inherited PWD would point it at the controller's own directory
            env["PWD"] = str(self._cwd(workspace, job))
        return env

    def _exec_args(self, workspace: Path, job: Job | None = None, session: str | None = None) -> list[str]:
        assert job is not None
        flags = self._known_flags()
        legacy = not flags or "--dir" in flags  # 1.x, or a version we could not read: the old flags
        model = self._job_model(job) or DEFAULT_MODELS[self.name]
        effort = self._job_effort(job)
        variant_flag = legacy or "--variant" in flags
        # 2.x takes a variant only as part of the model id (provider/model#variant), and a model
        # without that variant fails the whole run ("Variant unavailable", provider.no-route; e.g.
        # opencode-go/deepseek-v4.1-flash has none). `opencode models` does not say which variants a
        # model has, so on 2.x the effort is not sent (the model runs with its own default).
        args = ["run", "--format", "json", "-m", model]
        if legacy:
            args.extend(["--dir", str(workspace)])
        elif "--standalone" in flags:
            # 2.x: a private server for this run, not the shared background service (which would
            # mix up jobs and ignore this run's environment)
            args.append("--standalone")
        if self._full_access(job):
            args.append("--auto")
        if effort and variant_flag:
            args.extend(["--variant", effort])
        prompt = job.prompt
        if job.attachment_paths:
            if legacy or "--file" in flags:
                args.extend(f"--file={path}" for path in job.attachment_paths)
            else:
                listed = "\n".join(f"- {path}" for path in job.attachment_paths)
                prompt = f"{prompt}\n\nAttached files (read them from disk):\n{listed}"
        turn = decode_slash(job.slash)
        if turn and turn["mode"] == "command":
            if legacy or "--command" in flags:
                # 0.11.14: `opencode run --command <name> <args>`; the job prompt is the arguments
                args.extend(["--command", turn["name"]])
                args.extend(["--", prompt] if prompt.strip() else [])
                return args
            # 2.x has no --command: send the command as the message text
            prompt = f"/{turn['name']} {prompt}".rstrip()
        args.extend(["--", prompt])
        return args

    def _stdin(self, job: Job) -> None:
        return None

    def _hooked(self, job) -> bool:
        return False  # no hook mechanism: the PATH shims in bin/ guard git, gh, curl and wget

    def _failed(self, code, stderr, parser, error=None):
        if code == EXIT_IDLE:
            return super()._failed(code, stderr, parser, self._idle_message())
        error = error or parser.error or stderr.decode(errors="replace").strip()
        kind = failures.classify(error, code)
        if kind != failures.USAGE_LIMIT and any(term in error.lower() for term in ("auth", "credential", "api key", "login")):
            return RunResult("needs_login", exit_code=code, error="OpenCode authentication failed; run opencode auth login or configure the provider", final_text=parser.final_text, failure_kind=failures.AUTH)
        return super()._failed(code, stderr, parser, error or "OpenCode run failed")

    async def run(self, job: Job, workspace: Path, log_path: Path, timeout: int) -> RunResult:
        if not self.enabled:
            return RunResult("failed", error="OpenCode provider is disabled")
        if not self.executable:
            return RunResult("failed", error="OpenCode executable not found on PATH")
        await self._load_run_flags()
        return await super().run(job, workspace, log_path, timeout)

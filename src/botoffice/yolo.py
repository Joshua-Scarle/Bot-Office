"""Owner-controlled approval mode and its append-only audit."""
import json
import re
from pathlib import Path

from . import failures
from .store import now


def enabled(store, bot_id=None):
    if store.get_meta("approval_mode") == "yolo":
        return True
    bot = store.get_bot(bot_id) if bot_id else None
    return bool(bot and bot.approval_mode == "yolo")


def audit(store, job, action, preset, reason):
    # Tool payloads may contain file contents, messages, or environment values. Only shell
    # command text is eligible; here-documents and assignments are never copied verbatim.
    command = action.command if action.tool.lower() in ("bash", "shell", "exec_command", "run_shell_command") else ""
    if "<<" in command or "\n" in command:
        command = "[command omitted: multiline or here-document]"
    command = re.sub(r'\b([A-Za-z_][A-Za-z_0-9]*)=(?:"[^"]*"|\'[^\']*\'|[^\s;]+)', r'\1=[redacted]', command)
    row = {"time": now().isoformat(), "bot": str(job.bot_id) if job.bot_id else None,
           "job": str(job.id), "tool": failures.redact(action.tool)[:80],
           "command": failures.redact(command)[:200], "ask_class": failures.redact(preset or "")[:80],
           "reason": failures.redact(reason)[:200]}
    with getattr(store, "yolo_audit_path", Path(store.path).parent / "yolo-audit.jsonl").open("a", encoding="utf-8") as output:
        output.write(json.dumps(row, ensure_ascii=False) + "\n")


def count(store):
    path = getattr(store, "yolo_audit_path", Path(store.path).parent / "yolo-audit.jsonl")
    try:
        with path.open(encoding="utf-8") as source:
            return sum(1 for _ in source)
    except FileNotFoundError:
        return 0


def hard_stop(action):
    """Keep the particularly sensitive GitHub operations closed in YOLO."""
    command = action.command.lower()
    words = set(re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", action.tool).lower()))
    if words & {"github", "gitlab", "git"}:
        if (words & {"secret", "secrets", "administration", "settings", "ruleset", "protection"} or
                (words & {"repository", "repo"} and words & {"delete", "remove", "destroy", "archive", "transfer", "edit"})):
            return "GitHub repository administration or secrets"
    if re.search(r'\bgh\s+(?:repo\s+(?:delete|edit|rename|archive|unarchive|transfer)|secret\s+(?:set|delete|remove))\b', command):
        return "GitHub repository administration or secrets"
    if re.search(r'(?:/repos/[^\s/]+/[^\s/]+/(?:actions/secrets|dependabot/secrets|codespaces/secrets|rulesets|branches/[^\s/]+/protection|hooks|keys|collaborators)|deleterepository|repositoryruleset|branchprotectionrule)', command):
        return "GitHub repository administration or secrets"
    if re.search(r'(?:-x\s*delete|--(?:request|method)(?:=|\s+)delete|\bdelete\s*\()', command) and re.search(r'(?:^|[ /])repos/[^\s/]+/[^\s/?]+(?:[\s?\"\']|$)', command):
        return "GitHub repository deletion"
    data = action.data if isinstance(action.data, dict) else {}
    if action.tool == "GitPush":
        for update in data.get("updates", []):
            if isinstance(update, dict):
                ref = str(update.get("remote_ref", "")).lower()
                remote = str(update.get("remote_sha", ""))
                if (ref in ("refs/heads/master", "refs/heads/main") or ref.startswith("refs/heads/release")) and remote and set(remote) != {"0"} and update.get("fast_forward") is not True:
                    return "force-push to a protected branch"
    if re.search(r'\bgit\b.*\bpush\b', command) and re.search(r'(?:--force(?:-with-lease|-if-includes)?\b|(?:^|\s)-[a-z]*f[a-z]*\b|\+[^\s:]*:)', command) and re.search(r'\b(?:master|main|release(?:[/-][\w.-]+)?)\b', command):
        return "force-push to a protected branch"
    return None

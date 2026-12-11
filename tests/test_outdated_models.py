"""1.0.20.5 (Dec 5 2026 usage audit): outdated and banned models are refused.

claude-fable-5-1 is outdated (Fable 5.2 replaces it) and the Gemini 4 Carbon family / plain
gemini-pro-orchestrator are retired (use Neon/Hydrogen). The catalog refuses them as a bot's model, and the
gate refuses (a never decision, no card) any shell command that starts an agent CLI on one, including through a
delegated script such as run-r9.sh."""
from contextlib import closing

import pytest

from botoffice import catalog, policy
from test_policy_0_12_49_deploy_allow import github, home, office, run  # noqa: F401  shared gate fixtures

BANNED = ["claude-fable-5-1", "CLAUDE-FABLE-5-1", "claude-fable-5-1[1m]", "gemini-4-carbon", "gemini-4-carbon-high",
          "gemini-4-carbon-medium", "gemini-pro-orchestrator", "gemini-pro-orchestrator-carbon"]
CURRENT = ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-10", "gemini-4-neon-medium",
           "gemini-4-hydrogen-medium", "gemini-pro-orchestrator-neon", "gemini-pro-orchestrator-argon",
           "gemini-3.8-flash-high"]


# --- catalog ---

@pytest.mark.parametrize("model", BANNED)
@pytest.mark.parametrize("engine", ["claude", "antigravity", "cursor"])
def test_model_error_refuses_banned_models(engine, model):
    error = catalog.model_error(engine, model)
    assert error and ("outdated" in error or "Carbon" in error)


@pytest.mark.parametrize("model", ["anthropic/claude-fable-5-1", "google/gemini-4-carbon-high"])
def test_a_provider_prefix_does_not_hide_a_banned_model(model):
    assert catalog.model_error("opencode", model)


@pytest.mark.parametrize("model", CURRENT + [None, ""])
def test_model_error_allows_current_models(model):
    assert catalog.model_error("claude", model) is None
    assert catalog.model_error("antigravity", model) is None


def test_error_names_the_replacement():
    assert "claude-fable-5-2" in catalog.model_error("claude", "claude-fable-5-1")
    assert "Neon" in catalog.model_error("antigravity", "gemini-pro-orchestrator")


def test_static_catalog_offers_fable_5_2_not_5_1():
    ids = [model_id for model_id, _ in catalog.STATIC_MODELS["claude"]]
    assert "claude-fable-5-2" in ids and "claude-fable-5-1" not in ids
    assert all(catalog.banned_model(m) is None for models in catalog.STATIC_MODELS.values() for m, _ in models)
    assert all(catalog.banned_model(m) is None for m in catalog.DEFAULT_MODELS.values())


def test_opencode_rule_still_applies():
    assert catalog.model_error("opencode", "big-pickle") == "OpenCode models must be provider/model, e.g. opencode/big-pickle"
    assert catalog.model_error("opencode", "opencode/big-pickle") is None


# --- policy: agent CLIs launched on a banned model ---

LAUNCHES = [
    "claude -p hi --model claude-fable-5-1",
    "claude -m claude-fable-5-1 -p hi",
    "claude --model=claude-fable-5-1 -p hi",
    "/home/ubuntu/.local/bin/claude --model claude-fable-5-1",
    "opencode run -m anthropic/claude-fable-5-1 'do it'",
    "agy --model gemini-4-carbon-high -p hi",
    "agy --model gemini-pro-orchestrator -p hi",
    "M=claude-fable-5-1; claude --model $M -p hi",
    "nohup timeout 600 claude --model claude-fable-5-1 -p hi > out.log 2>&1 &",
    "bash -c 'claude --model claude-fable-5-1 -p hi'",
    "systemd-run --user --unit r9 bash -c 'agy --model gemini-pro-orchestrator -p x'",
    "python3 -c \"import subprocess; subprocess.run(['claude', '--model', 'claude-fable-5-1'])\"",
]
ALLOWED = [
    "claude -p hi --model claude-fable-5-2",
    "claude -p hi --model claude-opus-5-5",
    "agy --model gemini-4-neon-medium -p hi",
    "agy --model gemini-pro-orchestrator-neon -p hi",
    "agy --model gemini-pro-orchestrator-argon -p hi",
    "opencode run -m opencode/big-pickle hi",
    "echo 'claude --model claude-fable-5-1'",
    "git commit -m 'refuse claude-fable-5-1'",
    "grep -rn claude-fable-5-1 src",
    "sed -i s/claude-fable-5-1/claude-fable-5-2/ run-r9.sh",
    "python3 -c \"print('gemini-4-carbon-high')\"",
]


def _scope(tmp_path):
    return policy.Scope(workspace=str(tmp_path), cwd=str(tmp_path), work_roots=(str(tmp_path),), home=str(tmp_path))


@pytest.mark.parametrize("command", LAUNCHES)
def test_banned_model_launch_is_refused(tmp_path, command):
    assert "never allowed" in policy.banned_model_launch(command, _scope(tmp_path))


@pytest.mark.parametrize("command", ALLOWED)
def test_current_models_and_prose_pass(tmp_path, command):
    assert policy.banned_model_launch(command, _scope(tmp_path)) is None


def test_a_delegated_script_cannot_bypass_the_ban(tmp_path):
    (tmp_path / "run-r9.sh").write_text("#!/bin/bash\nset -e\nMODEL=claude-fable-5-1\n"
                                        "claude -p \"$(cat brief.md)\" --model $MODEL > r9.log\n")
    (tmp_path / "ok.sh").write_text("#!/bin/bash\nclaude -p hi --model claude-fable-5-2\n# claude-fable-5-1 is gone\n")
    scope = _scope(tmp_path)
    for command in ("bash run-r9.sh", "./run-r9.sh", f"sh {tmp_path}/run-r9.sh", "source run-r9.sh",
                    f"systemd-run --user --unit r9 {tmp_path}/run-r9.sh", "nohup bash run-r9.sh &"):
        assert "run-r9.sh" in (policy.banned_model_launch(command, scope) or ""), command
    for command in ("bash ok.sh", "cat run-r9.sh", "less run-r9.sh", "vim run-r9.sh"):
        assert policy.banned_model_launch(command, scope) is None, command


# --- the gate: a never decision with no card ---

def _count(office):
    with closing(office["gate"].store._connect()) as db:
        return db.execute("SELECT count(*) FROM approvals").fetchone()[0]


@pytest.mark.parametrize("command", LAUNCHES[:7])
def test_gate_denies_with_no_card(office, command):
    job, workspace = office["jobs"]["other"]
    before = _count(office)
    result = office["gate"].decide(job, {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": workspace})
    assert (result.decision, result.effect, result.preset, result.approval_id) == ("deny", "never", "banned-model", None)
    assert "never allowed" in result.reason
    assert _count(office) == before


def test_gate_never_precedes_a_saved_allow_rule(office):
    from botoffice.rules import Action

    gate = office["gate"]
    job, workspace = office["jobs"]["other"]
    gate.add_rule(bot_id=None, effect="allow", kind="shell", pattern=".*", scope="all")
    command = "claude -p hi --model claude-fable-5-1"
    action = Action(tool="Bash", command=command, cwd=workspace, data={"command": command})
    for source in ("chat", "routine", "wakeup", "inbox"):
        effect, preset, _ = gate.evaluate(job.model_copy(update={"source": source}), action)
        assert (effect, preset) == ("never", "banned-model")


@pytest.mark.parametrize("command", ["claude -p hi --model claude-fable-5-2",
                                     "agy --model gemini-pro-orchestrator-neon -p hi"])
def test_gate_does_not_refuse_current_models(office, command):
    job, workspace = office["jobs"]["other"]
    result = office["gate"].decide(job, {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": workspace})
    assert result.preset != "banned-model"


# --- 1.0.20.6 review fixes ---

# must-fix 1: an explicit model on POST /v1/jobs (or turns.create_job) cannot be a banned one

@pytest.mark.parametrize("provider,model", [("claude", "claude-fable-5-1"), ("antigravity", "gemini-4-carbon-high"),
                                            ("antigravity", "gemini-pro-orchestrator")])
def test_post_job_refuses_a_banned_model(settings, provider, model):
    from fastapi.testclient import TestClient
    from botoffice.api import create_app
    from botoffice.providers.fake import FakeAdapter

    headers = {"Authorization": "Bearer test-token"}
    with TestClient(create_app(settings, {"codex": FakeAdapter(), provider: FakeAdapter()})) as client:
        refused = client.post("/v1/jobs", json={"prompt": "hi", "provider": provider, "model": model}, headers=headers)
        assert refused.status_code == 400 and ("outdated" in refused.text or "Carbon" in refused.text)
        current = "claude-fable-5-2" if provider == "claude" else "gemini-4-neon-medium"
        ok = client.post("/v1/jobs", json={"prompt": "hi", "provider": provider, "model": current}, headers=headers)
        assert ok.status_code == 201 and ok.json()["model"] == current


def test_turns_create_job_refuses_an_explicit_banned_model(settings):
    from fastapi.testclient import TestClient
    from botoffice.api import create_app
    from botoffice.providers.fake import FakeAdapter
    from botoffice.turns import TurnError

    with TestClient(create_app(settings, {"codex": FakeAdapter(), "claude": FakeAdapter()})) as client:
        turns = client.app.state.scheduler.turns
        with pytest.raises(TurnError, match="outdated"):
            turns.create_job("hi", "claude", reason="test", model="anthropic/claude-fable-5-1")
        assert turns.create_job("hi", "claude", reason="test", model="claude-opus-5-5").model == "claude-opus-5-5"


# must-fix 2: fail closed, script indirection, shell idioms, launcher option values, inline code

def test_export_and_mid_word_variables_are_expanded(tmp_path):
    scope = _scope(tmp_path)
    for command in ("MODEL=claude-fable-5-1; claude --model=$MODEL -p hi",
                    "MODEL=claude-fable-5-1; claude --model \"anthropic/$MODEL\" -p hi",
                    "export MODEL=claude-fable-5-1; claude --model $MODEL -p hi",
                    "export MODEL=claude-fable-5-1; claude --model=${MODEL} -p hi",
                    "readonly M=gemini-4-carbon-high; agy -m $M -p hi",
                    "claude --model ${MODEL:-claude-fable-5-1} -p hi"):
        assert "never allowed" in (policy.banned_model_launch(command, scope) or ""), command
    for command in ("export MODEL=claude-fable-5-2; claude --model=$MODEL -p hi",
                    "MODEL=claude-opus-5-5; claude --model \"anthropic/$MODEL\" -p hi"):
        assert policy.banned_model_launch(command, scope) is None, command


def test_variables_reach_the_script_a_command_runs(tmp_path):
    (tmp_path / "run.sh").write_text("#!/bin/bash\nclaude -p hi --model \"$MODEL\"\n")
    scope = _scope(tmp_path)
    assert "never allowed" in (policy.banned_model_launch("MODEL=claude-fable-5-1 bash run.sh", scope) or "")
    assert "never allowed" in (policy.banned_model_launch("export MODEL=claude-fable-5-1; ./run.sh", scope) or "")
    assert policy.banned_model_launch("MODEL=claude-fable-5-2 bash run.sh", scope) is None


def test_two_level_script_indirection(tmp_path):
    (tmp_path / "run-r9.sh").write_text("#!/bin/bash\nclaude --model claude-fable-5-1 -p hi\n")
    (tmp_path / "wrapper.sh").write_text("#!/bin/bash\nset -e\nbash run-r9.sh\n")  # names no model itself
    (tmp_path / "ok-inner.sh").write_text("#!/bin/bash\nclaude --model claude-fable-5-2 -p hi\n")
    (tmp_path / "ok-wrapper.sh").write_text("#!/bin/bash\nbash ok-inner.sh\n")
    scope = _scope(tmp_path)
    assert "run-r9.sh" in (policy.banned_model_launch("bash wrapper.sh", scope) or "")
    assert "run-r9.sh" in (policy.banned_model_launch("./wrapper.sh", scope) or "")
    assert policy.banned_model_launch("bash ok-wrapper.sh", scope) is None


@pytest.mark.parametrize("command", ["bash -o pipefail run-r9.sh", "bash -O extglob run-r9.sh",
                                     "bash +o histexpand run-r9.sh", "bash -e -o pipefail run-r9.sh",
                                     "bash --rcfile /dev/null run-r9.sh",
                                     "systemd-run --user --unit claude bash run-r9.sh",
                                     "systemd-run --user -u claude ./run-r9.sh",
                                     "tmux new-session -d -s claude bash run-r9.sh",
                                     "tmux new-session -d -s r9 'bash run-r9.sh'",
                                     "screen -dmS claude bash run-r9.sh"])
def test_shell_options_and_launcher_values_do_not_hide_the_script(tmp_path, command):
    (tmp_path / "run-r9.sh").write_text("#!/bin/bash\nclaude --model claude-fable-5-1 -p hi\n")
    assert "never allowed" in (policy.banned_model_launch(command, _scope(tmp_path)) or ""), command


def test_systemd_run_unit_named_claude_with_a_current_model_passes(tmp_path):
    (tmp_path / "ok.sh").write_text("#!/bin/bash\nclaude --model claude-fable-5-2 -p hi\n")
    assert policy.banned_model_launch("systemd-run --user --unit claude bash ok.sh", _scope(tmp_path)) is None


def test_an_oversized_script_fails_closed(tmp_path):
    # parse() cannot judge text over git_guard.SCAN_LIMIT (256 KB) part by part: refuse, do not pass
    filler = "# " + "x" * 78 + "\n"
    body = "#!/bin/bash\n" + filler * (300 * 1024 // len(filler)) + "claude --model claude-fable-5-1 -p hi\n"
    (tmp_path / "big.sh").write_text(body)
    big_ok = body.replace("claude-fable-5-1", "claude-fable-5-2")
    (tmp_path / "big-ok.sh").write_text(big_ok)
    scope = _scope(tmp_path)
    assert len(body) > 256 * 1024
    assert "never allowed" in (policy.banned_model_launch("bash big.sh", scope) or "")
    assert policy.banned_model_launch("bash big-ok.sh", scope) is None


def test_an_unreadable_command_naming_a_banned_model_fails_closed(tmp_path):
    from botoffice import git_guard

    command = "claude --model claude-fable-5-1 -p '" + "x" * git_guard.SCAN_LIMIT + "'"  # too long to judge
    assert policy.parse(command, _scope(tmp_path)).unreadable
    assert "never allowed" in (policy.banned_model_launch(command, _scope(tmp_path)) or "")


@pytest.mark.parametrize("command", [
    "python3 -c \"print('claude', 'claude-fable-5-1')\"",
    "python3 -c \"import json; d=json.load(open('bots.json')); print([b for b in d if b['engine']=='claude' "
    "and b['model']=='claude-fable-5-1'])\"",
    "node -e \"console.log('agy gemini-4-carbon-high')\"",
])
def test_inline_code_without_a_process_call_is_data(tmp_path, command):
    assert policy.banned_model_launch(command, _scope(tmp_path)) is None


@pytest.mark.parametrize("command", [
    "python3 -c \"import os; os.system('claude --model claude-fable-5-1 -p hi')\"",
    "python3 -c \"import subprocess; subprocess.Popen(['agy', '-m', 'gemini-4-carbon-high'])\"",
    "node -e \"require('child_process').execSync('claude --model claude-fable-5-1 -p hi')\"",
])
def test_inline_code_that_runs_a_process_is_refused(tmp_path, command):
    assert "never allowed" in (policy.banned_model_launch(command, _scope(tmp_path)) or "")

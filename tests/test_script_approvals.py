"""C3 (security audit 2026-12-10): the hash of the script a shell command runs is part of the action fingerprint,
the card shows it, and a grant is unusable once the file changes. Fingerprints of other actions are unchanged."""
import re
from pathlib import Path

import pytest
from test_policy_2_0_12_47 import running, setup, start

from botoffice import rules as rules_mod
from botoffice import script_files
from botoffice.rules import Action, parse_event

pytestmark = pytest.mark.usefixtures("normal_permissions")

# fingerprints computed by the code of the base commit (98ad0de) BEFORE this change: existing grants stay valid
KNOWN = [
    (Action(tool="Bash", command="curl -sS -X POST http://192.0.2.1:9/e2e", cwd="/srv/ws",
            data={"command": "curl -sS -X POST http://192.0.2.1:9/e2e"}),
     "b469af530db2ea2b05ba724cfbcb117877ac069fa76427779f8c15c82b5f006a"),
    (Action(tool="Bash", command="python3 -c 'print(1)'", cwd="/srv/ws"),
     "6ee9b6ecf6f017ba4cf3f2bc00cd2fa8588c8822b3a449ddd096d2b5f14c0066"),
    (Action(tool="Write", paths=["/srv/ws/a.txt"], data={"file_path": "/srv/ws/a.txt", "content": "x"}),
     "9369364b934fffe2e415a3c9b1dc613b81adbb17308dee352bd70d0065d25cad"),
    (parse_event({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                  "tool_input": {"command": "ls -la /nonexistent-dir/run.sh && echo hi"}, "cwd": "/srv/ws"}),
     "e198eb9fc3d2d7919c5134d75e9a380f537c46e6c6adad412e0a9c0bc06da0bd"),
]


@pytest.mark.parametrize("action,expected", KNOWN)
def test_fingerprints_of_non_script_actions_are_unchanged(action, expected):
    assert action.fingerprint == expected


def test_a_binary_program_path_is_not_a_script(tmp_path):
    binary = tmp_path / "tool"
    binary.write_bytes(b"\x7fELF" + bytes(100))
    binary.chmod(0o755)
    action = parse_event({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                          "tool_input": {"command": f"{binary} --x"}, "cwd": str(tmp_path)})
    assert action.script_sha256 == "" and action.script_issue == ""
    assert parse_event({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                        "tool_input": {"command": "/usr/bin/env true"}, "cwd": "/"}).script_sha256 == ""


def event(command, cwd):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


@pytest.mark.parametrize("command", ["python3 run.py", "bash run.sh", "python3 -u run.py --flag x", "./run.sh",
                                     "source run.sh", ". ./run.sh", "cd sub && true; python3 run.py",
                                     "FOO=1 python3 run.py", "env X=1 python3 run.py"])
def test_the_script_hash_is_in_the_fingerprint(tmp_path, command):
    (tmp_path / "run.py").write_text("print('one')\n")
    (tmp_path / "run.sh").write_text("#!/bin/sh\necho one\n")
    (tmp_path / "run.sh").chmod(0o755)
    (tmp_path / "sub").mkdir()
    first = parse_event(event(command, tmp_path))
    assert re.fullmatch(r"[0-9a-f]{64}", first.script_sha256)
    again = parse_event(event(command, tmp_path))
    assert again.fingerprint == first.fingerprint
    (tmp_path / "run.py").write_text("print('two')\n")
    (tmp_path / "run.sh").write_text("#!/bin/sh\necho two\n")
    changed = parse_event(event(command, tmp_path))
    assert changed.fingerprint != first.fingerprint and changed.script_sha256 != first.script_sha256


def test_inline_code_and_missing_files_have_no_script(tmp_path):
    for command in ("python3 -c 'print(1)'", "bash -c 'echo hi'", "python3 missing.py", "python3 -m http.server",
                    "echo run.py", "python3 $SCRIPT"):
        action = parse_event(event(command, tmp_path))
        assert action.script_sha256 == "" and action.script_issue == "", command


def test_card_shows_hash_and_bounded_text(tmp_path, monkeypatch):
    (tmp_path / "big.py").write_text("x = 1\n" * 2000)
    action = parse_event(event("python3 big.py", tmp_path))
    card = action.script_card()
    assert action.script_sha256 in card and "x = 1" in card
    assert len(card) < script_files.SHOW_LIMIT + 400 and "cut" in card
    (tmp_path / "bin.py").write_bytes(b"\0\1\2")
    assert "binary or empty" in parse_event(event("python3 bin.py", tmp_path)).script_card()


def test_unreadable_script_is_stated_and_still_specific(tmp_path):
    f = tmp_path / "secret.py"
    f.write_text("print(1)\n")
    f.chmod(0)
    try:
        action = parse_event(event("python3 secret.py", tmp_path))
        if "could not be read" not in action.script_issue:   # running as root: unreadable does not happen
            pytest.skip("file readable anyway")
        assert action.script_sha256 == "" and "not checked" in action.script_card()
        other = tmp_path / "other"
        other.mkdir()
        g = other / "secret.py"
        g.write_text("print(2)\n")
        g.chmod(0)
        assert parse_event(event("python3 secret.py", other)).fingerprint != action.fingerprint
    finally:
        f.chmod(0o600)


def test_oversized_script_is_stated(tmp_path, monkeypatch):
    monkeypatch.setattr(script_files, "HASH_LIMIT", 10)
    (tmp_path / "huge.py").write_text("print('a long script')\n")
    action = parse_event(event("python3 huge.py", tmp_path))
    assert action.script_sha256 == "" and "too large" in action.script_issue
    assert "not checked" in action.script_card() and action.script_marker


# ---- the decision: a grant is used only while the file is unchanged ----

def ask_gate(tmp_path):
    store, bot, rules = setup(tmp_path / "db")
    rules.add_rule(bot_id=None, effect="ask", kind="shell", pattern=r"run\.py")
    return store, bot, rules


def test_grant_is_unusable_after_the_script_changes(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    script = work / "run.py"
    script.write_text("print('approved')\n")
    store, bot, rules = ask_gate(tmp_path)
    origin = running(store, bot)
    asked = rules.decide(origin, event("python3 run.py", work))
    assert asked.decision == "deny" and asked.approval_id
    card = rules.get(asked.approval_id)["summary"]
    assert "sha256" in card and "print('approved')" in card
    approved = rules.approve(asked.approval_id)
    resume = start(store, approved["resume_job_id"])
    # the file is as approved: the grant is used
    assert rules.decide(resume, event("python3 run.py", work)).decision == "allow"
    # a second resume with a CHANGED file: no grant, a new card
    asked2 = rules.decide(running(store, bot), event("python3 run.py", work))
    script.write_text("print('swapped after approval')\n")
    approved2 = rules.approve(asked2.approval_id)
    script.write_text("print('swapped again')\n")
    resume2 = start(store, approved2["resume_job_id"])
    after = rules.decide(resume2, event("python3 run.py", work))
    assert after.decision == "deny" and after.approval_id not in (None, asked2.approval_id)


def test_the_gate_does_not_hash_what_does_not_ask(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "other.py").write_text("print(1)\n")
    store, bot, rules = ask_gate(tmp_path)
    assert rules.decide(running(store, bot), event("python3 other.py", work)).decision == "allow"


# ---- builders and the workspace case ----

def test_every_shell_builder_goes_through_attach_script():
    src = Path(rules_mod.__file__).read_text()
    for builder in ('Action(tool="Bash"', "Action(tool=tool, command=command", "part_action = ", "return attach_script("):
        idx = [m.start() for m in re.finditer(re.escape(builder), src)]
        assert idx, builder
        for i in idx:
            assert "attach_script(" in src[max(0, i - 40):i + 260], (builder, src[i:i + 120])


def test_the_ticket_check_builder_hashes_the_script(tmp_path):
    (tmp_path / "run.py").write_text("print(1)\n")
    action = rules_mod.attach_script(Action(tool="Bash", command="python3 run.py", cwd=str(tmp_path),
                                            data={"command": "python3 run.py"}))
    assert action.script_sha256


def test_script_in_a_per_turn_workspace_fails_closed_on_resume(tmp_path):
    """The script lives in the job's own workspace (%W-renamed): the resume turn has a new workspace. With the file
    copied there the grant still matches; without it the hash is absent, the fingerprint differs: a new card."""
    ws1, ws2, ws3 = (tmp_path / n for n in ("ws1", "ws2", "ws3"))
    for ws in (ws1, ws2, ws3):
        ws.mkdir()
    (ws1 / "run.py").write_text("print(1)\n")
    (ws2 / "run.py").write_text("print(1)\n")        # copied unchanged
    first = parse_event(event(f"python3 {ws1}/run.py", ws1))
    first.workspace = str(ws1)
    same = parse_event(event(f"python3 {ws2}/run.py", ws2))
    same.workspace = str(ws2)
    missing = parse_event(event(f"python3 {ws3}/run.py", ws3))
    missing.workspace = str(ws3)
    assert first.script_sha256 and first.fingerprint == same.fingerprint
    assert missing.script_sha256 == "" and missing.fingerprint != first.fingerprint

"""0.12.48 Grok Bot parity (policy.py, docs/permissions.md), with Bot-Office's extra guardrails.

1. Issue comments, new issues and issue edits/close/reopen on the owner's OWN PRIVATE repos need no card
   (gh issue ..., gh api POST/PATCH issues endpoints). Lock, unlock, delete, transfer, pin, unpin, develop,
   DELETE, and any issue write on a public, another owner's, unknown or unverified repo keep the card.
2. Adding the status:ready-to-deploy label asks (class post) on any repo, and no saved allow rule opens it.
3. `deploy_prod.py --dry-run` (directly or via python/bash) needs no card; any other deploy run keeps it.
"""
import os
import subprocess
from contextlib import closing

import pytest

from botoffice import git_guard, policy
from botoffice.rules import Action, Rules
from botoffice.store import JobStore

OWN = "acme"


@pytest.fixture(autouse=True)
def visibility(monkeypatch):
    table = {("acme", "app"): "private", ("acme", "office"): "public", ("acme", "tools"): "internal",
             ("someone-else", "lib"): "public", ("someone-else", "priv"): "private"}
    monkeypatch.setattr(git_guard, "visibility_lookup", lambda owner, repo: table.get((owner, repo)))
    monkeypatch.setattr(git_guard, "default_lookup", lambda owner, repo: "main")
    monkeypatch.setattr(policy, "owner_lookup", lambda: "acme")
    return table


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})


def _clone(path, *remotes):
    path.mkdir()
    _git("init", "-q", "-b", "feature/x", cwd=path)
    for name, url in remotes:
        _git("remote", "add", name, url, cwd=path)
    return str(path)


@pytest.fixture
def office(tmp_path):
    store = JobStore(tmp_path / "data" / "db.sqlite3")
    bot = store.create_bot("MPG Data Pipeline Engineer (BO)", "", "claude", None)
    live = tmp_path / "live"
    live.mkdir()
    _git("init", "-q", "-b", "master", cwd=live)
    gate = Rules(store, workspaces=live / "data" / "workspaces")
    gate.live_root = str(live)
    job = store.create("work", "claude", bot_id=bot.id, source="chat")
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(job.id),))
    workspace = live / "data" / "workspaces" / str(job.id)
    workspace.mkdir(parents=True)
    private = f"https://github.com/{OWN}/app.git"
    resolved = _clone(tmp_path / "resolved", ("origin", private))
    _git("config", "remote.origin.gh-resolved", "base", cwd=resolved)
    return {"gate": gate, "store": store, "bot": bot, "job": store.get(job.id), "ws": str(workspace),
            "repo": _clone(tmp_path / "wt", ("origin", private)),
            "public": _clone(tmp_path / "pub", ("origin", f"https://github.com/{OWN}/office.git")),
            "fork": _clone(tmp_path / "fork", ("origin", private), ("upstream", "https://github.com/acme/office.git")),
            "resolved": resolved, "tmp": tmp_path}


def judge(office, command, cwd=None):
    action = Action(tool="Bash", command=command, cwd=cwd or office["ws"], paths=[], data={"command": command},
                    workspace=office["ws"])
    return office["gate"].evaluate(office["job"], action)


def verdict(office, command, cwd=None):
    return policy.judge("Bash", command, [], {}, policy.Scope(workspace=office["ws"], cwd=cwd or office["ws"],
                                                                own_owners=(OWN,)))


# --- change 1: issues on the owner's own private repos ------------------------------------------------

ISSUE_ALLOWED = [
    "gh issue comment 950 -R acme/app --body-file outbox/950-comment.md",
    "gh issue comment 950 --repo acme/app --body 'Codex review: 2 nits'",
    "gh issue comment 950 --repo=acme/app --body x",
    "gh issue create -R acme/app --title x --body y",
    "gh issue create -R acme/app --title x --body y --label bug,group:web",
    "gh issue edit 950 -R acme/app --title 'new title' --add-label group:web",
    "gh issue edit 950 -R acme/app --remove-label status:ready-to-deploy",
    "gh issue close 950 -R acme/app --comment 'done in #951'",
    "gh issue reopen 950 -R acme/app",
    "gh issue comment https://github.com/acme/app/issues/950 --body x",
    "gh -R acme/app issue comment 950 --body x",
    "gh api -X POST repos/acme/app/issues -f title=x -f body=y",
    "gh api repos/acme/app/issues -f title=x -f 'labels[]=bug'",
    "gh api -X PATCH repos/acme/app/issues/950 -f state=closed",
    "gh api --method PATCH repos/acme/app/issues/950 -f title=t",
    "gh api -X POST repos/acme/app/issues/950/comments -f body=hi",
    "gh api repos/acme/app/issues/1/comments -fbody=hi",
    "gh api -XPATCH repos/acme/app/issues/comments/1 -f body=edited",
    "gh api -X PATCH repos/{owner}/{repo}/issues/comments/1 -R acme/app -f body=edited",
    "cd ~/bo-work/x && gh issue comment 950 -R acme/app --body x",
    "sh -c \"eval 'gh issue comment 5 -R acme/app --body hi'\"",
]


@pytest.mark.parametrize("command", ISSUE_ALLOWED)
def test_issue_writes_on_own_private_repo_need_no_card(office, command):
    effect, preset, why = judge(office, command)
    assert effect == "allow", (preset, why)


def test_issue_writes_from_a_private_clone_need_no_card(office):
    for command in ("gh issue comment 5 --body x", "gh issue create --title t --body b", "gh issue close 5"):
        assert judge(office, command, cwd=office["repo"])[0] == "allow", command
    found = verdict(office, "gh issue comment 5 --body x", cwd=office["repo"])
    assert found.effect == "allow" and "owner's private repo acme/app" in found.reason


ISSUE_ASKED = [
    # public, another owner's, internal, not verified, not named
    "gh issue comment 3 -R acme/office --body hi",
    "gh issue create -R acme/office --title x --body y",
    "gh issue edit 3 -R acme/office --title x",
    "gh issue comment 3 -R someone-else/lib --body hi",
    "gh issue comment 3 -R someone-else/priv --body hi",
    "gh issue comment 3 -R acme/tools --body hi",
    "gh issue comment 3 -R acme/unknown --body hi",
    "gh issue comment 3 -R 'acme/$REPO' --body hi",
    "gh issue comment 3 --body hi",  # the workspace is no clone: repo unknown
    "gh issue comment 3 -R ghe.example.com/acme/app --body hi",
    # lock, unlock, delete, transfer, pin, unpin, develop stay cards on the private repo too
    "gh issue lock 5 -R acme/app",
    "gh issue unlock 5 -R acme/app",
    "gh issue delete 5 -R acme/app --yes",
    "gh issue transfer 5 acme/office -R acme/app",
    "gh issue pin 5 -R acme/app",
    "gh issue unpin 5 -R acme/app",
    "gh issue develop 5 -R acme/app --checkout",
    # the repo is not known for sure
    "gh issue comment 5 -R acme/app -R acme/office --body hi",  # gh uses the last -R
    "gh issue comment https://github.com/acme/office/issues/5 -R acme/app --body hi",
    "gh issue comment https://github.com/someone-else/lib/issues/5 --body hi",
    "GH_REPO=acme/office gh issue comment 5 --body hi",
    "export GH_REPO=acme/office; gh issue comment 5 -R acme/app --body hi",
    "env GH_HOST=ghe.example.com gh issue comment 5 -R acme/app --body hi",
    "echo 5 | xargs gh issue comment -R acme/app --body",  # xargs may add -R at run time
    # gh api: DELETE, other endpoints, other repos
    "gh api -X DELETE repos/acme/app/issues/comments/1",
    "gh api -X DELETE repos/acme/app/issues/5/labels/bug",
    "gh api -X POST repos/acme/office/issues/5/comments -f body=hi",
    "gh api -X PATCH repos/acme/office/issues/5 -f title=t",
    "gh api -X POST repos/someone-else/priv/issues -f title=t",
    "gh api -X POST repos/acme/unknown/issues/5/comments -f body=hi",
    "gh api -X PUT repos/acme/app/issues/5/lock",
    "gh api -X PATCH repos/acme/app/issues/5/comments -f body=x",  # not a real edit endpoint
    "gh api -X POST repos/acme/app/issues/5 -f title=t",  # an edit is PATCH
    "gh api -X POST repos/acme/app/issues/5/transfer -f new_repository_id=1",
    "gh api --hostname ghe.example.com -X POST repos/acme/app/issues/5/comments -f body=hi",
    "gh api graphql -f query='mutation { addComment(input:{subjectId:\"x\",body:\"y\"}) { clientMutationId } }'",
]


@pytest.mark.parametrize("command", ISSUE_ASKED)
def test_other_issue_writes_still_ask(office, command):
    effect, preset, why = judge(office, command)
    assert effect == "ask" and preset in ("post", git_guard.PRESET), why  # the git guard may stop it first
    found = verdict(office, command)
    assert (found.effect, found.key) == ("ask", "post"), found


def test_a_clone_gh_may_resolve_to_another_repo_asks(office):
    # an upstream remote (gh prefers it) or a `gh repo set-default` choice: the repo is not known for sure
    for cwd in (office["fork"], office["resolved"], office["public"]):
        effect, preset, why = judge(office, "gh issue comment 5 --body hi", cwd=cwd)
        assert (effect, preset) == ("ask", "post"), (cwd, why)
    # the same rule now guards the PR flow
    assert judge(office, "gh pr comment 5 --body hi", cwd=office["fork"])[0] == "ask"
    assert judge(office, "gh pr comment 5 --body hi", cwd=office["repo"])[0] == "allow"
    assert judge(office, "gh pr comment 5 -R acme/app -R acme/office --body hi")[0] == "ask"
    assert judge(office, "echo 5 | xargs gh pr comment -R acme/app --body")[0] == "ask"
    assert judge(office, "GH_REPO=acme/office gh pr comment 5 --body hi", cwd=office["repo"])[0] == "ask"


def test_a_mixed_command_is_judged_part_by_part(office):
    assert judge(office, "gh issue comment 5 -R acme/app --body x && gh issue comment 5 -R acme/office --body x")[0] == "ask"
    assert judge(office, "gh issue comment 5 -R acme/app --body x; curl -X POST https://example.com -d 1")[0] == "ask"
    assert judge(office, "gh issue comment 5 -R acme/app --body x && gh issue lock 5 -R acme/app")[0] == "ask"
    assert judge(office, "gh issue comment 5 -R acme/app --body x && gh issue close 5 -R acme/app")[0] == "allow"


# --- change 2: the status:ready-to-deploy label --------------------------------------------------

READY_ASKED = [
    "gh pr edit 951 -R acme/app --add-label status:ready-to-deploy",
    "gh pr edit 951 -R acme/app --add-label=status:ready-to-deploy",
    "gh pr edit 951 -R acme/app --add-label 'group:web,status:ready-to-deploy'",
    "gh pr edit 951 -R acme/app --add-label \"group:web, status:ready-to-deploy\"",
    "gh pr edit 951 -R acme/app --add-label group:web --add-label STATUS:Ready-To-Deploy",
    "gh pr edit 951 -R acme/app --remove-label status:needs-review --add-label status:ready-to-deploy",
    "gh pr edit 951 -R acme/app --add-label $LABEL",  # filled in at run time
    "L=status:ready-to-deploy; gh pr edit 951 -R acme/app --add-label $L",
    "gh pr edit 951 -R acme/app --add-label \"$(cat label.txt)\"",
    "gh issue edit 950 -R acme/app --add-label status:ready-to-deploy",
    "gh issue edit 950 -R acme/app --add-label bug,status:ready-to-deploy",
    "gh pr create -R acme/app --title t --body b --label status:ready-to-deploy",
    "gh pr create -R acme/app --title t --body b -l status:ready-to-deploy",
    "gh pr create -R acme/app --title t --body b -lstatus:ready-to-deploy",
    "gh issue create -R acme/app --title t --body b --label bug,status:ready-to-deploy",
    "gh issue create -R acme/app --title t --body b -l 'status:ready-to-deploy'",
    "gh pr edit 3 -R acme/office --add-label status:ready-to-deploy",  # public: a card anyway
    "echo 951 | xargs -I{} gh pr edit {} -R acme/app --add-label",  # xargs may add the label
    "gh pr create -R acme/app --recover /nonexistent/gh-recover.json",
    # gh api: labels endpoints and issue create/edit bodies
    "gh api -X POST repos/acme/app/issues/951/labels -f 'labels[]=status:ready-to-deploy'",
    "gh api repos/acme/app/issues/951/labels -f 'labels[]=group:web' -f 'labels[]=status:ready-to-deploy'",
    "gh api -X PUT repos/acme/app/issues/951/labels -F 'labels[]=status:ready-to-deploy'",
    "gh api -X PATCH repos/acme/app/issues/951/labels --field 'labels[]=status:ready-to-deploy'",
    "gh api repos/acme/app/issues/951/labels --raw-field=labels[]=status:ready-to-deploy",
    "gh api repos/acme/app/issues/951/labels -flabels[]=status:ready-to-deploy",
    "gh api -X POST repos/acme/app/issues/951/labels --input /nonexistent/labels.json",
    "gh api -X POST repos/acme/app/issues/951/labels --input -",
    "gh api -X POST repos/acme/app/issues/951/labels -F labels[]=@/nonexistent/label.txt",
    "gh api -X POST repos/acme/app/issues/951/labels -f labels[]=$L",
    "gh api -X POST repos/{owner}/{repo}/issues/951/labels -R acme/app -f 'labels[]=status:ready-to-deploy'",
    "gh api -X POST 'repos/acme/app/issues/951/labels?labels[]=status:ready-to-deploy'",
    "gh api -X POST repos/acme/app/issues/951/labels --input /dev/stdin",
    "gh api -X POST repos/acme/app/issues -f title=t -f 'labels[]=status:ready-to-deploy'",
    "gh api -X PATCH repos/acme/app/issues/951 -f 'labels[]=status:ready-to-deploy'",
    "gh api -X PATCH repos/acme/app/issues/951 --input /nonexistent/edit.json",
    "gh issue comment 5 -R acme/app --body x && gh pr edit 951 -R acme/app --add-label status:ready-to-deploy",
]


@pytest.mark.parametrize("command", READY_ASKED)
def test_adding_the_ready_to_deploy_label_asks(office, command):
    effect, preset, why = judge(office, command)
    assert effect == "ask" and preset in ("post", git_guard.PRESET), why
    found = verdict(office, command)
    assert (found.effect, found.key) == ("ask", "post") and not found.overridable, found


def test_the_tripwire_reason_names_the_owner(office):
    for command in ("gh pr edit 951 -R acme/app --add-label status:ready-to-deploy",
                    "gh api -X POST repos/acme/app/issues/951/labels -f 'labels[]=status:ready-to-deploy'"):
        found = verdict(office, command)
        assert found.effect == "ask" and found.key == "post" and found.locked and not found.overridable
        assert "status:ready-to-deploy" in found.reason and "owner" in found.reason


READY_ALLOWED = [
    "gh pr edit 951 -R acme/app --add-label group:web",
    "gh pr edit 951 -R acme/app --add-label status:needs-review,group:web",
    "gh pr edit 951 -R acme/app --remove-label status:ready-to-deploy",
    "gh pr edit 951 -R acme/app --title 'Ready to deploy: no' --body 'not status:ready-to-deploy yet'",
    "gh pr create -R acme/app --title t --body 'label status:ready-to-deploy later' --label group:web",
    "gh issue comment 5 -R acme/app --body 'moved to status:ready-to-deploy? waiting for the owner'",
    "gh pr list -R acme/app --label status:ready-to-deploy --json number",
    "gh api -X POST repos/acme/app/issues/951/labels -f 'labels[]=group:web'",
    "gh api -X POST repos/acme/app/issues/951/labels -f 'labels[]=group:web' -f 'labels[]=status:needs-review'",
    "gh api -X POST repos/acme/app/issues/951/comments -f body='status:ready-to-deploy needs the owner'",
    "gh api -X PATCH repos/acme/app/issues/951 -f body='not status:ready-to-deploy'",
    "gh api repos/acme/app/issues/951/labels --jq '.[].name'",  # GET
]


@pytest.mark.parametrize("command", READY_ALLOWED)
def test_other_labels_and_removing_it_stay_allowed(office, command):
    effect, preset, why = judge(office, command)
    assert effect == "allow", (preset, why)


def test_a_readable_input_file_is_judged_by_its_labels(office, tmp_path):
    other = tmp_path / "labels.json"
    other.write_text('{"labels": ["group:web"]}')
    ready = tmp_path / "ready.json"
    ready.write_text('{"labels": ["group:web", "Status:Ready-To-Deploy"]}')
    assert judge(office, f"gh api -X POST repos/acme/app/issues/951/labels --input {other}")[0] == "allow"
    assert judge(office, f"gh api -X POST repos/acme/app/issues/951/labels --input {ready}")[:2] == ("ask", "post")
    assert judge(office, f"gh api -X PATCH repos/acme/app/issues/951 --input {ready}")[:2] == ("ask", "post")
    assert judge(office, f"gh pr create -R acme/app --recover {ready}")[:2] == ("ask", "post")
    assert judge(office, f"gh pr create -R acme/app --recover {other}")[0] == "allow"


def test_a_saved_allow_rule_does_not_open_the_label_tripwire(office):
    gate, bot = office["gate"], office["bot"]
    command = "gh pr edit 951 -R acme/office --add-label group:web"
    ready = "gh pr edit 951 -R acme/app --add-label status:ready-to-deploy"
    gate.add_rule(bot_id=bot.id, effect="allow", kind="shell", pattern=r"^gh pr edit 951 .*$", note="x")
    assert judge(office, command)[0] == "allow"  # the rule opens a plain post
    assert judge(office, ready)[:2] == ("ask", "post")  # not the tripwire
    assert judge(office, ready + "; " + command)[:2] == ("ask", "post")


# --- change 3: deploy_prod.py --dry-run -------------------------------------------------------------

DRY_RUN_ALLOWED = [
    "./deploy_prod.py --dry-run",
    "deploy_prod.py --dry-run",
    "python3 deploy_prod.py --dry-run",
    "python deploy_prod.py --dry-run --verbose",
    "python3 -u scripts/deploy_prod.py --dry-run",
    "/srv/venv/bin/python3 ~/bo-work/x/scripts/deploy_prod.py --dry-run --pr 951",
    "bash deploy_prod.py --dry-run",
    "cd ~/bo-work/x && python3 scripts/deploy_prod.py --dry-run 2>&1 | tail -40",
    "timeout 900 python3 scripts/deploy_prod.py --dry-run > /tmp/dry.log 2>&1",
]


@pytest.mark.parametrize("command", DRY_RUN_ALLOWED)
def test_deploy_prod_dry_run_needs_no_card(office, command):
    effect, preset, why = judge(office, command)
    assert effect == "allow", (preset, why)
    assert "deploy_prod.py --dry-run" in verdict(office, command).reason


DEPLOY_ASKED = [
    "./deploy_prod.py",
    "python3 deploy_prod.py",
    "python3 scripts/deploy_prod.py --pr 951",
    "bash deploy_prod.py",
    "./deploy_prod.py --dry-run --skip-gates",
    "python3 deploy_prod.py --skip-gates --dry-run",
    "./deploy_prod.py --dry-run --skip-gates=all",
    "./deploy_prod.py --dry-run --push",
    "./deploy_prod.py --dry-run --force",
    "./deploy_prod.py --dry-run --no-dry-run",
    "./deploy_prod.py --dry-run --yes",
    "./deploy_prod.py --dry-run $EXTRA",
    "./deploy_prod.py --dry-run=no",
    "./deploy_prod.py --dry-runner",
    "./deploy_prod.py '--dry-run --skip-gates'",
    "./deploy_prod.py -- --dry-run-later",
    "./deploy_prod.py --dry-run && ./deploy_prod.py",
    "python3 deploy_prod.py --dry-run; python3 deploy_prod.py",
    "./deploy_prod.py --dry-run | sh -c ./deploy_prod.py",
    "./deploy_prod.py --dry-run || railway up --service web",
    "./deploy.sh --dry-run",
    "./deploy_staging.py --dry-run",
    "python3 deploy_prod.py.bak --dry-run",
    "python3 -c 'import deploy_prod' --dry-run && ./deploy_prod.py",
]


@pytest.mark.parametrize("command", DEPLOY_ASKED)
def test_other_deploy_runs_still_ask(office, command):
    effect, preset, why = judge(office, command)
    assert (effect, preset) == ("ask", "deploy"), why


def test_dry_run_does_not_hide_a_post_in_the_same_command(office):
    effect, preset, _ = judge(office, "./deploy_prod.py --dry-run && gh issue comment 5 -R acme/office --body ok")
    assert (effect, preset) == ("ask", "post")
    assert judge(office, "./deploy_prod.py --dry-run && gh issue comment 5 -R acme/app --body ok")[0] == "allow"


def test_policy_version(office):
    assert policy.VERSION == "0.12.67" and policy.describe()["version"] == "0.12.67"  # bumped by 0.12.67

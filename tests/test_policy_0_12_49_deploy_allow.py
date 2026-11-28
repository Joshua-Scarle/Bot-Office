"""0.12.49: the remaining deploy and Railway runner cards dropped to match Grok's saved allow rules, no wider.

A (Grok A17). Head of DevOps (Web) (BO) only, from its own work root (~/bot-office-work/head-of-devops-web-bo):
   a live `deploy_prod.py --commit <sha>`, or `railway redeploy -p <PrintPilot> -s <service> --commit <sha>`, when
   <sha> is the head of a Joshua-Scarle/PrintPilot PR that carries status:ready-to-deploy now (GitHub, private
   verified). Any check that fails or cannot be made keeps the card.
B (Grok A19, A20). Any bot: `railway add -s <runner name>` and `railway variable set` on a runner service, in
   the three PrintPilot runner projects only; prod app config and secret variable names still ask.
"""
import os
import subprocess
from contextlib import closing

import pytest

from botoffice import auto_merge, git_guard, policy
from botoffice.rules import Action, Rules
from botoffice.store import JobStore

HOD = "Head of DevOps (Web) (BO)"
HOD_ID = "84844838-f6d0-43ed-bf54-b4ea169d8af2"
SHA = "a" * 40
OTHER_SHA = "b" * 40
PP = "caa4d0ff-41b6-4bc1-a3c3-d1a2108e5715"
PROD = "58f6ce62-bae7-42c3-8ae4-019504155ed5"
MPG = "f6c61b1a-a18e-4c8a-8eca-0874fcab74c3"
CI = "5a1cd318-dd12-4348-8319-be45657a6924"
WORKER = "3e7e05c4-e01b-43f8-af24-ffdb158358a8"
BASE = "/repos/Joshua-Scarle/PrintPilot"


def _pr(sha=SHA, labels=("status:ready-to-deploy",), state="open", repo="Joshua-Scarle/PrintPilot"):
    return {"number": 951, "state": state, "merged_at": None, "head": {"sha": sha},
            "base": {"repo": {"full_name": repo}}, "labels": [{"name": name} for name in labels]}


@pytest.fixture(autouse=True)
def github(monkeypatch):
    """A mocked GitHub: visibility through git_guard, REST reads through auto_merge._get."""
    table = {("joshua-scarle", "printpilot"): "private", ("acme", "app"): "private", ("acme", "office"): "public"}
    answers = {f"{BASE}/commits/{SHA}/pulls?per_page=100": [{"number": 951}], f"{BASE}/pulls/951": _pr()}
    calls = []

    def fake_get(api, path, token):
        calls.append(path)
        value = answers.get(path, OSError("404"))
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(git_guard, "visibility_lookup", lambda owner, repo: table.get((owner, repo)))
    monkeypatch.setattr(git_guard, "default_lookup", lambda owner, repo: "main")
    monkeypatch.setattr(policy, "owner_lookup", lambda: "acme")
    monkeypatch.setattr(auto_merge, "token_source", lambda: "token")
    monkeypatch.setattr(auto_merge, "_get", fake_get)
    return {"table": table, "answers": answers, "calls": calls}


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "home"
    for name in ("head-of-devops-web-bo/PrintPilot", "mpg-data-pipeline-engineer-bo/PrintPilot"):
        (root / "bot-office-work" / name).mkdir(parents=True)
    (root / "bo-work" / "PrintPilot").mkdir(parents=True)
    return str(root)


def hod_dir(home):
    return f"{home}/bot-office-work/head-of-devops-web-bo/PrintPilot"


def scope(home, cwd=None, bot_name=HOD, bot_id=None):
    return policy.Scope(workspace=f"{home}/ws", cwd=hod_dir(home) if cwd is None else (cwd or None),
                        bot_name=bot_name, bot_id=bot_id, home=home, own_owners=("acme",))


def verdict(command, home, **kwargs):
    return policy.judge("Bash", command, [], {"command": command}, scope(home, **kwargs))


def asks(command, home, **kwargs):
    found = verdict(command, home, **kwargs)
    return found.effect == "ask" and found.key == "deploy"


# --- change A: Head of DevOps, live deploy_prod.py ------------------------------------------------------

LIVE_ALLOWED = [
    f"./deploy_prod.py --commit {SHA}",
    f"python3 deploy_prod.py --commit {SHA}",
    f"python3 -u scripts/deploy_prod.py --commit={SHA} --pr 951",
    f"bash deploy_prod.py --commit {SHA}",
    f"timeout 1800 python3 scripts/deploy_prod.py --commit {SHA} > /tmp/deploy.log 2>&1",
]


@pytest.mark.parametrize("command", LIVE_ALLOWED)
def test_hod_live_deploy_for_a_ready_pr_needs_no_card(home, command):
    found = verdict(command, home)
    assert found.effect == "allow", found.reason
    assert "ready-to-deploy" in found.reason


def test_hod_matched_by_id(home):
    assert verdict(f"./deploy_prod.py --commit {SHA}", home, bot_name="", bot_id=HOD_ID).effect == "allow"


def test_hod_absolute_script_in_its_root_and_cd(home):
    assert verdict(f"cd {hod_dir(home)} && python3 {hod_dir(home)}/deploy_prod.py --commit {SHA}", home,
                   cwd=f"{home}/ws").effect == "allow"


@pytest.mark.parametrize("kwargs", [
    {"bot_name": "MPG Data Pipeline Engineer (BO)"},
    {"bot_name": "Head of DevOps (Web)"},
    {"bot_name": "head of devops (web) (bo)"},
    {"bot_name": ""},
    {"bot_name": "", "bot_id": "00000000-0000-0000-0000-000000000000"},
])
def test_other_bots_still_ask(home, kwargs):
    assert asks(f"./deploy_prod.py --commit {SHA}", home, **kwargs)


@pytest.mark.parametrize("where", ["bo-work/PrintPilot", "bot-office-work/mpg-data-pipeline-engineer-bo/PrintPilot",
                                   "bot-office-work", "bot-office-work/head-of-devops-web-bo-evil", "ws"])
def test_wrong_cwd_asks(home, where):
    assert asks(f"./deploy_prod.py --commit {SHA}", home, cwd=f"{home}/{where}")


def test_tmp_and_missing_cwd_ask(home):
    assert asks(f"./deploy_prod.py --commit {SHA}", home, cwd="/tmp")
    assert asks(f"./deploy_prod.py --commit {SHA}", home, cwd="")


def test_a_symlink_into_the_root_from_elsewhere_is_judged_by_its_target(home, tmp_path):
    link = f"{hod_dir(home)}/elsewhere"
    os.symlink(f"{home}/bo-work/PrintPilot", link)
    assert asks(f"./deploy_prod.py --commit {SHA}", home, cwd=link)


def test_a_script_outside_the_root_asks(home):
    assert asks(f"python3 {home}/bo-work/PrintPilot/deploy_prod.py --commit {SHA}", home)


@pytest.mark.parametrize("command", [
    f"./deploy_prod.py --commit {SHA} --skip-gates",
    f"./deploy_prod.py --skip-gates=all --commit {SHA}",
    f"./deploy_prod.py --commit {SHA} --force",
    f"./deploy_prod.py --commit {SHA} --yes",
    f"./deploy_prod.py --commit {SHA} --commit {OTHER_SHA}",
    f"./deploy_prod.py --commit {SHA} $EXTRA",
    "./deploy_prod.py --commit $SHA",
    "./deploy_prod.py",
    "./deploy_prod.py --pr 951",
    "./deploy_prod.py --commit origin/main",
    f"./deploy_prod.py --commit {SHA[:12]}",
    f"./deploy_prod.py --commit {SHA.upper()}",
    f"./deploy_prod.py --commit {SHA} && ./deploy_prod.py",
    f"xargs ./deploy_prod.py --commit {SHA}",
])
def test_live_deploy_without_every_check_asks(home, command):
    assert asks(command, home)


def test_github_error_asks(home, github):
    github["answers"][f"{BASE}/pulls/951"] = OSError("boom")
    assert asks(f"./deploy_prod.py --commit {SHA}", home)


def test_no_credential_asks(home, monkeypatch):
    monkeypatch.setattr(auto_merge, "token_source", None)
    assert asks(f"./deploy_prod.py --commit {SHA}", home)


def test_label_missing_asks(home, github):
    github["answers"][f"{BASE}/pulls/951"] = _pr(labels=("group:web",))
    assert asks(f"./deploy_prod.py --commit {SHA}", home)


@pytest.mark.parametrize("pr", [_pr(sha=OTHER_SHA), _pr(state="closed"), _pr(repo="someone/PrintPilot")])
def test_not_the_head_of_a_live_ready_pr_asks(home, github, pr):
    github["answers"][f"{BASE}/pulls/951"] = pr
    assert asks(f"./deploy_prod.py --commit {SHA}", home)


def test_a_merged_ready_pr_counts(home, github):
    github["answers"][f"{BASE}/pulls/951"] = {**_pr(state="closed"), "merged_at": "2026-11-28T09:00:00Z"}
    assert verdict(f"./deploy_prod.py --commit {SHA}", home).effect == "allow"


def test_no_pr_for_the_commit_asks(home):
    assert asks(f"./deploy_prod.py --commit {OTHER_SHA}", home)


@pytest.mark.parametrize("visibility", ["public", None])
def test_public_or_unverified_repo_asks(home, github, visibility):
    github["table"][("joshua-scarle", "printpilot")] = visibility
    github["answers"][BASE] = {"private": False}
    assert asks(f"./deploy_prod.py --commit {SHA}", home)
    if visibility is None:
        del github["answers"][BASE]
        assert asks(f"./deploy_prod.py --commit {SHA}", home)


def test_ready_to_deploy_helper_reasons():
    def fetch(answers):
        return lambda path, body: answers[path]
    good = {BASE: {"private": True}, f"{BASE}/commits/{SHA}/pulls?per_page=100": [{"number": 951}],
            f"{BASE}/pulls/951": _pr()}
    assert auto_merge.ready_to_deploy("Joshua-Scarle", "PrintPilot", SHA, fetch=fetch(good)) is None
    assert auto_merge.ready_to_deploy("Joshua-Scarle", "PrintPilot", "main", fetch=fetch(good)) == "no full commit SHA"
    assert "public" in auto_merge.ready_to_deploy("Joshua-Scarle", "PrintPilot", SHA,
                                                  fetch=fetch({**good, BASE: {"private": False}}))
    assert "could not be read" in auto_merge.ready_to_deploy("Joshua-Scarle", "PrintPilot", SHA,
                                                             fetch=fetch({BASE: {"private": True}}))


# --- change A: Head of DevOps, railway redeploy ---------------------------------------------------------

@pytest.mark.parametrize("command", [
    f"railway redeploy -p {PP} -s {PROD} --commit {SHA}",
    f"railway redeploy --project capable-caring --service {PROD} --commit={SHA} --yes",
    f"railway redeploy -p {PP} -s {PROD} -e production --commit {SHA} -y --json",
])
def test_hod_redeploy_of_printpilot_needs_no_card(home, command):
    found = verdict(command, home)
    assert found.effect == "allow", found.reason


@pytest.mark.parametrize("command", [
    f"railway redeploy -p {MPG} -s {WORKER} --commit {SHA}",
    f"railway redeploy -p mpg-ml-compute -s mpg-job-worker --commit {SHA}",
    f"railway redeploy -p 11111111-1111-1111-1111-111111111111 -s {PROD} --commit {SHA}",
    f"railway redeploy -p chrome-tunnel -s web --commit {SHA}",
    f"railway redeploy -p {PP} --commit {SHA}",
    f"railway redeploy -s {PROD} --commit {SHA}",
    f"railway redeploy -p {PP} -s {PROD}",
    f"railway redeploy -p {PP} -s {PROD} --commit {OTHER_SHA}",
    f"railway redeploy -p {PP} -s {PROD} --commit {SHA} --from-source",
    f"railway redeploy -p {PP} -s {PROD} -s other --commit {SHA}",
    f"railway redeploy -p {PP} -s $SVC --commit {SHA}",
    f"railway up -p {PP} -s {PROD} --commit {SHA}",
    f"railway down -p {PP} -s {PROD} --commit {SHA}",
    f"railway delete -p {PP} -s {PROD}",
    f"railway deploy -p {PP} -s {PROD} --commit {SHA}",
    f"railway add -d postgres -p {PP}",
])
def test_other_railway_deploys_ask(home, command):
    assert asks(command, home)


def test_other_bot_redeploy_asks(home):
    assert asks(f"railway redeploy -p {PP} -s {PROD} --commit {SHA}", home, bot_name="MPG Data Pipeline Engineer (BO)")
    assert asks(f"railway redeploy -p {PP} -s {PROD} --commit {SHA}", home, cwd=f"{home}/bo-work/PrintPilot")


def test_redeploy_label_missing_asks(home, github):
    github["answers"][f"{BASE}/pulls/951"] = _pr(labels=())
    assert asks(f"railway redeploy -p {PP} -s {PROD} --commit {SHA}", home)


# --- change B: runner services, any bot ------------------------------------------------------------------

OTHER_BOT = {"bot_name": "MPG Data Pipeline Engineer (BO)",
             "cwd": "/home/x/bot-office-work/mpg-data-pipeline-engineer-bo/PrintPilot"}


@pytest.mark.parametrize("command", [
    "railway add -s mpg-job-runner -p mpg-ml-compute",
    f"railway add --service mpg-job-runner --project {MPG} --json",
    f"railway add -s pp-ci-runner -p {CI}",
    f"railway add -s ms-job-runner -p {PP} -v NPROCS=8 -v JOB_KEY=abc",
    "railway add --service=job-worker --project=pp-ci-runner --image ghcr.io/joshua-scarle/runner:1.2",
    "railway add -s Runner-Gpu -p mpg-ml-compute",
])
def test_creating_a_runner_service_needs_no_card(home, command):
    found = verdict(command, home, **OTHER_BOT)
    assert found.effect == "allow", found.reason
    assert verdict(command, home).effect == "allow"


@pytest.mark.parametrize("command", [
    "railway add -d postgres -p mpg-ml-compute",
    "railway add -d postgres -s mpg-job-runner -p mpg-ml-compute",
    "railway add --database redis -p pp-ci-runner",
    "railway add -p mpg-ml-compute",
    "railway add -s '' -p mpg-ml-compute",
    "railway add -s web -p mpg-ml-compute",
    "railway add -s api-server -p mpg-ml-compute",
    "railway add -s jobs -p mpg-ml-compute",
    f"railway add -s {PROD} -p {PP}",
    "railway add -s mpg-job-runner",
    "railway add -s mpg-job-runner -p chrome-tunnel",
    "railway add -s mpg-job-runner -p pathfinder-sims",
    "railway add -s mpg-job-runner -p 99999999-1111-1111-1111-111111111111",
    "railway add -s mpg-job-runner -p mpg-ml-compute -v STRIPE_KEY=x",
    "railway add -s mpg-job-runner -p mpg-ml-compute -v TY_PAUSED=1",
    "railway add -s mpg-job-runner -p mpg-ml-compute extra",
    "railway add -s mpg-job-runner -p mpg-ml-compute --unknown-flag",
    "railway add",
    "railway up -s mpg-job-runner -p mpg-ml-compute",
])
def test_other_service_creation_asks(home, command):
    assert asks(command, home, **OTHER_BOT)


@pytest.mark.parametrize("command", [
    "railway variable set NPROCS=8 -s mpg-job-worker -p mpg-ml-compute",
    f"railway variable set NPROCS=8 JOB_KEY=x TIMEOUT=900 IMAGE_TAG=v3 -s {WORKER} -p {MPG}",
    "railway variables --set NPROCS=8 --set JOB_KEY=x -s mpg-job-worker -p mpg-ml-compute",
    "railway variable --set NPROCS=8 --service mpg-job-worker --project mpg-ml-compute -e production",
    "railway variable set NPROCS=8 -s pp-ci-runner -p pp-ci-runner --skip-deploys",
    "railway variable set NPROCS=8 -s ms-job-runner -p capable-caring",
])
def test_runner_variables_need_no_card(home, command):
    found = verdict(command, home, **OTHER_BOT)
    assert found.effect == "allow", found.reason


@pytest.mark.parametrize("command", [
    f"railway variable set NPROCS=8 -s {PROD} -p {PP}",
    "railway variable set NPROCS=8 -s web -p capable-caring",
    "railway variable set NPROCS=8 -s mpg-job-worker",
    "railway variable set NPROCS=8 -p mpg-ml-compute",
    "railway variable set NPROCS=8 -s mpg-job-worker -p chrome-tunnel",
    "railway variable set NPROCS=8 -s mpg-job-worker -p ty-miner",
    "railway variable set TY_PAUSED=1 -s mpg-job-worker -p mpg-ml-compute",
    "railway variable set ty_paused=1 -s mpg-job-worker -p mpg-ml-compute",
    "railway variable set REPLAY_ENABLED=0 -s mpg-job-worker -p mpg-ml-compute",
    "railway variable set STRIPE_SECRET_KEY=sk -s mpg-job-worker -p mpg-ml-compute",
    "railway variable set DB_PASSWORD=x -s mpg-job-worker -p mpg-ml-compute",
    "railway variable set GITHUB_TOKEN=x -s mpg-job-worker -p mpg-ml-compute",
    "railway variable set RAILWAY_TOKEN=x -s mpg-job-worker -p mpg-ml-compute",
    "railway variable set SSH_PRIVATE_KEY=x -s mpg-job-worker -p mpg-ml-compute",
    "railway variable set NPROCS=8 SECRET_SAUCE=1 -s mpg-job-worker -p mpg-ml-compute",
    "railway variables --set STRIPE_KEY=x -s mpg-job-worker -p mpg-ml-compute",
    "railway variable set API_KEY --stdin -s mpg-job-worker -p mpg-ml-compute",
    "railway variables --set-from-stdin -s mpg-job-worker -p mpg-ml-compute",
    "railway variable set NPROCS -s mpg-job-worker -p mpg-ml-compute",
    "railway variable set NPROCS=$N -s mpg-job-worker -p mpg-ml-compute",
    "railway variable delete NPROCS -s mpg-job-worker -p mpg-ml-compute",
    "railway variable edit -s mpg-job-worker -p mpg-ml-compute",
    "railway variable set -s mpg-job-worker -p mpg-ml-compute",
])
def test_other_variable_writes_ask(home, command):
    assert asks(command, home, **OTHER_BOT)


def test_variable_list_stays_a_read(home):
    assert verdict("railway variable list -s mpg-job-worker -p mpg-ml-compute --json", home, **OTHER_BOT).effect == "allow"
    assert verdict("railway variables --service web", home, **OTHER_BOT).effect == "allow"


def test_a_mixed_command_is_judged_part_by_part(home):
    good = "railway variable set NPROCS=8 -s mpg-job-worker -p mpg-ml-compute"
    assert asks(f"{good} && railway variable set NPROCS=8 -s {PROD} -p {PP}", home, **OTHER_BOT)
    assert asks(f"{good}; railway down -s mpg-job-worker -p mpg-ml-compute", home, **OTHER_BOT)


# --- MCP connector tools ---------------------------------------------------------------------------------

def mcp(tool, data, home, **kwargs):
    return policy.judge(tool, "", [], data, scope(home, **kwargs))


def test_railway_mcp_calls_that_match_need_no_card(home):
    assert mcp("mcp__railway__create_service", {"projectId": MPG, "name": "mpg-job-runner"}, home, **OTHER_BOT).effect == "allow"
    assert mcp("mcp__railway__create-service", {"projectId": CI, "name": "pp-ci-runner",
                                                "variables": {"NPROCS": "4"}}, home, **OTHER_BOT).effect == "allow"
    assert mcp("mcp__plugin_railway_railway__set_variables", {"projectId": MPG, "serviceId": WORKER,
                                                               "variables": {"NPROCS": "8", "JOB_KEY": "x"}},
               home, **OTHER_BOT).effect == "allow"
    assert mcp("mcp__railway__setVariables", {"projectId": MPG, "serviceId": WORKER,
                                               "variables": [{"name": "NPROCS", "value": "8"}]},
               home, **OTHER_BOT).effect == "allow"
    assert mcp("mcp__railway__redeploy", {"projectId": PP, "serviceId": PROD, "commitSha": SHA}, home).effect == "allow"


@pytest.mark.parametrize("tool, data", [
    ("mcp__railway__create_service", {"projectId": MPG, "name": "postgres"}),
    ("mcp__railway__create_service", {"projectId": MPG, "name": ""}),
    ("mcp__railway__create_service", {"projectId": "chrome-tunnel", "name": "mpg-job-runner"}),
    ("mcp__railway__create_service", {"projectId": PP, "name": PROD}),
    ("mcp__railway__create_service", {"projectId": MPG, "name": "mpg-job-runner", "database": "postgres"}),
    ("mcp__railway__set_variables", {"projectId": PP, "serviceId": PROD, "variables": {"NPROCS": "8"}}),
    ("mcp__railway__set_variables", {"projectId": MPG, "serviceId": WORKER, "variables": {"TY_PAUSED": "1"}}),
    ("mcp__railway__set_variables", {"projectId": MPG, "serviceId": WORKER, "variables": {"STRIPE_KEY": "x"}}),
    ("mcp__railway__set_variables", {"projectId": MPG, "serviceId": WORKER, "variables": {}}),
    ("mcp__railway__set_variables", {"projectId": MPG, "serviceId": WORKER, "serviceName": "web",
                                     "variables": {"NPROCS": "8"}}),
    ("mcp__railway__delete_variables", {"projectId": MPG, "serviceId": WORKER, "variables": ["NPROCS"]}),
    ("mcp__railway__redeploy", {"projectId": PP, "serviceId": PROD}),
    ("mcp__railway__redeploy", {"projectId": MPG, "serviceId": WORKER, "commitSha": SHA}),
    ("mcp__railway__delete_service", {"projectId": MPG, "serviceId": WORKER}),
    ("mcp__other__set_variables", {"projectId": MPG, "serviceId": WORKER, "variables": {"NPROCS": "8"}}),
])
def test_other_railway_mcp_calls_ask(home, tool, data):
    found = mcp(tool, data, home, **OTHER_BOT)
    assert (found.effect, found.key) == ("ask", "connector")


def test_mcp_redeploy_by_another_bot_asks(home):
    found = mcp("mcp__railway__redeploy", {"projectId": PP, "serviceId": PROD, "commitSha": SHA}, home, **OTHER_BOT)
    assert found.effect == "ask"


# --- end to end through Rules, and 0.12.48 unchanged ------------------------------------------------------

def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})


@pytest.fixture
def office(tmp_path, home, monkeypatch):
    monkeypatch.setenv("HOME", home)
    store = JobStore(tmp_path / "data" / "db.sqlite3")
    hod = store.create_bot(HOD, "", "claude", None)
    other = store.create_bot("MPG Data Pipeline Engineer (BO)", "", "claude", None)
    live = tmp_path / "live"
    live.mkdir()
    _git("init", "-q", "-b", "master", cwd=live)
    gate = Rules(store, workspaces=live / "data" / "workspaces")
    gate.live_root = str(live)
    jobs = {}
    for key, bot in (("hod", hod), ("other", other)):
        job = store.create("work", "claude", bot_id=bot.id, source="chat")
        with closing(store._connect()) as db:
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(job.id),))
        workspace = live / "data" / "workspaces" / str(job.id)
        workspace.mkdir(parents=True)
        jobs[key] = (store.get(job.id), str(workspace))
    repo = tmp_path / "wt"
    repo.mkdir()
    _git("init", "-q", "-b", "feature/x", cwd=repo)
    _git("remote", "add", "origin", "https://github.com/acme/app.git", cwd=repo)
    return {"gate": gate, "jobs": jobs, "home": home, "repo": str(repo)}


def run(office, who, command, cwd=None):
    job, workspace = office["jobs"][who]
    action = Action(tool="Bash", command=command, cwd=cwd or workspace, paths=[], data={"command": command},
                    workspace=workspace)
    return office["gate"].evaluate(job, action)


def test_end_to_end_hod_deploy_and_runner_variables(office):
    root = hod_dir(office["home"])
    assert run(office, "hod", f"./deploy_prod.py --commit {SHA}", cwd=root)[0] == "allow"
    assert run(office, "hod", f"railway redeploy -p {PP} -s {PROD} --commit {SHA}", cwd=root)[0] == "allow"
    assert run(office, "other", f"./deploy_prod.py --commit {SHA}", cwd=root)[:2] == ("ask", "deploy")
    assert run(office, "hod", f"./deploy_prod.py --commit {SHA} --skip-gates", cwd=root)[:2] == ("ask", "deploy")
    assert run(office, "other", "railway variable set NPROCS=8 -s mpg-job-worker -p mpg-ml-compute")[0] == "allow"
    assert run(office, "other", "railway add -s mpg-job-runner -p mpg-ml-compute")[0] == "allow"
    assert run(office, "other", "railway add -d postgres -p mpg-ml-compute")[:2] == ("ask", "deploy")


def test_0_12_48_behaviour_is_unchanged(office):
    assert run(office, "other", "gh issue comment 5 -R acme/app --body ok", cwd=office["repo"])[0] == "allow"
    assert run(office, "other", "gh issue comment 5 -R acme/office --body ok")[:2] == ("ask", "post")
    for who in ("hod", "other"):
        assert run(office, who, "gh pr edit 951 -R acme/app --add-label status:ready-to-deploy")[:2] == ("ask", "post")
        assert run(office, who, "gh pr edit 951 -R Joshua-Scarle/PrintPilot --add-label status:ready-to-deploy",
                   cwd=hod_dir(office["home"]))[:2] == ("ask", "post")
    assert run(office, "other", "python3 deploy_prod.py --dry-run")[0] == "allow"
    assert run(office, "other", "./deploy_prod.py --dry-run --skip-gates")[:2] == ("ask", "deploy")


def test_policy_version():
    assert policy.VERSION == "0.12.49" and policy.describe()["version"] == "0.12.49"

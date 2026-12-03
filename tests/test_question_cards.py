"""Question cards: authentication, validation, delivery and safe rendering."""
import io
import json
import runpy
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from botoffice import ask, desk, needs_you, questions
from botoffice.api import create_app
from botoffice.assignments import Assignments
from botoffice.domain import JobStatus
from botoffice.providers.claude import ClaudeAdapter
from botoffice.providers.fake import FakeAdapter

H = {"Authorization": "Bearer test-token"}
PAYLOAD = {"prompt": "Which?", "options": [{"label": "One", "value": "1"}, {"label": "Two"}]}


@pytest.fixture
def setup(settings):
    app = create_app(settings, {"codex": FakeAdapter()})
    with TestClient(app) as client:
        store = app.state.store
        # Paused: the scheduler must not pick up and finish the hand-made "running" job (its token
        # would stop working), so the tests run against a job that stays running.
        (settings.data_dir / "PAUSE").write_text("tests\n")
        bot = store.create_bot("Ada", "", "codex", None)
        job = store.create("work", "codex", bot_id=bot.id, source="chat")
        with closing(store._connect()) as db:
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(job.id),))
        token = store.issue_agent_token(job)
        yield client, store, bot, job, {"Authorization": "Bearer " + token}


def create(client, auth, payload=PAYLOAD, **extra):
    return client.post("/v1/agent/ask", headers=auth, json={**payload, **extra})


def respond(client, bot, item, body):
    return client.post(f"/v1/bots/{bot.id}/questions/{item['id']}/answer", headers=H, json=body)


def test_auth_validation_replacement_and_unread(setup):
    client, store, bot, _job, agent = setup
    assert create(client, H).status_code == 401
    assert client.post("/v1/agent/ask", headers=agent, content="{").status_code == 400
    for bad in ({"prompt": "", "options": PAYLOAD["options"]},
                {"steps": [PAYLOAD] * 5}, {"prompt": "x", "options": [{"label": "x"}] * 9}):
        assert create(client, agent, bad).status_code == 400
    first = create(client, agent).json()
    second = create(client, agent).json()
    assert questions.get(store, first["id"])["status"] == "skipped"
    assert questions.get(store, second["id"])["status"] == "open"
    messages = store.list_messages(bot.id)
    assert [m.question["status"] for m in messages if m.question] == ["skipped", "open"]
    assert store.bot_unread(bot.id).unread_count == 2
    response = client.get(f"/v1/agent/questions/{second['id']}", headers=agent)
    assert response.json()["status"] == "open"


def test_answer_validation_and_running_steer(setup):
    client, store, bot, job, agent = setup
    item = create(client, agent, blocking=False).json()
    assert respond(client, bot, item, {"selected": ["unknown"]}).status_code == 400
    assert respond(client, bot, item, {"selected": ["1", "Two"]}).status_code == 400
    assert respond(client, bot, item, {"selected": ["One"]}).status_code == 200
    again = respond(client, bot, item, {"skip": True})  # 0.12.65: a second submit is a no-op, not 409
    assert again.status_code == 200 and again.json()["already_decided"] and again.json()["status"] == "answered"
    message = store.list_messages(bot.id)[-1]
    assert message.steer_job_id == job.id and message.steer_status == "pending"
    assert "1" in message.text


def test_multi_custom_skip_and_finished_job(setup):
    client, store, bot, job, agent = setup
    steps = [{**PAYLOAD, "multiSelect": True}, {**PAYLOAD, "allowCustom": True}]
    item = create(client, agent, {"steps": steps}, blocking=False).json()
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (str(job.id),))
    response = respond(client, bot, item, {"steps": [{"selected": ["1", "Two"]},
                                                      {"custom": "my answer"}]})
    assert response.status_code == 200
    message = next(m for m in reversed(store.list_messages(bot.id))
                   if m.role == "user" and "my answer" in m.text)
    assert message.steer_status is None
    assert store.get(message.job_id).status in {JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.SUCCEEDED}
    skipped = questions.create(store, bot.id, None, PAYLOAD, blocking=True)
    assert respond(client, bot, skipped, {"skip": True}).json()["status"] == "skipped"


def test_blocking_no_steer_and_assignment_guard(setup):
    client, store, bot, job, agent = setup
    book = Assignments(store)
    assignment = book.create(bot.id, {"title": "Report"})
    with closing(store._connect()) as db:
        db.execute("UPDATE assignments SET status='active' WHERE id=?", (str(assignment.id),))
        db.execute("UPDATE jobs SET assignment_id=? WHERE id=?", (str(assignment.id), str(job.id)))
    item = create(client, agent).json()
    assert book.get(assignment.id).status == "waiting_on_user"
    assert any(x["kind"] == "question" for x in needs_you.needs_you(store))
    assert respond(client, bot, item, {"custom": "something"}).status_code == 200
    assert book.get(assignment.id).status == "active"
    assert not any(m.steer_status for m in store.list_messages(bot.id))
    again = create(client, agent).json()
    with closing(store._connect()) as db:
        db.execute("UPDATE assignments SET status='blocked',status_note='changed' WHERE id=?",
                   (str(assignment.id),))
    respond(client, bot, again, {"skip": True})
    assert book.get(assignment.id).status == "blocked"
    assert not any(x["kind"] == "question" for x in needs_you.needs_you(store))


def test_idle_waiting_and_question_fence(setup, settings, tmp_path):
    client, store, bot, job, agent = setup
    item = create(client, agent).json()
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (str(job.id),))
    bots = client.get("/v1/bots", headers=H).json()
    assert next(b for b in bots if b["id"] == str(bot.id))["status"] == "waiting"
    assert respond(client, bot, item, {"skip": True}).status_code == 200
    bots = client.get("/v1/bots", headers=H).json()
    assert next(b for b in bots if b["id"] == str(bot.id))["status"] != "waiting"
    text = "Hello\n```ask\n" + json.dumps(PAYLOAD) + "\n```"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = workspace / "job.log"
    log.write_text("")
    client.app.state.scheduler._record_outcome(
        job, workspace, JobStatus.SUCCEEDED, log, None, text
    )
    messages = store.list_messages(bot.id)
    assert any(m.text == "Hello" for m in messages)
    assert messages[-1].question["payload"]["steps"][0]["prompt"] == "Which?"
    assert all("```ask" not in m.text for m in messages)


def test_helper_no_wait_and_wait(setup, monkeypatch, capsys):
    client, store, bot, _job, agent = setup
    monkeypatch.setenv("BOT_OFFICE_AGENT_TOKEN", agent["Authorization"].split()[1])
    monkeypatch.setenv("BOT_OFFICE_API_URL", "http://testserver")
    monkeypatch.setenv("BOT_OFFICE_BOT_ID", str(bot.id))
    class Response(io.BytesIO):
        pass
    def urlopen(request, timeout):
        response = client.request(request.get_method(), request.full_url,
                                  headers=dict(request.header_items()),
                                  content=request.data)
        assert response.status_code in (200, 201), response.text
        return Response(response.content)
    monkeypatch.setattr(ask.urllib.request, "urlopen", urlopen)
    assert desk.main(["ask", "--no-wait", json.dumps(PAYLOAD)]) == 0
    assert json.loads(capsys.readouterr().out)["id"]
    def reply():
        for _ in range(100):
            cards = [m.question for m in store.list_messages(bot.id)
                     if m.question and m.question["blocking"]]
            if cards:
                respond(client, bot, cards[-1], {"selected": ["1"]})
                return
            time.sleep(.01)
        pytest.fail("helper did not create a blocking card")
    thread = threading.Thread(target=reply)
    thread.start()
    assert ask.main([json.dumps(PAYLOAD)]) == 0
    thread.join()
    result = json.loads(capsys.readouterr().out)
    assert result["answer"]["steps"][0]["selected"] == ["1"]
    assert not result["skipped"]
    assert not any(m.steer_status for m in store.list_messages(bot.id))
    monkeypatch.setattr(sys, "argv", ["bot-office-ask", "--no-wait", json.dumps(PAYLOAD)])
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path("bin/bot-office-ask", run_name="__main__")
    assert stopped.value.code == 0
    assert json.loads(capsys.readouterr().out)["id"]

    def skip():
        for _ in range(100):
            cards = [m.question for m in store.list_messages(bot.id)
                     if m.question and m.question["status"] == "open" and m.question["blocking"]]
            if cards:
                respond(client, bot, cards[-1], {"skip": True})
                return
            time.sleep(.01)
        pytest.fail("helper did not create a blocking card")

    thread = threading.Thread(target=skip)
    thread.start()
    assert ask.main([json.dumps(PAYLOAD)]) == 0
    thread.join()
    assert json.loads(capsys.readouterr().out)["skipped"] is True


def test_gui_safe_and_claude_flag(tmp_path):
    html = Path("src/botoffice/static/bot-office.html").read_text()
    renderer = html.split("function renderQuestion(", 1)[1]
    renderer = renderer.split("async function loadMessages", 1)[0]
    assert "innerHTML" not in renderer and "insertAdjacentHTML" not in renderer
    assert 'el("div", "question-prompt", step.prompt)' in renderer
    assert "isComposing" in renderer
    assert "keyCode !== 229" in renderer
    args = ClaudeAdapter()._exec_args(tmp_path)
    assert args[args.index("--disallowedTools") + 1] == "AskUserQuestion"


def test_finish_reads_reply_file_and_strips_fence(setup, tmp_path):
    client, store, bot, job, _ = setup
    workspace = tmp_path / "reply-workspace"
    workspace.mkdir()
    (workspace / "reply.txt").write_text("```ask\n" + json.dumps(PAYLOAD) + "\n```")
    log = workspace / "job.log"
    log.write_text("")
    client.app.state.scheduler._finish(job, workspace, JobStatus.SUCCEEDED, log_path=log)
    messages = store.list_messages(bot.id)
    assert any(m.question and m.question["status"] == "open" for m in messages)
    assert any(m.text == "Asked a question." for m in messages)
    assert all("```ask" not in m.text for m in messages)


def test_custom_disabled_and_helper_missing_token(setup, monkeypatch, capsys):
    client, _, bot, _, agent = setup
    item = create(client, agent, {**PAYLOAD, "allowCustom": False}).json()
    assert respond(client, bot, item, {"custom": "no"}).status_code == 400
    assert respond(client, bot, item, {}).status_code == 400
    assert respond(client, bot, item, {"skip": True}).status_code == 200
    monkeypatch.delenv("BOT_OFFICE_AGENT_TOKEN", raising=False)
    assert desk.main(["ask", json.dumps(PAYLOAD)]) == 1
    assert "BOT_OFFICE_AGENT_TOKEN" in capsys.readouterr().err


def test_blocking_answer_after_job_finished_becomes_user_message(setup):
    client, store, bot, job, agent = setup
    item = create(client, agent).json()
    # the asking message does not carry the running job's id
    assert next(m for m in store.list_messages(bot.id) if m.question).job_id is None
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (str(job.id),))
    assert respond(client, bot, item, {"custom": "late answer"}).status_code == 200
    message = store.list_messages(bot.id)[-1]
    assert message.role == "user" and "late answer" in message.text


def test_edit_skips_open_question(setup):
    client, store, bot, _job, _agent = setup
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='succeeded' WHERE bot_id=?", (str(bot.id),))
    user = client.post(f"/v1/bots/{bot.id}/messages", headers=H, json={"text": "one"}).json()["message"]
    with closing(store._connect()) as db:
        db.execute("UPDATE jobs SET status='succeeded' WHERE bot_id=?", (str(bot.id),))
    item = questions.create(store, bot.id, None, PAYLOAD)
    assert needs_you.needs_you(store)
    store.edit_message(bot, user["id"], "changed", None, [])
    assert questions.get(store, item["id"])["status"] == "skipped"
    assert not any(x["kind"] == "question" for x in needs_you.needs_you(store))


def test_only_last_ask_fence_makes_a_card(setup, tmp_path):
    client, store, bot, job, _agent = setup
    other = {**PAYLOAD, "prompt": "Second?"}
    text = "\n".join("```ask\n" + json.dumps(p) + "\n```" for p in (PAYLOAD, other))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = workspace / "job.log"
    log.write_text("")
    client.app.state.scheduler._record_outcome(job, workspace, JobStatus.SUCCEEDED, log, None, text)
    cards = [m.question for m in store.list_messages(bot.id) if m.question]
    assert len(cards) == 1 and cards[0]["status"] == "open"
    assert cards[0]["payload"]["steps"][0]["prompt"] == "Second?"


def test_final_answer_is_the_corrected_one_and_cannot_change_after_submit(setup):
    """Back works in the page only: nothing reaches the server until the last question, so the server
    stores the corrected picks once; a later submit is a no-op (already_decided)."""
    client, store, bot, _job, agent = setup
    steps = [PAYLOAD, {**PAYLOAD, "multiSelect": True}]
    item = create(client, agent, {"steps": steps}, blocking=False).json()
    assert questions.get(store, item["id"])["status"] == "open"
    body = {"steps": [{"selected": ["Two"]}, {"selected": ["1"]}]}
    assert respond(client, bot, item, body).status_code == 200
    stored = questions.get(store, item["id"])
    assert stored["status"] == "answered"
    assert [s["selected"] for s in stored["answer"]["steps"]] == [["Two"], ["1"]]
    again = respond(client, bot, item, {"steps": [{"selected": ["1"]}, {"selected": ["Two"]}]})
    assert again.status_code == 200 and again.json()["already_decided"]
    assert [s["selected"] for s in questions.get(store, item["id"])["answer"]["steps"]] == [["Two"], ["1"]]


def _node():
    import shutil
    node = shutil.which("node")
    if not node:
        pytest.skip("node is unavailable")
    return node


def test_back_restores_earlier_picks_and_sends_once_at_the_end():
    """The real renderQuestion under node with a tiny fake DOM: Back keeps every pick, shows it again,
    lets it change, and the answers go to the server in one request after the last question."""
    import subprocess
    html = Path("src/botoffice/static/bot-office.html").read_text()
    start = html.index("function renderQuestion(")
    code = html[start:html.index("/* a steering message", start)]
    script = r'''
const assert = require('assert');
class Node {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.attrs = {}; this.className = "";
    this._text = ""; this.value = ""; this.checked = false; }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(""); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren() { this.children = []; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  querySelector() { return null; }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
}
const document = { createElement: (tag) => new Node(tag) };
function el(tag, cls, text) { const n = document.createElement(tag); if (cls) n.className = cls; if (text !== undefined) n.textContent = text; return n; }
const state = { msgSig: "x" };
const calls = [];
async function api(path, options) { calls.push({path, body: JSON.parse(options.body)}); return {}; }
async function loadMessages() {}
const statuses = [];
function setStatus(m) { statuses.push(m); }
const questionUi = new Map();
''' + code + r'''
const opts = [{label: "One", value: "1"}, {label: "Two", value: "2"}];
const question = { id: 7, status: "open", payload: { steps: [
  {prompt: "First?", options: opts},
  {prompt: "Second?", options: opts, multiSelect: true},
  {prompt: "Third?", options: opts, allowCustom: true},
]}};
const card = renderQuestion(question, "b");
const nodes = () => card.all();
const step = () => nodes().find((n) => n.className === "question-step").textContent;
const back = () => nodes().find((n) => n.className === "question-back");
const button = (text) => nodes().find((n) => n.tagName === "BUTTON" && n.textContent.includes(text));
const option = (text) => nodes().find((n) => n.className === "question-option" && n.textContent.includes(text));
const checkbox = (text) => option(text).children.find((n) => n.tagName === "INPUT");
const customBox = () => nodes().find((n) => n.tagName === "INPUT" && n.type === "text");

(async () => {
  assert.strictEqual(step(), "Question 1 of 3");
  assert.strictEqual(back(), undefined, "no Back on the first question");
  option("One").onclick();
  assert.strictEqual(step(), "Question 2 of 3");
  assert(back(), "Back from question 2");
  assert.strictEqual(back().getAttribute("aria-keyshortcuts"), "Alt+ArrowLeft");
  checkbox("Two").checked = true; checkbox("Two").onchange();
  button("Submit").onclick();
  assert.strictEqual(step(), "Question 3 of 3");
  customBox().value = "half typed"; customBox().oninput();

  back().onclick();                       // to 2: the earlier pick is shown
  assert.strictEqual(step(), "Question 2 of 3");
  assert.strictEqual(checkbox("Two").checked, true);
  assert.strictEqual(checkbox("One").checked, false);
  // keyboard: Alt+Left inside the card goes back once more
  let prevented = false;
  card.onkeydown({altKey: true, key: "ArrowLeft", preventDefault() { prevented = true; }});
  assert(prevented);
  assert.strictEqual(step(), "Question 1 of 3");
  assert.strictEqual(option("One").getAttribute("aria-pressed"), "true");
  assert.strictEqual(option("Two").getAttribute("aria-pressed"), "false");
  card.onkeydown({altKey: true, key: "ArrowLeft", preventDefault() { throw new Error("nothing before 1"); }});
  assert.strictEqual(calls.length, 0, "nothing is sent while stepping");

  option("Two").onclick();                // change the first answer
  assert.strictEqual(step(), "Question 2 of 3");
  assert.strictEqual(checkbox("Two").checked, true, "later picks are kept");
  checkbox("One").checked = true; checkbox("One").onchange();
  button("Submit").onclick();
  assert.strictEqual(customBox().value, "half typed", "text typed before Back is kept");
  customBox().value = "my own";
  customBox().onkeydown({key: "Enter", isComposing: false, keyCode: 13, preventDefault() {}});
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].path, "/v1/bots/b/questions/7/answer");
  assert.deepStrictEqual(calls[0].body, {steps: [
    {selected: ["2"], custom: ""}, {selected: ["2", "1"], custom: ""}, {selected: [], custom: "my own"}]});
  assert(!questionUi.has(7));

  // a re-render (poll) mid-way keeps the position and the picks
  const q2 = {...question, id: 8};
  let c2 = renderQuestion(q2, "b");
  c2.all().find((n) => n.className === "question-option" && n.textContent.includes("Two")).onclick();
  c2 = renderQuestion(q2, "b");
  assert.strictEqual(c2.all().find((n) => n.className === "question-step").textContent, "Question 2 of 3");
  c2.all().find((n) => n.className === "question-back").onclick();
  assert.strictEqual(c2.all().find((n) => n.className === "question-option" && n.textContent.includes("Two")).getAttribute("aria-pressed"), "true");
})().catch((err) => { console.error(err); process.exit(1); });
'''
    result = subprocess.run([_node(), "-e", script], capture_output=True, text=True, check=False, timeout=60)
    assert result.returncode == 0, result.stderr + result.stdout

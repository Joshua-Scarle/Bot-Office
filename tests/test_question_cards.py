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
                {"steps": [PAYLOAD] * (questions.MAX_STEPS + 1)}, {"prompt": "x", "options": [{"label": "x"}] * 9}):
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


def _many(count):
    return [{"prompt": f"Question {n}?", "header": f"Q{n}", "options": [
        {"label": "Yes", "value": "yes"}, {"label": "No", "value": "no"}], "multiSelect": n % 3 == 0}
            for n in range(1, count + 1)]


def test_card_with_12_questions_is_asked_and_answered_end_to_end(setup):
    """Owner, Dec 3: "question cards shouldn't be limited to 4 questions". A 12-question card goes
    through the agent API, the owner answers all 12 in one request, and the bot sees every answer."""
    client, store, bot, job, agent = setup
    response = create(client, agent, {"steps": _many(12)}, blocking=False)
    assert response.status_code == 201, response.text
    item = response.json()
    assert len(item["payload"]["steps"]) == 12
    card = next(m.question for m in store.list_messages(bot.id) if m.question)
    assert card["id"] == item["id"] and len(card["payload"]["steps"]) == 12
    picks = [{"selected": ["yes", "no"] if n % 3 == 0 else ["no" if n % 2 else "yes"]} for n in range(1, 13)]
    assert respond(client, bot, item, {"steps": picks[:11]}).status_code == 400  # every question answered
    answered = respond(client, bot, item, {"steps": picks})
    assert answered.status_code == 200, answered.text
    seen = client.get(f"/v1/agent/questions/{item['id']}", headers=agent).json()
    assert seen["status"] == "answered"
    assert [s["selected"] for s in seen["answer"]["steps"]] == [p["selected"] for p in picks]
    note = next(m for m in store.list_messages(bot.id) if m.role == "user" and "[Answer to your question]" in m.text)
    assert all(f"Question {n}?: " in note.text for n in range(1, 13))
    assert "Question 12?: no" not in note.text and "Question 12?: yes, no" in note.text


def test_card_cap_is_20_with_a_clear_400(setup):
    client, _store, _bot, _job, agent = setup
    assert questions.MAX_STEPS == 20
    assert create(client, agent, {"steps": _many(20)}, blocking=False).status_code == 201
    over = create(client, agent, {"steps": _many(21)}, blocking=False)
    assert over.status_code == 400
    assert over.json()["detail"] == ("a question card holds at most 20 questions (steps); this one has 21; "
                                     "keep the ones that need the owner")
    empty = create(client, agent, {"steps": []}, blocking=False)
    assert empty.status_code == 400 and "1 to 20 questions" in empty.json()["detail"]
    # per-question limits are unchanged
    assert create(client, agent, {"steps": [{**_many(1)[0], "options": [{"label": str(i)} for i in range(9)]}]}
                  ).status_code == 400
    assert create(client, agent, {"steps": [{**_many(1)[0], "header": "x" * 13}]}).status_code == 400


def test_helper_shows_the_server_reason_and_the_cap(setup, monkeypatch, capsys):
    """bot-office-ask prints the 400's detail (not just "HTTP Error 400"), and --help names the cap."""
    import urllib.error
    client, _store, bot, _job, agent = setup
    monkeypatch.setenv("BOT_OFFICE_AGENT_TOKEN", agent["Authorization"].split()[1])
    monkeypatch.setenv("BOT_OFFICE_API_URL", "http://testserver")
    monkeypatch.setenv("BOT_OFFICE_BOT_ID", str(bot.id))

    def urlopen(request, timeout):
        response = client.request(request.get_method(), request.full_url,
                                  headers=dict(request.header_items()), content=request.data)
        if response.status_code >= 400:
            raise urllib.error.HTTPError(request.full_url, response.status_code, "Bad Request", {},
                                         io.BytesIO(response.content))
        return io.BytesIO(response.content)
    monkeypatch.setattr(ask.urllib.request, "urlopen", urlopen)
    assert ask.main(["--no-wait", json.dumps({"steps": _many(21)})]) == 1
    err = capsys.readouterr().err
    assert "HTTP 400: a question card holds at most 20 questions" in err
    assert ask.main(["--no-wait", json.dumps({"steps": _many(12)})]) == 0
    assert json.loads(capsys.readouterr().out)["id"]
    assert ask.main(["--help"]) == 0
    assert "1-20 questions" in capsys.readouterr().out


def test_self_md_tells_bots_the_card_cap(setup):
    from botoffice.workspace import build_self
    _client, store, bot, job, _agent = setup
    text = build_self(store.get_bot(bot.id), job)
    assert "several questions in one card (up to 20; `bot-office-ask --help`)" in text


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


def test_back_and_counter_work_for_12_questions():
    """renderQuestion with 12 questions: "Question N of 12", the progress bar, Back all the way from the last
    question to the first with every pick kept, and a single request with all 12 answers."""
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
function setStatus() {}
const questionUi = new Map();
''' + code + r'''
const N = 12;
const steps = Array.from({length: N}, (_, i) => ({prompt: "Q" + (i + 1) + "?",
  options: [{label: "Yes", value: "y"}, {label: "No", value: "n"}]}));
const card = renderQuestion({id: 9, status: "open", payload: {steps}}, "b");
const nodes = () => card.all();
const step = () => nodes().find((n) => n.className === "question-step").textContent;
const bar = () => nodes().find((n) => n.className === "question-progress");
const back = () => nodes().find((n) => n.className === "question-back");
const option = (text) => nodes().find((n) => n.className === "question-option" && n.textContent === text);
(async () => {
  for (let i = 1; i <= N; i++) {
    assert.strictEqual(step(), "Question " + i + " of " + N);
    assert.strictEqual(bar().value, i); assert.strictEqual(bar().max, N);
    assert.strictEqual(bar().getAttribute("aria-label"), "Question " + i + " of " + N);
    assert.strictEqual(Boolean(back()), i > 1);
    if (i > 1) assert.strictEqual(back().title, "Back to question " + (i - 1) + " (Alt+←)");
    if (i < N) option(i % 2 ? "Yes" : "No").onclick();
  }
  for (let i = N; i > 1; i--) back().onclick();   // all the way back from 12 to 1
  assert.strictEqual(step(), "Question 1 of " + N);
  assert.strictEqual(back(), undefined);
  assert.strictEqual(option("Yes").getAttribute("aria-pressed"), "true");
  assert.strictEqual(calls.length, 0);
  for (let i = 1; i < N; i++) {                   // forward again: every earlier pick is shown
    assert.strictEqual(option(i % 2 ? "Yes" : "No").getAttribute("aria-pressed"), "true", "pick " + i);
    option(i === 5 ? "No" : (i % 2 ? "Yes" : "No")).onclick();  // change question 5 on the way
  }
  assert.strictEqual(step(), "Question 12 of 12");
  option("Yes").onclick();
  await new Promise((r) => setTimeout(r, 0));
  assert.strictEqual(calls.length, 1);
  const want = Array.from({length: N}, (_, k) => ({selected: [k + 1 === 5 ? "n" : (k === N - 1 ? "y" : ((k + 1) % 2 ? "y" : "n"))], custom: ""}));
  assert.deepStrictEqual(calls[0].body, {steps: want});
  // a single-question card has no counter or bar
  const one = renderQuestion({id: 10, status: "open", payload: {steps: steps.slice(0, 1)}}, "b");
  assert(!one.all().some((n) => n.className === "question-step" || n.className === "question-progress"));
})().catch((err) => { console.error(err); process.exit(1); });
'''
    result = subprocess.run([_node(), "-e", script], capture_output=True, text=True, check=False, timeout=60)
    assert result.returncode == 0, result.stderr + result.stdout


def test_card_progress_survives_a_reload_and_alt_left_is_left_to_text_boxes():
    """A full page reload (a fresh in-page Map, same sessionStorage) resumes the card at the same question with
    its picks and typed text; Alt+Left in the text box is the cursor's, not Back; a double click sends once;
    the stored progress is cleared on submit, skip, an answered card, a gone card (404) and when stale."""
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
const data = new Map();
const sessionStorage = { get length() { return data.size; }, key: (i) => [...data.keys()][i] ?? null,
  getItem: (k) => data.has(k) ? data.get(k) : null, setItem: (k, v) => data.set(k, String(v)), removeItem: (k) => data.delete(k) };
const state = { msgSig: "x" };
const calls = [];
let release, fail = null;
async function api(path, options) {
  calls.push({path, body: JSON.parse(options.body)});
  if (fail) { const e = new Error("question not found"); e.status = fail; throw e; }
  await new Promise((r) => { release = r; });
  return {};
}
async function loadMessages() {}
const statuses = [];
function setStatus(m) { statuses.push(m); }
let questionUi = new Map();
''' + code + r'''
const opts = [{label: "One", value: "1"}, {label: "Two", value: "2"}];
const question = { id: "q7", status: "open", payload: { steps: [
  {prompt: "First?", options: opts},
  {prompt: "Second?", options: opts, multiSelect: true},
  {prompt: "Third?", options: opts, allowCustom: true},
]}};
const KEY = "bot-office-question:q7";
const find = (card) => ({
  step: () => card.all().find((n) => n.className === "question-step").textContent,
  button: (text) => card.all().find((n) => n.tagName === "BUTTON" && n.textContent.includes(text)),
  option: (text) => card.all().find((n) => n.className === "question-option" && n.textContent.includes(text)),
  checkbox: (text) => card.all().find((n) => n.className === "question-option" && n.textContent.includes(text)).children.find((n) => n.tagName === "INPUT"),
  custom: () => card.all().find((n) => n.tagName === "INPUT" && n.type === "text"),
});
const reload = () => { questionUi = new Map(); };   // a full page reload: the page's Map is new, the tab's storage stays

(async () => {
  let card = renderQuestion(question, "b"), f = find(card);
  f.option("Two").onclick();
  f.checkbox("One").checked = true; f.checkbox("One").onchange();
  assert(data.has(KEY), "progress is stored");
  reload(); card = renderQuestion(question, "b"); f = find(card);
  assert.strictEqual(f.step(), "Question 2 of 3", "the reload resumes at question 2");
  assert.strictEqual(f.checkbox("One").checked, true, "the unsent tick survives the reload");
  f.button("Submit").onclick();
  f.custom().value = "half typed"; f.custom().oninput();
  reload(); card = renderQuestion(question, "b"); f = find(card);
  assert.strictEqual(f.step(), "Question 3 of 3");
  assert.strictEqual(f.custom().value, "half typed", "typed text survives the reload");
  assert(f.button("Send answers"), "the last question's button says it sends");
  assert(!f.button("Use answer"));

  // Alt+Left in the text box moves the cursor: no Back, no preventDefault
  card.onkeydown({altKey: true, key: "ArrowLeft", target: f.custom(), preventDefault() { throw new Error("not in a text box"); }});
  assert.strictEqual(f.step(), "Question 3 of 3");
  card.onkeydown({altKey: true, key: "ArrowLeft", target: {tagName: "TEXTAREA"}, preventDefault() { throw new Error("not in a textarea"); }});
  let prevented = false;   // from a button it is Back
  card.onkeydown({altKey: true, key: "ArrowLeft", target: f.button("Back"), preventDefault() { prevented = true; }});
  assert(prevented); assert.strictEqual(f.step(), "Question 2 of 3");
  f.checkbox("One").onchange();   // still ticked; a checkbox target is Back too
  prevented = false;
  card.onkeydown({altKey: true, key: "ArrowLeft", target: f.checkbox("One"), preventDefault() { prevented = true; }});
  assert(prevented); assert.strictEqual(f.step(), "Question 1 of 3");
  assert.strictEqual(f.option("Two").getAttribute("aria-pressed"), "true");
  f.option("Two").onclick(); f.button("Submit").onclick();

  // a double click / held Enter on the last question posts once; the storage is cleared after it
  f.custom().value = "mine";
  f.button("Send answers").onclick(); f.button("Send answers").onclick();
  f.custom().onkeydown({key: "Enter", isComposing: false, keyCode: 13, preventDefault() {}});
  assert.strictEqual(calls.length, 1, "one request");
  assert.deepStrictEqual(calls[0].body, {steps: [
    {selected: ["2"], custom: ""}, {selected: ["1"], custom: ""}, {selected: [], custom: "mine"}]});
  release(); await new Promise((r) => setTimeout(r, 0));
  assert(!data.has(KEY), "cleared on submit"); assert(!questionUi.has("q7"));

  // skip clears it
  card = renderQuestion(question, "b"); f = find(card);
  f.option("One").onclick(); assert(data.has(KEY));
  f.button("Skip").onclick(); release(); await new Promise((r) => setTimeout(r, 0));
  assert.deepStrictEqual(calls[1].body, {skip: true});
  assert(!data.has(KEY), "cleared on skip");

  // answered elsewhere (another tab): rendering the closed card clears it
  card = renderQuestion(question, "b"); find(card).option("One").onclick(); assert(data.has(KEY));
  reload(); renderQuestion({...question, status: "answered", answer: {steps: [{selected: ["1"], custom: ""}]}}, "b");
  assert(!data.has(KEY), "cleared once the card is answered");

  // the card is gone (404) on submit: cleared, the error is shown
  card = renderQuestion(question, "b"); find(card).option("One").onclick(); assert(data.has(KEY));
  fail = 404; find(card).button("Skip").onclick(); await new Promise((r) => setTimeout(r, 0));
  assert(!data.has(KEY), "cleared when the card is gone"); assert.strictEqual(statuses.at(-1), "question not found");
  fail = null;

  // bad or stale stored data starts fresh; stale leftovers of other cards are pruned
  reload();
  data.set(KEY, JSON.stringify({index: 9, answers: [], selected: [], custom: "", at: Date.now()}));
  data.set("bot-office-question:old", JSON.stringify({index: 0, answers: [], selected: [], custom: "", at: Date.now() - 8 * 24 * 3600 * 1000}));
  data.set("other-key", "kept");
  assert.strictEqual(find(renderQuestion(question, "b")).step(), "Question 1 of 3");
  assert(!data.has("bot-office-question:old")); assert(data.has("other-key"));
  reload(); data.set(KEY, "{not json");
  assert.strictEqual(find(renderQuestion(question, "b")).step(), "Question 1 of 3");
})().catch((err) => { console.error(err); process.exit(1); });
'''
    result = subprocess.run([_node(), "-e", script], capture_output=True, text=True, check=False, timeout=60)
    assert result.returncode == 0, result.stderr + result.stdout

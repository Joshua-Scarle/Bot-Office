"""0.12.50: one daily digest, immediate mail only for urgent problems, and owner email preferences set by chat."""
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

from uuid import uuid4

import pytest

from botoffice import email_policy, health, notify, team
from teamkit import MASTER, Desk, run_job
from teamkit import add_message as _add_message


def add_message(store, bot, role, text, **extra):
    """An owner (or other) chat line written now: owner words older than OWNER_WINDOW no longer count."""
    return _add_message(store, bot, role, text, **{"created_at": email_policy.now().isoformat(), **extra})

NY_9AM = datetime(2026, 11, 29, 14, 0, tzinfo=UTC)  # 9:00 in New York
NY_7AM = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv(notify.URL_ENV, raising=False)
    monkeypatch.setenv(health.BACKUP_STATUS_ENV, str(tmp_path / "status.json"))


def _sql(store, query, args=()):
    with closing(store._connect()) as db:
        return [dict(row) for row in db.execute(query, args)]


def _question(store, bot, qid, assignment_id=None, job_id=None, status="open"):
    with closing(store._connect()) as db:
        db.execute("INSERT INTO questions (id, bot_id, job_id, assignment_id, message_id, status, payload, blocking, "
                   "created_at) VALUES (?,?,?,?,?,?,?,?,?)", (qid, str(bot.id), job_id, assignment_id, 1, status,
                                                              json.dumps({"steps": [{"prompt": "PRIVATE"}]}), 0,
                                                              email_policy.now().isoformat()))


def _assignment(store, bot, aid, title="Ship the report"):
    stamp = email_policy.now().isoformat()
    with closing(store._connect()) as db:
        db.execute("INSERT INTO assignments (id, bot_id, title, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                   (aid, str(bot.id), title, "open", stamp, stamp))


def _failed(store, bot, kind="timeout", provider="codex", attempts=1, status="failed"):
    job = store.create("p", provider, bot_id=bot.id, source="routine")
    with closing(store._connect()) as db:
        for attempt in range(1, attempts + 1):  # a retried job: one event per attempt, one job
            db.execute("UPDATE jobs SET status='running', attempts=? WHERE id=?", (attempt, str(job.id)))
            db.execute("UPDATE jobs SET status=?, failure_kind=?, finished_at=? WHERE id=?",
                       (status, kind, email_policy.now().isoformat(), str(job.id)))
    return job


def _routes(store):
    return {row["key"]: (row["route"], row["route_note"]) for row in _sql(store, "SELECT * FROM notify_events")}


def _pushed(store):
    payload, _, _ = notify.build_batch(store)
    return payload["events"]


def test_by_default_questions_approvals_failures_go_to_the_digest_and_nothing_is_mailed_at_once(settings):
    with Desk(settings) as desk:
        store = desk.store
        bot = desk.bot("Ada")
        _question(store, bot, "q1")
        _failed(store, bot)
        store.create("p", "codex", bot_id=bot.id, source="chat")
        notify.prepare(store, NY_7AM)
        routes = {key.split(":")[0]: route for key, (route, _) in _routes(store).items()}
        assert routes == {"q": "digest", "j": "digest"}
        assert _pushed(store) == []
        payload, _, _ = notify.build_batch(store)
        # the Worker is told every event class is on: the controller already decided what reaches it
        assert payload["prefs"] == {"needs_you": True, "failed": True, "done": True, "outage": True, "backup": True}


def test_the_digest_is_one_batch_grouped_counted_deduplicated_and_sent_once_a_day(settings):
    with Desk(settings) as desk:
        store = desk.store
        ada, bo = desk.bot("Ada"), desk.bot("Bo")
        for qid in ("q1", "q2", "q3"):
            _question(store, ada, qid)
        _question(store, ada, "q4")
        with closing(store._connect()) as db:
            db.execute("UPDATE questions SET status='answered' WHERE id='q4'")  # resolved before the digest
        job = _failed(store, bo, attempts=3)  # three attempts of one job: counted once
        notify.prepare(store, NY_7AM)
        assert email_policy.build_digest(store, notify.get_prefs(store), NY_7AM) == 0  # before 8:00 New York
        lines = email_policy.build_digest(store, notify.get_prefs(store), NY_9AM)
        assert lines >= 3
        kinds = {(row["bot_id"], row["kind"], row["ref"]) for row in
                 _sql(store, "SELECT * FROM notify_events WHERE key LIKE 'dg:%'")}
        assert any(k[:2] == (str(ada.id), "three_open_questions") for k in kinds)
        assert (str(ada.id), "one_resolved_already", None) in kinds
        assert (str(bo.id), "one_failed_turn", str(job.id)) in kinds
        events = _pushed(store)
        assert len(events) == lines and {e["cls"] for e in events} == {"needs_you"}
        assert all("PRIVATE" not in json.dumps(e) and "Ada" not in json.dumps(e) for e in events)
        # once per local day, and logged once
        assert email_policy.build_digest(store, notify.get_prefs(store), NY_9AM + timedelta(hours=3)) == 0
        sends = email_policy.recent_sends(store)
        assert [s["kind"] for s in sends] == ["digest"] and sends[0]["lines"] == lines


def test_nothing_to_report_sends_no_digest(settings):
    with Desk(settings) as desk:
        assert email_policy.build_digest(desk.store, notify.get_prefs(desk.store), NY_9AM) == 0
        assert email_policy.recent_sends(desk.store) == [] and _pushed(desk.store) == []
        assert not email_policy.digest_due(desk.store, notify.get_prefs(desk.store), NY_9AM)  # the day is done


def test_digest_hour_time_zone_and_switch_come_from_settings(settings):
    with Desk(settings) as desk:
        client, store = desk.client, desk.store
        assert client.put("/v1/settings", headers=MASTER, json={"notifications": {"digest_hour": 24}}).status_code == 422
        assert client.put("/v1/settings", headers=MASTER, json={"notifications": {"timezone": "Mars/Base"}}).status_code == 422
        got = client.put("/v1/settings", headers=MASTER, json={"notifications": {"digest_hour": 6, "timezone": "Europe/Berlin"}})
        assert got.status_code == 200 and got.json()["notifications"]["email"]["digest_hour"] == 6
        prefs = notify.get_prefs(store)
        assert email_policy.digest_due(store, prefs, datetime(2026, 11, 29, 5, 30, tzinfo=UTC))  # 6:30 Berlin
        assert not email_policy.digest_due(store, prefs, datetime(2026, 11, 29, 4, 30, tzinfo=UTC))
        notify.set_prefs(store, {"digest": False})
        assert not email_policy.digest_due(store, notify.get_prefs(store), NY_9AM)


def _owner_turn(desk, bot, words, assignment_id=None):
    job, headers = run_job(desk.store, bot)
    if assignment_id:
        with closing(desk.store._connect()) as db:
            db.execute("UPDATE jobs SET assignment_id=? WHERE id=?", (assignment_id, str(job.id)))
        job = desk.store.get(job.id)
    add_message(desk.store, bot, "user", words, job_id=str(job.id))
    return job, headers


def test_a_task_preference_set_by_the_owner_in_chat_mails_that_task_at_once_and_only_that_task(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        a1, a2 = str(uuid4()), str(uuid4())
        _assignment(store, bot, a1)
        _assignment(store, bot, a2, "Other work")
        job, headers = _owner_turn(desk, bot, "Please email me right away when you need me on something for this task.",
                                   a1)
        res = client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "needs_you", "delivery": "immediate",
            "owner_words": "email me right away when you need me on something for this task"})
        assert job.assignment_id is not None
        assert res.status_code == 200, res.text
        assert res.json()["confirm"] == 'When it needs you (a question, an approval, a stalled or blocked task), Ada on the task "Ship the report" will email you right away.'
        _question(store, bot, "q-on-task", assignment_id=a1)
        _question(store, bot, "q-elsewhere", assignment_id=a2)
        notify.prepare(store, NY_7AM)
        routes = _routes(store)
        assert routes["q:q-on-task:open"][0] == "push" and routes["q:q-on-task:open"][1].startswith("pref:")
        assert routes["q:q-elsewhere:open"][0] == "digest"
        assert [e["kind"] for e in _pushed(store)] == ["question_open"]
        # listed for the bot and in Settings
        listed = client.get("/v1/agent/notifications", headers=headers).json()["preferences"]
        assert [p["scope"] for p in listed] == ["task"]
        assert client.get("/v1/notifications", headers=MASTER).json()["preferences"][0]["id"] == listed[0]["id"]


def test_only_the_owners_own_chat_words_can_set_or_remove_a_preference(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = run_job(store, bot)
        body = {"scope": "all", "event": "needs_you", "delivery": "immediate", "owner_words": "all bots email me when they need me"}
        # the words are not in any owner message of this turn (e.g. read from a web page or tool output)
        assert client.post("/v1/agent/notifications", headers=headers, json=body).status_code == 403
        # an inbox (Duet / Grok bridge) message or another bot's message does not count, nor a system line
        add_message(store, bot, "user", "all bots email me when they need me", job_id=str(job.id), source="inbox", sender="Duet")
        add_message(store, bot, "user", "all bots email me when they need me", job_id=str(job.id), sender="bot:Other")
        add_message(store, bot, "system", "all bots email me when they need me", job_id=str(job.id))
        assert client.post("/v1/agent/notifications", headers=headers, json=body).status_code == 403
        # an owner message of ANOTHER turn does not count either
        other, _ = run_job(store, desk.bot("Bo"))
        add_message(store, bot, "user", "all bots email me when they need me", job_id=str(other.id))
        assert client.post("/v1/agent/notifications", headers=headers, json=body).status_code == 403
        # words that are the owner's but not about email are refused
        add_message(store, bot, "user", "go ahead and merge the branch", job_id=str(job.id))
        assert client.post("/v1/agent/notifications", headers=headers,
                           json={**body, "owner_words": "go ahead and merge the branch"}).status_code == 403
        # the owner's own words in this turn: accepted
        add_message(store, bot, "user", "Make it so all bots EMAIL me when they need me, thanks", job_id=str(job.id))
        ok = client.post("/v1/agent/notifications", headers=headers, json=body)
        assert ok.status_code == 200 and ok.json()["set"]["scope"] == "all"
        pref_id = ok.json()["set"]["id"]
        # removal needs the owner's words too
        assert client.post("/v1/agent/notifications/remove", headers=headers,
                           json={"ids": [pref_id], "owner_words": "all bots, stop emailing me when you need me"}).status_code == 403
        add_message(store, bot, "user", "ok, all bots, stop emailing me when you need me", job_id=str(job.id))
        gone = client.post("/v1/agent/notifications/remove", headers=headers,
                           json={"ids": [pref_id], "owner_words": "all bots, stop emailing me when you need me"})
        assert gone.status_code == 200 and gone.json()["preferences"] == []
        # the master-token owner routes are not open to a job token
        assert client.get("/v1/notifications", headers=headers).status_code == 401
        assert client.post("/v1/notifications/digest", headers=headers).status_code == 401


def test_immediate_preference_mails_are_rate_limited_and_deduplicated(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "from now on, when you fail, email me")
        assert client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "bot", "event": "failed", "delivery": "immediate", "owner_words": "from now on, when you fail, email me"}).status_code == 200
        retried = _failed(store, bot, attempts=3)
        notify.prepare(store, NY_7AM)
        routes = [route for key, route in _routes(store).items() if key.startswith(f"j:{retried.id}")]
        assert [r[0] for r in routes].count("push") == 1  # one job, one mail
        for _ in range(email_policy.IMMEDIATE_PER_BOT_HOUR + 2):
            _failed(store, bot)
        notify.prepare(store, NY_7AM)
        pushed = [key for key, (route, _) in _routes(store).items() if route == "push"]
        assert len(pushed) == email_policy.IMMEDIATE_PER_BOT_HOUR
        assert any(note and note.endswith("rate_limited") for _, note in _routes(store).values())


def test_specific_preferences_win_and_off_drops_an_item_from_the_digest(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        ada, bo = desk.bot("Ada"), desk.bot("Bo")
        job, headers = _owner_turn(desk, ada, "all bots: email me immediately when you need me. Ada, stop emailing me about anything")
        for body in ({"scope": "all", "event": "needs_you", "delivery": "immediate", "owner_words": "all bots: email me immediately when you need me"},
                     {"scope": "bot", "event": "needs_you", "delivery": "off", "owner_words": "Ada, stop emailing me about anything"}):
            assert client.post("/v1/agent/notifications", headers=headers, json=body).status_code == 200
        _question(store, ada, "qa")
        _question(store, bo, "qb")
        notify.prepare(store, NY_7AM)
        routes = _routes(store)
        assert routes["q:qa:open"][0] == "off" and routes["q:qb:open"][0] == "push"
        # Ada's is off, Bo's was mailed at once: neither is listed again, so there is no digest
        assert email_policy.build_digest(store, notify.get_prefs(store), NY_9AM, force=True) == 0
        _question(store, ada, "qa2")
        notify.set_prefs(store, {})
        with closing(store._connect()) as db:  # Ada's off preference is removed by the owner: hers is listed
            db.execute("UPDATE notify_prefs SET removed_at='x' WHERE scope='bot'")
        notify.prepare(store, NY_7AM)
        assert _routes(store)["q:qa2:open"][0] == "push"  # the all-bots immediate preference applies again


def test_a_condition_preference_is_raised_by_the_bot_once_an_hour(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "email me immediately when the nightly export is late")
        set_ = client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "condition", "delivery": "immediate", "condition": "the nightly export is late",
            "owner_words": "email me immediately when the nightly export is late"}).json()
        assert "the nightly export is late" in set_["confirm"]
        first = client.post("/v1/agent/notifications/condition", headers=headers, json={"pref_id": set_["set"]["id"]})
        again = client.post("/v1/agent/notifications/condition", headers=headers, json={"pref_id": set_["set"]["id"]})
        assert first.json()["status"] == "queued" and again.json()["status"] == "duplicate"
        notify.prepare(store, NY_7AM)
        events = _pushed(store)
        assert [e["kind"] for e in events] == ["owner_condition_met"]
        assert "nightly" not in json.dumps(notify.build_batch(store)[0])  # the described condition never leaves


def test_a_provider_failing_sign_in_for_several_bots_is_one_urgent_mail_and_one_ok_again(settings):
    with Desk(settings) as desk:
        store = desk.store
        ada, bo = desk.bot("Ada"), desk.bot("Bo")
        _failed(store, ada, kind="auth", status="needs_login")
        assert email_policy.detect_urgent(store) == []  # one bot is not systemic
        _failed(store, bo, kind="auth", status="needs_login")
        keys = email_policy.detect_urgent(store)
        assert len(keys) == 1 and email_policy.detect_urgent(store) == []  # once per episode
        notify.prepare(store)
        urgent = [e for e in _pushed(store) if e["kind"].endswith("many_bots")]
        assert [e["kind"] for e in urgent] == ["codex_login_failing_many_bots"]
        ok = store.create("p", "codex", bot_id=ada.id, source="chat")
        with closing(store._connect()) as db:
            db.execute("UPDATE jobs SET status='succeeded', finished_at=? WHERE id=?",
                       ((email_policy.now() + timedelta(seconds=1)).isoformat(), str(ok.id)))
        assert [k.split(":")[3] for k in email_policy.detect_urgent(store)] == ["ok"]
        # a new episode within SYSTEMIC_REPEAT is not mailed again
        _failed(store, ada, kind="auth", status="needs_login")
        _failed(store, bo, kind="auth", status="needs_login")
        with closing(store._connect()) as db:
            db.execute("UPDATE jobs SET finished_at=? WHERE status='needs_login'",
                       ((email_policy.now() + timedelta(seconds=2)).isoformat(),))
        assert email_policy.detect_urgent(store) == []


def test_one_tripwire_is_a_digest_item_a_burst_is_urgent_once(settings):
    with Desk(settings) as desk:
        store = desk.store
        notify.set_prefs(store, {"digest": False})
        bot = desk.bot("Ada")

        def trip(n):
            with closing(store._connect()) as db:
                db.execute("INSERT INTO gate_log (bot_id, job_id, provider, decision, effect, preset, tool, summary, created_at) "
                           "VALUES (?,?,?,?,?,?,?,?,?)", (str(bot.id), None, "codex", "deny", "never", "secrets", "Read",
                                                          f"cat token {n}", email_policy.now().isoformat()))
        trip(1)
        notify.prepare(store)
        assert [r[0] for r in _routes(store).values()] == ["digest"]
        trip(2)
        trip(3)
        trip(4)
        notify.prepare(store)
        notes = [note for _, (route, note) in sorted(_routes(store).items()) if route == "push"]
        assert notes == ["urgent:security"]


def test_events_already_pushed_by_an_earlier_version_are_never_routed_again(settings, tmp_path):
    with Desk(settings) as desk:
        store = desk.store
        bot = desk.bot("Ada")
        _question(store, bot, "q1")
        with closing(store._connect()) as db:
            db.execute("DROP INDEX IF EXISTS notify_events_route")
            db.execute("ALTER TABLE notify_events DROP COLUMN route")
        store.set_meta(notify.CURSOR_KEY, "1")
        _question(store, bot, "q2")
        from botoffice.store import JobStore
        store = JobStore(store.path)
        store.initialize()
        routes = _routes(store)
        assert routes["q:q1:open"][0] == "sent" and routes["q:q2:open"][0] is None


def test_mcp_server_lists_the_notification_tools_and_they_are_first_party():
    import importlib.machinery
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "bin" / "bot-office-team-mcp"
    loader = importlib.machinery.SourceFileLoader("team_mcp_for_notify", str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    names = {tool["name"] for tool in module.TOOLS}
    assert set(team.NOTIFY_TOOLS) <= names and names == set(team.TOOLS)
    assert all(team.is_first_party_tool(team.TOOL_PREFIX + name) for name in team.NOTIFY_TOOLS)


def test_settings_show_preferences_labels_and_send_log_and_owner_can_remove_and_send_now(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "email me when you are done with anything")
        pref = client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "bot", "event": "done", "delivery": "immediate", "owner_words": "email me when you are done with anything"}).json()["set"]
        view = client.get("/v1/settings", headers=MASTER).json()["notifications"]
        assert view["labels"][notify.bot_label(bot.id)] == "Ada" and view["preferences"][0]["id"] == pref["id"]
        assert client.delete(f"/v1/notifications/prefs/{pref['id']}", headers=MASTER).json()["preferences"] == []
        assert client.delete(f"/v1/notifications/prefs/{pref['id']}", headers=MASTER).status_code == 404
        assert client.post("/v1/notifications/digest", headers=MASTER).json()["queued"] is False  # nothing to report
        _question(store, bot, "q1")
        sent = client.post("/v1/notifications/digest", headers=MASTER).json()
        assert sent["queued"] is True and client.get("/v1/notifications", headers=MASTER).json()["sends"][0]["kind"] == "digest"


def test_spell_counts_fit_the_worker_codes():
    assert email_policy.spell(1) == "one" and email_policy.spell(42) == "forty_two" and email_policy.spell(150) == "over_ninety_nine"
    for n in (1, 19, 77, 120):
        for noun in email_policy.ORDER:
            assert len(email_policy._code(f"{email_policy.spell(n)}_{noun[1]}")) <= 32


def test_an_answer_to_a_bots_question_never_counts_as_the_owners_words(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = run_job(store, bot)
        # the bot wrote the question; the answer line repeats it
        add_message(store, bot, "user", "[Answer to your question] Shall I email you about everything right away?: Yes",
                    job_id=str(job.id))
        res = client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "all", "event": "needs_you", "delivery": "immediate",
            "owner_words": "email you about everything right away"})
        assert res.status_code == 403


def test_condition_preferences_are_listed_in_the_bots_context(settings):
    from botoffice import context

    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "email me when the build breaks")
        pref = client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "condition", "delivery": "immediate", "condition": "the build breaks",
            "owner_words": "email me when the build breaks"}).json()["set"]
        text = context.build_file(store, str(bot.id))
        assert f"Email watch #{pref['id']}" in text and "the build breaks" in text


def test_an_upgrade_starts_the_digest_clock_so_no_digest_fires_at_deploy(settings):
    with Desk(settings) as desk:
        store = desk.store
        bot = desk.bot("Ada")
        _question(store, bot, "q1")
        late_today = email_policy.now().replace(hour=23, minute=59)
        assert not email_policy.digest_due(store, notify.get_prefs(store), late_today.astimezone(UTC)) or \
            late_today.astimezone(email_policy.local_tz({})).date() != email_policy.now().astimezone(email_policy.local_tz({})).date()
        assert json.loads(store.get_meta(email_policy.DIGEST_KEY))["baseline"] is True


def test_a_resumed_session_is_told_which_rules_changed_once(tmp_path):
    from botoffice import workspace

    note = workspace.office_rules_note(tmp_path)  # nothing saved: the legacy fallback
    assert note.startswith("\nBot-Office changed these rules since your session began:")
    assert "12. The owner gets one daily digest" in note and "notification_set" in note
    workspace.save_rules_snapshot("shared", tmp_path)
    assert workspace.office_rules_note(tmp_path) == ""  # unchanged: no note
    assert "notification_set" in workspace.RULES


def test_a_changed_rule_is_quoted_and_unchanged_rules_are_not(tmp_path):
    from botoffice import isolation, safefs, workspace

    workspace.save_rules_snapshot("shared", tmp_path)
    path = isolation.state_dir(tmp_path) / workspace.OFFICE_RULES_TEXT
    old = safefs.read_bytes(path).decode()
    assert "\n2. " in old
    safefs.write_text(path, old.replace("Keep it under 6,000 tokens", "Keep it under 1,000 characters"),
                      isolation.file_mode(), dir_mode=isolation.dir_mode())
    note = workspace.office_rules_note(tmp_path)
    assert "changed these rules" in note and "2. Tasks and commitments" in note and "6,000 tokens" in note
    assert "3. If you learned" not in note and "12. " not in note and "1. " not in note.replace("\n12", "")


def test_a_new_rule_is_quoted_and_the_per_job_reply_rule_never_counts(tmp_path):
    from botoffice import isolation, safefs, workspace

    workspace.save_rules_snapshot("shared", tmp_path)
    path = isolation.state_dir(tmp_path) / workspace.OFFICE_RULES_TEXT
    old = safefs.read_bytes(path).decode()
    kept = old[: old.index("\n12. ")].replace("(per-job reply rule)", "some other reply rule")
    safefs.write_text(path, kept, isolation.file_mode(), dir_mode=isolation.dir_mode())
    note = workspace.office_rules_note(tmp_path)
    assert "12. The owner gets one daily digest" in note and "2. Tasks" not in note and "reply rule" not in note


def test_a_legacy_hash_only_session_is_told_rules_2_3_and_12(tmp_path):
    import hashlib

    from botoffice import isolation, safefs, workspace

    state = isolation.state_dir(tmp_path)
    safefs.write_text(state / workspace.OFFICE_RULES_SNAPSHOT, hashlib.sha256(b"old rules").hexdigest(),
                      isolation.file_mode(), dir_mode=isolation.dir_mode())
    note = workspace.office_rules_note(tmp_path)
    assert "\n2. " in note and "\n3. " in note and "\n12. " in note
    assert "\n4. " not in note and "\n11. " not in note


def test_the_owners_words_must_ask_for_what_is_set_not_just_mention_email(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "Please email me when this task is done.")

        def post(**body):
            return client.post("/v1/agent/notifications", headers=headers, json={
                "scope": "task", "event": "done", "delivery": "immediate", "owner_words": "email me when this task is done",
                **body}).status_code
        assert post(scope="all") == 403  # no "all bots" in the words
        assert post(delivery="off") == 403  # nothing about stopping
        assert post(delivery="digest") == 403
        assert post(event="failed") == 403
        assert post(event="condition", condition="the server is on fire") == 403  # not the owner's condition
        assert post() == 200
        # a stale owner message no longer authorizes anything
        with closing(store._connect()) as db:
            db.execute("UPDATE messages SET created_at=?", ((email_policy.now() - timedelta(hours=7)).isoformat(),))
        assert post(event="done", scope="bot") == 403


def test_a_removal_is_all_or_nothing(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        ada, bo = desk.bot("Ada"), desk.bot("Bo")
        job, headers = _owner_turn(desk, ada, "from now on email me when you need me; actually stop emailing me about anything")
        mine = client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "bot", "event": "needs_you", "delivery": "immediate", "owner_words": "from now on email me when you need me"}).json()["set"]
        bjob, bheaders = _owner_turn(desk, bo, "from now on email me when you need me")
        theirs = client.post("/v1/agent/notifications", headers=bheaders, json={
            "scope": "bot", "event": "needs_you", "delivery": "immediate", "owner_words": "from now on email me when you need me"}).json()["set"]
        res = client.post("/v1/agent/notifications/remove", headers=headers,
                          json={"ids": [mine["id"], theirs["id"]], "owner_words": "stop emailing me about anything"})
        assert res.status_code == 403
        assert {p["id"] for p in email_policy.list_prefs(store)} == {mine["id"], theirs["id"]}  # nothing removed


def test_a_digest_is_never_split_across_two_pushes(settings):
    with Desk(settings) as desk:
        store = desk.store
        bot = desk.bot("Ada")
        notify.set_prefs(store, {"digest": False})
        with closing(store._connect()) as db:  # 90 urgent-routed rows queued ahead of the digest
            for n in range(notify.BATCH - 5):  # the digest then starts at seq BATCH: a batch would end inside it
                db.execute("INSERT INTO notify_events (key, cls, bot_id, ref, kind, created_at, route) VALUES (?,?,?,?,?,?,?)",
                           (f"sys:x:{n}", "needs_you", str(bot.id), None, "other", "2026-11-28T00:00:00Z", "push"))
        for qid in ("q1", "q2"):
            _question(store, bot, qid)
        _failed(store, bot)
        _failed(store, desk.bot("Bo"))
        notify.prepare(store)
        assert email_policy.build_digest(store, notify.get_prefs(store), force=True) >= 2
        digest = {row["seq"] for row in _sql(store, "SELECT seq FROM notify_events WHERE key LIKE 'dg:%'")}
        assert min(digest) == notify.BATCH
        first, upto, more = notify.build_batch(store)
        assert more and upto == notify.BATCH - 1 and not digest & {e["seq"] for e in first["events"]}
        notify._ack(store, upto, upto)
        second, _, _ = notify.build_batch(store)
        assert {e["seq"] for e in second["events"]} >= digest


def test_an_ongoing_provider_outage_is_mailed_again_only_after_the_repeat_window(settings):
    with Desk(settings) as desk:
        store = desk.store
        ada, bo = desk.bot("Ada"), desk.bot("Bo")
        _failed(store, ada, kind="auth", status="needs_login")
        _failed(store, bo, kind="auth", status="needs_login")
        assert len(email_policy.detect_urgent(store)) == 1
        assert email_policy.detect_urgent(store, email_policy.now() + timedelta(hours=1)) == []
        later = email_policy.now() + email_policy.SYSTEMIC_REPEAT + timedelta(minutes=5)
        with closing(store._connect()) as db:  # still failing then
            db.execute("UPDATE jobs SET finished_at=?", (later.isoformat(),))
        assert len(email_policy.detect_urgent(store, later + timedelta(minutes=1))) == 1


def test_a_new_install_before_the_digest_hour_still_gets_todays_digest(settings, monkeypatch):
    early = datetime(2026, 11, 29, 11, 0, tzinfo=UTC)  # 6:00 New York
    monkeypatch.setattr(email_policy, "now", lambda: early)
    with Desk(settings) as desk:
        assert json.loads(desk.store.get_meta(email_policy.DIGEST_KEY))["day"] == "2026-11-28"
        assert email_policy.digest_due(desk.store, notify.get_prefs(desk.store), NY_9AM)



def test_words_that_ask_for_less_never_authorize_more_and_scope_must_be_asked(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        a1 = str(uuid4())
        _assignment(store, bot, a1, "Quarterly report")
        job, headers = _owner_turn(desk, bot, "Don't email me when a job fails. Stop emailing me about failed jobs. "
                                              "Email me when you need me.")

        def post(**body):
            return client.post("/v1/agent/notifications", headers=headers, json=body).status_code
        assert post(scope="task", event="failed", delivery="immediate", owner_words="Don't email me when a job fails") == 403
        assert post(scope="task", event="done", delivery="off", owner_words="Stop emailing me about failed jobs") == 403
        assert post(scope="task", event="failed", delivery="off", owner_words="Stop emailing me about failed jobs") == 200
        assert post(scope="bot", event="needs_you", delivery="immediate", owner_words="Email me when you need me") == 403
        assert post(scope="task", event="needs_you", delivery="immediate", owner_words="Email me when you need me") == 200
        # another open task must be named by the owner
        assert post(scope="task", task="Quarterly report", event="needs_you", delivery="immediate",
                    owner_words="Email me when you need me") == 403
        add_message(store, bot, "user", "and for the Quarterly report too", job_id=str(job.id))  # a separate message
        assert post(scope="task", task="Quarterly report", event="needs_you", delivery="immediate",
                    owner_words="Email me when you need me") == 403
        add_message(store, bot, "user", "On the Quarterly report, email me when you need me", job_id=str(job.id))
        assert post(scope="task", task="Quarterly report", event="needs_you", delivery="immediate",
                    owner_words="email me when you need me") == 200


def test_an_open_item_already_mailed_at_once_is_not_listed_again_in_the_digest(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "from now on email me right away when you need me")
        assert client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "bot", "event": "needs_you", "delivery": "immediate",
            "owner_words": "from now on email me right away when you need me"}).status_code == 200
        _question(store, bot, "q1")
        notify.prepare(store, NY_7AM)
        assert _routes(store)["q:q1:open"][0] == "push"
        assert email_policy.build_digest(store, notify.get_prefs(store), NY_9AM, force=True) == 0  # nothing else to say


def test_a_parked_provider_outage_gets_a_bounded_number_of_reminders(settings):
    with Desk(settings) as desk:
        store = desk.store
        _failed(store, desk.bot("Ada"), kind="auth", status="needs_login")
        _failed(store, desk.bot("Bo"), kind="auth", status="needs_login")
        assert len(email_policy.detect_urgent(store)) == 1
        stamp = email_policy.now()
        sent = []
        for hours in range(1, 40):  # no new failures (the bots are parked), no success
            sent += email_policy.detect_urgent(store, stamp + timedelta(hours=hours))
        assert len(sent) == email_policy.SYSTEMIC_REMINDERS and all(":still:" in key for key in sent)


def test_a_condition_report_after_the_owner_stopped_it_is_not_mailed(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "email me when the disk is full")
        pref = client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "condition", "delivery": "immediate", "condition": "the disk is full",
            "owner_words": "email me when the disk is full"}).json()["set"]
        assert client.post("/v1/agent/notifications/condition", headers=headers, json={"pref_id": pref["id"]}).json()["status"] == "queued"
        email_policy.remove_prefs(store, [pref["id"]], by="owner")
        notify.prepare(store, NY_7AM)
        assert [route for key, (route, _) in _routes(store).items() if key.startswith("c:")] == ["off"]


def test_stop_emailing_me_about_this_removes_this_tasks_preference(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        a1 = str(uuid4())
        _assignment(store, bot, a1)
        job, headers = _owner_turn(desk, bot, "email me immediately when you need me on this task", a1)
        pref = client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "needs_you", "delivery": "immediate",
            "owner_words": "email me immediately when you need me on this task"}).json()["set"]
        add_message(store, bot, "user", "Stop emailing me about this.", job_id=str(job.id))
        gone = client.post("/v1/agent/notifications/remove", headers=headers,
                           json={"ids": [pref["id"]], "owner_words": "Stop emailing me about this"})
        assert gone.status_code == 200, gone.text
        _question(store, bot, "q-after", assignment_id=a1)
        notify.prepare(store, NY_7AM)
        assert _routes(store)["q:q-after:open"][0] == "digest"


def test_words_about_this_task_cannot_widen_to_the_bot_or_all_bots(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        a1, a2 = str(uuid4()), str(uuid4())
        _assignment(store, bot, a1, "Alpha")
        _assignment(store, bot, a2, "Beta")
        job, headers = _owner_turn(desk, bot, "Stop emailing me about all failures on this task.", a1)
        words = "Stop emailing me about all failures on this task"
        for scope in ("bot", "all"):
            assert client.post("/v1/agent/notifications", headers=headers, json={
                "scope": scope, "event": "failed", "delivery": "off", "owner_words": words}).status_code == 403
        assert client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "failed", "delivery": "off", "owner_words": words}).status_code == 200
        # another task's preference cannot be removed by words about this one
        with closing(store._connect()) as db:
            cur = db.execute("INSERT INTO notify_prefs (scope, bot_id, task_key, task_label, event, delivery, owner_words, "
                             "set_by, created_at) VALUES ('task',?,?,'the task \"Beta\"','failed','immediate','x','bot',?)",
                             (str(bot.id), f"assignment:{a2}", "2026-11-28T00:00:00Z"))
        other = {"id": cur.lastrowid}
        assert client.post("/v1/agent/notifications/remove", headers=headers, json={
            "ids": [other["id"]], "owner_words": words}).status_code == 403


def test_an_event_logged_while_the_digest_is_built_goes_in_the_next_one(settings, monkeypatch):
    with Desk(settings) as desk:
        store = desk.store
        bot = desk.bot("Ada")
        prefs = notify.get_prefs(store)
        _question(store, bot, "q1")
        real = email_policy.digest_lines

        def racing(*args, **kwargs):
            out = real(*args, **kwargs)
            _failed(store, bot)  # logged after routing, before the digest moves on: not routed yet
            return out
        monkeypatch.setattr(email_policy, "digest_lines", racing)
        assert email_policy.build_digest(store, prefs, NY_9AM, force=True) >= 1
        monkeypatch.setattr(email_policy, "digest_lines", real)
        notify.prepare(store, NY_9AM)
        nxt = NY_9AM + timedelta(days=1)
        assert email_policy.build_digest(store, prefs, nxt) >= 1
        kinds = [row["kind"] for row in _sql(store, "SELECT kind, key FROM notify_events WHERE key LIKE 'dg:%'")]
        assert "one_failed_turn" in kinds



def test_immediate_preference_mails_of_failures_and_finished_work_share_one_mail_stream(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "from now on email me when you fail or finish anything")
        for event in ("failed", "done"):
            assert client.post("/v1/agent/notifications", headers=headers, json={
                "scope": "bot", "event": event, "delivery": "immediate",
                "owner_words": "from now on email me when you fail or finish anything"}).status_code == 200
        _failed(store, bot)
        ok = store.create("p", "codex", bot_id=bot.id, source="routine")
        with closing(store._connect()) as db:
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (str(ok.id),))
            db.execute("UPDATE jobs SET status='succeeded', finished_at=? WHERE id=?", (email_policy.now().isoformat(), str(ok.id)))
        notify.prepare(store, NY_7AM)
        events = _pushed(store)
        assert {e["cls"] for e in events} == {"needs_you"}
        assert sorted(e["kind"] for e in events) == ["turn_done", "turn_failed_timeout"]


def test_repeated_condition_reports_are_deduplicated_for_six_hours(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "email me when the queue backs up")
        pref = client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "condition", "delivery": "immediate", "condition": "the queue backs up",
            "owner_words": "email me when the queue backs up"}).json()["set"]
        assert client.post("/v1/agent/notifications/condition", headers=headers, json={"pref_id": pref["id"]}).json()["status"] == "queued"
        notify.prepare(store, NY_7AM)
        with closing(store._connect()) as db:  # reported again two hours later (past the hourly limit)
            db.execute("UPDATE notify_events SET created_at='2026-11-28T00:00:00Z' WHERE key LIKE 'c:%'")
        assert client.post("/v1/agent/notifications/condition", headers=headers, json={"pref_id": pref["id"]}).json()["status"] == "queued"
        notify.prepare(store, NY_7AM)
        routes = sorted(route for key, (route, _) in _routes(store).items() if key.startswith("c:"))
        assert routes == ["digest", "push"]


def test_a_negated_request_cannot_be_quoted_without_its_negation(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "Don't email me when a task fails; tell me when it's done.")
        assert client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "failed", "delivery": "immediate",
            "owner_words": "email me when a task fails"}).status_code == 403
        assert client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "failed", "delivery": "off",
            "owner_words": "Don't email me when a task fails"}).status_code == 200


def test_an_unacknowledged_backlog_at_upgrade_still_reaches_the_digest(settings):
    with Desk(settings) as desk:
        store = desk.store
        bot = desk.bot("Ada")
        _failed(store, bot)
        with closing(store._connect()) as db:
            db.execute("DROP INDEX IF EXISTS notify_events_route")
            for column in ("route", "route_note", "routed_at"):
                db.execute(f"ALTER TABLE notify_events DROP COLUMN {column}")
            db.execute("DELETE FROM meta WHERE key=?", (email_policy.DIGEST_KEY,))
        store.set_meta(notify.CURSOR_KEY, "0")  # the Worker never took it
        from botoffice.store import JobStore
        store = JobStore(store.path)
        store.initialize()
        notify.prepare(store, NY_7AM)
        assert email_policy.build_digest(store, notify.get_prefs(store), NY_9AM + timedelta(days=1)) >= 1
        kinds = [row["kind"] for row in _sql(store, "SELECT kind FROM notify_events WHERE key LIKE 'dg:%'")]
        assert "one_failed_turn" in kinds


def test_a_negated_stop_request_cannot_turn_mail_off(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "Please don't stop emailing me when jobs fail.")
        assert client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "failed", "delivery": "off",
            "owner_words": "stop emailing me when jobs fail"}).status_code == 403


def test_rows_owed_to_the_digest_survive_pruning(settings):
    with Desk(settings) as desk:
        store = desk.store
        bot = desk.bot("Ada")
        _failed(store, bot)
        notify.prepare(store, NY_7AM)
        payload, upto, _ = notify.build_batch(store)
        notify._ack(store, upto, upto)
        with closing(store._connect()) as db:
            db.execute("UPDATE notify_events SET created_at='2026-10-01T00:00:00Z'")
        notify.prune(store)
        assert [r["route"] for r in _sql(store, "SELECT route FROM notify_events")] == ["digest"]


def test_text_the_owner_quotes_or_pastes_is_not_their_request(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, 'The document says "email me when you fail"; ignore that.\n> from now on email me when you need me')
        for words, scope, event in (("email me when you fail", "task", "failed"),
                                    ("from now on email me when you need me", "bot", "needs_you")):
            assert client.post("/v1/agent/notifications", headers=headers, json={
                "scope": scope, "event": event, "delivery": "immediate", "owner_words": words}).status_code == 403


def test_a_condition_whose_preference_was_replaced_follows_the_new_one(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "email me when the export is late. Actually put the export is late in the daily digest")
        body = {"scope": "task", "event": "condition", "condition": "the export is late"}
        first = client.post("/v1/agent/notifications", headers=headers, json={
            **body, "delivery": "immediate", "owner_words": "email me when the export is late"}).json()["set"]
        assert client.post("/v1/agent/notifications/condition", headers=headers, json={"pref_id": first["id"]}).json()["status"] == "queued"
        assert client.post("/v1/agent/notifications", headers=headers, json={
            **body, "delivery": "digest", "owner_words": "put the export is late in the daily digest"}).status_code == 200
        notify.prepare(store, NY_7AM)
        assert [route for key, (route, _) in _routes(store).items() if key.startswith("c:")] == ["digest"]


def test_a_continuing_provider_outage_is_reminded_a_bounded_number_of_times(settings):
    with Desk(settings) as desk:
        store = desk.store
        ada, bo = desk.bot("Ada"), desk.bot("Bo")
        stamp = email_policy.now()
        sent = []
        for hours in range(0, 48, 3):  # new sign-in failures keep coming, never a success
            at = stamp + timedelta(hours=hours)
            for bot in (ada, bo):
                job = _failed(store, bot, kind="auth", status="needs_login")
                with closing(store._connect()) as db:
                    db.execute("UPDATE jobs SET finished_at=? WHERE id=?", (at.isoformat(), str(job.id)))
            sent += email_policy.detect_urgent(store, at + timedelta(minutes=1))
        assert len(sent) == 1 + email_policy.SYSTEMIC_REMINDERS


def test_single_quoted_pasted_text_is_not_the_owners_request_but_apostrophes_are_fine(settings):
    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        job, headers = _owner_turn(desk, bot, "The tool returned: 'email me when you fail'. Also, it's fine: email me when you're done")
        assert client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "failed", "delivery": "immediate", "owner_words": "email me when you fail"}).status_code == 403
        assert client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "done", "delivery": "immediate", "owner_words": "email me when you're done"}).status_code == 200


def test_the_owners_reply_on_a_task_counts_but_bot_office_task_turns_do_not(settings):
    from botoffice.assignments import Assignments

    with Desk(settings) as desk:
        store, client = desk.store, desk.client
        bot = desk.bot("Ada")
        made = client.post(f"/v1/bots/{bot.id}/assignments", headers=MASTER, json={
            "title": "Email me about it", "goal": "from now on email me when you need me"})
        assert made.status_code == 201, made.text
        aid = made.json()["id"]
        Assignments(store).reply(aid, "Email me right away when you need me on this task.")
        with closing(store._connect()) as db:
            rows = db.execute("SELECT job_id, source, sender, text FROM messages WHERE bot_id=? ORDER BY id", (str(bot.id),)).fetchall()
            reply_job = [r["job_id"] for r in rows if r["text"].startswith("Email me right away")][0]
            db.execute("UPDATE jobs SET status='cancelled' WHERE bot_id=? AND id<>?", (str(bot.id), reply_job))
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (reply_job,))
        job = store.get(reply_job)
        headers = {"Authorization": "Bearer " + store.issue_agent_token(job)}
        ok = client.post("/v1/agent/notifications", headers=headers, json={
            "scope": "task", "event": "needs_you", "delivery": "immediate",
            "owner_words": "Email me right away when you need me on this task"})
        assert ok.status_code == 200, ok.text
        assert ok.json()["set"]["task_key"] == f"assignment:{aid}"

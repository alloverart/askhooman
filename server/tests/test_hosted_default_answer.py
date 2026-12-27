"""A default answer with a deadline (SPEC section 9): the pair on an ask, what the agent reads after the deadline, the
wake-up in its feed. The bridge never answers for the user: `answer` stays null until they do."""

import dataclasses
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from server import rules
from server.hosted import records as hosted_records
from server.hosted.feed import EventFeed
from server.hosted.store import MemoryStore
from server.rules import Conflict, Invalid
from server.tokens import Identity

from .hosted_support import DENIS_SUB, PUBLIC, build, id_token, settings_for
from .test_hosted_records import agent_token
from .test_hosted_voice import rewrite, tools_list

NOW = "2026-12-27T06:00:00.000Z"
AGENT = Identity("agent", "allen")
DENIS = Identity("denis")
BASE = {"title": "Which day for the photo shoot?", "options": ["14 Dec", "15 Dec"]}


def at(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


def z(text: str) -> str:
    return datetime.fromisoformat(text).astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---------- rules ----------

def test_both_or_neither_and_a_real_moment_ahead():
    ok = rules.plan_create(AGENT, {**BASE, "default_answer": " 14 Dec ", "default_at": "2026-12-28T18:00:00+05:00"}, NOW)
    assert (ok["default_answer"], ok["default_at"]) == ("14 Dec", "2026-12-28T13:00:00.000Z")
    for bad in ({"default_answer": "14 Dec"}, {"default_at": "2026-12-28T18:00:00Z"},
                {"default_answer": "14 Dec", "default_at": "2026-12-28T18:00:00"},       # no time zone
                {"default_answer": "14 Dec", "default_at": "Friday"},
                {"default_answer": "14 Dec", "default_at": "2026-12-27T06:59:00Z"},      # nobody could see it in time
                {"default_answer": "14 Dec", "default_at": "2027-06-01T00:00:00Z"},
                {"default_answer": "x" * 301, "default_at": "2026-12-28T18:00:00Z"}):
        with pytest.raises(Invalid):
            rules.plan_create(AGENT, {**BASE, **bad}, NOW)


def test_an_ask_without_a_default_is_what_it_was():
    assert set(rules.plan_create(AGENT, BASE, NOW)) == set(rules.EDITABLE)
    assert set(rules.plan_create(AGENT, {**BASE, "default_answer": "", "default_at": ""}, NOW)) == set(rules.EDITABLE)
    with pytest.raises(Invalid, match="unknown fields"):  # the single-tenant bridge has no place for it
        rules.plan_create(AGENT, {**BASE, "default_answer": "14 Dec", "default_at": "2026-12-28T18:00:00Z"})


def test_the_line_for_apps_that_dont_know_the_fields():
    """An app from before the feature shows the question's text only: the default is its first line in the file."""
    ask = {"status": "open", "default_answer": "Take the 14th", "default_at": "2027-01-01T17:00:00.000Z", "context": "Venue: loft"}
    line = "If you don't answer by Fri 1 Jan, 18:00 (UTC+1): Take the 14th. To stop this, answer the question."
    file = {**ask, "default_offset": 60}
    rules.put_line(file)
    assert file["context"] == line + "\n\nVenue: loft" and file["default_line"] == line
    assert rules.without_line(file) == "Venue: loft"
    for offset, zone in ((330, "22:30 (UTC+5:30)"), (-480, "09:00 (UTC-8)"), (0, "17:00 (UTC)"), ("x", "17:00 (UTC)"),
                         (True, "17:00 (UTC)"), (9999, "17:00 (UTC)")):
        assert f"Fri 1 Jan, {zone}: " in rules.default_line({**ask, "default_offset": offset})
    assert rules.default_line({**ask, "default_answer": "Go with\nblue!"}).endswith(": Go with blue! To stop this, answer the question.")
    bare = {**ask, "context": None}
    rules.put_line(bare)
    assert bare["context"] == bare["default_line"] and rules.without_line(bare) is None
    for off in ({"status": "answered"}, {"status": "closed"}, {"default_at": None, "default_answer": None}, {"default_at": "Friday"}):
        gone = {**ask, "default_offset": 60, "default_line": "old", **off}
        rules.put_line(gone)
        assert gone["context"] == "Venue: loft" and not {"default_line", "default_offset"} & set(gone)
    assert rules.without_line({"context": "Edited by hand", "default_line": line}) == "Edited by hand"


def stored(**extra) -> dict:
    fields = rules.plan_create(AGENT, {**BASE, "default_answer": "14 Dec", "default_at": "2026-12-28T18:00:00Z"}, NOW)
    return {**hosted_records.new_hosted_record(AGENT, 1, fields, NOW), **extra}


def test_edit_moves_rewords_and_removes_the_default():
    ask = stored()
    edit = lambda data, now=NOW: rules.plan_update(AGENT, data, lambda: ask, now, defaults=True)[1]  # noqa: E731
    assert edit({"default_at": "2026-12-29T18:00:00Z"}).updates["default_at"] == "2026-12-29T18:00:00.000Z"
    assert edit({"default_answer": "", "default_at": ""}).updates["default_at"] is None
    assert edit({"default_answer": "15 Dec"}, "2026-12-28T16:59:00.000Z").updates["default_answer"] == "15 Dec"
    for bad in ({"default_answer": ""}, {"default_at": ""}, {"default_at": "2026-12-27T06:01:00Z"}):
        with pytest.raises(Invalid):
            edit(bad)
    # the user saw «14 Dec»: another default less than an hour before the deadline would surprise them
    with pytest.raises(Invalid, match="1 hour"):
        edit({"default_answer": "15 Dec"}, "2026-12-28T17:30:00.000Z")
    assert edit({"default_answer": "14 Dec"}, "2026-12-28T17:30:00.000Z") is None
    assert edit({"title": "Which day?"}, "2026-12-28T17:30:00.000Z").updates["title"] == "Which day?"


def test_after_wait_for_me_the_agent_cannot_set_a_default_again():
    held = {**stored(), "default_answer": None, "default_at": None, "default_held": True}  # what the apps write
    edit = lambda data: rules.plan_update(AGENT, data, lambda: held, NOW, defaults=True)[1]  # noqa: E731
    with pytest.raises(Conflict, match="wait for the answer"):
        edit({"default_answer": "14 Dec", "default_at": "2026-12-28T18:00:00Z"})
    assert edit({"default_answer": "", "default_at": ""}) is None
    assert edit({"title": "Which day?"}).updates["title"] == "Which day?"
    assert not rules.default_due(held, "2027-01-01T00:00:00Z")


def test_due_only_while_open_and_the_close_says_by_default():
    before, after = "2026-12-28T17:59:59.000Z", "2026-12-28T18:00:00.000Z"
    ask = stored()
    assert not rules.default_due(ask, before) and rules.default_due(ask, after)
    assert not rules.default_due({**ask, "status": "answered", "answer": "15 Dec"}, after)
    close = lambda who, record, now: rules.plan_close(who, "Took the 14th", lambda: record, now)[1].payload  # noqa: E731
    assert close(AGENT, ask, after)["by_default"] is True
    assert "by_default" not in close(AGENT, ask, before)
    assert "by_default" not in close(DENIS, ask, after)
    assert "by_default" not in close(AGENT, {**ask, "status": "answered", "answer": "15 Dec"}, after)
    # after the deadline the user still answers as usual, until the agent closes
    assert rules.plan_answer(DENIS, "15 Dec", lambda: ask, "2026-12-28T20:00:00.000Z")[1].updates["status"] == "answered"
    with pytest.raises(Conflict):
        rules.plan_answer(DENIS, "15 Dec", lambda: {**ask, "status": "closed"}, after)


@pytest.mark.parametrize("pair", [(None, "2026-12-28T18:00:00Z"), ("x", None), ("x", "soon"), (5, "2026-12-28T18:00:00Z"),
                                  ("x", "2026-12-28T18:00:00")])
def test_a_broken_pair_in_the_file_is_no_default(pair):
    assert not rules.valid_default(dict(zip(rules.DEFAULTS, pair)))
    assert not rules.default_due({"status": "open", **dict(zip(rules.DEFAULTS, pair))}, "2027-01-01T00:00:00Z")


# ---------- the feed ----------

def test_the_deadline_becomes_one_event_when_the_feed_is_read():
    now = [1_800_000_000.0]
    iso = lambda s: datetime.fromtimestamp(now[0] + s, timezone.utc).isoformat().replace("+00:00", "Z")  # noqa: E731
    feed = EventFeed(MemoryStore(), clock=lambda: now[0])
    first = iso(60)
    feed.set_due("ag_one", 7, first)
    feed.set_due("ag_one", 8, iso(60))
    feed.set_due("ag_one", 9, iso(3600))
    feed.set_due("ag_one", 8, None)  # answered meanwhile
    assert feed.read("ag_one", "0") == {"events": [], "cursor": "0"}
    now[0] += 61
    page = feed.read("ag_one", "0")
    assert [(e["type"], e["ask_id"], e["event"]) for e in page["events"]] == [
        ("ask.default_due", 7, {"id": None, "at": first})]
    assert set(page["events"][0]) == {"id", "type", "ask_id", "event", "at"}
    assert feed.read("ag_one", page["cursor"]) == {"events": [], "cursor": "1"}  # once
    feed.publish("ag_one", {"type": "ask.answered", "ask_id": 9, "event": None})
    assert feed.read("ag_one", "1")["events"][0]["id"] == 2


def test_nothing_is_written_for_an_agent_without_deadlines():
    store = MemoryStore()
    EventFeed(store).set_due("ag_one", 7, None)
    assert store.get("feeds", "ag_one") is None


# ---------- through MCP ----------

def mcp(hosted, token, name, **args):
    response = hosted.post("/mcp", headers={"Authorization": f"Bearer {token}",
                                            "Accept": "application/json, text/event-stream"},
                           json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": name, "arguments": args}})
    result = response.json()["result"]
    return result["content"][0]["text"] if result.get("isError") else result["structuredContent"]


def test_an_agent_sets_it_reads_it_due_and_closes(hosted, google, monkeypatch):
    token = agent_token(hosted, google)
    when = at(hours=2)
    ask = mcp(hosted, token, "ask_create", **BASE, default_answer="14 Dec", default_at=when)
    assert (ask["default_answer"], ask["default_at"], ask["default_due"]) == ("14 Dec", z(when), False)
    plain = mcp(hosted, token, "ask_create", title="No default?")
    assert (plain["default_answer"], plain["default_at"], plain["default_due"]) == (None, None, False)
    assert ask["default_held"] is False
    assert "go together" in mcp(hosted, token, "ask_create", **BASE, default_answer="14 Dec")
    later = at(hours=3)
    monkeypatch.setattr(hosted_records, "utc_now", lambda: z(later))
    mine = {a["id"]: a for a in mcp(hosted, token, "asks_mine")["asks"]}
    due = mine[ask["id"]]
    assert due["default_due"] is True and (due["status"], due["answer"]) == ("open", None)
    assert mine[plain["id"]]["default_due"] is False
    closed = mcp(hosted, token, "ask_close", id=ask["id"], resolution="No answer by the deadline: took the 14th")
    assert closed["status"] == "closed" and closed["answer"] is None and closed["default_due"] is False
    assert mcp(hosted, token, "ask_get", id=ask["id"])["events"][-1]["payload"]["by_default"] is True


def test_the_file_carries_the_default_in_words_and_the_agent_never_sees_it(hosted, google):
    token, drive = agent_token(hosted, google), google.drive(DENIS_SUB)
    file = lambda i: json.loads(drive.file(f"ask-{i}.json")["content"])  # noqa: E731
    when = datetime.now(timezone(timedelta(hours=5))) + timedelta(hours=30)
    said = f"If you don't answer by {when:%a} {when.day} {when:%b}, {when:%H:%M} (UTC+5): "
    clean = lambda got: (got["context"], [k for k in got if k in ("default_line", "default_offset")])  # noqa: E731
    ask = mcp(hosted, token, "ask_create", **BASE, context="Venue: loft", default_answer="14 Dec", default_at=when.isoformat())
    i = ask["id"]
    assert clean(ask) == ("Venue: loft", [])
    assert file(i)["context"] == said + "14 Dec. To stop this, answer the question.\n\nVenue: loft"
    got = mcp(hosted, token, "ask_get", id=i)
    assert clean(got) == ("Venue: loft", []) and "default_offset" not in got["events"][0]["payload"]
    # every write puts the line anew: other words, another text, a title only
    edited = mcp(hosted, token, "ask_update", id=i, default_answer="15 Dec")
    assert clean(edited) == ("Venue: loft", []) and file(i)["context"].startswith(said + "15 Dec.")
    edited = mcp(hosted, token, "ask_update", id=i, context="Venue: roof")
    assert clean(edited) == ("Venue: roof", [])
    assert file(i)["events"][-1]["payload"]["changes"] == {"context": {"from": "Venue: loft", "to": "Venue: roof"}}
    mcp(hosted, token, "ask_update", id=i, title="Which day?")
    assert file(i)["context"] == said + "15 Dec. To stop this, answer the question.\n\nVenue: roof"
    mcp(hosted, token, "ask_update", id=i, default_at=(when.astimezone(timezone.utc) + timedelta(hours=1)).isoformat())
    assert "(UTC): 15 Dec." in file(i)["context"]
    mcp(hosted, token, "ask_update", id=i, default_answer="", default_at="")
    assert file(i)["context"] == "Venue: roof" and not {"default_line", "default_offset"} & set(file(i))


def test_the_line_is_gone_after_wait_for_me_an_answer_and_a_close(hosted, google):
    token, drive = agent_token(hosted, google), google.drive(DENIS_SUB)
    new = lambda: mcp(hosted, token, "ask_create", **BASE, default_answer="14 Dec", default_at=at(hours=2))["id"]  # noqa: E731
    held, answered, closed, plain = new(), new(), new(), mcp(hosted, token, "ask_create", title="No default?")["id"]
    rewrite(drive, held, default_answer=None, default_at=None, default_held=True)  # an app that left the line in
    rewrite(drive, answered, status="answered", answer="15 Dec", answered_at=z(at(hours=0)))
    mine = {a["id"]: a for a in mcp(hosted, token, "asks_mine")["asks"]}
    assert mine[held]["context"] is None and mine[answered]["context"] is None
    for i in (held, answered, closed):
        assert mcp(hosted, token, "ask_close", id=i)["context"] is None
        doc = json.loads(drive.file(f"ask-{i}.json")["content"])
        assert doc["context"] is None and not {"default_line", "default_offset"} & set(doc)
    assert not {"default_line", "default_offset"} & set(json.loads(drive.file(f"ask-{plain}.json")["content"]))


def test_the_feed_knows_the_deadline_until_it_is_removed(hosted, google):
    token = agent_token(hosted, google)
    ask = mcp(hosted, token, "ask_create", **BASE, default_answer="14 Dec", default_at=at(hours=2))
    store, agents = hosted.app.state.store, hosted.app.state.accounts.agents(DENIS_SUB)
    due = lambda: [d["ask_id"] for d in (store.get("feeds", agents[0]["id"]) or {}).get("due") or []]  # noqa: E731
    assert due() == [ask["id"]]
    mcp(hosted, token, "ask_update", id=ask["id"], default_answer="", default_at="")
    assert due() == []
    mcp(hosted, token, "ask_update", id=ask["id"], default_answer="15 Dec", default_at=at(hours=5))
    assert due() == [ask["id"]]
    mcp(hosted, token, "ask_close", id=ask["id"])
    assert due() == []


def test_wait_for_me_written_by_the_app_reaches_the_agent(hosted, google):
    token = agent_token(hosted, google)
    ask = mcp(hosted, token, "ask_create", **BASE, default_answer="14 Dec", default_at=at(hours=2))
    rewrite(google.drive(DENIS_SUB), ask["id"], default_answer=None, default_at=None, default_held=True)
    mine = mcp(hosted, token, "asks_mine")["asks"][0]
    assert (mine["status"], mine["default_held"], mine["default_answer"], mine["default_due"]) == ("open", True, None, False)
    refused = mcp(hosted, token, "ask_update", id=ask["id"], default_answer="14 Dec", default_at=at(hours=5))
    assert "wait for the answer" in refused
    rewrite(google.drive(DENIS_SUB), ask["id"], default_held="yes")  # not the app's mark
    assert mcp(hosted, token, "asks_mine")["asks"][0]["default_held"] is False


def test_the_tools_say_what_always_waits(hosted, google):
    tools = tools_list(hosted, agent_token(hosted, google))
    text = tools["ask_create"] if isinstance(tools["ask_create"], str) else tools["ask_create"]["description"]
    assert "wait for your user's answer" in text and "easy to undo" in text
    mine = tools["asks_mine"] if isinstance(tools["asks_mine"], str) else tools["asks_mine"]["description"]
    assert "You may now" in mine and "keep waiting" in mine  # allowed, not ordered (OpenAI 3.3b)


# ---------- the hourly wake-up of agents with a webhook ----------

SA = "sweep@project.iam.gserviceaccount.com"


@pytest.fixture
def swept(google):
    app, store = build(google, settings=dataclasses.replace(settings_for(), sweep_service_account=SA))
    with TestClient(app, base_url=PUBLIC) as client:
        client.store, client.google = store, google
        yield client


def sweep_now(client, google) -> dict:
    headers = {"Authorization": f"Bearer {google.id_token('1234567890', SA, PUBLIC)}"}
    response = client.post("/internal/sweep", headers=headers)
    assert response.status_code == 200, response.text
    assert client.app.state.webhooks.flush(5)
    return response.json()


def test_the_sweep_calls_the_webhook_once_when_the_deadline_passed(swept, google, monkeypatch):
    token = agent_token(swept, google)
    agent = swept.get("/api/agents", headers=id_token(google)).json()["agents"][0]
    swept.patch(f"/api/agents/{agent['id']}", json={"webhook_url": "https://hooks.example/qt"}, headers=id_token(google))
    due = mcp(swept, token, "ask_create", **BASE, default_answer="14 Dec", default_at=at(hours=2))
    held = mcp(swept, token, "ask_create", title="Held?", default_answer="Yes", default_at=at(hours=2))
    mcp(swept, token, "ask_create", title="Later?", default_answer="Yes", default_at=at(days=3))
    rewrite(google.drive(DENIS_SUB), held["id"], default_answer=None, default_at=None, default_held=True)
    sweep_now(swept, google)
    assert google.webhook_calls == []
    later = datetime.now(timezone.utc) + timedelta(hours=3)
    monkeypatch.setattr(swept.app.state.feed, "clock", later.timestamp)
    monkeypatch.setattr(hosted_records, "utc_now", lambda: z(later.isoformat()))
    google.webhook_statuses.extend([200, 200])
    sweep_now(swept, google)
    sweep_now(swept, google)
    assert len(google.webhook_calls) == 1  # not for the held one, not twice
    body = json.loads(google.webhook_calls[0].content)
    assert (body["type"], body["ask"]["id"], body["ask"]["answer"]) == ("ask.default_due", due["id"], None)
    assert body["ask"]["default_due"] is True and body["event"] == {"id": None, "at": due["default_at"]}


def test_a_switched_off_agent_is_not_called(swept, google, monkeypatch):
    token = agent_token(swept, google)
    agent = swept.get("/api/agents", headers=id_token(google)).json()["agents"][0]
    swept.patch(f"/api/agents/{agent['id']}", json={"webhook_url": "https://hooks.example/qt", "wake": False},
                headers=id_token(google))
    mcp(swept, token, "ask_create", **BASE, default_answer="14 Dec", default_at=at(hours=2))
    monkeypatch.setattr(swept.app.state.feed, "clock", (datetime.now(timezone.utc) + timedelta(hours=3)).timestamp)
    sweep_now(swept, google)
    assert google.webhook_calls == []

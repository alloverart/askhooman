"""The net under a lost wake-up (SPEC v5 "2. Waking the agent"). The app writes the user's answer to their Drive and then
tells the bridge with one POST /api/events. When that call never comes, the bridge finds the answer itself the next time
the agent that asked reads its asks, its tasks or its event feed, and publishes the event then: once, only in that
agent's feed, and only for what happened since the net exists."""

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from server.hosted.app import create_hosted_app
from server.hosted.feed import CHECK_EVERY, FEED_MAX, EventFeed
from server.hosted.store import MemoryStore
from server.hosted.webhooks import WebhookSender

from .fake_drive import app_action, app_task_reply
from .hosted_support import DENIS_SUB as USER
from .hosted_support import OLGA_EMAIL as OTHER_EMAIL
from .hosted_support import OLGA_SUB as OTHER_USER
from .hosted_support import PUBLIC, id_token, mcp, settings_for, tool_result
from .test_hosted_records import agent_token as connect_agent
from .test_hosted_voice import rewrite

HOOK = "https://hooks.example/wake"
SCOUT, WRITER = "Scout", "Writer"  # two agents of one user


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Clock:
    """The bridge's clock, moved by the test."""

    def __init__(self):
        self.ahead = 0.0

    def __call__(self) -> float:
        return time.time() + self.ahead


@pytest.fixture
def clock(hosted, google, monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(hosted.app.state.feed, "clock", clock)
    for sub in (USER, OTHER_USER):
        google.drive(sub).on_time()
    return clock


def agent_token(hosted, google, name: str = SCOUT, **who) -> str:
    return connect_agent(hosted, google, name, **who)


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def agent_id(hosted, google, name: str = SCOUT, **who) -> str:
    agents = hosted.get("/api/agents", headers=id_token(google, **who)).json()["agents"]
    return next(a["id"] for a in agents if a["name"] == name)


def ask(hosted, token: str, title: str = "Ship?", **fields) -> int:
    return tool_result(mcp(hosted, token, "ask_create", {"title": title, **fields}))["id"]


def answer(google, ask_id: int, text: str = "Yes", sub: str = USER) -> dict:
    """The user answers and the call to the bridge is lost: only the file in their Drive changes."""
    return app_action(google.drive(sub), ask_id, "answered", answer=text)["events"][-1]


def tell(hosted, google, **body) -> dict:
    """The app's call to the bridge (the first one, or a retry)."""
    sent = hosted.post("/api/events", json=body, headers=id_token(google))
    assert sent.status_code == 202, sent.text
    return sent.json()


def poll(hosted, token: str, after: str | None = "0", wait: float = 0) -> dict:
    params = {"wait": wait} if after is None else {"after": after, "wait": wait}
    page = hosted.get("/api/agent/events", params=params, headers=bearer(token))
    assert page.status_code == 200, page.text
    return page.json()


def polled(hosted, token: str, count: int) -> list[dict]:
    """The first `count` events, as an agent gets them: it polls on from the cursor. The first event answers a held poll
    at once, so two that one look finds may come in one page or in two."""
    got, cursor = [], "0"
    for _ in range(count):
        page = poll(hosted, token, cursor, wait=5)
        got, cursor = got + page["events"], page["cursor"]
        if len(got) >= count:
            break
    return got


def fed(hosted, agent: str) -> list[tuple]:
    """What the agent's feed holds, read past the route (so without a look into Drive)."""
    events = (hosted.store.get("feeds", agent) or {}).get("events") or []
    return [(e["type"], e.get("ask_id") or e.get("task_id"), e["event"]["id"]) for e in events]


def drive_reads(google, sub: str = USER) -> list[tuple[str, str]]:
    return [(method, path) for method, path, _ in google.drive(sub).calls(path_prefix="/drive/v3/files")]


# ---------- the goal: a lost call no longer leaves the agent asleep ----------

@pytest.mark.parametrize("every", [5, 50, 290])  # seconds between its polls
def test_a_lost_call_reaches_the_polling_agent_within_5_minutes(hosted, google, clock, every):
    token = agent_token(hosted, google)
    ask_id = ask(hosted, token)
    cursor = poll(hosted, token)["cursor"]  # a poll just before the answer: it looked and found nothing
    given = answer(google, ask_id)
    got, started = [], clock.ahead
    while not got:
        clock.ahead += every
        assert clock.ahead - started <= 300, "the agent still sleeps after 5 minutes"
        page = poll(hosted, token, cursor)
        got, cursor = page["events"], page["cursor"]
    assert [(e["type"], e["ask_id"], e["event"]) for e in got] == [
        ("ask.answered", ask_id, {"id": given["id"], "at": given["at"]})]
    assert set(got[0]) == {"id", "type", "ask_id", "event", "at"}  # what an event always carried, nothing more
    for _ in range(40):  # and never again
        clock.ahead += 100
        page = poll(hosted, token, cursor)
        assert page == {"events": [], "cursor": cursor}


def test_a_held_poll_gets_it_as_soon_as_the_bridge_looked(hosted, google, clock):
    token = agent_token(hosted, google)
    ask_id = ask(hosted, token)
    answer(google, ask_id)
    started = time.monotonic()
    page = poll(hosted, token, after=None, wait=20)  # a listener that just started, with no cursor yet
    assert [e["ask_id"] for e in page["events"]] == [ask_id] and page["cursor"] == "1"
    assert time.monotonic() - started < 5


def test_ask_wait_finds_a_lost_answer(hosted, google, clock):
    token = agent_token(hosted, google)
    ask_id = ask(hosted, token)
    answer(google, ask_id)
    got = tool_result(mcp(hosted, token, "ask_wait", {"timeout": 10}))
    assert [(e["type"], e["ask_id"]) for e in got["events"]] == [("ask.answered", ask_id)]
    assert tool_result(mcp(hosted, token, "ask_wait", {"timeout": 0})) == {"events": []}


def test_a_lost_reply_on_a_task(hosted, google, clock):
    token = agent_token(hosted, google)
    task_id = tool_result(mcp(hosted, token, "task_create", {"title": "Get the fabric"}))["id"]
    replied = app_task_reply(google.drive(USER), task_id, "Any news?")["events"][-1]
    page = poll(hosted, token)
    assert [(e["type"], e["task_id"], e["event"]["id"]) for e in page["events"]] == [
        ("task.replied", task_id, replied["id"])]
    # the next reply is another event; one the agent has acted on needs none
    tool_result(mcp(hosted, token, "task_answer", {"id": task_id, "text": "Tomorrow"}))
    second = app_task_reply(google.drive(USER), task_id, "And now?")["events"][-1]
    tool_result(mcp(hosted, token, "tasks_mine"))
    assert fed(hosted, agent_id(hosted, google)) == [
        ("task.replied", task_id, replied["id"]), ("task.replied", task_id, second["id"])]
    app_task_reply(google.drive(USER), task_id, "Thanks")
    tool_result(mcp(hosted, token, "task_answer", {"id": task_id, "text": "Done"}))
    tool_result(mcp(hosted, token, "tasks_mine"))
    assert len(fed(hosted, agent_id(hosted, google))) == 2


@pytest.mark.parametrize("read", ["asks_mine", "rest"])
def test_reading_its_asks_publishes_it_too_and_calls_the_webhook(hosted, google, clock, read):
    token = agent_token(hosted, google)
    agent = agent_id(hosted, google)
    hosted.patch(f"/api/agents/{agent}", json={"webhook_url": HOOK}, headers=id_token(google))
    ask_id = ask(hosted, token)
    given = answer(google, ask_id, "Yes, today")
    google.webhook_statuses.extend([200] * 5)
    for _ in range(3):
        if read == "rest":  # what `asks.py list --mine` calls
            mine = hosted.get("/api/asks", params={"agent": "scout"}, headers=bearer(token)).json()
        else:
            mine = tool_result(mcp(hosted, token, "asks_mine"))
        assert mine["asks"][0]["answer"] == "Yes, today" and "events" not in mine["asks"][0]
    assert fed(hosted, agent) == [("ask.answered", ask_id, given["id"])]
    assert hosted.app.state.webhooks.flush(5)
    assert len(google.webhook_calls) == 1  # the same call the app's POST makes
    body = json.loads(google.webhook_calls[0].content)
    assert (body["type"], body["ask"]["id"], body["answer"]) == ("ask.answered", ask_id, "Yes, today")
    assert body["event"] == {"id": given["id"], "at": given["at"]} and "events" not in body["ask"]


# ---------- exactly once ----------

def test_the_apps_retry_after_the_net_wakes_nobody_again(hosted, google, clock):
    token = agent_token(hosted, google)
    agent = agent_id(hosted, google)
    hosted.patch(f"/api/agents/{agent}", json={"webhook_url": HOOK}, headers=id_token(google))
    google.webhook_statuses.extend([200] * 5)
    ask_id = ask(hosted, token)
    answer(google, ask_id)
    assert len(poll(hosted, token)["events"]) == 1
    clock.ahead += 20 * 3600  # the phone came back the next morning
    assert tell(hosted, google, ask_id=ask_id, kind="answered") == {"queued": 0, "fed": 0}
    assert hosted.app.state.webhooks.flush(5) and len(google.webhook_calls) == 1
    assert len(fed(hosted, agent)) == 1


def test_the_call_that_came_leaves_the_net_nothing_to_do(hosted, google, clock):
    token = agent_token(hosted, google)
    ask_id = ask(hosted, token)
    task_id = tool_result(mcp(hosted, token, "task_create", {"title": "Get the fabric"}))["id"]
    answer(google, ask_id)
    app_task_reply(google.drive(USER), task_id, "Any news?")
    assert tell(hosted, google, ask_id=ask_id, kind="answered")["fed"] == 1
    assert tell(hosted, google, task_id=task_id, kind="replied")["fed"] == 1
    for _ in range(4):
        tool_result(mcp(hosted, token, "asks_mine"))
        tool_result(mcp(hosted, token, "tasks_mine"))
        poll(hosted, token)
        clock.ahead += CHECK_EVERY + 1
    assert [e[:2] for e in fed(hosted, agent_id(hosted, google))] == [("ask.answered", ask_id),
                                                                     ("task.replied", task_id)]


@pytest.mark.parametrize("kind", ["answered", "closed", "reopened"])
def test_a_retry_of_a_call_whose_reply_was_lost(hosted, google, clock, kind):
    token = agent_token(hosted, google)
    ask_id = ask(hosted, token)
    drive = google.drive(USER)
    app_action(drive, ask_id, "answered", answer="Yes")
    if kind != "answered":
        app_action(drive, ask_id, kind)
    assert tell(hosted, google, ask_id=ask_id, kind=kind) == {"queued": 0, "fed": 1}
    assert tell(hosted, google, ask_id=ask_id, kind=kind) == {"queued": 0, "fed": 0}
    assert [e[0] for e in fed(hosted, agent_id(hosted, google))] == [f"ask.{kind}"]


def test_reads_and_calls_at_the_same_moment_on_two_instances(hosted, google, clock):
    """Two instances of the service on one store: the agent's reads and the app's call race for the same answer."""
    public_http = httpx.Client(transport=google.public_transport())
    twin_app = create_hosted_app(settings_for(), store=hosted.store, http=httpx.Client(transport=google.transport()),
                                 public_http=public_http, webhooks=WebhookSender(public_http, retry_delays=(0.01,)))
    token = agent_token(hosted, google)
    agent = agent_id(hosted, google)
    hosted.patch(f"/api/agents/{agent}", json={"webhook_url": HOOK}, headers=id_token(google))
    google.webhook_statuses.extend([200] * 50)
    asks = [ask(hosted, token, f"Question {n}?") for n in range(5)]
    for ask_id in asks:
        answer(google, ask_id)
    with TestClient(twin_app, base_url=PUBLIC) as twin, ThreadPoolExecutor(12) as pool:
        gate = threading.Barrier(12)

        def go(n):
            gate.wait(10)
            client = (hosted, twin)[n % 2]
            if n % 3 == 0:
                tool_result(mcp(client, token, "asks_mine"))
            elif n % 3 == 1:
                poll(client, token)
            else:
                tell(client, google, ask_id=asks[n % 5], kind="answered")
        list(pool.map(go, range(12)))
        assert hosted.app.state.webhooks.flush(5) and twin_app.state.webhooks.flush(5)
    assert sorted(e[1] for e in fed(hosted, agent)) == asks
    assert sorted(json.loads(c.content)["ask"]["id"] for c in google.webhook_calls) == asks


def test_an_answer_whose_event_fell_out_of_a_full_feed_is_not_news(hosted, google, clock):
    """The feed keeps FEED_MAX events. An answer still waiting for the agent after that many others was published:
    publishing it again would push out the next one, and so on in circles."""
    token = agent_token(hosted, google)
    agent, feed = agent_id(hosted, google), hosted.app.state.feed
    first, second = ask(hosted, token, "First?"), ask(hosted, token, "Second?")
    for ask_id in (first, second):
        answer(google, ask_id)
        tell(hosted, google, ask_id=ask_id, kind="answered")
    for n in range(FEED_MAX):
        at = datetime.now(timezone.utc).isoformat()
        feed.publish(agent, {"type": "ask.answered", "ask_id": 1000 + n, "event": {"id": 2, "at": at}})
    assert first not in [e[1] for e in fed(hosted, agent)]
    before = hosted.store.get("feeds", agent)["seq"]
    for _ in range(3):
        tool_result(mcp(hosted, token, "asks_mine"))
        poll(hosted, token)
        clock.ahead += CHECK_EVERY + 1
    assert hosted.store.get("feeds", agent)["seq"] == before
    third = ask(hosted, token, "Third?")  # what is lost after that is still found
    answer(google, third)
    tool_result(mcp(hosted, token, "asks_mine"))
    assert fed(hosted, agent)[-1][1] == third


# ---------- closed, reopened, answered again ----------

def test_only_the_answer_that_stands_is_news(hosted, google, clock):
    token = agent_token(hosted, google)
    agent, drive = agent_id(hosted, google), google.drive(USER)
    closed, reopened, changed = (ask(hosted, token, t) for t in ("Closed?", "Reopened?", "Changed?"))

    def read():
        tool_result(mcp(hosted, token, "asks_mine", {"status": "all"}))
        poll(hosted, token)
        clock.ahead += CHECK_EVERY + 1
    answer(google, closed)
    app_action(drive, closed, "closed")
    answer(google, reopened)
    app_action(drive, reopened, "reopened")
    read()
    assert fed(hosted, agent) == []
    again = answer(google, reopened, "Yes after all")  # answered again: another event
    one = answer(google, changed, "Blue")
    read()
    assert sorted(fed(hosted, agent)) == sorted([("ask.answered", reopened, again["id"]),
                                                 ("ask.answered", changed, one["id"])])
    two = answer(google, changed, "Green")  # the answer replaced
    read()
    assert fed(hosted, agent)[2:] == [("ask.answered", changed, two["id"])]
    app_action(drive, changed, "reopened")
    three = answer(google, changed, "Red")
    assert tell(hosted, google, ask_id=changed, kind="answered")["fed"] == 1
    read()
    assert fed(hosted, agent)[3:] == [("ask.answered", changed, three["id"])]


def test_a_found_answer_cancels_the_wake_up_at_the_deadline(hosted, google, clock):
    token = agent_token(hosted, google)
    agent = agent_id(hosted, google)
    when = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    ask_id = ask(hosted, token, default_answer="Yes", default_at=when)
    answer(google, ask_id, "No")
    poll(hosted, token)
    clock.ahead += 3 * 3600
    poll(hosted, token)
    assert [e[0] for e in fed(hosted, agent)] == ["ask.answered"]


# ---------- no flood ----------

def test_answers_from_before_the_net_stay_quiet(hosted, google, clock):
    """The first read after the release: whatever was answered before it is left alone."""
    token = agent_token(hosted, google)
    agent = agent_id(hosted, google)
    for n in range(5):
        answer(google, ask(hosted, token, f"Old {n}?"))
    task_id = tool_result(mcp(hosted, token, "task_create", {"title": "Get the fabric"}))["id"]
    app_task_reply(google.drive(USER), task_id, "Any news?")
    time.sleep(0.01)
    hosted.store.delete("wakes", "net")  # as if the release happened now
    hosted.app.state.waker._since = None
    assert hosted.app.state.waker.started() == pytest.approx(time.time(), abs=2)
    time.sleep(0.01)
    tool_result(mcp(hosted, token, "asks_mine"))
    tool_result(mcp(hosted, token, "tasks_mine"))
    poll(hosted, token)
    assert fed(hosted, agent) == []
    new = ask(hosted, token, "New?")
    answer(google, new)
    tool_result(mcp(hosted, token, "asks_mine"))
    assert [e[1] for e in fed(hosted, agent)] == [new]


def test_the_release_moment_is_kept_for_the_instances_that_start_later(hosted, google):
    first = hosted.app.state.waker.started()
    twin = create_hosted_app(settings_for(), store=hosted.store, http=httpx.Client(transport=google.transport()),
                             public_http=httpx.Client(transport=google.public_transport()))
    time.sleep(0.01)
    assert twin.state.waker.started() == first


def test_an_answer_older_than_the_feed_keeps_events_stays_quiet(hosted, google, clock):
    token = agent_token(hosted, google)
    ask_id = ask(hosted, token)
    answer(google, ask_id)
    clock.ahead = 6 * 86400 + 60
    tool_result(mcp(hosted, token, "asks_mine"))
    assert poll(hosted, token)["events"] == []
    clock.ahead = 5 * 86400  # an agent back after five days still hears of it
    hosted.app.state.feed.forget(agent_id(hosted, google))
    assert [e["ask_id"] for e in poll(hosted, token)["events"]] == [ask_id]


def test_an_agent_connected_anew_is_not_told_of_its_predecessors_answers(hosted, google, clock):
    old = agent_token(hosted, google)
    ask_id = ask(hosted, old)
    answer(google, ask_id)
    hosted.delete(f"/api/agents/{agent_id(hosted, google)}", headers=id_token(google))
    time.sleep(0.01)
    token = agent_token(hosted, google)  # the same name: it owns the ask, and reads it when it starts
    mine = tool_result(mcp(hosted, token, "asks_mine"))
    assert mine["asks"][0]["id"] == ask_id
    assert poll(hosted, token)["events"] == []


def test_the_wake_switch(hosted, google, clock):
    token = agent_token(hosted, google)
    agent = agent_id(hosted, google)

    def switch(on):
        time.sleep(0.01)
        hosted.patch(f"/api/agents/{agent}", json={"wake": on}, headers=id_token(google)).raise_for_status()
        time.sleep(0.01)
    switch(False)
    answer(google, ask(hosted, token, "While off?"))
    tool_result(mcp(hosted, token, "asks_mine"))
    lists = len(drive_reads(google))
    assert poll(hosted, token)["events"] == []
    assert len(drive_reads(google)) == lists  # nothing to look for
    switch(True)
    clock.ahead += CHECK_EVERY + 1
    tool_result(mcp(hosted, token, "asks_mine"))
    assert poll(hosted, token)["events"] == []  # on means from now on
    on = ask(hosted, token, "While on?")
    answer(google, on)
    switch(True)  # already on: nothing changes
    tool_result(mcp(hosted, token, "asks_mine"))
    assert [e[1] for e in fed(hosted, agent)] == [on]


def test_a_history_with_junk_in_it_publishes_nothing(hosted, google, clock):
    """The files are the user's: an event without a number or a time can't be told from the next one."""
    token = agent_token(hosted, google)
    now = datetime.now(timezone.utc)
    for event in ({"id": "2", "at": now.isoformat()}, {"id": 2, "at": "yesterday"}, {"id": True, "at": now.isoformat()},
                  {"id": 2}, {"id": 2, "at": (now + timedelta(days=30)).isoformat()}, None):
        ask_id = ask(hosted, token)
        doc = answer(google, ask_id)
        events = google.drive(USER).doc(ask_id)["events"][:1]
        rewrite(google.drive(USER), ask_id, events=events + ([{**event, "kind": doc["kind"]}] if event else []))
    assert len(tool_result(mcp(hosted, token, "asks_mine"))["asks"]) == 6
    assert poll(hosted, token)["events"] == []
    clock.ahead += CHECK_EVERY + 1  # and such a file hides no other answer
    answer(google, ask_id := ask(hosted, token))
    rewrite(google.drive(USER), ask(hosted, token), created_at="0001-01-01T00:00:00+14:00", status="answered", events=[
        {"id": 2, "kind": "answered", "at": "0001-01-01T00:00:00+14:00"}])
    assert [e["ask_id"] for e in poll(hosted, token)["events"]] == [ask_id]


def test_a_device_whose_clock_is_behind(hosted, google, clock):
    """A new agent's first question, answered at once on a computer that is ten minutes slow: by its clock that was before
    the agent was connected."""
    token = agent_token(hosted, google)
    ask_id = ask(hosted, token)
    answer(google, ask_id)
    slow = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(timespec="milliseconds")
    events = google.drive(USER).doc(ask_id)["events"]
    rewrite(google.drive(USER), ask_id, answered_at=slow, events=[events[0], {**events[1], "at": slow}])
    assert [e["ask_id"] for e in poll(hosted, token)["events"]] == [ask_id]


# ---------- whose feed ----------

def test_a_read_publishes_only_into_the_readers_own_feed(hosted, google, clock):
    scout, writer = agent_token(hosted, google, SCOUT), agent_token(hosted, google, WRITER)
    stranger = agent_token(hosted, google, SCOUT, sub=OTHER_USER, email=OTHER_EMAIL)  # the same name, another user
    feeds = [agent_id(hosted, google, SCOUT), agent_id(hosted, google, WRITER),
             agent_id(hosted, google, SCOUT, sub=OTHER_USER, email=OTHER_EMAIL)]
    ask_id = ask(hosted, scout)
    assert ask(hosted, stranger) == ask_id  # ids are per user
    answer(google, ask_id)
    task_id = tool_result(mcp(hosted, scout, "task_create", {"title": "Get the fabric"}))["id"]
    app_task_reply(google.drive(USER), task_id, "Any news?")
    for token in (writer, stranger):  # everything the others can read
        for tool, args in (("asks_mine", {}), ("tasks_mine", {}), ("asks_list", {}), ("tasks_list", {}),
                           ("asks_list", {"agent": "scout"}), ("tasks_list", {"agent": "scout"}),
                           ("ask_wait", {"timeout": 0})):
            tool_result(mcp(hosted, token, tool, args))
        poll(hosted, token)
    assert [fed(hosted, f) for f in feeds] == [[], [], []]
    assert len(polled(hosted, scout, 2)) == 2
    assert [len(fed(hosted, f)) for f in feeds] == [2, 0, 0]


# ---------- privacy ----------

def test_no_text_of_an_ask_or_an_answer_in_the_store_or_the_log(hosted, google, clock, caplog):
    caplog.set_level(logging.DEBUG)
    token = agent_token(hosted, google)
    ask_id = ask(hosted, token, "SECRETTITLE?", context="SECRETCONTEXT", options=["SECRETOPTION"])
    answer(google, ask_id, "SECRETANSWER")
    task_id = tool_result(mcp(hosted, token, "task_create", {"title": "SECRETTASK"}))["id"]
    app_task_reply(google.drive(USER), task_id, "SECRETREPLY")
    assert len(polled(hosted, token, 2)) == 2
    tool_result(mcp(hosted, token, "asks_mine"))
    kept = json.dumps(hosted.store._data, default=str)
    assert "ask.answered" in kept and "SECRET" not in kept
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("asks")]
    assert any("published late" in line for line in ours) and not any("SECRET" in line for line in ours)


# ---------- cost ----------

def test_reading_its_asks_costs_no_more_drive_calls(hosted, google, clock):
    token = agent_token(hosted, google)
    ids = [ask(hosted, token, f"Question {n}?") for n in range(3)]
    tool_result(mcp(hosted, token, "asks_mine"))
    answer(google, ids[0])
    before = len(drive_reads(google))
    tool_result(mcp(hosted, token, "asks_mine"))
    assert len(fed(hosted, agent_id(hosted, google))) == 1
    file = google.drive(USER).file(f"ask-{ids[0]}.json")["id"]
    assert drive_reads(google)[before:] == [("GET", "/drive/v3/files"), ("GET", f"/drive/v3/files/{file}")]
    tool_result(mcp(hosted, token, "asks_mine"))  # nothing changed: the listing alone, as before
    assert len(drive_reads(google)) == before + 3


def test_an_hour_of_polling_lists_drive_every_three_minutes_at_most(hosted, google, clock):
    token = agent_token(hosted, google)
    other = agent_token(hosted, google, WRITER)
    for n in range(4):
        ask(hosted, token, f"Question {n}?")
        answer(google, ask(hosted, other, f"Theirs {n}?"))
    drive = google.drive(USER)
    before = len(drive.requests)
    for _ in range(240):  # an hour of a poll every 15 s
        poll(hosted, token)
        clock.ahead += 15
    calls = drive.requests[before:]
    assert 15 <= len(calls) <= 21  # one listing each time, and no file: nothing of this agent's was answered
    assert {path for _, path, _ in calls} == {"/drive/v3/files"}
    assert all("modifiedTime > '" in params["q"] for _, _, params in calls)  # only what changed lately


def test_two_instances_share_the_three_minutes():
    now = [1_800_000_000.0]
    store = MemoryStore()
    one, two = (EventFeed(store, clock=lambda: now[0]) for _ in range(2))
    looks = []
    for second in range(0, 3600, 25):  # the polls land on either instance
        now[0] = 1_800_000_000.0 + second
        feed = (one, two)[second // 25 % 2]
        if feed.claim_check("ag_one"):
            looks.append(second)
    assert all(CHECK_EVERY <= b - a <= CHECK_EVERY + 50 for a, b in zip(looks, looks[1:]))
    assert one.claim_check("ag_two") and not two.claim_check("ag_two")  # each agent has its own
    now[0] += 170  # an instance that hears of another's look counts from that look, not from when it heard
    assert one.claim_check("ag_three")
    now[0] += 170
    assert not two.claim_check("ag_three")
    now[0] += 11
    assert two.claim_check("ag_three") and not one.claim_check("ag_three")


# ---------- the net never gets in the way ----------

@pytest.mark.anyio
async def test_a_slow_look_into_drive_holds_up_no_event():
    feed = EventFeed(MemoryStore(), poll_every=30)
    slow = threading.Event()
    threading.Timer(0.2, lambda: feed.publish("ag_one", {"type": "ask.closed", "ask_id": 7, "event": None})).start()
    started = time.monotonic()
    page = await feed.wait("ag_one", "0", 10, check=lambda: slow.wait(8))
    assert [e["ask_id"] for e in page["events"]] == [7] and time.monotonic() - started < 2
    slow.set()


@pytest.mark.anyio
async def test_a_poll_that_does_not_wait_gives_the_look_a_few_seconds(monkeypatch):
    monkeypatch.setattr("server.hosted.feed.CHECK_WAIT", 0.3)
    feed, slow = EventFeed(MemoryStore(), poll_every=30), threading.Event()
    started = time.monotonic()
    assert await feed.wait("ag_one", "0", 0, check=lambda: slow.wait(8)) == {"events": [], "cursor": "0"}
    assert 0.25 < time.monotonic() - started < 2
    slow.set()


def test_drive_down_or_the_store_failing_costs_only_the_wake_up(hosted, google, clock, monkeypatch):
    token = agent_token(hosted, google)
    ask_id = ask(hosted, token)
    answer(google, ask_id)
    google.drive(USER).down = True
    assert poll(hosted, token) == {"events": [], "cursor": "0"}
    google.drive(USER).down = False
    feed = hosted.app.state.feed

    def broken(*args, **kwargs):
        raise RuntimeError("the store is down")
    with monkeypatch.context() as patch:
        patch.setattr(feed, "publish_once", broken)
        assert tool_result(mcp(hosted, token, "asks_mine"))["asks"][0]["answer"] == "Yes"
    with monkeypatch.context() as patch:
        patch.setattr(hosted.store, "transact", broken)
        clock.ahead += CHECK_EVERY + 1
        assert poll(hosted, token) == {"events": [], "cursor": "0"}
    clock.ahead += CHECK_EVERY + 1
    assert [e["ask_id"] for e in poll(hosted, token)["events"]] == [ask_id]  # the next look finds it

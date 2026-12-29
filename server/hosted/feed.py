"""The agent's event feed (SPEC v5 "Waking the agent"). Most agents run where nothing can reach them (a Claude Code
session behind NAT, Codex on a desktop), so instead of only calling webhooks the bridge keeps each agent's events and
the agent's side fetches them over a connection it opens itself: the REST long poll GET /api/agent/events, MCP
ask_wait, the Claude Code channel plugin and `asks.py listen` all read this feed.

  feeds/{agent id}   {seq, events: [{id, type, ask_id | task_id, event: {id, at}, at, t}], mcp_cursor,
                      due: [{ask_id, at, t}], cut, checked}

`due` holds the deadlines of the agent's open asks with a default answer (SPEC 9): an id and a time, no text. A read
turns the ones that passed into `ask.default_due` events, so a held poll fires on time without a scheduler.

Events are slim (type and ids): an event only wakes the agent, what happened is read with asks_mine / tasks_mine.
`id` is the agent's sequence number and the cursor is its string. The feed keeps the last FEED_MAX events and none
older than FEED_DAYS; a cursor older than what is kept (or not one of ours) answers `missed: true`, so the agent
rereads its asks and tasks. Delivery is at least once.

What the user did is published once (publish_once): an event is known by its type, its ask or task and its own `event`
{id, at} in that record's history, and the kept events are the memory of what was published. `cut` covers the ones that
FEED_MAX pushed out (_append). A poll with nothing new also looks for what the app never told the bridge (wake.py): that
reads the user's Drive, so an agent's polls do it once in CHECK_EVERY, over all instances (`checked`, claim_check).

Waiting: Cloud Run runs several instances, and the user's event may land on another instance than the agent's long
poll. A waiter wakes at once for events published by its own instance and re-reads the store every POLL_EVERY
seconds for the others'. Waiting never holds a thread: the store is read in a worker thread for a moment, the wait
itself is an asyncio event.
"""

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial

import anyio.to_thread
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from ..mcp_tools import IDENTITY_SCOPE_KEY
from ..rules import _moment
from .store import UNCHANGED, Store

log = logging.getLogger("asks.hosted.feed")

FEED_MAX = 200
FEED_DAYS = 7
WAIT_MAX = 50  # seconds; well under Cloud Run's request timeout
POLL_EVERY = 3.0  # seconds between store re-reads while waiting (events from other instances)
DUE_MAX = 500  # deadlines kept per agent, the latest ones set
MAX_WAITERS = 4  # held polls per agent on one instance; more answer at once (a looping script must not hold every slot)
# A lost event reaches a polling agent within CHECK_EVERY + one held poll (WAIT_MAX) + the look itself: under 4 minutes
CHECK_EVERY = 180.0  # seconds between two looks into Drive for one agent's polls (one files.list each)
CHECK_WAIT = 5.0  # seconds a poll that doesn't wait gives the look; what it finds later is in the next poll
CHECK_THREADS = 4  # looks at the same time on one instance; a Drive that hangs holds these threads and no others
CLOCK_SKEW = 86400.0  # seconds a device's clock (the `at` of what the user did) may be ahead of ours
COLLECTION = "feeds"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _public(event: dict) -> dict:
    return {k: v for k, v in event.items() if k != "t"}


def epoch(value) -> float | None:
    """A date-time with a time zone as epoch seconds, or None if it isn't one (a file of the user's can hold anything)."""
    try:
        at = _moment(value)
    except OverflowError:  # the year 1, or 9999, in another zone
        return None
    return at.timestamp() if at is not None else None


def happened_at(event: dict) -> float | None:
    """When the user did it, by their device's clock (epoch seconds); None if the event doesn't say."""
    inner = event.get("event")
    return epoch(inner.get("at")) if isinstance(inner, dict) else None


def _key(event: dict) -> tuple | None:
    """What makes two feed events the same one; None: it can't be told (no `event` in the record's history)."""
    inner = event.get("event")
    if not isinstance(inner, dict) or inner.get("id") is None or inner.get("at") is None:
        return None
    return event.get("type"), event.get("ask_id"), event.get("task_id"), inner["id"], inner["at"]


def _had(doc: dict | None, event: dict, late: bool) -> bool:
    """Whether this feed had the event. `late` (the net's question): one that may have been among those FEED_MAX pushed
    out counts as had. The app's own call doesn't ask that way: rather a second wake-up than none."""
    key = _key(event)
    if key is None or doc is None:
        return False
    if any(isinstance(e, dict) and _key(e) == key for e in doc.get("events") or []):
        return True
    return late and (happened_at(event) or 0.0) <= (doc.get("cut") or 0.0)


class EventFeed:
    def __init__(self, store: Store, clock=time.time, poll_every: float = POLL_EVERY):
        self.store = store
        self.clock = clock
        self.poll_every = poll_every
        self._waiters: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
        self._checked: dict[str, float] = {}  # agent id -> its last look as this instance knows it (claim_check)
        self._checks = ThreadPoolExecutor(max_workers=CHECK_THREADS, thread_name_prefix="missed-wake")
        self._lock = threading.Lock()

    def _alive(self, events: list, now: float) -> list[dict]:
        oldest = now - FEED_DAYS * 86400
        return [e for e in events if isinstance(e, dict) and e.get("t", now) >= oldest]

    # ---------- writing ----------

    def _append(self, doc: dict | None, new: list[dict], now: float) -> tuple[dict, list[dict]]:
        """(the feed with `new` at its end, the new events as stored). When FEED_MAX pushes events out, `cut` moves to the
        newest moment among them: the net publishes nothing from before it, as it can't tell any more whether that was
        published. Nobody loses by it: an agent that polls got what was lost long before FEED_MAX newer events, and one
        that doesn't comes back with a cursor older than the feed (`missed`)."""
        doc = dict(doc or {})
        seq = int(doc.get("seq") or 0)
        stored = [{"id": seq + n, **event, "at": _iso(now), "t": now} for n, event in enumerate(new, 1)]
        events = self._alive(doc.get("events") or [], now) + stored
        gone = [at for e in events[:-FEED_MAX] if (at := happened_at(e)) is not None and at <= now + CLOCK_SKEW]
        doc.update(seq=seq + len(stored), events=events[-FEED_MAX:])
        if gone:
            doc["cut"] = max(gone + [doc.get("cut") or 0.0])
        return doc, stored

    def publish(self, agent_id: str, event: dict) -> dict:
        """Append one event to the agent's feed (atomically) and wake its waiters here. Returns the event as read."""
        def change(doc):
            doc, stored = self._append(doc, [event], self.clock())
            return doc, stored[0]
        stored = self.store.transact(COLLECTION, agent_id, change)
        self._wake(agent_id)
        return _public(stored)

    def publish_once(self, agent_id: str, event: dict, late: bool = False) -> dict | None:
        """publish(), or None if this feed had the event (_had): the app's call, its retries and the net's finds may
        come in any order and at the same moment on several instances, one of them publishes."""
        def change(doc):
            if _had(doc, event, late):
                return UNCHANGED, None
            doc, stored = self._append(doc, [event], self.clock())
            return doc, stored[0]
        stored = self.store.transact(COLLECTION, agent_id, change)
        if stored is None:
            return None
        self._wake(agent_id)
        return _public(stored)

    def unknown(self, agent_id: str, events: list[dict]) -> list[bool]:
        """For each of `events` whether the net has it to publish (one read of the store, nothing written)."""
        doc = self.store.get(COLLECTION, agent_id)
        return [not _had(doc, event, late=True) for event in events]

    def set_due(self, agent_id: str, ask_id: int, at: str | None) -> None:
        """The deadline of one ask: set, moved, or taken away (None: answered, closed, or no default any more)."""
        def change(doc):
            due = [d for d in (doc or {}).get("due") or [] if d.get("ask_id") != ask_id]
            if at is not None:
                due.append({"ask_id": ask_id, "at": at, "t": datetime.fromisoformat(at).timestamp()})
            if due == ((doc or {}).get("due") or []):
                return UNCHANGED, None
            return {**(doc or {"seq": 0, "events": []}), "due": due[-DUE_MAX:]}, None
        self.store.transact(COLLECTION, agent_id, change)

    def fire_due(self, agent_id: str) -> list[dict]:
        """Turn the deadlines that passed into events, once whoever reads first. Returns the new events."""
        now = self.clock()

        def change(doc):
            due = (doc or {}).get("due") or []
            passed = sorted((d for d in due if d["t"] <= now), key=lambda d: d["t"])
            if not passed:
                return UNCHANGED, []
            doc, new = self._append(doc, [{"type": "ask.default_due", "ask_id": d["ask_id"],
                                           "event": {"id": None, "at": d["at"]}} for d in passed], now)
            return {**doc, "due": [d for d in due if d["t"] > now]}, new
        fired = self.store.transact(COLLECTION, agent_id, change)
        if fired:
            self._wake(agent_id)
        return [_public(e) for e in fired]

    def forget(self, agent_id: str) -> None:
        """The agent was revoked or its user deleted the account: its feed goes too."""
        self.store.delete(COLLECTION, agent_id)
        with self._lock:
            self._checked.pop(agent_id, None)

    def claim_check(self, agent_id: str) -> bool:
        """Whether this poll looks into Drive for the agent: the first one CHECK_EVERY after the last look, whichever
        instance made it. The time of the look is in the feed's document, and each instance remembers it, so the other
        polls cost nothing. False when the store refuses: a poll doesn't fail for a look."""
        now = self.clock()
        with self._lock:
            if 0 <= now - self._checked.get(agent_id, float("-inf")) < CHECK_EVERY:
                return False

        def change(doc):
            last = (doc or {}).get("checked")
            if last is not None and 0 <= now - last < CHECK_EVERY:
                return UNCHANGED, last
            return {**(doc or {"seq": 0, "events": []}), "checked": now}, None
        try:
            last = self.store.transact(COLLECTION, agent_id, change)
        except Exception as exc:
            log.warning("hosted: no look for missed events of agent %s: %s", agent_id, type(exc).__name__)
            return False
        with self._lock:
            self._checked[agent_id] = now if last is None else last
        return last is None

    def close(self) -> None:
        self._checks.shutdown(wait=False, cancel_futures=True)

    def mcp_cursor(self, agent_id: str) -> str | None:
        """ask_wait's cursor, kept by the bridge (MCP clients keep no state between calls)."""
        return (self.store.get(COLLECTION, agent_id) or {}).get("mcp_cursor")

    def set_mcp_cursor(self, agent_id: str, cursor: str) -> None:
        def change(doc):
            if doc is not None and doc.get("mcp_cursor") == cursor:
                return UNCHANGED, None
            return {**(doc or {"seq": 0, "events": []}), "mcp_cursor": cursor}, None
        self.store.transact(COLLECTION, agent_id, change)

    # ---------- reading ----------

    def read(self, agent_id: str, after: str | None) -> dict:
        """{events, cursor}: the events after `after`. No cursor = start now (no events, the latest cursor). A cursor
        that is not ours or older than what is kept: {events: [], cursor: <latest>, missed: true}."""
        doc = self.store.get(COLLECTION, agent_id) or {}
        if any(d["t"] <= self.clock() for d in doc.get("due") or []):
            self.fire_due(agent_id)
            doc = self.store.get(COLLECTION, agent_id) or {}
        seq = int(doc.get("seq") or 0)
        cursor = str(seq)
        if after is None:
            return {"events": [], "cursor": cursor}
        events = self._alive(doc.get("events") or [], self.clock())
        first = events[0]["id"] if events else seq + 1
        n = int(after) if isinstance(after, str) and after.isdigit() else -1
        if n < 0 or n > seq or n < first - 1:
            return {"events": [], "cursor": cursor, "missed": True}
        return {"events": [_public(e) for e in events if e["id"] > n], "cursor": cursor}

    async def wait(self, agent_id: str, after: str | None, wait: float, check: Callable[[], None] | None = None) -> dict:
        """read(), but with nothing new it waits up to `wait` seconds (≤ WAIT_MAX) for the next event. `check` looks for
        what this feed should have and hasn't, publishes it and never raises (wake.Waker.check): it runs beside the wait
        when claim_check says so, after the first read, so a poll without a cursor gets what it finds too."""
        wait = max(0.0, min(float(wait), WAIT_MAX))
        signal = asyncio.Event()
        entry = (asyncio.get_running_loop(), signal)
        with self._lock:  # registered before the first read, so an event in between is not slept through
            waiters = self._waiters.setdefault(agent_id, set())
            if len(waiters) >= MAX_WAITERS:  # this agent already holds enough polls here: answer at once
                wait = 0.0
            waiters.add(entry)
        try:
            page = await anyio.to_thread.run_sync(self.read, agent_id, after)
            deadline = time.monotonic() + wait
            looking = None
            if check is not None and not page["events"] and not page.get("missed") \
                    and await anyio.to_thread.run_sync(self.claim_check, agent_id):
                looking = entry[0].run_in_executor(self._checks, check)
                looking.add_done_callback(lambda _: signal.set())  # read again when it is done, whatever it found
                look_until = time.monotonic() + CHECK_WAIT
            while not page["events"] and not page.get("missed"):
                left = (deadline if looking is None else max(deadline, look_until)) - time.monotonic()
                if left <= 0:
                    break
                try:
                    await asyncio.wait_for(signal.wait(), timeout=min(self.poll_every, left))
                except asyncio.TimeoutError:
                    pass
                signal.clear()
                if looking is not None and looking.done():  # before the read: that one sees what it published
                    looking = None
                page = await anyio.to_thread.run_sync(self.read, agent_id, page["cursor"])
            return page
        finally:
            with self._lock:
                waiters = self._waiters.get(agent_id)
                if waiters is not None:
                    waiters.discard(entry)
                    if not waiters:
                        del self._waiters[agent_id]

    def _wake(self, agent_id: str) -> None:
        with self._lock:
            waiters = list(self._waiters.get(agent_id, ()))
        for loop, signal in waiters:
            try:
                loop.call_soon_threadsafe(signal.set)
            except RuntimeError:  # that loop is closed: its waiter is gone
                pass



def add_feed_route(app: FastAPI, feed: EventFeed, accounts, check: Callable | None = None) -> None:
    """GET /api/agent/events?after=<cursor>&wait=<seconds> with the agent's token (OAuth access token or agent key)
    -> {events, cursor} (+ missed). A long poll: it answers at once when there are events after `after`, else it
    holds the request up to `wait` seconds (≤ WAIT_MAX). Only the calling agent's own events. `check(identity)`: see
    EventFeed.wait."""

    @app.get("/api/agent/events")
    async def agent_events(request: Request, after: str | None = None,
                           wait: float = Query(0, ge=0, le=WAIT_MAX)):
        who = request.scope.get(IDENTITY_SCOPE_KEY)  # set by RequestGuard from the agent's bearer token
        agent_id = getattr(who, "agent_id", None)
        if not agent_id:
            raise HTTPException(401, "call this with your agent token", headers={"WWW-Authenticate": "Bearer"})
        await anyio.to_thread.run_sync(accounts.listened, agent_id)
        page = await feed.wait(agent_id, after, wait, check=partial(check, who) if check is not None else None)
        return JSONResponse(page, headers={"Cache-Control": "no-store"})

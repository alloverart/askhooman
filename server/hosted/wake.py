"""Waking the owner agent (SPEC v5 "2. Waking the agent"): from what the user did to an event in the agent's feed and a
call to its webhook, and the net under a call that got lost.

The app writes the user's answer to their Drive, then tells the bridge once (POST /api/events). When that call never
comes, only the file knows. So whenever the agent itself has the bridge read its asks or tasks, the bridge compares what
it read with the agent's feed, and an answer (or a reply on a task) that never had an event gets it then:

  - its own asks and tasks (asks_mine, tasks_mine, REST ?agent=<itself>): what was read anyway, no extra call to Drive;
  - its event feed (the long poll, ask_wait): once in feed.CHECK_EVERY per agent, one listing of the files that changed
    lately and a download of the ones that could matter.

No job goes through the Drives for this: the policy says the server reads a user's asks and tasks to carry out a request
of the user or one of their agents, and an agent that asks for nothing can't be woken through its feed either.

What the net publishes is what the app's call would have (Waker.wake is the only way for both), into the reading agent's
feed only, and once (EventFeed.publish_once). Not news, so never published by the net: what happened before the net
first ran here, before the agent was connected or its wake switch was last turned on, more than LATE_DAYS ago, or while
the switch is off; an ask that is closed or open again; a reply the agent has acted on.

The store keeps ids and times for this, as for every event: no text. The log says the same.
"""

import logging
import uuid

from ..db import utc_now
from ..task_rules import OPEN, reply_file_ids
from .accounts import HostedIdentity
from .feed import CLOCK_SKEW, FEED_DAYS, EventFeed, epoch, happened_at
from .records import HostedAsks, HostedTasks
from .store import UNCHANGED
from .voice import for_reader, for_task_reader

log = logging.getLogger("asks.hosted.wake")

# The feed is the memory of what was published. It keeps an event FEED_DAYS after it was published, which may be CLOCK_SKEW
# before the time the device wrote on it: within LATE_DAYS of that time the memory is complete.
LATE_DAYS = FEED_DAYS - CLOCK_SKEW / 86400
COLLECTION, KEY = "wakes", "net"  # {since}: when the net first ran on this deployment


# ---------- the events ----------

def last_event(events: list, kind: str) -> dict | None:
    """The latest event of that kind in a record's history, as {id, at}: what tells one answer from the next."""
    found = [e for e in events if e.get("kind") == kind]
    return {"id": found[-1].get("id"), "at": found[-1].get("at")} if found else None


def ask_payload(kind: str, ask: dict, events: list) -> dict:
    """What happened to an ask (`kind`: answered, closed, reopened): the webhook's body before the owner's view."""
    payload = {"type": f"ask.{kind}", "ask": ask, "event": last_event(events, kind), "sent_at": utc_now()}
    if kind == "answered":
        payload["answer"] = ask["answer"]
    elif kind == "closed":
        payload["resolution"] = ask["resolution"]
    return payload


def task_payload(task: dict, events: list) -> dict:
    """The user's latest reply on a task. `event` is None if there is none."""
    replies = [e for e in events if e.get("kind") == "replied"]
    reply = replies[-1].get("payload") if replies else None
    reply = reply if isinstance(reply, dict) else {}
    return {"type": "task.replied", "task": task,
            "reply": {"text": reply.get("text"), "preset": reply.get("preset"), "files": reply_file_ids(reply)},
            "event": last_event(events, "replied"), "sent_at": utc_now()}


def feed_event(payload: dict) -> dict:
    """The slim event of the feed: the type and ids."""
    record = {"task_id": payload["task"]["id"]} if "task" in payload else {"ask_id": payload["ask"]["id"]}
    return {"type": payload["type"], **record, "event": payload["event"]}


class Waker:
    def __init__(self, store, accounts, pool, feed: EventFeed, webhooks, voice_links):
        self.store = store
        self.accounts = accounts
        self.pool = pool
        self.feed = feed
        self.webhooks = webhooks
        self.voice_links = voice_links
        self._since: float | None = None

    # ---------- one event ----------

    def wake(self, agent: dict, payload: dict, late: bool = False) -> tuple[int, int]:
        """The event into the agent's feed and, if it has one, a call to its webhook: (deliveries queued, events fed),
        both 0 when the feed had this event already. `late`: found by the net."""
        if "ask" in payload:  # answered or closed: no wake-up at the deadline; reopened: it counts again
            ask = payload["ask"]
            self.feed.set_due(agent["id"], ask["id"], ask.get("default_at") if ask["status"] == "open" else None)
        if self.feed.publish_once(agent["id"], feed_event(payload), late=late) is None:
            return 0, 0
        secret = self.accounts.webhook_secret(agent) if agent.get("webhook_url") else None
        if not secret:
            return 0, 1
        owner = HostedIdentity("agent", agent["slug"], user=agent["user"], agent_id=agent["id"])
        if "task" in payload:
            # the owner's view (SPEC 8.3): no file id and no file url (the agent reads tasks_mine / task_get for
            # links), a secret file only as {id, reply_id, secret}
            body = {**payload, "task": for_task_reader(payload["task"], owner, file_urls=False)}
        else:  # the owner's view: a voice answer carries its link
            # the webhook carries no file url (the agent reads asks_mine / ask_get) and a secret file only as {id, secret}
            body = {**payload, "ask": for_reader(payload["ask"], self.voice_links, owner, file_urls=False)}
        delivery = uuid.uuid4().hex
        self.webhooks.send(agent["webhook_url"], secret, payload["type"], delivery, {**body, "delivery_id": delivery},
                           agent_id=agent["id"])
        return 1, 1

    # ---------- the net ----------

    def started(self) -> float:
        """When the net first ran on this deployment, written once: answers from before it never wake anybody, so the
        first reads after the release are quiet."""
        if self._since is None:
            def first(doc):
                if doc is not None:
                    return UNCHANGED, doc["since"]
                now = self.feed.clock()
                return {"since": now}, now
            self._since = self.store.transact(COLLECTION, KEY, first)
        return self._since

    def _news_since(self, agent: dict) -> float:
        """What the user did before this is no news for the agent."""
        moments = [epoch(agent.get(field)) or 0.0 for field in ("created_at", "wake_on_at")]
        return max(self.feed.clock() - LATE_DAYS * 86400, self.started(), *moments)

    def saw(self, who: HostedIdentity, asks: list[tuple[dict, list]] = (), tasks: list[tuple[dict, list]] = ()) -> int:
        """The agent `who` had its own asks or tasks read, each here with its history: publish what never had an event.
        Never raises (the read it comes from must not fail for it). Returns how many events that were."""
        try:
            found = [ask_payload("answered", ask, events) for ask, events in asks if ask["status"] == "answered"]
            found += [task_payload(task, events) for task, events in tasks
                      if task["status"] in OPEN and task.get("reply_pending")]
            return self._publish_late(who, found)
        except Exception as exc:
            log.warning("hosted: could not publish what agent %s missed: %s", who.agent_id, type(exc).__name__)
            return 0

    def _publish_late(self, who: HostedIdentity, found: list[dict]) -> int:
        now = self.feed.clock()
        dated = []  # the user can put anything into their files: an event needs a number and a sane time to be told apart
        for payload in found:
            at = happened_at(payload)
            if at is not None and type(payload["event"]["id"]) is int and at <= now + CLOCK_SKEW:
                dated.append((at, payload))
        if not dated:
            return 0
        unknown = self.feed.unknown(who.agent_id, [feed_event(payload) for _, payload in dated])
        dated = [item for item, news in zip(dated, unknown, strict=True) if news]
        if not dated:
            return 0
        agent = self.accounts.own_agent(who.user, who.agent_id)  # as it is now: disconnected, or its switch turned off?
        if agent is None or agent.get("wake") is False:
            return 0
        since, fed = self._news_since(agent), 0
        for at, payload in sorted(dated, key=lambda item: item[0]):
            # nobody answers before the question is there: with a device's clock behind ours, that is the earlier bound
            asked = epoch((payload.get("ask") or payload["task"]).get("created_at")) or 0.0
            if max(at, asked) >= since and self.wake(agent, payload, late=True)[1]:
                fed += 1
                event = feed_event(payload)
                log.info("hosted: %s #%s of agent %s never had its event: published late", event["type"],
                         event.get("ask_id") or event.get("task_id"), agent["id"])
        return fed

    def check(self, who: HostedIdentity) -> None:
        """The look into Drive of an agent's poll (EventFeed.wait, once in CHECK_EVERY): one listing of the files that
        changed since anything could be news, then the agent's answered asks and open tasks among them (from the cache,
        unless they changed). Never raises: a Drive that is down costs this look, the next one sees the same files."""
        try:
            agent = self.accounts.own_agent(who.user, who.agent_id)
            if agent is None or agent.get("wake") is False:
                return
            records = self.pool.records(who.user)
            changed = records.listing(changed_since=self._news_since(agent))
            asks: list = []
            tasks: list = []
            HostedAsks(records).items.list("answered", who.agent, 200, changed, lambda *seen: asks.append(seen))
            HostedTasks(records).items.list("open", who.agent, 200, changed, lambda *seen: tasks.append(seen))
        except Exception as exc:
            log.info("hosted: no look for missed events of agent %s: %s", who.agent_id, type(exc).__name__)
            return
        self.saw(who, asks, tasks)

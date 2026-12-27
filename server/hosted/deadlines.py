"""Webhook wake-ups at the deadline of a default answer (SPEC section 9).

An agent that listens (ask_wait, the long poll) gets `ask.default_due` on time: its feed turns a passed deadline into an
event when it is read. An agent that only has a webhook never reads its feed, so the hourly sweep does it: at most an hour
late. Counts and ids only in the log.
"""

import logging
import time
import uuid

from ..db import utc_now
from ..rules import DEFAULT_DUE
from .accounts import HostedIdentity
from .feed import COLLECTION
from .records import HostedAsks
from .voice import for_reader

log = logging.getLogger("asks.hosted.deadlines")

MAX_PER_RUN = 200  # asks read from the users' Drives in one run; the rest wait for the next hour


def wake_due(store, accounts, pool, feed, webhooks, voice_links, deadline: float) -> int:
    """One pass over the feeds with passed deadlines. Only agents with a webhook: for the others the deadline stays in the
    feed until they read it. Returns how many deliveries were queued."""
    now, queued, left = feed.clock(), 0, MAX_PER_RUN
    for agent_id, doc in store.all(COLLECTION).items():
        if not any(d["t"] <= now for d in doc.get("due") or []):
            continue
        agent = accounts.agent(agent_id)
        if agent is None or agent.get("revoked_at") or agent.get("wake") is False or not agent.get("webhook_url"):
            continue
        if left <= 0 or time.monotonic() >= deadline:
            log.warning("hosted deadlines: stopped early, the rest goes with the next run")
            break
        secret = accounts.webhook_secret(agent)
        if not secret:
            continue
        who = HostedIdentity("agent", agent["slug"], user=agent["user"], agent_id=agent["id"])
        for event in feed.fire_due(agent_id):
            left -= 1
            try:
                ask = HostedAsks(pool.records(agent["user"])).get(event["ask_id"], with_events=False)
            except Exception as exc:  # Drive access withdrawn, the file gone: the event stays in the feed
                log.info("hosted deadlines: ask #%s not read: %s", event["ask_id"], type(exc).__name__)
                continue
            if not ask.get(DEFAULT_DUE):  # answered, moved or taken off meanwhile
                continue
            delivery = uuid.uuid4().hex
            webhooks.send(agent["webhook_url"], secret, event["type"], delivery,
                          {"type": event["type"], "ask": for_reader(ask, voice_links, who, file_urls=False),
                           "event": event["event"], "sent_at": utc_now(), "delivery_id": delivery}, agent_id=agent["id"])
            queued += 1
    return queued

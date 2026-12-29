"""Asks and tasks of one hosted user, stored in their Drive appDataFolder (SPEC v4 "Data of record").

HostedAsks / HostedTasks have the same methods as AskService / TaskService, so the REST routes and MCP tools
use them unchanged. Every write is a read-modify-write of the file through the shared rules (rules.py,
task_rules.py): download the file fresh, plan the transition against it, apply the field updates, append the
event (id = max + 1, as the app does), rev + 1, writer "bridge", and upload content + appProperties. Fields the
bridge doesn't know stay in the file. Drive has no conditional writes, so just before uploading the bridge
checks that the file's modifiedTime is still the one it read and starts over if not (the app may have written
it); writes from one instance to one file are also serialised.

New ids come from the user's counter in the metadata store (transactional), initialised from the highest id
in Drive; a name that turns out to exist already (another bridge on the same account) moves the counter past it.

Users can put anything into their own appDataFolder, so reads are bounded: listings stop at MAX_FILES files,
files over MAX_FILE_BYTES (by their `size`, and while reading) are skipped as unreadable, downloads are never
decompressed, a list downloads only the files its `limit` can need (chosen from appProperties first), and the
per-instance cache holds validated records only, within a byte budget.

Hosted asks carry two more fields than single-tenant ones. `attachments` (SPEC v5 step 4; hosted/attachments.py
writes the media files): read as a list of objects and `[]` on older files. A create may write media files first
(`media`) and undo them if the ask file write fails (`rollback`). `answer_voice` (SPEC v5 "5. Voice answers"): only the
user's apps write it; every read checks it (voice.clean_voice: null when bad, another answer's or on an open ask),
every write of the bridge drops such a one, and an agent's close or reopen deletes the recording after the ask is
written (HostedAsks). HOSTED_ASK is the ask Kind with both fields.

Hosted tasks carry one more field than single-tenant ones: `reply_files` (SPEC 8.1 "Files in task replies"), written
by the user's apps with their `replied` event. Every read checks it against the file's own events
(files.clean_reply_files), every write of the bridge drops what that check drops, and a new task is written with [].
HOSTED_TASK is the task Kind with it. An agent gets every task through the reader's view (voice.for_task_reader,
SPEC 8.3): no Drive file id, and a link to a normal file only for the agent that owns the task (HostedTasks). An
agent's done or drop deletes the files and their claims after the task is written (HostedTasks).
"""

import copy
import dataclasses
import json
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import httpx

from ..db import utc_now
from ..drive import FILE_FIELDS, DriveBadFile, DriveClient, DriveError, DriveNotFound, parse_name
from ..mirror import ASK, TASK, Kind, app_properties, build_doc
from ..rules import (
    DEFAULT_AT,
    DEFAULT_DUE,
    DEFAULT_HELD,
    DEFAULT_OFFSET,
    DEFAULTS,
    ANSWER_FILES,
    ANSWER_VOICE,
    STATUS_FILTERS,
    Change,
    Conflict,
    NotFound,
    Unavailable,
    _Desc,
    ask_order,
    check_list_args,
    count_by_status,
    default_due,
    new_record,
    plan_answer,
    plan_close,
    plan_create,
    plan_reopen,
    plan_update,
    put_line,
    valid_default,
    valid_id,
    without_line,
)
from ..task_rules import (
    FINISHED,
    OPEN,
    REPLY_FILES,
    default_limit,
    new_task_record,
    plan_finish,
    plan_task_answer,
    plan_task_ask,
    plan_task_create,
    plan_task_reopen,
    plan_task_reply,
    plan_task_unask,
    plan_task_update,
    task_state,
    task_order,
)
from ..task_rules import STATUS_FILTERS as TASK_FILTERS
from ..tokens import Identity
from .files import FileClaims, FileLinks, TaskFileLinks, clean_files, clean_reply_files
from .voice import VoiceLinks, clean_voice, for_reader, for_task_reader

log = logging.getLogger("asks.hosted.records")

WRITE_ATTEMPTS = 3
ALLOCATE_ATTEMPTS = 5
MAX_FILE_BYTES = 256 * 1024  # a real ask/task file is a few KB (the largest valid ask with history ~200 KB)
MAX_FILES = 5000  # ask + task files read from one user's folder
CACHE_BYTES = 32 * 1024 * 1024  # validated records kept per instance, keyed by (kind, file id, modifiedTime)
LIST_SLACK = 50  # files downloaded beyond `limit` when a list has to choose by appProperties
DOWNLOAD_THREADS = 8
LOCK_STRIPES = 64
ASK_STATUSES = ("open", "answered", "closed")
TASK_STATUSES = OPEN + FINISHED
ATTACHMENTS = "attachments"
# the hosted bridge's ask and task
HOSTED_ASK = dataclasses.replace(ASK, fields=(*ASK.fields, *DEFAULTS, DEFAULT_HELD, ANSWER_VOICE, ANSWER_FILES, ATTACHMENTS))
HOSTED_TASK = dataclasses.replace(TASK, fields=(*TASK.fields, REPLY_FILES))


def new_hosted_record(who: Identity, ask_id: int, fields: dict, now: str) -> dict:
    """A fresh open ask as the hosted REST returns it: rules.new_record plus `answer_voice` (null) and `answer_files` ([]: only an answer from
    the apps sets them) and `attachments` (empty until the media service adds the files)."""
    return {**new_record(who, ask_id, fields, now), **{f: fields.get(f) for f in DEFAULTS},
            DEFAULT_HELD: False,
            ANSWER_VOICE: None, ANSWER_FILES: [], ATTACHMENTS: []}


def new_hosted_task_record(who: Identity, task_id: int, fields: dict, now: str) -> dict:
    """A fresh task as the hosted REST returns it: task_rules.new_task_record plus `reply_files` ([]: only a reply
    from the apps adds to it)."""
    return {**new_task_record(who, task_id, fields, now), REPLY_FILES: []}


class BadFile(Unavailable):
    """A file in the user's Drive that isn't a valid record of its kind (an unknown or missing status, not JSON):
    still 503 for REST and MCP as before, but the voice route tells it apart from Drive being down (a 404: retrying
    a broken file doesn't help)."""


class _Changed(Exception):
    """The file changed between our read and our write: start over."""


def _rev(meta: dict) -> int:
    try:
        return int((meta.get("appProperties") or {}).get("rev") or 0)
    except (TypeError, ValueError):
        return 0


def _pick(metas: list[dict]) -> dict | None:
    """Among files with one name, the one with the highest rev (as the mirror picks)."""
    return max(metas, key=lambda m: (_rev(m), m.get("modifiedTime") or "")) if metas else None


class DrivePool:
    """Drive clients of hosted users (one per user, sharing one HTTP connection pool), a cache of downloaded
    files and the download threads. One per process."""

    def __init__(self, accounts, client_id: str, client_secret: str, http: httpx.Client, link_url: str,
                 size: int = 256):
        self.accounts = accounts
        self.client_id = client_id
        self.client_secret = client_secret
        self.http = http
        self.link_url = link_url
        self.size = size
        self._clients: OrderedDict[str, DriveClient] = OrderedDict()
        self._cache: OrderedDict[tuple, tuple[dict, int]] = OrderedDict()
        self._cache_bytes = 0
        self._lock = threading.Lock()
        self._stripes = [threading.Lock() for _ in range(LOCK_STRIPES)]
        self.on_deadline = None  # (who, ask id, default_at | None): the agent's feed, set by app.py (SPEC 9)
        self.executor = ThreadPoolExecutor(max_workers=DOWNLOAD_THREADS, thread_name_prefix="drive-dl")

    def client(self, sub: str) -> DriveClient:
        with self._lock:
            client = self._clients.get(sub)
            if client is not None:
                self._clients.move_to_end(sub)
                return client
            client = DriveClient(None, None, http=self.http, credentials=lambda: self._credentials(sub),
                                 relink_hint=f"allow Drive access again at {self.link_url}",
                                 file_fields=f"{FILE_FIELDS},size,createdTime", max_file_bytes=MAX_FILE_BYTES,
                                 max_files=MAX_FILES)
            self._clients[sub] = client
            while len(self._clients) > self.size:
                self._clients.popitem(last=False)
            return client

    def _credentials(self, sub: str) -> tuple[str, str, str]:
        refresh = self.accounts.google_refresh(sub)
        if not refresh:
            raise DriveError("this account has not allowed AskHooman to use its Google Drive yet", reason="not_linked")
        return self.client_id, self.client_secret, refresh

    def forget(self, sub: str) -> None:
        """Drop the user's Drive client and the Google access token it holds (their account was deleted)."""
        with self._lock:
            self._clients.pop(sub, None)

    def records(self, sub: str) -> "UserRecords":
        return UserRecords(self, sub)

    # cache of validated records (REST object + events), LRU within a byte budget

    def cached(self, key: tuple) -> dict | None:
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
        return copy.deepcopy(hit[0]) if hit is not None else None  # callers may modify what they get

    def remember(self, key: tuple, entry: dict) -> None:
        if not key[-1]:  # no modifiedTime: can't tell when it goes stale
            return
        size = len(json.dumps(entry, ensure_ascii=False))
        if size > MAX_FILE_BYTES:
            return
        entry = copy.deepcopy(entry)
        with self._lock:
            old = self._cache.pop(key, None)
            if old is not None:
                self._cache_bytes -= old[1]
            self._cache[key] = (entry, size)
            self._cache_bytes += size
            while self._cache_bytes > CACHE_BYTES and self._cache:
                _, (_, dropped) = self._cache.popitem(last=False)
                self._cache_bytes -= dropped

    def stripe(self, key: tuple) -> threading.Lock:
        return self._stripes[hash(key) % LOCK_STRIPES]

    def close(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)


class UserRecords:
    """Drive access for one user, with Drive failures turned into readable 503 errors."""

    def __init__(self, pool: DrivePool, sub: str):
        self.pool = pool
        self.sub = sub
        self.accounts = pool.accounts
        self.drive = pool.client(sub)

    def call(self, fn, *args):
        try:
            return fn(*args)
        except DriveNotFound:
            raise
        except DriveBadFile as exc:
            raise BadFile(f"a file in Google Drive is not readable: {exc}") from None
        except DriveError as exc:
            if exc.reason in ("not_linked", "invalid_grant"):
                if exc.reason == "invalid_grant":
                    self.accounts.unlink_google(self.sub)
                raise Unavailable("AskHooman can't reach this account's Google Drive: its owner must allow access "
                                  f"at {self.pool.link_url} (or connect an agent again)") from None
            log.warning("Drive call failed: %s", exc)
            raise Unavailable("Google Drive is not available right now, try again") from None

    def listing(self, changed_since: float | None = None) -> dict[tuple[str, int], dict]:
        """(kind, id) -> the file's metadata, for every ask and task file (one files.list, at most MAX_FILES;
        files over MAX_FILE_BYTES are left out as unreadable), or only for those modified after `changed_since`."""
        return self.listing_state(changed_since)[0]

    def listing_state(self, changed_since: float | None = None) -> tuple[dict[tuple[str, int], dict], set[tuple[str, int]], bool]:
        """What listing() says, and what it could not say: (the listing, the (kind, id) of the files that are there
        but over MAX_FILE_BYTES and so left out of it, whether the listing stopped at MAX_FILES). A caller that
        reads «not in the listing» as «not there» (the sweep) must look at the other two first."""
        found: dict[tuple[str, int], list[dict]] = {}
        skipped: set[tuple[str, int]] = set()
        listed = (self.call(self.drive.list_files) if changed_since is None
                  else self.call(self.drive.list_changed, changed_since))
        for meta in listed:
            parsed = parse_name(meta.get("name"))
            if parsed is None or not meta.get("id"):
                continue
            try:
                too_big = int(meta.get("size") or 0) > MAX_FILE_BYTES
            except (TypeError, ValueError):
                too_big = False
            if too_big:
                log.warning("skipped Drive file %s: %s bytes is more than %d", meta.get("name"), meta.get("size"),
                            MAX_FILE_BYTES)
                skipped.add(parsed)
                continue
            found.setdefault(parsed, []).append(meta)
        truncated = bool(getattr(listed, "truncated", False))  # this listing's own: not the shared client's
        if truncated:
            log.warning("a user's appDataFolder has more than %d ask/task files: only the first ones are read",
                        MAX_FILES)
        return {key: _pick(metas) for key, metas in found.items()}, skipped, truncated

    def find(self, kind: Kind, item_id: int) -> dict | None:
        return _pick(self.call(self.drive.find, kind.file(item_id)))

    def download(self, meta: dict) -> dict:
        """The file's whole content, fresh (writes keep the fields the bridge doesn't know)."""
        return self.call(self.drive.download, meta["id"])

    def allocate(self, kind: Kind) -> int:
        """The next free id of this kind for this user."""
        if not self.accounts.has_counter(self.sub, kind.name):
            self._raise_counters()
        for _ in range(ALLOCATE_ATTEMPTS):
            item_id = self.accounts.next_id(self.sub, kind.name)
            if self.find(kind, item_id) is None:
                return item_id
            log.warning("%s already exists in a user's Drive: moving the counter past it", kind.file(item_id))
            self._raise_counters()
        raise Unavailable(f"could not find a free {kind.name} id, try again")

    def _raise_counters(self) -> None:
        listing = self.listing()
        for kind in (ASK, TASK):
            top = max((i for name, i in listing if name == kind.name), default=0)
            self.accounts.raise_counter(self.sub, kind.name, top)


class DriveCollection:
    """The asks (or tasks) of one user: reads and writes of their files."""

    def __init__(self, records: UserRecords, kind: Kind, filters: dict, statuses: tuple, order, list_fields,
                 groups: dict, decorate: Callable[[dict, list], dict] | None = None):
        self.records = records
        # derived fields from the events (tasks: reply / reply_pending, question / question_open), on every
        # record returned, never written
        self.decorate = decorate or (lambda record, events: record)
        self.kind = kind
        self.filters = filters
        self.statuses = statuses
        self.order = order
        self.list_fields = list_fields
        self.groups = groups  # status -> rank of its block in list order (0 = sorted by age, others latest first)

    # helpers

    def _record(self, doc: dict, item_id: int | None = None) -> dict | None:
        """The REST object of a file's content, or None if it isn't one of ours."""
        if not isinstance(doc, dict) or doc.get("status") not in self.statuses:
            return None
        if not isinstance(doc.get("id"), int) or (item_id is not None and doc["id"] != item_id):
            return None
        record = {field: doc.get(field) for field in self.kind.fields}
        for field in self.list_fields:
            if not isinstance(record[field], list):
                record[field] = []
        if ATTACHMENTS in record:  # each attachment is an object (a user may put anything into their own folder)
            record[ATTACHMENTS] = [item for item in record[ATTACHMENTS] if isinstance(item, dict)]
        if DEFAULT_AT in record:
            record["context"] = without_line(doc)  # the default in words is for the apps, not the agent's text (SPEC 9)
            if not valid_default(record):  # half of a pair or not a date: no default at all
                record.update(dict.fromkeys(DEFAULTS))
        if DEFAULT_HELD in record:
            record[DEFAULT_HELD] = record[DEFAULT_HELD] is True
        if ANSWER_VOICE in record:  # checked, only for the answer it was made with, null on an open ask
            record[ANSWER_VOICE] = clean_voice(record[ANSWER_VOICE], record.get("answered_at"), record.get("status"))
        if ANSWER_FILES in record:  # the same for the files: checked, this answer's, [] on an open ask
            record[ANSWER_FILES] = clean_files(record[ANSWER_FILES], record.get("answered_at"), record.get("status"))
        if REPLY_FILES in record:  # a task's: checked against the file's own replies; the status keeps them all
            record[REPLY_FILES] = clean_reply_files(record[REPLY_FILES], doc.get("events"))
        return record

    def _drop_bad_answer(self, doc: dict) -> None:
        """What a read drops leaves the file on the bridge's writes: a voice answer or answer files that read as
        null / [] here, a task's reply files that clean_reply_files drops. An absent or empty list stays as it is."""
        if ANSWER_VOICE in self.kind.fields and doc.get(ANSWER_VOICE) is not None \
                and clean_voice(doc[ANSWER_VOICE], doc.get("answered_at"), doc.get("status")) is None:
            doc[ANSWER_VOICE] = None
        if ANSWER_FILES in self.kind.fields and doc.get(ANSWER_FILES) not in (None, []):
            doc[ANSWER_FILES] = clean_files(doc[ANSWER_FILES], doc.get("answered_at"), doc.get("status"))
        if REPLY_FILES in self.kind.fields and doc.get(REPLY_FILES) not in (None, []):
            doc[REPLY_FILES] = clean_reply_files(doc[REPLY_FILES], doc.get("events"))

    def _missing(self, item_id) -> NotFound:
        return NotFound(f"no {self.kind.name} #{item_id}")

    def _load(self, item_id) -> tuple[dict, dict]:
        """(file metadata, whole content) of an item, downloaded fresh: for writes."""
        if not valid_id(item_id):
            raise self._missing(item_id)
        meta = self.records.find(self.kind, item_id)
        if meta is None:
            raise self._missing(item_id)
        try:
            doc = self.records.download(meta)
        except DriveNotFound:
            raise self._missing(item_id) from None
        if self._record(doc, item_id) is None:
            raise BadFile(f"{self.kind.file(item_id)} in Google Drive is not a valid {self.kind.name}")
        return meta, doc

    def _entry_of(self, doc: dict, item_id: int | None = None) -> dict | None:
        record = self._record(doc, item_id)
        if record is None:
            return None
        events = doc.get("events")
        record["events"] = [e for e in events if isinstance(e, dict)] if isinstance(events, list) else []
        return record

    def _entry(self, meta: dict) -> dict | None:
        """The validated record + events of a file, from the cache or downloaded (None: not ours / unreadable)."""
        key = (self.kind.name, meta.get("id"), meta.get("modifiedTime"))
        entry = self.records.pool.cached(key)
        if entry is not None:
            return entry
        entry = self._entry_of(self.records.download(meta))
        if entry is not None:
            self.records.pool.remember(key, entry)
        return entry

    def _entries(self, metas: list[dict]) -> list[dict]:
        def one(meta):
            try:
                return self._entry(meta)
            except (Unavailable, DriveNotFound) as exc:
                log.warning("skipped unreadable Drive file %s: %s", meta.get("name"), exc)
                return None
        return [e for e in self.records.pool.executor.map(one, metas) if e is not None]

    def _hint(self, meta: dict) -> tuple:
        """List position guessed from appProperties alone: status block, then id (oldest first) in the first block
        and last change (latest first) in the others."""
        rank = self.groups.get((meta.get("appProperties") or {}).get("status"), len(self.statuses))
        item_id = (parse_name(meta.get("name")) or ("", 0))[1]
        return (rank, item_id, _Desc("")) if rank == 0 else (rank, 0, _Desc(meta.get("modifiedTime") or ""))

    # reads

    def get(self, item_id: int, with_events: bool = True) -> dict:
        if not valid_id(item_id):
            raise self._missing(item_id)
        meta = self.records.find(self.kind, item_id)
        if meta is None:
            raise self._missing(item_id)
        try:
            entry = self._entry(meta)
        except DriveNotFound:
            raise self._missing(item_id) from None
        if entry is None or entry["id"] != item_id:
            raise BadFile(f"{self.kind.file(item_id)} in Google Drive is not a valid {self.kind.name}")
        entry = self.decorate(entry, entry["events"])
        if not with_events:
            entry.pop("events")
        return entry

    def list(self, status: str, agent: str | None, limit: int, listing: dict | None = None,
             seen: Callable[[dict, list], None] | None = None) -> dict:
        """The records with that status (of that agent). `listing`: look only among these files (records.listing()).
        `seen(record, events)`: called with each record read, which itself comes without its history."""
        statuses, agent = check_list_args(self.filters, status, agent, limit)
        listing = self.records.listing() if listing is None else listing
        metas = [meta for (name, _), meta in listing.items() if name == self.kind.name]
        props = [meta.get("appProperties") or {} for meta in metas]
        counted = [p for p in props if not agent or p.get("agent") == agent]
        counts = count_by_status(counted, self.statuses)
        wanted = [m for m, p in zip(metas, props, strict=True)
                  if p.get("status") in statuses and (not agent or p.get("agent") == agent)]
        if len(wanted) > limit + LIST_SLACK:  # download only what the limit can need
            wanted = sorted(wanted, key=self._hint)[:limit + LIST_SLACK]
        items = []
        for entry in self._entries(wanted):
            entry = self.decorate(entry, entry["events"])
            events = entry.pop("events")
            if entry["status"] in statuses and (not agent or entry["agent"] == agent):
                items.append(entry)
                if seen is not None:
                    seen(entry, events)
        items.sort(key=self.order)
        return {f"{self.kind.name}s": items[:limit], "counts": counts}

    # writes

    def create(self, who: Identity, fields: dict, make_record, media: "Callable[[int], list[dict]] | None" = None,
               rollback: "Callable[[list[dict]], None] | None" = None) -> dict:  # quoted: `list` is a method here
        """A new file with its `created` event. `media(item_id)` (asks with attachments) writes the media files
        first and returns the attachment objects: they go into the record, each with an `attached` event after
        `created`. If the file write then fails, `rollback(items)` deletes those files and the error goes on."""
        item_id = self.records.allocate(self.kind)
        now = utc_now()
        record = make_record(who, item_id, fields, now)
        events = [{"id": 1, self.kind.key: item_id, "at": now, "actor": who.actor, "kind": "created",
                   "payload": {k: v for k, v in fields.items() if k != DEFAULT_OFFSET}}]
        items = media(item_id) if media is not None else []
        try:
            for item in items:
                events.append({"id": len(events) + 1, self.kind.key: item_id, "at": now, "actor": who.actor,
                               "kind": "attached", "payload": {"attachment": item}})
            if items:
                record = {**record, ATTACHMENTS: [*record.get(ATTACHMENTS, []), *items]}
            doc = build_doc({**record, "events": events}, 1, None, self.kind)
            if DEFAULT_OFFSET in fields:
                doc[DEFAULT_OFFSET] = fields[DEFAULT_OFFSET]
                put_line(doc)
            self.records.call(self.records.drive.create, self.kind.file(item_id), doc,
                              app_properties(record, 1, self.kind))
        except BaseException:
            if rollback is not None and items:
                rollback(items)
            raise
        log.info("hosted: created %s for agent %s", self.kind.file(item_id), who.agent)
        return self.decorate(record, events)

    def mutate(self, who: Identity, item_id, plan, with_events: bool = False) -> dict:
        """Read-modify-write of one file. plan(load) -> (current record, Change | None), from the shared rules;
        `load` downloads the file only when the rules get to it (input errors come first, as with SQLite). With
        `with_events` the loaded record carries the file's `events` too (attachment ids are never reused, so
        their rules read the history)."""
        with self.records.pool.stripe((self.records.sub, self.kind.name, item_id)):
            for _ in range(WRITE_ATTEMPTS):
                loaded: dict = {}

                def load(loaded=loaded):
                    loaded["meta"], loaded["doc"] = self._load(item_id)
                    return (self._entry_of if with_events else self._record)(loaded["doc"], item_id)

                current, change = plan(load)
                if change is None:
                    # Nothing to write; the task still comes back with its derived fields (only a plan that
                    # loaded the file can return no change, so the events are at hand).
                    events = (loaded.get("doc") or {}).get("events")
                    current = {k: v for k, v in current.items() if k != "events"}
                    return self.decorate(current, events if isinstance(events, list) else [])
                try:
                    return self._write(who, item_id, loaded["meta"], loaded["doc"], change)
                except _Changed:
                    continue
        raise Conflict(f"{self.kind.name} #{item_id} is being changed by someone else right now; try again")

    def _write(self, who: Identity, item_id: int, meta: dict, doc: dict, change: Change) -> dict:
        # answer_voice (and answer_files) that read as null (bad, another answer's, or on an open ask: an older app kept it) is dropped,
        # checked on the file as read and again as written: a close must not make one left on an open ask valid again;
        # a task's reply_files keep only what a read keeps
        self._drop_bad_answer(doc)
        if DEFAULT_AT in self.kind.fields:
            doc["context"] = without_line(doc)
        doc.update(change.updates)
        self._drop_bad_answer(doc)
        if DEFAULT_AT in self.kind.fields:
            put_line(doc)
        events = doc.get("events") if isinstance(doc.get("events"), list) else []
        ids = [e["id"] for e in events if isinstance(e, dict) and isinstance(e.get("id"), int)]
        events.append({"id": max(ids, default=0) + 1, self.kind.key: item_id, "at": change.at, "actor": who.actor,
                       "kind": change.kind, "payload": change.payload})
        try:
            rev = max(int(doc.get("rev") or 0), _rev(meta)) + 1
        except (TypeError, ValueError):
            rev = _rev(meta) + 1
        doc.update(events=events, rev=rev, schema=1, writer="bridge")
        doc.update(self.kind.marker)
        record = self._record(doc, item_id)
        current = self.records.call(self.records.drive.get_meta, meta["id"])
        if current is None:
            raise self._missing(item_id)
        if current.get("modifiedTime") != meta.get("modifiedTime"):
            raise _Changed()
        try:
            written = self.records.call(self.records.drive.update, meta["id"], doc,
                                        app_properties(record, rev, self.kind))
        except DriveNotFound:
            raise self._missing(item_id) from None
        entry = self._entry_of(doc, item_id)
        if entry is not None and written.get("modifiedTime"):
            self.records.pool.remember((self.kind.name, meta["id"], written["modifiedTime"]), entry)
        return self.decorate(record, events)


class HostedAsks:
    """AskService's interface over one user's Drive. With `links` (an agent's calls, `reader` = that agent), every
    ask returned has its answer_voice as that agent gets it: with url and url_expires_at (voice.for_reader). Without
    (the bridge's own reads), answer_voice is as checked. `waker` (wake.Waker): hears what the reader's list of its own
    asks read, and publishes the events the app never called for."""

    def __init__(self, records: UserRecords, links: VoiceLinks | None = None, reader: Identity | None = None,
                 file_links: FileLinks | None = None, claims: FileClaims | None = None, waker=None):
        self.items = DriveCollection(records, HOSTED_ASK, STATUS_FILTERS, ASK_STATUSES, ask_order,
                                     ("options", "links", ATTACHMENTS), {"open": 0, "answered": 1, "closed": 2})
        self.links = links
        self.reader = reader
        self.file_links = file_links
        self.claims = claims
        self.waker = waker

    def _out(self, ask: dict, file_urls: bool = False) -> dict:
        """The ask as the reader gets it; its normal files carry links only with `file_urls` (ask_get, asks_mine): not
        in the everyone's view and not in what a write returns (SPEC 7.4). `default_due` is derived here (SPEC 9)."""
        ask = {**ask, DEFAULT_DUE: default_due(ask, utc_now())}
        if self.links is None:
            return ask
        return for_reader(ask, self.links, self.reader, file_links=self.file_links if file_urls else None)

    def get(self, ask_id: int, with_events: bool = True) -> dict:
        return self._out(self.items.get(ask_id, with_events), True)

    def list(self, status: str = "active", agent: str | None = None, limit: int = 200, file_urls: bool = False) -> dict:
        """The asks; a file link only with `file_urls` (asks_mine), not in the everyone's view (SPEC 7.4)."""
        seen: list = []
        found = self.items.list(status, agent, limit, seen=lambda ask, events: seen.append((ask, events)))
        if self.waker is not None and self.reader is not None and agent == self.reader.agent:  # its own, not the everyone's view
            self.waker.saw(self.reader, asks=seen)
        return {**found, "asks": [self._out(ask, file_urls) for ask in found["asks"]]}

    def create(self, who: Identity, data: dict) -> dict:
        """An ask without attachments; with them, attachments.AskMedia.create writes the files first."""
        ask = self.items.create(who, plan_create(who, data, utc_now()), new_hosted_record)
        self.deadline(who, ask)
        return self._out(ask)

    def update(self, who: Identity, ask_id: int, data: dict) -> dict:
        ask = self.items.mutate(who, ask_id, lambda load: plan_update(who, data, load, utc_now(), defaults=True))
        if any(f in data for f in DEFAULTS):
            self.deadline(who, ask)
        return self._out(ask)

    def deadline(self, who: Identity, ask: dict) -> None:
        """Tell the agent's feed when to wake it for this ask (SPEC 9). Only a wake-up: the ask is already written, so
        a store that is down costs the agent the wake-up and nothing else."""
        note = self.items.records.pool.on_deadline
        if note is None or who.is_denis:
            return
        try:
            note(who, ask["id"], ask.get(DEFAULT_AT) if ask["status"] == "open" else None)
        except Exception as exc:
            log.warning("hosted: could not note the deadline of ask #%s: %s", ask["id"], type(exc).__name__)

    def answer(self, who: Identity, ask_id: int, answer) -> dict:
        ask = self.items.mutate(who, ask_id, lambda load: plan_answer(who, answer, load, utc_now()))
        try:  # a new answer has a new answered_at: the old claims (SPEC 7.3) are dead weight
            self._drop_claims(ask_id)
        except Exception as exc:  # the answer is written: a claim left behind is the sweep's
            log.warning("hosted: could not delete the claims of ask #%s (left to the sweep): %s", ask_id,
                        type(exc).__name__)
        return self._out(ask)

    def close(self, who: Identity, ask_id: int, resolution=None) -> dict:
        return self._ending(who, ask_id, lambda load: plan_close(who, resolution, load, utc_now()))

    def reopen(self, who: Identity, ask_id: int) -> dict:
        return self._ending(who, ask_id, lambda load: plan_reopen(who, load, utc_now()))

    def _ending(self, who: Identity, ask_id: int, plan) -> dict:
        """A close or a reopen, which ends the answer's voice recording and its files: whoever makes the transition
        deletes them (SPEC v5, 7.6), so after the ask is written the bridge deletes the ones the ask had (an agent's
        close or reopen; the apps delete them for the user)."""
        ended: dict = {}

        def planned(load):
            current, change = plan(load)
            ended["voice"] = current.get(ANSWER_VOICE)  # checked: a bad or stale one is None and stays the sweep's
            ended["files"] = current.get(ANSWER_FILES) or []  # the same: checked on read
            # a reopen clears answer_files and stores no per-item reason: the reason only names the log line
            # (task-7-report.md, Ruling on reopen)
            ended["reason"] = "reopened" if change.kind == "reopened" else "closed"
            return current, change

        ask = self.items.mutate(who, ask_id, planned)
        if ask.get(DEFAULT_AT):  # closed: no wake-up; reopened: the deadline counts again
            self.deadline(who, ask)
        voice = ended.get("voice")
        if voice is not None and voice["file_id"] is not None:
            self._delete_recording(ask_id, voice["file_id"])
        for item in ended.get("files", []):
            if item.get("file_id") is not None:
                self._delete_answer_file(ask_id, item["id"], item["file_id"], ended["reason"])
        try:
            self._drop_claims(ask_id)
        except Exception as exc:  # the ask is written: a claim left behind is the sweep's
            log.warning("hosted: could not delete the claims of ask #%s (left to the sweep): %s", ask_id,
                        type(exc).__name__)
        return self._out(ask)

    def _drop_claims(self, ask_id: int) -> None:
        """The seam of the claim documents of the ask's secret files (SPEC 7.4 «Cleanup of claims»): called after
        every close or reopen by the agent, once the ask is written."""
        if self.claims is not None:
            self.claims.delete_for_ask(self.items.records.sub, ask_id)

    def _delete_answer_file(self, ask_id: int, item_id: int, file_id: str, reason: str) -> bool:
        """One file of the answer, best effort like the recording: deleted only when Drive says it is a file of this
        ask (appProperties kind "file", ask_id and file = the item id). A failure is logged with ids only (never a name, a message that
        could carry a link, or content) and the file is left to the sweep: the close or reopen stands. True if the file
        is gone from Drive (deleted now, or already gone), False if it is still there (not this ask's, or a failure)."""
        records = self.items.records
        try:
            meta = records.call(records.drive.get_meta, file_id)
            if meta is None:
                return True  # already gone
            props = meta.get("appProperties") or {}
            if (props.get("kind") != "file" or props.get("ask_id") != str(ask_id)
                    or props.get("file") != str(item_id)):
                log.warning("hosted: file %s named by ask #%s item %s is not its answer file: not deleted", file_id,
                            ask_id, item_id)
                return False
            records.call(records.drive.delete, file_id)
            return True
        except Exception as exc:  # nothing may fail the transition that is already written
            log.warning("hosted: could not delete answer file %s of ask #%s item %s on %s (left to the sweep): %s",
                        file_id, ask_id, item_id, reason, type(exc).__name__)
            return False

    def _delete_recording(self, ask_id: int, file_id: str) -> None:
        """Best effort, the ask is written already: deleted only when Drive says the file is this ask's recording
        (appProperties kind "voice" and ask_id), since the user can name any file in their own ask file. Any failure
        is logged with its type and the file id only (never a message that could carry the recording or the
        transcript), and the file is left to the apps' sweep: the close or reopen stands."""
        records = self.items.records
        try:
            meta = records.call(records.drive.get_meta, file_id)
            if meta is None:
                return  # already gone
            props = meta.get("appProperties") or {}
            if props.get("kind") != "voice" or props.get("ask_id") != str(ask_id):
                log.warning("hosted: file %s named by ask #%s is not its voice recording: not deleted", file_id,
                            ask_id)
                return
            records.call(records.drive.delete, file_id)
        except Exception as exc:  # nothing may fail the transition that is already written
            log.warning("hosted: could not delete the voice recording %s (left to the apps' sweep): %s", file_id,
                        type(exc).__name__)


class HostedTasks:
    """TaskService's interface over one user's Drive. A task carries `reply_files`, as checked on read (SPEC 8.1).
    With a `reader` (an agent's calls) every task returned is as that agent gets it (voice.for_task_reader, SPEC 8.3):
    no Drive file id, and the owner's normal files with a link (`file_links`) only from get and from list with
    file_urls (task_get, REST GET /api/tasks/{id}, tasks_mine). Without one (the bridge's own reads: the webhook, the
    file routes, the sweep) the task is as checked. `claims` holds the claims of secret files (files.FileClaims). A
    done or a drop deletes the Drive files the task's replies had, then its claims (SPEC 8.3). `waker`: as for asks."""

    def __init__(self, records: UserRecords, reader: Identity | None = None, file_links: TaskFileLinks | None = None,
                 claims: FileClaims | None = None, waker=None):
        self.items = DriveCollection(records, HOSTED_TASK, TASK_FILTERS, TASK_STATUSES, task_order, ("links",),
                                     {"active": 0, "waiting": 0, "done": 1, "dropped": 1},
                                     decorate=lambda record, events: {**record, **task_state(events)})
        self.reader = reader
        self.file_links = file_links
        self.claims = claims
        self.waker = waker

    def _out(self, task: dict, file_urls: bool = False) -> dict:
        """The task as the reader gets it; its normal files carry links only with `file_urls` (task_get, tasks_mine):
        not in the everyone's view and not in what a write returns (SPEC 8.3)."""
        if self.reader is None:
            return task
        return for_task_reader(task, self.reader, file_links=self.file_links if file_urls else None)

    def get(self, task_id: int, with_events: bool = True) -> dict:
        return self._out(self.items.get(task_id, with_events), True)

    def list(self, status: str = "open", agent: str | None = None, limit: int | None = None,
             file_urls: bool = False) -> dict:
        """The tasks; a file link only with `file_urls` (tasks_mine), not in the everyone's view (SPEC 8.3)."""
        seen: list = []
        found = self.items.list(status, agent, default_limit(status, limit),
                                seen=lambda task, events: seen.append((task, events)))
        if self.waker is not None and self.reader is not None and agent == self.reader.agent:
            self.waker.saw(self.reader, tasks=seen)
        return {**found, "tasks": [self._out(task, file_urls) for task in found["tasks"]]}

    def create(self, who: Identity, data: dict) -> dict:
        return self._out(self.items.create(who, plan_task_create(who, data), new_hosted_task_record))

    def update(self, who: Identity, task_id: int, data: dict) -> dict:
        return self._out(self.items.mutate(who, task_id, lambda load: plan_task_update(who, data, load, utc_now())))

    def done(self, who: Identity, task_id: int, resolution=None) -> dict:
        return self._finishing(who, task_id, lambda load: plan_finish(who, "done", resolution, load, utc_now()))

    def drop(self, who: Identity, task_id: int, resolution=None) -> dict:
        return self._finishing(who, task_id, lambda load: plan_finish(who, "dropped", resolution, load, utc_now()))

    def reopen(self, who: Identity, task_id: int) -> dict:
        return self._out(self.items.mutate(who, task_id, lambda load: plan_task_reopen(who, load, utc_now())))

    def reply(self, who: Identity, task_id: int, data: dict) -> dict:
        return self._out(self.items.mutate(who, task_id, lambda load: plan_task_reply(who, data, load, utc_now())))

    def answer(self, who: Identity, task_id: int, data: dict) -> dict:
        return self._out(self.items.mutate(who, task_id, lambda load: plan_task_answer(who, data, load, utc_now())))

    def ask(self, who: Identity, task_id: int, data: dict) -> dict:
        return self._out(self.items.mutate(who, task_id, lambda load: plan_task_ask(who, data, load, utc_now())))

    def unask(self, who: Identity, task_id: int, data: dict) -> dict:
        return self._out(self.items.mutate(who, task_id, lambda load: plan_task_unask(who, data, load, utc_now()),
                                           with_events=True))

    def _finishing(self, who: Identity, task_id: int, plan) -> dict:
        """A done or a drop, which ends the files of the task's replies (SPEC 8.3 «Finishing deletes at once»): the
        write stamps every item that has a Drive file `finished` (plan_finish), then the bridge deletes those files
        and the task's claims, best effort, as HostedAsks._ending does for an answer. Reopening brings none back."""
        ended: dict = {}

        def planned(load):
            current, change = plan(load)
            ended["files"] = current.get(REPLY_FILES) or []  # as checked on read: what the write stamped
            return current, change

        task = self.items.mutate(who, task_id, planned)
        for item in ended.get("files", []):
            if item.get("file_id") is not None:
                self._delete_reply_file(task_id, item["id"], item["file_id"], "finished")
        try:
            self._drop_claims(task_id)
        except Exception as exc:  # the task is written: a claim left behind is the sweep's
            log.warning("hosted: could not delete the claims of task #%s (left to the sweep): %s", task_id,
                        type(exc).__name__)
        return self._out(task)

    def _drop_claims(self, task_id: int) -> None:
        """The seam of the claim documents of the task's secret files (SPEC 8.3 «Secret file»): called after every
        done or drop by the agent, once the task is written."""
        if self.claims is not None:
            self.claims.delete_for_task(self.items.records.sub, task_id)

    def _delete_reply_file(self, task_id: int, item_id: int, file_id: str, reason: str) -> bool:
        """One file of the task's replies, best effort: deleted only when Drive says it is a file of this task
        (appProperties kind "file", task_id and file = the item id, and no ask_id: a file of an ask is never a task's,
        whatever an item names). A failure is logged with ids only (never a name, a message that could carry a link,
        or content) and the file is left to the sweep: what is written stands. True if the file is gone from Drive
        (deleted now, or already gone), False if it is still there (not this task's, or a failure). Never raises."""
        records = self.items.records
        try:
            meta = records.call(records.drive.get_meta, file_id)
            if meta is None:
                return True  # already gone
            props = meta.get("appProperties") or {}
            if (props.get("kind") != "file" or props.get("task_id") != str(task_id)
                    or props.get("file") != str(item_id) or "ask_id" in props):
                log.warning("hosted: file %s named by task #%s item %s is not its reply file: not deleted", file_id,
                            task_id, item_id)
                return False
            records.call(records.drive.delete, file_id)
            return True
        except Exception as exc:  # nothing may fail what is already written
            log.warning("hosted: could not delete reply file %s of task #%s item %s on %s (left to the sweep): %s",
                        file_id, task_id, item_id, reason, type(exc).__name__)
            return False


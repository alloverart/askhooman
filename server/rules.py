"""Ask rules shared by every store: validation, permissions and the state machine as pure functions.

SPEC.md "Data model" and "State machine". Nothing here touches storage: AskService (SQLite, core.py) and the
hosted bridge (the user's Drive files, hosted/records.py) both apply these functions, so the two can't drift.

A transition takes the caller, the raw input and `load`, a callable that returns the current ask (raising
NotFound). It checks things in a fixed order (input first, then existence, then permission, then state), so
both stores report the same error for the same request, and returns a Change (fields to set + the event to
append), or None when nothing changes.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlsplit

from .tokens import Identity

TITLE_MAX = 200
CONTEXT_MAX = 4000
OPTIONS_MAX = 6
OPTION_MAX = 80
LINKS_MAX = 10
LINK_TITLE_MAX = 200
URL_MAX = 2000
REF_MAX = 100
ANSWER_MAX = 4000
RESOLUTION_MAX = 1000
LIMIT_MAX = 10000
ID_MAX = 2**63 - 1  # SQLite INTEGER range; larger ids can't exist (and would overflow in sqlite3)

# C0/C1 control characters except \t and \n. Agent text is printed in terminals (CLI), where
# escape sequences would be executed, so they are dropped on the way in.
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

PRIORITIES = ("normal", "urgent")
EDITABLE = ("title", "context", "options", "links", "priority", "ref")
# A default answer with a deadline (SPEC section 9), hosted bridge only: both set or both null.
DEFAULT_ANSWER = "default_answer"
DEFAULT_AT = "default_at"
DEFAULT_DUE = "default_due"  # derived for the reader, never written
DEFAULTS = (DEFAULT_ANSWER, DEFAULT_AT)
DEFAULT_ANSWER_MAX = 300
DEFAULT_LINE = "default_line"  # in the file only: the deadline in words, the first line of `context` (SPEC section 9)
DEFAULT_OFFSET = "default_offset"  # in the file only: minutes east of UTC the agent wrote the deadline in
DEFAULT_HELD = "default_held"  # the user took the default off in an app («Wait for me»): only the apps write it
DEFAULT_MIN_AHEAD = timedelta(hours=1)  # from every change of the pair: the user must have the time to see it
DEFAULT_MAX_AHEAD = timedelta(days=90)
STATUS_FILTERS = {
    "active": ("open", "answered"),
    "open": ("open",),
    "answered": ("answered",),
    "closed": ("closed",),
    "all": ("open", "answered", "closed"),
}
# Written into ask files that the app writes too (SPEC "Drive storage"), so the text is part of the file format.
DENIS_DISMISS_RESOLUTION = "Not relevant (Denis)"
CLEARED_BY_REOPEN = ("answer", "answered_at", "resolution", "closed_by", "closed_at")
# A voice answer (SPEC v5 "5. Voice answers"): only the user's apps write it, with the answer; the hosted bridge reads
# it checked (hosted/voice.py), the single-tenant bridge always has null. The rules below keep it in step with the
# answer: a new answer replaces it, close keeps it without the file, reopen clears it.
ANSWER_VOICE = "answer_voice"
# Files in an answer (SPEC section 7.2): the same rules as a voice answer, checked by hosted/files.py; always [] single-tenant.
ANSWER_FILES = "answer_files"


class AskError(Exception):
    status_code = 400
    label = "error"  # prefix for MCP tool errors


class NotFound(AskError):
    status_code = 404
    label = "not found"


class Forbidden(AskError):
    status_code = 403
    label = "forbidden"


class Conflict(AskError):
    status_code = 409
    label = "conflict"


class Invalid(AskError):
    status_code = 422
    label = "invalid"


class Unavailable(AskError):
    """The store can't be reached right now (hosted mode: the user's Google Drive)."""
    status_code = 503
    label = "unavailable"


@dataclass(frozen=True)
class Change:
    """What a transition does: set `updates` on the record (updated_at included) and append one event."""
    updates: dict
    kind: str
    payload: dict
    at: str


Loader = Callable[[], dict]


# ---------- validation ----------

def _text(value, field: str, max_len: int, required: bool = False) -> str | None:
    """Strip; empty means absent (None). Line breaks and tabs inside are kept, other control
    characters are dropped."""
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise Invalid(f"{field} must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # e.g. a lone surrogate from JSON "\ud800"
        raise Invalid(f"{field} contains characters that are not valid Unicode") from None
    value = CONTROL_CHARS.sub("", value.replace("\r\n", "\n").replace("\r", "\n")).strip()
    if not value:
        if required:
            raise Invalid(f"{field} is required and must not be empty")
        return None
    if len(value) > max_len:
        raise Invalid(f"{field} is too long: {len(value)} chars, max {max_len}")
    return value


def _options(value) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise Invalid("options must be a list of strings")
    if len(value) > OPTIONS_MAX:
        raise Invalid(f"options: at most {OPTIONS_MAX} items, got {len(value)}")
    return [_text(item, f"options[{i}]", OPTION_MAX, required=True) for i, item in enumerate(value)]


def _links(value) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise Invalid("links must be a list of {title, url} objects")
    if len(value) > LINKS_MAX:
        raise Invalid(f"links: at most {LINKS_MAX} items, got {len(value)}")
    links = []
    for i, item in enumerate(value):
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        if not isinstance(item, dict):
            raise Invalid(f"links[{i}] must be an object with title and url")
        url = _text(item.get("url"), f"links[{i}].url", URL_MAX, required=True)
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
            raise Invalid(f"links[{i}].url must be an http(s) URL")
        title = _text(item.get("title"), f"links[{i}].title", LINK_TITLE_MAX) or url
        links.append({"title": title, "url": url})
    return links


def _priority(value) -> str:
    if value is None:
        return "normal"
    if value not in PRIORITIES:
        raise Invalid("priority must be 'normal' or 'urgent'")
    return value


def _moment(value) -> datetime | None:
    """A date-time with a time zone, or None if it isn't one."""
    try:
        at = datetime.fromisoformat(value.strip())
    except (AttributeError, ValueError):
        return None
    return at.astimezone(timezone.utc) if at.tzinfo is not None else None


def _default_at(value) -> str | None:
    if value is None or value == "":
        return None
    at = _moment(value)
    if at is None:
        raise Invalid("default_at must be a date-time with a time zone, e.g. 2026-12-31T18:00:00+01:00")
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def check_default(answer: str | None, at: str | None, now: str) -> None:
    """Both or neither, and the deadline far enough ahead for the user to see the question (SPEC section 9)."""
    if (answer is None) != (at is None):
        raise Invalid("default_answer and default_at go together: set both, or clear both")
    if at is not None and not DEFAULT_MIN_AHEAD <= _moment(at) - _moment(now) <= DEFAULT_MAX_AHEAD:
        raise Invalid("default_at must be from 1 hour to 90 days ahead (counted from now on every change of the default)")


def valid_default(ask: dict) -> bool:
    """The pair as a file holds it: both null, or a text and a date (the user can put anything into their folder)."""
    answer, at = ask.get(DEFAULT_ANSWER), ask.get(DEFAULT_AT)
    return (answer is None and at is None) or (isinstance(answer, str) and bool(answer) and _moment(at) is not None)


def default_due(ask: dict, now: str) -> bool:
    """The deadline passed and the user has not answered: the agent may go on with default_answer."""
    if ask.get("status") != "open" or ask.get(DEFAULT_AT) is None or not valid_default(ask):
        return False
    return _moment(ask[DEFAULT_AT]) <= _moment(now)


def _offset(value: str) -> int:
    """Minutes east of UTC in a default_at that _default_at accepted: the line names the time as the agent wrote it."""
    return int(datetime.fromisoformat(value.strip()).utcoffset().total_seconds() // 60)


def default_line(ask: dict) -> str | None:
    """The default in words, for apps that don't know the two fields: they show the question's text and nothing else."""
    if ask.get("status") != "open" or ask.get(DEFAULT_AT) is None or not valid_default(ask):
        return None
    offset = ask.get(DEFAULT_OFFSET)
    if isinstance(offset, bool) or not isinstance(offset, int) or abs(offset) >= 24 * 60:
        offset = 0
    at = _moment(ask[DEFAULT_AT]).astimezone(timezone(timedelta(minutes=offset)))
    hours, minutes = divmod(abs(offset), 60)
    zone = f"UTC{'+' if offset > 0 else '-'}{hours}{f':{minutes:02d}' if minutes else ''}" if offset else "UTC"
    answer = " ".join(ask[DEFAULT_ANSWER].split())
    answer += "" if answer.endswith((".", "!", "?", "…")) else "."
    return (f"If you don't answer by {at:%a} {at.day} {at:%b}, {at:%H:%M} ({zone}): {answer} "
            "To stop this, answer the question.")


def without_line(ask: dict) -> str | None:
    """The question's text as the agent wrote it."""
    context, line = ask.get("context"), ask.get(DEFAULT_LINE)
    if isinstance(context, str) and isinstance(line, str) and line and context.startswith(line):
        return context[len(line):].lstrip("\n") or None
    return context


def put_line(ask: dict) -> None:
    """Write the line anew into a file's content: gone with the default, an answer or a close."""
    context, line = ask.get("context"), default_line(ask)
    if line is None:
        ask.pop(DEFAULT_LINE, None)
        ask.pop(DEFAULT_OFFSET, None)
        return
    ask.update({DEFAULT_LINE: line, "context": f"{line}\n\n{context}" if context else line})


def clean_fields(data: dict, partial: bool = False, defaults: bool = False) -> dict:
    """Validate and normalise editable fields. With partial=True only the keys present are checked. `defaults`: the
    bridge stores a default answer (hosted); without it the two fields are unknown, as they always were."""
    unknown = set(data) - set(EDITABLE) - set(DEFAULTS if defaults else ())
    if unknown:
        raise Invalid(f"unknown fields: {', '.join(sorted(unknown))}")
    checks = {
        "title": lambda v: _text(v, "title", TITLE_MAX, required=True),
        "context": lambda v: _text(v, "context", CONTEXT_MAX),
        "options": _options,
        "links": _links,
        "priority": _priority,
        "ref": lambda v: _text(v, "ref", REF_MAX),
    }
    if defaults:
        checks[DEFAULT_ANSWER] = lambda v: _text(v, DEFAULT_ANSWER, DEFAULT_ANSWER_MAX)
        checks[DEFAULT_AT] = _default_at
    return {
        field: check(data.get(field))
        for field, check in checks.items()
        if not partial or field in data
    }


def valid_id(item_id) -> bool:
    return not isinstance(item_id, bool) and isinstance(item_id, int) and 1 <= item_id <= ID_MAX


def check_list_args(filters: dict, status: str, agent, limit) -> tuple[tuple[str, ...], str | None]:
    """The statuses a `status` filter means and the cleaned agent filter; 422 for a bad status/limit."""
    if status not in filters:
        raise Invalid(f"status must be one of: {', '.join(filters)}")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= LIMIT_MAX:
        raise Invalid(f"limit must be an integer from 1 to {LIMIT_MAX}")
    return filters[status], _text(agent, "agent", 100)


# ---------- transitions ----------

def plan_create(who: Identity, data: dict, now: str | None = None) -> dict:
    """The cleaned fields of a new ask (also the payload of its `created` event). `now` (hosted): a default answer is
    allowed, and its two fields are in the result only when they are set, so other asks look as they always did."""
    if who.is_denis:
        raise Forbidden("only agents create asks; the human answers them")
    fields = clean_fields(data, defaults=now is not None)
    if now is not None:
        check_default(fields[DEFAULT_ANSWER], fields[DEFAULT_AT], now)
        if fields[DEFAULT_AT] is None:
            return {k: v for k, v in fields.items() if k not in DEFAULTS}
        fields[DEFAULT_OFFSET] = _offset(data[DEFAULT_AT])
    return fields


def new_record(who: Identity, ask_id: int, fields: dict, now: str) -> dict:
    """A fresh open ask as REST returns it."""
    return {
        "id": ask_id, "agent": who.agent, "title": fields["title"], "context": fields["context"],
        "options": fields["options"], "links": fields["links"], "priority": fields["priority"], "ref": fields["ref"],
        "status": "open", "answer": None, "answered_at": None, "resolution": None, "closed_by": None,
        "closed_at": None, "created_at": now, "updated_at": now,
    }


def plan_update(who: Identity, data: dict, load: Loader, now: str, defaults: bool = False) -> tuple[dict, Change | None]:
    fields = clean_fields(data, partial=True, defaults=defaults)
    ask = load()
    check_owner_open(who, ask)
    changes = {f: {"from": ask.get(f), "to": v} for f, v in fields.items() if ask.get(f) != v}
    if DEFAULT_AT in changes or DEFAULT_ANSWER in changes:
        answer, at = (fields.get(f, ask.get(f)) for f in DEFAULTS)
        if ask.get(DEFAULT_HELD) is True and (answer is not None or at is not None):
            raise Conflict("your user took the default off this ask and will answer it: wait for the answer")
        # a new wording counts like a new deadline: what the user saw is not what would happen any more
        check_default(answer, at, now)
    if not changes:
        return ask, None
    updates = {f: v["to"] for f, v in changes.items()}
    if updates.get(DEFAULT_AT) is not None:
        updates[DEFAULT_OFFSET] = _offset(data[DEFAULT_AT])
    updates["updated_at"] = now
    return ask, Change(updates, "edited", {"changes": changes}, now)


def answer_text_for(text, option, voice: dict | None, files: list | None) -> str:
    """The answer text the apps write (SPEC 5 and 7.2): what the user typed, the chosen option first, else, so an answer
    is never empty, a placeholder: `Voice answer (0:42), not transcribed` for a recording, `2 files attached` for files,
    both joined by ` · `. It names nothing of a file (no name, no mention of secret). "" when there is nothing at all."""
    typed = "\n".join(part.strip() for part in (option, text) if isinstance(part, str) and part.strip())
    if typed:
        return typed
    parts = []
    if voice:
        seconds = max(int(voice.get("duration_ms") or 0), 0) // 1000
        parts.append(f"Voice answer ({seconds // 60}:{seconds % 60:02d}), not transcribed")
    if files:
        parts.append(f"{len(files)} file{'' if len(files) == 1 else 's'} attached")
    return " · ".join(parts)


def _file_key(item: dict) -> tuple:
    return (item.get("id"), item.get("file_id"), item.get("secret"))


def plan_answer(who: Identity, answer, load: Loader, now: str, voice: dict | None = None,
                files: list | None = None) -> tuple[dict, Change | None]:
    """The human's answer. `voice`: the recording and `files`: the files that go with it (the apps' answer_voice and
    answer_files; no MCP tool or REST body passes either), tied to this answer by its answered_at. The same text again
    without a new recording and with the same file list (same ids, file_ids and secret flags, none added or dropped)
    changes nothing; a new recording or a changed list is a change. Any new answer replaces the ask's answer_voice
    (null without a recording) and answer_files (kept items re-stamped with this answered_at, same id, file_id, secret
    and uploaded_at; the event's previous_files marks the dropped ones `replaced`). The list is checked
    (hosted/files.validate_files: shapes, duplicate ids, at most 6 items). New ids are the app's ("max id ever used + 1",
    SPEC 7.3): the bridge assigns none, and its later guards key on (n, file_id, answered_at), so a reused id can't
    reach another file."""
    if not who.is_denis:
        raise Forbidden("only the human can answer asks")
    files = files or []
    if files and not (isinstance(answer, str) and answer.strip()):
        answer = answer_text_for(None, None, voice, files)  # an answer with files is never empty
    answer = _text(answer, "answer", ANSWER_MAX, required=True)
    from .hosted.files import validate_files  # hosted/files.py imports this module: not at the top
    files = validate_files([{**f, "answered_at": now} if isinstance(f, dict) else f for f in files], now)
    ask = load()
    if ask["status"] not in ("open", "answered"):
        raise Conflict(f"ask #{ask['id']} is closed; reopen it before answering")
    previous_files = ask.get(ANSWER_FILES) or []
    if (ask["status"] == "answered" and ask["answer"] == answer and voice is None
            and [_file_key(f) for f in files] == [_file_key(f) for f in previous_files]):
        return ask, None  # same answer again: nothing changes, no event, no second ping
    previous_voice = ask.get(ANSWER_VOICE)
    if voice is not None:
        voice = {**voice, "answered_at": now}
    kept = {f["id"] for f in files}
    previous = [f if f["id"] in kept or f.get("deleted_at") is not None else {**f, "deleted_reason": "replaced"}
                for f in previous_files]
    updates = {"status": "answered", "answer": answer, "answered_at": now, "updated_at": now}
    if voice is not None or previous_voice is not None:  # never set where there is none (no SQLite column for it)
        updates[ANSWER_VOICE] = voice
    if files or previous_files:
        updates[ANSWER_FILES] = files
    payload = {"answer": answer, "previous_answer": ask["answer"], "voice": voice, "previous_voice": previous_voice,
               "files": files, "previous_files": previous}
    return ask, Change(updates, "answered", payload, now)


def plan_close(who: Identity, resolution, load: Loader, now: str) -> tuple[dict, Change]:
    """Close by the owner agent or the human. A voice answer stays for the record without its recording (file_id
    null, deleted_at the close): whoever closes deletes the file (the hosted bridge for an agent, records.py)."""
    resolution = _text(resolution, "resolution", RESOLUTION_MAX)
    ask = load()
    check_owner_or_denis(who, ask, "close")
    if ask["status"] not in ("open", "answered"):
        raise Conflict(f"ask #{ask['id']} is already closed")
    if who.is_denis and ask["status"] == "open" and not resolution:
        resolution = DENIS_DISMISS_RESOLUTION
    updates = {"status": "closed", "resolution": resolution, "closed_by": who.actor, "closed_at": now,
               "updated_at": now}
    voice = ask.get(ANSWER_VOICE)
    if voice is not None and voice.get("file_id") is not None:
        updates[ANSWER_VOICE] = {**voice, "file_id": None, "deleted_at": now}
    files = ask.get(ANSWER_FILES) or []  # the same for files: kept for the record, deleted (deleted_reason closed)
    if files:
        updates[ANSWER_FILES] = [{**f, "file_id": None, "deleted_at": now, "deleted_reason": "closed"}
                                 if f.get("file_id") is not None else f for f in files]
    payload = {"resolution": resolution, "previous_status": ask["status"]}
    if not who.is_denis and default_due(ask, now):
        payload["by_default"] = True
    return ask, Change(updates, "closed", payload, now)


def plan_reopen(who: Identity, load: Loader, now: str) -> tuple[dict, Change]:
    """Reopen by the owner agent or the human: the answer, the close, a voice answer and the files are cleared; the
    event carries them (answer_voice and answer_files too). Whoever reopens deletes the recording, as on close."""
    ask = load()
    check_owner_or_denis(who, ask, "reopen")
    if ask["status"] not in ("closed", "answered"):
        raise Conflict(f"ask #{ask['id']} is already open")
    cleared = {f: ask[f] for f in CLEARED_BY_REOPEN}
    voice = ask.get(ANSWER_VOICE)
    files = ask.get(ANSWER_FILES) or []
    updates = {"status": "open", **{f: None for f in CLEARED_BY_REOPEN}, "updated_at": now}
    if voice is not None:
        updates[ANSWER_VOICE] = None
    if files:
        updates[ANSWER_FILES] = []
    payload = {"previous_status": ask["status"], **cleared, ANSWER_VOICE: voice, ANSWER_FILES: files}
    return ask, Change(updates, "reopened", payload, now)


def check_owner_or_denis(who: Identity, ask: dict, action: str) -> None:
    if not who.is_denis and ask["agent"] != who.agent:
        raise Forbidden(f"only the human or the agent who created ask #{ask['id']} ({ask['agent']}) can {action} it")


def check_owner_open(who: Identity, ask: dict) -> None:
    """An edit (fields, attachments): the owner agent only, and only while the ask is open."""
    if who.is_denis or ask["agent"] != who.agent:
        raise Forbidden(f"only the agent who created ask #{ask['id']} ({ask['agent']}) can edit it")
    if ask["status"] != "open":
        raise Conflict(f"ask #{ask['id']} is {ask['status']}; only open asks can be edited")


# ---------- listing (stores without SQL; must match core.AskService.list) ----------

class _Desc:
    """Sort key wrapper that reverses the order of its value."""
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value

    def __lt__(self, other):
        return other.value < self.value

    def __eq__(self, other):
        return self.value == other.value


def ask_order(ask: dict) -> tuple:
    """open first (urgent, then oldest), then answered (latest answer first), then closed (latest close first)."""
    rank = {"open": 0, "answered": 1}.get(ask["status"], 2)
    if rank == 0:
        return (0, 0 if ask.get("priority") == "urgent" else 1, ask.get("created_at") or "", ask["id"])
    stamp = ask.get("answered_at") if rank == 1 else ask.get("closed_at")
    return (rank, 0, _Desc(stamp or ""), _Desc(ask["id"]))


def count_by_status(items, statuses: tuple[str, ...]) -> dict:
    counts = dict.fromkeys(statuses, 0)
    for item in items:
        if item.get("status") in counts:
            counts[item["status"]] += 1
    return counts

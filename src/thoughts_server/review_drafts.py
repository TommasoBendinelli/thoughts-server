# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Review drafts: the before step of a review card being answered, live on every device.

The contract is ``protocol/review-drafts.md`` (capability ``review_drafts_v1``):

    PUT    /v1/review-drafts/{card_id}          {"before_tags", "before_note", "based_on_answer_at"}
    DELETE /v1/review-drafts/{card_id}          optional {"reason": "answered" | "cleared"}
    GET    /v1/review-drafts/{card_id}
    GET    /v1/review-drafts/changes?after=&wait=

A draft is not part of the Library: it is written without an operation, so it is never in
``/v1/changes``, ``/v1/projections``, a snapshot, a change key or a build. One row per card
(``ReviewDraft``; each Library has its own database, so drafts of one Library are never seen by
another's devices); a delete leaves a tombstone, so the other devices hear of it.

Sequence numbers. Every transaction that changes a draft first updates the one row of
``ReviewDraftCounter`` and holds it until it commits (PostgreSQL's row lock, SQLite's write lock).
The numbers are therefore handed out in commit order: a reader that saw sequence N has seen every
change below N, so a changes request can never step over a change that another writer committed
late, and the counter never goes back when old rows are pruned.

Long polls wait like the agent-note feeds (agent_notes.AgentNoteService.long_poll): a write of this
process wakes them through ``broker`` at once, a write of another process through PostgreSQL's
NOTIFY on ``REVIEW_DRAFTS_CHANNEL`` (forwarded by the Library's one listener connection), and each
waiter reads the database again on its own every DATABASE_RECHECK_SECONDS (every second without a
listener), so a lost notification costs at most that.

Retention (§3): tombstones are deleted 30 days after their change; a draft not written for 30 days
becomes a tombstone with reason ``cleared`` (a change of the server, from no device), kept 30 days
too. Every write prunes in its own transaction; reads prune at most every PRUNE_INTERVAL_SECONDS.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .agent_notes import (
    DATABASE_RECHECK_SECONDS,
    POLLING_RECHECK_SECONDS,
    AgentNoteBroker,
    release_auth_session,
)
from .models import ReviewDraft, ReviewDraftCounter
from .request_waits import held

LOG = logging.getLogger("uvicorn.error")

CAPABILITY = "review_drafts_v1"
# PostgreSQL NOTIFY channel: a committed change wakes the changes requests of every process.
REVIEW_DRAFTS_CHANNEL = "thoughts_review_drafts"
# The device of changes the server makes itself (the 30-day retention): no caller's device.
SERVER_DEVICE_ID = "thoughts-review-drafts"

MAX_BODY_BYTES = 128 * 1024
MAX_TAGS = 64
MAX_TAG_CHARACTERS = 200
MAX_NOTE_CHARACTERS = 20_000
MAX_ANSWER_TIME_CHARACTERS = 64
CHANGES_LIMIT = 200
MAX_WAIT_SECONDS = 25
REASONS = ("answered", "cleared")
RETENTION = timedelta(days=30)
PRUNE_INTERVAL_SECONDS = 600.0
# At most this many drafts become tombstones in one transaction; the rest at the next prune.
PRUNE_BATCH = 500
COUNTER_ID = 1

CARD_ID = re.compile(r"[A-Za-z0-9-]{1,128}")
INTEGER = re.compile(r"[+-]?[0-9]{1,18}")
RFC3339 = re.compile(
    r"([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})(\.[0-9]{1,9})?"
    r"(?:[Zz]|[+-]([0-9]{2}):([0-9]{2}))"
)
NO_CACHE = {"Cache-Control": "no-cache"}


class ReviewDraftError(Exception):
    """A refused request: ``{"detail", "error_code"}`` with its status."""

    def __init__(self, status: int, error_code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.error_code = error_code
        self.detail = detail

    def response(self) -> JSONResponse:
        return JSONResponse(
            status_code=self.status, content={"detail": self.detail, "error_code": self.error_code}
        )


def invalid(detail: str, status: int = 422) -> ReviewDraftError:
    return ReviewDraftError(status, "invalid_review_draft", detail)


def not_found() -> ReviewDraftError:
    return ReviewDraftError(404, "review_draft_not_found", "This card has no review draft")


def utc_now() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def stamp(value: datetime) -> str:
    """RFC 3339 in UTC with milliseconds."""
    value = as_utc(value)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


# --------------------------------------------------------------------------- requests


def card_key(value: object) -> str:
    """The stored form of a card ID: 1 to 128 characters of [A-Za-z0-9-], lowercase."""
    if not isinstance(value, str) or CARD_ID.fullmatch(value) is None:
        raise invalid("card_id must be 1 to 128 characters of A-Z, a-z, 0-9 and -")
    return value.lower()


def query_integer(value: str | None, name: str) -> int | None:
    """An integer query parameter; None when absent (or empty); 400 when not an integer."""
    if value is None or value.strip() == "":
        return None
    if INTEGER.fullmatch(value.strip()) is None:
        raise invalid(f"{name} must be an integer", status=400)
    return int(value.strip())


def json_object(body: bytes, *, optional: bool = False) -> dict | None:
    if optional and not body.strip():
        return None
    try:
        value = json.loads(body)
    except ValueError:  # not JSON, or not UTF-8
        raise invalid("The body must be a JSON object") from None
    if not isinstance(value, dict):
        raise invalid("The body must be a JSON object")
    return value


def answer_time(value: object) -> str | None:
    """based_on_answer_at: null, or an RFC 3339 time with its offset, kept as sent."""
    if value is None:
        return None
    problem = "based_on_answer_at must be null or an RFC 3339 time such as 2026-10-04T08:12:00Z"
    if not isinstance(value, str) or len(value) > MAX_ANSWER_TIME_CHARACTERS:
        raise invalid(problem)
    match = RFC3339.fullmatch(value)
    if match is None:
        raise invalid(problem)
    year, month, day, hour, minute, second = (int(match[index]) for index in range(1, 7))
    try:
        # 60 is a leap second.
        datetime(year, month, day, hour, minute, min(second, 59))
    except ValueError:
        raise invalid(problem) from None
    if second > 60 or (match[8] is not None and (int(match[8]) > 23 or int(match[9]) > 59)):
        raise invalid(problem)
    return value


@dataclass(frozen=True)
class DraftContent:
    before_tags: tuple[str, ...]
    before_note: str
    based_on_answer_at: str | None

    @property
    def empty(self) -> bool:
        """No picks and no note: a PUT of it clears the draft (§2.1)."""
        return not self.before_tags and not self.before_note.strip()

    def same_as(self, row: ReviewDraft) -> bool:
        return (
            not row.deleted
            and list(row.before_tags or []) == list(self.before_tags)
            and (row.before_note or "") == self.before_note
            and row.based_on_answer_at == self.based_on_answer_at
        )


def parse_draft(body: bytes) -> DraftContent:
    """The body of a PUT. A field left out is empty (no tags, no note, null); unknown fields are ignored."""
    payload = json_object(body)
    assert payload is not None
    tags = payload.get("before_tags", [])
    if not isinstance(tags, list):
        raise invalid("before_tags must be an array of strings")
    if len(tags) > MAX_TAGS:
        raise invalid(f"before_tags has {len(tags)} tags; at most {MAX_TAGS} are allowed")
    seen: set[str] = set()
    for index, tag in enumerate(tags):
        if not isinstance(tag, str):
            raise invalid(f"before_tags[{index}] must be a string")
        if not 1 <= len(tag) <= MAX_TAG_CHARACTERS:
            raise invalid(f"before_tags[{index}] must be 1 to {MAX_TAG_CHARACTERS} characters")
        if tag in seen:
            raise invalid(f"before_tags[{index}] repeats the tag {tag!r}")
        seen.add(tag)
    note = payload.get("before_note", "")
    if not isinstance(note, str):
        raise invalid("before_note must be a string")
    if len(note) > MAX_NOTE_CHARACTERS:
        raise invalid(f"before_note has {len(note)} characters; at most {MAX_NOTE_CHARACTERS} are allowed")
    return DraftContent(tuple(tags), note, answer_time(payload.get("based_on_answer_at")))


def parse_reason(body: bytes) -> str:
    """The optional body of a DELETE: its reason, ``cleared`` when there is none."""
    payload = json_object(body, optional=True)
    reason = None if payload is None else payload.get("reason")
    if reason is None:
        return "cleared"
    if reason not in REASONS:
        raise invalid('reason must be "answered" or "cleared"')
    return reason


async def read_body(request: Request) -> bytes:
    """The request body, refusing more than 128 KiB even without a Content-Length."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise ReviewDraftError(
                413, "review_draft_too_large", f"The body is larger than {MAX_BODY_BYTES} bytes (128 KiB)"
            )
        chunks.append(chunk)
    return b"".join(chunks)


# --------------------------------------------------------------------------- records


def record(row: ReviewDraft, device_id: str) -> dict:
    """The draft (§1) or its tombstone, as the device ``device_id`` sees it."""
    common = {
        "revision": row.revision,
        "sequence": row.sequence,
        "updated_at": stamp(row.updated_at),
        "from_this_device": row.device_id == device_id,
    }
    if row.deleted:
        return {"card_id": row.card_id, "deleted": True, "reason": row.deleted_reason or "cleared", **common}
    return {
        "card_id": row.card_id,
        "before_tags": list(row.before_tags or []),
        "before_note": row.before_note or "",
        "based_on_answer_at": row.based_on_answer_at,
        **common,
    }


def make_tombstone(row: ReviewDraft, reason: str, device_id: str, sequence: int, now: datetime) -> None:
    row.revision = (row.revision or 0) + 1
    row.sequence = sequence
    row.updated_at = now
    row.device_id = device_id
    row.deleted = True
    row.deleted_reason = reason
    # A tombstone keeps no content.
    row.before_tags = []
    row.before_note = ""
    row.based_on_answer_at = None


class Sequencer:
    """Hands out the Library's next sequence numbers inside one writing transaction."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def lock(self) -> None:
        """Take the Library's draft write lock (held until the transaction ends). Call first."""
        updated = self.session.execute(
            update(ReviewDraftCounter)
            .where(ReviewDraftCounter.id == COUNTER_ID)
            .values(last_sequence=ReviewDraftCounter.last_sequence)
        ).rowcount
        if not updated:
            # A schema the server created itself (no migration) has no counter row yet. Two first writers
            # both inserting it: one fails with IntegrityError and its transaction is run again.
            highest = self.session.scalar(select(func.max(ReviewDraft.sequence))) or 0
            self.session.add(ReviewDraftCounter(id=COUNTER_ID, last_sequence=highest))
            self.session.flush()

    def next(self) -> int:
        self.session.execute(
            update(ReviewDraftCounter)
            .where(ReviewDraftCounter.id == COUNTER_ID)
            .values(last_sequence=ReviewDraftCounter.last_sequence + 1)
        )
        return int(
            self.session.scalar(
                select(ReviewDraftCounter.last_sequence).where(ReviewDraftCounter.id == COUNTER_ID)
            )
        )


def notify_other_processes(session: Session) -> None:
    """Wake the changes requests of other processes once this transaction commits (PostgreSQL only)."""
    if session.get_bind().dialect.name != "postgresql":
        return
    session.execute(text("SELECT pg_notify(:channel, '')"), {"channel": REVIEW_DRAFTS_CHANNEL})


# --------------------------------------------------------------------------- service


class ReviewDraftService:
    def __init__(self, database: Any, listening: Callable[[], bool] | None = None) -> None:
        self.database = database
        self.broker = AgentNoteBroker()
        # Whether a database listener forwards other processes' notifications to the broker.
        self.listener_connected = listening or (lambda: False)
        # The server stops: every changes request answers what it has now (request_waits.HeldRequests).
        self.stopping = False
        self._stop_wakes: set[asyncio.Task] = set()
        self._next_prune = 0.0
        # The clock of updated_at and of the retention (tests set it).
        self.now: Callable[[], datetime] = utc_now

    def recheck_seconds(self) -> float:
        return DATABASE_RECHECK_SECONDS if self.listener_connected() else POLLING_RECHECK_SECONDS

    def stop(self) -> None:
        """End every changes request now, with what it has (usually nothing). Call on the event loop."""
        self.stopping = True
        task = asyncio.get_running_loop().create_task(self.broker.notify())
        self._stop_wakes.add(task)
        task.add_done_callback(self._stop_wakes.discard)

    # Writes run in worker threads (asyncio.to_thread); each opens its own short session.

    def _transaction(self, work: Callable[[Session], Any]) -> Any:
        for attempt in range(3):
            with self.database.session_factory() as session:
                try:
                    return work(session)
                except IntegrityError:
                    session.rollback()
                    if attempt == 2:
                        raise
        raise AssertionError("unreachable")

    def put(self, device_id: str, card_id: str, body: bytes) -> tuple[dict, bool]:
        """§2.1: the record, and whether anything changed."""
        content = parse_draft(body)
        if content.empty:
            return self.delete(device_id, card_id, "cleared")

        def work(session: Session) -> tuple[dict, bool]:
            sequencer = Sequencer(session)
            sequencer.lock()
            row = session.get(ReviewDraft, card_id)
            if row is not None and content.same_as(row):
                answer = record(row, device_id)
                session.rollback()
                return answer, False
            now = self.now()
            sequence = sequencer.next()  # before a new row is added: its reads flush the session
            if row is None:
                row = ReviewDraft(card_id=card_id, revision=0)
                session.add(row)
            row.before_tags = list(content.before_tags)
            row.before_note = content.before_note
            row.based_on_answer_at = content.based_on_answer_at
            row.revision = (row.revision or 0) + 1
            row.sequence = sequence
            row.updated_at = now
            row.device_id = device_id
            row.deleted = False
            row.deleted_reason = None
            session.flush()
            self._prune(session, now, sequencer)
            notify_other_processes(session)
            session.commit()
            return record(row, device_id), True

        return self._transaction(work)

    def delete(self, device_id: str, card_id: str, reason: str) -> tuple[dict, bool]:
        """§2.2: the tombstone, and whether anything changed (a tombstone deleted again: no, except that
        "answered" after "cleared" is a change, so the other devices still Sync for the answer)."""

        def work(session: Session) -> tuple[dict, bool]:
            sequencer = Sequencer(session)
            sequencer.lock()
            row = session.get(ReviewDraft, card_id)
            if row is not None and row.deleted and not (reason == "answered" and row.deleted_reason != "answered"):
                answer = record(row, device_id)
                session.rollback()
                return answer, False
            now = self.now()
            sequence = sequencer.next()  # before a new row is added: its reads flush the session
            if row is None:
                # No draft: the tombstone is recorded all the same, so the other devices hear of it.
                row = ReviewDraft(card_id=card_id, revision=0)
                session.add(row)
            make_tombstone(row, reason, device_id, sequence, now)
            session.flush()
            self._prune(session, now, sequencer)
            notify_other_processes(session)
            session.commit()
            return record(row, device_id), True

        return self._transaction(work)

    def get(self, device_id: str, card_id: str) -> dict:
        """§2.3."""
        with self.database.session_factory() as session:
            row = session.get(ReviewDraft, card_id)
            if row is None or row.deleted:
                raise not_found()
            return record(row, device_id)

    @staticmethod
    def _highest(session: Session) -> int:
        highest = session.scalar(
            select(ReviewDraftCounter.last_sequence).where(ReviewDraftCounter.id == COUNTER_ID)
        )
        if highest is None:
            highest = session.scalar(select(func.max(ReviewDraft.sequence)))
        return int(highest or 0)

    def page(self, device_id: str, after: int | None, *, feed: bool = False) -> dict:
        """§2.4 without the wait: the changes after ``after``, or every current draft (no ``after``, 0, or
        one above the highest sequence). ``feed``: the changes after ``after`` whatever it is."""
        with self.database.session_factory() as session:
            # The highest number first: a change committed after this read is in the rows or comes later.
            highest = self._highest(session)
            if not feed and (after is None or after <= 0 or after > highest):
                rows = list(
                    session.scalars(
                        select(ReviewDraft)
                        .where(ReviewDraft.deleted.is_(False))
                        .order_by(ReviewDraft.sequence)
                        .limit(CHANGES_LIMIT + 1)
                    )
                )
                more = len(rows) > CHANGES_LIMIT
                rows = rows[:CHANGES_LIMIT]
                # More current drafts than one page: the rest (and every change since) follow this cursor.
                cursor = rows[-1].sequence if more else max([highest, *(row.sequence for row in rows)])
            else:
                rows = list(
                    session.scalars(
                        select(ReviewDraft)
                        .where(ReviewDraft.sequence > after)
                        .order_by(ReviewDraft.sequence)
                        .limit(CHANGES_LIMIT + 1)
                    )
                )
                more = len(rows) > CHANGES_LIMIT
                rows = rows[:CHANGES_LIMIT]
                cursor = rows[-1].sequence if rows else max(0, after or 0)
            return {"changes": [record(row, device_id) for row in rows], "cursor": cursor, "more": more}

    async def changes(self, request: Request, device_id: str, after: int | None, wait_seconds: float) -> dict:
        """§2.4: ``page``, waiting up to ``wait_seconds`` for a change when it has none."""
        deadline = time.monotonic() + wait_seconds
        # Read the generation before the database, so a commit in between still wakes us.
        generation = self.broker.generation
        answer = await asyncio.to_thread(self.page, device_id, after)
        while not answer["changes"]:
            remaining = deadline - time.monotonic()
            # When the server stops, the request answers as when its wait is over.
            if remaining <= 0 or self.stopping or await request.is_disconnected():
                break
            async with held(request):
                generation = await self.broker.wait(generation, min(self.recheck_seconds(), remaining))
            # Any change after the cursor answers, also a tombstone when the wait began without after.
            answer = await asyncio.to_thread(self.page, device_id, answer["cursor"], feed=True)
        return answer

    # --- retention (§3)

    def _prune(self, session: Session, now: datetime, sequencer: Sequencer) -> int:
        """Inside a writing transaction that holds the lock: delete old tombstones, turn drafts not
        written for 30 days into tombstones (``cleared``, from no device). Returns how many it turned."""
        cutoff = now - RETENTION
        session.execute(
            delete(ReviewDraft)
            .where(ReviewDraft.deleted.is_(True), ReviewDraft.updated_at < cutoff)
            .execution_options(synchronize_session=False)
        )
        stale = list(
            session.scalars(
                select(ReviewDraft)
                .where(ReviewDraft.deleted.is_(False), ReviewDraft.updated_at < cutoff)
                .order_by(ReviewDraft.sequence)
                .limit(PRUNE_BATCH)
            )
        )
        for row in stale:
            make_tombstone(row, "cleared", SERVER_DEVICE_ID, sequencer.next(), now)
        if stale:
            session.flush()
        return len(stale)

    def prune(self) -> int:
        """The retention on its own: how many drafts it turned into tombstones."""
        now = self.now()
        cutoff = now - RETENTION
        with self.database.session_factory() as session:
            due = session.scalar(select(ReviewDraft.card_id).where(ReviewDraft.updated_at < cutoff).limit(1))
        if due is None:
            return 0  # the usual case: nothing to do, no lock taken

        def work(session: Session) -> int:
            sequencer = Sequencer(session)
            sequencer.lock()
            turned = self._prune(session, now, sequencer)
            if turned:
                notify_other_processes(session)
            session.commit()
            return turned

        return self._transaction(work)

    async def prune_if_due(self) -> None:
        """``prune`` when the last one is PRUNE_INTERVAL_SECONDS ago (reads call it; writes always prune)."""
        if time.monotonic() < self._next_prune:
            return
        self._next_prune = time.monotonic() + PRUNE_INTERVAL_SECONDS
        try:
            if await asyncio.to_thread(self.prune):
                await self.broker.notify()
        except Exception:  # noqa: BLE001 - retention must never fail a read
            LOG.exception("review drafts: pruning failed")


# --------------------------------------------------------------------------- routes


DRAFT_SCHEMA = {
    "type": "object",
    "required": ["card_id", "before_tags", "before_note", "based_on_answer_at", "revision", "sequence",
                 "updated_at", "from_this_device"],
    "properties": {
        "card_id": {"type": "string"},
        "before_tags": {"type": "array", "items": {"type": "string"}},
        "before_note": {"type": "string"},
        "based_on_answer_at": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "revision": {"type": "integer"},
        "sequence": {"type": "integer"},
        "updated_at": {"type": "string"},
        "from_this_device": {"type": "boolean"},
    },
}
TOMBSTONE_SCHEMA = {
    "type": "object",
    "required": ["card_id", "deleted", "reason", "revision", "sequence", "updated_at", "from_this_device"],
    "properties": {
        "card_id": {"type": "string"},
        "deleted": {"type": "boolean", "const": True},
        "reason": {"type": "string", "enum": list(REASONS)},
        "revision": {"type": "integer"},
        "sequence": {"type": "integer"},
        "updated_at": {"type": "string"},
        "from_this_device": {"type": "boolean"},
    },
}
RECORD_SCHEMA = {"anyOf": [DRAFT_SCHEMA, TOMBSTONE_SCHEMA]}
RECORD_RESPONSE = {"content": {"application/json": {"schema": RECORD_SCHEMA}}}
PUT_BODY = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {
                    "before_tags": {
                        "type": "array",
                        "maxItems": MAX_TAGS,
                        "uniqueItems": True,
                        "items": {"type": "string", "minLength": 1, "maxLength": MAX_TAG_CHARACTERS},
                        "description": "The before step's tags in pick order (tag names, as in answers).",
                    },
                    "before_note": {"type": "string", "maxLength": MAX_NOTE_CHARACTERS},
                    "based_on_answer_at": {
                        "anyOf": [{"type": "string", "format": "date-time"}, {"type": "null"}],
                        "description": "The card's last recorded answer when the before step began; null "
                        "when it was never answered.",
                    },
                },
            }
        }
    },
}
DELETE_BODY = {
    "required": False,
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {"reason": {"type": "string", "enum": list(REASONS), "default": "cleared"}},
            }
        }
    },
}
INVALID = {422: {"description": "invalid_review_draft: not JSON, a field of the wrong type or out of its "
                                "limits, an invalid card_id"}}
TOO_LARGE = {413: {"description": "review_draft_too_large: a body above 128 KiB"}}


def register_review_draft_routes(
    app: FastAPI,
    database: Any,
    current_device: Callable,
    listening: Callable[[], bool] | None = None,
) -> ReviewDraftService:
    """Add the ``/v1/review-drafts`` routes; ``app.state.review_drafts`` is the service.

    ``listening`` says whether a database listener currently wakes ``service.broker``
    for other processes' writes (see agent_notes.DATABASE_RECHECK_SECONDS).
    """
    service = ReviewDraftService(database, listening)
    app.state.review_drafts = service

    async def handle(_request: Request, error: ReviewDraftError) -> JSONResponse:
        return error.response()

    app.add_exception_handler(ReviewDraftError, handle)

    # Before /v1/review-drafts/{card_id}, which would take "changes" for a card ID.
    @app.get(
        "/v1/review-drafts/changes",
        description="The review-draft changes (drafts and tombstones) with a sequence above after, oldest "
        "first, at most 200; without after (or after=0, or after above the highest sequence) every current "
        "draft and the Library's highest sequence. wait (0..25 s): when there is nothing to answer, wait "
        "that long for a change of any device (protocol/review-drafts.md 2.4). Capability review_drafts_v1.",
        responses={
            200: {
                "description": "{changes: [draft or tombstone], cursor, more}",
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["changes", "cursor", "more"],
                            "properties": {
                                "changes": {"type": "array", "items": RECORD_SCHEMA},
                                "cursor": {"type": "integer"},
                                "more": {"type": "boolean"},
                            },
                        }
                    }
                },
            },
            400: {"description": "invalid_review_draft: after or wait is not an integer"},
        },
    )
    async def review_draft_changes(
        request: Request,
        after: str | None = Query(  # noqa: B008 - an integer, read here so a bad one is 400 invalid_review_draft
            default=None, description="An integer: the cursor of the last answer; none for every draft."
        ),
        wait: str | None = Query(  # noqa: B008
            default=None, description="An integer, 0 to 25: how many seconds to wait for a change."
        ),
        device=Depends(current_device),  # noqa: B008
    ) -> JSONResponse:
        device_id = device.id
        await release_auth_session(device)
        start = query_integer(after, "after")
        seconds = max(0, min(MAX_WAIT_SECONDS, query_integer(wait, "wait") or 0))
        await service.prune_if_due()
        answer = await service.changes(request, device_id, start, float(seconds))
        return JSONResponse(answer, headers=NO_CACHE)

    @app.get(
        "/v1/review-drafts/{card_id}",
        description="The card's review draft (protocol/review-drafts.md 2.3). Capability review_drafts_v1.",
        responses={
            200: {"description": "The draft", "content": {"application/json": {"schema": DRAFT_SCHEMA}}},
            404: {"description": "review_draft_not_found: no draft, or it was deleted"},
            **INVALID,
        },
    )
    async def get_review_draft(card_id: str, device=Depends(current_device)) -> JSONResponse:  # noqa: B008
        device_id = device.id
        await release_auth_session(device)
        card = card_key(card_id)
        await service.prune_if_due()
        return JSONResponse(await asyncio.to_thread(service.get, device_id, card), headers=NO_CACHE)

    @app.put(
        "/v1/review-drafts/{card_id}",
        openapi_extra={"requestBody": PUT_BODY},
        description="Store the before step of a review card being answered; the last write wins. No tags "
        "and an empty or blank note clear it (the tombstone, reason cleared); the same content again "
        "changes nothing (protocol/review-drafts.md 2.1). Capability review_drafts_v1.",
        responses={200: {"description": "The draft, or the tombstone", **RECORD_RESPONSE}, **TOO_LARGE,
                   **INVALID},
    )
    async def put_review_draft(
        request: Request, card_id: str, device=Depends(current_device)  # noqa: B008
    ) -> JSONResponse:
        device_id = device.id
        await release_auth_session(device)
        card = card_key(card_id)
        body = await read_body(request)
        answer, changed = await asyncio.to_thread(service.put, device_id, card, body)
        if changed:
            await service.broker.notify()
        return JSONResponse(answer, headers=NO_CACHE)

    @app.delete(
        "/v1/review-drafts/{card_id}",
        openapi_extra={"requestBody": DELETE_BODY},
        description="Delete the card's review draft (reason answered or cleared, default cleared): the "
        "tombstone, also when there was no draft; a tombstone deleted again changes nothing "
        "(protocol/review-drafts.md 2.2). Capability review_drafts_v1.",
        responses={
            200: {"description": "The tombstone",
                  "content": {"application/json": {"schema": TOMBSTONE_SCHEMA}}},
            **TOO_LARGE,
            **INVALID,
        },
    )
    async def delete_review_draft(
        request: Request, card_id: str, device=Depends(current_device)  # noqa: B008
    ) -> JSONResponse:
        device_id = device.id
        await release_auth_session(device)
        card = card_key(card_id)
        reason = parse_reason(await read_body(request))
        answer, changed = await asyncio.to_thread(service.delete, device_id, card, reason)
        if changed:
            await service.broker.notify()
        return JSONResponse(answer, headers=NO_CACHE)

    return service

# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Thoughts retires a review card whose whole passage was removed, and restores it when the
passage is back (protocol/review-card-retire.md section 9).

Both checks run where a publication places its cards
(``review_reanchor.project_review_anchors_for_publication``), in its transaction, and write
ordinary retire and restore review events as the system device ``thoughts-passage-check``.
Retirement stays a pure function of the events (review_retirement.py); this module only adds
events. Like every placement step it reads the Library's own records and sources, never
another Library's (protocol/project-links.md section 7).

Retire. A source-marked card of the published document is retired when all of these hold:

* the new build places it nowhere: no anchor of any of its segments is in the build, and it
  does not follow its markers to another document (a card that lost only some segments stays
  "needs attention", as before);
* it is a card that had its passage: the publication before placed it (its ``reanchor`` says
  ``succeeded``), or, for a card never retired or restored, the server stored a version of its
  note holding its markers;
* its markers are in no current source file of the Library (a mere mention of its id, such as
  a ``thoughts-card:`` link in the Mental Model note, is not a marker). A removal still pending as an agent
  proposal, a passage moved to another note, a move pair (move_review_card) waiting for the
  user: the markers are still in some source, so the card is left alone.
  One exception: when its id is only in its own note's files and the build compiled none of
  them (the paper no longer inputs that file, e.g. an appendix left out of a short version),
  the passage is not in the PDF either: the card is retired, its event's ``passage_removed``
  saying ``"not_compiled": true``.

After a retire the card's record says "needs attention" (the publication wrote it). When the
user restores the card (``place_restored_cards``, which leaves this check out) while its
passage is still gone, the card is placed nowhere and keeps that record, so no later
publication retires it again for the same removal: the user chose to keep it. Only a
publication that placed the card again makes a new removal count. The same holds for a card
the user retired, whose passage was removed meanwhile, and that the user restored.

Restore. A card whose retirement is one of these automatic retires (no later restore, not
undone) is restored when its id is in the current text of a source this build compiled, of its
own note, or of a file whose markers for it the build lists; after a ``not_compiled`` retire,
only of a source this build compiled or a file whose markers it lists (its own note still holds
the id). A card the user retired is never restored here. The restored card is placed by the same publication.
"""
from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath

from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import internal_token_hash
from .models import Device, Entity, Operation, SourceFile
from .object_store import ObjectStore
from .review_retirement import RESTORE, RETIRE, RETIRE_ACTIONS, RetiredCard, _time

DEVICE_ID = "thoughts-passage-check"
CAPABILITY = "review_card_auto_retire_v1"
PASSAGE_REMOVED = "passage_removed"
PASSAGE_RETURNED = "passage_returned"
NAMESPACE = uuid.UUID("6a3f1d52-9b7e-4c0a-8e41-2f5d7c9b0a13")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# Files that never hold card markers or proposals: not read when looking for a card's id.
_NEVER_MARKED = frozenset({
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".ico",
    ".zip", ".gz", ".tgz", ".xz", ".bz2", ".7z", ".mp3", ".mp4", ".m4a", ".mov", ".wav", ".webm",
    ".ttf", ".otf", ".woff", ".woff2", ".pkl", ".npz", ".npy", ".pt", ".bin",
})


def is_automatic_retire(event: object) -> bool:
    """A retire event Thoughts wrote because the card's passage was removed."""
    return (isinstance(event, dict) and event.get("queue_action") == RETIRE
            and event.get("origin_id") == DEVICE_ID and event.get("reason") == PASSAGE_REMOVED)


def _event_time(after: datetime | None) -> str:
    """Now, in milliseconds, and later than ``after`` so the fold orders the event last."""
    moment = datetime.now(UTC)
    if after is not None:
        after = after.astimezone(UTC)
        if moment.replace(microsecond=moment.microsecond // 1000 * 1000) <= after:
            moment = after + timedelta(milliseconds=1)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _latest_action(history: Iterable[dict]) -> tuple[datetime | None, str]:
    """The (reviewed_at, event_id) of the card's latest retire, restore or undo event."""
    best: tuple[datetime, str] | None = None
    for event in history:
        at = _time(event.get("reviewed_at"))
        if at is not None and (best is None or (at, event["event_id"]) > best):
            best = (at, event["event_id"])
    return best if best is not None else (None, "")


def _markers(card_id: str) -> tuple[bytes, ...]:
    """A card's start markers as a note holds them: LaTeX, and Markdown."""
    return (b"\\ReviewCardMaskStart{" + card_id.encode() + b"}",
            b"thoughts:v1:start review:" + card_id.encode())


def _segment_files(source_anchor: object) -> list[str] | None:
    segments = source_anchor.get("segments") if isinstance(source_anchor, dict) else None
    if not isinstance(segments, list) or not segments:
        return None
    files = [segment.get("source_file") for segment in segments if isinstance(segment, dict)]
    if len(files) != len(segments) or not all(isinstance(path, str) and path for path in files):
        return None
    return files


class LibrarySources:
    """The Library's source files, read only when a card needs them and at most once per pass."""

    def __init__(self, session: Session, store: ObjectStore):
        self.session = session
        self.store = store
        self._rows: dict[str, SourceFile] | None = None
        self._texts: dict[str, bytes | None] = {}
        self._holding: dict[str, list[str]] = {}

    def rows(self) -> dict[str, SourceFile]:
        """Every source file the Library knows, deleted ones too, by path."""
        if self._rows is None:
            self._rows = {row.path: row for row in self.session.scalars(select(SourceFile))}
        return self._rows

    def _read(self, row: SourceFile) -> bytes | None:
        try:
            return self.store.path(row.object_sha256).read_bytes()
        except OSError:
            return None

    def text(self, path: str) -> bytes | None:
        """The current text of a source file; None when it is deleted, unknown or unreadable."""
        if path not in self._texts:
            row = self.rows().get(path)
            self._texts[path] = self._read(row) if row is not None and not row.deleted else None
        return self._texts[path]

    def holding(self, card_ids: set[str]) -> dict[str, list[str]] | None:
        """For each card, the current source files whose text holds one of its start markers.

        One pass over the Library's sources for all the cards asked at once; the texts are
        not kept. None when a source could not be read: then nobody can tell.
        """
        wanted = {card_id: _markers(card_id) for card_id in card_ids if card_id not in self._holding}
        if wanted:
            found: dict[str, list[str]] = {card_id: [] for card_id in wanted}
            for path, row in sorted(self.rows().items()):
                if row.deleted or PurePosixPath(path).suffix.lower() in _NEVER_MARKED:
                    continue
                raw = self._texts[path] if path in self._texts else self._read(row)
                if raw is None:
                    return None
                for card_id, needles in wanted.items():
                    if any(needle in raw for needle in needles):
                        found[card_id].append(path)
            self._holding.update(found)
        return {card_id: self._holding[card_id] for card_id in card_ids}

    def holding_in(self, card_id: str, paths: Iterable[str]) -> list[str]:
        """The files among ``paths`` whose current text holds one of the card's start markers."""
        needles = _markers(card_id)
        return sorted(path for path in set(paths)
                      if (text := self.text(path)) is not None and any(needle in text for needle in needles))


class PassageCheck:
    """The retire and restore checks of one publication pass."""

    def __init__(self, session: Session, store: ObjectStore, filename: str, target_pdf_sha256: str,
                 manifest: dict, event_payloads: list[dict]):
        self.session = session
        self.store = store
        self.filename = filename
        self.target_pdf_sha256 = target_pdf_sha256
        self.manifest = manifest
        self.events = event_payloads
        self.sources = LibrarySources(session, store)
        self._removed: list[tuple[str, list[str], list[dict]]] = []
        self._histories: dict[str, list[dict]] | None = None
        anchors = (manifest.get("review_card_anchors")
                   if manifest.get("review_card_anchors_schema_version") == 1 else None)
        pdf = manifest.get("pdf")
        # Only a build manifest of this very PDF that lists its anchors can say a card has none.
        self.complete = (isinstance(anchors, list) and isinstance(pdf, dict)
                         and pdf.get("pdf_sha256") == target_pdf_sha256)
        sources = manifest.get("sources")
        # The source files this build compiled (the manifest lists exactly those).
        self.compiled = {item["path"] for item in (sources if isinstance(sources, list) else [])
                         if isinstance(item, dict) and isinstance(item.get("path"), str)}
        self.anchor_files: dict[str, set[str]] = {}
        for anchor in anchors if isinstance(anchors, list) else []:
            if isinstance(anchor, dict) and isinstance(anchor.get("card_id"), str):
                files = self.anchor_files.setdefault(anchor["card_id"], set())
                if isinstance(anchor.get("source_file"), str):
                    files.add(anchor["source_file"])

    def _history(self, card_id: str) -> list[dict]:
        """The card's retire, restore and undo events."""
        if self._histories is None:
            self._histories = {}
            seen: set[str] = set()
            for event in self.events:
                if (isinstance(event, dict) and event.get("queue_action") in RETIRE_ACTIONS
                        and isinstance(event.get("event_id"), str) and event["event_id"] not in seen
                        and isinstance(event.get("card_id"), str)):
                    seen.add(event["event_id"])
                    self._histories.setdefault(event["card_id"], []).append(event)
        return self._histories.get(card_id, [])

    def _server_held_passage(self, card_id: str, source_anchor: dict) -> bool:
        """A segment names a version of its note the server stored, and that version marks the card."""
        from .client_review_sources import _verified_source_sequence

        rows = self.sources.rows()
        for segment in source_anchor["segments"]:
            digest = segment.get("source_sha256")
            row = rows.get(segment.get("source_file"))
            if row is None or not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
                continue
            if _verified_source_sequence(self.session, row, digest) is None:
                continue
            try:
                raw = self.store.path(digest).read_bytes()
            except OSError:
                continue
            if hashlib.sha256(raw).hexdigest() == digest and card_id.encode() in raw:
                return True
        return False

    def consider_removal(self, card_id: str, source_anchor: object, previous_payload: dict) -> None:
        """Note a card this publication could not place; ``retire_removed`` decides."""
        if not self.complete or card_id in self.anchor_files:
            return
        files = _segment_files(source_anchor)
        if files is None:
            return
        rows = self.sources.rows()
        if any(path not in rows for path in files):
            return  # Not a note of this Library: nothing says its passage was removed.
        history = self._history(card_id)
        reanchor = previous_payload.get("reanchor")
        placed = isinstance(reanchor, dict) and reanchor.get("state") == "succeeded"
        if not placed and (history or not self._server_held_passage(card_id, source_anchor)):
            return
        self._removed.append((card_id, sorted(set(files)), history))

    def retire_removed(self) -> set[str]:
        """Retire the noted cards whose id is in no current source file."""
        if not self._removed:
            return set()
        holding = self.sources.holding({card_id for card_id, _, _ in self._removed})
        if holding is None:
            return set()
        retired = set()
        for card_id, files, history in self._removed:
            held = set(holding[card_id])
            # Still marked only in its own note, whose files this build did not compile.
            not_compiled = bool(held) and bool(self.compiled) and held <= set(files) and not held & self.compiled
            if held and not not_compiled:
                continue
            latest_at, latest_id = _latest_action(history)
            kind = "passage-not-compiled" if not_compiled else "passage-removed"
            event_id = str(uuid.uuid5(
                NAMESPACE, f"{kind}\n{card_id}\n{self.target_pdf_sha256}\n{latest_id}"))
            removed = {"source_files": files, "pdf": self.filename}
            if not_compiled:
                removed["not_compiled"] = True
            if self._write({
                "schema_version": 3, "event_id": event_id, "card_id": card_id, "queue_action": RETIRE,
                "reviewed_at": _event_time(latest_at), "origin_id": DEVICE_ID, "reason": PASSAGE_REMOVED,
                "passage_removed": removed,
            }):
                retired.add(card_id)
        return retired

    def _written_by_thoughts(self, event_id: str) -> bool:
        return self.session.scalar(select(Operation.operation_id).where(
            Operation.entity_type == "review_event", Operation.entity_id == event_id,
            Operation.device_id == DEVICE_ID, Operation.outcome == "applied",
        ).limit(1)) is not None

    def restore_returned(self, entities: Iterable[Entity], retired: dict[str, RetiredCard]) -> set[str]:
        """Restore the automatically retired cards among ``entities`` whose passage is back.

        ``retired`` is the fold of ``self.events`` (review_retirement.retired_review_cards).
        """
        by_card = {entity.entity_id: entity for entity in entities}
        retired = {card_id: state for card_id, state in retired.items() if card_id in by_card}
        if not retired:
            return set()
        events = {event["event_id"]: event for event in reversed(self.events)
                  if isinstance(event, dict) and isinstance(event.get("event_id"), str)}
        compiled = self.compiled
        restored = set()
        for card_id, state in sorted(retired.items()):
            event = events.get(state.retire_event_id)
            if not is_automatic_retire(event):
                continue
            primary = by_card[card_id].payload.get("primary")
            own = _segment_files(primary.get("source_anchor") if isinstance(primary, dict) else None) or []
            # Retired because its note was not compiled: back only once a build compiles it.
            if (event.get("passage_removed") or {}).get("not_compiled") is True:
                own = []
            paths = compiled | set(own) | self.anchor_files.get(card_id, set())
            found = self.sources.holding_in(card_id, paths)
            if not found or not self._written_by_thoughts(state.retire_event_id):
                continue
            latest_at, _ = _latest_action(self._history(card_id))
            event_id = str(uuid.uuid5(NAMESPACE, f"passage-returned\n{card_id}\n{state.retire_event_id}"))
            if self._write({
                "schema_version": 3, "event_id": event_id, "card_id": card_id, "queue_action": RESTORE,
                "reviewed_at": _event_time(latest_at), "origin_id": DEVICE_ID, "reason": PASSAGE_RETURNED,
                "passage_returned": {"source_files": found, "pdf": self.filename},
            }):
                restored.add(card_id)
        return restored

    def _write(self, payload: dict) -> bool:
        """Append one review event as the system; an event already stored is never rewritten."""
        from .operations import apply_operation, latest_device_sequence
        from .schemas import OperationInput

        if self.session.get(Entity, ("review_event", "events", payload["event_id"])) is not None:
            return False
        if self.session.get(Device, DEVICE_ID) is None:
            self.session.add(Device(id=DEVICE_ID, name="Thoughts passage check",
                                    token_hash=internal_token_hash(), enabled=False))
            self.session.flush()
        result = apply_operation(self.session, DEVICE_ID, OperationInput(
            operation_id=payload["event_id"],
            device_sequence=latest_device_sequence(self.session, DEVICE_ID) + 1,
            entity_type="review_event", collection="events", entity_id=payload["event_id"],
            client_timestamp=payload["reviewed_at"], payload=payload,
        ), provenance=f"review-passage-check:{self.target_pdf_sha256}")
        if result.outcome == "applied":
            self.events.append(payload)
            self._histories = None
            return True
        return False

# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Reading overlays: an agent's reading guide laid over a Library PDF (protocol/reading-overlays.md).

An agent marks passages of a PDF as read (carefully), skim, skip or note, each with a comment, from
what the user knows. The record (entity ``reading_overlay``) syncs like document feedback; this
module is the agents' side:

    POST   /v1/reading-overlays                {"request_id", "filename" | "document_id", "title",
                                                "summary"?, "author", "marks", "replace_overlay_id"?}
    GET    /v1/reading-overlays?filename=|document_id=&include_deleted=false
    DELETE /v1/reading-overlays/{overlay_id}

A mark names its passage by a quote, by a range from one quote to another, or by an anchor
(optionally to a quote). The server finds it with POST /v1/pdf-locate's text search (pdf_locate:
the same matching rules and the same per-page text cache) and writes the anchor document feedback
records: the PDF's text, 32 characters before and after it, and one rectangle per line, normalized
to the page's crop box as displayed (top-left origin).

The records are written as operations of the server's own device ``thoughts-reading-overlays``, so
the calling device's operation numbers are untouched; ``origin_id`` names the calling device.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, object_session

from . import pdf_locate
from .models import Device, Entity, ObjectRecord, Publication, ReadingOverlayRequest
from .object_store import ObjectStore
from .operations import OperationConflict, apply_operation, latest_device_sequence
from .pdf_locate import _LINE, _SPACE, Haystack, Needle, PageText, PdfText, haystack, needle, plain
from .schemas import OperationInput
from .sources import source_transaction_lock

CAPABILITY = "reading_overlays_v1"
ENTITY_TYPE = "reading_overlay"
COLLECTION = "reading-overlays"
DEVICE_ID = "thoughts-reading-overlays"
MAX_BODY_BYTES = 1024 * 1024
# A record is one operation payload, which /v1/operations limits to 1 MiB (schemas.OperationInput).
MAX_RECORD_BYTES = 1024 * 1024
MAX_MARKS = 500
MAX_TITLE = 120
MAX_SUMMARY = 4000
MAX_COMMENT = 2000
MAX_LABEL = 80
MAX_CONVERSATION_ID = 128
MAX_NAME = 512
MAX_REGIONS = 400
MAX_EXACT = 20000
# A range ends at most this many pages after the page it starts on.
MAX_RANGE_PAGES = 20
CONTEXT = 32
LISTED_QUOTE = 300
KINDS = ("read", "skim", "skip", "note")
REQUEST_LIFETIME = timedelta(hours=24)
# How far below an anchor's point its line may begin (PDF points; destinations sit at or above it).
ANCHOR_TOLERANCE = 1.0
UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
AGENT_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
BODY_FIELDS = frozenset(
    {"request_id", "filename", "document_id", "title", "summary", "author", "marks", "replace_overlay_id"}
)
AUTHOR_FIELDS = frozenset({"agent", "label", "conversation_id", "conversation_url"})
MARK_FIELDS = frozenset({"kind", "comment", "quote", "page", "from_quote", "to_quote", "anchor", "note_id"})
# A mark may have its explanation as an agent note (origin.kind overlay_mark), which readers show in the mark's
# popup and open as a note (protocol/reading-overlays.md, "Mark notes").
MARK_NOTES_CAPABILITY = "reading_overlay_mark_notes_v1"
_INVISIBLE = {"Cc", "Cf"}


class OverlayError(Exception):
    """A refused request: status, code and detail (and more fields of the answer)."""

    def __init__(self, status: int, code: str, detail: str, **extra) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.extra = extra

    def response(self) -> JSONResponse:
        return JSONResponse(
            status_code=self.status,
            content={"code": self.code, "error_code": self.code, "detail": self.detail, **self.extra},
        )


def invalid(field_name: str, detail: str) -> OverlayError:
    return OverlayError(422, "invalid_reading_overlay", detail, field=field_name)


def utc_stamp(when: datetime) -> str:
    """RFC 3339 in UTC with milliseconds, as clients write their records."""
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond // 1000:03d}Z"


def canonical_sha256(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def open_url(document_id: str, overlay_id: str) -> str:
    return f"thoughts://open/document?document_id={document_id}&overlay={overlay_id}"


# --------------------------------------------------------------------------- the request


@dataclass(frozen=True)
class MarkRequest:
    index: int
    kind: str
    comment: str
    note_id: str | None = None
    quote: str | None = None
    page: int | None = None
    from_quote: str | None = None
    to_quote: str | None = None
    anchor: str | None = None


@dataclass(frozen=True)
class OverlayRequest:
    request_id: str
    filename: str | None
    document_id: str | None
    title: str
    summary: str
    author: dict
    marks: list[MarkRequest]
    replace_overlay_id: str | None


def _text(value: object, name: str, *, limit: int, one_line: bool = False, required: bool = True) -> str:
    if not isinstance(value, str):
        raise invalid(name, f"{name} must be a string")
    value = value.strip()
    if required and not value:
        raise invalid(name, f"{name} must not be empty")
    if len(value) > limit:
        raise invalid(name, f"{name} has {len(value)} characters; at most {limit} are allowed")
    if one_line and CONTROL.search(value):
        raise invalid(name, f"{name} must be one line without control characters")
    return value


def _quote(value: object, name: str) -> str:
    """A quote as pdf-locate takes it: whitespace runs are one space, 1 to 300 characters."""
    if not isinstance(value, str):
        raise invalid(name, f"{name} must be a string")
    value = " ".join(value.split())
    if not plain(value):
        raise invalid(name, f"{name} has no text to search for")
    if len(value) > pdf_locate.MAX_QUOTE_CHARACTERS:
        raise invalid(
            name,
            f"{name} has {len(value)} characters; at most {pdf_locate.MAX_QUOTE_CHARACTERS} are "
            "allowed (a short distinctive passage works best)",
        )
    return value


def _uuid(value: object, name: str) -> str:
    if not isinstance(value, str) or UUID_TEXT.fullmatch(value) is None:
        raise invalid(name, f"{name} must be a lowercase UUID")
    return value


def _mark(index: int, value: object) -> MarkRequest:
    where = f"marks[{index}]"
    if not isinstance(value, dict):
        raise invalid(where, f"{where} must be a JSON object")
    unknown = sorted(set(value) - MARK_FIELDS)
    if unknown:
        raise invalid(
            f"{where}.{unknown[0]}",
            f"{where} has an unknown field {unknown[0]!r} (a mark has kind, "
            "comment, note_id and quote, from_quote + to_quote or anchor, and page)",
        )
    given = {key: item for key, item in value.items() if item is not None}
    kind = given.get("kind")
    if kind not in KINDS:
        raise invalid(f"{where}.kind", f"{where}.kind must be one of {', '.join(KINDS)}")
    comment = given.get("comment", "")
    if not isinstance(comment, str):
        raise invalid(f"{where}.comment", f"{where}.comment must be a string")
    comment = comment.strip()
    if len(comment) > MAX_COMMENT:
        raise invalid(
            f"{where}.comment",
            f"{where}.comment has {len(comment)} characters; at most {MAX_COMMENT} are allowed",
        )
    if kind == "note" and not comment:
        raise invalid(f"{where}.comment", f"{where} is a note, which is its comment: give one")
    placements = [name for name in ("quote", "from_quote", "anchor") if name in given]
    if len(placements) != 1:
        raise invalid(
            where,
            f"{where} must give its passage in exactly one way: quote, from_quote with to_quote, "
            "or anchor (optionally with to_quote)",
        )
    placement = placements[0]
    if "to_quote" in given and placement == "quote":
        raise invalid(
            f"{where}.to_quote", f"{where}: to_quote goes with from_quote or anchor, not with quote"
        )
    if placement == "from_quote" and "to_quote" not in given:
        raise invalid(f"{where}.to_quote", f"{where}: from_quote needs to_quote, where the passage ends")
    page = given.get("page")
    if page is not None:
        if placement == "anchor":
            raise invalid(
                f"{where}.page", f"{where}: page goes with quote or from_quote; an anchor names its page"
            )
        if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= 1_000_000:
            raise invalid(f"{where}.page", f"{where}.page must be a page number of the PDF, 1-based")
    anchor = given.get("anchor")
    if anchor is not None:
        from .renderer_tools.doc_links import PDF_LINK_ANCHOR_PATTERN

        if (
            not isinstance(anchor, str)
            or len(anchor) > MAX_NAME
            or not PDF_LINK_ANCHOR_PATTERN.fullmatch(anchor)
        ):
            raise invalid(
                f"{where}.anchor",
                f"{where}.anchor must be a PdfLink anchor: document-start, page.N, a "
                "named destination such as equation.1 or section.3, or a doc-anchor "
                "name",
            )
    note_id = given.get("note_id")
    if note_id is not None and (not isinstance(note_id, str) or UUID_TEXT.fullmatch(note_id) is None):
        raise invalid(f"{where}.note_id", f"{where}.note_id must be the lowercase UUID of the mark's agent note")
    return MarkRequest(
        index=index,
        kind=kind,
        comment=comment,
        note_id=note_id,
        page=page,
        anchor=anchor,
        quote=_quote(given["quote"], f"{where}.quote") if "quote" in given else None,
        from_quote=_quote(given["from_quote"], f"{where}.from_quote") if "from_quote" in given else None,
        to_quote=_quote(given["to_quote"], f"{where}.to_quote") if "to_quote" in given else None,
    )


def parse_request(body: object) -> OverlayRequest:
    """The POST body, checked (protocol/reading-overlays.md 3.1); OverlayError 422 otherwise."""
    if not isinstance(body, dict):
        raise invalid("", "The request must be a JSON object")
    unknown = sorted(set(body) - BODY_FIELDS)
    if unknown:
        raise invalid(
            unknown[0],
            f"Unknown field {unknown[0]!r}; the request has request_id, filename or "
            "document_id, title, summary, author, marks and replace_overlay_id",
        )
    request_id = _uuid(body.get("request_id"), "request_id")
    filename, document_id = body.get("filename"), body.get("document_id")
    if (filename is None) == (document_id is None):
        raise invalid("filename", "Name the PDF with exactly one of filename and document_id")
    if filename is not None:
        filename = _text(filename, "filename", limit=MAX_NAME, one_line=True)
    if document_id is not None:
        document_id = _text(document_id, "document_id", limit=MAX_NAME, one_line=True)
    title = _text(body.get("title"), "title", limit=MAX_TITLE, one_line=True)
    summary = _text(body.get("summary", ""), "summary", limit=MAX_SUMMARY, required=False)
    author_value = body.get("author")
    if not isinstance(author_value, dict):
        raise invalid(
            "author", "author must be a JSON object with agent (and label, conversation_id, conversation_url)"
        )
    unknown = sorted(set(author_value) - AUTHOR_FIELDS)
    if unknown:
        raise invalid(f"author.{unknown[0]}", f"author has an unknown field {unknown[0]!r}")
    agent = author_value.get("agent")
    if not isinstance(agent, str) or AGENT_NAME.fullmatch(agent) is None:
        raise invalid(
            "author.agent",
            "author.agent must name the agent: claude, codex, … (lowercase letters, digits, '_' and '-')",
        )
    author: dict[str, str] = {
        "agent": agent,
        "label": _text(
            author_value.get("label") or "", "author.label", limit=MAX_LABEL, one_line=True, required=False
        ),
    }
    if author_value.get("conversation_id"):
        author["conversation_id"] = _text(
            author_value["conversation_id"],
            "author.conversation_id",
            limit=MAX_CONVERSATION_ID,
            one_line=True,
        )
    if author_value.get("conversation_url"):
        from .proposal_syntax import valid_conversation_url

        url = author_value["conversation_url"]
        if not isinstance(url, str) or not valid_conversation_url(url):
            raise invalid(
                "author.conversation_url",
                "author.conversation_url must be https://claude.ai/code/session_… or codex://threads/<uuid>",
            )
        author["conversation_url"] = url
    marks = body.get("marks")
    if not isinstance(marks, list) or not 1 <= len(marks) <= MAX_MARKS:
        raise invalid("marks", f"marks must be a list of 1 to {MAX_MARKS} marks")
    replace = body.get("replace_overlay_id")
    if replace is not None:
        replace = _uuid(replace, "replace_overlay_id")
    return OverlayRequest(
        request_id,
        filename,
        document_id,
        title,
        summary,
        author,
        [_mark(index, mark) for index, mark in enumerate(marks)],
        replace,
    )


# --------------------------------------------------------------------------- placement


@dataclass
class Segment:
    """The matched characters ``start:end`` of one page's haystack."""

    page: int  # 0-based
    hay: Haystack
    start: int
    end: int
    visual: bool = False  # the haystack is the page's lines from the top, not its stream order

    def glyphs(self) -> list[int]:
        return list(dict.fromkeys(self.hay.owners[self.start : self.end]))


class NotPlaced(Exception):
    def __init__(self, field_name: str, code: str, detail: str, closest: dict | None = None) -> None:
        super().__init__(detail)
        self.field = field_name
        self.code = code
        self.detail = detail
        self.closest = closest

    def entry(self, index: int) -> dict:
        entry = {"index": index, "field": self.field, "code": self.code, "detail": self.detail}
        if self.closest is not None:
            entry["closest"] = self.closest
        return entry


@dataclass
class Placed:
    mark: dict
    order: tuple


# ----------------------------------------------------------------- lines and their rectangles


def _page_box(page: PageText, glyph: int) -> list[float]:
    """A glyph's box in the page's own space (PDF points from its crop box's bottom left, unrotated), where
    the lines of text of a turned page still run left to right."""
    _text, u0, v0, u1, v1, _space = page.glyphs[glyph]
    corners = [page.to_page(u, v) for u, v in ((u0, v0), (u1, v1))]
    xs, ys = sorted(c[0] for c in corners), sorted(c[1] for c in corners)
    return [xs[0], ys[0], xs[1], ys[1]]


def _union(box: list[float], other: list[float]) -> None:
    box[:] = [min(box[0], other[0]), min(box[1], other[1]), max(box[2], other[2]), max(box[3], other[3])]


def _one_line(first: list[float], second: list[float]) -> bool:
    """Whether two pieces of text are on one line: they overlap vertically by a quarter of the smaller
    height and are at most a line height apart horizontally (sub- and superscripts, inline and display
    math, a line the content stream draws in pieces; never two lines of a paragraph, nor the same height
    in two columns)."""
    low = min(first[3] - first[1], second[3] - second[1])
    high = max(first[3] - first[1], second[3] - second[1])
    overlap = min(first[3], second[3]) - max(first[1], second[1])
    gap = max(first[0], second[0]) - min(first[2], second[2])
    return low > 0 and overlap >= 0.25 * low and gap <= high


def _lines(page: PageText, hay: Haystack, glyphs: list[int]) -> list[tuple[list[int], list[float]]]:
    """``glyphs`` (in the haystack's order) line by line, each line with its box in page space, in the
    order of their first glyphs. The haystack's new-line flags cut the glyphs into pieces; pieces that are
    on one line (_one_line) are one line."""
    pieces: list[tuple[list[int], list[float]]] = []
    for glyph in glyphs:
        box = _page_box(page, glyph)
        if pieces and not hay.flags.get(glyph, 0) & _LINE:
            pieces[-1][0].append(glyph)
            _union(pieces[-1][1], box)
        else:
            pieces.append(([glyph], box))
    parent = list(range(len(pieces)))

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for i in range(len(pieces)):
        for j in range(i + 1, len(pieces)):
            if _one_line(pieces[i][1], pieces[j][1]):
                a, b = root(i), root(j)
                if a != b:
                    parent[max(a, b)] = min(a, b)
    lines: dict[int, tuple[list[int], list[float]]] = {}
    for index, (members, box) in enumerate(pieces):
        top = root(index)
        if top in lines:
            lines[top][0].extend(members)
            _union(lines[top][1], box)
        else:
            lines[top] = (list(members), list(box))
    return [lines[key] for key in sorted(lines)]


def _displayed(page: PageText, x: float, y: float) -> tuple[float, float]:
    """A point of the page's own space as a fraction of its crop box as displayed (its /Rotate applied),
    from the top left."""
    cx0, cy0, cx1, cy1 = page.cropbox
    x, y = x / (cx1 - cx0), y / (cy1 - cy0)
    if page.rotate == 90:
        return y, x
    if page.rotate == 180:
        return 1 - x, y
    if page.rotate == 270:
        return 1 - y, 1 - x
    return x, 1 - y


def normalized(page: PageText, box: list[float]) -> list[float]:
    """A page-space box as [left, top, right, bottom] of the page's crop box as displayed, top-left
    origin, 0..1, 4 decimals."""
    cx0, cy0, cx1, cy1 = page.cropbox
    if cx1 - cx0 <= 0 or cy1 - cy0 <= 0:
        return [0.0, 0.0, 0.0, 0.0]
    points = [_displayed(page, x, y) for x, y in ((box[0], box[1]), (box[2], box[3]))]
    clamp = lambda value: min(1.0, max(0.0, value))  # noqa: E731
    left, right = clamp(min(p[0] for p in points)), clamp(max(p[0] for p in points))
    top, bottom = clamp(min(p[1] for p in points)), clamp(max(p[1] for p in points))
    left, top = round(left, 4), round(top, 4)
    return [left, top, max(left, round(right, 4)), max(top, round(bottom, 4))]


# A line at a page's foot or head, apart from the text, is page furniture (a page number, a running
# head): a passage that runs on across the page break leaves it out, and a match may run across it.
FURNITURE_BAND = 0.08
FURNITURE_GAP = 1.5


def _without_furniture(rects: list[list[float]], head: bool, foot: bool) -> tuple[int, int]:
    """The lines ``first:last`` of a page's part of a passage that are not page furniture: at the foot
    when the passage runs on onto the next page, at the head when it comes from the previous one."""
    first, last = 0, len(rects)
    while foot and last - first > 1:
        rect, above = rects[last - 1], rects[last - 2]
        if rect[1] >= 1 - FURNITURE_BAND and rect[1] - above[3] > FURNITURE_GAP * (rect[3] - rect[1]):
            last -= 1
        else:
            break
    while head and last - first > 1:
        rect, below = rects[first], rects[first + 1]
        if rect[3] <= FURNITURE_BAND and below[1] - rect[3] > FURNITURE_GAP * (rect[3] - rect[1]):
            first += 1
        else:
            break
    return first, last


def _shown(text: str) -> str:
    text = unicodedata.normalize("NFKC", pdf_locate._CID.sub("�", text))
    return "".join(ch for ch in text if unicodedata.category(ch) not in _INVISIBLE)


def page_text(page: PageText, hay: Haystack) -> tuple[str, dict[int, tuple[int, int]]]:
    """The page's text in the haystack's order, spaces as the PDF has them (a gap or a new line is one
    space), and where each glyph is in it."""
    pieces: list[str] = []
    spans: dict[int, tuple[int, int]] = {}
    length = 0
    for position, glyph in enumerate(dict.fromkeys(hay.owners)):
        shown = _shown(page.glyphs[glyph][0])
        if position and hay.flags.get(glyph, 0) & _SPACE:
            pieces.append(" ")
            length += 1
        spans[glyph] = (length, length + len(shown))
        pieces.append(shown)
        length += len(shown)
    return "".join(pieces), spans


# ----------------------------------------------------------------- the search


class Reader:
    """A PDF's text for one request: pdf_locate's cache, and its time limit for reading new pages,
    shared by every mark of the request (one new page at least, so each request gets further)."""

    def __init__(self, text: PdfText, where: str, seconds: float) -> None:
        self.text = text
        self.where = where
        self.deadline = time.monotonic() + seconds
        self.seconds = seconds
        self.read: list[int] = []
        self._hays: dict[tuple[int, bool], Haystack] = {}
        self._bodies: dict[tuple[int, bool], tuple[int, int]] = {}

    def may_read(self, index: int) -> bool:
        if self.text.is_cached(index):
            return True
        if self.read and time.monotonic() > self.deadline:
            return False
        self.read.append(index)
        return True

    def stop_note(self) -> str:
        return (
            f"; the search reads no new page after {self.seconds:g} s, and the pages read are kept, so "
            "sending "
            "the mark again (with a new request_id) searches further"
        )

    def hay(self, index: int, visual: bool = False) -> Haystack:
        """The page's haystack (pdf_locate.haystack), in stream order or its lines from the top; kept."""
        key = (index, visual)
        if key not in self._hays:
            page = self.text.page(index)
            self._hays[key] = haystack(page, pdf_locate._visual_order(page.glyphs) if visual else None)
        return self._hays[key]

    def body(self, index: int, hay: Haystack, visual: bool) -> tuple[int, int]:
        """The part of the page's haystack text between its page furniture (a running head, a page number)."""
        key = (index, visual)
        if key not in self._bodies:
            page = self.text.page(index)
            lines = _lines(page, hay, list(dict.fromkeys(hay.owners)))
            first, last = _without_furniture([normalized(page, box) for _members, box in lines], True, True)
            kept = {glyph for members, _box in lines[first:last] for glyph in members}
            positions = [position for position, owner in enumerate(hay.owners) if owner in kept]
            self._bodies[key] = (min(positions), max(positions) + 1) if positions else (0, len(hay.text))
        return self._bodies[key]


def _match_on(reader: Reader, index: int, wanted: Needle) -> list[Segment] | None:
    """pdf_locate._match_on with the matched characters: in stream order (running on onto the next
    page, across its page furniture), else in the page's lines from the top."""
    text = reader.text
    if not text.page(index).glyphs:
        return None
    hay = reader.hay(index)
    match = wanted.pattern.search(hay.text)
    if match is not None:
        return [Segment(index, hay, match.start(), match.end())]
    if index + 1 < text.page_count and reader.may_read(index + 1) and text.page(index + 1).glyphs:
        follow = reader.hay(index + 1)
        end = reader.body(index, hay, False)[1]
        start = reader.body(index + 1, follow, False)[0]
        reach = 2 * wanted.characters
        found = wanted.pattern.search(
            hay.text[:end] + follow.text[start : start + reach], max(0, end - reach)
        )
        if found is not None and found.start() < end < found.end():
            return [
                Segment(index, hay, found.start(), end),
                Segment(index + 1, follow, start, start + found.end() - end),
            ]
    visual = reader.hay(index, visual=True)
    match = wanted.pattern.search(visual.text)
    if match is not None:
        return [Segment(index, visual, match.start(), match.end(), visual=True)]
    return None


def _pages(searched: list[int], count: int) -> str:
    if not searched:
        return "no page"
    span = f"page {searched[0] + 1}" if len(searched) == 1 else f"pages {searched[0] + 1}–{searched[-1] + 1}"
    return f"{span} of {count}"


def _not_found(
    reader: Reader, field_name: str, quote: str, searched: list[int], stopped: bool, lead: str, note: str = ""
) -> NotPlaced:
    text = reader.text
    if searched and not any(text.page(index).glyphs for index in searched):
        return NotPlaced(
            field_name,
            "scanned_page",
            f"{lead} ({_pages(searched, text.page_count)} searched): these pages have no text layer "
            "(a scanned PDF cannot be searched; mark it by an anchor of a page with text, or not at all)",
        )
    detail = (
        f"{lead} ({_pages(searched, text.page_count)} searched{note}"
        + (reader.stop_note() if stopped else "")
        + ")"
    )
    closest = pdf_locate._closest(text, searched, quote) if searched else None
    if closest is not None:
        closest = {**closest, "page": closest["page"] + 1}
        detail += (
            f'. Closest text: "{closest["text"]}" on page {closest["page"]}, where the quote\'s first '
            f"{closest['matched_characters']} of {closest['quote_characters']} characters (whitespace left "
            "out) match"
        )
    elif searched:
        detail += ". No text there begins like the quote"
    return NotPlaced(field_name, "not_found", detail + ".", closest)


def _find(reader: Reader, start: int, quote: str, field_name: str) -> list[Segment]:
    """The first occurrence of ``quote`` from page ``start`` (0-based) on, as pdf-locate finds it."""
    wanted = needle(quote)
    searched: list[int] = []
    stopped = False
    for index in range(start, reader.text.page_count):
        if not reader.may_read(index):
            stopped = True
            break
        searched.append(index)
        found = _match_on(reader, index, wanted)
        if found is not None:
            return found
    raise _not_found(
        reader, field_name, quote, searched, stopped, f"{field_name} was not found in {reader.where}"
    )


@dataclass
class _Part:
    """One page of the text a passage's end is searched in."""

    page: int
    hay: Haystack
    start: int  # where the page's text begins: the passage's start, or after the page's head
    end: int  # where it ends when another page follows: before the page's foot
    offset: int = 0  # where it begins in the joined text


def _joined(parts: list[_Part]) -> str:
    pieces, offset = [], 0
    for position, part in enumerate(parts):
        piece = part.hay.text[part.start : part.end if position + 1 < len(parts) else len(part.hay.text)]
        part.offset = offset
        pieces.append(piece)
        offset += len(piece)
    return "".join(pieces)


def _segments(parts: list[_Part], end: int) -> list[Segment]:
    """The joined text's ``0:end`` as segments of its pages."""
    segments = []
    for position, part in enumerate(parts):
        stop = part.end if position + 1 < len(parts) else len(part.hay.text)
        if end <= part.offset:
            break
        segments.append(Segment(part.page, part.hay, part.start, min(stop, part.start + end - part.offset)))
    return [segment for segment in segments if segment.end > segment.start]


def _find_end(reader: Reader, first: Segment, minimum_end: int, quote: str, field_name: str) -> list[Segment]:
    """From ``first.start`` on ``first``'s page: through the end of the first ``quote`` match that ends at or
    after ``minimum_end`` (a position of the joined text, which begins at ``first.start``), searched on that
    page and at most MAX_RANGE_PAGES pages after it, in stream order, then in the pages' lines from the
    top. The pages are joined without their furniture where one runs on onto the next."""
    text = reader.text
    wanted = needle(quote)
    last = min(text.page_count - 1, first.page + MAX_RANGE_PAGES)
    reach = 2 * wanted.characters
    searched = [first.page]
    stopped = False
    for visual in (False, True):
        parts = [
            _Part(first.page, first.hay, first.start, reader.body(first.page, first.hay, first.visual)[1])
        ]
        following = first.page + 1
        while True:
            joined = _joined(parts)
            match = wanted.pattern.search(joined)
            while match is not None and match.end() < minimum_end:
                match = wanted.pattern.search(joined, match.start() + 1)
            more = following <= last
            if match is not None and (match.start() < len(joined) - reach or not more):
                return _segments(parts, match.end())
            if not more:
                break
            if not reader.may_read(following):
                stopped = True
                break
            hay = reader.hay(following, visual)
            start, end = reader.body(following, hay, visual)
            parts.append(_Part(following, hay, start, end))
            if following not in searched:
                searched.append(following)
            following += 1
        if stopped:
            break
    raise _not_found(
        reader,
        field_name,
        quote,
        sorted(searched),
        stopped,
        f"{field_name} was not found after the passage's start on page {first.page + 1} of {reader.where}",
        f"; a passage ends at most {MAX_RANGE_PAGES} pages after the page it starts on",
    )


def _anchor_line(reader: Reader, anchor: str) -> Segment:
    """The anchor's line: the highest line on the anchor's page whose middle is below the anchor's point
    and which ends right of it (in a two-column page, the anchor's column)."""
    try:
        index, x, y = pdf_locate._anchor_place(reader.text.pdf, anchor, reader.where)
    except pdf_locate.LocateError as error:
        raise NotPlaced("anchor", "not_found", error.detail) from None
    except Exception as error:  # noqa: BLE001 - one unreadable anchor table fails this mark, not the request
        raise NotPlaced(
            "anchor",
            "not_found",
            f"The anchors of {reader.where} cannot be read: {type(error).__name__}: {error}",
        ) from None
    reader.may_read(index)
    page = reader.text.page(index)
    if not page.glyphs:
        raise NotPlaced(
            "anchor",
            "scanned_page",
            f"{anchor} is on page {index + 1} of {reader.where}, which has "
            "no text layer (a scanned page cannot be marked)",
        )
    hay = reader.hay(index)
    across, down = _displayed(page, x, y)
    cx0, cy0, cx1, cy1 = page.cropbox
    tolerance = ANCHOR_TOLERANCE / ((cx1 - cx0) if page.rotate in (90, 270) else (cy1 - cy0))
    best: tuple[float, list[int]] | None = None
    for members, box in _lines(page, hay, list(dict.fromkeys(hay.owners))):
        left, top, right, bottom = normalized(page, box)
        middle = (top + bottom) / 2
        if middle >= down - tolerance and right > across and (best is None or middle < best[0]):
            best = (middle, members)
    if best is None:
        raise NotPlaced(
            "anchor",
            "not_found",
            f"{anchor} is on page {index + 1} of {reader.where}, but no line of text follows it there",
        )
    members = set(best[1])
    positions = [position for position, owner in enumerate(hay.owners) if owner in members]
    return Segment(index, hay, min(positions), max(positions) + 1)


# ----------------------------------------------------------------- the marks


def _anchor_of(reader: Reader, document_id: str, pdf_sha256: str, segments: list[Segment]) -> dict:
    """The mark's anchor (document feedback's, RCF 3) for the matched segments."""
    text = reader.text
    regions: list[dict] = []
    pieces: list[str] = []
    prefix = suffix = ""
    for position, segment in enumerate(segments):
        page = text.page(segment.page)
        glyphs = segment.glyphs()
        if not glyphs:
            continue
        lines = _lines(page, segment.hay, glyphs)
        rects = [normalized(page, box) for _members, box in lines]
        first, last = _without_furniture(rects, head=position > 0, foot=position + 1 < len(segments))
        kept = {glyph for members, _box in lines[first:last] for glyph in members}
        regions.extend({"page": segment.page + 1, "rect": rect} for rect in rects[first:last])
        shown, spans = page_text(page, segment.hay)
        run: list[int] = []
        for glyph in [*glyphs, None]:
            if glyph is not None and glyph in kept:
                run.append(glyph)
                continue
            if run:
                pieces.append(shown[spans[run[0]][0] : spans[run[-1]][1]])
                run = []
        if position == 0:
            start = spans[glyphs[0]][0]
            prefix = shown[max(0, start - CONTEXT) : start]
        end = spans[glyphs[-1]][1]
        suffix = shown[end : end + CONTEXT]
    exact = " ".join(piece for piece in pieces if piece)
    return {
        "version": 1,
        "quote": {"exact": exact, "prefix": prefix, "suffix": suffix},
        "pdf": {"document_id": document_id, "pdf_sha256": pdf_sha256, "regions": regions},
    }


def _check_size(anchor: dict, field_name: str) -> None:
    lines, characters = len(anchor["pdf"]["regions"]), len(anchor["quote"]["exact"])
    if lines > MAX_REGIONS or characters > MAX_EXACT:
        raise NotPlaced(
            field_name,
            "range_too_long",
            f"The passage has {lines} lines and {characters} characters; a mark covers at most "
            f"{MAX_REGIONS} lines and {MAX_EXACT} characters. Split it into several marks.",
        )


def _start_page(reader: Reader, mark: MarkRequest, field_name: str) -> int:
    if mark.page is None:
        return 0
    if mark.page > reader.text.page_count:
        raise NotPlaced(
            field_name,
            "not_found",
            f"page {mark.page} is past the end of {reader.where}, which has {reader.text.page_count} page(s)",
        )
    return mark.page - 1


def place_mark(reader: Reader, mark: MarkRequest, document_id: str, pdf_sha256: str) -> Placed:
    """One mark of the request placed on the PDF, or NotPlaced."""
    if mark.quote is not None:
        segments = _find(reader, _start_page(reader, mark, "quote"), mark.quote, "quote")
        field_name = "quote"
    elif mark.from_quote is not None:
        start = _find(reader, _start_page(reader, mark, "from_quote"), mark.from_quote, "from_quote")
        first = start[0]
        # The end of from_quote in the joined text, which begins at its start (it may run on across the page
        # break, whose furniture the joined text leaves out as _match_on does).
        minimum_end = (
            first.end - first.start
            if len(start) == 1
            else (first.end - first.start) + (start[-1].end - start[-1].start)
        )
        segments = _find_end(reader, first, minimum_end, mark.to_quote, "to_quote")
        field_name = "to_quote"
    else:
        line = _anchor_line(reader, mark.anchor)
        segments = [line] if mark.to_quote is None else _find_end(reader, line, 0, mark.to_quote, "to_quote")
        field_name = "anchor" if mark.to_quote is None else "to_quote"
    anchor = _anchor_of(reader, document_id, pdf_sha256, segments)
    if not anchor["pdf"]["regions"] or not anchor["quote"]["exact"].strip():
        raise NotPlaced(field_name, "not_found", "The passage has no visible text to mark")
    _check_size(anchor, field_name)
    first = segments[0]
    order = (first.page, first.hay.owners[first.start], mark.index)
    record = {"mark_id": f"m{mark.index + 1}", "kind": mark.kind, "comment": mark.comment, "anchor": anchor}
    if mark.note_id:
        record["note_id"] = mark.note_id
    return Placed(record, order)


def place_marks(
    pdf: Path,
    sha256: str,
    cache_dir: Path,
    marks: list[MarkRequest],
    document_id: str,
    *,
    where: str,
    search_seconds: float = pdf_locate.SEARCH_SECONDS,
) -> tuple[list[dict], list[dict]]:
    """Every mark placed on one PDF version: (marks in reading order, not_placed entries)."""
    with PdfText(pdf, sha256, cache_dir) as text:
        if text.page_count == 0:
            raise OverlayError(422, "pdf_unreadable", f"{where} has no pages")
        reader = Reader(text, where, search_seconds)
        placed: list[Placed] = []
        not_placed: list[dict] = []
        for mark in marks:
            try:
                placed.append(place_mark(reader, mark, document_id, sha256))
            except NotPlaced as missing:
                not_placed.append(missing.entry(mark.index))
    placed.sort(key=lambda item: item.order)
    return [item.mark for item in placed], not_placed


# --------------------------------------------------------------------------- records


def _publication(session: Session, filename: str | None, document_id: str | None) -> Publication | None:
    """The Library's current PDF of that filename (.pdf optional) or document id, in any Project."""
    if filename is not None:
        publication = session.get(Publication, filename)
        if publication is None and not filename.lower().endswith(".pdf"):
            publication = session.get(Publication, filename + ".pdf")
        return publication
    return session.scalars(
        select(Publication).where(Publication.document_id == document_id).order_by(Publication.filename)
    ).first()


def overlay_document_id(payload: object) -> str | None:
    document = payload.get("document") if isinstance(payload, dict) else None
    identifier = document.get("document_id") if isinstance(document, dict) else None
    return identifier if isinstance(identifier, str) else None


def _overlays_of(session: Session, document_id: str) -> list[Entity]:
    rows = session.scalars(
        select(Entity).where(Entity.entity_type == ENTITY_TYPE, Entity.collection == COLLECTION)
    )
    return [row for row in rows if overlay_document_id(row.payload) == document_id]


def _ensure_device(session: Session) -> None:
    if session.get(Device, DEVICE_ID) is None:
        session.add(
            Device(
                id=DEVICE_ID,
                name="Reading overlays",
                token_hash=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
                enabled=False,
            )
        )
        session.flush()


def _write(session: Session, record: dict, provenance: str, base_revision: int | None, stamp: str) -> None:
    """The record as an operation of the server's device (the caller commits)."""
    _ensure_device(session)
    operation = OperationInput(
        operation_id=str(uuid.uuid4()),
        device_sequence=latest_device_sequence(session, DEVICE_ID) + 1,
        entity_type=ENTITY_TYPE,
        entity_id=record["overlay_id"],
        collection=COLLECTION,
        base_revision=base_revision,
        client_timestamp=stamp,
        payload=record,
    )
    result = apply_operation(session, DEVICE_ID, operation, provenance=provenance)
    if result.outcome != "applied":
        raise OverlayError(409, "overlay_changed", "The overlay changed meanwhile; send the request again")


def _listed_mark(mark: dict) -> dict:
    anchor = mark.get("anchor") if isinstance(mark.get("anchor"), dict) else {}
    regions = (anchor.get("pdf") or {}).get("regions") or []
    quote = str((anchor.get("quote") or {}).get("exact") or "")
    if len(quote) > LISTED_QUOTE:
        quote = quote[: LISTED_QUOTE - 1] + "…"
    return {
        "mark_id": mark.get("mark_id"),
        "kind": mark.get("kind"),
        "comment": mark.get("comment", ""),
        **({"note_id": mark["note_id"]} if isinstance(mark.get("note_id"), str) else {}),
        "page": regions[0].get("page") if regions and isinstance(regions[0], dict) else None,
        "quote": quote,
    }


def listed_overlay(row: Entity, current_pdf_sha256: str | None) -> dict:
    payload = row.payload
    document = payload.get("document") or {}
    return {
        "overlay_id": row.entity_id,
        "title": payload.get("title"),
        "summary": payload.get("summary", ""),
        "author": payload.get("author"),
        "document": document,
        "snapshot": "current"
        if current_pdf_sha256 and document.get("pdf_sha256") == current_pdf_sha256
        else "earlier",
        "revision": row.revision,
        "created_at": payload.get("created_at"),
        "updated_at": payload.get("updated_at"),
        "deleted": row.deleted,
        "open_url": open_url(str(document.get("document_id")), row.entity_id),
        "marks": [_listed_mark(mark) for mark in payload.get("marks") or [] if isinstance(mark, dict)],
    }


# --------------------------------------------------------------------------- the service


@dataclass
class ReadingOverlayService:
    database: Any
    object_store: ObjectStore
    cache_dir: Path
    search_seconds: float = pdf_locate.SEARCH_SECONDS
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))

    def _replayed(self, session: Session, request: OverlayRequest, digest: str) -> dict | None:
        row = session.get(ReadingOverlayRequest, request.request_id, populate_existing=True)
        if row is None:
            return None
        created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=UTC)
        if created < self.now() - REQUEST_LIFETIME:
            session.delete(row)
            session.flush()
            return None
        if row.request_sha256 != digest:
            raise OverlayError(
                409,
                "request_id_reused",
                "This request_id was already used with another body; use a new request_id for a new overlay",
            )
        return {**row.answer, "replayed": True}

    def create(self, device_id: str, body: object) -> tuple[int, dict]:
        """POST /v1/reading-overlays: (status, answer)."""
        request = parse_request(body)
        digest = canonical_sha256(body)
        with self.database.session_factory() as session:
            if (answer := self._replayed(session, request, digest)) is not None:
                session.commit()
                return 200, answer
            session.commit()
            publication = _publication(session, request.filename, request.document_id)
            if publication is None:
                raise OverlayError(
                    404,
                    "not_found",
                    f"The Library has no PDF {request.filename or request.document_id!r} "
                    "(name it by its Library filename or document id)",
                )
            filename, document_id = publication.filename, publication.document_id
            digest_pdf = publication.object_sha256.casefold()
            if UUID_TEXT.fullmatch(document_id or "") is None:
                raise invalid("filename", f"{filename} has no permanent document id yet")
            if request.replace_overlay_id is not None:
                self._replaceable(session, request.replace_overlay_id, document_id)
            record = session.get(ObjectRecord, digest_pdf)
            path = self.object_store.path(digest_pdf)
            if record is None or not path.is_file():
                raise OverlayError(404, "not_found", f"The server no longer stores the PDF of {filename}")
        with path.open("rb") as stream:
            if b"%PDF-" not in stream.read(1024):
                raise OverlayError(422, "not_a_pdf", f"{filename} is not a PDF")
        try:
            marks, not_placed = place_marks(
                path,
                digest_pdf,
                self.cache_dir,
                request.marks,
                document_id,
                where=filename,
                search_seconds=self.search_seconds,
            )
        except OverlayError:
            raise
        except Exception as error:  # noqa: BLE001 - an unreadable PDF is the agent's answer, not a 500.
            raise OverlayError(
                422, "pdf_unreadable", f"The PDF cannot be read: {type(error).__name__}: {error}"
            ) from None
        if not marks:
            raise OverlayError(
                422,
                "no_marks_placed",
                f"None of the {len(request.marks)} mark(s) was found in "
                f"{filename}; nothing was written. Fix the quotes (see "
                "not_placed) and send again.",
                not_placed=not_placed,
            )
        return self._store(
            device_id,
            request,
            digest,
            marks,
            not_placed,
            {"document_id": document_id, "pdf_sha256": digest_pdf, "filename": filename},
        )

    def _replaceable(self, session: Session, overlay_id: str, document_id: str) -> Entity:
        entity = session.get(Entity, (ENTITY_TYPE, COLLECTION, overlay_id), populate_existing=True)
        if entity is None:
            raise OverlayError(404, "not_found", f"There is no reading overlay {overlay_id} to replace")
        if overlay_document_id(entity.payload) != document_id:
            raise OverlayError(
                422,
                "overlay_document_mismatch",
                f"Reading overlay {overlay_id} is on another document; replace an overlay of this PDF",
            )
        if entity.deleted:
            raise OverlayError(
                410,
                "overlay_deleted",
                f"Reading overlay {overlay_id} was deleted (by the user or an "
                "agent); add a new overlay instead",
            )
        return entity

    def _store(
        self,
        device_id: str,
        request: OverlayRequest,
        digest: str,
        marks: list[dict],
        not_placed: list[dict],
        document: dict,
    ) -> tuple[int, dict]:
        with (
            self.database.session_factory() as session,
            source_transaction_lock(session, f"reading-overlay-request:{request.request_id}"),
            source_transaction_lock(session, f"{DEVICE_ID}:sequence"),
        ):
            if (answer := self._replayed(session, request, digest)) is not None:
                session.commit()
                return 200, answer
            stamp = utc_stamp(self.now())
            base_revision = None
            if request.replace_overlay_id is not None:
                entity = self._replaceable(session, request.replace_overlay_id, document["document_id"])
                previous = entity.payload
                overlay_id, revision, base_revision = (
                    entity.entity_id,
                    entity.revision + 1,
                    entity.revision,
                )
                created = {key: previous[key] for key in ("author", "created_at", "created_origin_id")}
                provenance = f"reading-overlay-replace:{request.request_id}"
            else:
                overlay_id, revision = str(uuid.uuid4()), 1
                created = {"author": request.author, "created_at": stamp, "created_origin_id": device_id}
                provenance = f"reading-overlay-add:{request.request_id}"
            record = {
                "schema_version": 1,
                "overlay_id": overlay_id,
                "title": request.title,
                "summary": request.summary,
                "document": document,
                "author": created["author"],
                "marks": marks,
                "revision": revision,
                "created_at": created["created_at"],
                "updated_at": stamp,
                "created_origin_id": created["created_origin_id"],
                "origin_id": device_id,
                "deleted": False,
            }
            size = len(json.dumps(record, ensure_ascii=False).encode("utf-8"))
            if size > MAX_RECORD_BYTES:
                raise OverlayError(
                    422,
                    "overlay_too_large",
                    f"The placed overlay would take {size} bytes; a record is at most "
                    f"{MAX_RECORD_BYTES} bytes (1 MiB). Mark fewer or shorter passages, or split "
                    "the guide into two overlays.",
                )
            answer = {
                "overlay": record,
                "placed": len(marks),
                "not_placed": not_placed,
                "open_url": open_url(document["document_id"], overlay_id),
                "replayed": False,
            }
            try:
                _write(session, record, provenance, base_revision, stamp)
            except (OperationConflict, ValidationError, ValueError) as error:
                session.rollback()
                raise OverlayError(
                    409, "overlay_changed", f"The overlay could not be written: {error}"
                ) from None
            session.add(
                ReadingOverlayRequest(
                    request_id=request.request_id,
                    device_id=device_id,
                    request_sha256=digest,
                    overlay_id=overlay_id,
                    answer=answer,
                    created_at=self.now(),
                )
            )
            session.execute(
                delete(ReadingOverlayRequest).where(
                    ReadingOverlayRequest.created_at < self.now() - REQUEST_LIFETIME
                )
            )
            session.commit()
        return 201, answer

    def listing(self, filename: str | None, document_id: str | None, include_deleted: bool) -> dict:
        """GET /v1/reading-overlays."""
        if (filename is None) == (document_id is None):
            raise invalid("filename", "Name the PDF with exactly one of filename and document_id")
        with self.database.session_factory() as session:
            publication = _publication(session, filename, document_id)
            if publication is None and filename is not None:
                raise OverlayError(404, "not_found", f"The Library has no PDF {filename!r}")
            identifier = publication.document_id if publication is not None else document_id
            rows = _overlays_of(session, identifier)
            if publication is None and not rows:
                raise OverlayError(
                    404,
                    "not_found",
                    f"The Library has no PDF and no reading overlay of document {document_id!r}",
                )
            current = publication.object_sha256.casefold() if publication is not None else None
            rows = [row for row in rows if include_deleted or not row.deleted]
            rows.sort(key=lambda row: (str(row.payload.get("created_at") or ""), row.entity_id), reverse=True)
            return {
                "document_id": identifier,
                "filename": publication.filename if publication else None,
                "pdf_sha256": current,
                "overlays": [listed_overlay(row, current) for row in rows],
            }

    def remove(self, device_id: str, overlay_id: str) -> dict:
        """DELETE /v1/reading-overlays/{overlay_id}: the tombstone."""
        if UUID_TEXT.fullmatch(overlay_id) is None:
            raise OverlayError(404, "not_found", f"There is no reading overlay {overlay_id!r}")
        with (
            self.database.session_factory() as session,
            source_transaction_lock(session, f"reading-overlay:{overlay_id}"),
            source_transaction_lock(session, f"{DEVICE_ID}:sequence"),
        ):
            entity = session.get(Entity, (ENTITY_TYPE, COLLECTION, overlay_id), populate_existing=True)
            if entity is None:
                raise OverlayError(404, "not_found", f"There is no reading overlay {overlay_id}")
            if entity.deleted:
                return {"overlay": entity.payload, "already_deleted": True}
            stamp = utc_stamp(self.now())
            record = {
                **entity.payload,
                "revision": entity.revision + 1,
                "updated_at": stamp,
                "origin_id": device_id,
                "deleted": True,
                "deleted_at": stamp,
            }
            try:
                _write(session, record, "reading-overlay-delete", entity.revision, stamp)
            except (OperationConflict, ValidationError, ValueError) as error:
                session.rollback()
                raise OverlayError(
                    409, "overlay_changed", f"The overlay could not be deleted: {error}"
                ) from None
            session.commit()
            return {"overlay": record, "already_deleted": False}


# --------------------------------------------------------------------------- routes


CREATE_BODY = {
    "required": True,
    "content": {
        "application/json": {
            "schema": {
                "type": "object",
                "required": ["request_id", "title", "author", "marks"],
                "properties": {
                    "request_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Makes the call idempotent for 24 h (reading-overlays.md 3.1).",
                    },
                    "filename": {
                        "type": "string",
                        "maxLength": MAX_NAME,
                        "description": "The PDF's Library filename (.pdf optional). Exactly one of filename "
                        "and "
                        "document_id.",
                    },
                    "document_id": {"type": "string", "maxLength": MAX_NAME},
                    "title": {"type": "string", "minLength": 1, "maxLength": MAX_TITLE},
                    "summary": {"type": "string", "maxLength": MAX_SUMMARY},
                    "author": {
                        "type": "object",
                        "required": ["agent"],
                        "additionalProperties": False,
                        "properties": {
                            "agent": {"type": "string", "pattern": AGENT_NAME.pattern},
                            "label": {"type": "string", "maxLength": MAX_LABEL},
                            "conversation_id": {"type": "string", "maxLength": MAX_CONVERSATION_ID},
                            "conversation_url": {"type": "string"},
                        },
                    },
                    "marks": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_MARKS,
                        "items": {
                            "type": "object",
                            "required": ["kind"],
                            "additionalProperties": False,
                            "description": "A passage, as quote (+ page), from_quote + to_quote (+ page) or "
                            "anchor (+ to_quote).",
                            "properties": {
                                "kind": {"type": "string", "enum": list(KINDS)},
                                "comment": {"type": "string", "maxLength": MAX_COMMENT},
                                "quote": {"type": "string", "maxLength": pdf_locate.MAX_QUOTE_CHARACTERS},
                                "page": {"type": "integer", "minimum": 1},
                                "from_quote": {
                                    "type": "string",
                                    "maxLength": pdf_locate.MAX_QUOTE_CHARACTERS,
                                },
                                "to_quote": {"type": "string", "maxLength": pdf_locate.MAX_QUOTE_CHARACTERS},
                                "anchor": {"type": "string"},
                                "note_id": {"type": "string", "format": "uuid",
                                            "description": "The mark's agent note (origin.kind overlay_mark)."},
                            },
                        },
                    },
                    "replace_overlay_id": {"anyOf": [{"type": "string", "format": "uuid"}, {"type": "null"}]},
                },
                "additionalProperties": False,
            }
        }
    },
}


async def _read_body(request: Request) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise OverlayError(
                413,
                "request_too_large",
                f"The request is larger than {MAX_BODY_BYTES} bytes (1 MiB); send fewer or shorter marks",
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _release(device: Any) -> None:
    """Return the authentication session's connection before the (possibly long) placement."""
    session = object_session(device)
    if session is not None:
        await asyncio.to_thread(session.close)


def register_reading_overlay_routes(
    app: FastAPI, database: Any, object_store: ObjectStore, cache_dir: Path, current_device: Callable
) -> ReadingOverlayService:
    """Add the /v1/reading-overlays routes; ``app.state.reading_overlays`` is the service."""
    service = ReadingOverlayService(database, object_store, cache_dir)
    app.state.reading_overlays = service

    async def handle(_request: Request, error: OverlayError) -> JSONResponse:
        return error.response()

    app.add_exception_handler(OverlayError, handle)

    @app.post(
        "/v1/reading-overlays",
        status_code=201,
        openapi_extra={"requestBody": CREATE_BODY},
        description="Lay an agent's reading guide over a Library PDF: marks (read, skim, skip, note) with "
        "comments, "
        "each placed by a quote, a from_quote/to_quote range or an anchor (protocol/reading-overlays.md "
        "3.1). Idempotent by request_id for 24 h. Capability reading_overlays_v1.",
        responses={
            201: {
                "description": "{overlay: the reading_overlay record, placed: N, not_placed: [{index, field, "
                "code (not_found, range_too_long, scanned_page), detail, closest?}], "
                "open_url, replayed: false}"
            },
            200: {"description": "The same request_id and body again: the first answer, replayed: true"},
            404: {"description": "not_found: no such PDF, or no overlay replace_overlay_id names"},
            409: {"description": "request_id_reused"},
            410: {"description": "overlay_deleted"},
            413: {"description": "request_too_large: the body is larger than 1 MiB"},
            422: {
                "description": "invalid_reading_overlay (field), no_marks_placed (not_placed), "
                "overlay_document_mismatch, overlay_too_large, not_a_pdf, pdf_unreadable"
            },
        },
    )
    async def add_reading_overlay(request: Request, device=Depends(current_device)) -> JSONResponse:  # noqa: B008
        device_id = device.id
        await _release(device)
        raw = await _read_body(request)
        try:
            body = json.loads(raw)
        except ValueError:
            raise invalid("", "The request must be a JSON object") from None
        status, answer = await asyncio.to_thread(service.create, device_id, body)
        return JSONResponse(status_code=status, content=answer, headers={"Cache-Control": "no-cache"})

    @app.get(
        "/v1/reading-overlays",
        description="The reading overlays of a document, newest first, with snapshot current or earlier and "
        "each "
        "mark's page and quote (protocol/reading-overlays.md 3.2). Capability reading_overlays_v1.",
        responses={
            200: {
                "description": "{document_id, filename, pdf_sha256 (the current PDF, or null), overlays: "
                "[{overlay_id, title, summary, author, document, snapshot, revision, "
                "created_at, updated_at, deleted, open_url, marks: [{mark_id, kind, comment, "
                "page, quote}]}]}"
            },
            404: {"description": "not_found"},
            422: {"description": "invalid_reading_overlay"},
        },
    )
    def list_reading_overlays(
        filename: str | None = Query(default=None, max_length=MAX_NAME),
        document_id: str | None = Query(default=None, max_length=MAX_NAME),
        include_deleted: bool = Query(default=False),
        _device=Depends(current_device),  # noqa: B008
    ) -> JSONResponse:
        return JSONResponse(
            service.listing(filename, document_id, include_deleted), headers={"Cache-Control": "no-cache"}
        )

    @app.delete(
        "/v1/reading-overlays/{overlay_id}",
        description="Delete a reading overlay: a tombstone (revision + 1, deleted: true); on a deleted one "
        "nothing is "
        "written (already_deleted: true). Capability reading_overlays_v1.",
        responses={
            200: {"description": "{overlay: the record (the tombstone), already_deleted}"},
            404: {"description": "not_found"},
        },
    )
    def remove_reading_overlay(overlay_id: str, device=Depends(current_device)) -> JSONResponse:  # noqa: B008
        return JSONResponse(service.remove(device.id, overlay_id))

    return service

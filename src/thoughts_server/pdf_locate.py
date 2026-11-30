# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""A place in a Library PDF, found by a quote of its text or by an anchor: POST /v1/pdf-locate.

protocol/agent-notes.md, "Links to a place in a PDF". An agent note links a passage of a PDF
(``<file>.pdf#quote=<text>``, ``<file>.pdf#<anchor>``) and its sender asks the server where that
passage is, so the reader opens the PDF there instead of at the top of a page, which is useless
for a web article saved as one tall page.

A quote is searched in the PDF's own text layer, glyph by glyph with each glyph's box (pdfminer,
which pdfplumber brings along): from the start page on, the first occurrence wins. Whitespace is
ignored (PDFs often have no space characters at all, only gaps), and so is a hyphen at the end of
a line ("distil-" / "lation" matches "distillation", "on-" / "policy" matches "on-policy"); case is
kept. Typographic quotes and dashes match their plain forms, and ligatures (``ﬁ``) their letters
(NFKC). A page's text is read in the order of its content stream, which follows the reading order
in what TeX, browsers and word processors write; when a page does not have the quote in that
order, its lines from top to bottom are tried as well.

A page's glyphs depend only on the PDF's bytes, so each page is read once per PDF version
(SHA-256) and kept under ``<state_root>/pdf-text/<sha256>/``. A search stops reading new pages
after SEARCH_SECONDS; pages read so far are kept, so asking again goes further.

Coordinates in answers are PDF points of the page, origin at the bottom left of its crop box,
in the page's own (unrotated) space as GoToR destinations use it.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .agent_notes import LINK_TARGETS_CAPABILITY as CAPABILITY  # noqa: F401 - the capability of this module

# Changes whenever what a cached page holds changes, so pages are read again.
TEXT_VERSION = 1
MAX_QUOTE_CHARACTERS = 300
MAX_FILENAME_CHARACTERS = 512
# A search reads no new page after this many seconds (a long book read for the first time).
SEARCH_SECONDS = 20.0
# Shortest beginning of a quote worth reporting as the closest text found.
CLOSEST_MINIMUM = 4

# Glyph flags (per reading order).
_SPACE = 1      # whitespace or a gap comes before the glyph
_LINE = 2       # the glyph starts a new line
_HYPHEN_MARK = "\x00"   # a hyphen at the end of a line: matched by "-" or by nothing
_PAGE_SEPARATOR = "\x01"
_HYPHENS = frozenset({"-", "‐", "‑"})
_SOFT_HYPHEN = "­"
_CID = re.compile(r"\(cid:[0-9]+\)")
_PLAIN = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'", "´": "'",
    "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"',
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "―": "-", "−": "-",
})


class LocateError(Exception):
    """A request POST /v1/pdf-locate answers with an error: status, code and detail."""

    def __init__(self, status: int, code: str, detail: str, **extra) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.extra = extra

    def body(self) -> dict:
        return {"code": self.code, "error_code": self.code, "detail": self.detail, **self.extra}


def plain(text: str) -> str:
    """Text as the search compares it: NFKC, plain quotes and dashes, no whitespace or invisible marks."""
    text = unicodedata.normalize("NFKC", _CID.sub("�", text)).translate(_PLAIN)
    return "".join(ch for ch in text if not ch.isspace() and unicodedata.category(ch) not in {"Cc", "Cf"})


@dataclass(frozen=True)
class Request:
    filename: str | None
    document_id: str | None
    quote: str | None
    page: int | None  # 1-based, as printed; where a quote's search starts
    anchor: str | None


def parse_request(value: object) -> Request:
    """The request's fields, checked; LocateError 422 invalid_pdf_locate_request otherwise."""
    def refused(detail: str) -> LocateError:
        return LocateError(422, "invalid_pdf_locate_request", detail)

    if not isinstance(value, dict):
        raise refused("The request must be a JSON object")
    filename, document_id = value.get("filename"), value.get("document_id")
    if (filename is None) == (document_id is None):
        raise refused("Name the PDF with exactly one of filename and document_id")
    for name, given in (("filename", filename), ("document_id", document_id)):
        if given is not None and (not isinstance(given, str) or not given.strip()
                                  or len(given) > MAX_FILENAME_CHARACTERS):
            raise refused(f"{name} must be a non-empty string of at most {MAX_FILENAME_CHARACTERS} "
                          "characters")
    quote, page, anchor = value.get("quote"), value.get("page"), value.get("anchor")
    if quote is not None:
        if not isinstance(quote, str):
            raise refused("quote must be a string")
        quote = " ".join(quote.split())
        if not plain(quote):
            raise refused("quote has no text to search for")
        if len(quote) > MAX_QUOTE_CHARACTERS:
            raise refused(f"quote has {len(quote)} characters; at most {MAX_QUOTE_CHARACTERS} are allowed "
                          "(a short distinctive passage works best)")
    if page is not None and (isinstance(page, bool) or not isinstance(page, int)
                             or not 1 <= page <= 1_000_000):
        raise refused("page must be a page number of the PDF, 1-based as printed")
    if anchor is not None:
        from .renderer_tools.doc_links import PDF_LINK_ANCHOR_PATTERN
        if not isinstance(anchor, str) or not PDF_LINK_ANCHOR_PATTERN.fullmatch(anchor):
            raise refused("anchor must be a PdfLink anchor: document-start, page.N, a named destination or a "
                          "doc-anchor name (letters, digits, '.', ':', '*', '_' and '-')")
    if quote is None and anchor is None and page is None:
        raise refused("Give quote, anchor or page: what to find in the PDF")
    return Request(filename.strip() if filename else None, document_id.strip() if document_id else None,
                   quote, page, anchor)


# --------------------------------------------------------------------------- page text


@dataclass
class PageText:
    """One page's glyphs in content-stream order: text and box in pdfminer's device space (as displayed,
    origin bottom left of the media box), with the transform back to the page's own space."""
    glyphs: list  # [text, x0, y0, x1, y1, space_before (0/1)]
    rotate: int
    mediabox: tuple[float, float, float, float]
    cropbox: tuple[float, float, float, float]

    def to_page(self, u: float, v: float) -> tuple[float, float]:
        """A device-space point in PDF points of the page, origin at the bottom left of its crop box."""
        x0, y0, x1, y1 = self.mediabox
        if self.rotate == 90:
            x, y = x1 - v, u + y0
        elif self.rotate == 180:
            x, y = x1 - u, y1 - v
        elif self.rotate == 270:
            x, y = v + x0, y1 - u
        else:
            x, y = u + x0, v + y0
        return x - self.cropbox[0], y - self.cropbox[1]

    def place(self, indices: list[int]) -> tuple[tuple[float, float], list[float]]:
        """The displayed top left of the glyphs' union and the union, both in page space."""
        boxes = [self.glyphs[i][1:5] for i in indices]
        left, bottom = min(box[0] for box in boxes), min(box[1] for box in boxes)
        right, top = max(box[2] for box in boxes), max(box[3] for box in boxes)
        corners = [self.to_page(u, v) for u, v in ((left, bottom), (right, top))]
        xs, ys = sorted(c[0] for c in corners), sorted(c[1] for c in corners)
        return self.to_page(left, top), [xs[0], ys[0], xs[1], ys[1]]

    def as_json(self) -> dict:
        return {"text_version": TEXT_VERSION, "rotate": self.rotate, "mediabox": list(self.mediabox),
                "cropbox": list(self.cropbox), "glyphs": self.glyphs}

    @classmethod
    def from_json(cls, value: dict) -> PageText:
        return cls(value["glyphs"], int(value["rotate"]), tuple(value["mediabox"]), tuple(value["cropbox"]))


def _box(value) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = (float(v) for v in value)
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


def _read_page(interpreter, device, page) -> PageText:
    from pdfminer.layout import LTChar, LTContainer

    interpreter.process_page(page)
    layout = device.get_result()
    glyphs: list = []
    space = 0

    def walk(container) -> None:
        nonlocal space
        for item in container:
            if isinstance(item, LTChar):
                text = item.get_text()
                if not text or text.isspace():
                    space = 1
                    continue
                glyphs.append([text, *(round(float(v), 2) for v in item.bbox), space])
                space = 0
            elif isinstance(item, LTContainer):
                walk(item)
    walk(layout)
    rotate = int(page.rotate or 0) % 360
    mediabox = _box(page.mediabox)
    cropbox = _box(page.cropbox) if page.cropbox else mediabox
    return PageText(glyphs, rotate, mediabox, cropbox)


class PdfText:
    """The text of one PDF version page by page, read on demand and kept in cache_dir/<sha256>/."""

    def __init__(self, pdf: Path, sha256: str, cache_dir: Path) -> None:
        self.pdf = pdf
        self.sha256 = sha256
        self.dir = cache_dir / sha256
        self._pages: dict[int, PageText] = {}
        self._reader = None
        self._stream = None
        self._count: int | None = None

    def __enter__(self) -> PdfText:
        return self

    def __exit__(self, *_exc) -> None:
        if self._stream is not None:
            self._stream.close()

    def _write(self, name: str, value: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        data = gzip.compress(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 3)
        with tempfile.NamedTemporaryFile("wb", dir=self.dir, prefix=f".{name}.", suffix=".tmp",
                                         delete=False) as temporary:
            try:
                temporary.write(data)
            except BaseException:
                os.unlink(temporary.name)
                raise
        os.replace(temporary.name, self.dir / name)

    def _cached(self, name: str) -> dict | None:
        try:
            value = json.loads(gzip.decompress((self.dir / name).read_bytes()))
        except (OSError, ValueError, EOFError):
            return None
        return value if isinstance(value, dict) and value.get("text_version") == TEXT_VERSION else None

    @property
    def page_count(self) -> int:
        """The PDF's pages, as read_document and page.N number them (pypdf)."""
        if self._count is None:
            meta = self._cached("meta.json.gz")
            if meta is not None and meta.get("pdf_sha256") == self.sha256:
                self._count = int(meta["page_count"])
            else:
                from pypdf import PdfReader
                self._count = len(PdfReader(str(self.pdf)).pages)
                self._write("meta.json.gz", {"text_version": TEXT_VERSION, "pdf_sha256": self.sha256,
                                             "page_count": self._count})
        return self._count

    def is_cached(self, index: int) -> bool:
        return index in self._pages or (self.dir / f"{index}.json.gz").is_file()

    def page(self, index: int) -> PageText:
        """Page ``index`` (0-based); a page pdfminer cannot read has no glyphs."""
        if index in self._pages:
            return self._pages[index]
        cached = self._cached(f"{index}.json.gz")
        if cached is not None:
            text = PageText.from_json(cached)
        else:
            text = self._extract(index)
            self._write(f"{index}.json.gz", text.as_json())
        self._pages[index] = text
        return text

    def _extract(self, index: int) -> PageText:
        if self._reader is None:
            from pdfminer.converter import PDFPageAggregator
            from pdfminer.pdfdocument import PDFDocument
            from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
            from pdfminer.pdfpage import PDFPage
            from pdfminer.pdfparser import PDFParser

            self._stream = self.pdf.open("rb")
            document = PDFDocument(PDFParser(self._stream))
            manager = PDFResourceManager(caching=True)
            device = PDFPageAggregator(manager, laparams=None)
            self._reader = (list(PDFPage.create_pages(document)), PDFPageInterpreter(manager, device), device)
        pages, interpreter, device = self._reader
        if index >= len(pages):
            return PageText([], 0, (0.0, 0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0))
        try:
            return _read_page(interpreter, device, pages[index])
        except Exception:  # noqa: BLE001 - one unreadable page has no text; the others are searched.
            return PageText([], 0, (0.0, 0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0))


# --------------------------------------------------------------------------- search


def _flags(glyphs: list, order: list[int]) -> list[int]:
    """Space and new-line flags of the glyphs in this reading order, from their boxes (device space)."""
    flags = []
    previous = None
    for index in order:
        _text, x0, y0, x1, y1, space = glyphs[index]
        flag = _SPACE if space else 0
        if previous is None:
            flag |= _LINE
        else:
            _t, px0, py0, px1, py1, _s = previous
            height = max(min(y1 - y0, py1 - py0), 1.0)
            if abs((y0 + y1) / 2 - (py0 + py1) / 2) > 0.6 * height or x1 < px0 - height:
                flag |= _LINE | _SPACE
            elif x0 - px1 > 0.15 * height:
                flag |= _SPACE
        flags.append(flag)
        previous = glyphs[index]
    return flags


def _visual_order(glyphs: list) -> list[int]:
    """The glyphs line by line from the top, each line left to right (device space)."""
    order = sorted(range(len(glyphs)), key=lambda i: (-(glyphs[i][2] + glyphs[i][4]) / 2, glyphs[i][1]))
    lines: list[list[int]] = []
    middle = height = 0.0
    for index in order:
        _text, x0, y0, x1, y1, _space = glyphs[index]
        center = (y0 + y1) / 2
        if lines and abs(center - middle) <= 0.5 * max(min(height, y1 - y0), 1.0):
            lines[-1].append(index)
        else:
            lines.append([index])
            middle, height = center, y1 - y0
    return [index for line in lines for index in sorted(line, key=lambda i: glyphs[i][1])]


@dataclass
class Haystack:
    """A page's text as the search compares it, and the glyph of each character."""
    text: str
    owners: list[int]  # glyph index (in PageText.glyphs) of each character
    flags: dict[int, int]  # glyph index -> its flags in this order


def haystack(page: PageText, order: list[int] | None = None) -> Haystack:
    glyphs = page.glyphs
    order = list(range(len(glyphs))) if order is None else order
    flags = _flags(glyphs, order)
    pieces: list[str] = []
    owners: list[int] = []
    for position, index in enumerate(order):
        raw = glyphs[index][0]
        line_end = position + 1 == len(order) or bool(flags[position + 1] & _LINE)
        if raw in _HYPHENS or raw == _SOFT_HYPHEN:
            if line_end:
                pieces.append(_HYPHEN_MARK)
                owners.append(index)
            elif raw != _SOFT_HYPHEN:
                pieces.append("-")
                owners.append(index)
            continue
        for character in plain(raw):
            pieces.append(character)
            owners.append(index)
    return Haystack("".join(pieces), owners, dict(zip(order, flags, strict=True)))


def pattern(text: str) -> re.Pattern:
    """A quote's search pattern: its characters (whitespace removed), each line-end hyphen optional."""
    parts = [r"[-\x00]" if character == "-" else re.escape(character) for character in plain(text)]
    return re.compile(r"\x00?".join(parts))


def display(page: PageText, hay: Haystack, first: int, last: int | None = None, limit: int = 400) -> str:
    """The PDF's text from glyph ``first`` to glyph ``last`` (or ``limit`` characters), with its spaces."""
    order = list(dict.fromkeys(hay.owners))  # the glyphs in the haystack's order
    try:
        start = order.index(first)
    except ValueError:
        return ""
    pieces: list[str] = []
    length = 0
    for index in order[start:]:
        text = unicodedata.normalize("NFKC", page.glyphs[index][0])
        if pieces and hay.flags.get(index, 0) & _SPACE:
            pieces.append(" ")
        pieces.append(text)
        length += len(text)
        if index == last or (last is None and length >= limit):
            break
    shown = "".join(pieces)
    return shown if len(shown) <= limit else shown[: limit - 1] + "…"


@dataclass
class Found:
    page: int
    x: float
    y: float
    rect: list[float] | None
    text: str = ""


@dataclass(frozen=True)
class Needle:
    pattern: re.Pattern
    characters: int  # of the quote, whitespace left out


def needle(quote: str) -> Needle:
    return Needle(pattern(quote), len(plain(quote)))


def _match_on(text: PdfText, index: int, wanted: Needle, may_read=lambda _index: True) -> Found | None:
    """The first match that starts on page ``index``: in stream order (running on onto the next page,
    when ``may_read`` it), else in the page's lines from the top."""
    page = text.page(index)
    if not page.glyphs:
        return None
    hay = haystack(page)
    owners = [(index, owner) for owner in hay.owners]
    match = wanted.pattern.search(hay.text)
    if match is None and index + 1 < text.page_count and may_read(index + 1):
        following = text.page(index + 1)
        if following.glyphs:
            follow = haystack(following)
            # At most one line-end hyphen between two characters of the quote.
            reach = 2 * wanted.characters
            found = wanted.pattern.search(hay.text + follow.text[:reach], max(0, len(hay.text) - reach))
            if found is not None and found.start() < len(hay.text):
                match = found
                owners += [(index + 1, owner) for owner in follow.owners[:reach]]
    if match is None:
        hay = haystack(page, _visual_order(page.glyphs))
        match = wanted.pattern.search(hay.text)
        if match is None:
            return None
        owners = [(index, owner) for owner in hay.owners]
    indices = sorted({owner for where, owner in owners[match.start():match.end()] if where == index})
    (x, y), rect = page.place(indices)
    last_page, last = owners[match.end() - 1]
    passage = display(page, hay, owners[match.start()][1], last if last_page == index else None,
                      limit=MAX_QUOTE_CHARACTERS + 100)
    return Found(index, x, y, rect, passage)


def _closest(text: PdfText, pages: list[int], quote: str) -> dict | None:
    """The longest beginning of the quote that the searched pages have, with the PDF's text there."""
    characters = plain(quote)
    hays = {index: haystack(text.page(index)) for index in pages}
    joined = _PAGE_SEPARATOR.join(hays[index].text for index in pages)
    starts, offset = [], 0
    for index in pages:
        starts.append(offset)
        offset += len(hays[index].text) + 1

    def first(length: int) -> re.Match | None:
        return pattern(characters[:length]).search(joined)

    low, high, best = CLOSEST_MINIMUM, len(characters) - 1, None
    while low <= high:
        middle = (low + high) // 2
        found = first(middle)
        if found is None:
            high = middle - 1
        else:
            best, low = (middle, found), middle + 1
    if best is None:
        return None
    length, match = best
    position = max(k for k, start in enumerate(starts) if start <= match.start())
    index = pages[position]
    hay = hays[index]
    glyph = hay.owners[match.start() - starts[position]]
    return {"page": index, "matched_characters": length, "quote_characters": len(characters),
            "text": display(text.page(index), hay, glyph, limit=len(quote) + 40)}


def _anchor_place(pdf: Path, anchor: str, where: str) -> tuple[int, float, float]:
    """(page, x, y) of an anchor (doc_links.resolve_pdf_anchor), x and y from the crop box's bottom left."""
    from pypdf import PdfReader

    from .renderer_tools import doc_links

    try:
        page, left, top = doc_links.resolve_pdf_anchor(doc_links.pdf_anchor_index_of(pdf), anchor, where)
    except ValueError as error:
        raise LocateError(404, "not_found", str(error)) from None
    box = PdfReader(str(pdf)).pages[page].cropbox
    return page, left - float(box.left), top - float(box.bottom)


def _rounded(value: float) -> float:
    return round(value + 0.0, 2)


def locate(pdf: Path, sha256: str, cache_dir: Path, request: Request, *, where: str,
           search_seconds: float = SEARCH_SECONDS) -> dict:
    """The answer of POST /v1/pdf-locate for one PDF version; LocateError for a place it does not have.

    A quote is searched from ``page`` (1-based), else from the anchor's page, else from the first
    page. Without a quote, the anchor's place, or the top left of ``page``."""
    with PdfText(pdf, sha256, cache_dir) as text:
        count = text.page_count
        if count == 0:
            raise LocateError(404, "not_found", f"{where} has no pages")
        if request.page is not None and request.page > count:
            raise LocateError(404, "not_found",
                              f"page {request.page} is past the end of {where}, which has {count} page(s)")
        found: Found | None = None
        start = 0
        if request.anchor is not None:
            page, x, y = _anchor_place(pdf, request.anchor, where)
            found, start = Found(page, x, y, None), page
        if request.page is not None:
            start = request.page - 1
            if found is None:
                _width, height = _crop_size(pdf, start)
                found = Found(start, 0.0, height, None)
        if request.quote is not None:
            found = _search(text, start, request.quote, where, search_seconds)
        answer = {"page": found.page, "x": _rounded(found.x), "y": _rounded(found.y),
                  "rect": [_rounded(v) for v in found.rect] if found.rect else None, "page_count": count}
        if found.text:
            answer["text"] = found.text
        return answer


def _search(text: PdfText, start: int, quote: str, where: str, search_seconds: float) -> Found:
    wanted = needle(quote)
    deadline = time.monotonic() + search_seconds
    read: list[int] = []

    def may_read(index: int) -> bool:
        """Whether page ``index`` may be searched: kept from before, or read now within the time limit
        (one new page at least, so that every request gets further than the one before)."""
        if text.is_cached(index):
            return True
        if read and time.monotonic() > deadline:
            return False
        read.append(index)
        return True

    searched: list[int] = []
    stopped = False
    for index in range(start, text.page_count):
        if not may_read(index):
            stopped = True
            break
        searched.append(index)
        found = _match_on(text, index, wanted, may_read)
        if found is not None:
            return found
    pages = f"page {searched[0] + 1}" if len(searched) == 1 else f"pages {searched[0] + 1}–{searched[-1] + 1}"
    detail = f"The quote was not found in {where} ({pages} of {text.page_count} searched"
    detail += (f"; the search reads no new page after {search_seconds:g} s, and the pages read are kept, "
               "so asking again searches further)" if stopped else ")")
    extra = {}
    if not any(text.page(index).glyphs for index in searched):
        detail += ": these pages have no text layer (a scanned PDF cannot be searched; link its page instead)"
    elif (closest := _closest(text, searched, quote)) is not None:
        detail += (f". Closest text: \"{closest['text']}\" on page {closest['page'] + 1}, where the "
                   f"quote's first {closest['matched_characters']} of {closest['quote_characters']} "
                   "characters (whitespace left out) match")
        extra["closest"] = closest
    else:
        detail += ". No text there begins like the quote"
    raise LocateError(404, "not_found", detail + ".", **extra)


def _crop_size(pdf: Path, page: int) -> tuple[float, float]:
    from pypdf import PdfReader

    box = PdfReader(str(pdf)).pages[page].cropbox
    return float(box.width), float(box.height)

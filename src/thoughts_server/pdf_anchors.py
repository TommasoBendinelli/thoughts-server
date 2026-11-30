# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""The anchors a \\PdfLink can name in one Library PDF: GET /v1/pdf-anchors (protocol/pdf-links.md).

A link's anchor is ``document-start``, ``page.N``, the name of a hand-made
``doc-anchor:`` annotation, or one of the PDF's own named destinations
(doc_links.resolve_pdf_anchor, which the build uses). LaTeX papers made with
hyperref, most arXiv papers among them, name every numbered equation, figure,
table, section and citation: ``equation.1``, ``figure.caption.3``,
``table.caption.2``, ``subsection.2.1``, ``appendix.A``, ``cite.doe2020``.
This module lists them with the page each one opens and a short label of the
text there ("(1) ..." for an equation, the caption's start for a figure or a
table, the heading for a section), so an agent can pick the anchor that says
"Eq. (1)" without opening the PDF.

The listing depends only on the PDF's bytes, so it is computed once per PDF
version (SHA-256) and kept as a small JSON file.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path

from pypdf import PdfReader

from .renderer_tools import doc_links

CAPABILITY = "pdf_link_named_destinations_v1"
SCHEMA_VERSION = 1
# Changes whenever the listing's content or labels change, so cached listings are made again.
LISTING_VERSION = 1
GROUPS = ("doc_anchors", "equations", "figures", "tables", "sections", "appendices", "other", "citations")
LABEL_CHARACTERS = 60
# Label extraction stops after this many seconds (a long book); the rest of the listing is complete.
LABEL_SECONDS = 15.0
SECTION_COUNTERS = {"part", "chapter", "section", "subsection", "subsubsection", "paragraph", "subparagraph"}
CAPTION = re.compile(r"^\s*(?:Figure|Fig\.|FIGURE|Table|Tab\.|TABLE)\s*[A-Z]?[0-9]+")
# An equation number at the end of its line: (1), (2.3), (4b), (A.1).
EQUATION_NUMBER = re.compile(
    r"\(\s*([0-9]+(?:\.[0-9]+)*[a-z]?|[A-Z]\.?[0-9]+(?:\.[0-9]+)*[a-z]?)\s*\)[\s.,;]*$")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def anchor_group(name: str) -> str:
    """The group of a named destination, by the names hyperref gives (``pages`` for page.N)."""
    head, _, rest = name.partition(".")
    counter = head.rstrip("*")
    if counter in {"equation", "AMS"}:
        return "equations"
    if counter in {"figure", "subfigure"}:
        return "figures"
    if counter in {"table", "subtable"}:
        return "tables"
    if counter == "appendix":
        return "appendices"
    if counter in SECTION_COUNTERS:
        # After \appendix, sections number A, B, …: subsection.A.1 is in an appendix.
        first = rest.partition(".")[0]
        return "appendices" if first.isalpha() and first.isupper() else "sections"
    if counter == "cite":
        return "citations"
    if counter == "page":
        return "pages"
    return "other"


def _text_lines(page) -> list[tuple[float, str]]:
    """The page's text as (baseline y, text) lines, top first (PDF points, origin bottom left)."""
    lines: list[list] = []  # [y, [pieces]]
    last: list = []

    def visit(text, cm, tm, _font, _size):
        if not text or not text.strip():
            return
        x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
        y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
        if x == 0 and y == 0 and last:
            # pypdf hands text it joined to the line before over with the next text object's
            # matrix, which is still the identity: it continues that line.
            last[0][1].append(text)
            return
        for line in lines:
            # Sub- and superscripts sit within a couple of points of their line.
            if abs(line[0] - y) <= 2.5:
                line[1].append(text)
                last[:] = [line]
                return
        lines.append([y, [text]])
        last[:] = [lines[-1]]
    page.extract_text(visitor_text=visit)
    result = []
    for y, pieces in lines:
        text = re.sub(r"\s+", " ", CONTROL.sub(" ", "".join(pieces))).strip()
        if text:
            result.append((y, text))
    result.sort(key=lambda line: -line[0])
    return result


def _short(text: str, limit: int = LABEL_CHARACTERS) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _below(lines: list[tuple[float, str]], top: float, depth: float) -> list[tuple[float, str]]:
    """Lines from just above ``top`` down to ``depth`` points below it."""
    return [line for line in lines if top - depth <= line[0] <= top + 4.0]


def _heading_number(name: str) -> str | None:
    """The number a numbered heading prints: 2.1 for subsection.2.1, C for appendix.C; None for section*.N."""
    head, _, number = name.partition(".")
    if head.endswith("*") or not number:
        return None
    return number


def _continued(lines: list[tuple[float, str]], index: int) -> str:
    """Line ``index`` and, when it runs on (no full stop, the next line one line below), the next one."""
    y, text = lines[index]
    if index + 1 < len(lines) and not text.endswith(".") and y - lines[index + 1][0] <= 14.0:
        return f"{text} {lines[index + 1][1]}"
    return text


def label(group: str, lines: list[tuple[float, str]], top: float, name: str = "") -> str:
    """A short label of the text at a destination: "(1) …" for an equation, a caption's start, a heading."""
    if group == "equations":
        window = _below(lines, top, 40.0)
        for y, text in window:
            number = EQUATION_NUMBER.search(text)
            if number:
                body = text[:number.start()].rstrip(" ,.;")
                if not body:
                    # The number alone on its line: the formula is the nearest line beside it.
                    beside = sorted((abs(other_y - y), other) for other_y, other in window
                                    if other_y != y and abs(other_y - y) <= 8.0)
                    body = beside[0][1] if beside else ""
                return _short(f"({number.group(1)}) {body}".strip())
        return _short(window[0][1]) if window else ""
    if group in {"figures", "tables"}:
        below = _below(lines, top, top)
        for index, (_y, text) in enumerate(below):
            if CAPTION.match(text):
                return _short(_continued(below, index))
        return _short(below[0][1]) if below else ""
    window = _below(lines, top, 60.0 if group in {"sections", "appendices"} else 40.0)
    if not window:
        return ""
    number = _heading_number(name) if group in {"sections", "appendices"} else None
    if number is not None:
        # The heading itself, also when a figure's text shares its line.
        heading = re.compile(r"(?<![A-Za-z0-9.])" + re.escape(number) + r"\.?\s+(?=\S)")
        for _y, text in window:
            if (found := heading.search(text)) is not None:
                return _short(text[found.start():])
        heading = re.compile(r"(?<![A-Za-z.])" + re.escape(number) + r"\.?\s*(?=[A-Z])")
        for _y, text in window:
            if (found := heading.search(text)) is not None:
                return _short(text[found.start():])
    if group == "citations":
        return _short(_continued(window, 0))
    return _short(window[0][1])


def listing(reader: PdfReader, *, label_seconds: float = LABEL_SECONDS) -> dict:
    """Every anchor of the PDF a \\PdfLink can name, grouped, citations included."""
    index = doc_links.pdf_anchor_index(reader)
    entries: dict[str, list[dict]] = {group: [] for group in GROUPS}
    places: list[tuple[str, dict, int, float]] = []  # group, entry, page, top
    for name, found in sorted(index.doc_anchors.items()):
        entry: dict = {"name": name}
        targets = [target for target in found if not isinstance(target, str)]
        if targets:
            entry["page"] = targets[0][0] + 1
        if not doc_links.PDF_LINK_ANCHOR_PATTERN.fullmatch(name):
            entry["problem"] = ("this name cannot be an anchor: use letters, digits, dots, colons, "
                                "asterisks, underscores or hyphens")
        elif len(found) > 1:
            entry["problem"] = (f"{len(found)} doc-anchor: annotations have this name, so a link to it "
                                "stays inactive")
        elif not targets:
            entry["problem"] = f"the annotation {found[0]}"
        if name in index.destinations:
            entry["replaces_destination"] = True
        entries["doc_anchors"].append(entry)
        if targets:
            places.append(("doc_anchors", entry, targets[0][0], targets[0][2]))
    unlinkable: list[str] = list(index.unresolved_destinations)
    for name, (page, _left, top) in index.destinations.items():
        group = anchor_group(name)
        if group == "pages" and doc_links.PDF_LINK_PAGE_ANCHOR.fullmatch(name):
            continue  # page.N is always the N-th page of the file (doc_links.resolve_pdf_anchor)
        if name in index.doc_anchors:
            continue  # the doc-anchor of that name wins
        if not doc_links.PDF_LINK_ANCHOR_PATTERN.fullmatch(name):
            unlinkable.append(name)
            continue
        entry = {"name": name, "page": page + 1}
        entries["other" if group == "pages" else group].append(entry)
        places.append(("other" if group == "pages" else group, entry, page, top))
    # Reading order within each group.
    order = {id(entry): (page, -top) for _group, entry, page, top in places}
    for group in GROUPS:
        entries[group].sort(key=lambda entry: (*order.get(id(entry), (len(index.pages), 0.0)), entry["name"]))

    complete = True
    deadline = time.monotonic() + label_seconds
    lines_of: dict[int, list[tuple[float, str]]] = {}
    for group, entry, page, top in sorted(places, key=lambda place: (place[2], -place[3])):
        if page not in lines_of:
            if time.monotonic() > deadline:
                complete = False
                break
            try:
                lines_of[page] = _text_lines(reader.pages[page])
            except Exception:  # noqa: BLE001 - an unreadable page only loses its labels.
                lines_of[page] = []
        entry["label"] = label(group, lines_of[page], top, entry["name"])
    for group in GROUPS:
        for entry in entries[group]:
            entry.setdefault("label", "")
    return {
        "schema_version": SCHEMA_VERSION,
        "listing_version": LISTING_VERSION,
        "page_count": len(index.pages),
        "anchors": entries,
        "pages": {"count": len(index.pages),
                  "names": f"page.1 to page.{len(index.pages)}" if index.pages else ""},
        "unlinkable_destinations": sorted(unlinkable),
        "labels_complete": complete,
    }


def cached_listing(pdf: Path, sha256: str, cache_dir: Path) -> dict:
    """listing of the PDF with that SHA-256, read from cache_dir when it was made before."""
    cache = cache_dir / f"{sha256}.json"
    try:
        value = json.loads(cache.read_text(encoding="utf-8"))
        if value.get("listing_version") == LISTING_VERSION and value.get("pdf_sha256") == sha256:
            return value
    except (OSError, ValueError, AttributeError):
        pass
    value = {"pdf_sha256": sha256, **listing(PdfReader(str(pdf)))}
    cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=cache_dir, prefix=f".{sha256}.", suffix=".tmp",
                                     encoding="utf-8", delete=False) as temporary:
        try:
            json.dump(value, temporary, ensure_ascii=False, separators=(",", ":"))
        except BaseException:
            os.unlink(temporary.name)
            raise
    os.replace(temporary.name, cache)
    return value


def answer(value: dict, *, citations: bool) -> dict:
    """The listing as GET /v1/pdf-anchors sends it: citations only when asked for, else their number."""
    anchors = dict(value["anchors"])
    count = len(anchors.get("citations") or [])
    if not citations:
        anchors.pop("citations", None)
    return {**value, "anchors": anchors, "citation_count": count}

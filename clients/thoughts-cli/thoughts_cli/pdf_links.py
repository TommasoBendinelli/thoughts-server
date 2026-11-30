# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Links to Library PDFs that a proposal or a new note adds, checked as the PDF build resolves them.

Since 2026-11-10 the build finds a Library PDF by its filename, wherever it is
(thoughts_server.renderer_tools.doc_links.library_pdfs):

* ``\\PdfLink{key}{anchor}{text}`` (Markdown ``[text](key.pdf#anchor)``) opens the
  imported PDF ``key.pdf`` of any Project: the note's own first, else the Project that
  selects it. This is the form to write.
* ``\\CrossPdfLink{docs-<folder>/key}{anchor}{text}`` (Markdown
  ``[text](../../docs-<folder>/key.pdf#anchor)``) resolves the same way; a folder that no
  longer holds the PDF (it moved) still works, so such a link is accepted with a
  ``link_resolves_by_name`` warning naming the \\PdfLink form.

A link the build would leave inactive is refused with ``invalid_link`` and nothing is
written: a malformed key or anchor, or a PDF no Project of the Library selects (with
the closest Library filename as suggestion). document-start always works. Any other
anchor (a doc-anchor: annotation, page.N, or a named destination of the PDF such as
equation.1: thoughts-server protocol/pdf-links.md) is checked against the PDF's
anchors (GET /v1/pdf-anchors) when the server lists them (capability
pdf_link_named_destinations_v1): an anchor the PDF lacks is refused
(``pdf_anchor_not_found``, the closest names in the message, the best as suggestion).
On an older server, or when the listing cannot be read, the anchor is left to the
build, which leaves only that link inactive and reports it (build-status). Links
already in the source are not checked.
"""

from __future__ import annotations

import difflib
import posixpath
import re
import urllib.parse
from dataclasses import dataclass
from typing import Any

from .authoring import AuthoringRefused
from .proposal_syntax import tex_argument

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
# An anchor: document-start, page.N, a doc-anchor: name or a named destination of the PDF
# (equation.1, section*.10, cite.doe:2020); thoughts-server doc_links.PDF_LINK_ANCHOR_PATTERN.
ANCHOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:*-]*")
PAGE_ANCHOR = re.compile(r"page\.([1-9][0-9]{0,6})")
DOCUMENT_START = "document-start"
# The server lists a PDF's anchors (GET /v1/pdf-anchors) and resolves named destinations.
ANCHORS_CAPABILITY = "pdf_link_named_destinations_v1"
LATEX_LINK = re.compile(r"\\(PdfLink|CrossPdfLink)(?![A-Za-z@])")
MARKDOWN_LINK = re.compile(
    r"(?<!!)\[(?:[^\[\]\n]|\[[^\[\]\n]*\])*\]\(\s*(<[^<>\n]*>|(?:[^\s()<>\\]|\\.|\((?:[^\s()<>\\]|\\.)*\))+)"
    r"(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^()\n]*\)))?\s*\)")
# The server's "Open in Thoughts" page (GET /open/document/<id>): a web link to a Library document,
# which a reader opens in the browser. A note links a Library document with a Thoughts link instead.
SERVER_PAGE_LINK = re.compile(r"https?://[^/\s{}()]+/open/document/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
                              r"(?:\?[^\s{}()]*)?")
HREF = re.compile(r"\\href(?![A-Za-z@])")
FENCE = re.compile(r"(^|\n)( {0,3})(`{3,}|~{3,})[^\n]*\n.*?(?:\n {0,3}\3[`~]*[ \t]*(?=\n|$)|$)", re.S)
INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1", re.S)


@dataclass(frozen=True)
class Link:
    command: str          # PdfLink or CrossPdfLink (the Markdown form means the same)
    target: str           # key, or docs-<folder>/key
    anchor: str
    text: str             # as written, for messages
    label: str            # the link text, for suggestions
    markdown: bool
    line: int

    @property
    def key(self) -> str:
        return self.target.rpartition("/")[2] if self.command == "CrossPdfLink" else self.target


def _line(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _comment_free(text: str) -> str:
    """The text with TeX comments blanked (offsets kept)."""
    return re.sub(r"(?<!\\)((?:\\\\)*)%[^\n]*", lambda m: m.group(1) + " " * (len(m.group(0)) - len(m.group(1))), text)


def latex_links(text: str) -> list[Link]:
    found = []
    visible = _comment_free(text)
    for match in LATEX_LINK.finditer(visible):
        arguments, cursor = [], match.end()
        for _ in range(3):
            group = tex_argument(visible, cursor)
            if group is None:
                break
            arguments.append(text[group.content_start:group.content_end])
            cursor = group.end
        if len(arguments) < 2:
            continue
        label = arguments[2] if len(arguments) == 3 else ""
        found.append(Link(match.group(1), arguments[0].strip(), arguments[1].strip(), text[match.start():cursor],
                          label, False, _line(text, match.start())))
    return found


def _blank_code(text: str) -> str:
    visible = list(text)
    for pattern in (FENCE, INLINE_CODE):
        for match in pattern.finditer("".join(visible)):
            for index in range(match.start(), match.end()):
                if visible[index] != "\n":
                    visible[index] = " "
    return "".join(visible)


def markdown_links(source: str, text: str) -> list[Link]:
    """Markdown links that mean \\PdfLink (a bare key.pdf) or \\CrossPdfLink (../../docs-x/key.pdf)."""
    found = []
    directory = posixpath.dirname(source)
    visible = _blank_code(text)
    for match in MARKDOWN_LINK.finditer(visible):
        href = text[match.start(1):match.end(1)].strip("<>")
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", href) or href.startswith(("#", "/")):
            continue
        parts = urllib.parse.urlsplit(href)
        path = urllib.parse.unquote(parts.path)
        if not path.lower().endswith(".pdf"):
            continue
        anchor = urllib.parse.unquote(parts.fragment) if "#" in href else DOCUMENT_START
        label = re.match(r"\[(.*)\]\(", text[match.start():match.end()], re.S)
        label_text = label.group(1) if label else ""
        if "/" not in path:
            found.append(Link("PdfLink", path[:-4], anchor or DOCUMENT_START, text[match.start():match.end()],
                              label_text, True, _line(text, match.start())))
            continue
        resolved = posixpath.normpath(posixpath.join(directory, path))
        pieces = resolved.split("/")
        if len(pieces) == 2 and pieces[0].startswith("docs-") and not resolved.startswith(source.split("/")[0] + "/"):
            found.append(Link("CrossPdfLink", f"{pieces[0]}/{pieces[1][:-4]}", anchor or DOCUMENT_START,
                              text[match.start():match.end()], label_text, True, _line(text, match.start())))
    return found


def links(source: str, text: str) -> list[Link]:
    return markdown_links(source, text) if source.endswith((".md", ".markdown")) else latex_links(text)


@dataclass(frozen=True)
class LibraryPdf:
    filename: str
    project: str
    project_id: str
    folders: tuple[str, ...]
    included: bool


def library_pdfs(catalogue: Any) -> dict[str, list[LibraryPdf]]:
    """Every imported PDF of the catalogue (GET /v1/library/projects) by filename, with its Project's folders."""
    index: dict[str, list[LibraryPdf]] = {}
    for project in (catalogue or {}).get("projects") or []:
        if not isinstance(project, dict):
            continue
        configuration = project.get("project_configuration") if isinstance(project.get("project_configuration"),
                                                                           dict) else {}
        folders = [item.get("path") for item in configuration.get("source_folders") or [] if isinstance(item, dict)]
        folders += [item.get("project") for item in project.get("source_folders") or [] if isinstance(item, dict)]
        folders += [item.get("id") for item in project.get("sources") or [] if isinstance(item, dict)]
        folders = tuple(dict.fromkeys(folder for folder in folders if isinstance(folder, str) and folder))
        included_ids = {entry.get("document_id") for entry in configuration.get("documents") or []
                        if isinstance(entry, dict) and entry.get("format") == "pdf" and entry.get("included")}
        for field in ("documents", "unpublished_documents"):
            for document in project.get(field) or []:
                if not isinstance(document, dict) or not document.get("imported"):
                    continue
                filename = document.get("attachment_filename") or document.get("filename")
                if not isinstance(filename, str):
                    continue
                included = (document.get("document_id") in included_ids if included_ids
                            else bool(document.get("included", field == "documents")))
                index.setdefault(filename, []).append(LibraryPdf(
                    filename, str(project.get("name")), str(project.get("id")), folders, included))
    return index


def _form(link: Link, command: str, target: str, source: str) -> str:
    """The link written as command/target, in the source's language."""
    key = target.rpartition("/")[2]
    if link.markdown:
        if command == "PdfLink":
            href = f"{key}.pdf"
        else:
            href = posixpath.relpath(target.rpartition("/")[0], posixpath.dirname(source) or ".") + f"/{key}.pdf"
        fragment = "" if link.anchor == DOCUMENT_START else "#" + link.anchor
        return f"[{link.label}]({href}{fragment})"
    return f"\\{command}{{{target}}}{{{link.anchor}}}{{{link.label}}}"


def _closest(key: str, filenames: list[str]) -> str | None:
    stems = [filename[:-4] for filename in filenames if filename.lower().endswith(".pdf")]
    exact = [stem for stem in stems if stem.casefold() == key.casefold()]
    if exact:
        return exact[0]
    # Library filenames end in a short hash of the PDF (..._ebe6aaf90a9e): compare without it.
    bare = re.sub(r"_[0-9a-f]{12}$", "", key)
    prefixed = [stem for stem in stems if stem.startswith(bare) or bare.startswith(re.sub(r"_[0-9a-f]{12}$", "", stem))]
    if len(prefixed) == 1:
        return prefixed[0]
    close = difflib.get_close_matches(key, stems, n=1, cutoff=0.75)
    return close[0] if close else None


def anchor_names(listing: dict[str, Any]) -> tuple[set[str], int]:
    """(the anchors a link may name, the page count) from a GET /v1/pdf-anchors answer with citations.

    page.N is left out of the set: every page up to the count is one."""
    names = {DOCUMENT_START}
    for entries in (listing.get("anchors") or {}).values():
        for entry in entries or []:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str) and not entry.get("problem"):
                names.add(entry["name"])
    pages = listing.get("page_count")
    return names, pages if isinstance(pages, int) else 0


def close_anchors(anchor: str, names: set[str], limit: int = 5) -> list[str]:
    """The names closest to ``anchor`` (as the build's warning lists them: doc_links.close_pdf_anchor_names)."""
    candidates = sorted(name for name in names if name != DOCUMENT_START and not PAGE_ANCHOR.fullmatch(name))

    def similarity(name: str) -> float:
        return difflib.SequenceMatcher(None, anchor.casefold(), name.casefold()).ratio()

    ranked = sorted(candidates, key=lambda name: (-similarity(name), name))
    close = [name for name in ranked if similarity(name) >= 0.6][:limit]
    if not close:
        digits = re.findall(r"[0-9]+(?:\.[0-9]+)*", anchor)
        if digits:
            close = [name for name in ranked if name.endswith("." + digits[-1])][:limit]
    return close


def anchor_problem(anchor: str, filename: str, listing: dict[str, Any]) -> tuple[str, str | None] | None:
    """(problem, closest anchor or None) when the listed PDF has no such anchor; None when it has."""
    names, pages = anchor_names(listing)
    if anchor in names:
        return None
    if (page := PAGE_ANCHOR.fullmatch(anchor)) is not None:
        if int(page.group(1)) <= pages:
            return None
        return (f"names page {page.group(1)} of {filename}, which has {pages} page(s): use page.1 to "
                f"page.{pages}.", f"page.{pages}" if pages else None)
    for entry in (listing.get("anchors") or {}).get("doc_anchors") or []:
        if isinstance(entry, dict) and entry.get("name") == anchor and entry.get("problem"):
            return f"names the doc-anchor {anchor!r} of {filename}, which a link cannot use: {entry['problem']}.", None
    close = close_anchors(anchor, names)
    hint = f" Close names: {', '.join(close)}." if close else ""
    return (f"names the anchor {anchor!r}, which {filename} does not have: it is neither a doc-anchor: "
            f"annotation, page.N nor a named destination of the PDF.{hint} The pdf_anchors tool lists the PDF's "
            "equations, figures, tables, sections and appendices with their labels.", close[0] if close else None)


def _anchor_issue(link: Link, filename: str, listings: dict[str, dict[str, Any] | None],
                  anchors_reader) -> tuple[str, str | None] | None:
    """anchor_problem of a link, reading each PDF's anchors once; None when they cannot be read."""
    if filename not in listings:
        try:
            listing = anchors_reader(filename)
        except Exception:  # noqa: BLE001 - an unreadable listing leaves the anchor to the build.
            listing = None
        listings[filename] = listing if isinstance(listing, dict) and isinstance(listing.get("anchors"), dict) else None
    listing = listings[filename]
    return anchor_problem(link.anchor, filename, listing) if listing is not None else None


@dataclass(frozen=True)
class ServerPageLink:
    document_id: str
    page: int
    text: str             # as written, for messages
    label: str            # the link text, for suggestions
    markdown: bool
    line: int


def server_page_links(source: str, text: str) -> list[ServerPageLink]:
    """\\href{<server>/open/document/<id>...}{text} and [text](<server>/open/document/<id>...) links."""
    found = []
    if source.endswith((".md", ".markdown")):
        visible = _blank_code(text)
        for match in MARKDOWN_LINK.finditer(visible):
            href = text[match.start(1):match.end(1)].strip("<>")
            page = SERVER_PAGE_LINK.fullmatch(href)
            if page:
                label = text[match.start() + 1:match.start(1)].rpartition("](")[0]
                found.append(ServerPageLink(page.group(1), _page_of(href), text[match.start():match.end()], label,
                                            True, _line(text, match.start())))
        return found
    visible = _comment_free(text)
    for match in HREF.finditer(visible):
        url = tex_argument(visible, match.end())
        if url is None:
            continue
        body = tex_argument(visible, url.end)
        href = text[url.content_start:url.content_end].strip()
        if SERVER_PAGE_LINK.fullmatch(href):
            label = text[body.content_start:body.content_end] if body is not None else ""
            found.append(ServerPageLink(SERVER_PAGE_LINK.fullmatch(href).group(1), _page_of(href),
                                        text[match.start():(body.end if body is not None else url.end)], label, False,
                                        _line(text, match.start())))
    return found


def _page_of(href: str) -> int:
    values = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query).get("page") or []
    return int(values[0]) if values and values[0].isdigit() and int(values[0]) >= 1 else 1


def library_documents(catalogue: Any) -> dict[str, dict[str, Any]]:
    """Every document of the catalogue by document_id (first Project wins)."""
    index: dict[str, dict[str, Any]] = {}
    for project in (catalogue or {}).get("projects") or []:
        if not isinstance(project, dict):
            continue
        for field in ("documents", "unpublished_documents"):
            for document in project.get(field) or []:
                if isinstance(document, dict) and isinstance(document.get("document_id"), str):
                    index.setdefault(document["document_id"], document)
    return index


def _server_page_suggestion(link: ServerPageLink, document: dict[str, Any] | None, source: str) -> str | None:
    """The Thoughts link that opens the same document: \\PdfLink to an imported PDF's page, \\CrossSourceLink
    (or a relative Markdown link) to the start of a note."""
    if document is None:
        return None
    note = document.get("source_file")
    if isinstance(note, str) and note and not document.get("imported"):
        # \CrossSourceLink names a note of a docs-* folder; a note of a Project's default folder has no
        # such name, so the message alone says what to write.
        if not note.startswith("docs-"):
            return None
        if link.markdown:
            return f"[{link.label}]({posixpath.relpath(note, posixpath.dirname(source) or '.')})"
        return f"\\CrossSourceLink{{{note}}}{{document-start}}{{{link.label}}}"
    filename = document.get("attachment_filename") or document.get("filename")
    if not isinstance(filename, str) or not filename.endswith(".pdf"):
        return None
    key = filename[:-4]
    if link.markdown:
        return f"[{link.label}]({key}.pdf#page.{link.page})"
    return f"\\PdfLink{{{key}}}{{page.{link.page}}}{{{link.label}}}"


def check(catalogue_reader, source: str, original: str, updated: str,
          anchors_reader=None) -> list[dict[str, Any]]:
    """Refuse (invalid_link) a PDF link updated adds that the build would leave inactive; return warnings.

    ``catalogue_reader()`` returns GET /v1/library/projects; it is called only when there are new links.
    ``anchors_reader(filename)``, when given, returns GET /v1/pdf-anchors of that Library PDF with
    citations, or None when the server cannot list them; it is called once per PDF whose new links
    name an anchor other than document-start."""
    before = {(link.command, link.target, link.anchor) for link in links(source, original)}
    added = [link for link in links(source, updated) if (link.command, link.target, link.anchor) not in before]
    pages_before = {link.text for link in server_page_links(source, original)}
    added_pages = [link for link in server_page_links(source, updated) if link.text not in pages_before]
    if not added and not added_pages:
        return []
    catalogue = catalogue_reader()
    pdfs = library_pdfs(catalogue)
    listings: dict[str, dict[str, Any] | None] = {}
    issues, warnings = [], []
    documents = library_documents(catalogue) if added_pages else {}
    for page_link in added_pages:
        # A web link to the server's Open in Thoughts page opens the browser, not the document: a
        # note links a Library document with a Thoughts link.
        issue = {"reason": "server_page_link", "command": "markdown_link" if page_link.markdown else "href",
                 "text": page_link.text, "line": page_link.line,
                 "message": f"{page_link.text} is a web link to the Thoughts server's Open in Thoughts page, which "
                            "readers open in the browser. Link a Library document with a Thoughts link: "
                            "\\PdfLink{<pdfKey>}{anchor}{text} for an imported PDF (anchor page.N, a named "
                            "destination such as equation.1, or document-start) and \\CrossSourceLink{docs-<folder>/"
                            "<path>}{label}{text} for a note (document-start, or a \\SourceLabel{label} the note "
                            "defines; to land on a figure, propose a \\SourceLabel there first)."}
        suggestion = _server_page_suggestion(page_link, documents.get(page_link.document_id), source)
        if suggestion:
            issue["suggestion"] = suggestion
        issues.append(issue)
    for link in added:
        problem = suggestion = None
        reason = ""
        if link.command == "CrossPdfLink":
            folder, _, key = link.target.partition("/")
            if not folder.startswith("docs-") or not IDENTIFIER.fullmatch(key or "") or "/" in key:
                reason = "invalid_pdf_target"
                problem = ("does not name a PDF: \\CrossPdfLink takes docs-<folder>/<pdfKey>, the Library filename "
                           "without .pdf; \\PdfLink{<pdfKey>}{anchor}{text} is simpler and works for any Project.")
                if IDENTIFIER.fullmatch(key.removesuffix(".pdf") or ""):
                    suggestion = _form(link, "PdfLink", key.removesuffix(".pdf"), source)
        elif not IDENTIFIER.fullmatch(link.target):
            reason = "invalid_pdf_key"
            key = link.target.rpartition("/")[2].removesuffix(".pdf")
            problem = ("does not name a PDF: \\PdfLink takes the PDF's Library filename without .pdf (letters, "
                       "digits, dots, underscores, hyphens), with no folder.")
            if IDENTIFIER.fullmatch(key):
                suggestion = _form(link, "PdfLink", key, source)
        if problem is None and not ANCHOR.fullmatch(link.anchor):
            reason = "invalid_pdf_anchor"
            problem = ("has an invalid anchor: use document-start, page.N, the name of a doc-anchor: annotation or a "
                       "named destination of the PDF such as equation.1 (letters, digits, dots, colons, asterisks, "
                       "underscores, hyphens); the pdf_anchors tool lists them.")
            suggestion = _form(Link(link.command, link.target, DOCUMENT_START, link.text, link.label, link.markdown,
                                    link.line), link.command, link.target, source)
        if problem is None:
            filename = f"{link.key}.pdf"
            holders = pdfs.get(filename, [])
            selected = [holder for holder in holders if holder.included]
            if not holders and link.key.lower().endswith(".pdf") and link.key[:-4] + ".pdf" in pdfs:
                reason = "invalid_pdf_key"
                problem = "writes .pdf: the key is the Library filename without .pdf."
                suggestion = _form(link, "PdfLink", link.key[:-4], source)
            elif not holders:
                reason = "pdf_not_in_library"
                close = _closest(link.key, sorted(pdfs))
                problem = f"names {filename}, which no Project of the Library has."
                if close is not None:
                    suggestion = _form(link, "PdfLink", close, source)
                    problem += f" The closest Library PDF is {close}.pdf."
            elif not selected:
                reason = "pdf_not_selected"
                problem = (f"names {filename}, which Project {holders[0].project!r} has but does not select, so "
                           "no build links it. Select it in Thoughts first.")
            elif link.anchor != DOCUMENT_START and anchors_reader is not None and (
                    found := _anchor_issue(link, filename, listings, anchors_reader)) is not None:
                reason = "pdf_anchor_not_found"
                problem, closest = found
                suggestion = _form(Link(link.command, link.target, closest or DOCUMENT_START, link.text, link.label,
                                        link.markdown, link.line), link.command, link.target, source)
            elif link.command == "CrossPdfLink":
                folder = link.target.partition("/")[0]
                if not any(folder in holder.folders for holder in selected):
                    warnings.append({
                        "code": "link_resolves_by_name", "line": link.line, "text": link.text,
                        "suggestion": _form(link, "PdfLink", link.key, source),
                        "message": f"{link.text} names {folder}, which does not hold {filename} (it is in Project "
                                   f"{selected[0].project!r}); the build finds the PDF by its name, so the link "
                                   "works. \\PdfLink{<pdfKey>}{anchor}{text} says the same in fewer words."})
        if problem is not None:
            issue = {"reason": reason, "command": link.command if not link.markdown else "markdown_link",
                     "text": link.text, "line": link.line, "message": f"{link.text} {problem}"}
            if suggestion:
                issue["suggestion"] = suggestion
            issues.append(issue)
    if issues:
        raise AuthoringRefused(
            "invalid_link", " ".join(issue["message"] for issue in issues)
            + " Nothing was written; fix the links and call again with a new request_id.", links=issues)
    return warnings

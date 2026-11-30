# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Live HTML pages and their snapshots (protocol/html-live-pages.md).

A *live* page is an ordinary HTML page of a docs folder (protocol/html-pages.md) whose HTML is a
small stub naming the address of a page that runs elsewhere::

    <meta name="thoughts-live-page" content="http://localhost:18770/">

Readers load that address instead of the stub. A *snapshot* is an embedded page a reader took of
a live page: its head carries ``thoughts-live-source`` (the address) and ``thoughts-snapshot-at``.

The server (page checks, the folder's page listing) and thoughts-cli (``add-live-page``) share this
module unchanged; thoughts-cli's tests check that its copy is identical. Pure standard library.
"""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

CAPABILITY = "html_live_pages_v1"
LIVE_PAGE = "thoughts-live-page"
LIVE_SOURCE = "thoughts-live-source"
SNAPSHOT_AT = "thoughts-snapshot-at"
MAX_STUB_BYTES = 8 * 1024
MAX_ADDRESS_CHARS = 2048
MAX_TITLE_CHARS = 200
_NAMES = (LIVE_PAGE, LIVE_SOURCE, SNAPSHOT_AT)
_MARKER = re.compile(rb"thoughts-(?:live-page|live-source|snapshot-at)", re.IGNORECASE)
_META_START = re.compile(rb"<meta[\s/>]", re.IGNORECASE)
# A meta element is read from at most this many bytes before and after the name it carries: an
# address of 2048 characters, escaped, and the element's other attributes fit.
_META_WINDOW = 16 * 1024
# Mentions of the names further into a page are not read (no reader writes so many).
_MAX_META_READS = 64
_MAX_SNAPSHOT_AT_CHARS = 64
# Elements of a stub that would run or load something in a reader that shows the stub itself.
_RUNNING_ELEMENTS = frozenset({"script", "iframe", "frame", "object", "embed"})
_URL_ATTRIBUTES = frozenset({"href", "src", "action", "formaction", "data", "xlink:href"})
_CONTROL_OR_SPACE = re.compile(r"[\x00-\x20]")


class LivePageError(ValueError):
    """A page that names a live address but is not a valid stub (protocol/html-live-pages.md 1)."""


# ------------------------------------------------------------------ addresses and stubs

def address_problem(address: object) -> str | None:
    """Why ``address`` cannot be a live page's address, or None when it can.

    An absolute http or https URL of at most 2048 characters with a host and no user name or
    password. Any host is allowed, localhost and private addresses included."""
    general = "A live page's address is an absolute http or https URL, such as http://localhost:18770/."
    if not isinstance(address, str) or not address:
        return general
    if len(address) > MAX_ADDRESS_CHARS:
        return (f"A live page's address has at most {MAX_ADDRESS_CHARS} characters; "
                f"this one has {len(address)}.")
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 or char == "\\" for char in address):
        return ("A live page's address has no spaces, control characters or backslashes "
                "(percent-encode them). " + general)
    try:
        parts = urlsplit(address)
        port_error = None
        try:
            parts.port  # noqa: B018  (raises for a port that is not a number from 0 to 65535)
        except ValueError as error:
            port_error = error
    except ValueError:
        return general
    if parts.scheme.lower() not in {"http", "https"} or not address[len(parts.scheme):].startswith("://"):
        return general
    if "@" in parts.netloc:
        # Never echo it: the part before "@" may be a password.
        return ("A live page's address has no user name or password in it; never put a secret in an address, "
                "since every device of the Library receives it.")
    if not parts.hostname:
        return "A live page's address names a host. " + general
    if port_error is not None:
        return "A live page's address has an invalid port. " + general
    return None


def title_problem(title: object) -> str | None:
    """Why ``title`` cannot be a live page's title (its name in lists and tabs), or None."""
    if not isinstance(title, str) or not title.strip():
        return "A live page has a title: its name in lists and tabs."
    if len(title) > MAX_TITLE_CHARS:
        return f"A live page's title has at most {MAX_TITLE_CHARS} characters."
    if any(ord(char) < 32 or ord(char) == 127 for char in title):
        return "A live page's title is one line of text."
    return None


def stub(address: str, title: str) -> str:
    """The HTML of a live page (protocol/html-live-pages.md 1); ValueError for a bad address or title."""
    problem = address_problem(address) or title_problem(title)
    if problem is not None:
        raise ValueError(problem)
    target, name = html.escape(address, quote=True), html.escape(title.strip(), quote=True)
    head = ('<!doctype html>\n<html lang="en"><head><meta charset="utf-8">\n'
            f'<meta name="{LIVE_PAGE}" content="{target}">\n<title>{name}</title></head>\n')
    ending = "\nIt opens in Thoughts, on a device that can reach this address.</p></body></html>\n"
    # A long address with many escaped characters is not repeated as the link's text, or not at all.
    for body in (f'<body><p>Live page: <a href="{target}">{target}</a>.',
                 f'<body><p>Live page: <a href="{target}">its address</a>.', "<body><p>Live page."):
        page = head + body + ending
        if len(page.encode("utf-8")) <= MAX_STUB_BYTES:
            return page
    raise ValueError(f"The address is too long for a live page's stub (at most {MAX_STUB_BYTES} bytes).")


# ------------------------------------------------------------------ reading a page

class _FirstMeta(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.attributes: list[tuple[str, str | None]] | None = None

    def handle_starttag(self, tag, attrs) -> None:
        if self.attributes is None and tag == "meta":
            self.attributes = attrs

    handle_startendtag = handle_starttag


def _attribute(attributes: list[tuple[str, str | None]], name: str) -> str | None:
    """An element's attribute as HTML reads it: the first one of that name wins."""
    return next((value or "" for key, value in attributes if key == name), None)


def meta_elements(data) -> list[tuple[str, str]]:
    """(name, content) of each meta element of the page named thoughts-live-page, thoughts-live-source
    or thoughts-snapshot-at, in order. ``data`` is the page's bytes (or a memory map of them)."""
    found: list[tuple[str, str]] = []
    read: set[int] = set()
    # Most pages never mention the names: one scan of the bytes, and nothing is parsed.
    for mention in _MARKER.finditer(data):
        start = max(0, mention.start() - _META_WINDOW)
        openings = [match.start() for match in _META_START.finditer(bytes(data[start:mention.start()]))]
        if not openings or start + openings[-1] in read:
            continue
        element = start + openings[-1]
        read.add(element)
        if len(read) > _MAX_META_READS:
            break
        parser = _FirstMeta()
        parser.feed(bytes(data[element:mention.end() + _META_WINDOW]).decode("utf-8", "replace"))
        if parser.attributes is None:
            continue
        name = (_attribute(parser.attributes, "name") or "").strip().lower()
        if name in _NAMES:
            found.append((name, _attribute(parser.attributes, "content") or ""))
    return found


def page_facts(data) -> dict[str, str | None]:
    """What a page's own HTML says about it, for the folder's page listing (html-live-pages.md 4):
    ``{"live_url"}`` for a live page, ``{"snapshot_of", "snapshot_at"}`` for a snapshot, else ``{}``."""
    metas = meta_elements(data)
    live = [content for name, content in metas if name == LIVE_PAGE]
    if live:
        return {"live_url": live[0]} if address_problem(live[0]) is None else {}
    source = next((content.strip() for name, content in metas
                   if name == LIVE_SOURCE and content.strip()), None)
    if source is None or len(source) > MAX_ADDRESS_CHARS:
        return {}
    taken = next((content.strip() for name, content in metas if name == SNAPSHOT_AT), None)
    return {"snapshot_of": source,
            "snapshot_at": taken if taken and len(taken) <= _MAX_SNAPSHOT_AT_CHARS else None}


class _Runs(HTMLParser):
    """The first thing in a page that a reader would run or load in it, or None."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: str | None = None

    def handle_starttag(self, tag, attrs) -> None:
        if self.found is not None:
            return
        if tag in _RUNNING_ELEMENTS:
            self.found = f"a <{tag}> element"
            return
        for name, value in attrs:
            if name.startswith("on"):
                self.found = f"an {name} attribute"
                return
            scheme = _CONTROL_OR_SPACE.sub("", value or "").lower()
            if name in _URL_ATTRIBUTES and scheme.startswith("javascript:"):
                self.found = "a javascript: link"
                return

    handle_startendtag = handle_starttag


def check_page(data) -> None:
    """Refuse (LivePageError) a page that names a live address but is not a valid stub.

    A page without a thoughts-live-page meta element (an embedded page, a snapshot) is not
    checked here: it is an ordinary page."""
    live = [content for name, content in meta_elements(data) if name == LIVE_PAGE]
    if not live:
        return
    if len(data) > MAX_STUB_BYTES:
        raise LivePageError(
            f"A live page is a stub of at most {MAX_STUB_BYTES} bytes, and this page with a {LIVE_PAGE} "
            f"meta element has {len(data)}: register a live page with add_live_page, or remove the "
            f"{LIVE_PAGE} element to keep this HTML as an embedded page.")
    if len(live) > 1:
        raise LivePageError(f"A live page names one address: this stub has {len(live)} {LIVE_PAGE} "
                            "meta elements.")
    problem = address_problem(live[0])
    if problem is not None:
        raise LivePageError(problem)
    scan = _Runs()
    scan.feed(bytes(data).decode("utf-8", "replace"))
    scan.close()
    if scan.found is not None:
        raise LivePageError(f"A live page's stub holds nothing a reader runs, and this one has {scan.found}.")

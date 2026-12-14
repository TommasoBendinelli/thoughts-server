# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Live pages through the server (protocol/html-live-pages.md 6).

A reader that cannot reach a live page's address itself (Thoughts Web in a browser that is not on the
page's network), or that cannot show another site inside itself, asks the server for a *view* of the
page: ``POST /v1/live-pages/view {url}``. The server answers only for an address that is a live page of
the asking device's own Library, and only for hosts the server's operator allowed for that Library
(``THOUGHTS_LIVE_PAGE_PROXY``). A view is a random token; ``/live/<token>/<path>`` then fetches
``<origin>/<path>`` from the page's site and answers it from the server's own address.

What the page runs stays sealed off from Thoughts:

- Every answer carries ``Content-Security-Policy: sandbox`` without ``allow-same-origin``, so the page
  runs in an opaque origin even when opened on its own: it cannot read Thoughts Web's storage (where
  its sign-in is) or call the API with it. Nothing the page sends is forwarded with credentials, and no
  cookie of the page's site is passed back.
- The view's token is the only key: it reaches one site's origin, for at most VIEW_SECONDS.
- HTML answers get one script of the server's (``__thoughts__/bridge.js``): it maps the page's
  root-relative and same-site addresses into the view, and tells Thoughts Web what is selected, so Thoughts
  Web can offer Like, Dislike, Question and Comment (protocol/html-live-pages.md 2.1). The page can see this
  script. It also reports scroll geometry and renders page pixels for Draw. It receives neither
  saved feedback nor ink from Thoughts.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx

from . import html_live_pages

CAPABILITY = "live_page_views_v1"
PREFIX = "/live/"
BRIDGE_NAME = "__thoughts__/bridge.js"
BRIDGE_FILE = Path(__file__).with_name("live_page_bridge.js")
VIEW_SECONDS = 12 * 3600
MAX_VIEWS = 2000
# The largest answer of the page's site passed on, and the largest request body the page may send.
MAX_ANSWER_BYTES = 50 * 1024 * 1024
MAX_REQUEST_BYTES = 10 * 1024 * 1024
TIMEOUT_SECONDS = 20.0
ENVIRONMENT = "THOUGHTS_LIVE_PAGE_PROXY"
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{40,64}$")
# Sandboxed: scripts, forms, pop-ups (a link to another site opens a normal tab), dialogs and downloads,
# never the server's origin. Shown only inside Thoughts Web.
SANDBOX_POLICY = ("sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox "
                  "allow-modals allow-downloads; frame-ancestors 'self'")
# What the page's site may say about its answer that is passed on (the rest is the server's to set).
PASSED_ANSWER_HEADERS = ("content-type", "content-disposition", "content-language", "last-modified")
# What the page may say about its request that is passed on (never cookies or credentials).
PASSED_REQUEST_HEADERS = ("accept", "accept-language", "content-type", "x-requested-with")
HTML_TYPES = ("text/html", "application/xhtml+xml")
CSS_TYPES = ("text/css",)


class LivePageViewError(ValueError):
    def __init__(self, status: int, error_code: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.error_code = error_code


# ------------------------------------------------------------------ which hosts a Library may view

def parse_hosts(value: str | None) -> dict[str, tuple[str, ...]]:
    """``THOUGHTS_LIVE_PAGE_PROXY``: ``<library id>=host,*.domain;<library id>=host`` or the same as JSON,
    ``{"<library id>": ["host", "*.domain"]}`` (systemd environment files take the first form unquoted).

    A Library that is not named has no views. An invalid value turns views off everywhere, never on.
    """
    if not value or not value.strip():
        return {}
    if not value.lstrip().startswith("{"):
        document: dict = {}
        for part in filter(None, (item.strip() for item in value.split(";"))):
            library, separator, names = part.partition("=")
            if not separator or not library.strip():
                raise ValueError(f"{ENVIRONMENT}: write <library id>=host,*.domain (got {part!r})")
            document[library.strip()] = [name for name in (item.strip() for item in names.split(",")) if name]
        value = json.dumps(document)
    document = json.loads(value)
    if not isinstance(document, dict):
        raise ValueError(f"{ENVIRONMENT} is a JSON object of Library IDs to lists of hosts")
    hosts: dict[str, tuple[str, ...]] = {}
    for library, patterns in document.items():
        if not isinstance(library, str) or not isinstance(patterns, list) or not patterns or not all(
                isinstance(item, str) and item.strip() for item in patterns):
            raise ValueError(f"{ENVIRONMENT}: {library!r} needs a list of host names")
        hosts[library] = tuple(item.strip().lower().rstrip(".") for item in patterns)
    return hosts


def hosts_from_env() -> dict[str, tuple[str, ...]]:
    try:
        return parse_hosts(os.environ.get(ENVIRONMENT))
    except (ValueError, json.JSONDecodeError):
        return {}


def host_allowed(host: str | None, patterns: tuple[str, ...]) -> bool:
    """``host`` is one of ``patterns``: a host name, or ``*.domain`` for any host below ``domain``."""
    if not host:
        return False
    name = host.lower().rstrip(".")
    for pattern in patterns:
        if pattern.startswith("*."):
            if name.endswith(pattern[1:]) and len(name) > len(pattern) - 1:
                return True
        elif name == pattern:
            return True
    return False


# ------------------------------------------------------------------ addresses

def origin_of(address: str) -> str | None:
    """``scheme://host[:port]`` of an http(s) address, its default port left out; None for anything else."""
    try:
        parts = urlsplit(address)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname or "@" in parts.netloc:
        return None
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default = 80 if scheme == "http" else 443
    return f"{scheme}://{host}" + (f":{port}" if port is not None and port != default else "")


def _without_fragment(address: str) -> str:
    parts = urlsplit(address)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))


def choose_page(pages: list[dict], address: str, path: str | None = None) -> dict | None:
    """The live page of ``pages`` that ``address`` belongs to: one of the same origin, ``path`` when it is
    one of them (the page the reader opened), else the one whose own address is the longest start of
    ``address``, else the first of that origin by path."""
    origin = origin_of(address)
    if origin is None:
        return None
    same = sorted((page for page in pages if page.get("live_url") and origin_of(page["live_url"]) == origin),
                  key=lambda page: page.get("path") or "")
    if not same:
        return None
    named = next((page for page in same if path and page.get("path") == path), None)
    if named is not None:
        return named
    wanted = _without_fragment(address)
    starts = [page for page in same if wanted.startswith(_without_fragment(page["live_url"]))]
    if starts:
        return max(starts, key=lambda page: len(_without_fragment(page["live_url"])))
    return same[0]


def view_path(token: str, address: str) -> str:
    """Where a view opens ``address``: ``/live/<token>/<path>?<query>``."""
    parts = urlsplit(address)
    path = (parts.path or "/").lstrip("/")
    return f"{PREFIX}{token}/{path}" + (f"?{parts.query}" if parts.query else "")


# ------------------------------------------------------------------ views

@dataclass(frozen=True)
class View:
    token: str
    library: str
    origin: str
    address: str
    page_path: str
    page_sha256: str
    expires: float


class Views:
    """Every Library's views, in this process (the router reads which Library a token belongs to)."""

    def __init__(self, seconds: float = VIEW_SECONDS, limit: int = MAX_VIEWS, clock=time.monotonic):
        self._lock = threading.Lock()
        self._views: dict[str, View] = {}
        self.seconds = seconds
        self.limit = limit
        self.clock = clock

    def create(self, library: str, address: str, page_path: str, page_sha256: str) -> View:
        origin = origin_of(address)
        if origin is None:
            raise ValueError("not an http(s) address")
        token = secrets.token_urlsafe(32)
        view = View(token, library, origin, address, page_path, page_sha256, self.clock() + self.seconds)
        with self._lock:
            self._expire()
            while len(self._views) >= self.limit:
                self._views.pop(min(self._views.values(), key=lambda item: item.expires).token)
            self._views[token] = view
        return view

    def get(self, token: str) -> View | None:
        if not TOKEN_PATTERN.match(token or ""):
            return None
        with self._lock:
            view = self._views.get(token)
            if view is not None and view.expires <= self.clock():
                del self._views[token]
                return None
            return view

    def library_of(self, token: str) -> str | None:
        view = self.get(token)
        return view.library if view is not None else None

    def _expire(self) -> None:
        now = self.clock()
        for token in [token for token, view in self._views.items() if view.expires <= now]:
            del self._views[token]


VIEWS = Views()


def token_of_path(path: str) -> str | None:
    """The view token of a ``/live/<token>/...`` path."""
    if not path.startswith(PREFIX):
        return None
    token = path[len(PREFIX):].split("/", 1)[0]
    return token if TOKEN_PATTERN.match(token) else None


def logged_path(path: str) -> str:
    """``path`` for the request log: a view's token is its key, so the log never holds it."""
    token = token_of_path(path)
    return path.replace(token, "<view>", 1) if token else path


def open_view(pages: list[dict], library: str, hosts: tuple[str, ...], address: str,
              views: Views = VIEWS, path: str | None = None) -> dict:
    """``POST /v1/live-pages/view``: a view of ``address`` if it is a live page of these ``pages``
    (``path``: the page the reader opened, when it knows it)."""
    problem = html_live_pages.address_problem(address)
    if problem is not None:
        raise LivePageViewError(422, "invalid_live_page_address", problem)
    if not hosts:
        raise LivePageViewError(403, "live_page_views_off", "This server does not show live pages of this "
                                "Library; open the address itself.")
    # The host first: an address the server would never show is not offered to be added either.
    host = urlsplit(address).hostname
    if not host_allowed(host, hosts):
        raise LivePageViewError(403, "live_page_host_not_allowed",
                                f"This server does not show pages of {host}; open the address itself.")
    page = choose_page(pages, address, path if isinstance(path, str) else None)
    if page is None:
        raise LivePageViewError(404, "not_a_live_page", "This address is not a live page of your Library. "
                                "Add it as a live page first.")
    view = views.create(library, address, page["path"], page.get("sha256") or "")
    fragment = urlsplit(address).fragment
    return {
        "view": view.token,
        "open": view_path(view.token, address) + (f"#{fragment}" if fragment else ""),
        "expires_in": int(views.seconds),
        "page": {key: page.get(key) for key in ("path", "folder", "sha256", "title", "live_url")},
    }


# ------------------------------------------------------------------ whether the server reaches a page

# ``POST /v1/live-pages/check`` (protocol/html-live-pages.md 6.5): whether the server reaches each of the
# Library's live pages, so that every client shows the same dot. A page the server reaches opens through it
# on every device that reaches Thoughts.
CHECK_CAPABILITY = "live_page_checks_v1"
CHECK_SECONDS = 60.0
CHECK_TIMEOUT_SECONDS = 5.0
MAX_CHECKED = 50
CHECKS_AT_ONCE = 6
# What a gateway in front of a site (tailscale serve, a reverse proxy) answers while the site behind it
# is down.
GATEWAY_DOWN = frozenset({502, 503, 504})
_LOCAL_NAMES = frozenset({"localhost", "0.0.0.0", "::1", "::", "[::1]"})


class Checks:
    """The last answer per Library and address (without its fragment), kept ``seconds``: a Library list that
    asks for every page again soon does not reach the sites again."""

    def __init__(self, seconds: float = CHECK_SECONDS, clock=time.monotonic):
        self.seconds = seconds
        self._clock = clock
        self._answers: dict[tuple[str, str], tuple[float, dict]] = {}
        self._lock = threading.Lock()

    def get(self, library: str, address: str) -> dict | None:
        with self._lock:
            kept = self._answers.get((library, address))
            if kept is None or self._clock() - kept[0] > self.seconds:
                return None
            return dict(kept[1])

    def put(self, library: str, address: str, answer: dict) -> None:
        with self._lock:
            now = self._clock()
            if len(self._answers) > 4 * MAX_VIEWS:
                self._answers = {key: kept for key, kept in self._answers.items()
                                 if now - kept[0] <= self.seconds}
            self._answers[(library, address)] = (now, dict(answer))

    def clear(self) -> None:
        with self._lock:
            self._answers.clear()


CHECKS = Checks()


def is_local_host(host: str | None) -> bool:
    """``host`` names the computer it is read on (localhost, a loopback address)."""
    name = (host or "").lower().rstrip(".")
    return name in _LOCAL_NAMES or name.startswith("127.") or name.endswith(".localhost")


def not_shown_detail(host: str | None) -> str:
    """Why the server will never show pages of ``host``, and what to do instead."""
    if is_local_host(host):
        return ("localhost is the Thoughts server's own computer here, not the one the page runs on: "
                "share the page on a network the server reaches (such as your tailnet) and add it under "
                "that address.")
    return f"This server does not show pages of {host}: its operator has not allowed that host."


async def check_page(address: str, hosts: tuple[str, ...],
                     transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """Whether the server reaches ``address``: ``{"state", "status", "detail"}``, the state ``answering``
    (any answer of the site but a gateway's 502/503/504), ``not_answering`` (no answer in time, refused,
    or a gateway whose site is down) or ``not_allowed`` (never shown through this server as written)."""
    problem = html_live_pages.address_problem(address)
    if problem is not None:
        return {"state": "not_allowed", "status": None, "detail": problem}
    host = urlsplit(address).hostname
    if not host_allowed(host, hosts):
        return {"state": "not_allowed", "status": None, "detail": not_shown_detail(host)}
    try:
        async with (httpx.AsyncClient(transport=transport, timeout=CHECK_TIMEOUT_SECONDS,
                                      follow_redirects=False, trust_env=False) as client,
                    client.stream("GET", _without_fragment(address),
                                  headers={"accept": "text/html,*/*"}) as answer):
            status = answer.status_code
    except httpx.TimeoutException:
        return {"state": "not_answering", "status": None,
                "detail": f"The server asked {origin_of(address)} and got no answer within "
                          f"{CHECK_TIMEOUT_SECONDS:g} seconds."}
    except httpx.HTTPError:
        return {"state": "not_answering", "status": None,
                "detail": f"The server could not reach {origin_of(address)}: it may be off, asleep or down."}
    if status in GATEWAY_DOWN:
        return {"state": "not_answering", "status": status,
                "detail": f"{origin_of(address)} answered {status}: the site behind that address is not "
                          "running."}
    return {"state": "answering", "status": status, "detail": ""}


def _checked_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


async def check_pages(pages: list[dict], library: str, hosts: tuple[str, ...], urls: object,
                      checks: Checks = CHECKS, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """``POST /v1/live-pages/check {urls}``: per address, in the order sent, whether the server reaches it.
    Only addresses of the Library's live pages are asked for (``not_a_live_page`` otherwise), so the check
    cannot be used to probe addresses the Library does not hold."""
    if not isinstance(urls, list) or not urls or len(urls) > MAX_CHECKED or not all(
            isinstance(url, str) for url in urls):
        raise LivePageViewError(422, "invalid_request", f"Send urls: from 1 to {MAX_CHECKED} addresses")
    if not hosts:
        off = "This server does not show live pages of this Library."
        return {"views": False, "pages": [
            {"url": url, "state": "views_off", "status": None, "checked_at": None, "detail": off}
            for url in urls]}
    answers: list[dict | None] = [None] * len(urls)
    asked: dict[str, list[int]] = {}
    for index, url in enumerate(urls):
        if html_live_pages.address_problem(url) is None and choose_page(pages, url) is None:
            answers[index] = {"url": url, "state": "not_a_live_page", "status": None, "checked_at": None,
                              "detail": "This address is not a live page of your Library."}
            continue
        key = _without_fragment(url) if origin_of(url) else url
        kept = checks.get(library, key)
        if kept is not None:
            answers[index] = {"url": url, **kept}
        else:
            asked.setdefault(key, []).append(index)
    gate = asyncio.Semaphore(CHECKS_AT_ONCE)

    async def one(key: str) -> tuple[str, dict]:
        async with gate:
            answer = {**await check_page(key, hosts, transport), "checked_at": _checked_now()}
        checks.put(library, key, answer)
        return key, answer

    for key, answer in await asyncio.gather(*(one(key) for key in asked)):
        for index in asked[key]:
            answers[index] = {"url": urls[index], **answer}
    return {"views": True, "pages": answers}


# ------------------------------------------------------------------ adding a live page

def page_name(title: str, taken: set[str]) -> str:
    """A file name for a new page from its title: letters, digits and '-', none of ``taken`` (casefolded)."""
    stem = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60].strip("-") or "live-page"
    name, number = f"{stem}.html", 2
    while name.casefold() in taken:
        name, number = f"{stem}-{number}.html", number + 1
    return name


def new_page(request: object, pages: list[dict]) -> tuple[str, bytes | None]:
    """``POST /v1/live-pages {folder, url, title}``: the new stub's path and bytes, or (path, None) when the
    folder has a live page of this address already."""
    from .html_pages import PAGE_DIRECTORY
    if not isinstance(request, dict) or not isinstance(request.get("folder"), str):
        raise LivePageViewError(422, "invalid_request", "Send folder, url and title")
    folder, address = request["folder"], request.get("url")
    problem = html_live_pages.address_problem(address)
    if problem is not None:
        raise LivePageViewError(422, "invalid_live_page_address", problem)
    title = request.get("title")
    if title is None or (isinstance(title, str) and not title.strip()):
        parts = urlsplit(address)
        title = (parts.hostname or "") + (parts.path if parts.path not in {"", "/"} else "")
    problem = html_live_pages.title_problem(title)
    if problem is not None:
        raise LivePageViewError(422, "invalid_live_page_title", problem)
    mine = [page for page in pages if page.get("folder") == folder]
    for page in mine:
        if page.get("live_url") and _without_fragment(page["live_url"]) == _without_fragment(address):
            return page["path"], None
    name = page_name(title, {page["path"].rsplit("/", 1)[-1].casefold() for page in mine})
    try:
        content = html_live_pages.stub(address, title).encode("utf-8")
    except ValueError as error:
        raise LivePageViewError(422, "invalid_live_page_address", str(error)) from error
    return f"{folder}/{PAGE_DIRECTORY}/{name}", content


# ------------------------------------------------------------------ answering a view

_ATTRIBUTE = rb"(\s(?:src|href|action|formaction|poster|data)\s*=\s*)([\"']?)"
_CSS_URL = rb"(url\(\s*)([\"']?)"
_ROOT = rb"/(?![/\\])"
_HEAD = re.compile(rb"<head(?:\s[^>]*)?>", re.IGNORECASE)
_HTML = re.compile(rb"<html(?:\s[^>]*)?>", re.IGNORECASE)
_DOCTYPE = re.compile(rb"<!doctype[^>]*>", re.IGNORECASE)


def _media_type(content_type: str | None) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


def _charset(content_type: str | None) -> str:
    match = re.search(r"charset=\"?([A-Za-z0-9._-]+)", content_type or "")
    return match.group(1).lower() if match else "utf-8"


def _addresses(start: bytes, origin: str) -> re.Pattern:
    """An address after ``start`` that is root-relative or on ``origin`` (one pass: never twice)."""
    site = re.escape(origin.encode()) + rb"(?=[/\"'\s>?#)]|$)/?"
    return re.compile(start + rb"(?:" + site + rb"|" + _ROOT + rb")", re.IGNORECASE)


def rewrite_html(body: bytes, token: str, origin: str) -> bytes:
    """The page with its root-relative and same-site addresses inside the view, and the bridge first."""
    base = f"{PREFIX}{token}/".encode()
    for pattern in (_addresses(_ATTRIBUTE, origin), _addresses(_CSS_URL, origin)):
        body = pattern.sub(lambda m: m.group(1) + m.group(2) + base, body)
    bridge = (b'<script src="' + base + BRIDGE_NAME.encode() + b'" data-origin="' + origin.encode()
              + b'"></script>')
    for pattern in (_HEAD, _HTML, _DOCTYPE):
        match = pattern.search(body)
        if match:
            return body[:match.end()] + bridge + body[match.end():]
    return bridge + body


def rewrite_css(body: bytes, token: str, origin: str) -> bytes:
    base = f"{PREFIX}{token}/".encode()
    return _addresses(_CSS_URL, origin).sub(lambda m: m.group(1) + m.group(2) + base, body)


def sealed_headers(content_type: str) -> dict[str, str]:
    return {
        "content-type": content_type,
        "content-security-policy": SANDBOX_POLICY,
        "x-content-type-options": "nosniff",
        "referrer-policy": "no-referrer",
        "cache-control": "no-store",
        # The page runs in an opaque origin, so its fetches of its own files are cross-origin: the token
        # in the path is what grants them.
        "access-control-allow-origin": "*",
    }


def message_page(title: str, text: str) -> bytes:
    from html import escape
    return (f"<!doctype html><meta charset=utf-8><title>{escape(title)}</title>"
            "<body style=\"font:15px/1.5 -apple-system,system-ui,sans-serif;margin:3em auto;max-width:36em;"
            f"padding:0 1em;color:#333\"><h2>{escape(title)}</h2><p>{escape(text)}</p></body>").encode()


def bridge_script() -> bytes:
    return BRIDGE_FILE.read_bytes()


def preflight_headers() -> dict[str, str]:
    return {
        "access-control-allow-origin": "*",
        "access-control-allow-methods": "GET, POST, PUT, PATCH, DELETE, HEAD",
        "access-control-allow-headers": "content-type, accept, accept-language, x-requested-with",
        "access-control-max-age": "600",
        "cache-control": "no-store",
    }


async def fetch(view: View, method: str, rest: str, query: str, headers: dict[str, str], body: bytes,
                transport: httpx.AsyncBaseTransport | None = None) -> tuple[int, dict[str, str], bytes]:
    """Asks the page's site and answers what the view sends back: (status, headers, body)."""
    target = f"{view.origin}/{rest}" + (f"?{query}" if query else "")
    sent = {name: headers[name] for name in PASSED_REQUEST_HEADERS if name in headers}
    too_large = message_page("This page is too large",
                             f"Thoughts passes on at most {MAX_ANSWER_BYTES // (1024 * 1024)} MB.")
    try:
        async with (httpx.AsyncClient(transport=transport, timeout=TIMEOUT_SECONDS, follow_redirects=False,
                                      trust_env=False) as client,
                    client.stream(method, target, headers=sent, content=body or None) as answer):
            chunks: list[bytes] = []
            size = 0
            async for chunk in answer.aiter_bytes():
                size += len(chunk)
                if size > MAX_ANSWER_BYTES:
                    return 502, sealed_headers("text/html; charset=utf-8"), too_large
                chunks.append(chunk)
            data = b"".join(chunks)
            status = answer.status_code
            upstream = answer.headers
    except httpx.HTTPError as error:
        late = isinstance(error, httpx.TimeoutException)
        reason = "it did not answer in time" if late else "it could not be reached"
        return 502, sealed_headers("text/html; charset=utf-8"), message_page(
            "The live page did not answer",
            f"The Thoughts server asked {view.origin} for this page, and {reason}. "
            "Try again in a moment, or open the address itself on a device of its network.")
    content_type = upstream.get("content-type") or "application/octet-stream"
    media = _media_type(content_type)
    rewritable = not _charset(content_type).startswith(("utf-16", "utf-32"))
    if media in HTML_TYPES and rewritable and method != "HEAD":
        data = rewrite_html(data, view.token, view.origin)
    elif media in CSS_TYPES and rewritable:
        data = rewrite_css(data, view.token, view.origin)
    answer_headers = sealed_headers(content_type)
    for name in PASSED_ANSWER_HEADERS[1:]:
        if name in upstream:
            answer_headers[name] = upstream[name]
    location = upstream.get("location")
    if location and 300 <= status < 400:
        answer_headers["location"] = view_location(view, target, location)
    return status, answer_headers, data


def view_location(view: View, requested: str, location: str) -> str:
    """A redirect of the page's site: inside the view when it stays on the site, as it is otherwise."""
    from urllib.parse import urljoin
    absolute = urljoin(requested, location)
    if origin_of(absolute) != view.origin:
        return absolute
    parts = urlsplit(absolute)
    return view_path(view.token, absolute) + (f"#{parts.fragment}" if parts.fragment else "")

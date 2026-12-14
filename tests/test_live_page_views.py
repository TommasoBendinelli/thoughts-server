# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Live pages through the server (protocol/html-live-pages.md 6): views, the sealed answers, adding a page."""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient
from test_html_pages import FOLDER, PAGE, change, upload  # noqa: F401
from test_html_pages import pages as html_pages  # noqa: F401  (the fixture, under another name)
from test_multi_library import two_libraries  # noqa: F401  (the fixture)

from thoughts_server import live_page_views
from thoughts_server.api import create_app
from thoughts_server.html_live_pages import stub
from thoughts_server.live_page_views import (
    Views,
    choose_page,
    host_allowed,
    origin_of,
    parse_hosts,
    rewrite_html,
)

SITE = "https://box.example.ts.net:8771"
ADDRESS = SITE + "/"
HOSTS = (("default", ("*.example.ts.net",)),)
PAGE_HTML = (b"<!doctype html><html><head><title>Runs</title><link rel=stylesheet href=\"/style.css\">"
             b"<script src=\"" + SITE.encode() + b"/app.js\"></script></head>"
             b"<body><p id=t>Loss falls after step 400.</p><a href=\"/runs\">runs</a>"
             b"<a href=\"https://elsewhere.example.org/x\">elsewhere</a>"
             b"<img src=\"gb/plot.png\"></body></html>")


@pytest.fixture
def settings(settings):
    """The test server with views of *.example.ts.net allowed for its Library."""
    return replace(settings, live_page_proxy_hosts=HOSTS)


class Upstream:
    """The page's site: what it was asked, and its answers."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(request.read())
        path = request.url.path
        if path == "/":
            return httpx.Response(200, content=PAGE_HTML, headers={
                "content-type": "text/html; charset=utf-8", "set-cookie": "session=secret",
                "content-security-policy": "default-src 'self'", "x-frame-options": "DENY"})
        if path == "/gb/rows.json":
            return httpx.Response(200, json={"rows": [1, 2]})
        if path == "/style.css":
            return httpx.Response(200, content=b"body{background:url(/bg.png)}",
                                  headers={"content-type": "text/css"})
        if path == "/old":
            return httpx.Response(302, headers={"location": SITE + "/new?x=1"})
        if path == "/away":
            return httpx.Response(302, headers={"location": "https://elsewhere.example.org/"})
        if path == "/form":
            return httpx.Response(200, json={"echo": request.content.decode()})
        return httpx.Response(404, content=b"no", headers={"content-type": "text/plain"})


@pytest.fixture
def library(html_pages, auth_headers):  # noqa: F811
    """The server with a live page of ADDRESS in docs-concepts, and its site behind a fake transport."""
    digest = upload(html_pages, auth_headers, stub(ADDRESS, "Training runs").encode())
    assert change(html_pages, auth_headers, (PAGE, digest, None)).status_code == 200
    upstream = Upstream()
    html_pages.app.state.live_page_transport = httpx.MockTransport(upstream)
    html_pages.upstream = upstream
    return html_pages


def view(client, headers, address: str = ADDRESS + "?v=gb1#cell-3"):
    return client.post("/v1/live-pages/view", headers=headers, json={"url": address})


def test_the_capability_is_announced_only_when_the_library_may_view(client, settings) -> None:
    assert live_page_views.CAPABILITY in client.get("/v1/health").json()["capabilities"]
    with TestClient(create_app(replace(settings, live_page_proxy_hosts=()))) as off:
        assert live_page_views.CAPABILITY not in off.get("/v1/health").json()["capabilities"]
    others = (("someone-else", ("*.ts.net",)),)
    with TestClient(create_app(replace(settings, live_page_proxy_hosts=others))) as other:
        assert live_page_views.CAPABILITY not in other.get("/v1/health").json()["capabilities"]


def test_a_live_page_of_the_library_opens_sealed_off_through_the_server(library, auth_headers) -> None:
    response = view(library, auth_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    token = body["view"]
    assert body["open"] == f"/live/{token}/?v=gb1#cell-3"
    assert body["page"]["path"] == PAGE and body["page"]["live_url"] == ADDRESS
    # The page itself: no device token needed; whatever the browser sends is not passed on.
    page = library.get(f"/live/{token}/?v=gb1",
                       headers={"Authorization": "Bearer test-token", "Cookie": "a=b", "Accept": "text/html"})
    assert page.status_code == 200
    sent = library.upstream.requests[-1]
    assert str(sent.url) == SITE + "/?v=gb1"
    assert "authorization" not in sent.headers and "cookie" not in sent.headers
    assert sent.headers["accept"] == "text/html"
    policy = page.headers["content-security-policy"]
    assert policy.startswith("sandbox allow-scripts") and "allow-same-origin" not in policy
    assert "frame-ancestors 'self'" in policy
    assert "set-cookie" not in page.headers and "x-frame-options" not in page.headers
    assert page.headers["cache-control"] == "no-store" and page.headers["referrer-policy"] == "no-referrer"
    html = page.text
    bridge_tag = f'<script src="/live/{token}/__thoughts__/bridge.js" data-origin="{SITE}">'
    assert html.index(bridge_tag) < html.index("<title>")
    assert f'href="/live/{token}/style.css"' in html and f'src="/live/{token}/app.js"' in html
    assert f'href="/live/{token}/runs"' in html
    assert 'href="https://elsewhere.example.org/x"' in html and 'src="gb/plot.png"' in html
    # Its relative requests (the page's data) and its style sheets stay inside the view.
    rows = library.get(f"/live/{token}/gb/rows.json")
    assert rows.json() == {"rows": [1, 2]}
    assert str(library.upstream.requests[-1].url) == SITE + "/gb/rows.json"
    assert library.get(f"/live/{token}/style.css").text == f"body{{background:url(/live/{token}/bg.png)}}"
    bridge = library.get(f"/live/{token}/__thoughts__/bridge.js")
    assert bridge.headers["content-type"].startswith("text/javascript")
    assert b"thoughtsLivePage" in bridge.content
    assert library.get(f"/live/{token}").status_code == 200  # redirected to /live/<token>/


def test_the_page_may_send_forms_and_follow_its_redirects(library, auth_headers) -> None:
    token = view(library, auth_headers).json()["view"]
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    sent = library.post(f"/live/{token}/form", content=b"a=1", headers=form)
    assert sent.status_code == 200 and sent.json() == {"echo": "a=1"}
    assert library.options(f"/live/{token}/form").status_code == 204
    moved = library.get(f"/live/{token}/old", follow_redirects=False)
    assert moved.status_code == 302 and moved.headers["location"] == f"/live/{token}/new?x=1"
    away = library.get(f"/live/{token}/away", follow_redirects=False)
    assert away.headers["location"] == "https://elsewhere.example.org/"


def test_only_addresses_that_are_live_pages_of_the_library_are_viewed(library, auth_headers) -> None:
    refused = view(library, auth_headers, "https://box.example.ts.net:9999/")
    assert refused.status_code == 404 and refused.json()["error_code"] == "not_a_live_page"
    assert view(library, auth_headers, "https://other.example.ts.net:8771/").status_code == 404
    wrong = view(library, auth_headers, "ftp://box.example.ts.net/")
    assert wrong.json()["error_code"] == "invalid_live_page_address"
    assert library.post("/v1/live-pages/view", json={"url": ADDRESS}).status_code == 401
    # A live page of the Library on a host the server does not view for it.
    other = "https://elsewhere.example.org/dash"
    digest = upload(library, auth_headers, stub(other, "Dash").encode())
    path = FOLDER + "/tex/support/html/dash.html"
    assert change(library, auth_headers, (path, digest, None)).status_code == 200
    refused = view(library, auth_headers, other)
    assert refused.status_code == 403 and refused.json()["error_code"] == "live_page_host_not_allowed"
    # A host the server never shows is refused first: such an address is not offered to be added either.
    unknown = view(library, auth_headers, "https://unknown.example.org/")
    assert unknown.status_code == 403 and unknown.json()["error_code"] == "live_page_host_not_allowed"
    assert library.upstream.requests == []


def test_the_page_the_reader_opened_is_the_one_viewed(library, auth_headers) -> None:
    second = FOLDER + "/tex/support/html/runs-copy.html"
    digest = upload(library, auth_headers, stub(ADDRESS, "Training runs (copy)").encode())
    assert change(library, auth_headers, (second, digest, None)).status_code == 200
    assert view(library, auth_headers).json()["page"]["path"] == PAGE  # the first by path
    named = library.post("/v1/live-pages/view", headers=auth_headers, json={"url": ADDRESS, "path": second})
    assert named.json()["page"]["path"] == second
    elsewhere = library.post("/v1/live-pages/view", headers=auth_headers,
                             json={"url": ADDRESS, "path": "docs-x/a.html"})
    assert elsewhere.json()["page"]["path"] == PAGE


def test_a_view_that_ended_or_never_was_shows_a_sealed_message(library) -> None:
    gone = library.get("/live/" + "x" * 43 + "/")
    assert gone.status_code == 404 and "has ended" in gone.text
    assert "allow-same-origin" not in gone.headers["content-security-policy"]
    assert library.get("/live/short/").status_code == 404
    assert library.upstream.requests == []


def test_a_site_that_does_not_answer(library, auth_headers) -> None:
    def down(request):
        raise httpx.ConnectError("refused", request=request)
    library.app.state.live_page_transport = httpx.MockTransport(down)
    token = view(library, auth_headers).json()["view"]
    answer = library.get(f"/live/{token}/")
    assert answer.status_code == 502 and "did not answer" in answer.text


def test_views_are_off_without_allowed_hosts(auth_headers, settings) -> None:
    with TestClient(create_app(replace(settings, live_page_proxy_hosts=()))) as off:
        refused = off.post("/v1/live-pages/view", headers=auth_headers, json={"url": ADDRESS})
        assert refused.status_code == 403 and refused.json()["error_code"] == "live_page_views_off"


@pytest.fixture(autouse=True)
def fresh_checks():
    """Every test starts without remembered checks of the server's reach."""
    live_page_views.CHECKS.clear()
    yield
    live_page_views.CHECKS.clear()


def check(client, headers, urls):
    return client.post("/v1/live-pages/check", headers=headers, json={"urls": urls})


def test_the_server_says_whether_it_reaches_each_live_page(library, auth_headers) -> None:
    assert live_page_views.CHECK_CAPABILITY in library.get("/v1/health").json()["capabilities"]
    urls = [ADDRESS, ADDRESS + "#cell-3", "https://other.example.ts.net/"]
    answer = check(library, auth_headers, urls)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["views"] is True and [page["url"] for page in body["pages"]] == urls
    first, same, other = body["pages"]
    assert first["state"] == "answering" and first["status"] == 200 and first["checked_at"].endswith("Z")
    assert {key: same[key] for key in ("state", "status", "checked_at")} == {
        key: first[key] for key in ("state", "status", "checked_at")}
    assert other["state"] == "not_a_live_page" and other["checked_at"] is None
    assert len(library.upstream.requests) == 1, "one address without its fragment is asked once"
    asked = library.upstream.requests[0]
    assert asked.method == "GET" and str(asked.url) == ADDRESS
    assert check(library, auth_headers, [ADDRESS]).json()["pages"][0]["state"] == "answering"
    assert len(library.upstream.requests) == 1, "an answer is kept for a minute"
    assert library.post("/v1/live-pages/check", json={"urls": [ADDRESS]}).status_code == 401


@pytest.mark.parametrize(("site", "status", "detail"), [
    ("refused", None, "could not reach"),
    ("slow", None, "no answer within 5 seconds"),
    ("gateway", 502, "is not running"),
])
def test_a_live_page_the_server_does_not_reach(library, auth_headers, site, status, detail) -> None:
    def down(request):
        if site == "refused":
            raise httpx.ConnectError("refused", request=request)
        if site == "slow":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(502, content=b"bad gateway")
    library.app.state.live_page_transport = httpx.MockTransport(down)
    page = check(library, auth_headers, [ADDRESS]).json()["pages"][0]
    assert page["state"] == "not_answering" and page["status"] == status and detail in page["detail"], page


def test_a_site_that_answers_anything_but_a_gateway_error_is_reached(library, auth_headers) -> None:
    for path in ("/old", "/missing"):
        added = library.post("/v1/live-pages", headers=auth_headers,
                             json={"folder": FOLDER, "url": SITE + path, "title": path})
        assert added.status_code == 200, added.text
    pages = check(library, auth_headers, [SITE + "/old", SITE + "/missing"]).json()["pages"]
    assert [(page["state"], page["status"]) for page in pages] == [("answering", 302), ("answering", 404)]


def test_a_live_page_of_a_host_the_server_does_not_show(library, auth_headers) -> None:
    for url in ("http://localhost:8000/", "https://example.org/board"):
        added = library.post("/v1/live-pages", headers=auth_headers, json={"folder": FOLDER, "url": url})
        assert added.status_code == 200, added.text
    local, other = check(library, auth_headers, ["http://localhost:8000/", "https://example.org/board"]).json()[
        "pages"]
    assert local["state"] == "not_allowed"
    assert "localhost is the Thoughts server's own computer" in local["detail"]
    assert other["state"] == "not_allowed" and "does not show pages of example.org" in other["detail"]
    assert library.upstream.requests == [], "a host that is not allowed is never asked"


def test_live_page_checks_are_off_without_allowed_hosts(auth_headers, settings) -> None:
    with TestClient(create_app(replace(settings, live_page_proxy_hosts=()))) as off:
        assert live_page_views.CHECK_CAPABILITY not in off.get("/v1/health").json()["capabilities"]
        answer = check(off, auth_headers, [ADDRESS])
        assert answer.status_code == 200, answer.text
        assert answer.json() == {"views": False, "pages": [{
            "url": ADDRESS, "state": "views_off", "status": None, "checked_at": None,
            "detail": "This server does not show live pages of this Library."}]}


@pytest.mark.parametrize("urls", [[], [ADDRESS] * 51, ADDRESS, [1], None])
def test_a_check_asks_for_one_to_fifty_addresses(library, auth_headers, urls) -> None:
    refused = check(library, auth_headers, urls)
    assert refused.status_code == 422 and refused.json()["error_code"] == "invalid_request", refused.text


def test_checks_are_kept_a_minute_per_library() -> None:
    now = [100.0]
    checks = live_page_views.Checks(seconds=60, clock=lambda: now[0])
    checks.put("default", ADDRESS, {"state": "answering"})
    assert checks.get("default", ADDRESS) == {"state": "answering"}
    assert checks.get("sam", ADDRESS) is None
    now[0] += 61
    assert checks.get("default", ADDRESS) is None


def test_local_hosts() -> None:
    for host in ("localhost", "LOCALHOST.", "127.0.0.1", "::1", "0.0.0.0", "app.localhost"):
        assert live_page_views.is_local_host(host), host
    for host in ("box.example.ts.net", "localhost.example.org", "", None):
        assert not live_page_views.is_local_host(host), host


def test_an_address_is_added_as_a_live_page_once(html_pages, auth_headers) -> None:  # noqa: F811
    def add(body):
        return html_pages.post("/v1/live-pages", headers=auth_headers, json=body)
    request = {"folder": FOLDER, "url": ADDRESS + "?v=gb1", "title": "Training runs: GB1"}
    added = add(request)
    assert added.status_code == 200, added.text
    body = added.json()
    assert body["existing"] is False and body["path"] == FOLDER + "/tex/support/html/training-runs-gb1.html"
    assert body["link"] == "thoughts-html:" + body["path"] and body["page"]["live_url"] == ADDRESS + "?v=gb1"
    again = add({**request, "url": ADDRESS + "?v=gb1#x"})
    assert again.json()["existing"] is True and again.json()["path"] == body["path"]
    second = add({**request, "url": ADDRESS + "?v=gb2"})
    assert second.json()["path"].endswith("/training-runs-gb1-2.html")
    listed = html_pages.get("/v1/html-pages", headers=auth_headers).json()["pages"]
    assert {page["live_url"] for page in listed} == {ADDRESS + "?v=gb1", ADDRESS + "?v=gb2"}
    untitled = add({"folder": FOLDER, "url": SITE + "/board"})
    assert untitled.json()["page"]["title"] == "box.example.ts.net/board"
    for wrong, code in (({"folder": FOLDER, "url": "javascript:x"}, "invalid_live_page_address"),
                        ({"folder": "nowhere", "url": ADDRESS}, "invalid_folder"),
                        ({"url": ADDRESS}, "invalid_request")):
        refused = html_pages.post("/v1/live-pages", headers=auth_headers, json=wrong)
        assert refused.status_code == 422 and refused.json()["error_code"] == code, refused.text


def test_a_view_belongs_to_the_library_that_made_it() -> None:
    views = Views()
    mine = views.create("default", ADDRESS, PAGE, "a" * 64)
    theirs = views.create("sam", ADDRESS, PAGE, "a" * 64)
    assert views.library_of(mine.token) == "default" and views.library_of(theirs.token) == "sam"
    assert live_page_views.token_of_path(f"/live/{theirs.token}/gb/x.json") == theirs.token
    assert live_page_views.token_of_path("/live/../v1/agent-notes") is None


def test_the_router_sends_a_view_to_its_own_library(two_libraries) -> None:  # noqa: F811
    from thoughts_server.multi_library import LibraryRouter
    hosts = (("sam", ("*.example.ts.net",)),)
    libraries = [replace(item, live_page_proxy_hosts=hosts) for item in two_libraries]
    with TestClient(LibraryRouter(libraries, refresh_seconds=0)) as client:
        upstream = Upstream()
        for app in client.app.apps.values():
            app.state.live_page_transport = httpx.MockTransport(upstream)
        theirs = live_page_views.VIEWS.create("sam", ADDRESS, PAGE, "a" * 64)
        assert client.get(f"/live/{theirs.token}/gb/rows.json").json() == {"rows": [1, 2]}
        assert len(upstream.requests) == 1
        # A Library's app answers only its own views, whichever app a request reaches.
        with TestClient(client.app.apps["default"]) as default_app:
            refused = default_app.get(f"/live/{theirs.token}/gb/rows.json")
        assert refused.status_code == 404 and len(upstream.requests) == 1


def test_the_request_log_never_holds_a_view_token(library, auth_headers, caplog) -> None:
    token = view(library, auth_headers).json()["view"]
    with caplog.at_level("INFO"):
        library.get(f"/live/{token}/gb/rows.json")
        library.post(f"/live/{token}/form", content=b"x" * (11 * 1024 * 1024))  # refused by the guard: 413
    # The server's own log lines (the test client's HTTP library logs its requests too).
    logged = "\n".join(record.getMessage() for record in caplog.records
                       if not record.name.startswith("httpx"))
    assert "/live/<view>/gb/rows.json" in logged and token not in logged
    assert live_page_views.logged_path("/v1/health") == "/v1/health"


def test_views_end() -> None:
    now = [0.0]
    views = Views(seconds=10, limit=2, clock=lambda: now[0])
    first = views.create("default", ADDRESS, PAGE, "")
    assert views.get(first.token) == first
    now[0] = 11
    assert views.get(first.token) is None
    a, b, c = (views.create("default", ADDRESS, PAGE, "") for _ in range(3))
    assert views.get(a.token) is None and views.get(c.token) == c  # the oldest goes first


def test_hosts_and_addresses() -> None:
    parsed = parse_hosts('{"default": ["*.Example.ts.net.", "box"]}')
    assert parsed == {"default": ("*.example.ts.net", "box")}
    assert parse_hosts("") == {}
    assert parse_hosts("default=*.example.ts.net, box ; other=x.example") == {
        "default": ("*.example.ts.net", "box"), "other": ("x.example",)}
    for wrong in ('{"default": "box"}', '{"default": []}', "box", "=box", "default="):
        with pytest.raises(ValueError):
            parse_hosts(wrong)
    assert host_allowed("box.example.ts.net", ("*.example.ts.net",))
    assert not host_allowed("example.ts.net", ("*.example.ts.net",))
    assert not host_allowed("box.example.ts.net.evil.org", ("*.example.ts.net",))
    assert host_allowed("BOX", ("box",)) and not host_allowed(None, ("box",))
    assert origin_of("HTTPS://Box.Example.ts.net:443/x") == "https://box.example.ts.net"
    assert origin_of("http://[::1]:80/") == "http://[::1]" and origin_of("ftp://x/") is None
    pages = [{"path": "a", "live_url": SITE + "/"}, {"path": "b", "live_url": SITE + "/runs/"},
             {"path": "c", "live_url": "https://other.example.ts.net/"}]
    assert choose_page(pages, SITE + "/runs/7?x=1#y")["path"] == "b"
    assert choose_page(pages, SITE + "/gb/rows.json")["path"] == "a"
    assert choose_page(pages, "https://box.example.ts.net:8772/") is None


def test_an_absolute_address_of_the_site_is_rewritten_once() -> None:
    token = "t" * 43
    page = rewrite_html(b'<html><head></head><a href="https://s.example:1/a">x</a><a href="/b">y</a>'
                        b'<div style="background:url(\'/c.png\')"></div><a href="https://s.example:1">z</a>',
                        token, "https://s.example:1")
    assert page.count(b"/live/" + token.encode() + b"/live/") == 0
    base = b'href="/live/' + token.encode()
    assert base + b'/a"' in page and base + b'/b"' in page
    assert b"url('/live/" + token.encode() + b"/c.png')" in page
    assert b'href="/live/' + token.encode() + b'/"' in page
    assert rewrite_html(b"<p>no head</p>", token, "https://s.example:1").startswith(b"<script src=")


WEB = Path(live_page_views.__file__).with_name("web") / "js"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
@pytest.mark.parametrize(("search", "hash_", "address", "route"), [
    ("?url=" + quote("https://box.example.ts.net:8771/?v=gb1#cell", safe=""), "",
     "https://box.example.ts.net:8771/?v=gb1#cell", "/app/#/library"),
    ("?" + SITE + "/?v=gb1", "#", SITE + "/?v=gb1#", "/app/#/library"),
    ("?" + SITE + "/", "#/notes", SITE + "/", "/app/#/notes"),
    ("?https%3A%2F%2Fhost%2Fx", "", "https://host/x", "/app/#/library"),
    ("?invite=abc", "", None, None),
    ("", "", None, None),
])
def test_an_app_link_names_the_live_page_to_open(search, hash_, address, route) -> None:
    """/app/?url=<address>, or /app/?<address> as typed: kept for after the sign-in, off the address bar."""
    script = f"""
const mem = new Map();
globalThis.sessionStorage = globalThis.localStorage = {{ getItem: (k) => mem.get(k) ?? null,
  setItem: (k, v) => mem.set(k, String(v)), removeItem: (k) => mem.delete(k) }};
globalThis.window = globalThis; globalThis.addEventListener = () => {{}};
globalThis.document = {{ addEventListener() {{}}, getElementById() {{ return null; }} }};
let replaced = null;
globalThis.history = {{ replaceState: (_s, _t, url) => {{ replaced = url; }} }};
globalThis.location = {{ search: {json.dumps(search)}, hash: {json.dumps(hash_)}, pathname: "/app/" }};
const live = await import({json.dumps((WEB / "live-view.js").as_uri())});
live.takeAddressFromLink();
process.stdout.write(JSON.stringify([mem.get("thoughts.web.live_page_open") ?? null, replaced]));
"""
    done = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True,
                          timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [address, route]


def test_the_web_app_shows_live_pages_through_the_server_sealed_off(client) -> None:
    view_js = client.get("/app/js/live-view.js").text
    # The server's sandbox header seals the page; the frame adds no attribute that could loosen it.
    assert 'h("iframe", { class: "html-page-frame", title, referrerpolicy: "no-referrer" })' in view_js
    assert "allow-same-origin" not in live_page_views.SANDBOX_POLICY
    assert "event.source !== frame.contentWindow" in view_js  # only the frame's own messages
    assert '"/v1/live-pages/view"' in view_js and 'view: "html_attachment"' in view_js
    pages_js = client.get("/app/js/html-pages.js").text
    assert "await liveViewsAvailable()" in pages_js and "openLiveView(url.href" in pages_js
    main_js = client.get("/app/js/main.js").text
    assert "takeAddressFromLink();" in main_js and "openPendingAddress()" in main_js
    bridge = (Path(live_page_views.__file__).with_name("live_page_bridge.js")).read_text()
    assert 'event.data.type === "clear"' in bridge and "postMessage" in bridge

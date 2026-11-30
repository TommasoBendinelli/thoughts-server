# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Live HTML pages and snapshots (protocol/html-live-pages.md): checks and the folder's page listing."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from test_html_pages import FOLDER, HTML, PAGE, change, pages, sha, upload  # noqa: F401  (the fixture)

from thoughts_server import html_live_pages
from thoughts_server.html_attachments import MANIFEST, materialize
from thoughts_server.html_live_pages import LivePageError, address_problem, check_page, page_facts, stub
from thoughts_server.html_pages import check_live_page
from thoughts_server.models import BuildInputSnapshot

ROOT = Path(__file__).resolve().parents[1]
ADDRESS = "http://localhost:18770/"
STUB = stub(ADDRESS, "Training curves").encode()
SNAPSHOT = ("<!doctype html><html><head><meta charset=utf-8>"
            "<style>" + "body{margin:0}" * 2000 + "</style>"
            f'<meta name="thoughts-live-source" content="{ADDRESS}">'
            '<meta name="thoughts-snapshot-at" content="2026-11-19T13:05:00Z"><title>Training curves</title></head>'
            "<body><p>Snapshot of http://localhost:18770/, 19 Nov 2026 14:05</p>"
            '<img src="data:image/png;base64,iVBORw0KGgo="></body></html>').encode()


def test_health_and_ready_advertise_live_pages(client) -> None:
    for path in ("/v1/health", "/v1/ready"):
        assert "html_live_pages_v1" in client.get(path).json()["capabilities"]


def test_the_stub_is_the_one_of_the_protocol() -> None:
    text = (ROOT / "protocol/html-live-pages.md").read_text(encoding="utf-8")
    example = re.search(r"```html\n(.*?)```", text, re.DOTALL).group(1)
    assert STUB.decode() == example
    assert len(STUB) <= html_live_pages.MAX_STUB_BYTES
    check_page(STUB)
    assert page_facts(STUB) == {"live_url": ADDRESS}
    escaped = stub("https://thoughts.example.org/runs?a=1&b=<2>", 'Runs "now" & <then>')
    assert 'content="https://thoughts.example.org/runs?a=1&amp;b=&lt;2&gt;"' in escaped
    assert "<title>Runs &quot;now&quot; &amp; &lt;then&gt;</title>" in escaped
    assert page_facts(escaped.encode()) == {"live_url": "https://thoughts.example.org/runs?a=1&b=<2>"}
    # A long address with many escaped characters is not repeated as the link's text.
    long = "https://thoughts.example.org/q?" + "&x=1" * 500
    assert address_problem(long) is None and len(stub(long, "Long").encode()) <= html_live_pages.MAX_STUB_BYTES
    with pytest.raises(ValueError, match="title"):
        stub(ADDRESS, " ")
    with pytest.raises(ValueError, match="http or https"):
        stub("ftp://thoughts.example.org/", "Runs")


@pytest.mark.parametrize("address", [
    "http://localhost:18770/", "https://thoughts.example.org/runs/7?metric=loss#last", "http://10.0.0.7:8080",
    "http://[::1]:9000/", "HTTPS://Thoughts.Example.org/", "http://thoughts.example.org/größe",
])
def test_addresses_of_any_host(address) -> None:
    assert address_problem(address) is None


@pytest.mark.parametrize(("address", "reason"), [
    ("", "absolute http or https"), ("/runs/7", "absolute http or https"), ("localhost:18770", "absolute http or https"),
    ("ftp://thoughts.example.org/", "absolute http or https"), ("javascript:alert(1)", "absolute http or https"),
    ("http:/thoughts.example.org/", "absolute http or https"), ("http://", "names a host"),
    ("http://alex:pa55word@thoughts.example.org/", "no user name or password"),
    ("http://@thoughts.example.org/", "no user name or password"),
    ("http://thoughts.example.org:99999/", "invalid port"), ("http://thoughts.example.org:port/", "invalid port"),
    ("http://thoughts.example.org/a b", "no spaces"), (" http://thoughts.example.org/", "no spaces"),
    ("http://thoughts.example.org/\n", "no spaces"), ("http:\\\\thoughts.example.org\\", "backslashes"),
    ("http://[::1/", "absolute http or https"), ("http://thoughts.example.org/" + "a" * 2048, "at most 2048"),
])
def test_addresses_that_are_refused(address, reason) -> None:
    problem = address_problem(address)
    assert problem is not None and reason in problem
    assert "pa55word" not in problem


def test_a_live_page_is_added_and_listed_with_its_address(pages, auth_headers) -> None:  # noqa: F811
    digest = upload(pages, auth_headers, STUB)
    response = change(pages, auth_headers, (PAGE, digest, None))
    assert response.status_code == 200, response.text
    record = {"path": PAGE, "folder": FOLDER, "sha256": digest, "size_bytes": len(STUB), "live_url": ADDRESS,
              "title": "Training curves"}
    assert response.json()["pages"] == [record]
    assert pages.get("/v1/html-pages", headers=auth_headers).json() == {"pages": [record]}
    assert pages.get(f"/v1/html-pages?folder={FOLDER}", headers=auth_headers).json() == {
        "pages": [record], "unlisted_pages": []}


def test_a_snapshot_replaces_the_stub_and_is_an_ordinary_page(pages, auth_headers, settings, tmp_path) -> None:  # noqa: F811
    """Take Snapshot: the stub becomes an embedded page at the same path; Go Live Again: back to the stub."""
    from types import SimpleNamespace

    from thoughts_server.builds import _lacks_listed_pages
    live = upload(pages, auth_headers, STUB)
    assert change(pages, auth_headers, (PAGE, live, None)).status_code == 200
    # Every PDF of the folder carries the stub like any page.
    workspace = tmp_path / "render"
    (workspace / FOLDER / "tex/support").mkdir(parents=True)
    (workspace / FOLDER / MANIFEST).write_bytes((settings.worktree_root / FOLDER / MANIFEST).read_bytes())
    materialize(pages.app.state.object_store, workspace, FOLDER)
    assert (workspace / PAGE).read_bytes() == STUB
    assert len(SNAPSHOT) > html_live_pages.MAX_STUB_BYTES
    snapshot = upload(pages, auth_headers, SNAPSHOT)
    replaced = change(pages, auth_headers, (PAGE, snapshot, live))
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["pages"] == [{"path": PAGE, "folder": FOLDER, "sha256": snapshot, "size_bytes": len(SNAPSHOT),
                                         "snapshot_of": ADDRESS, "snapshot_at": "2026-11-19T13:05:00Z",
                                         "title": "Training curves"}]
    # A PDF built with the stub is out of date once the snapshot replaced it, as for any changed page.
    built = SimpleNamespace(project=FOLDER, metadata_json={"source_resources": [
        {"kind": "html_attachment", "path": PAGE, "sha256": live, "object_sha256": live, "size_bytes": len(STUB)}]})
    with pages.app.state.database.session_factory() as session:
        assert _lacks_listed_pages(session, built, pages.app.state.object_store)
    again = change(pages, auth_headers, (PAGE, live, snapshot))
    assert again.status_code == 200 and again.json()["pages"][0]["live_url"] == ADDRESS
    # An embedded page names neither.
    plain = upload(pages, auth_headers)
    assert "live_url" not in change(pages, auth_headers, (PAGE, plain, live)).json()["pages"][0]


@pytest.mark.parametrize(("html", "reason"), [
    (STUB.replace(b"</body>", b"<p>" + b"x" * 9000 + b"</p></body>"), "at most 8192 bytes"),
    (STUB.replace(ADDRESS.encode(), b"ftp://thoughts.example.org/"), "absolute http or https"),
    (STUB.replace(ADDRESS.encode(), b"http://alex:pa55word@thoughts.example.org/"), "no user name or password"),
    (STUB.replace(b"</body>", b"<script>fetch('/')</script></body>"), "<script>"),
    (STUB.replace(b"<body>", b"<body onload=\"go()\">"), "onload"),
    (STUB.replace(b"<p>Live", b"<p><a href=' javascript:go()'>x</a>Live"), "javascript:"),
    (STUB.replace(b"</body>", b"<iframe srcdoc='x'></iframe></body>"), "<iframe>"),
    (STUB.replace(b"<title>", b'<meta name="thoughts-live-page" content="https://thoughts.example.org/"><title>'),
     "one address"),
    (b'<!doctype html><meta content="http://localhost:1/" NAME="Thoughts-Live-Page"><script>1</script>', "<script>"),
])
def test_malformed_stubs_are_refused(pages, auth_headers, html, reason) -> None:  # noqa: F811
    refused = change(pages, auth_headers, (PAGE, upload(pages, auth_headers, html), None))
    assert refused.status_code == 422, refused.text
    assert refused.json()["error_code"] == "invalid_html_page" and reason in refused.json()["detail"]
    assert PAGE in refused.json()["detail"] and "pa55word" not in refused.json()["detail"]
    assert pages.get("/v1/html-pages", headers=auth_headers).json() == {"pages": []}


def test_an_unlisted_live_page_is_listed_with_its_address(pages, auth_headers) -> None:  # noqa: F811
    store = pages.app.state.object_store
    path = FOLDER + "/tex/support/html/curves.html"
    with pages.app.state.database.session_factory() as session:
        record = store.put_bytes(session, STUB, "text/html")
        manifest = store.put_bytes(session, json.dumps(["concepts.pdf"]).encode(), "application/json")
        session.add(BuildInputSnapshot(sha256=sha(b"concepts.pdf"), target="concepts.pdf", project=FOLDER,
                                       discovery_policy="source-closure-v2", manifest_object_sha256=manifest.sha256,
                                       created_by="test-device", entries_json=[
                                           {"path": path, "sha256": record.sha256, "size_bytes": len(STUB),
                                            "media_type": "text/html", "role": "asset"}]))
        session.commit()
    listed = pages.get(f"/v1/html-pages?folder={FOLDER}", headers=auth_headers).json()
    assert listed["unlisted_pages"] == [{"path": path, "folder": FOLDER, "sha256": sha(STUB), "size_bytes": len(STUB),
                                         "targets": ["concepts.pdf"], "live_url": ADDRESS, "title": "Training curves"}]


def test_what_a_page_says_about_itself(tmp_path) -> None:
    assert page_facts(HTML) == {} and page_facts(b"") == {}
    assert page_facts(SNAPSHOT) == {"snapshot_of": ADDRESS, "snapshot_at": "2026-11-19T13:05:00Z"}
    assert page_facts(b'<meta name="thoughts-live-source" content="http://localhost:1/">') == {
        "snapshot_of": "http://localhost:1/", "snapshot_at": None}
    # An address in text, a script or another attribute is not a meta element.
    assert page_facts(b"<p>name=thoughts-live-page content=http://localhost:1/</p>") == {}
    assert page_facts(b'<meta property="thoughts-live-page" content="http://localhost:1/">') == {}
    # A meta element whose address is not valid makes no live page in the listing.
    assert page_facts(b'<meta name="thoughts-live-page" content="file:///etc/passwd">') == {}
    # Embedded pages, snapshots included, are not checked.
    check_page(HTML)
    check_page(SNAPSHOT + b"<script>1</script>")
    # A large page is read from the disk memory-mapped; a live page's meta element in it is found.
    large = tmp_path / "large.html"
    large.write_bytes(b"<!doctype html><head><style>" + b"p{}" * 3_000_000 + b"</style></head><body>x</body>")
    check_live_page(large)
    large.write_bytes(large.read_bytes() + STUB)
    with pytest.raises(LivePageError, match="at most 8192 bytes"):
        check_live_page(large)


def test_the_web_app_opens_a_live_page_in_a_new_tab_after_asking(client) -> None:
    """protocol/web-app.md, HTML pages: the app's policy forbids framing another origin."""
    script = client.get("/app/js/html-pages.js")
    assert script.status_code == 200 and script.headers["content-type"].startswith("text/javascript")
    assert "This page loads ${url.origin} from the network. Open it?" in script.text
    assert 'target: "_blank", rel: "noopener noreferrer"' in script.text and "Opened in a new tab" in script.text
    assert 'sandbox: ""' in script.text  # embedded pages and snapshots run no scripts here
    assert "onLink: (href) => openPageLink(" in client.get("/app/js/library.js").text
    assert "frame-src" not in client.get("/app/").headers["content-security-policy"]


def test_a_page_is_listed_with_its_title() -> None:
    """The Library lists a folder's web pages by their titles, as the desktop app does (30 Nov 2026)."""
    from thoughts_server.html_pages import page_title
    assert page_title(HTML) == "IRT" and page_title(STUB) == "Training curves"
    assert page_title(b"<!doctype html><p>No title</p>") is None and page_title(b"") is None
    assert page_title(b"<TITLE lang=en>\n  Denoising &amp; noise\n in 2D </TITLE>") == "Denoising & noise in 2D"
    assert page_title(b"<title></title><title>Second</title>") is None
    assert page_title("<title>Caf\u00e9 \u2014 notes</title>".encode()) == "Caf\u00e9 \u2014 notes"
    assert page_title(b"<title>" + b"a" * 500 + b"</title>") == "a" * html_live_pages.MAX_TITLE_CHARS
    # Only the head of a large page is read.
    assert page_title(b"<p>" + b"x" * (256 * 1024) + b"</p><title>Late</title>") is None
    # Unclosed: the rest of what is read.
    assert page_title(b"<title>Open ended") == "Open ended"

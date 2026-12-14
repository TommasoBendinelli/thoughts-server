# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Open in Thoughts Desktop on the PDF viewer bar of Thoughts Web (web/js/desktop-link.js, library.js):
the thoughts:// page link it makes, run with Node, is the one the Mac and Windows apps open and the
server's Open in Thoughts page (GET /open/document/{id}) offers. The button itself is checked in a
browser by tests/desktop_link_browser.cjs."""

from __future__ import annotations

import html
import json
import shutil
import subprocess

import pytest

from thoughts_server import api

DESKTOP_LINK_JS = api.WEB_ROOT / "js" / "desktop-link.js"
LIBRARY_JS = api.WEB_ROOT / "js" / "library.js"

DOCUMENT_ID = "0190a000-0000-4000-8000-00000000000d"
SHA = "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")


def run_node(expression: str, data: object = None):
    """Evaluates `expression` with `desktop` (desktop-link.js) imported and `data` given; returns its JSON."""
    script = (
        f"const desktop = await import({json.dumps(DESKTOP_LINK_JS.as_uri())});\n"
        f"const data = {json.dumps(data)};\n"
        f"process.stdout.write(JSON.stringify({expression}));\n"
    )
    done = subprocess.run(
        ["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60,
        check=False, env={"PATH": shutil.which("node").rsplit("/", 1)[0]},
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def link(**state):
    return run_node("desktop.desktopDocumentLink(data)", state)


@needs_node
def test_the_link_names_the_document_the_page_on_screen_and_the_pdf():
    assert link(documentId=DOCUMENT_ID, pdfSha256=SHA, page=2) == (
        f"thoughts://open/document/{DOCUMENT_ID}?page=2&first=1&version={SHA}"
    )


@needs_node
def test_ids_and_hashes_are_written_in_lower_case_as_the_apps_read_them():
    assert link(documentId=f" {DOCUMENT_ID.upper()} ", pdfSha256=SHA.upper(), page=7) == (
        f"thoughts://open/document/{DOCUMENT_ID}?page=7&first=1&version={SHA}"
    )


@needs_node
@pytest.mark.parametrize(("page", "shown"), [(None, 1), (0, 1), (-3, 1), ("x", 1), (3.7, 3), ("12", 12),
                                             (10**12, 2147483647)])
def test_a_page_that_is_no_whole_number_of_at_least_one_is_page_one(page, shown):
    assert link(documentId=DOCUMENT_ID, pdfSha256=SHA, page=page).split("?page=")[1].split("&")[0] == str(shown)


@needs_node
@pytest.mark.parametrize(("document_id", "sha"), [
    (None, SHA),
    ("", SHA),
    ("not-a-uuid", SHA),
    # The apps take UUIDs of versions 1-5 with the RFC 4122 variant only.
    ("0190a000-0000-0000-8000-00000000000d", SHA),
    ("0190a000-0000-4000-c000-00000000000d", SHA),
    (f"{DOCUMENT_ID}/../x", SHA),
    (DOCUMENT_ID, None),
    (DOCUMENT_ID, SHA[:63]),
    (DOCUMENT_ID, SHA[:63] + "g"),
])
def test_without_a_document_id_and_pdf_hash_there_is_no_link(document_id, sha):
    assert link(documentId=document_id, pdfSha256=sha, page=1) is None


@needs_node
@pytest.mark.parametrize("page", [1, 4, 2147483647])
def test_the_servers_open_in_thoughts_page_offers_the_same_link(client, page):
    made = link(documentId=DOCUMENT_ID, pdfSha256=SHA, page=page)
    response = client.get(made.replace("thoughts://open/document/", "/open/document/", 1))
    assert response.status_code == 200, response.text
    assert f'href="{html.escape(made, quote=True)}"' in response.text


def test_the_viewer_bar_carries_the_link_next_to_zoom():
    source = LIBRARY_JS.read_text(encoding="utf-8")
    assert 'import { desktopLinkButton } from "./desktop-link.js";' in source
    assert "zoomOut, zoomIn, desktop.element);" in source
    # The page on screen when it changes, the document's id and PDF once they are known.
    assert "desktop.update();" in source.split("const showPage")[1].split("};")[0]
    assert "page: viewer?.currentPage || startPage" in source

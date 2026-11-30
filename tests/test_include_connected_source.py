# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""include_source for a connected folder's Markdown and LaTeX files (agents' add-document).

The desktop's Manage documents declares any Markdown file and any complete LaTeX file of a
connected folder (DocumentBuildSelection::candidates). The server's include_source now offers
the same, so an agent can make an existing file of a Project's folder one of its documents.
"""
import hashlib
import uuid

import pytest
from test_source_document_moves import _project as configured
from test_source_document_moves import _put, library  # noqa: F401

from thoughts_server import project_configuration as pc
from thoughts_server.library_projects import catalogue, desktop_markdown_output, mutate
from thoughts_server.models import DocumentIdentity

KEY = "new:0190a000-0000-7000-8000-0000000000e7"
FOLDER = "docs-2025-alex-d15b71"
DECK = "markdown/source/weekly/2026.11.26 Update.md"
EXISTING = "markdown/source/weekly/2026.11.05 Update.md"
LATEX = "\\documentclass{beamer}\n\\begin{document}\nSlides.\n\\end{document}\n"


@pytest.fixture
def eth(library):
    """A Project (configuration v5) with one connected folder that already has a deck."""
    session, store, root = library
    existing = str(uuid.uuid4())
    for path, content in {
        f"{FOLDER}/{EXISTING}": "# 5 November\n",
        f"{FOLDER}/{DECK}": "# 26 November\n",
        f"{FOLDER}/notes/loose.md": "# Loose\n",
        f"{FOLDER}/slides/talk.tex": LATEX,
        f"{FOLDER}/slides/fragment.tex": "\\section{Only a fragment}\n",
        f"{FOLDER}/scratch/private.md": "# Ignored\n",
        f"{FOLDER}/.ThoughtIgnore": ".git/\nscratch/\n",
        f"{FOLDER}/notes/readme.txt": "Not a document.\n",
        "docs-other/markdown/source/a.md": "# Another folder\n",
    }.items():
        _put(session, store, root, path, content)
    configured(session, store, root, KEY, "Lab", FOLDER, [(EXISTING, existing)])
    session.commit()
    return existing


def _include(library, source_file, **extra):
    session, store, root = library
    revision = _entry(catalogue(session, root, store))["revision"]
    request = {"action": "include_source", "operation_id": str(uuid.uuid4()), "project_id": KEY,
               "base_revision": revision, "source_file": source_file, **extra}
    return request, mutate(session, store, root, request)


def _entry(result):
    return next(p for p in result["projects"] if p["id"] == KEY)


def _declared(library, relative):
    session, store, _ = library
    value = pc.canonical_for_project(session, store, KEY)
    folder_id = next(f["folder_id"] for f in value["source_folders"] if f["path"] == FOLDER)
    found = [d for d in value["documents"] if d["source"] == {"folder_id": folder_id, "path": relative}]
    return (found[0], value.get("rendering", {}).get(found[0]["document_id"])) if found else (None, None)


def test_a_markdown_deck_of_a_connected_folder_becomes_a_document(library, eth):
    session, store, _ = library
    document_id = str(uuid.uuid4())
    request, result = _include(library, f"{FOLDER}/{DECK}", new_document_id=document_id)
    declared, rendering = _declared(library, DECK)
    assert declared == {"document_id": document_id, "format": "markdown", "included": True,
                        "source": declared["source"]}
    # The PDF name the Mac's Manage documents gives this deck.
    assert rendering == {"output": "document_395e691c8b91619c22f4.pdf"}
    assert desktop_markdown_output(DECK) == "document_395e691c8b91619c22f4.pdf"
    listed = {d["source_file"]: d for d in _entry(result)["documents"]}
    assert listed[f"{FOLDER}/{DECK}"]["document_id"] == document_id
    assert listed[f"{FOLDER}/{DECK}"]["filename"] == "document_395e691c8b91619c22f4.pdf"
    assert listed[f"{FOLDER}/{DECK}"]["name"] == "2026.11.26 Update"
    # The document the folder had is untouched, and the identity is registered for the PDF.
    assert _declared(library, EXISTING)[0]["document_id"] == eth
    identity = session.get(DocumentIdentity, document_id)
    assert identity.filename == "document_395e691c8b91619c22f4.pdf"
    assert identity.source_path == f"{FOLDER}/{DECK}"
    # A retry is answered from the receipt; including it again declares nothing twice.
    assert mutate(*library, request) == result
    _include(library, f"{FOLDER}/{DECK}", new_document_id=str(uuid.uuid4()))
    assert _declared(library, DECK)[0]["document_id"] == document_id
    value = pc.canonical_for_project(session, store, KEY)
    assert [d["source"]["path"] for d in value["documents"]].count(DECK) == 1


def test_markdown_outside_markdown_source_is_named_by_its_folder_path(library, eth):
    _include(library, f"{FOLDER}/notes/loose.md")
    declared, rendering = _declared(library, "notes/loose.md")
    assert declared["format"] == "markdown" and declared["included"] is True
    expected = "document_" + hashlib.sha256(b"folder:notes/loose.md").hexdigest()[:20] + ".pdf"
    assert rendering == {"output": expected}
    # Without new_document_id the server names the document.
    assert uuid.UUID(declared["document_id"]).version == 4


def test_a_complete_latex_file_is_still_declared_from_its_own_directory(library, eth):
    _include(library, f"{FOLDER}/slides/talk.tex", new_document_id=str(uuid.uuid4()))
    declared, rendering = _declared(library, "slides/talk.tex")
    assert declared["format"] == "latex" and rendering == {"working_directory": "slides"}


@pytest.mark.parametrize("source_file, message", [
    (f"{FOLDER}/slides/fragment.tex", "Choose a complete LaTeX document with a document class"),
    (f"{FOLDER}/scratch/private.md", "excluded by the folder's .ThoughtIgnore"),
    (f"{FOLDER}/notes/readme.txt", "Choose a source document in this project"),
    (f"{FOLDER}/notes/missing.md", "Choose a source document in this project"),
    ("docs-other/markdown/source/a.md", "Choose a source document in this project"),
    (f"{FOLDER}/../docs-other/markdown/source/a.md", "Choose a source document in this project"),
    ("", "Choose a source document in this project"),
])
def test_what_manage_documents_would_not_offer_is_refused(library, eth, source_file, message):
    session, store, _ = library
    before = pc.canonical_for_project(session, store, KEY)
    with pytest.raises(ValueError, match=message):
        _include(library, source_file)
    session.rollback()  # as the API does for a refused change
    assert pc.canonical_for_project(session, store, KEY) == before


def test_a_symbolic_link_is_refused(library, eth):
    _, _, root = library
    (root / FOLDER / "markdown/source/link.md").symlink_to(root / FOLDER / DECK)
    with pytest.raises(ValueError, match="Choose a source document in this project"):
        _include(library, f"{FOLDER}/markdown/source/link.md")

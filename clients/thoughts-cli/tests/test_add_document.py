# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""add-document: an existing file of a Project's folder becomes one of its documents, against fakeserver.py.

The production case (26 Nov 2026): an agent wrote a slide deck into the Lab Project's connected folder
docs-2025-alex-d15b71, beside decks the Mac had made documents; only the Mac's Manage documents
could tick it.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime

import pytest
from fakeserver import FakeApi, FakeServer, HttpFake
from test_client import CONVERSATION, run_cli

from thoughts_cli import build_inputs, existing_documents
from thoughts_cli.client import ThoughtsClient

NOW = datetime(2026, 11, 26, 11, 0, 0, tzinfo=UTC)
PROJECT = "new:93a74cd5-5c15-49de-b037-f0cc032981ea"
DEFAULT = ".thoughts/projects/" + hashlib.sha256(PROJECT.encode()).hexdigest() + "/default"
FOLDER = "docs-2025-alex-d15b71"
DECK = f"{FOLDER}/markdown/source/weekly/2026.11.26 Update.md"
EARLIER = "markdown/source/weekly/2026.11.05 Update.md"
FIGURE = b"\x89PNG a figure of the decks"
BEAMER = "\\documentclass{beamer}\n\\begin{document}\n\\begin{frame}Slides\\end{frame}\n\\end{document}\n"


def sha(data: str | bytes) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


@pytest.fixture
def server() -> FakeServer:
    fake = FakeServer()
    fake.add_project(PROJECT, "Lab", folders=(FOLDER,))
    return fake


@pytest.fixture
def client(server, tmp_path) -> ThoughtsClient:
    api = FakeApi(server)
    return ThoughtsClient("http://fake", api.token, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                          now=lambda: NOW, api=api)


def figure(server) -> dict:
    digest = server.add_object(FIGURE, "image/png")
    return {"path": f"{FOLDER}/markdown/assets/fig.png", "sha256": digest, "size_bytes": len(FIGURE),
            "media_type": "image/png", "role": "asset"}


def mac_deck(server, relative=EARLIER) -> str:
    """A deck the Mac made a document, with the folder's build inputs it published; its PDF."""
    server.seed(f"{FOLDER}/{relative}", "# 5 November\n\n![Figure](../../assets/fig.png)\n")
    server.declare(PROJECT, relative, folder=FOLDER)
    target = server.target_of(PROJECT, relative, FOLDER)
    server.put_snapshot(target, FOLDER, [figure(server)])
    return target


def add(source=DECK, **extra) -> dict:
    return {"command": "add-document", "project": "Lab", "source": source, "request_id": str(uuid.uuid4()), **extra}


def latest(server, target) -> dict:
    return server.snapshots[server.latest_snapshots[target]]


def test_the_agents_deck_becomes_a_document_with_the_folders_build_inputs(server, client) -> None:
    earlier = mac_deck(server)
    server.seed(DECK, "# 26 November\n\n![Figure](../../assets/fig.png)\n")
    request = add(conversation_id=CONVERSATION)
    result = client.run(request)
    assert result["accepted"] is True and result["state"] == "document_added", result
    assert (result["published"], result["folder"], result["format"]) == (True, FOLDER, "markdown")
    # The name the Mac's Manage documents gives the deck's PDF (the production one).
    assert result["filename"] == "document_395e691c8b91619c22f4.pdf"
    assert result["name"] == "2026.11.26 Update"
    # One include_source, with the client's document identity; the file itself is never written.
    (change,) = server.library_changes
    assert change["action"] == "include_source" and change["source_file"] == DECK
    assert change["new_document_id"] == result["document_id"] and change["base_revision"] == 0
    assert server.published == []
    # The PDF's build inputs: the folder's, as the Mac published them for the other deck.
    inputs = latest(server, result["filename"])
    assert inputs["project"] == FOLDER and inputs["entries"] == latest(server, earlier)["entries"]
    assert result["build_inputs"]["status"] == "published" and result["build_inputs"]["entries"] == 1
    assert server.render_checks and result["render_check"]["status"] == "building"
    # A retry answers from the record and sends nothing.
    replay = client.run(request)
    assert replay["replayed"] is True and replay["document_id"] == result["document_id"]
    assert len(server.library_changes) == 1 and len(server.snapshot_posts) == 1


def test_a_connected_folders_document_declares_the_projects_imported_pdfs(server, client) -> None:
    paper = server.add_pdf(PROJECT, "Paper_93a74cd5.pdf", b"%PDF-paper")
    server.add_pdf(PROJECT, "Unselected_93a74cd5.pdf", b"%PDF-other", included=False)
    mac_deck(server)
    server.seed(DECK, "# 26 November\n")
    result = client.run(add())
    assert result["accepted"] is True, result
    entries = {entry["path"]: entry for entry in latest(server, result["filename"])["entries"]}
    # As the desktop declares them for every folder: external_pdf at the default folder's path.
    assert set(entries) == {f"{FOLDER}/markdown/assets/fig.png", f"{DEFAULT}/Paper_93a74cd5.pdf"}
    assert entries[f"{DEFAULT}/Paper_93a74cd5.pdf"]["role"] == "external_pdf"
    assert entries[f"{DEFAULT}/Paper_93a74cd5.pdf"]["sha256"] == paper["sha256"]


def test_a_title_is_given_with_rename_document(server, client) -> None:
    mac_deck(server)
    server.seed(DECK, "# 26 November\n")
    result = client.run(add(name="Research update, 26 November"))
    assert result["state"] == "document_added" and result["name"] == "Research update, 26 November", result
    assert [change["action"] for change in server.library_changes] == ["include_source", "rename_document"]


def test_a_declared_unpublished_document_is_published_after_its_inputs(server, client) -> None:
    """The unticked row Manage documents shows for a declaration with included false."""
    mac_deck(server)
    server.seed(DECK, "# 26 November\n")
    document_id = server.declare(PROJECT, DECK[len(FOLDER) + 1:], included=False, folder=FOLDER)
    result = client.run(add())
    assert result["state"] == "document_added" and result["published"] is True, result
    assert result["document_id"] == document_id
    (change,) = server.library_changes
    assert change == {**change, "action": "set_document_published", "document_id": document_id, "published": True}
    assert server.snapshot_posts[0]["target"] == result["filename"]


def test_an_existing_document_is_left_as_it_is(server, client) -> None:
    mac_deck(server)
    result = client.run(add(source=f"{FOLDER}/{EARLIER}"))
    assert result["accepted"] is True and result["state"] == "already_a_document", result
    assert result["published"] is True and "render_check" not in result
    assert server.library_changes == [] and server.snapshot_posts == []
    renamed = client.run(add(source=f"{FOLDER}/{EARLIER}", name="Research update, 5 November"))
    assert renamed["state"] == "document_renamed" and renamed["name"] == "Research update, 5 November"
    assert [change["action"] for change in server.library_changes] == ["rename_document"]


def test_a_removed_document_gets_its_identity_back(server, client) -> None:
    mac_deck(server)
    server.seed(DECK, "# 26 November\n")
    identity = str(uuid.uuid4())
    server.projects[PROJECT]["removed_identities"] = {DECK: identity}
    result = client.run(add())
    assert result["document_id"] == identity and server.library_changes[0]["new_document_id"] == identity


def test_a_default_folder_file_becomes_a_document(server, client) -> None:
    server.seed(f"{DEFAULT}/notes/thesis.tex", BEAMER)
    result = client.run(add(source=f"{DEFAULT}/notes/thesis.tex"))
    assert result["accepted"] is True and result["state"] == "document_added", result
    assert result["filename"] == build_inputs.legacy_output(DEFAULT, "notes/thesis.tex")
    assert latest(server, result["filename"])["project"] == DEFAULT


def test_nothing_changes_when_the_folder_has_no_build_inputs_yet(server, client) -> None:
    """Only the Mac knows which files of a folder are build inputs."""
    server.seed(DECK, "# 26 November\n")
    refused = client.run(add())
    assert refused["accepted"] is False and refused["error_code"] == "unsupported_document", refused
    assert "Manage documents" in refused["message"]
    assert server.library_changes == [] and server.snapshot_posts == []
    # Also for a declared, unpublished one: it stays unpublished.
    server.declare(PROJECT, DECK[len(FOLDER) + 1:], included=False, folder=FOLDER)
    assert client.run(add())["error_code"] == "unsupported_document"
    assert server.library_changes == []


def test_the_servers_refusal_is_reported_and_nothing_changes(server, client) -> None:
    mac_deck(server)
    server.seed(f"{FOLDER}/slides/fragment.tex", "\\section{Only a fragment}\n")
    refused = client.run(add(source=f"{FOLDER}/slides/fragment.tex"))
    assert refused["error_code"] == "document_refused", refused
    assert refused["message"] == (f"Thoughts did not make {FOLDER}/slides/fragment.tex a document of the Project "
                                  "'Lab': Choose a complete LaTeX document with a document class")
    server.seed(DECK, "# 26 November\n")
    server.refused_includes[DECK] = "This document is excluded by the folder's .ThoughtIgnore"
    request = add()
    excluded = client.run(request)
    assert excluded["error_code"] == "document_refused"
    assert excluded["message"].endswith(": This document is excluded by the folder's .ThoughtIgnore")
    assert server.library_changes == [] and server.snapshot_posts == []
    # Nothing was recorded: once the cause is gone, the same request adds it.
    del server.refused_includes[DECK]
    assert client.run(request)["state"] == "document_added"


@pytest.mark.parametrize("source, code, words", [
    (f"{FOLDER}/markdown/source/missing.md", "unknown_source", "not a file of the Library on the server"),
    ("docs-other/markdown/source/a.md", "not_in_project", f"{DEFAULT}, {FOLDER}"),
    (f"{FOLDER}/notes/readme.txt", "invalid_request", "Only Markdown"),
    (f"/{FOLDER}/a.md", "invalid_request", "relative to the Library"),
    (f"{FOLDER}/../docs-other/a.md", "invalid_request", "relative to the Library"),
])
def test_what_cannot_be_a_document_of_the_project_is_refused(server, client, source, code, words) -> None:
    server.seed("docs-other/markdown/source/a.md", "# Elsewhere\n")
    refused = client.run(add(source=source))
    assert refused["accepted"] is False and refused["error_code"] == code, refused
    assert words in refused["message"]
    assert server.library_changes == []


def test_request_checks() -> None:
    assert existing_documents.validate(add(name=" A deck ")).name == "A deck"
    assert existing_documents.validate(add()).format == "markdown"
    for bad, words in [({"surprise": 1}, "Unexpected request field"), ({"request_id": "x"}, "UUID request_id"),
                       ({"conversation_id": "x"}, "conversation_id"), ({"name": ""}, "name must be"),
                       ({"project": " "}, "project must be"), ({"source": 7}, "source")]:
        with pytest.raises(existing_documents.AuthoringRefused, match=words):
            existing_documents.validate({**add(), **bad})


def test_the_command_over_http(server, tmp_path) -> None:
    mac_deck(server)
    server.seed(DECK, "# 26 November\n")
    request_id = str(uuid.uuid4())
    with HttpFake(server) as http:
        added, status = run_cli(http.url, tmp_path, "add-document", "--project", "Lab", "--source", DECK,
                                "--name", "Research update", "--request-id", request_id)
        assert status == 0 and added["state"] == "document_added" and added["name"] == "Research update", added
        again, status = run_cli(http.url, tmp_path, "add-document", stdin=json.dumps(
            {"project": "Lab", "source": DECK, "request_id": str(uuid.uuid4())}))
        assert status == 0 and again["state"] == "already_a_document"
        refused, status = run_cli(http.url, tmp_path, "add-document", "--project", "Lab", "--source",
                                  f"{FOLDER}/markdown/source/missing.md", "--request-id", str(uuid.uuid4()))
        assert status == 4 and refused["error_code"] == "unknown_source"

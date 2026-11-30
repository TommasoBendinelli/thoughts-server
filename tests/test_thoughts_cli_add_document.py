# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""thoughts-cli add-document against this server: an existing file of a Project's folder becomes a document.

The production case (26 Nov 2026): an agent wrote a slide deck (Markdown) into the Lab Project's
connected folder, next to decks the Mac had already made documents; only the Mac's Manage
documents could tick it. add-document declares it (include_source), gives its PDF the build
inputs the folder's other PDFs have, and every build of the Library still has an exact input.
"""

from __future__ import annotations

import uuid

from test_thoughts_cli import (  # noqa: F401
    CONVERSATION,
    a_pdf,
    import_pdf,
    latest_inputs,
    library,
    library_action,
    seed,
    the_project,
    unbuildable,
    upload_object,
)

DECK = "markdown/source/weekly/2026.11.26 Update.md"
EARLIER = "markdown/source/weekly/2026.11.05 Update.md"
FIGURE = b"\x89PNG the decks' figure"


def connected_folder(client, headers) -> str:
    project = library_action(client, headers, action="add_source_folder")
    [folder] = [item["project"] for item in project["source_folders"]]
    return folder


def mac_deck(client, headers, folder: str) -> tuple[dict, dict]:
    """The deck the Mac made a document, with the snapshot it published for the folder."""
    seed(client, headers, "# 5 November\n\n![Figure](../../assets/fig.png)\n", path=f"{folder}/{EARLIER}")
    project = library_action(client, headers, action="include_source", source_file=f"{folder}/{EARLIER}",
                             new_document_id=str(uuid.uuid4()))
    [deck] = [d for d in project["documents"] if d.get("source_file") == f"{folder}/{EARLIER}"]
    digest = upload_object(client, headers, FIGURE, "image/png")
    answer = client.post("/v1/build-input-snapshots", headers=headers, json={
        "schema_version": 3, "target": deck["filename"], "project": folder,
        "discovery_policy": "source-closure-v2",
        "entries": [{"path": f"{folder}/markdown/assets/fig.png", "sha256": digest, "size_bytes": len(FIGURE),
                     "media_type": "image/png", "role": "asset"}]})
    assert answer.status_code == 200, answer.text
    return deck, answer.json()


def add(**values) -> dict:
    return {"command": "add-document", "project": "Reading", "request_id": str(uuid.uuid4()), **values}


def test_an_agents_deck_in_a_connected_folder_becomes_a_document(library, settings, auth_headers) -> None:
    client, agent = library
    paper = import_pdf(client, auth_headers)
    folder = connected_folder(client, auth_headers)
    earlier, snapshot = mac_deck(client, auth_headers, folder)
    # The agent's deck reached the server as a source (the Mac's Sync), but is no document yet.
    seed(client, auth_headers, "# 26 November\n\n![Figure](../../assets/fig.png)\n", path=f"{folder}/{DECK}",
         sequence=2)
    request = add(source=f"{folder}/{DECK}", conversation_id=CONVERSATION)
    result = agent.run(request)
    assert result["accepted"] is True and result["state"] == "document_added", result
    assert result["published"] is True and result["folder"] == folder and result["format"] == "markdown"
    # The PDF name the Mac's Manage documents gives it.
    assert result["filename"] == "document_395e691c8b91619c22f4.pdf"
    assert result["name"] == "2026.11.26 Update"
    project = the_project(client, auth_headers)
    listed = {d["source_file"]: d for d in project["documents"] if d.get("source_file")}
    assert listed[f"{folder}/{DECK}"]["document_id"] == result["document_id"]
    assert listed[f"{folder}/{EARLIER}"]["document_id"] == earlier["document_id"]
    # Its build inputs: the folder's, as the Mac published them, plus the Project's paper.
    inputs = latest_inputs(client, auth_headers, result["filename"]).json()
    assert inputs["project"] == folder and inputs["discovery_policy"] == "source-closure-v2"
    paths = {entry["path"]: entry["role"] for entry in inputs["entries"]}
    assert paths == {f"{folder}/markdown/assets/fig.png": "asset", paper["managed_path"]: "external_pdf"}
    assert result["build_inputs"]["status"] == "published"
    # Every PDF of the Library still has an exact build input: no build is blocked.
    assert unbuildable(client, auth_headers, settings) == []
    # A retry answers from the record; another request finds it a document already.
    assert agent.run(request)["replayed"] is True
    again = agent.run(add(source=f"{folder}/{DECK}"))
    assert again["state"] == "already_a_document" and again["document_id"] == result["document_id"]
    assert len([d for d in the_project(client, auth_headers)["documents"]
                if d.get("source_file") == f"{folder}/{DECK}"]) == 1


def test_the_servers_refusal_is_reported(library, auth_headers) -> None:
    client, agent = library
    folder = connected_folder(client, auth_headers)
    mac_deck(client, auth_headers, folder)
    seed(client, auth_headers, "\\section{Only a fragment}\n", path=f"{folder}/slides/fragment.tex",
         sequence=2)
    before = the_project(client, auth_headers)
    refused = agent.run(add(source=f"{folder}/slides/fragment.tex"))
    assert refused["accepted"] is False and refused["error_code"] == "document_refused", refused
    assert refused["message"].endswith("Choose a complete LaTeX document with a document class")
    # A file the folder's .ThoughtIgnore left out after it reached the server: the server's words come back.
    seed(client, auth_headers, "# Draft\n", path=f"{folder}/drafts/draft.md", sequence=3)
    rules = client.get(f"/v1/sources/{folder}/.ThoughtIgnore", headers=auth_headers).json()
    old_rules = client.get(f"/v1/objects/{rules['object_sha256']}", headers=auth_headers).content
    seed(client, auth_headers, old_rules.decode() + "drafts/\n", path=f"{folder}/.ThoughtIgnore", sequence=4,
         base_revision=rules["revision"], base=old_rules)
    excluded = agent.run(add(source=f"{folder}/drafts/draft.md"))
    assert excluded["error_code"] == "document_refused", excluded
    assert "excluded by the folder's .ThoughtIgnore" in excluded["message"]
    after = the_project(client, auth_headers)
    assert after["revision"] == before["revision"] and after["documents"] == before["documents"]

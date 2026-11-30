# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""The member's rights on a shared Project (protocol/project-links.md 3 and 9.2; 26 Nov 2026).

The member changes the replica as the owner changes the Project, and the link copies every change
to the owner's Library; removing the replica leaves the share; sharing stays the owner's.
"""

from __future__ import annotations

import base64
import json
import uuid
from dataclasses import replace
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_project_links import (
    NOTES,
    OWNER,
    PROJECT_ID,
    Device,
    _comment,
    _comment_payload,
    _edit_feedback,
    _entry,
    _feedback,
    _feedback_payload,
    _post_feedback,
    handles,
)

from thoughts_server import project_configuration as pc
from thoughts_server.auth import create_device
from thoughts_server.database import Database
from thoughts_server.libraries import all_library_settings
from thoughts_server.models import DocumentIdentity, Entity, Operation, ProjectLink, Publication
from thoughts_server.multi_library import LibraryRouter
from thoughts_server.project_links import LinkEngine, merge_records, share_project
from thoughts_server.project_sharing import ProjectSharing
from thoughts_server.web_logins import issue_invite

MEMBER_TOKEN = "sam-library-token-" + "s" * 32
MEMBER = {"Authorization": f"Bearer {MEMBER_TOKEN}"}
THIRD_TOKEN = "robin-library-token-" + "r" * 32
SECOND = "\\documentclass{article}\n\\begin{document}\nSam's second note.\n\\end{document}\n"


@pytest.fixture
def libraries(settings, tmp_path):
    """The owner's default Library (alex), the member's (sam) and a third (robin)."""
    base = replace(settings, sandbox_builds=True, docs_root=settings.worktree_root)
    registry = tmp_path / "libraries.json"
    registry.write_text(json.dumps({"libraries": [_entry(tmp_path, "sam"), _entry(tmp_path, "robin")]}))
    result = all_library_settings(base, registry)
    for library, username, token in zip(
        result, ("alex", "sam", "robin"), (None, MEMBER_TOKEN, THIRD_TOKEN), strict=True
    ):
        library.ensure_directories()
        database = Database(library.database_url)
        database.create_schema()
        with database.session_factory() as session:
            if token is not None:
                create_device(session, f"{username}-mac", f"{username}'s Mac", token)
            issue_invite(session, username)
            session.commit()
        database.close()
    return result


@pytest.fixture
def router(libraries):
    app = LibraryRouter(libraries, refresh_seconds=0, project_links={"enabled": False})
    with TestClient(app) as client:
        # The link service is off; the tests compare by hand. The sharing service is the router's own.
        sharing = ProjectSharing(handles(client), request_builds=False)
        for library_app in client.app.apps.values():
            library_app.state.project_sharing = sharing
        yield client


def _shared(client) -> dict:
    """Alex's Project (a connected folder with one LaTeX document), shared with sam."""
    owner = Device(client, OWNER)
    owner.change("create", name="Shared notes", source_folder=None)
    folder = owner.project()["source_folders"][0]["project"]
    notes = folder + "/tex/source/notes.tex"
    owner.write(notes, NOTES)
    owner.change("include_source", source_file=notes, new_document_id=str(uuid.uuid4()))
    link_id = share_project(handles(client), PROJECT_ID, owner_library="default", member_username="sam")[
        "link_id"
    ]
    return {
        "owner": owner,
        "member": Device(client, MEMBER),
        "folder": folder,
        "notes": notes,
        "manifest": pc.manifest_path(PROJECT_ID),
        "link_id": link_id,
    }


def _sync(client, link_id: str) -> dict:
    found = handles(client)
    report = LinkEngine(found["default"], found["sam"], link_id).sync()
    assert not report.get("errors"), report
    assert not report.get("blocked_folders"), report
    return report


def _record(client, library: str) -> Entity:
    with handles(client)[library].session() as session:
        record = session.get(Entity, ("library_project", "library", PROJECT_ID))
        session.expunge(record)
        return record


def _operations(client, library: str) -> int:
    with handles(client)[library].session() as session:
        return session.scalar(select(func.count()).select_from(Operation))


def _pdf(width: int = 200) -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=width, height=300)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def _documents(device: Device) -> dict[str, dict]:
    project = device.project()
    return {
        document.get("source_file") or document.get("filename"): document
        for document in project["documents"] + project.get("unpublished_documents", [])
    }


# ------------------------------------------------------------------ the structure


def test_the_members_structural_changes_reach_the_owners_library(router):
    shared = _shared(router)
    owner, member, folder, notes, link_id = (
        shared["owner"],
        shared["member"],
        shared["folder"],
        shared["notes"],
        shared["link_id"],
    )
    document = member.project()["documents"][0]["document_id"]
    # A new document, a renamed one, a renamed Project and a new folder with a file, one after another
    # from sam's device, before the link compares.
    second = folder + "/tex/source/second.tex"
    member.write(second, SECOND)
    second_id = str(uuid.uuid4())
    member.change("include_source", source_file=second, new_document_id=second_id)
    member.change("rename_document", document_id=document, name="Sam's title")
    member.change("rename", name="Our notes")
    member.change("rename_source", source_project=folder, name="Text")
    member.change("add_source_folder", name="Figures")
    added = next(f["project"] for f in member.project()["source_folders"] if f["folder"] == "Figures")
    member.write(added + "/tex/assets/plot.tex", "A plot sam drew.\n")
    revision = member.project()["revision"]
    _sync(router, link_id)
    project = owner.project()
    assert project["name"] == "Our notes"
    documents = _documents(owner)
    assert documents[notes]["name"] == "Sam's title"
    assert documents[second]["document_id"] == second_id
    assert {f["project"]: f["folder"] for f in project["source_folders"]} == {
        folder: "Text",
        added: "Figures",
    }
    assert owner.text(added + "/tex/assets/plot.tex") == "A plot sam drew.\n"
    assert (
        owner.source(added + "/.ThoughtIgnore")["sha256"]
        == member.source(added + "/.ThoughtIgnore")["sha256"]
    )
    assert owner.text(shared["manifest"]) == member.text(shared["manifest"])
    assert _record(router, "default").payload["name"] == "Our notes"
    # Taking sam's changes in did not change sam's record: sam's next change needs no Sync first.
    assert member.project()["revision"] == revision
    # A second comparison has nothing left to do.
    assert {
        key for key in _sync(router, link_id) if key not in {"status", "folders", "blocked_folders", "errors"}
    } == set()

    # Moving a document within the Project: its source to the new folder, its declaration with it.
    moved = added + "/tex/source/second.tex"
    member.write(moved, SECOND)
    configuration = json.loads(member.text(shared["manifest"]))
    target = next(f["folder_id"] for f in configuration["source_folders"] if f["path"] == added)
    for declaration in configuration["documents"]:
        if declaration["document_id"] == second_id:
            declaration["source"] = {"folder_id": target, "path": "tex/source/second.tex"}
    member.write(shared["manifest"], json.dumps(configuration, indent=2) + "\n")
    member.delete(second)
    _sync(router, link_id)
    documents = _documents(owner)
    assert documents[moved]["document_id"] == second_id and second not in documents
    assert owner.text(moved) == SECOND and owner.text(second) is None

    # Removing it: the owner's identity of it keeps no source, so declaring the source again reuses it.
    member.change("remove_document", document_id=second_id)
    _sync(router, link_id)
    assert moved not in _documents(owner)
    assert owner.project()["removed_identities"] == {moved: second_id}
    with handles(router)["default"].session() as session:
        assert session.get(DocumentIdentity, second_id).source_path is None
    owner.change("include_source", source_file=moved, new_document_id=second_id)
    _sync(router, link_id)
    assert _documents(member)[moved]["document_id"] == second_id

    # Removing a folder from the Project: it stops being linked, both keep their copies of it.
    member.change("remove_source", source_project=added)
    _sync(router, link_id)
    assert added not in [f["project"] for f in owner.project()["source_folders"]]
    _sync(router, link_id)
    assert owner.text(added + "/tex/assets/plot.tex") == "A plot sam drew.\n"
    with handles(router)["default"].session() as session:
        assert set(session.get(ProjectLink, link_id).folders) == {pc.default_folder(PROJECT_ID), folder}

    # Both change the record at once: each change reaches the other, and review kinds stay apart.
    owner.change("rename_document", document_id=document, name="Alex's title")
    member.change("rename", name="Notes of two")
    member.change("set_review_kind", review_kind="project")
    _sync(router, link_id)
    for device in (owner, member):
        assert device.project()["name"] == "Notes of two"
        assert _documents(device)[notes]["name"] == "Alex's title"
    assert owner.project()["review_kind"] == "knowledge" and member.project()["review_kind"] == "project"
    assert (
        _record(router, "default").payload["name"] == _record(router, "sam").payload["name"] == "Notes of two"
    )


def test_the_member_imports_a_folder_and_pages_and_moves_a_folder_in(router):
    shared = _shared(router)
    owner, member, link_id = shared["owner"], shared["member"], shared["link_id"]
    files = {
        "tex/source/main.tex": b"\\documentclass{article}\n\\begin{document}\nImported.\n\\end{document}\n",
        "tex/fragments/body.tex": b"Body.\n",
    }
    bundle = json.dumps(
        {
            "schema_version": 1,
            "format": "latex",
            "documents": ["tex/source/main.tex"],
            "included_documents": [],
            "files": [{"path": p, "content": base64.b64encode(c).decode()} for p, c in files.items()],
        }
    ).encode()
    main_id = str(uuid.uuid4())
    member.change(
        "import_folder",
        name="Imported",
        sha256=member.upload(bundle),
        document_id=str(uuid.uuid4()),
        source_document_ids={"tex/source/main.tex": main_id},
    )
    imported = next(f["project"] for f in member.project()["source_folders"] if f["folder"] == "Imported")
    page = b"<!doctype html><title>p</title><p>sam's page</p>\n"
    page_sha = member.upload(page)
    member.change("import_html", source_project=shared["folder"], filename="tangent.html", sha256=page_sha)
    _sync(router, link_id)
    assert imported in [f["project"] for f in owner.project()["source_folders"]]
    assert _documents(owner)[imported + "/tex/source/main.tex"]["document_id"] == main_id
    for path, content in files.items():
        assert owner.text(imported + "/" + path) == content.decode()
    pages = router.get("/v1/html-pages", headers=OWNER, params={"folder": shared["folder"]}).json()["pages"]
    assert shared["folder"] + "/tex/support/html/tangent.html" in {p["path"] for p in pages}
    assert owner.client.get("/v1/objects/" + page_sha, headers=OWNER).content == page

    # A folder of sam's own Project moved into the shared one reaches alex; nothing moves out of it.
    own_id = "new:0190a000-0000-7000-8000-0000000000dd"
    member.change("create", project_id=own_id, name="Sam's own", source_folder=None)
    own = member.project(own_id)["source_folders"][0]["project"]
    member.write(
        own + "/tex/source/own.tex", "\\documentclass{article}\n\\begin{document}\nOwn.\n\\end{document}\n"
    )
    member.change(
        "include_source",
        project_id=own_id,
        source_file=own + "/tex/source/own.tex",
        new_document_id=str(uuid.uuid4()),
    )
    member.change(
        "move_source",
        project_id=own_id,
        source_project=own,
        destination_project_id=PROJECT_ID,
        destination_revision=member.project()["revision"],
    )
    _sync(router, link_id)
    assert own in [f["project"] for f in owner.project()["source_folders"]]
    assert owner.text(own + "/tex/source/own.tex") is not None
    for action, values in (
        ("move_source", {"source_project": own, "destination_project_id": own_id, "destination_revision": 2}),
        ("move_source_document", {"document_id": main_id, "destination_project_id": own_id}),
        ("plan_move_source_document", {"document_id": main_id, "destination_project_id": own_id}),
    ):
        refused = member.change(action, expect=409, **values)
        assert refused["error_code"] == "project_link_owner_only", action
        assert "alex" in refused["detail"], refused
    assert imported in [f["project"] for f in member.project()["source_folders"]]


def test_a_folder_the_member_adds_that_the_owner_uses_waits(router):
    shared = _shared(router)
    owner, member, link_id = shared["owner"], shared["member"], shared["link_id"]
    from thoughts_server.source_folder_names import import_folder_name

    # Another Project of alex's declares the folder sam's new folder is called (the same name and
    # operation ID, so the same Rule-N name).
    operation_id = str(uuid.uuid4())
    taken = import_folder_name("Tables", operation_id)
    other_id = "new:0190a000-0000-7000-8000-0000000000ee"
    owner.change("create", project_id=other_id, name="Alex's other", source_folder=None)
    owner.change("add_source_folder", project_id=other_id, name="Tables", operation_id=operation_id)
    assert taken in [f["project"] for f in owner.project(other_id)["source_folders"]]
    owner.write(taken + "/own.tex", "Alex's own file.\n")
    # The operation ID is new in sam's Library, so sam's folder gets the same name.
    member.change("add_source_folder", name="Tables", operation_id=operation_id)
    assert taken in [f["project"] for f in member.project()["source_folders"]]
    found = handles(router)
    report = LinkEngine(found["default"], found["sam"], link_id).sync()
    assert report["blocked_folders"] == [taken]
    # Alex's catalogue stays valid and the folder stays the other Project's; text still crosses.
    assert taken not in [f["project"] for f in owner.project()["source_folders"]]
    assert taken in [f["project"] for f in owner.project(other_id)["source_folders"]]
    assert owner.text(taken + "/own.tex") == "Alex's own file.\n"
    shared["member"].write(shared["notes"], NOTES + "% while a folder waits\n")
    LinkEngine(found["default"], found["sam"], link_id).sync()
    assert owner.text(shared["notes"]) == NOTES + "% while a folder waits\n"
    # Once sam removes the folder from the Project again, the configuration crosses again.
    member.change("remove_source", source_project=taken)
    member.change("rename", name="Renamed after")
    _sync(router, link_id)
    assert owner.project()["name"] == "Renamed after"


def test_the_member_deletes_no_configuration_on_its_own(router):
    shared = _shared(router)
    refused = shared["member"].delete(shared["manifest"], expect=409)
    assert refused["error_code"] == "project_link_owner_only"
    assert "alex" in refused["detail"] and "Remove the Project" in refused["detail"]
    # Anything else of the configuration is the member's to change, a document's source included.
    shared["member"].delete(shared["notes"])
    _sync(router, shared["link_id"])
    assert shared["owner"].text(shared["notes"]) is None


# ------------------------------------------------------------------ PDFs


def test_the_member_adds_and_removes_pdfs_and_the_owner_follows(router, monkeypatch):
    shared = _shared(router)
    owner, member, link_id = shared["owner"], shared["member"], shared["link_id"]
    found = handles(router)
    pdf = _pdf()
    pdf_sha = member.upload(pdf)
    paper_id = str(uuid.uuid4())
    response = router.post(
        "/v1/library/imports",
        headers=MEMBER,
        json={"document_id": paper_id, "filename": "paper.pdf", "object_sha256": pdf_sha},
    )
    assert response.status_code == 200, response.text
    member.change("import", filename="paper.pdf", sha256=pdf_sha, name="Paper")
    # From a URL as well.
    later = _pdf(width=210)
    monkeypatch.setattr(
        "thoughts_server.library_url_imports.fetch_pdf", lambda url, staged, **options: staged.write(later)
    )
    response = router.post(
        "/v1/library/url-imports",
        headers=MEMBER,
        json={
            "project": "Shared notes",
            "name": "A later paper",
            "url": "https://thoughts.example.org/later.pdf",
        },
    )
    assert response.status_code == 200, response.text
    later_name = response.json()["filename"]
    _sync(router, link_id)
    documents = _documents(owner)
    assert documents["paper.pdf"]["document_id"] == paper_id
    assert later_name in documents
    for filename, content in (("paper.pdf", pdf), (later_name, later)):
        assert (found["default"].docs / "current_pdfs" / filename).read_bytes() == content
    library = {entry["filename"] for entry in router.get("/v1/library", headers=OWNER).json()["publications"]}
    assert {"paper.pdf", later_name} <= library
    assert owner.client.get("/v1/objects/" + pdf_sha, headers=OWNER).content == pdf

    # Sam removes the paper from the Library: it goes from alex's Library too.
    removal = router.post(
        "/v1/library/removals", headers=MEMBER, json={"filename": "paper.pdf", "expected_sha256": pdf_sha}
    )
    assert removal.status_code == 200, removal.text
    _sync(router, link_id)
    with found["default"].session() as session:
        assert session.get(Publication, "paper.pdf") is None
    assert not (found["default"].docs / "current_pdfs" / "paper.pdf").exists()
    # A comparison after that changes nothing (no PDF comes back).
    _sync(router, link_id)
    with found["sam"].session() as session:
        assert session.get(Publication, "paper.pdf") is None

    # Sam removes the later paper from the Project: alex's Project no longer lists it.
    later_id = _documents(member)[later_name]["document_id"]
    member.change("remove_document", document_id=later_id)
    _sync(router, link_id)
    assert later_name not in _documents(owner)
    assert later_name in _record(router, "default").payload.get("retired_filenames", [])
    # Declared again by alex, it is in both Projects again: the removal is not applied a second time.
    owner.change(
        "import", filename=later_name, sha256=_publication_sha(router, "default", later_name), name="Again"
    )
    _sync(router, link_id)
    assert later_name in _documents(member) and later_name in _documents(owner)
    for library in ("default", "sam"):
        assert _publication_sha(router, library, later_name)


def _publication_sha(client, library: str, filename: str) -> str:
    with handles(client)[library].session() as session:
        return session.get(Publication, filename).object_sha256


# ------------------------------------------------------------------ removing = leaving


def test_removing_the_replica_leaves_the_share_and_the_owners_project_stays(router):
    shared = _shared(router)
    owner, member, link_id = shared["owner"], shared["member"], shared["link_id"]
    found = handles(router)
    document = owner.project()["documents"][0]
    owner.comment(_comment_payload("c-kept", document, contents="Alex's comment.", author="Alex"))
    feedback_id = str(uuid.uuid4())
    _post_feedback(owner, _feedback_payload(feedback_id, document, comment="Alex's document comment."))
    _sync(router, link_id)
    assert not _comment(found["sam"], "c-kept")[1]
    assert not _feedback(found["sam"], feedback_id)[1]
    owner_versions = {path: owner.source(path)["sha256"] for path in (shared["notes"], shared["manifest"])}
    owner_record = _record(router, "default")
    owner_operations = _operations(router, "default")
    member.change("remove")
    assert member.project() is None
    assert LinkEngine(found["default"], found["sam"], link_id).sync() == {
        "status": "not_live",
        "reason": "leave",
    }
    assert {path: owner.source(path)["sha256"] for path in owner_versions} == owner_versions
    record = _record(router, "default")
    assert not record.deleted and record.payload == owner_record.payload
    assert owner.project()["name"] == "Shared notes" and _documents(owner)[shared["notes"]]
    assert _operations(router, "default") == owner_operations
    statuses = {
        library: [
            (link["status"], link["end_reason"])
            for link in router.get("/v1/project-links", headers=headers).json()["links"]
        ]
        for library, headers in (("default", OWNER), ("sam", MEMBER))
    }
    assert statuses == {"default": [("ended", "leave")], "sam": [("frozen", "leave")]}
    # Nothing crosses any more.
    owner.write(shared["notes"], NOTES + "% alex, after sam left\n")
    member.write(shared["notes"], NOTES + "% what sam's Library still holds\n")
    assert LinkEngine(found["default"], found["sam"], link_id).sync()["status"] == "not_live"
    assert owner.text(shared["notes"]) == NOTES + "% alex, after sam left\n"
    assert member.project() is None
    # Sam's copy of the document comment stays (removing a document keeps its feedback), and alex's
    # later edit does not reach it.
    _edit_feedback(
        owner, found["default"], feedback_id, "2026-11-27T11:00:00Z", comment="Alex, after sam left."
    )
    assert LinkEngine(found["default"], found["sam"], link_id).sync()["status"] == "not_live"
    _, deleted, payload = _feedback(found["sam"], feedback_id)
    assert not deleted and payload["comment"] == "Alex's document comment."

    # Alex shares again: sam gets the Project as alex has it, and nothing of what sam's Library
    # kept goes to alex.
    again = router.post(
        "/v1/project-shares", json={"project_id": PROJECT_ID, "username": "sam"}, headers=OWNER
    )
    assert again.status_code == 200, again.text
    assert again.json()["link_id"] == link_id
    assert member.project() is not None and member.project()["name"] == "Shared notes"
    assert member.text(shared["notes"]) == owner.text(shared["notes"]) == NOTES + "% alex, after sam left\n"
    assert member.text(shared["manifest"]) == owner.text(shared["manifest"])
    # The comments sam's removal retired come back with alex's Project (15); alex's stayed as they were.
    assert not _comment(found["default"], "c-kept")[1]
    _, deleted, payload = _comment(found["sam"], "c-kept")
    assert not deleted and payload["contents"] == "Alex's comment." and "document_deletion" not in payload
    assert payload["shared_author"] == {"username": "alex"}
    # The document comment is compared afresh: alex's later edit is taken.
    _sync(router, link_id)
    _, deleted, payload = _feedback(found["sam"], feedback_id)
    assert not deleted and payload["comment"] == "Alex, after sam left."
    assert payload["shared_author"] == {"username": "alex"}
    assert "shared_author" not in _feedback(found["default"], feedback_id)[2]
    member.write(shared["notes"], NOTES + "% sam, back\n")
    _sync(router, link_id)
    assert owner.text(shared["notes"]) == NOTES + "% sam, back\n"


def test_a_comparison_that_sees_the_removal_late_copies_nothing_of_it(router, monkeypatch):
    """The comparison read sam's link row before the removal committed and sam's sources after it:
    the removed configuration and record are not copied, the owner's Project stays."""
    shared = _shared(router)
    owner, member, link_id = shared["owner"], shared["member"], shared["link_id"]
    found = handles(router)
    manifest = owner.source(shared["manifest"])["sha256"]
    member.change("remove")
    with found["sam"].session() as session:
        session.get(ProjectLink, link_id).status = "active"
        session.commit()
    monkeypatch.setattr(LinkEngine, "_member_removed", lambda self, session: False)
    LinkEngine(found["default"], found["sam"], link_id).sync()
    assert owner.source(shared["manifest"])["sha256"] == manifest
    assert owner.project() is not None and not _record(router, "default").deleted
    assert _record(router, "default").payload.get("retired_filenames", []) == []
    monkeypatch.undo()
    assert LinkEngine(found["default"], found["sam"], link_id).sync() == {
        "status": "not_live",
        "reason": "leave",
    }


def test_the_owner_removing_the_project_still_leaves_the_member_a_copy(router):
    shared = _shared(router)
    shared["owner"].change("remove")
    found = handles(router)
    report = LinkEngine(found["default"], found["sam"], shared["link_id"]).sync()
    assert report == {"status": "not_live", "reason": "owner_removed_project"}
    assert shared["member"].project() is not None
    assert shared["member"].text(shared["notes"]) == NOTES
    links = router.get("/v1/project-links", headers=MEMBER).json()["links"]
    assert [(link["status"], link["end_reason"]) for link in links] == [("frozen", "owner_removed_project")]


def test_sharing_stays_the_owners(router):
    shared = _shared(router)
    for body in (
        {"project_id": PROJECT_ID, "username": "robin"},
        {"project_id": PROJECT_ID, "email": "robin@example.org"},
    ):
        refused = router.post("/v1/project-shares", json=body, headers=MEMBER)
        assert refused.status_code == 409 and refused.json()["error_code"] == "project_link_exists", (
            refused.text
        )
    # A second person, from the owner: one other person per Project.
    refused = router.post(
        "/v1/project-shares", json={"project_id": PROJECT_ID, "username": "robin"}, headers=OWNER
    )
    assert refused.status_code == 409 and refused.json()["error_code"] == "project_link_exists"
    assert (
        router.get("/v1/project-links", headers={"Authorization": f"Bearer {THIRD_TOKEN}"}).json()["links"]
        == []
    )
    assert shared["member"].project()["name"] == "Shared notes"


# ------------------------------------------------------------------ comments


def test_the_member_deletes_the_owners_comment_and_either_restores_it(router):
    shared = _shared(router)
    owner, member, link_id = shared["owner"], shared["member"], shared["link_id"]
    found = handles(router)
    document = owner.project()["documents"][0]
    owner.comment(_comment_payload("c-alex", document, contents="Alex's question.", author="Alex"))
    owner.comment(
        _comment_payload(
            "c-alex-2", document, contents="A follow-up.", parent="c-alex", root="c-alex", author="Alex"
        )
    )
    _sync(router, link_id)
    assert _comment(found["sam"], "c-alex")[2]["shared_author"] == {"username": "alex"}
    member.edit_comment(found["sam"], "c-alex", "2026-11-27T11:00:00Z", deleted=True)
    _sync(router, link_id)
    for library in ("default", "sam"):
        _, deleted, payload = _comment(found[library], "c-alex")
        assert deleted and payload["contents"] == "Alex's question.", library
        assert _comment(found[library], "c-alex-2")[1], library
    assert "shared_author" not in _comment(found["default"], "c-alex")[2]
    # Restorable, by either person.
    owner.edit_comment(found["default"], "c-alex", "2026-11-27T11:01:00Z", deleted=False)
    _sync(router, link_id)
    _, deleted, payload = _comment(found["sam"], "c-alex")
    assert not deleted and payload["shared_author"] == {"username": "alex"}


# ------------------------------------------------------------------ the record merge


def test_records_merge_field_by_field():
    base = {
        "name": "A",
        "order": ["x", "y"],
        "document_names": {"d1": "One"},
        "retired_filenames": ["old.pdf"],
    }
    owner = {
        "name": "A",
        "order": ["y", "x"],
        "document_names": {"d1": "Uno"},
        "retired_filenames": ["old.pdf", "a.pdf"],
    }
    member = {
        "name": "B",
        "order": ["x", "y", "z"],
        "document_names": {"d1": "One", "d2": "Two"},
        "retired_filenames": ["b.pdf"],
    }
    merged = merge_records(base, owner, member)
    assert merged["name"] == "B"
    assert merged["document_names"] == {"d1": "Uno", "d2": "Two"}
    assert merged["retired_filenames"] == ["a.pdf", "b.pdf"]
    assert merged["order"] == ["y", "x", "z"]
    # A field only one side removed is removed; one both changed keeps the owner's value.
    assert "name" not in merge_records({"name": "A"}, {}, {"name": "A"})
    assert merge_records({"name": "A"}, {"name": "O"}, {"name": "M"})["name"] == "O"

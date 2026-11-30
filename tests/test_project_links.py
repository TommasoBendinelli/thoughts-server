# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""A Project shared between two Libraries: the linked copy (protocol/project-links.md, project_links_v1)."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from thoughts_server import project_configuration as pc
from thoughts_server import project_links
from thoughts_server.auth import create_device
from thoughts_server.database import Database
from thoughts_server.libraries import all_library_settings
from thoughts_server.models import (
    Base,
    Entity,
    Operation,
    ProjectLink,
    ProjectLinkPath,
    SourceFile,
)
from thoughts_server.multi_library import LibraryRouter
from thoughts_server.project_links import (
    LibraryHandle,
    LinkEngine,
    ProjectLinkError,
    ProjectLinkService,
    audit_project_link,
    share_project,
    unshare_project,
)
from thoughts_server.web_logins import issue_invite

OWNER = {"Authorization": "Bearer test-token"}
MEMBER_TOKEN = "member-library-token-" + "m" * 32
MEMBER = {"Authorization": f"Bearer {MEMBER_TOKEN}"}
THIRD_TOKEN = "third-library-token-" + "t" * 32
THIRD = {"Authorization": f"Bearer {THIRD_TOKEN}"}
PROJECT_ID = "new:0190a000-0000-7000-8000-0000000000bb"
NOTES = (
    "\\documentclass{article}\n"
    "\\begin{document}\n"
    "First paragraph of the shared notes.\n"
    "\n"
    "Second paragraph, which both people like to edit.\n"
    "\n"
    "Third paragraph.\n"
    "\\end{document}\n"
)
CARD = "3f1d2c4b-5a69-4e7f-8d0c-1b2a3c4d5e6f"
PROPOSAL = (
    "\\agentProposedEdit[created=2026-11-23T10:00:00.000Z,conversation_id=0b6c5b7e-1d2a-4c3b-9f8e-112233445566]"
    "{agent-share-1}{Clarify.\n}{Third paragraph.\n}{Third paragraph, clarified.\n}"
)


def _entry(tmp_path: Path, library_id: str) -> dict:
    return {
        "id": library_id,
        "name": library_id.title(),
        "root": str(tmp_path / "libraries" / library_id),
        "database_url": f"sqlite:///{tmp_path / 'libraries' / library_id / 'library.db'}",
    }


@pytest.fixture
def libraries(settings, tmp_path):
    """The owner's default Library (taylor), the member's (dana) and a third (carla)."""
    base = replace(settings, sandbox_builds=True, docs_root=settings.worktree_root)
    registry = tmp_path / "libraries.json"
    registry.write_text(json.dumps({"libraries": [_entry(tmp_path, "dana"), _entry(tmp_path, "carla")]}))
    result = all_library_settings(base, registry)
    for library, username, token in zip(
        result, ("taylor", "dana", "carla"), (None, MEMBER_TOKEN, THIRD_TOKEN), strict=True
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
        yield client


def handles(client) -> dict[str, LibraryHandle]:
    return {
        library_id: LibraryHandle(
            library_id, app.state.settings, app.state.database.session_factory, app.state.object_store
        )
        for library_id, app in client.app.apps.items()
    }


class Device:
    """A client of one Library: uploads objects, publishes sources, makes project changes."""

    def __init__(self, client, headers):
        self.client, self.headers, self.sequence = client, headers, 0

    def next(self) -> int:
        self.sequence += 1
        return self.sequence

    def upload(self, content: bytes) -> str:
        digest = hashlib.sha256(content).hexdigest()
        response = self.client.post(
            "/v1/objects",
            content=content,
            headers={**self.headers, "Content-Type": "text/x-tex", "X-Content-SHA256": digest},
        )
        assert response.status_code == 200, response.text
        return digest

    def source(self, path: str) -> dict | None:
        response = self.client.get("/v1/sources/" + path, headers=self.headers)
        return None if response.status_code == 404 else response.json()

    def text(self, path: str) -> str | None:
        snapshot = self.source(path)
        if snapshot is None or snapshot["deleted"]:
            return None
        response = self.client.get("/v1/objects/" + snapshot["object_sha256"], headers=self.headers)
        assert response.status_code == 200, response.text
        return response.content.decode()

    def write(self, path: str, content: str, *, claims=None, expect=200):
        current = self.source(path)
        base = b"" if current is None or current["deleted"] else self.text(path).encode()
        base_sha = self.upload(base)
        incoming = self.upload(content.encode())
        request = {
            "operation_id": str(uuid.uuid4()),
            "device_sequence": self.next(),
            "path": path,
            "base_revision": 0 if current is None else current["revision"],
            "base_sha256": base_sha,
            "base_object_sha256": base_sha,
            "content_sha256": incoming,
            "client_timestamp": "2026-11-23T10:00:00Z",
        }
        if claims is not None:
            request["proposal_decisions"] = claims
        response = self.client.post("/v1/sources/apply", json=request, headers=self.headers)
        assert response.status_code == expect, response.text
        return response.json()

    def delete(self, path: str, *, expect=200):
        current = self.source(path)
        base_sha = self.upload(self.text(path).encode())
        request = {
            "publication_id": str(uuid.uuid4()),
            "mutations": [
                {
                    "action": "delete",
                    "operation_id": str(uuid.uuid4()),
                    "device_sequence": self.next(),
                    "path": path,
                    "base_revision": current["revision"],
                    "base_sha256": base_sha,
                    "base_object_sha256": base_sha,
                    "client_timestamp": "2026-11-23T10:00:00Z",
                }
            ],
        }
        response = self.client.post("/v1/source-publications", json=request, headers=self.headers)
        assert response.status_code == expect, response.text
        return response.json()

    def projects(self) -> list[dict]:
        response = self.client.get("/v1/library/projects", headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()["projects"]

    def project(self, key: str = PROJECT_ID) -> dict | None:
        return next((p for p in self.projects() if p["id"] == key), None)

    def change(self, action: str, *, expect=200, **values):
        project = self.project(values.get("project_id", PROJECT_ID))
        request = {
            "action": action,
            "operation_id": str(uuid.uuid4()),
            "project_id": PROJECT_ID,
            "base_revision": project["revision"] if project else 0,
            **values,
        }
        response = self.client.post("/v1/library/projects", json=request, headers=self.headers)
        assert response.status_code == expect, response.text
        return response.json()

    def conflicts(self) -> list[dict]:
        response = self.client.get("/v1/conflicts", headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()

    def resolve(self, conflict: dict, content: str, *, claims=None):
        sha = self.upload(content.encode())
        request = {
            "operation_id": str(uuid.uuid4()),
            "device_sequence": self.next(),
            "expected_revision": conflict["expected_revision"],
            "expected_sha256": conflict["current_sha256"],
            "content_sha256": sha,
            "client_timestamp": "2026-11-23T11:00:00Z",
        }
        if claims is not None:
            request["proposal_decisions"] = claims
        response = self.client.post(
            f"/v1/conflicts/{conflict['id']}/resolve", json=request, headers=self.headers
        )
        assert response.status_code == 200, response.text
        return response.json()

    def post(self, entity_type: str, collection: str, payload: dict, *, entity_id: str, base_revision=0):
        """One operation of /v1/operations (a comment, a note, feedback), as the apps send it."""
        operation = {
            "operation_id": str(uuid.uuid4()),
            "device_sequence": self.next(),
            "entity_type": entity_type,
            "entity_id": entity_id,
            "collection": collection,
            "base_revision": base_revision,
            "client_timestamp": payload.get("updated_at", "2026-11-27T10:00:00Z"),
            "payload": payload,
        }
        response = self.client.post("/v1/operations", json={"operations": [operation]}, headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()["results"][0]

    def comment(self, payload: dict, *, base_revision: int = 0) -> dict:
        return self.post(
            "logical_comment",
            "comments",
            payload,
            entity_id=payload["comment_id"],
            base_revision=base_revision,
        )

    def edit_comment(self, handle: LibraryHandle, comment_id: str, at: str, **changes) -> dict:
        """Change a comment as an app does: its Library's record, changed, against its revision."""
        revision, _deleted, payload = _comment(handle, comment_id)
        return self.comment({**payload, **changes, "updated_at": at}, base_revision=revision)

    def changes(self) -> list[dict]:
        response = self.client.get("/v1/changes", params={"limit": 1000}, headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()["changes"]


def _comment_payload(
    comment_id: str,
    document: dict,
    *,
    contents: str = "A comment.",
    parent: str | None = None,
    root: str | None = None,
    pdf_sha256: str = "0" * 64,
    at: str = "2026-11-27T10:00:00Z",
    author: str = "Taylor",
) -> dict:
    """A PDF comment of an app on a document of the Project (logical_comments_v1)."""
    return {
        "schema_version": 1,
        "comment_id": comment_id,
        "thread_root_id": root or comment_id,
        "parent_id": parent,
        "revision": 1,
        "created_at": at,
        "updated_at": at,
        "origin_id": "test-device",
        "deleted": False,
        "contents": contents,
        "author": author,
        "subtype": "Text",
        "selected_text": "",
        "color": [1.0, 1.0, 0.0],
        "priority": "normal",
        "needs_action": False,
        "location": None,
        "chatgpt_url": "",
        "origin": {
            "collection": Path(document["filename"]).stem,
            "document_id": document["document_id"],
            "pdf_sha256": pdf_sha256,
            "page_index": 0,
            "rect": [0.1, 0.2, 0.4, 0.25],
            "fragments": [],
        },
        "scope": {"state": "pdf_only", "reason": "awaiting_unique_source_anchor"},
    }


def _comment(handle: LibraryHandle, comment_id: str) -> tuple[int, bool, dict] | None:
    """(revision, deleted, payload) of a comment in one Library, or None."""
    with handle.session() as session:
        row = session.get(Entity, ("logical_comment", "comments", comment_id))
        return None if row is None else (row.revision, row.deleted, dict(row.payload))


def _link_writes(handle: LibraryHandle, link_id: str, entity_type: str = "logical_comment") -> int:
    with handle.session() as session:
        device = session.get(ProjectLink, link_id).device_id
        return session.scalar(
            select(func.count())
            .select_from(Operation)
            .where(Operation.device_id == device, Operation.entity_type == entity_type)
        )


def _shared_project(client, *, notes: str = NOTES) -> dict:
    """The owner's Project: a connected folder with one LaTeX document and a figure source."""
    owner = Device(client, OWNER)
    owner.change("create", name="Shared math", source_folder=None)
    folder = owner.project()["source_folders"][0]["project"]
    notes_path = folder + "/tex/source/notes.tex"
    owner.write(notes_path, notes)
    owner.write(folder + "/tex/fragments/figure.tex", "A figure caption.\n")
    owner.change("include_source", source_file=notes_path, new_document_id=str(uuid.uuid4()))
    return {
        "owner": owner,
        "member": Device(client, MEMBER),
        "folder": folder,
        "notes": notes_path,
        "manifest": pc.manifest_path(PROJECT_ID),
    }


def _share(client, **options) -> dict:
    return share_project(
        handles(client), PROJECT_ID, owner_library="default", member_username="dana", **options
    )


def _sync(client, link_id: str, *, errors: bool = False) -> dict:
    found = handles(client)
    report = LinkEngine(found["default"], found["dana"], link_id).sync()
    if not errors:
        assert not report.get("errors"), report
    return report


def _operations(handle: LibraryHandle) -> int:
    with handle.session() as session:
        return session.scalar(select(func.count()).select_from(Operation))


def _proposal(handle: LibraryHandle, proposal_id: str) -> dict | None:
    with handle.session() as session:
        row = session.get(Entity, ("proposal", "proposals", proposal_id))
        return None if row is None else row.payload


# ------------------------------------------------------------------ seeding


def test_share_seeds_the_member_library_with_the_project(router):
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    owner.change("set_review_kind", review_kind="project")
    report = _share(router)
    assert report["status"] == "active" and report["member_library"] == "dana"
    assert report["errors"] == {}

    original, replica = owner.project(), member.project()
    assert replica is not None and replica["name"] == "Shared math"
    assert replica["source_folders"] == original["source_folders"]
    assert [d["document_id"] for d in replica["documents"]] == [
        d["document_id"] for d in original["documents"]
    ]
    # Each person keeps their own review kind.
    assert original["review_kind"] == "project" and replica["review_kind"] == "knowledge"
    for path in (
        shared["notes"],
        shared["folder"] + "/tex/fragments/figure.tex",
        shared["manifest"],
        shared["folder"] + "/.ThoughtIgnore",
    ):
        assert member.source(path)["sha256"] == owner.source(path)["sha256"], path
    # Materialized in the member's worktree, and the other person's Library is not touched.
    found = handles(router)
    assert (found["dana"].worktree / shared["notes"]).read_text() == NOTES
    with found["carla"].session() as session:
        assert session.scalar(select(func.count()).select_from(SourceFile)) == 0
    # Each write carries its provenance: the owner's Library, username and device.
    with found["dana"].session() as session:
        operation = session.scalar(select(Operation).where(Operation.entity_id == shared["notes"]))
        provenance = json.loads(operation.provenance.removeprefix(project_links.PROVENANCE_PREFIX))
    assert provenance["library"] == "default" and provenance["username"] == "taylor"
    assert provenance["device_id"] == "test-device"
    # Both Libraries list the link.
    assert [
        (link["role"], link["peer_username"], link["status"])
        for link in router.get("/v1/project-links", headers=OWNER).json()["links"]
    ] == [("owner", "dana", "active")]
    assert [
        (link["role"], link["peer_username"])
        for link in router.get("/v1/project-links", headers=MEMBER).json()["links"]
    ] == [("member", "taylor")]
    assert router.get("/v1/project-links", headers=THIRD).json()["links"] == []
    assert "project_links_v1" in router.get("/v1/health").json()["capabilities"]


# ------------------------------------------------------------------ forwarding


def test_edits_cross_both_ways_within_a_second(libraries):
    app = LibraryRouter(
        libraries,
        refresh_seconds=0,
        project_links={"poll_seconds": 0.05, "discovery_seconds": 0.1, "request_builds": False},
    )
    with TestClient(app) as client:
        shared = _shared_project(client)
        owner, member = shared["owner"], shared["member"]
        _share(client)

        def arrives(device, path, expected) -> float:
            started = time.monotonic()
            while time.monotonic() - started < 5:
                if device.text(path) == expected:
                    return time.monotonic() - started
                time.sleep(0.02)
            raise AssertionError(f"{path} did not arrive")

        mine = NOTES.replace("First paragraph", "First paragraph, edited by the owner,")
        owner.write(shared["notes"], mine)
        assert arrives(member, shared["notes"], mine) < 1.0
        theirs = mine.replace("Third paragraph.", "Third paragraph, edited by the member.")
        member.write(shared["notes"], theirs)
        assert arrives(owner, shared["notes"], theirs) < 1.0
        new_file = shared["folder"] + "/tex/fragments/proof.tex"
        member.write(new_file, "A proof the member wrote.\n")
        assert arrives(owner, new_file, "A proof the member wrote.\n") < 1.0
        assert client.app.project_links is not None and client.app.project_links.rounds > 0
    # The service stops with the server.
    assert app.project_links._thread is None


def test_concurrent_edits_of_different_lines_merge_in_the_owners_library(router):
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    link_id = _share(router)["link_id"]
    owner.write(shared["notes"], NOTES.replace("First paragraph", "First paragraph (owner)"))
    member.write(shared["notes"], NOTES.replace("Third paragraph.", "Third paragraph (member)."))
    _sync(router, link_id)
    expected = NOTES.replace("First paragraph", "First paragraph (owner)").replace(
        "Third paragraph.", "Third paragraph (member)."
    )
    assert owner.text(shared["notes"]) == expected
    assert member.text(shared["notes"]) == expected


@pytest.mark.parametrize("resolver", ["member", "owner"])
def test_same_paragraph_conflict_is_shown_in_both_and_resolved_from_either(router, resolver):
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    link_id = _share(router)["link_id"]
    mine = NOTES.replace("Second paragraph, which", "Second paragraph (owner's words), which")
    theirs = NOTES.replace("Second paragraph, which", "Second paragraph (member's words), which")
    owner.write(shared["notes"], mine)
    member.write(shared["notes"], theirs)
    _sync(router, link_id)
    # Nothing was overwritten: each Library keeps its own text and shows the clash.
    assert owner.text(shared["notes"]) == mine and member.text(shared["notes"]) == theirs
    [in_owner], [in_member] = owner.conflicts(), member.conflicts()
    assert in_owner["path"] == in_member["path"] == shared["notes"]
    assert (in_owner["current_sha256"], in_owner["incoming_sha256"]) == (
        in_member["incoming_sha256"],
        in_member["current_sha256"],
    )
    # Waiting changes nothing.
    assert _sync(router, link_id)["errors"] == {}
    assert len(owner.conflicts()) == len(member.conflicts()) == 1
    resolution = NOTES.replace("Second paragraph, which", "Second paragraph (agreed words), which")
    if resolver == "member":
        member.resolve(in_member, resolution)
    else:
        owner.resolve(in_owner, resolution)
    _sync(router, link_id)
    assert owner.text(shared["notes"]) == member.text(shared["notes"]) == resolution
    assert owner.conflicts() == [] and member.conflicts() == []
    # Afterwards edits cross again.
    owner.write(shared["notes"], resolution + "% after\n")
    _sync(router, link_id)
    assert member.text(shared["notes"]) == resolution + "% after\n"


def test_a_proposal_accepted_by_the_member_is_accepted_in_the_owners_library(router):
    notes = NOTES.replace("Third paragraph.\n", PROPOSAL + "\n")
    shared = _shared_project(router, notes=notes)
    owner, member = shared["owner"], shared["member"]
    link_id = _share(router)["link_id"]
    found = handles(router)
    assert _proposal(found["dana"], "agent-share-1")["status"] == "pending"
    accepted = notes.replace(PROPOSAL, "Third paragraph, clarified.\n")
    from thoughts_server.proposal_decisions import wrappers

    wrapper_sha256 = wrappers(shared["notes"], notes)["agent-share-1"][0]
    member.write(
        shared["notes"],
        accepted,
        claims=[
            {
                "decision_id": str(uuid.uuid4()),
                "proposal_id": "agent-share-1",
                "action": "accept",
                "wrapper_sha256": wrapper_sha256,
                "source_file": shared["notes"],
                "decided_at": "2026-11-23T10:05:00.000Z",
                "origin": "desktop",
            }
        ],
    )
    assert _proposal(found["dana"], "agent-share-1")["status"] == "accepted"
    _sync(router, link_id)
    assert owner.text(shared["notes"]) == member.text(shared["notes"]) == accepted
    # Decided, not "removed outside Thoughts", in the owner's Library too.
    assert _proposal(found["default"], "agent-share-1")["status"] == "accepted"


def test_a_proposal_rejected_by_the_owner_is_rejected_in_the_members_library(router, monkeypatch):
    monkeypatch.setenv("THOUGHTS_PROPOSAL_DECISIONS_STRICT", "true")
    notes = NOTES.replace("Third paragraph.\n", PROPOSAL + "\n")
    shared = _shared_project(router, notes=notes)
    owner, member = shared["owner"], shared["member"]
    link_id = _share(router)["link_id"]
    from thoughts_server.proposal_decisions import wrappers

    rejected = notes.replace(PROPOSAL, "Third paragraph.\n")
    owner.write(
        shared["notes"],
        rejected,
        claims=[
            {
                "decision_id": str(uuid.uuid4()),
                "proposal_id": "agent-share-1",
                "action": "reject",
                "wrapper_sha256": wrappers(shared["notes"], notes)["agent-share-1"][0],
                "source_file": shared["notes"],
                "decided_at": "2026-11-23T10:05:00.000Z",
                "origin": "desktop",
            }
        ],
    )
    _sync(router, link_id)
    assert member.text(shared["notes"]) == rejected
    assert _proposal(handles(router)["dana"], "agent-share-1")["status"] == "rejected"


# ------------------------------------------------------------------ rights


def test_the_member_changes_the_structure_as_the_owner_does(router):
    """Since 26 Nov 2026 the member may do to the replica what the owner does to the Project (3);
    tests/test_project_links_member_rights.py goes through every kind of change."""
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    link_id = _share(router)["link_id"]
    document = member.project()["documents"][0]
    member.change("rename_document", document_id=document["document_id"], name="Mine")
    member.change("add_source_folder", name="More")
    member.change("rename", name="My math")
    manifest = json.loads(member.text(shared["manifest"]))
    manifest["document_names"][document["document_id"]] = "Renamed in the configuration"
    member.write(shared["manifest"], json.dumps(manifest, indent=2) + "\n")
    member.write(shared["notes"], NOTES + "% member's note\n")
    member.write(shared["folder"] + "/tex/fragments/extra.tex", "Extra.\n")
    member.delete(shared["folder"] + "/tex/fragments/figure.tex")
    member.change("set_review_kind", review_kind="project")
    member.change("set_document_published", document_id=document["document_id"], published=False)
    _sync(router, link_id)
    project = owner.project()
    assert project["name"] == "My math"
    assert "More" in [folder["folder"] for folder in project["source_folders"]]
    assert project["unpublished_documents"][0]["document_id"] == document["document_id"]
    assert project["unpublished_documents"][0]["name"] == "Renamed in the configuration"
    assert owner.text(shared["notes"]) == NOTES + "% member's note\n"
    assert owner.text(shared["folder"] + "/tex/fragments/extra.tex") == "Extra.\n"
    assert owner.text(shared["folder"] + "/tex/fragments/figure.tex") is None
    assert owner.project()["review_kind"] == "knowledge" and member.project()["review_kind"] == "project"
    # The owner's changes reach the member as before.
    owner.change("rename_document", document_id=document["document_id"], name="Owner's title")
    _sync(router, link_id)
    names = json.loads(member.text(shared["manifest"]))["document_names"]
    assert names[document["document_id"]] == "Owner's title"


def test_another_library_is_untouched(router):
    shared = _shared_project(router)
    third = Device(router, THIRD)
    third.write("docs-carla/tex/source/own.tex", "Carla's own.\n")
    found = handles(router)
    before = _operations(found["carla"])
    link_id = _share(router)["link_id"]
    shared["owner"].write(shared["notes"], NOTES + "% more\n")
    shared["member"].write(shared["folder"] + "/tex/fragments/b.tex", "B.\n")
    # What stays in its Library (15): notes, likes and dislikes, reading overlays, and comments on
    # documents of other Projects.
    owner, member = shared["owner"], shared["member"]
    document = owner.project()["documents"][0]
    note = {
        "schema_version": 1,
        "comment_id": "note-owner",
        "thread_root_id": "note-owner",
        "parent_id": None,
        "revision": 1,
        "created_at": "2026-11-27T10:00:00Z",
        "updated_at": "2026-11-27T10:00:00Z",
        "origin_id": "test-device",
        "contents": "An idea of my own.",
        "subtype": "Note",
        "deleted": False,
        "project": None,
        "origin": None,
        "scope": {"state": "standalone"},
    }
    owner.comment(note)
    member.comment({**note, "comment_id": "note-member", "thread_root_id": "note-member"})
    elsewhere = {"filename": "another-paper.pdf", "document_id": str(uuid.uuid4())}
    owner.comment(_comment_payload("c-elsewhere", elsewhere, contents="On another Project's paper."))
    member.comment(_comment_payload("c-elsewhere-m", elsewhere, contents="The member's other paper."))
    owner.comment(_comment_payload("c-shared", document, contents="On the shared notes."))
    for entity_type, collection, identity in (
        ("document_feedback", "document-feedback", {"feedback_id": "f-1"}),
        ("reading_overlay", "reading-overlays", {"overlay_id": "o-1"}),
        ("review_card_feedback", "review-feedback", {"feedback_id": "rf-1"}),
    ):
        with found["default"].session() as session:
            entity_id = next(iter(identity.values()))
            session.add(
                Entity(
                    entity_type=entity_type,
                    collection=collection,
                    entity_id=entity_id,
                    revision=1,
                    deleted=False,
                    winner_operation_id=entity_id,
                    payload={**identity, "document": {"document_id": document["document_id"]}},
                )
            )
            session.commit()
    _sync(router, link_id)
    assert _operations(found["carla"]) == before
    assert third.project() is None
    assert third.text("docs-carla/tex/source/own.tex") == "Carla's own.\n"
    with found["carla"].session() as session:
        assert session.scalar(select(func.count()).select_from(ProjectLink)) == 0
    assert _comment(found["dana"], "c-shared") is not None
    for comment_id in ("note-owner", "c-elsewhere"):
        assert _comment(found["dana"], comment_id) is None, comment_id
    for comment_id in ("note-member", "c-elsewhere-m"):
        assert _comment(found["default"], comment_id) is None, comment_id
    with found["dana"].session() as session:
        assert not session.scalars(
            select(Entity).where(
                Entity.entity_type.in_(("document_feedback", "reading_overlay", "review_card_feedback"))
            )
        ).all()


# ------------------------------------------------------------------ markers without records


def test_markers_of_the_other_persons_cards_are_kept_and_ignored(router):
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    link_id = _share(router)["link_id"]
    marked = NOTES.replace(
        "Second paragraph, which both people like to edit.\n",
        f"\\ReviewCardMaskStart{{{CARD}}}{{0}}%\nSecond paragraph, which both people like to edit.\n"
        f"\\ReviewCardMaskEnd{{{CARD}}}{{0}}%\n",
    )
    member.write(shared["notes"], marked)
    _sync(router, link_id)
    assert owner.text(shared["notes"]) == marked
    found = handles(router)
    with found["default"].session() as session:
        # No card, comment or job of the owner's Library names the member's card.
        assert not [
            entity
            for entity in session.scalars(select(Entity))
            if entity.entity_type != "proposal" and CARD in json.dumps(entity.payload)
        ]
        from thoughts_server.models import ReviewReanchorJob

        assert session.scalar(select(func.count()).select_from(ReviewReanchorJob)) == 0
    # An edit elsewhere keeps the markers byte for byte, and they come back to the member unchanged.
    edited = marked.replace("First paragraph", "First paragraph (owner)")
    owner.write(shared["notes"], edited)
    _sync(router, link_id)
    assert owner.text(shared["notes"]) == member.text(shared["notes"]) == edited
    # A comment marker without a record is kept the same way.
    commented = edited.replace("Third paragraph.", "\\CommentAnchor{c-member-1}{Third}{}Third paragraph.")
    member.write(shared["notes"], commented)
    _sync(router, link_id)
    assert owner.text(shared["notes"]) == commented
    with found["default"].session() as session:
        assert (
            session.scalar(
                select(func.count()).select_from(Entity).where(Entity.entity_type == "logical_comment")
            )
            == 0
        )


# ------------------------------------------------------------------ refusals


def test_collisions_and_unsandboxed_libraries_refuse_to_link(router, libraries):
    _shared_project(router)
    member = Device(router, MEMBER)
    found = handles(router)
    # The member's Library already has a Project of the same name.
    member.change("create", name="shared MATH", project_id="new:0190a000-0000-7000-8000-0000000000cc")
    with pytest.raises(ProjectLinkError) as refused:
        _share(router)
    assert refused.value.error_code == "project_link_collision"
    assert {"kind": "project_name", "name": "shared MATH"} in refused.value.details["collisions"]
    # A source folder of the same name.
    folder = Device(router, OWNER).project()["source_folders"][0]["project"]
    member.write(folder + "/tex/source/mine.tex", "Mine.\n")
    with pytest.raises(ProjectLinkError) as refused:
        _share(router)
    assert {"kind": "source_folder", "name": folder} in refused.value.details["collisions"]
    with found["dana"].session() as session:
        assert session.scalar(select(func.count()).select_from(ProjectLink)) == 0
    # Either Library without the sandbox: refused before anything else.
    unsandboxed = dict(found)
    unsandboxed["default"] = replace(
        found["default"], settings=replace(found["default"].settings, sandbox_builds=False)
    )
    with pytest.raises(ProjectLinkError) as refused:
        share_project(unsandboxed, PROJECT_ID, owner_library="default", member_username="dana")
    assert refused.value.error_code == "project_link_sandbox_off"
    # An unknown username, or the owner's own.
    for username in ("nobody", "taylor"):
        with pytest.raises(ProjectLinkError) as refused:
            share_project(found, PROJECT_ID, owner_library="default", member_username=username)
        assert refused.value.error_code == "project_link_unknown_member"


def test_an_unsandboxed_library_suspends_a_link(router):
    shared = _shared_project(router)
    link_id = _share(router)["link_id"]
    shared["owner"].write(shared["notes"], NOTES + "% later\n")
    found = handles(router)
    owner = replace(found["default"], settings=replace(found["default"].settings, sandbox_builds=False))
    assert LinkEngine(owner, found["dana"], link_id).sync()["status"] == "suspended"
    assert shared["member"].text(shared["notes"]) == NOTES


def test_a_shared_project_cannot_be_shared_twice_or_reshared_by_the_member(router):
    _shared_project(router)
    _share(router)
    with pytest.raises(ProjectLinkError) as refused:
        _share(router)
    assert refused.value.error_code == "project_link_exists"
    with pytest.raises(ProjectLinkError) as refused:
        share_project(handles(router), PROJECT_ID, owner_library="dana", member_username="carla")
    assert refused.value.error_code == "project_link_exists"


# ------------------------------------------------------------------ unlinking


def test_unshare_leaves_the_member_a_frozen_copy(router):
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    link_id = _share(router)["link_id"]
    result = unshare_project(
        handles(router), "Shared math", owner_library="default", member_username="dana", reason="leave"
    )
    assert (result["status"], result["member_status"], result["end_reason"]) == ("ended", "frozen", "leave")
    owner.write(shared["notes"], NOTES + "% owner, later\n")
    member.write(shared["notes"], NOTES + "% member, later\n")
    assert _sync(router, link_id)["status"] == "not_live"
    service = ProjectLinkService(handles(router), request_builds=False)
    assert service.run_once(force=True) == 0
    assert owner.text(shared["notes"]) == NOTES + "% owner, later\n"
    assert member.text(shared["notes"]) == NOTES + "% member, later\n"
    # The copy is the member's own now: no owner-only refusals.
    document = member.project()["documents"][0]
    member.change("rename_document", document_id=document["document_id"], name="My copy")
    assert [link["status"] for link in router.get("/v1/project-links", headers=MEMBER).json()["links"]] == [
        "frozen"
    ]


def test_removing_the_project_ends_the_link(router):
    shared = _shared_project(router)
    link_id = _share(router)["link_id"]
    shared["owner"].change("remove")
    assert _sync(router, link_id)["reason"] == "owner_removed_project"
    assert shared["member"].project() is not None
    assert [
        link["end_reason"] for link in router.get("/v1/project-links", headers=MEMBER).json()["links"]
    ] == ["owner_removed_project"]


# ------------------------------------------------------------------ idempotence and audit


def test_comparisons_and_retries_are_idempotent(router):
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    link_id = _share(router)["link_id"]
    found = handles(router)
    counts = (_operations(found["default"]), _operations(found["dana"]))
    for _ in range(3):
        _sync(router, link_id)
    assert (_operations(found["default"]), _operations(found["dana"])) == counts
    # A crash after the write and before the base was saved: the retry answers duplicate.
    owner.write(shared["notes"], NOTES + "% once\n")
    with found["default"].session() as session:
        state = session.get(ProjectLinkPath, (link_id, shared["notes"]))
        old = (state.base_sha256, state.owner_revision, state.member_revision)
    _sync(router, link_id)
    after_first = (_operations(found["default"]), _operations(found["dana"]))
    with found["default"].session() as session:
        state = session.get(ProjectLinkPath, (link_id, shared["notes"]))
        state.base_sha256, state.owner_revision, state.member_revision = old
        session.commit()
    _sync(router, link_id)
    member.write(shared["notes"], NOTES + "% once\n% twice\n")
    with found["default"].session() as session:
        state = session.get(ProjectLinkPath, (link_id, shared["notes"]))
        pushed_from = (state.base_sha256, state.owner_revision, state.member_revision)
    _sync(router, link_id)
    with found["default"].session() as session:
        state = session.get(ProjectLinkPath, (link_id, shared["notes"]))
        state.base_sha256, state.owner_revision, state.member_revision = pushed_from
        session.commit()
    before_retry = (_operations(found["default"]), _operations(found["dana"]))
    _sync(router, link_id)
    assert (_operations(found["default"]), _operations(found["dana"])) == before_retry
    assert owner.text(shared["notes"]) == member.text(shared["notes"]) == NOTES + "% once\n% twice\n"
    assert after_first[1] == counts[1] + 1
    # No echo: each change made exactly one write in the other Library.
    with found["dana"].session() as session:
        link_device = session.get(ProjectLink, link_id).device_id
        installs = session.scalar(
            select(func.count())
            .select_from(Operation)
            .where(Operation.device_id == link_device, Operation.entity_id == shared["notes"])
        )
    with found["default"].session() as session:
        link_device = session.get(ProjectLink, link_id).device_id
        forwards = session.scalar(
            select(func.count())
            .select_from(Operation)
            .where(Operation.device_id == link_device, Operation.entity_id == shared["notes"])
        )
    assert (installs, forwards) == (2, 1)
    # Comments are compared, not replayed (15): each one is written once in the other Library.
    document = owner.project()["documents"][0]
    owner.comment(_comment_payload("c-once", document, contents="From the owner."))
    member.comment(
        _comment_payload("c-twice", document, contents="From the member.", at="2026-11-27T10:01:00Z")
    )
    _sync(router, link_id)
    settled = (_operations(found["default"]), _operations(found["dana"]))
    for _ in range(3):
        _sync(router, link_id)
    assert (_operations(found["default"]), _operations(found["dana"])) == settled
    # A crash after the writes and before the bases were saved: the next comparison only saves them.
    with found["default"].session() as session:
        rows = session.scalars(
            select(ProjectLinkPath).where(ProjectLinkPath.path.startswith(project_links.COMMENT_STATE))
        ).all()
        assert sorted(row.path for row in rows) == [
            project_links.COMMENT_STATE + "c-once",
            project_links.COMMENT_STATE + "c-twice",
        ]
        for row in rows:
            session.delete(row)
        session.commit()
    _sync(router, link_id)
    _sync(router, link_id)
    assert (_operations(found["default"]), _operations(found["dana"])) == settled
    assert (_link_writes(found["default"], link_id), _link_writes(found["dana"], link_id)) == (1, 1)


def test_audit_finds_a_tampered_copy(router):
    shared = _shared_project(router)
    _share(router)
    found = handles(router)
    audit = audit_project_link(found, PROJECT_ID, owner_library="default", member_username="dana")
    assert audit["ok"] and audit["pending"] == [] and audit["in_sync"] == audit["paths"] >= 4
    # Bytes of the member's object changed on disk.
    member = found["dana"]
    with member.session() as session:
        source = session.get(SourceFile, shared["notes"])
        object_path = member.store.path(source.object_sha256)
    object_path.chmod(0o644)
    object_path.write_bytes(b"tampered\n")
    # A worktree file edited by hand, and a version no operation produced.
    figure = shared["folder"] + "/tex/fragments/figure.tex"
    (member.worktree / figure).write_text("edited on disk\n")
    with member.session() as session:
        record = member.store.put_bytes(session, b"slipped in\n", "text/plain")
        row = session.get(SourceFile, shared["folder"] + "/.ThoughtIgnore")
        row.sha256 = row.object_sha256 = record.sha256
        session.commit()
    audit = audit_project_link(found, PROJECT_ID, owner_library="default", member_username="dana")
    assert not audit["ok"]
    problems = {(problem["path"], problem["problem"]) for problem in audit["problems"]}
    assert (shared["notes"], "corrupt_object") in problems
    assert (figure, "worktree_differs") in problems
    assert (shared["folder"] + "/.ThoughtIgnore", "unexplained_version") in problems
    assert all(problem["library"] == "dana" for problem in audit["problems"])


# ------------------------------------------------------------------ storage


def test_migration_0039_creates_and_drops_the_link_tables(tmp_path, monkeypatch):
    from test_agent_notes import alembic_config

    from alembic import command

    url = f"sqlite:///{tmp_path / 'migrated.db'}"
    monkeypatch.setenv("THOUGHTS_DATABASE_URL", url)
    tables = {"project_links", "project_link_paths"}
    engine = sa.create_engine(url)
    try:
        Base.metadata.create_all(
            engine, tables=[table for table in Base.metadata.sorted_tables if table.name not in tables]
        )
        config = alembic_config(url)
        command.stamp(config, "0038_review_drafts")
        command.upgrade(config, "0039_project_links")
        inspector = sa.inspect(engine)
        for name in tables:
            assert {column["name"] for column in inspector.get_columns(name)} == set(
                Base.metadata.tables[name].columns.keys()
            )
            assert {index["name"] for index in inspector.get_indexes(name)} == {
                index.name for index in Base.metadata.tables[name].indexes
            }
        assert set(inspector.get_pk_constraint("project_link_paths")["constrained_columns"]) == {
            "link_id",
            "path",
        }
        command.downgrade(config, "0038_review_drafts")
        assert not tables & set(sa.inspect(engine).get_table_names())
        # A server that auto-created its whole schema already has both tables.
        Base.metadata.create_all(engine)
        command.upgrade(config, "0039_project_links")
        with engine.connect() as connection:
            assert (
                connection.scalar(sa.text("select version_num from alembic_version")) == "0039_project_links"
            )
    finally:
        engine.dispose()


def test_migration_0039_is_the_head():
    from alembic.script import ScriptDirectory
    from test_agent_notes import alembic_config

    assert ScriptDirectory.from_config(alembic_config("sqlite://")).get_heads() == ["0042_server_agents"]


def test_a_library_without_the_link_tables_still_takes_source_writes(tmp_path):
    """The member guard looks for the tables before reading them (an old schema, a partial test schema)."""
    from thoughts_server.object_store import ObjectStore
    from thoughts_server.sources import _apply_source

    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(
        engine,
        tables=[
            table
            for table in Base.metadata.sorted_tables
            if table.name not in {"project_links", "project_link_paths"}
        ],
    )
    with sa.orm.Session(engine) as session:
        from thoughts_server.library_projects import _save_source

        _save_source(
            session,
            ObjectStore(tmp_path / "objects"),
            tmp_path,
            str(uuid.uuid4()),
            "docs-x/tex/source/a.tex",
            b"Hello\n",
        )
        session.commit()
        assert session.get(SourceFile, "docs-x/tex/source/a.tex") is not None
    assert _apply_source is not None


# ------------------------------------------------------------------ what else crosses


def _pdf() -> bytes:
    from io import BytesIO

    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=300)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_imported_pdfs_html_pages_and_build_inputs_cross(router):
    shared = _shared_project(router)
    owner, member, folder = shared["owner"], shared["member"], shared["folder"]
    pdf = _pdf()
    pdf_sha = owner.upload(pdf)
    document_id = str(uuid.uuid4())
    response = router.post(
        "/v1/library/imports",
        headers=OWNER,
        json={"document_id": document_id, "filename": "paper.pdf", "object_sha256": pdf_sha},
    )
    assert response.status_code == 200, response.text
    owner.change("import", filename="paper.pdf", sha256=pdf_sha, name="Paper")
    page = b"<!doctype html><title>e</title><p>tangent</p>\n"
    page_sha = owner.upload(page)
    page_path = folder + "/tex/support/html/e.html"
    response = router.post(
        "/v1/html-pages",
        headers=OWNER,
        json={
            "operation_id": str(uuid.uuid4()),
            "folder": folder,
            "changes": [{"path": page_path, "sha256": page_sha, "base_sha256": None}],
        },
    )
    assert response.status_code == 200, response.text
    notes_pdf = owner.project()["documents"][0]["filename"]
    figure = b"\x89PNG figure bytes"
    figure_sha = owner.upload(figure)
    response = router.post(
        "/v1/build-input-snapshots",
        headers=OWNER,
        json={
            "target": notes_pdf,
            "project": folder,
            "entries": [
                {
                    "path": folder + "/tex/assets/fig.png",
                    "sha256": figure_sha,
                    "size_bytes": len(figure),
                    "media_type": "image/png",
                    "role": "asset",
                }
            ],
        },
    )
    assert response.status_code == 200, response.text
    snapshot_sha = response.json()["sha256"]
    link_id = _share(router)["link_id"]

    found = handles(router)
    replica = member.project()
    imported = [d for d in replica["documents"] if d.get("imported")]
    assert [(d["filename"], d["document_id"]) for d in imported] == [("paper.pdf", document_id)]
    assert member.client.get("/v1/objects/" + pdf_sha, headers=MEMBER).content == pdf
    library = router.get("/v1/library", headers=MEMBER).json()
    assert "paper.pdf" in {entry["filename"] for entry in library["publications"]}
    assert (found["dana"].docs / "current_pdfs" / "paper.pdf").read_bytes() == pdf
    # The page list is a source; the page it names is copied with it.
    assert member.text(folder + "/tex/support/thoughts_html_attachments.txt") is not None
    assert member.client.get("/v1/objects/" + page_sha, headers=MEMBER).content == page
    from thoughts_server.models import BuildInputSnapshot

    with found["dana"].session() as session:
        assert session.get(BuildInputSnapshot, snapshot_sha) is not None
    # The member's newer build inputs reach the owner.
    newer = b"\x89PNG newer figure"
    newer_sha = member.upload(newer)
    response = router.post(
        "/v1/build-input-snapshots",
        headers=MEMBER,
        json={
            "target": notes_pdf,
            "project": folder,
            "entries": [
                {
                    "path": folder + "/tex/assets/fig.png",
                    "sha256": newer_sha,
                    "size_bytes": len(newer),
                    "media_type": "image/png",
                    "role": "asset",
                }
            ],
        },
    )
    assert response.status_code == 200, response.text
    _sync(router, link_id)
    from thoughts_server.build_inputs import latest_build_input_snapshot

    with found["default"].session() as session:
        assert latest_build_input_snapshot(session, notes_pdf).sha256 == response.json()["sha256"]
    kept = response.json()["sha256"]
    # A list without the figure (a device that has not downloaded it yet, 24 Nov 2026) stays on its
    # side: the owner's PDF keeps building with the figure.
    response = router.post(
        "/v1/build-input-snapshots",
        headers=MEMBER,
        json={"target": notes_pdf, "project": folder, "entries": []},
    )
    assert response.status_code == 200, response.text
    report = _sync(router, link_id)
    with found["default"].session() as session:
        assert latest_build_input_snapshot(session, notes_pdf).sha256 == kept
    assert report.get("build_inputs_held", 0) >= 1, report
    # A page the member adds reaches the owner with its bytes.
    theirs = b"<!doctype html><title>m</title><p>member</p>\n"
    theirs_sha = member.upload(theirs)
    response = router.post(
        "/v1/html-pages",
        headers=MEMBER,
        json={
            "operation_id": str(uuid.uuid4()),
            "folder": folder,
            "changes": [
                {"path": folder + "/tex/support/html/m.html", "sha256": theirs_sha, "base_sha256": None}
            ],
        },
    )
    assert response.status_code == 200, response.text
    _sync(router, link_id)
    pages = router.get("/v1/html-pages", headers=OWNER, params={"folder": folder}).json()["pages"]
    assert {page["path"] for page in pages} == {page_path, folder + "/tex/support/html/m.html"}
    assert owner.client.get("/v1/objects/" + theirs_sha, headers=OWNER).content == theirs
    assert audit_project_link(found, PROJECT_ID, owner_library="default", member_username="dana")["ok"]
    # The member removes the shared PDF from their Library: it goes from the owner's too (3).
    removal = router.post(
        "/v1/library/removals", headers=MEMBER, json={"filename": "paper.pdf", "expected_sha256": pdf_sha}
    )
    assert removal.status_code == 200, removal.text
    _sync(router, link_id)
    assert "paper.pdf" not in {
        entry["filename"] for entry in router.get("/v1/library", headers=OWNER).json()["publications"]
    }
    assert not (found["default"].docs / "current_pdfs" / "paper.pdf").exists()


def test_a_folder_the_owner_adds_later_is_copied_unless_it_collides(router):
    from thoughts_server.source_folder_names import import_folder_name

    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    link_id = _share(router)["link_id"]
    owner.change("add_source_folder", name="Figures")
    _sync(router, link_id)
    added = [f["project"] for f in owner.project()["source_folders"] if f["folder"] == "Figures"][0]
    assert (
        member.source(added + "/.ThoughtIgnore")["sha256"]
        == owner.source(added + "/.ThoughtIgnore")["sha256"]
    )
    assert added in [f["project"] for f in member.project()["source_folders"]]
    # A folder whose name the member's Library already uses is blocked, and the configuration that
    # declares it is held back, so the member's catalogue stays valid.
    operation_id = str(uuid.uuid4())
    taken = import_folder_name("Tables", operation_id)
    member.write(taken + "/own.tex", "The member's own folder.\n")
    owner.change("add_source_folder", name="Tables", operation_id=operation_id)
    report = _sync(router, link_id)
    assert report["blocked_folders"] == [taken]
    assert member.text(taken + "/own.tex") == "The member's own folder.\n"
    assert taken not in [f["project"] for f in member.project()["source_folders"]]
    links = router.get("/v1/project-links", headers=OWNER).json()["links"]
    assert links[0]["blocked_folders"] == [taken] and "blocked folders" in links[0]["last_error"]
    # Text edits of the other folders still cross.
    owner.write(shared["notes"], NOTES + "% still linked\n")
    _sync(router, link_id)
    assert member.text(shared["notes"]) == NOTES + "% still linked\n"


def test_deletions_cross_and_an_edit_wins_over_a_deletion(router):
    shared = _shared_project(router)
    owner, member, folder = shared["owner"], shared["member"], shared["folder"]
    link_id = _share(router)["link_id"]
    figure = folder + "/tex/fragments/figure.tex"
    owner.delete(figure)
    _sync(router, link_id)
    assert member.text(figure) is None and member.source(figure)["deleted"]
    # Brought back by the member: the owner gets it again.
    member.write(figure, "Back again.\n")
    _sync(router, link_id)
    assert owner.text(figure) == "Back again.\n"
    # The member deletes what the owner just changed: the owner's edit stays, in both.
    owner.write(figure, "Changed by the owner.\n")
    member.delete(figure)
    _sync(router, link_id)
    assert owner.text(figure) == member.text(figure) == "Changed by the owner.\n"


def test_a_conflict_closed_in_both_libraries_separately_settles(router):
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    link_id = _share(router)["link_id"]
    owner.write(shared["notes"], NOTES.replace("Second paragraph", "Second (owner)"))
    member.write(shared["notes"], NOTES.replace("Second paragraph", "Second (member)"))
    _sync(router, link_id)
    [in_owner], [in_member] = owner.conflicts(), member.conflicts()
    agreed = NOTES.replace("Second paragraph", "Second (agreed)")
    owner.resolve(in_owner, agreed)
    member.resolve(in_member, agreed)
    _sync(router, link_id)
    assert owner.text(shared["notes"]) == member.text(shared["notes"]) == agreed
    assert owner.conflicts() == [] and member.conflicts() == []
    owner.write(shared["notes"], agreed + "% next\n")
    _sync(router, link_id)
    assert member.text(shared["notes"]) == agreed + "% next\n"


def test_admin_commands_share_audit_and_unshare(router, libraries, monkeypatch, capsys):
    import sys

    from thoughts_server.cli import admin_main

    _shared_project(router)
    default = libraries[0]
    for name, value in {
        "THOUGHTS_DATABASE_URL": default.database_url,
        "THOUGHTS_OBJECT_ROOT": str(default.object_root),
        "THOUGHTS_STATE_ROOT": str(default.state_root),
        "THOUGHTS_WORKTREE_ROOT": str(default.worktree_root),
        "THOUGHTS_DOCS_ROOT": str(default.worktree_root),
        "THOUGHTS_SANDBOX_BUILDS": "true",
        "THOUGHTS_LIBRARIES_FILE": str(default.state_root.parent / "libraries.json"),
        "THOUGHTS_TOOLCHAIN_KEY": default.toolchain_key,
    }.items():
        monkeypatch.setenv(name, value)

    def run(*argv) -> tuple[int, dict]:
        monkeypatch.setattr(sys, "argv", ["thoughts-admin", *argv])
        code = 0
        try:
            admin_main()
        except SystemExit as stop:
            code = stop.code or 0
        return code, json.loads(capsys.readouterr().out)

    code, report = run("share-project", "Shared math", "--owner-library", "default", "--with", "dana")
    assert code == 0 and report["status"] == "active" and report["member_library"] == "dana"
    # The member's Library builds its own PDFs: the link asked it for a render check.
    from thoughts_server.models import BuildJob

    with handles(router)["dana"].session() as session:
        builds = list(session.scalars(select(BuildJob)))
        link_device = session.scalar(select(ProjectLink.device_id))
    assert [(build.target, build.requested_by) for build in builds] == [("all", link_device)]
    code, again = run("share-project", "Shared math", "--owner-library", "default", "--with", "dana")
    assert code == 1 and again["error_code"] == "project_link_exists"
    code, audit = run("audit-project-link", "Shared math", "--owner-library", "default", "--with", "dana")
    assert code == 0 and audit["ok"] and audit["in_sync"] == audit["paths"]
    code, ended = run("unshare-project", "Shared math", "--owner-library", "default", "--with", "dana")
    assert code == 0 and ended["end_reason"] == "revoke"
    assert Device(router, MEMBER).project() is not None


def test_an_interrupted_share_is_completed_by_running_it_again(router, monkeypatch):
    shared = _shared_project(router)
    original = LinkEngine._sync_record
    calls = []

    def fails_once(self):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the server stopped")
        return original(self)

    monkeypatch.setattr(LinkEngine, "_sync_record", fails_once)
    with pytest.raises(RuntimeError):
        _share(router)
    found = handles(router)
    with found["dana"].session() as session:
        assert session.scalar(select(ProjectLink.status)) == "seeding"
        # As if the member's row had never been written.
        session.delete(session.scalar(select(ProjectLink)))
        session.commit()
    # Not yet a link: the service leaves it alone, and the member's writes are not guarded.
    assert ProjectLinkService(found, request_builds=False).run_once(force=True) == 0
    report = _share(router)
    assert report["status"] == "active" and report["errors"] == {}
    assert shared["member"].project()["name"] == "Shared math"
    statuses = [
        link["status"]
        for client_headers in (OWNER, MEMBER)
        for link in router.get("/v1/project-links", headers=client_headers).json()["links"]
    ]
    assert statuses == ["active", "active"]


def test_a_url_import_into_the_replica_reaches_the_owner(router, monkeypatch):
    _shared_project(router)
    link_id = _share(router)["link_id"]
    pdf = _pdf()
    monkeypatch.setattr(
        "thoughts_server.library_url_imports.fetch_pdf", lambda url, staged, **options: staged.write(pdf)
    )
    response = router.post(
        "/v1/library/url-imports",
        headers=MEMBER,
        json={"project": "Shared math", "name": "A paper", "url": "https://thoughts.example.org/a.pdf"},
    )
    assert response.status_code == 200, response.text
    filename = response.json()["filename"]
    _sync(router, link_id)
    owner = Device(router, OWNER)
    assert filename in {document.get("filename") for document in owner.project()["documents"]}
    assert (handles(router)["default"].docs / "current_pdfs" / filename).read_bytes() == pdf


def test_a_page_list_brings_its_pages_when_it_crosses(router, monkeypatch):
    """The pages a page list names are copied before the list is written, in both directions.

    The service's repair pass (``_copy_listed_pages``) runs before the comparison reads the
    sources; a list published right after it was forwarded without its pages (seen on
    PostgreSQL: the owner's list named a page the owner's Library did not have yet).
    """
    shared = _shared_project(router)
    owner, member, folder = shared["owner"], shared["member"], shared["folder"]
    link_id = _share(router)["link_id"]
    # As if every list changed just after the repair pass had read it.
    monkeypatch.setattr(LinkEngine, "_copy_listed_pages", lambda self, folders: None)
    for writer, reader, name in ((member, owner, "m"), (owner, member, "o")):
        page = f"<!doctype html><title>{name}</title><p>{name}</p>\n".encode()
        page_sha = writer.upload(page)
        response = router.post(
            "/v1/html-pages",
            headers=writer.headers,
            json={
                "operation_id": str(uuid.uuid4()),
                "folder": folder,
                "changes": [
                    {
                        "path": f"{folder}/tex/support/html/{name}.html",
                        "sha256": page_sha,
                        "base_sha256": None,
                    }
                ],
            },
        )
        assert response.status_code == 200, response.text
        _sync(router, link_id)
        listed = reader.text(folder + "/tex/support/thoughts_html_attachments.txt")
        assert page_sha in listed
        assert reader.client.get("/v1/objects/" + page_sha, headers=reader.headers).content == page


def test_the_service_is_woken_once_the_write_is_visible(router, monkeypatch):
    """A source write wakes the link service after its commit, not at its flush: woken earlier,
    the service read the Library before the write was visible and the change waited for the
    next poll (seen on PostgreSQL)."""
    shared = _shared_project(router)
    found = handles(router)
    seen = []

    def notified():
        with found["default"].session() as session:
            seen.append(session.get(SourceFile, shared["notes"]).sha256)

    monkeypatch.setattr(project_links, "notify_write", notified)
    edited = NOTES + "% visible when the service wakes\n"
    shared["owner"].write(shared["notes"], edited)
    assert seen and seen[-1] == hashlib.sha256(edited.encode()).hexdigest()


def test_a_configuration_brings_the_pdfs_it_declares(router, monkeypatch):
    """The member's catalogue lists every PDF the installed configuration declares, with its
    fingerprint, so the PDF's bytes are copied before the configuration is installed, not only
    later in the pass with its publication (seen on PostgreSQL: a 404 for a listed PDF)."""
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    link_id = _share(router)["link_id"]
    pdf = _pdf()
    pdf_sha = owner.upload(pdf)
    response = router.post(
        "/v1/library/imports",
        headers=OWNER,
        json={"document_id": str(uuid.uuid4()), "filename": "later.pdf", "object_sha256": pdf_sha},
    )
    assert response.status_code == 200, response.text
    owner.change("import", filename="later.pdf", sha256=pdf_sha, name="Later")
    # As if the pass had stopped after the sources, before the imported PDFs.
    monkeypatch.setattr(LinkEngine, "_sync_imported_pdfs", lambda self, value, blocked: None)
    _sync(router, link_id)
    listed = {d.get("filename"): d for d in member.project()["documents"]}
    assert listed["later.pdf"]["sha256"] == pdf_sha
    assert member.client.get("/v1/objects/" + pdf_sha, headers=MEMBER).content == pdf


def test_a_render_check_refused_by_a_concurrent_snapshot_is_made_again(router, monkeypatch, caplog):
    """A client's build-input snapshot committed during the link's render check makes the check's
    second read of the inputs differ, and the build request is refused (seen on PostgreSQL); the
    link makes the check again at once instead of dropping it."""
    _shared_project(router)
    found = handles(router)
    calls = []

    def refused_once(session, device_id, target, toolchain_key, **options):
        calls.append(target)
        if len(calls) == 1:
            raise ValueError("requested build input snapshot does not exist")
        return {"status": "queued"}

    monkeypatch.setattr("thoughts_server.builds.conditional_render_check", refused_once)
    project_links._render(found["default"], "test-device")
    assert calls == ["all", "all"]
    assert "render check" not in caplog.text


# ------------------------------------------------------------------ comments (15)


def _built(handle: LibraryHandle, document: dict, content: bytes, folder: str) -> str:
    """A PDF of a source document as that Library's own build published it."""
    from thoughts_server.models import Publication

    with handle.session() as session:
        record = handle.store.put_bytes(session, content, "application/pdf")
        session.add(
            Publication(
                filename=document["filename"],
                document_id=document["document_id"],
                object_sha256=record.sha256,
                size_bytes=len(content),
                project=folder,
                metadata_json={"filename": document["filename"]},
            )
        )
        session.commit()
        return record.sha256


def _anchor_jobs(handle: LibraryHandle) -> int:
    from thoughts_server.models import AnnotationAnchorJob

    with handle.session() as session:
        return session.scalar(select(func.count()).select_from(AnnotationAnchorJob))


def test_a_pdf_comment_crosses_with_its_pdf_and_no_anchor_job(router):
    from thoughts_server.models import ObjectRecord

    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    found = handles(router)
    a, b = found["default"], found["dana"]
    document = owner.project()["documents"][0]
    # Each Library builds its own PDF of the notes.
    owner_pdf = _built(a, document, _pdf(), shared["folder"])
    link_id = _share(router)["link_id"]
    _built(b, document, _pdf() + b"% the member's own build\n", shared["folder"])
    owner.comment(_comment_payload("c-pdf-1", document, contents="Is this right?", pdf_sha256=owner_pdf))
    assert _anchor_jobs(a) == 1
    report = _sync(router, link_id)
    assert report["comments"] == 1 and "comments_to_owner" not in report
    _, deleted, copied = _comment(b, "c-pdf-1")
    _, _, original = _comment(a, "c-pdf-1")
    assert not deleted and copied["contents"] == "Is this right?" and copied["origin"] == original["origin"]
    assert copied["scope"]["state"] == "pdf_only"
    # Who made it is named on the copy only.
    assert copied["shared_author"] == {"username": "taylor"} and "shared_author" not in original
    with b.session() as session:
        # The PDF it was made on is in the member's Library, and the comment is placed on its PDF.
        assert b.store.matches(owner_pdf, session.get(ObjectRecord, owner_pdf).size_bytes)
        placement = session.get(Entity, ("annotation", Path(document["filename"]).stem, "c-pdf-1"))
        assert placement is not None and placement.payload["logical_comment_id"] == "c-pdf-1"
        operation = session.scalar(
            select(Operation).where(
                Operation.entity_type == "logical_comment", Operation.entity_id == "c-pdf-1"
            )
        )
        provenance = json.loads(operation.provenance.removeprefix(project_links.PROVENANCE_PREFIX))
    assert (provenance["library"], provenance["username"], provenance["device_id"]) == (
        "default",
        "taylor",
        "test-device",
    )
    # Only the owner's Library anchors it in the source; the marker would cross with the source.
    assert _anchor_jobs(b) == 0
    # The member's apps receive it as any change.
    [change] = [change for change in member.changes() if change["entity_type"] == "logical_comment"]
    assert change["payload"]["shared_author"] == {"username": "taylor"}
    assert "project_link_comments_v1" in router.get("/v1/health").json()["capabilities"]
    # An app neither sets nor drops the attribution.
    member.edit_comment(
        b, "c-pdf-1", "2026-11-27T10:01:00Z", needs_action=True, shared_author={"username": "x"}
    )
    assert _comment(b, "c-pdf-1")[2]["shared_author"] == {"username": "taylor"}
    revision, _, payload = _comment(b, "c-pdf-1")
    payload.pop("shared_author")
    member.comment(
        {**payload, "updated_at": "2026-11-27T10:02:00Z", "priority": "high"}, base_revision=revision
    )
    assert _comment(b, "c-pdf-1")[2]["shared_author"] == {"username": "taylor"}
    report = _sync(router, link_id)
    assert report["comments_to_owner"] == 1
    _, _, original = _comment(a, "c-pdf-1")
    assert original["needs_action"] is True and original["priority"] == "high"
    assert "shared_author" not in original
    assert _anchor_jobs(b) == 0


def test_a_marker_comment_is_linked_to_its_source_in_the_members_library(router):
    notes = NOTES.replace(
        "Third paragraph.", "\\CommentAnchor{c-marked-1}{Is the third right?}%\nThird paragraph."
    )
    shared = _shared_project(router, notes=notes)
    owner = shared["owner"]
    found = handles(router)
    a, b = found["default"], found["dana"]
    document = owner.project()["documents"][0]

    def marked(comment_id: str, line: int) -> dict:
        payload = _comment_payload(comment_id, document, contents="cached text")
        payload["source_authority"] = "client-v1"
        payload["scope"] = {
            "state": "source_linked",
            "anchor_id": comment_id,
            "source_file": shared["notes"],
            "source_line": line,
        }
        return payload

    owner.comment(marked("c-marked-1", 7))
    assert _comment(a, "c-marked-1")[2]["scope"]["state"] == "source_linked"
    # A comment made before sharing started is shared too, linked to the marker the source brought.
    link_id = _share(router)["link_id"]
    _, _, copied = _comment(b, "c-marked-1")
    assert copied["scope"]["state"] == "source_linked" and copied["scope"]["source_file"] == shared["notes"]
    assert copied["contents"] == "Is the third right?" and copied["source_authority"] == "client-v1"
    # A marker comment made later: its record and its source cross.
    later = notes.replace("First paragraph", "\\CommentAnchor{c-marked-2}{About the first}%\nFirst paragraph")
    owner.write(shared["notes"], later)
    owner.comment(marked("c-marked-2", 3))
    _sync(router, link_id)
    _, _, copied = _comment(b, "c-marked-2")
    assert copied["scope"]["state"] == "source_linked" and copied["contents"] == "About the first"
    # Its text is the marker's: edited in the source, it changes in both Libraries, and the link
    # writes no comment for it.
    writes = _link_writes(b, link_id)
    edited = later.replace("{About the first}", "{About the first, edited}")
    owner.write(shared["notes"], edited)
    _sync(router, link_id)
    assert _comment(a, "c-marked-2")[2]["contents"] == "About the first, edited"
    assert _comment(b, "c-marked-2")[2]["contents"] == "About the first, edited"
    assert _link_writes(b, link_id) == writes
    # A PDF-only comment the owner's Library anchors later (its anchor job inserts a marker): the copy
    # takes the source-linked scope once the marker arrived with the source.
    owner.comment(_comment_payload("c-anchored", document, contents="Anchored later."))
    _sync(router, link_id)
    assert _comment(b, "c-anchored")[2]["scope"]["state"] == "pdf_only"
    anchored = edited.replace(
        "Second paragraph,", "\\CommentAnchor{c-anchored}{Anchored later.}%\nSecond paragraph,"
    )
    owner.write(shared["notes"], anchored)
    with a.session() as session:
        row = session.get(Entity, ("logical_comment", "comments", "c-anchored"))
        row.payload = {
            **row.payload,
            "scope": {
                "state": "source_linked",
                "anchor_id": "c-anchored",
                "source_file": shared["notes"],
                "source_line": 6,
                "reason": "unique_source_marker",
            },
        }
        session.commit()
    _sync(router, link_id)
    scope = _comment(b, "c-anchored")[2]["scope"]
    assert (scope["state"], scope["source_file"]) == ("source_linked", shared["notes"])
    assert _anchor_jobs(b) == 0
    writes = (_link_writes(a, link_id), _link_writes(b, link_id))
    _sync(router, link_id)
    assert (_link_writes(a, link_id), _link_writes(b, link_id)) == writes


def test_replies_flags_edits_deletions_and_restores_cross_both_ways(router):
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    found = handles(router)
    a, b = found["default"], found["dana"]
    document = owner.project()["documents"][0]
    link_id = _share(router)["link_id"]
    owner.comment(_comment_payload("c-root", document, contents="Why this step?"))
    _sync(router, link_id)
    member.comment(
        _comment_payload(
            "c-reply",
            document,
            contents="Because of (2).",
            parent="c-root",
            root="c-root",
            author="Dana",
            at="2026-11-27T10:01:00Z",
        )
    )
    _sync(router, link_id)
    _, _, reply = _comment(a, "c-reply")
    assert reply["contents"] == "Because of (2)." and reply["parent_id"] == "c-root"
    assert reply["shared_author"] == {"username": "dana"}
    assert "shared_author" not in _comment(b, "c-reply")[2]
    owner.edit_comment(a, "c-root", "2026-11-27T10:02:00Z", needs_action=True)
    _sync(router, link_id)
    assert _comment(b, "c-root")[2]["needs_action"] is True
    member.edit_comment(b, "c-root", "2026-11-27T10:03:00Z", contents="Why this step, exactly?")
    member.edit_comment(b, "c-reply", "2026-11-27T10:03:30Z", contents="Because of (3).")
    _sync(router, link_id)
    assert _comment(a, "c-root")[2]["contents"] == "Why this step, exactly?"
    assert _comment(a, "c-root")[2]["needs_action"] is True
    assert _comment(a, "c-reply")[2]["contents"] == "Because of (3)."
    # The owner deletes the thread: it goes in both Libraries with its reply, and keeps its text.
    owner.edit_comment(a, "c-root", "2026-11-27T10:04:00Z", deleted=True)
    _sync(router, link_id)
    for handle in (a, b):
        assert _comment(handle, "c-root")[1] and _comment(handle, "c-reply")[1]
    assert _comment(b, "c-root")[2]["contents"] == "Why this step, exactly?"
    # The member restores it, then the reply.
    member.edit_comment(b, "c-root", "2026-11-27T10:05:00Z", deleted=False)
    _sync(router, link_id)
    assert not _comment(a, "c-root")[1] and _comment(a, "c-reply")[1]
    member.edit_comment(b, "c-reply", "2026-11-27T10:06:00Z", deleted=False)
    _sync(router, link_id)
    assert not _comment(a, "c-reply")[1]
    assert _comment(a, "c-reply")[2]["contents"] == "Because of (3)."
    # Settled: nothing more to copy.
    report = _sync(router, link_id)
    assert "comments" not in report and "comments_to_owner" not in report


def test_a_comment_both_change_is_merged_and_a_deletion_wins(router):
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    found = handles(router)
    a, b = found["default"], found["dana"]
    document = owner.project()["documents"][0]
    link_id = _share(router)["link_id"]
    owner.comment(_comment_payload("c-both", document, contents="Original."))
    _sync(router, link_id)
    # Different fields: both changes stay.
    owner.edit_comment(a, "c-both", "2026-11-27T10:01:00Z", needs_action=True)
    member.edit_comment(b, "c-both", "2026-11-27T10:02:00Z", color=[0.0, 1.0, 0.0])
    _sync(router, link_id)
    for handle in (a, b):
        payload = _comment(handle, "c-both")[2]
        assert payload["needs_action"] is True and payload["color"] == [0.0, 1.0, 0.0]
    # The same field: the later change wins, whichever Library it was made in.
    owner.edit_comment(a, "c-both", "2026-11-27T10:04:00Z", contents="The owner's later words.")
    member.edit_comment(b, "c-both", "2026-11-27T10:03:00Z", contents="The member's earlier words.")
    _sync(router, link_id)
    assert _comment(a, "c-both")[2]["contents"] == _comment(b, "c-both")[2]["contents"] == (
        "The owner's later words."
    )
    owner.edit_comment(a, "c-both", "2026-11-27T10:05:00Z", contents="The owner's earlier words.")
    member.edit_comment(b, "c-both", "2026-11-27T10:06:00Z", contents="The member's later words.")
    _sync(router, link_id)
    assert _comment(a, "c-both")[2]["contents"] == _comment(b, "c-both")[2]["contents"] == (
        "The member's later words."
    )
    # A deletion and an edit: deleted in both, keeping the edited text (restorable).
    owner.edit_comment(a, "c-both", "2026-11-27T10:07:00Z", deleted=True)
    member.edit_comment(b, "c-both", "2026-11-27T10:08:00Z", contents="Edited while it was deleted.")
    _sync(router, link_id)
    for handle in (a, b):
        _, deleted, payload = _comment(handle, "c-both")
        assert deleted and payload["contents"] == "Edited while it was deleted."
    # A deletion and a reply: the thread is deleted in both; the reply reaches the owner as a tombstone.
    owner.comment(_comment_payload("c-gone", document, contents="Soon gone.", at="2026-11-27T10:09:00Z"))
    _sync(router, link_id)
    owner.edit_comment(a, "c-gone", "2026-11-27T10:10:00Z", deleted=True)
    member.comment(
        _comment_payload(
            "c-late",
            document,
            contents="A late reply.",
            parent="c-gone",
            root="c-gone",
            at="2026-11-27T10:11:00Z",
        )
    )
    _sync(router, link_id)
    for handle in (a, b):
        assert _comment(handle, "c-gone")[1]
        _, deleted, payload = _comment(handle, "c-late")
        assert deleted and payload["contents"] == "A late reply."
    counts = (_operations(a), _operations(b))
    _sync(router, link_id)
    assert (_operations(a), _operations(b)) == counts
    audit = audit_project_link(found, PROJECT_ID, owner_library="default", member_username="dana")
    assert audit["comments"]["compared"] == audit["comments"]["in_sync"] == 3
    assert audit["comments"]["pending"] == []
    # An edit not yet copied is reported as pending.
    member.edit_comment(b, "c-gone", "2026-11-27T10:12:00Z", deleted=False)
    audit = audit_project_link(found, PROJECT_ID, owner_library="default", member_username="dana")
    assert audit["comments"]["pending"] == [{"comment_id": "c-gone", "changed": "member"}] and audit["ok"]


# ------------------------------------------------------------------ document comments (15.5)


def _feedback_payload(
    feedback_id: str,
    document: dict,
    *,
    comment: str = "What is this ?",
    polarity: str = "neutral",
    kind: str | None = "other",
    pdf_sha256: str = "0" * 64,
    at: str = "2026-11-27T10:00:00Z",
    origin_id: str = "test-device",
    **fields,
) -> dict:
    """A comment of an app's selection menu (Comment…) on a document of the Project: document
    feedback of kind "other" (protocol/document-feedback.md 9); other kinds with ``kind``."""
    payload = {
        "schema_version": 1,
        "feedback_id": feedback_id,
        "polarity": polarity,
        "comment": comment,
        "anchor": {
            "version": 1,
            "quote": {"exact": "Second paragraph", "prefix": "", "suffix": ", which both people"},
            "pdf": {
                "document_id": document["document_id"],
                "pdf_sha256": pdf_sha256,
                "regions": [{"page": 1, "rect": [0.1, 0.2, 0.6, 0.24]}],
            },
        },
        "revision": 1,
        "created_at": at,
        "updated_at": at,
        "created_origin_id": origin_id,
        "origin_id": origin_id,
        "deleted": False,
        **fields,
    }
    if kind is not None:
        payload["kind"] = kind
    return payload


def _feedback(handle: LibraryHandle, feedback_id: str) -> tuple[int, bool, dict] | None:
    """(revision, deleted, payload) of a document feedback record in one Library, or None."""
    with handle.session() as session:
        row = session.get(Entity, ("document_feedback", "document-feedback", feedback_id))
        return None if row is None else (row.revision, row.deleted, dict(row.payload))


def _post_feedback(device: Device, payload: dict) -> dict:
    return device.post("document_feedback", "document-feedback", payload, entity_id=payload["feedback_id"])


def _edit_feedback(device: Device, handle: LibraryHandle, feedback_id: str, at: str, **changes) -> dict:
    """Change a record as an app does: the whole record it has, changed, at the next revision."""
    revision, _deleted, payload = _feedback(handle, feedback_id)
    payload = {**payload, **changes, "updated_at": at, "revision": revision + 1}
    if payload.get("deleted"):
        payload.setdefault("deleted_at", at)
    else:
        payload.pop("deleted_at", None)
    return _post_feedback(device, payload)


def _feedback_link_writes(handle: LibraryHandle, link_id: str) -> int:
    return _link_writes(handle, link_id, "document_feedback")


def test_document_comments_cross_both_ways_with_their_objects(router):
    from thoughts_server.models import ObjectRecord

    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    found = handles(router)
    a, b = found["default"], found["dana"]
    document = owner.project()["documents"][0]
    owner_pdf = _built(a, document, _pdf(), shared["folder"])
    picture = b"\x89PNG\r\n\x1a\n a picture of a page of notes"
    picture_sha = hashlib.sha256(picture).hexdigest()
    response = router.post(
        "/v1/objects",
        content=picture,
        headers={**OWNER, "Content-Type": "image/png", "X-Content-SHA256": picture_sha},
    )
    assert response.status_code == 200, response.text
    # Made before the Project was shared: it crosses when sharing starts.
    before = str(uuid.uuid4())
    _post_feedback(
        owner,
        _feedback_payload(
            before,
            document,
            pdf_sha256=owner_pdf,
            pictures=[{"object_sha256": picture_sha, "media_type": "image/png", "width": 20, "height": 10}],
            review_version={"pdf_sha256": owner_pdf, "source_built": True},
        ),
    )
    link_id = _share(router)["link_id"]
    _, deleted, copied = _feedback(b, before)
    _, _, original = _feedback(a, before)
    assert not deleted and copied["comment"] == "What is this ?" and copied["kind"] == "other"
    assert copied["anchor"] == original["anchor"] and copied["created_at"] == original["created_at"]
    # Who made it is named on the copy only.
    assert copied["shared_author"] == {"username": "taylor"} and "shared_author" not in original
    with b.session() as session:
        # The PDF it was made on and its pictures are in the member's Library, which serves them.
        for sha in (owner_pdf, picture_sha):
            assert b.store.matches(sha, session.get(ObjectRecord, sha).size_bytes)
        operation = session.scalar(
            select(Operation).where(
                Operation.entity_type == "document_feedback", Operation.entity_id == before
            )
        )
        provenance = json.loads(operation.provenance.removeprefix(project_links.PROVENANCE_PREFIX))
    assert (provenance["library"], provenance["username"], provenance["feedback_id"]) == (
        "default",
        "taylor",
        before,
    )
    fetched = router.get("/v1/objects/" + picture_sha, headers=MEMBER)
    assert fetched.status_code == 200 and fetched.content == picture
    # The member's apps receive it as any change, and in the document's snapshot.
    [change] = [
        change
        for change in member.changes()
        if change["entity_type"] == "document_feedback" and change["entity_id"] == before
    ]
    assert change["payload"]["shared_author"] == {"username": "taylor"}
    _built(b, document, _pdf() + b"% the member's own build\n", shared["folder"])
    snapshot = router.get("/v1/document-sync", params={"target": document["filename"]}, headers=MEMBER)
    assert snapshot.status_code == 200, snapshot.text
    assert before in json.dumps(snapshot.json())
    assert "project_link_feedback_comments_v1" in router.get("/v1/health").json()["capabilities"]
    # The member's comment reaches the owner, naming the member.
    later = str(uuid.uuid4())
    _post_feedback(
        member, _feedback_payload(later, document, comment="Section 3 answers it.", at="2026-11-27T10:01:00Z")
    )
    report = _sync(router, link_id)
    assert report["feedback_to_owner"] == 1 and "feedback" not in report
    _, _, reached = _feedback(a, later)
    assert reached["comment"] == "Section 3 answers it."
    assert reached["shared_author"] == {"username": "dana"}
    assert "shared_author" not in _feedback(b, later)[2]
    # Settled: a second pass writes nothing, in either Library.
    counts = (_operations(a), _operations(b))
    report = _sync(router, link_id)
    assert "feedback" not in report and "feedback_to_owner" not in report
    assert (_operations(a), _operations(b)) == counts
    assert (_feedback_link_writes(a, link_id), _feedback_link_writes(b, link_id)) == (1, 1)
    with a.session() as session:
        rows = session.scalars(
            select(ProjectLinkPath.path).where(ProjectLinkPath.path.startswith(project_links.FEEDBACK_STATE))
        ).all()
    assert sorted(rows) == sorted(project_links.FEEDBACK_STATE + item for item in (before, later))
    audit = audit_project_link(found, PROJECT_ID, owner_library="default", member_username="dana")
    assert audit["document_comments"] == {"compared": 2, "in_sync": 2, "pending": []}


def test_document_comment_edits_resolutions_and_deletions_cross_and_merge(router):
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    found = handles(router)
    a, b = found["default"], found["dana"]
    document = owner.project()["documents"][0]
    link_id = _share(router)["link_id"]
    item = str(uuid.uuid4())
    _post_feedback(owner, _feedback_payload(item, document, comment="What is this ?"))
    _sync(router, link_id)
    # The member edits it: the edit reaches the owner, whose own record stays without shared_author.
    _edit_feedback(member, b, item, "2026-11-27T10:01:00Z", comment="What is this, exactly?")
    _sync(router, link_id)
    _, _, owners = _feedback(a, item)
    assert owners["comment"] == "What is this, exactly?" and "shared_author" not in owners
    assert owners["updated_at"] == "2026-11-27T10:01:00Z"
    # Both change different fields: both changes stay.
    _edit_feedback(owner, a, item, "2026-11-27T10:02:00Z", comment="The owner's words.")
    _edit_feedback(member, b, item, "2026-11-27T10:03:00Z", resolved_at="2026-11-27T10:03:00Z")
    _sync(router, link_id)
    for handle in (a, b):
        payload = _feedback(handle, item)[2]
        assert payload["comment"] == "The owner's words." and payload["resolved_at"] == "2026-11-27T10:03:00Z"
    # The same field: the later change wins, whichever Library it was made in.
    _edit_feedback(owner, a, item, "2026-11-27T10:05:00Z", comment="The owner's later words.")
    _edit_feedback(member, b, item, "2026-11-27T10:04:00Z", comment="The member's earlier words.")
    _sync(router, link_id)
    assert _feedback(a, item)[2]["comment"] == _feedback(b, item)[2]["comment"] == "The owner's later words."
    # Reopened by the owner: open in both.
    _edit_feedback(owner, a, item, "2026-11-27T10:06:00Z", resolved_at=None)
    _sync(router, link_id)
    assert _feedback(b, item)[2].get("resolved_at") is None
    # A deletion and an edit: deleted in both, keeping the edited text; then restored from either side.
    _edit_feedback(owner, a, item, "2026-11-27T10:07:00Z", deleted=True)
    _edit_feedback(member, b, item, "2026-11-27T10:08:00Z", comment="Edited while it was deleted.")
    _sync(router, link_id)
    for handle in (a, b):
        _, deleted, payload = _feedback(handle, item)
        assert deleted and payload["comment"] == "Edited while it was deleted."
        assert payload["deleted_at"] == "2026-11-27T10:07:00Z"
    _edit_feedback(member, b, item, "2026-11-27T10:09:00Z", deleted=False)
    _sync(router, link_id)
    _, deleted, payload = _feedback(a, item)
    assert not deleted and "deleted_at" not in payload
    # Changed into a question on one side and resolved on the other: the merged record would be a
    # question that is resolved, a valid one; a like that is resolved is not, so the later side's whole
    # record is taken.
    _edit_feedback(owner, a, item, "2026-11-27T10:10:00Z", polarity="positive", kind=None)
    _edit_feedback(member, b, item, "2026-11-27T10:11:00Z", resolved_at="2026-11-27T10:11:00Z")
    _sync(router, link_id, errors=False)
    for handle in (a, b):
        payload = _feedback(handle, item)[2]
        assert (payload["polarity"], payload.get("kind"), payload["resolved_at"]) == (
            "neutral",
            "other",
            "2026-11-27T10:11:00Z",
        )
    # Deleted by the member: deleted in both.
    _edit_feedback(member, b, item, "2026-11-27T10:12:00Z", deleted=True)
    _sync(router, link_id)
    assert _feedback(a, item)[1]
    counts = (_operations(a), _operations(b))
    _sync(router, link_id)
    assert (_operations(a), _operations(b)) == counts


def test_a_star_stays_with_the_person_who_gave_it(router):
    """document-feedback.md 14: starred is a field each Library keeps for itself."""
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    found = handles(router)
    a, b = found["default"], found["dana"]
    document = owner.project()["documents"][0]
    link_id = _share(router)["link_id"]
    # A comment with a star (an app that does not know stars kept it): the copy has none.
    starred_comment = str(uuid.uuid4())
    _post_feedback(owner, {**_feedback_payload(starred_comment, document, comment="Odd"), "starred": True})
    item = str(uuid.uuid4())
    _post_feedback(owner, _feedback_payload(item, document, comment="Good point"))
    _sync(router, link_id)
    assert "starred" not in _feedback(b, starred_comment)[2]
    # Made a like and starred by the owner: the member's copy is a like without the star.
    _edit_feedback(owner, a, item, "2026-11-30T10:01:00Z", polarity="positive", kind=None)
    _edit_feedback(owner, a, item, "2026-11-30T10:02:00Z", starred=True)
    _sync(router, link_id)
    assert _feedback(a, item)[2]["starred"] is True
    members = _feedback(b, item)[2]
    assert members["polarity"] == "positive" and members.get("kind") is None and not members.get("starred")
    # The member stars it and the owner takes theirs away: each keeps their own.
    _edit_feedback(member, b, item, "2026-11-30T10:03:00Z", starred=True)
    _edit_feedback(owner, a, item, "2026-11-30T10:04:00Z", starred=None)
    _sync(router, link_id)
    assert not _feedback(a, item)[2].get("starred")
    assert _feedback(b, item)[2]["starred"] is True
    # Stars alone change nothing the link compares: no further writes.
    counts = (_operations(a), _operations(b))
    _sync(router, link_id)
    assert (_operations(a), _operations(b)) == counts


def test_likes_dislikes_questions_drawings_and_text_boxes_stay_in_their_library(router):
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    found = handles(router)
    a, b = found["default"], found["dana"]
    document = owner.project()["documents"][0]
    link_id = _share(router)["link_id"]
    page = [{"page": 1, "rect": [0, 0, 1, 1]}]
    kept = {
        "like": _feedback_payload(str(uuid.uuid4()), document, polarity="positive", kind=None, comment=""),
        "dislike": _feedback_payload(str(uuid.uuid4()), document, polarity="negative", kind=None),
        "question": _feedback_payload(str(uuid.uuid4()), document, kind="question", comment="Why?"),
        "drawing": _feedback_payload(
            str(uuid.uuid4()),
            document,
            kind="drawing",
            comment="",
            drawing={"strokes": [{"points": [[0.2, 0.3]]}]},
        ),
        "text": _feedback_payload(
            str(uuid.uuid4()),
            document,
            kind="text",
            comment="A note on the page",
            text_box={"rect": [0.1, 0.1, 0.3, 0.15], "font_size": 0.02},
        ),
        # Another comment, but on a document that is not the Project's.
        "elsewhere": _feedback_payload(str(uuid.uuid4()), {"document_id": str(uuid.uuid4())}),
    }
    for name in ("drawing", "text"):
        kept[name]["anchor"]["pdf"]["regions"] = page
    for name, payload in kept.items():
        _post_feedback(owner if name != "dislike" else member, payload)
    shared_one = str(uuid.uuid4())
    _post_feedback(owner, _feedback_payload(shared_one, document))
    report = _sync(router, link_id)
    assert report.get("feedback") == 1 and "feedback_to_owner" not in report
    for name, payload in kept.items():
        mine, theirs = (b, a) if name == "dislike" else (a, b)
        assert _feedback(mine, payload["feedback_id"]) is not None
        assert _feedback(theirs, payload["feedback_id"]) is None, name
    assert _feedback(b, shared_one) is not None
    # A shared comment that becomes a question stays shared: its later edits cross too.
    _edit_feedback(owner, a, shared_one, "2026-11-27T10:01:00Z", kind="question")
    _sync(router, link_id)
    assert _feedback(b, shared_one)[2]["kind"] == "question"
    _edit_feedback(member, b, shared_one, "2026-11-27T10:02:00Z", resolved_at="2026-11-27T10:02:00Z")
    _sync(router, link_id)
    assert _feedback(a, shared_one)[2]["resolved_at"] == "2026-11-27T10:02:00Z"
    assert (_feedback_link_writes(a, link_id), _feedback_link_writes(b, link_id)) == (1, 2)


def test_an_app_write_that_carries_shared_author_is_accepted_and_changes_nothing(router):
    shared = _shared_project(router)
    owner, member = shared["owner"], shared["member"]
    found = handles(router)
    a, b = found["default"], found["dana"]
    document = owner.project()["documents"][0]
    link_id = _share(router)["link_id"]
    item = str(uuid.uuid4())
    _post_feedback(owner, _feedback_payload(item, document))
    _sync(router, link_id)
    # The desktop sends back the whole record it received, shared_author included: accepted, kept.
    revision, _, received = _feedback(b, item)
    edit = {**received, "comment": "Edited on the desktop.", "revision": revision + 1,
            "updated_at": "2026-11-27T10:01:00Z"}
    result = _post_feedback(member, edit)
    assert result["outcome"] == "applied"
    assert _feedback(b, item)[2]["shared_author"] == {"username": "taylor"}
    # Its retry is a duplicate.
    response = router.post(
        "/v1/operations",
        json={
            "operations": [
                {
                    "operation_id": result["operation_id"],
                    "device_sequence": member.sequence,
                    "entity_type": "document_feedback",
                    "entity_id": item,
                    "collection": "document-feedback",
                    "base_revision": 0,
                    "client_timestamp": edit["updated_at"],
                    "payload": edit,
                }
            ]
        },
        headers=MEMBER,
    )
    assert response.status_code == 200, response.text
    assert response.json()["results"][0]["outcome"] == "duplicate"
    # An app can neither change nor drop it, nor give it to a record of its own.
    _edit_feedback(member, b, item, "2026-11-27T10:02:00Z", shared_author={"username": "someone"})
    assert _feedback(b, item)[2]["shared_author"] == {"username": "taylor"}
    _edit_feedback(
        member, b, item, "2026-11-27T10:03:00Z", shared_author=None, resolved_at="2026-11-27T10:03:00Z"
    )
    assert _feedback(b, item)[2]["shared_author"] == {"username": "taylor"}
    revision, _, payload = _feedback(b, item)
    payload.pop("shared_author")
    _post_feedback(member, {**payload, "revision": revision + 1, "updated_at": "2026-11-27T10:04:00Z"})
    assert _feedback(b, item)[2]["shared_author"] == {"username": "taylor"}
    _edit_feedback(owner, a, item, "2026-11-27T10:05:00Z", shared_author={"username": "dana"})
    assert "shared_author" not in _feedback(a, item)[2]
    own = str(uuid.uuid4())
    _post_feedback(member, _feedback_payload(own, document, shared_author={"username": "taylor"}))
    assert "shared_author" not in _feedback(b, own)[2]
    # The edits cross to the owner, whose record stays without it; then nothing moves any more.
    _sync(router, link_id)
    _, _, owners = _feedback(a, item)
    assert owners["comment"] == "Edited on the desktop." and owners["resolved_at"] == "2026-11-27T10:03:00Z"
    assert "shared_author" not in owners
    assert _feedback(a, own)[2]["shared_author"] == {"username": "dana"}
    counts = (_operations(a), _operations(b))
    for _ in range(3):
        _sync(router, link_id)
    assert (_operations(a), _operations(b)) == counts


def test_a_failing_document_comment_pass_is_the_links_error_and_stops_nothing_else(router, monkeypatch):
    shared = _shared_project(router)
    owner = shared["owner"]
    found = handles(router)
    a, b = found["default"], found["dana"]
    document = owner.project()["documents"][0]
    link_id = _share(router)["link_id"]

    def fails(self, value, member_value):
        raise RuntimeError("feedback store unreadable")

    monkeypatch.setattr(LinkEngine, "_sync_feedback", fails)
    owner.comment(_comment_payload("c-still", document, contents="Still copied."))
    report = _sync(router, link_id, errors=True)
    assert report["errors"] == {"thoughts-link:feedback": "document comments: feedback store unreadable"}
    assert _comment(b, "c-still") is not None
    for handle in (a, b):
        with handle.session() as session:
            assert "document comments: feedback store unreadable" in session.get(ProjectLink, link_id).last_error
    monkeypatch.undo()
    _sync(router, link_id)
    with a.session() as session:
        assert session.get(ProjectLink, link_id).last_error is None


def test_a_list_without_a_page_the_pdf_does_not_carry_is_still_copied():
    """30 Nov 2026: the device lists only the HTML pages a PDF carries. A list that leaves out another page
    of the folder is copied to the other Library; one that leaves out a figure is still held."""
    from types import SimpleNamespace

    from thoughts_server.project_links import _drops_inputs

    folder = "docs-notes"

    def snapshot(*paths):
        return SimpleNamespace(project=folder, entries_json=[{"path": f"{folder}/{path}", "role": "asset"} for path in paths])

    held = snapshot("tex/assets/fig.png", "tex/support/html/a.html", "tex/support/html/b.html")
    assert not _drops_inputs(held, snapshot("tex/assets/fig.png", "tex/support/html/a.html"))
    assert _drops_inputs(held, snapshot("tex/support/html/a.html", "tex/support/html/b.html"))

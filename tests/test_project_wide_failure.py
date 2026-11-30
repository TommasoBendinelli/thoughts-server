# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""A Project that failed as a whole is built again once it changes.

A Sync published the deletion of a Markdown document's source before the change that removed
the document from its Project. The build in between found the Project listing a missing file and
failed every document of the Project ("project_build_failed: project_layout_invalid: document
input unavailable"). The later Project change named that one document only, so the others' own
inputs never changed: every Sync reported the same failure and nothing was rebuilt.
"""

from __future__ import annotations

import json
import time
import uuid

import thoughts_server.builds as builds_module
from thoughts_server import project_configuration as pc
from thoughts_server.database import Database
from thoughts_server.models import BuildJob, DocumentIdentity, Operation, Publication, SourceFile
from thoughts_server.object_store import ObjectStore

PROJECT = "docs-notes-0a1b2c"
FIRST = "notes-0a1b2c_first.pdf"
SECOND = "notes-0a1b2c_second.pdf"
IDS = {"first.md": "0190a000-0000-4000-8000-00000000000a", "second.md": "0190a000-0000-4000-8000-00000000000b",
       "gone.md": "0190a000-0000-4000-8000-00000000000c"}
FOLDER_DOCUMENT = "0190a000-0000-4000-8000-00000000000f"
PROJECT_FAILURE = ("project_build_failed: project_layout_invalid: document input unavailable: "
                   "markdown/source/gone.md")
REASON = "Its Project changed after the build that failed it."


def _configuration(sources: list[str]) -> dict:
    projection = {"schema_version": 4, "document_id": FOLDER_DOCUMENT,
                  "documents": [{"document_id": IDS[source], "source": f"markdown/source/{source}",
                                 "format": "markdown", "included": True} for source in sources]}
    return pc.from_legacy({"id": "source:" + PROJECT, "name": "Notes", "source_project": PROJECT, "documents": []},
                          {PROJECT: projection})


def _put(session, store: ObjectStore, value: dict) -> str:
    content = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()
    return store.put_bytes(session, content, "application/json").sha256


def _operation(session, sequence: int, path: str, *, digest: str | None, render_impact: str) -> Operation:
    operation = Operation(
        operation_id=str(uuid.uuid4()), device_id="test-device", device_sequence=sequence,
        entity_type="source", entity_id=path, collection="sources", base_revision=0,
        client_timestamp="2026-11-25T16:58:53Z", outcome="applied", entity_revision=sequence,
        payload={"result_object_sha256": digest, "result_sha256": digest} if digest else {},
        render_impact=render_impact,
    )
    session.add(operation)
    session.flush()
    return operation


def _publish(session, store: ObjectStore, filename: str, source: str) -> None:
    pdf = store.put_bytes(session, f"%PDF-{filename}".encode(), "application/pdf")
    session.add(DocumentIdentity(document_id=IDS[source], filename=filename,
                                 source_path=f"{PROJECT}/markdown/source/{source}"))
    session.add(Publication(filename=filename, document_id=IDS[source], object_sha256=pdf.sha256,
                            size_bytes=pdf.size_bytes, project=PROJECT, metadata_json={"kind": "source_linked"}))


def _job(job_id: str, status: str, frontier: int, *, code: str | None, message: str | None,
         succeeded: list[str] = ()) -> BuildJob:
    failures = [] if message is None else [(FIRST, message), (SECOND, message)]
    return BuildJob(
        id=job_id,
        requested_by="test-device",
        target="all",
        source_frontier=frontier,
        source_snapshot_sha256="a" * 64,
        comment_frontier=0,
        annotation_frontier=0,
        toolchain_key="test-toolchain",
        dedupe_key=uuid.uuid4().hex + uuid.uuid4().hex,
        status=status,
        progress={"documents": [FIRST, SECOND], "renderer_identity": builds_module.current_renderer_identity()},
        result={
            "attention": status == "attention",
            "failed_documents": [
                {**({"code": code} if code else {}), "message": failure, "pdf_filename": filename, "source": PROJECT}
                for filename, failure in failures
            ],
            "outcomes": [{"filename": filename, "status": "published"} for filename in succeeded]
            + [{"filename": filename, "message": failure, "status": "failed"} for filename, failure in failures],
        },
    )


class Library:
    """The Project listed first.md, second.md and gone.md; both PDFs built, then both failed by a
    build that failed the whole Project."""

    def __init__(self, settings, *, code: str | None = "project_build_failed", message: str = PROJECT_FAILURE):
        self.settings = settings
        self.database = Database(settings.database_url)
        self.store = ObjectStore(settings.object_root)
        listed = _configuration(["first.md", "second.md", "gone.md"])
        self.manifest = pc.configured_manifest_path(listed)
        assert pc.is_manifest_path(self.manifest), self.manifest
        with self.database.session_factory() as session:
            digest = _put(session, self.store, listed)
            operation = _operation(session, 1, self.manifest, digest=digest, render_impact="pdf")
            session.add(SourceFile(path=self.manifest, revision=1, sha256=digest, object_sha256=digest,
                                   operation_id=operation.operation_id))
            _publish(session, self.store, FIRST, "first.md")
            _publish(session, self.store, SECOND, "second.md")
            session.commit()
            self.frontier = operation.server_sequence
        for job in (_job("built", "succeeded", self.frontier, code=None, message=None, succeeded=[FIRST, SECOND]),
                    _job("failed-project", "attention", self.frontier, code=code, message=message)):
            with self.database.session_factory() as session:
                session.add(job)
                session.commit()
            time.sleep(0.002)  # created_at orders the builds
        with self.database.session_factory() as session:
            session.get(Publication, FIRST).build_id = "built"
            session.get(Publication, SECOND).build_id = "built"
            session.commit()

    def remove_gone_from_project(self) -> None:
        """The later Project change: gone.md leaves the Project (a removal of another document,
        which the server reads as concerning that document only)."""
        with self.database.session_factory() as session:
            digest = _put(session, self.store, _configuration(["first.md", "second.md"]))
            operation = _operation(session, 2, self.manifest, digest=digest, render_impact="none")
            record = session.get(SourceFile, self.manifest)
            record.revision, record.sha256, record.object_sha256 = 2, digest, digest
            record.operation_id = operation.operation_id
            session.commit()

    def change(self, path: str) -> None:
        with self.database.session_factory() as session:
            _operation(session, 3, path, digest=None, render_impact="pdf")
            session.commit()

    def status(self, filename: str) -> dict:
        with self.database.session_factory() as session:
            return builds_module.render_status(session, filename, self.settings.toolchain_key, store=self.store)


def test_project_wide_failure_is_rebuilt_once_its_project_drops_the_missing_document(client, auth_headers, settings):
    library = Library(settings)
    # Nothing changed since: the failure stands.
    assert library.status(FIRST)["status"] != "out_of_sync"

    library.remove_gone_from_project()
    for filename in (FIRST, SECOND):
        status = library.status(filename)
        assert status["status"] == "out_of_sync", status
        assert status["reason"] == REASON
        assert status["build"]["id"] == "failed-project"

    # A plain Sync's render check builds both again.
    check = client.post("/v1/render-checks", headers=auth_headers, json={"target": "all"})
    assert check.status_code == 200, check.text
    result = check.json()
    assert result["status"] == "building", result
    assert result["build"]["id"] not in {"built", "failed-project"}
    assert sorted(result["build"]["progress"]["documents"]) == [FIRST, SECOND]


def test_project_wide_failure_is_rebuilt_once_a_file_of_its_folder_changes(client, settings):
    library = Library(settings)
    library.change(f"{PROJECT}/markdown/source/notes.css")
    status = library.status(SECOND)
    assert status["status"] == "out_of_sync", status
    assert status["reason"] == REASON


def test_project_failure_recognised_by_its_message_alone(client, settings):
    library = Library(settings, code=None)
    library.remove_gone_from_project()
    assert library.status(FIRST)["reason"] == REASON


def test_project_wide_failure_stays_after_a_change_in_another_folder(client, settings):
    library = Library(settings)
    library.change("docs-other-9f8e7d/markdown/source/elsewhere.md")
    # (A folder no PDF belongs to can be a new input of any PDF: the earlier rule may still
    # rebuild it, but not as a change of this Project.)
    assert library.status(FIRST).get("reason") != REASON


def test_a_documents_own_failure_is_not_retried_for_another_documents_removal(client, settings):
    message = "compiler_failure: Source docs-notes-0a1b2c/markdown/source/first.md failed"
    library = Library(settings, code="compiler_failure", message=message)
    library.remove_gone_from_project()
    status = library.status(FIRST)
    assert status["status"] != "out_of_sync", status

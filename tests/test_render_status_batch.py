# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""A cold aggregate check should not issue another SQL query for every PDF."""
from datetime import timedelta
from uuid import UUID

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from thoughts_server.builds import _aggregate_linked_render_status, render_status
from thoughts_server.models import (
    Base, BuildInputSnapshot, BuildJob, DocumentIdentity, Operation, Publication, utc_now,
)


def library(count):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = utc_now()
    with Session(engine) as session:
        for i in range(count):
            name = f"paper-{i}.pdf"
            project = f"docs-{i}"
            digest = f"{i + 1:064x}"
            doc_id = str(UUID(int=i + 1, version=4))
            session.add(DocumentIdentity(document_id=doc_id, filename=name, source_path=f"{project}/main.tex"))
            session.add(BuildInputSnapshot(sha256=digest, target=name, project=project,
                                           manifest_object_sha256=digest, entries_json=[], created_by="mac"))
            session.add(Publication(filename=name, project=project, document_id=doc_id, build_id=name,
                                    object_sha256=digest, size_bytes=100, input_snapshot_sha256=digest,
                                    source_frontier=i))
            session.add(BuildJob(id=name, requested_by="mac", target=name, dedupe_key=name, status="succeeded",
                                 source_frontier=i, comment_frontier=0, annotation_frontier=0,
                                 toolchain_key="tex", created_at=now, completed_at=now))
        session.commit()
    return engine


def test_cold_check_batches_independent_documents():
    engine = library(48)
    queries = []
    event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
    with Session(engine) as session:
        result = _aggregate_linked_render_status(session, "tex")
        assert "render_status_memo" not in session.info
    assert result["status"] == "current"
    assert len(result["documents"]) == 48
    assert all(d["last_successful_build_at"] for d in result["documents"])
    assert len(queries) < 30, len(queries)


def test_aggregate_matches_individual_checks_after_edits_and_sibling_failures():
    engine = library(5)
    with Session(engine) as session:
        assert _aggregate_linked_render_status(session, "tex")["status"] == "current"
        for i, impact in enumerate(["pdf", "none", "pdf", "pdf"]):
            session.add(Operation(operation_id=str(i), device_id="mac", device_sequence=i, entity_type="source",
                                  entity_id=f"docs-{i}/main.tex", client_timestamp="", payload={},
                                  outcome=["merged", "applied", "rejected", "applied"][i], render_impact=impact))
        now = utc_now()
        for i, (target, status, result) in enumerate([
            ("paper-1.pdf", "failed", {"failed_documents": [{"filename": "paper-2.pdf"}]}),
            ("all", "running", {}),
            ("paper-4.pdf", "queued", {}),
        ]):
            session.add(BuildJob(id=str(i), requested_by="mac", target=target, dedupe_key=str(i), status=status,
                                 result=result, progress={"documents": ["paper-2.pdf"]},
                                 source_frontier=4, comment_frontier=0, annotation_frontier=0,
                                 toolchain_key="tex", created_at=now + timedelta(seconds=i),
                                 repair_mode="review_cards" if i == 2 else "none"))
        session.commit()
        result = _aggregate_linked_render_status(session, "tex")
        for doc in result["documents"]:
            single = render_status(session, doc["filename"], "tex")
            for key in ("status", "reason", "build", "publication"):
                assert doc[key] == single[key]
        assert [doc["status"] for doc in result["documents"]] == [
            "out_of_sync", "synced", "building", "out_of_sync", "synced",
        ]


def test_batched_manifest_history_matches_single_reads_across_renames_and_deletes():
    from thoughts_server.builds import _manifest_object_at, _manifest_object_now
    from thoughts_server.models import SourceFile
    from thoughts_server.project_configuration import manifest_paths

    engine = library(1)
    current, legacy = manifest_paths("test:batch")
    versions = [
        (legacy, {"result_object_sha256": "a" * 64}, "applied"),
        (current, {"result_object_sha256": "b" * 64}, "merged"),
        (current, {"deleted": True}, "rejected"),
        (legacy, {"deleted": True}, "applied"),
        (current, {"deleted": True}, "applied"),
        (current, {}, "applied"),
    ]
    with Session(engine) as session:
        for i, (path, payload, outcome) in enumerate(versions, start=1):
            session.add(Operation(server_sequence=i, operation_id=str(i), device_id="mac", device_sequence=i,
                                  entity_type="source", entity_id=path, client_timestamp="", payload=payload,
                                  outcome=outcome, render_impact="pdf"))
        session.add(SourceFile(path=legacy, revision=1, sha256="c" * 64, object_sha256="c" * 64, operation_id="1"))
        session.commit()
        paths = [current, legacy]
        expected = [_manifest_object_at(session, p, n) for p in paths for n in range(8)]
        assert expected[:6] == [None, "a" * 64, "b" * 64, "b" * 64, "b" * 64, None]
        queries = []
        event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
        session.info["render_status_memo"] = {}
        assert [_manifest_object_at(session, p, n) for p in paths for n in range(8)] == expected
        assert [_manifest_object_now(session, p) for p in paths] == ["c" * 64, "c" * 64]
        assert len(queries) == 2

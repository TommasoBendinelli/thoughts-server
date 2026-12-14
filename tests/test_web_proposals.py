# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Pending proposals of a Library PDF for Thoughts Web (protocol/web-proposals.md)."""

from __future__ import annotations

import hashlib
import json
import uuid

import pytest
from sqlalchemy import select

from thoughts_server.agent_proposals import transform_proposals
from thoughts_server.models import AgentProposalResolution, Entity, Publication, SourcePublicationRecord
from thoughts_server.object_store import ObjectStore
from thoughts_server.web_proposals import readable_explanation, word_changes

META = "[created=2026-12-14T09:30:00.000Z,conversation_id=0b6c5b7e-1d2a-4c3b-9f8e-112233445566,conversation_url=https://claude.ai/code/session_abc123]"
PATH = "docs-sample/tex/source/note.tex"
OTHER = "docs-sample/tex/source/other.tex"


def wrapper(identifier: str, explanation: str, original: str, replacement: str) -> str:
    return f"\\agentProposedEdit{META}{{{identifier}}}{{{explanation}\n}}{{{original}}}{{{replacement}}}"


def note_text() -> str:
    return (
        "\\section{Method}\n"
        + wrapper("agent-one", "Say what the model predicts \\& why.", "The model sees the image.\n",
                  "The model sees the image and predicts the next action.\n")
        + "Unchanged middle line.\n"
        + wrapper("agent-two", "Shorter.", "A very long and winding sentence.\n", "A short sentence.\n")
        + "Last line.\n"
    )


def upload(client, headers, content: bytes) -> str:
    digest = hashlib.sha256(content).hexdigest()
    response = client.post("/v1/objects", headers={**headers, "Content-Type": "text/x-tex", "X-Content-SHA256": digest},
                           content=content)
    assert response.status_code == 200, response.text
    return digest


def next_sequence(client, headers) -> int:
    return client.get("/v1/device-sequence", headers=headers).json()["next_device_sequence"]


def apply_source(client, headers, path: str, base: bytes, incoming: bytes, base_revision: int = 0) -> dict:
    base_sha = upload(client, headers, base)
    incoming_sha = upload(client, headers, incoming)
    response = client.post("/v1/sources/apply", headers=headers, json={
        "operation_id": str(uuid.uuid4()), "device_sequence": next_sequence(client, headers), "path": path,
        "base_revision": base_revision, "base_sha256": base_sha, "base_object_sha256": base_sha,
        "content_sha256": incoming_sha, "client_timestamp": "2026-12-14T09:30:00Z"})
    assert response.status_code == 200, response.text
    return response.json()


def publish_document(client, settings, filename: str, paths: list[str]) -> None:
    """A Library PDF whose source artifact names ``paths`` as its sources."""
    store = ObjectStore(settings.object_root)
    with client.app.state.database.session_factory() as session:
        pdf = store.put_bytes(session, b"%PDF-" + filename.encode(), "application/pdf")
        manifest = {"schema_version": 1, "kind": "thoughts-document-source-artifact", "filename": filename,
                    "pdf": {"filename": filename, "pdf_sha256": pdf.sha256, "segments": []},
                    "sources": [{"path": path} for path in paths], "agent_proposals": [], "proposal_objects": []}
        artifact = store.put_bytes(session, json.dumps(manifest).encode(), "application/json")
        session.add(Publication(filename=filename, document_id=filename.removesuffix(".pdf"), project="docs-sample",
                                object_sha256=pdf.sha256, size_bytes=pdf.size_bytes,
                                source_artifact_sha256=artifact.sha256, metadata_json={}))
        session.commit()


@pytest.fixture
def seeded(client, auth_headers, settings):
    raw = note_text().encode()
    applied = apply_source(client, auth_headers, PATH, b"", raw)
    apply_source(client, auth_headers, OTHER, b"", b"No proposals here.\n")
    publish_document(client, settings, "sample.pdf", [PATH, OTHER])
    return {"raw": raw, "revision": applied["revision"]}


def listing(client, headers, filename="sample.pdf") -> dict:
    response = client.get("/v1/agent-proposals", headers=headers, params={"filename": filename})
    assert response.status_code == 200, response.text
    return response.json()


def decide(client, headers, action, proposals, *, filename="sample.pdf", operation_id=None, sequence=None):
    return client.post("/v1/agent-proposal-decisions", headers=headers, json={
        "operation_id": operation_id or str(uuid.uuid4()),
        "device_sequence": sequence or next_sequence(client, headers),
        "filename": filename, "action": action,
        "proposals": [{key: p[key] for key in ("id", "source_file", "source_sha256", "wrapper_sha256")} for p in proposals],
    })


def status_of(client, identifier: str) -> str | None:
    with client.app.state.database.session_factory() as session:
        row = session.get(Entity, ("proposal", "proposals", identifier))
        return row.payload.get("status") if row is not None else None


# ---------------------------------------------------------------- pure functions

def test_changed_words_are_marked_word_by_word() -> None:
    assert word_changes("The model sees the image.\n", "The model sees the image and predicts the next action.\n") == [
        {"op": "same", "text": "The model sees the image "},
        {"op": "added", "text": "and predicts the next action"},
        {"op": "same", "text": ".\n"},
    ]
    assert word_changes("A very long and winding sentence.\n", "A short sentence.\n") == [
        {"op": "same", "text": "A "}, {"op": "removed", "text": "very long and winding"},
        {"op": "added", "text": "short"}, {"op": "same", "text": " sentence.\n"},
    ]
    assert word_changes("a b c", "a c") == [
        {"op": "same", "text": "a "}, {"op": "removed", "text": "b "}, {"op": "same", "text": "c"}]
    assert word_changes("", "New line.\n") == [{"op": "added", "text": "New line.\n"}]
    assert word_changes("Old line.\n", "") == [{"op": "removed", "text": "Old line.\n"}]
    # LaTeX commands are words of their own, as in the PDF's changed-word marks.
    assert word_changes("see \\Cref{x}", "see \\ExtApp{x}") == [
        {"op": "same", "text": "see "}, {"op": "removed", "text": "\\Cref"},
        {"op": "added", "text": "\\ExtApp"}, {"op": "same", "text": "{x}"}]
    # Joining what stays and what is added gives the replacement back.
    for original, replacement in (("x y z\n", "x  q z\n\n"), ("one two", "two one three")):
        assert "".join(s["text"] for s in word_changes(original, replacement) if s["op"] != "removed") == replacement


def test_explanation_is_shown_with_the_writer_escapes_reversed() -> None:
    assert readable_explanation("a.tex", "50\\% of A \\& B, \\textbackslash{}cite\n") == "50% of A & B, \\cite"
    assert readable_explanation("a.md", "50\\% stays\n") == "50\\% stays"


# ---------------------------------------------------------------- listing

def test_capability_is_announced(client) -> None:
    assert "web_proposal_decisions_v1" in client.get("/v1/health").json()["capabilities"]


def test_a_documents_pending_proposals_come_from_its_current_sources(client, auth_headers, seeded) -> None:
    with client.app.state.database.session_factory() as session:
        session.add(Entity(entity_type="agent_conversation", collection="agent-conversations", entity_id="l" * 64,
                           revision=1, winner_operation_id="seed", payload={
                               "conversation_id": "0b6c5b7e-1d2a-4c3b-9f8e-112233445566", "title": "Example paper note",
                               "session_name": "study-12", "agent": "claude", "removed": False,
                               "last_active_at": "2026-12-14T09:31:00.000Z"}))
        session.commit()
    body = listing(client, auth_headers)
    assert body["filename"] == "sample.pdf"
    assert [(s["path"], s["pending"]) for s in body["sources"]] == [(PATH, 2), (OTHER, 0)]
    first, second = body["proposals"]
    assert [first["id"], second["id"]] == ["agent-one", "agent-two"]
    text = seeded["raw"].decode()
    assert first["source_sha256"] == hashlib.sha256(seeded["raw"]).hexdigest()
    start = text.index("\\agentProposedEdit")
    end = text.index("Unchanged middle line.")
    assert first["wrapper_sha256"] == hashlib.sha256(text[start:end].encode()).hexdigest()
    assert first["line"] == 2
    assert first["created_at"] == "2026-12-14T09:30:00.000Z"
    assert first["conversation_url"] == "https://claude.ai/code/session_abc123"
    assert first["conversation"] == {"title": "Example paper note", "session_name": "study-12", "agent": "claude"}
    assert first["explanation_text"] == "Say what the model predicts & why."
    assert first["original"] == "The model sees the image.\n"
    assert {"op": "added", "text": "and predicts the next action"} in first["words"]
    assert body["issues"] == []

    summary = client.get("/v1/agent-proposals/summary", headers=auth_headers).json()
    assert summary == {"documents": [{"filename": "sample.pdf", "pending": 2}]}


def test_unknown_pdf_is_not_found(client, auth_headers) -> None:
    response = client.get("/v1/agent-proposals", headers=auth_headers, params={"filename": "missing.pdf"})
    assert response.status_code == 404
    assert response.json()["error_code"] == "document_not_found"


def test_a_broken_wrapper_is_listed_as_an_issue(client, auth_headers, settings) -> None:
    raw = (note_text() + "\\agentProposedEdit{legacy}{w}{a}{b}\n").encode()
    apply_source(client, auth_headers, PATH, b"", raw)
    publish_document(client, settings, "sample.pdf", [PATH])
    body = listing(client, auth_headers)
    assert len(body["proposals"]) == 2
    assert body["issues"] == [{"code": "invalid_metadata", "id": "legacy", "source_file": PATH, "line": 10}]


# ---------------------------------------------------------------- decisions

def test_accept_and_reject_write_what_the_mac_writes_and_retire_the_proposals(
        client, auth_headers, settings, seeded) -> None:
    first, second = listing(client, auth_headers)["proposals"]
    response = decide(client, auth_headers, "accept", [first])
    assert response.status_code == 200, response.text
    record = response.json()
    assert record["status"] == "applied" and record["action"] == "accept"
    assert record["proposal_ids"] == ["agent-one"]
    accepted = transform_proposals(PATH, seeded["raw"].decode(), ["agent-one"], "accept")
    assert (settings.worktree_root / PATH).read_text(encoding="utf-8") == accepted
    assert status_of(client, "agent-one") == "accepted"
    assert status_of(client, "agent-two") == "pending"
    with client.app.state.database.session_factory() as session:
        # The decision is its own source publication, which the reconciler reads as the decision.
        assert session.get(SourcePublicationRecord, record["operation_id"]) is not None

    # The list was read again after the accept, as the web app does.
    (remaining,) = listing(client, auth_headers)["proposals"]
    assert remaining["id"] == "agent-two"
    response = decide(client, auth_headers, "reject", [remaining])
    assert response.status_code == 200, response.text
    assert response.json()["action"] == "disregard"
    rejected = transform_proposals(PATH, accepted, ["agent-two"], "reject")
    assert (settings.worktree_root / PATH).read_text(encoding="utf-8") == rejected
    assert "agentProposedEdit" not in rejected and "A very long and winding sentence." in rejected
    assert status_of(client, "agent-two") == "rejected"
    assert response.json()["result"]["render_impact"] == "pdf"
    assert client.get("/v1/agent-proposals/summary", headers=auth_headers).json() == {"documents": []}


def test_accept_all_decides_every_proposal_in_one_publication(client, auth_headers, settings, seeded) -> None:
    proposals = listing(client, auth_headers)["proposals"]
    response = decide(client, auth_headers, "accept", proposals)
    assert response.status_code == 200, response.text
    assert response.json()["proposal_ids"] == ["agent-one", "agent-two"]
    assert len(response.json()["result"]["mutations"]) == 1
    expected = transform_proposals(PATH, seeded["raw"].decode(), ["agent-one", "agent-two"], "accept")
    assert (settings.worktree_root / PATH).read_text(encoding="utf-8") == expected
    assert status_of(client, "agent-one") == status_of(client, "agent-two") == "accepted"
    assert listing(client, auth_headers)["proposals"] == []


def test_a_source_changed_since_the_list_is_refused_and_nothing_is_written(
        client, auth_headers, settings, seeded) -> None:
    first, _ = listing(client, auth_headers)["proposals"]
    edited = seeded["raw"].replace(b"Last line.", b"Last line, edited on the Mac.")
    apply_source(client, auth_headers, PATH, seeded["raw"], edited, base_revision=seeded["revision"])
    response = decide(client, auth_headers, "accept", [first])
    assert response.status_code == 409, response.text
    assert response.json()["error_code"] == "source_changed"
    assert (settings.worktree_root / PATH).read_bytes() == edited
    assert status_of(client, "agent-one") == "pending"
    with client.app.state.database.session_factory() as session:
        assert session.scalars(select(AgentProposalResolution)).all() == []


def test_a_source_changed_while_the_decision_waits_is_refused_by_the_worker(
        client, auth_headers, settings, seeded) -> None:
    """The worker checks again: an edit between the request's check and its publication wins."""
    from thoughts_server.schemas import WebProposalDecisionRequest
    from thoughts_server.web_proposals import enqueue_decision

    first, _ = listing(client, auth_headers)["proposals"]
    request = WebProposalDecisionRequest(
        operation_id=str(uuid.uuid4()), device_sequence=next_sequence(client, auth_headers), filename="sample.pdf",
        action="accept", proposals=[{k: first[k] for k in ("id", "source_file", "source_sha256", "wrapper_sha256")}])
    store = ObjectStore(settings.object_root)
    with client.app.state.database.session_factory() as session:
        job = enqueue_decision(session, store, "test-device", request)
        job_id = job.id
    edited = seeded["raw"].replace(b"Last line.", b"Last line, edited.")
    apply_source(client, auth_headers, PATH, seeded["raw"], edited, base_revision=seeded["revision"])
    from thoughts_server.agent_proposals import AgentProposalWorker

    worker = AgentProposalWorker(settings, client.app.state.database.session_factory, store)
    record = worker.run_synchronously(job_id)
    assert record.status == "failed"
    assert record.error.startswith("source_changed:")
    assert (settings.worktree_root / PATH).read_bytes() == edited


def test_a_retry_returns_the_decision_and_a_reused_id_is_refused(client, auth_headers, settings, seeded) -> None:
    first, second = listing(client, auth_headers)["proposals"]
    operation_id = str(uuid.uuid4())
    sequence = next_sequence(client, auth_headers)
    applied = decide(client, auth_headers, "accept", [first], operation_id=operation_id, sequence=sequence)
    assert applied.status_code == 200, applied.text
    again = decide(client, auth_headers, "accept", [first], operation_id=operation_id, sequence=sequence)
    assert again.status_code == 200, again.text
    assert again.json()["operation_id"] == operation_id and again.json()["status"] == "applied"
    other = decide(client, auth_headers, "reject", [second], operation_id=operation_id, sequence=sequence)
    assert other.status_code == 409
    assert other.json()["error_code"] == "request_conflict"


def test_a_taken_device_sequence_answers_the_next_one(client, auth_headers, seeded) -> None:
    first, second = listing(client, auth_headers)["proposals"]
    sequence = next_sequence(client, auth_headers)
    assert decide(client, auth_headers, "accept", [first], sequence=sequence).status_code == 200
    (second,) = listing(client, auth_headers)["proposals"]
    response = decide(client, auth_headers, "accept", [second], sequence=sequence)
    assert response.status_code == 409
    assert response.json()["error_code"] == "device_sequence_assigned"
    assert response.json()["next_device_sequence"] == sequence + 1


def test_a_proposal_outside_the_document_is_refused(client, auth_headers, settings, seeded) -> None:
    publish_document(client, settings, "other.pdf", [OTHER])
    first, _ = listing(client, auth_headers)["proposals"]
    response = decide(client, auth_headers, "accept", [first], filename="other.pdf")
    assert response.status_code == 409
    assert response.json()["error_code"] == "not_in_document"


def test_a_web_decision_can_be_undone(client, auth_headers, settings, seeded) -> None:
    first, _ = listing(client, auth_headers)["proposals"]
    record = decide(client, auth_headers, "accept", [first]).json()
    undo = client.post(f"/v1/agent-proposal-resolutions/{record['operation_id']}/undo", headers=auth_headers,
                       json={"operation_id": str(uuid.uuid4()), "device_sequence": next_sequence(client, auth_headers)})
    assert undo.status_code == 200, undo.text
    assert (settings.worktree_root / PATH).read_bytes() == seeded["raw"]
    assert status_of(client, "agent-one") == "pending"


MOVE = "agent-0d1e2f30-4152-4637-8899-aabbccddeeff"
CARD = "6f1c2a0e-3b4d-4c5e-8f60-718293a4b5c6"
PASSAGE = f"\\ReviewCardMaskStart{{{CARD}}}{{0}}%\nThe answer.\n\\ReviewCardMaskEnd{{{CARD}}}{{0}}%\n"


def test_a_move_half_is_decided_with_its_partner_in_another_document(client, auth_headers, settings) -> None:
    meta = "[created=2026-11-11T12:00:00.000Z,conversation_id=0b6c5b7e-1d2a-4c3b-9f8e-112233445566]"
    cut = f"Intro.\n\n\\agentProposedEdit{meta}{{{MOVE}.cut}}{{Moves this passage.\n}}{{{PASSAGE}}}{{}}\nOutro.\n"
    paste = f"First.\n\n\\agentProposedEdit{meta}{{{MOVE}.paste}}{{Inserts the passage.\n}}{{}}{{{PASSAGE}}}Second.\n"
    a, b = "docs-a/tex/source/a.tex", "docs-b/tex/source/b.tex"
    apply_source(client, auth_headers, a, b"", cut.encode())
    apply_source(client, auth_headers, b, b"", paste.encode())
    publish_document(client, settings, "a.pdf", [a])
    (half,) = listing(client, auth_headers, "a.pdf")["proposals"]
    assert half["move"] == {"half": "cut", "partner_id": f"{MOVE}.paste", "partner_source": b}
    response = decide(client, auth_headers, "accept", [half], filename="a.pdf")
    assert response.status_code == 200, response.text
    assert (settings.worktree_root / a).read_text(encoding="utf-8") == "Intro.\n\n\nOutro.\n"
    assert (settings.worktree_root / b).read_text(encoding="utf-8") == f"First.\n\n{PASSAGE}Second.\n"
    assert status_of(client, f"{MOVE}.cut") == status_of(client, f"{MOVE}.paste") == "accepted"

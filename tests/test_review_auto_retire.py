# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Thoughts retires a card whose whole passage was removed, and restores it when the passage is back
(protocol/review-card-retire.md section 9)."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from test_review_card_retire import apply_event, operation, post, retire_payload
from test_review_document_relocation import _page_fingerprint, _render_free_fingerprints
from test_review_reanchor import _seed_card_and_publication
from test_source_conflicts import _apply, _upload

from thoughts_server.models import Device, DocumentIdentity, Entity, Operation, Publication, SourceFile
from thoughts_server.object_store import ObjectStore
from thoughts_server.renderer_tools.publish_phone_source_bundle import parse_review_card_anchors
from thoughts_server.review_passage_check import DEVICE_ID
from thoughts_server.review_reanchor import project_review_anchors_for_publication
from thoughts_server.review_retirement import retire_event_error, retired_review_card_ids

PATH = "docs-paper/tex/source/main.tex"
OTHER = "docs-paper/tex/source/other.tex"
META = "[created=2026-11-23T10:00:00.000Z,conversation_id=0b6c5b7e-1d2a-4c3b-9f8e-112233445566]"


def marked(card_id: str, segment: str, text: str) -> str:
    return (f"\\ReviewCardMaskStart{{{card_id}}}{{{segment}}}%\n{text}"
            f"\\ReviewCardMaskEnd{{{card_id}}}{{{segment}}}%\n")


class World:
    """One card of paper.pdf whose passage is marked in docs-paper/tex/source/main.tex."""

    def __init__(self, client, settings, headers, monkeypatch, *, segments=("The important answer.\n",)):
        _render_free_fingerprints(monkeypatch)
        self.client, self.headers = client, headers
        self.card_id, _ = _seed_card_and_publication(client, settings)
        self.store = ObjectStore(settings.object_root)
        self.sequence = 1
        self.builds = 0
        self.passage = "".join(marked(self.card_id, str(number), text)
                               for number, text in enumerate(segments))
        self.with_passage = f"Intro.\n{self.passage}Conclusion.\n"
        self.write(PATH, self.with_passage)
        anchor = {"version": 2, "kind": "source_markers", "segments": [
            {key: item[key] for key in ("segment_id", "source_file", "content_sha256", "source_sha256")}
            for item in parse_review_card_anchors(PATH, self.with_passage.encode())]}
        with self.factory() as session:
            card = session.get(Entity, ("review_card", "cards", self.card_id))
            card.payload = {**card.payload, "primary": {**card.payload["primary"], "source_anchor": anchor}}
            session.commit()
        self.publish()
        assert self.card()["reanchor"]["state"] == "succeeded"

    def factory(self):
        return self.client.app.state.database.session_factory()

    def next_sequence(self) -> int:
        self.sequence += 1
        return self.sequence

    def write(self, path: str, text: str) -> None:
        with self.factory() as session:
            current = session.get(SourceFile, path)
            revision = current.revision if current is not None else 0
            base = self.store.path(current.object_sha256).read_bytes() if current is not None else b""
        _, response = _apply(self.client, self.headers, sequence=self.next_sequence(), path=path,
                             base_revision=revision, base=base, incoming=text.encode())
        assert response.status_code == 200, response.text
        assert response.json()["outcome"] == "applied", response.text

    def source(self, path: str) -> bytes:
        with self.factory() as session:
            return self.store.path(session.get(SourceFile, path).object_sha256).read_bytes()

    def publish(self, filename: str = "paper.pdf", compiled: tuple[str, ...] = (PATH,), *,
                skip_segments: tuple[str, ...] = (), project: str = "docs-paper",
                built_from: dict[str, bytes] | None = None) -> str:
        """A build of ``filename`` from the current ``compiled`` sources, placed as a build places it.

        ``built_from`` gives older texts the build compiled instead (a build that started earlier).
        """
        self.builds += 1
        with self.factory() as session:
            pdf = self.store.put_bytes(session, f"{filename} build {self.builds}".encode(), "application/pdf")
            anchors = []
            sources = []
            for path in compiled:
                raw = (built_from or {}).get(path) or self.store.path(
                    session.get(SourceFile, path).object_sha256).read_bytes()
                sources.append({"path": path, "sha256": hashlib.sha256(raw).hexdigest()})
                for item in parse_review_card_anchors(path, raw):
                    if item["card_id"] != self.card_id or item["segment_id"] in skip_segments:
                        continue
                    segment = item["segment_id"]
                    anchors.append({**item, "pdf_filenames": [filename], "placement": {
                        "status": "anchored", "regions": [{
                            "pdf_filename": filename, "resolver_version": 3,
                            "verification_method": "tex_shipout_text",
                            "marker_ids": [f"thoughts-shipout:card:{self.card_id}:{segment}:span-0-start:1",
                                           f"thoughts-shipout:card:{self.card_id}:{segment}:span-0-end:1"],
                            "page": 3, "left": 0.1, "top": 0.2 + 0.2 * int(segment), "right": 0.8,
                            "bottom": 0.3 + 0.2 * int(segment)}]}})
            manifest = {"schema_version": 1, "kind": "thoughts-document-source-artifact",
                        "filename": filename,
                        "pdf": {"filename": filename, "pdf_sha256": pdf.sha256, "project": project},
                        "review_card_anchors_schema_version": 1, "review_card_anchors": anchors,
                        "sources": sources}
            artifact = self.store.put_bytes(session, json.dumps(manifest).encode(), "application/json")
            publication = session.get(Publication, filename)
            if publication is None:
                identity = str(uuid.uuid4())
                session.add(DocumentIdentity(document_id=identity, filename=filename,
                                             source_path=compiled[0]))
                publication = Publication(filename=filename, document_id=identity, object_sha256=pdf.sha256,
                                          size_bytes=pdf.size_bytes, project=project)
                session.add(publication)
            publication.object_sha256 = pdf.sha256
            publication.source_artifact_sha256 = artifact.sha256
            session.flush()
            project_review_anchors_for_publication(session, filename, pdf.sha256, manifest, store=self.store)
            session.commit()
            return pdf.sha256

    def rerun(self, filename: str = "paper.pdf") -> None:
        """The same publication placed again, as a retried job would."""
        with self.factory() as session:
            publication = session.get(Publication, filename)
            manifest = json.loads(self.store.path(publication.source_artifact_sha256).read_bytes())
            project_review_anchors_for_publication(session, filename, publication.object_sha256, manifest,
                                                   store=self.store)
            session.commit()

    def remove_passage(self) -> None:
        self.write(PATH, "Intro.\nConclusion.\n")

    def card(self) -> dict:
        with self.factory() as session:
            return session.get(Entity, ("review_card", "cards", self.card_id)).payload

    def events(self) -> list[dict]:
        with self.factory() as session:
            return [row.payload for row in session.scalars(select(Entity).where(
                Entity.entity_type == "review_event", Entity.payload["card_id"].as_string() == self.card_id))]

    def passage_events(self) -> list[dict]:
        return sorted((event for event in self.events() if event.get("origin_id") == DEVICE_ID),
                      key=lambda event: event["reviewed_at"])

    def retired(self) -> bool:
        with self.factory() as session:
            return self.card_id in retired_review_card_ids(session)


@pytest.fixture
def world(client, settings, auth_headers, monkeypatch):
    return World(client, settings, auth_headers, monkeypatch)


def test_capability_is_advertised(client):
    for route in ("/v1/health", "/v1/ready"):
        assert "review_card_auto_retire_v1" in client.get(route).json()["capabilities"]


def test_removed_passage_retires_the_card_once(world):
    world.remove_passage()
    removing_pdf = world.publish()
    [event] = world.passage_events()
    assert retire_event_error(event) is None
    assert {key: value for key, value in event.items() if key not in {"event_id", "reviewed_at"}} == {
        "schema_version": 3, "card_id": world.card_id, "queue_action": "retire",
        "origin_id": "thoughts-passage-check", "reason": "passage_removed",
        "passage_removed": {"source_files": [PATH], "pdf": "paper.pdf"},
    }
    assert uuid.UUID(event["event_id"]).version == 5 and event["reviewed_at"].endswith("Z")
    assert world.retired()
    # The record keeps the placement problem as before; retired cards show none.
    reanchor = world.card()["reanchor"]
    assert (reanchor["state"], reanchor["error_code"], reanchor["target_pdf_sha256"]) == (
        "needs_attention", "review_source_marker_missing_or_ambiguous", removing_pdf)
    with world.factory() as session:
        stored = session.scalar(select(Operation).where(Operation.entity_id == event["event_id"]))
        assert (stored.device_id, stored.outcome) == ("thoughts-passage-check", "applied")
    # A retried job, a rebuild and a later build write nothing more.
    before = world.card()
    world.rerun()
    world.publish()
    assert world.passage_events() == [event]
    assert world.card() == before


def test_a_card_that_lost_one_of_two_segments_is_not_retired(client, settings, auth_headers, monkeypatch):
    world = World(client, settings, auth_headers, monkeypatch,
                  segments=("The important answer.\n", "Its second part.\n"))
    first = marked(world.card_id, "0", "The important answer.\n")
    world.write(PATH, f"Intro.\n{first}Conclusion.\n")
    world.publish()
    assert world.passage_events() == [] and not world.retired()
    assert world.card()["reanchor"]["state"] == "needs_attention"


def test_a_build_that_still_has_a_segment_does_not_retire_even_when_the_source_lost_it(
        client, settings, auth_headers, monkeypatch):
    # The build started when only the second segment was gone; the whole passage is gone since.
    world = World(client, settings, auth_headers, monkeypatch,
                  segments=("The important answer.\n", "Its second part.\n"))
    first = marked(world.card_id, "0", "The important answer.\n")
    world.remove_passage()
    world.publish(built_from={PATH: f"Intro.\n{first}Conclusion.\n".encode()})
    assert world.passage_events() == [] and not world.retired()
    assert world.card()["reanchor"]["state"] == "needs_attention"
    world.publish()
    assert [event["reason"] for event in world.passage_events()] == ["passage_removed"]


def test_a_card_whose_segments_go_one_after_the_other_is_retired_when_the_last_goes(
        client, settings, auth_headers, monkeypatch):
    world = World(client, settings, auth_headers, monkeypatch,
                  segments=("The important answer.\n", "Its second part.\n"))
    first = marked(world.card_id, "0", "The important answer.\n")
    world.write(PATH, f"Intro.\n{first}Conclusion.\n")
    world.publish()
    assert world.passage_events() == [] and world.card()["reanchor"]["state"] == "needs_attention"
    world.remove_passage()
    world.publish()
    assert [event["reason"] for event in world.passage_events()] == ["passage_removed"]
    assert world.retired()


def test_a_removal_pending_as_an_agent_proposal_does_not_retire(world):
    proposal = (f"\\agentProposedEdit{META}{{agent-{uuid.uuid4()}}}{{Removes the passage.\n}}"
                f"{{{world.passage}}}{{}}")
    world.write(PATH, f"Intro.\n{proposal}Conclusion.\n")
    assert world.card_id.encode() in world.source(PATH)
    world.publish()  # Even a build that rendered none of its markers.
    world.publish(skip_segments=("0",))
    assert world.passage_events() == [] and not world.retired()


def test_markers_moved_to_another_document_follow_it_and_are_not_retired(world):
    world.write(OTHER, f"Other note.\n{world.passage}")
    world.remove_passage()
    world.publish("concepts.pdf", compiled=(OTHER,))
    world.publish()
    assert world.passage_events() == [] and not world.retired()
    primary = world.card()["primary"]
    assert primary["pdf_stem"] == "concepts"
    assert primary["page_visual_sha256"] == _page_fingerprint(world.store, primary["pdf_sha256"], 3)
    assert world.card()["reanchor"]["state"] == "succeeded"


def test_markers_moved_to_another_note_not_built_yet_are_not_retired(world):
    world.write(OTHER, f"Other note.\n{world.passage}")
    world.remove_passage()
    world.publish()
    assert world.passage_events() == [] and not world.retired()
    assert world.card()["reanchor"]["state"] == "needs_attention"


def test_a_returned_passage_restores_the_card_and_places_it_again(world):
    world.remove_passage()
    world.publish()
    assert world.retired()
    world.write(PATH, world.with_passage)
    back = world.publish()
    retire, restore = world.passage_events()
    assert retire_event_error(restore) is None
    assert {key: value for key, value in restore.items() if key not in {"event_id", "reviewed_at"}} == {
        "schema_version": 3, "card_id": world.card_id, "queue_action": "restore",
        "origin_id": "thoughts-passage-check", "reason": "passage_returned",
        "passage_returned": {"source_files": [PATH], "pdf": "paper.pdf"},
    }
    assert restore["reviewed_at"] > retire["reviewed_at"]
    assert not world.retired()
    card = world.card()
    reanchor = card["reanchor"]
    assert (reanchor["state"], reanchor["target_pdf_sha256"], card["primary"]["pdf_sha256"]) == (
        "succeeded", back, back)
    world.rerun()
    assert len(world.passage_events()) == 2
    # A new removal after the passage came back counts again, with a new event.
    world.remove_passage()
    world.publish()
    events = world.passage_events()
    assert [event["queue_action"] for event in events] == ["retire", "restore", "retire"]
    assert len({event["event_id"] for event in events}) == 3
    assert world.retired()


def test_a_passage_back_in_another_document_restores_the_card_there(world):
    world.remove_passage()
    world.publish()
    assert world.retired()
    world.write(OTHER, f"Other note.\n{world.passage}")
    concepts = world.publish("concepts.pdf", compiled=(OTHER,))
    [_, restore] = world.passage_events()
    assert restore["passage_returned"] == {"source_files": [OTHER], "pdf": "concepts.pdf"}
    assert not world.retired()
    card = world.card()
    assert (card["primary"]["pdf_stem"], card["primary"]["pdf_sha256"], card["reanchor"]["state"]) == (
        "concepts", concepts, "succeeded")
    assert card["primary"]["source_anchor"]["segments"][0]["source_file"] == OTHER

def test_a_card_the_user_retired_is_never_retired_or_restored_by_thoughts(world):
    with world.factory() as session:
        apply_event(session, world.next_sequence(), retire_payload("retire", "2026-11-23T09:00:00Z",
                                                                   card_id=world.card_id))
        session.commit()
    pinned = world.card()
    world.remove_passage()
    world.publish()
    assert world.passage_events() == [] and world.retired() and world.card() == pinned
    world.write(PATH, world.with_passage)
    world.publish()
    assert world.passage_events() == [] and world.retired() and world.card() == pinned


def test_a_card_the_user_restored_while_its_passage_is_gone_stays_active(world):
    world.remove_passage()
    world.publish()
    [retire] = world.passage_events()
    # Later than the retire (a fixed time stopped being later the day after it was written).
    after = (datetime.fromisoformat(retire["reviewed_at"].replace("Z", "+00:00")) + timedelta(minutes=1))
    restore = retire_payload("restore", after.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                             card_id=world.card_id)
    response = post(world.client, world.headers, operation(world.next_sequence(), restore))
    assert response.status_code == 200, response.text
    assert not world.retired()
    assert world.card()["reanchor"]["state"] == "needs_attention"
    world.rerun()
    world.publish()
    world.publish()
    assert world.passage_events() == [retire] and not world.retired()


def test_a_card_the_user_restored_after_retiring_it_is_not_retired_for_a_removal_made_meanwhile(world):
    with world.factory() as session:
        apply_event(session, world.next_sequence(), retire_payload("retire", "2026-11-23T09:00:00Z",
                                                                   card_id=world.card_id))
        session.commit()
    world.remove_passage()
    world.publish()
    restore = retire_payload("restore", "2026-11-23T23:00:00.000Z", card_id=world.card_id)
    assert post(world.client, world.headers, operation(world.next_sequence(), restore)).status_code == 200
    assert world.card()["reanchor"]["state"] == "needs_attention"
    world.publish()
    assert world.passage_events() == [] and not world.retired()


def test_a_card_whose_source_has_not_arrived_is_not_retired(world):
    # A client's new card whose marked source the server has never stored as a version of the note.
    other_card = str(uuid.uuid4())
    passage = marked(other_card, "0", "A new answer.\n")
    text = f"Intro.\n{passage}Conclusion.\n".encode()
    digest = _upload(world.client, world.headers, text)
    with world.factory() as session:
        card = session.get(Entity, ("review_card", "cards", world.card_id))
        payload = {**card.payload, "card_id": other_card}
        payload.pop("reanchor", None)
        payload["primary"] = {**payload["primary"], "source_anchor": {"version": 2, "kind": "source_markers",
            "segments": [{"segment_id": "0", "source_file": PATH, "source_sha256": digest,
                          "content_sha256": parse_review_card_anchors(PATH, text)[0]["content_sha256"]}]}}
        session.add(Entity(entity_type="review_card", collection="cards", entity_id=other_card, revision=1,
                           deleted=False, winner_operation_id=str(uuid.uuid4()), payload=payload))
        session.commit()
    world.publish()
    with world.factory() as session:
        assert other_card not in retired_review_card_ids(session)
        record = session.get(Entity, ("review_card", "cards", other_card)).payload
        assert record["reanchor"]["state"] == "needs_attention"
    assert world.passage_events() == []


@pytest.mark.parametrize("kind", ["pdf_card", "pdf_source_kind"])
def test_pdf_only_cards_are_never_considered(client, settings, monkeypatch, kind):
    _render_free_fingerprints(monkeypatch)
    card_id, _ = _seed_card_and_publication(client, settings)
    store = ObjectStore(settings.object_root)
    with client.app.state.database.session_factory() as session:
        if kind == "pdf_source_kind":
            card = session.get(Entity, ("review_card", "cards", card_id))
            card.payload = {**card.payload, "primary": {**card.payload["primary"], "source_kind": "pdf"}}
        pdf = store.put_bytes(session, b"paper without the card", "application/pdf")
        manifest = {"filename": "paper.pdf", "pdf": {"pdf_sha256": pdf.sha256},
                    "review_card_anchors_schema_version": 1, "review_card_anchors": [], "sources": []}
        project_review_anchors_for_publication(session, "paper.pdf", pdf.sha256, manifest, store=store)
        session.commit()
    with client.app.state.database.session_factory() as session:
        assert card_id not in retired_review_card_ids(session)
        assert session.get(Device, DEVICE_ID) is None
        assert not list(session.scalars(select(Entity).where(Entity.entity_type == "review_event")))



def test_a_retire_another_device_sent_in_the_name_of_thoughts_is_not_restored(world):
    forged = retire_payload("retire", "2026-11-23T09:00:00Z", card_id=world.card_id,
                            origin_id="thoughts-passage-check", reason="passage_removed")
    assert post(world.client, world.headers, operation(world.next_sequence(), forged)).status_code == 200
    world.remove_passage()
    world.publish()
    world.write(PATH, world.with_passage)
    world.publish()
    assert [event["event_id"] for event in world.passage_events()] == [forged["event_id"]]
    assert world.retired()


def test_a_note_the_build_no_longer_compiles_retires_the_card_until_a_build_compiles_it_again(world):
    # 24 Nov: a paper's proceedings version left out the appendix holding two cards' passages.
    world.write(OTHER, "The short version.\n")
    world.publish(compiled=(OTHER,))
    [retire] = world.passage_events()
    assert retire_event_error(retire) is None
    assert (retire["queue_action"], retire["reason"]) == ("retire", "passage_removed")
    assert retire["passage_removed"] == {"source_files": [PATH], "pdf": "paper.pdf", "not_compiled": True}
    assert world.retired()
    world.rerun()
    # Its own note still holds the id, yet a build that still leaves it out restores nothing.
    world.publish(compiled=(OTHER,))
    assert len(world.passage_events()) == 1 and world.retired()
    back = world.publish(compiled=(OTHER, PATH))
    _, restore = world.passage_events()
    assert (restore["queue_action"], restore["passage_returned"]) == (
        "restore", {"source_files": [PATH], "pdf": "paper.pdf"})
    assert not world.retired()
    assert (world.card()["reanchor"]["state"], world.card()["reanchor"]["target_pdf_sha256"]) == ("succeeded", back)


def test_a_compiled_note_whose_passage_is_not_placed_is_not_retired(world):
    # The markers are in a file the build compiled: placement failed, the passage was not removed.
    world.publish(skip_segments=("0",))
    assert world.passage_events() == [] and not world.retired()
    assert world.card()["reanchor"]["state"] == "needs_attention"


def test_a_link_to_the_card_in_another_note_does_not_keep_it(world):
    # 24 Nov: the Mental Model note links cards as thoughts-card:<id>; only markers hold a passage.
    world.write(OTHER, f"Skip what is not current [card](thoughts-card:{world.card_id}).\n")
    world.remove_passage()
    world.publish()
    [retire] = world.passage_events()
    assert retire["passage_removed"] == {"source_files": [PATH], "pdf": "paper.pdf"}
    assert world.retired()

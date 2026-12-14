# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Thoughts Web's feedback editor (web/js/feedback-record.js, feedback-editor.js, feedback.js, live-view.js): the
records its edits write are updates the server and the apps apply (protocol/document-feedback.md 3, 9, 12, 14), run
with Node and checked by the server's own validation and merge."""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid

import pytest
from test_document_feedback import feedback_operation, outcome, post, stored

from thoughts_server import api
from thoughts_server.schemas import DocumentFeedbackPayload

WEB = api.WEB_ROOT / "js"
RECORD_JS = WEB / "feedback-record.js"
NOW = 1797000000000  # 2026-12-12T...Z, after every record below
WEB_ORIGIN = "web-619e6f96bb285c81"
PICTURE = {"object_sha256": "d" * 64, "media_type": "image/jpeg", "width": 2048, "height": 1536}

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")


def run_node(expression: str, data: object = None):
    """Evaluates `expression` with `record` (feedback-record.js) imported and `data` given; returns its JSON."""
    script = (
        f"const record = await import({json.dumps(RECORD_JS.as_uri())});\n"
        f"const data = {json.dumps(data)};\n"
        f"process.stdout.write(JSON.stringify({expression}));\n"
    )
    done = subprocess.run(
        ["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60,
        check=False, env={"PATH": shutil.which("node").rsplit("/", 1)[0]},
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def like(**fields) -> dict:
    """A like made in Thoughts Web, as the server keeps it."""
    payload = feedback_operation(1, origin_id=WEB_ORIGIN, **fields)["payload"]
    payload["created_origin_id"] = WEB_ORIGIN
    return payload


def valid(record: dict) -> dict:
    DocumentFeedbackPayload.model_validate(record)
    return record


def edit(record: dict, draft: dict, now: int = NOW):
    return run_node(f"record.editFromDraft(data.record, data.draft, {json.dumps(WEB_ORIGIN)}, {now})",
                    {"record": record, "draft": draft})


IMMUTABLE = ("feedback_id", "anchor", "created_at", "created_origin_id")


@needs_node
def test_a_comment_and_a_star_on_a_like_are_an_edit_of_it():
    record = like()
    written = valid(edit(record, {"choice": "like", "comment": "  Too vague here.  ", "starred": True}))
    assert written["revision"] == 2 and written["origin_id"] == WEB_ORIGIN
    assert (written["polarity"], written["comment"], written["starred"]) == ("positive", "Too vague here.", True)
    assert "kind" not in written and written["deleted"] is False
    assert written["updated_at"] > record["updated_at"]
    assert all(written[key] == record[key] for key in IMMUTABLE)
    # The star taken away is no field at all (§14).
    unstarred = valid(edit(written, {"choice": "like", "comment": "Too vague here.", "starred": False}))
    assert unstarred["revision"] == 3 and "starred" not in unstarred


@needs_node
def test_a_like_made_a_comment_loses_its_star_and_a_comment_made_a_dislike_its_resolution():
    record = like(starred=True)
    comment = valid(edit(record, {"choice": "other", "comment": "Check the units", "starred": True}))
    assert (comment["polarity"], comment["kind"], comment["comment"]) == ("neutral", "other", "Check the units")
    assert "starred" not in comment
    comment["resolved_at"] = comment["updated_at"]
    dislike = valid(edit(comment, {"choice": "dislike", "comment": "Check the units", "starred": False}))
    assert dislike["polarity"] == "negative" and "kind" not in dislike and "resolved_at" not in dislike
    assert dislike["revision"] == comment["revision"] + 1


@needs_node
def test_nothing_changed_or_an_emptied_comment_writes_nothing():
    record = like(comment="Clear.", starred=True)
    assert edit(record, {"choice": "like", "comment": "Clear. ", "starred": True}) is None
    # A comment is its text: emptied, it stays as it was; a like may lose its text.
    comment = like(polarity="neutral", kind="other", comment="Why?")
    assert edit(comment, {"choice": "other", "comment": "  ", "starred": False}) is None
    assert valid(edit(record, {"choice": "like", "comment": "", "starred": True}))["comment"] == ""
    # A like made a comment without text is not written either: it stays a like.
    assert edit(like(), {"choice": "other", "comment": "", "starred": False}) is None


@needs_node
def test_a_new_comment_is_kept_once_it_says_something():
    template = like(polarity="neutral", kind="other")
    keep = "record.worthKeeping(record.applyDraft(data.record, data.draft), true)"
    assert run_node(keep, {"record": template, "draft": {"choice": "other", "comment": " ", "starred": False}}) is False
    assert run_node(keep, {"record": template, "draft": {"choice": "other", "comment": "Hm", "starred": False}}) is True
    assert run_node(keep, {"record": template, "draft": {"choice": "other", "comment": "", "starred": False,
                                                         "pictures": [PICTURE]}}) is True
    # Switched to a like in the editor: kept with the star alone, as on the Mac.
    assert run_node(keep, {"record": template, "draft": {"choice": "like", "comment": "", "starred": True}}) is True
    assert run_node(keep, {"record": template, "draft": {"choice": "like", "comment": "", "starred": False}}) is False


@needs_node
def test_the_next_write_comes_after_the_stored_one_whatever_the_clock():
    record = like(updated_at="2027-01-01T00:00:00.000Z")
    written = edit(record, {"choice": "dislike", "comment": "", "starred": False}, now=NOW)
    assert written["updated_at"] == "2027-01-01T00:00:00.001Z"


@needs_node
def test_pictures_are_kept_once_at_most_eight_and_never_on_a_drawing():
    others = [{**PICTURE, "object_sha256": f"{i:x}" * 64} for i in range(1, 10)]
    pictures = [PICTURE, PICTURE, {**PICTURE, "media_type": "image/gif"}, *others]
    record = valid(run_node("record.withPictures(data.record, data.pictures)", {"record": like(), "pictures": pictures}))
    assert len(record["pictures"]) == 8 and record["pictures"][0] == PICTURE
    assert len({p["object_sha256"] for p in record["pictures"]}) == 8
    assert "pictures" not in run_node("record.withPictures(data, [])", like(pictures=[PICTURE]))
    drawing = {"kind": "drawing", "polarity": "neutral"}
    assert "pictures" not in run_node("record.withPictures(data.record, data.pictures)", {"record": drawing, "pictures": [PICTURE]})
    written = valid(edit(like(), {"choice": "like", "comment": "Like this", "starred": False, "pictures": [PICTURE]}))
    assert written["pictures"] == [PICTURE]
    # A draft without pictures (no picture support) keeps the record's own.
    kept = valid(edit(like(pictures=[PICTURE]), {"choice": "dislike", "comment": "", "starred": False}))
    assert kept["pictures"] == [PICTURE]


@needs_node
def test_change_passage_writes_a_new_record_and_the_tombstone_of_the_old_one():
    record = like(polarity="negative", comment="Not this", starred=True, pictures=[PICTURE])
    anchor = {"version": 1, "quote": {"exact": "pre-training", "prefix": "in two stages: ", "suffix": " and"},
              "pdf": {"document_id": record["anchor"]["pdf"]["document_id"], "pdf_sha256": "9" * 64,
                      "regions": [{"page": 1, "rect": [0.336, 0.4187, 0.4302, 0.4337]}]}}
    new_id = str(uuid.uuid4())
    stamp = {"pdf_sha256": "9" * 64, "source_built": True}
    replacement = run_node(
        f"record.replacePassage(data.record, data.anchor, {{feedbackId: data.id, origin: {json.dumps(WEB_ORIGIN)}, now: {NOW}, stamp: data.stamp}})",
        {"record": record, "anchor": anchor, "id": new_id, "stamp": stamp})
    created, tombstone = valid(replacement["created"]), valid(replacement["tombstone"])
    assert (created["feedback_id"], created["revision"], created["anchor"]) == (new_id, 1, anchor)
    assert (created["polarity"], created["comment"], created["starred"], created["pictures"]) == ("negative", "Not this", True, [PICTURE])
    assert created["review_version"] == stamp and created["created_origin_id"] == WEB_ORIGIN
    assert tombstone["feedback_id"] == record["feedback_id"] and tombstone["deleted"] is True
    assert tombstone["revision"] == 2 and tombstone["deleted_at"] == tombstone["updated_at"]
    assert run_node("record.samePassage(data.record, data.anchor)", {"record": created, "anchor": anchor}) is True
    assert run_node("record.samePassage(data.record, data.anchor)", {"record": record, "anchor": anchor}) is False
    undo = run_node(f"record.undoReplacement(data, {json.dumps(WEB_ORIGIN)}, {NOW + 1000})", replacement)
    gone, back = valid(undo[0]), valid(undo[1])
    assert (gone["feedback_id"], gone["deleted"], gone["revision"]) == (new_id, True, 2)
    assert (back["feedback_id"], back["deleted"], back["revision"]) == (record["feedback_id"], False, 3)
    assert "deleted_at" not in back


def as_operation(record: dict, sequence: int, base: int | None) -> dict:
    return {"operation_id": str(uuid.uuid4()), "device_sequence": sequence, "entity_type": "document_feedback",
            "entity_id": record["feedback_id"], "collection": "document-feedback", "base_revision": base,
            "client_timestamp": record["updated_at"], "payload": record}


@needs_node
def test_the_server_applies_the_editors_writes_as_updates(client, auth_headers):
    record = like()
    assert outcome(client, auth_headers, as_operation(record, 1, None)) == "applied"
    # Like, then a comment and the star; then the kind changes to a comment: one record throughout.
    starred = edit(record, {"choice": "like", "comment": "Good", "starred": True}, now=NOW)
    assert outcome(client, auth_headers, as_operation(starred, 2, 1)) == "applied"
    other = edit(starred, {"choice": "other", "comment": "Good, but cite it", "starred": True}, now=NOW + 1000)
    assert outcome(client, auth_headers, as_operation(other, 3, 2)) == "applied"
    kept = stored(client, record["feedback_id"])
    assert kept.revision == 3 and not kept.deleted
    assert (kept.payload["polarity"], kept.payload["kind"], kept.payload["comment"]) == ("neutral", "other", "Good, but cite it")
    assert "starred" not in kept.payload and kept.payload["anchor"] == record["anchor"]
    # Delete with Undo, then Change passage: the new record and the tombstone in one batch.
    tombstone = run_node(f"record.remove(data, {json.dumps(WEB_ORIGIN)}, {NOW + 2000})", other)
    assert outcome(client, auth_headers, as_operation(tombstone, 4, 3)) == "applied"
    restored = run_node(f"record.restore(data, {json.dumps(WEB_ORIGIN)}, {NOW + 3000})", tombstone)
    assert outcome(client, auth_headers, as_operation(restored, 5, 4)) == "applied"
    assert stored(client, record["feedback_id"]).deleted is False
    anchor = {**record["anchor"], "quote": {"exact": "another passage", "prefix": "", "suffix": ""}}
    replacement = run_node(
        f"record.replacePassage(data.record, data.anchor, {{feedbackId: data.id, origin: {json.dumps(WEB_ORIGIN)}, now: {NOW + 4000}}})",
        {"record": restored, "anchor": anchor, "id": str(uuid.uuid4())})
    response = post(client, auth_headers, as_operation(replacement["created"], 6, None),
                    as_operation(replacement["tombstone"], 7, restored["revision"]))
    assert response.status_code == 200, response.text
    assert [r["outcome"] for r in response.json()["results"]] == ["applied", "applied"]
    assert stored(client, record["feedback_id"]).deleted is True
    moved = stored(client, replacement["created"]["feedback_id"])
    assert moved.payload["anchor"]["quote"]["exact"] == "another passage" and moved.payload["comment"] == "Good, but cite it"


def test_the_selection_bars_offer_like_dislike_and_comment_and_no_question():
    feedback = (WEB / "feedback.js").read_text(encoding="utf-8")
    live = (WEB / "live-view.js").read_text(encoding="utf-8")
    editor = (WEB / "feedback-editor.js").read_text(encoding="utf-8")
    for source in (feedback, live):
        assert "Question…" not in source
        assert '"Comment…"' in source and '"Like"' in source and '"Dislike"' in source
        assert "openFeedbackEditor" in source
    # The editor as the Mac's: the kinds, the star, the comment, pictures, dates, Delete, Change passage;
    # Question only for a question kept before.
    for label in ('"Like"', '"Dislike"', '"Comment"', '"Your comment"', '"Add Picture…"', '"Delete"', '"Change passage"',
                  "Created ", "Use for the Mental Model"):
        assert label in editor, label
    assert 'choice !== "question" || record.kind === "question"' in editor
    assert "document_feedback_pictures_v1" in feedback and "document_feedback_pictures_v1" in live

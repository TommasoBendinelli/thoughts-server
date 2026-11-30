# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Reading overlays: an agent's reading guide over a Library PDF (protocol/reading-overlays.md).

The PDF fixture (tests/fixtures/reading-overlays/guide.tex, built with pdflatex and hyperref) is a real
three-page paper: justified paragraphs with words hyphenated at line ends, a paragraph that runs across
the page break from page 2 to page 3, a display equation (equation.1), sections (section.1 …), page
numbers at the foot of each page, and inline math with sub- and superscripts. Regions are checked
against the PDF's own glyphs with pdfplumber, by RCF §4.1's rule (a glyph is in a region when its box's
centre is inside the rect), so a region that does not cover its text fails.
"""

from __future__ import annotations

import copy
import hashlib
import re
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pdfplumber
import pytest
import sqlalchemy as sa
from test_agent_notes import alembic_config
from test_pdf_locate import make_pdf

from alembic import command
from thoughts_server import pdf_retention, reading_overlays
from thoughts_server.database import Database
from thoughts_server.models import Base, Entity, Operation, Publication, ReadingOverlayRequest
from thoughts_server.object_store import ObjectStore

FIXTURE = Path(__file__).parent / "fixtures" / "reading-overlays" / "guide.pdf"
FILENAME = "Guide_To_Distillation_0123456789ab.pdf"
DOCUMENT = "c1e62ecc-2dfb-4259-97cc-e319b1186848"
OTHER_DOCUMENT = "047d798c-07c0-4bfb-902a-fc5b9d78a170"
AUTHOR = {
    "agent": "claude",
    "label": "Agent Study",
    "conversation_id": "8f2b6c1e-6d1f-4a39-9a37-0c5f3d1b2e44",
    "conversation_url": "https://claude.ai/code/session_01AbCdEf",
}


def store_pdf(client, settings, content: bytes, filename: str = FILENAME, document_id: str = DOCUMENT) -> str:
    store = ObjectStore(settings.object_root)
    with client.app.state.database.session_factory() as session:
        record = store.put_bytes(session, content, "application/pdf")
        publication = session.get(Publication, filename)
        if publication is None:
            session.add(
                Publication(
                    filename=filename,
                    document_id=document_id,
                    object_sha256=record.sha256,
                    size_bytes=record.size_bytes,
                    project="",
                    metadata_json={},
                )
            )
        else:
            publication.object_sha256, publication.size_bytes = record.sha256, record.size_bytes
        session.commit()
        return record.sha256


@pytest.fixture
def guide(client, settings) -> str:
    return store_pdf(client, settings, FIXTURE.read_bytes())


def body(*marks: dict, **fields) -> dict:
    return {
        "request_id": str(uuid.uuid4()),
        "filename": FILENAME,
        "title": "What to read, from your mental model",
        "summary": "Section 1 repeats what your cards cover; read Section 3 closely.",
        "author": AUTHOR,
        "marks": list(marks),
        **fields,
    }


def post(client, headers, value: dict):
    return client.post("/v1/reading-overlays", json=value, headers=headers)


def added(client, headers, *marks: dict, **fields) -> dict:
    response = post(client, headers, body(*marks, **fields))
    assert response.status_code == 201, response.text
    return response.json()


def stored(client, overlay_id: str) -> Entity | None:
    with client.app.state.database.session_factory() as session:
        entity = session.get(Entity, ("reading_overlay", "reading-overlays", overlay_id))
        if entity is not None:
            session.expunge(entity)
        return entity


# ------------------------------------------------------------------ what the regions cover


def flat(text: str) -> str:
    """Text as both sides are compared: NFKC, unreadable glyphs as U+FFFD, no whitespace."""
    text = unicodedata.normalize("NFKC", re.sub(r"\(cid:[0-9]+\)", "�", text))
    return "".join(ch for ch in text if not ch.isspace())


def covered(pdf: Path, regions: list[dict]) -> str:
    """The PDF's glyphs whose box centre is in one of the regions, page by page in the page's order."""
    pieces = []
    with pdfplumber.open(pdf) as document:
        for number in dict.fromkeys(region["page"] for region in regions):
            page = document.pages[number - 1]
            width, height = float(page.width), float(page.height)
            rects = [region["rect"] for region in regions if region["page"] == number]
            pieces.extend(
                char["text"]
                for char in page.chars
                if any(
                    left * width <= (char["x0"] + char["x1"]) / 2 <= right * width
                    and top * height <= (char["top"] + char["bottom"]) / 2 <= bottom * height
                    for left, top, right, bottom in rects
                )
            )
    return "".join(pieces)


def assert_covers(pdf: Path, mark: dict) -> None:
    anchor = mark["anchor"]
    assert flat(covered(pdf, anchor["pdf"]["regions"])) == flat(anchor["quote"]["exact"])
    # One rectangle per line: on a page, no two regions of a mark overlap (no double wash).
    regions = anchor["pdf"]["regions"]
    for a in regions:
        for b in regions:
            if a is not b and a["page"] == b["page"]:
                overlap = min(a["rect"][3], b["rect"][3]) - max(a["rect"][1], b["rect"][1])
                side = min(a["rect"][2], b["rect"][2]) - max(a["rect"][0], b["rect"][0])
                assert overlap <= 0 or side <= 0, (a, b)


def line_count(pdf: Path, page: int, first: str, last: str) -> int:
    """How many text lines of the page lie from the line starting with ``first`` to the one with ``last``."""
    with pdfplumber.open(pdf) as document:
        lines = [line["text"] for line in document.pages[page - 1].extract_text_lines()]
    start = next(i for i, text in enumerate(lines) if text.startswith(first))
    end = next(i for i, text in enumerate(lines) if last in text and i >= start)
    return end - start + 1


# ------------------------------------------------------------------ capability, placement


def test_capability_is_advertised(client):
    from thoughts_server import api

    assert (
        reading_overlays.CAPABILITY == "reading_overlays_v1"
        and reading_overlays.CAPABILITY in api.SERVER_CAPABILITIES
    )
    assert "reading_overlays_v1" in client.get("/v1/ready").json()["capabilities"]
    assert "reading_overlays_v1" in client.get("/v1/health").json()["capabilities"]


def test_marks_are_placed_on_the_lines_of_their_text(client, auth_headers, guide):
    answer = added(
        client,
        auth_headers,
        {
            "kind": "read",
            "from_quote": "A teacher forward pass",
            "to_quote": "lines on both.",
            "comment": "The heart of the paper.",
        },
        {
            "kind": "skip",
            "quote": "Reverse KL has natural synergy with reinforcement learning",
            "comment": "You know reverse KL from 6 cards (last reviewed 12 Nov).",
        },
        {"kind": "note", "anchor": "equation.1", "comment": "This is the loss you asked about."},
        {"kind": "skim", "anchor": "section.2", "to_quote": "reverse divergence is"},
    )
    overlay = answer["overlay"]
    assert (answer["placed"], answer["not_placed"], answer["replayed"]) == (4, [], False)
    assert (
        answer["open_url"]
        == f"thoughts://open/document?document_id={DOCUMENT}&overlay={overlay['overlay_id']}"
    )
    assert overlay["document"] == {"document_id": DOCUMENT, "pdf_sha256": guide, "filename": FILENAME}
    assert (overlay["author"], overlay["revision"], overlay["deleted"]) == (AUTHOR, 1, False)
    assert overlay["created_origin_id"] == overlay["origin_id"] == "test-device"
    # Ids by request position, the record in reading order (page, then the page's text).
    assert [(mark["mark_id"], mark["kind"]) for mark in overlay["marks"]] == [
        ("m4", "skim"),
        ("m3", "note"),
        ("m2", "skip"),
        ("m1", "read"),
    ]
    for mark in overlay["marks"]:
        assert_covers(FIXTURE, mark)
        assert {mark["anchor"]["pdf"]["document_id"], mark["anchor"]["pdf"]["pdf_sha256"]} == {
            DOCUMENT,
            guide,
        }
    section, equation, quote, passage = overlay["marks"]

    # A quote over two lines, hyphenated at the first line's end: one region per line.
    assert quote["anchor"]["quote"] == {
        "exact": "Reverse KL has natu- ral synergy with reinforcement learning",
        "prefix": "re some of the teacher’s modes. ",
        "suffix": ", which also optimises a reverse",
    }
    assert [region["page"] for region in quote["anchor"]["pdf"]["regions"]] == [2, 2]
    first, second = (region["rect"] for region in quote["anchor"]["pdf"]["regions"])
    assert first[0] > 0.5 and second[0] == pytest.approx(0.1273, abs=0.001) and first[3] <= second[1]

    # A range across the page break: every line on both pages, and not the page number between them.
    regions = passage["anchor"]["pdf"]["regions"]
    on_two = [r for r in regions if r["page"] == 2]
    on_three = [r for r in regions if r["page"] == 3]
    assert len(on_two) + len(on_three) == len(regions)
    assert len(on_two) == line_count(FIXTURE, 2, "A teacher forward pass", "from the very first iterations")
    assert len(on_three) == line_count(FIXTURE, 3, "A further subtlety", "lines on both.")
    assert max(r["rect"][3] for r in on_two) < 0.92  # the page number sits below 0.94
    exact = passage["anchor"]["quote"]["exact"]
    assert exact.startswith("A teacher forward pass is needed") and exact.endswith(
        "must cover lines on both."
    )
    assert "plateau. A further subtlety" in exact  # the page break is one space, without the page number
    assert passage["anchor"]["quote"]["suffix"].startswith(" 4 Further reading")
    assert passage["comment"] == "The heart of the paper."

    # The equation's anchor marks the display equation (its sum's lower limit is a line of its own).
    assert equation["anchor"]["quote"]["exact"].startswith("L(θ) =")
    assert equation["anchor"]["quote"]["exact"].endswith("(1)")
    assert [region["page"] for region in equation["anchor"]["pdf"]["regions"]] == [1, 1]

    # From a section's heading to a quote.
    assert section["anchor"]["quote"]["exact"] == (
        "2 The objective For a prompt x and a sampled continuation y1:T , the per-token reverse divergence is"
    )
    assert len(section["anchor"]["pdf"]["regions"]) == 3

    # The record is the entity, written by the server's own device.
    entity = stored(client, overlay["overlay_id"])
    assert entity.payload == overlay and entity.revision == 1
    with client.app.state.database.session_factory() as session:
        operation = session.scalars(
            sa.select(Operation).where(Operation.entity_type == "reading_overlay")
        ).one()
        assert (operation.device_id, operation.render_impact, operation.outcome) == (
            "thoughts-reading-overlays",
            "none",
            "applied",
        )
        assert operation.provenance.startswith("reading-overlay-add:")


def test_anchors_mark_their_line(client, auth_headers, guide):
    overlay = added(
        client,
        auth_headers,
        {"kind": "skim", "anchor": "section.3"},
        {"kind": "read", "anchor": "page.3", "to_quote": "the sampling temperature"},
        {"kind": "skip", "anchor": "document-start"},
        {"kind": "note", "anchor": "section.4", "to_quote": "beam-search outputs", "comment": "Optional."},
    )["overlay"]
    texts = {mark["mark_id"]: mark["anchor"]["quote"]["exact"] for mark in overlay["marks"]}
    assert texts == {
        "m3": "1 Distillation in brief",
        "m1": "3 Costs and trade-offs",
        "m2": "A further subtlety concerns the sampling temperature",
        "m4": "4 Further reading The interested reader may compare the method with sequence- level "
        "distillation, which trains on the teacher’s beam-search outputs",
    }
    for mark in overlay["marks"]:
        assert_covers(FIXTURE, mark)


def test_a_quote_may_run_on_onto_the_next_page_and_from_to_may_be_one_quote(client, auth_headers, guide):
    overlay = added(
        client,
        auth_headers,
        {"kind": "read", "quote": "instead of after a long plateau. A further subtlety concerns"},
        {"kind": "skim", "from_quote": "Costs and trade-offs", "to_quote": "Costs and trade-offs"},
        {"kind": "read", "from_quote": "The choice of data", "to_quote": "data decides what"},
        {"kind": "skip", "quote": "Knowledge distillation", "page": 3},
    )["overlay"]
    marks = {mark["mark_id"]: mark for mark in overlay["marks"]}
    assert [region["page"] for region in marks["m1"]["anchor"]["pdf"]["regions"]] == [2, 3]
    assert (
        marks["m1"]["anchor"]["quote"]["exact"]
        == "instead of after a long plateau. A further subtlety concerns"
    )
    assert marks["m2"]["anchor"]["quote"]["exact"] == "Costs and trade-offs"
    # to_quote may begin inside from_quote; it ends at or after from_quote's end.
    assert marks["m3"]["anchor"]["quote"]["exact"] == "The choice of data decides what"
    for mark in marks.values():
        assert_covers(FIXTURE, mark)
    assert "m4" not in marks  # searched from page 3 on, where it is not


def test_marks_that_are_not_found_are_listed_and_none_found_writes_nothing(client, auth_headers, guide):
    answer = added(
        client,
        auth_headers,
        {"kind": "read", "quote": "Knowledge distillation trains"},
        {"kind": "skip", "quote": "Reverse KL has natural synergy with RL", "comment": "Known."},
        {"kind": "read", "from_quote": "A teacher forward pass", "to_quote": "a sparse rewards"},
        {"kind": "skim", "anchor": "equation.9"},
        {"kind": "skim", "quote": "Knowledge", "page": 9},
    )
    assert answer["placed"] == 1 and [mark["mark_id"] for mark in answer["overlay"]["marks"]] == ["m1"]
    missing = {entry["index"]: entry for entry in answer["not_placed"]}
    assert sorted(missing) == [1, 2, 3, 4]
    assert (missing[1]["field"], missing[1]["code"]) == ("quote", "not_found")
    assert missing[1]["closest"]["page"] == 2  # 1-based, as a mark's page
    assert missing[1]["closest"]["text"].startswith("Reverse KL has natu- ral synergy with reinforcement")
    assert "Closest text" in missing[1]["detail"]
    assert (missing[2]["field"], missing[2]["code"]) == ("to_quote", "not_found")
    assert "at most 20 pages after" in missing[2]["detail"]
    assert missing[2]["closest"]["text"].startswith("a sparse reward")
    assert (missing[3]["field"], missing[3]["code"]) == ("anchor", "not_found")
    assert "past the end" in missing[4]["detail"]

    nothing = post(
        client,
        auth_headers,
        body({"kind": "read", "quote": "Zebra crossing"}, {"kind": "skip", "anchor": "figure.7"}),
    )
    assert nothing.status_code == 422, nothing.text
    refusal = nothing.json()
    assert refusal["code"] == refusal["error_code"] == "no_marks_placed" and refusal["detail"]
    assert [entry["index"] for entry in refusal["not_placed"]] == [0, 1]
    with client.app.state.database.session_factory() as session:
        assert (
            len(session.scalars(sa.select(Entity).where(Entity.entity_type == "reading_overlay")).all()) == 1
        )
        assert session.scalar(sa.select(sa.func.count()).select_from(ReadingOverlayRequest)) == 1


def test_a_passage_is_at_most_400_lines_and_20_pages(client, auth_headers, guide, monkeypatch):
    monkeypatch.setattr(reading_overlays, "MAX_REGIONS", 10)
    answer = added(
        client,
        auth_headers,
        {"kind": "read", "from_quote": "A teacher forward pass", "to_quote": "lines on both."},
        {"kind": "read", "quote": "Knowledge distillation trains"},
    )
    assert [(entry["index"], entry["field"], entry["code"]) for entry in answer["not_placed"]] == [
        (0, "to_quote", "range_too_long")
    ]
    monkeypatch.setattr(reading_overlays, "MAX_REGIONS", 400)
    monkeypatch.setattr(reading_overlays, "MAX_RANGE_PAGES", 1)
    answer = added(
        client,
        auth_headers,
        {"kind": "read", "from_quote": "Knowledge distillation", "to_quote": "seven billion"},
        {"kind": "read", "from_quote": "Knowledge distillation", "to_quote": "where πθ is the student"},
    )
    assert [(entry["index"], entry["code"]) for entry in answer["not_placed"]] == [(0, "not_found")]
    assert "at most 1 pages after" in answer["not_placed"][0]["detail"]


def test_a_page_without_a_text_layer_is_a_scanned_page(client, settings, auth_headers, tmp_path):
    scanned = make_pdf(
        tmp_path / "Scan.pdf", [{"lines": []}, {"lines": [(72, 700, "Typed words on page two.")]}]
    )
    store_pdf(client, settings, scanned.read_bytes(), filename="Scan.pdf", document_id=OTHER_DOCUMENT)
    response = post(
        client,
        auth_headers,
        body(
            {"kind": "read", "anchor": "page.1"},
            {"kind": "skim", "quote": "Handwriting"},
            {"kind": "read", "quote": "Typed words"},
            filename="Scan.pdf",
        ),
    )
    assert response.status_code == 201, response.text
    missing = response.json()["not_placed"]
    assert [(entry["index"], entry["code"]) for entry in missing] == [(0, "scanned_page"), (1, "not_found")]


def test_regions_are_normalized_to_the_crop_box_as_displayed(client, settings, auth_headers, tmp_path):
    pdf = make_pdf(
        tmp_path / "Boxes.pdf",
        [
            {"lines": [(172, 700, "Cropped words")], "cropbox": (100, 50, 512, 742)},
            {"lines": [(100, 400, "Turned words")], "rotate": 90},
        ],
    )
    store_pdf(client, settings, pdf.read_bytes(), filename="Boxes.pdf", document_id=OTHER_DOCUMENT)
    marks = added(
        client,
        auth_headers,
        {"kind": "read", "quote": "Cropped words"},
        {"kind": "read", "quote": "Turned words"},
        filename="Boxes.pdf",
    )["overlay"]["marks"]
    cropped, turned = (mark["anchor"]["pdf"]["regions"] for mark in marks)
    # Helvetica 10 pt from 2.07 pt below the baseline to 1 em above it; the crop box is 412 x 692 pt.
    left, top, right, bottom = cropped[0]["rect"]
    assert left == pytest.approx(72 / 412, abs=1e-3) and bottom == pytest.approx(
        1 - (650 - 2.07) / 692, abs=1e-3
    )
    assert top == pytest.approx(1 - (660 - 2.07) / 692, abs=1e-3) and right > left
    # Turned a quarter clockwise, the page is shown 792 wide and 612 high, the text running down from the
    # top at x = 400 - 2.07 .. 410 - 2.07 of the unturned page's height, measured from its bottom.
    left, top, right, bottom = turned[0]["rect"]
    assert left == pytest.approx((400 - 2.07) / 792, abs=1e-3) and right == pytest.approx(
        (410 - 2.07) / 792, abs=1e-3
    )
    assert top == pytest.approx(100 / 612, abs=1e-3) and bottom > top + 0.05


# ------------------------------------------------------------------ the request


@pytest.mark.parametrize(
    "change, field",
    [
        (lambda b: b.pop("request_id"), "request_id"),
        (lambda b: b.update(request_id="not-a-uuid"), "request_id"),
        (lambda b: b.update(document_id=DOCUMENT), "filename"),
        (lambda b: b.pop("filename"), "filename"),
        (lambda b: b.update(title=""), "title"),
        (lambda b: b.update(title="two\nlines"), "title"),
        (lambda b: b.update(title="x" * 121), "title"),
        (lambda b: b.update(summary="x" * 4001), "summary"),
        (lambda b: b.update(author=None), "author"),
        (lambda b: b.update(author={"label": "x"}), "author.agent"),
        (lambda b: b.update(author={"agent": "Claude"}), "author.agent"),
        (lambda b: b.update(author={"agent": "claude", "email": "x"}), "author.email"),
        (lambda b: b.update(author={"agent": "claude", "label": "x" * 81}), "author.label"),
        (
            lambda b: b.update(author={"agent": "claude", "conversation_url": "https://example.com"}),
            "author.conversation_url",
        ),
        (lambda b: b.update(marks=[]), "marks"),
        (lambda b: b.update(marks=[{"kind": "read", "quote": "x"}] * 501), "marks"),
        (lambda b: b.update(colour="green"), "colour"),
        (lambda b: b.update(replace_overlay_id="nope"), "replace_overlay_id"),
        (lambda b: b["marks"].append({"kind": "highlight", "quote": "x"}), "marks[1].kind"),
        (lambda b: b["marks"].append({"kind": "read"}), "marks[1]"),
        (lambda b: b["marks"].append({"kind": "read", "quote": "x", "anchor": "page.1"}), "marks[1]"),
        (lambda b: b["marks"].append({"kind": "read", "quote": "x", "to_quote": "y"}), "marks[1].to_quote"),
        (lambda b: b["marks"].append({"kind": "read", "from_quote": "x"}), "marks[1].to_quote"),
        (lambda b: b["marks"].append({"kind": "read", "anchor": "page.1", "page": 2}), "marks[1].page"),
        (lambda b: b["marks"].append({"kind": "read", "quote": "x", "page": 0}), "marks[1].page"),
        (lambda b: b["marks"].append({"kind": "read", "quote": "x", "page": True}), "marks[1].page"),
        (lambda b: b["marks"].append({"kind": "read", "quote": "  "}), "marks[1].quote"),
        (lambda b: b["marks"].append({"kind": "read", "quote": "word " * 70}), "marks[1].quote"),
        (lambda b: b["marks"].append({"kind": "read", "anchor": "has space"}), "marks[1].anchor"),
        (lambda b: b["marks"].append({"kind": "note", "quote": "x"}), "marks[1].comment"),
        (
            lambda b: b["marks"].append({"kind": "read", "quote": "x", "comment": "x" * 2001}),
            "marks[1].comment",
        ),
        (lambda b: b["marks"].append({"kind": "read", "quote": "x", "text": "y"}), "marks[1].text"),
    ],
)
def test_requests_are_checked(client, auth_headers, guide, change, field):
    value = body({"kind": "read", "quote": "Knowledge distillation"})
    change(value)
    response = post(client, auth_headers, value)
    assert response.status_code == 422, response.text
    refusal = response.json()
    assert refusal["code"] == refusal["error_code"] == "invalid_reading_overlay" and refusal["field"] == field
    assert refusal["detail"]


def test_request_errors(client, auth_headers, settings, guide):
    absent = post(client, auth_headers, body({"kind": "read", "quote": "x"}, filename="Absent.pdf"))
    assert absent.status_code == 404 and absent.json()["code"] == absent.json()["error_code"] == "not_found"
    store = ObjectStore(settings.object_root)
    with client.app.state.database.session_factory() as session:
        text = store.put_bytes(session, b"not a pdf", "text/plain")
        session.add(
            Publication(
                filename="Text.pdf",
                document_id=OTHER_DOCUMENT,
                object_sha256=text.sha256,
                size_bytes=text.size_bytes,
                project="",
                metadata_json={},
            )
        )
        session.commit()
    assert (
        post(client, auth_headers, body({"kind": "read", "quote": "x"}, filename="Text.pdf")).json()["code"]
        == "not_a_pdf"
    )
    # The filename may leave out .pdf; the document id names it too.
    by_stem = post(client, auth_headers, body({"kind": "read", "quote": "Knowledge"}, filename=FILENAME[:-4]))
    assert by_stem.status_code == 201, by_stem.text
    by_id = body({"kind": "read", "quote": "Knowledge"})
    del by_id["filename"]
    by_id["document_id"] = DOCUMENT
    assert post(client, auth_headers, by_id).status_code == 201
    large = post(
        client,
        auth_headers,
        body(summary="z" * 4000)
        | {"marks": [{"kind": "read", "quote": "x" * 300, "comment": "y" * 2000}] * 500},
    )
    assert (
        large.status_code == 413 and large.json()["code"] == large.json()["error_code"] == "request_too_large"
    )
    # A body within 1 MiB whose placed record would not be (each mark's anchor adds its text and lines).
    heavy = post(
        client,
        auth_headers,
        body(
            *[
                {
                    "kind": "read",
                    "from_quote": "A teacher forward pass",
                    "to_quote": "lines on both.",
                    "comment": "y" * 1500,
                }
            ]
            * 500
        ),
    )
    assert heavy.status_code == 422 and heavy.json()["code"] == "overlay_too_large"
    assert client.post("/v1/reading-overlays", content=b"[", headers=auth_headers).status_code == 422
    assert post(client, {}, body({"kind": "read", "quote": "x"})).status_code == 401


def test_the_request_id_answers_the_same_record_for_24_hours(client, auth_headers, guide):
    value = body({"kind": "read", "quote": "Knowledge distillation"}, {"kind": "skip", "quote": "Zebra"})
    first = post(client, auth_headers, value)
    assert first.status_code == 201
    again = post(client, auth_headers, copy.deepcopy(value))
    assert again.status_code == 200 and again.json() == {**first.json(), "replayed": True}
    other = post(client, auth_headers, {**value, "title": "Another title"})
    assert (
        other.status_code == 409 and other.json()["code"] == other.json()["error_code"] == "request_id_reused"
    )
    with client.app.state.database.session_factory() as session:
        assert (
            session.scalar(
                sa.select(sa.func.count())
                .select_from(Operation)
                .where(Operation.entity_type == "reading_overlay")
            )
            == 1
        )
    service = client.app.state.reading_overlays
    service.now = lambda: datetime.now(UTC) + timedelta(hours=25)
    later = post(client, auth_headers, {**value, "title": "Another title"})
    assert (
        later.status_code == 201
        and later.json()["overlay"]["overlay_id"] != first.json()["overlay"]["overlay_id"]
    )


def test_replace_rewrites_the_overlay_as_its_next_revision(client, auth_headers, settings, guide):
    first = added(
        client,
        auth_headers,
        {"kind": "read", "quote": "Knowledge distillation"},
        {"kind": "skip", "quote": "Zebra"},
    )
    overlay_id = first["overlay"]["overlay_id"]
    other_author = {"agent": "codex", "label": "Another session"}
    replaced = post(
        client,
        auth_headers,
        body(
            {"kind": "skim", "quote": "Knowledge distillation"},
            {"kind": "skip", "quote": "Reverse KL has natural synergy"},
            title="Revised guide",
            summary="",
            author=other_author,
            replace_overlay_id=overlay_id,
        ),
    )
    assert replaced.status_code == 201, replaced.text
    record = replaced.json()["overlay"]
    assert (record["overlay_id"], record["revision"], record["title"], record["summary"]) == (
        overlay_id,
        2,
        "Revised guide",
        "",
    )
    assert [(mark["mark_id"], mark["kind"]) for mark in record["marks"]] == [("m1", "skim"), ("m2", "skip")]
    for field in ("author", "created_at", "created_origin_id"):
        assert record[field] == first["overlay"][field], field
    assert stored(client, overlay_id).payload == record
    with client.app.state.database.session_factory() as session:
        operation = session.scalars(
            sa.select(Operation)
            .where(Operation.entity_type == "reading_overlay")
            .order_by(Operation.server_sequence.desc())
        ).first()
        assert operation.provenance.startswith("reading-overlay-replace:") and operation.base_revision == 1

    # Placed on the PDF the Library has now: a rebuilt PDF changes the record's PDF, not its document.
    rebuilt = store_pdf(client, settings, FIXTURE.read_bytes() + b"\n% rebuilt\n")
    again = added(
        client,
        auth_headers,
        {"kind": "read", "quote": "Knowledge distillation"},
        replace_overlay_id=overlay_id,
    )
    assert again["overlay"]["document"] == {
        "document_id": DOCUMENT,
        "pdf_sha256": rebuilt,
        "filename": FILENAME,
    }
    assert again["overlay"]["revision"] == 3

    unknown = post(
        client,
        auth_headers,
        body({"kind": "read", "quote": "Knowledge"}, replace_overlay_id=str(uuid.uuid4())),
    )
    assert unknown.status_code == 404 and unknown.json()["code"] == "not_found"
    scan = make_pdf(settings.state_root / "Other.pdf", [{"lines": [(72, 700, "Other words.")]}])
    store_pdf(client, settings, scan.read_bytes(), filename="Other.pdf", document_id=OTHER_DOCUMENT)
    elsewhere = post(
        client,
        auth_headers,
        body({"kind": "read", "quote": "Other words"}, filename="Other.pdf", replace_overlay_id=overlay_id),
    )
    assert elsewhere.status_code == 422 and elsewhere.json()["code"] == "overlay_document_mismatch"
    assert client.delete(f"/v1/reading-overlays/{overlay_id}", headers=auth_headers).status_code == 200
    gone = post(
        client, auth_headers, body({"kind": "read", "quote": "Knowledge"}, replace_overlay_id=overlay_id)
    )
    assert gone.status_code == 410 and gone.json()["code"] == gone.json()["error_code"] == "overlay_deleted"


# ------------------------------------------------------------------ listing and removing


def test_listing_newest_first_with_snapshots_and_deletion(client, auth_headers, settings, guide):
    service = client.app.state.reading_overlays
    service.now = lambda: datetime(2026, 11, 19, 17, 0, tzinfo=UTC)
    older = added(
        client,
        auth_headers,
        {"kind": "read", "from_quote": "A teacher forward pass", "to_quote": "lines on both."},
    )
    service.now = lambda: datetime(2026, 11, 19, 18, 0, tzinfo=UTC)
    newer = added(
        client, auth_headers, {"kind": "skip", "quote": "Knowledge distillation", "comment": "Known."}
    )
    listing = client.get("/v1/reading-overlays", params={"filename": FILENAME}, headers=auth_headers)
    assert listing.status_code == 200, listing.text
    value = listing.json()
    assert (value["document_id"], value["filename"], value["pdf_sha256"]) == (DOCUMENT, FILENAME, guide)
    ids = [overlay["overlay_id"] for overlay in value["overlays"]]
    assert ids == [newer["overlay"]["overlay_id"], older["overlay"]["overlay_id"]]
    first = value["overlays"][0]
    assert first["snapshot"] == "current" and first["open_url"] == newer["open_url"]
    assert first["author"] == AUTHOR and first["revision"] == 1 and first["deleted"] is False
    assert first["marks"] == [
        {"mark_id": "m1", "kind": "skip", "comment": "Known.", "page": 1, "quote": "Knowledge distillation"}
    ]
    long_quote = value["overlays"][1]["marks"][0]["quote"]
    assert (
        len(long_quote) == 300 and long_quote.endswith("…") and value["overlays"][1]["marks"][0]["page"] == 2
    )

    store_pdf(client, settings, FIXTURE.read_bytes() + b"\n% rebuilt\n")
    by_id = client.get("/v1/reading-overlays", params={"document_id": DOCUMENT}, headers=auth_headers).json()
    assert {overlay["snapshot"] for overlay in by_id["overlays"]} == {"earlier"}

    removed = client.delete(f"/v1/reading-overlays/{older['overlay']['overlay_id']}", headers=auth_headers)
    assert removed.status_code == 200, removed.text
    tombstone = removed.json()
    assert tombstone["already_deleted"] is False
    assert (tombstone["overlay"]["deleted"], tombstone["overlay"]["revision"]) == (True, 2)
    assert tombstone["overlay"]["deleted_at"] == tombstone["overlay"]["updated_at"]
    assert tombstone["overlay"]["marks"] == older["overlay"]["marks"]
    again = client.delete(
        f"/v1/reading-overlays/{older['overlay']['overlay_id']}", headers=auth_headers
    ).json()
    assert again["already_deleted"] is True and again["overlay"]["revision"] == 2
    assert client.delete(f"/v1/reading-overlays/{uuid.uuid4()}", headers=auth_headers).status_code == 404
    assert client.delete("/v1/reading-overlays/nope", headers=auth_headers).json()["code"] == "not_found"
    shown = client.get("/v1/reading-overlays", params={"filename": FILENAME}, headers=auth_headers).json()
    assert [overlay["overlay_id"] for overlay in shown["overlays"]] == [newer["overlay"]["overlay_id"]]
    everything = client.get(
        "/v1/reading-overlays", params={"filename": FILENAME, "include_deleted": "true"}, headers=auth_headers
    ).json()
    assert [overlay["deleted"] for overlay in everything["overlays"]] == [False, True]

    assert (
        client.get("/v1/reading-overlays", headers=auth_headers).json()["code"] == "invalid_reading_overlay"
    )
    assert (
        client.get(
            "/v1/reading-overlays", params={"filename": "Absent.pdf"}, headers=auth_headers
        ).status_code
        == 404
    )
    unknown = client.get("/v1/reading-overlays", params={"document_id": OTHER_DOCUMENT}, headers=auth_headers)
    assert unknown.status_code == 404 and unknown.json()["code"] == "not_found"
    # A document no longer in the Library still lists its overlays by its id.
    with client.app.state.database.session_factory() as session:
        session.delete(session.get(Publication, FILENAME))
        session.commit()
    orphaned = client.get(
        "/v1/reading-overlays", params={"document_id": DOCUMENT}, headers=auth_headers
    ).json()
    assert orphaned["filename"] is None and len(orphaned["overlays"]) == 1


# ------------------------------------------------------------------ sync, merge, retention


def client_write(client, headers, record: dict, sequence: int, **fields):
    payload = {**copy.deepcopy(record), **fields}
    return client.post(
        "/v1/operations",
        headers=headers,
        json={
            "operations": [
                {
                    "operation_id": str(uuid.uuid4()),
                    "device_sequence": sequence,
                    "entity_type": "reading_overlay",
                    "entity_id": payload["overlay_id"],
                    "collection": "reading-overlays",
                    "base_revision": None,
                    "client_timestamp": payload["updated_at"],
                    "payload": payload,
                }
            ]
        },
    )


def test_changes_projections_and_document_sync_deliver_overlays(
    client, auth_headers, settings, guide, tmp_path
):
    live = added(client, auth_headers, {"kind": "read", "quote": "Knowledge distillation"})["overlay"]
    removed = added(client, auth_headers, {"kind": "skip", "quote": "Reverse KL"})["overlay"]
    other_pdf = make_pdf(tmp_path / "Other.pdf", [{"lines": [(72, 700, "Other words.")]}])
    store_pdf(client, settings, other_pdf.read_bytes(), filename="Other.pdf", document_id=OTHER_DOCUMENT)
    elsewhere = added(client, auth_headers, {"kind": "read", "quote": "Other words"}, filename="Other.pdf")[
        "overlay"
    ]
    client.delete(f"/v1/reading-overlays/{removed['overlay_id']}", headers=auth_headers)

    changes = [
        change
        for change in client.get("/v1/changes?after=0", headers=auth_headers).json()["changes"]
        if change["entity_type"] == "reading_overlay"
    ]
    assert [(c["entity_id"], c["payload"]["revision"], c["payload"]["deleted"]) for c in changes] == [
        (live["overlay_id"], 1, False),
        (removed["overlay_id"], 1, False),
        (elsewhere["overlay_id"], 1, False),
        (removed["overlay_id"], 2, True),
    ]
    assert {(c["collection"], c["device_id"], c["outcome"]) for c in changes} == {
        ("reading-overlays", "thoughts-reading-overlays", "applied")
    }
    assert changes[0]["payload"] == live
    assert changes[-1]["provenance"] == "reading-overlay-delete"
    assert [c["device_sequence"] for c in changes] == [1, 2, 3, 4]

    projections = [
        row
        for row in client.get("/v1/projections", headers=auth_headers).json()["projections"]
        if row["entity_type"] == "reading_overlay"
    ]
    assert sorted(row["entity_id"] for row in projections) == sorted(
        [live["overlay_id"], elsewhere["overlay_id"]]
    )

    snapshot = client.get(f"/v1/document-sync?target={FILENAME}", headers=auth_headers)
    assert snapshot.status_code == 200, snapshot.text
    rows = [row for row in snapshot.json()["projections"] if row["entity_type"] == "reading_overlay"]
    assert [(row["entity_id"], row["collection"], row["deleted"]) for row in rows] == [
        (live["overlay_id"], "reading-overlays", False)
    ]
    assert rows[0]["payload"] == live


def test_user_revisions_merge_as_document_feedback(client, auth_headers, guide):
    overlay = added(
        client,
        auth_headers,
        {"kind": "read", "quote": "Knowledge distillation"},
        {"kind": "skip", "quote": "Reverse KL"},
        {"kind": "skim", "quote": "Costs and trade-offs"},
    )["overlay"]
    overlay_id = overlay["overlay_id"]
    # Delete a mark: revision + 1 without it; the author and creation facts stay those of the first write.
    without = client_write(
        client,
        auth_headers,
        overlay,
        1,
        revision=2,
        updated_at="2026-11-19T19:00:00.000Z",
        origin_id="mac-reader",
        marks=overlay["marks"][:1] + overlay["marks"][2:],
        author={"agent": "codex"},
        created_at="2026-11-19T19:00:00.000Z",
        created_origin_id="mac-reader",
        client_extension={"kept": True},
    )
    assert without.status_code == 200, without.text
    assert without.json()["results"][0]["outcome"] == "applied"
    record = stored(client, overlay_id).payload
    assert [mark["mark_id"] for mark in record["marks"]] == ["m1", "m3"]
    assert (record["author"], record["created_at"], record["created_origin_id"]) == (
        overlay["author"],
        overlay["created_at"],
        overlay["created_origin_id"],
    )
    assert record["origin_id"] == "mac-reader" and record["client_extension"] == {"kept": True}
    # A stale revision is superseded.
    stale = client_write(client, auth_headers, overlay, 2, revision=1, updated_at="2026-11-19T20:00:00.000Z")
    assert stale.json()["results"][0]["outcome"] == "superseded"
    # Delete is sticky against an equal-revision edit in both arrival orders.
    current = stored(client, overlay_id).payload
    edit = {"revision": 3, "updated_at": "2026-11-19T21:00:00.000Z", "marks": current["marks"][:1]}
    tombstone = {"revision": 3, "updated_at": "2026-11-19T20:30:00.000Z", "deleted": True}
    assert (
        client_write(client, auth_headers, current, 3, **tombstone).json()["results"][0]["outcome"]
        == "applied"
    )
    assert (
        client_write(client, auth_headers, current, 4, **edit).json()["results"][0]["outcome"] == "superseded"
    )
    entity = stored(client, overlay_id)
    assert entity.deleted and entity.revision == 3 and "deleted_at" not in entity.payload
    other = added(client, auth_headers, {"kind": "read", "quote": "Knowledge distillation"})["overlay"]
    assert client_write(client, auth_headers, other, 5, **edit).json()["results"][0]["outcome"] == "applied"
    assert (
        client_write(client, auth_headers, other, 6, **tombstone).json()["results"][0]["outcome"] == "applied"
    )
    assert stored(client, other["overlay_id"]).deleted
    # The last mark deleted is the overlay deleted, with or without its marks; Undo is revision + 1.
    undo = client_write(client, auth_headers, other, 7, revision=4, updated_at="2026-11-19T22:00:00.000Z")
    assert (
        undo.json()["results"][0]["outcome"] == "applied" and not stored(client, other["overlay_id"]).deleted
    )
    emptied = client_write(
        client,
        auth_headers,
        other,
        8,
        revision=5,
        updated_at="2026-11-19T22:01:00.000Z",
        marks=[],
        deleted=True,
        deleted_at="2026-11-19T22:01:00.000Z",
    )
    assert (
        emptied.json()["results"][0]["outcome"] == "applied" and stored(client, other["overlay_id"]).deleted
    )
    # An overlay stays on its document.
    moved = copy.deepcopy(other)
    moved["document"]["document_id"] = OTHER_DOCUMENT
    for mark in moved["marks"]:
        mark["anchor"]["pdf"]["document_id"] = OTHER_DOCUMENT
    refused = client_write(client, auth_headers, moved, 9, revision=6, updated_at="2026-11-19T23:00:00.000Z")
    assert refused.status_code == 409, refused.text


def test_invalid_records_are_refused_for_the_whole_batch(client, auth_headers, guide):
    overlay = added(
        client,
        auth_headers,
        {"kind": "read", "quote": "Knowledge distillation"},
        {"kind": "note", "quote": "Reverse KL", "comment": "See the cards."},
    )["overlay"]

    def changed(change):
        record = copy.deepcopy(overlay)
        change(record)
        return record

    invalid = [
        changed(lambda r: r.update(marks=[])),
        changed(lambda r: r.update(marks=[r["marks"][0]] * 2)),
        changed(lambda r: r["marks"][0]["anchor"]["pdf"].update(pdf_sha256="c" * 64)),
        changed(lambda r: r["marks"][0]["anchor"]["pdf"].update(regions=[])),
        changed(
            lambda r: r["marks"][0]["anchor"]["pdf"].update(regions=[{"page": 1, "rect": [0, 0, 1, 1]}] * 401)
        ),
        changed(lambda r: r["marks"][0]["anchor"]["pdf"].update(regions=[{"page": 0, "rect": [0, 0, 1, 1]}])),
        changed(lambda r: r["marks"][0]["anchor"]["quote"].update(exact="x" * 20001)),
        changed(lambda r: r["marks"][0].update(kind="highlight")),
        changed(lambda r: r["marks"][0].update(mark_id="m 1")),
        changed(lambda r: r["marks"][0].update(comment="x" * 2001)),
        changed(lambda r: r["marks"][1].update(comment=" ")),
        changed(lambda r: r.update(title="")),
        changed(lambda r: r.update(title="a\nb")),
        changed(lambda r: r.update(summary="x" * 4001)),
        changed(lambda r: r.update(deleted_at="2026-11-19T19:00:00.000Z")),
        changed(lambda r: r.update(deleted=True, deleted_at="yesterday")),
        changed(lambda r: r.update(updated_at="2026-11-19T19:00:00")),
        changed(lambda r: r["author"].update(agent="Claude")),
        changed(lambda r: r["author"].update(conversation_url="https://example.com/x")),
        changed(lambda r: r["document"].update(document_id="manual.pdf")),
        changed(lambda r: r.update(schema_version=2)),
        changed(lambda r: r.pop("author")),
    ]
    for sequence, record in enumerate(invalid, 1):
        response = client_write(client, auth_headers, record, sequence, revision=2)
        assert response.status_code == 422, (sequence, response.text)
    assert client_write(client, auth_headers, overlay, 1, revision=0).status_code == 422
    mismatched = client.post(
        "/v1/operations",
        headers=auth_headers,
        json={
            "operations": [
                {
                    "operation_id": str(uuid.uuid4()),
                    "device_sequence": 1,
                    "entity_type": "reading_overlay",
                    "entity_id": str(uuid.uuid4()),
                    "collection": "reading-overlays",
                    "base_revision": None,
                    "client_timestamp": overlay["updated_at"],
                    "payload": {**overlay, "revision": 2},
                }
            ]
        },
    )
    assert mismatched.status_code == 422
    # A record written exactly as the spec shows it (no deleted_at, any extra fields) is accepted.
    assert (
        client_write(
            client, auth_headers, overlay, 1, revision=2, deleted=True, updated_at="2026-11-19T19:00:00.000Z"
        ).status_code
        == 200
    )


def test_pdf_retention_keeps_the_pdf_the_marks_are_on(client, settings, auth_headers, guide, monkeypatch):
    kept = added(client, auth_headers, {"kind": "read", "quote": "Knowledge distillation"})["overlay"]
    earlier = store_pdf(client, settings, FIXTURE.read_bytes() + b"\n% second\n")
    deleted = added(client, auth_headers, {"kind": "read", "quote": "Knowledge distillation"})["overlay"]
    client.delete(f"/v1/reading-overlays/{deleted['overlay_id']}", headers=auth_headers)
    store_pdf(client, settings, FIXTURE.read_bytes() + b"\n% third\n")
    store = ObjectStore(settings.object_root)
    database = Database(settings.database_url)
    with database.session_factory() as session:
        unreferenced = store.put_bytes(session, b"%PDF-1.7 nobody", "application/pdf").sha256
        session.commit()
        assert {kept["document"]["pdf_sha256"], earlier} <= pdf_retention._feedback_pdf_ids(session)
        assert unreferenced not in pdf_retention._feedback_pdf_ids(session)
        monkeypatch.setattr(
            pdf_retention, "_generated_pdf_ids", lambda _session: {guide, earlier, unreferenced}
        )
        result = pdf_retention.retire_superseded_pdfs(
            session,
            store,
            settings.object_root.parent,
            commit=True,
            now=datetime.now(UTC) + timedelta(days=30),
        )
        assert result["removed_count"] == 1
    assert (
        store.path(guide).is_file()
        and store.path(earlier).is_file()
        and not store.path(unreferenced).exists()
    )


def test_overlays_are_not_in_the_build_review_snapshot():
    from thoughts_server.builds import REVIEW_SNAPSHOT_ENTITY_TYPES

    assert "reading_overlay" not in REVIEW_SNAPSHOT_ENTITY_TYPES


def test_migration_0037_creates_and_drops_the_request_table(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'migrated.db'}"
    monkeypatch.setenv("THOUGHTS_DATABASE_URL", url)
    engine = sa.create_engine(url)
    try:
        Base.metadata.create_all(
            engine,
            tables=[
                table for table in Base.metadata.sorted_tables if table.name != "reading_overlay_requests"
            ],
        )
        config = alembic_config(url)
        command.stamp(config, "0036_app_sign_in")
        command.upgrade(config, "0037_reading_overlay_requests")
        inspector = sa.inspect(engine)
        assert {column["name"] for column in inspector.get_columns("reading_overlay_requests")} == set(
            Base.metadata.tables["reading_overlay_requests"].columns.keys()
        )
        assert {index["name"] for index in inspector.get_indexes("reading_overlay_requests")} == {
            index.name for index in Base.metadata.tables["reading_overlay_requests"].indexes
        }
        command.downgrade(config, "0036_app_sign_in")
        assert "reading_overlay_requests" not in sa.inspect(engine).get_table_names()
        # A server that auto-created its schema already has the table.
        Base.metadata.create_all(engine)
        command.upgrade(config, "0037_reading_overlay_requests")
        with engine.connect() as connection:
            assert (
                connection.scalar(sa.text("select version_num from alembic_version"))
                == "0037_reading_overlay_requests"
            )
    finally:
        engine.dispose()


def test_a_real_quote_text_matches_pdf_locate(client, auth_headers, guide):
    """The mark's quote is found as POST /v1/pdf-locate finds it (the same search, the same text cache)."""
    located = client.post(
        "/v1/pdf-locate",
        json={"filename": FILENAME, "quote": "a pipelined assembly line"},
        headers=auth_headers,
    ).json()
    mark = added(client, auth_headers, {"kind": "read", "quote": "a pipelined assembly line"})["overlay"][
        "marks"
    ][0]
    region = mark["anchor"]["pdf"]["regions"][0]
    assert region["page"] == located["page"] + 1
    x0, y0, x1, y1 = located["rect"]
    assert region["rect"][0] == pytest.approx(x0 / 396, abs=1e-3) and region["rect"][2] == pytest.approx(
        x1 / 396, abs=1e-3
    )
    assert region["rect"][1] == pytest.approx(1 - y1 / 504, abs=1e-3) and region["rect"][3] == pytest.approx(
        1 - y0 / 504, abs=1e-3
    )
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == located["pdf_sha256"]


# ------------------------------------------------------------------ mark notes (reading_overlay_mark_notes_v1)

MARK_NOTE = "4f1c2d3e-5a6b-4c7d-8e9f-0a1b2c3d4e5f"


def test_a_mark_may_carry_its_note(client, auth_headers, guide):
    assert "reading_overlay_mark_notes_v1" in client.get("/v1/health").json()["capabilities"]
    answer = added(
        client,
        auth_headers,
        {"kind": "read", "quote": "Knowledge distillation", "comment": "The setup.", "note_id": MARK_NOTE},
        {"kind": "skip", "from_quote": "A teacher forward pass", "to_quote": "lines on both.", "comment": "Known."},
    )
    marks = answer["overlay"]["marks"]
    assert [mark.get("note_id") for mark in marks] == [MARK_NOTE, None]
    assert stored(client, answer["overlay"]["overlay_id"]).payload["marks"][0]["note_id"] == MARK_NOTE
    listing = client.get("/v1/reading-overlays", params={"filename": FILENAME}, headers=auth_headers).json()
    listed = listing["overlays"][0]["marks"]
    assert [mark.get("note_id") for mark in listed] == [MARK_NOTE, None]


@pytest.mark.parametrize("note_id", [MARK_NOTE.upper(), "m1", 7, ""])
def test_a_mark_note_id_is_a_lowercase_uuid(client, auth_headers, guide, note_id):
    response = post(client, auth_headers, body({"kind": "read", "quote": "Knowledge distillation", "note_id": note_id}))
    assert response.status_code == 422, response.text
    assert "note_id" in response.text

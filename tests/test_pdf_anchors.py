# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""GET /v1/pdf-anchors: the anchors a \\PdfLink can name in one PDF, grouped, with pages and labels."""

from __future__ import annotations

import hashlib

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Text
from test_pdf_named_destinations import make_paper

from thoughts_server import pdf_anchors
from thoughts_server.models import Publication
from thoughts_server.object_store import ObjectStore


@pytest.fixture
def paper(tmp_path):
    return make_paper(tmp_path / "third_party/paper.pdf")


def test_listing_groups_anchors_with_pages_and_labels(paper):
    value = pdf_anchors.listing(PdfReader(str(paper)))
    anchors = value["anchors"]

    def names(group):
        return [entry["name"] for entry in anchors[group]]

    def labels(group):
        return {entry["name"]: entry["label"] for entry in anchors[group]}
    assert value["page_count"] == 3
    assert value["pages"] == {"count": 3, "names": "page.1 to page.3"}
    assert names("equations") == ["equation.1", "equation.3"]
    assert labels("equations") == {"equation.1": "(1) x = y + z", "equation.3": "(3) a = b"}
    assert anchors["equations"][0]["page"] == 1
    assert labels("figures") == {
        "figure.caption.2": "Figure 2: A labelled thing that shows how the method works."}
    assert names("sections") == ["section.1", "subsection.2.1", "section*.3"]
    assert labels("sections") == {"section.1": "1 Introduction", "subsection.2.1": "2.1 Methods",
                                  "section*.3": "Acknowledgments"}
    assert labels("appendices") == {"appendix.A": "A Proofs"}
    assert names("citations") == ["cite.doe:2020", "cite.roe2021"]
    assert labels("citations")["cite.doe:2020"].startswith("Doe, J. A study of everything. 2020.")
    # theorem.1 is the doc-anchor's; page.2 is the file's second page, not a listed destination.
    assert names("other") == ["Doc-Start", "far.away"]
    assert {entry["name"]: entry.get("replaces_destination", False) for entry in anchors["doc_anchors"]} == {
        "result": False, "theorem.1": True}
    assert [entry["page"] for entry in anchors["doc_anchors"]] == [2, 3]
    assert value["unlinkable_destinations"] == ["has space"]
    assert value["labels_complete"] is True


def test_listing_marks_doc_anchors_a_link_cannot_use(paper):
    writer = PdfWriter(clone_from=paper)
    writer.add_annotation(0, Text(rect=(100, 100, 120, 120), text="doc-anchor:result"))
    writer.add_annotation(0, Text(rect=(100, 150, 120, 170), text="doc-anchor:not one"))
    writer.write(paper)
    listed = pdf_anchors.listing(PdfReader(str(paper)))["anchors"]["doc_anchors"]
    doc_anchors = {entry["name"]: entry for entry in listed}
    assert "2 doc-anchor: annotations" in doc_anchors["result"]["problem"]
    assert "cannot be an anchor" in doc_anchors["not one"]["problem"]
    assert "problem" not in doc_anchors["theorem.1"]


def test_listing_is_cached_by_pdf_hash(paper, tmp_path, monkeypatch):
    digest = hashlib.sha256(paper.read_bytes()).hexdigest()
    first = pdf_anchors.cached_listing(paper, digest, tmp_path / "cache")
    assert first["pdf_sha256"] == digest
    assert (tmp_path / "cache" / f"{digest}.json").is_file()
    monkeypatch.setattr(pdf_anchors, "listing", lambda *_args, **_kwargs: pytest.fail("listed again"))
    assert pdf_anchors.cached_listing(paper, digest, tmp_path / "cache") == first
    without = pdf_anchors.answer(first, citations=False)
    assert "citations" not in without["anchors"] and without["citation_count"] == 2
    assert len(pdf_anchors.answer(first, citations=True)["anchors"]["citations"]) == 2


def test_labels_stop_at_the_time_limit(paper):
    value = pdf_anchors.listing(PdfReader(str(paper)), label_seconds=-1)
    assert value["labels_complete"] is False
    assert value["anchors"]["equations"][0] == {"name": "equation.1", "page": 1, "label": ""}


def test_endpoint_lists_a_library_pdfs_anchors(client, auth_headers, settings, tmp_path):
    from thoughts_server import api
    assert pdf_anchors.CAPABILITY in api.SERVER_CAPABILITIES
    assert pdf_anchors.CAPABILITY in client.get("/v1/ready").json()["capabilities"]
    data = make_paper(tmp_path / "upload/paper.pdf").read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    store = ObjectStore(settings.object_root)
    with client.app.state.database.session_factory() as session:
        record = store.put_bytes(session, data, "application/pdf")
        text = store.put_bytes(session, b"not a pdf", "text/plain")
        session.add(Publication(filename="Paper_0123456789ab.pdf", document_id="doc-paper",
                                object_sha256=record.sha256, size_bytes=record.size_bytes, project="",
                                metadata_json={}))
        session.commit()
        text_sha256 = text.sha256

    by_hash = client.get(f"/v1/pdf-anchors?pdf_sha256={digest}", headers=auth_headers)
    assert by_hash.status_code == 200
    body = by_hash.json()
    assert body["pdf_sha256"] == digest and body["page_count"] == 3
    assert [entry["name"] for entry in body["anchors"]["equations"]] == ["equation.1", "equation.3"]
    assert "citations" not in body["anchors"] and body["citation_count"] == 2
    for query in ("filename=Paper_0123456789ab.pdf", "filename=Paper_0123456789ab", "document_id=doc-paper"):
        named = client.get(f"/v1/pdf-anchors?{query}&citations=true", headers=auth_headers).json()
        assert (named["filename"], named["document_id"], named["pdf_sha256"]) == (
            "Paper_0123456789ab.pdf", "doc-paper", digest)
        assert len(named["anchors"]["citations"]) == 2

    def refused(query):
        response = client.get(f"/v1/pdf-anchors?{query}", headers=auth_headers)
        return response.status_code, response.json()["error_code"]
    assert refused("filename=absent.pdf") == (404, "pdf_not_found")
    assert refused("pdf_sha256=" + "0" * 64) == (404, "pdf_not_found")
    assert refused(f"pdf_sha256={text_sha256}") == (422, "not_a_pdf")
    assert refused("pdf_sha256=xyz") == (422, "invalid_pdf_anchor_request")
    assert refused("") == (422, "invalid_pdf_anchor_request")
    assert refused(f"pdf_sha256={digest}&filename=x.pdf") == (422, "invalid_pdf_anchor_request")
    assert client.get(f"/v1/pdf-anchors?pdf_sha256={digest}").status_code == 401

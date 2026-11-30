# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""POST /v1/pdf-locate: a place in a Library PDF by a quote of its text or by an anchor.

protocol/agent-notes.md, "Links to a place in a PDF". The PDFs are made here with pypdf and
Helvetica text, so the glyph boxes are known: Helvetica's metrics, 10 pt unless a line says
otherwise, from the descender (-0.207 em) to 1 em above it.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject, RectangleObject
from test_pdf_named_destinations import make_paper

from thoughts_server import pdf_locate
from thoughts_server.models import Publication
from thoughts_server.object_store import ObjectStore

DESCENT = 2.07  # of Helvetica at 10 pt


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(path: Path, pages: list[dict]) -> Path:
    """Pages of {"size": (w, h), "lines": [(x, y, text) or (x, y, text, size)], "cropbox"?, "rotate"?}."""
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
        NameObject("/Encoding"): NameObject("/WinAnsiEncoding")}))
    for spec in pages:
        width, height = spec.get("size", (612, 792))
        page = writer.add_blank_page(width=width, height=height)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data("".join(
            f"BT /F1 {line[3] if len(line) > 3 else 10} Tf {line[0]} {line[1]} Td ({_escape(line[2])}) Tj"
            " ET\n" for line in spec["lines"]).encode("cp1252"))  # WinAnsiEncoding
        page[NameObject("/Contents")] = writer._add_object(stream)
        if "cropbox" in spec:
            page.cropbox = RectangleObject(spec["cropbox"])
        if "rotate" in spec:
            page[NameObject("/Rotate")] = NumberObject(spec["rotate"])
    path.parent.mkdir(parents=True, exist_ok=True)
    writer.write(path)
    return path


def locate(path: Path, cache: Path, **request) -> dict:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    parsed = pdf_locate.parse_request({"filename": path.name, **request})
    return pdf_locate.locate(path, digest, cache, parsed, where=path.name)


def not_found(path: Path, cache: Path, **request) -> pdf_locate.LocateError:
    with pytest.raises(pdf_locate.LocateError) as raised:
        locate(path, cache, **request)
    assert raised.value.status == 404 and raised.value.code == "not_found"
    return raised.value


ARTICLE_LINES = [
    (72, 14300, "A Long Article Saved As One Page"),
    (72, 14280, "By someone, with others."),
    (72, 9000, "The method is compared with two others in the table below."),
    (72, 8980, "Method Sampling Reward signal"),
    (72, 8960, "Supervised finetuning off-policy dense"),
    (72, 8940, "Reinforcement learning on-policy sparse"),
    (72, 3000, "A paragraph near the end that talks about distil-"),
    (72, 2986, "lation of a teacher into a student, which is on-"),
    (72, 2972, "policy when the student samples its own tokens."),
    (72, 400, "The end."),
]


@pytest.fixture
def article(tmp_path) -> Path:
    """A web article saved as one tall page (612 x 14400 pt), as a browser prints one."""
    return make_pdf(tmp_path / "Long_Article_0123456789ab.pdf",
                    [{"size": (612, 14400), "lines": ARTICLE_LINES}])


def test_a_quote_on_a_tall_page_is_found_where_it_is(article, tmp_path):
    found = locate(article, tmp_path / "cache", quote="Method Sampling Reward")
    assert found["page"] == 0 and found["page_count"] == 1
    x0, y0, x1, y1 = found["rect"]
    assert x0 == pytest.approx(72) and y0 == pytest.approx(8980 - DESCENT, abs=0.5)
    assert y1 == pytest.approx(y0 + 10, abs=0.5) and 72 + 100 < x1 < 72 + 180
    assert (found["x"], found["y"]) == (x0, y1)
    assert found["text"] == "Method Sampling Reward"


def test_a_quote_over_several_lines_covers_them_all(article, tmp_path):
    quote = "Method Sampling Reward signal\n Supervised finetuning  off-policy dense Reinforcement"
    found = locate(article, tmp_path / "cache", quote=quote)
    x0, y0, x1, y1 = found["rect"]
    assert y1 == pytest.approx(8980 - DESCENT + 10, abs=0.5)  # the first line's top
    assert y0 == pytest.approx(8940 - DESCENT, abs=0.5)  # the third line's bottom
    assert x0 == pytest.approx(72) and x1 > 72 + 150  # the widest line
    assert found["text"] == " ".join(quote.split())


def test_whitespace_and_hyphens_at_line_ends_do_not_matter(article, tmp_path):
    cache = tmp_path / "cache"
    joined = locate(article, cache, quote="talks about distillation of a teacher")
    assert joined["rect"][3] == pytest.approx(3000 - DESCENT + 10, abs=0.5)
    assert joined["rect"][1] == pytest.approx(2986 - DESCENT, abs=0.5)
    # A compound split at the line's end matches with its hyphen, and without it.
    compound = locate(article, cache, quote="which is on-policy when")
    assert compound["rect"][1] == pytest.approx(2972 - DESCENT, abs=0.5)
    assert locate(article, cache, quote="which is onpolicy when")["page"] == 0
    assert locate(article, cache, quote="Supervisedfinetuning off-policydense")["page"] == 0
    # A hyphen inside a line is part of the text.
    not_found(article, cache, quote="off policy dense")


def test_case_is_kept_and_typographic_marks_match_plain_ones(tmp_path):
    curly = ("Method AIME\N{RIGHT SINGLE QUOTATION MARK}24 \N{EN DASH} "
             "\N{LEFT DOUBLE QUOTATION MARK}quoted\N{RIGHT DOUBLE QUOTATION MARK}")
    pdf = make_pdf(tmp_path / "Marks.pdf", [{"lines": [(72, 700, curly)]}])
    cache = tmp_path / "cache"
    assert locate(pdf, cache, quote="AIME'24 - \"quoted\"")["page"] == 0
    assert locate(pdf, cache, quote=curly)["page"] == 0
    not_found(pdf, cache, quote="method aime")
    # Ligatures are their letters; invisible marks are left out; an unreadable glyph matches nothing.
    assert pdf_locate.plain("\N{LATIN SMALL LIGATURE FI}ne \N{NO-BREAK SPACE} de\N{ZERO WIDTH SPACE}fine "
                            "(cid:12)") == "finedefine\N{REPLACEMENT CHARACTER}"


def test_not_found_names_the_closest_text(article, tmp_path):
    error = not_found(article, tmp_path / "cache", quote="Method Sampling Reword signal")
    closest = error.extra["closest"]
    assert closest["page"] == 0 and closest["matched_characters"] == len("MethodSamplingRew")
    assert closest["quote_characters"] == len("MethodSamplingRewordsignal")
    assert closest["text"].startswith("Method Sampling Reward signal")
    assert "Closest text: \"Method Sampling Reward signal" in error.detail
    assert "page 1 of 1 searched" in error.detail
    nothing = not_found(article, tmp_path / "cache", quote="Zebra crossing")
    assert "closest" not in nothing.extra and "No text there begins like the quote" in nothing.detail


def test_the_search_starts_at_the_page_and_runs_on_onto_the_next(tmp_path):
    pdf = make_pdf(tmp_path / "Pages.pdf", [
        {"lines": [(72, 700, "The same words."), (72, 60, "A sentence that goes")]},
        {"lines": [(72, 740, "on onto the next page."), (72, 600, "Nothing here.")]},
        {"lines": [(72, 500, "The same words.")]},
    ])
    cache = tmp_path / "cache"
    assert locate(pdf, cache, quote="The same words")["page"] == 0
    assert locate(pdf, cache, quote="The same words", page=2)["page"] == 2
    across = locate(pdf, cache, quote="A sentence that goes on onto the next")
    # The rect is the match's part on its first page.
    assert across["page"] == 0 and across["rect"][3] == pytest.approx(60 - DESCENT + 10, abs=0.5)
    not_found(pdf, cache, quote="A sentence", page=2)


def test_a_page_whose_stream_order_differs_is_read_line_by_line(tmp_path):
    # The second half of the line comes first in the content stream.
    lines = [(300, 700, "second half"), (72, 700, "The first half and the")]
    pdf = make_pdf(tmp_path / "Order.pdf", [{"lines": lines}])
    found = locate(pdf, tmp_path / "cache", quote="first half and the second half")
    # "first" starts after "The " (Helvetica: T 611, h 556, e 556, space 278 thousandths of 10 pt).
    assert found["rect"][0] == pytest.approx(72 + 20.01, abs=0.1) and found["rect"][2] > 300 + 40


def test_coordinates_are_from_the_crop_box_in_the_pages_own_space(tmp_path):
    pdf = make_pdf(tmp_path / "Boxes.pdf", [
        {"lines": [(172, 700, "Cropped words")], "cropbox": (100, 50, 512, 742)},
        {"lines": [(100, 400, "Turned words")], "rotate": 90},
    ])
    cache = tmp_path / "cache"
    cropped = locate(pdf, cache, quote="Cropped words")
    assert cropped["rect"][0] == pytest.approx(72)
    assert cropped["rect"][1] == pytest.approx(650 - DESCENT, abs=0.5)
    turned = locate(pdf, cache, quote="Turned words")
    x0, y0, x1, y1 = turned["rect"]
    assert x0 == pytest.approx(100) and y0 == pytest.approx(400 - DESCENT, abs=0.5) and x1 > 150
    # Shown turned a quarter clockwise, the text runs down from its start, its ascenders to the right:
    # the top left as shown is the box's left and its bottom.
    assert (turned["x"], turned["y"]) == pytest.approx((x0, y0))


def test_anchors_and_pages_answer_their_place(tmp_path):
    paper = make_paper(tmp_path / "paper.pdf")
    cache = tmp_path / "cache"
    assert locate(paper, cache, anchor="equation.1") == {
        "page": 0, "x": 170.0, "y": 652.0, "rect": None, "page_count": 3}
    # The third page's crop box is (20, 30, 592, 770).
    assert locate(paper, cache, anchor="page.3") == {
        "page": 2, "x": 0.0, "y": 740.0, "rect": None, "page_count": 3}
    assert locate(paper, cache, page=2) == {"page": 1, "x": 0.0, "y": 792.0, "rect": None, "page_count": 3}
    # A quote after an anchor is searched from the anchor's page.
    assert locate(paper, cache, anchor="appendix.A", quote="A study")["page"] == 2
    assert "was not found" in not_found(paper, cache, anchor="equation.9").detail
    assert "past the end" in not_found(paper, cache, page=4).detail


def test_pages_are_read_once_per_pdf_version(article, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    first = locate(article, cache, quote="The end.")
    digest = hashlib.sha256(article.read_bytes()).hexdigest()
    assert (cache / digest / "0.json.gz").is_file()
    monkeypatch.setattr(pdf_locate, "_read_page", lambda *_args: pytest.fail("read again"))
    monkeypatch.setattr("pypdf.PdfReader", lambda *_args: pytest.fail("opened again"))
    assert locate(article, cache, quote="The end.") == first


def test_a_long_search_stops_reading_new_pages(tmp_path):
    pdf = make_pdf(tmp_path / "Book.pdf", [{"lines": [(72, 700, f"Page {n} words.")]} for n in range(1, 6)])
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    request = pdf_locate.parse_request({"filename": pdf.name, "quote": "Page 5 words"})
    with pytest.raises(pdf_locate.LocateError) as raised:
        pdf_locate.locate(pdf, digest, tmp_path / "cache", request, where=pdf.name, search_seconds=-1)
    # Past the time limit a request still reads one new page.
    assert "(page 1 of 5 searched" in raised.value.detail
    assert "asking again searches further" in raised.value.detail
    # The pages read are kept, so the next request goes further.
    with pytest.raises(pdf_locate.LocateError) as again:
        pdf_locate.locate(pdf, digest, tmp_path / "cache", request, where=pdf.name, search_seconds=-1)
    assert "pages 1–2 of 5 searched" in again.value.detail
    assert pdf_locate.locate(pdf, digest, tmp_path / "cache", request, where=pdf.name)["page"] == 4


@pytest.mark.parametrize("request_body, problem", [
    ([], "JSON object"),
    ({"quote": "x"}, "exactly one of filename and document_id"),
    ({"filename": "a.pdf", "document_id": "d", "quote": "x"}, "exactly one"),
    ({"filename": "a.pdf"}, "Give quote, anchor or page"),
    ({"filename": "a.pdf", "quote": "  \n "}, "no text"),
    ({"filename": "a.pdf", "quote": "word " * 70}, "at most 300"),
    ({"filename": "a.pdf", "quote": 3}, "quote must be a string"),
    ({"filename": "a.pdf", "page": 0}, "page must be"),
    ({"filename": "a.pdf", "page": True}, "page must be"),
    ({"filename": "a.pdf", "anchor": "has space"}, "anchor must be"),
])
def test_requests_are_checked(request_body, problem):
    with pytest.raises(pdf_locate.LocateError) as raised:
        pdf_locate.parse_request(request_body)
    assert raised.value.status == 422 and raised.value.code == "invalid_pdf_locate_request"
    assert problem in raised.value.detail


def test_a_quote_of_300_characters_with_more_whitespace_is_accepted():
    words = ["a" * 9] * 30
    assert pdf_locate.parse_request({"filename": "a.pdf", "quote": "  ".join(words)}).quote == " ".join(words)


def test_endpoint_locates_in_a_library_pdf(client, auth_headers, settings, article):
    from thoughts_server import api
    assert pdf_locate.CAPABILITY == "agent_note_link_targets_v1"
    assert pdf_locate.CAPABILITY in api.SERVER_CAPABILITIES
    assert pdf_locate.CAPABILITY in client.get("/v1/ready").json()["capabilities"]
    assert pdf_locate.CAPABILITY in client.get("/v1/health").json()["capabilities"]
    store = ObjectStore(settings.object_root)
    with client.app.state.database.session_factory() as session:
        record = store.put_bytes(session, article.read_bytes(), "application/pdf")
        text = store.put_bytes(session, b"not a pdf", "text/plain")
        session.add(Publication(filename=article.name, document_id="doc-article", object_sha256=record.sha256,
                                size_bytes=record.size_bytes, project="", metadata_json={}))
        session.add(Publication(filename="Text.pdf", document_id="doc-text", object_sha256=text.sha256,
                                size_bytes=text.size_bytes, project="", metadata_json={}))
        session.commit()
        digest = record.sha256

    def post(body, headers=auth_headers):
        return client.post("/v1/pdf-locate", json=body, headers=headers)

    for named in ({"filename": article.name}, {"filename": article.name.removesuffix(".pdf")},
                  {"document_id": "doc-article"}):
        response = post({**named, "quote": "Method Sampling Reward"})
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["page"], body["page_count"], body["filename"], body["document_id"],
                body["pdf_sha256"]) == (0, 1, article.name, "doc-article", digest)
        assert body["rect"][1] == pytest.approx(8980 - DESCENT, abs=0.5)
        assert body["text"] == "Method Sampling Reward"
    assert (settings.state_root / "pdf-text" / digest / "0.json.gz").is_file()
    assert post({"filename": article.name, "anchor": "document-start"}).json()["y"] == 14400.0

    missing = post({"filename": article.name, "quote": "Method Sampling Reword"})
    assert missing.status_code == 404
    assert missing.json()["code"] == missing.json()["error_code"] == "not_found"
    assert missing.json()["closest"]["text"].startswith("Method Sampling Reward")
    assert post({"filename": "Absent.pdf", "quote": "x"}).json()["code"] == "not_found"
    assert post({"filename": "Text.pdf", "quote": "x"}).json()["code"] == "not_a_pdf"
    invalid = post({"filename": article.name, "document_id": "doc-article", "quote": "x"})
    assert invalid.status_code == 422 and invalid.json()["code"] == "invalid_pdf_locate_request"
    assert post({"filename": article.name, "quote": "x" * 20000}).status_code == 413
    assert post({"filename": article.name, "quote": "x"}, headers={}).status_code == 401

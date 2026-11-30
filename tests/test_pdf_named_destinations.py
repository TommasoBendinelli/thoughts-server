# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""\\PdfLink anchors that are the target PDF's own named destinations (doc_links.resolve_pdf_anchor).

The fixture is a small PDF made here, with the destination names hyperref gives
(equation.1, figure.caption.2, subsection.2.1, appendix.A, section*.3, cite.…)
and text at those places, so the labels can be checked too.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link, Text
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NullObject,
    RectangleObject,
    TextStringObject,
)
from test_native_renderer import configure_current_fixture

from thoughts_server import markdown_links
from thoughts_server.renderer_tools import doc_links


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _page_with_text(writer: PdfWriter, lines: list[tuple[float, float, str]]):
    page = writer.add_blank_page(width=612, height=792)
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica")}))
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    stream = DecodedStreamObject()
    stream.set_data("".join(f"BT /F1 10 Tf {x} {y} Td ({_escape(text)}) Tj ET\n"
                            for x, y, text in lines).encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    return page


def _destination(writer: PdfWriter, name: str, page: int, kind: str, *arguments) -> None:
    values = [NullObject() if value is None else FloatObject(value) for value in arguments]
    writer.add_named_destination_array(TextStringObject(name), ArrayObject(
        [writer.pages[page].indirect_reference, NameObject(kind), *values]))


def make_paper(path: Path) -> Path:
    """A three-page paper with hyperref-like destinations (and the odd ones hyperref never makes)."""
    writer = PdfWriter()
    _page_with_text(writer, [
        (72, 740, "A Paper About Things"),
        (72, 700, "1 Introduction"),
        (72, 680, "Some words before the formula."),
        (180, 640, "x = y + z"),
        (500, 640, "(1)"),
        (72, 600, "More words after it."),
    ])
    _page_with_text(writer, [
        (72, 720, "2.1 Methods"),
        (72, 500, "Figure 2: A labelled thing that shows"),
        (72, 488, "how the method works."),
        (72, 300, "Acknowledgments"),
        # An equation number a little above its formula's baseline, as LaTeX sets it.
        (180, 396, "a = b"),
        (500, 401, "(3)"),
    ])
    third = _page_with_text(writer, [
        (72, 720, "A Proofs"),
        (72, 650, "Doe, J. A study of everything. 2020."),
        (72, 600, "Roe, R. Another study. 2021."),
    ])
    third.cropbox = RectangleObject((20, 30, 592, 770))
    _destination(writer, "Doc-Start", 0, "/XYZ", 72, 760, None)
    _destination(writer, "section.1", 0, "/XYZ", 72, 712, None)
    _destination(writer, "equation.1", 0, "/XYZ", 170, 652, None)
    _destination(writer, "subsection.2.1", 1, "/XYZ", 72, 732, None)
    _destination(writer, "figure.caption.2", 1, "/XYZ", 72, 715, None)
    _destination(writer, "section*.3", 1, "/FitH", 312)
    _destination(writer, "equation.3", 1, "/XYZ", 170, 412, None)
    _destination(writer, "appendix.A", 2, "/XYZ", None, None, None)  # null coordinates: top of the page
    _destination(writer, "cite.doe:2020", 2, "/XYZ", 72, 662, None)
    _destination(writer, "cite.roe2021", 2, "/FitR", 60, 590, 300, 612)
    _destination(writer, "theorem.1", 2, "/Fit")
    _destination(writer, "far.away", 2, "/XYZ", 9000, 9000, None)  # outside the crop box: kept inside it
    _destination(writer, "page.2", 0, "/XYZ", 0, 792, None)  # a printed page number, not the second page
    _destination(writer, "has space", 0, "/XYZ", 72, 700, None)  # cannot be written as an anchor
    writer.add_annotation(1, Text(rect=(100, 400, 120, 420), text="doc-anchor:result"))
    # A hand-made anchor with a destination's name wins.
    writer.add_annotation(2, Text(rect=(200, 300, 220, 320), text="doc-anchor:theorem.1"))
    path.parent.mkdir(parents=True, exist_ok=True)
    writer.write(path)
    return path


@pytest.fixture
def paper(tmp_path: Path) -> Path:
    return make_paper(tmp_path / "third_party/paper.pdf")


def _resolve(paper: Path, anchor: str) -> tuple[int, float, float]:
    target = doc_links.pdf_link_target(paper.parents[1], paper.parent / "note.pdf", "paper", anchor)
    return target.page_number, target.left, target.top


def test_named_destinations_resolve_to_their_page_and_point(paper):
    assert _resolve(paper, "equation.1") == (0, 170, 652)
    assert _resolve(paper, "subsection.2.1") == (1, 72, 732)
    assert _resolve(paper, "figure.caption.2") == (1, 72, 715)
    assert _resolve(paper, "cite.doe:2020") == (2, 72, 662)
    # /FitH names only its top, /FitR its rectangle, /Fit the whole page.
    assert _resolve(paper, "section*.3") == (1, 0, 312)
    assert _resolve(paper, "cite.roe2021") == (2, 60, 612)
    # Null coordinates and points off the page: the crop box's top left, or its edge.
    assert _resolve(paper, "appendix.A") == (2, 20, 770)
    assert _resolve(paper, "far.away") == (2, 592, 770)


def test_hand_made_doc_anchors_win_and_document_start_stays(paper):
    assert _resolve(paper, "theorem.1") == (2, 188, 332)
    assert _resolve(paper, "result") == (1, 88, 432)
    assert _resolve(paper, "document-start") == (0, 0, 792)


def test_page_anchors_are_the_files_pages(paper):
    # page.N is the N-th page of the file, also where the PDF's own page.N says otherwise.
    assert _resolve(paper, "page.1") == (0, 0, 792)
    assert _resolve(paper, "page.2") == (1, 0, 792)
    assert _resolve(paper, "page.3") == (2, 20, 770)
    with pytest.raises(ValueError, match=r"'page\.4' is outside .*it has 3 page\(s\), page\.1 to page\.3"):
        _resolve(paper, "page.4")


def test_page_anchors_work_without_any_named_destination(tmp_path):
    path = tmp_path / "third_party/paper.pdf"
    path.parent.mkdir()
    writer = PdfWriter()
    writer.add_blank_page(600, 800)
    writer.add_blank_page(600, 800)
    writer.write(path)
    assert _resolve(path, "page.2") == (1, 0, 800)
    with pytest.raises(ValueError, match="was not found"):
        _resolve(path, "equation.1")


def test_unknown_anchor_names_close_ones(paper):
    with pytest.raises(ValueError) as found:
        _resolve(paper, "equation.2")
    assert "'equation.2' was not found" in str(found.value)
    assert "close names: equation.1" in str(found.value)
    with pytest.raises(ValueError, match="close names: equation.1"):
        _resolve(paper, "eq1")


def test_two_doc_anchors_with_one_name_still_fail(paper):
    writer = PdfWriter(clone_from=paper)
    writer.add_annotation(0, Text(rect=(100, 100, 120, 120), text="doc-anchor:result"))
    writer.write(paper)
    with pytest.raises(ValueError, match="occurs 2 times"):
        _resolve(paper, "result")


@pytest.mark.parametrize("anchor", ["equation.1", "section*.10", "cite.doe:2020", "Doc-Start", "page.3",
                                    "figure.caption.13", "appendix.A", "subsection.2.1"])
def test_anchor_names_of_named_destinations_are_valid(anchor):
    assert doc_links.validate_pdf_link_anchor(anchor) == anchor
    assert doc_links.parse_pdf_link_uri(f"manual-pdflink:paper?anchor={anchor}") == ("paper", anchor)
    assert doc_links.parse_cross_pdf_link_uri(f"manual-cross-pdflink:docs-x/paper?anchor={anchor}") == (
        "docs-x", "paper", anchor)
    link = markdown_links.classify(f"paper.pdf#{anchor}", "docs-notes", "markdown/source/n.md")
    assert (link.kind, link.anchor, link.problem) == ("PdfLink", anchor, None)
    assert doc_links.parse_pdf_link_uri(link.uri()) == ("paper", anchor)


@pytest.mark.parametrize("anchor", ["has space", "a#b", "a%b", "a/b", "a{b}", ".hidden", "*star", "a\\b"])
def test_other_characters_are_still_refused(anchor):
    with pytest.raises(ValueError, match="invalid PdfLink anchor name"):
        doc_links.validate_pdf_link_anchor(anchor)
    with pytest.raises(ValueError, match="invalid PdfLink anchor"):
        quoted = anchor.replace("%", "%25").replace("#", "%23")
        doc_links.parse_pdf_link_uri("manual-pdflink:paper?anchor=" + quoted)
    # Paper keys keep their stricter rule.
    with pytest.raises(ValueError, match="invalid PdfLink paper key"):
        doc_links.validate_pdf_link_identifier("a:b", "paper key")


def test_a_library_pdf_link_to_an_equation_opens_its_point(tmp_path):
    # The case that started this (2026-11-19): an agent links "(Eq. 1)" of another
    # Project's paper without anyone making a doc-anchor by hand.
    make_paper(tmp_path / "third_party/paper.pdf")
    digest = hashlib.sha256((tmp_path / "third_party/paper.pdf").read_bytes()).hexdigest()
    owner = tmp_path / "docs-owner"
    owner.mkdir()
    (owner / "thoughts-project.json").write_text(json.dumps({
        "schema_version": 2,
        "documents": [{"id": "third_party/paper.pdf", "format": "pdf",
                       "included": True, "filename": "paper.pdf", "sha256": digest}],
    }))
    (tmp_path / "docs-other").mkdir()
    (tmp_path / "docs-other/thoughts-project.json").write_text(
        json.dumps({"schema_version": 2, "documents": []}))
    configure_current_fixture(tmp_path)
    from thoughts_server import project_configuration as pc
    value = pc.find(tmp_path, "docs-owner")[1]
    held = tmp_path / pc.resolve(value, next(d for d in value["documents"] if d["format"] == "pdf"))
    make_paper(held)
    source = tmp_path / "docs-other/pdf/other_main.pdf"
    source.parent.mkdir(parents=True)
    writer = PdfWriter()
    writer.add_blank_page(600, 800)
    for index, uri in enumerate([
        "manual-pdflink:paper?anchor=equation.1",
        "manual-cross-pdflink:docs-owner/paper?anchor=section%2A.3",
        "manual-pdflink:paper?anchor=page.3",
        "manual-pdflink:paper?anchor=equation.9",
        "manual-pdflink:paper?anchor=page.9",
    ]):
        writer.add_annotation(0, Link(rect=(0, 30 * index, 100, 30 * index + 20), url=uri))
    writer.write(source)
    warnings: list[str] = []
    assert doc_links.rewrite_links(source, tmp_path, source_project="docs-other", warnings=warnings) == 5
    annotations = [reference.get_object() for reference in PdfReader(source).pages[0]["/Annots"]]
    destinations = [list(annotation["/A"]["/D"][:4]) for annotation in annotations[:3]]
    assert all(annotation["/A"]["/S"] == "/GoToR" and annotation["/A"]["/F"] == "paper.pdf"
               for annotation in annotations[:3])
    assert destinations == [[0, "/XYZ", 170, 652], [1, "/XYZ", 0, 312], [2, "/XYZ", 20, 770]]
    assert ["/A" in annotation for annotation in annotations[3:]] == [False, False]
    assert len(warnings) == 2
    assert warnings[0].startswith("\\PdfLink{paper}{equation.9} stays inactive: ")
    assert "close names: equation.1" in warnings[0]
    assert "'page.9' is outside" in warnings[1]
    doc_links.assert_no_unresolved_semantic_links(source)


TARGET_TEX = r"""\documentclass{article}
\usepackage{hyperref}
\begin{document}
\section{Introduction}
\begin{equation} E = m c^2 \end{equation}
\section*{Acknowledgments}
Thanks \cite{doe:2020}.
\appendix
\section{Proofs}
\begin{thebibliography}{9}\bibitem{doe:2020} J. Doe. A study. 2020.\end{thebibliography}
\end{document}
"""


@pytest.mark.skipif(shutil.which("pdflatex") is None, reason="needs pdflatex")
def test_hyperrefs_own_names_link_through_a_real_latex_build(tmp_path):
    # The build's own \PdfLink (review_instrumentation.wrapper_preamble) carries
    # section*.1 and cite.doe:2020 through \detokenize and \href unchanged.
    from thoughts_server.renderer_tools.review_instrumentation import wrapper_preamble
    definition = next(line for line in wrapper_preamble(tmp_path / "note.tex").splitlines()
                      if "providecommand{\\PdfLink}" in line)
    anchors = ["equation.1", "section*.1", "cite.doe:2020", "appendix.A", "page.1"]
    (tmp_path / "target.tex").write_text(TARGET_TEX)
    links = "\n".join(f"\\PdfLink{{target}}{{{anchor}}}{{x}}" for anchor in anchors)
    (tmp_path / "note.tex").write_text("\\documentclass{article}\n\\usepackage{hyperref}\n" + definition
                                       + "\n\\begin{document}\n" + links + "\n\\end{document}\n")
    for name in ("target", "target", "note"):
        subprocess.run(["pdflatex", "-interaction=nonstopmode", "-halt-on-error", f"{name}.tex"],
                       cwd=tmp_path, check=True, capture_output=True, timeout=120)
    (tmp_path / "third_party").mkdir()
    (tmp_path / "target.pdf").rename(tmp_path / "third_party/target.pdf")
    note = tmp_path / "note.pdf"
    uris = [str(action["/URI"]) for _annotation, action in doc_links.iter_actions(PdfReader(str(note)))]
    assert uris == [f"manual-pdflink:target?anchor={anchor}" for anchor in anchors]
    warnings: list[str] = []
    assert doc_links.rewrite_links(note, tmp_path, warnings=warnings) == len(anchors)
    assert warnings == []
    named = PdfReader(str(tmp_path / "third_party/target.pdf")).named_destinations
    actions = [action for _annotation, action in doc_links.iter_actions(PdfReader(str(note)))]
    for action, anchor in zip(actions, anchors, strict=True):
        assert action["/S"] == "/GoToR" and action["/F"] == "third_party/target.pdf"
        if anchor != "page.1":
            assert [float(value) for value in action["/D"][2:4]] == [float(named[anchor]["/Left"]),
                                                                    float(named[anchor]["/Top"])]

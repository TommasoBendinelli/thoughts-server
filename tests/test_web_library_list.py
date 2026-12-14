# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Thoughts Web's Library list (web/js/library-tree.js): the desktop's groups and order, readable
titles and the search, run with Node."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from thoughts_server import api

TREE_JS = api.WEB_ROOT / "js" / "library-tree.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")

DEFAULT = ".thoughts/projects/" + "a" * 64 + "/default"


def run_node(expression: str, data: object = None):
    """Evaluates `expression` with `tree` (library-tree.js) imported and `data` given; returns its JSON."""
    script = (
        f"const tree = await import({json.dumps(TREE_JS.as_uri())});\n"
        f"const data = {json.dumps(data)};\n"
        f"process.stdout.write(JSON.stringify({expression}));\n"
    )
    done = subprocess.run(
        ["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60,
        check=False, env={"PATH": shutil.which("node").rsplit("/", 1)[0], "TZ": "Europe/Zurich",
                          "LANG": "en_GB.UTF-8"},
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def library():
    """A Library as the client loads it: catalogue, publications by filename, cards, web pages."""
    def doc(name, filename, **extra):
        return {"name": name, "filename": filename, "id": "docs-x/tex/source/" + filename[:-4] + ".tex",
                "source_file": "docs-x/tex/source/" + filename[:-4] + ".tex", **extra}
    projects = [
        {"id": "p-notes", "name": "notes", "source_folders": [{"project": "docs-x", "folder": "x"}],
         "project_configuration": {"source_folders": [{"path": DEFAULT}, {"path": "docs-x"}]},
         "documents": [
             doc("page 10", "p10.pdf"), doc("Page 2", "p2.pdf"), doc("RL Notes", "rl.pdf"),
             doc("math500", "math500.pdf"), doc("livecodebench", "lcb.pdf"),
             {"name": "EMO__Pretraining_Mixture_of_Experts_9d2e3ade57bf", "filename": "EMO.pdf",
              "id": "third_party/EMO.pdf", "imported": True},
             {"name": "2402.03300v3", "filename": "2402.03300v3.pdf", "id": "2402.03300v3.pdf"},
         ],
         "unpublished_documents": [
             {"name": "draft b", "filename": "draft_b.pdf", "id": "third_party/draft_b.pdf",
              "published": False},
             doc("Draft a", "draft_a.pdf", published=False),
         ]},
        {"id": "p-apps", "name": "Apps", "documents": [doc("Tide", "tide.pdf")], "unpublished_documents": []},
        {"id": "p-empty", "name": "applications 10", "documents": [], "unpublished_documents": []},
        {"id": "p-empty2", "name": "Applications 9", "documents": [], "unpublished_documents": []},
    ]
    names = ["p10.pdf", "p2.pdf", "rl.pdf", "math500.pdf", "lcb.pdf", "EMO.pdf", "tide.pdf",
             "document_c2b7355ceb008ce01c12.pdf", "loose.pdf"]
    publications = {name: {"filename": name, "metadata": {"page_count": 3},
                           "published_at": "2026-11-29T10:00:00Z"} for name in names}
    publications["rl.pdf"]["published_at"] = "2026-11-30T09:30:00.123456Z"
    publications["loose.pdf"]["metadata"]["display_name"] = "A loose PDF"
    cards = ([{"status": "approved", "primary": {"pdf_stem": "rl"}}] * 3
             + [{"status": "approved", "primary": {"pdf_stem": "tide"}}]
             + [{"status": "draft", "primary": {"pdf_stem": "tide"}}])
    pages = [
        {"path": "docs-x/tex/support/html/b.html", "folder": "docs-x", "title": "Zeta plots"},
        {"path": DEFAULT + "/tex/support/html/curves.html", "folder": DEFAULT,
         "live_url": "http://localhost:18770/"},
        {"path": "docs-x/tex/support/html/alpha-notes.html", "folder": "docs-x"},
        {"path": "docs-other/tex/support/html/c.html", "folder": "docs-other", "title": "Not this Project"},
    ]
    return {"projects": projects, "publications": publications, "cards": cards, "pages": pages}


TREE = "tree.libraryTree({...data, publications: new Map(Object.entries(data.publications))})"


def test_groups_and_order_are_the_desktops():
    projects = run_node(
        f"{TREE}.map((p) => [p.name, p.groups.map((g) => [g.label, g.items.map((i) => i.title)])])",
        library())
    assert projects == [
        ["Applications 9", []],
        ["applications 10", []],
        ["Apps", [["Documents", ["Tide"]]]],
        ["notes", [
            ["Documents", ["livecodebench", "math500", "Page 2", "page 10", "RL Notes"]],
            ["Imported PDFs", ["2402.03300v3", "EMO: Pretraining Mixture of Experts"]],
            # Unpublished: sourced first, then imported (the desktop's order), each by name.
            ["Unpublished", ["Draft a", "draft b"]],
            ["Web pages", ["alpha-notes", "localhost:18770", "Zeta plots"]],
        ]],
        # PDFs no Project lists, last and without group names.
        ["Other PDFs", [["", ["A loose PDF", "document c2b7355ceb008ce01c12"]]]],
    ]


def test_rows_keep_counts_dates_and_what_opens_them():
    notes = run_node(f"{TREE}.find((p) => p.name === 'notes')", library())
    assert (notes["documents"], notes["cards"]) == (9, 3)
    rows = {item["title"]: item for group in notes["groups"] for item in group["items"]}
    # Pages of the published documents with a PDF: 2402.03300v3 has none yet.
    assert notes["pages"] == 6 * 3
    assert rows["2402.03300v3"]["missing"] and not rows["2402.03300v3"]["closed"]
    assert rows["RL Notes"]["cards"] == 3 and rows["RL Notes"]["filename"] == "rl.pdf"
    latest = run_node('Date.parse("2026-11-30T09:30:00.123Z")')
    assert rows["RL Notes"]["updated"] == notes["updated"] == latest
    assert rows["Draft a"]["unpublished"] and rows["Draft a"]["closed"] and not rows["Draft a"]["missing"]
    assert rows["localhost:18770"]["kind"] == "page" and rows["localhost:18770"]["live"]
    assert rows["Zeta plots"]["path"] == "docs-x/tex/support/html/b.html"
    apps = run_node(f"{TREE}.find((p) => p.name === 'Apps')", library())
    assert apps["cards"] == 1  # drafts are not counted


def test_rows_count_pending_agent_proposals():
    data = {**library(), "proposalCounts": {"rl.pdf": 3, "p2.pdf": 1, "loose.pdf": 2}}
    with_counts = ("tree.libraryTree({...data, publications: new Map(Object.entries(data.publications)),"
                   " proposalCounts: new Map(Object.entries(data.proposalCounts))})")
    found = run_node(f"{with_counts}.map((p) => [p.name, p.proposals,"
                     " p.groups.flatMap((g) => g.items).filter((i) => i.proposals).map((i) => [i.title, i.proposals])])",
                     data)
    assert found == [
        ["Applications 9", 0, []], ["applications 10", 0, []], ["Apps", 0, []],
        ["notes", 4, [["Page 2", 1], ["RL Notes", 3]]],
        ["Other PDFs", 2, [["A loose PDF", 2]]],
    ]
    # A server without proposals (no counts): every row says none.
    assert run_node(f"{TREE}.map((p) => p.proposals)", library()) == [0, 0, 0, 0, 0]


@pytest.mark.parametrize(("name", "filename", "shown"), [
    ("EMO__Pretraining_Mixture_of_Experts_for_Emergent_Modularity_9d2e3ade57bf", "x.pdf",
     "EMO: Pretraining Mixture of Experts for Emergent Modularity"),
    ("01_-_Introduction_and_Motivation_db3d665398be", "x.pdf", "01 - Introduction and Motivation"),
    ("Qwen3_Technical_Report", "x.pdf", "Qwen3 Technical Report"),
    # One word left: the suffix stays, or rows could not be told apart.
    ("tes_d022e657926c", "x.pdf", "tes d022e657926c"),
    ("document_0b2ab77b7817", "x.pdf", "document 0b2ab77b7817"),
    # Names people wrote are kept.
    ("Curriculum vitae 2026", "document_c2b7355ceb008ce01c12.pdf", "Curriculum vitae 2026"),
    ("rl_notes draft", "x.pdf", "rl_notes draft"),
    ("2402.03300v3", "x.pdf", "2402.03300v3"),
    ("517f9b9c227b9dd51dba4560f37165ed-Paper-Conference", "x.pdf",
     "517f9b9c227b9dd51dba4560f37165ed-Paper-Conference"),
    # No name: the file's.
    ("", "olmo3report.pdf", "olmo3report"),
    (None, "Some_Paper_Title_aa11bb22cc33.pdf", "Some Paper Title"),
])
def test_titles_read_as_words(name, filename, shown):
    assert run_node("tree.readableTitle(data[0], data[1])", [name, filename]) == shown


def test_search_opens_the_projects_with_a_match():
    found = (f"tree.filterTree({TREE}, data.query).map((p) => [p.name, !!p.nameMatch, "
             "p.groups.flatMap((g) => g.items.map((i) => i.title))])")
    data = library()
    assert run_node(found, {**data, "query": "notes"})[0] == ["notes", True, [
        "livecodebench", "math500", "Page 2", "page 10", "RL Notes", "2402.03300v3",
        "EMO: Pretraining Mixture of Experts", "Draft a", "draft b", "alpha-notes", "localhost:18770",
        "Zeta plots"]]
    # Words may be in the Project's name, the title or the file; case and accents do not matter.
    assert run_node(found, {**data, "query": "NOTES pretraining"}) == [
        ["notes", False, ["EMO: Pretraining Mixture of Experts"]]]
    assert run_node(found, {**data, "query": "tidé"}) == [["Apps", False, ["Tide"]]]
    assert run_node(found, {**data, "query": "lcb"}) == [["notes", False, ["livecodebench"]]]
    assert run_node(found, {**data, "query": "applications"}) == [
        ["Applications 9", True, []], ["applications 10", True, []]]
    assert run_node(found, {**data, "query": "nothing like this"}) == []
    assert run_node(f"tree.filterTree({TREE}, '   ').length", data) == 5


def test_matches_are_marked_and_dates_are_short():
    assert run_node('tree.highlight("Page 2 of the pages", "page")') == [
        ["Page", True], [" 2 of the ", False], ["page", True], ["s", False]]
    assert run_node('tree.highlight("Éclair", "ecl")') == [["Écl", True], ["air", False]]
    assert run_node('tree.highlight("Plain", "")') == [["Plain", False]]
    now = 'Date.parse("2026-11-30T15:00:00+01:00")'
    assert run_node(f'tree.libraryDate(Date.parse("2026-11-30T09:05:00+01:00"), {now})') == "09:05"
    assert run_node(f'tree.libraryDate(Date.parse("2026-11-29T23:00:00+01:00"), {now})') == "Yesterday"
    assert run_node(f'tree.libraryDate(Date.parse("2026-11-27T10:00:00+01:00"), {now})') == "27 Nov"
    assert run_node(f'tree.libraryDate(Date.parse("2025-11-27T10:00:00+01:00"), {now})') == "27 Nov 2025"
    assert run_node(f"tree.libraryDate(null, {now})") == ""

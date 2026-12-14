# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Drawing on Library PDFs in Thoughts Web (web/js/ink.js, pdf-draw.js): the drawing records it makes
(protocol/document-feedback.md 10) and the eraser's reach, run with Node; the records pass the server's
validation."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from thoughts_server import api
from thoughts_server.schemas import FeedbackDrawing

INK_JS = api.WEB_ROOT / "js" / "ink.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")


def run_node(expression: str, data: object = None):
    """Evaluates `expression` with `ink` (ink.js) imported and `data` given; returns its JSON."""
    script = (
        f"const ink = await import({json.dumps(INK_JS.as_uri())});\n"
        f"const data = {json.dumps(data)};\n"
        f"process.stdout.write(JSON.stringify({expression}));\n"
    )
    done = subprocess.run(
        ["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60,
        check=False, env={"PATH": shutil.which("node").rsplit("/", 1)[0]},
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_one_drawing_per_page_in_page_order():
    strokes = [
        {"page": 3, "color": "#D32F2F", "points": [[0.1, 0.2], [0.3, 0.4]]},
        {"page": 1, "color": "#1565c0", "points": [[0.5, 0.5]]},
        {"page": 3, "color": "#212121", "points": [[0.6, 0.6], [0.7, 0.7]]},
    ]
    drawings = run_node("ink.drawingsByPage(data)", strokes)
    assert [(d["page"], len(d["strokes"])) for d in drawings] == [(1, 1), (3, 2)]
    # Colours as the Mac writes them (lowercase), strokes oldest first.
    assert drawings[1]["strokes"][0] == {"points": [[0.1, 0.2], [0.3, 0.4]], "color": "#d32f2f"}
    for drawing in drawings:
        FeedbackDrawing.model_validate({"strokes": drawing["strokes"]})


def test_a_full_drawing_continues_in_another_on_the_same_page():
    strokes = [{"page": 2, "color": "#1565c0", "points": [[0.1, 0.1], [0.2, 0.2]]}] * 450
    drawings = run_node("ink.drawingsByPage(data)", strokes)
    assert [(d["page"], len(d["strokes"])) for d in drawings] == [(2, 200), (2, 200), (2, 50)]


def test_points_stay_on_the_page_and_odd_strokes_are_left_out():
    strokes = [
        {"page": 1, "color": "red", "points": [[-0.2, 1.4], [0.123456789, 0.5]]},
        {"page": 1, "points": []},
        {"page": 0, "points": [[0.5, 0.5]]},
    ]
    drawings = run_node("ink.drawingsByPage(data)", strokes)
    # "red" is not a colour a stroke keeps: the reader's default pen draws it.
    assert drawings == [{"page": 1, "strokes": [{"points": [[0, 1], [0.12346, 0.5]]}]}]
    FeedbackDrawing.model_validate({"strokes": drawings[0]["strokes"]})


def test_the_eraser_reaches_a_line_between_its_points():
    # A line across a 400 x 600 px page; points in page fractions, the eraser in px.
    line = [[0.25, 0.5], [0.75, 0.5]]
    assert run_node("ink.strokeTouches(data, 200, 305, 400, 600)", line) is True
    assert run_node("ink.strokeTouches(data, 200, 330, 400, 600)", line) is False
    assert run_node("ink.pointsAttribute(data)", [[0.1, 0.2]]) == "0.1,0.2 0.1,0.2"


def test_the_pdf_viewer_offers_drawing_and_comments():
    web = api.WEB_ROOT / "js"
    library = (web / "library.js").read_text(encoding="utf-8")
    feedback = (web / "feedback.js").read_text(encoding="utf-8")
    assert "attachPdfDrawing" in library and '"Draw"' in library
    assert '"Comment…"' in feedback and "document_feedback_drawing_v1" in feedback

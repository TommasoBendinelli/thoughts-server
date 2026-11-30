# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""A pending proposal's words that differ from its original text are marked "changed" (28 Nov 2026): readers then
highlight only those, not the whole replaced passage. A pure deletion marks the word where text was removed."""

from __future__ import annotations

from thoughts_server.renderer_tools.review_source_staging import instrument_source

ID = "agent-0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def staged(original: str, replacement: str) -> list[tuple[str, bool | None]]:
    raw = (r"\begin{document}Before. \agentProposedEdit{" + ID + "}{Why.\n}{" + original + "}{" + replacement
           + r"} After.\end{document}").encode()
    _, report = instrument_source(raw)
    assert report["unresolved"] == []
    return [(raw[s["source_start"]:s["source_end"]].decode(), s.get("changed"))
            for s in report["render_segments"] if s["key"] == "proposal:" + ID]


def test_only_the_words_that_differ_are_changed():
    assert staged("We use the old method here.", "We use the new method here.") == [
        ("We", False), ("use", False), ("the", False), ("new", True), ("method", False), ("here.", False)]


def test_inserted_words_are_changed():
    assert staged("A careful check.", "A very careful second check.") == [
        ("A", False), ("very", True), ("careful", False), ("second", True), ("check.", False)]


def test_a_deletion_marks_the_word_where_text_was_removed():
    assert staged("A really good result.", "A good result.") == [("A", False), ("good", True), ("result.", False)]


def test_a_proposal_without_original_text_is_all_changed():
    assert staged("", "Entirely new text.") == [("Entirely", True), ("new", True), ("text.", True)]


def test_math_counts_as_one_word():
    assert staged(r"Let \(x = 1\) hold.", r"Let \(x = 2\) hold.") == [
        ("Let", False), (r"x = 2", True), ("hold.", False)]


def test_comments_are_not_marked():
    raw = (r"\begin{document}\CommentHighlight{c1}{note}{Some words}\end{document}").encode()
    _, report = instrument_source(raw)
    assert report["render_segments"] and all("changed" not in s for s in report["render_segments"])

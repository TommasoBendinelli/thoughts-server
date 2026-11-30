# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""clients/thoughts-cli add-reading-overlay, reading-overlays and remove-reading-overlay against this server.

The client sends the agent's marks; the server places them on the Library PDF (protocol/reading-overlays.md).
"""

from __future__ import annotations

import uuid

import pytest
from test_reading_overlays import DOCUMENT, FILENAME, FIXTURE, store_pdf
from test_thoughts_cli import AppApi
from thoughts_cli import cli  # noqa: E402  (test_thoughts_cli puts it on sys.path)
from thoughts_cli.client import ThoughtsClient  # noqa: E402

MARKS = [
    {
        "kind": "skip",
        "quote": "Reverse KL has natural synergy with reinforcement learning",
        "comment": "Known.",
    },
    {"kind": "read", "from_quote": "A teacher forward pass", "to_quote": "lines on both."},
    {"kind": "note", "anchor": "equation.1", "comment": "The loss."},
]


@pytest.fixture
def agent(client, settings, tmp_path):
    store_pdf(client, settings, FIXTURE.read_bytes())
    return ThoughtsClient(
        "http://testserver",
        "second-token",
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        api=AppApi(client, "second-token"),
        render_check=False,
    )


def test_add_list_replace_and_remove(agent):
    request = {
        "command": "add-reading-overlay",
        "pdf": FILENAME.removesuffix(".pdf"),
        "title": "What to read",
        "summary": "Read section 3.",
        "marks": MARKS,
        "label": "Agent Study",
        "conversation_id": "8f2b6c1e-6d1f-4a39-9a37-0c5f3d1b2e44",
        "request_id": str(uuid.uuid4()),
    }
    added = agent.run(request)
    assert (added["accepted"], added["state"], added["placed"], added["not_placed"]) == (
        True,
        "added",
        3,
        [],
    ), added
    overlay = added["overlay"]
    assert overlay["author"] == {
        "agent": "claude",
        "label": "Agent Study",
        "conversation_id": "8f2b6c1e-6d1f-4a39-9a37-0c5f3d1b2e44",
    }
    assert overlay["origin_id"] == "second-device" and overlay["document"]["document_id"] == DOCUMENT
    assert [mark["mark_id"] for mark in overlay["marks"]] == ["m3", "m1", "m2"]
    again = agent.run(request)
    assert again["state"] == "replayed" and again["overlay"] == overlay
    assert agent.run({**request, "title": "Other"})["error_code"] == "request_id_reused"

    listed = agent.run({"command": "reading-overlays", "pdf": FILENAME})
    assert listed["count"] == 1 and listed["overlays"][0]["overlay_id"] == overlay["overlay_id"]
    replaced = agent.run(
        {
            "command": "add-reading-overlay",
            "pdf": DOCUMENT,
            "title": "Revised",
            "marks": [
                {"kind": "read", "quote": "Knowledge distillation trains"},
                {"kind": "skip", "quote": "Zebra crossing"},
            ],
            "replace_overlay_id": overlay["overlay_id"],
        }
    )
    assert (replaced["state"], replaced["overlay"]["revision"], replaced["placed"]) == ("replaced", 2, 1)
    assert replaced["not_placed"][0]["code"] == "not_found" and cli.exit_code(replaced) == 0

    removed = agent.run({"command": "remove-reading-overlay", "overlay_id": overlay["overlay_id"]})
    assert removed["state"] == "deleted" and removed["overlay"]["deleted"] is True
    assert (
        agent.run({"command": "remove-reading-overlay", "overlay_id": overlay["overlay_id"]})["state"]
        == "already_deleted"
    )
    assert agent.run({"command": "reading-overlays", "pdf": FILENAME})["count"] == 0


def test_refusals(agent):
    nothing = agent.run(
        {
            "command": "add-reading-overlay",
            "pdf": FILENAME,
            "title": "t",
            "marks": [{"kind": "read", "quote": "Zebra crossing"}],
        }
    )
    assert (nothing["accepted"], nothing["error_code"]) == (False, "no_marks_placed")
    assert nothing["not_placed"][0]["index"] == 0 and cli.exit_code(nothing) == 4
    invalid = agent.run(
        {
            "command": "add-reading-overlay",
            "pdf": FILENAME,
            "title": "t",
            "marks": [{"kind": "read", "quote": "x", "anchor": "page.1"}],
        }
    )
    assert (invalid["error_code"], invalid["field"]) == ("invalid_reading_overlay", "marks[0]")
    absent = agent.run(
        {"command": "add-reading-overlay", "pdf": "Absent.pdf", "title": "t", "marks": MARKS[:1]}
    )
    assert absent["error_code"] == "not_found"
    assert (
        agent.run({"command": "remove-reading-overlay", "overlay_id": str(uuid.uuid4())})["error_code"]
        == "not_found"
    )

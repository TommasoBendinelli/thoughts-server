# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""add-reading-overlay, reading-overlays and remove-reading-overlay (thoughts_cli/reading_overlays.py).

The server places the marks (protocol/reading-overlays.md); here the requests the client sends, its
command line and how it answers a refusal. tests/test_thoughts_cli_reading_overlays.py in the server
repository runs the same commands against the real server.
"""

from __future__ import annotations

import io
import json
import uuid

import pytest
from thoughts_cli import cli, reading_overlays
from thoughts_cli.api import ApiError, ServerApi
from thoughts_cli.client import ThoughtsClient

OVERLAY = "5b0c1f6e-2a47-4d1e-9c3b-7e8f2a6d4c10"
DOCUMENT = "c1e62ecc-2dfb-4259-97cc-e319b1186848"
MARKS = [{"kind": "skip", "quote": "Reverse KL has natural synergy", "page": 3, "comment": "Known from 6 cards."},
         {"kind": "read", "from_quote": "3 Method", "to_quote": "as shown in Table 2.", "page": None}]


class Api(ServerApi):
    """Records the requests and answers them as the server would."""

    def __init__(self, capabilities=("reading_overlays_v1",), refusal: tuple[int, dict] | None = None):
        super().__init__("http://fake", "token")
        self.capabilities = list(capabilities)
        self.refusal = refusal
        self.sent: list[tuple[str, str, object]] = []

    def json(self, method, path, payload=None):
        if path == "/v1/health":
            return {"capabilities": self.capabilities}
        self.sent.append((method, path, payload))
        if self.refusal is not None:
            status, answer = self.refusal
            raise ApiError(status, json.dumps(answer).encode(), method, path)
        if method == "POST":
            return {"overlay": {"overlay_id": OVERLAY, "marks": []}, "placed": 1,
                    "not_placed": [{"index": 1, "field": "to_quote", "code": "not_found", "detail": "…"}],
                    "open_url": f"thoughts://open/document?document_id={DOCUMENT}&overlay={OVERLAY}",
                    "replayed": False}
        if method == "GET":
            return {"document_id": DOCUMENT, "overlays": [{"overlay_id": OVERLAY}]}
        return {"overlay": {"overlay_id": OVERLAY, "deleted": True}, "already_deleted": False}


def client_with(api: Api, tmp_path) -> ThoughtsClient:
    return ThoughtsClient("http://fake", "token", state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                          api=api, render_check=False)


def test_add_sends_the_servers_request(tmp_path):
    api = Api()
    result = client_with(api, tmp_path).run({
        "command": "add-reading-overlay", "pdf": "On-Policy_Distillation_78b3d25ddf95_0ea4d1da", "title": "What to read",
        "marks": MARKS, "label": "Agent Study", "conversation_id": "8f2b6c1e-6d1f-4a39-9a37-0c5f3d1b2e44"})
    assert (result["accepted"], result["state"], result["placed"]) == (True, "added", 1)
    assert result["not_placed"][0]["field"] == "to_quote" and cli.exit_code(result) == 0
    method, path, body = api.sent[0]
    assert (method, path) == ("POST", "/v1/reading-overlays")
    assert uuid.UUID(body["request_id"]).version == 4 and result["request_id"] == body["request_id"]
    assert body == {"request_id": body["request_id"], "filename": "On-Policy_Distillation_78b3d25ddf95_0ea4d1da",
                    "title": "What to read", "summary": "",
                    "author": {"agent": "claude", "label": "Agent Study",
                               "conversation_id": "8f2b6c1e-6d1f-4a39-9a37-0c5f3d1b2e44"},
                    "marks": [MARKS[0], {"kind": "read", "from_quote": "3 Method", "to_quote": "as shown in Table 2."}]}
    # A document id names the PDF by id; an author object goes as it is; a replacement names its overlay.
    request_id = str(uuid.uuid4())
    replaced = client_with(api, tmp_path).run({
        "command": "add-reading-overlay", "pdf": DOCUMENT, "title": "Revised", "marks": {"marks": MARKS[:1]},
        "author": {"agent": "codex"}, "replace_overlay_id": OVERLAY, "request_id": request_id, "summary": "Read 3."})
    assert replaced["state"] == "replaced"
    _method, _path, body = api.sent[1]
    assert body["document_id"] == DOCUMENT and "filename" not in body and body["request_id"] == request_id
    assert (body["author"], body["replace_overlay_id"], body["marks"], body["summary"]) == (
        {"agent": "codex"}, OVERLAY, MARKS[:1], "Read 3.")


def test_list_and_remove(tmp_path):
    api = Api()
    client = client_with(api, tmp_path)
    listed = client.run({"command": "reading-overlays", "pdf": "paper.pdf", "include_deleted": True})
    assert (listed["state"], listed["count"]) == ("reading_overlays", 1)
    assert api.sent[-1][:2] == ("GET", "/v1/reading-overlays?filename=paper.pdf&include_deleted=true")
    removed = client.run({"command": "remove-reading-overlay", "overlay_id": OVERLAY})
    assert removed["state"] == "deleted" and api.sent[-1][:2] == ("DELETE", f"/v1/reading-overlays/{OVERLAY}")


@pytest.mark.parametrize("request_fields, problem", [
    ({"pdf": "x.pdf", "marks": MARKS}, "title"),
    ({"title": "t", "marks": MARKS}, "pdf"),
    ({"pdf": "x.pdf", "title": "t", "marks": []}, "marks"),
    ({"pdf": "x.pdf", "title": "t", "marks": MARKS, "colour": "green"}, "Unexpected field: colour"),
    ({"pdf": "x.pdf", "title": "t", "marks": MARKS, "author": {"agent": "claude"}, "label": "x"}, "not both"),
    ({"pdf": "x.pdf", "title": "t", "marks": MARKS, "request_id": "nope"}, "request_id"),
])
def test_requests_are_checked_before_sending(tmp_path, request_fields, problem):
    api = Api()
    result = client_with(api, tmp_path).run({"command": "add-reading-overlay", **request_fields})
    assert result["error_code"] == "invalid_request" and problem in result["message"] and cli.exit_code(result) == 2
    assert api.sent == []
    removal = client_with(api, tmp_path).run({"command": "remove-reading-overlay", "overlay_id": "nope"})
    assert removal["error_code"] == "invalid_request"


def test_refusals_keep_the_servers_code_and_unplaced_marks(tmp_path):
    not_placed = [{"index": 0, "field": "quote", "code": "not_found", "detail": "…", "closest": {"page": 2}}]
    api = Api(refusal=(422, {"code": "no_marks_placed", "error_code": "no_marks_placed", "detail": "None was found.",
                             "not_placed": not_placed}))
    result = client_with(api, tmp_path).run({"command": "add-reading-overlay", "pdf": "x.pdf", "title": "t",
                                             "marks": MARKS})
    assert (result["accepted"], result["error_code"], result["message"]) == (False, "no_marks_placed", "None was found.")
    assert result["not_placed"] == not_placed and cli.exit_code(result) == 4
    field = Api(refusal=(422, {"error_code": "invalid_reading_overlay", "detail": "…", "field": "marks[1].kind"}))
    assert client_with(field, tmp_path).run({"command": "add-reading-overlay", "pdf": "x.pdf", "title": "t",
                                             "marks": MARKS})["field"] == "marks[1].kind"
    gone = Api(refusal=(410, {"error_code": "overlay_deleted", "detail": "deleted"}))
    assert client_with(gone, tmp_path).run({"command": "add-reading-overlay", "pdf": "x.pdf", "title": "t",
                                            "marks": MARKS, "replace_overlay_id": OVERLAY})["error_code"] == "overlay_deleted"
    unsupported = client_with(Api(capabilities=()), tmp_path).run({"command": "reading-overlays", "pdf": "x.pdf"})
    assert unsupported["error_code"] == "server_unsupported"


def test_the_command_line(tmp_path, monkeypatch):
    marks = tmp_path / "marks.json"
    marks.write_text(json.dumps({"marks": MARKS}))
    seen = []
    monkeypatch.setattr(ThoughtsClient, "run", lambda self, request: seen.append(request) or {"accepted": True})
    monkeypatch.setenv("THOUGHTS_SERVER_URL", "http://fake")
    monkeypatch.setenv("THOUGHTS_TOKEN", "token")
    monkeypatch.setenv("THOUGHTS_CLI_STATE", str(tmp_path / "state"))
    _result, status = cli.run(["add-reading-overlay", "--pdf", "paper", "--title", "What to read", "--summary", "S",
                               "--label", "Agent Study", "--replace", OVERLAY, "--marks", str(marks)])
    assert status == 0
    assert seen[-1] == {"command": "add-reading-overlay", "pdf": "paper", "title": "What to read", "summary": "S",
                        "label": "Agent Study", "replace_overlay_id": OVERLAY, "marks": {"marks": MARKS}}
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps(MARKS).encode())))
    cli.run(["add-reading-overlay", "--pdf", "paper", "--title", "t", "--marks", "-"])
    assert seen[-1]["marks"] == MARKS
    cli.run(["reading-overlays", "--pdf", "paper", "--include-deleted"])
    assert seen[-1] == {"command": "reading-overlays", "pdf": "paper", "include_deleted": True}
    cli.run(["remove-reading-overlay", OVERLAY])
    assert seen[-1] == {"command": "remove-reading-overlay", "overlay_id": OVERLAY}
    result, status = cli.run(["add-reading-overlay", "--pdf", "paper", "--title", "t", "--marks", str(tmp_path / "none")])
    assert status == 2 and result["error_code"] == "invalid_request"
    assert reading_overlays.named(" paper.pdf ") == {"filename": "paper.pdf"}

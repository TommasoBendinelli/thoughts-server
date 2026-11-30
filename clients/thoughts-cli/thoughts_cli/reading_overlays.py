# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Reading overlays: an agent's reading guide over a Library PDF (the server's reading_overlays.py,
protocol/reading-overlays.md, capability reading_overlays_v1).

The agent marks passages of a PDF as read (carefully), skim, skip or note, each with a comment; the
server places every mark on the PDF (by a quote, a from_quote/to_quote range or an anchor) and
answers the record with the marks it could not place:

    add-reading-overlay     {pdf, title, marks, summary?, replace_overlay_id?, author? | agent?, label?,
                             conversation_id?, conversation_url?, request_id?}
    reading-overlays        {pdf, include_deleted?}
    remove-reading-overlay  {overlay_id}

``pdf`` is the Library filename (.pdf optional) or the document id. ``marks`` is the server's list
(protocol/reading-overlays.md 3.1). The server keeps add-reading-overlay by its request_id for 24 h,
so a retry with the identical request answers the first result; a request without one gets a new one,
returned in the result.
"""

from __future__ import annotations

import re
import urllib.parse
import uuid
from typing import Any

from .api import ApiError, ServerApi
from .authoring import AuthoringRefused

CAPABILITY = "reading_overlays_v1"
ADD_READING_OVERLAY = "add-reading-overlay"
READING_OVERLAYS = "reading-overlays"
REMOVE_READING_OVERLAY = "remove-reading-overlay"
COMMANDS = (ADD_READING_OVERLAY, READING_OVERLAYS, REMOVE_READING_OVERLAY)
UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
AUTHOR_FIELDS = ("agent", "label", "conversation_id", "conversation_url")
ADD_FIELDS = frozenset({"command", "pdf", "title", "summary", "marks", "replace_overlay_id", "request_id", "author",
                        *AUTHOR_FIELDS})
DEFAULT_AGENT = "claude"
# The server's refusals keep their error_code (protocol/reading-overlays.md 3).
SERVER_CODES = frozenset({
    "invalid_reading_overlay", "no_marks_placed", "not_found", "request_id_reused", "overlay_document_mismatch",
    "overlay_deleted", "overlay_too_large", "not_a_pdf", "pdf_unreadable", "request_too_large", "overlay_changed",
})


def supported(api: ServerApi) -> bool:
    return CAPABILITY in (api.health().get("capabilities") or [])


def _refused(error: ApiError) -> AuthoringRefused:
    answer = error.json if isinstance(error.json, dict) else {}
    code = answer.get("error_code") or answer.get("code")
    extra = {key: answer[key] for key in ("field", "not_placed") if key in answer}
    if error.status == 413 and code is None:
        code = "request_too_large"
    return AuthoringRefused(code if code in SERVER_CODES else "write_failed", error.detail, **extra)


def named(pdf: str) -> dict[str, str]:
    """The server's name of the PDF: its document id, or its Library filename."""
    pdf = pdf.strip()
    return {"document_id": pdf} if UUID_TEXT.fullmatch(pdf) else {"filename": pdf}


def validate(request: Any) -> dict[str, Any]:
    """The request's shape (the server checks the rest and names the field it refuses)."""
    if not isinstance(request, dict) or request.get("command") not in COMMANDS:
        raise AuthoringRefused("invalid_request", "Unknown reading overlay command.")
    command = request["command"]
    if command == REMOVE_READING_OVERLAY:
        if set(request) - {"command", "overlay_id"} or not isinstance(request.get("overlay_id"), str) \
                or UUID_TEXT.fullmatch(request["overlay_id"]) is None:
            raise AuthoringRefused("invalid_request", "Provide the overlay's UUID (overlay_id).")
        return request
    if not isinstance(request.get("pdf"), str) or not request["pdf"].strip():
        raise AuthoringRefused("invalid_request", "Provide pdf: the Library filename of the PDF (or its document id).")
    if command == READING_OVERLAYS:
        unexpected = set(request) - {"command", "pdf", "include_deleted"}
        if unexpected:
            raise AuthoringRefused("invalid_request", f"Unexpected field: {sorted(unexpected)[0]}")
        if not isinstance(request.get("include_deleted", False), bool):
            raise AuthoringRefused("invalid_request", "include_deleted must be true or false.")
        return request
    unexpected = set(request) - ADD_FIELDS
    if unexpected:
        raise AuthoringRefused("invalid_request", f"Unexpected field: {sorted(unexpected)[0]}")
    if not isinstance(request.get("title"), str) or not request["title"].strip():
        raise AuthoringRefused("invalid_request", "Provide the overlay's title.")
    marks = request.get("marks")
    if isinstance(marks, dict) and set(marks) == {"marks"}:
        marks = marks["marks"]
    if not isinstance(marks, list) or not marks or not all(isinstance(mark, dict) for mark in marks):
        raise AuthoringRefused("invalid_request", "Provide marks: a JSON array of marks (or {\"marks\": [...]}), each "
                                                  "with kind and quote, from_quote + to_quote or anchor.")
    if "author" in request and (not isinstance(request["author"], dict)
                                or any(field in request for field in AUTHOR_FIELDS)):
        raise AuthoringRefused("invalid_request", "Give author as one object or as agent, label, conversation_id "
                                                  "and conversation_url, not both.")
    if "request_id" in request and (not isinstance(request["request_id"], str)
                                    or UUID_TEXT.fullmatch(request["request_id"]) is None):
        raise AuthoringRefused("invalid_request", "request_id must be a lowercase UUID.")
    return {**request, "marks": marks}


def body(request: dict[str, Any]) -> dict[str, Any]:
    """POST /v1/reading-overlays's body for an add-reading-overlay request."""
    author = request.get("author")
    if author is None:
        author = {"agent": request.get("agent") or DEFAULT_AGENT}
        author.update({field: request[field] for field in AUTHOR_FIELDS[1:] if request.get(field)})
    value = {"request_id": request.get("request_id") or str(uuid.uuid4()), **named(request["pdf"]),
             "title": request["title"], "summary": request.get("summary") or "", "author": author,
             "marks": [{key: item for key, item in mark.items() if item is not None} for mark in request["marks"]]}
    if request.get("replace_overlay_id"):
        value["replace_overlay_id"] = request["replace_overlay_id"]
    return value


def run(api: ServerApi, request: dict[str, Any]) -> dict[str, Any]:
    """add-reading-overlay, reading-overlays or remove-reading-overlay; a refusal raises AuthoringRefused."""
    if not supported(api):
        raise AuthoringRefused("server_unsupported", f"The server has no reading overlays yet ({CAPABILITY}).")
    command = request["command"]
    try:
        if command == ADD_READING_OVERLAY:
            sent = body(request)
            answer = api.json("POST", "/v1/reading-overlays", sent)
            state = "replayed" if answer.get("replayed") else "replaced" if sent.get("replace_overlay_id") else "added"
            return {"schema_version": 1, "accepted": True, "terminal": True, "state": state,
                    "request_id": sent["request_id"], **answer}
        if command == READING_OVERLAYS:
            query = {**named(request["pdf"]), "include_deleted": "true" if request.get("include_deleted") else "false"}
            answer = api.json("GET", "/v1/reading-overlays?" + urllib.parse.urlencode(query))
            return {"schema_version": 1, "accepted": True, "terminal": True, "state": "reading_overlays",
                    "count": len(answer.get("overlays") or []), **answer}
        answer = api.json("DELETE", "/v1/reading-overlays/" + urllib.parse.quote(request["overlay_id"], safe=""))
        return {"schema_version": 1, "accepted": True, "terminal": True,
                "state": "already_deleted" if answer.get("already_deleted") else "deleted", **answer}
    except ApiError as error:
        if error.status in (404, 409, 410, 413, 422):
            raise _refused(error) from error
        raise

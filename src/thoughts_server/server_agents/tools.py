# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""The server agents' tools: Thoughts tools on the person's own Library, and nothing else.

No shell, no files, no web: every tool reads or writes the Library through the bridge (bridge.py), as the
Library's agent device, the way the Fedora connector's tools of the same names do over HTTP. Writes are
notes to the phone, pending proposals and review cards, never a decision about the person's text.

Each write takes its identity from the tool call (``uuid5`` of the session and the tool_use id): a note's
note_id, a proposal request's request_id, a card's id. A tool run again for the same call (after a restart)
is therefore answered from what the first run wrote, never written twice.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from .bridge import BridgeRefused, LibraryBridge
from .library import LibraryError, LibraryReader, fold, snippet

NAMESPACE = uuid.UUID("0b9f3f0e-5a52-4f0c-9b8e-7c1f2d6a9e41")
AGENT_ORIGIN = "thoughts-server-agent"
NOTE_KIND = "server_agent"
MAX_RESULT_CHARACTERS = 50_000
MAX_IMAGE_SIDE = 2000
UUID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SHA256 = r"^[0-9a-f]{64}$"
REPLY_SOURCES = {
    "none": "no Thoughts documents: answer from general knowledge and the note and reply only",
    "linked_pdf": "only the PDF the note is linked to",
    "library": "any Library document, but not the Mental Model",
    "library_and_mental_model": "Library documents and the Mental Model",
}


def _object(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


TOOLS: list[dict] = sorted(
    [
        {
            "name": "create_proposals",
            "description": "Propose edits to one of the person's LaTeX or Markdown notes as pending "
            "proposals they accept or reject in Thoughts (never applied by you). Call read_source first for "
            "the exact lines and "
            "source_sha256. Each edit replaces whole lines start_line..end_line (one-based, end exclusive; "
            "start_line == end_line inserts before that line; an empty replacement deletes), all in lines of "
            "the version you read. Never write proposal markers yourself.",
            "input_schema": _object(
                {
                    "source": {"type": "string", "description": "Source path from read_source."},
                    "expected_source_sha256": {
                        "type": "string",
                        "description": "source_sha256 from read_source.",
                    },
                    "proposals": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 100,
                        "items": _object(
                            {
                                "start_line": {"type": "integer"},
                                "end_line": {"type": "integer"},
                                "replacement": {"type": "string"},
                                "explanation": {"type": "string", "description": "Why the change is needed."},
                            },
                            ["start_line", "end_line", "replacement", "explanation"],
                        ),
                    },
                },
                ["source", "expected_source_sha256", "proposals"],
            ),
        },
        {
            "name": "create_review_card",
            "description": "Create a review card whose answer is a passage of one of the person's notes, "
            "only when they ask for a card. Read the note with read_source first and give complete lines "
            "(start_line, "
            "end_line; end exclusive), or section_line for a card of a whole section by its heading line. "
            "The card is due now.",
            "input_schema": _object(
                {
                    "source": {"type": "string"},
                    "expected_source_sha256": {"type": "string"},
                    "question": {
                        "type": "string",
                        "description": "The card's question; the passage is its answer.",
                    },
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                    "section_line": {
                        "type": "integer",
                        "description": "Instead of start_line/end_line: a heading's line.",
                    },
                    "kind": {"type": "string", "enum": ["knowledge", "project"]},
                },
                ["source", "expected_source_sha256", "question"],
            ),
        },
        {
            "name": "document_feedback",
            "description": "The person's comments on passages of a document (likes, dislikes, questions), "
            "oldest first. A question asks you something: answer it. A dislike says what to change: propose "
            "the change.",
            "input_schema": _object(
                {"document_id": {"type": "string", "description": "Document id or exact name."}},
                ["document_id"],
            ),
        },
        {
            "name": "get_note",
            "description": "One note with the person's replies (their words, and the drawing or photo of the "
            "newest reply as images), or a page they sent. Call it when a pointer names a note or reply.",
            "input_schema": _object(
                {
                    "note_id": {"type": "string"},
                    "images": {
                        "type": "string",
                        "enum": ["newest", "all", "none"],
                        "description": "Which replies' pictures to include (default newest).",
                    },
                },
                ["note_id"],
            ),
        },
        {
            "name": "knowledge_profile",
            "description": "What the person knows about a topic, from their review cards: each matching card "
            "solid, shaky, unknown or unreviewed, with a summary. Call it once per topic before explaining, "
            "then "
            "skip what is solid and explain shaky points carefully.",
            "input_schema": _object(
                {
                    "topic": {"type": "string", "description": "The concept in a few words."},
                    "project": {"type": "string"},
                    "document": {"type": "string"},
                    "limit": {
                        "type": "integer",
                        "description": "At most this many cards (1-200, default 40).",
                    },
                },
                ["topic"],
            ),
        },
        {
            "name": "list_documents",
            "description": "The Library's documents (id, name, project, kind tex/md/pdf, Library filename), "
            "optionally only those whose name or project contains query.",
            "input_schema": _object({"query": {"type": "string"}, "project": {"type": "string"}}, []),
        },
        {
            "name": "list_notes",
            "description": "Notes sent to the person's phone (by any agent), newest first, with their "
            "reply counts.",
            "input_schema": _object({"document_id": {"type": "string"}, "limit": {"type": "integer"}}, []),
        },
        {
            "name": "mental_model",
            "description": "The person's Mental Model (the Library note mental-model.md): first its fixed part, "
            "which they write (their answering rules and their own words), then what Thoughts learned from their "
            "review cards: what they know, their gaps and how to explain to them. Read it before explaining "
            "something new.",
            "input_schema": _object({}, []),
        },
        {
            "name": "note_rules",
            "description": "The person's rules for answering their replies and pages: the fixed part of their "
            "Mental Model (the Library note mental-model.md), which they write. Follow them whenever you answer.",
            "input_schema": _object({}, []),
        },
        {
            "name": "read_document",
            "description": "A document's text up to max_words words: the LaTeX/Markdown source (included "
            "files inlined, card markers removed) or an imported PDF's pages ('--- page N ---'). Continue "
            "from next_line.",
            "input_schema": _object(
                {
                    "document_id": {
                        "type": "string",
                        "description": "Document id, exact name or Library filename.",
                    },
                    "from_line": {"type": "integer"},
                    "max_words": {"type": "integer", "description": "Default 6000, at most 20000."},
                },
                ["document_id"],
            ),
        },
        {
            "name": "read_source",
            "description": "The exact text of one LaTeX or Markdown source with one-based line numbers and "
            "its source_sha256: what create_proposals and create_review_card need. source is a path or a "
            "document id (its main source).",
            "input_schema": _object(
                {
                    "source": {"type": "string"},
                    "from_line": {"type": "integer"},
                    "max_lines": {"type": "integer", "description": "Default 400, at most 2000."},
                },
                ["source"],
            ),
        },
        {
            "name": "search_library",
            "description": "Documents whose name or text contains every word of query (accents and case "
            "ignored), with the first matching line. Imported PDFs are searched once read_document has read "
            "them.",
            "input_schema": _object({"query": {"type": "string"}, "limit": {"type": "integer"}}, ["query"]),
        },
        {
            "name": "send_note",
            "description": "Send a note to the person's phone: your answer, which they read and reply to by "
            "drawing or writing on it. text is drawn as a plain text card (lines, # headings, - lists and "
            "**bold**; "
            "math stays as written, so prefer Unicode such as x² or √2). Keep it to one phone screen or a "
            "few; split long answers into several notes.",
            "input_schema": _object(
                {
                    "title": {"type": "string", "description": "A short title (at most 200 characters)."},
                    "text": {"type": "string"},
                    "document_id": {
                        "type": "string",
                        "description": "The document the note is about, if any.",
                    },
                    "review_card_id": {"type": "string"},
                },
                ["title", "text"],
            ),
        },
    ],
    key=lambda tool: tool["name"],
)

TOOL_NAMES = frozenset(tool["name"] for tool in TOOLS)


class ToolError(Exception):
    """A tool that could not do what was asked; its text goes back to the agent as an error result."""


@dataclass
class ToolResult:
    content: list[dict]
    is_error: bool = False


@dataclass
class ToolContext:
    session_id: str
    conversation_id: str
    reader: LibraryReader
    bridge: LibraryBridge
    cli: Callable[[], object]
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    sent_notes: list[str] = field(default_factory=list)
    # The note_id of the page or reply the current wake answers, for send_note's links.
    tool_use_id: str = ""

    def derived_id(self, purpose: str) -> str:
        return str(uuid.uuid5(NAMESPACE, f"{self.session_id}:{self.tool_use_id}:{purpose}"))


def text_result(text: str, error: bool = False) -> ToolResult:
    if len(text) > MAX_RESULT_CHARACTERS:
        text = text[:MAX_RESULT_CHARACTERS] + f"\n… (cut at {MAX_RESULT_CHARACTERS} characters)"
    return ToolResult([{"type": "text", "text": text}], error)


def _string(value, name: str, required: bool = False, limit: int = 100_000) -> str:
    if value is None or (value == "" and not required):
        if required:
            raise ToolError(f"{name} is required")
        return ""
    if not isinstance(value, str):
        raise ToolError(f"{name} must be a string")
    if required and not value.strip():
        raise ToolError(f"{name} is required")
    if len(value) > limit:
        raise ToolError(f"{name} is longer than {limit} characters")
    return value


def _integer(value, name: str, default: int, low: int, high: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{name} must be a whole number")
    return max(low, min(high, value))


def execute(name: str, arguments, context: ToolContext) -> ToolResult:
    """Run one tool; a refusal or a failure is an error result for the agent, never an exception."""
    handler = HANDLERS.get(name)
    if handler is None:
        return text_result(
            f"There is no tool {name!r}. The tools are: {', '.join(sorted(TOOL_NAMES))}.", True
        )
    if not isinstance(arguments, dict):
        return text_result("The tool's input must be a JSON object.", True)
    try:
        return handler(arguments, context)
    except (ToolError, LibraryError, BridgeRefused) as error:
        return text_result(str(error), True)
    except (ValueError, KeyError, TypeError, OSError) as error:
        return text_result(f"{name} failed: {type(error).__name__}: {error}", True)


# --- reading ------------------------------------------------------------------------------------------------


def list_documents(arguments: dict, context: ToolContext) -> ToolResult:
    query = _string(arguments.get("query"), "query", limit=500)
    project = _string(arguments.get("project"), "project", limit=500)
    words = fold(query).split()
    documents = [
        d
        for d in context.reader.documents().values()
        if (not project or fold(project) in fold(d["project"]))
        and all(w in fold(f"{d['name']} {d['project']}") for w in words)
    ]
    documents.sort(key=lambda d: (fold(d["project"]), fold(d["name"] or "")))
    lines = [
        f"[{d['project']}] {d['name']} ({d['kind']}{'' if d['published'] else ', unpublished'}, "
        + (f"file {d['filename']}, " if d["filename"] else "")
        + f"id {d['document_id']})"
        for d in documents
    ]
    return text_result(f"{len(documents)} document(s):\n" + "\n".join(lines))


def search_library(arguments: dict, context: ToolContext) -> ToolResult:
    query = _string(arguments.get("query"), "query", required=True, limit=500)
    limit = _integer(arguments.get("limit"), "limit", 20, 1, 100)
    words = fold(query).split()
    hits = []
    for document in context.reader.documents().values():
        if all(w in fold(f"{document['name']} {document['project']}") for w in words):
            hits.append((0, document, None, None))
            continue
        if document["kind"] == "pdf" and not context.reader.pdf_text_cached(document.get("pdf_sha256")):
            continue
        for index, line in enumerate(context.reader.document_text(document)):
            if all(w in fold(line) for w in words):
                hits.append((1, document, index, snippet(line, words)))
                break
    hits.sort(key=lambda hit: (hit[0], fold(hit[1]["project"]), fold(hit[1]["name"] or "")))
    lines = [
        f"[{d['project']}] {d['name']} (id {d['document_id']})"
        + (f" line {index}: {passage}" if index is not None else "")
        for _order, d, index, passage in hits[:limit]
    ]
    return text_result(f"{len(hits)} document(s):\n" + "\n".join(lines))


def read_document(arguments: dict, context: ToolContext) -> ToolResult:
    document = context.reader.find(
        _string(arguments.get("document_id"), "document_id", required=True, limit=900)
    )
    from_line = _integer(arguments.get("from_line"), "from_line", 0, 0, 10_000_000)
    budget = _integer(arguments.get("max_words"), "max_words", 6000, 200, 20000)
    lines = context.reader.document_text(document)
    out, used, next_line = [], 0, None
    for index in range(from_line, len(lines)):
        words = len(lines[index].split())
        if out and used + words > budget:
            next_line = index
            break
        out.append(lines[index])
        used += words
    return text_result(
        f"{document['name']} [{document['project']}, {document['kind']}], lines "
        f"{from_line}–{from_line + len(out)} of {len(lines)}\n"
        + "\n".join(out)
        + (f"\n… continues at line {next_line}" if next_line else "")
    )


def source_path(context: ToolContext, source: str) -> str:
    if source in context.reader.sources():
        return source
    document = context.reader.find(source)
    if not document["source_file"]:
        raise ToolError(f"{document['name']} is an imported PDF; it has no source")
    return document["source_file"]


def read_source(arguments: dict, context: ToolContext) -> ToolResult:
    context.reader.forget_sources()
    path = source_path(context, _string(arguments.get("source"), "source", required=True, limit=1024))
    first = _integer(arguments.get("from_line"), "from_line", 1, 1, 10_000_000)
    count = _integer(arguments.get("max_lines"), "max_lines", 400, 1, 2000)
    read = context.cli().read_source(path)
    if not read.get("accepted"):
        raise ToolError(f"cannot read {path}: {read.get('message')}")
    lines = read["text"].split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    last = min(len(lines), first - 1 + count)
    shown = "\n".join(f"{number:>5}| {lines[number - 1]}" for number in range(first, last + 1))
    return text_result(
        f"{path} (source_sha256 {read['source_sha256']}), lines {first}–{last} of {len(lines)}\n"
        + shown
        + (f"\n… continues at line {last + 1}" if last < len(lines) else "")
    )


def _feedback_line(feedback: dict, current_pdf: str | None) -> str:
    anchor = feedback.get("anchor") or {}
    pdf = anchor.get("pdf") or {}
    regions = pdf.get("regions") or []
    page = regions[0].get("page") if regions and isinstance(regions[0], dict) else None
    kind = feedback.get("kind")
    what = {"question": "Question", "other": "Comment", "drawing": "Drawing", "text": "Text box"}.get(
        kind
    ) or ("Liked" if feedback.get("polarity") == "positive" else "Disliked")
    if feedback.get("resolved_at"):
        what += " (resolved)"
    if feedback.get("starred") is True and kind != "other":
        what += " (starred: they want it used for their Mental Model)"
    place = (
        f"HTML page {(anchor.get('html_attachment') or {}).get('path')}"
        if feedback.get("view") == "html_attachment"
        else f"p. {page}"
    )
    snapshot = (
        ""
        if not current_pdf
        else " (current PDF)"
        if pdf.get("pdf_sha256") == current_pdf
        else " (earlier PDF)"
    )
    quote = (anchor.get("quote") or {}).get("exact")
    comment = feedback.get("comment") or ""
    line = f"- {what}, {place}{snapshot}, {str(feedback.get('created_at') or '')[:10]}"
    if kind in ("drawing", "text"):
        return line + (f": {comment}" if comment else "")
    return line + (f": “{quote}”" if quote else "") + (f" — {comment}" if comment else "")


def document_feedback(arguments: dict, context: ToolContext) -> ToolResult:
    wanted = _string(arguments.get("document_id"), "document_id", required=True, limit=900)
    by_document = context.reader.document_feedback()
    try:
        document = context.reader.find(wanted)
    except LibraryError:
        if wanted not in by_document:
            raise
        document = {"document_id": wanted, "name": wanted, "pdf_sha256": None}
    records = by_document.get(document["document_id"], [])
    liked = sum(1 for f in records if f.get("polarity") == "positive")
    disliked = sum(1 for f in records if f.get("polarity") == "negative")
    lines = [_feedback_line(f, document.get("pdf_sha256")) for f in records]
    return text_result(
        f"{document['name']}: {liked} liked, {disliked} disliked passage(s), {len(records)} comment(s)"
        + ("\n" if lines else "")
        + "\n".join(lines)
    )


def knowledge_profile(arguments: dict, context: ToolContext) -> ToolResult:
    from . import knowledge_profile as profiles
    from .cli_client import review_kinds
    from .library import AsyncLibrary

    topic = _string(arguments.get("topic"), "topic", required=True, limit=2000)
    project = _string(arguments.get("project"), "project", limit=2000) or None
    document = _string(arguments.get("document"), "document", limit=2000) or None
    limit = _integer(arguments.get("limit"), "limit", 40, 1, 200)
    profile = asyncio.run(
        profiles.knowledge_profile(
            AsyncLibrary(context.reader),
            topic=topic,
            project=project,
            document=document,
            limit=limit,
            kinds=review_kinds(),
        )
    )
    return text_result(json.dumps(profile, ensure_ascii=False), profile.get("accepted") is False)


def note_rules(_arguments: dict, context: ToolContext) -> ToolResult:
    response = context.bridge.request("GET", "/v1/agent-notes/rules")
    if response.status >= 400:
        return text_result("The person has no answering rules yet (the Library note mental-model.md has no fixed "
                           "part, and there is no Library note agent-note-rules.md).")
    return text_result(response.json().get("text") or "")


def mental_model(_arguments: dict, context: ToolContext) -> ToolResult:
    response = context.bridge.request("GET", "/v1/mental-model")
    if response.status >= 400:
        return text_result("The person has no Mental Model yet (no Library note mental-model.md).")
    return text_result(response.json().get("text") or "")


def list_notes(arguments: dict, context: ToolContext) -> ToolResult:
    params = {"limit": _integer(arguments.get("limit"), "limit", 20, 1, 100)}
    document_id = _string(arguments.get("document_id"), "document_id", limit=128)
    if document_id:
        params["document_id"] = document_id
    notes = context.reader.json("/v1/agent-notes", params).get("notes") or []
    lines = []
    for note in notes:
        replies = len(note.get("replies") or [])
        mine = (
            " (yours)" if (note.get("origin") or {}).get("conversation_id") == context.conversation_id else ""
        )
        lines.append(
            f"- {str(note.get('created_at'))[:16]} {note.get('title')}{mine} "
            f"({replies} repl{'y' if replies == 1 else 'ies'}, id {note.get('note_id')})"
        )
    return text_result(f"{len(notes)} note(s):\n" + "\n".join(lines))


def _scaled(data: bytes) -> tuple[bytes, str] | None:
    """The picture as the agent sees it: PNG or JPEG, its longer side at most MAX_IMAGE_SIDE; None if it
    cannot be read."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as source:
            kind = source.format
            if kind not in ("PNG", "JPEG"):
                return None
            if max(source.size) <= MAX_IMAGE_SIDE:
                return data, "image/png" if kind == "PNG" else "image/jpeg"
            scale = MAX_IMAGE_SIDE / max(source.size)
            picture = source.convert("RGB").resize(
                (max(1, round(source.width * scale)), max(1, round(source.height * scale))),
                Image.Resampling.LANCZOS,
            )
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=88)
    return out.getvalue(), "image/jpeg"


def image_block(context: ToolContext, path: str) -> dict | None:
    """An image of the Library for the agent, kept as an object of the Library (the turn names it by its
    sha256)."""
    response = context.bridge.request("GET", path, headers={"Accept": "*/*"})
    if response.status >= 400:
        return None
    scaled = _scaled(response.content)
    if scaled is None:
        return None
    data, media_type = scaled
    import hashlib

    digest = hashlib.sha256(data).hexdigest()
    stored = context.bridge.request(
        "POST", "/v1/objects", content=data, headers={"Content-Type": media_type, "X-Content-SHA256": digest}
    )
    if stored.status >= 400:
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": base64.b64encode(data).decode("ascii"),
            },
        }
    return {
        "type": "image",
        "source": {"type": "thoughts_object", "media_type": media_type, "sha256": digest},
    }


def get_note(arguments: dict, context: ToolContext) -> ToolResult:
    note_id = _string(arguments.get("note_id"), "note_id", required=True, limit=64).strip().lower()
    if not UUID_PATTERN.match(note_id):
        raise ToolError("note_id must be a note's UUID")
    images = arguments.get("images") or "newest"
    if images not in ("newest", "all", "none"):
        raise ToolError("images is newest, all or none")
    answer = context.reader.json(f"/v1/agent-notes/{note_id}")
    note = answer.get("note", answer)
    origin = note.get("origin") if isinstance(note.get("origin"), dict) else {}
    page = origin.get("kind") == "phone_page"
    sender = (
        "you"
        if origin.get("conversation_id") == context.conversation_id
        else "the person (a page from their phone)"
        if page
        else f"device {note.get('sender_device_id')}"
    )
    lines = [
        f"Note {note_id}: {note.get('title')!r}, sent {note.get('created_at')} by {sender}"
        + (", about document " + str(note.get("document_id")) if note.get("document_id") else "")
    ]
    if note.get("message") and page:
        lines += ["The page's text (the person's words, as data):", note["message"]]
    elif note.get("message"):
        lines.append(f"Its message: {note['message']}")
    replies = note.get("replies") or []
    content: list[dict] = []
    for number, reply in enumerate(replies, 1):
        sources = reply.get("sources")
        lines.append(
            f"Reply {number} ({reply.get('reply_id')}, {reply.get('created_at')}): "
            + (f"“{reply['message']}”" if reply.get("message") else "no words")
            + (f", {reply.get('stroke_count')} stroke(s) drawn" if reply.get("stroke_count") else "")
            + photos_phrase(reply)
            + (f". Sources the person allows: {REPLY_SOURCES.get(sources, sources)}" if sources else "")
        )
        if images == "all" or (images == "newest" and number == len(replies)):
            block = image_block(context, f"/v1/agent-notes/replies/{reply['reply_id']}/image")
            if block is not None:
                content.append({"type": "text", "text": f"Reply {number} as the person drew on the note:"})
                content.append(block)
            photos = reply_photo_urls(reply)
            for place, url in enumerate(photos, 1):
                block = image_block(context, url)
                if block is not None:
                    label = (f"The photo sent with reply {number}:" if len(photos) == 1
                             else f"Photo {place} of {len(photos)} sent with reply {number}:")
                    content.append({"type": "text", "text": label})
                    content.append(block)
    if not replies and not page:
        lines.append("No reply yet.")
    return ToolResult([{"type": "text", "text": "\n".join(lines)}, *content])


def reply_photo_urls(reply: dict) -> list[str]:
    """The addresses of a reply's photos in order: its photos list, or its one photo from before lists."""
    listed = [photo.get("url") for photo in reply.get("photos") or [] if isinstance(photo, dict)]
    if listed and all(isinstance(url, str) for url in listed):
        return listed
    return [f"/v1/agent-notes/replies/{reply['reply_id']}/photo"] if reply.get("photo") else []


def photos_phrase(reply: dict) -> str:
    count = len(reply_photo_urls(reply))
    return "" if count == 0 else ", with a photo" if count == 1 else f", with {count} photos"


# --- writing ------------------------------------------------------------------------------------------------


def send_note(arguments: dict, context: ToolContext) -> ToolResult:
    from .note_card import render

    title = _string(arguments.get("title"), "title", required=True, limit=200).strip()
    text = _string(arguments.get("text"), "text", required=True, limit=60_000)
    document_id = _string(arguments.get("document_id"), "document_id", limit=128)
    card_id = _string(arguments.get("review_card_id"), "review_card_id", limit=128)
    card = render(title, text)
    note_id = context.derived_id("note")
    body: dict = {
        "note_id": note_id,
        "title": title,
        "image": {"media_type": "image/png", "data_base64": base64.b64encode(card.png).decode("ascii")},
        "origin": {"agent": AGENT_ORIGIN, "kind": NOTE_KIND, "conversation_id": context.conversation_id},
    }
    if card.overflow:
        body["message"] = "Continued from the picture:\n" + card.overflow[:3900]
    if document_id:
        body["document_id"] = document_id
    if card_id:
        body["review_card_id"] = card_id
    response = context.bridge.request("POST", "/v1/agent-notes", json_body=body)
    if response.status >= 400:
        try:
            detail = response.json().get("detail")
        except (ValueError, AttributeError):
            detail = response.status
        raise ToolError(f"The note was not sent: {detail}")
    context.sent_notes.append(note_id)
    cut = (
        (
            " The text was too long for one picture; the rest is in the note's message (and only 3900 "
            "characters "
            "of it): send long answers as several notes."
        )
        if card.overflow
        else ""
    )
    return text_result(f"Sent the note {title!r} (note {note_id}) to the person's phone.{cut}")


def _authored(body: dict) -> ToolResult:
    if not body.get("accepted"):
        hint = (
            f" The current source_sha256 is {body['current_source_sha256']}; read the source again."
            if body.get("current_source_sha256")
            else ""
        )
        return text_result(
            f"Nothing was written ({body.get('error_code')}): {body.get('message')}{hint}", True
        )
    proposals = body.get("proposals") or [body]
    lines = [
        f"Created {len(proposals)} pending proposal(s) in {body.get('source')}"
        + (" (already written by this call)" if body.get("replayed") else "")
        + f"; new source_sha256 {body.get('source_sha256')}. The person decides in Thoughts."
    ]
    lines += [f"- {p.get('proposal_id')} at line {p.get('line')}" for p in proposals]
    lines += [f"Warning: {w.get('message')}" for w in body.get("warnings") or []]
    return text_result("\n".join(lines))


def create_proposals(arguments: dict, context: ToolContext) -> ToolResult:
    source = _string(arguments.get("source"), "source", required=True, limit=1024)
    expected = _string(
        arguments.get("expected_source_sha256"), "expected_source_sha256", required=True, limit=64
    )
    if not re.match(SHA256, expected):
        raise ToolError("expected_source_sha256 must be the 64 hex digits read_source gave")
    proposals = arguments.get("proposals")
    if not isinstance(proposals, list) or not proposals or len(proposals) > 100:
        raise ToolError("proposals must list 1 to 100 edits")
    edits = []
    for edit in proposals:
        if not isinstance(edit, dict):
            raise ToolError(
                "each proposal is an object with start_line, end_line, replacement and explanation"
            )
        edits.append(
            {
                "start_line": _integer(edit.get("start_line"), "start_line", 1, 1, 2147483647),
                "end_line": _integer(edit.get("end_line"), "end_line", 1, 1, 2147483647),
                "replacement": _string(edit.get("replacement"), "replacement", limit=1_000_000),
                "explanation": _string(edit.get("explanation"), "explanation", required=True),
            }
        )
    body = context.cli().run(
        {
            "command": "create-proposals",
            "source": source,
            "expected_source_sha256": expected,
            "proposals": edits,
            "conversation_id": context.session_id,
            "request_id": context.derived_id("proposals"),
        }
    )
    context.reader.forget_sources()
    return _authored(body)


def create_review_card(arguments: dict, context: ToolContext) -> ToolResult:
    source = _string(arguments.get("source"), "source", required=True, limit=1024)
    expected = _string(
        arguments.get("expected_source_sha256"), "expected_source_sha256", required=True, limit=64
    )
    if not re.match(SHA256, expected):
        raise ToolError("expected_source_sha256 must be the 64 hex digits read_source gave")
    question = _string(arguments.get("question"), "question", required=True, limit=500)
    request = {
        "command": "create-review-card",
        "source": source,
        "expected_source_sha256": expected,
        "question": question,
        "due_at": context.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "request_id": context.derived_id("card"),
    }
    section = arguments.get("section_line")
    if section is not None:
        request["section_line"] = _integer(section, "section_line", 1, 1, 2147483647)
    else:
        if arguments.get("start_line") is None or arguments.get("end_line") is None:
            raise ToolError("give start_line and end_line (a passage) or section_line (a section card)")
        request["start_line"] = _integer(arguments.get("start_line"), "start_line", 1, 1, 2147483647)
        request["end_line"] = _integer(arguments.get("end_line"), "end_line", 1, 1, 2147483647)
    if arguments.get("kind") in ("knowledge", "project"):
        request["kind"] = arguments["kind"]
    body = context.cli().run(request)
    context.reader.forget_sources()
    if not body.get("accepted"):
        return text_result(f"Nothing was written ({body.get('error_code')}): {body.get('message')}", True)
    return text_result(body.get("message") or f"Created the review card {body.get('card_id')}.")


HANDLERS: dict[str, Callable[[dict, ToolContext], ToolResult]] = {
    "create_proposals": create_proposals,
    "create_review_card": create_review_card,
    "document_feedback": document_feedback,
    "get_note": get_note,
    "knowledge_profile": knowledge_profile,
    "list_documents": list_documents,
    "list_notes": list_notes,
    "mental_model": mental_model,
    "note_rules": note_rules,
    "read_document": read_document,
    "read_source": read_source,
    "search_library": search_library,
    "send_note": send_note,
}
assert set(HANDLERS) == TOOL_NAMES

# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""What the server agents' tools read of the Library, through the bridge (as the Fedora connector reads it).

One ``LibraryReader`` serves one wake of a session: the catalogue, the source listing and the projections
are read once and kept for that wake (``forget_sources`` after a proposal), objects are kept while small.
Imported PDFs' page text is read with pypdf once per PDF version and kept under
``<state_root>/server-agents/pdf-text/<sha256>.json``.
"""

from __future__ import annotations

import io
import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path

from .bridge import BridgeResponse, LibraryBridge

MARKER = re.compile(r"(?:<!--\s*)?\\?ReviewCardMask(?:Start|End)\{[^}]*\}\{[^}]*\}%?(?:\s*-->)?")
INPUT = re.compile(r"\\(?:input|include|subfile)\{([^}]+)\}")
OBJECT_CACHE_BYTES = 64 * 1024 * 1024
SMALL_OBJECT_BYTES = 4 * 1024 * 1024


class LibraryError(Exception):
    """A read the Library refused or could not answer; its text is for the agent."""


def fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)).casefold()


def snippet(text: str, words: list[str], width: int = 240) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    if len(flat) <= width:
        return flat
    at = max(0, fold(flat).find(words[0]) - width // 3) if words else 0
    return ("…" if at else "") + flat[at : at + width] + ("…" if at + width < len(flat) else "")


def clean(text: str) -> str:
    """Source text without the review-card marker commands (they only delimit card answers)."""
    return MARKER.sub("", text)


def _when(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


def created_order(value) -> tuple:
    when = _when(value)
    return (0, when.timestamp()) if when else (1, 0.0)


class LibraryReader:
    def __init__(self, bridge: LibraryBridge, pdf_text_dir: Path):
        self.bridge = bridge
        self.pdf_text_dir = pdf_text_dir
        self._projects: list[dict] | None = None
        self._sources: dict[str, dict] | None = None
        self._projections: list[dict] | None = None
        self._objects: dict[str, bytes] = {}

    def get(self, path: str, params: dict | None = None) -> BridgeResponse:
        response = self.bridge.request("GET", path, params=params)
        if response.status >= 400:
            try:
                detail = response.json().get("detail")
            except (ValueError, AttributeError):
                detail = response.content[:300].decode("utf-8", "replace")
            raise LibraryError(f"the Library answered {response.status}: {detail}")
        return response

    def json(self, path: str, params: dict | None = None):
        return self.get(path, params).json()

    def projects(self) -> list[dict]:
        if self._projects is None:
            self._projects = self.json("/v1/library/projects").get("projects") or []
        return self._projects

    def documents(self) -> dict[str, dict]:
        """document_id -> {document_id, name, project, kind (tex|md|pdf), source_file, base, pdf_sha256,
        pages, published, filename}; a document published in any Project is published."""
        out: dict[str, dict] = {}
        for field, published in (("documents", True), ("unpublished_documents", False)):
            for project in self.projects():
                for document in project.get(field) or []:
                    source = document.get("source_file") or ""
                    kind = (
                        "tex"
                        if source.endswith(".tex")
                        else "md"
                        if source.endswith((".md", ".markdown"))
                        else "pdf"
                    )
                    out.setdefault(
                        document["document_id"],
                        {
                            "document_id": document["document_id"],
                            "name": document.get("name") or document.get("filename"),
                            "project": project.get("name") or "",
                            "kind": kind,
                            "source_file": source or None,
                            "base": document.get("source_project") or "",
                            "pdf_sha256": document.get("sha256"),
                            "pages": document.get("page_count"),
                            "published": published,
                            "filename": document.get("filename") or document.get("attachment_filename"),
                        },
                    )
        return out

    def find(self, document_id: str) -> dict:
        documents = self.documents()
        if document_id in documents:
            return documents[document_id]
        matches = [d for d in documents.values() if fold(document_id) == fold(d["name"] or "")]
        if len(matches) == 1:
            return matches[0]
        wanted = document_id.strip().removesuffix(".pdf")
        matches = [d for d in documents.values() if (d.get("filename") or "").removesuffix(".pdf") == wanted]
        if len(matches) == 1:
            return matches[0]
        raise LibraryError(f"no document {document_id!r}; use list_documents or search_library for ids")

    def sources(self) -> dict[str, dict]:
        if self._sources is None:
            listing = self.json("/v1/sources")
            self._sources = {s["path"]: s for s in listing.get("sources") or [] if not s.get("deleted")}
        return self._sources

    def forget_sources(self) -> None:
        self._sources = None

    def object(self, sha256: str) -> bytes:
        if sha256 in self._objects:
            return self._objects[sha256]
        data = self.get(f"/v1/objects/{sha256}").content
        if len(data) <= SMALL_OBJECT_BYTES:
            if sum(map(len, self._objects.values())) + len(data) > OBJECT_CACHE_BYTES:
                self._objects.clear()
            self._objects[sha256] = data
        return data

    def source(self, path: str) -> str | None:
        record = self.sources().get(path)
        if record is None:
            return None
        return self.object(record["object_sha256"]).decode("utf-8", "replace")

    def document_text(self, document: dict) -> list[str]:
        """The document as lines: its source with included files inlined (tex), or its PDF's pages' text."""
        if document["kind"] == "pdf":
            if not document.get("pdf_sha256"):
                return []
            return [
                f"--- page {n} ---\n{text}"
                for n, text in enumerate(self.pdf_pages(document["pdf_sha256"]), 1)
            ]
        text = self.source(document["source_file"]) or ""
        if document["kind"] == "tex":
            text = self.inline_inputs(text, document, depth=0)
        return clean(text).splitlines()

    def inline_inputs(self, text: str, document: dict, depth: int) -> str:
        if depth > 4:
            return text
        sources = self.sources()
        source_file = document["source_file"] or ""
        folder = source_file.split("/tex/")[0] if "/tex/" in source_file else document["base"]
        out, last = [], 0
        for match in INPUT.finditer(text):
            name = match.group(1).strip()
            candidates = [
                f"{base}/{name}{ext}" for base in (folder, document["base"]) if base for ext in ("", ".tex")
            ]
            path = next((c for c in candidates if c in sources), None)
            if path is None:
                continue
            inner = self.inline_inputs(self.source(path) or "", document, depth + 1)
            out.append(text[last : match.start()] + f"% ---- {name} ----\n" + inner)
            last = match.end()
        return "".join(out) + text[last:]

    def pdf_text_cached(self, sha256: str | None) -> bool:
        return bool(sha256) and (self.pdf_text_dir / f"{sha256}.json").exists()

    def pdf_pages(self, sha256: str) -> list[str]:
        cache = self.pdf_text_dir / f"{sha256}.json"
        if cache.exists():
            return json.loads(cache.read_text(encoding="utf-8"))
        data = self.object(sha256)
        from pypdf import PdfReader

        pages = [(page.extract_text() or "").strip() for page in PdfReader(io.BytesIO(data)).pages]
        cache.parent.mkdir(parents=True, exist_ok=True)
        temporary = cache.with_suffix(".tmp")
        temporary.write_text(json.dumps(pages), encoding="utf-8")
        temporary.replace(cache)
        return pages

    def projections(self) -> list[dict]:
        if self._projections is None:
            self._projections = self.json("/v1/projections").get("projections") or []
        return self._projections

    def review(self) -> tuple[dict, dict]:
        """(card_id -> card payload, card_id -> [event payloads, oldest first])."""
        projections = self.projections()
        cards = {
            p["entity_id"]: p["payload"]
            for p in projections
            if p.get("entity_type") == "review_card" and not p.get("deleted")
        }
        events: dict[str, list] = {}
        for p in projections:
            if p.get("entity_type") == "review_event" and not p.get("deleted"):
                events.setdefault(p["payload"].get("card_id"), []).append(p["payload"])
        for history in events.values():
            history.sort(key=lambda e: e.get("reviewed_at") or e.get("updated_at") or "")
        return cards, events

    def document_feedback(self) -> dict[str, list]:
        """document_id -> [document_feedback payloads, oldest first] (protocol/document-feedback.md)."""
        out: dict[str, list] = {}
        for p in self.projections():
            payload = p.get("payload")
            if (
                p.get("entity_type") != "document_feedback"
                or p.get("deleted")
                or not isinstance(payload, dict)
                or payload.get("deleted")
            ):
                continue
            pdf = (payload.get("anchor") or {}).get("pdf") or {}
            if pdf.get("document_id"):
                out.setdefault(pdf["document_id"], []).append(payload)
        for records in out.values():
            records.sort(key=lambda f: (created_order(f.get("created_at")), str(f.get("feedback_id") or "")))
        return out


class AsyncLibrary:
    """The few async calls knowledge_profile makes (review, ttl, projects, source), over a LibraryReader.

    knowledge_profile runs in its own event loop in the agents' thread, so these calls may block."""

    def __init__(self, reader: LibraryReader):
        self.reader = reader

    async def review(self):
        return self.reader.review()

    async def ttl(self, _key: str, path: str):
        if path == "/v1/projections":
            return {"projections": self.reader.projections()}
        return self.reader.json(path)

    async def projects(self):
        return self.reader.projects()

    async def source(self, path: str):
        return self.reader.source(path)

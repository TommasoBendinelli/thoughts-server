# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Pending agent proposals of a Library document, for Thoughts Web (protocol/web-proposals.md).

- ``document_proposals``: a document's pending proposals, read from its current canonical
  sources (not from its last build), with their changed words and the conversation that
  wrote them;
- ``proposal_counts``: how many each Library PDF has;
- ``prepare_decision``: checks an Accept or Reject against the sources as they are now and
  stores the request, which the server-applied resolution worker then carries out
  (agent-proposals.md 10.4.1), so the source and the decision record are those of a phone
  decision and of the Mac's local Accept (section 7 output; ``accepted`` or ``rejected``).

A browser has no copy of the sources, so a decision names the exact source version the list
was read from. Any change to that source since then refuses the decision (``source_changed``)
instead of deciding on text the person has not seen.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from collections import OrderedDict
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Entity, Publication, SourceFile
from .object_store import ObjectStore
from .proposal_decisions import wrappers
from .proposal_syntax import AgentProposalError, move_partner, parse, source_format, valid_conversation_url

CAPABILITY = "web_proposal_decisions_v1"
REQUEST_KIND = "thoughts-web-proposal-decision"
# The request object starts with these bytes, so the worker can tell it from a document
# source artifact by reading a few bytes (agent_proposals.load_decision_request).
REQUEST_PREFIX = b'{"kind":"' + REQUEST_KIND.encode("ascii") + b'"'
MAX_PROPOSALS = 500
# Proposals whose original and replacement have more words than this are shown as a whole
# (removed, then added) instead of word by word.
MAX_DIFF_TOKENS = 6000

# The codes a refused decision carries (protocol/web-proposals.md 4).
SOURCE_CHANGED = "source_changed"
NOT_IN_DOCUMENT = "not_in_document"
REQUEST_CONFLICT = "request_conflict"
DOCUMENT_NOT_FOUND = "document_not_found"


class DecisionRefused(AgentProposalError):
    """A decision the server refuses before anything is written; ``code`` is stable."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")
        self.message = message


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


# ------------------------------------------------------------------ a document's sources

class _Bounded(OrderedDict):
    """A small least-recently-used map; its keys name immutable content, so entries never go stale."""

    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit

    def lookup(self, key):
        if key not in self:
            return None
        self.move_to_end(key)
        return self[key]

    def keep(self, key, value):
        self[key] = value
        self.move_to_end(key)
        while len(self) > self.limit:
            self.popitem(last=False)
        return value


_ARTIFACTS = _Bounded(512)  # source artifact SHA-256 -> _ArtifactFacts
_PENDING = _Bounded(8192)  # (path, source SHA-256) -> number of valid proposals
MAX_PLACE_RECTS = 400


class _ArtifactFacts:
    """What this module needs of a document source artifact: its authored sources and where its
    PDF shows each pending proposal."""

    __slots__ = ("paths", "places")

    def __init__(self, paths: tuple[str, ...], places: dict[str, tuple[str, dict[str, Any]]]):
        self.paths = paths
        # proposal ID -> (SHA-256 of the replacement the PDF shows, {"pdf_sha256", "pages"})
        self.places = places


_NO_FACTS = _ArtifactFacts((), {})


def _proposal_places(manifest: dict[str, Any]) -> dict[str, tuple[str, dict[str, Any]]]:
    """Where the PDF shows each proposal: its changed words when the build marked them, else all
    of its text (agent-proposals.md; ReviewPdfLocation.changed)."""
    shown = {}
    for entry in manifest.get("agent_proposals") or []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            after = entry.get("after") if isinstance(entry.get("after"), dict) else {}
            if isinstance(after.get("sha256"), str):
                shown[entry["id"]] = after["sha256"]
    places: dict[str, tuple[str, dict[str, Any]]] = {}
    for item in manifest.get("review_correspondences") or []:
        if not isinstance(item, dict) or item.get("kind") != "agent_edit" or item.get("item_id") not in shown:
            continue
        locations = [
            value for value in item.get("locations") or []
            if isinstance(value, dict) and value.get("placement_kind") == "exact_text" and not value.get("duplicate")
            and isinstance(value.get("page"), int) and isinstance(value.get("regions"), list) and value["regions"]
        ]
        if any(value.get("changed") is True for value in locations):
            locations = [value for value in locations if value.get("changed") is True]
        pages: dict[int, list[list[float]]] = {}
        pdf_sha256 = ""
        count = 0
        for value in locations:
            pdf_sha256 = pdf_sha256 or str(value.get("pdf_sha256") or "")
            for rect in value["regions"]:
                if count >= MAX_PLACE_RECTS:
                    break
                if isinstance(rect, list) and len(rect) == 4 and all(isinstance(n, (int, float)) for n in rect):
                    pages.setdefault(value["page"], []).append([round(float(n), 5) for n in rect])
                    count += 1
        if pages and pdf_sha256:
            places[item["item_id"]] = (shown[item["item_id"]], {
                "pdf_sha256": pdf_sha256,
                "pages": [{"page": page, "rects": rects} for page, rects in sorted(pages.items())],
            })
    return places


def _artifact_facts(store: ObjectStore, artifact_sha256: str | None) -> _ArtifactFacts:
    if not isinstance(artifact_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", artifact_sha256):
        return _NO_FACTS
    known = _ARTIFACTS.lookup(artifact_sha256)
    if known is not None:
        return known
    from .published_source_maps import LinkUnresolved, verified
    from .review_source_link import _authored_paths as artifact_paths

    try:
        manifest = json.loads(verified(store, artifact_sha256))
        facts = _ArtifactFacts(tuple(artifact_paths(manifest)), _proposal_places(manifest))
    except (LinkUnresolved, ValueError, OSError, AttributeError, TypeError):
        return _NO_FACTS
    return _ARTIFACTS.keep(artifact_sha256, facts)


def _authored_paths(store: ObjectStore, artifact_sha256: str | None) -> tuple[str, ...]:
    """The LaTeX and Markdown sources a PDF is built from, as its source artifact lists them."""
    return _artifact_facts(store, artifact_sha256).paths


def document_source_paths(session: Session, store: ObjectStore, filename: str) -> tuple[str, ...] | None:
    """The authored sources of a Library PDF; None when the Library has no such PDF."""
    publication = session.get(Publication, filename)
    if publication is None:
        return None
    return _authored_paths(store, publication.source_artifact_sha256)


def _read_source(store: ObjectStore, row: SourceFile) -> str | None:
    try:
        raw = store.path(row.object_sha256).read_bytes()
    except OSError:
        return None
    if _sha256(raw) != row.sha256:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _canonical(session: Session, path: str) -> SourceFile | None:
    row = session.get(SourceFile, path)
    return None if row is None or row.deleted else row


def _pending_count(store: ObjectStore, row: SourceFile) -> int:
    key = (row.path, row.sha256)
    known = _PENDING.lookup(key)
    if known is not None:
        return known
    text = _read_source(store, row)
    if text is None:
        return 0
    if "agentProposedEdit" not in text and "thoughts:agent-proposal:" not in text:
        return _PENDING.keep(key, 0)
    return _PENDING.keep(key, len(parse(row.path, text).proposals))


def proposal_counts(session: Session, store: ObjectStore) -> dict[str, int]:
    """``{pdf filename: pending proposals}`` for every Library PDF that has any.

    A proposal in a source two PDFs are built from counts for both.
    """
    rows: dict[str, SourceFile | None] = {}
    counts: dict[str, int] = {}
    for publication in session.scalars(select(Publication).order_by(Publication.filename)):
        total = 0
        for path in _authored_paths(store, publication.source_artifact_sha256):
            if path not in rows:
                rows[path] = _canonical(session, path)
            row = rows[path]
            if row is not None:
                total += _pending_count(store, row)
        if total:
            counts[publication.filename] = total
    return counts


# ------------------------------------------------------------------ display

_TEX_UNESCAPES = (
    ("\\textbackslash{}", "\\"), ("\\textasciicircum{}", "^"), ("\\textasciitilde{}", "~"),
    ("\\{", "{"), ("\\}", "}"), ("\\%", "%"), ("\\$", "$"), ("\\&", "&"), ("\\#", "#"), ("\\_", "_"),
)


def readable_explanation(path: str, explanation: str) -> str:
    """The explanation as a person reads it: the writer's escape table reversed (spec 3.4)."""
    text = explanation
    if source_format(path) == "tex":
        out, at = [], 0
        while at < len(text):
            for escaped, plain in _TEX_UNESCAPES:
                if text.startswith(escaped, at):
                    out.append(plain)
                    at += len(escaped)
                    break
            else:
                out.append(text[at])
                at += 1
        text = "".join(out)
    return text.strip()


def _diff_token():
    # The words the build compares when it marks a proposal's changed words in the PDF
    # (review_source_staging.SourceScanner.changed_ranges), so both show the same changes.
    from .renderer_tools.review_source_staging import DIFF_TOKEN

    return DIFF_TOKEN


def word_changes(original: str, replacement: str) -> list[dict[str, str]]:
    """The replacement word by word against the original: ``[{"op", "text"}]``.

    ``op`` is ``same`` (in both; the replacement's spacing), ``removed`` (only in the original)
    or ``added`` (only in the replacement). Joining ``same`` and ``added`` texts gives the
    replacement; ``same`` and ``removed`` give the original's words.
    """
    token = _diff_token()
    old = list(token.finditer(original))
    new = list(token.finditer(replacement))
    segments: list[dict[str, str]] = []

    def emit(op: str, text: str) -> None:
        if not text:
            return
        if segments and segments[-1]["op"] == op:
            segments[-1]["text"] += text
        else:
            segments.append({"op": op, "text": text})

    if len(old) + len(new) > MAX_DIFF_TOKENS or not old or not new:
        emit("removed", original)
        emit("added", replacement)
        return segments

    def new_at(j: int) -> int:
        return new[j].start() if j < len(new) else len(replacement)

    def old_at(i: int) -> int:
        return old[i].start() if i < len(old) else len(original)

    emit("same", replacement[:new_at(0)])
    matcher = difflib.SequenceMatcher(None, [m.group() for m in old], [m.group() for m in new], autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            emit("same", replacement[new_at(j1):new_at(j2)])
            continue
        if i1 < i2:
            # A deletion keeps the space after the removed words, so they do not run into the next one.
            end = old[i2 - 1].end() if j1 < j2 else old_at(i2)
            emit("removed", original[old[i1].start():end])
        if j1 < j2:
            emit("added", replacement[new[j1].start():new[j2 - 1].end()])
            emit("same", replacement[new[j2 - 1].end():new_at(j2)])
    return segments


def _conversations(session: Session) -> dict[str, dict[str, str]]:
    """Linked agent conversations (agent-conversations.md) by conversation ID: the latest record."""
    found: dict[str, dict[str, Any]] = {}
    for row in session.scalars(select(Entity).where(
            Entity.entity_type == "agent_conversation", Entity.deleted.is_(False))):
        payload = row.payload if isinstance(row.payload, dict) else {}
        conversation = payload.get("conversation_id")
        if not isinstance(conversation, str) or payload.get("removed") is True:
            continue
        stamp = str(payload.get("last_active_at") or "")
        if conversation in found and str(found[conversation].get("last_active_at") or "") >= stamp:
            continue
        found[conversation] = payload
    return {
        conversation: {
            key: value for key, value in (
                ("title", payload.get("title")), ("session_name", payload.get("session_name")),
                ("agent", payload.get("agent")), ("device_name", payload.get("device_name")),
            ) if isinstance(value, str) and value
        }
        for conversation, payload in found.items()
    }


def _partner_hint(session: Session, partner: str) -> str | None:
    row = session.get(Entity, ("proposal", "proposals", partner))
    payload = row.payload if row is not None and not row.deleted and isinstance(row.payload, dict) else {}
    hinted = payload.get("source_file")
    return hinted if isinstance(hinted, str) and payload.get("status", "pending") == "pending" else None


def document_proposals(session: Session, store: ObjectStore, filename: str) -> dict[str, Any]:
    """The answer of ``GET /v1/agent-proposals?filename=`` (protocol/web-proposals.md 2)."""
    publication = session.get(Publication, filename)
    if publication is None:
        raise DecisionRefused(DOCUMENT_NOT_FOUND, f"{filename} is not in the Library")
    facts = _artifact_facts(store, publication.source_artifact_sha256)
    paths = facts.paths
    conversations: dict[str, dict[str, str]] | None = None
    sources: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    for path in paths:
        row = _canonical(session, path)
        if row is None:
            continue
        text = _read_source(store, row)
        if text is None:
            continue
        parsed = parse(path, text)
        sources.append({"path": path, "sha256": row.sha256, "revision": row.revision,
                        "format": source_format(path), "pending": len(parsed.proposals)})
        if not parsed.proposals and not parsed.issues:
            continue
        hashes = wrappers(path, text)
        for proposal in parsed.proposals:
            if conversations is None:
                conversations = _conversations(session)
            wrapper_sha256, line = hashes[proposal.id]
            entry: dict[str, Any] = {
                "id": proposal.id,
                "source_file": path,
                "source_sha256": row.sha256,
                "wrapper_sha256": wrapper_sha256,
                "line": line,
                "created_at": proposal.created_at,
                "conversation_id": proposal.conversation_id,
                "explanation": proposal.explanation,
                "explanation_text": readable_explanation(path, proposal.explanation),
                "original": proposal.original,
                "replacement": proposal.replacement,
                "words": word_changes(proposal.original, proposal.replacement),
            }
            if proposal.conversation_url and valid_conversation_url(proposal.conversation_url):
                entry["conversation_url"] = proposal.conversation_url
            conversation = conversations.get(proposal.conversation_id)
            if conversation:
                entry["conversation"] = conversation
            # Where the published PDF shows it, only while it shows exactly this replacement.
            shown = facts.places.get(proposal.id)
            if shown is not None and shown[0] == _sha256(proposal.replacement.encode("utf-8")):
                entry["places"] = shown[1]
            partner = move_partner(proposal.id)
            if partner is not None:
                entry["move"] = {
                    "half": proposal.id.rsplit(".", 1)[1],
                    "partner_id": partner,
                    "partner_source": path if partner in parsed.by_id() else _partner_hint(session, partner),
                }
            proposals.append(entry)
        for issue in parsed.issues:
            issues.append({"code": issue.code, "id": issue.id, "source_file": path,
                           "line": text.count("\n", 0, issue.start) + 1})
    return {"filename": filename, "pdf_sha256": publication.object_sha256, "sources": sources,
            "proposals": proposals, "issues": issues}


# ------------------------------------------------------------------ decisions

def request_payload(filename: str, action: str, proposals: list[dict[str, str]]) -> dict[str, Any]:
    """The stored decision request; its key order is fixed (REQUEST_PREFIX)."""
    return {
        "kind": REQUEST_KIND,
        "schema_version": 1,
        "filename": filename,
        "action": action,
        "proposals": [
            {key: proposal[key] for key in ("id", "source_file", "source_sha256", "wrapper_sha256")}
            for proposal in proposals
        ],
    }


def request_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def prepare_decision(session: Session, store: ObjectStore, filename: str,
                     proposals: list[dict[str, str]]) -> None:
    """Refuses (``DecisionRefused``) unless every named proposal is pending, unchanged, in a
    source of ``filename`` exactly as the list showed it. Writes nothing."""
    paths = document_source_paths(session, store, filename)
    if paths is None:
        raise DecisionRefused(DOCUMENT_NOT_FOUND, f"{filename} is not in the Library")
    authored = set(paths)
    expected: dict[str, str] = {}
    for proposal in proposals:
        path = proposal["source_file"]
        if path not in authored:
            raise DecisionRefused(NOT_IN_DOCUMENT, f"{proposal['id']} is not in a source of {filename}")
        if expected.setdefault(path, proposal["source_sha256"]) != proposal["source_sha256"]:
            raise DecisionRefused(SOURCE_CHANGED, f"{path} is named in two versions")
    texts: dict[str, str] = {}
    for path, sha256 in expected.items():
        row = _canonical(session, path)
        if row is None or row.sha256 != sha256:
            raise DecisionRefused(SOURCE_CHANGED, f"{path} changed after the proposals were loaded")
        text = _read_source(store, row)
        if text is None:
            raise DecisionRefused(SOURCE_CHANGED, f"{path} cannot be read")
        texts[path] = text
    for proposal in proposals:
        path = proposal["source_file"]
        current = wrappers(path, texts[path]).get(proposal["id"])
        if current is None:
            from .proposal_syntax import selected_proposals

            selected_proposals(path, texts[path], [proposal["id"]])  # raises with the spec's code
            raise DecisionRefused(SOURCE_CHANGED, f"{proposal['id']} is no longer pending")
        if current[0] != proposal["wrapper_sha256"]:
            raise DecisionRefused(SOURCE_CHANGED, f"{proposal['id']} changed after it was loaded")


def load_decision_request(store: ObjectStore, identity: str) -> dict[str, Any] | None:
    """A stored decision request named by a resolution's ``bundle_id``; None for anything else."""
    try:
        path = store.path(identity)
        with path.open("rb") as stream:
            if stream.read(len(REQUEST_PREFIX)) != REQUEST_PREFIX:
                return None
        raw = path.read_bytes()
    except (OSError, ValueError):
        return None
    if _sha256(raw) != identity:
        raise AgentProposalError("decision request failed its identity check")
    request = json.loads(raw)
    if request.get("kind") != REQUEST_KIND or request.get("schema_version") != 1:
        return None
    return request


def enqueue_decision(session: Session, store: ObjectStore, device_id: str, request) -> Any:
    """Stores a ``WebProposalDecisionRequest`` as a server-applied resolution job, or returns the
    job a retry of the same request made. Raises ``DecisionRefused``, ``ProposalRefused`` or
    ``sources.DeviceSequenceAssigned``; writes nothing then."""
    from .models import AgentProposalResolution
    from .sources import DeviceSequenceAssigned

    action = "accept" if request.action == "accept" else "disregard"
    proposals = [proposal.model_dump() for proposal in request.proposals]
    raw = request_bytes(request_payload(request.filename, action, proposals))
    identity = _sha256(raw)
    existing = session.get(AgentProposalResolution, request.operation_id)
    if existing is not None:
        if (existing.device_id != device_id or existing.bundle_id != identity
                or existing.action != action or existing.undo_of is not None):
            raise DecisionRefused(REQUEST_CONFLICT, "this operation ID was used for another decision")
        return existing
    if session.scalar(select(AgentProposalResolution.id).where(
            AgentProposalResolution.device_id == device_id,
            AgentProposalResolution.device_sequence == request.device_sequence)) is not None:
        raise DeviceSequenceAssigned(request.device_sequence)
    from .models import Operation

    if session.scalar(select(Operation.server_sequence).where(
            Operation.device_id == device_id, Operation.device_sequence == request.device_sequence)) is not None:
        raise DeviceSequenceAssigned(request.device_sequence)
    prepare_decision(session, store, request.filename, proposals)
    store.put_bytes(session, raw, "application/vnd.thoughts.web-proposal-decision+json", expected_sha256=identity)
    job = AgentProposalResolution(
        id=request.operation_id,
        device_id=device_id,
        device_sequence=request.device_sequence,
        bundle_id=identity,
        action=action,
        proposal_ids=[proposal["id"] for proposal in proposals],
        request_sha256=_sha256(request_bytes({"operation_id": request.operation_id, "request": identity})),
        status="queued",
        result_json={},
        attempts=0,
    )
    session.add(job)
    session.commit()
    return job

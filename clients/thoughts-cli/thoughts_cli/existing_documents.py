# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Existing files as Library documents (``add-document``): the request checks and the folder lookup, without I/O.

The desktop's Manage documents (Library > right-click a Project > Manage documents...)
lists every Markdown file and every complete LaTeX file of the Project's folders and
ticks the ones the Project builds. A ticked row is a declaration of the Project's
manifest with ``included`` true; an unticked one is either a file the manifest does not
declare or a declaration with ``included`` false. add-document ticks one row, as the
desktop does after the next Sync, without writing the file:

- a file the manifest does not declare: the Library-project action ``include_source``
  (``source_file``, ``new_document_id``; the identity a removed document had when the
  Project lists one in ``removed_identities``, as the desktop reuses it), which the
  server checks (a regular file of one of the Project's folders, kept by its
  .ThoughtIgnore, a .tex with \\documentclass and \\begin{document} or a .md/.markdown
  file) and refuses with its own text, e.g. "Choose a complete LaTeX document with a
  document class";
- a declared document that is unpublished: ``set_document_published`` true.

Either way the document's PDF gets its build inputs first (build_inputs.py), since a
published document without them stops every build of the Library; when Thoughts cannot
give them, nothing is changed. An optional name titles it (``rename_document``).

client.py does the reading and the Project changes; this module checks the request
before anything is read and finds the file's folder in the Project's manifest.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from . import build_inputs, documents
from .authoring import AuthoringRefused, _valid_uuid

ADD_DOCUMENT = "add-document"
FIELDS = frozenset({"command", "project", "source", "name", "conversation_id", "request_id"})
REQUIRED = frozenset({"command", "project", "source", "request_id"})
MAX_SOURCE = 1024


@dataclass(frozen=True)
class AddRequest:
    project: str
    source: str  # docs-root-relative
    name: str | None
    conversation_id: str | None
    request_id: str
    format: str  # "markdown" or "latex"


def source_problem(source: Any) -> str:
    """Why source cannot name a document's file (a docs-root path), or ""."""
    if not isinstance(source, str) or not source:
        return "source must be the file's path in the Library, e.g. docs-x/markdown/source/notes.md."
    if len(source) > MAX_SOURCE:
        return f"source must be at most {MAX_SOURCE} characters."
    if any(ord(character) < 32 or ord(character) == 127 for character in source) or "\\" in source:
        return "source may not contain control characters or backslashes."
    candidate = PurePosixPath(source)
    if candidate.is_absolute() or any(part in {"", ".", ".."} for part in source.split("/")) \
            or candidate.as_posix() != source:
        return "source must be a path relative to the Library (no leading /, '.' or '..' segments)."
    if candidate.suffix.lower() not in documents.FORMATS:
        return "Only Markdown (.md, .markdown) and LaTeX (.tex) files can be documents."
    return ""


def validate(request: Any) -> AddRequest:
    """Every check that needs no server: the fields and the path."""
    if not isinstance(request, dict) or request.get("command") != ADD_DOCUMENT:
        raise documents.invalid("The request must be an add-document JSON object.")
    for key in request:
        if key not in FIELDS:
            raise documents.invalid(f"Unexpected request field: {key}")
    for key in sorted(REQUIRED):
        if not isinstance(request.get(key), str):
            raise documents.invalid(f"Missing or invalid text field: {key}")
    for key in ("name", "conversation_id"):
        if key in request and request[key] is not None and not isinstance(request[key], str):
            raise documents.invalid(f"Invalid text field: {key}")
    if not _valid_uuid(request["request_id"]):
        raise documents.invalid("Provide a lowercase UUID request_id.")
    conversation_id = request.get("conversation_id")
    if conversation_id is not None and not _valid_uuid(conversation_id):
        raise documents.invalid("conversation_id must be a lowercase UUID.")
    project = request["project"]
    if not project.strip() or len(project) > documents.MAX_PROJECT or any(ord(c) < 32 for c in project):
        raise documents.invalid("project must be a Library Project's id or exact name.")
    name = request.get("name")
    if name is not None and (not name.strip() or len(name) > documents.MAX_NAME or any(ord(c) < 32 for c in name)):
        raise documents.invalid(f"name must be 1 to {documents.MAX_NAME} characters without line breaks.")
    if problem := source_problem(request["source"]):
        raise documents.invalid(problem)
    fmt = documents.FORMATS[PurePosixPath(request["source"]).suffix.lower()]
    return AddRequest(project=project, source=request["source"], name=name.strip() if name is not None else None,
                      conversation_id=conversation_id, request_id=request["request_id"], format=fmt)


def project_folders(project: dict[str, Any]) -> list[str]:
    """The Project's folders as its manifest lists them: its default folder, then its connected docs-* folders."""
    default = build_inputs.configured_default_folder(project)
    configuration = project.get("project_configuration") or {}
    connected = [item["path"] for item in configuration.get("source_folders") or []
                 if isinstance(item, dict) and isinstance(item.get("path"), str)
                 and build_inputs.CONNECTED_FOLDER.fullmatch(item["path"])
                 and item.get("folder_id") != configuration.get("default_folder_id")]
    return ([default] if default else []) + connected


def check_folder(project: dict[str, Any], source: str) -> str:
    """The folder of the Project that holds source; refused when it is in none (naming them)."""
    name = project.get("name")
    if build_inputs.configured_default_folder(project) is None:
        raise build_inputs.unsupported(
            f"The Project {name!r} has no Project manifest yet; add its documents in the Mac's Manage documents.")
    folders = project_folders(project)
    folder = next((item for item in folders if source.startswith(item + "/")), None)
    if folder is None:
        listed = ", ".join(folders)
        raise AuthoringRefused("not_in_project", f"{source} is in none of the Project {name!r}'s folders "
                               f"({listed}); only a file of one of them can be one of its documents.", source=source)
    return folder

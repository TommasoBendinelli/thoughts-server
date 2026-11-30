# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Shared Projects between two Libraries: a server-side linked copy (protocol/project-links.md).

The owner's Library A keeps the Project; the member's Library B holds a live replica with the
same Project ID, paths, document IDs and PDF filenames. The link service compares, per path,
A's current version, B's current version and the base (the last version of A that B took in)
and writes each Library through its ordinary source functions, exactly as a client device
would: B's changes are published to A against the base (A merges or records a conflict), A's
versions are installed in B when B has nothing unpublished. Because states are compared rather
than events replayed, a change is copied once and never echoes back; operation IDs derived from
the exact versions make every retry answer ``duplicate``.

This module is the one documented crossing between Libraries (deploy/fedora/LIBRARIES.md). It
also holds the hooks the member's Library applies to its own writes: a member may change the
replica as the owner changes the Project (3, since 26 November 2026), removing it leaves the share
(9.2), and moving its documents or folders to another Project is refused.
"""

from __future__ import annotations

import contextvars
import copy
import hashlib
import json
import logging
import subprocess
import tempfile
import threading
import time
import uuid
import weakref
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from sqlalchemy import event, func, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session

from .auth import internal_token_hash
from .config import Settings
from .models import (
    BuildInputSnapshot,
    Device,
    DocumentIdentity,
    Entity,
    ObjectRecord,
    Operation,
    ProjectLink,
    ProjectLinkPath,
    Publication,
    SourceConflict,
    SourceFile,
    WebLogin,
    utc_now,
)
from .object_store import ObjectStore
from .sources import SourceApplyError, SourceInfrastructureError

LOG = logging.getLogger("thoughts.project_links")

CAPABILITY = "project_links_v1"
OWNER, MEMBER = "owner", "member"
SEEDING, ACTIVE, ENDED, FROZEN = "seeding", "active", "ended", "frozen"
LIVE = (SEEDING, ACTIVE)
PROJECT_RECORD = "library_project"
# Library-project actions that move documents or folders between Projects: refused on a replica when
# they would take something out of it (protocol/project-links.md 3).
MOVE_ACTIONS = frozenset(
    {"move_document", "move_source_document", "plan_move_source_document", "move_source"}
)
# Why a member's link ends when they remove the replica (9.2).
LEAVE = "leave"
# Since 29 Nov 2026 a Project is shared with several people at once, one link per person, the owner's
# Library the hub (16). How many people one Project is shared with at most: every link compares the
# whole Project after each change of the owner's Library.
MEMBER_LIMIT = 20
# Fields of the Project record that are personal: never copied, kept in each Library.
PERSONAL_RECORD_FIELDS = frozenset({"review_kind"})
# Rows of project_link_paths that are not source paths (12): the base of the Project record and of
# each imported PDF. No source path starts with this prefix.
LINK_STATE_PREFIX = "thoughts-link:"
RECORD_STATE = LINK_STATE_PREFIX + PROJECT_RECORD
PDF_STATE = LINK_STATE_PREFIX + "pdf/"
# One row per comment of the Project's documents (15): its base is the comment both Libraries last had.
COMMENT_STATE = LINK_STATE_PREFIX + "comment/"
COMMENT_CAPABILITY = "project_link_comments_v1"
# Fields of a comment that each Library's server sets: never compared, never copied (15).
SERVER_COMMENT_FIELDS = frozenset(
    {
        "revision",
        "content_updated_at",
        "linking",
        "source_removal",
        "shared_author",
        "deletion_reason",
        "document_deletion",
        "source_deletion",
        "_source_submission_sha256",
        # Where the comment sits on this Library's own PDF of a Project (reading_migration).
        "pdf_placement",
        # A build's placement fields, which a comment record never keeps (comment_records).
        "locations",
        "source_file",
        "source_line",
        "source_sha256",
        "review_correspondence",
    }
)
# Fields a copy takes from the other Library when it is made and then keeps for itself: the
# placement each Library derives from its own sources, the fixed creation facts, and the stamps
# of each write, which come from the side whose change is copied.
LOCAL_COMMENT_FIELDS = frozenset(
    {"scope", "source_authority", "created_at", "legacy_parent_id", "updated_at", "origin_id"}
)
# One row per shared document comment of the Project's documents, those made with "Comment…"
# (document feedback, 15.5): its base is the record both Libraries last had.
FEEDBACK_STATE = LINK_STATE_PREFIX + "feedback/"
FEEDBACK_CAPABILITY = "project_link_feedback_comments_v1"
FEEDBACK_COLLECTION = "document-feedback"
# The kinds of document feedback the link shares (document-feedback.md 9): another comment. Likes and
# dislikes (no kind), questions, drawings and text boxes stay in each Library. A record the link
# shares stays shared when an edit changes its kind.
SHARED_FEEDBACK_KINDS = frozenset({"other"})
# Fields of a feedback record each Library keeps for itself (15.5): its own revision count, the
# server-set shared_author, the anchor and creation facts fixed by the first write (document-feedback.md
# 3), which a new copy takes from the other Library, the stamps of each write, which come from
# the side whose change is copied, and the star (document-feedback.md 14), which stays with the person
# who gave it: a new copy has none.
LOCAL_FEEDBACK_FIELDS = frozenset(
    {
        "revision",
        "shared_author",
        "starred",
        "anchor",
        "view",
        "created_at",
        "created_origin_id",
        "updated_at",
        "origin_id",
    }
)
# Fields of a feedback record merged as one (15.5): which kind of comment it is, whether it is deleted.
FEEDBACK_FIELD_GROUPS = (("polarity", "kind"), ("deleted", "deleted_at"))
SHA256_TEXT = frozenset("0123456789abcdef")
# A retired proposal's status -> the claim action that decides it the same way (agent-proposals.md 10.4).
CLAIM_ACTIONS = {
    "accepted": "accept",
    "rejected": "reject",
    "decided_in_parts": "partial",
    "withdrawn": "withdraw",
}
CLAIM_ORIGIN = "project_link"
PROVENANCE_PREFIX = "project-link:"
OPEN_CONFLICTS = ("unresolved", "duplicate")
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
NAMESPACE = uuid.UUID("6b1f4c2e-93d5-4b8a-a0b7-2f4c9e1d7a35")
TEXT_SOURCES = (".tex", ".md", ".markdown")
SOURCE_MEDIA_TYPE = "text/x-tex; charset=utf-8"
PUBLICATION_BATCH = 500
# Records read at once by their IDs (a bound list of parameters).
RECORD_BATCH = 500
POLL_SECONDS = 0.25
FULL_SECONDS = 30.0
DISCOVERY_SECONDS = 2.0
RENDER_SPACING_SECONDS = 2.0


WRITE_ERRORS = (SourceApplyError, SourceInfrastructureError, ValueError, IntegrityError, OSError)


class ProjectLinkError(ValueError):
    """A link could not be made, ended or audited (the administrator's commands)."""

    def __init__(self, error_code: str, detail: str, **details):
        super().__init__(detail)
        self.error_code = error_code
        self.details = details

    def as_dict(self) -> dict:
        return {"error_code": self.error_code, "detail": str(self), **self.details}


class ProjectLinkRefused(SourceApplyError):
    """A member's change the replica refuses (protocol/project-links.md 3)."""

    error_code = "project_link_owner_only"


# ------------------------------------------------------------------ hooks of the source functions

_FORWARDING: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "project_link_forwarding", default=None
)
_WAKE = threading.Event()
_WAKE_KEY = "project_link_wake_after_commit"
_TABLES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


@contextmanager
def forwarding(device_id: str, provenance: dict[str, str]) -> Iterator[None]:
    """Writes of ``device_id`` in this context come from the other Library: stamp, never refuse."""
    token = _FORWARDING.set({"device_id": device_id, "provenance": provenance})
    try:
        yield
    finally:
        _FORWARDING.reset(token)


def notify_write() -> None:
    """A source write of this process: the link service compares at once."""
    _WAKE.set()


def _notify_after_commit(operation: Operation) -> None:
    """Wake the link service once the transaction that holds ``operation`` has committed.

    Woken at the flush instead, the service read the Library before the write was visible
    (on PostgreSQL a source write commits well after its operation is flushed), found
    nothing new, and the change waited for the next poll.
    """
    session = object_session(operation)
    if session is None:
        notify_write()
        return
    if session.info.get(_WAKE_KEY):
        return
    session.info[_WAKE_KEY] = True

    def committed(committed_session: Session) -> None:
        committed_session.info.pop(_WAKE_KEY, None)
        notify_write()

    event.listen(session, "after_commit", committed, once=True)


def stamp_operation(operation: Operation) -> None:
    """Give a forwarded operation its provenance (4.2) and wake the link service after the commit."""
    _notify_after_commit(operation)
    context = _FORWARDING.get()
    if context is None or operation.device_id != context["device_id"]:
        return
    provenance = context["provenance"].get(operation.entity_id) or context["provenance"].get("*")
    if provenance:
        operation.provenance = provenance


def _has_link_tables(session: Session) -> bool:
    """Whether this database has the project_links table (a positive answer is remembered)."""
    bind = session.get_bind()
    engine = getattr(bind, "engine", bind)
    try:
        if _TABLES.get(engine):
            return True
    except TypeError:
        pass
    present = inspect(session.connection()).has_table("project_links")
    if present:
        with suppress(TypeError):
            _TABLES[engine] = True
    return present


def _member_links(session: Session) -> list[ProjectLink]:
    if not _has_link_tables(session):
        return []
    return list(
        session.scalars(select(ProjectLink).where(ProjectLink.role == MEMBER, ProjectLink.status.in_(LIVE)))
    )


def _shared(payload: dict | None) -> dict:
    """A Project record's payload without its personal fields: what the link copies (2)."""
    return {
        key: value for key, value in copy.deepcopy(payload or {}).items() if key not in PERSONAL_RECORD_FIELDS
    }


def _personal(payload: dict | None) -> dict:
    return {
        key: copy.deepcopy(value) for key, value in (payload or {}).items() if key in PERSONAL_RECORD_FIELDS
    }


_MISSING = object()
_UNREAD = object()


def merge_records(base: dict, owner: dict, member: dict) -> dict:
    """Three-way merge of the Project record's shared fields (2): a field one side changed takes that
    side's value; lists both changed keep what either added and drop what either removed; anything
    else both changed keeps the owner's value."""
    result = {}
    for key in list(owner) + [key for key in member if key not in owner]:
        merged = _merge_field(base.get(key, _MISSING), owner.get(key, _MISSING), member.get(key, _MISSING))
        if merged is not _MISSING:
            result[key] = merged
    return result


def _merge_field(base, owner, member):
    if owner == member or member == base:
        return owner
    if owner == base:
        return member
    if isinstance(owner, dict) and isinstance(member, dict):
        return merge_records(base if isinstance(base, dict) else {}, owner, member)
    if isinstance(owner, list) and isinstance(member, list):
        earlier = base if isinstance(base, list) else []
        return [item for item in owner if item in member or item not in earlier] + [
            item for item in member if item not in earlier and item not in owner
        ]
    return owner


def _project_name(session: Session, project_id: str) -> str:
    record = session.get(Entity, (PROJECT_RECORD, "library", project_id))
    name = (record.payload or {}).get("name") if record is not None else None
    return str(name or project_id)


def guard_member_write(
    session: Session, store: ObjectStore, device_id: str, path: str, before: bytes | None, after: bytes | None
) -> None:
    """Refuse deleting a replica's Project configuration as a source (protocol/project-links.md 3).

    Called by the source functions before a change is saved: ``before`` is the canonical
    content (None when absent), ``after`` the content the change leaves (None for a deletion).
    Every other write of the member's devices is the member's to make (26 Nov 2026) and reaches
    the owner. A Project is removed with the Library-project action, which for a member ends the
    share (9.2); the configuration deleted on its own would remove the owner's Project instead.
    """
    if after is not None:
        return
    from . import project_configuration as pc

    if not pc.is_manifest_path(path):
        return
    links = _member_links(session)
    if not links:
        return
    context = _FORWARDING.get()
    if context is not None and context["device_id"] == device_id:
        return
    if device_id in {link.device_id for link in links}:
        return
    for link in links:
        if path in pc.manifest_paths(link.project_id):
            raise ProjectLinkRefused(
                f"“{_project_name(session, link.project_id)}” is shared with you by {link.owner_username}: "
                "its Project configuration cannot be deleted on its own. Remove the Project to stop "
                "sharing it; nothing is removed from their Library."
            )


def _leave(link: ProjectLink) -> None:
    """The member removes the replica: the share ends (9.2); the caller's transaction removes the copy."""
    now = utc_now()
    link.status = FROZEN
    link.ended_at = now
    link.end_reason = LEAVE
    link.updated_at = now


def member_project_action(session: Session, request: dict) -> None:
    """What a Library-project action on a replica means in the member's Library (protocol/project-links.md 3).

    The member makes every change the owner makes, and the link copies it to the owner. Two
    exceptions: removing the replica leaves the share (the link ends with ``leave`` in this
    transaction; nothing is removed from the owner's Library), and moving a document or folder of
    the replica to another Project is refused, since the link would remove it from the owner's
    Project.
    """
    links = _member_links(session)
    if not links:
        return
    key = request.get("project_id")
    link = next((item for item in links if item.project_id == key), None) if isinstance(key, str) else None
    if link is None:
        return
    action = request.get("action")
    if action == "remove":
        _leave(link)
        session.flush()
        return
    if action in MOVE_ACTIONS and request.get("destination_project_id") != key:
        raise ProjectLinkRefused(
            f"“{_project_name(session, key)}” is shared with you by {link.owner_username}: moving its "
            f"documents or folders to another Project would remove them from {link.owner_username}'s "
            "Project too. Move them within the Project, or remove them from it."
        )


# ------------------------------------------------------------------ Libraries and versions


@dataclass
class LibraryHandle:
    """One Library as the link service sees it: its settings, sessions and object store."""

    library_id: str
    settings: Settings
    session_factory: Callable[[], Session]
    store: ObjectStore
    closer: Callable[[], None] | None = None

    @property
    def worktree(self) -> Path:
        return self.settings.worktree_root

    @property
    def docs(self) -> Path:
        return self.settings.docs_root or self.settings.worktree_root

    def session(self) -> Session:
        return self.session_factory()

    def close(self) -> None:
        if self.closer is not None:
            self.closer()


def open_handles(libraries: list[Settings]) -> dict[str, LibraryHandle]:
    """Handles with their own database connections (the administrator's commands)."""
    from .database import Database

    handles = {}
    for settings in libraries:
        settings.ensure_directories()
        database = Database(settings.database_url)
        database.create_schema()
        handles[settings.library_id] = LibraryHandle(
            settings.library_id,
            settings,
            database.session_factory,
            ObjectStore(settings.object_root),
            database.close,
        )
    return handles


def close_handles(handles: dict[str, LibraryHandle]) -> None:
    for handle in handles.values():
        handle.close()


@dataclass(frozen=True)
class Version:
    """One Library's version of one path."""

    path: str
    present: bool
    sha256: str
    revision: int
    object_sha256: str
    operation_id: str
    updated_at: datetime | None
    row: bool

    @property
    def key(self) -> tuple[bool, str | None]:
        return (self.present, self.sha256 if self.present else None)


def _absent(path: str) -> Version:
    return Version(path, False, EMPTY_SHA256, 0, EMPTY_SHA256, "", None, False)


def _version(row: SourceFile | None, path: str) -> Version:
    if row is None:
        return _absent(path)
    present = not row.deleted
    return Version(
        row.path,
        present,
        row.sha256 if present else EMPTY_SHA256,
        row.revision,
        row.object_sha256,
        row.operation_id,
        row.updated_at,
        True,
    )


def _versions(session: Session, folders: list[str]) -> dict[str, Version]:
    result = {}
    for folder in folders:
        for row in session.scalars(
            select(SourceFile).where(SourceFile.path.startswith(folder + "/", autoescape=True))
        ):
            result[row.path] = _version(row, row.path)
    return result


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _iso(value: datetime | None) -> str:
    moment = _utc(value) or datetime(1970, 1, 1, tzinfo=UTC)
    return moment.isoformat().replace("+00:00", "Z")


def _uuid(*parts) -> str:
    return str(uuid.uuid5(NAMESPACE, json.dumps([str(part) for part in parts], separators=(",", ":"))))


def _ensure_device(session: Session, device_id: str, name: str) -> None:
    if session.get(Device, device_id) is None:
        session.add(Device(id=device_id, name=name[:255], enabled=False, token_hash=internal_token_hash()))
        session.flush()


def _next_sequence(session: Session, device_id: str) -> int:
    from .operations import latest_device_sequence

    return latest_device_sequence(session, device_id) + 1


def _copy_object(
    source: LibraryHandle,
    destination: LibraryHandle,
    session: Session,
    sha256: str,
    media_type: str | None = None,
) -> ObjectRecord:
    """Copy one object, verified by its SHA-256, into ``destination``'s store.

    ``session`` is the destination's.
    """
    record = session.get(ObjectRecord, sha256)
    if record is not None and destination.store.matches(sha256, record.size_bytes):
        return record
    if media_type is None:
        with source.session() as source_session:
            origin = source_session.get(ObjectRecord, sha256)
            media_type = origin.media_type if origin is not None else "application/octet-stream"
    with source.store.open(sha256) as stream:
        return destination.store.put_stream(session, stream, media_type, expected_sha256=sha256)


def _read(handle: LibraryHandle, sha256: str) -> bytes:
    return handle.store.path(sha256).read_bytes()


def _usernames(handle: LibraryHandle) -> list[str]:
    with handle.session() as session:
        if not inspect(session.connection()).has_table("web_logins"):
            return []
        return list(
            session.scalars(
                select(WebLogin.username).where(WebLogin.enabled.is_(True)).order_by(WebLogin.username)
            )
        )


def member_library_for(handles: dict[str, LibraryHandle], username: str, owner_library: str) -> str:
    """The Library that holds ``username``, as the router finds it for a sign-in."""
    from .web_logins import normalize_username

    name = normalize_username(username)
    holders = [
        library for library, handle in handles.items() if name is not None and name in _usernames(handle)
    ]
    if len(holders) != 1:
        raise ProjectLinkError(
            "project_link_unknown_member",
            f"No single Library holds the username {username!r}"
            if not holders
            else f"The username {username!r} is in several Libraries ({', '.join(holders)})",
        )
    if holders[0] == owner_library:
        raise ProjectLinkError(
            "project_link_unknown_member", f"The username {username!r} belongs to the owner's own Library"
        )
    return holders[0]


def _resolve_project(session: Session, store: ObjectStore, project: str) -> dict:
    from . import project_configuration as pc

    values = pc.canonical_projects(session, store)
    for value in values:
        if value["id"] == project:
            return value
    named = [value for value in values if value["name"].casefold() == project.casefold()]
    if len(named) == 1:
        return named[0]
    raise ProjectLinkError(
        "project_link_unknown_project",
        f"No single Project {project!r} in this Library"
        if not named
        else f"Several Projects are called {project!r}; name it by its ID",
    )


def _link_device_id(link_id: str) -> str:
    return "thoughts-project-link-" + link_id.replace("-", "")[:12]


# ------------------------------------------------------------------ share, unshare, listing


def _collisions(owner: LibraryHandle, member: LibraryHandle, value: dict) -> list[dict]:
    """What of the Project the member's Library already has under the same name (9.1)."""
    from . import project_configuration as pc

    folders = [folder["path"] for folder in value["source_folders"]]
    filenames = {pc.declared_filename(value, document) for document in value["documents"]}
    document_ids = {document["document_id"] for document in value["documents"]}
    document_ids |= {folder["document_id"] for folder in value["source_folders"]}
    with owner.session() as session:
        record = session.get(Entity, (PROJECT_RECORD, "library", value["id"]))
        # The record's retired filenames hide those PDFs in every Library that holds the record.
        retired = set((record.payload or {}).get("retired_filenames", [])) if record is not None else set()
        source_paths = {
            path
            for path in session.scalars(
                select(DocumentIdentity.source_path).where(DocumentIdentity.document_id.in_(document_ids))
            )
            if path
        }
    found: list[dict] = []
    with member.session() as session:
        if session.get(Entity, (PROJECT_RECORD, "library", value["id"])) is not None:
            found.append({"kind": "project", "name": value["id"]})
        try:
            projects = pc.canonical_projects(session, member.store)
        except ValueError as error:
            found.append({"kind": "unreadable_projects", "name": str(error)})
            projects = []
        for other in projects:
            if other["id"] == value["id"]:
                found.append({"kind": "project", "name": other["id"]})
            elif other["name"].casefold() == value["name"].casefold():
                found.append({"kind": "project_name", "name": other["name"]})
            for folder in other["source_folders"]:
                if folder["path"] in folders:
                    found.append({"kind": "source_folder", "name": folder["path"]})
        for folder in folders:
            live = session.scalar(
                select(SourceFile.path)
                .where(
                    SourceFile.path.startswith(folder + "/", autoescape=True), SourceFile.deleted.is_(False)
                )
                .limit(1)
            )
            if live is not None:
                found.append({"kind": "source_folder", "name": folder})
            on_disk = member.docs / folder
            if on_disk.is_dir() and any(path.is_file() or path.is_symlink() for path in on_disk.rglob("*")):
                found.append({"kind": "folder_on_disk", "name": folder})
        for filename in sorted(filenames):
            if (
                session.get(Publication, filename) is not None
                or session.scalar(
                    select(DocumentIdentity.document_id).where(DocumentIdentity.filename == filename)
                )
                is not None
            ):
                found.append({"kind": "pdf_filename", "name": filename})
        for filename in sorted(retired - filenames):
            if session.get(Publication, filename) is not None:
                found.append({"kind": "retired_pdf_filename", "name": filename})
        for document_id in sorted(document_ids):
            if (
                session.get(DocumentIdentity, document_id) is not None
                or session.scalar(
                    select(Publication.filename).where(Publication.document_id == document_id).limit(1)
                )
                is not None
            ):
                found.append({"kind": "document_identity", "name": document_id})
        for path in sorted(source_paths):
            if session.scalar(
                select(DocumentIdentity.document_id).where(DocumentIdentity.source_path == path)
            ):
                found.append({"kind": "document_source", "name": path})
    unique = []
    for item in found:
        if item not in unique:
            unique.append(item)
    return unique


def _sandbox_refusal(owner: LibraryHandle, member: LibraryHandle) -> str | None:
    off = [handle.library_id for handle in (owner, member) if not handle.settings.sandbox_builds]
    if off:
        return (
            ("Libraries " if len(off) > 1 else "Library ")
            + ", ".join(off)
            + (
                " compile without the build sandbox (THOUGHTS_SANDBOX_BUILDS=false): the other person's "
                "documents would compile with the server account's full access"
            )
        )
    return None


def _live_links(session: Session, project_id: str) -> list[ProjectLink]:
    """This Library's live links of a Project: one per person it is shared with (owner), or the one
    that makes it a replica here (member)."""
    return list(
        session.scalars(
            select(ProjectLink)
            .where(ProjectLink.project_id == project_id, ProjectLink.status.in_(LIVE))
            .order_by(ProjectLink.created_at, ProjectLink.id)
        )
    )


def share_project(
    handles: dict[str, LibraryHandle],
    project: str,
    *,
    owner_library: str,
    member_username: str,
    owner_username: str | None = None,
    request_builds: bool = False,
) -> dict:
    """Link a Project of ``owner_library`` to the Library of ``member_username`` and seed it (9.1)."""
    if owner_library not in handles:
        raise ProjectLinkError("project_link_unknown_library", f"No enabled Library {owner_library!r}")
    owner = handles[owner_library]
    member_library = member_library_for(handles, member_username, owner_library)
    member = handles[member_library]
    from .web_logins import normalize_username

    member_username = normalize_username(member_username) or member_username
    with owner.session() as session:
        value = _resolve_project(session, owner.store, project)
        record = session.get(Entity, (PROJECT_RECORD, "library", value["id"]))
        if record is not None and record.deleted:
            raise ProjectLinkError("project_link_unknown_project", "The Project was removed")
        live = _live_links(session, value["id"])
        for link in live:
            session.expunge(link)
    if (refusal := _sandbox_refusal(owner, member)) is not None:
        raise ProjectLinkError("project_link_sandbox_off", refusal)
    replica = next((link for link in live if link.role != OWNER), None)
    if replica is not None:
        # No chains: the person a Project is shared with does not share it on (1).
        raise ProjectLinkError(
            "project_link_exists",
            f"The Project is itself a shared copy: {replica.owner_username} shared it with you, and only "
            "they can share it with others",
            link_id=replica.id,
        )
    # Several people at once (16): one link per person; the same person twice is refused.
    existing = next((link for link in live if link.member_library_id == member_library), None)
    if existing is not None and existing.status != SEEDING:
        raise ProjectLinkError(
            "project_link_exists",
            f"The Project is already shared with {existing.member_username}",
            link_id=existing.id,
            member_username=existing.member_username,
        )
    if existing is None and len(live) >= MEMBER_LIMIT:
        raise ProjectLinkError(
            "project_link_limit",
            f"The Project is shared with {len(live)} people, as many as one Project can be shared with. "
            "Stop sharing it with someone first.",
        )
    if existing is not None:
        # A share interrupted while it was seeded: completed now.
        link_id, owner_username, folders = existing.id, existing.owner_username, list(existing.folders or [])
    elif (resumed := _resume_link(owner, member, value, member_library)) is not None:
        # Shared again with the same person: their frozen copy follows the Project again, from the
        # versions both last had (9.4); nothing of theirs is replaced without a conflict.
        link_id, owner_username, folders = resumed
    else:
        collisions = _collisions(owner, member, value)
        if collisions:
            raise ProjectLinkError(
                "project_link_collision",
                "The member's Library already has parts of this Project under the same names",
                collisions=collisions,
            )
        if owner_username is None:
            names = _usernames(owner)
            owner_username = names[0] if len(names) == 1 else owner_library
        link_id = str(uuid.uuid4())
        folders = [folder["path"] for folder in value["source_folders"]]
    now = utc_now()
    # The owner's row first: an interrupted share is resumed from it, the member's row made then.
    for handle, role, peer in ((owner, OWNER, member_username), (member, MEMBER, owner_username)):
        with handle.session() as session:
            if session.get(ProjectLink, link_id) is not None:
                continue
            device_id = _link_device_id(link_id)
            _ensure_device(session, device_id, f"Shared Project link ({peer})")
            session.add(
                ProjectLink(
                    id=link_id,
                    project_id=value["id"],
                    role=role,
                    status=SEEDING,
                    owner_library_id=owner_library,
                    member_library_id=member_library,
                    owner_username=owner_username,
                    member_username=member_username,
                    device_id=device_id,
                    folders=list(folders),
                    blocked_folders=[],
                    created_at=now,
                    updated_at=now,
                )
            )
            session.commit()
    engine = LinkEngine(owner, member, link_id, request_builds=request_builds)
    report = engine.sync(seeding=True)
    for handle, status in ((owner, ACTIVE), (member, ACTIVE)):
        with handle.session() as session:
            row = session.get(ProjectLink, link_id)
            # A member who removed the copy while it was seeded has left (9.2): the link stays ended.
            if row.status == SEEDING:
                row.status = status
                row.updated_at = utc_now()
            session.commit()
    report = {key: item for key, item in report.items() if key != "status"}
    return {
        **report,
        "link_id": link_id,
        "project_id": value["id"],
        "name": value["name"],
        "owner_library": owner_library,
        "member_library": member_library,
        "member_username": member_username,
        "status": ACTIVE,
    }


def _resume_link(
    owner: LibraryHandle, member: LibraryHandle, value: dict, member_library: str
) -> tuple[str, str, list[str]] | None:
    """The ended link of this Project with ``member_library`` whose copy is still frozen there, made live
    again: (link_id, owner_username, folders). None when there is none."""
    with owner.session() as session:
        ended = session.scalar(
            select(ProjectLink)
            .where(
                ProjectLink.project_id == value["id"],
                ProjectLink.role == OWNER,
                ProjectLink.status == ENDED,
                ProjectLink.member_library_id == member_library,
            )
            .order_by(ProjectLink.created_at.desc())
            .limit(1)
        )
        if ended is None:
            return None
        link_id, owner_username = ended.id, ended.owner_username
    with member.session() as session:
        replica = session.get(ProjectLink, link_id)
        if replica is None or replica.role != MEMBER or replica.status != FROZEN:
            return None
    folders = [folder["path"] for folder in value["source_folders"]]
    now = utc_now()
    for handle in (owner, member):
        with handle.session() as session:
            row = session.get(ProjectLink, link_id)
            row.status = SEEDING
            row.ended_at = None
            row.end_reason = None
            row.folders = list(folders)
            row.updated_at = now
            session.commit()
    return link_id, owner_username, folders


def _find_link(
    handles: dict[str, LibraryHandle], project: str, owner_library: str, member_username: str, statuses=LIVE
) -> tuple[LibraryHandle, LibraryHandle, ProjectLink]:
    if owner_library not in handles:
        raise ProjectLinkError("project_link_unknown_library", f"No enabled Library {owner_library!r}")
    owner = handles[owner_library]
    from .web_logins import normalize_username

    name = normalize_username(member_username) or member_username
    with owner.session() as session:
        candidates = list(
            session.scalars(
                select(ProjectLink)
                .where(
                    ProjectLink.role == OWNER,
                    ProjectLink.member_username == name,
                    ProjectLink.status.in_(statuses),
                )
                .order_by(ProjectLink.created_at.desc())
            )
        )
        if not candidates:
            raise ProjectLinkError(
                "project_link_not_found", f"No link of this Library with {member_username!r}"
            )
        try:
            project_id = _resolve_project(session, owner.store, project)["id"]
        except ProjectLinkError:
            project_id = project
        chosen = [link for link in candidates if link.project_id == project_id]
        if not chosen:
            raise ProjectLinkError(
                "project_link_not_found", f"The Project {project!r} is not shared with {member_username!r}"
            )
        link = chosen[0]
    if link.member_library_id not in handles:
        raise ProjectLinkError(
            "project_link_unknown_library", f"No enabled Library {link.member_library_id!r}"
        )
    return owner, handles[link.member_library_id], link


def end_link(owner: LibraryHandle, member: LibraryHandle, link_id: str, reason: str) -> dict:
    """End a link: the owner's row ``ended``, the member's replica ``frozen`` (9.2)."""
    now = utc_now()
    for handle, status in ((owner, ENDED), (member, FROZEN)):
        with handle.session() as session:
            row = session.get(ProjectLink, link_id)
            if row is not None and row.status in LIVE:
                row.status = status
                row.ended_at = now
                row.end_reason = reason
                row.updated_at = now
                session.commit()
    return {"link_id": link_id, "status": ENDED, "member_status": FROZEN, "end_reason": reason}


def unshare_project(
    handles: dict[str, LibraryHandle],
    project: str,
    *,
    owner_library: str,
    member_username: str,
    reason: str = "revoke",
) -> dict:
    owner, member, link = _find_link(handles, project, owner_library, member_username)
    return {"project_id": link.project_id, **end_link(owner, member, link.id, reason)}


def listing(session: Session) -> dict:
    """``GET /v1/project-links``: this Library's links (9.3)."""
    if not _has_link_tables(session):
        return {"schema_version": 1, "links": []}
    links = []
    for row in session.scalars(select(ProjectLink).order_by(ProjectLink.created_at, ProjectLink.id)):
        if row.role == OWNER:
            open_conflicts = session.scalar(
                select(func.count())
                .select_from(ProjectLinkPath)
                .where(
                    ProjectLinkPath.link_id == row.id,
                    (ProjectLinkPath.owner_conflict_id.is_not(None))
                    | (ProjectLinkPath.member_conflict_id.is_not(None)),
                )
            )
        else:
            open_conflicts = 0
            for folder in row.folders or []:
                open_conflicts += (
                    session.scalar(
                        select(func.count())
                        .select_from(SourceConflict)
                        .where(
                            SourceConflict.path.startswith(folder + "/", autoescape=True),
                            SourceConflict.status.in_(OPEN_CONFLICTS),
                        )
                    )
                    or 0
                )
        links.append(
            {
                "link_id": row.id,
                "project_id": row.project_id,
                "role": row.role,
                "status": row.status,
                "peer_username": row.member_username if row.role == OWNER else row.owner_username,
                "created_at": _iso(row.created_at),
                "ended_at": _iso(row.ended_at) if row.ended_at else None,
                "end_reason": row.end_reason,
                "last_synced_at": _iso(row.last_synced_at) if row.last_synced_at else None,
                "last_error": row.last_error,
                "blocked_folders": list(row.blocked_folders or []),
                "open_conflicts": int(open_conflicts or 0),
            }
        )
    return {"schema_version": 1, "links": links}


# ------------------------------------------------------------------ the comparison


class _Unlinked(Exception):
    """The link is not live any more (ended, frozen, or the owner removed the Project)."""


class LinkEngine:
    """Compare and copy one link (protocol/project-links.md 4-6)."""

    def __init__(
        self, owner: LibraryHandle, member: LibraryHandle, link_id: str, *, request_builds: bool = False
    ):
        self.owner = owner
        self.member = member
        self.link_id = link_id
        self.request_builds = request_builds
        self.errors: dict[str, str] = {}
        self.stats: Counter = Counter()
        self.written: set[str] = set()
        self.taking_owner_state = False

    # ---------------------------------------------------------- entry point

    def sync(self, *, seeding: bool = False) -> dict:
        """One complete comparison; returns what it did."""
        self.errors, self.stats, self.written = {}, Counter(), set()
        try:
            link, value = self._live(seeding)
        except _Unlinked as reason:
            return {"status": "not_live", "reason": str(reason)}
        self.project_id = link.project_id
        self.owner_device = link.device_id
        with self.member.session() as session:
            member_row = session.get(ProjectLink, self.link_id)
            if member_row is None:
                raise ProjectLinkError("project_link_not_found", "The member's side of the link is not live")
            self.member_device = member_row.device_id
            # The member removed the replica, which ended the share on their side (9.2): the owner's
            # side ends too, and nothing of the removal is copied.
            reason = (member_row.end_reason or LEAVE) if member_row.status not in LIVE else None
            left = reason is None and self._member_removed(session)
        if reason is not None or (left and not seeding):
            reason = reason or LEAVE
            end_link(self.owner, self.member, self.link_id, reason)
            return {"status": "not_live", "reason": reason}
        if (refusal := _sandbox_refusal(self.owner, self.member)) is not None:
            self._finish(error="sandbox_off: " + refusal)
            return {"status": "suspended", "reason": "sandbox_off"}
        self.owner_username, self.member_username = link.owner_username, link.member_username
        self.taking_owner_state = left
        if left:
            # Shared again after the member had left by removing the copy (9.4): what is left of
            # it takes the owner's state, and nothing of it goes to the owner.
            self._take_owner_state(list(link.folders or []))
        folders, blocked = self._accept_folders(value)
        self.folders = folders
        self._copy_listed_pages(folders)
        for _ in range(4):
            if not self._sync_sources(folders, hold_manifest=bool(blocked), seeding=seeding):
                break
        try:
            value = self._owner_manifest()
        except _Unlinked:
            value = None
        if value is not None:
            self._sync_record()
            self._sync_imported_pdfs(value, blocked)
            # After the sources: a copied comment finds its source marker already there.
            # Comments (15) and document comments (15.5): neither stops the rest of the comparison.
            member_value = _UNREAD
            for name, compare, prefix in (
                ("comments", self._sync_comments, COMMENT_STATE),
                ("document comments", self._sync_feedback, FEEDBACK_STATE),
            ):
                try:
                    if member_value is _UNREAD:
                        member_value = self._member_configuration()
                    compare(value, member_value)
                except Exception as error:  # noqa: BLE001 - logged and kept in the link's last_error
                    LOG.exception("project link %s: %s", self.link_id, name)
                    self.errors[prefix.rstrip("/")] = f"{name}: {error}"[:500]
        self._sync_build_inputs(folders, seeding=seeding)
        error = "; ".join(f"{path}: {message}" for path, message in sorted(self.errors.items())) or None
        if blocked:
            error = (error + "; " if error else "") + "blocked folders: " + ", ".join(blocked)
        self._finish(error=error)
        if self.request_builds:
            for handle in (self.owner, self.member):
                if handle.library_id in self.written:
                    request_render(handle, self.owner_device if handle is self.owner else self.member_device)
        return {
            "status": "synced",
            "folders": folders,
            "blocked_folders": blocked,
            "errors": dict(self.errors),
            **dict(self.stats),
        }

    def _live(self, seeding: bool) -> tuple[ProjectLink, dict]:
        with self.owner.session() as session:
            link = session.get(ProjectLink, self.link_id)
            if (
                link is None
                or link.role != OWNER
                or link.status not in ((SEEDING,) if seeding else (ACTIVE,))
            ):
                raise _Unlinked("not live")
            session.expunge(link)
        value = self._owner_manifest(link)
        return link, value

    def _owner_manifest(self, link: ProjectLink | None = None) -> dict:
        from . import project_configuration as pc

        with self.owner.session() as session:
            link = link or session.get(ProjectLink, self.link_id)
            record = session.get(Entity, (PROJECT_RECORD, "library", link.project_id))
            value = pc.canonical_for_project(session, self.owner.store, link.project_id)
        if value is None or (record is not None and record.deleted):
            end_link(self.owner, self.member, self.link_id, "owner_removed_project")
            raise _Unlinked("owner_removed_project")
        return value

    def _finish(self, *, error: str | None) -> None:
        now = utc_now()
        for handle in (self.owner, self.member):
            with handle.session() as session:
                row = session.get(ProjectLink, self.link_id)
                if row is None:
                    continue
                row.last_error = error[:4000] if error else None
                row.last_synced_at = now
                if handle is self.member and hasattr(self, "folders"):
                    row.folders = list(self.folders)
                session.commit()

    def _accept_folders(self, value: dict) -> tuple[list[str], list[str]]:
        """The Project's folders the link copies (11).

        A folder the owner adds later that collides in B is blocked. A folder the member adds
        (one B's configuration declares and A's does not yet, and that was never linked) is copied
        with the configuration that declares it, unless it collides in A: then it is blocked the
        same way.
        """
        declared = [folder["path"] for folder in value["source_folders"]]
        theirs = self._member_folders(value["id"])
        with self.owner.session() as session:
            link = session.get(ProjectLink, self.link_id)
            previous = list(link.folders or [])
            previous_blocked = list(link.blocked_folders or [])
        accepted = [folder for folder in previous if folder in declared]
        blocked = []
        for folder in declared:
            if folder in accepted:
                continue
            if folder not in theirs and self._member_has_folder(folder, value["id"]):
                blocked.append(folder)
            else:
                accepted.append(folder)
        for folder in theirs:
            if folder in declared or folder in previous:
                continue
            if self._owner_has_folder(folder, value["id"]):
                blocked.append(folder)
            else:
                accepted.append(folder)
        if accepted != previous or blocked != previous_blocked:
            with self.owner.session() as session:
                link = session.get(ProjectLink, self.link_id)
                gone = set(link.folders or []) - set(accepted)
                for folder in gone:
                    for state in session.scalars(
                        select(ProjectLinkPath).where(
                            ProjectLinkPath.link_id == self.link_id,
                            ProjectLinkPath.path.startswith(folder + "/", autoescape=True),
                        )
                    ):
                        session.delete(state)
                link.folders = accepted
                link.blocked_folders = blocked
                link.updated_at = utc_now()
                session.commit()
            # The member's row names the linked folders before the link writes in one of them.
            with self.member.session() as session:
                row = session.get(ProjectLink, self.link_id)
                if row is not None and list(row.folders or []) != accepted:
                    row.folders = list(accepted)
                    session.commit()
        return accepted, blocked

    def _member_folders(self, project_id: str) -> list[str]:
        """The folders B's configuration of the Project declares (none when it is missing or unreadable)."""
        from . import project_configuration as pc

        with self.member.session() as session:
            try:
                value = pc.canonical_for_project(session, self.member.store, project_id)
            except (ValueError, OSError):
                return []
        return [] if value is None else [folder["path"] for folder in value["source_folders"]]

    def _member_has_folder(self, folder: str, project_id: str) -> bool:
        from . import project_configuration as pc

        with self.member.session() as session:
            if (
                session.scalar(
                    select(SourceFile.path)
                    .where(
                        SourceFile.path.startswith(folder + "/", autoescape=True),
                        SourceFile.deleted.is_(False),
                    )
                    .limit(1)
                )
                is not None
            ):
                return True
            try:
                projects = pc.canonical_projects(session, self.member.store)
            except ValueError:
                return True
            return any(
                other["id"] != project_id and any(f["path"] == folder for f in other["source_folders"])
                for other in projects
            )

    def _owner_has_folder(self, folder: str, project_id: str) -> bool:
        """Whether a folder the member added is another Project's in A: A's catalogue would no longer
        be valid with two Projects declaring it. (Sources of A there that no Project declares, as a
        folder removed from this Project earlier leaves them, are compared as any path is.)"""
        from . import project_configuration as pc

        with self.owner.session() as session:
            try:
                projects = pc.canonical_projects(session, self.owner.store)
            except ValueError:
                return True
        return any(
            other["id"] != project_id and any(f["path"] == folder for f in other["source_folders"])
            for other in projects
        )

    def _member_removed(self, session: Session) -> bool:
        """Whether B removed its copy of the Project (``session`` is B's)."""
        record = session.get(Entity, (PROJECT_RECORD, "library", self.project_id))
        return record is not None and record.deleted

    def _take_owner_state(self, folders: list[str]) -> None:
        """B's removed copy follows A again (9.4, after the member left by removing it).

        B's record is restored from A's, and every path's base becomes B's current version, so
        the comparison installs A's versions in B (creating, updating, deleting) and publishes
        nothing to A. The record's and PDFs' bases are compared afresh.
        """
        from .library import store_published_source_index, write_library_index
        from .sources import worktree_lock

        with self.owner.session() as session:
            record = session.get(Entity, (PROJECT_RECORD, "library", self.project_id))
            desired = _shared(record.payload) if record is not None else None
        with self.member.session() as session, worktree_lock(self.member.worktree):
            mine = session.get(Entity, (PROJECT_RECORD, "library", self.project_id))
            if mine is not None and mine.deleted and desired is not None:
                mine.payload = {**desired, **_personal(mine.payload)}
                mine.revision += 1
                mine.deleted = False
                mine.winner_operation_id = _uuid(self.link_id, "record-again", mine.revision)
                mine.updated_at = utc_now()
                session.flush()
                store_published_source_index(session, self.member.store)
            session.commit()
            member_versions = _versions(session, folders)
            try:
                write_library_index(session, self.member.docs)
            except OSError as error:
                LOG.warning("project link %s: library index: %s", self.link_id, error)
        with self.owner.session() as session:
            states = {
                row.path: row
                for row in session.scalars(
                    select(ProjectLinkPath).where(ProjectLinkPath.link_id == self.link_id)
                )
            }
            for path, state in states.items():
                if path.startswith(LINK_STATE_PREFIX):
                    session.delete(state)
            paths = set(member_versions) | {p for p in states if not p.startswith(LINK_STATE_PREFIX)}
            for path in sorted(paths):
                b = member_versions.get(path) or _absent(path)
                state = states.get(path)
                if state is None:
                    state = ProjectLinkPath(link_id=self.link_id, path=path, owner_revision=0)
                    session.add(state)
                state.base_sha256, state.base_present = b.sha256, b.present
                state.member_revision = b.revision
                state.owner_conflict_id = state.member_conflict_id = None
                state.pending_base_sha256 = state.pending_base_present = state.pending_owner_revision = None
                state.last_error = None
                state.updated_at = utc_now()
            session.commit()
        self.written.add(self.member.library_id)

    # ---------------------------------------------------------- state

    def _states(self) -> dict[str, ProjectLinkPath]:
        with self.owner.session() as session:
            rows = list(
                session.scalars(select(ProjectLinkPath).where(ProjectLinkPath.link_id == self.link_id))
            )
            for row in rows:
                session.expunge(row)
        return {row.path: row for row in rows}

    def _set_state(
        self,
        path: str,
        *,
        base: Version | None = None,
        base_sha256: str | None = None,
        base_present: bool | None = None,
        owner_revision: int | None = None,
        member_revision: int | None = None,
        owner_conflict_id: str | None = None,
        member_conflict_id: str | None = None,
        pending: tuple[str, bool, int] | None = None,
        error: str | None = None,
        clear_conflicts: bool = True,
    ) -> None:
        with self.owner.session() as session:
            state = session.get(ProjectLinkPath, (self.link_id, path))
            if state is None:
                state = ProjectLinkPath(
                    link_id=self.link_id,
                    path=path,
                    base_sha256=EMPTY_SHA256,
                    base_present=False,
                    owner_revision=0,
                    member_revision=0,
                )
                session.add(state)
            if base is not None:
                state.base_sha256, state.base_present = base.sha256, base.present
            if base_sha256 is not None:
                state.base_sha256 = base_sha256
            if base_present is not None:
                state.base_present = base_present
            if owner_revision is not None:
                state.owner_revision = owner_revision
            if member_revision is not None:
                state.member_revision = member_revision
            if clear_conflicts:
                state.owner_conflict_id = owner_conflict_id
                state.member_conflict_id = member_conflict_id
                if pending is None:
                    state.pending_base_sha256 = state.pending_base_present = state.pending_owner_revision = (
                        None
                    )
            if pending is not None:
                state.pending_base_sha256, state.pending_base_present, state.pending_owner_revision = pending
            state.last_error = error
            state.updated_at = utc_now()
            session.commit()
        if error:
            self.errors[path] = error
        else:
            self.errors.pop(path, None)

    def _record_error(self, path: str, error: Exception | str) -> None:
        message = str(error).strip() or error.__class__.__name__
        LOG.warning("project link %s: %s: %s", self.link_id, path, message)
        with self.owner.session() as session:
            state = session.get(ProjectLinkPath, (self.link_id, path))
            if state is not None:
                state.last_error = message[:4000]
                state.updated_at = utc_now()
                session.commit()
        self.errors[path] = message[:500]

    # ---------------------------------------------------------- sources

    def _sync_sources(self, folders: list[str], *, hold_manifest: bool, seeding: bool) -> bool:
        """One pass over every path; True when it wrote something (another pass may follow)."""
        from . import project_configuration as pc

        with self.owner.session() as session:
            owner_versions = _versions(session, folders)
        with self.member.session() as session:
            member_versions = _versions(session, folders)
        states = self._states()
        installs: list[tuple[Version, Version]] = []
        forwards: list[tuple[Version, Version, ProjectLinkPath | None]] = []
        changed = False
        for path in sorted(
            set(owner_versions) | set(member_versions) | {p for p in states if self._linked(p)}
        ):
            if hold_manifest and pc.is_manifest_path(path):
                continue
            a = owner_versions.get(path) or _absent(path)
            b = member_versions.get(path) or _absent(path)
            state = states.get(path)
            if state is not None and (state.owner_conflict_id or state.member_conflict_id):
                if self._conflict_step(path, state, a, b):
                    changed = True
                continue
            if a.key == b.key:
                if not a.present and state is None:
                    continue
                if (
                    state is None
                    or (state.base_present, state.base_sha256) != (a.present, a.sha256)
                    or state.owner_revision != a.revision
                    or state.member_revision != b.revision
                    or state.last_error
                ):
                    self._set_state(path, base=a, owner_revision=a.revision, member_revision=b.revision)
                continue
            base = (state.base_present, state.base_sha256 if state.base_present else None) if state else None
            if base is None:
                if not b.present:
                    installs.append((a, b))
                else:
                    forwards.append((a, b, state))
            elif b.key == base:
                installs.append((a, b))
            else:
                forwards.append((a, b, state))
        for a, b, state in forwards:
            if self._forward(a, b, state):
                changed = True
        if installs and self._install(installs, seeding=seeding):
            changed = True
        return changed

    def _linked(self, path: str) -> bool:
        from .source_owner import owner_of

        return owner_of(path) in set(self.folders)

    def _text(self, handle: LibraryHandle, version: Version) -> bytes:
        return _read(handle, version.object_sha256) if version.present else b""

    def _provenance(self, origin: LibraryHandle, version: Version) -> str:
        device_id = operation_id = None
        if version.operation_id:
            with origin.session() as session:
                operation = session.scalar(
                    select(Operation).where(Operation.operation_id == version.operation_id)
                )
                if operation is not None:
                    device_id, operation_id = operation.device_id, operation.operation_id
        username = self.owner_username if origin is self.owner else self.member_username
        return PROVENANCE_PREFIX + json.dumps(
            {
                "link_id": self.link_id,
                "library": origin.library_id,
                "username": username,
                "device_id": device_id,
                "operation_id": operation_id,
                "sha256": version.sha256,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    def _claims(self, origin: LibraryHandle, path: str, before: bytes, after: bytes | None, key) -> list:
        """Decision claims for proposals that ``origin`` decided between ``before`` and ``after`` (6)."""
        if not path.lower().endswith(TEXT_SOURCES):
            return []
        from .proposal_decisions import wrappers
        from .schemas import ProposalDecisionClaim

        try:
            before_text = before.decode("utf-8")
            after_text = after.decode("utf-8") if after is not None else ""
            present = wrappers(path, before_text)
        except (UnicodeDecodeError, ValueError):
            return []
        claims = []
        with origin.session() as session:
            for proposal_id, (wrapper_sha256, _line) in sorted(present.items()):
                if proposal_id in after_text:
                    continue
                row = session.get(Entity, ("proposal", "proposals", proposal_id))
                payload = row.payload if row is not None and isinstance(row.payload, dict) else {}
                action = CLAIM_ACTIONS.get(payload.get("status") or payload.get("kind"))
                if action is None:
                    continue
                decided_at = str(payload.get("updated_at") or _iso(row.updated_at))[:64]
                claims.append(
                    ProposalDecisionClaim(
                        decision_id=_uuid(self.link_id, "claim", key, proposal_id),
                        proposal_id=proposal_id,
                        action=action,
                        wrapper_sha256=wrapper_sha256,
                        source_file=path,
                        decided_at=decided_at,
                        origin=CLAIM_ORIGIN,
                    )
                )
        return claims[:500]

    def _forward(self, a: Version, b: Version, state: ProjectLinkPath | None) -> bool:
        """Publish B's version of a path to A against the base (4.1)."""
        from . import project_configuration as pc
        from .schemas import SourceApplyRequest
        from .sources import apply_source

        path = b.path
        base_present = bool(state is not None and state.base_present)
        base_sha256 = state.base_sha256 if base_present else EMPTY_SHA256
        base_key = (base_present, base_sha256 if base_present else None)
        if not b.present:
            if pc.is_manifest_path(path):
                # The link never removes the owner's Project: a member who removes the replica leaves
                # the share (9.2), which the next comparison sees.
                LOG.debug("project link %s: the member's configuration is gone; not copied", self.link_id)
                return False
            if a.key == base_key:
                return self._delete_in(self.owner, self.owner_device, a, b, origin=self.member)
            # The owner changed what the member deleted: an edit wins over a deletion.
            return self._install_one(a, b) if a.present else False
        if not a.present:
            # The owner deleted what the member changed: the member's edit comes back.
            base_present, base_sha256 = False, EMPTY_SHA256
        base_revision = state.owner_revision if base_present else (a.revision if a.row else 0)
        with self.owner.session() as session:
            _copy_object(self.member, self.owner, session, b.object_sha256, SOURCE_MEDIA_TYPE)
            empty = self.owner.store.put_bytes(session, b"", "text/plain; charset=utf-8")
            if base_present and session.get(ObjectRecord, base_sha256) is None:
                _copy_object(self.member, self.owner, session, base_sha256, SOURCE_MEDIA_TYPE)
            if not self._copy_named_objects(
                self.member, self.owner, session, path, lambda: self._text(self.member, b)
            ):
                return False
            session.commit()
        base_bytes = _read(self.owner, base_sha256) if base_present else b""
        claims = self._claims(
            self.member, path, base_bytes, self._text(self.member, b), ("forward", path, b.revision, b.sha256)
        )
        with self.owner.session() as session:
            request = SourceApplyRequest(
                operation_id=_uuid(
                    self.link_id, "forward", path, base_revision, base_sha256, b.revision, b.sha256
                ),
                device_sequence=_next_sequence(session, self.owner_device),
                path=path,
                base_revision=base_revision,
                base_sha256=base_sha256,
                base_object_sha256=base_sha256 if base_present else empty.sha256,
                content_sha256=b.sha256,
                client_timestamp=_iso(b.updated_at),
                proposal_decisions=claims or None,
            )
            try:
                with forwarding(self.owner_device, {path: self._provenance(self.member, b)}):
                    result = apply_source(
                        session,
                        self.owner.store,
                        self.owner.worktree,
                        self.owner_device,
                        request,
                        settings=self.owner.settings,
                    )
            except WRITE_ERRORS as error:
                session.rollback()
                self._record_error(path, error)
                return False
        self.written.add(self.owner.library_id)
        self.stats["to_owner"] += 1
        if result.outcome == "conflict":
            self.stats["conflicts"] += 1
            member_conflict_id = self._mirror(path, result.conflict_id)
            self._set_state(path, owner_conflict_id=result.conflict_id, member_conflict_id=member_conflict_id)
            return True
        # A took B's version in (merged with A's own changes, if any): B's pushed version is the base,
        # and A's result goes to B in the next pass when it differs.
        self._set_state(path, base=b, owner_revision=result.revision, member_revision=b.revision)
        return result.sha256 != b.sha256

    def _delete_in(
        self, handle: LibraryHandle, device: str, a: Version, b: Version, *, origin: LibraryHandle
    ) -> bool:
        """Delete a path in ``handle`` as ``origin`` deleted it."""
        from .schemas import SourcePublicationMutation, SourcePublicationRequest
        from .sources import publish_sources

        target, source = (a, b) if handle is self.owner else (b, a)
        if not target.present:
            self._set_state(
                target.path, base=_absent(target.path), owner_revision=a.revision, member_revision=b.revision
            )
            return False
        with handle.session() as session:
            mutation = SourcePublicationMutation(
                action="delete",
                operation_id=_uuid(
                    self.link_id, "delete", handle.library_id, target.path, target.revision, target.sha256
                ),
                device_sequence=_next_sequence(session, device),
                path=target.path,
                base_revision=target.revision,
                base_sha256=target.sha256,
                base_object_sha256=target.object_sha256,
                client_timestamp=_iso(source.updated_at),
            )
            publication = SourcePublicationRequest(
                publication_id=_uuid(self.link_id, "delete-publication", mutation.operation_id),
                mutations=[mutation],
            )
            try:
                with forwarding(device, {target.path: self._provenance(origin, source)}):
                    result = publish_sources(
                        session, handle.store, handle.worktree, device, publication, settings=handle.settings
                    )
            except WRITE_ERRORS as error:
                self._record_error(target.path, error)
                return False
        self.written.add(handle.library_id)
        self.stats["deleted"] += 1
        revision = result.results[0].revision
        self._set_state(
            target.path,
            base=_absent(target.path),
            owner_revision=revision if handle is self.owner else a.revision,
            member_revision=revision if handle is self.member else b.revision,
        )
        return True

    def _install(self, items: list[tuple[Version, Version]], *, seeding: bool) -> bool:
        """Install A's versions in B: one publication per batch, one write per path if that fails."""
        from . import project_configuration as pc
        from .schemas import SourcePublicationMutation, SourcePublicationRequest
        from .sources import publish_sources

        upserts = [(a, b) for a, b in items if a.present]
        # Nor does it remove the member's copy: the owner removing the Project ends the link (9.2).
        deletions = [(a, b) for a, b in items if not a.present and not pc.is_manifest_path(a.path)]
        wrote = False
        for a, b in deletions:
            if self._delete_in(self.member, self.member_device, a, b, origin=self.owner):
                wrote = True
        for start in range(0, len(upserts), PUBLICATION_BATCH):
            batch = upserts[start : start + PUBLICATION_BATCH]
            with self.member.session() as session:
                empty = self.member.store.put_bytes(session, b"", "text/plain; charset=utf-8")
                for a, _b in batch:
                    _copy_object(self.owner, self.member, session, a.object_sha256, SOURCE_MEDIA_TYPE)
                batch = [
                    (a, b)
                    for a, b in batch
                    if self._copy_named_objects(
                        self.owner, self.member, session, a.path, lambda a=a: self._text(self.owner, a)
                    )
                ]
                session.commit()
                sequence = _next_sequence(session, self.member_device)
            if not batch:
                continue
            mutations, claims, provenance = [], [], {}
            for offset, (a, b) in enumerate(batch):
                mutations.append(
                    SourcePublicationMutation(
                        action="upsert",
                        operation_id=_uuid(
                            self.link_id, "install", a.path, b.revision, b.sha256, a.revision, a.sha256
                        ),
                        device_sequence=sequence + offset,
                        path=a.path,
                        base_revision=b.revision if b.row else 0,
                        base_sha256=b.sha256 if b.present else EMPTY_SHA256,
                        base_object_sha256=b.object_sha256 if b.present else empty.sha256,
                        content_sha256=a.sha256,
                        client_timestamp=_iso(a.updated_at),
                    )
                )
                if b.present:
                    claims += self._claims(
                        self.owner,
                        a.path,
                        self._text(self.member, b),
                        self._text(self.owner, a),
                        ("install", a.path, a.revision, a.sha256),
                    )
                provenance[a.path] = self._provenance(self.owner, a)
            unique = list({claim.proposal_id: claim for claim in claims}.values())[:500]
            publication = SourcePublicationRequest(
                publication_id=_uuid(
                    self.link_id, "install-publication", *[mutation.operation_id for mutation in mutations]
                ),
                mutations=mutations,
                proposal_decisions=unique or None,
            )
            try:
                with self.member.session() as session, forwarding(self.member_device, provenance):
                    result = publish_sources(
                        session,
                        self.member.store,
                        self.member.worktree,
                        self.member_device,
                        publication,
                        settings=self.member.settings,
                    )
            except WRITE_ERRORS as error:
                LOG.info(
                    "project link %s: batch install failed (%s); installing path by path", self.link_id, error
                )
                for a, b in batch:
                    if self._install_one(a, b):
                        wrote = True
                continue
            wrote = True
            self.written.add(self.member.library_id)
            self.stats["seeded" if seeding else "to_member"] += len(batch)
            for (a, _b), outcome in zip(batch, result.results, strict=True):
                self._set_state(a.path, base=a, owner_revision=a.revision, member_revision=outcome.revision)
        return wrote

    def _install_one(self, a: Version, b: Version) -> bool:
        from .schemas import SourceApplyRequest
        from .sources import apply_source

        with self.member.session() as session:
            empty = self.member.store.put_bytes(session, b"", "text/plain; charset=utf-8")
            _copy_object(self.owner, self.member, session, a.object_sha256, SOURCE_MEDIA_TYPE)
            if not self._copy_named_objects(
                self.owner, self.member, session, a.path, lambda: self._text(self.owner, a)
            ):
                return False
            session.commit()
            claims = (
                self._claims(
                    self.owner,
                    a.path,
                    self._text(self.member, b),
                    self._text(self.owner, a),
                    ("install", a.path, a.revision, a.sha256),
                )
                if b.present
                else []
            )
            request = SourceApplyRequest(
                operation_id=_uuid(
                    self.link_id, "install", a.path, b.revision, b.sha256, a.revision, a.sha256
                ),
                device_sequence=_next_sequence(session, self.member_device),
                path=a.path,
                base_revision=b.revision if b.row else 0,
                base_sha256=b.sha256 if b.present else EMPTY_SHA256,
                base_object_sha256=b.object_sha256 if b.present else empty.sha256,
                content_sha256=a.sha256,
                client_timestamp=_iso(a.updated_at),
                proposal_decisions=claims or None,
            )
            try:
                with forwarding(self.member_device, {a.path: self._provenance(self.owner, a)}):
                    result = apply_source(
                        session,
                        self.member.store,
                        self.member.worktree,
                        self.member_device,
                        request,
                        settings=self.member.settings,
                    )
            except WRITE_ERRORS as error:
                session.rollback()
                self._record_error(a.path, error)
                return False
        self.written.add(self.member.library_id)
        self.stats["to_member"] += 1
        if result.outcome == "conflict":
            # B changed again meanwhile and that change clashes with A's version: B's own conflict (5).
            self.stats["conflicts"] += 1
            self._set_state(
                a.path, member_conflict_id=result.conflict_id, pending=(a.sha256, a.present, a.revision)
            )
            return True
        self._set_state(a.path, base=a, owner_revision=a.revision, member_revision=result.revision)
        return True

    # ---------------------------------------------------------- conflicts

    def _mirror(self, path: str, owner_conflict_id: str) -> str | None:
        """Mirror A's conflict into B with the sides swapped (5)."""
        from .sources import _source_modified_at, source_render_impact, source_transaction_lock, worktree_lock

        with self.owner.session() as session:
            conflict = session.get(SourceConflict, owner_conflict_id)
            if conflict is None:
                return None
            base_sha, owner_sha = conflict.base_object_sha256, conflict.current_object_sha256
            base_sha256, owner_sha256 = conflict.base_sha256, conflict.current_sha256
            owner_modified = _source_modified_at(session, session.get(SourceFile, path))
        operation_id = _uuid(self.link_id, "mirror", owner_conflict_id)
        with (
            self.member.session() as session,
            worktree_lock(self.member.worktree),
            source_transaction_lock(session, path),
        ):
            prior = session.scalar(select(Operation).where(Operation.operation_id == operation_id))
            if prior is not None:
                return prior.payload.get("conflict_id")
            for sha in {base_sha, owner_sha}:
                _copy_object(self.owner, self.member, session, sha, SOURCE_MEDIA_TYPE)
            if not self._copy_named_objects(
                self.owner, self.member, session, path, lambda: _read(self.owner, owner_sha)
            ):
                return None
            current = session.get(SourceFile, path)
            current_bytes = (
                b"" if current is None or current.deleted else _read(self.member, current.object_sha256)
            )
            current_sha = EMPTY_SHA256 if current is None or current.deleted else current.sha256
            current_object = current.object_sha256 if current is not None else EMPTY_SHA256
            if current is None:
                self.member.store.put_bytes(session, b"", "text/plain; charset=utf-8")
            merged, count = conflict_text(
                current_bytes, _read(self.member, base_sha), _read(self.member, owner_sha)
            )
            merged_record = self.member.store.put_bytes(session, merged, SOURCE_MEDIA_TYPE)
            conflict_id = _uuid(self.link_id, "mirror-conflict", owner_conflict_id)
            revision = current.revision if current is not None else 0
            operation = Operation(
                operation_id=operation_id,
                device_id=self.member_device,
                device_sequence=_next_sequence(session, self.member_device),
                entity_type="source",
                entity_id=path,
                collection="source",
                base_revision=revision,
                client_timestamp=owner_modified or _iso(utc_now()),
                payload={
                    "path": path,
                    "base_revision": revision,
                    "base_sha256": base_sha256,
                    "incoming_sha256": owner_sha256,
                    "outcome": "conflict",
                    "conflict_id": conflict_id,
                    "conflict_count": count,
                    "merged_object_sha256": merged_record.sha256,
                    "current_revision": revision,
                    "current_sha256": current_sha,
                    "current_object_sha256": current_object,
                    "current_modified_at": _source_modified_at(session, current),
                    "incoming_modified_at": owner_modified,
                    "project_link_mirror_of": owner_conflict_id,
                },
                outcome="conflict",
                entity_revision=revision,
                render_impact=source_render_impact(path),
                provenance=PROVENANCE_PREFIX
                + json.dumps(
                    {
                        "link_id": self.link_id,
                        "library": self.owner.library_id,
                        "username": self.owner_username,
                        "conflict_id": owner_conflict_id,
                    },
                    sort_keys=True,
                ),
            )
            session.add(operation)
            session.add(
                SourceConflict(
                    id=conflict_id,
                    path=path,
                    base_sha256=base_sha256,
                    current_sha256=current_sha,
                    incoming_sha256=owner_sha256,
                    base_object_sha256=base_sha,
                    current_object_sha256=current_object,
                    incoming_object_sha256=owner_sha,
                    merged_object_sha256=merged_record.sha256,
                )
            )
            session.commit()
        notify_write()
        self.written.add(self.member.library_id)
        return conflict_id

    def _conflict_step(self, path: str, state: ProjectLinkPath, a: Version, b: Version) -> bool:
        """Wait for, or follow, the conflicts a path waits for (5). True when something changed."""
        owner_conflict = (
            _current_conflict(self.owner, state.owner_conflict_id) if state.owner_conflict_id else None
        )
        member_conflict = (
            _current_conflict(self.member, state.member_conflict_id) if state.member_conflict_id else None
        )
        owner_open = owner_conflict is not None and owner_conflict.status in OPEN_CONFLICTS
        member_open = member_conflict is not None and member_conflict.status in OPEN_CONFLICTS
        if state.owner_conflict_id and state.member_conflict_id:
            if owner_open and member_open:
                if (owner_conflict.id, member_conflict.id) != (
                    state.owner_conflict_id,
                    state.member_conflict_id,
                ):
                    self._set_state(
                        path, owner_conflict_id=owner_conflict.id, member_conflict_id=member_conflict.id
                    )
                return False
            if not owner_open and not member_open:
                # Both closed separately: continue from A's version at the time of the conflict.
                base_sha = owner_conflict.current_sha256 if owner_conflict is not None else state.base_sha256
                self._set_state(
                    path,
                    base_sha256=base_sha,
                    base_present=True,
                    owner_revision=_expected_revision(self.owner, owner_conflict)
                    if owner_conflict is not None
                    else state.owner_revision,
                )
                return True
            if not owner_open:
                # The owner closed it: A's text resolves B's mirror.
                resolution = self._text(self.owner, a)
                before = (
                    _read(self.member, member_conflict.current_object_sha256)
                    if member_conflict.current_sha256 != EMPTY_SHA256
                    else b""
                )
                claims = self._claims(
                    self.owner, path, before, resolution, ("resolve-member", member_conflict.id)
                )
                result = self._resolve_in(
                    self.member,
                    self.member_device,
                    member_conflict,
                    resolution,
                    claims,
                    origin=self.owner,
                    version=a,
                )
                if result is None:
                    return False
                if result.outcome == "conflict":
                    self._set_state(
                        path, member_conflict_id=result.conflict_id, pending=(a.sha256, a.present, a.revision)
                    )
                else:
                    self._set_state(path, base=a, owner_revision=a.revision, member_revision=result.revision)
                return True
            # The member closed it: B's text resolves A's conflict.
            resolution = self._text(self.member, b)
            before = (
                _read(self.owner, owner_conflict.current_object_sha256)
                if owner_conflict.current_sha256 != EMPTY_SHA256
                else b""
            )
            claims = self._claims(self.member, path, before, resolution, ("resolve-owner", owner_conflict.id))
            result = self._resolve_in(
                self.owner,
                self.owner_device,
                owner_conflict,
                resolution,
                claims,
                origin=self.member,
                version=b,
            )
            if result is None:
                return False
            if result.outcome == "conflict":
                self._set_state(
                    path, owner_conflict_id=result.conflict_id, pending=(b.sha256, b.present, result.revision)
                )
            else:
                self._set_state(path, base=b, owner_revision=result.revision, member_revision=b.revision)
            return True
        if state.member_conflict_id:
            if member_open:
                if member_conflict.id != state.member_conflict_id:
                    self._set_state(
                        path,
                        member_conflict_id=member_conflict.id,
                        clear_conflicts=True,
                        pending=(
                            state.pending_base_sha256,
                            bool(state.pending_base_present),
                            state.pending_owner_revision or 0,
                        ),
                    )
                return False
            self._set_state(
                path,
                base_sha256=state.pending_base_sha256 or state.base_sha256,
                base_present=bool(state.pending_base_present)
                if state.pending_base_sha256
                else state.base_present,
                owner_revision=state.pending_owner_revision or state.owner_revision,
                member_revision=b.revision,
            )
            return True
        if owner_open:
            if owner_conflict.id != state.owner_conflict_id:
                self._set_state(
                    path,
                    owner_conflict_id=owner_conflict.id,
                    pending=(
                        state.pending_base_sha256,
                        bool(state.pending_base_present),
                        state.pending_owner_revision or 0,
                    ),
                )
            return False
        self._set_state(
            path,
            base_sha256=state.pending_base_sha256 or state.base_sha256,
            base_present=bool(state.pending_base_present)
            if state.pending_base_sha256
            else state.base_present,
            owner_revision=state.pending_owner_revision or a.revision,
            member_revision=b.revision,
        )
        return True

    def _resolve_in(
        self,
        handle: LibraryHandle,
        device: str,
        conflict: SourceConflict,
        content: bytes,
        claims,
        *,
        origin: LibraryHandle,
        version: Version,
    ):
        from .schemas import ConflictResolveRequest
        from .sources import resolve_conflict

        with handle.session() as session:
            current = session.get(SourceConflict, conflict.id)
            if current is None or current.status not in OPEN_CONFLICTS:
                return None
            record = handle.store.put_bytes(session, content, SOURCE_MEDIA_TYPE)
            if not self._copy_named_objects(origin, handle, session, conflict.path, lambda: content):
                return None
            session.commit()
            request = ConflictResolveRequest(
                operation_id=_uuid(self.link_id, "resolve", handle.library_id, conflict.id, record.sha256),
                device_sequence=_next_sequence(session, device),
                expected_revision=_expected_revision(handle, current),
                expected_sha256=current.current_sha256,
                content_sha256=record.sha256,
                client_timestamp=_iso(version.updated_at),
                proposal_decisions=claims or None,
            )
            try:
                with forwarding(device, {conflict.path: self._provenance(origin, version)}):
                    result = resolve_conflict(
                        session,
                        handle.store,
                        handle.worktree,
                        device,
                        conflict.id,
                        request,
                        settings=handle.settings,
                    )
            except WRITE_ERRORS as error:
                session.rollback()
                self._record_error(conflict.path, error)
                return None
        self.written.add(handle.library_id)
        self.stats["conflicts_resolved"] += 1
        return result

    # ---------------------------------------------------------- objects named outside the sources

    def _copy_named_objects(
        self,
        origin: LibraryHandle,
        destination: LibraryHandle,
        session: Session,
        path: str,
        content: Callable[[], bytes],
    ) -> bool:
        """Copy the objects a source names before the source is written (2, 4.2): the HTML
        pages of a folder's page list, the imported PDFs of a Project configuration.

        A client that reads the list or the configuration (the catalogue lists every declared
        PDF with its fingerprint) can then fetch what it names at once. ``session`` is the
        destination's; ``content`` gives the source's bytes, read only for those two kinds of
        source. False, with the path's error recorded, when an object cannot be copied: the
        source is then not written, so no row names a missing object.
        """
        from . import project_configuration as pc

        if _is_page_list(path):
            named, media_type, what = _page_objects(path, content()), "text/html", "page"
        elif pc.is_manifest_path(path):
            named, media_type, what = _manifest_pdf_objects(content()), "application/pdf", "PDF"
        else:
            return True
        for sha in named:
            try:
                _copy_object(origin, destination, session, sha, media_type)
            except (OSError, ValueError) as error:
                self._record_error(path, f"{what} object {sha}: {error}")
                return False
        return True

    def _copy_listed_pages(self, folders: list[str]) -> None:
        """The HTML pages a folder's page list names, both ways (2): a repair of pages missing
        for any reason, since every forwarded or installed list brings its pages itself."""
        from .html_attachments import MANIFEST

        # A default folder lists pages like a docs-* folder (protocol/html-pages.md 1).
        for folder in folders:
            path = folder + "/" + MANIFEST
            for source, destination in ((self.owner, self.member), (self.member, self.owner)):
                with source.session() as session:
                    row = session.get(SourceFile, path)
                    if row is None or row.deleted:
                        continue
                    try:
                        objects = _page_objects(path, _read(source, row.object_sha256))
                    except OSError:
                        continue
                with destination.session() as session:
                    copied = False
                    for sha in objects:
                        try:
                            if session.get(ObjectRecord, sha) is None:
                                _copy_object(source, destination, session, sha, "text/html")
                                copied = True
                        except (OSError, ValueError) as error:
                            self._record_error(path, f"page object {sha}: {error}")
                    if copied:
                        session.commit()
                        self.stats["objects"] += 1

    def _sync_record(self) -> None:
        """The Project record, except its personal fields, both ways (2, 3).

        Compared as a path is (4.1), against the version both last had (its base, kept in A's
        object store): what one side changed is copied to the other, and what both changed is
        merged field by field (merge_records). With no base yet (a link made before 26 Nov 2026)
        A's record is taken, as before. B's removed record never crosses: removing the replica
        leaves the share (9.2).
        """
        with self.owner.session() as session:
            record = session.get(Entity, (PROJECT_RECORD, "library", self.project_id))
            owner_value = None if record is None else _shared(record.payload)
            state = session.get(ProjectLinkPath, (self.link_id, RECORD_STATE))
            base_sha256 = state.base_sha256 if state is not None and state.base_present else None
        with self.member.session() as session:
            mine = session.get(Entity, (PROJECT_RECORD, "library", self.project_id))
            if mine is not None and mine.deleted:
                return
            member_value = None if mine is None else _shared(mine.payload)
        base = self._record_base(base_sha256)
        if owner_value is None:
            if member_value is None:
                return
            desired = member_value
        elif member_value is None or owner_value == member_value or base is None or member_value == base:
            desired = owner_value
        elif owner_value == base:
            desired = member_value
        else:
            desired = merge_records(base, owner_value, member_value)
        if desired != member_value:
            self._write_record(self.member, desired)
        if desired != owner_value:
            self._write_record(self.owner, desired)
        if desired != base:
            with self.owner.session() as session:
                content = json.dumps(desired, sort_keys=True, separators=(",", ":")).encode()
                stored = self.owner.store.put_bytes(session, content, "application/json")
                session.commit()
            self._set_state(RECORD_STATE, base_sha256=stored.sha256, base_present=True)

    def _record_base(self, sha256: str | None) -> dict | None:
        if sha256 is None:
            return None
        try:
            value = json.loads(_read(self.owner, sha256))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def _write_record(self, handle: LibraryHandle, desired: dict) -> None:
        """Write the shared fields of the Project record into ``handle``'s Library, keeping its
        personal fields, with what the change means there (_record_effects)."""
        from .library import store_published_source_index, write_library_index
        from .sources import worktree_lock

        operation_id = _uuid(self.link_id, "record", json.dumps(desired, sort_keys=True))
        with handle.session() as session, worktree_lock(handle.worktree):
            mine = session.get(Entity, (PROJECT_RECORD, "library", self.project_id))
            if mine is None:
                before: dict = {}
                session.add(
                    Entity(
                        entity_type=PROJECT_RECORD,
                        collection="library",
                        entity_id=self.project_id,
                        revision=1,
                        deleted=False,
                        winner_operation_id=operation_id,
                        payload=copy.deepcopy(desired),
                    )
                )
            else:
                before = _shared(mine.payload)
                if mine.deleted or before == desired:
                    return
                mine.payload = {**copy.deepcopy(desired), **_personal(mine.payload)}
                mine.revision += 1
                mine.winner_operation_id = operation_id
                mine.updated_at = utc_now()
            session.flush()
            self._record_effects(handle, session, before, desired, operation_id)
            store_published_source_index(session, handle.store)
            session.commit()
            try:
                write_library_index(session, handle.docs)
            except OSError as error:
                LOG.warning("project link %s: library index: %s", self.link_id, error)
        self.written.add(handle.library_id)
        self.stats["record" if handle is self.member else "record_to_owner"] += 1

    def _record_effects(
        self, handle: LibraryHandle, session: Session, before: dict, after: dict, operation_id: str
    ) -> None:
        """What a record change made in the other Library means in ``handle``'s, as it did there.

        Documents removed from the Project (``retired_filenames``): their review cards and comments
        go here too. A source document removed (``removed_identities``) that this Library's
        configuration no longer declares: its identity keeps no source, so declaring the source
        again reuses it (library_projects._removed_identities), and its cards and comments go.
        """
        from . import project_configuration as pc
        from .document_deletion import retire_document_items

        retired = set(after.get("retired_filenames") or []) - set(before.get("retired_filenames") or [])
        if retired:
            retire_document_items(session, handle.store, operation_id=operation_id, filenames=retired)
        earlier = before.get("removed_identities") or {}
        removed = {
            alias: document_id
            for alias, document_id in (after.get("removed_identities") or {}).items()
            if isinstance(document_id, str) and earlier.get(alias) != document_id
        }
        if not removed:
            return
        try:
            value = pc.canonical_for_project(session, handle.store, self.project_id)
        except (ValueError, OSError):
            return
        if value is None:
            return
        declared = {document["document_id"] for document in value["documents"]}
        for document_id in sorted(set(removed.values()) - declared):
            identity = session.get(DocumentIdentity, document_id)
            if identity is None or not identity.source_path:
                continue
            source = identity.source_path
            identity.source_path = None
            session.flush()
            retire_document_items(
                session,
                handle.store,
                operation_id=operation_id + ":" + document_id,
                retired_source_documents={source},
                retired_component={"document_id": document_id},
            )

    def _sync_imported_pdfs(self, value: dict, blocked: list[str]) -> None:
        """Imported PDFs of the Project, both ways: object, publication, identity, managed copy (2, 3).

        For every PDF A's configuration declares: one Library has it and the other has not, then
        it is copied there, unless the other had it before (its base): then the other removed it
        from its Library, and it is removed here too, as ``POST /v1/library/removals`` does. Both
        have it with different bytes: A's is copied (a PDF's bytes never change under one filename).
        """
        from . import project_configuration as pc

        if blocked:
            return
        default = pc.configured_default_folder(value)
        declared = {d["source"]["path"] for d in value["documents"] if d["format"] == "pdf"}
        bases: dict[str, tuple[bool, str]] = {}
        with self.owner.session() as session:
            for row in session.scalars(
                select(ProjectLinkPath).where(
                    ProjectLinkPath.link_id == self.link_id,
                    ProjectLinkPath.path.startswith(PDF_STATE, autoescape=True),
                )
            ):
                filename = row.path[len(PDF_STATE) :]
                if filename in declared:
                    bases[filename] = (row.base_present, row.base_sha256)
                else:
                    # Not in the Project any more: declared again later, it is compared afresh.
                    session.delete(row)
            session.commit()
        for document in value["documents"]:
            if document["format"] != "pdf":
                continue
            filename, document_id = document["source"]["path"], document["document_id"]
            ours, theirs = _publication(self.owner, filename), _publication(self.member, filename)
            if ours is not None and ours[2] != document_id:
                continue
            base = bases.get(filename)
            had = base is not None and base[0]
            if ours is not None and (theirs is None or theirs[0] != ours[0]):
                if theirs is None and had:
                    # B removed it from its Library: A's goes too.
                    if self._remove_pdf(self.owner, filename, ours[0], document_id):
                        self._set_state(PDF_STATE + filename, base_sha256=EMPTY_SHA256, base_present=False)
                    continue
                if not self._copy_pdf(self.owner, self.member, filename, document_id, default):
                    continue
            elif ours is None and theirs is not None:
                if theirs[2] != document_id:
                    continue
                if had:
                    # A removed it from its Library: B's goes too.
                    if self._remove_pdf(self.member, filename, theirs[0], document_id):
                        self._set_state(PDF_STATE + filename, base_sha256=EMPTY_SHA256, base_present=False)
                    continue
                if not self._copy_pdf(self.member, self.owner, filename, document_id, default):
                    continue
            elif ours is None:
                if had:
                    self._set_state(PDF_STATE + filename, base_sha256=EMPTY_SHA256, base_present=False)
                continue
            else:
                # Both have it: repair a copy whose files are missing in B.
                self._copy_pdf(self.owner, self.member, filename, document_id, default)
            # Both have it now, with A's bytes (or B's, which A took in).
            sha256 = ours[0] if ours is not None else theirs[0]
            if base != (True, sha256):
                self._set_state(PDF_STATE + filename, base_sha256=sha256, base_present=True)

    def _copy_pdf(
        self, origin: LibraryHandle, destination: LibraryHandle, filename: str, document_id: str, default: str
    ) -> bool:
        """Copy one imported PDF from ``origin`` into ``destination``; True when ``destination`` has it."""
        from .document_identity import register_document
        from .library import write_library_index
        from .project_attachments import ProjectAttachmentError, materialize_project_attachment
        from .sources import worktree_lock

        with origin.session() as session:
            publication = session.get(Publication, filename)
            if publication is None or publication.document_id != document_id:
                return False
            sha256, size = publication.object_sha256, publication.size_bytes
            metadata = {
                key: item
                for key, item in dict(publication.metadata_json or {}).items()
                if key not in {"display_name", "archived"}
            }
        target = destination.docs / default / filename
        current_pdf = destination.docs / "current_pdfs" / filename
        try:
            with destination.session() as session, worktree_lock(destination.worktree):
                mine = session.get(Publication, filename)
                if (
                    mine is not None
                    and mine.object_sha256 == sha256
                    and mine.document_id == document_id
                    and target.is_file()
                    and current_pdf.is_file()
                ):
                    return True
                if mine is not None and mine.document_id != document_id:
                    raise ProjectLinkError(
                        "project_link_collision",
                        f"{filename} is another document in {destination.library_id}",
                    )
                _copy_object(origin, destination, session, sha256, "application/pdf")
                register_document(session, document_id, filename)
                _write_verified(destination.store, sha256, current_pdf)
                if target.exists() and not destination.store._matches(target, sha256, size):
                    target.unlink()
                materialize_project_attachment(
                    destination.docs, destination.store, filename, sha256, size, destination=target
                )
                personal = (
                    {
                        key: item
                        for key, item in dict(mine.metadata_json or {}).items()
                        if key in {"display_name", "archived"}
                    }
                    if mine is not None
                    else {}
                )
                if mine is None:
                    mine = Publication(
                        filename=filename, document_id=document_id, object_sha256=sha256, size_bytes=size
                    )
                    session.add(mine)
                mine.object_sha256, mine.size_bytes, mine.project = sha256, size, ""
                mine.source_frontier = mine.comment_frontier = mine.annotation_frontier = 0
                mine.metadata_json = {
                    **metadata,
                    "filename": filename,
                    "pdf_sha256": sha256,
                    "kind": metadata.get("kind", "unlinked"),
                    **personal,
                }
                session.commit()
                write_library_index(session, destination.docs)
        except (ProjectLinkError, ProjectAttachmentError, OSError, ValueError) as error:
            self._record_error(default + "/" + filename, error)
            return False
        self.written.add(destination.library_id)
        self.stats["pdfs" if destination is self.member else "pdfs_to_owner"] += 1
        return True

    def _remove_pdf(self, handle: LibraryHandle, filename: str, sha256: str, document_id: str) -> bool:
        """Remove an imported PDF from ``handle``'s Library, as the other person did from theirs
        (``POST /v1/library/removals``): its cards and comments go, its object stays."""
        from .document_deletion import retire_document_items
        from .library import write_library_index
        from .sources import worktree_lock

        with handle.session() as session, worktree_lock(handle.worktree):
            publication = session.get(Publication, filename)
            if publication is None:
                return True
            if (
                publication.document_id != document_id
                or publication.object_sha256 != sha256
                or (publication.metadata_json or {}).get("kind") != "unlinked"
            ):
                return False
            retire_document_items(
                session,
                handle.store,
                operation_id=f"library-removal:{filename}:{sha256}",
                filenames={filename},
            )
            current_pdf = handle.docs / "current_pdfs" / filename
            if current_pdf.is_file():
                current_pdf.unlink()
            session.delete(publication)
            session.commit()
            try:
                write_library_index(session, handle.docs)
            except OSError as error:
                LOG.warning("project link %s: library index: %s", self.link_id, error)
        self.written.add(handle.library_id)
        self.stats["pdfs_removed"] += 1
        return True

    # ---------------------------------------------------------- comments

    def _sync_comments(self, value: dict, member_value: dict | None) -> None:
        """Comment threads of the Project's documents, both ways (15).

        Each comment is compared as the Project record is, against the comment both Libraries
        last had (its base, kept in A's object store): one side's change is copied, what both
        changed is merged field by field (a field both changed takes the later change, the
        owner's on a tie), so a deletion and an edit give a tombstone that keeps the edited text.
        With no base the Library that lacks the comment gets it. Roots come before replies.
        Notes, and comments retired with their document in either Library (each Library retires
        those itself), are not compared.
        """
        roots, replies, owner_rows, member_rows = _link_comments(
            self.owner, self.member, value, member_value, self.folders
        )
        states = self._record_states(COMMENT_STATE, (roots | replies).__contains__)
        bases: dict[str, dict] = {}
        wrote = False
        for comment_id in sorted(roots):
            wrote |= self._compare_comment(
                comment_id, owner_rows.get(comment_id), member_rows.get(comment_id), states, bases
            )
        if replies:
            if wrote:
                # A root deletion copied into a Library tombstoned that Library's replies.
                owner_rows, member_rows = _comment_rows(self.owner), _comment_rows(self.member)
            for comment_id in _parents_first(replies, owner_rows, member_rows):
                self._compare_comment(
                    comment_id, owner_rows.get(comment_id), member_rows.get(comment_id), states, bases
                )
        self._save_bases(COMMENT_STATE, bases)

    def _member_configuration(self) -> dict | None:
        from . import project_configuration as pc

        with self.member.session() as session:
            try:
                return pc.canonical_for_project(session, self.member.store, self.project_id)
            except (ValueError, OSError):
                return None

    def _linked_ids(self, prefix: str) -> set[str]:
        """The IDs of the records of one kind (``prefix``) that have a row of the link."""
        with self.owner.session() as session:
            return {
                path[len(prefix) :]
                for path in session.scalars(
                    select(ProjectLinkPath.path).where(
                        ProjectLinkPath.link_id == self.link_id,
                        ProjectLinkPath.path.startswith(prefix, autoescape=True),
                    )
                )
            }

    def _record_states(self, prefix: str, keep: Callable[[str], bool]) -> dict[str, str | None]:
        """The rows of one kind of record of the link (``prefix``: comments, document comments):
        record ID -> its base object (None while it has none). Rows of records that are not the
        Project's any more (``keep`` refuses them) go: declared again later, they are compared afresh."""
        states: dict[str, str | None] = {}
        with self.owner.session() as session:
            for row in session.scalars(
                select(ProjectLinkPath).where(
                    ProjectLinkPath.link_id == self.link_id,
                    ProjectLinkPath.path.startswith(prefix, autoescape=True),
                )
            ):
                record_id = row.path[len(prefix) :]
                if not keep(record_id):
                    session.delete(row)
                else:
                    states[record_id] = row.base_sha256 if row.base_present else None
            session.commit()
        return states

    def _desired(
        self,
        path: str,
        what: str,
        a: _RecordRow | None,
        b: _RecordRow | None,
        va: dict | None,
        vb: dict | None,
        base: dict | None,
        *,
        compared: Callable[[dict], dict],
        merge: Callable[[dict, dict, dict, bool], dict],
        document_of: Callable[[dict], str | None],
    ) -> tuple[dict, _RecordRow] | None:
        """What both Libraries are to have of one record that differs (15.2): (the value, the row
        whose stamps a write takes), or None for a collision, recorded on ``path``.

        Only one side has it: that side's. One side changed since the base: that side's. Both
        changed: ``merge`` (``owner_later`` says which side changed last). Both have it and there is
        no base: the later change, unless the records are on different documents (``document_of``
        their payloads), which means another record has this ID in the other Library.
        """
        if va is None:
            return vb, b
        if vb is None:
            return va, a
        if base is None:
            if document_of(a.payload) != document_of(b.payload):
                self._record_error(path, f"another {what} has this {what}'s ID in the other Library")
                return None
            # Both have it and neither has a base (a link compared afresh): the later change is taken.
            return (va, a) if _moment(a) >= _moment(b) else (vb, b)
        compared_base = compared(base)
        if compared(vb) == compared_base:
            return va, a
        if compared(va) == compared_base:
            return vb, b
        owner_later = _moment(a) >= _moment(b)
        return merge(base, va, vb, owner_later), (a if owner_later else b)

    def _compare_comment(
        self,
        comment_id: str,
        a: _RecordRow | None,
        b: _RecordRow | None,
        states: dict[str, str | None],
        bases: dict[str, dict],
    ) -> bool:
        """Compare one comment and copy what changed (15); True when it wrote something."""
        if a is None and b is None:
            return False
        # Shared again after the member had left by removing the copy (9.4): what B still holds
        # takes A's state, the comments B retired with the Project included.
        restore = self.taking_owner_state and a is not None and _retired_with_document(b)
        if (_retired_with_document(a) or _retired_with_document(b)) and not (
            restore and not _retired_with_document(a)
        ):
            return False
        managed = _managed(a, b)
        va = _comment_value(a.payload) if a is not None else None
        vb = _comment_value(b.payload) if b is not None else None
        base_sha256 = states.get(comment_id)
        if restore:
            if not self._write_comment(
                self.member, comment_id, va, stamps=a.payload, theirs=a, managed=managed
            ):
                return False
            bases[comment_id] = va
            return True
        if va is not None and vb is not None and _compared(va, managed) == _compared(vb, managed):
            wrote = self._adopt_scope(comment_id, a, b, managed)
            if base_sha256 != _digest(va):
                bases[comment_id] = va
            return wrote
        decided = self._desired(
            COMMENT_STATE + comment_id,
            "comment",
            a,
            b,
            va,
            vb,
            self._record_base(base_sha256),
            compared=lambda value: _compared(value, managed),
            merge=lambda base, mine, theirs, owner_later: _merge_fields(
                base, mine, theirs, owner_later=owner_later
            ),
            document_of=_document_of,
        )
        if decided is None:
            return False
        desired, stamps = decided
        wrote, complete = False, True
        for target, current, theirs in ((self.owner, va, b), (self.member, vb, a)):
            if current is not None and _compared(current, managed) == _compared(desired, managed):
                continue
            done = self._write_comment(
                target, comment_id, desired, stamps=stamps.payload, theirs=theirs, managed=managed
            )
            wrote |= done
            complete &= done
        if complete:
            bases[comment_id] = desired
        return wrote

    def _adopt_scope(self, comment_id: str, a: _RecordRow, b: _RecordRow, managed: bool) -> bool:
        """A PDF-only copy takes the other Library's source-linked scope (15): the marker that links
        it was inserted where the comment was made, and reaches this Library with the sources."""
        wrote = False
        for target, mine, theirs in ((self.owner, a, b), (self.member, b, a)):
            if (
                not mine.deleted
                and (mine.payload.get("scope") or {}).get("state") == "pdf_only"
                and (theirs.payload.get("scope") or {}).get("state") == "source_linked"
            ):
                wrote |= self._write_comment(
                    target,
                    comment_id,
                    _comment_value(mine.payload),
                    stamps=mine.payload,
                    theirs=theirs,
                    managed=managed,
                )
        return wrote

    def _write_comment(
        self,
        target: LibraryHandle,
        comment_id: str,
        desired: dict,
        *,
        stamps: dict,
        theirs: _RecordRow,
        managed: bool,
    ) -> bool:
        """Write ``desired`` into ``target``'s Library as its link device (15); True when it is there.

        A new copy takes everything else from the other Library's comment (its scope and source
        authority included) and names who made it (``shared_author``); an existing one keeps its
        own derived fields, except that a PDF-only copy takes the other side's source-linked scope.
        The objects the comment names (its PDF, HTML edition, review version) are copied first.
        The write projects the comment as a client's does, without an anchor job, and a root
        deleted here tombstones its replies here.
        """
        from .logical_comments import (
            LOGICAL_COMMENT_COLLECTION,
            project_logical_comment_to_origin,
            tombstone_thread_replies,
        )
        from .operations import apply_operation
        from .schemas import OperationInput

        path = COMMENT_STATE + comment_id
        other = self.member if target is self.owner else self.owner
        device = self.owner_device if target is self.owner else self.member_device
        key = ("logical_comment", LOGICAL_COMMENT_COLLECTION, comment_id)
        provenance = self._record_provenance(other, theirs, "comment_id")
        try:
            with target.session() as session:
                self._copy_record_objects(other, target, session, "logical_comment", desired)
                entity = session.get(Entity, key)
                if entity is None:
                    payload = {
                        name: copy.deepcopy(item)
                        for name, item in theirs.payload.items()
                        if name not in SERVER_COMMENT_FIELDS
                    }
                    payload.update(copy.deepcopy(desired))
                    maker = _shared_author(theirs.payload) or self._username(other)
                    if maker and maker != self._username(target):
                        payload["shared_author"] = {"username": maker}
                    revision, was_deleted = 0, False
                else:
                    mine = entity.payload if isinstance(entity.payload, dict) else {}
                    payload = {
                        name: copy.deepcopy(item)
                        for name, item in mine.items()
                        if name in SERVER_COMMENT_FIELDS or name in LOCAL_COMMENT_FIELDS
                    }
                    payload.pop("_source_submission_sha256", None)
                    payload.update(copy.deepcopy(desired))
                    if managed and "contents" in mine:
                        # Its text comes from this Library's source marker, which crosses with the sources.
                        payload["contents"] = mine["contents"]
                    for name in ("updated_at", "origin_id"):
                        if stamps.get(name):
                            payload[name] = stamps[name]
                    if (mine.get("scope") or {}).get("state") == "pdf_only" and (
                        theirs.payload.get("scope") or {}
                    ).get("state") == "source_linked":
                        payload["scope"] = copy.deepcopy(theirs.payload["scope"])
                    revision, was_deleted = entity.revision, entity.deleted
                payload["revision"] = revision + 1
                if not payload.get("deleted"):
                    # Restored: this Library's evidence of the deletion goes with it.
                    for name in ("deletion_reason", "document_deletion", "source_deletion"):
                        payload.pop(name, None)
                parent_id = payload.get("parent_id")
                if parent_id and not payload.get("deleted"):
                    parent = session.get(Entity, ("logical_comment", LOGICAL_COMMENT_COLLECTION, parent_id))
                    if parent is None:
                        return False  # it waits for its thread
                    if parent.deleted:
                        # The thread was deleted here: the reply arrives as a tombstone (restorable).
                        payload["deleted"] = True
                operation_id = _uuid(
                    self.link_id,
                    "comment",
                    target.library_id,
                    comment_id,
                    revision,
                    _digest(_comment_value(payload)),
                )
                if session.scalar(
                    select(Operation.operation_id).where(Operation.operation_id == operation_id)
                ):
                    return True
                operation = OperationInput(
                    operation_id=operation_id,
                    device_sequence=_next_sequence(session, device),
                    entity_type="logical_comment",
                    entity_id=comment_id,
                    collection=LOGICAL_COMMENT_COLLECTION,
                    base_revision=revision,
                    client_timestamp=str(payload.get("updated_at") or _iso(utc_now()))[:64],
                    payload=payload,
                )
                result = apply_operation(
                    session, device, operation, provenance=provenance, object_store=target.store
                )
                written = session.get(Entity, key)
                if result.outcome == "applied" and written is not None:
                    # Writes with provenance are not projected by apply_operation. No anchor job: the
                    # marker comes from the Library where the comment was made.
                    project_logical_comment_to_origin(session, operation, written, target.store, anchor=False)
                    if written.deleted and not was_deleted and not written.payload.get("parent_id"):
                        tombstone_thread_replies(session, written, source_operation_id=operation_id)
                session.commit()
        except WRITE_ERRORS as error:
            self._record_error(path, error)
            return False
        self.written.add(target.library_id)
        self.stats["comments" if target is self.member else "comments_to_owner"] += 1
        return True

    def _copy_record_objects(
        self,
        origin: LibraryHandle,
        destination: LibraryHandle,
        session: Session,
        entity_type: str,
        value: dict,
    ) -> None:
        """The objects a record names, from ``origin`` into ``destination`` (``session`` is the
        destination's), as far as ``origin`` holds them: those pdf_retention keeps while the record
        exists (``record_object_ids``). For a comment, the PDF it was made on, the HTML edition it was
        made in (with the edition's files) and its review version; for a document comment, its PDF
        snapshot, the HTML attachment page it was made in, its pictures and its review version."""
        from .html_edition.jobs import edition_object_ids
        from .pdf_retention import record_object_ids

        pdfs, editions, others = record_object_ids(entity_type, value)
        wanted: dict[str, str | None] = dict.fromkeys(pdfs, "application/pdf")
        for edition in sorted(editions):
            for item in sorted(edition_object_ids(origin.store, edition)):
                if _is_sha256(item):
                    wanted.setdefault(item, None)
        for item in others:
            wanted.setdefault(item, None)
        for sha256, media_type in sorted(wanted.items()):
            record = session.get(ObjectRecord, sha256)
            if record is not None and destination.store.matches(sha256, record.size_bytes):
                continue
            with origin.session() as origin_session:
                held = origin_session.get(ObjectRecord, sha256)
                if held is None or not origin.store.matches(sha256, held.size_bytes):
                    continue
                media_type = media_type or held.media_type
            _copy_object(origin, destination, session, sha256, media_type)

    def _record_provenance(self, origin: LibraryHandle, row: _RecordRow, id_field: str) -> str:
        """The provenance of a record the link copies from ``origin`` (15.3): the link, the origin
        Library and its username, the device and operation of the record's last write there, its ID."""
        device_id = operation_id = None
        if row.winner:
            with origin.session() as session:
                operation = session.scalar(select(Operation).where(Operation.operation_id == row.winner))
                if operation is not None:
                    device_id, operation_id = operation.device_id, operation.operation_id
        return PROVENANCE_PREFIX + json.dumps(
            {
                "link_id": self.link_id,
                "library": origin.library_id,
                "username": self._username(origin),
                "device_id": device_id,
                "operation_id": operation_id,
                id_field: row.payload.get(id_field),
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    def _username(self, handle: LibraryHandle) -> str:
        return self.owner_username if handle is self.owner else self.member_username

    def _save_bases(self, prefix: str, bases: dict[str, dict]) -> None:
        """Keep each record's new base (canonical JSON in A's store) on its row ``prefix`` + ID."""
        if not bases:
            return
        now = utc_now()
        with self.owner.session() as session:
            for record_id, value in sorted(bases.items()):
                stored = self.owner.store.put_bytes(session, _canonical(value), "application/json")
                path = prefix + record_id
                state = session.get(ProjectLinkPath, (self.link_id, path))
                if state is None:
                    state = ProjectLinkPath(
                        link_id=self.link_id, path=path, owner_revision=0, member_revision=0
                    )
                    session.add(state)
                state.base_sha256, state.base_present = stored.sha256, True
                state.last_error = None
                state.updated_at = now
            session.commit()
        for record_id in bases:
            self.errors.pop(prefix + record_id, None)

    # ---------------------------------------------------------- document comments

    def _sync_feedback(self, value: dict, member_value: dict | None) -> None:
        """The comments of the Project's documents made with "Comment…", both ways (15.5).

        They are document feedback records of a kind the link shares (SHARED_FEEDBACK_KINDS) in
        either Library, on a document either configuration declares, or ones the link shares
        already (they have a row), whatever their kind is now. Each is compared as a comment is
        (15.2), against the record both Libraries last had, without the fields each Library keeps
        for itself (LOCAL_FEEDBACK_FIELDS).
        """
        shared, owner_rows, member_rows = _link_feedback(
            self.owner, self.member, value, member_value, self._linked_ids(FEEDBACK_STATE)
        )
        states = self._record_states(FEEDBACK_STATE, shared.__contains__)
        bases: dict[str, dict] = {}
        for feedback_id in sorted(shared):
            self._compare_feedback(
                feedback_id, owner_rows.get(feedback_id), member_rows.get(feedback_id), states, bases
            )
        self._save_bases(FEEDBACK_STATE, bases)

    def _compare_feedback(
        self,
        feedback_id: str,
        a: _RecordRow | None,
        b: _RecordRow | None,
        states: dict[str, str | None],
        bases: dict[str, dict],
    ) -> bool:
        """Compare one document comment and copy what changed (15.5); True when it wrote something."""
        va = _feedback_value(a.payload) if a is not None else None
        vb = _feedback_value(b.payload) if b is not None else None
        base_sha256 = states.get(feedback_id)
        if va is not None and va == vb:
            if base_sha256 != _digest(va):
                bases[feedback_id] = va
            return False

        def merge(base: dict, mine: dict, theirs: dict, owner_later: bool) -> dict:
            # A field both changed takes the later change; should the merged record not be a valid
            # one (a kind change on one side, a resolution on the other), the later side's is taken.
            merged = _merge_fields(base, mine, theirs, owner_later=owner_later, groups=FEEDBACK_FIELD_GROUPS)
            later = mine if owner_later else theirs
            return merged if _valid_feedback({**_feedback_local(a.payload), **merged}) else later

        decided = self._desired(
            FEEDBACK_STATE + feedback_id,
            "document comment",
            a,
            b,
            va,
            vb,
            self._record_base(base_sha256),
            compared=lambda value: value,
            merge=merge,
            document_of=_feedback_document,
        )
        if decided is None:
            return False
        desired, stamps = decided
        wrote, complete = False, True
        for target, current, theirs in ((self.owner, va, b), (self.member, vb, a)):
            if current == desired:
                continue
            done = self._write_feedback(target, feedback_id, desired, stamps=stamps.payload, theirs=theirs)
            wrote |= done
            complete &= done
        if complete:
            bases[feedback_id] = desired
        return wrote

    def _write_feedback(
        self, target: LibraryHandle, feedback_id: str, desired: dict, *, stamps: dict, theirs: _RecordRow
    ) -> bool:
        """Write ``desired`` into ``target``'s Library as its link device (15.5); True when it is there.

        A new copy takes the anchor and creation facts from the other Library's record and names who
        made it (``shared_author``); an existing record keeps its own. The write takes the stamps
        (``updated_at``, ``origin_id``) of the side whose change it copies and the next revision of
        the record in ``target``, so it wins there as an app's next edit would (document-feedback.md
        3). The objects the record names are copied first. Feedback has no render impact: no build
        is asked for.
        """
        from .operations import apply_operation
        from .schemas import OperationInput

        path = FEEDBACK_STATE + feedback_id
        other = self.member if target is self.owner else self.owner
        device = self.owner_device if target is self.owner else self.member_device
        key = ("document_feedback", FEEDBACK_COLLECTION, feedback_id)
        provenance = self._record_provenance(other, theirs, "feedback_id")
        try:
            with target.session() as session:
                entity = session.get(Entity, key)
                if entity is None:
                    payload = _feedback_local(theirs.payload)
                    payload.pop("shared_author", None)
                    # Their star is theirs (document-feedback.md 14).
                    payload.pop("starred", None)
                    maker = _shared_author(theirs.payload) or self._username(other)
                    if maker and maker != self._username(target):
                        payload["shared_author"] = {"username": maker}
                    revision = 0
                else:
                    payload = _feedback_local(entity.payload if isinstance(entity.payload, dict) else {})
                    revision = entity.revision
                payload.update(copy.deepcopy(desired))
                for name in ("updated_at", "origin_id"):
                    if stamps.get(name):
                        payload[name] = stamps[name]
                payload["revision"] = revision + 1
                self._copy_record_objects(other, target, session, "document_feedback", payload)
                operation_id = _uuid(
                    self.link_id, "feedback", target.library_id, feedback_id, revision, _digest(desired)
                )
                if session.scalar(
                    select(Operation.operation_id).where(Operation.operation_id == operation_id)
                ):
                    return True
                operation = OperationInput(
                    operation_id=operation_id,
                    device_sequence=_next_sequence(session, device),
                    entity_type="document_feedback",
                    entity_id=feedback_id,
                    collection=FEEDBACK_COLLECTION,
                    base_revision=revision,
                    client_timestamp=str(payload.get("updated_at") or _iso(utc_now()))[:64],
                    payload=payload,
                )
                result = apply_operation(
                    session, device, operation, provenance=provenance, object_store=target.store
                )
                session.commit()
        except WRITE_ERRORS as error:
            self._record_error(path, error)
            return False
        if result.outcome not in ("applied", "duplicate"):
            # An app's write of the same revision won meanwhile: compared again next time.
            return False
        self.stats["feedback" if target is self.member else "feedback_to_owner"] += 1
        return True

    def _sync_build_inputs(self, folders: list[str], *, seeding: bool) -> None:
        """The newest build-input snapshot of each target of the Project's folders, both ways (2)."""

        def newest(handle: LibraryHandle) -> dict[str, BuildInputSnapshot]:
            with handle.session() as session:
                rows = list(
                    session.scalars(
                        select(BuildInputSnapshot).where(
                            BuildInputSnapshot.project.in_(folders), BuildInputSnapshot.schema_version == 3
                        )
                    )
                )
                for row in rows:
                    session.expunge(row)
            result: dict[str, BuildInputSnapshot] = {}
            for row in rows:
                held = result.get(row.target)
                if held is None or _utc(row.created_at) > _utc(held.created_at):
                    result[row.target] = row
            return result

        if not folders:
            return
        owner_newest, member_newest = newest(self.owner), newest(self.member)
        for source, destination, device, theirs, ours in (
            (self.owner, self.member, self.member_device, owner_newest, member_newest),
            (self.member, self.owner, self.owner_device, member_newest, owner_newest),
        ):
            for target, snapshot in sorted(theirs.items()):
                held = ours.get(target)
                if held is not None and (
                    held.sha256 == snapshot.sha256 or _utc(held.created_at) >= _utc(snapshot.created_at)
                ):
                    continue
                if held is not None and _drops_inputs(held, snapshot):
                    # A list without inputs this Library builds with is not copied: a device that has not
                    # downloaded them yet sends one, and the PDF would no longer build here (an unused
                    # input does no harm). The other Library's own Sync sends a removal again.
                    self.stats["build_inputs_held"] += 1
                    continue
                with destination.session() as session:
                    if session.get(BuildInputSnapshot, snapshot.sha256) is not None:
                        continue
                    try:
                        _copy_object(
                            source,
                            destination,
                            session,
                            snapshot.manifest_object_sha256,
                            "application/vnd.thoughts.build-input-snapshot+json",
                        )
                        for entry in snapshot.entries_json:
                            _copy_object(source, destination, session, entry["sha256"])
                    except (OSError, ValueError, KeyError) as error:
                        session.rollback()
                        self._record_error(target, f"build inputs: {error}")
                        continue
                    session.add(
                        BuildInputSnapshot(
                            sha256=snapshot.sha256,
                            schema_version=snapshot.schema_version,
                            target=snapshot.target,
                            project=snapshot.project,
                            discovery_policy=snapshot.discovery_policy,
                            manifest_object_sha256=snapshot.manifest_object_sha256,
                            entries_json=copy.deepcopy(snapshot.entries_json),
                            created_by=device,
                            created_at=_utc(snapshot.created_at),
                        )
                    )
                    session.commit()
                self.written.add(destination.library_id)
                self.stats["build_inputs"] += 1


def _publication(handle: LibraryHandle, filename: str) -> tuple[str, int, str] | None:
    """(object SHA-256, size, document ID) of a Library's publication, or None."""
    with handle.session() as session:
        publication = session.get(Publication, filename)
        if publication is None:
            return None
        return publication.object_sha256, publication.size_bytes, publication.document_id


# ------------------------------------------------------------------ comments (15)


class _RecordRow(NamedTuple):
    """One Library's record of one comment (a logical comment or a document comment)."""

    revision: int
    deleted: bool
    payload: dict
    winner: str | None


def _record_rows(
    handle: LibraryHandle, entity_type: str, collection: str, ids: set[str] | None = None
) -> dict[str, _RecordRow]:
    """One Library's records of one kind (all of them, or those of ``ids``)."""
    query = select(
        Entity.entity_id, Entity.revision, Entity.deleted, Entity.payload, Entity.winner_operation_id
    ).where(Entity.entity_type == entity_type, Entity.collection == collection)
    with handle.session() as session:
        if ids is None:
            rows = session.execute(query).all()
        else:
            wanted = sorted(ids)
            rows = [
                row
                for start in range(0, len(wanted), RECORD_BATCH)
                for row in session.execute(
                    query.where(Entity.entity_id.in_(wanted[start : start + RECORD_BATCH]))
                ).all()
            ]
    return {
        entity_id: _RecordRow(
            int(revision or 0), bool(deleted), payload if isinstance(payload, dict) else {}, winner
        )
        for entity_id, revision, deleted, payload, winner in rows
    }


def _comment_rows(handle: LibraryHandle) -> dict[str, _RecordRow]:
    from .logical_comments import LOGICAL_COMMENT_COLLECTION

    return _record_rows(handle, "logical_comment", LOGICAL_COMMENT_COLLECTION)


def _project_documents(owner_value: dict | None, member_value: dict | None) -> tuple[set[str], set[str]]:
    """(document IDs, PDF filenames) of the Project: those either Library's configuration declares,
    its folders' document IDs included (15.1)."""
    from . import project_configuration as pc

    document_ids: set[str] = set()
    filenames: set[str] = set()
    for configuration in (owner_value, member_value):
        if configuration is None:
            continue
        for document in configuration["documents"]:
            document_ids.add(document["document_id"])
            with suppress(KeyError, TypeError, ValueError):
                filenames.add(pc.declared_filename(configuration, document))
        document_ids |= {folder["document_id"] for folder in configuration["source_folders"]}
    return document_ids, filenames


def _is_note(payload: dict) -> bool:
    """A standalone note (not a document's comment), or a reply to one: never shared."""
    return (
        payload.get("subtype") == "Note"
        or (payload.get("scope") or {}).get("state") == "standalone"
        or not isinstance(payload.get("origin"), dict)
    )


def _link_comments(
    owner: LibraryHandle,
    member: LibraryHandle,
    owner_value: dict | None,
    member_value: dict | None,
    folders: list[str],
) -> tuple[set[str], set[str], dict[str, _RecordRow], dict[str, _RecordRow]]:
    """The comments of a link (15): (roots, replies, the owner's rows, the member's rows).

    A thread is the Project's when its root, in either Library, is not a note and was made on a
    document either Library's configuration of the Project declares (its ``origin.document_id``,
    else its ``origin.collection`` as a PDF filename of the Project), or is linked to a source of a
    linked folder (``scope.source_file``). Replies follow their root.
    """
    from .source_owner import owner_of

    document_ids, filenames = _project_documents(owner_value, member_value)
    linked = set(folders)

    def belongs(payload: dict) -> bool:
        if payload.get("parent_id") or _is_note(payload):
            return False
        origin = payload["origin"]
        if origin.get("document_id") in document_ids:
            return True
        collection = origin.get("collection")
        if isinstance(collection, str) and collection and collection + ".pdf" in filenames:
            return True
        source = (payload.get("scope") or {}).get("source_file")
        return isinstance(source, str) and owner_of(source) in linked

    owner_rows, member_rows = _comment_rows(owner), _comment_rows(member)
    roots = {
        comment_id
        for rows in (owner_rows, member_rows)
        for comment_id, row in rows.items()
        if belongs(row.payload)
    }
    replies = {
        comment_id
        for rows in (owner_rows, member_rows)
        for comment_id, row in rows.items()
        if row.payload.get("parent_id")
        and not _is_note(row.payload)
        and row.payload.get("thread_root_id") in roots
    } - roots
    return roots, replies, owner_rows, member_rows


def _link_feedback(
    owner: LibraryHandle,
    member: LibraryHandle,
    owner_value: dict | None,
    member_value: dict | None,
    linked: set[str],
) -> tuple[set[str], dict[str, _RecordRow], dict[str, _RecordRow]]:
    """The document comments a link shares (15.5): (their IDs, the owner's rows, the member's rows).

    A record is the link's when its document (``anchor.pdf.document_id``) is one either Library's
    configuration declares and its kind is one the link shares (SHARED_FEEDBACK_KINDS) in either
    Library, or the link shares it already (``linked``: it has a row), whatever its kind is now. Only
    those records are read: a Library's likes, dislikes and drawings can be many and large.
    """
    document_ids, _filenames = _project_documents(owner_value, member_value)
    candidates = set(linked)
    for handle in (owner, member):
        with handle.session() as session:
            candidates.update(
                session.scalars(
                    select(Entity.entity_id).where(
                        Entity.entity_type == "document_feedback",
                        Entity.collection == FEEDBACK_COLLECTION,
                        Entity.payload["kind"].as_string().in_(sorted(SHARED_FEEDBACK_KINDS)),
                    )
                )
            )
    owner_rows = _record_rows(owner, "document_feedback", FEEDBACK_COLLECTION, candidates)
    member_rows = _record_rows(member, "document_feedback", FEEDBACK_COLLECTION, candidates)
    shared = {
        feedback_id
        for rows in (owner_rows, member_rows)
        for feedback_id, row in rows.items()
        if _feedback_document(row.payload) in document_ids
    }
    return shared, owner_rows, member_rows


def _feedback_value(payload: dict) -> dict:
    """What of a document comment the link compares and copies: everything but the fields each
    Library keeps for itself (LOCAL_FEEDBACK_FIELDS)."""
    return {key: copy.deepcopy(value) for key, value in payload.items() if key not in LOCAL_FEEDBACK_FIELDS}


def _feedback_local(payload: dict) -> dict:
    """The fields of a document comment its Library keeps for itself (LOCAL_FEEDBACK_FIELDS)."""
    return {key: copy.deepcopy(value) for key, value in payload.items() if key in LOCAL_FEEDBACK_FIELDS}


def _feedback_document(payload: dict) -> str | None:
    anchor = payload.get("anchor")
    pdf = anchor.get("pdf") if isinstance(anchor, dict) else None
    return pdf.get("document_id") if isinstance(pdf, dict) else None


def _valid_feedback(payload: dict) -> bool:
    """Whether ``payload`` passes the validation of an app's document feedback write."""
    from pydantic import ValidationError

    from .schemas import DocumentFeedbackPayload

    try:
        DocumentFeedbackPayload.model_validate(payload)
    except ValidationError:
        return False
    return True


def _parents_first(
    replies: set[str], owner_rows: dict[str, _RecordRow], member_rows: dict[str, _RecordRow]
) -> list[str]:
    """Replies ordered so that a reply comes after the reply it answers."""

    def parent(comment_id: str) -> str | None:
        row = owner_rows.get(comment_id) or member_rows.get(comment_id)
        return row.payload.get("parent_id") if row is not None else None

    ordered: list[str] = []
    done: set[str] = set()
    pending = sorted(replies)
    while pending:
        ready = [item for item in pending if parent(item) not in replies or parent(item) in done] or pending
        ordered += ready
        done |= set(ready)
        pending = [item for item in pending if item not in done]
    return ordered


def _retired_with_document(row: _RecordRow | None) -> bool:
    """Deleted because its document left that Library: each Library retires (and restores) those itself."""
    if row is None or not row.deleted:
        return False
    return row.payload.get("deletion_reason") == "document_deleted" or isinstance(
        row.payload.get("document_deletion"), dict
    )


def _managed(*rows: _RecordRow | None) -> bool:
    """A root whose text a source marker holds (``source_authority`` client-v1) in either Library:
    its text crosses with the source, so the comment's ``contents`` are not compared."""
    present = [row for row in rows if row is not None]
    return (
        bool(present)
        and not present[0].payload.get("parent_id")
        and any(row.payload.get("source_authority") == "client-v1" for row in present)
    )


def _comment_value(payload: dict) -> dict:
    """What of a comment the link compares and copies: everything but the fields each Library sets
    or keeps for itself (SERVER_COMMENT_FIELDS, LOCAL_COMMENT_FIELDS)."""
    return {
        key: copy.deepcopy(value)
        for key, value in payload.items()
        if key not in SERVER_COMMENT_FIELDS and key not in LOCAL_COMMENT_FIELDS
    }


def _compared(value: dict, managed: bool) -> dict:
    return {key: item for key, item in value.items() if not (managed and key == "contents")}


def _canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _digest(value: dict) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _document_of(value: dict) -> str | None:
    origin = value.get("origin")
    return origin.get("document_id") if isinstance(origin, dict) else None


def _shared_author(payload: dict) -> str | None:
    author = payload.get("shared_author")
    username = author.get("username") if isinstance(author, dict) else None
    return username if isinstance(username, str) and username else None


def _is_sha256(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= SHA256_TEXT


def _moment(row: _RecordRow) -> datetime:
    """When a comment's content last changed (``content_updated_at``, else its update or creation)."""
    for key in ("content_updated_at", "updated_at", "created_at"):
        text = row.payload.get(key)
        if not isinstance(text, str) or not text:
            continue
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            continue
        return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    return datetime(1970, 1, 1, tzinfo=UTC)


def _merge_fields(
    base: dict, owner: dict, member: dict, *, owner_later: bool, groups: tuple[tuple[str, ...], ...] = ()
) -> dict:
    """Field-wise three-way merge of a record both Libraries changed (15.2): a field one side changed
    takes that side's value, a field both changed the later side's. Values are taken whole (a
    colour or a location is not merged inside), and so are the fields of each of ``groups``."""
    grouped = {key: group for group in groups for key in group}
    result: dict = {}
    done: set[str] = set()
    for key in list(owner) + [key for key in member if key not in owner]:
        if key in done:
            continue
        fields = grouped.get(key, (key,))
        done.update(fields)
        theirs = tuple(base.get(name, _MISSING) for name in fields)
        mine = tuple(owner.get(name, _MISSING) for name in fields)
        other = tuple(member.get(name, _MISSING) for name in fields)
        if mine == other or other == theirs:
            value = mine
        elif mine == theirs:
            value = other
        else:
            value = mine if owner_later else other
        for name, item in zip(fields, value, strict=True):
            if item is not _MISSING:
                result[name] = item
    return result


def _drops_inputs(held: BuildInputSnapshot, incoming: BuildInputSnapshot) -> bool:
    """Whether ``incoming`` leaves out a path of ``held`` (the newest build inputs of a target here).

    An HTML page of the folder does not count: which pages a PDF carries is the device's choice
    (``build_inputs.is_page_input``)."""
    from .build_inputs import is_page_input

    paths = {entry.get("path") for entry in incoming.entries_json or [] if isinstance(entry, dict)}
    return any(isinstance(entry, dict) and entry.get("path") not in paths and not is_page_input(entry, incoming.project)
               for entry in held.entries_json or [])


def _is_page_list(path: str) -> bool:
    """Whether ``path`` is a folder's list of HTML pages (``html_attachments.MANIFEST``)."""
    from .html_attachments import MANIFEST

    return path.endswith("/" + MANIFEST)


def _page_objects(path: str, content: bytes) -> list[str]:
    """The objects of the HTML pages a folder's page list names."""
    if not _is_page_list(path):
        return []
    try:
        entries = json.loads(content).get("attachments") or []
    except (ValueError, AttributeError):
        return []
    objects = {entry.get("object") or entry.get("sha256") for entry in entries if isinstance(entry, dict)}
    return sorted(sha for sha in objects if isinstance(sha, str) and len(sha) == 64)


def _manifest_pdf_objects(content: bytes) -> list[str]:
    """The fingerprints of the imported PDFs a Project configuration declares (``rendering``)."""
    try:
        rendering = json.loads(content).get("rendering") or {}
    except (ValueError, AttributeError):
        return []
    if not isinstance(rendering, dict):
        return []
    objects = {options.get("sha256") for options in rendering.values() if isinstance(options, dict)}
    return sorted(sha for sha in objects if isinstance(sha, str) and len(sha) == 64)


def _write_verified(store: ObjectStore, sha256: str, destination: Path) -> None:
    """Write an object to ``destination`` atomically unless it is there already."""
    import os
    import shutil

    if destination.is_file() and hashlib.sha256(destination.read_bytes()).hexdigest() == sha256:
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    try:
        with os.fdopen(descriptor, "wb") as output, store.open(sha256) as source:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def conflict_text(current: bytes, base: bytes, incoming: bytes) -> tuple[bytes, int]:
    """The merged text with conflict markers (``git merge-file``), and how many overlaps it shows."""
    with tempfile.TemporaryDirectory(prefix="thoughts-link-merge-") as directory:
        root = Path(directory)
        for name, content in (("current", current), ("base", base), ("incoming", incoming)):
            (root / name).write_bytes(content)
        try:
            completed = subprocess.run(
                [
                    "git",
                    "merge-file",
                    "-p",
                    "-L",
                    "FEDORA_CURRENT",
                    "-L",
                    "COMMON_BASE",
                    "-L",
                    "PHONE_INCOMING",
                    str(root / "current"),
                    str(root / "base"),
                    str(root / "incoming"),
                ],
                check=False,
                capture_output=True,
            )
        except OSError as error:
            raise SourceInfrastructureError(f"git merge-file could not start: {error}") from error
    if completed.returncode < 0 or completed.returncode > 127:
        raise SourceInfrastructureError(f"git merge-file failed with exit code {completed.returncode}")
    return completed.stdout, max(1, completed.stdout.count(b"<<<<<<< FEDORA_CURRENT"))


def _conflict_origin(session: Session, conflict: SourceConflict) -> Operation | None:
    """The operation that answered with ``conflict`` (as sources._resolve_conflict finds it)."""
    for operation in session.scalars(
        select(Operation)
        .where(
            Operation.entity_type == "source",
            Operation.entity_id == conflict.path,
            Operation.outcome == "conflict",
        )
        .order_by(Operation.server_sequence.desc())
    ):
        payload = operation.payload
        if (
            payload.get("conflict_id") == conflict.id
            or payload.get("returned_conflict_id") == conflict.id
            or (
                payload.get("conflict_id") is None
                and payload.get("base_sha256") == conflict.base_sha256
                and payload.get("incoming_sha256") == conflict.incoming_sha256
            )
        ):
            return operation
    return None


def _expected_revision(handle: LibraryHandle, conflict: SourceConflict) -> int:
    with handle.session() as session:
        origin = _conflict_origin(session, conflict)
        if origin is not None:
            return int(origin.payload.get("current_revision", origin.entity_revision or 0))
        source = session.get(SourceFile, conflict.path)
        return source.revision if source is not None else 0


def _current_conflict(handle: LibraryHandle, conflict_id: str) -> SourceConflict | None:
    """A conflict, or the open conflict that superseded it."""
    with handle.session() as session:
        conflict = session.get(SourceConflict, conflict_id)
        seen = set()
        while conflict is not None and conflict.status == "superseded" and conflict.id not in seen:
            seen.add(conflict.id)
            successor = None
            for operation in session.scalars(
                select(Operation).where(
                    Operation.entity_type == "source",
                    Operation.entity_id == conflict.path,
                    Operation.outcome == "conflict",
                )
            ):
                if operation.payload.get("conflict_id") == conflict.id and operation.payload.get(
                    "returned_conflict_id"
                ):
                    successor = session.get(SourceConflict, operation.payload["returned_conflict_id"])
                    break
            if successor is None:
                break
            conflict = successor
        if conflict is not None:
            session.expunge(conflict)
        return conflict


_RENDER_LOCK = threading.Lock()
_RENDER_WANTED: dict[str, str] = {}
_RENDER_LAST: dict[str, float] = {}


def request_render(handle: LibraryHandle, device_id: str) -> None:
    """Ask a Library for a render check, as a client does after Sync (8), at most every
    RENDER_SPACING_SECONDS per Library; a request within the spacing waits for the next round."""
    with _RENDER_LOCK:
        if time.monotonic() - _RENDER_LAST.get(handle.library_id, -1e9) < RENDER_SPACING_SECONDS:
            _RENDER_WANTED[handle.library_id] = device_id
            return
        _RENDER_LAST[handle.library_id] = time.monotonic()
        _RENDER_WANTED.pop(handle.library_id, None)
    _render(handle, device_id)


def flush_render_requests(handles: dict[str, LibraryHandle]) -> None:
    with _RENDER_LOCK:
        due = [
            (library, device)
            for library, device in _RENDER_WANTED.items()
            if library in handles
            and time.monotonic() - _RENDER_LAST.get(library, -1e9) >= RENDER_SPACING_SECONDS
        ]
        for library, _device in due:
            _RENDER_WANTED.pop(library, None)
            _RENDER_LAST[library] = time.monotonic()
    for library, device in due:
        _render(handles[library], device)


def _render(handle: LibraryHandle, device_id: str) -> None:
    """One render check; refused (ValueError) once more, it is made again at once.

    The check reads the Library's build inputs twice (conditional_render_check, then
    enqueue_build). A client's build-input snapshot committed in between makes the second
    read differ and the build request is refused ("requested build input snapshot does not
    exist"); seen on PostgreSQL, where the service checks while the apps keep syncing. The
    check made again reads the new inputs.
    """
    from .builds import conditional_render_check

    for attempt in (1, 2):
        try:
            with handle.session() as session:
                conditional_render_check(
                    session, device_id, "all", handle.settings.toolchain_key, store=handle.store
                )
                session.commit()
            return
        except ValueError as error:
            if attempt == 2:
                LOG.warning("project links: render check in Library %s refused: %s", handle.library_id, error)
        except Exception:  # noqa: BLE001 - best effort: the next client Sync builds
            LOG.exception("project links: render check in Library %s failed", handle.library_id)
            return


# ------------------------------------------------------------------ audit


def _produced(session: Session, path: str, sha256: str, deleted: bool) -> bool:
    """Whether an operation of this Library produced this version of ``path``."""
    for operation in session.scalars(
        select(Operation).where(
            Operation.entity_type == "source",
            Operation.entity_id == path,
            Operation.outcome.in_(("applied", "merged")),
        )
    ):
        payload = operation.payload
        if deleted and payload.get("deleted") and payload.get("result_sha256") == EMPTY_SHA256:
            return True
        if not deleted and payload.get("result_sha256") == sha256:
            return True
    return False


def audit_link(owner: LibraryHandle, member: LibraryHandle, link_id: str) -> dict:
    """Compare both copies of a link and check their integrity (10). Read-only."""
    from . import project_configuration as pc

    with owner.session() as session:
        link = session.get(ProjectLink, link_id)
        if link is None:
            raise ProjectLinkError("project_link_not_found", "No such link")
        folders = list(link.folders or [])
        states = {
            row.path: row
            for row in session.scalars(select(ProjectLinkPath).where(ProjectLinkPath.link_id == link_id))
        }
        for row in states.values():
            session.expunge(row)
        owner_versions = _versions(session, folders)
        status = link.status
    with member.session() as session:
        member_versions = _versions(session, folders)
    report = {
        "link_id": link_id,
        "status": status,
        "folders": folders,
        "paths": 0,
        "in_sync": 0,
        "pending": [],
        "conflicts": [],
        "problems": [],
        "warnings": [],
    }
    for path in sorted(set(owner_versions) | set(member_versions)):
        a, b = owner_versions.get(path) or _absent(path), member_versions.get(path) or _absent(path)
        if not a.present and not b.present:
            continue
        report["paths"] += 1
        state = states.get(path)
        for handle, version, side in ((owner, a, "owner"), (member, b, "member")):
            if not version.present:
                continue
            target = handle.store.path(version.object_sha256)
            try:
                actual = hashlib.sha256(target.read_bytes()).hexdigest()
            except OSError:
                report["problems"].append(
                    {
                        "path": path,
                        "library": handle.library_id,
                        "side": side,
                        "problem": "missing_object",
                        "sha256": version.object_sha256,
                    }
                )
                continue
            if actual != version.sha256 or actual != version.object_sha256:
                report["problems"].append(
                    {
                        "path": path,
                        "library": handle.library_id,
                        "side": side,
                        "problem": "corrupt_object",
                        "expected": version.sha256,
                        "actual": actual,
                    }
                )
            materialized = handle.worktree / path
            try:
                on_disk = hashlib.sha256(materialized.read_bytes()).hexdigest()
            except OSError:
                on_disk = None
            if on_disk != version.sha256:
                report["problems"].append(
                    {
                        "path": path,
                        "library": handle.library_id,
                        "side": side,
                        "problem": "worktree_differs",
                        "expected": version.sha256,
                        "actual": on_disk,
                    }
                )
            with handle.session() as session:
                explained = _produced(session, path, version.sha256, False)
            if not explained:
                entry = {
                    "path": path,
                    "library": handle.library_id,
                    "side": side,
                    "problem": "unexplained_version",
                    "sha256": version.sha256,
                }
                (report["problems"] if side == "member" else report["warnings"]).append(entry)
        if state is not None and (state.owner_conflict_id or state.member_conflict_id):
            report["conflicts"].append(
                {
                    "path": path,
                    "owner_conflict_id": state.owner_conflict_id,
                    "member_conflict_id": state.member_conflict_id,
                }
            )
        elif a.key == b.key:
            report["in_sync"] += 1
        else:
            base = (state.base_present, state.base_sha256 if state.base_present else None) if state else None
            changed = "member" if a.key == base else "owner" if b.key == base else "both"
            report["pending"].append({"path": path, "changed": changed})
    # Imported PDFs and listed pages: the objects both Libraries name.
    with owner.session() as session:
        value = pc.canonical_for_project(session, owner.store, link.project_id)
    if value is not None:
        for document in value["documents"]:
            if document["format"] != "pdf":
                continue
            filename = document["source"]["path"]
            for handle in (owner, member):
                with handle.session() as session:
                    publication = session.get(Publication, filename)
                    if publication is None or not handle.store.matches(
                        publication.object_sha256, publication.size_bytes
                    ):
                        report["problems"].append(
                            {"path": filename, "library": handle.library_id, "problem": "missing_object"}
                        )
        with member.session() as session:
            try:
                member_value = pc.canonical_for_project(session, member.store, link.project_id)
            except (ValueError, OSError):
                member_value = None
        report["comments"] = _audit_comments(owner, member, value, member_value, folders, states)
        report["document_comments"] = _audit_feedback(owner, member, value, member_value, states)
    report["ok"] = not report["problems"]
    return report


def _audit_comments(
    owner: LibraryHandle,
    member: LibraryHandle,
    value: dict,
    member_value: dict | None,
    folders: list[str],
    states: dict[str, ProjectLinkPath],
) -> dict:
    """The comments of a link (15): how many are compared and in sync, which wait to be copied
    (``changed``: the side that changed since the base, ``both``, or the only side that has it),
    and how many are not compared because a Library retired them with their document."""
    roots, replies, owner_rows, member_rows = _link_comments(owner, member, value, member_value, folders)
    report: dict = {"compared": 0, "in_sync": 0, "pending": [], "retired_with_document": 0}
    for comment_id in sorted(roots | replies):
        a, b = owner_rows.get(comment_id), member_rows.get(comment_id)
        if _retired_with_document(a) or _retired_with_document(b):
            report["retired_with_document"] += 1
            continue
        report["compared"] += 1
        managed = _managed(a, b)
        va = _compared(_comment_value(a.payload), managed) if a is not None else None
        vb = _compared(_comment_value(b.payload), managed) if b is not None else None
        if va is not None and va == vb:
            report["in_sync"] += 1
            continue
        base = _audit_base(owner, states.get(COMMENT_STATE + comment_id))
        base = _compared(base, managed) if base is not None else None
        report["pending"].append({"comment_id": comment_id, "changed": _changed_side(va, vb, base)})
    return report


def _audit_feedback(
    owner: LibraryHandle,
    member: LibraryHandle,
    value: dict,
    member_value: dict | None,
    states: dict[str, ProjectLinkPath],
) -> dict:
    """The document comments of a link (15.5), reported as its comments are."""
    linked = {path[len(FEEDBACK_STATE) :] for path in states if path.startswith(FEEDBACK_STATE)}
    shared, owner_rows, member_rows = _link_feedback(owner, member, value, member_value, linked)
    report: dict = {"compared": 0, "in_sync": 0, "pending": []}
    for feedback_id in sorted(shared):
        a, b = owner_rows.get(feedback_id), member_rows.get(feedback_id)
        report["compared"] += 1
        va = _feedback_value(a.payload) if a is not None else None
        vb = _feedback_value(b.payload) if b is not None else None
        if va is not None and va == vb:
            report["in_sync"] += 1
            continue
        base = _audit_base(owner, states.get(FEEDBACK_STATE + feedback_id))
        report["pending"].append({"feedback_id": feedback_id, "changed": _changed_side(va, vb, base)})
    return report


def _audit_base(owner: LibraryHandle, state: ProjectLinkPath | None) -> dict | None:
    if state is None or not state.base_present:
        return None
    with suppress(OSError, ValueError):
        base = json.loads(_read(owner, state.base_sha256))
        return base if isinstance(base, dict) else None
    return None


def _changed_side(va: dict | None, vb: dict | None, base: dict | None) -> str:
    """Which side changed a record that differs: the only side that has it, the side that changed
    since the base, or both."""
    if va is None or vb is None:
        return "member" if va is None else "owner"
    if base is None:
        return "both"
    return "owner" if vb == base else "member" if va == base else "both"


def audit_project_link(
    handles: dict[str, LibraryHandle], project: str, *, owner_library: str, member_username: str
) -> dict:
    owner, member, link = _find_link(
        handles, project, owner_library, member_username, statuses=(SEEDING, ACTIVE, ENDED)
    )
    return {"project_id": link.project_id, **audit_link(owner, member, link.id)}


# ------------------------------------------------------------------ the service


def _marker(handle: LibraryHandle) -> tuple:
    """A small fingerprint of what a link compares, read every POLL_SECONDS (4.4)."""
    with handle.session() as session:
        return (
            session.scalar(select(func.max(Operation.server_sequence))),
            session.scalar(
                select(func.count(SourceConflict.id)).where(SourceConflict.status.in_(OPEN_CONFLICTS))
            ),
            session.scalar(select(func.max(SourceConflict.resolved_at))),
            session.scalar(select(func.sum(Entity.revision)).where(Entity.entity_type == PROJECT_RECORD)),
            session.scalar(select(func.count(BuildInputSnapshot.sha256))),
            session.scalar(select(func.count(Publication.filename))),
            session.scalar(select(func.max(Publication.published_at))),
            session.scalar(select(func.max(ProjectLink.updated_at))),
            session.scalar(select(func.count(ProjectLink.id))),
        )


class ProjectLinkService:
    """The link service of the API process: compares every active link of every Library (4.4)."""

    def __init__(
        self,
        handles: dict[str, LibraryHandle],
        *,
        poll_seconds: float = POLL_SECONDS,
        full_seconds: float = FULL_SECONDS,
        discovery_seconds: float = DISCOVERY_SECONDS,
        request_builds: bool = True,
    ):
        self.handles = handles
        self.poll_seconds = poll_seconds
        self.full_seconds = full_seconds
        self.discovery_seconds = discovery_seconds
        self.request_builds = request_builds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._links: list[tuple[str, str, str]] = []
        self._next_discovery = 0.0
        self._seen: dict[str, tuple] = {}
        self._next_full: dict[str, float] = {}
        self.rounds = 0

    def discover(self) -> list[tuple[str, str, str]]:
        links = []
        for library_id, handle in self.handles.items():
            try:
                with handle.session() as session:
                    if not _has_link_tables(session):
                        continue
                    for row in session.scalars(
                        select(ProjectLink).where(ProjectLink.role == OWNER, ProjectLink.status == ACTIVE)
                    ):
                        if row.member_library_id in self.handles:
                            links.append((row.id, library_id, row.member_library_id))
            except Exception:  # noqa: BLE001 - one Library's trouble must not stop the others' links
                LOG.exception("project links: cannot read the links of Library %s", library_id)
        self._links = links
        self._next_discovery = time.monotonic() + self.discovery_seconds
        return links

    def run_once(self, *, force: bool = False) -> int:
        """Compare every link whose Libraries changed (all of them with ``force``); how many ran."""
        if force or time.monotonic() >= self._next_discovery:
            self.discover()
        markers: dict[str, tuple] = {}
        ran = 0
        for link_id, owner_id, member_id in list(self._links):
            try:
                for library_id in (owner_id, member_id):
                    if library_id not in markers:
                        markers[library_id] = _marker(self.handles[library_id])
                # Read before the comparison: a write that lands during it changes the marker again.
                key = (markers[owner_id], markers[member_id])
                due = time.monotonic() >= self._next_full.get(link_id, 0.0)
                if not force and not due and self._seen.get(link_id) == key:
                    continue
                engine = LinkEngine(
                    self.handles[owner_id],
                    self.handles[member_id],
                    link_id,
                    request_builds=self.request_builds,
                )
                engine.sync()
                ran += 1
                self._seen[link_id] = key
                if engine.written:
                    markers.pop(owner_id, None)
                    markers.pop(member_id, None)
                self._next_full[link_id] = time.monotonic() + self.full_seconds
            except Exception:  # noqa: BLE001 - logged; the next round tries again
                LOG.exception("project link %s: comparison failed", link_id)
                self._seen.pop(link_id, None)
        flush_render_requests(self.handles)
        self.rounds += 1
        return ran

    def _run(self) -> None:
        while not self._stop.is_set():
            _WAKE.clear()
            self.run_once()
            if _WAKE.wait(self.poll_seconds):
                # A committed write of this process: a short pause gathers the writes of a burst.
                self._stop.wait(0.05)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="thoughts-project-links", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        _WAKE.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

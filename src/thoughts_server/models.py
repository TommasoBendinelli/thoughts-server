# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .trace import current_trace_id


def utc_now() -> datetime:
    return datetime.now(UTC)


def new_document_id() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class Device(Base):
    __tablename__ = "devices"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Operation(Base):
    __tablename__ = "operations"
    __table_args__ = (
        UniqueConstraint("operation_id"),
        UniqueConstraint("device_id", "device_sequence"),
        Index(
            "ix_operations_entity",
            "entity_type",
            "collection",
            "entity_id",
            "server_sequence",
        ),
        Index("ix_operations_render_impact", "render_impact", "server_sequence"),
        Index(
            "ix_operations_render_frontier",
            "entity_type",
            "render_impact",
            "outcome",
            "server_sequence",
        ),
    )

    server_sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trace_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True, default=current_trace_id
    )
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.id"), nullable=False)
    device_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(512), nullable=False)
    collection: Mapped[str] = mapped_column(String(512), default="")
    base_revision: Mapped[int | None] = mapped_column(Integer)
    client_timestamp: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_revision: Mapped[int | None] = mapped_column(Integer)
    provenance: Mapped[str | None] = mapped_column(Text)
    render_impact: Mapped[str] = mapped_column(String(32), nullable=False, default="none")
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class RenderFrontier(Base):
    __tablename__ = "render_frontiers"

    target: Mapped[str] = mapped_column(String(255), primary_key=True)
    source_frontier: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    render_frontier: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class ServerSetting(Base):
    """A persistent server-wide setting, e.g. the Library's default-folder segment."""

    __tablename__ = "server_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Entity(Base):
    __tablename__ = "entities"

    entity_type: Mapped[str] = mapped_column(String(64), primary_key=True)
    collection: Mapped[str] = mapped_column(String(512), primary_key=True, default="")
    entity_id: Mapped[str] = mapped_column(String(512), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    winner_operation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ObjectRecord(Base):
    __tablename__ = "objects"

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    media_type: Mapped[str] = mapped_column(String(255), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AnnotationAnchorJob(Base):
    __tablename__ = "annotation_anchor_jobs"
    __table_args__ = (Index("ix_annotation_anchor_jobs_queue", "status", "next_attempt_at", "created_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    annotation_id: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    collection: Mapped[str] = mapped_column(String(512), nullable=False)
    input_operation_id: Mapped[str] = mapped_column(
        ForeignKey("operations.operation_id"), nullable=False, unique=True
    )
    input_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_operation_id: Mapped[str | None] = mapped_column(String(64))
    last_error: Mapped[str | None] = mapped_column(Text)
    result_json: Mapped[dict] = mapped_column(JSON, default=dict)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReviewReanchorJob(Base):
    __tablename__ = "review_reanchor_jobs"
    __table_args__ = (
        UniqueConstraint("card_id", "target_pdf_sha256"),
        Index("ix_review_reanchor_jobs_queue", "status", "next_attempt_at", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    card_id: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    collection: Mapped[str] = mapped_column(String(512), nullable=False)
    input_operation_id: Mapped[str] = mapped_column(ForeignKey("operations.operation_id"), nullable=False)
    input_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    target_pdf_sha256: Mapped[str] = mapped_column(ForeignKey("objects.sha256"), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_operation_id: Mapped[str | None] = mapped_column(String(64))
    last_error: Mapped[str | None] = mapped_column(Text)
    result_json: Mapped[dict] = mapped_column(JSON, default=dict)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DocumentIdentityMigration(Base):
    __tablename__ = "document_identity_migrations"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)


class DocumentIdentity(Base):
    __tablename__ = "document_identities"

    document_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    filename: Mapped[str | None] = mapped_column(String(255), unique=True)
    source_path: Mapped[str | None] = mapped_column(String(1024), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Publication(Base):
    __tablename__ = "publications"

    filename: Mapped[str] = mapped_column(String(255), primary_key=True)
    trace_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True, default=current_trace_id
    )
    document_id: Mapped[str] = mapped_column(String(64), nullable=False, default=new_document_id)
    object_sha256: Mapped[str] = mapped_column(ForeignKey("objects.sha256"), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    project: Mapped[str] = mapped_column(String(512), default="")
    source_frontier: Mapped[int] = mapped_column(Integer, default=0)
    comment_frontier: Mapped[int] = mapped_column(Integer, default=0)
    annotation_frontier: Mapped[int] = mapped_column(Integer, default=0)
    build_id: Mapped[str | None] = mapped_column(String(64))
    source_snapshot_sha256: Mapped[str | None] = mapped_column(String(64))
    input_snapshot_sha256: Mapped[str | None] = mapped_column(String(64))
    placement_manifest_sha256: Mapped[str | None] = mapped_column(ForeignKey("objects.sha256"))
    source_artifact_sha256: Mapped[str | None] = mapped_column(ForeignKey("objects.sha256"))
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class HtmlEdition(Base):
    """The HTML edition of one published PDF (html_edition.jobs), and its build queue.

    Keyed by the PDF it was built beside, so every PDF version, including one a
    feedback record pins, keeps its own edition. The hashes are deliberately not
    foreign keys: object retention decides about editions together with their PDF
    (pdf_retention), and a foreign key would protect every PDF forever.
    """

    __tablename__ = "html_editions"
    __table_args__ = (
        Index("ix_html_editions_queue", "status", "next_attempt_at", "created_at"),
        Index("ix_html_editions_filename", "filename", "created_at"),
    )

    pdf_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    document_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    project: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    source_path: Mapped[str] = mapped_column(String(1024), nullable=False, default="")
    source_format: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    source_snapshot_sha256: Mapped[str | None] = mapped_column(String(64))
    build_id: Mapped[str | None] = mapped_column(String(64))
    # The captured build workspace the edition is converted from (a build job id).
    input_ref: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    edition_sha256: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    result_json: Mapped[dict] = mapped_column(JSON, default=dict)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SourceFile(Base):
    __tablename__ = "source_files"

    path: Mapped[str] = mapped_column(String(1024), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    object_sha256: Mapped[str] = mapped_column(ForeignKey("objects.sha256"), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SourcePublicationRecord(Base):
    __tablename__ = "source_publications"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    trace_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True, default=current_trace_id
    )
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.id"), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_frontier: Mapped[int] = mapped_column(Integer, nullable=False)
    results_json: Mapped[list] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class AgentProposalResolution(Base):
    __tablename__ = "agent_proposal_resolutions"
    __table_args__ = (
        UniqueConstraint("device_id", "device_sequence"),
        Index("ix_agent_proposal_resolutions_queue", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.id"), nullable=False)
    device_sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    bundle_id: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    proposal_ids: Mapped[list] = mapped_column(JSON, nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    undo_of: Mapped[str | None] = mapped_column(String(64))
    result_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentProposalAuthoring(Base):
    """A request of the former POST /v1/agent-proposal-authoring (2026-10-27, removed).

    Agent proposals are now written by clients/thoughts-cli, which publishes them
    like any device and keeps its request records itself. Nothing writes this
    table any more; the model keeps the table created by migration 0025 (and the
    records it holds) part of the schema.
    """

    __tablename__ = "agent_proposal_authoring"

    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(128), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    command: Mapped[str] = mapped_column(String(32), nullable=False)
    source_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    publication_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="prepared")
    result_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class DeferredProposalRender(Base):
    __tablename__ = "deferred_proposal_renders"

    target: Mapped[str] = mapped_column(String(255), primary_key=True)
    requested_by: Mapped[str] = mapped_column(ForeignKey("devices.id"), nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    resolution_ids_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    ready_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SourceConflict(Base):
    __tablename__ = "source_conflicts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    path: Mapped[str] = mapped_column(String(1024), nullable=False, index=True)
    base_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    current_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    incoming_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    base_object_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    current_object_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    incoming_object_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    merged_object_sha256: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="unresolved")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BuildInputSnapshot(Base):
    __tablename__ = "build_input_snapshots"
    __table_args__ = (Index("ix_build_input_snapshots_target", "target", "created_at"),)

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    target: Mapped[str] = mapped_column(String(255), nullable=False)
    project: Mapped[str | None] = mapped_column(String(255))
    discovery_policy: Mapped[str | None] = mapped_column(String(64))
    manifest_object_sha256: Mapped[str] = mapped_column(ForeignKey("objects.sha256"), nullable=False)
    entries_json: Mapped[list] = mapped_column(JSON, nullable=False)
    created_by: Mapped[str] = mapped_column(ForeignKey("devices.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class BuildInputDeviceList(Base):
    """A device's own build-input list for a PDF that the server completed with inputs the device lacks
    (build_inputs.register_device_build_inputs): while the completed list is the PDF's newest, that device
    is told its own list is current, so it does not send it again on every publication (2 Dec 2026)."""

    __tablename__ = "build_input_device_lists"

    target: Mapped[str] = mapped_column(String(255), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    device_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    completed_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class BuildJob(Base):
    __tablename__ = "build_jobs"
    __table_args__ = (
        Index("ix_build_jobs_queue", "status", "created_at"),
        Index("ix_build_jobs_target_created", "target", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    trace_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True, default=current_trace_id
    )
    requested_by: Mapped[str] = mapped_column(ForeignKey("devices.id"), nullable=False)
    target: Mapped[str] = mapped_column(String(255), nullable=False)
    repair_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="none")
    source_frontier: Mapped[int] = mapped_column(Integer, nullable=False)
    source_snapshot_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    input_snapshot_sha256: Mapped[str | None] = mapped_column(String(64))
    comment_frontier: Mapped[int] = mapped_column(Integer, nullable=False)
    annotation_frontier: Mapped[int] = mapped_column(Integer, nullable=False)
    toolchain_key: Mapped[str] = mapped_column(String(255), nullable=False)
    render_fingerprint: Mapped[str | None] = mapped_column(String(64), index=True)
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    progress: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    cancellation_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TraceStream(Base):
    __tablename__ = "trace_streams"
    __table_args__ = (
        Index("ix_trace_streams_owner_updated", "owner_device_id", "updated_at"),
        Index("ix_trace_streams_terminal_updated", "terminal", "updated_at"),
    )

    trace_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_device_id: Mapped[str] = mapped_column(ForeignKey("devices.id"), nullable=False)
    target: Mapped[str | None] = mapped_column(String(255))
    last_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    server_state: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    terminal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    terminal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TraceEvent(Base):
    __tablename__ = "trace_events"
    __table_args__ = (
        UniqueConstraint("trace_id", "event_key", name="uq_trace_events_trace_event_key"),
        Index("ix_trace_events_occurred", "occurred_at"),
        Index("ix_trace_events_terminal_occurred", "terminal", "occurred_at"),
    )

    trace_id: Mapped[str] = mapped_column(
        ForeignKey("trace_streams.trace_id", ondelete="CASCADE"), primary_key=True
    )
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_key: Mapped[str] = mapped_column(String(255), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    component: Mapped[str] = mapped_column(String(64), nullable=False)
    phase: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    target: Mapped[str | None] = mapped_column(String(255))
    build_id: Mapped[str | None] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(Text, nullable=False)
    completed: Mapped[int | None] = mapped_column(Integer)
    total: Mapped[int | None] = mapped_column(Integer)
    unit: Mapped[str | None] = mapped_column(String(32))
    bytes_completed: Mapped[int | None] = mapped_column(Integer)
    bytes_total: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(128))
    details_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    terminal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class TraceBuildLink(Base):
    __tablename__ = "trace_build_links"
    __table_args__ = (Index("ix_trace_build_links_build_id", "build_id"),)

    trace_id: Mapped[str] = mapped_column(
        ForeignKey("trace_streams.trace_id", ondelete="CASCADE"), primary_key=True
    )
    build_id: Mapped[str] = mapped_column(
        ForeignKey("build_jobs.id", ondelete="CASCADE"), primary_key=True
    )
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ReadingPublication(Base):
    __tablename__ = "reading_publications"

    project_id: Mapped[str] = mapped_column(String(512), primary_key=True)
    revision: Mapped[str] = mapped_column(ForeignKey("objects.sha256"), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False)
    pdf_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ProjectExport(Base):
    __tablename__ = "project_exports"
    __table_args__ = (Index("ix_project_exports_queue", "status", "created_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(512), nullable=False)
    reading_revision: Mapped[str] = mapped_column(ForeignKey("objects.sha256"), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    policy: Mapped[str] = mapped_column(String(255), nullable=False)
    object_sha256: Mapped[str | None] = mapped_column(ForeignKey("objects.sha256"))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The chosen documents in reading order; null exports every document.
    document_ids: Mapped[list | None] = mapped_column(JSON)


class AgentNote(Base):
    """A visual note an agent sent to the phone (protocol/agent-notes.md)."""

    __tablename__ = "agent_notes"
    __table_args__ = (
        Index("ix_agent_notes_document", "document_id", "sequence"),
        Index("ix_agent_notes_review_card", "review_card_id", "sequence"),
        Index("ix_agent_notes_sender", "sender_device_id", "sequence"),
        Index("ix_agent_notes_created", "created_at"),
    )

    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    sender_device_id: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    message: Mapped[str | None] = mapped_column(Text)
    # All five null for a page of words alone (agent_note_text_pages_v1, migration 0043).
    media_type: Mapped[str | None] = mapped_column(String(32))
    image_sha256: Mapped[str | None] = mapped_column(ForeignKey("objects.sha256"))
    image_width: Mapped[int | None] = mapped_column(Integer)
    image_height: Mapped[int | None] = mapped_column(Integer)
    image_bytes: Mapped[int | None] = mapped_column(Integer)
    document_id: Mapped[str | None] = mapped_column(String(128))
    document_filename: Mapped[str | None] = mapped_column(String(512))
    review_card_id: Mapped[str | None] = mapped_column(String(128))
    review_question: Mapped[str | None] = mapped_column(String(500))
    origin: Mapped[dict | None] = mapped_column(JSON)
    # Tappable rectangles of the image: [{rect, href, label?}] (protocol/agent-notes.md, Links).
    links: Mapped[list | None] = mapped_column(JSON)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_device_id: Mapped[str | None] = mapped_column(String(128))
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The agent the user chose to answer replies to this note: {role, device_id, conversation_id,
    # owner_id, label}; null while the choice is automatic (protocol/agent-notes.md "The user's choice").
    answer_by: Mapped[dict | None] = mapped_column(JSON)


class AgentNoteReply(Base):
    """The phone's annotated answer to an agent note."""

    __tablename__ = "agent_note_replies"
    __table_args__ = (Index("ix_agent_note_replies_note", "note_id", "sequence"),)

    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    note_id: Mapped[str] = mapped_column(ForeignKey("agent_notes.id"), nullable=False)
    device_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    # All five null for a reply of words alone to a page without a picture (migration 0043).
    media_type: Mapped[str | None] = mapped_column(String(32))
    image_sha256: Mapped[str | None] = mapped_column(ForeignKey("objects.sha256"))
    image_width: Mapped[int | None] = mapped_column(Integer)
    image_height: Mapped[int | None] = mapped_column(Integer)
    image_bytes: Mapped[int | None] = mapped_column(Integer)
    strokes_sha256: Mapped[str | None] = mapped_column(ForeignKey("objects.sha256"))
    stroke_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    message: Mapped[str | None] = mapped_column(Text)
    # What the answering agent may ground its answer in, as the sender chose: none, linked_pdf, library or
    # library_and_mental_model; null when the sender did not say (protocol/agent-notes.md "Reply sources").
    sources: Mapped[str | None] = mapped_column(String(32))
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)


class AgentNoteListener(Base):
    """The last inbox request of a device, so a sender knows whether a phone listens live."""

    __tablename__ = "agent_note_listeners"

    device_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    context: Mapped[dict | None] = mapped_column(JSON)


class AgentNoteReplyPhoto(Base):
    """A photo sent with a reply (the phone's "Send with picture": a picture from the glasses camera),
    so the user's words and the picture reach the same agent."""

    __tablename__ = "agent_note_reply_photos"

    reply_id: Mapped[str] = mapped_column(ForeignKey("agent_note_replies.id"), primary_key=True)
    media_type: Mapped[str] = mapped_column(String(32), nullable=False)
    image_sha256: Mapped[str] = mapped_column(ForeignKey("objects.sha256"), nullable=False)
    image_width: Mapped[int] = mapped_column(Integer, nullable=False)
    image_height: Mapped[int] = mapped_column(Integer, nullable=False)
    image_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    # Where the picture came from, e.g. the glasses' capture name (IMG_…), so a watcher that also
    # receives that capture knows it belongs to this reply.
    capture: Mapped[str | None] = mapped_column(String(128))


class AgentNoteReplyMorePhoto(Base):
    """The second and later photos of a reply that carries several (``photos``: the phone's message box,
    pictures added with +). Its first photo is an AgentNoteReplyPhoto, so a reader that knows one photo
    per reply still finds that one."""

    __tablename__ = "agent_note_reply_more_photos"

    reply_id: Mapped[str] = mapped_column(ForeignKey("agent_note_replies.id"), primary_key=True)
    # 1 for the reply's second photo, 2 for its third, ...
    position: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    media_type: Mapped[str] = mapped_column(String(32), nullable=False)
    image_sha256: Mapped[str] = mapped_column(ForeignKey("objects.sha256"), nullable=False)
    image_width: Mapped[int] = mapped_column(Integer, nullable=False)
    image_height: Mapped[int] = mapped_column(Integer, nullable=False)
    image_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    capture: Mapped[str | None] = mapped_column(String(128))


class AgentNoteReplyListener(Base):
    """An agent that waits on the reply feed to act on replies (``listen=true``), so the phone can say
    whether the agent that sent a note will hear the user's answer.

    Empty ``conversation_id`` / ``note_id`` mean "every note of the device" / "every note of the
    conversation" (protocol/agent-notes.md "Who hears a reply").
    """

    __tablename__ = "agent_note_reply_listeners"

    device_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(128), primary_key=True, default="")
    note_id: Mapped[str] = mapped_column(String(36), primary_key=True, default="")
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    # A topic owner's row (note_id "topic:<owner id>"): which notes it answers
    # (protocol/agent-notes.md "Topic owners"); null for every other listener.
    scope: Mapped[dict | None] = mapped_column(JSON)


class AgentNoteHandling(Base):
    """Who covered a reply or a page the user sent when it arrived, and who answers it.

    One row per reply (item_id = reply id) or page (item_id = the page's note id). ``covered_by``
    lists the live listeners that covered the note at arrival (the sender's agent, topic owners);
    the first claim wins (``claimed_*``), so two agents never both answer it
    (protocol/agent-notes.md "Who answers").
    """

    __tablename__ = "agent_note_handling"
    __table_args__ = (Index("ix_agent_note_handling_note", "note_id"),)

    item_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    note_id: Mapped[str] = mapped_column(String(36), nullable=False)
    arrived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    covered_by: Mapped[list | None] = mapped_column(JSON)
    claimed_device_id: Mapped[str | None] = mapped_column(String(128))
    claimed_conversation_id: Mapped[str | None] = mapped_column(String(128))
    claimed_role: Mapped[str | None] = mapped_column(String(16))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # For a claim inferred from an answer (a later note of the agent that covered it).
    answer_note_id: Mapped[str | None] = mapped_column(String(36))
    # The note's answer_by when the reply arrived (replies only); null when the choice was automatic.
    answer_by: Mapped[dict | None] = mapped_column(JSON)


class AgentNoteWaker(Base):
    """A reply waker: the program on one machine that wakes that machine's Claude Code sessions when a reply,
    a page or a capture is theirs (protocol/agent-notes.md "Wakers").

    One row per device and machine, refreshed by its heartbeat. ``sessions`` lists the sessions it can wake
    ([{session_id, title, folder, state, kind, last_active_at, wakeable}]); ``info`` holds what it says about
    itself (its fallback session, how long others wait for it while it is offline, versions).
    """

    __tablename__ = "agent_note_wakers"

    device_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    machine: Mapped[str] = mapped_column(String(64), primary_key=True)
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    info: Mapped[dict | None] = mapped_column(JSON)
    sessions: Mapped[list | None] = mapped_column(JSON)


class PushRegistration(Base):
    """Where a device receives content-free push pings (protocol/push.md).

    One row per device, provider and app; a token belongs to one row only, so a token seen on another
    device moves there. Uniqueness is on ``token_sha256``: a token may be up to 4096 characters, more than
    a PostgreSQL index entry holds. ``last_result`` is the outcome of the last send (``ok`` or ``error:
    <short>``); a token the provider no longer knows is deleted instead.
    """

    __tablename__ = "push_registrations"
    # The unique constraint also serves lookups by device (its first column).
    __table_args__ = (
        UniqueConstraint("device_id", "provider", "app", name="uq_push_registrations_device_app"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), nullable=False)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    app: Mapped[str] = mapped_column(String(200), nullable=False)
    token: Mapped[str] = mapped_column(Text, nullable=False)
    token_sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_result: Mapped[str | None] = mapped_column(String(64))


class ReviewCardPendingMove(Base):
    """A review card move that waits for the agent proposal whose proposed text is the card's new
    answer (pending_card_moves.py, protocol/review-card-pending-moves.md).

    Keyed by the request ID, so a retry answers the first result. ``target_json`` holds what the
    server needs to mark the passage once the proposal is accepted; ``result_json`` the answers.
    """

    __tablename__ = "review_card_pending_moves"
    __table_args__ = (
        Index("ix_review_card_pending_moves_state", "state", "proposal_id"),
        Index("ix_review_card_pending_moves_card", "card_id", "state"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(128), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    card_id: Mapped[str] = mapped_column(String(36), nullable=False)
    proposal_id: Mapped[str] = mapped_column(String(128), nullable=False)
    source_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    # waiting_for_proposal, then moved, dropped or cancelled.
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="waiting_for_proposal")
    reason: Mapped[str | None] = mapped_column(String(64))
    detail: Mapped[str | None] = mapped_column(Text)
    target_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    result_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WebLogin(Base):
    """A username and password that open browser sessions and sign in apps on this Library
    (protocol/web-app.md, protocol/app-sign-in.md).

    ``password_hash`` is ``scrypt$<n>$<r>$<p>$<salt>$<hash>`` (base64), never the password, or ``!``
    for a login that has no password yet and signs in only with its invite. ``invite_hash`` is the
    SHA-256 (hex) of the login's one open invite, never the invite; it and ``invite_expires_at`` are
    null when there is none. A username is unique on the server: the Library router sends a login to
    the Library that holds it.
    """

    __tablename__ = "web_logins"

    username: Mapped[str] = mapped_column(String(32), primary_key=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    invite_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    invite_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WebSession(Base):
    """A browser session: the device a login created, and whose login it is (protocol/web-app.md).

    The device carries the session's bearer token; signing out disables it, and a new password
    disables every other session of the login. Rows go with their device (ON DELETE CASCADE).
    """

    __tablename__ = "web_sessions"

    device_id: Mapped[str] = mapped_column(String(128), ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True)
    username: Mapped[str] = mapped_column(String(32), index=True)
    user_agent: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class LoginDevice(Base):
    """A device an app got by signing in with a login (protocol/app-sign-in.md).

    ``kind`` is ``app`` (the device the app uses for everything) or ``source_sync`` (a desktop's
    source-folder publisher, which belongs to the app device ``app_device_id``). Signing out
    disables the device and sets ``signed_out_at``. Rows go with their device (ON DELETE CASCADE).
    """

    __tablename__ = "login_devices"

    device_id: Mapped[str] = mapped_column(String(128), ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True)
    username: Mapped[str] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    platform: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    app_device_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    signed_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ReadingOverlayRequest(Base):
    """A POST /v1/reading-overlays request that wrote an overlay (protocol/reading-overlays.md 3.1).

    Keyed by the request ID: for 24 h the same body answers ``answer`` again (``replayed``) and
    another body is refused. Older rows are forgotten (deleted by the next request).
    """

    __tablename__ = "reading_overlay_requests"
    __table_args__ = (Index("ix_reading_overlay_requests_created_at", "created_at"),)

    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(128), nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    overlay_id: Mapped[str] = mapped_column(String(36), nullable=False)
    answer: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ReviewDraft(Base):
    """The before step of a review card being answered, shared live between the devices
    (review_drafts.py, protocol/review-drafts.md). Not part of the Library: no operation, no
    /v1/changes, no snapshot, no build.

    One row per card (each Library has its own database). ``deleted`` rows are tombstones, with
    ``deleted_reason`` ``answered`` or ``cleared`` and no content. ``sequence`` is the Library-wide
    number of the row's last change, handed out by ``ReviewDraftCounter`` in commit order; ``revision``
    counts the card's changes. ``device_id`` is the device that made the last change. Tombstones and
    drafts not written for 30 days are pruned.
    """

    __tablename__ = "review_drafts"
    __table_args__ = (
        Index("ix_review_drafts_sequence", "sequence", unique=True),
        Index("ix_review_drafts_deleted_updated_at", "deleted", "updated_at"),
    )

    card_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    before_tags: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    before_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # The card's last recorded answer when the before step began, RFC 3339 as the device sent it.
    based_on_answer_at: Mapped[str | None] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    device_id: Mapped[str] = mapped_column(String(128), nullable=False)
    deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    deleted_reason: Mapped[str | None] = mapped_column(String(16))


class ReviewDraftCounter(Base):
    """The Library's last review-draft ``sequence`` (one row, ``id`` 1).

    Every transaction that changes a draft updates this row first and holds it until it commits
    (PostgreSQL's row lock, SQLite's write lock), so the numbers are handed out in commit order and
    never go back, also when the rows that carried the highest ones are pruned.
    """

    __tablename__ = "review_draft_counter"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    last_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class ProjectShareInvitation(Base):
    """An invitation to a shared Project for a person without a Thoughts account
    (project_sharing.py, protocol/project-links.md 14). Only the hash of its secret is kept."""

    __tablename__ = "project_share_invitations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    project_id: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    project_name: Mapped[str] = mapped_column(String(512), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    inviter: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by_device: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_username: Mapped[str | None] = mapped_column(String(64))
    member_library_id: Mapped[str | None] = mapped_column(String(64))
    link_id: Mapped[str | None] = mapped_column(String(36))
    share_error: Mapped[str | None] = mapped_column(Text)


class LibraryClaim(Base):
    """The one row of a prepared spare Library taken by an invited person (project_sharing.py)."""

    __tablename__ = "library_claims"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    invitation_id: Mapped[str | None] = mapped_column(String(36))
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class ProjectLink(Base):
    """One side of a shared Project (project_links.py, protocol/project-links.md).

    The owner's Library holds the row with ``role`` ``owner``, the member's Library the row
    with ``role`` ``member``; both carry the same ``id``. ``device_id`` is this Library's
    internal link device, which writes what comes from the other Library. ``folders`` are the
    Project's folders the link copies (owner row), ``blocked_folders`` those it cannot copy.
    """

    __tablename__ = "project_links"
    __table_args__ = (Index("ix_project_links_role_status", "role", "status"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_library_id: Mapped[str] = mapped_column(String(64), nullable=False)
    member_library_id: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_username: Mapped[str] = mapped_column(String(64), nullable=False)
    member_username: Mapped[str] = mapped_column(String(64), nullable=False)
    device_id: Mapped[str] = mapped_column(String(128), nullable=False)
    folders: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    blocked_folders: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    end_reason: Mapped[str | None] = mapped_column(String(64))


class ProjectLinkPath(Base):
    """The base of one path of a project link, kept in the owner's Library.

    ``base_sha256``/``base_present``: the last version of the owner's Library the member's
    replica took in (or that the path was absent). ``owner_revision`` is the owner's revision of
    that version, ``member_revision`` the member's when it was taken in. The conflict IDs name the
    conflicts the path waits for; ``pending_*`` is the base it continues from once they are closed.
    """

    __tablename__ = "project_link_paths"

    link_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    path: Mapped[str] = mapped_column(String(1024), primary_key=True)
    base_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    base_present: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    owner_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    member_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    owner_conflict_id: Mapped[str | None] = mapped_column(String(64))
    member_conflict_id: Mapped[str | None] = mapped_column(String(64))
    pending_base_sha256: Mapped[str | None] = mapped_column(String(64))
    pending_base_present: Mapped[bool | None] = mapped_column(Boolean)
    pending_owner_revision: Mapped[int | None] = mapped_column(Integer)
    last_error: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class ServerAgentSettings(Base):
    """The person's server agent settings: their own Anthropic API key, model and spending caps
    (protocol/server-agents.md). One row per Library (``id`` "library"), since a Library is one person.

    ``key_ciphertext`` is the API key sealed with the server's secret (AES-GCM, server_agents.keys), never
    the key; only ``key_last4`` is ever shown. Money is in micro-USD (10^-6 $).
    """

    __tablename__ = "server_agent_settings"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="anthropic")
    key_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    key_last4: Mapped[str | None] = mapped_column(String(8))
    # "ok" when the last check or call accepted it, "rejected" after a 401/403; null without a key.
    key_status: Mapped[str | None] = mapped_column(String(16))
    key_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the person was told that the key was refused (once per key).
    key_notice_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    session_cap_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    day_cap_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_by_device_id: Mapped[str | None] = mapped_column(String(128))


class ServerAgentCursor(Base):
    """How far the server agents have looked at the Library's notes and replies (``name``: notes,
    replies)."""

    __tablename__ = "server_agent_cursors"

    name: Mapped[str] = mapped_column(String(16), primary_key=True)
    value: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class ServerAgentSession(Base):
    """One agent session on the server, started from a page with ``origin.where`` "server".

    ``conversation_id`` ("server-agent:<id>") is the conversation its notes carry, so replies and pages for it
    resume it. ``epoch`` counts summary restarts: only the turns of the current epoch are sent to the model.
    """

    __tablename__ = "server_agent_sessions"
    __table_args__ = (Index("ix_server_agent_sessions_active", "state", "last_active_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    page_note_id: Mapped[str] = mapped_column(String(36), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    # starting, running, idle
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    # Why the last wake stopped short: no_key, key_rejected, key_unreadable, billing, cap_session, cap_day,
    # refusal, error, busy, steps.
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    # The stop reason the person was told about last, so a cap is said once until a turn runs again.
    notice: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    api_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cache_creation_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cost_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # The whole prompt of the last call (input + cache writes + cache reads): when to restart from a summary.
    last_prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    last_active_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class ServerAgentTurn(Base):
    """One message of a server agent session, append-only: turns are never changed or deleted.

    ``content`` is the message's content blocks as sent to (user) or received from (assistant) the API; an
    image block may name an object of the Library (``source.type`` "thoughts_object") instead of carrying
    its bytes. ``replay`` false: kept for the record, not sent again (a refused answer).
    """

    __tablename__ = "server_agent_turns"
    __table_args__ = (Index("ix_server_agent_turns_session", "session_id", "epoch", "sequence"),)

    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("server_agent_sessions.id"), nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    # start, pointer, tool_results, assistant, continue, summary_request, summary
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    content: Mapped[list] = mapped_column(JSON, nullable=False)
    replay: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    model: Mapped[str | None] = mapped_column(String(64))
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    usage: Mapped[dict | None] = mapped_column(JSON)
    cost_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    request_id: Mapped[str | None] = mapped_column(String(128))
    # The replies and pages (their item ids) this turn tells the agent about.
    items: Mapped[list | None] = mapped_column(JSON)


class ServerAgentEvent(Base):
    """Work for the server agents: a page that starts a session, or a reply or page for one (``item_id`` the
    reply's or page's id). ``state`` pending, running, done or skipped."""

    __tablename__ = "server_agent_events"
    __table_args__ = (Index("ix_server_agent_events_state", "state", "created_at"),)

    item_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    session_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    note_id: Mapped[str] = mapped_column(String(36), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    detail: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class ServerAgentUsageDay(Base):
    """What the person's server agents spent on one UTC day (``day`` YYYY-MM-DD), for the day cap."""

    __tablename__ = "server_agent_usage_days"

    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    api_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cache_creation_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    cost_micro_usd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)

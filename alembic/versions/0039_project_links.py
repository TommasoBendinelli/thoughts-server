# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Add project_links and project_link_paths: a Project shared between two Libraries.

The owner's Library and the member's Library each hold one ``project_links`` row of the link
(same ID, role ``owner`` or ``member``); the owner's Library also holds the per-path bases of the
link in ``project_link_paths``. Only the link service of the API process reads and writes them
(thoughts_server.project_links). The tables are new and read by nothing older, so the migration
may run while the previous version still serves. See protocol/project-links.md.

Revision ID: 0039_project_links
Revises: 0038_review_drafts
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0039_project_links"
down_revision = "0038_review_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "project_links" not in tables:
        op.create_table(
            "project_links",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("project_id", sa.String(length=512), nullable=False),
            sa.Column("role", sa.String(length=16), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("owner_library_id", sa.String(length=64), nullable=False),
            sa.Column("member_library_id", sa.String(length=64), nullable=False),
            sa.Column("owner_username", sa.String(length=64), nullable=False),
            sa.Column("member_username", sa.String(length=64), nullable=False),
            sa.Column("device_id", sa.String(length=128), nullable=False),
            sa.Column("folders", sa.JSON(), nullable=False),
            sa.Column("blocked_folders", sa.JSON(), nullable=False),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("end_reason", sa.String(length=64), nullable=True),
        )
        op.create_index("ix_project_links_project_id", "project_links", ["project_id"])
        op.create_index("ix_project_links_role_status", "project_links", ["role", "status"])
    if "project_link_paths" not in tables:
        op.create_table(
            "project_link_paths",
            sa.Column("link_id", sa.String(length=36), primary_key=True),
            sa.Column("path", sa.String(length=1024), primary_key=True),
            sa.Column("base_sha256", sa.String(length=64), nullable=False),
            sa.Column("base_present", sa.Boolean(), nullable=False),
            sa.Column("owner_revision", sa.Integer(), nullable=False),
            sa.Column("member_revision", sa.Integer(), nullable=False),
            sa.Column("owner_conflict_id", sa.String(length=64), nullable=True),
            sa.Column("member_conflict_id", sa.String(length=64), nullable=True),
            sa.Column("pending_base_sha256", sa.String(length=64), nullable=True),
            sa.Column("pending_base_present", sa.Boolean(), nullable=True),
            sa.Column("pending_owner_revision", sa.Integer(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "project_link_paths" in tables:
        op.drop_table("project_link_paths")
    if "project_links" in tables:
        op.drop_index("ix_project_links_role_status", table_name="project_links")
        op.drop_index("ix_project_links_project_id", table_name="project_links")
        op.drop_table("project_links")

# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Add project_share_invitations and library_claims: sharing a Project from the apps.

``project_share_invitations`` (the owner's Library) holds the invitations an owner sends to a
person without a Thoughts account; only the hash of the invitation's secret is stored.
``library_claims`` holds at most one row: a prepared spare Library is taken by the first person
whose accepted invitation writes it. Both are read only by project_sharing.py; nothing older reads
them, so the migration may run while the previous version still serves. See
protocol/project-links.md 14.

Revision ID: 0040_project_sharing
Revises: 0039_project_links
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0040_project_sharing"
down_revision = "0039_project_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "project_share_invitations" not in tables:
        op.create_table(
            "project_share_invitations",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
            sa.Column("project_id", sa.String(length=512), nullable=False),
            sa.Column("project_name", sa.String(length=512), nullable=False),
            sa.Column("email", sa.String(length=320), nullable=False),
            sa.Column("inviter", sa.String(length=64), nullable=False),
            sa.Column("created_by_device", sa.String(length=128), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("accepted_username", sa.String(length=64), nullable=True),
            sa.Column("member_library_id", sa.String(length=64), nullable=True),
            sa.Column("link_id", sa.String(length=36), nullable=True),
            sa.Column("share_error", sa.Text(), nullable=True),
        )
        op.create_index("ix_project_share_invitations_project_id", "project_share_invitations", ["project_id"])
    if "library_claims" not in tables:
        op.create_table(
            "library_claims",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("username", sa.String(length=64), nullable=False),
            sa.Column("invitation_id", sa.String(length=36), nullable=True),
            sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "library_claims" in tables:
        op.drop_table("library_claims")
    if "project_share_invitations" in tables:
        op.drop_index("ix_project_share_invitations_project_id", table_name="project_share_invitations")
        op.drop_table("project_share_invitations")

# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Add reading_overlay_requests: the request IDs of POST /v1/reading-overlays, for 24 h.

Reading overlays themselves are entities (entity_type reading_overlay) and need no table. A request
that wrote an overlay keeps its body's SHA-256 and its answer here, so a retry with the same
request_id answers the same record and one with another body is refused. Nothing older reads the
table, so the migration may run while the previous version still serves. See
protocol/reading-overlays.md.

Revision ID: 0037_reading_overlay_requests
Revises: 0036_app_sign_in
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0037_reading_overlay_requests"
down_revision = "0036_app_sign_in"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "reading_overlay_requests" in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "reading_overlay_requests",
        sa.Column("request_id", sa.String(length=36), primary_key=True),
        sa.Column("device_id", sa.String(length=128), nullable=False),
        sa.Column("request_sha256", sa.String(length=64), nullable=False),
        sa.Column("overlay_id", sa.String(length=36), nullable=False),
        sa.Column("answer", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_reading_overlay_requests_created_at", "reading_overlay_requests", ["created_at"])


def downgrade() -> None:
    if "reading_overlay_requests" in set(sa.inspect(op.get_bind()).get_table_names()):
        op.drop_index("ix_reading_overlay_requests_created_at", table_name="reading_overlay_requests")
        op.drop_table("reading_overlay_requests")

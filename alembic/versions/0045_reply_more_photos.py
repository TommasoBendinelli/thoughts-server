# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Add agent_note_reply_more_photos: the second and later photos of a reply that carries several.

See protocol/agent-notes.md "Reply photos". The first photo stays in agent_note_reply_photos.

Revision ID: 0045_reply_more_photos
Revises: 0044_build_input_device_lists
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0045_reply_more_photos"
down_revision = "0044_build_input_device_lists"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "agent_note_reply_more_photos" in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "agent_note_reply_more_photos",
        sa.Column("reply_id", sa.String(length=36), sa.ForeignKey("agent_note_replies.id"), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("media_type", sa.String(length=32), nullable=False),
        sa.Column("image_sha256", sa.String(length=64), sa.ForeignKey("objects.sha256"), nullable=False),
        sa.Column("image_width", sa.Integer(), nullable=False),
        sa.Column("image_height", sa.Integer(), nullable=False),
        sa.Column("image_bytes", sa.Integer(), nullable=False),
        sa.Column("capture", sa.String(length=128), nullable=True),
    )


def downgrade() -> None:
    if "agent_note_reply_more_photos" in set(sa.inspect(op.get_bind()).get_table_names()):
        op.drop_table("agent_note_reply_more_photos")

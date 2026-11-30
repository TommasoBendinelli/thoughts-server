# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Add review_drafts and review_draft_counter: the before step of a review card, live on every device.

One row per review card holds the before step being filled in (tags, note, the answer it is based
on) or, once answered or cleared, its tombstone, with the Library-wide ``sequence`` of its last
change: the cursor of GET /v1/review-drafts/changes. review_draft_counter's one row hands those
numbers out in commit order. Drafts are not part of the Library (no operation, no build). The
tables are new and read by nothing older, so the migration may run while the previous version
still serves. See protocol/review-drafts.md.

Revision ID: 0038_review_drafts
Revises: 0037_reading_overlay_requests
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0038_review_drafts"
down_revision = "0037_reading_overlay_requests"
branch_labels = None
depends_on = None


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "review_drafts" not in tables:
        op.create_table(
            "review_drafts",
            sa.Column("card_id", sa.String(length=128), primary_key=True),
            sa.Column("before_tags", sa.JSON(), nullable=False),
            sa.Column("before_note", sa.Text(), nullable=False),
            sa.Column("based_on_answer_at", sa.String(length=64), nullable=True),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("sequence", sa.Integer(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("device_id", sa.String(length=128), nullable=False),
            sa.Column("deleted", sa.Boolean(), nullable=False),
            sa.Column("deleted_reason", sa.String(length=16), nullable=True),
        )
        op.create_index("ix_review_drafts_sequence", "review_drafts", ["sequence"], unique=True)
        op.create_index("ix_review_drafts_deleted_updated_at", "review_drafts", ["deleted", "updated_at"])
    if "review_draft_counter" not in tables:
        op.create_table(
            "review_draft_counter",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("last_sequence", sa.Integer(), nullable=False),
        )
        # Above every sequence already handed out (none, unless the server had created review_drafts itself).
        op.execute(
            "INSERT INTO review_draft_counter (id, last_sequence) "
            "SELECT 1, COALESCE(MAX(sequence), 0) FROM review_drafts"
        )


def downgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "review_draft_counter" in tables:
        op.drop_table("review_draft_counter")
    if "review_drafts" in tables:
        op.drop_index("ix_review_drafts_deleted_updated_at", table_name="review_drafts")
        op.drop_index("ix_review_drafts_sequence", table_name="review_drafts")
        op.drop_table("review_drafts")

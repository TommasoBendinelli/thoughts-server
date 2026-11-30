# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Let a page the user sends be words alone: a note's and a reply's image columns may be null.

A page sent from the desktop's New Note without a document open, and the replies to it, carry no image
(capability agent_note_text_pages_v1, protocol/agent-notes.md "Notes without a picture"). Only NOT NULL
constraints are dropped, so the previous version keeps working while the migration runs, and every row it
wrote still has its image.

Revision ID: 0043_text_only_agent_notes
Revises: 0042_server_agents
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0043_text_only_agent_notes"
down_revision = "0042_server_agents"
branch_labels = None
depends_on = None

COLUMNS = (
    ("media_type", sa.String(32)),
    ("image_sha256", sa.String(64)),
    ("image_width", sa.Integer()),
    ("image_height", sa.Integer()),
    ("image_bytes", sa.Integer()),
)


def upgrade() -> None:
    for table in ("agent_notes", "agent_note_replies"):
        with op.batch_alter_table(table) as batch:
            for name, kind in COLUMNS:
                batch.alter_column(name, existing_type=kind, nullable=True)


def downgrade() -> None:
    # Only possible while no page or reply without an image exists.
    for table in ("agent_notes", "agent_note_replies"):
        with op.batch_alter_table(table) as batch:
            for name, kind in COLUMNS:
                batch.alter_column(name, existing_type=kind, nullable=False)

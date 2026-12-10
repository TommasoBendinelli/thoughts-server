# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Remember a device's own build-input list where the server completed it (build_input_device_lists).

A device that never downloaded some inputs of a Project (a computer with only its text files) lists none
of them; the server completes the device's list with the ones the Project's sources still name, and the
completed list is what builds use. The device was then told the completed list is the current one, so it
sent its own list again on every publication (2 Dec 2026: 55 lists, about a minute per accepted
proposal). The new table pairs the device's list with the completed one, so that device is told its own
list is current while the completed list is the PDF's newest. The table is new and read by nothing older,
so the migration may run while the previous version still serves.

Revision ID: 0044_build_input_device_lists
Revises: 0043_text_only_agent_notes
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0044_build_input_device_lists"
down_revision = "0043_text_only_agent_notes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "build_input_device_lists" in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "build_input_device_lists",
        sa.Column("target", sa.String(length=255), primary_key=True),
        sa.Column("device_id", sa.String(length=128), primary_key=True),
        sa.Column("device_sha256", sa.String(length=64), nullable=False),
        sa.Column("completed_sha256", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    if "build_input_device_lists" in set(sa.inspect(op.get_bind()).get_table_names()):
        op.drop_table("build_input_device_lists")

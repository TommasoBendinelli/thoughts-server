# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Add web_logins and web_sessions: username and password sign-in for the web app.

web_logins holds each login's username and scrypt password hash; web_sessions links each browser
session's device (its bearer token) to the login that opened it, so signing out and changing the
password can revoke sessions. Rows of web_sessions go with their device (ON DELETE CASCADE). Both
tables are new and read by nothing older, so the migration may run while the previous version still
serves. See protocol/web-app.md.

Revision ID: 0035_web_logins
Revises: 0034_agent_note_reply_sources
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0035_web_logins"
down_revision = "0034_agent_note_reply_sources"
branch_labels = None
depends_on = None


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "web_logins" not in tables:
        op.create_table(
            "web_logins",
            sa.Column("username", sa.String(length=32), primary_key=True),
            sa.Column("password_hash", sa.String(length=255), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        )
    if "web_sessions" not in tables:
        op.create_table(
            "web_sessions",
            sa.Column(
                "device_id",
                sa.String(length=128),
                sa.ForeignKey("devices.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("username", sa.String(length=32), nullable=False),
            sa.Column("user_agent", sa.String(length=200), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_web_sessions_username", "web_sessions", ["username"])


def downgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "web_sessions" in tables:
        op.drop_index("ix_web_sessions_username", table_name="web_sessions")
        op.drop_table("web_sessions")
    if "web_logins" in tables:
        op.drop_table("web_logins")

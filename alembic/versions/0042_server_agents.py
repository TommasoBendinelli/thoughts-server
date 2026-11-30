# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Add the server agents' tables: a person's agent settings, sessions, their turns, work and daily spend.

Server agents (protocol/server-agents.md) run on the Thoughts server with the person's own Anthropic API
key. server_agent_settings holds that key sealed with the server's secret (never the key itself), the
model and the spending caps; server_agent_sessions and server_agent_turns (append-only) are the sessions
and their conversations; server_agent_events the pages and replies waiting for them; server_agent_cursors
how far the notes and replies were looked at; server_agent_usage_days the spend per UTC day. The tables
are new and read by nothing older, so the migration may run while the previous version still serves.

Revision ID: 0042_server_agents
Revises: 0041_restore_build_inputs
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0042_server_agents"
down_revision = "0041_restore_build_inputs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "server_agent_settings" not in tables:
        op.create_table(
            "server_agent_settings",
            sa.Column("id", sa.String(length=16), primary_key=True),
            sa.Column("provider", sa.String(length=32), nullable=False),
            sa.Column("key_ciphertext", sa.LargeBinary(), nullable=True),
            sa.Column("key_last4", sa.String(length=8), nullable=True),
            sa.Column("key_status", sa.String(length=16), nullable=True),
            sa.Column("key_checked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("key_notice_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("model", sa.String(length=64), nullable=False),
            sa.Column("session_cap_micro_usd", sa.BigInteger(), nullable=False),
            sa.Column("day_cap_micro_usd", sa.BigInteger(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_by_device_id", sa.String(length=128), nullable=True),
        )
    if "server_agent_cursors" not in tables:
        op.create_table(
            "server_agent_cursors",
            sa.Column("name", sa.String(length=16), primary_key=True),
            sa.Column("value", sa.Integer(), nullable=False),
        )
    if "server_agent_sessions" not in tables:
        op.create_table(
            "server_agent_sessions",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("conversation_id", sa.String(length=128), nullable=False, unique=True),
            sa.Column("page_note_id", sa.String(length=36), nullable=False),
            sa.Column("title", sa.String(length=200), nullable=False),
            sa.Column("state", sa.String(length=16), nullable=False),
            sa.Column("stop_reason", sa.String(length=32), nullable=True),
            sa.Column("notice", sa.String(length=32), nullable=True),
            sa.Column("model", sa.String(length=64), nullable=False),
            sa.Column("epoch", sa.Integer(), nullable=False),
            sa.Column("api_calls", sa.Integer(), nullable=False),
            sa.Column("input_tokens", sa.BigInteger(), nullable=False),
            sa.Column("output_tokens", sa.BigInteger(), nullable=False),
            sa.Column("cache_creation_tokens", sa.BigInteger(), nullable=False),
            sa.Column("cache_read_tokens", sa.BigInteger(), nullable=False),
            sa.Column("cost_micro_usd", sa.BigInteger(), nullable=False),
            sa.Column("last_prompt_tokens", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_active_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index(
            "ix_server_agent_sessions_active", "server_agent_sessions", ["state", "last_active_at"]
        )
    if "server_agent_turns" not in tables:
        op.create_table(
            "server_agent_turns",
            sa.Column("sequence", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "session_id", sa.String(length=36), sa.ForeignKey("server_agent_sessions.id"), nullable=False
            ),
            sa.Column("epoch", sa.Integer(), nullable=False),
            sa.Column("role", sa.String(length=16), nullable=False),
            sa.Column("kind", sa.String(length=24), nullable=False),
            sa.Column("content", sa.JSON(), nullable=False),
            sa.Column("replay", sa.Boolean(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("model", sa.String(length=64), nullable=True),
            sa.Column("stop_reason", sa.String(length=32), nullable=True),
            sa.Column("usage", sa.JSON(), nullable=True),
            sa.Column("cost_micro_usd", sa.BigInteger(), nullable=False),
            sa.Column("request_id", sa.String(length=128), nullable=True),
            sa.Column("items", sa.JSON(), nullable=True),
        )
        op.create_index(
            "ix_server_agent_turns_session", "server_agent_turns", ["session_id", "epoch", "sequence"]
        )
    if "server_agent_events" not in tables:
        op.create_table(
            "server_agent_events",
            sa.Column("item_id", sa.String(length=64), primary_key=True),
            sa.Column("kind", sa.String(length=16), nullable=False),
            sa.Column("session_id", sa.String(length=36), nullable=False),
            sa.Column("note_id", sa.String(length=36), nullable=False),
            sa.Column("state", sa.String(length=16), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("not_before", sa.DateTime(timezone=True), nullable=True),
            sa.Column("detail", sa.String(length=500), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_server_agent_events_state", "server_agent_events", ["state", "created_at"])
        op.create_index("ix_server_agent_events_session_id", "server_agent_events", ["session_id"])
    if "server_agent_usage_days" not in tables:
        op.create_table(
            "server_agent_usage_days",
            sa.Column("day", sa.String(length=10), primary_key=True),
            sa.Column("api_calls", sa.Integer(), nullable=False),
            sa.Column("input_tokens", sa.BigInteger(), nullable=False),
            sa.Column("output_tokens", sa.BigInteger(), nullable=False),
            sa.Column("cache_creation_tokens", sa.BigInteger(), nullable=False),
            sa.Column("cache_read_tokens", sa.BigInteger(), nullable=False),
            sa.Column("cost_micro_usd", sa.BigInteger(), nullable=False),
        )


def downgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "server_agent_usage_days" in tables:
        op.drop_table("server_agent_usage_days")
    if "server_agent_events" in tables:
        op.drop_index("ix_server_agent_events_session_id", table_name="server_agent_events")
        op.drop_index("ix_server_agent_events_state", table_name="server_agent_events")
        op.drop_table("server_agent_events")
    if "server_agent_turns" in tables:
        op.drop_index("ix_server_agent_turns_session", table_name="server_agent_turns")
        op.drop_table("server_agent_turns")
    if "server_agent_sessions" in tables:
        op.drop_index("ix_server_agent_sessions_active", table_name="server_agent_sessions")
        op.drop_table("server_agent_sessions")
    if "server_agent_cursors" in tables:
        op.drop_table("server_agent_cursors")
    if "server_agent_settings" in tables:
        op.drop_table("server_agent_settings")

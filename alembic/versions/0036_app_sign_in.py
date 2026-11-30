# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Add invites to web_logins and the login_devices table: apps sign in with a username and password.

web_logins gets invite_hash (the SHA-256 of the login's one open invite, never the invite) and
invite_expires_at, both nullable. A login made by an invite has no password yet: its password_hash
is "!", which no password matches, so the column stays NOT NULL and the previous version (which
checks every password_hash as an scrypt hash) refuses such a login as a wrong password instead of
failing. login_devices records each device an app got from POST /v1/apps/sign-in; its rows go with
their device (ON DELETE CASCADE). Nothing older reads the new columns or the table, so the
migration may run while the previous version still serves. See protocol/app-sign-in.md.

Revision ID: 0036_app_sign_in
Revises: 0035_web_logins
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0036_app_sign_in"
down_revision = "0035_web_logins"
branch_labels = None
depends_on = None


def login_columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns("web_logins")}


def upgrade() -> None:
    missing = [
        column for column in (
            sa.Column("invite_hash", sa.String(length=64), nullable=True),
            sa.Column("invite_expires_at", sa.DateTime(timezone=True), nullable=True),
        )
        if column.name not in login_columns()
    ]
    if missing:
        with op.batch_alter_table("web_logins") as batch:
            for column in missing:
                batch.add_column(column)
    if "login_devices" not in set(sa.inspect(op.get_bind()).get_table_names()):
        op.create_table(
            "login_devices",
            sa.Column(
                "device_id",
                sa.String(length=128),
                sa.ForeignKey("devices.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("username", sa.String(length=32), nullable=False),
            sa.Column("kind", sa.String(length=16), nullable=False),
            sa.Column("platform", sa.String(length=16), nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("app_device_id", sa.String(length=128), nullable=True),
            sa.Column("signed_out_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_login_devices_username", "login_devices", ["username"])
        op.create_index("ix_login_devices_app_device_id", "login_devices", ["app_device_id"])


def downgrade() -> None:
    if "login_devices" in set(sa.inspect(op.get_bind()).get_table_names()):
        op.drop_index("ix_login_devices_app_device_id", table_name="login_devices")
        op.drop_index("ix_login_devices_username", table_name="login_devices")
        op.drop_table("login_devices")
    # A login made by an invite and never signed in to has no password: going back, it cannot
    # sign in either way ("!" matches no password), so it stays as it is.
    present = [name for name in ("invite_expires_at", "invite_hash") if name in login_columns()]
    if present:
        with op.batch_alter_table("web_logins") as batch:
            for name in present:
                batch.drop_column(name)

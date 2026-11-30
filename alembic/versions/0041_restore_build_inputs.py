# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Restore build inputs that a just-signed-in device emptied (24 November 2026).

A computer that signs in to a Library for the first time could send each PDF's build-input list
before it had downloaded any input, so every list it sent was empty; a shared-Project link then
copied those lists into the other Library. The newest list of a PDF is what its builds use, so the
PDFs of that Project stopped building ("Markdown dependency is unavailable").

For each PDF whose newest list is empty and was made on or after 24 November 2026, while an older
list of it names inputs that are all still stored, the newest such older list becomes the newest
again (its ``created_at`` is set to now). Nothing is deleted; a PDF whose inputs really were all
removed keeps unused inputs in its list, which does not change its build. See
protocol/project-links.md 9.5.

Revision ID: 0041_restore_build_inputs
Revises: 0040_project_sharing
"""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa

from alembic import op

revision = "0041_restore_build_inputs"
down_revision = "0040_project_sharing"
branch_labels = None
depends_on = None

SINCE = datetime(2026, 11, 24, tzinfo=UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _entries(value) -> list:
    if isinstance(value, str):
        import json

        value = json.loads(value)
    return value if isinstance(value, list) else []


def upgrade() -> None:
    bind = op.get_bind()
    if "build_input_snapshots" not in set(sa.inspect(bind).get_table_names()):
        return
    snapshots = sa.table(
        "build_input_snapshots",
        sa.column("sha256", sa.String),
        sa.column("target", sa.String),
        sa.column("entries_json", sa.JSON),
        sa.column("created_at", sa.DateTime(timezone=True)),
    )
    objects = sa.table("objects", sa.column("sha256", sa.String))
    rows = bind.execute(
        sa.select(snapshots.c.sha256, snapshots.c.target, snapshots.c.entries_json, snapshots.c.created_at)
    ).all()
    by_target: dict[str, list] = {}
    for row in rows:
        by_target.setdefault(row.target, []).append(row)
    stored = {sha for (sha,) in bind.execute(sa.select(objects.c.sha256))}
    now = datetime.now(UTC)
    for target, items in sorted(by_target.items()):
        items.sort(key=lambda row: _aware(row.created_at), reverse=True)
        newest = items[0]
        if _entries(newest.entries_json) or _aware(newest.created_at) < SINCE:
            continue
        for older in items[1:]:
            entries = _entries(older.entries_json)
            if not entries:
                continue
            if all(isinstance(entry, dict) and entry.get("sha256") in stored for entry in entries):
                bind.execute(
                    snapshots.update().where(snapshots.c.sha256 == older.sha256).values(created_at=now)
                )
            break


def downgrade() -> None:
    # The restored lists stay the newest; the emptied ones are still there, older.
    pass

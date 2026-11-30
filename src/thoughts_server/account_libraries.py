# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""A Library for a person who joins by accepting an invitation (protocol/project-links.md 14.4).

The server makes it itself, with no administrator and no restart:

- its database is a schema of its own, ``lib_<id>``, in the accounts database the server's account
  owns (``THOUGHTS_ACCOUNTS_DATABASE_URL``, made once by deploy/fedora/install-native.sh), reached
  with ``search_path`` set to that schema; without an accounts database (development, tests) it is
  a SQLite file in the Library's folder;
- its files are a folder of its own beside the registry (``objects``, ``state``, ``worktree``);
- its schema is migrated with alembic, as a Library the administrator adds is at startup;
- it is listed in the server's own registry (``THOUGHTS_ACCOUNT_LIBRARIES_FILE``), which the API and
  the workers read again when it changes (multi_library, library_supervisor).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import subprocess
from pathlib import Path

import sqlalchemy as sa

from .config import Settings
from .libraries import ACCOUNTS_ENV, LibraryEntry, account_registry_path, derive_settings, read_registry

ACCOUNTS_DATABASE_ENV = "THOUGHTS_ACCOUNTS_DATABASE_URL"
ALEMBIC_CONFIG_ENV = "THOUGHTS_ALEMBIC_CONFIG"
PREFIX = "acct-"
SCHEMA = re.compile(r"^lib_acct_[0-9a-f]{12}$")


class AccountLibraryError(RuntimeError):
    """A Library could not be made; nothing of it is listed."""


def available() -> bool:
    """Whether this server makes Libraries for invited people (its own registry is configured)."""
    return account_registry_path() is not None


def _alembic_config() -> Path:
    configured = os.environ.get(ALEMBIC_CONFIG_ENV, "").strip()
    path = Path(configured) if configured else Path(__file__).resolve().parents[2] / "alembic.ini"
    if not path.is_file():
        raise AccountLibraryError(f"No alembic configuration at {path} (set {ALEMBIC_CONFIG_ENV})")
    return path


def _database_url(library_id: str, root: Path) -> str:
    accounts = os.environ.get(ACCOUNTS_DATABASE_ENV, "").strip()
    if not accounts:
        return f"sqlite:///{root / 'state' / 'library.db'}"
    schema = "lib_" + library_id.replace("-", "_")
    if not SCHEMA.fullmatch(schema):
        raise AccountLibraryError(f"Unexpected schema name {schema!r}")
    engine = sa.create_engine(accounts, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as connection:
            connection.execute(sa.text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
    finally:
        engine.dispose()
    separator = "&" if "?" in accounts else "?"
    # Never percent-encoded: alembic reads the URL through configparser, for which "%" starts an
    # interpolation. The schema name is only letters, digits and "_", and the query value may hold "=".
    return f"{accounts}{separator}options=-csearch_path={schema}"


def _migrate(url: str) -> None:
    from .child_python import SAFE_PATH_ENVIRONMENT, module_command

    config = _alembic_config()
    # Runs in the server's own code folder (alembic.ini's), never among a Library's files; -P all the same.
    environment = dict(os.environ, THOUGHTS_DATABASE_URL=url, **SAFE_PATH_ENVIRONMENT)
    result = subprocess.run(module_command("alembic", "-c", str(config), "upgrade", "head"),
                            env=environment, cwd=config.parent, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise AccountLibraryError("Migrating the new Library failed: " + (result.stderr or result.stdout)[-2000:])


def _record_default_folder_segment(url: str) -> None:
    from . import default_folder_segment as segments
    from .database import Database

    database = Database(url)
    try:
        with database.session_factory() as session:
            if segments.stored(session) != segments.CANONICAL:
                segments.store(session, segments.CANONICAL)
                session.commit()
    finally:
        database.close()


def _append(registry: Path, entry: dict) -> None:
    """Add ``entry`` to the server's registry, atomically and under a lock (several processes)."""
    registry.parent.mkdir(parents=True, exist_ok=True)
    with open(registry.with_suffix(registry.suffix + ".lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        document = {"libraries": []}
        if registry.exists():
            document = json.loads(registry.read_text(encoding="utf-8") or '{"libraries": []}')
        document.setdefault("libraries", []).append(entry)
        temporary = registry.with_suffix(registry.suffix + ".tmp")
        with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640), "w", encoding="utf-8") as output:
            json.dump(document, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, registry)


def create(base: Settings, name: str) -> Settings:
    """Make, migrate and list a new Library named ``name`` (the person's username); its settings."""
    registry = account_registry_path()
    if registry is None:
        raise AccountLibraryError(f"This server makes no Libraries for invited people ({ACCOUNTS_ENV} is not set)")
    known = {entry.id for entry in read_registry(registry)}
    library_id = PREFIX + secrets.token_hex(6)
    while library_id in known:
        library_id = PREFIX + secrets.token_hex(6)
    root = registry.parent / library_id
    for folder in ("objects", "state", "worktree"):
        (root / folder).mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    url = _database_url(library_id, root)
    _migrate(url)
    _record_default_folder_segment(url)
    entry = {"id": library_id, "name": name, "root": str(root), "database_url": url}
    _append(registry, entry)
    return derive_settings(base, LibraryEntry(id=library_id, name=name, root=root.resolve(), database_url=url))

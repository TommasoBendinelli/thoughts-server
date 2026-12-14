# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""One API for several Libraries: each request goes to the Library of its token.

Every Library gets its own complete application (``create_app``) with its own
database, object store and caches. The router in front of them reads the bearer
token, finds the Library whose devices include it and hands the request to that
Library's application. Requests without a token (health checks, documentation)
and requests whose token belongs to no Library go to the default Library, which
answers them exactly as a single-Library server does (including 401 and the
failed-authentication lockout).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from contextlib import AsyncExitStack
from functools import partial

import anyio
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from . import default_folder_segment, live_page_views
from .auth import token_hash
from .config import Settings
from .database import create_database_engine
from .libraries import LibraryRegistryError, registry_stamp
from .models import Device, WebLogin
from .web_logins import normalize_username

WEB_LOGIN_PATH = "/v1/web/login"
# Requests that carry a username and no token: each goes to the Library that holds the username.
SIGN_IN_PATHS = frozenset({WEB_LOGIN_PATH, "/v1/apps/sign-in"})
WEB_LOGIN_MAX_BODY = 64 * 1024
# The admin page's routes (server_admin.PREFIX): always the default Library's app.
ADMIN_PREFIX = "/v1/admin/"
# How often each request may look whether a registry file changed (a stat of two files).
LIBRARY_CHECK_SECONDS = 2.0

LOGGER = logging.getLogger(__name__)


def bearer_token(scope) -> str | None:
    for name, value in scope.get("headers") or ():
        if name == b"authorization":
            text = value.decode("latin-1")
            scheme, _, token = text.partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
            return None
    return None


class TokenDirectory:
    """Which Library a device token belongs to, from every Library's device table.

    Only SHA-256 digests are held, as in the device tables. An unknown digest
    re-reads the tables at most every ``refresh_seconds``, so a device created
    with ``thoughts-admin`` works without a restart while guessed tokens cannot
    make the router query the databases on every request. A revoked device may
    still be routed until the next refresh; its Library then refuses it.
    """

    def __init__(self, database_urls: dict[str, str], refresh_seconds: float = 5.0):
        # Read once in a while (an unknown token, at most every refresh_seconds): no
        # connection per Library is kept open for it.
        self._engines = {
            library: create_database_engine(url, pooled=False) for library, url in database_urls.items()
        }
        self._refresh_seconds = refresh_seconds
        self._digests: dict[str, str] = {}
        self._ambiguous: set[str] = set()
        self._next_refresh = 0.0
        self._lock = threading.Lock()

    def refresh(self) -> None:
        owners: dict[str, set[str]] = {}
        for library, engine in self._engines.items():
            if "devices" not in inspect(engine).get_table_names():
                continue
            with Session(engine) as session:
                for digest in session.scalars(select(Device.token_hash).where(Device.enabled.is_(True))):
                    owners.setdefault(digest, set()).add(library)
        digests: dict[str, str] = {}
        ambiguous: set[str] = set()
        for digest, libraries in owners.items():
            if len(libraries) == 1:
                digests[digest] = next(iter(libraries))
            else:
                ambiguous.add(digest)
                # Never guess between Libraries: such a token works in none of them.
                LOGGER.error("A device token is registered in several Libraries (%s); it is refused",
                             ", ".join(sorted(libraries)))
        with self._lock:
            self._digests = digests
            self._ambiguous = ambiguous
            self._next_refresh = time.monotonic() + self._refresh_seconds

    def known(self, digest: str) -> str | None:
        with self._lock:
            return self._digests.get(digest)

    def ambiguous(self, digest: str) -> bool:
        with self._lock:
            return digest in self._ambiguous

    def refresh_due(self) -> bool:
        with self._lock:
            return time.monotonic() >= self._next_refresh

    def expire(self) -> None:
        """The next unknown token reads the tables again at once (a sign-in just made devices)."""
        with self._lock:
            self._next_refresh = 0.0

    def lookup(self, token: str) -> str | None:
        digest = token_hash(token)
        library = self.known(digest)
        if library is None and self.refresh_due():
            self.refresh()
            library = self.known(digest)
        return library

    def add(self, library: str, database_url: str) -> dict:
        """Read a Library added while running too; the engines, for the LoginDirectory to share."""
        if library not in self._engines:
            # A new dict: a refresh running in another thread keeps iterating the old one.
            self._engines = {**self._engines, library: create_database_engine(database_url, pooled=False)}
        with self._lock:
            self._next_refresh = 0.0
        return self._engines

    def close(self) -> None:
        for engine in self._engines.values():
            engine.dispose()


class LoginDirectory:
    """Which Library holds a web login's username (protocol/web-app.md), read like TokenDirectory.

    A login request carries no token, so the router finds its Library by the username. Only
    usernames are read, never password hashes. A username present in several Libraries is refused
    in all of them (the error log says so); an unknown one goes to the default Library, which
    answers 401 as for a wrong password.
    """

    def __init__(self, engines: dict, refresh_seconds: float = 5.0):
        self._engines = engines
        self._refresh_seconds = refresh_seconds
        self._owners: dict[str, str] = {}
        self._ambiguous: set[str] = set()
        self._next_refresh = 0.0
        self._lock = threading.Lock()

    def refresh(self) -> None:
        found = login_libraries(self._engines)
        owners = {name: next(iter(libraries)) for name, libraries in found.items() if len(libraries) == 1}
        ambiguous = {name for name, libraries in found.items() if len(libraries) > 1}
        for name in sorted(ambiguous):
            LOGGER.error("The web login %r exists in several Libraries (%s); it is refused", name,
                         ", ".join(sorted(found[name])))
        with self._lock:
            self._owners = owners
            self._ambiguous = ambiguous
            self._next_refresh = time.monotonic() + self._refresh_seconds

    def elsewhere(self, library: str, username: str) -> bool:
        """Whether a Library other than ``library`` holds ``username`` now (read afresh)."""
        self.refresh()
        with self._lock:
            owner = self._owners.get(username)
            return username in self._ambiguous or (owner is not None and owner != library)

    def known(self, username: str) -> str | None:
        with self._lock:
            return self._owners.get(username)

    def ambiguous(self, username: str) -> bool:
        with self._lock:
            return username in self._ambiguous

    def refresh_due(self) -> bool:
        with self._lock:
            return time.monotonic() >= self._next_refresh

    def expire(self) -> None:
        """The next unknown username reads the logins again at once (an invited person's was made)."""
        with self._lock:
            self._next_refresh = 0.0


def login_libraries(engines: dict) -> dict[str, set[str]]:
    """Each enabled login's username and the Libraries (by ID) that hold it."""
    found: dict[str, set[str]] = {}
    for library, engine in engines.items():
        if "web_logins" not in inspect(engine).get_table_names():
            continue
        with Session(engine) as session:
            for username in session.scalars(select(WebLogin.username).where(WebLogin.enabled.is_(True))):
                found.setdefault(username, set()).add(library)
    return found


def username_elsewhere(libraries: list[Settings], library: str, username: str) -> list[str]:
    """The Libraries other than ``library`` that hold the login ``username`` (thoughts-admin invite)."""
    engines = {settings.library_id: create_database_engine(settings.database_url) for settings in libraries}
    try:
        holders = login_libraries(engines).get(username, set())
    finally:
        for engine in engines.values():
            engine.dispose()
    return sorted(holders - {library})


async def read_body(receive, limit: int) -> bytes | None:
    """The request body, or None when it is longer than ``limit``."""
    body = b""
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return body
        body += message.get("body", b"")
        if len(body) > limit:
            return None
        if not message.get("more_body", False):
            return body


def replay(body: bytes):
    """A receive callable that hands the already-read body to the application once."""
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return receive


def stored_segments(libraries: list[Settings]) -> dict[str, str]:
    """Each Library's default-folder segment as stored in its database."""
    segments: dict[str, str] = {}
    for settings in libraries:
        engine = create_database_engine(settings.database_url)
        try:
            if "server_settings" not in inspect(engine).get_table_names():
                segments[settings.library_id] = default_folder_segment.LEGACY
            else:
                with Session(engine) as session:
                    segments[settings.library_id] = default_folder_segment.stored(session)
        finally:
            engine.dispose()
    return segments


def common_segment(libraries: list[Settings]) -> str:
    """The process-wide default-folder segment, which every Library must share."""
    segments = stored_segments(libraries)
    distinct = sorted(set(segments.values()))
    if len(distinct) != 1:
        raise LibraryRegistryError(
            "Libraries name their default folders differently ("
            + ", ".join(f"{library}: {segment}" for library, segment in sorted(segments.items()))
            + "); migrate them to the same segment before serving them together"
        )
    return distinct[0]


async def refuse(scope, send) -> None:
    """401 for a token no single Library owns, without asking any Library."""
    if scope["type"] == "websocket":
        await send({"type": "websocket.close", "code": 1008})
        return
    body = json.dumps({
        "detail": "This device token is registered in more than one Library.",
        "error_code": "ambiguous_device_token",
    }).encode()
    await send({"type": "http.response.start", "status": 401, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
        (b"www-authenticate", b"Bearer"),
    ]})
    await send({"type": "http.response.body", "body": body})


class LibraryRouter:
    """ASGI application dispatching each request to its Library's application."""

    def __init__(self, libraries: list[Settings], refresh_seconds: float = 5.0,
                 project_links: dict | None = None):
        """``project_links``: options of the link service (project_links.ProjectLinkService), or
        ``{"enabled": False}`` for none."""
        from .api import create_app

        if not libraries:
            raise LibraryRegistryError("No Library to serve")
        self.libraries = libraries
        self.default_library = libraries[0].library_id
        self.apps = {settings.library_id: create_app(settings) for settings in libraries}
        # Only the server's own Library (the first) is told what the process holds in memory.
        for library_id, app in self.apps.items():
            app.state.server_owner = library_id == self.default_library
        self.directory = TokenDirectory(
            {settings.library_id: settings.database_url for settings in libraries}, refresh_seconds
        )
        self.logins = LoginDirectory(self.directory._engines, refresh_seconds)
        self.project_link_options = dict(project_links or {})
        self.project_links = None
        self.sharing = None
        self.refresh_seconds = refresh_seconds
        # Libraries added while running (account_libraries, or the admin's registry): checked at most
        # every LIBRARY_CHECK_SECONDS, by the registry files' modification stamp.
        self._stack: AsyncExitStack | None = None
        self._adding = threading.Lock()
        self._add_lock = None  # an anyio.Lock, made on the event loop
        self._stamp = registry_stamp()
        self._next_library_check = 0.0
        # POST /v1/apps/invites answers 409 for a username another Library holds (app_sign_in).
        for library_id, app in self.apps.items():
            app.state.login_elsewhere = partial(self.logins.elsewhere, library_id)
        # The admin page (server_admin.py) is the server's own Library's; it reaches every Library from there.
        from .server_admin import ServerAdmin

        self.apps[self.default_library].state.server_admin = ServerAdmin(
            self._admin_libraries, base=self.libraries[0], add_library=self.add_library_from_thread,
            tokens_changed=self.directory.expire, logins_changed=self.logins.expire)

    def _admin_libraries(self) -> list:
        """The Libraries this process serves now, started ones only, for the admin page (server_admin.py)."""
        from .libraries import library_names
        from .server_admin import OWN_LIBRARY_NAME, AdminLibrary

        try:
            names = library_names()
        except LibraryRegistryError:
            names = {}
        listed = []
        for library_id, app in self.apps.items():
            database = getattr(app.state, "database", None)
            if database is None:
                continue
            default = library_id == self.default_library
            name = names.get(library_id) or (OWN_LIBRARY_NAME if default else library_id)
            listed.append(AdminLibrary(library_id, name, default, app.state.settings,
                                       database.session_factory, app.state.object_store))
        return listed

    async def _lifespan(self, receive, send) -> None:
        message = await receive()
        assert message["type"] == "lifespan.startup"
        stack = AsyncExitStack()
        try:
            for app in self.apps.values():
                await stack.enter_async_context(app.router.lifespan_context(app))
            # Opening each Library's database reloads the process-wide segment;
            # settle it once every Library has started (and migrated) its schema.
            segment = await anyio.to_thread.run_sync(common_segment, self.libraries)
            default_folder_segment.set_current(segment)
            await anyio.to_thread.run_sync(self.directory.refresh)
            await anyio.to_thread.run_sync(self.logins.refresh)
            self._start_project_links()
            self._stack = stack
        except BaseException as error:
            await stack.aclose()
            # As Starlette's own lifespan does: report, then raise so the server stops.
            await send({"type": "lifespan.startup.failed", "message": str(error)})
            raise
        await send({"type": "lifespan.startup.complete"})
        await receive()  # lifespan.shutdown
        try:
            if self.project_links is not None:
                await anyio.to_thread.run_sync(self.project_links.stop)
            await stack.aclose()
        finally:
            self.directory.close()
            await send({"type": "lifespan.shutdown.complete"})

    def _start_project_links(self) -> None:
        """The link service: the one crossing between Libraries (protocol/project-links.md)."""
        options = dict(self.project_link_options)
        if not options.pop("enabled", True):
            return
        from .project_links import LibraryHandle, ProjectLinkService

        handles = {
            library_id: LibraryHandle(library_id, app.state.settings, app.state.database.session_factory,
                                      app.state.object_store)
            for library_id, app in self.apps.items()
        }
        self.project_links = ProjectLinkService(handles, **options)
        self.project_links.start()
        # Sharing from the apps spans Libraries too (project_sharing.py, protocol/project-links.md 14); an
        # accepted invitation gets a Library made here, served at once (add_library_from_thread).
        from .project_sharing import ProjectSharing

        self.sharing = ProjectSharing(handles, base=self.libraries[0], add_library=self.add_library_from_thread,
                                      logins_changed=self.logins.expire)
        for app in self.apps.values():
            app.state.project_sharing = self.sharing

    def _handle(self, library_id: str, app):
        from .project_links import LibraryHandle

        return LibraryHandle(library_id, app.state.settings, app.state.database.session_factory, app.state.object_store)

    async def add_library(self, settings: Settings) -> None:
        """Serve a Library added while running: its app started, its tokens, logins and links known."""
        from .api import create_app

        if self._add_lock is None:
            self._add_lock = anyio.Lock()
        async with self._add_lock:
            if settings.library_id in self.apps or self._stack is None:
                return
            await self._add(settings, create_app)

    async def _add(self, settings: Settings, create_app) -> None:
        app = create_app(settings)
        app.state.server_owner = False
        await self._stack.enter_async_context(app.router.lifespan_context(app))
        app.state.login_elsewhere = partial(self.logins.elsewhere, settings.library_id)
        engines = self.directory.add(settings.library_id, settings.database_url)
        self.logins._engines = engines
        self.libraries = [*self.libraries, settings]
        # New dicts throughout: the link service and readers in other threads keep their own.
        self.apps = {**self.apps, settings.library_id: app}
        handle = self._handle(settings.library_id, app)
        if self.project_links is not None:
            self.project_links.handles = {**self.project_links.handles, settings.library_id: handle}
        if self.sharing is not None:
            self.sharing.handles = {**self.sharing.handles, settings.library_id: handle}
            app.state.project_sharing = self.sharing
        await anyio.to_thread.run_sync(self.directory.refresh)
        await anyio.to_thread.run_sync(self.logins.refresh)
        LOGGER.info("Serving the Library %s, added while running", settings.library_id)

    def add_library_from_thread(self, settings: Settings) -> None:
        """add_library from a request's worker thread (a sync route)."""
        with self._adding:
            anyio.from_thread.run(self.add_library, settings)

    async def refresh_libraries(self) -> None:
        """Serve the Libraries the registries list now and this process does not yet."""
        self._next_library_check = time.monotonic() + LIBRARY_CHECK_SECONDS
        stamp = await anyio.to_thread.run_sync(registry_stamp)
        if stamp == self._stamp:
            return
        self._stamp = stamp
        from .libraries import all_library_settings

        try:
            listed = await anyio.to_thread.run_sync(all_library_settings, self.libraries[0])
        except LibraryRegistryError as error:
            LOGGER.error("The Library registry cannot be read; no Library added: %s", error)
            return
        for settings in listed:
            if settings.library_id not in self.apps:
                await self.add_library(settings)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope["type"] == "http" and self._stack is not None and time.monotonic() >= self._next_library_check:
            await self.refresh_libraries()
        if scope["type"] == "http" and scope.get("method") == "POST" and scope.get("path") in SIGN_IN_PATHS:
            # A sign-in names its login and needs no token: one sent along (an app's old one) is
            # not what decides its Library.
            await self._web_login(scope, receive, send)
            return
        if scope["type"] == "http" and scope.get("path", "").startswith(ADMIN_PREFIX):
            # The admin page's token is no device's: its routes are the server's own Library's.
            await self.apps[self.default_library](scope, receive, send)
            return
        if scope["type"] == "http" and scope.get("path", "").startswith(live_page_views.PREFIX):
            # A view of a live page carries no device token: its own token says whose Library made it.
            view_token = live_page_views.token_of_path(scope["path"])
            owner = live_page_views.VIEWS.library_of(view_token) if view_token else None
            await self.apps[owner if owner in self.apps else self.default_library](scope, receive, send)
            return
        token = bearer_token(scope)
        library = self.default_library
        if token is not None:
            digest = token_hash(token)
            known = self.directory.known(digest)
            if known is None and self.directory.refresh_due():
                await anyio.to_thread.run_sync(self.directory.refresh)
                known = self.directory.known(digest)
            if self.directory.ambiguous(digest):
                await refuse(scope, send)
                return
            library = known or self.default_library
        await self.apps[library](scope, receive, send)

    async def _web_login(self, scope, receive, send) -> None:
        """A web login or app sign-in goes to the Library that holds its username (the default one
        when none does)."""
        body = await read_body(receive, WEB_LOGIN_MAX_BODY)
        if body is None:
            await send({"type": "http.response.start", "status": 413,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"detail":"Request body too large"}'})
            return
        try:
            username = normalize_username(json.loads(body or b"{}").get("username"))
        except (ValueError, AttributeError):
            username = None
        library = self.default_library
        if username is not None:
            known = self.logins.known(username)
            if known is None and self.logins.refresh_due():
                await anyio.to_thread.run_sync(self.logins.refresh)
                known = self.logins.known(username)
            if self.logins.ambiguous(username):
                # Never guess between Libraries: refused as a wrong password is.
                await send({"type": "http.response.start", "status": 401, "headers": [
                    (b"content-type", b"application/json"), (b"cache-control", b"no-store")]})
                await send({"type": "http.response.body", "body": b'{"detail":"Wrong username or password"}'})
                return
            library = known or self.default_library

        async def answered(message) -> None:
            # A sign-in that succeeded made devices: their first request must find them at once.
            if message["type"] == "http.response.start" and message.get("status") == 200:
                self.directory.expire()
            await send(message)

        await self.apps[library](scope, replay(body), answered)


def create_server_app(base: Settings | None = None):
    """The API for every configured Library; a plain single-Library app without a registry."""
    from .api import create_app
    from .libraries import all_library_settings

    active = base or Settings.base_from_env()
    libraries = all_library_settings(active)
    if len(libraries) == 1:
        return create_app(active)
    return LibraryRouter(libraries)

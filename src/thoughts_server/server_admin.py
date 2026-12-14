# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""The server's admin page (protocol/server-admin.md): every Library this server serves, with its people,
devices and numbers, for whoever holds the admin token.

The admin token is not a device token. The server keeps only its SHA-256 (THOUGHTS_ADMIN_TOKEN_SHA256, set
with ``thoughts-admin admin-token``), and only the default Library answers the routes; a request carries the
token as ``Authorization: Bearer <admin token>``. Five wrong tokens from one address lock that address out for
15 minutes. The router (multi_library.LibraryRouter) gives the default Library's app a ServerAdmin that
reaches every Library it serves, and makes new ones while running; a server of one Library reaches only
itself.
"""

from __future__ import annotations

import hmac
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, select, update
from sqlalchemy.orm import Session

from .auth import bearer_token, create_device, generate_token, token_hash
from .auth_limits import AuthFailureLimiter
from .config import Settings
from .models import (
    AgentNote,
    Device,
    Entity,
    LibraryClaim,
    LoginDevice,
    ObjectRecord,
    Operation,
    ProjectLink,
    Publication,
    WebLogin,
    WebSession,
)
from .object_store import ObjectStore
from .web_logins import NO_PASSWORD

CAPABILITY = "server_admin_v1"
PREFIX = "/v1/admin/"
# A request body names at most a username, a password and a device name.
BODY_LIMIT_BYTES = 16 * 1024
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 900
LOCKOUT_SECONDS = 900
TOO_MANY = "Too many wrong admin tokens; try again later"
# The server's own devices: they write to the database and never sign in, so the page neither rotates,
# revokes nor enables them (tests/test_server_admin.py checks this list against the modules' names).
INTERNAL_DEVICE_IDS = frozenset({
    "thoughts-agent-figures",
    "thoughts-agent-proposals",
    "thoughts-anchor-worker",
    "thoughts-client-review-sources",
    "thoughts-codex-repair",
    "thoughts-conflict-recheck",
    "thoughts-document-deletion",
    "thoughts-document-moves",
    "thoughts-library-projects",
    "thoughts-logical-comments",
    "thoughts-passage-check",
    "thoughts-reading-overlays",
    "thoughts-review-card-merge",
    "thoughts-review-card-pending-moves",
    "thoughts-review-drafts",
    "thoughts-review-source-delete",
    "thoughts-review-worker",
    "thoughts-source-folder-names",
})
# A shared Project's link device in each of its two Libraries (project_links._link_device_id).
INTERNAL_DEVICE_PREFIXES = ("thoughts-project-link-",)
WEB_DEVICE_PREFIX = "web-"
DEVICE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
OWN_LIBRARY_NAME = "The server's own Library"
LOG = logging.getLogger("uvicorn.error")


def refuse(status: int, detail: str, headers: dict | None = None) -> HTTPException:
    return HTTPException(status_code=status, detail=detail, headers=headers)


def is_internal(device_id: str) -> bool:
    return device_id in INTERNAL_DEVICE_IDS or device_id.startswith(INTERNAL_DEVICE_PREFIXES)


@dataclass(frozen=True)
class AdminLibrary:
    library_id: str
    name: str
    default: bool
    settings: Settings
    session_factory: Callable[[], Session]
    object_store: ObjectStore


class ServerAdmin:
    """What the admin page reaches: the Libraries this process serves, and the router's hooks.

    ``add_library`` serves a Library made while running (None: this server cannot); ``tokens_changed``
    and ``logins_changed`` tell the router to read the devices and logins again at the next miss.
    """

    def __init__(self, libraries: Callable[[], list[AdminLibrary]], *, base: Settings,
                 add_library: Callable[[Settings], None] | None = None,
                 tokens_changed: Callable[[], None] | None = None,
                 logins_changed: Callable[[], None] | None = None) -> None:
        self.libraries = libraries
        self.base = base
        self.add_library = add_library
        self.tokens_changed = tokens_changed or (lambda: None)
        self.logins_changed = logins_changed or (lambda: None)

    def library(self, library_id: str) -> AdminLibrary | None:
        return next((library for library in self.libraries() if library.library_id == library_id), None)

    def login_holders(self, username: str) -> list[str]:
        """The Libraries that hold the login ``username``, enabled or not (a username names one person)."""
        holders = []
        for library in self.libraries():
            with library.session_factory() as session:
                if session.get(WebLogin, username) is not None:
                    holders.append(library.library_id)
        return holders

    def can_add_people(self) -> bool:
        from . import account_libraries

        return self.add_library is not None and account_libraries.available()


def own_library(app) -> ServerAdmin:
    """A server of one Library (no router): the page reaches that Library only and makes none."""
    state = app.state

    def libraries() -> list[AdminLibrary]:
        settings = state.settings
        return [AdminLibrary(settings.library_id, OWN_LIBRARY_NAME, True, settings,
                             state.database.session_factory, state.object_store)]

    return ServerAdmin(libraries, base=state.settings)


# ------------------------------------------------------------------ what the page shows


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def _count(session: Session, statement) -> int:
    return int(session.scalar(statement) or 0)


def _projects(session: Session, store: ObjectStore) -> list[dict]:
    from .project_configuration import canonical_projects

    projects = []
    for value in canonical_projects(session, store):
        folders = [folder for folder in value["source_folders"]
                   if folder["folder_id"] != value.get("default_folder_id")]
        projects.append({"project_id": value["id"], "name": value["name"],
                         "documents": len(value["documents"]), "source_folders": len(folders)})
    return sorted(projects, key=lambda project: project["name"].casefold())


def _kinds(session: Session) -> tuple[dict[str, LoginDevice], dict[str, WebSession]]:
    return ({row.device_id: row for row in session.scalars(select(LoginDevice))},
            {row.device_id: row for row in session.scalars(select(WebSession))})


def device_kind(device_id: str, signed_in: dict, web: dict) -> str:
    """server (the server's own), app or source_sync (signed in with a login), web (a browser session), or
    token (a device made with its own token: thoughts-admin create-device, this page, bootstrap tokens)."""
    if is_internal(device_id):
        return "server"
    if device_id in signed_in:
        return signed_in[device_id].kind
    if device_id in web or device_id.startswith(WEB_DEVICE_PREFIX):
        return "web"
    return "token"


def _actions(kind: str, enabled: bool) -> list[str]:
    if kind == "server":
        return []
    toggle = ["revoke"] if enabled else ["enable"]
    # A signed-in app or browser gets its token by signing in: a new token would reach nobody.
    return ["rotate", *toggle] if kind == "token" else toggle


def library_summary(library: AdminLibrary, *, detail: bool = False) -> dict:
    """The page's numbers for one Library; with ``detail`` also its Projects, logins and devices.

    A Library whose database does not answer is listed with ``error`` and zeros, never hiding the others.
    """
    entry = {
        "library_id": library.library_id, "name": library.name, "default": library.default,
        "people": [], "last_activity_at": None, "error": None,
        "stats": {"projects": 0, "documents": 0, "review_cards": 0, "notes": 0, "objects": 0,
                  "stored_bytes": 0, "devices": 0, "web_sessions": 0, "shared_projects": 0},
    }
    try:
        with library.session_factory() as session:
            _fill(session, library, entry, detail)
    except Exception as error:  # noqa: BLE001 - shown on the page, the other Libraries still listed
        LOG.warning("Server admin: the Library %s could not be read: %s", library.library_id, error)
        entry["error"] = f"{type(error).__name__}: {error}"[:300]
    return entry


def _fill(session: Session, library: AdminLibrary, entry: dict, detail: bool) -> None:
    stats = entry["stats"]
    logins = list(session.scalars(select(WebLogin).order_by(WebLogin.username)))
    entry["people"] = [login.username for login in logins if login.enabled]
    stats["documents"] = _count(session, select(func.count()).select_from(Publication))
    stats["review_cards"] = _count(session, select(func.count()).select_from(Entity).where(
        Entity.entity_type == "review_card", Entity.deleted.is_(False)))
    stats["notes"] = _count(session, select(func.count()).select_from(AgentNote).where(
        AgentNote.deleted_at.is_(None)))
    stored_sum = func.coalesce(func.sum(ObjectRecord.size_bytes), 0)
    objects, stored = session.execute(select(func.count(), stored_sum).select_from(ObjectRecord)).one()
    stats["objects"], stats["stored_bytes"] = int(objects or 0), int(stored or 0)
    stats["shared_projects"] = _count(session, select(func.count()).select_from(ProjectLink).where(
        ProjectLink.ended_at.is_(None)))
    signed_in, web = _kinds(session)
    devices = list(session.scalars(select(Device).order_by(Device.created_at, Device.id)))
    for device in devices:
        if not device.enabled:
            continue
        kind = device_kind(device.id, signed_in, web)
        if kind == "web":
            stats["web_sessions"] += 1
        elif kind != "server":
            stats["devices"] += 1
    entry["last_activity_at"] = _iso(session.scalar(
        select(Operation.accepted_at).order_by(Operation.server_sequence.desc()).limit(1)))
    try:
        projects = _projects(session, library.object_store)
    except (ValueError, OSError) as error:
        projects = []
        entry["projects_error"] = f"The Projects could not be read: {error}"[:300]
    stats["projects"] = len(projects)
    if not detail:
        return
    entry["projects"] = projects
    now = datetime.now(UTC)
    apps = {}
    for row in signed_in.values():
        if row.kind == "app" and row.signed_out_at is None:
            apps[row.username] = apps.get(row.username, 0) + 1
    entry["logins"] = [{
        "username": login.username, "enabled": login.enabled,
        "has_password": login.password_hash != NO_PASSWORD,
        "created_at": _iso(login.created_at), "last_login_at": _iso(login.last_login_at),
        "invite_open": bool(login.invite_hash and login.invite_expires_at
                            and (login.invite_expires_at if login.invite_expires_at.tzinfo
                                 else login.invite_expires_at.replace(tzinfo=UTC)) > now),
        "invite_expires_at": _iso(login.invite_expires_at),
        "apps": apps.get(login.username, 0),
    } for login in logins]
    latest = (select(Operation.device_id, func.max(Operation.device_sequence).label("sequence"))
              .group_by(Operation.device_id).subquery())
    newest = and_(Operation.device_id == latest.c.device_id, Operation.device_sequence == latest.c.sequence)
    last_change = dict(session.execute(
        select(Operation.device_id, Operation.accepted_at).join(latest, newest)).all())
    listed = []
    for device in devices:
        kind = device_kind(device.id, signed_in, web)
        login = signed_in.get(device.id)
        browser = web.get(device.id)
        listed.append({
            "device_id": device.id, "name": device.name, "kind": kind, "enabled": device.enabled,
            "created_at": _iso(device.created_at), "last_change_at": _iso(last_change.get(device.id)),
            "username": login.username if login else browser.username if browser else None,
            "platform": login.platform if login else None,
            "signed_out_at": _iso(login.signed_out_at) if login else None,
            "user_agent": browser.user_agent if browser else None,
            "actions": _actions(kind, device.enabled),
        })
    entry["devices"] = listed


def totals(libraries: list[dict]) -> dict:
    keys = ("projects", "documents", "review_cards", "notes", "stored_bytes", "devices", "web_sessions")
    summed = {key: sum(entry["stats"][key] for entry in libraries) for key in keys}
    return {"libraries": len(libraries), "people": sum(len(entry["people"]) for entry in libraries), **summed}


# ------------------------------------------------------------------ routes


class NewPerson(BaseModel):
    username: str = Field(max_length=64)
    # None: the answer carries a sign-in link with which the person chooses their own password.
    password: str | None = Field(default=None, max_length=1024)


class NewPassword(BaseModel):
    password: str = Field(max_length=1024)
    # Also sign out the apps signed in with this login (their devices disabled, as Sign out does).
    sign_out_apps: bool = False


class NewDevice(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    device_id: str | None = Field(default=None, max_length=128)


def register_server_admin_routes(app: FastAPI, *, settings: Settings,
                                 public_base_url: Callable[[Request], str]) -> None:
    """The routes of protocol/server-admin.md, answered only by the server's own Library with a token set."""
    from . import account_libraries
    from .app_sign_in import invite_link
    from .web_logins import (
        WebLoginError,
        check_new_password,
        close_sessions,
        issue_invite,
        normalize_username,
        set_password,
    )

    limiter = AuthFailureLimiter(max_failures=MAX_FAILURES, window_seconds=FAILURE_WINDOW_SECONDS,
                                 lockout_seconds=LOCKOUT_SECONDS)

    def admin(request: Request) -> ServerAdmin:
        expected = settings.admin_token_sha256
        if not expected or not getattr(app.state, "server_owner", True):
            raise refuse(404, "Not Found")
        client = request.client.host if request.client else "unknown"
        retry_after = limiter.retry_after(client)
        if retry_after is not None:
            raise refuse(429, TOO_MANY, {"Retry-After": str(retry_after)})
        token = bearer_token(request.headers.get("authorization"))
        if token is None or not hmac.compare_digest(token_hash(token), expected):
            lockout = limiter.record_failure(client)
            LOG.warning("Server admin: wrong admin token from %s", client)
            if lockout is not None:
                raise refuse(429, TOO_MANY, {"Retry-After": str(lockout)})
            raise refuse(401, "Wrong admin token", {"WWW-Authenticate": "Bearer"})
        return getattr(app.state, "server_admin", None) or own_library(app)

    def library_of(server: ServerAdmin, library_id: str) -> AdminLibrary:
        library = server.library(library_id)
        if library is None:
            raise refuse(404, "No such Library on this server")
        return library

    def login_of(session: Session, username: str) -> WebLogin:
        name = normalize_username(username)
        login = session.get(WebLogin, name) if name else None
        if login is None:
            raise refuse(404, "This Library has no such login")
        return login

    def device_of(session: Session, device_id: str) -> tuple[Device, str]:
        device = session.get(Device, device_id)
        if device is None:
            raise refuse(404, "This Library has no such device")
        signed_in, web = _kinds(session)
        kind = device_kind(device.id, signed_in, web)
        if kind == "server":
            raise refuse(409, "This is one of the server's own devices: it has no token to change")
        return device, kind

    def new_password(password: str) -> str:
        try:
            return check_new_password(password)
        except WebLoginError as error:
            raise refuse(422, str(error)) from error

    admin_dependency = Depends(admin)

    @app.get(PREFIX + "libraries", include_in_schema=False)
    def admin_libraries(server: ServerAdmin = admin_dependency) -> dict:
        listed = [library_summary(library) for library in server.libraries()]
        return {"libraries": listed, "totals": totals(listed), "can_add_people": server.can_add_people(),
                "server_time": datetime.now(UTC).isoformat()}

    @app.get(PREFIX + "libraries/{library_id}", include_in_schema=False)
    def admin_library(library_id: str, server: ServerAdmin = admin_dependency) -> dict:
        return library_summary(library_of(server, library_id), detail=True)

    @app.post(PREFIX + "people", status_code=201, include_in_schema=False)
    def admin_new_person(body: NewPerson, request: Request, server: ServerAdmin = admin_dependency) -> dict:
        username = normalize_username(body.username)
        if username is None:
            raise refuse(422, "A username has 3 to 32 characters: lowercase letters, digits, '.', '_' "
                         "or '-', starting with a letter or digit")
        password = new_password(body.password) if body.password is not None else None
        if not server.can_add_people():
            raise refuse(503, "This server makes no Libraries for new people "
                         f"({account_libraries.ACCOUNTS_ENV} is not set, or it serves one Library only)")
        holders = server.login_holders(username)
        if holders:
            raise refuse(409, f"The username {username} is taken")
        try:
            made = account_libraries.create(server.base, username)
            server.add_library(made)
        except account_libraries.AccountLibraryError as error:
            raise refuse(503, f"The Library could not be made: {error}") from error
        library = server.library(made.library_id)
        if library is None:
            raise refuse(503, "The new Library is not served yet; restart the server")
        invite = expires_at = None
        with library.session_factory() as session:
            claim = LibraryClaim(id=1, username=username, invitation_id=None, claimed_at=datetime.now(UTC))
            session.add(claim)
            if password is not None:
                set_password(session, username, password)
            else:
                invite, expires_at = issue_invite(session, username)
            session.commit()
        server.logins_changed()
        LOG.info("Server admin: made the Library %s for %s", made.library_id, username)
        return {"library_id": made.library_id, "username": username,
                "invite_link": invite_link(public_base_url(request), username, invite) if invite else None,
                "invite_expires_at": _iso(expires_at)}

    @app.post(PREFIX + "libraries/{library_id}/logins/{username}/password", include_in_schema=False)
    def admin_set_password(library_id: str, username: str, body: NewPassword,
                           server: ServerAdmin = admin_dependency) -> dict:
        library = library_of(server, library_id)
        password = new_password(body.password)
        with library.session_factory() as session:
            login = login_of(session, username)
            name = login.username
            set_password(session, name, password)
            # A link sent earlier would set another password: the one given here ends it.
            login.invite_hash = None
            login.invite_expires_at = None
            closed = close_sessions(session, name)
            signed_out = 0
            if body.sign_out_apps:
                devices = list(session.scalars(select(LoginDevice.device_id).where(
                    LoginDevice.username == name, LoginDevice.signed_out_at.is_(None))))
                if devices:
                    session.execute(update(LoginDevice).where(LoginDevice.device_id.in_(devices))
                                    .values(signed_out_at=datetime.now(UTC))
                                    .execution_options(synchronize_session=False))
                    disable = (update(Device).where(Device.id.in_(devices), Device.enabled.is_(True))
                               .values(enabled=False).execution_options(synchronize_session=False))
                    result = session.execute(disable)
                    signed_out = result.rowcount or 0
            session.commit()
        server.logins_changed()
        LOG.info("Server admin: new password for %s in the Library %s", name, library_id)
        return {"username": name, "web_sessions_closed": closed, "apps_signed_out": signed_out}

    @app.post(PREFIX + "libraries/{library_id}/logins/{username}/invite", include_in_schema=False)
    def admin_sign_in_link(library_id: str, username: str, request: Request,
                           server: ServerAdmin = admin_dependency) -> dict:
        library = library_of(server, library_id)
        with library.session_factory() as session:
            name = login_of(session, username).username
            invite, expires_at = issue_invite(session, name)
            session.commit()
        server.logins_changed()
        LOG.info("Server admin: new sign-in link for %s in the Library %s", name, library_id)
        return {"username": name, "invite_link": invite_link(public_base_url(request), name, invite),
                "invite_expires_at": _iso(expires_at)}

    @app.post(PREFIX + "libraries/{library_id}/devices", status_code=201, include_in_schema=False)
    def admin_new_device(library_id: str, body: NewDevice, server: ServerAdmin = admin_dependency) -> dict:
        library = library_of(server, library_id)
        device_id = body.device_id.strip() if body.device_id else f"admin-{secrets.token_hex(4)}"
        if not DEVICE_ID.fullmatch(device_id) or is_internal(device_id):
            raise refuse(422, "A device ID has 1 to 128 letters, digits, '.', '_' or '-' "
                         "and is not one of the server's own")
        with library.session_factory() as session:
            if session.get(Device, device_id) is not None:
                raise refuse(409, f"This Library already has the device {device_id}")
            token = create_device(session, device_id, body.name.strip() or device_id)
        server.tokens_changed()
        LOG.info("Server admin: new device %s in the Library %s", device_id, library_id)
        return {"device_id": device_id, "name": body.name.strip() or device_id, "token": token}

    @app.post(PREFIX + "libraries/{library_id}/devices/{device_id}/rotate", include_in_schema=False)
    def admin_rotate_device(library_id: str, device_id: str, server: ServerAdmin = admin_dependency) -> dict:
        library = library_of(server, library_id)
        with library.session_factory() as session:
            device, kind = device_of(session, device_id)
            if kind != "token":
                raise refuse(409, "A signed-in app or browser gets its token by signing in; "
                             "revoke it instead")
            token = generate_token()
            device.token_hash = token_hash(token)
            device.enabled = True
            session.commit()
        server.tokens_changed()
        LOG.info("Server admin: new token for the device %s in the Library %s", device_id, library_id)
        return {"device_id": device_id, "token": token}

    def set_enabled(library_id: str, device_id: str, server: ServerAdmin, enabled: bool) -> Response:
        library = library_of(server, library_id)
        with library.session_factory() as session:
            device, _kind = device_of(session, device_id)
            device.enabled = enabled
            session.commit()
        if enabled:
            server.tokens_changed()
        LOG.info("Server admin: %s the device %s in the Library %s", "enabled" if enabled else "revoked",
                 device_id, library_id)
        return Response(status_code=204)

    @app.post(PREFIX + "libraries/{library_id}/devices/{device_id}/revoke", include_in_schema=False)
    def admin_revoke_device(library_id: str, device_id: str,
                            server: ServerAdmin = admin_dependency) -> Response:
        return set_enabled(library_id, device_id, server, False)

    @app.post(PREFIX + "libraries/{library_id}/devices/{device_id}/enable", include_in_schema=False)
    def admin_enable_device(library_id: str, device_id: str,
                            server: ServerAdmin = admin_dependency) -> Response:
        return set_enabled(library_id, device_id, server, True)

# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Sharing a Project from the apps (protocol/project-links.md 14, capability project_sharing_v1).

An owner's device shares a Project of its own Library with another person's login, lists the
Project's shares and invitations, and stops a share. A person without a Thoughts account gets an
invitation instead: a link with a secret, which the owner sends from their own email app (the
server sends no email). Opening the link, the person chooses a username and password; that creates
their login in a spare Library the server's admin prepared beforehand
(deploy/fedora/create-library.sh NAME --spare), which the first accepted invitation takes, and
shares the Project with it as thoughts-admin share-project does (9.1).

The service spans Libraries, so it lives in the router's process beside the link service
(multi_library.LibraryRouter); a single-Library server has none and the routes answer
sharing_unavailable.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from .models import Device, LibraryClaim, ProjectLink, ProjectShareInvitation, WebLogin
from .project_links import (
    LIVE,
    MEMBER_LIMIT,
    OWNER,
    LibraryHandle,
    ProjectLinkError,
    _resolve_project,
    _usernames,
    end_link,
    listing,
    share_project,
)

CAPABILITY = "project_sharing_v1"
# Since 29 Nov 2026 the owner shares one Project with several people at once and invites several
# (protocol/project-links.md 16); before, a second share or invitation was refused.
MANY_CAPABILITY = "project_sharing_many_v1"
INVITATION_DAYS = 14
SPARE_PREFIX = "spare-"
PENDING, ACCEPTED, CANCELLED = "pending", "accepted", "cancelled"
EMAIL = re.compile(r"^[^@\s<>\"',;:()\[\]\\]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
TOKEN = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
NO_STORE = {"Cache-Control": "no-store"}
# What a refusal of thoughts-admin share-project answers here (protocol/project-links.md 9.1).
LINK_STATUS = {
    "project_link_unknown_member": 404,
    "project_link_unknown_project": 404,
    "project_link_not_found": 404,
    "project_link_exists": 409,
    "project_link_limit": 409,
    "project_link_collision": 409,
    "project_link_sandbox_off": 409,
    "project_link_unknown_library": 409,
}


class SharingError(ValueError):
    """A refused request; ``error_code`` names the reason for the apps."""

    def __init__(self, error_code: str, message: str, status: int = 422, **details):
        super().__init__(message)
        self.error_code = error_code
        self.status = status
        self.details = details

    @classmethod
    def from_link(cls, error: ProjectLinkError) -> SharingError:
        body = error.as_dict()
        details = {key: value for key, value in body.items() if key not in {"error_code", "detail", "message"}}
        return cls(error.error_code, str(error), LINK_STATUS.get(error.error_code, 422), **details)


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    return _aware(value).isoformat().replace("+00:00", "Z") if value else None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def normalize_email(text: object) -> str | None:
    if not isinstance(text, str):
        return None
    email = text.strip()
    return email if len(email) <= 320 and EMAIL.fullmatch(email) else None


def _has_tables(handle: LibraryHandle) -> bool:
    with handle.session() as session:
        tables = set(inspect(session.connection()).get_table_names())
    return {"project_share_invitations", "library_claims", "web_logins"} <= tables


class ProjectSharing:
    """The owner's and the invited person's actions; one per router process."""

    def __init__(self, handles: dict[str, LibraryHandle], request_builds: bool = True, base=None,
                 add_library: Callable | None = None, logins_changed: Callable[[], None] | None = None):
        """``base``: the default Library's settings; ``add_library(settings)`` makes the router serve a
        Library made here (multi_library.LibraryRouter.add_library_from_thread). Without them an
        invited person can join only into a prepared spare."""
        self.handles = handles
        self.request_builds = request_builds
        self.base = base
        self.add_library = add_library
        # Called once a person's login exists: the router finds the new username at their first sign-in.
        self.logins_changed = logins_changed
        # One acceptance at a time in this process; a spare is also taken by a unique row in its
        # own database, so two processes never give one spare to two people.
        self._accepting = threading.Lock()

    def _owner(self, library: str) -> LibraryHandle:
        handle = self.handles.get(library)
        if handle is None:
            raise SharingError("sharing_unavailable", "This Library cannot share Projects", 404)
        return handle

    def _inviter(self, library: str) -> str:
        names = _usernames(self.handles[library])
        return names[0] if len(names) == 1 else library

    def _known_account(self, session, address: str) -> str | None:
        """The username that accepted an earlier invitation of this Library to ``address``, while it exists."""
        names = session.scalars(
            select(ProjectShareInvitation.accepted_username)
            .where(ProjectShareInvitation.status == ACCEPTED, ProjectShareInvitation.accepted_username.is_not(None))
            .where(ProjectShareInvitation.email.ilike(address))
            .order_by(ProjectShareInvitation.accepted_at.desc())
        )
        for name in names:
            if any(name in _usernames(handle) for handle in self.handles.values()):
                return name
        return None

    # ------------------------------------------------------------------ the owner's device

    def shares(self, library: str, project: str) -> dict:
        """The Project's live shares and its pending invitations."""
        owner = self._owner(library)
        now = _now()
        with owner.session() as session:
            try:
                value = _resolve_project(session, owner.store, project)
            except ProjectLinkError as error:
                raise SharingError.from_link(error) from error
            replica = session.scalar(select(ProjectLink).where(
                ProjectLink.project_id == value["id"], ProjectLink.role != OWNER, ProjectLink.status.in_(LIVE)))
            links = [link for link in listing(session)["links"]
                     if link["project_id"] == value["id"] and link["role"] == OWNER and link["status"] in LIVE]
            invitations = [
                self._record(row) for row in session.scalars(
                    select(ProjectShareInvitation)
                    .where(ProjectShareInvitation.project_id == value["id"], ProjectShareInvitation.status == PENDING)
                    .order_by(ProjectShareInvitation.created_at))
                if _aware(row.expires_at) > now
            ]
        return {"schema_version": 1, "project_id": value["id"], "name": value["name"],
                "shared_with_you_by": replica.owner_username if replica is not None else None,
                "also_shared_with": self._others(replica) if replica is not None else [],
                "shares": [{"link_id": link["link_id"], "username": link["peer_username"], "status": link["status"],
                            "created_at": link["created_at"], "last_synced_at": link["last_synced_at"],
                            "last_error": link["last_error"]} for link in links],
                "invitations": invitations, "spare_libraries": self._room_answer(),
                "people": self._people(owner, value["id"], {link["peer_username"] for link in links})}

    def _others(self, replica: ProjectLink) -> list[str]:
        """For a replica: the other people its owner shares the Project with (16), as the owner's Library
        lists them; empty when that Library is not served here."""
        owner = self.handles.get(replica.owner_library_id)
        if owner is None:
            return []
        with owner.session() as session:
            return [link.member_username for link in session.scalars(
                select(ProjectLink).where(ProjectLink.project_id == replica.project_id, ProjectLink.role == OWNER,
                                          ProjectLink.status.in_(LIVE)).order_by(ProjectLink.created_at, ProjectLink.id))
                    if link.id != replica.id and link.member_username]

    def _people(self, owner: LibraryHandle, project_id: str, sharing: set[str]) -> list[dict]:
        """The people this Library shared a Project with before, or who joined from its invitations, whose
        account still exists and who do not have this Project now: one tap shares with them (14.1)."""
        found: dict[str, dict] = {}
        with owner.session() as session:
            for link in session.scalars(select(ProjectLink).where(ProjectLink.role == OWNER).order_by(ProjectLink.created_at.desc())):
                if link.member_username and link.member_username not in found:
                    found[link.member_username] = {"username": link.member_username, "email": None}
            for row in session.scalars(select(ProjectShareInvitation).where(
                    ProjectShareInvitation.status == ACCEPTED, ProjectShareInvitation.accepted_username.is_not(None))
                    .order_by(ProjectShareInvitation.accepted_at.desc())):
                entry = found.setdefault(row.accepted_username, {"username": row.accepted_username, "email": None})
                entry["email"] = entry["email"] or row.email
        existing = set()
        for handle in self.handles.values():
            existing.update(_usernames(handle))
        return [person for name, person in found.items() if name in existing and name not in sharing]

    def share(self, library: str, project: str, username: str) -> dict:
        """Share the Project with the Library that holds ``username`` (9.1)."""
        self._owner(library)
        try:
            report = share_project(self.handles, project, owner_library=library, member_username=username,
                                   request_builds=self.request_builds)
        except ProjectLinkError as error:
            raise SharingError.from_link(error) from error
        return {"state": "shared", "link_id": report["link_id"], "project_id": report["project_id"],
                "name": report["name"], "username": report["member_username"]}

    def unshare(self, library: str, link_id: str) -> dict:
        """Stop a share (9.2, revoke): the other person keeps a copy that no longer follows."""
        owner = self._owner(library)
        with owner.session() as session:
            row = session.get(ProjectLink, link_id)
            if row is None or row.role != OWNER or row.status not in LIVE:
                raise SharingError("project_link_not_found", "This Library shares no Project under that link", 404)
            member_library = row.member_library_id
        member = self.handles.get(member_library)
        if member is None:
            raise SharingError("project_link_unknown_library", f"No enabled Library {member_library!r}", 409)
        return {"state": "stopped", **end_link(owner, member, link_id, "revoke")}

    def invite(self, library: str, device_id: str, project: str, email: str, base_url: str) -> dict:
        """An invitation for a person without an account; its link is answered once and never stored."""
        owner = self._owner(library)
        address = normalize_email(email)
        if address is None:
            raise SharingError("invalid_email", "Give the person's email address, e.g. name@example.org")
        token = secrets.token_urlsafe(32)
        now = _now()
        inviter = self._inviter(library)
        with owner.session() as session:
            try:
                value = _resolve_project(session, owner.store, project)
            except ProjectLinkError as error:
                raise SharingError.from_link(error) from error
            replica = session.scalar(select(ProjectLink).where(
                ProjectLink.project_id == value["id"], ProjectLink.role != OWNER, ProjectLink.status.in_(LIVE)))
            if replica is not None:
                raise SharingError("project_link_exists", f"This Project was shared with you by {replica.owner_username}; "
                                   "only they can share it with others", 409)
            # Someone who joined from an earlier invitation of this Library has an account: share with it
            # (refused as any share is when the Project is shared with that person already).
            known = self._known_account(session, address)
            if known is not None:
                session.rollback()
                return {**self.share(library, project, known), "invited_email": address}
            # Several people at once (16): an invitation to another address is made beside the pending ones;
            # a new invitation to the same address replaces the older one (its link stops working).
            shared = session.scalars(select(ProjectLink.id).where(
                ProjectLink.project_id == value["id"], ProjectLink.role == OWNER, ProjectLink.status.in_(LIVE))).all()
            waiting = 0
            for older in session.scalars(select(ProjectShareInvitation).where(
                    ProjectShareInvitation.project_id == value["id"], ProjectShareInvitation.status == PENDING)):
                if older.email.casefold() == address.casefold():
                    older.status = CANCELLED
                elif _aware(older.expires_at) > now:
                    waiting += 1
            if len(shared) + waiting >= MEMBER_LIMIT:
                raise SharingError("project_link_limit", f"This Project is shared with or waiting for {len(shared) + waiting} "
                                   "people, as many as one Project can be shared with. Stop sharing it with someone, or "
                                   "withdraw an invitation, first.", 409)
            row = ProjectShareInvitation(
                id=str(uuid.uuid4()), token_hash=token_hash(token), project_id=value["id"], project_name=value["name"],
                email=address, inviter=inviter, created_by_device=device_id, status=PENDING, created_at=now,
                expires_at=now + timedelta(days=INVITATION_DAYS))
            session.add(row)
            session.commit()
            record = self._record(row)
        link = base_url.rstrip("/") + "/app/join.html#" + token
        expires = now + timedelta(days=INVITATION_DAYS)
        subject = f"{inviter} shared “{value['name']}” with you on Thoughts"
        body = (f"Hi,\n\n{inviter} shared the Project “{value['name']}” with you on Thoughts.\n\n"
                f"Open this link to make your Thoughts account and see it:\n{link}\n\n"
                f"The link works once, until {expires:%d %B %Y}.\n")
        return {"state": "invited", "invitation": record, "invite_url": link,
                "email": {"to": address, "subject": subject, "body": body},
                "spare_libraries": self._room_answer()}

    def cancel(self, library: str, invitation_id: str) -> dict:
        owner = self._owner(library)
        with owner.session() as session:
            row = session.get(ProjectShareInvitation, invitation_id)
            if row is None or row.status != PENDING:
                raise SharingError("invitation_not_found", "No pending invitation with that ID", 404)
            row.status = CANCELLED
            session.commit()
        return {"state": "cancelled", "invitation_id": invitation_id}

    def _room_answer(self) -> int:
        """``spare_libraries`` of the answers: a large number when the server makes Libraries itself."""
        room = self.room()
        return 1000 if room is None else room

    @staticmethod
    def _record(row: ProjectShareInvitation) -> dict:
        return {"invitation_id": row.id, "email": row.email, "status": row.status, "created_at": _iso(row.created_at),
                "expires_at": _iso(row.expires_at), "accepted_username": row.accepted_username}

    # ------------------------------------------------------------------ the invited person

    def can_make_libraries(self) -> bool:
        from . import account_libraries

        return self.base is not None and self.add_library is not None and account_libraries.available()

    def room(self) -> int | None:
        """How many more people can join: None when there is no limit (the server makes their Library)."""
        return None if self.can_make_libraries() else len(self.free_spares())

    def free_spares(self) -> list[str]:
        """Prepared spare Libraries nobody has taken yet."""
        free = []
        for library, handle in sorted(self.handles.items()):
            if not library.startswith(SPARE_PREFIX) or not _has_tables(handle):
                continue
            with handle.session() as session:
                if session.get(LibraryClaim, 1) is None and session.scalar(select(WebLogin.username).limit(1)) is None:
                    free.append(library)
        return free

    def _find(self, token: str) -> tuple[str, ProjectShareInvitation] | None:
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            return None
        digest = token_hash(token)
        for library, handle in self.handles.items():
            if not _has_tables(handle):
                continue
            with handle.session() as session:
                row = session.scalar(select(ProjectShareInvitation).where(ProjectShareInvitation.token_hash == digest))
                if row is not None:
                    session.expunge(row)
                    return library, row
        return None

    def invitation(self, token: str) -> dict:
        """What the join page shows before the person chooses a login."""
        found = self._find(token)
        if found is None:
            raise SharingError("invitation_not_found", "This invitation link is not valid. Ask for a new one.", 404)
        _, row = found
        state = row.status
        if state == PENDING and _aware(row.expires_at) <= _now():
            state = "expired"
        return {"state": state, "project_name": row.project_name, "inviter": row.inviter,
                "expires_at": _iso(row.expires_at), "accepted_username": row.accepted_username}

    def accept(self, token: str, username: str, password: str, existing: bool = False) -> dict:
        """Make the person's login in a spare Library, then share the Project with it; with ``existing``,
        sign in to the person's account instead and share the Project with it (14.4)."""
        from .web_logins import WebLoginError, check_new_password, normalize_username, set_password

        with self._accepting:
            found = self._find(token)
            if found is None:
                raise SharingError("invitation_not_found", "This invitation link is not valid. Ask for a new one.", 404)
            owner_library, row = found
            if row.status != PENDING:
                raise SharingError("invitation_used", "This invitation was already used or withdrawn. Ask for a new one.", 409)
            if _aware(row.expires_at) <= _now():
                raise SharingError("invitation_expired", "This invitation has expired. Ask for a new one.", 410)
            if existing:
                return self._accept_into_account(owner_library, row, username, password)
            name = normalize_username(username)
            if name is None:
                raise SharingError("invalid_username", "A username has 3 to 32 lowercase letters, digits, '.', '_' or '-', "
                                                       "starting with a letter or digit.")
            try:
                check_new_password(password)
            except WebLoginError as error:
                raise SharingError("invalid_password", str(error)) from error
            if any(name in _usernames(handle) for handle in self.handles.values()):
                raise SharingError("username_taken", f"The username {name} is taken. Choose another.", 409)
            member_library = None
            for spare in self.free_spares():
                with self.handles[spare].session() as session:
                    try:
                        session.add(LibraryClaim(id=1, username=name, invitation_id=row.id, claimed_at=_now()))
                        set_password(session, name, password)
                        session.commit()
                    except IntegrityError:
                        session.rollback()
                        continue
                member_library = spare
                break
            if member_library is None and self.can_make_libraries():
                member_library = self._make_library(name, password, row.id)
            if member_library is not None and self.logins_changed is not None:
                self.logins_changed()
            if member_library is None:
                raise SharingError("no_spare_library", "The server has no room for a new account right now. Tell "
                                   f"{row.inviter}: the server's admin prepares more with create-library.sh --spare.", 503)
            link_id, problem = None, None
            try:
                link_id = self._share_for(owner_library, row.project_id, name)
            except ProjectLinkError as error:
                problem = str(error)
            with self.handles[owner_library].session() as session:
                stored = session.get(ProjectShareInvitation, row.id)
                stored.status = ACCEPTED
                stored.accepted_at = _now()
                stored.accepted_username = name
                stored.member_library_id = member_library
                stored.link_id = link_id
                stored.share_error = problem
                session.commit()
        return {"state": "joined", "username": name, "project_name": row.project_name, "inviter": row.inviter,
                "shared": link_id is not None, "share_error": problem}

    def _accept_into_account(self, owner_library: str, row: ProjectShareInvitation, username: str, password: str) -> dict:
        """The invited person already has an account: their username and password add the Project to it."""
        from .web_logins import PasswordChecksBusy, authenticate_login, normalize_username

        name = normalize_username(username)
        member_library = None
        if name is not None and isinstance(password, str) and password:
            member_library = next((library for library, handle in sorted(self.handles.items())
                                   if name in _usernames(handle)), None)
        login = None
        if member_library is not None:
            try:
                with self.handles[member_library].session() as session:
                    login = authenticate_login(session, name, password)
            except PasswordChecksBusy as error:
                raise SharingError("sign_in_busy", "The server is busy. Try again in a moment.", 503) from error
        if login is None:
            raise SharingError("sign_in_failed", "The username or password is not right.", 401)
        if member_library == owner_library:
            raise SharingError("own_project", f"{row.project_name} is already in your Library.", 409)
        try:
            link_id = self._share_for(owner_library, row.project_id, name)
        except ProjectLinkError as error:
            raise SharingError.from_link(error) from error
        with self.handles[owner_library].session() as session:
            stored = session.get(ProjectShareInvitation, row.id)
            stored.status = ACCEPTED
            stored.accepted_at = _now()
            stored.accepted_username = name
            stored.member_library_id = member_library
            stored.link_id = link_id
            stored.share_error = None
            session.commit()
        return {"state": "joined", "username": name, "project_name": row.project_name, "inviter": row.inviter,
                "shared": True, "share_error": None, "existing_account": True}


    def _share_for(self, owner_library: str, project_id: str, name: str) -> str:
        """Share the invitation's Project with ``name``: the link's ID. A Project the owner shares with that
        person already (two invitations to two of their addresses) counts as shared."""
        try:
            return share_project(self.handles, project_id, owner_library=owner_library, member_username=name,
                                 request_builds=self.request_builds)["link_id"]
        except ProjectLinkError as error:
            if error.error_code == "project_link_exists" and error.details.get("member_username") == name:
                return error.details["link_id"]
            raise

    def _make_library(self, name: str, password: str, invitation_id: str) -> str:
        """A new Library for the person (account_libraries), served at once, with their login in it."""
        from . import account_libraries
        from .web_logins import set_password

        try:
            settings = account_libraries.create(self.base, name)
            self.add_library(settings)
        except account_libraries.AccountLibraryError as error:
            raise SharingError("library_not_made", f"Your account could not be made: {error}", 503) from error
        handle = self.handles.get(settings.library_id)
        if handle is None:
            raise SharingError("library_not_made", "Your account could not be made: the new Library is not served", 503)
        with handle.session() as session:
            session.add(LibraryClaim(id=1, username=name, invitation_id=invitation_id, claimed_at=_now()))
            set_password(session, name, password)
            session.commit()
        return settings.library_id


# ------------------------------------------------------------------ routes


class ShareRequest(BaseModel):
    project_id: str
    username: str | None = None
    email: str | None = None


class AcceptRequest(BaseModel):
    username: str
    password: str


def register_project_sharing_routes(
    app: FastAPI,
    *,
    current_device: Callable,
    sign_in_limits: Callable[[Request, str | None], None],
    record_failure: Callable[..., None],
    public_base_url: Callable[[Request], str],
    library_id: str,
) -> None:
    """The routes of 11. ``app.state.project_sharing`` is the router's ProjectSharing, or absent."""

    def service(request: Request) -> ProjectSharing:
        sharing = getattr(request.app.state, "project_sharing", None)
        if sharing is None:
            raise SharingError("sharing_unavailable", "This server cannot share Projects between people", 404)
        return sharing

    def answer(call: Callable[[], dict], status: int = 200) -> JSONResponse:
        try:
            return JSONResponse(call(), status_code=status, headers=NO_STORE)
        except SharingError as error:
            return JSONResponse({"detail": str(error), "error_code": error.error_code, **error.details},
                                status_code=error.status, headers=NO_STORE)

    @app.get("/v1/project-shares", tags=["sharing"])
    def project_shares(project_id: str, request: Request, _device: Device = Depends(current_device)) -> JSONResponse:
        """A Project's shares and pending invitations (protocol/project-links.md 14.1)."""
        return answer(lambda: service(request).shares(library_id, project_id))

    @app.post("/v1/project-shares", tags=["sharing"])
    def share_with(body: ShareRequest, request: Request, device: Device = Depends(current_device)) -> JSONResponse:
        """Share a Project with a username, or invite an email address (14.2)."""
        if (body.username is None) == (body.email is None):
            raise HTTPException(status_code=422, detail="Send either username or email")
        if body.username is not None:
            return answer(lambda: service(request).share(library_id, body.project_id, body.username))
        return answer(lambda: service(request).invite(library_id, device.id, body.project_id, body.email,
                                                      public_base_url(request)))

    @app.delete("/v1/project-shares/{link_id}", tags=["sharing"])
    def stop_sharing(link_id: str, request: Request, _device: Device = Depends(current_device)) -> JSONResponse:
        """Stop a share; the other person keeps a copy that no longer follows (14.3)."""
        return answer(lambda: service(request).unshare(library_id, link_id))

    @app.delete("/v1/project-invitations/{invitation_id}", tags=["sharing"])
    def withdraw_invitation(invitation_id: str, request: Request, _device: Device = Depends(current_device)) -> JSONResponse:
        return answer(lambda: service(request).cancel(library_id, invitation_id))

    @app.post("/v1/project-invitations/lookup", tags=["sharing"])
    def look_up_invitation(body: dict, request: Request) -> JSONResponse:
        """The join page: what an invitation is for (no account needed; the secret is in the body)."""
        sign_in_limits(request, None)
        token = body.get("token") if isinstance(body, dict) else None
        try:
            return JSONResponse(service(request).invitation(token), headers=NO_STORE)
        except SharingError as error:
            if error.error_code == "invitation_not_found":
                record_failure(request)
            return JSONResponse({"detail": str(error), "error_code": error.error_code}, status_code=error.status,
                                headers=NO_STORE)

    @app.post("/v1/project-invitations/accept", tags=["sharing"])
    def accept_invitation(body: dict, request: Request) -> JSONResponse:
        """The join page: make the person's account, or sign in to theirs, and share the Project (14.4)."""
        if not isinstance(body, dict):
            raise HTTPException(status_code=422, detail="Send token, username and password")
        existing = body.get("existing") is True
        # Signing in to an existing account counts like any sign-in: per address and per username.
        from .web_logins import normalize_username

        account = normalize_username(body.get("username")) if existing else None
        sign_in_limits(request, account)
        try:
            return JSONResponse(service(request).accept(body.get("token"), body.get("username"), body.get("password"),
                                                        existing=existing),
                                headers=NO_STORE)
        except SharingError as error:
            if error.error_code == "invitation_not_found":
                record_failure(request)
            elif error.error_code == "sign_in_failed":
                record_failure(request, account)
            return JSONResponse({"detail": str(error), "error_code": error.error_code}, status_code=error.status,
                                headers=NO_STORE)

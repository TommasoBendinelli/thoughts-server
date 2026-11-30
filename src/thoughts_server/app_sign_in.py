# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Apps sign in with a username and password, invites, and the list of signed-in devices.

protocol/app-sign-in.md. ``POST /v1/apps/sign-in`` checks a login exactly as ``POST /v1/web/login``
does (web_logins: the same scrypt work, the same limits) and gives the app its own devices: ``app``,
and for a desktop also ``source_sync``, each recorded in ``login_devices``. Their tokens are answered
once and never stored. ``POST /v1/apps/invites`` gives a login an invite, ``GET /v1/apps/devices``
lists the signed-in apps and open web sessions, and ``POST /v1/apps/devices/{id}/sign-out`` disables
one.
"""
from __future__ import annotations

import secrets
import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import web_logins
from .auth import generate_token, token_hash
from .models import Device, LoginDevice, WebLogin, WebSession

CAPABILITY = "app_sign_in_v1"
SIGN_IN_PATH = "/v1/apps/sign-in"
PLATFORMS = ("macos", "windows", "linux", "android", "ios")
DESKTOP_PLATFORMS = frozenset({"macos", "windows", "linux"})
DEVICE_NAME_LENGTH = 64
SOURCE_SYNC_SUFFIX = " (source sync)"
# Characters a device name may not contain: control characters, surrogates, private use, line and
# paragraph separators, and the bidirectional controls that could make a name in a list read as
# another one. Zero-width joiners stay: emoji sequences use them.
_REFUSED_CATEGORIES = frozenset({"Cc", "Cs", "Co", "Zl", "Zp"})
_BIDI_CONTROLS = frozenset(
    "؜‎‏‪‫‬‭‮⁦⁧⁨⁩"
)
NO_STORE = {"Cache-Control": "no-store"}


class AppSignInRequest(BaseModel):
    username: str | None = Field(default=None, max_length=64)
    password: str | None = Field(default=None, max_length=web_logins.MAX_PASSWORD_LENGTH)
    invite: str | None = Field(default=None, max_length=128)
    new_password: str | None = Field(default=None, max_length=web_logins.MAX_PASSWORD_LENGTH)
    device_name: str | None = Field(default=None, max_length=256)
    platform: str | None = Field(default=None, max_length=16)


class InviteRequest(BaseModel):
    username: str = Field(max_length=64)


def device_name(text: object) -> str:
    """The device name as shown in device lists; ValueError (a safe detail) when it is not one."""
    if not isinstance(text, str):
        raise ValueError("device_name is required")
    name = text.strip()
    if not 1 <= len(name) <= DEVICE_NAME_LENGTH:
        raise ValueError(f"device_name has 1 to {DEVICE_NAME_LENGTH} characters")
    if any(unicodedata.category(character) in _REFUSED_CATEGORIES or character in _BIDI_CONTROLS
           for character in name):
        raise ValueError("device_name may not contain control characters")
    return name


def request_problem(body: AppSignInRequest) -> str | None:
    """Why the fields of a sign-in cannot be checked (a 422 detail naming the field), else None."""
    if body.username is None:
        return "username is required"
    if web_logins.normalize_username(body.username) is None:
        return f"username: {web_logins.USERNAME_RULE}"
    if body.platform not in PLATFORMS:
        return "platform is one of " + ", ".join(PLATFORMS)
    try:
        device_name(body.device_name)
    except ValueError as error:
        return str(error)
    return web_logins.credentials_problem(body.password, body.invite, body.new_password)


def _new_device_id(session: Session, prefix: str) -> str:
    while True:
        candidate = f"{prefix}-{secrets.token_hex(8)}"
        if session.get(Device, candidate) is None:
            return candidate


def sign_in_devices(session: Session, login: WebLogin, platform: str, name: str) -> dict[str, dict[str, str]]:
    """The devices an app gets by signing in, with their tokens (shown once); commits."""
    now = datetime.now(UTC)
    kinds = [("app", platform, name)]
    if platform in DESKTOP_PLATFORMS:
        kinds.append(("source_sync", f"{platform}-sync", name + SOURCE_SYNC_SUFFIX))
    answer: dict[str, dict[str, str]] = {}
    app_device_id = None
    for kind, prefix, device_label in kinds:
        token = generate_token()
        device = Device(id=_new_device_id(session, prefix), name=device_label, token_hash=token_hash(token),
                        enabled=True, created_at=now)
        session.add(device)
        session.flush()
        session.add(LoginDevice(device_id=device.id, username=login.username, kind=kind, platform=platform,
                                name=device_label, created_at=now, app_device_id=app_device_id))
        if kind == "app":
            app_device_id = device.id
        answer[kind] = {"device_id": device.id, "token": token}
    login.last_login_at = now
    session.commit()
    return answer


def _rfc3339(value: datetime | None) -> str | None:
    if value is None:
        return None
    normalized = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return normalized.isoformat().replace("+00:00", "Z")


def listed_devices(session: Session) -> list[dict]:
    """Signed-in apps and open web sessions of the Library, newest first (without ``current``).

    A source_sync device goes with its app and is not listed; devices given out as tokens, signed out
    or disabled are not listed either.
    """
    entries = []
    apps = session.execute(
        select(LoginDevice)
        .join(Device, Device.id == LoginDevice.device_id)
        .where(LoginDevice.kind == "app", LoginDevice.signed_out_at.is_(None), Device.enabled.is_(True))
    ).scalars()
    for row in apps:
        entries.append({"device_id": row.device_id, "name": row.name, "platform": row.platform, "kind": "app",
                        "username": row.username, "created_at": row.created_at})
    now = datetime.now(UTC)
    webs = session.execute(
        select(WebSession, Device.name)
        .join(Device, Device.id == WebSession.device_id)
        .where(Device.enabled.is_(True))
    ).all()
    for opened, label in webs:
        if web_logins.session_expired(opened, now):
            continue
        entries.append({"device_id": opened.device_id, "name": label, "platform": "web", "kind": "web",
                        "username": opened.username, "created_at": opened.created_at})
    entries.sort(key=lambda entry: (_aware(entry["created_at"]), entry["device_id"]), reverse=True)
    return [
        {**entry, "created_at": _rfc3339(entry["created_at"]),
         # No request records when a device was last seen: a write per request is not worth it.
         "last_seen_at": None, "signed_out_at": None}
        for entry in entries
    ]


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def current_listed_id(session: Session, asker: Device) -> str:
    """The listed device that stands for ``asker``: its app for a source_sync device, else itself."""
    row = session.get(LoginDevice, asker.id)
    if row is not None and row.kind == "source_sync" and row.app_device_id:
        return row.app_device_id
    return asker.id


class SignOutRefused(PermissionError):
    pass


def sign_out(session: Session, asker: Device, device_id: str) -> bool:
    """Disable a listed device (with its source_sync device); False when it is not listed.

    Allowed for a device of the Library that is not a web session, for a web session of the same
    login, and for a device on itself; otherwise SignOutRefused. Commits.
    """
    listed = {entry["device_id"]: entry for entry in listed_devices(session)}
    target = listed.get(device_id)
    if target is None:
        return False
    if asker.id != device_id:
        opened = web_logins.session_of(session, asker)
        if opened is not None and opened.username != target["username"]:
            raise SignOutRefused("A web session signs out only the devices of its own login")
    now = datetime.now(UTC)
    devices = [device_id]
    if target["kind"] == "app":
        devices += list(session.scalars(
            select(LoginDevice.device_id).where(LoginDevice.app_device_id == device_id)
        ))
        session.execute(
            update(LoginDevice).where(LoginDevice.device_id.in_(devices)).values(signed_out_at=now)
            .execution_options(synchronize_session=False)
        )
    session.execute(
        update(Device).where(Device.id.in_(devices)).values(enabled=False)
        .execution_options(synchronize_session=False)
    )
    session.commit()
    return True


def invite_link(base_url: str, username: str, invite: str) -> str:
    """The connect page's address with the invite in its fragment (never sent to the server)."""
    fragment = urlencode({"server": base_url, "username": username, "invite": invite})
    return f"{base_url}/app/connect.html#{fragment}"


def register_app_sign_in_routes(
    app: FastAPI,
    *,
    session_dependency: Callable,
    current_device: Callable,
    sign_in_limits: Callable[[Request, str | None], None],
    checked_sign_in: Callable[[Request, Session, str | None, str | None, str | None, str | None], WebLogin],
    public_base_url: Callable[[Request], str],
    library: Callable[[], dict[str, str]],
) -> None:
    """Add the ``/v1/apps`` routes. ``sign_in_limits`` and ``checked_sign_in`` are the web login's:
    the first raises 429 for a locked-out address or username, the second checks a password or invite
    within the same limits and answers the login or raises the HTTPException (401, 429, 503) to send.
    """

    @app.post(SIGN_IN_PATH, tags=["apps"])
    def app_sign_in(
        body: AppSignInRequest,
        request: Request,
        session: Session = Depends(session_dependency),
    ) -> JSONResponse:
        """Sign an app in with a password, or an invite and a new password (protocol/app-sign-in.md 1)."""
        username = web_logins.normalize_username(body.username)
        # A locked-out address or username hears that first, as for every sign-in; a refused field
        # is no guess at a password and is not counted.
        sign_in_limits(request, username)
        problem = request_problem(body)
        if problem is not None:
            raise HTTPException(status_code=422, detail=problem)
        login = checked_sign_in(request, session, username, body.password, body.invite, body.new_password)
        devices = sign_in_devices(session, login, body.platform, device_name(body.device_name))
        request.state.device_id = devices["app"]["device_id"]
        return JSONResponse(
            {"username": login.username, "library": library(), "devices": devices},
            headers=NO_STORE,
        )

    @app.post("/v1/apps/invites", tags=["apps"])
    def create_invite(
        body: InviteRequest,
        request: Request,
        device: Device = Depends(current_device),
        session: Session = Depends(session_dependency),
    ) -> JSONResponse:
        """Give a login an invite, creating the login if needed (protocol/app-sign-in.md 2)."""
        if web_logins.session_of(session, device) is not None:
            raise HTTPException(status_code=403, detail="A web session cannot create invites")
        username = web_logins.normalize_username(body.username)
        if username is None:
            raise HTTPException(status_code=422, detail=f"username: {web_logins.USERNAME_RULE}")
        elsewhere = getattr(request.app.state, "login_elsewhere", None)
        if elsewhere is not None and elsewhere(username):
            raise HTTPException(status_code=409, detail="This username belongs to another Library")
        invite, expires_at = web_logins.issue_invite(session, username)
        session.commit()
        base_url = public_base_url(request)
        return JSONResponse(
            {"username": username, "invite": invite, "expires_at": _rfc3339(expires_at),
             "link": invite_link(base_url, username, invite)},
            headers=NO_STORE,
        )

    @app.get("/v1/apps/devices", tags=["apps"])
    def devices(
        device: Device = Depends(current_device),
        session: Session = Depends(session_dependency),
    ) -> JSONResponse:
        """Signed-in apps and open web sessions, newest first (protocol/app-sign-in.md 3)."""
        current = current_listed_id(session, device)
        listed = [{**entry, "current": entry["device_id"] == current} for entry in listed_devices(session)]
        return JSONResponse({"devices": listed}, headers=NO_STORE)

    @app.post("/v1/apps/devices/{device_id}/sign-out", status_code=204, tags=["apps"])
    def sign_out_device(
        device_id: str,
        device: Device = Depends(current_device),
        session: Session = Depends(session_dependency),
    ) -> Response:
        """Disable a listed device and its source_sync device (protocol/app-sign-in.md 3)."""
        try:
            signed_out = sign_out(session, device, device_id)
        except SignOutRefused as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        if not signed_out:
            raise HTTPException(status_code=404, detail="No such signed-in device")
        return Response(status_code=204)

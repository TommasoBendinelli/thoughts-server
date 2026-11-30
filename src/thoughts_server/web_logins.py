# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Web logins: a username and password that open a browser session on a Library.

The web app (``/app/``, protocol/web-app.md) signs in with ``POST /v1/web/login``. A correct username and
password create a new device in the login's Library, tied to the login by a ``web_sessions`` row, and
answer its bearer token; from then on the browser is a device like the Mac or the phone. Signing out
disables that device; a new password disables every other session of the login.

Passwords are stored as scrypt hashes (``hashlib.scrypt``: N=2^15, r=8, p=1, 16-byte salt). A login
that does not exist costs the same scrypt work as a wrong password, so timing does not tell whether a
username exists. Failed logins are limited per client address and per username.

An invite (protocol/app-sign-in.md) lets a person choose their own password on first sign-in: a
random code stored only as a SHA-256 digest on the login, valid for seven days and used once. A login
made by an invite has no password (``NO_PASSWORD``) and signs in only with that invite.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import threading
from datetime import UTC, datetime, timedelta
from functools import lru_cache

from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .auth import generate_token, token_hash
from .models import Device, WebLogin, WebSession

CAPABILITY = "web_app_v1"
WEB_DEVICE_PREFIX = "web-"
USERNAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 256
USER_AGENT_LENGTH = 200

# A browser session ends this long after its sign-in: a token taken from a browser stops working.
SESSION_LIFETIME = timedelta(days=30)
# The password_hash of a login that has no password yet: no password matches it.
NO_PASSWORD = "!"
INVITE_RANDOM_BYTES = 32
INVITE_LIFETIME = timedelta(days=7)
WRONG_PASSWORD = "Wrong username or password"
WRONG_INVITE = "This invite does not work. It may have expired or been used already; ask for a new one."
USERNAME_RULE = "A username has 3 to 32 characters: lowercase letters, digits, '.', '_' or '-'"
# Each password check costs about 32 MiB and tens of milliseconds by design. At most this many run at
# once, so many logins at the same time (from many addresses) cannot exhaust the server; the others
# wait up to CHECK_WAIT_SECONDS and are then answered 503.
CONCURRENT_CHECKS = 2
CHECK_WAIT_SECONDS = 10.0
_checks = threading.BoundedSemaphore(CONCURRENT_CHECKS)

_SCRYPT_N = 2**15
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_LENGTH = 32
_SCRYPT_MAXMEM = 64 * 1024 * 1024


class WebLoginRequest(BaseModel):
    username: str = Field(max_length=64)
    password: str | None = Field(default=None, max_length=MAX_PASSWORD_LENGTH)
    # Instead of the password: an invite and the password it sets (protocol/app-sign-in.md).
    invite: str | None = Field(default=None, max_length=128)
    new_password: str | None = Field(default=None, max_length=MAX_PASSWORD_LENGTH)


class WebPasswordRequest(BaseModel):
    password: str = Field(max_length=MAX_PASSWORD_LENGTH)
    # A web session's own password, required when a web session sets a new one.
    current_password: str | None = Field(default=None, max_length=MAX_PASSWORD_LENGTH)
    # The login another device of the Library creates or resets.
    username: str | None = Field(default=None, max_length=64)


class WebLoginError(ValueError):
    """A request the login rules refuse; ``str()`` is safe to show."""


class PasswordChecksBusy(RuntimeError):
    """Too many password checks are running; the request may be sent again shortly."""


def normalize_username(text: object) -> str | None:
    """The username as stored (lowercase), or None when it is not a valid username."""
    if not isinstance(text, str):
        return None
    name = text.strip().lower()
    return name if USERNAME_PATTERN.fullmatch(name) else None


def credentials_problem(password: str | None, invite: str | None, new_password: str | None) -> str | None:
    """Why a sign-in's password or invite fields cannot be checked (a 422 detail), else None."""
    if password is not None and invite is not None:
        return "Send either password or invite, not both"
    if password is None and invite is None:
        return "password (or invite with new_password) is required"
    if invite is None:
        return "new_password is sent only with invite" if new_password is not None else None
    if new_password is None:
        return "new_password is required with invite"
    try:
        check_new_password(new_password)
    except WebLoginError as error:
        return f"new_password: {error}"
    return None


def check_new_password(password: object) -> str:
    if not isinstance(password, str) or not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise WebLoginError(
            f"A password has {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters."
        )
    return password


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def hash_password(password: str, *, n: int = _SCRYPT_N) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_SCRYPT_LENGTH,
        maxmem=_SCRYPT_MAXMEM,
    )
    return f"scrypt${n}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        if scheme != "scrypt":
            return False
        expected_bytes = base64.b64decode(expected, validate=True)
        digest = hashlib.scrypt(
            password.encode("utf-8"), salt=base64.b64decode(salt, validate=True), n=int(n), r=int(r),
            p=int(p), dklen=len(expected_bytes), maxmem=_SCRYPT_MAXMEM,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected_bytes)


@lru_cache(maxsize=1)
def _decoy_hash() -> str:
    """A hash to check unknown usernames against, so they take as long as wrong passwords."""
    return hash_password(secrets.token_urlsafe(16))


def authenticate_login(session: Session, username: str, password: str) -> WebLogin | None:
    """The enabled login with this username and password, else None (after the same scrypt work).

    Raises PasswordChecksBusy when no check could start within CHECK_WAIT_SECONDS.
    """
    if not _checks.acquire(timeout=CHECK_WAIT_SECONDS):
        raise PasswordChecksBusy()
    try:
        login = session.get(WebLogin, username)
        if login is None or not login.enabled or login.password_hash == NO_PASSWORD:
            verify_password(password, _decoy_hash())
            return None
        return login if verify_password(password, login.password_hash) else None
    finally:
        _checks.release()


def invite_digest(invite: str) -> str:
    return hashlib.sha256(invite.encode("utf-8")).hexdigest()


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def issue_invite(session: Session, username: str, now: datetime | None = None) -> tuple[str, datetime]:
    """A new invite for ``username`` and when it expires (the caller decides who may, and commits).

    Creates the login, with no password, when it does not exist; an existing login keeps its password
    until the invite is used. A login has at most one invite: this one replaces any earlier one. A
    disabled login is enabled without its old password, so it comes back only through the invite.
    """
    now = now or datetime.now(UTC)
    invite = secrets.token_urlsafe(INVITE_RANDOM_BYTES)
    expires_at = (now + INVITE_LIFETIME).replace(microsecond=0)
    login = session.get(WebLogin, username)
    if login is None:
        login = WebLogin(username=username, password_hash=NO_PASSWORD, enabled=True, created_at=now)
        session.add(login)
    elif not login.enabled:
        login.password_hash = NO_PASSWORD
        login.enabled = True
    login.invite_hash = invite_digest(invite)
    login.invite_expires_at = expires_at
    login.updated_at = now
    session.flush()
    return invite, expires_at


def redeem_invite(session: Session, username: str, invite: str, new_password: str) -> WebLogin | None:
    """Give the login ``new_password`` and end its invite, when ``invite`` is its open invite.

    None for an unknown or disabled login and for an invite that does not match, has expired or was
    used, after the same scrypt work as a password check (``new_password`` is hashed either way). The
    invite ends in the same UPDATE that sets the password, so two sign-ins with it cannot both pass.
    The caller commits. Raises PasswordChecksBusy like ``authenticate_login``.
    """
    if not _checks.acquire(timeout=CHECK_WAIT_SECONDS):
        raise PasswordChecksBusy()
    try:
        new_hash = hash_password(new_password)
        now = datetime.now(UTC)
        login = session.get(WebLogin, username) if username else None
        if (login is None or not login.enabled or login.invite_hash is None or login.invite_expires_at is None
                or _as_utc(login.invite_expires_at) <= now
                or not hmac.compare_digest(login.invite_hash, invite_digest(invite))):
            return None
        ended = session.execute(
            update(WebLogin)
            .where(WebLogin.username == login.username, WebLogin.invite_hash == login.invite_hash)
            .values(password_hash=new_hash, invite_hash=None, invite_expires_at=None, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if ended.rowcount != 1:
            session.rollback()
            return None
        session.refresh(login)
        return login
    finally:
        _checks.release()


def sign_in(session: Session, username: str, *, password: str | None, invite: str | None,
            new_password: str | None) -> WebLogin | None:
    """The login signed in to with its password, or with its invite (which then sets its password).

    An invite's new password ends every web session the login had, as any new password does.
    """
    if invite is None:
        return authenticate_login(session, username, password or "")
    login = redeem_invite(session, username, invite, new_password or "")
    if login is not None:
        close_sessions(session, login.username)
    return login


def session_expired(record: WebSession, now: datetime | None = None) -> bool:
    created = record.created_at if record.created_at.tzinfo else record.created_at.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) >= created + SESSION_LIFETIME


def open_session(session: Session, login: WebLogin, user_agent: str) -> tuple[Device, str]:
    """A new device for a browser session of ``login`` and its bearer token (shown once)."""
    token = generate_token()
    now = datetime.now(UTC)
    device = Device(
        id=f"{WEB_DEVICE_PREFIX}{secrets.token_hex(8)}",
        name=f"Web browser ({login.username})",
        token_hash=token_hash(token),
        enabled=True,
        created_at=now,
    )
    session.add(device)
    session.flush()
    session.add(WebSession(device_id=device.id, username=login.username,
                           user_agent=(user_agent or "")[:USER_AGENT_LENGTH], created_at=now))
    login.last_login_at = now
    session.commit()
    return device, token


def session_of(session: Session, device: Device) -> WebSession | None:
    return session.get(WebSession, device.id)


def close_sessions(session: Session, username: str, *, keep: str | None = None) -> int:
    """Disable every session device of ``username`` except ``keep``; how many were open."""
    devices = [
        row for row in session.scalars(select(WebSession.device_id).where(WebSession.username == username))
        if row != keep
    ]
    if not devices:
        return 0
    result = session.execute(
        update(Device).where(Device.id.in_(devices), Device.enabled.is_(True)).values(enabled=False)
    )
    return result.rowcount or 0


def set_password(session: Session, username: str, password: str) -> WebLogin:
    """Create the login or give it a new password (the caller decides who may)."""
    now = datetime.now(UTC)
    login = session.get(WebLogin, username)
    if login is None:
        login = WebLogin(username=username, password_hash=hash_password(password), enabled=True,
                         created_at=now, updated_at=now)
        session.add(login)
    else:
        login.password_hash = hash_password(password)
        login.enabled = True
        login.updated_at = now
    return login


def login_usernames(session: Session) -> list[str]:
    return list(session.scalars(select(WebLogin.username).where(WebLogin.enabled.is_(True))))

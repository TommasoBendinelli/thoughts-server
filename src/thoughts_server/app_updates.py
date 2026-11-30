# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Android app updates of one Library (protocol/app-updates.md).

A device of a Library uploads an APK of the Thoughts app, built with that Library's own settings;
every device of the same Library lists the builds and downloads them. The phones check the SHA-256
and the APK's signing certificate before they install, so the server keeps and serves bytes and
never reads inside an APK. Each Library's application has its own channel folder, under its own
state folder (libraries.derive_settings), so no other Library can reach it.

    <root>/android/index.json             the builds (2), written to a temporary file and renamed
    <root>/android/<sha256>.apk           each build's bytes
    <root>/android/.lock                  held (flock) while the channel changes
    <root>/android/.incoming-<hex>.apk    an upload while it arrives

Only the newest KEPT_BUILDS builds stay; older files and records are deleted when a newer one comes.
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .models import Device

CAPABILITY = "app_updates_v1"
ANDROID = "android"
APK_MEDIA_TYPE = "application/vnd.android.package-archive"
UPLOAD_PATH = "/v1/app-updates/android"

DEFAULT_MAX_BYTES = 300 * 1024 * 1024
KEPT_BUILDS = 3
MAX_VERSION_CODE = 2**31 - 1
MAX_VERSION_NAME_CHARS = 64
MAX_NOTES_CHARS = 4000
# Every APK is a ZIP archive, whose first local file header starts with these bytes.
ZIP_MAGIC = b"PK\x03\x04"
# An upload's bytes go to a worker thread (hash and disk write) in pieces of this size.
WRITE_BYTES = 1024 * 1024
# An upload folder left by a request that never finished is removed after this long.
STALE_UPLOAD_SECONDS = 24 * 3600

SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
VERSION_CODE = re.compile(r"^[0-9]{1,10}$")
FILENAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
NO_STORE = {"Cache-Control": "no-store"}
NO_ROOM = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}


class AppUpdateError(Exception):
    def __init__(self, error_code: str, message: str, status: int = 422):
        super().__init__(message)
        self.error_code = error_code
        self.status = status


@dataclass(frozen=True)
class BuildParameters:
    version_code: int
    version_name: str
    signing_sha256: str
    notes: str


def parse_parameters(version_code: str | None, version_name: str | None, signing_sha256: str | None,
                     notes: str | None) -> BuildParameters:
    """The query parameters of an upload (3), checked; signing_sha256 as 64 lowercase hex digits."""
    code_text = (version_code or "").strip()
    if not VERSION_CODE.fullmatch(code_text) or not 1 <= int(code_text) <= MAX_VERSION_CODE:
        raise AppUpdateError("invalid_version_code", "version_code is a whole number from 1 to 2147483647")
    name = (version_name or "").strip()
    if not name or len(name) > MAX_VERSION_NAME_CHARS or not name.isprintable():
        raise AppUpdateError("invalid_version_name",
                             f"version_name is 1 to {MAX_VERSION_NAME_CHARS} printable characters")
    signing = (signing_sha256 or "").strip().replace(":", "").lower()
    if not SHA256_HEX.fullmatch(signing):
        raise AppUpdateError("invalid_signing_sha256", "signing_sha256 is the SHA-256 of the signing "
                                                       "certificate: 64 hex digits, colons allowed")
    text = (notes or "").replace("\x00", "")
    if len(text) > MAX_NOTES_CHARS:
        raise AppUpdateError("invalid_notes", f"notes are at most {MAX_NOTES_CHARS} characters")
    return BuildParameters(int(code_text), name, signing, text.strip())


def not_an_apk() -> AppUpdateError:
    return AppUpdateError("apk_invalid", "The body is not an APK (it does not start as a ZIP archive does)")


def unreadable() -> AppUpdateError:
    return AppUpdateError("channel_unreadable", "This Library's app updates cannot be read", 500)


def download_url(sha256: str) -> str:
    return f"{UPLOAD_PATH}/{sha256}.apk"


def download_filename(version_name: str) -> str:
    """``Thoughts-<version_name>.apk``, with anything but letters, digits, ``.``, ``_`` and ``-`` as ``_``."""
    return f"Thoughts-{FILENAME_UNSAFE.sub('_', version_name)}.apk"


def public_record(record: dict) -> dict:
    """A build as the API shows it (2)."""
    return {
        "version_code": record["version_code"],
        "version_name": record["version_name"],
        "sha256": record["sha256"],
        "size_bytes": record["size_bytes"],
        "signing_sha256": record["signing_sha256"],
        "notes": record.get("notes", ""),
        "published_at": record["published_at"],
        "url": download_url(record["sha256"]),
    }


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class Upload:
    """An APK while it arrives: a temporary file in the channel folder, hashed as it is written."""

    def __init__(self, path: Path):
        self.path = path
        self._file = open(path, "xb")  # noqa: SIM115 - closed by finish() or discard()
        self._hash = hashlib.sha256()
        self.size = 0
        self.head = b""
        self.sha256: str | None = None
        self.moved = False

    def write(self, data: bytes) -> None:
        if len(self.head) < len(ZIP_MAGIC):
            self.head += data[:len(ZIP_MAGIC) - len(self.head)]
        self._hash.update(data)
        self._file.write(data)
        self.size += len(data)

    def finish(self) -> str:
        self._file.flush()
        os.fsync(self._file.fileno())
        self._file.close()
        self.sha256 = self._hash.hexdigest()
        return self.sha256

    def discard(self) -> None:
        if not self._file.closed:
            self._file.close()
        if not self.moved:
            self.path.unlink(missing_ok=True)


class AppUpdateChannel:
    """One Library's builds of one platform, in ``root / platform``."""

    def __init__(self, root: Path, platform: str = ANDROID, max_bytes: int = DEFAULT_MAX_BYTES,
                 now: Callable[[], datetime] = _now):
        self.folder = Path(root) / platform
        self.platform = platform
        self.max_bytes = max_bytes
        self.now = now
        self._lock = threading.Lock()

    # ---- reading

    def _index(self) -> list[dict]:
        """The stored builds, newest first. A channel nobody uploaded to has none."""
        try:
            document = json.loads((self.folder / "index.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            raise unreadable() from None
        builds = document.get("builds") if isinstance(document, dict) else None
        if not isinstance(builds, list) or not all(
                isinstance(build, dict) and isinstance(build.get("sha256"), str)
                and isinstance(build.get("version_code"), int) for build in builds):
            raise unreadable()
        return sorted(builds, key=lambda build: build["version_code"], reverse=True)

    def listing(self) -> dict:
        return {"platform": self.platform, "builds": [public_record(build) for build in self._index()]}

    def file(self, sha256: str) -> tuple[Path, dict]:
        """The stored APK of one build and its record; 404 for any other name."""
        digest = sha256.lower() if isinstance(sha256, str) else ""
        if SHA256_HEX.fullmatch(digest):
            for build in self._index():
                if build["sha256"] == digest:
                    path = self.folder / f"{digest}.apk"
                    if path.is_file():
                        return path, build
                    break
        raise AppUpdateError("build_not_found", "No such build in this Library's app updates", 404)

    # ---- writing

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """One change of the channel at a time, in this process and in any other serving the Library."""
        with self._lock:
            self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            with open(self.folder / ".lock", "a+b") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def begin_upload(self) -> Upload:
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        return Upload(self.folder / f".incoming-{secrets.token_hex(8)}.apk")

    def publish(self, upload: Upload, parameters: BuildParameters, device_id: str) -> tuple[dict, bool]:
        """Keep a finished upload (3): its record and whether it is new (False: already listed)."""
        if upload.head != ZIP_MAGIC:
            raise not_an_apk()
        sha256 = upload.sha256 or upload.finish()
        with self._locked():
            builds = self._index()
            for build in builds:
                if build["sha256"] == sha256:
                    return public_record(build), False
            newest = builds[0]["version_code"] if builds else 0
            if parameters.version_code <= newest:
                raise AppUpdateError("version_not_newer", f"version_code {parameters.version_code} is not "
                                                          f"newer than the newest build here ({newest})", 409)
            os.replace(upload.path, self.folder / f"{sha256}.apk")
            upload.moved = True
            record = {
                "version_code": parameters.version_code,
                "version_name": parameters.version_name,
                "sha256": sha256,
                "size_bytes": upload.size,
                "signing_sha256": parameters.signing_sha256,
                "notes": parameters.notes,
                "published_at": _iso(self.now()),
                "device_id": device_id,
            }
            kept = [record, *builds][:KEPT_BUILDS]
            self._write_index(kept)
            self._sweep(kept)
        return public_record(record), True

    def delete(self, sha256: str) -> None:
        digest = sha256.lower() if isinstance(sha256, str) else ""
        if not SHA256_HEX.fullmatch(digest):
            raise AppUpdateError("build_not_found", "No such build in this Library's app updates", 404)
        with self._locked():
            builds = self._index()
            kept = [build for build in builds if build["sha256"] != digest]
            if len(kept) == len(builds):
                raise AppUpdateError("build_not_found", "No such build in this Library's app updates", 404)
            self._write_index(kept)
            (self.folder / f"{digest}.apk").unlink(missing_ok=True)

    def _write_index(self, builds: list[dict]) -> None:
        path = self.folder / "index.json"
        temporary = path.with_name(f".index.json.{secrets.token_hex(4)}")
        try:
            with open(temporary, "w", encoding="utf-8") as stream:
                json.dump({"platform": self.platform, "builds": builds}, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def _sweep(self, kept: list[dict]) -> None:
        """Delete the APKs no record names (older builds, a write cut off) and abandoned uploads."""
        listed = {f"{build['sha256']}.apk" for build in kept}
        stale_before = time.time() - STALE_UPLOAD_SECONDS
        for path in self.folder.iterdir():
            try:
                if path.name.startswith(".incoming-"):
                    if path.stat().st_mtime < stale_before:
                        path.unlink(missing_ok=True)
                elif path.suffix == ".apk" and path.name not in listed:
                    path.unlink(missing_ok=True)
            except OSError:
                continue


# ---------------------------------------------------------------- routes


class AppUpdateBuild(BaseModel):
    version_code: int
    version_name: str
    sha256: str
    size_bytes: int
    signing_sha256: str
    notes: str
    published_at: str
    url: str


class AppUpdateListing(BaseModel):
    platform: str
    builds: list[AppUpdateBuild]


ERROR_RESPONSES: dict[int | str, dict] = {
    401: {"description": "No device token of this Library"},
    404: {"description": "build_not_found"},
    409: {"description": "version_not_newer"},
    413: {"description": "apk_too_large"},
    422: {"description": "apk_invalid, invalid_version_code, invalid_version_name, invalid_signing_sha256, "
                         "invalid_notes"},
    507: {"description": "no_room"},
}
UPLOAD_BODY = {
    "required": True,
    "content": {APK_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}}},
}


def refusal(error: AppUpdateError) -> JSONResponse:
    return JSONResponse({"detail": str(error), "error_code": error.error_code},
                        status_code=error.status, headers=NO_STORE)


def register_app_update_routes(
    app: FastAPI,
    *,
    channel: AppUpdateChannel,
    current_device: Callable,
    session_dependency: Callable,
) -> None:
    """The routes of protocol/app-updates.md, for the devices of this application's Library only."""

    def too_large() -> AppUpdateError:
        return AppUpdateError("apk_too_large", f"An APK is at most {channel.max_bytes} bytes on this server",
                              413)

    @app.get("/v1/app-updates/android", tags=["app-updates"], response_model=AppUpdateListing,
             responses={key: ERROR_RESPONSES[key] for key in (401,)})
    def list_app_updates(_device: Device = Depends(current_device)) -> JSONResponse:
        """This Library's Android builds, newest first (2)."""
        try:
            return JSONResponse(channel.listing(), headers=NO_STORE)
        except AppUpdateError as error:
            return refusal(error)

    @app.get("/v1/app-updates/android/{sha256}.apk", tags=["app-updates"], response_class=Response,
             responses={200: {"content": {APK_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}}},
                              "description": "The APK's bytes"},
                        **{key: ERROR_RESPONSES[key] for key in (401, 404)}})
    def download_app_update(sha256: str, _device: Device = Depends(current_device),
                            session: Session = Depends(session_dependency)) -> Response:
        """One build's APK (4)."""
        # A download can take minutes on a phone: it holds no database connection meanwhile.
        session.close()
        try:
            path, build = channel.file(sha256)
        except AppUpdateError as error:
            return refusal(error)
        headers = {**NO_STORE, "ETag": f'"{build["sha256"]}"', "X-Content-Type-Options": "nosniff",
                   "Content-Security-Policy": "default-src 'none'; sandbox"}
        return FileResponse(path, media_type=APK_MEDIA_TYPE, headers=headers,
                            filename=download_filename(build["version_name"]))

    @app.put("/v1/app-updates/android", tags=["app-updates"], status_code=201, response_model=AppUpdateBuild,
             responses={200: {"model": AppUpdateBuild, "description": "Already listed (the same bytes)"},
                        **{key: ERROR_RESPONSES[key] for key in (401, 409, 413, 422, 507)}},
             openapi_extra={"requestBody": UPLOAD_BODY})
    async def upload_app_update(
        request: Request,
        version_code: Annotated[str | None, Query(
            description="Required: the APK's versionCode, 1 to 2147483647")] = None,
        version_name: Annotated[str | None, Query(
            description="Required: the APK's versionName, 1 to 64 printable characters")] = None,
        signing_sha256: Annotated[str | None, Query(
            description="Required: the signing certificate's SHA-256, 64 hex digits, colons allowed")] = None,
        notes: Annotated[str | None, Query(description="What changed, at most 4000 characters")] = None,
        device: Device = Depends(current_device),
        session: Session = Depends(session_dependency),
    ) -> JSONResponse:
        """Add a build: the raw APK as the body (3)."""
        device_id = device.id
        # An upload can take minutes: no database connection is held while it arrives.
        await run_in_threadpool(session.close)
        try:
            parameters = parse_parameters(version_code, version_name, signing_sha256, notes)
        except AppUpdateError as error:
            return refusal(error)
        declared = request.headers.get("content-length")
        if declared is not None and declared.strip().isdigit() and int(declared) > channel.max_bytes:
            return refusal(too_large())
        upload = await run_in_threadpool(channel.begin_upload)
        try:
            received = 0
            pending: list[bytes] = []
            pending_bytes = 0
            head = b""
            async for chunk in request.stream():
                if not chunk:
                    continue
                received += len(chunk)
                if received > channel.max_bytes:
                    return refusal(too_large())
                if len(head) < len(ZIP_MAGIC):
                    head += chunk[:len(ZIP_MAGIC) - len(head)]
                    if not ZIP_MAGIC.startswith(head):
                        # Not an APK: refused before the rest arrives.
                        return refusal(not_an_apk())
                pending.append(chunk)
                pending_bytes += len(chunk)
                if pending_bytes >= WRITE_BYTES:
                    await run_in_threadpool(upload.write, b"".join(pending))
                    pending, pending_bytes = [], 0
            if pending:
                await run_in_threadpool(upload.write, b"".join(pending))
            await run_in_threadpool(upload.finish)
            build, created = await run_in_threadpool(channel.publish, upload, parameters, device_id)
            return JSONResponse(build, status_code=201 if created else 200, headers=NO_STORE)
        except AppUpdateError as error:
            return refusal(error)
        except OSError as error:
            if error.errno in NO_ROOM:
                return refusal(AppUpdateError("no_room", "The server has no room for this APK now", 507))
            raise
        finally:
            await run_in_threadpool(upload.discard)

    @app.delete("/v1/app-updates/android/{sha256}", tags=["app-updates"], status_code=204,
                responses={key: ERROR_RESPONSES[key] for key in (401, 404)})
    def delete_app_update(sha256: str, _device: Device = Depends(current_device)) -> Response:
        """Remove one build, say one uploaded by mistake (5)."""
        try:
            channel.delete(sha256)
        except AppUpdateError as error:
            return refusal(error)
        return Response(status_code=204, headers=NO_STORE)

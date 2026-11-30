# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Problem reports (protocol/problem-reports.md).

A person describes a problem, or an idea, from an app; the app adds a picture of its own window and
its own logs, after showing the person what it sends. The server keeps each report in a folder of
its own under one server-wide folder, whichever Library sent it, and the person who runs the server
(the devices of one Library, normally the first) reads them in Thoughts Web.

    <root>/<report id>/report.json     what was sent, who sent it, its status
    <root>/<report id>/screenshot.png  (or .jpg) when one was sent
    <root>/<report id>/logs/<n>.txt    each log, after secrets were taken out

A report is written to a hidden folder first and renamed into place, so a reader never sees half
of one.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import secrets
import shutil
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .models import Device

CAPABILITY = "problem_reports_v1"

MAX_BODY_BYTES = 24 * 1024 * 1024
MAX_DESCRIPTION_CHARS = 20_000
MAX_CONTEXT_CHARS = 2_000
MAX_SCREENSHOT_BYTES = 12 * 1024 * 1024
MAX_LOG_FILES = 8
MAX_LOG_BYTES = 8 * 1024 * 1024  # all logs of one report together, as sent
MAX_REPORTS_PER_DEVICE_PER_DAY = 30
DEFAULT_QUOTA_BYTES = 2 * 1024 * 1024 * 1024
KINDS = ("problem", "idea")
STATUSES = ("new", "handled")

REPORT_ID = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")
LOG_NAME = re.compile(r"[^A-Za-z0-9._-]+")
PNG = b"\x89PNG\r\n\x1a\n"
JPEG = b"\xff\xd8\xff"
NO_STORE = {"Cache-Control": "no-store"}

# ---------------------------------------------------------------- secrets out of logs

REMOVED = "[removed]"
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # An Authorization header, with or without its scheme.
    (re.compile(r"(?i)\b(authorization\s*[:=]\s*)(?:(bearer|basic|token)\s+)?[^\s\"',;]+"), r"\1\2 " + REMOVED),
    # A bearer token anywhere else.
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1" + REMOVED),
    # key=value or "key": "value" for anything named like a secret.
    (re.compile(r"(?i)([\"']?\b[a-z0-9_-]*(?:token|password|passwd|secret|api[_-]?key|cookie|invite[_-]?code)"
                r"[\"']?\s*[:=]\s*[\"']?)[^\s\"'&,;}]+"), r"\1" + REMOVED),
    # Secrets carried in a link: query values, and the fragment of an invite or connect link.
    (re.compile(r"(?i)([?&](?:token|code|secret|key|invite|password)=)[^&\s\"'#]+"), r"\1" + REMOVED),
    (re.compile(r"(?i)(thoughts://connect)[^\s\"'<>]*"), r"\1" + REMOVED),
    (re.compile(r"(?i)(/app/(?:connect|join)\.html)#[^\s\"'<>]*"), r"\1#" + REMOVED),
]


def redact(text: str) -> tuple[str, int]:
    """``text`` with tokens, passwords and invite secrets replaced by [removed], and how many."""
    count = 0
    for pattern, replacement in _SECRET_PATTERNS:
        text, found = pattern.subn(replacement, text)
        count += found
    return text, count


def _clean_text(value: object, limit: int) -> str:
    text = value if isinstance(value, str) else ""
    return text.replace("\x00", "").strip()[:limit]


# ---------------------------------------------------------------- the store


class ReportError(Exception):
    def __init__(self, error_code: str, message: str, status: int = 422):
        super().__init__(message)
        self.error_code = error_code
        self.status = status


@dataclass(frozen=True)
class Sender:
    library_id: str
    device_id: str
    device_name: str
    username: str | None


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


class ProblemReportStore:
    """Every report of the server, as folders under ``root``."""

    def __init__(self, root: Path, quota_bytes: int = DEFAULT_QUOTA_BYTES, now: Callable[[], datetime] = _now):
        self.root = Path(root)
        self.quota_bytes = quota_bytes
        self.now = now
        self._lock = threading.Lock()

    # ---- writing

    def add(self, sender: Sender, body: dict) -> dict:
        if not isinstance(body, dict):
            raise ReportError("invalid_report", "A report is a JSON object")
        description = _clean_text(body.get("description"), MAX_DESCRIPTION_CHARS + 1)
        if not description:
            raise ReportError("description_required", "Say in a few words what happened")
        if len(description) > MAX_DESCRIPTION_CHARS:
            raise ReportError("description_too_long", f"A description has at most {MAX_DESCRIPTION_CHARS} characters")
        kind = body.get("kind") or "problem"
        if kind not in KINDS:
            raise ReportError("invalid_kind", "kind is problem or idea")
        app = body.get("app") if isinstance(body.get("app"), dict) else {}
        app = {key: _clean_text(app.get(key), 128) for key in ("name", "version", "platform", "os", "device")}
        context = _clean_text(body.get("context"), MAX_CONTEXT_CHARS)
        client_time = _clean_text(body.get("client_time"), 64)
        screenshot = self._screenshot(body.get("screenshot"))
        logs = self._logs(body.get("logs"))

        description, removed = redact(description)
        context, removed_context = redact(context)
        removed += removed_context
        cleaned_logs = []
        for name, text in logs:
            text, found = redact(text)
            removed += found
            cleaned_logs.append((name, text))

        size = len(screenshot[1]) if screenshot else 0
        size += sum(len(text.encode()) for _, text in cleaned_logs) + len(description.encode()) + 4096
        with self._lock:
            moment = self.now()
            if self._sent_since(sender, moment - timedelta(days=1)) >= MAX_REPORTS_PER_DEVICE_PER_DAY:
                raise ReportError("too_many_reports",
                                  f"This device sent {MAX_REPORTS_PER_DEVICE_PER_DAY} reports today. Try again tomorrow.", 429)
            if self.used_bytes() + size > self.quota_bytes:
                raise ReportError("no_room", "The server has no room for more problem reports right now.", 507)
            report_id = f"{moment.astimezone(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            staging = self.root / f".incoming-{report_id}"
            staging.mkdir(mode=0o700)
            try:
                record = {
                    "report_id": report_id,
                    "received_at": _iso(moment),
                    "status": "new",
                    "kind": kind,
                    "description": description,
                    "context": context,
                    "client_time": client_time or None,
                    "app": app,
                    "sender": {"library_id": sender.library_id, "device_id": sender.device_id,
                               "device_name": sender.device_name, "username": sender.username},
                    "screenshot": None,
                    "logs": [],
                    "redactions": removed,
                }
                if screenshot is not None:
                    suffix, data = screenshot
                    (staging / f"screenshot.{suffix}").write_bytes(data)
                    record["screenshot"] = {"file": f"screenshot.{suffix}",
                                            "media_type": "image/png" if suffix == "png" else "image/jpeg",
                                            "bytes": len(data)}
                if cleaned_logs:
                    (staging / "logs").mkdir(mode=0o700)
                for index, (name, text) in enumerate(cleaned_logs):
                    data = text.encode()
                    (staging / "logs" / f"{index}.txt").write_bytes(data)
                    record["logs"].append({"index": index, "name": name, "bytes": len(data)})
                _write_json(staging / "report.json", record)
                os.replace(staging, self.root / report_id)
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise
        return {"report_id": report_id, "received_at": record["received_at"], "redactions": removed}

    @staticmethod
    def _screenshot(value: object) -> tuple[str, bytes] | None:
        if value is None:
            return None
        if not isinstance(value, dict) or not isinstance(value.get("data"), str):
            raise ReportError("invalid_screenshot", "screenshot is {data: base64 of a PNG or JPEG}")
        encoded = value["data"]
        if len(encoded) > (MAX_SCREENSHOT_BYTES * 4) // 3 + 8:
            raise ReportError("screenshot_too_large", "The screenshot is larger than 12 MB", 413)
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise ReportError("invalid_screenshot", "The screenshot is not base64") from None
        if len(data) > MAX_SCREENSHOT_BYTES:
            raise ReportError("screenshot_too_large", "The screenshot is larger than 12 MB", 413)
        if data.startswith(PNG):
            return "png", data
        if data.startswith(JPEG):
            return "jpg", data
        raise ReportError("invalid_screenshot", "The screenshot is not a PNG or JPEG picture")

    @staticmethod
    def _logs(value: object) -> list[tuple[str, str]]:
        if value is None:
            return []
        if not isinstance(value, list) or len(value) > MAX_LOG_FILES:
            raise ReportError("invalid_logs", f"logs is a list of at most {MAX_LOG_FILES} {{name, text}}")
        logs, total = [], 0
        for entry in value:
            if not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
                raise ReportError("invalid_logs", "Each log is {name, text}")
            name = LOG_NAME.sub("-", _clean_text(entry.get("name"), 80)).strip("-.") or f"log-{len(logs) + 1}"
            text = entry["text"].replace("\x00", "")
            total += len(text.encode())
            if total > MAX_LOG_BYTES:
                raise ReportError("logs_too_large", "The logs are larger than 8 MB together", 413)
            logs.append((name, text))
        return logs

    def _sent_since(self, sender: Sender, since: datetime) -> int:
        earliest = f"{since.astimezone(UTC):%Y%m%dT%H%M%SZ}"
        count = 0
        for folder in self._folders():
            if folder.name[:16] < earliest:
                continue
            record = self._record(folder)
            if record and record["sender"].get("device_id") == sender.device_id \
                    and record["sender"].get("library_id") == sender.library_id:
                count += 1
        return count

    def used_bytes(self) -> int:
        total = 0
        if not self.root.is_dir():
            return 0
        for path in self.root.rglob("*"):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except OSError:
                continue
        return total

    def set_status(self, report_id: str, status: str) -> dict:
        if status not in STATUSES:
            raise ReportError("invalid_status", "status is new or handled")
        with self._lock:
            folder = self._folder(report_id)
            record = self._record(folder)
            if record is None:
                raise ReportError("report_not_found", "No such report", 404)
            record["status"] = status
            record["status_changed_at"] = _iso(self.now())
            _write_json(folder / "report.json", record)
        return self.summary(record)

    # ---- reading

    def _folders(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        return sorted((path for path in self.root.iterdir() if path.is_dir() and REPORT_ID.fullmatch(path.name)),
                      key=lambda path: path.name, reverse=True)

    def _folder(self, report_id: str) -> Path:
        if not isinstance(report_id, str) or not REPORT_ID.fullmatch(report_id):
            raise ReportError("report_not_found", "No such report", 404)
        return self.root / report_id

    @staticmethod
    def _record(folder: Path) -> dict | None:
        try:
            record = json.loads((folder / "report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) and isinstance(record.get("sender"), dict) else None

    @staticmethod
    def summary(record: dict) -> dict:
        first_line = record.get("description", "").strip().splitlines()[0] if record.get("description") else ""
        return {
            "report_id": record["report_id"],
            "received_at": record["received_at"],
            "status": record.get("status", "new"),
            "kind": record.get("kind", "problem"),
            "summary": first_line[:200],
            "username": record["sender"].get("username"),
            "library_id": record["sender"].get("library_id"),
            "device_name": record["sender"].get("device_name"),
            "app": record.get("app", {}),
            "has_screenshot": record.get("screenshot") is not None,
            "logs": len(record.get("logs", [])),
        }

    def list(self, status: str = "all", limit: int = 100) -> dict:
        counts = {name: 0 for name in STATUSES}
        reports = []
        for folder in self._folders():
            record = self._record(folder)
            if record is None:
                continue
            state = record.get("status", "new")
            counts[state if state in counts else "new"] += 1
            if status != "all" and state != status:
                continue
            if len(reports) < limit:
                reports.append(self.summary(record))
        return {"reports": reports, "counts": counts}

    def get(self, report_id: str) -> dict:
        record = self._record(self._folder(report_id))
        if record is None:
            raise ReportError("report_not_found", "No such report", 404)
        return record

    def screenshot(self, report_id: str) -> tuple[Path, str]:
        record = self.get(report_id)
        shot = record.get("screenshot")
        if not shot:
            raise ReportError("screenshot_not_found", "This report has no screenshot", 404)
        return self._folder(report_id) / shot["file"], shot["media_type"]

    def log(self, report_id: str, index: int) -> tuple[Path, str]:
        record = self.get(report_id)
        for entry in record.get("logs", []):
            if entry.get("index") == index:
                return self._folder(report_id) / "logs" / f"{index}.txt", entry.get("name") or f"log-{index}"
        raise ReportError("log_not_found", "This report has no such log", 404)


def _write_json(path: Path, value: dict) -> None:
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


# ---------------------------------------------------------------- routes


class StatusRequest(BaseModel):
    status: str


def register_problem_report_routes(
    app: FastAPI,
    *,
    store: ProblemReportStore,
    current_device: Callable,
    session_dependency: Callable,
    library_id: str,
    reader_library_id: str,
    username_of: Callable[[Session, str], str | None],
) -> None:
    """The routes of protocol/problem-reports.md 2 and 3."""
    reads = library_id == reader_library_id

    def answer(call: Callable[[], dict], status: int = 200) -> JSONResponse:
        try:
            return JSONResponse(call(), status_code=status, headers=NO_STORE)
        except ReportError as error:
            return refusal(error)

    def refusal(error: ReportError) -> JSONResponse:
        return JSONResponse({"detail": str(error), "error_code": error.error_code},
                            status_code=error.status, headers=NO_STORE)

    def reader() -> None:
        if not reads:
            raise HTTPException(status_code=403, detail="Only the person who runs this server reads problem reports")

    @app.get("/v1/problem-reports/access", tags=["problem-reports"])
    def problem_report_access(_device: Device = Depends(current_device)) -> JSONResponse:
        """Whether this device may send reports (always) and read them (the server's own Library)."""
        return JSONResponse({"can_send": True, "can_read": reads}, headers=NO_STORE)

    @app.post("/v1/problem-reports", tags=["problem-reports"], status_code=201)
    async def send_problem_report(request: Request, device: Device = Depends(current_device),
                                  session: Session = Depends(session_dependency)) -> JSONResponse:
        """Keep a report: description, optional screenshot and logs (2)."""
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            return JSONResponse({"detail": "A report is at most 24 MB", "error_code": "report_too_large"},
                                status_code=413, headers=NO_STORE)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return JSONResponse({"detail": "A report is at most 24 MB", "error_code": "report_too_large"},
                                    status_code=413, headers=NO_STORE)
        try:
            value = json.loads(bytes(body))
        except ValueError:
            return JSONResponse({"detail": "A report is a JSON object", "error_code": "invalid_report"},
                                status_code=422, headers=NO_STORE)
        sender = Sender(library_id=library_id, device_id=device.id, device_name=device.name,
                        username=await run_in_threadpool(username_of, session, device.id))
        return await run_in_threadpool(answer, lambda: store.add(sender, value), 201)

    @app.get("/v1/problem-reports", tags=["problem-reports"])
    def list_problem_reports(status: str = "all", limit: int = 100,
                             _device: Device = Depends(current_device)) -> JSONResponse:
        """Newest first, with how many are new and handled (3)."""
        reader()
        if status not in ("all", *STATUSES):
            raise HTTPException(status_code=422, detail="status is all, new or handled")
        return answer(lambda: store.list(status, max(1, min(limit, 500))))

    @app.get("/v1/problem-reports/{report_id}", tags=["problem-reports"])
    def get_problem_report(report_id: str, _device: Device = Depends(current_device)) -> JSONResponse:
        reader()
        return answer(lambda: store.get(report_id))

    @app.get("/v1/problem-reports/{report_id}/screenshot", tags=["problem-reports"])
    def problem_report_screenshot(report_id: str, _device: Device = Depends(current_device)) -> Response:
        reader()
        try:
            path, media_type = store.screenshot(report_id)
        except ReportError as error:
            return refusal(error)
        return FileResponse(path, media_type=media_type, headers={
            **NO_STORE, "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"})

    @app.get("/v1/problem-reports/{report_id}/logs/{index}", tags=["problem-reports"])
    def problem_report_log(report_id: str, index: int, _device: Device = Depends(current_device)) -> Response:
        reader()
        try:
            path, name = store.log(report_id, index)
        except ReportError as error:
            return refusal(error)
        return FileResponse(path, media_type="text/plain; charset=utf-8", filename=f"{report_id}-{name}.txt",
                            content_disposition_type="inline", headers={
                                **NO_STORE, "X-Content-Type-Options": "nosniff",
                                "Content-Security-Policy": "default-src 'none'; sandbox"})

    @app.post("/v1/problem-reports/{report_id}/status", tags=["problem-reports"])
    def set_problem_report_status(report_id: str, body: StatusRequest,
                                  _device: Device = Depends(current_device)) -> JSONResponse:
        """Mark a report handled, or new again."""
        reader()
        return answer(lambda: store.set_status(report_id, body.status))

# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""Problem reports: an app sends a description, a picture of its window and its logs (protocol/problem-reports.md)."""
from __future__ import annotations

import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from thoughts_server.api import create_app
from thoughts_server.problem_reports import (
    MAX_REPORTS_PER_DEVICE_PER_DAY,
    ProblemReportStore,
    ReportError,
    Sender,
    redact,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
AUTH = {"Authorization": "Bearer test-token"}
SECOND = {"Authorization": "Bearer second-token"}


def report(**extra) -> dict:
    return {"description": "The Library stays empty after Sync.\nIt worked yesterday.",
            "app": {"name": "thoughts-desktop", "version": "2026.11.26.1", "platform": "macos", "os": "macOS 26"},
            "screenshot": {"data": base64.b64encode(PNG).decode()},
            "logs": [{"name": "developer-current.jsonl", "text": '{"event":"sync.failed"}\n'}], **extra}


@pytest.mark.parametrize("text", [
    "Authorization: Bearer abcdefghijklmnop1234",
    "GET /v1/x with bearer abcdefghijklmnop1234",
    '{"device_token": "abc123secret"}',
    "password=hunter22",
    "opened https://thoughts.example.org/app/connect.html#invite=abc.def",
    "thoughts://connect?server=x&invite=abcdef",
    "https://example.org/path?token=abc&x=1",
])
def test_secrets_are_taken_out(text):
    cleaned, count = redact(text)
    assert count >= 1
    for secret in ("abcdefghijklmnop1234", "abc123secret", "hunter22", "abc.def", "abcdef"):
        assert secret not in cleaned


def test_plain_text_is_kept():
    text = "Sync took 12 s; 3 documents built; page 4 of notes.pdf"
    assert redact(text) == (text, 0)


def test_a_report_is_kept_in_its_own_folder(settings, client):
    sent = client.post("/v1/problem-reports", json=report(), headers=AUTH)
    assert sent.status_code == 201, sent.text
    report_id = sent.json()["report_id"]
    folder = settings.state_root / "problem-reports" / report_id
    assert (folder / "screenshot.png").read_bytes() == PNG
    assert (folder / "logs" / "0.txt").read_text() == '{"event":"sync.failed"}\n'
    record = json.loads((folder / "report.json").read_text())
    assert record["status"] == "new"
    assert record["sender"]["device_id"] == "test-device"
    assert record["app"]["platform"] == "macos"
    assert not [path for path in folder.parent.iterdir() if path.name.startswith(".incoming-")]


def test_the_server_owner_reads_reports(client):
    report_id = client.post("/v1/problem-reports", json=report(kind="idea"), headers=AUTH).json()["report_id"]
    assert client.get("/v1/problem-reports/access", headers=AUTH).json() == {"can_send": True, "can_read": True}
    listed = client.get("/v1/problem-reports", headers=AUTH).json()
    assert listed["counts"] == {"new": 1, "handled": 0}
    summary = listed["reports"][0]
    assert summary["report_id"] == report_id
    assert summary["summary"] == "The Library stays empty after Sync."
    assert summary["kind"] == "idea" and summary["has_screenshot"] and summary["logs"] == 1
    full = client.get(f"/v1/problem-reports/{report_id}", headers=AUTH).json()
    assert full["description"].endswith("It worked yesterday.")
    picture = client.get(f"/v1/problem-reports/{report_id}/screenshot", headers=AUTH)
    assert picture.status_code == 200 and picture.content == PNG
    assert picture.headers["content-type"] == "image/png"
    log = client.get(f"/v1/problem-reports/{report_id}/logs/0", headers=AUTH)
    assert log.text == '{"event":"sync.failed"}\n'
    assert log.headers["content-type"].startswith("text/plain")
    assert client.get(f"/v1/problem-reports/{report_id}/logs/3", headers=AUTH).status_code == 404
    handled = client.post(f"/v1/problem-reports/{report_id}/status", json={"status": "handled"}, headers=AUTH)
    assert handled.json()["status"] == "handled"
    assert client.get("/v1/problem-reports?status=new", headers=AUTH).json()["reports"] == []
    assert client.get("/v1/problem-reports", headers=AUTH).json()["counts"] == {"new": 0, "handled": 1}


def test_another_library_sends_but_does_not_read(settings):
    other = replace(settings, library_id="lena", problem_reports_library="default",
                    problem_reports_root=settings.state_root / "problem-reports")
    with TestClient(create_app(other)) as client:
        assert client.post("/v1/problem-reports", json=report(), headers=AUTH).status_code == 201
        assert client.get("/v1/problem-reports/access", headers=AUTH).json()["can_read"] is False
        assert client.get("/v1/problem-reports", headers=AUTH).status_code == 403
    with TestClient(create_app(settings)) as owner:
        listed = owner.get("/v1/problem-reports", headers=AUTH).json()["reports"]
        assert [entry["library_id"] for entry in listed] == ["lena"]


def test_a_token_is_needed(client):
    assert client.post("/v1/problem-reports", json=report()).status_code == 401
    assert client.get("/v1/problem-reports").status_code == 401


@pytest.mark.parametrize("change, code", [
    ({"description": "   "}, "description_required"),
    ({"description": "x" * 20_001}, "description_too_long"),
    ({"kind": "rant"}, "invalid_kind"),
    ({"screenshot": {"data": base64.b64encode(b"GIF89a....").decode()}}, "invalid_screenshot"),
    ({"screenshot": {"data": "not base64!"}}, "invalid_screenshot"),
    ({"logs": [{"name": "x", "text": "a"}] * 9}, "invalid_logs"),
    ({"logs": [{"name": "x"}]}, "invalid_logs"),
])
def test_a_bad_report_is_refused(client, change, code):
    answer = client.post("/v1/problem-reports", json=report(**change), headers=AUTH)
    assert answer.status_code == 422
    assert answer.json()["error_code"] == code


def test_a_report_without_screenshot_or_logs(client):
    sent = client.post("/v1/problem-reports", json={"description": "Just an idea"}, headers=SECOND)
    assert sent.status_code == 201
    full = client.get(f"/v1/problem-reports/{sent.json()['report_id']}", headers=AUTH).json()
    assert full["screenshot"] is None and full["logs"] == [] and full["kind"] == "problem"
    assert client.get(f"/v1/problem-reports/{full['report_id']}/screenshot", headers=AUTH).status_code == 404


def test_secrets_in_logs_never_reach_the_disk(settings, client):
    leaked = "request failed: Authorization: Bearer abcdefghijklmnop1234"
    sent = client.post("/v1/problem-reports", json=report(logs=[{"name": "sync", "text": leaked}]), headers=AUTH)
    assert sent.json()["redactions"] == 1
    stored = (settings.state_root / "problem-reports" / sent.json()["report_id"] / "logs" / "0.txt").read_text()
    assert "abcdefghijklmnop1234" not in stored and "[removed]" in stored


def test_an_unknown_report_is_not_found(client):
    assert client.get("/v1/problem-reports/20261126T000000Z-00000000", headers=AUTH).status_code == 404
    assert client.get("/v1/problem-reports/..%2F..%2Fetc", headers=AUTH).status_code == 404


def test_a_body_too_large_is_refused(client):
    answer = client.post("/v1/problem-reports", content=b"{" + b" " * (24 * 1024 * 1024 + 1) + b"}",
                         headers={**AUTH, "Content-Type": "application/json"})
    assert answer.status_code == 413


def test_reports_per_device_and_room_are_limited(tmp_path):
    moment = [datetime(2026, 11, 26, 9, 0, tzinfo=UTC)]
    store = ProblemReportStore(tmp_path / "reports", now=lambda: moment[0])
    sender = Sender("default", "phone", "Phone", "taylor")
    for second in range(MAX_REPORTS_PER_DEVICE_PER_DAY):
        moment[0] += timedelta(seconds=1)
        store.add(sender, {"description": f"report {second}"})
    with pytest.raises(ReportError) as refused:
        store.add(sender, {"description": "one more"})
    assert refused.value.status == 429
    store.add(Sender("default", "mac", "Mac", "taylor"), {"description": "another device"})
    moment[0] += timedelta(days=1, seconds=1)
    store.add(sender, {"description": "the next day"})
    small = ProblemReportStore(tmp_path / "small", quota_bytes=10_000)
    with pytest.raises(ReportError) as full:
        small.add(sender, {"description": "x", "logs": [{"name": "big", "text": "y" * 20_000}]})
    assert full.value.status == 507


def test_the_capability_is_served(client):
    assert "problem_reports_v1" in client.get("/v1/health").json()["capabilities"]

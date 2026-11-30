# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2026 Tommaso Bendinelli
"""The web app's sign-in and files (protocol/web-app.md)."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from thoughts_server import api
from thoughts_server.api import create_app
from thoughts_server.database import Database
from thoughts_server.models import Device, WebLogin
from thoughts_server.multi_library import LibraryRouter
from test_multi_library import OTHER, two_libraries  # noqa: F401 (fixture)

APP = {"Authorization": "Bearer test-token"}
PASSWORD = "correct horse battery"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def create_login(client, headers=APP, username="taylor", password=PASSWORD):
    response = client.post("/v1/web/password", json={"username": username, "password": password}, headers=headers)
    assert response.status_code == 204, response.text


def login(client, username="taylor", password=PASSWORD):
    return client.post("/v1/web/login", json={"username": username, "password": password})


def test_a_login_opens_a_session_that_is_a_device_and_signs_out(client, settings):
    create_login(client)
    response = login(client, "Taylor")  # usernames are not case-sensitive
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["username"] == "taylor" and body["device_id"].startswith("web-")
    assert body["library"] == {"id": "default", "name": "default"}
    session = client.get("/v1/web/session", headers=bearer(body["token"]))
    assert session.json() == {"device_id": body["device_id"], "username": "taylor", "web": True,
                              "library": {"id": "default", "name": "default"}}
    # The session's token is an ordinary device token.
    assert client.get("/v1/agent-notes", headers=bearer(body["token"])).status_code == 200
    # Another device of the Library is no web session.
    assert client.get("/v1/web/session", headers=APP).json()["web"] is False
    assert client.post("/v1/web/logout", headers=APP).status_code == 409
    assert client.post("/v1/web/logout", headers=bearer(body["token"])).status_code == 204
    assert client.get("/v1/agent-notes", headers=bearer(body["token"])).status_code == 401
    # Nothing but the hash is stored.
    database = Database(settings.database_url)
    with database.session_factory() as db:
        stored = db.get(WebLogin, "taylor")
        assert stored.password_hash.startswith("scrypt$") and PASSWORD not in stored.password_hash
        assert stored.last_login_at is not None
    database.close()


def test_wrong_passwords_unknown_names_and_bad_input_are_refused_alike(client):
    create_login(client)
    for username, password in (("taylor", "wrong password!"), ("nobody", PASSWORD), ("x", PASSWORD)):
        response = login(client, username, password)
        assert response.status_code == 401
        assert response.json()["detail"] == "Wrong username or password"
    assert client.post("/v1/web/password", json={"username": "ok-name", "password": "short"}, headers=APP).status_code == 422
    assert client.post("/v1/web/password", json={"username": "Bad Name!", "password": PASSWORD}, headers=APP).status_code == 422
    assert client.post("/v1/web/password", json={"password": PASSWORD}, headers=APP).status_code == 422
    # Without a device token nobody creates a login.
    assert client.post("/v1/web/password", json={"username": "intruder", "password": PASSWORD}).status_code == 401


def test_five_wrong_passwords_from_one_address_lock_logins_out(client):
    create_login(client)
    for _ in range(5):
        assert login(client, "taylor", "wrong password!").status_code == 401
    locked = login(client)
    assert locked.status_code == 429
    assert int(locked.headers["retry-after"]) > 0


def test_a_session_changes_its_password_and_ends_the_other_sessions(client):
    create_login(client)
    first = login(client).json()["token"]
    second = login(client).json()["token"]
    wrong = client.post("/v1/web/password", json={"current_password": "not it at all", "password": "a new password 1"},
                        headers=bearer(first))
    assert wrong.status_code == 403
    changed = client.post("/v1/web/password", json={"current_password": PASSWORD, "password": "a new password 1"},
                          headers=bearer(first))
    assert changed.status_code == 204, changed.text
    assert client.get("/v1/web/session", headers=bearer(first)).status_code == 200
    assert client.get("/v1/web/session", headers=bearer(second)).status_code == 401
    assert login(client).status_code == 401
    assert login(client, password="a new password 1").status_code == 200
    # A web session changes only its own login, whatever username it names.
    create_login(client, username="other")
    response = client.post("/v1/web/password", json={"current_password": "a new password 1", "password": "takeover pass 1",
                                                      "username": "other"}, headers=bearer(first))
    assert response.status_code == 204
    assert login(client, "other", PASSWORD).status_code == 200
    assert login(client, "taylor", "takeover pass 1").status_code == 200


def test_another_device_resets_the_password_and_ends_every_session(client):
    create_login(client)
    token = login(client).json()["token"]
    create_login(client, password="reset by the Mac")
    assert client.get("/v1/web/session", headers=bearer(token)).status_code == 401
    assert login(client, password="reset by the Mac").status_code == 200


def test_a_login_goes_to_the_library_that_holds_the_username(two_libraries):  # noqa: F811
    with TestClient(LibraryRouter(two_libraries, refresh_seconds=0)) as router:
        create_login(router, headers=OTHER, username="dana")
        create_login(router, headers=APP, username="taylor")
        his = login(router, "dana")
        assert his.status_code == 200, his.text
        assert his.json()["library"]["id"] == "sam"
        mine = login(router, "taylor")
        assert mine.json()["library"]["id"] == "default"
        # Each session reaches only its own Library.
        assert router.get("/v1/web/session", headers=bearer(his.json()["token"])).json()["library"]["id"] == "sam"
        assert login(router, "dana", "wrong password!").status_code == 401
        assert login(router, "nobody").status_code == 401
        # A username in two Libraries works in neither.
        create_login(router, headers=APP, username="dana")
        router.app.logins.refresh()
        assert login(router, "dana").status_code == 401


def test_the_app_files_are_served_with_a_strict_policy(settings, tmp_path, monkeypatch):
    web = tmp_path / "web"
    (web / "js").mkdir(parents=True)
    (web / "index.html").write_text("<!doctype html><title>Thoughts</title>", encoding="utf-8")
    (web / "js" / "app.js").write_text("export {};", encoding="utf-8")
    (web / "notes.unknown").write_text("x", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("not for the web", encoding="utf-8")
    monkeypatch.setattr(api, "WEB_ROOT", web)
    with TestClient(create_app(settings)) as client:
        redirect = client.get("/app", follow_redirects=False)
        assert redirect.status_code == 308 and redirect.headers["location"] == "/app/"
        page = client.get("/app/")
        assert page.status_code == 200 and "<title>Thoughts</title>" in page.text
        assert page.headers["content-type"].startswith("text/html")
        policy = page.headers["content-security-policy"]
        assert "script-src 'self';" in policy and "frame-ancestors 'none'" in policy
        assert page.headers["x-content-type-options"] == "nosniff"
        script = client.get("/app/js/app.js")
        assert script.status_code == 200 and script.headers["content-type"].startswith("text/javascript")
        for path in ("/app/../secret.txt", "/app/%2e%2e/secret.txt", "/app/..%2fsecret.txt", "/app/notes.unknown",
                     "/app/missing.js"):
            response = client.get(path)
            assert response.status_code in (401, 404), path
            assert "not for the web" not in response.text and response.text != "x", path
        assert "web_app_v1" in client.get("/v1/health").json()["capabilities"]


def test_a_web_session_ends_thirty_days_after_its_sign_in(client, settings):
    from datetime import UTC, datetime, timedelta

    from thoughts_server.models import WebSession
    create_login(client)
    body = login(client).json()
    assert client.get("/v1/web/session", headers=bearer(body["token"])).status_code == 200
    database = Database(settings.database_url)
    with database.session_factory() as db:
        db.get(WebSession, body["device_id"]).created_at = datetime.now(UTC) - timedelta(days=30, minutes=1)
        db.commit()
    database.close()
    ended = client.get("/v1/web/session", headers=bearer(body["token"]))
    assert ended.status_code == 401 and "sign in again" in ended.json()["detail"]
    database = Database(settings.database_url)
    with database.session_factory() as db:
        assert db.get(Device, body["device_id"]).enabled is False
    database.close()
    # Other devices of the Library never expire this way.
    assert client.get("/v1/web/session", headers=APP).status_code == 200


def test_password_checks_wait_for_a_free_slot_and_then_give_up(client, monkeypatch):
    import threading

    from thoughts_server import web_logins
    create_login(client)
    monkeypatch.setattr(web_logins, "_checks", threading.BoundedSemaphore(1))
    monkeypatch.setattr(web_logins, "CHECK_WAIT_SECONDS", 0.05)
    web_logins._checks.acquire()  # every slot taken by other sign-ins
    try:
        busy = login(client)
        assert busy.status_code == 503 and busy.headers["retry-after"] == "5"
    finally:
        web_logins._checks.release()
    assert login(client).status_code == 200


def test_the_app_paths_read_no_body(client):
    response = client.post("/app/index.html", content=b"x" * 10, headers={"Content-Type": "text/plain"})
    assert response.status_code == 413
